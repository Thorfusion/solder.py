"""Real database checks for initial and completed administrator setup."""

import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid

from database_container_smoke import database_environment, docker, mysql


def exercise_initial_setup(image, network, database_container):
    if mysql(database_container, "SELECT COUNT(*) FROM users;") != "0":
        raise AssertionError("Concurrent initial setup requires an empty fresh users table")
    name = f"solderpy-initial-setup-{uuid.uuid4().hex}"
    command = """
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from app import app
from models.database import Database
from models.user import User

assert app.config['DATABASE_READY']
app.testing = True
barrier = Barrier(2)
original = User.any_user_exists
def simultaneous_empty_check():
    exists = original()
    # Force both HTTP handlers past their optimistic check before either insert.
    barrier.wait(timeout=15)
    return exists
def submit(number):
    return app.test_client().post('/setup', data={
        'setupemail': f'ci-concurrent-setup-{number}@example.invalid',
        'setuppassword': 'synthetic-setup-password',
    }).status_code
with patch.object(User, 'any_user_exists', side_effect=simultaneous_empty_check):
    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(submit, (1, 2)))
assert statuses == [302, 302], statuses
connection = Database.get_connection()
cursor = connection.cursor()
try:
    cursor.execute('SELECT COUNT(*) FROM users')
    count = cursor.fetchone()[0]
    assert count == 1, f'Concurrent setup created {count} users'
    cursor.execute('SELECT COUNT(*) FROM user_permissions WHERE solder_full = 1')
    assert cursor.fetchone()[0] == 1, 'Initial user did not receive administrator permissions'
    cursor.execute("SELECT IS_FREE_LOCK(SHA2(CONCAT(DATABASE(), ':solderpy-initial-user'), 256))")
    assert cursor.fetchone()[0] == 1, 'Initial setup left its database lock held'
finally:
    cursor.close()
    connection.close()
"""
    try:
        try:
            docker(
                "run", "--rm", "--name", name, "--network", network,
                *database_environment("mysql", management_only=True),
                image, "python", "-c", command,
                capture_output=True, timeout=120,
            )
        except subprocess.CalledProcessError as error:
            raise AssertionError(
                f"Concurrent initial setup failed:\n{error.stdout}\n{error.stderr}"
            ) from error
    finally:
        subprocess.run(["docker", "rm", "--force", name], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        mysql(
            database_container,
            "DELETE permissions FROM user_permissions AS permissions "
            "INNER JOIN users ON users.id = permissions.user_id "
            "WHERE users.username IN ('ci-concurrent-setup-1@example.invalid', "
            "'ci-concurrent-setup-2@example.invalid'); "
            "DELETE FROM users WHERE username IN ('ci-concurrent-setup-1@example.invalid', "
            "'ci-concurrent-setup-2@example.invalid'); "
            "ALTER TABLE users AUTO_INCREMENT = 1;",
        )


def exercise_completed_setup(opener, management_url, database_container, csrf):
    count = int(mysql(database_container, "SELECT COUNT(*) FROM users;"))
    added_user = count < 2
    if added_user:
        mysql(
            database_container,
            "INSERT INTO users (username, email, password, created_ip) VALUES "
            "('ci-setup-existing-user', 'setup-existing@example.invalid', "
            "'disabled-test-account', '127.0.0.1');",
        )
    try:
        expected_count = int(mysql(database_container, "SELECT COUNT(*) FROM users;"))
        if expected_count < 2:
            raise AssertionError("Completed setup regression requires multiple users")
        for method in ("GET", "POST"):
            data = None if method == "GET" else urllib.parse.urlencode({
                "setupemail": "must-not-be-created@example.invalid",
                "setuppassword": "must-not-be-created",
                "_csrf_token": csrf,
            }).encode()
            request = urllib.request.Request(
                f"{management_url}/setup", data=data, method=method,
            )
            try:
                with opener.open(request, timeout=5) as response:
                    raise AssertionError(f"Completed setup {method} returned {response.status}")
            except urllib.error.HTTPError as error:
                if error.code != 302 or error.headers.get("Location") != "/login":
                    raise AssertionError(
                        f"Completed setup {method} failed: {error.code} {error.read()!r}"
                    ) from error
        actual_count = int(mysql(database_container, "SELECT COUNT(*) FROM users;"))
        if actual_count != expected_count:
            raise AssertionError("Completed setup created an unauthorized account")
    finally:
        if added_user:
            mysql(database_container, "DELETE FROM users WHERE username = 'ci-setup-existing-user';")
