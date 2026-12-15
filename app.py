"""Application assembly for combined, management, and public API deployments."""

import os
import secrets
import threading
import time

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.http import HTTP_STATUS_CODES
from werkzeug.middleware.proxy_fix import ProxyFix

from models import common as settings
from models.database import DatabaseUnavailable
from models.runtime import RuntimeSettings
from models.startup import database_available, initialize_database


__version__ = settings.solderpy_version


def _configure_management(app):
    from models.csrf import CsrfProtection
    from models.cache_revision import CacheRevision
    from models.session_cookie import (
        RequestSchemeSessionInterface,
        resolve_session_idle_timeout,
    )

    app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    app.config.update(
        PERMANENT_SESSION_LIFETIME=resolve_session_idle_timeout(
            os.getenv("SESSION_IDLE_TIMEOUT_HOURS")
        ),
        SESSION_REFRESH_EACH_REQUEST=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.session_cookie_secure,
    )
    app.session_interface = RequestSchemeSessionInterface()

    @app.before_request
    def verify_management_csrf():
        if not app.testing:
            return CsrfProtection.verify_request()

    @app.after_request
    def inject_management_csrf(response):
        if (
            not app.testing
            and request.blueprint == "asite"
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and response.status_code < 400
        ):
            try:
                CacheRevision.bump()
            except Exception:
                app.logger.exception("Could not invalidate shared API caches")
        if not app.testing:
            return CsrfProtection.inject_forms(response)
        return response


def create_app(runtime=None):
    runtime = runtime or RuntimeSettings.from_environment()
    app = Flask(__name__)
    app.json.sort_keys = False
    # Keep failures in Flask's server log even when debug logging is enabled.
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.config["RUNTIME"] = runtime

    if settings.reverse_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    database_options = {
        "writable": runtime.management_enabled or runtime.write_api,
        "migrate_technic": settings.migratetechnic,
    }
    state = initialize_database(**database_options)
    app.config["DATABASE_READY"] = state.ready
    app.config["DATABASE_NEEDS_SETUP"] = state.needs_setup
    app.config["WRITE_API"] = runtime.write_api and state.ready

    @app.errorhandler(DatabaseUnavailable)
    def unavailable(error=None):
        response = jsonify(error="Database unavailable")
        response.status_code = 503
        response.headers["Cache-Control"] = "no-store"
        response.headers["Retry-After"] = "5"
        return response

    @app.before_request
    def require_initialized_database():
        if not app.config["DATABASE_READY"] and request.blueprint and request.endpoint != "api.api_info":
            return unavailable()

    if runtime.read_api_enabled:
        from api import api
        from distribution_api import distribution_api

        app.register_blueprint(api)
        app.register_blueprint(distribution_api)
    if runtime.write_api:
        from api_write import write_api_blueprint

        app.register_blueprint(write_api_blueprint)
    if runtime.management_enabled:
        _configure_management(app)
        from asetup import asetup

        from alogin import alogin
        from asite import asite
        from models.session import Session
        from models.database import DISABLE_is_setup

        app.register_blueprint(asetup)
        app.register_blueprint(alogin)
        app.register_blueprint(asite)
        if state.ready and not DISABLE_is_setup:
            Session.start_session_loop()

    if not state.ready:
        app.logger.error("Database initialization failed. Retrying while /health returns 503.")
        # Recovery may need to repair the schema. Keep this work outside HTTP
        # threads so probes can still return promptly while MySQL starts.
        def recover():
            delay = 5
            while not app.config["DATABASE_READY"]:
                time.sleep(delay)
                recovered = initialize_database(**database_options)
                if recovered.ready:
                    if runtime.management_enabled and not DISABLE_is_setup:
                        Session.start_session_loop()
                    app.config.update(DATABASE_NEEDS_SETUP=recovered.needs_setup,
                                      WRITE_API=runtime.write_api, DATABASE_READY=True)
                    app.logger.info("Database initialization recovered.")
                    return
                delay = min(delay * 2, 30)

        threading.Thread(target=recover, name="database-recovery", daemon=True).start()

    @app.get("/health")
    def health():
        ready = app.config["DATABASE_READY"] and database_available()
        response = jsonify(status="ok" if ready else "unavailable")
        response.status_code = 200 if ready else 503
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        # HTTP exception descriptions can contain details from a failed request.
        code = error.code or 500
        title = HTTP_STATUS_CODES.get(code, "Error")
        if not runtime.management_enabled or request.path.startswith("/api/") or request.path in {"/api", "/health"}:
            response = jsonify(error=title)
        elif code >= 500:
            # Rendering management templates may repeat the failing database lookup.
            response = app.response_class(f"{code} {title}", mimetype="text/plain")
        else:
            response = app.make_response(render_template("404.html", error=f"{code} {title}"))
        response.status_code = code
        for name, value in error.get_headers():
            if name.lower() in {"allow", "www-authenticate", "retry-after"}:
                response.headers.add(name, value)
        response.cache_control.no_store = True
        return response

    return app


app = create_app()


if __name__ == "__main__":
    app.run(debug=settings.debug, use_debugger=False, use_reloader=False, host=settings.host, port=settings.port)
