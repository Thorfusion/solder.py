from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from models.database import Database
from models.user import SetupAlreadyComplete, User
from models.common import new_user

asetup = Blueprint("asetup", __name__)


@asetup.before_request
def require_ready_database():
    if not current_app.config.get("DATABASE_READY", False):
        abort(503, description="Database initialization has not completed. Check the startup logs.")

@asetup.route("/setup", methods=["GET"])
def setup():
    if Database.is_setup() == 2:
        flash("An error occurred whilst trying to check database connection", "error")
        return render_template("setup.html")
    if new_user == True or User.any_user_exists() == False:
        return render_template("setup.html")
    else:
        return redirect(url_for('alogin.login'))


@asetup.route("/setup", methods=["POST"])
def setup_creation():
    if Database.is_setup() != 2:
        if new_user or not User.any_user_exists():
            email = request.form.get("setupemail", "").strip()
            password = request.form.get("setuppassword", "")
            if not email or not password.strip():
                flash("Enter an email address and password to create the administrator.", "error")
                return render_template("setup.html"), 400
            try:
                User.new(email, email, password, request.remote_addr, '1', True)
            except SetupAlreadyComplete:
                return redirect(url_for('alogin.login'))
            except TimeoutError as error:
                abort(503, description=str(error))
            flash("user added", "success")
            return redirect(url_for('alogin.login'))
        return redirect(url_for('alogin.login'))
    return render_template("setup.html")
