from flask import Blueprint, render_template, request, redirect, url_for, session, flash, g
from app import db
from app.models import RegisterUser
from app.services.session import load_logged_in_user, login_required

auth_bp = Blueprint("auth", __name__)

auth_bp.before_app_request(load_logged_in_user)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        user = RegisterUser.query.filter_by(username=username, is_active=True).first()
        if not user or not user.check_password(password):
            flash("Utilizador ou password inválidos.", "danger")
            return render_template("login.html", username=username)
        session.clear()
        session["user_id"] = user.id
        flash("Login efetuado com sucesso.", "success")
        return redirect(url_for("requests.index"))
    return render_template("login.html")


@auth_bp.route("/logout")
def logout():
    session.clear()
    flash("Sessão terminada.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not g.user.check_password(current_password):
            flash("A password atual está incorreta.", "danger")
        elif len(new_password) < 10:
            flash("A nova password deve ter pelo menos 10 caracteres.", "danger")
        elif new_password != confirm_password:
            flash("A confirmação da nova password não corresponde.", "danger")
        elif new_password == current_password:
            flash("A nova password deve ser diferente da atual.", "warning")
        else:
            g.user.set_password(new_password)
            db.session.commit()
            flash("Password alterada com sucesso.", "success")
            return redirect(url_for("requests.index"))

    return render_template("change_password.html")
