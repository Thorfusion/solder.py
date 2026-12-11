"""Gunicorn settings shared by combined and split Docker deployments."""

import os
import secrets

from dotenv import load_dotenv

from models.runtime import RuntimeSettings


load_dotenv(".env")
runtime = RuntimeSettings.from_environment()
workers = runtime.workers
threads = runtime.threads
worker_class = "gthread"
bind = f"{os.getenv('APP_HOST') or '0.0.0.0'}:{os.getenv('APP_PORT') or '5000'}"
forwarded_allow_ips = os.getenv("PROXY_IP") or "127.0.0.1"


def on_starting(server):
    # Prepare before forking so repairs and advisory-lock waits are not subject
    # to the worker heartbeat timeout. Only the readiness result is inherited;
    # initialization closes all database connections before returning.
    from models import common as settings
    from models.startup import prepare_database

    # Keep the zero-configuration fallback consistent across workers and worker
    # restarts. Set SECRET_KEY explicitly to retain sessions across master restarts.
    if runtime.management_enabled and not os.getenv("SECRET_KEY"):
        os.environ["SECRET_KEY"] = secrets.token_hex(32)

    prepare_database(
        writable=runtime.management_enabled or runtime.write_api,
        migrate_technic=settings.migratetechnic,
    )
