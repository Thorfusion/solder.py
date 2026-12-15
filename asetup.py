from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from models.database import Database
from models.user import SetupAlreadyComplete, User
from models.common import new_user

asetup = Blueprint("asetup", __name__)


@asetup.before_request
def require_ready_database():
    if not current_app.config.get("DATABASE_READY", False) or Database.is_setup() == 2:
        abort(503)

@asetup.route("/setup", methods=["GET"])
def setup():
    if new_user or not User.any_user_exists():
        return render_template("setup.html")
    return redirect(url_for('alogin.login'))


@asetup.route("/setup", methods=["POST"])
def setup_creation():
    if not new_user and User.any_user_exists():
        return redirect(url_for('alogin.login'))
    email = request.form.get("setupemail", "").strip()
    password = request.form.get("setuppassword", "")
    if not email or not password.strip():
        return render_template("setup.html", missing_credentials=True), 400
    try:
        User.new(email, email, password, request.remote_addr, '1', True)
    except SetupAlreadyComplete:
        return redirect(url_for('alogin.login'))
    except TimeoutError:
        current_app.logger.exception("Administrator setup timed out")
        abort(503)
    flash("Account created", "setup_success")
    return redirect(url_for('alogin.login'))
