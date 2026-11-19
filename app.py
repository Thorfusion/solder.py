"""Application assembly for combined, management, and public API deployments."""

import os
import secrets

from flask import Flask, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from models import common as settings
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
            CsrfProtection.verify_request()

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
    app.config["WRITE_API"] = runtime.write_api
    app.config["RUNTIME"] = runtime

    if settings.reverse_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    state = initialize_database(
        writable=runtime.management_enabled or runtime.write_api,
        migrate_technic=settings.migratetechnic,
    )
    app.config["DATABASE_READY"] = state.ready
    app.config["DATABASE_NEEDS_SETUP"] = state.needs_setup

    if runtime.read_api_enabled:
        from api import api
        from distribution_api import distribution_api

        app.register_blueprint(api)
        app.register_blueprint(distribution_api)
    if runtime.write_api and state.ready:
        from api_write import write_api_blueprint

        app.register_blueprint(write_api_blueprint)
    if runtime.management_enabled:
        _configure_management(app)
        from asetup import asetup

        # Every worker exposes setup; its handler checks whether a user exists.
        app.register_blueprint(asetup)
        if state.ready:
            from alogin import alogin
            from asite import asite
            from models.session import Session
            from models.database import DISABLE_is_setup

            app.register_blueprint(alogin)
            app.register_blueprint(asite)
            if not DISABLE_is_setup:
                Session.start_session_loop()

    if not state.ready:
        app.logger.error(
            "Database initialization did not complete. /health will return 503; "
            "management and write routes are unavailable. Check the database "
            "settings and startup logs, then restart after initialization."
        )

    @app.get("/health")
    def health():
        ready = state.ready and database_available()
        response = jsonify(status="ok" if ready else "unavailable")
        response.status_code = 200 if ready else 503
        response.headers["Cache-Control"] = "no-store"
        return response

    def http_error(error):
        if not runtime.management_enabled or request.path.startswith("/api/"):
            return jsonify(error=error.name), error.code
        return render_template("404.html", error=error), error.code

    for code in (400, 404, 405):
        app.register_error_handler(code, http_error)
    return app


app = create_app()


if __name__ == "__main__":
    app.run(debug=settings.debug, use_reloader=False, host=settings.host, port=settings.port)
