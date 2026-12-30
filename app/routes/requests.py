import re
import uuid
import json
import csv
import io
from html import escape
from datetime import date, datetime, timedelta
from flask import (
    Blueprint,
    abort,
    render_template,
    Response,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    g,
    current_app,
)
from sqlalchemy import inspect as sqlalchemy_inspect, or_
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import (
    RegisterRequest,
    InstallationType,
    InstallStatus,
    RegisterItTech,
    AccountManager,
    RegisterUser,
    RegisterRequestHistory,
    AssociatedAccount,
)
from app.services.session import login_required
from app.services.as400 import lookup_account, lookup_associated_accounts
from app.services.mail import send_mail, send_html_mail, split_email_addresses
from app.services.normalizers import (
    parse_date,
    parse_time,
    upper,
    lower,
    proper,
    empty_to_none,
)

requests_bp = Blueprint("requests", __name__)
ACCOUNT_RE = re.compile(r"^\d{8}$")
ASSOCIATED_ACCOUNT_RE = re.compile(r"^\d{8}$")
STATUS_AWAITING_PRINTER_PICKUP = "AGUARDA RECOLHA IMPRESSORA"
STATUS_PRINTER_COLLECTED = "IMPRESSORA RECOLHIDA"
STATUS_PRINTER_SENT = "IMPRESSORA ENVIADA"
STATUS_INSTALLED = "INSTALADO"
STATUS_NOT_INSTALLED = "NÃO INSTALADO"


def can_register(user):
    return bool(user and (user.is_can_register or user.is_admin or user.is_master_admin))


def can_administer(user):
    return bool(user and (user.is_admin or user.is_master_admin))


def apply_account_manager(req, manager):
    same_manager = (req.account_manager_email or "").casefold() == (manager.account_manager_email or "").casefold()
    req.account_manager = manager.account_manager
    req.account_manager_email = manager.account_manager_email
    if not same_manager:
        req.account_assist = manager.account_manager_assist_email
    req.account_dir_reg = manager.account_manager_dir_reg_email


def selected_account_assistants(manager, current_request=None):
    available = split_email_addresses(manager.account_manager_assist_email if manager else None)
    same_manager = current_request and (
        manager is None or (manager.account_manager_email or "").casefold()
        == (current_request.account_manager_email or "").casefold()
    )
    if same_manager:
        available += split_email_addresses(current_request.account_assist)
    allowed = {email.casefold(): email for email in split_email_addresses(available)}
    selected = split_email_addresses(request.form.getlist("account_assist"))
    if not selected or any(email.casefold() not in allowed for email in selected):
        return None
    return "; ".join(allowed[email.casefold()] for email in selected)


def can_change_request_status(user, req):
    user_email = (getattr(user, "username", "") or "").strip().casefold()
    tech_email = (req.account_it_email or "").strip().casefold()
    return bool(user and (user.is_master_admin or (user_email and user_email == tech_email)))


def record_is_locked(req, user):
    return req.status in (
        STATUS_PRINTER_COLLECTED,
        STATUS_NOT_INSTALLED,
        STATUS_PRINTER_SENT,
    ) and not user.is_master_admin


def request_status_is_locked(req, user):
    if not record_is_locked(req, user):
        return False
    return not (
        can_change_request_status(user, req)
        and req.status in (STATUS_INSTALLED, STATUS_PRINTER_SENT)
    )

STATUS_AWAITING_PRINTER_VALIDATION = "Aguarda Validação Impressora"
STATUS_PRINTER_VALIDATED = "IMPRESSORA VALIDADA"
STATUS_PRINTER_NOT_VALIDATED = "IMPRESSORA NÃO VALIDADA"
ASSOCIATED_FIELDS = ("BICCPTCLI", "BICVCLI", "SERVICE_RC", "SERVICEB2C", "BICACT", "SERV_FRIO")


def associated_row_payload():
    """Read selected BIC3TAB row details posted by the account picker."""
    try:
        rows = json.loads(request.form.get("associated_account_data", "[]"))
    except (TypeError, ValueError):
        return {}
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        account = str(row.get("BICCPTCLI", "")).strip()
        if not ASSOCIATED_ACCOUNT_RE.fullmatch(account):
            continue
        field_limits = {"SERVICE_RC": 20, "SERVICEB2C": 20, "BICACT": 3, "SERV_FRIO": 20}
        clean = {field: (str(row[field]).strip()[:field_limits.get(field, 20)] if row.get(field) is not None else None)
                 for field in ASSOCIATED_FIELDS if field in row}
        clean["BICCPTCLI"] = account
        try:
            bicvcli = int(clean["BICVCLI"]) if clean.get("BICVCLI") else None
            clean["BICVCLI"] = bicvcli if bicvcli is None or abs(bicvcli) <= 99999 else None
        except (TypeError, ValueError):
            clean["BICVCLI"] = None
        result[account] = clean
    return result


def associated_account_claims(accounts, exclude_request_id=None):
    """Return the other request currently owning each associated account."""
    accounts = list(dict.fromkeys(accounts))
    if not accounts:
        return {}
    associations = (
        db.session.query(AssociatedAccount.BICCPTCLI, AssociatedAccount.docuid)
        .filter(AssociatedAccount.BICCPTCLI.in_(accounts))
        .all()
    )
    docuids = list(dict.fromkeys(docuid for _, docuid in associations))
    if not docuids:
        return {}
    query = RegisterRequest.query.filter(RegisterRequest.docuid.in_(docuids))
    if exclude_request_id is not None:
        query = query.filter(RegisterRequest.id != exclude_request_id)
    requests_by_docuid = {
        req.docuid: req for req in query.order_by(
            RegisterRequest.creation.desc(), RegisterRequest.id.desc()
        ).all()
    }
    claims = {}
    for account, docuid in associations:
        req = requests_by_docuid.get(docuid)
        if req:
            claims.setdefault(account, {
                "account": req.account,
                "createdby": req.createdby,
                "creation": req.creation.strftime("%Y-%m-%d %H:%M"),
            })
    return claims


def save_associated_accounts(docuid, selected, posted_rows=None, existing_rows=None):
    posted_rows = posted_rows or {}
    existing_rows = existing_rows or {}
    for account in selected:
        row = posted_rows.get(account) or existing_rows.get(account) or {"BICCPTCLI": account}
        db.session.add(AssociatedAccount(
            docuid=docuid,
            BICCPTCLI=account,
            **{field: row.get(field) for field in ASSOCIATED_FIELDS if field != "BICCPTCLI"},
        ))


def ensure_status_exists(status_name):
    """Ensure workflow statuses used by business rules exist in install_status."""
    if not status_name:
        return

    exists = InstallStatus.query.filter_by(status=status_name).first()
    if not exists:
        db.session.add(InstallStatus(status=status_name))
        db.session.flush()


def set_request_status(req, status_name):
    """Set request status and keep install_status synchronized."""
    ensure_status_exists(status_name)
    req.status = status_name


def get_catalogs():
    return {
        "installation_types": InstallationType.query.order_by(
            InstallationType.installation_type, InstallationType.printer_type
        ).all(),
        "statuses": InstallStatus.query.filter_by(active=True)
        .order_by(InstallStatus.status.asc())
        .all(),
        "techs": RegisterItTech.query.order_by(RegisterItTech.tech_user_name).all(),
        "account_managers": AccountManager.query.filter_by(active=True)
        .order_by(AccountManager.account_manager_email)
        .all(),
        "quantities": [str(i) for i in range(1, 21)],
        "usb_cables": [
            "Ethernet",
            "Parallel",
            "Print Server Cliente",
            "Print Server DPD",
            "RS232",
            "RS232 Usb Adapt Cliente",
            "RS232 Usb Adapt DPD",
            "Usb",
        ],
    }


def selected_tech(tech_id):
    if not tech_id:
        return None
    return RegisterItTech.query.get(int(tech_id))


def printer_validation_recipient(req):
    manager_user = RegisterUser.query.filter_by(
        username=req.account_manager_email
    ).first()
    if manager_user and manager_user.user_dir_reg:
        return manager_user.user_dir_reg
    if req.account_dir_reg:
        current_app.logger.warning(
            "No user_dir_reg configured for the account manager on request %s; "
            "using the request's account_dir_reg address",
            req.id,
        )
        return req.account_dir_reg
    return None


@requests_bp.route("/")
@login_required
def index():

    status_filter = request.args.get("status", "").strip()
    search = request.args.get("search", "").strip()
    page = request.args.get("page", 1, type=int)

    query = RegisterRequest.query

    if status_filter:
        query = query.filter(RegisterRequest.status == status_filter)

    if search:
        query = query.filter(
            or_(
                RegisterRequest.account.ilike(f"%{search}%"),
                RegisterRequest.name.ilike(f"%{search}%"),
                RegisterRequest.account_manager.ilike(f"%{search}%"),
                RegisterRequest.printer_requested.ilike(f"%{search}%"),
                RegisterRequest.city.ilike(f"%{search}%"),
            )
        )
    if not status_filter and not search:
        query = query.order_by(RegisterRequest.account.asc())
    else:
        query = query.order_by(RegisterRequest.creation.desc(), RegisterRequest.id.desc())

    pagination = query.paginate(page=page, per_page=25, error_out=False)

    return render_template(
        "requests/index.html",
        requests=pagination.items,
        pagination=pagination,
        search=search,
        status_filter=status_filter,
        statuses=InstallStatus.query.filter_by(active=True)
        .order_by(InstallStatus.status.asc())
        .all(),
    )


@requests_bp.route("/requests/search-export")
@login_required
def search_export():
    if not (g.user.is_admin or g.user.is_can_register):
        abort(403)

    search = request.args.get("search", "").strip()
    status_filter = request.args.get("status", "").strip()
    selected_install_types = [value for value in request.args.getlist("install_type") if value]
    selected_printers = [value for value in request.args.getlist("printer_requested") if value]
    manager_filter = request.args.get("account_manager", "").strip()
    city_filter = request.args.get("city", "").strip()
    created_from = request.args.get("created_from", "").strip()
    created_to = request.args.get("created_to", "").strip()

    query = RegisterRequest.query
    if status_filter:
        query = query.filter(RegisterRequest.status == status_filter)
    if search:
        pattern = f"%{search}%"
        query = query.filter(or_(
            RegisterRequest.account.ilike(pattern),
            RegisterRequest.name.ilike(pattern),
            RegisterRequest.account_manager.ilike(pattern),
            RegisterRequest.printer_requested.ilike(pattern),
            RegisterRequest.city.ilike(pattern),
            RegisterRequest.contact.ilike(pattern),
            RegisterRequest.phn.ilike(pattern),
            RegisterRequest.email.ilike(pattern),
            RegisterRequest.account_it.ilike(pattern),
            RegisterRequest.account_it_email.ilike(pattern),
            RegisterRequest.address1.ilike(pattern),
            RegisterRequest.address2.ilike(pattern),
            RegisterRequest.zip.ilike(pattern),
            RegisterRequest.ccc.ilike(pattern),
        ))
    if selected_install_types:
        query = query.filter(RegisterRequest.install_type.in_(selected_install_types))
    if selected_printers:
        query = query.filter(RegisterRequest.printer_requested.in_(selected_printers))
    if manager_filter:
        query = query.filter(RegisterRequest.account_manager == manager_filter)
    if city_filter:
        query = query.filter(RegisterRequest.city == city_filter)

    try:
        from_date = parse_date(created_from)
    except ValueError:
        from_date = None
    try:
        to_date = parse_date(created_to)
    except ValueError:
        to_date = None
    if from_date:
        query = query.filter(RegisterRequest.creation >= datetime.combine(from_date, datetime.min.time()))
    if to_date:
        query = query.filter(RegisterRequest.creation < datetime.combine(to_date + timedelta(days=1), datetime.min.time()))

    query = query.order_by(RegisterRequest.creation.desc(), RegisterRequest.id.desc())
    if request.args.get("export") == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=";", lineterminator="\r\n")
        columns = sqlalchemy_inspect(RegisterRequest).column_attrs
        writer.writerow([prop.columns[0].name for prop in columns])
        for req in query.all():
            values = []
            for prop in columns:
                value = getattr(req, prop.key)
                values.append(value.isoformat() if hasattr(value, "isoformat") else ("" if value is None else value))
            writer.writerow(values)
        response = Response("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = "attachment; filename=pedidos-filtrados.csv"
        return response

    pagination = query.paginate(page=request.args.get("page", 1, type=int), per_page=50, error_out=False)
    statuses = InstallStatus.query.filter_by(active=True).order_by(
        InstallStatus.status.asc()
    ).all()
    install_types = [row[0] for row in db.session.query(RegisterRequest.install_type).filter(
        RegisterRequest.install_type.isnot(None), RegisterRequest.install_type != ""
    ).distinct().order_by(RegisterRequest.install_type).all()]
    printers = [row[0] for row in db.session.query(RegisterRequest.printer_requested).filter(
        RegisterRequest.printer_requested.isnot(None), RegisterRequest.printer_requested != ""
    ).distinct().order_by(RegisterRequest.printer_requested).all()]
    managers = [row[0] for row in db.session.query(RegisterRequest.account_manager).filter(
        RegisterRequest.account_manager.isnot(None), RegisterRequest.account_manager != ""
    ).distinct().order_by(RegisterRequest.account_manager).all()]
    cities = [row[0] for row in db.session.query(RegisterRequest.city).filter(
        RegisterRequest.city.isnot(None), RegisterRequest.city != ""
    ).distinct().order_by(RegisterRequest.city).all()]
    return render_template(
        "requests/search_export.html",
        requests=pagination.items,
        pagination=pagination,
        search=search,
        status_filter=status_filter,
        selected_install_types=selected_install_types,
        selected_printers=selected_printers,
        manager_filter=manager_filter,
        city_filter=city_filter,
        created_from=created_from,
        created_to=created_to,
        statuses=statuses,
        install_types=install_types,
        printers=printers,
        managers=managers,
        cities=cities,
    )


@requests_bp.post("/requests/lookup")
@login_required
def lookup():
    if not can_register(g.user):
        return jsonify({"ok": False, "message": "NÃ£o tem permissÃµes para criar pedidos."}), 403
    account = request.form.get("account", "").strip()
    if not ACCOUNT_RE.match(account):
        return (
            jsonify(
                {
                    "ok": False,
                    "message": "A conta deve ter exatamente 8 dígitos numéricos.",
                }
            ),
            400,
        )
    if RegisterRequest.query.filter_by(account=account).first():
        return (
            jsonify({"ok": False, "message": "Conta já instalada", "duplicate": True}),
            409,
        )
    data = lookup_account(account)
    if not data:
        return jsonify({"ok": False, "message": "Conta não encontrada no AS400."}), 404
    return jsonify({"ok": True, "data": data})


@requests_bp.post("/requests/associated-accounts/lookup")
@login_required
def lookup_associated():
    if not can_register(g.user):
        return jsonify({"ok": False, "message": "Sem permissões."}), 403
    prefix = request.form.get("account_prefix", "").strip()
    if not re.fullmatch(r"\d{6}", prefix):
        return jsonify({"ok": False, "message": "Introduza uma conta com 6 dígitos."}), 400
    try:
        rows = lookup_associated_accounts(prefix)
    except Exception:
        current_app.logger.exception("AS400 associated account lookup failed")
        return jsonify({"ok": False, "message": "Falha na consulta ao AS400."}), 502
    current_request_id = request.form.get("request_id", type=int)
    if current_request_id and (
        not can_administer(g.user)
        or not RegisterRequest.query.filter_by(id=current_request_id).first()
    ):
        current_request_id = None
    try:
        claims = associated_account_claims(
            [str(row.get("BICCPTCLI", "")) for row in rows],
            exclude_request_id=current_request_id,
        )
    except Exception:
        # Keep AS400 lookup usable even if ownership metadata cannot be read.
        current_app.logger.exception("Failed to load associated-account ownership metadata")
        db.session.rollback()
        claims = {}
    for row in rows:
        row["associated_request"] = claims.get(str(row.get("BICCPTCLI", "")))
    return jsonify({"ok": True, "rows": rows})


@requests_bp.route("/requests/new", methods=["GET", "POST"])
@login_required
def create_request():
    if not can_register(g.user):
        flash("NÃ£o tem permissÃµes para criar pedidos.", "danger")
        return redirect(url_for("requests.index"))
    catalogs = get_catalogs()
    if request.method == "POST":
        account = request.form.get("account", "").strip()
        if not ACCOUNT_RE.match(account):
            flash(
                "A conta deve ter exatamente 8 dígitos numéricos. Nenhuma consulta ao AS400 foi efetuada.",
                "danger",
            )
            return render_template(
                "requests/form.html",
                mode="create",
                req=None,
                form_data=request.form,
                **catalogs,
            )
        if RegisterRequest.query.filter_by(account=account).first():
            flash("Conta já instalada", "warning")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )

        installation_type = InstallationType.query.get(
            request.form.get("installation_type_id")
        )
        if not installation_type:
            flash("Selecione o tipo de instalação/impressora.", "danger")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )

        manager = AccountManager.query.get(request.form.get("account_manager_id"))
        if not manager or not manager.active:
            flash("Não selecionou o Gestor de Conta.", "danger")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )

        account_assist = selected_account_assistants(manager)
        if not account_assist:
            flash("Selecione pelo menos um assistente comercial associado ao gestor de conta.", "danger")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )

        tech = selected_tech(request.form.get("account_it_id"))
        if not tech:
            flash("Não preencheu o campo Gestor IT Instalação.", "danger")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )

        required = {
            "phn": "Não preencheu o Campo do Telefone.",
            "contact": "Não preencheu o Campo do Contacto.",
            "envios_dia": "Não preencheu o número de envios diários.",
        }
        for field, message in required.items():
            if not request.form.get(field, "").strip():
                flash(message, "danger")
                return render_template(
                    "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
                )

        selected_accounts = list(dict.fromkeys(
            value.strip() for value in request.form.getlist("associated_accounts")
            if ASSOCIATED_ACCOUNT_RE.fullmatch(value.strip())
        ))
        claims = associated_account_claims(selected_accounts)
        if claims:
            account, owner = next(iter(claims.items()))
            flash(
                f"A conta associada {account} já pertence ao pedido da conta "
                f"{owner['account']} (criado por {owner['createdby']} em {owner['creation']}).",
                "danger",
            )
            return render_template(
                "requests/form.html", mode="create", req=None,
                form_data=request.form, **catalogs
            )

        req = RegisterRequest(
            docuid=uuid.uuid4().hex,
            qty=request.form.get("qty", "1"),
            createdby=g.user.username,
            install_date=(
                date.today()
                if installation_type.printer_initial_status == STATUS_INSTALLED
                and not installation_type.requires_validation
                else None
            ),
            date_schedule=parse_date(request.form.get("date_schedule")),
            time_schedule=parse_time(request.form.get("time_schedule")),
            status=installation_type.printer_initial_status,
            install_type=installation_type.installation_type,
            account=account,
            ccc=empty_to_none(request.form.get("ccc", "")),
            name=upper(request.form.get("name", "")),
            address1=upper(request.form.get("address1", "")),
            address2=upper(request.form.get("address2", "")),
            zip=empty_to_none(request.form.get("zip", "")),
            city=upper(request.form.get("city", "")),
            no_values_from_odbc=empty_to_none(
                request.form.get("no_values_from_odbc", "ODBC")
            ),
            phn=request.form.get("phn", "").strip(),
            contact=proper(request.form.get("contact", "")),
            email=lower(request.form.get("email", "")),
            gps_n=empty_to_none(request.form.get("gps_n", "")),
            gps_n_1=empty_to_none(request.form.get("gps_n_1", "")),
            account_manager=manager.account_manager,
            account_manager_email=manager.account_manager_email,
            account_assist=account_assist,
            account_dir_reg=manager.account_manager_dir_reg_email,
            printer_requested=installation_type.printer_type,
            printer_install_type=installation_type.installation_type,
            envios_dia=request.form.get("envios_dia", "").strip(),
            printer_requested_qty=request.form.get("printer_requested_qty", "1"),
            account_it=tech.tech_user_name,
            account_it_email=tech.tech_user_email,
            account_it_support=empty_to_none(
                request.form.get("account_it_support", "A preencher pelo DSI")
            ),
            printer_1=empty_to_none(request.form.get("printer_1", "")),
            usb_cable_1=empty_to_none(request.form.get("usb_cable_1", "9 Pin Cable")),
            adapt_925_1=request.form.get("adapt_925_1", "NO"),
            key_1=empty_to_none(request.form.get("key_1", "")),
            obs_migracao=proper(request.form.get("obs_migracao", "")),
            normalizada_1=request.form.get("normalizada_1", "NÃO"),
            db_ok_1=empty_to_none(request.form.get("db_ok_1", "")),
            db_nok_1=empty_to_none(request.form.get("db_nok_1", "")),
            obs_normalizada_1=proper(request.form.get("obs_normalizada_1", "")),
            requires_printer_validation=installation_type.requires_validation,
        )

        try:
            db.session.add(req)
            save_associated_accounts(req.docuid, selected_accounts, associated_row_payload())
            if req.requires_printer_validation:
                set_request_status(req, STATUS_AWAITING_PRINTER_VALIDATION)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Conta já instalada", "warning")
            return render_template(
                "requests/form.html", mode="create", req=None, form_data=request.form, **catalogs
            )
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Failed to save new request with associated accounts")
            flash("Não foi possível guardar o pedido e as contas associadas.", "danger")
            return render_template(
                "requests/form.html", mode="create", req=None,
                form_data=request.form, **catalogs
            )

        record_url = url_for("requests.view_request", request_id=req.id, _external=True)
        try:
            if req.requires_printer_validation:
                email_sent = send_mail(
                    [printer_validation_recipient(req)],
                    f"JOLIE: Validação de impressora pendente - Conta {req.account}",
                    "Foi criado um pedido de instalação que necessita de validação.\n\n"
                    f"Conta: {req.account}\n"
                    f"Cliente: {req.name}\n"
                    f"Gestor de Conta: {req.account_manager_email}\n\n"
                    f"Validar aqui:\n{record_url}",
                    cc_addresses=[req.account_assist],
                )
            else:
                email_sent = send_mail(
                    [req.account_it_email],
                    f"JOLIE: Novo pedido de instalação - Conta {req.account}",
                    f"Foi criado um novo pedido de instalação para a conta {req.account}.\n\nAbrir pedido:\n{record_url}",
                )
        except Exception:
            current_app.logger.exception(
                "Failed to send creation email for request %s", req.id
            )
            email_sent = False
        if req.requires_printer_validation and email_sent:
            flash("Pedido gravado com sucesso. Email para validação da impressora enviado.", "success")
        elif req.requires_printer_validation:
            flash("Pedido gravado, mas o email de validação da impressora não foi enviado.", "warning")
        elif email_sent:
            flash("Pedido gravado com sucesso. Email enviado ao técnico IT.", "success")
        else:
            flash("Pedido gravado, mas o email ao técnico IT não foi enviado.", "warning")
        return redirect(url_for("requests.view_request", request_id=req.id))
    return render_template("requests/form.html", mode="create", req=None, **catalogs)


@requests_bp.route("/requests/<int:request_id>", methods=["GET", "POST"])
@login_required
def view_request(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    catalogs = get_catalogs()
    associated_accounts = AssociatedAccount.query.filter_by(docuid=req.docuid).order_by(AssociatedAccount.BICCPTCLI).all()
    associated_claims = associated_account_claims(
        [row.BICCPTCLI for row in associated_accounts], exclude_request_id=req.id
    )
    if request.method == "POST":
        status_can_be_changed = can_administer(g.user) and not record_is_locked(req, g.user)
        if status_can_be_changed:
            previous_status = req.status

            manager_id = request.form.get("account_manager_id", "")
            tech_id = request.form.get("account_it_id", "")
            installation_type_id = request.form.get("installation_type_id", "")
            keep_current_manager = manager_id == "__current__"
            keep_current_tech = tech_id == "__current__"
            keep_current_installation = installation_type_id == "__current__"
            manager = (
                AccountManager.query.filter_by(id=manager_id, active=True).first()
                if not keep_current_manager
                else None
            )
            tech = selected_tech(tech_id) if not keep_current_tech else None
            installation_type = (
                InstallationType.query.get(installation_type_id)
                if not keep_current_installation
                else None
            )
            contact = request.form.get("contact", "").strip()
            phn = request.form.get("phn", "").strip()
            email = request.form.get("email", "").strip().lower()
            quantity = request.form.get("printer_requested_qty", "").strip()
            envios_dia = request.form.get("envios_dia", req.envios_dia or "").strip()

            if not keep_current_manager and not manager:
                flash("Selecione um gestor de conta ativo.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            account_assist = selected_account_assistants(manager, req)
            if not account_assist:
                flash("Selecione pelo menos um assistente comercial associado ao gestor de conta.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if not keep_current_tech and not tech:
                flash("Selecione um técnico IT.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if not keep_current_installation and not installation_type:
                flash("Selecione o tipo de instalação e impressora.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if not all((contact, phn)):
                flash("Contacto e telefone são obrigatórios.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if len(contact) > 160 or len(phn) > 80 or len(email) > 255:
                flash("Um ou mais campos de contacto excedem o tamanho permitido.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if len(envios_dia) > 60:
                flash("O campo volumes por dia excede o tamanho permitido.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if email and "@" not in email:
                flash("Indique um endereço de email válido.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
            if quantity not in get_catalogs()["quantities"] and quantity != str(req.printer_requested_qty):
                flash("Selecione uma quantidade entre 1 e 20.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))

            selected_accounts = list(dict.fromkeys(
                value.strip() for value in request.form.getlist("keep_accounts")
                if ASSOCIATED_ACCOUNT_RE.fullmatch(value.strip())
            ))
            posted_rows = associated_row_payload()
            selected_accounts.extend(
                account for account in posted_rows if account not in selected_accounts
            )
            selected_accounts = list(dict.fromkeys(selected_accounts))
            existing_rows = {
                row.BICCPTCLI: {field: getattr(row, field) for field in ASSOCIATED_FIELDS}
                for row in AssociatedAccount.query.filter_by(docuid=req.docuid).all()
            }
            existing_accounts = set(existing_rows)
            claims = {
                account: owner
                for account, owner in associated_account_claims(
                    selected_accounts, exclude_request_id=req.id
                ).items()
                if account not in existing_accounts
            }
            if claims:
                account, owner = next(iter(claims.items()))
                flash(
                    f"A conta associada {account} já pertence ao pedido da conta "
                    f"{owner['account']} (criado por {owner['createdby']} em {owner['creation']}).",
                    "danger",
                )
                return redirect(url_for("requests.view_request", request_id=req.id))

            if manager:
                apply_account_manager(req, manager)
            req.account_assist = account_assist
            if tech:
                req.account_it = tech.tech_user_name
                req.account_it_email = tech.tech_user_email

            new_status = request.form.get("status", req.status).strip()
            if new_status and can_change_request_status(g.user, req):
                set_request_status(req, new_status)
            printer_changed = bool(
                installation_type
                and (
                    installation_type.installation_type != req.install_type
                    or installation_type.printer_type != req.printer_requested
                    or installation_type.requires_validation != req.requires_printer_validation
                )
            )
            if printer_changed:
                req.install_type = installation_type.installation_type
                req.printer_install_type = installation_type.installation_type
                req.printer_requested = installation_type.printer_type
                req.requires_printer_validation = installation_type.requires_validation
                req.is_printer_validated = None
                req.printer_validation_changed_by = None
                req.printer_validation_changed_at = None
                if installation_type.requires_validation:
                    set_request_status(req, STATUS_AWAITING_PRINTER_VALIDATION)
                elif req.status in (
                    STATUS_AWAITING_PRINTER_VALIDATION,
                    STATUS_PRINTER_VALIDATED,
                    STATUS_PRINTER_NOT_VALIDATED,
                ):
                    set_request_status(req, installation_type.printer_initial_status)

            req.contact = contact
            req.phn = phn
            req.email = email or None
            req.printer_requested_qty = quantity
            req.envios_dia = envios_dia or req.envios_dia or ""
            if req.status == STATUS_INSTALLED and previous_status != STATUS_INSTALLED:
                req.install_date = date.today()
            elif g.user.is_master_admin:
                req.install_date = parse_date(request.form.get("install_date"))
            req.date_schedule = parse_date(request.form.get("date_schedule"))
            req.time_schedule = parse_time(request.form.get("time_schedule"))
            req.account_it_support = empty_to_none(
                request.form.get("account_it_support", req.account_it_support or "")
            )
            req.printer_1 = empty_to_none(
                request.form.get("printer_1", req.printer_1 or "")
            )
            req.usb_cable_1 = empty_to_none(
                request.form.get("usb_cable_1", req.usb_cable_1 or "")
            )
            req.adapt_925_1 = request.form.get("adapt_925_1", req.adapt_925_1 or "NO")
            req.key_1 = empty_to_none(request.form.get("key_1", req.key_1 or ""))
            req.db_ok_1 = empty_to_none(request.form.get("db_ok_1", req.db_ok_1 or ""))
            req.db_nok_1 = empty_to_none(
                request.form.get("db_nok_1", req.db_nok_1 or "")
            )

            validation_decision = request.form.get("is_printer_validated")
            validation_changed = False
            if not printer_changed and validation_decision is not None:
                validation_decision = validation_decision.strip()
                if validation_decision == "" and req.is_printer_validated and g.user.is_master_admin:
                    req.is_printer_validated = None
                    req.printer_validation_changed_by = None
                    req.printer_validation_changed_at = None
                    set_request_status(req, STATUS_AWAITING_PRINTER_VALIDATION)
                    validation_changed = True
                elif validation_decision in ("validated", "not_validated") and validation_decision != req.is_printer_validated:
                    req.is_printer_validated = validation_decision
                    req.printer_validation_changed_by = g.user.username
                    req.printer_validation_changed_at = datetime.utcnow()
                    set_request_status(
                        req,
                        STATUS_PRINTER_VALIDATED if validation_decision == "validated" else STATUS_PRINTER_NOT_VALIDATED,
                    )
                    validation_changed = True

            try:
                AssociatedAccount.query.filter_by(docuid=req.docuid).delete(
                    synchronize_session=False
                )
                save_associated_accounts(req.docuid, selected_accounts, posted_rows, existing_rows)
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "Failed to update request %s and associated accounts", req.id
                )
                flash("Não foi possível guardar as alterações do pedido.", "danger")
                return redirect(url_for("requests.view_request", request_id=req.id))
        db.session.commit()
        record_url = url_for("requests.view_request", request_id=req.id, _external=True)
        if status_can_be_changed and previous_status != req.status and req.status in (STATUS_INSTALLED, STATUS_NOT_INSTALLED):
            status_body = (
                f"O pedido de instalação foi atualizado para {req.status}.\n\n"
                f"Conta: {req.account}\n"
                f"Cliente: {req.name}\n"
                f"Morada: {', '.join(filter(None, [req.address1, req.address2, req.zip, req.city]))}\n"
                f"Contacto: {req.contact}\n"
                f"Telefone: {req.phn}\n"
                f"Gestor de Conta: {req.account_manager}\n"
                f"Email do gestor: {req.account_manager_email}\n"
                f"Assistente de conta: {req.account_assist}\n"
                f"Técnico IT: {req.account_it}\n"
                f"Impressora: {req.printer_requested}\n"
                f"Quantidade: {req.printer_requested_qty}\n\n"
                f"Abrir pedido:\n{record_url}"
            )
            try:
                sent = send_mail(
                    [req.account_manager_email, req.account_assist],
                    f"Pedido JOLIE {req.status} - Conta {req.account}",
                    status_body,
                )
            except Exception:
                current_app.logger.exception(
                    "Failed to send %s email for request %s", req.status, req.id
                )
                sent = False
            if sent:
                flash(f"Email de {req.status} enviado ao gestor e assistente de conta.", "success")
            else:
                flash("Pedido atualizado, mas o email não foi enviado.", "warning")
        if status_can_be_changed and printer_changed and installation_type.requires_validation:
            try:
                sent = send_mail(
                    [printer_validation_recipient(req)],
                    f"JOLIE: Validação de impressora pendente - Conta {req.account}",
                    "O pedido de instalação foi alterado e necessita de validação da impressora.\n\n"
                    f"Conta: {req.account}\nCliente: {req.name}\n"
                    f"Gestor de Conta: {req.account_manager_email}\n"
                    f"Impressora: {req.printer_requested}\n\nValidar aqui:\n{record_url}",
                    cc_addresses=[req.account_assist],
                )
            except Exception:
                current_app.logger.exception(
                    "Failed to send printer validation email for altered request %s", req.id
                )
                sent = False
            flash(
                "Pedido atualizado; email de validação enviado." if sent
                else "Pedido atualizado, mas o email de validação não foi enviado.",
                "success" if sent else "warning",
            )
        if status_can_be_changed and validation_changed:
            if req.is_printer_validated == "validated":
                send_mail(
                    [req.account_it_email],
                    f"JOLIE: Impressora validada - Conta {req.account} - {req.name}",
                    "A impressora foi validada.\n\n"
                    f"Conta: {req.account}\nCliente: {req.name}\n"
                    f"Gestor de Conta: {req.account_manager_email}\n\nAbrir pedido:\n{record_url}",
                    cc_addresses=[req.account_manager_email, req.account_assist],
                )
            elif req.is_printer_validated == "not_validated":
                send_mail(
                    [req.account_it_email, req.account_manager_email, req.account_assist],
                    f"JOLIE: Impressora não validada - Conta {req.account} - {req.name}",
                    "A impressora não foi validada.\n\n"
                    f"Conta: {req.account}\nCliente: {req.name}\n"
                    f"Gestor de Conta: {req.account_manager_email}\n\nAbrir pedido:\n{record_url}",
                )
            elif req.is_printer_validated is None:
                flash("Validação removida; o pedido voltou a aguardar validação.", "success")
        if status_can_be_changed:
            flash("Alterações guardadas.", "success")
        else:
            flash("Pedido atualizado.", "success")
        return redirect(url_for("requests.view_request", request_id=req.id))
    return render_template(
        "requests/view.html", req=req, associated_accounts=associated_accounts,
        associated_claims=associated_claims,
        can_change_status=can_change_request_status(g.user, req),
        status_locked=request_status_is_locked(req, g.user),
        request_assistants=split_email_addresses(req.account_assist), **catalogs
    )


@requests_bp.post("/requests/<int:request_id>/status")
@login_required
def update_request_status(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not can_change_request_status(g.user, req) or request_status_is_locked(req, g.user):
        abort(403)

    new_status = request.form.get("status", "").strip()
    current_status = InstallStatus.query.filter_by(status=req.status).first()
    active_statuses = {status.status for status in InstallStatus.query.filter_by(active=True).all()}
    if new_status != req.status and new_status not in active_statuses:
        flash("Selecione um status ativo.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if new_status == req.status and not current_status:
        flash("O status atual já não existe na lista de estados.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    previous_status = req.status
    set_request_status(req, new_status)
    if req.status == STATUS_INSTALLED and previous_status != STATUS_INSTALLED:
        req.install_date = date.today()
    db.session.commit()

    if previous_status != req.status and req.status in (STATUS_INSTALLED, STATUS_NOT_INSTALLED):
        record_url = url_for("requests.view_request", request_id=req.id, _external=True)
        status_body = (
            f"O pedido de instalação foi atualizado para {req.status}.\n\n"
            f"Conta: {req.account}\nCliente: {req.name}\n"
            f"Morada: {', '.join(filter(None, [req.address1, req.address2, req.zip, req.city]))}\n"
            f"Contacto: {req.contact}\nTelefone: {req.phn}\n"
            f"Gestor de Conta: {req.account_manager}\nEmail do gestor: {req.account_manager_email}\n"
            f"Assistente de conta: {req.account_assist}\nTécnico IT: {req.account_it}\n"
            f"Impressora: {req.printer_requested}\nQuantidade: {req.printer_requested_qty}\n\n"
            f"Abrir pedido:\n{record_url}"
        )
        try:
            sent = send_mail(
                [req.account_manager_email, req.account_assist],
                f"Pedido JOLIE {req.status} - Conta {req.account}",
                status_body,
            )
        except Exception:
            current_app.logger.exception("Failed to send %s email for request %s", req.status, req.id)
            sent = False
        if sent:
            flash(f"Email de {req.status} enviado ao gestor e assistente de conta.", "success")
        else:
            flash("Estado atualizado, mas o email não foi enviado.", "warning")
    else:
        flash("Estado atualizado.", "success")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/associated-accounts")
@login_required
def update_associated_accounts(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not can_administer(g.user) or record_is_locked(req, g.user):
        flash("Apenas administradores podem editar as contas associadas.", "danger")
        return redirect(url_for("requests.view_request", request_id=request_id))
    selected = list(dict.fromkeys(
        value.strip() for value in request.form.getlist("keep_accounts")
        if ASSOCIATED_ACCOUNT_RE.fullmatch(value.strip())
    ))
    posted_rows = associated_row_payload()
    selected.extend(account for account in posted_rows if account not in selected)
    selected = list(dict.fromkeys(selected))
    existing_accounts = {
        row.BICCPTCLI
        for row in AssociatedAccount.query.filter_by(docuid=req.docuid).all()
    }
    claims = {
        account: owner
        for account, owner in associated_account_claims(
            selected, exclude_request_id=req.id
        ).items()
        if account not in existing_accounts
    }
    if claims:
        account, owner = next(iter(claims.items()))
        flash(
            f"A conta associada {account} já pertence ao pedido da conta "
            f"{owner['account']} (criado por {owner['createdby']} em {owner['creation']}).",
            "danger",
        )
        return redirect(url_for("requests.view_request", request_id=req.id))
    existing_rows = {
        row.BICCPTCLI: {field: getattr(row, field) for field in ASSOCIATED_FIELDS}
        for row in AssociatedAccount.query.filter_by(docuid=req.docuid).all()
    }
    try:
        AssociatedAccount.query.filter_by(docuid=req.docuid).delete(synchronize_session=False)
        save_associated_accounts(req.docuid, selected, posted_rows, existing_rows)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Failed to update associated accounts for request %s", req.id
        )
        flash("Não foi possível guardar as contas associadas.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    flash("Contas associadas atualizadas.", "success")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/details")
@login_required
def update_request_details(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not can_administer(g.user) or record_is_locked(req, g.user):
        flash("Não tem permissões de administrador.", "danger")
        return redirect(url_for("requests.view_request", request_id=request_id))
    manager_id = request.form.get("account_manager_id")
    tech_id = request.form.get("account_it_id")
    installation_type_id = request.form.get("installation_type_id")
    keep_current_manager = manager_id == "__current__"
    keep_current_tech = tech_id == "__current__"
    keep_current_installation = installation_type_id == "__current__"
    manager = AccountManager.query.get(manager_id) if not keep_current_manager else None
    tech = selected_tech(tech_id) if not keep_current_tech else None
    installation_type = (
        InstallationType.query.get(installation_type_id)
        if not keep_current_installation
        else None
    )
    contact = request.form.get("contact", "").strip()
    phn = request.form.get("phn", "").strip()
    email = request.form.get("email", "").strip().lower()
    quantity = request.form.get("printer_requested_qty", "").strip()

    if not keep_current_manager and (not manager or not manager.active):
        flash("Selecione um gestor de conta ativo.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not keep_current_tech and not tech:
        flash("Selecione um técnico IT.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not keep_current_installation and not installation_type:
        flash("Selecione o tipo de instalação e impressora.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not all((contact, phn)):
        flash("Contacto e telefone são obrigatórios.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if len(contact) > 160 or len(phn) > 80 or len(email) > 255:
        flash("Um ou mais campos de contacto excedem o tamanho permitido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if email and "@" not in email:
        flash("Indique um endereço de email válido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if (
        quantity not in get_catalogs()["quantities"]
        and quantity != str(req.printer_requested_qty)
    ):
        flash("Selecione uma quantidade entre 1 e 20.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    if manager:
        apply_account_manager(req, manager)
    if tech:
        req.account_it = tech.tech_user_name
        req.account_it_email = tech.tech_user_email
    if installation_type:
        req.install_type = installation_type.installation_type
        req.printer_install_type = installation_type.installation_type
        req.printer_requested = installation_type.printer_type
    req.printer_requested_qty = quantity
    req.contact = contact
    req.phn = phn
    req.email = email or None
    db.session.commit()
    flash("Dados do pedido atualizados.", "success")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/alter-printer")
@login_required
def alter_request_printer(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not (g.user.can_alter_printer or g.user.is_master_admin) or record_is_locked(req, g.user):
        flash("Não tem permissões para alterar a impressora deste pedido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    manager_id = request.form.get("account_manager_id", "")
    tech_id = request.form.get("account_it_id", "")
    installation_type_id = request.form.get("installation_type_id", "")
    keep_manager = manager_id == "__current__"
    keep_tech = tech_id == "__current__"
    keep_installation_type = installation_type_id == "__current__"
    manager = (
        AccountManager.query.filter_by(id=manager_id, active=True).first()
        if not keep_manager
        else None
    )
    tech = selected_tech(tech_id) if not keep_tech else None
    installation_type = (
        InstallationType.query.get(installation_type_id)
        if not keep_installation_type
        else None
    )
    envios_dia = request.form.get("envios_dia", req.envios_dia or "").strip()
    if not keep_manager and not manager:
        flash("Selecione um gestor de conta ativo.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    account_assist = selected_account_assistants(manager, req)
    if not account_assist:
        flash("Selecione pelo menos um assistente comercial associado ao gestor de conta.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not keep_installation_type and not installation_type:
        flash("Selecione um tipo de instalação e impressora válido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not keep_tech and not tech:
        flash("Selecione um técnico IT válido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if len(envios_dia) > 60:
        flash("O campo volumes por dia excede o tamanho permitido.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    if manager:
        apply_account_manager(req, manager)
    req.account_assist = account_assist
    if tech:
        req.account_it = tech.tech_user_name
        req.account_it_email = tech.tech_user_email
    req.envios_dia = envios_dia or req.envios_dia or ""

    printer_changed = bool(
        installation_type
        and (
            installation_type.installation_type != req.install_type
            or installation_type.printer_type != req.printer_requested
            or installation_type.requires_validation != req.requires_printer_validation
        )
    )
    if printer_changed:
        req.install_type = installation_type.installation_type
        req.printer_install_type = installation_type.installation_type
        req.printer_requested = installation_type.printer_type
        req.requires_printer_validation = installation_type.requires_validation
        req.is_printer_validated = None
        req.printer_validation_changed_by = None
        req.printer_validation_changed_at = None
        if installation_type.requires_validation:
            set_request_status(req, STATUS_AWAITING_PRINTER_VALIDATION)
        elif req.status in (
            STATUS_AWAITING_PRINTER_VALIDATION,
            STATUS_PRINTER_VALIDATED,
            STATUS_PRINTER_NOT_VALIDATED,
        ):
            set_request_status(req, installation_type.printer_initial_status)

    db.session.commit()

    if printer_changed and installation_type.requires_validation:
        record_url = url_for("requests.view_request", request_id=req.id, _external=True)
        try:
            sent = send_mail(
                [printer_validation_recipient(req)],
                f"JOLIE: Validação de impressora pendente - Conta {req.account}",
                "O pedido de instalação foi alterado e necessita de validação da impressora.\n\n"
                f"Conta: {req.account}\n"
                f"Cliente: {req.name}\n"
                f"Gestor de Conta: {req.account_manager_email}\n"
                f"Impressora: {req.printer_requested}\n\n"
                f"Validar aqui:\n{record_url}",
                cc_addresses=[req.account_assist],
            )
        except Exception:
            current_app.logger.exception(
                "Failed to send printer validation email for altered request %s", req.id
            )
            sent = False
        if sent:
            flash("Pedido atualizado; email de validação enviado.", "success")
        else:
            flash("Pedido atualizado, mas o email de validação não foi enviado.", "warning")
    else:
        flash("Gestor, técnico IT e impressora atualizados.", "success")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.route("/validation")
@login_required
def validation_queue():
    rows = (
        RegisterRequest.query.filter(
            RegisterRequest.requires_printer_validation.is_(True),
            RegisterRequest.is_printer_validated.is_(None),
        )
        .order_by(RegisterRequest.creation.desc(), RegisterRequest.id.desc())
        .all()
    )
    return render_template("requests/validation_queue.html", requests=rows)


@requests_bp.route("/requests/<int:request_id>/validate-printer", methods=["POST"])
@login_required
def validate_printer(request_id):
    req = RegisterRequest.query.get_or_404(request_id)

    if req.is_printer_validated and not g.user.is_master_admin:
        flash(
            "A validação da impressora já foi concluída e não pode ser alterada.",
            "warning",
        )
        return redirect(url_for("requests.view_request", request_id=req.id))

    if not (g.user.is_admin or g.user.is_dir_reg or g.user.is_master_admin) or record_is_locked(req, g.user):
        flash("Não tem permissões para alterar a validação de impressora.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    decision = request.form.get("is_printer_validated", "").strip()
    if decision == "":
        if req.is_printer_validated is None:
            flash("A validação da impressora já está pendente.", "info")
            return redirect(url_for("requests.view_request", request_id=req.id))
        if not g.user.is_master_admin:
            flash("Apenas um administrador principal pode remover uma validação concluída.", "danger")
            return redirect(url_for("requests.view_request", request_id=req.id))
        req.is_printer_validated = None
        req.printer_validation_changed_by = None
        req.printer_validation_changed_at = None
        set_request_status(req, STATUS_AWAITING_PRINTER_VALIDATION)
        db.session.commit()
        flash("Validação da impressora removida. O pedido voltou a aguardar validação.", "success")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if decision not in ["validated", "not_validated"]:
        flash("Selecione uma opção de validação.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))

    req.is_printer_validated = decision

    if decision == "validated":
        set_request_status(req, STATUS_PRINTER_VALIDATED)
    elif decision == "not_validated":
        set_request_status(req, STATUS_PRINTER_NOT_VALIDATED)

    req.printer_validation_changed_by = g.user.username
    req.printer_validation_changed_at = datetime.utcnow()
    db.session.commit()

    record_url = url_for("requests.view_request", request_id=req.id, _external=True)
    if decision == "validated":
        try:
            email_sent = send_mail(
                [req.account_it_email],
                f"JOLIE: Impressora validada - Conta {req.account} - {req.name}",
                "A impressora foi validada.\n\n"
                f"Conta: {req.account}\n"
                f"Cliente: {req.name}\n"
                f"Gestor de Conta: {req.account_manager_email}\n\n"
                f"Abrir pedido:\n{record_url}",
                cc_addresses=[req.account_manager_email, req.account_assist],
            )
        except Exception:
            current_app.logger.exception(
                "Failed to send printer validation confirmation for request %s", req.id
            )
            email_sent = False
        if email_sent:
            flash(
                "Impressora validada. Foi enviado um email ao técnico IT para dar seguimento ao pedido.",
                "success",
            )
        else:
            flash(
                "Impressora validada, mas não foi possível enviar o email ao técnico IT para seguimento.",
                "warning",
            )
    else:
        try:
            email_sent = send_mail(
                [req.account_it_email, req.account_manager_email, req.account_assist],
                f"JOLIE: Impressora NÃO validada - Conta {req.account} - {req.name}",
                "A impressora não foi validada.\n\n"
                f"Conta: {req.account}\n"
                f"Cliente: {req.name}\n"
                f"Gestor de Conta: {req.account_manager_email}\n\n"
                f"Abrir pedido:\n{record_url}",
            )
        except Exception:
            current_app.logger.exception(
                "Failed to send printer not-validated notification for request %s", req.id
            )
            email_sent = False
        if email_sent:
            flash(
                "Impressora marcada como não validada. O pedido foi atualizado e o email foi enviado ao técnico IT, gestor e assistente.",
                "warning",
            )
        else:
            flash(
                "Impressora marcada como não validada, mas o email de notificação não foi enviado.",
                "warning",
            )
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/printer-pickup")
@login_required
def request_printer_pickup(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if record_is_locked(req, g.user) and req.status != STATUS_PRINTER_SENT:
        flash("Este pedido está bloqueado.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if not can_register(g.user):
        flash("Sem permissao para solicitar a recolha.", "danger")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if req.status in (STATUS_AWAITING_PRINTER_PICKUP, STATUS_PRINTER_COLLECTED):
        flash("A recolha já foi solicitada ou concluída.", "info")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if req.status not in (STATUS_INSTALLED, STATUS_PRINTER_SENT):
        flash("A recolha só pode ser solicitada para pedidos com estado INSTALADO ou IMPRESSORA ENVIADA.", "warning")
        return redirect(url_for("requests.view_request", request_id=req.id))
    if request.form.get("confirm") != "yes":
        flash("Recolha nao confirmada.", "info")
        return redirect(url_for("requests.view_request", request_id=req.id))

    set_request_status(req, STATUS_AWAITING_PRINTER_PICKUP)
    db.session.commit()
    record_url = url_for("requests.view_request", request_id=req.id, _external=True)

    def row(label, value):
        safe_value = escape(str(value or ""))
        return f"<tr><th style='text-align:left;padding:4px 12px 4px 0'>{escape(label)}</th><td>{safe_value}</td></tr>"

    details = [
        ("Conta", req.account), ("Cliente", req.name),
        ("Morada", " ".join(filter(None, [req.address1, req.address2, req.zip, req.city]))),
        ("Contacto", req.contact), ("Telefone", req.phn), ("Email", req.email),
        ("Gestor", req.account_manager), ("Email do gestor", req.account_manager_email),
        ("Técnico IT", req.account_it), ("Email do técnico IT", req.account_it_email),
        ("Instalação", req.install_type), ("Impressora", req.printer_requested),
        ("Quantidade", req.printer_requested_qty), ("Status", req.status),
        ("Validacao da impressora", req.validation_label()),
        ("Observações", req.obs_migracao),
    ]
    body = (
        "<html><body><h2>JOLIE : Recolha de impressora</h2><table>"
        + "".join(row(k, v) for k, v in details)
        + "</table><p><a href='"
        + escape(record_url, quote=True)
        + "'>Abrir pedido</a></p></body></html>"
    )
    try:
        sent = send_html_mail(
            ["ajuda@dpd.pt"],
            f"JOLIE: Recolha de impressora {req.account} {req.name or ''}".strip(),
            body,
            text_body=f"Recolha de impressora\n\nAbrir pedido: {record_url}",
        )
    except Exception:
        current_app.logger.exception(
            "Failed to send printer pickup email for request %s", req.id
        )
        sent = False
    if sent:
        flash("Pedido de recolha enviado para ajuda@dpd.pt.", "success")
    else:
        flash("Estado atualizado, mas o email nao foi enviado. Pode tentar novamente mais tarde.", "warning")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/printer-collected")
@login_required
def confirm_printer_collected(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not can_administer(g.user) or record_is_locked(req, g.user):
        flash("Apenas administradores podem confirmar a recolha.", "danger")
    elif req.status != STATUS_AWAITING_PRINTER_PICKUP:
        flash("A recolha só pode ser confirmada após o pedido de recolha.", "warning")
    elif request.form.get("confirm") != "yes":
        flash("Recolha nao confirmada.", "info")
    else:
        set_request_status(req, STATUS_PRINTER_COLLECTED)
        db.session.commit()
        flash("Impressora marcada como recolhida.", "success")
    return redirect(url_for("requests.view_request", request_id=req.id))


@requests_bp.post("/requests/<int:request_id>/move-to-history")
@login_required
def move_to_history(request_id):
    req = RegisterRequest.query.get_or_404(request_id)
    if not can_administer(g.user) or req.status not in (
        STATUS_AWAITING_PRINTER_PICKUP,
        STATUS_PRINTER_COLLECTED,
        STATUS_NOT_INSTALLED,
    ):
        flash("Nao foi possivel mover o pedido para o historico.", "danger")
        return redirect(url_for("requests.view_request", request_id=request_id))

    try:
        source_attrs_by_column = {
            prop.columns[0].name: prop.key
            for prop in sqlalchemy_inspect(RegisterRequest).column_attrs
        }
        history = RegisterRequestHistory()
        for prop in sqlalchemy_inspect(RegisterRequestHistory).column_attrs:
            source_attr = source_attrs_by_column[prop.columns[0].name]
            setattr(history, prop.key, getattr(req, source_attr))

        db.session.add(history)
        db.session.flush()
        AssociatedAccount.query.filter_by(docuid=req.docuid).delete(
            synchronize_session=False
        )
        db.session.delete(req)
        db.session.commit()
    except Exception:
        current_app.logger.exception(
            "Failed to move request %s to register_request_his", request_id
        )
        db.session.rollback()
        flash("Nao foi possivel mover o pedido para o historico.", "danger")
        return redirect(url_for("requests.view_request", request_id=request_id))
    flash("Pedido movido para o historico.", "success")
    return redirect(url_for("requests.index"))
