"""Real split-service checks used by the fresh-database Docker smoke test."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import http.cookiejar
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from database_container_smoke import (
    database_environment,
    docker,
    mysql,
    request_json,
    wait_for_application,
    write_request_json,
)


def worker_pids(container):
    result = docker(
        "exec", container, "python", "-c",
        "from pathlib import Path; print(Path('/proc/1/task/1/children').read_text())",
        capture_output=True,
    )
    return [int(pid) for pid in result.stdout.split()]


@contextmanager
def single_active_worker(container, pids, selected):
    """Direct requests to each actual worker without adding test HTTP endpoints."""
    stopped = [pid for pid in pids if pid != selected]
    try:
        for pid in stopped:
            docker("exec", container, "python", "-c",
                   f"import os, signal; os.kill({pid}, signal.SIGSTOP)")
        yield
    finally:
        for pid in stopped:
            docker("exec", container, "python", "-c",
                   f"import os, signal; os.kill({pid}, signal.SIGCONT)")


def assert_status(url, expected):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    if status != expected:
        raise AssertionError(f"{url}: expected {expected}, received {status}")


def wait_for_unavailable(url, expected_payload):
    """Wait for Gunicorn to answer, then check the outage response itself."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                raise AssertionError(f"{url} unexpectedly returned HTTP {response.status}")
        except urllib.error.HTTPError as error:
            with error:
                if (error.code != 503 or error.headers.get_content_type() != "application/json"
                        or json.load(error) != expected_payload):
                    raise AssertionError(f"{url} did not report database unavailability") from error
                if "Set-Cookie" in error.headers:
                    raise AssertionError(f"{url} created a session during the database outage")
            return
        except (OSError, urllib.error.URLError):
            time.sleep(0.5)
    raise TimeoutError(f"{url} did not respond during the simulated database outage")


def login(base_url):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, file_pointer, code, message, headers, url):
            return None

    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect
    )
    with opener.open(f"{base_url}/login", timeout=5) as response:
        page = response.read()
    token = re.search(rb'name="_csrf_token" value="([^"]+)"', page)
    if token is None:
        raise AssertionError("Management login did not render CSRF protection")
    post_form(opener, f"{base_url}/login", {
        "username": "ci-user", "password": "ci-password",
        "_csrf_token": token.group(1).decode(),
    })
    with opener.open(f"{base_url}/", timeout=5) as response:
        token = re.search(rb'name="_csrf_token" value="([^"]+)"', response.read())
    if token is None:
        raise AssertionError("Management-only dashboard did not load after login")
    return opener, token.group(1).decode()


def post_form(opener, url, values):
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(values).encode(), method="POST"
    )
    try:
        with opener.open(request, timeout=5) as response:
            raise AssertionError(f"Expected redirect after form submission: {response.status}")
    except urllib.error.HTTPError as error:
        if error.code != 302:
            raise AssertionError(f"Form submission failed: {error.code} {error.read()!r}") from error


def simultaneous_schema_repair(image, network, database_container):
    """Two independent deployments must repair the same missing column safely."""
    mysql(database_container, "ALTER TABLE users DROP COLUMN night_mode;")
    start_at = time.time() + 5
    command = f"""
import time
from models.database import Database
original = Database.column_exists
def delayed_column_check(cursor, table, column):
    exists = original(cursor, table, column)
    if table == 'users' and column == 'night_mode' and not exists:
        # Widen the check/ALTER window so an unlocked implementation races.
        time.sleep(2)
    return exists
Database.column_exists = staticmethod(delayed_column_check)
time.sleep(max(0, {start_at!r} - time.time()))
from app import app
assert app.config['DATABASE_READY'], 'Concurrent startup repair failed'
assert app.test_client().get('/health').status_code == 200
"""

    def start():
        name = f"solderpy-concurrent-repair-{uuid.uuid4().hex}"
        try:
            result = subprocess.run(
                ["docker", "run", "--rm", "--name", name, "--network", network,
                 *database_environment("mysql", management_only=True), image,
                 "python", "-c", command],
                capture_output=True, text=True, timeout=120,
            )
        finally:
            subprocess.run(["docker", "rm", "--force", name], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise AssertionError(
                f"Simultaneous writable startup failed: {result.stdout}\n{result.stderr}"
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(start) for _ in range(2)]
        for result in results:
            result.result()
    if mysql(database_container, "SELECT night_mode FROM users WHERE id = 1;") != "0":
        raise AssertionError("Concurrent startup did not restore the missing column")


def check_large_export_ownership(management, public, public_url):
    fixture = (
        "from models.export_ownership import ExportOwnership; "
        "pack = 'ci-hidden-pack'; "
        "projects = tuple(f'mod{i:05d}' for i in range(200)); "
    )
    saved = docker("exec", management, "python", "-c", fixture + (
        "digest = ExportOwnership.save(pack, projects); "
        "assert digest == ExportOwnership.save(pack, list(reversed(projects)) + [projects[0]]); "
        "print(digest)"
    ), capture_output=True).stdout.splitlines()[-1]
    if not re.fullmatch("[a-f0-9]{64}", saved):
        raise AssertionError("Invalid ownership digest returned by management")
    docker("exec", public, "python", "-c", fixture + (
        "import sys; "
        "assert ExportOwnership.load(pack, sys.argv[1]) == projects; "
        "assert ExportOwnership.load('other-pack', sys.argv[1]) is None"
    ), saved, capture_output=True)
    request_json(f"{public_url}/filedirector/ci-hidden-pack/latest/mods.bundle.json?ownership_id={saved}")


def exercise_split_deployment(image, network, database_container, token):
    suffix = uuid.uuid4().hex
    cold_network = f"solderpy-cold-db-{suffix}"
    containers = []
    failed = True

    def start(role, extra_environment=(), **mode):
        name = f"solderpy-split-{role}-{suffix}"
        docker(
            "run", "--detach", "--name", name, "--network", cold_network,
            "--publish", "127.0.0.1:0:5000", "--health-interval=1s",
            *database_environment("db.smoke.invalid", **mode), *extra_environment,
            image, capture_output=True,
        )
        containers.append(name)
        mapping = docker("port", name, "5000/tcp", capture_output=True).stdout.strip()
        url = f"http://127.0.0.1:{mapping.rsplit(':', 1)[1]}"
        return name, url

    docker("network", "create", cold_network, capture_output=True)
    try:
        simultaneous_schema_repair(image, network, database_container)
        # Reject accidental imports of management routes on the public service,
        # and API route imports on a management-only service, in fresh processes.
        for mode, forbidden in (
            ({"api_only": True}, {"asite", "asetup", "alogin", "api_write"}),
            ({"management_only": True}, {"api", "distribution_api", "api_write"}),
        ):
            command = (
                "import sys; from app import app; "
                f"assert not ({forbidden!r} & sys.modules.keys()), "
                f"str({forbidden!r} & sys.modules.keys())"
            )
            docker("run", "--rm", "--network", network,
                   *database_environment("mysql", **mode), image,
                   "python", "-c", command, capture_output=True)

        management, management_url = start("management", management_only=True, write_api=True)
        public, public_url = start(
            "api", api_only=True, user="solder-readonly", password="readonly-password"
        )
        for url in (management_url, public_url):
            wait_for_unavailable(f"{url}/health", {"status": "unavailable"})
        wait_for_unavailable(f"{management_url}/login", {"error": "Database unavailable"})
        wait_for_unavailable(f"{public_url}/api/modpack", {"error": "Database unavailable"})
        # Make the already seeded fixture reachable without restarting either service.
        docker("network", "connect", "--alias", "db.smoke.invalid", cold_network, database_container)
        wait_for_application(management, f"{management_url}/health")
        if len(worker_pids(management)) != 1:
            raise AssertionError("Management-only default must be one worker")
        public_workers = worker_pids(public)
        if len(public_workers) != 2:
            raise AssertionError(f"API-only default must be two workers: {public_workers}")
        for selected in public_workers:
            with single_active_worker(public, public_workers, selected):
                wait_for_application(public, f"{public_url}/health")

        assert_status(f"{management_url}/api/", 404)
        assert_status(f"{management_url}/packwiz/ci-hidden-pack/latest/pack.toml", 404)
        assert_status(f"{public_url}/login", 404)
        assert_status(f"{public_url}/mainsettings", 404)
        assert_status(f"{public_url}/setup", 404)
        assert_status(f"{public_url}/packwiz/ci-hidden-pack/latest/pack.toml", 200)
        assert_status(f"{public_url}/filedirector/ci-hidden-pack/latest/version.txt", 200)
        check_large_export_ownership(management, public, public_url)
        # Distribution and signed bootstrap manifests remain usable with SELECT only.
        request_json(f"{public_url}/api/modpack/ci-hidden-pack/latest/bootstrap")
        status, _ = write_request_json(f"{public_url}/api/mod", token,
                                      payload={"name": "must-not-be-added"})
        if status != 405:
            raise AssertionError(f"Read-only public service accepted a write route: {status}")
        status, _ = write_request_json(f"{management_url}/api/token", token, method="GET")
        if status != 200:
            raise AssertionError("Management-only mode did not retain explicitly enabled write API")

        endpoint = f"{public_url}/api/mod"
        assert_status(endpoint, 401)
        for selected in public_workers:
            with single_active_worker(public, public_workers, selected):
                before = request_json(endpoint, token=token)["mods"]["ci-example-mod"]
        opener, csrf = login(management_url)
        from setup_smoke import exercise_completed_setup
        exercise_completed_setup(opener, management_url, database_container, csrf)
        for export in ("packwiz", "filedirector"):
            try:
                with opener.open(
                    f"{management_url}/modpackbuild/20/{export}?delivery=hosted",
                    timeout=5,
                ) as response:
                    raise AssertionError(f"Hosted {export} export did not redirect")
            except urllib.error.HTTPError as error:
                location = error.headers.get("Location", "")
                expected = f"https://solder.example.invalid/{export}/ci-hidden-pack/"
                if error.code != 302 or not location.startswith(expected):
                    raise AssertionError(
                        f"Management-only {export} export failed: {error.code} {location}"
                    ) from error
                parsed = urllib.parse.urlsplit(location)
                path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                assert_status(f"{public_url}{path}", 200)
        replacement = "CI Split Cache Updated"
        if before == replacement:
            raise AssertionError("Cache invalidation fixture was already updated")
        post_form(opener, f"{management_url}/modversion/1", {
            "form-submit": "1", "name": "ci-example-mod",
            "pretty_name": replacement, "description": "Split service test",
            "author": "CI", "link": "https://example.invalid/mod",
            "flexRadioDefault": "BOTH", "type": "MOD", "_csrf_token": csrf,
        })
        for selected in public_workers:
            with single_active_worker(public, public_workers, selected):
                after = request_json(endpoint, token=token)["mods"]["ci-example-mod"]
                if after != replacement:
                    raise AssertionError(f"Worker {selected} retained stale management data: {after}")

        # WRITE_API remains independently usable on API-only installations.
        command = (
            "from app import app; assert 'write_api' in app.blueprints; "
            "assert 'asite' not in app.blueprints; "
            "assert app.test_client().post('/api/mod', json={}).status_code == 401"
        )
        docker("run", "--rm", "--network", network,
               *database_environment("mysql", api_only=True, write_api=True), image,
               "python", "-c", command, capture_output=True)
        # Blank SECRET_KEY must share one ephemeral fallback across workers,
        # otherwise a valid login randomly fails when a different worker serves it.
        sessions, sessions_url = start(
            "sessions", management_only=True,
            extra_environment=("--env", "GUNICORN_WORKERS=2", "--env", "SECRET_KEY="),
        )
        wait_for_application(sessions, f"{sessions_url}/health")
        session_workers = worker_pids(sessions)
        if len(session_workers) != 2:
            raise AssertionError("Session regression requires two management workers")
        with single_active_worker(sessions, session_workers, session_workers[0]):
            browser, _csrf = login(sessions_url)
        for selected in session_workers:
            with single_active_worker(sessions, session_workers, selected):
                with browser.open(f"{sessions_url}/", timeout=5) as response:
                    if response.status != 200:
                        raise AssertionError("Another worker rejected the management session")
        failed = False
        print("Split deployment passed: MySQL cold-start recovery, management login, read-only two-worker API, shared cache invalidation")
    finally:
        for container in containers:
            if failed:
                logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
                print(logs.stdout, logs.stderr)
            subprocess.run(["docker", "rm", "--force", container], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "disconnect", cold_network, database_container],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "rm", cold_network], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
