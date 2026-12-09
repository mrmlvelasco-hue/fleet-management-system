"""Users, Roles, Numbering schemes, Approval paths/matrix for React admin."""
from flask import jsonify, request

from app.extensions import db
from app.modules.api.auth import api_auth_required
from app.modules.api.pagination import resolve_page_size
from app.modules.api.routes import bp
from app.modules.auth.service import max_failed_login_attempts


def _bad(message, code=400):
    return jsonify({"error": "bad_request", "message": message}), code


def _not_found(label="Record"):
    return jsonify({"error": "not_found", "message": f"{label} not found."}), 404


def _validation(message, field="_"):
    return jsonify({"error": "validation", "message": message,
                    "fields": {field: message}}), 400


def _conflict(message):
    return jsonify({"error": "conflict", "message": message}), 409



# ── Privilege-escalation guard (v316 security audit, SEC-04) ────────────────
#
# user.update / user.create / role.update are routinely delegated to people
# who are NOT full administrators (an HR or fleet-admin clerk maintaining
# accounts). Before v316 any of them could:
#   * assign themselves -- or anyone -- the system administrator role,
#   * add any permission at all to a role they belong to,
#   * reset the password of a full administrator and sign in as them.
# Each is a complete takeover from a narrow permission.
#
# The rule enforced here is the standard delegation rule: you may hand out
# only what you yourself hold, and you may not manage an account that holds
# more than you do. Holders of a system role (full access by definition)
# are unaffected, so the existing administrator workflow does not change.

def _active_codes(user) -> set:
    return {perm.code
            for role in (user.roles or []) if role.is_active
            for perm in (role.permissions or []) if perm.is_active}


def _holds_system_role(user) -> bool:
    return any(r.is_active and r.is_system_role for r in (user.roles or []))


def _forbidden(message):
    return jsonify({"error": "forbidden", "message": message}), 403


def _guard_role_grant(api_user, role_ids):
    """403 response if `api_user` may not grant these roles, else None."""
    if not role_ids or _holds_system_role(api_user):
        return None
    from app.modules.user_management.models import Role
    try:
        ids = [int(r) for r in role_ids]
    except (TypeError, ValueError):
        return None  # let the service produce its own validation error
    mine = _active_codes(api_user)
    for role in Role.query.filter(Role.id.in_(ids)).all():
        if role.is_system_role:
            return _forbidden(
                f"Only a system administrator can assign the "
                f"'{role.name}' role.")
        extra = {p.code for p in (role.permissions or [])
                 if p.is_active} - mine
        if extra:
            return _forbidden(
                f"You cannot assign the '{role.name}' role: it grants "
                f"permissions you do not hold yourself "
                f"({', '.join(sorted(extra)[:5])}"
                f"{'...' if len(extra) > 5 else ''}).")
    return None


def _guard_permission_grant(api_user, permission_ids):
    """403 response if `api_user` may not put these permissions on a role."""
    if not permission_ids or _holds_system_role(api_user):
        return None
    from app.modules.user_management.models import Permission
    try:
        ids = [int(p) for p in permission_ids]
    except (TypeError, ValueError):
        return None
    codes = {p.code for p in Permission.query.filter(
        Permission.id.in_(ids)).all()}
    extra = codes - _active_codes(api_user)
    if extra:
        return _forbidden(
            "You cannot grant permissions you do not hold yourself "
            f"({', '.join(sorted(extra)[:5])}"
            f"{'...' if len(extra) > 5 else ''}).")
    return None


def _guard_target_user(api_user, target):
    """403 response if `target` holds more than `api_user` does."""
    if target is None or _holds_system_role(api_user):
        return None
    if target.id == api_user.id:
        return None
    if _holds_system_role(target) or not _active_codes(target) <= \
            _active_codes(api_user):
        return _forbidden(
            "You cannot change an account that holds permissions you do "
            "not hold yourself. Ask a system administrator.")
    return None


def _guard_role_target(api_user, role):
    """403 response if `api_user` may not edit this role."""
    if role is None or _holds_system_role(api_user):
        return None
    if role.is_system_role:
        return _forbidden("Only a system administrator can change a "
                          "system role.")
    return None


def _password_policy_error(password, user=None):
    """The configured password policy's message, or None.

    v316 (SEC-12): passwords set through User Maintenance bypassed the
    System Parameter policy entirely (PASSWORD_MIN_LENGTH etc.), so an
    administrator could give an account the password "1". Validated here,
    at the API, rather than inside UserService, so seeding and scripted
    fixtures keep working unchanged."""
    from app.core.security.password_policy import (
        PasswordPolicyError, PasswordPolicyService)
    try:
        PasswordPolicyService().validate_new_password(password, user=user)
    except PasswordPolicyError as exc:
        return str(exc)
    return None

def _log_relationship_change(*, table_name, record_id, old_values, new_values, api_user):
    """Audit many-to-many RBAC changes that ORM model listeners cannot see."""
    if old_values == new_values:
        return
    from app.core.models.audit_log import AuditLog
    from app.extensions import db
    AuditLogRow = AuditLog(
        table_name=table_name,
        record_id=record_id,
        action="UPDATE",
        old_values=old_values,
        new_values=new_values,
        user_id=getattr(api_user, "id", None),
        ip_address=request.remote_addr,
    )
    db.session.add(AuditLogRow)
    db.session.commit()


def _log_role_membership_changes(*, user_id, old_role_ids, new_role_ids, api_user):
    """Write a role-centric audit entry as well as the user-centric one."""
    from app.core.models.audit_log import AuditLog
    from app.extensions import db
    changed = set(old_role_ids) ^ set(new_role_ids)
    if not changed:
        return
    for role_id in sorted(changed):
        was_assigned = role_id in old_role_ids
        is_assigned = role_id in new_role_ids
        db.session.add(AuditLog(
            table_name="role_users", record_id=role_id, action="UPDATE",
            old_values={"user_id": user_id, "assigned": was_assigned},
            new_values={"user_id": user_id, "assigned": is_assigned},
            user_id=getattr(api_user, "id", None),
            ip_address=request.remote_addr,
        ))
    db.session.commit()


# ── Users ───────────────────────────────────────────────────────────────────

def _user_json(u, *, detail=False):
    data = {
        "id": u.id,
        "username": u.username,
        "email": u.email,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "full_name": getattr(u, "full_name", None) or u.username,
        "employee_id": u.employee_id,
        "branch_id": u.branch_id,
        "branch": u.branch.name if getattr(u, "branch", None) else None,
        "department_id": u.department_id,
        "department": (
            u.department.name if getattr(u, "department", None) else None),
        "is_active": bool(u.is_active),
        # The mobile CHANNEL switch -- whether this account may obtain a
        # token from the Android field app. Not a permission: roles
        # still decide what the person may DO once inside, on either
        # channel.
        "mobile_access": bool(getattr(u, "mobile_access", False)),
        "restrict_to_assigned_vehicles": bool(
            getattr(u, "restrict_to_assigned_vehicles", False)),
        "is_superuser": bool(getattr(u, "is_superuser", False)),
        "failed_login_attempts": u.failed_login_attempts or 0,
        "is_lockout_exempt": bool(getattr(u, "is_lockout_exempt", False)),
        "last_login_at": (
            u.last_login_at.isoformat() if u.last_login_at else None),
        "roles": [{"id": r.id, "name": r.name} for r in (u.roles or [])],
    }
    # Company access (2026-12-09): the user form's Company field. One
    # entry per company, as on the dashboard filter; empty = global.
    # Shown on the list too, where the Branch column used to be.
    from app.core.company_resolution import company_display
    from app.modules.master_data.org.models import OrgCompany
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)
    company_ids = UserOrgScopeService().company_access_ids(u)
    data["company_ids"] = company_ids
    data["companies"] = sorted(
        company_display(db.session.get(OrgCompany, cid))
        for cid in company_ids)
    if detail:
        data["role_ids"] = [r.id for r in (u.roles or [])]
    return data


def _apply_company_access(u, p):
    """Write the form's company_ids, when the payload carries them.
    Absent = leave access alone (a PATCH of the email must not widen or
    narrow anyone). Saving it also retires the legacy single Branch: the
    form no longer shows Branch, and company access replaces it."""
    if "company_ids" not in p:
        return None
    from app.modules.user_management.org_scope_service import (
        InvalidScopeError, UserOrgScopeService)
    ids = p.get("company_ids") or []
    if not isinstance(ids, list):
        return _validation("company_ids must be a list.", "company_ids")
    try:
        UserOrgScopeService().set_company_access(u.id, ids)
    except InvalidScopeError as exc:
        return _validation(str(exc), "company_ids")
    if u.branch_id is not None:
        u.branch_id = None
        db.session.commit()
    return None


@bp.route("/admin/users", methods=["GET"])
@api_auth_required("user.view")
def list_users(api_user):
    from app.modules.user_management.models import User
    from sqlalchemy.orm import joinedload
    q = (request.args.get("q") or "").strip().lower()
    include_inactive = (request.args.get("include_inactive") or "1") not in (
        "0", "false", "False")
    query = User.query.options(
        joinedload(User.roles),
        joinedload(User.branch),
        joinedload(User.department),
    )
    if not include_inactive:
        query = query.filter_by(is_active=True)
    rows = query.order_by(User.username).all()
    items = []
    for u in rows:
        if q:
            hay = " ".join(filter(None, [
                u.username, u.email, u.first_name, u.last_name, u.employee_id,
            ])).lower()
            if q not in hay:
                continue
        items.append(_user_json(u))
    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = resolve_page_size(request.args.get("page_size"),
                                      maximum=100)
    except (TypeError, ValueError):
        return _bad("page and page_size must be integers.")
    total = len(items)
    start = (page - 1) * page_size
    return jsonify({
        "items": items[start:start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        # Live threshold (System Parameters: SECURITY/MAX_FAILED_LOGIN_
        # ATTEMPTS), not a hardcoded guess -- the React "Locked" badge
        # used to compare against a literal 5 baked into the frontend,
        # so an administrator changing the parameter would silently
        # stop matching what the UI actually displayed.
        "max_failed_login_attempts": max_failed_login_attempts(),
    })


@bp.route("/admin/users/<int:uid>", methods=["GET"])
@api_auth_required("user.view")
def get_user(api_user, uid):
    from app.modules.user_management.models import User
    from sqlalchemy.orm import joinedload
    u = (User.query.options(
        joinedload(User.roles), joinedload(User.branch),
        joinedload(User.department)).filter_by(id=uid).first())
    if u is None:
        return _not_found("User")
    return jsonify(_user_json(u, detail=True))


@bp.route("/admin/users", methods=["POST"])
@api_auth_required("user.create")
def create_user(api_user):
    from app.modules.user_management.service import UserService
    p = request.get_json(silent=True) or {}
    username = (p.get("username") or "").strip()
    email = (p.get("email") or "").strip()
    password = p.get("password") or ""
    if not username:
        return _validation("username is required.", "username")
    if not email:
        return _validation("email is required.", "email")
    if not password:
        return _validation("password is required.", "password")
    refused = _guard_role_grant(api_user, p.get("role_ids") or [])
    if refused:
        return refused
    policy_error = _password_policy_error(password)
    if policy_error:
        return _validation(policy_error, "password")
    try:
        u = UserService().create_user(
            username=username,
            email=email,
            password=password,
            first_name=(p.get("first_name") or "").strip() or None,
            last_name=(p.get("last_name") or "").strip() or None,
            employee_id=(p.get("employee_id") or "").strip() or None,
            branch_id=p.get("branch_id") or None,
            department_id=p.get("department_id") or None,
            role_ids=p.get("role_ids") or [],
            mobile_access=bool(p.get("mobile_access", False)),
            restrict_to_assigned_vehicles=bool(
                p.get("restrict_to_assigned_vehicles", False)),
        )
    except Exception as e:
        return _conflict(str(e))
    refused = _apply_company_access(u, p)
    if refused:
        db.session.delete(u)
        db.session.commit()
        return refused
    assigned_role_ids = sorted(r.id for r in (u.roles or []))
    if assigned_role_ids:
        _log_relationship_change(
            table_name="user_roles", record_id=u.id,
            old_values={"role_ids": []},
            new_values={"role_ids": assigned_role_ids}, api_user=api_user)
        _log_role_membership_changes(
            user_id=u.id, old_role_ids=[], new_role_ids=assigned_role_ids,
            api_user=api_user)
    return jsonify(_user_json(u, detail=True)), 201


@bp.route("/admin/users/<int:uid>", methods=["PUT", "PATCH"])
@api_auth_required("user.update")
def update_user(api_user, uid):
    from app.modules.user_management.service import UserService
    p = request.get_json(silent=True) or {}
    kwargs = {}
    for k in ("email", "first_name", "last_name", "employee_id"):
        if k in p:
            kwargs[k] = (p[k] or "").strip() or None
    if "branch_id" in p:
        kwargs["branch_id"] = p["branch_id"] or None
    if "department_id" in p:
        kwargs["department_id"] = p["department_id"] or None
    if "password" in p and p["password"]:
        kwargs["password"] = p["password"]
    if "role_ids" in p:
        kwargs["role_ids"] = p["role_ids"] or []
    # Presence-checked, not truthiness-checked. An absent key means "not
    # supplied" and must leave the flag alone -- otherwise editing
    # someone's email would silently cut off their phone. An explicit
    # false must revoke, or the switch only ever turns on.
    if "mobile_access" in p:
        kwargs["mobile_access"] = bool(p["mobile_access"])
    # Presence-checked, not defaulted: a PATCH that omits the key must
    # leave the existing value alone. Defaulting it to False here would
    # silently un-restrict a user every time an admin edited their
    # email.
    if "restrict_to_assigned_vehicles" in p:
        kwargs["restrict_to_assigned_vehicles"] = bool(
            p["restrict_to_assigned_vehicles"])
    from app.modules.user_management.models import User
    existing_user = User.query.filter_by(id=uid).first()
    refused = (_guard_target_user(api_user, existing_user)
               or (_guard_role_grant(api_user, kwargs["role_ids"])
                   if "role_ids" in kwargs else None))
    if refused:
        return refused
    if kwargs.get("password"):
        policy_error = _password_policy_error(kwargs["password"],
                                              existing_user)
        if policy_error:
            return _validation(policy_error, "password")
    old_role_ids = sorted(r.id for r in (existing_user.roles or [])) if existing_user else []
    try:
        u = UserService().update_user(uid, **kwargs)
    except Exception as e:
        return _conflict(str(e))
    if u is None:
        return _not_found("User")
    refused = _apply_company_access(u, p)
    if refused:
        return refused
    new_role_ids = sorted(r.id for r in (u.roles or []))
    _log_relationship_change(
        table_name="user_roles", record_id=u.id,
        old_values={"role_ids": old_role_ids},
        new_values={"role_ids": new_role_ids}, api_user=api_user)
    _log_role_membership_changes(
        user_id=u.id, old_role_ids=old_role_ids,
        new_role_ids=new_role_ids, api_user=api_user)
    return jsonify(_user_json(u, detail=True))


@bp.route("/admin/users/<int:uid>/deactivate", methods=["POST"])
@api_auth_required("user.delete")
def deactivate_user(api_user, uid):
    from app.modules.user_management.models import User
    from app.modules.user_management.service import UserService
    refused = _guard_target_user(api_user, db.session.get(User, uid))
    if refused:
        return refused
    UserService().deactivate_user(uid)
    return jsonify({"ok": True})


@bp.route("/admin/users/<int:uid>/activate", methods=["POST"])
@api_auth_required("user.delete")
def activate_user(api_user, uid):
    """Reinstate a deactivated account (2026-12-09). Deactivation had no
    way back, so the user form's Active switch could only ever turn an
    account off. Same permission and target guard as deactivate."""
    from app.modules.user_management.models import User
    from app.modules.user_management.service import UserService
    target = db.session.get(User, uid)
    if target is None:
        return _not_found("User")
    refused = _guard_target_user(api_user, target)
    if refused:
        return refused
    u = UserService().activate_user(uid)
    return jsonify(_user_json(u))


@bp.route("/admin/users/<int:uid>/unlock", methods=["POST"])
@api_auth_required("user.update")
def unlock_user(api_user, uid):
    from app.modules.user_management.service import UserService
    u = UserService().unlock_user(uid)
    if u is None:
        return _not_found("User")
    return jsonify(_user_json(u))


# ── Roles & Permissions ─────────────────────────────────────────────────────

def _role_json(r, *, detail=False):
    data = {
        "id": r.id,
        "name": r.name,
        "description": r.description,
        "is_system_role": bool(r.is_system_role),
        "is_active": bool(r.is_active),
        "permission_count": len(r.permissions or []),
    }
    if detail:
        data["permissions"] = [
            {"id": p.id, "code": p.code, "module": p.module,
             "action": p.action, "description": p.description}
            for p in (r.permissions or [])
        ]
        data["permission_ids"] = [p.id for p in (r.permissions or [])]
    return data


@bp.route("/admin/roles", methods=["GET"])
@api_auth_required("role.view")
def list_roles(api_user):
    from app.modules.user_management.models import Role
    from sqlalchemy.orm import selectinload
    rows = (Role.query.options(selectinload(Role.permissions))
            .order_by(Role.name).all())
    return jsonify({
        "items": [_role_json(r) for r in rows],
        "total": len(rows),
    })


@bp.route("/admin/roles/<int:rid>/users", methods=["GET"])
@api_auth_required("user.view")
def list_role_users(api_user, rid):
    from app.modules.user_management.models import Role, User, user_roles
    from sqlalchemy.orm import joinedload
    role = Role.query.filter_by(id=rid).first()
    if role is None:
        return _not_found("Role")
    rows = (User.query.join(user_roles, User.id == user_roles.c.user_id)
            .filter(user_roles.c.role_id == rid)
            .options(joinedload(User.branch), joinedload(User.department),
                     joinedload(User.roles))
            .order_by(User.username).all())
    return jsonify({"items": [_user_json(u) for u in rows], "total": len(rows)})


@bp.route("/admin/roles/<int:rid>", methods=["GET"])
@api_auth_required("role.view")
def get_role(api_user, rid):
    from app.modules.user_management.models import Role
    from sqlalchemy.orm import selectinload
    r = (Role.query.options(selectinload(Role.permissions))
         .filter_by(id=rid).first())
    if r is None:
        return _not_found("Role")
    return jsonify(_role_json(r, detail=True))


@bp.route("/admin/roles", methods=["POST"])
@api_auth_required("role.create")
def create_role(api_user):
    from app.modules.user_management.service import RoleService
    p = request.get_json(silent=True) or {}
    name = (p.get("name") or "").strip()
    if not name:
        return _validation("name is required.", "name")
    refused = _guard_permission_grant(api_user, p.get("permission_ids") or [])
    if refused:
        return refused
    try:
        r = RoleService().create_role(
            name=name,
            description=(p.get("description") or "").strip() or None,
            permission_ids=p.get("permission_ids") or [],
        )
    except Exception as e:
        return _conflict(str(e))
    return jsonify(_role_json(r, detail=True)), 201


@bp.route("/admin/roles/<int:rid>", methods=["PUT", "PATCH"])
@api_auth_required("role.update")
def update_role(api_user, rid):
    from app.modules.user_management.service import RoleService
    p = request.get_json(silent=True) or {}
    kwargs = {}
    if "name" in p:
        kwargs["name"] = (p.get("name") or "").strip()
    if "description" in p:
        kwargs["description"] = (p.get("description") or "").strip() or None
    if "permission_ids" in p:
        kwargs["permission_ids"] = p["permission_ids"] or []
    from app.modules.user_management.models import Role
    existing_role = Role.query.filter_by(id=rid).first()
    refused = (_guard_role_target(api_user, existing_role)
               or (_guard_permission_grant(api_user,
                                           kwargs["permission_ids"])
                   if "permission_ids" in kwargs else None))
    if refused:
        return refused
    old_permission_ids = sorted(p.id for p in (existing_role.permissions or [])) if existing_role else []
    try:
        r = RoleService().update_role(rid, **kwargs)
    except Exception as e:
        return _conflict(str(e))
    if r is None:
        return _not_found("Role")
    new_permission_ids = sorted(p.id for p in (r.permissions or []))
    _log_relationship_change(
        table_name="role_permissions", record_id=r.id,
        old_values={"permission_ids": old_permission_ids},
        new_values={"permission_ids": new_permission_ids}, api_user=api_user)
    return jsonify(_role_json(r, detail=True))


@bp.route("/admin/roles/<int:rid>/deactivate", methods=["POST"])
@api_auth_required("role.delete")
def deactivate_role(api_user, rid):
    from app.modules.user_management.service import RoleService, SystemRoleError
    try:
        RoleService().delete_role(rid)
    except SystemRoleError as e:
        return _conflict(str(e))
    return jsonify({"ok": True})


@bp.route("/admin/roles/<int:rid>/activate", methods=["POST"])
@api_auth_required("role.create")
def activate_role(api_user, rid):
    from app.modules.user_management.service import RoleService
    r = RoleService().reactivate_role(rid)
    if r is None:
        return _not_found("Role")
    return jsonify(_role_json(r))


@bp.route("/admin/permissions", methods=["GET"])
@api_auth_required("role.view")
def list_permissions(api_user):
    from app.core.security.registry import sync_permissions
    from app.extensions import db
    from app.modules.user_management.models import Permission
    sync_permissions()
    db.session.commit()
    rows = Permission.query.order_by(
        Permission.module, Permission.code).all()
    items = [{
        "id": p.id,
        "code": p.code,
        "module": p.module,
        "action": p.action,
        "description": p.description,
    } for p in rows]
    modules = sorted({i["module"] for i in items if i["module"]})
    return jsonify({"items": items, "modules": modules, "total": len(items)})


# ── Numbering Schemes ───────────────────────────────────────────────────────

def _scheme_json(s):
    from app.modules.document_config.service import NumberingSchemeService
    preview = NumberingSchemeService.preview(s)
    dt = s.document_type
    return {
        "id": s.id,
        "document_type_id": s.document_type_id,
        "document_type_code": dt.code if dt else None,
        "document_type_name": dt.name if dt else None,
        "prefix": s.prefix,
        "suffix": s.suffix,
        "include_year": bool(s.include_year),
        "include_month": bool(s.include_month),
        "digit_count": s.digit_count,
        "separator": s.separator,
        "reset_policy": s.reset_policy,
        "is_active": bool(s.is_active),
        "preview": preview,
    }


@bp.route("/admin/numbering", methods=["GET"])
@api_auth_required("numbering.view")
def list_numbering(api_user):
    from app.modules.document_config.models import NumberingScheme
    from sqlalchemy.orm import joinedload
    rows = (NumberingScheme.query
            .options(joinedload(NumberingScheme.document_type))
            .order_by(NumberingScheme.id).all())
    return jsonify({
        "items": [_scheme_json(s) for s in rows],
        "total": len(rows),
    })


@bp.route("/admin/numbering/<int:sid>", methods=["PUT", "PATCH"])
@api_auth_required("numbering.update")
def update_numbering(api_user, sid):
    from app.modules.document_config.service import NumberingSchemeService
    from app.modules.document_config.models import NumberingScheme
    from sqlalchemy.orm import joinedload
    p = request.get_json(silent=True) or {}
    allowed = ("prefix", "suffix", "include_year", "include_month",
               "digit_count", "separator", "reset_policy")
    kwargs = {k: p[k] for k in allowed if k in p}
    if "digit_count" in kwargs:
        try:
            kwargs["digit_count"] = int(kwargs["digit_count"])
        except (TypeError, ValueError):
            return _validation("digit_count must be an integer.", "digit_count")
    try:
        NumberingSchemeService().update(sid, **kwargs)
    except Exception as e:
        return _conflict(str(e))
    s = (NumberingScheme.query.options(joinedload(NumberingScheme.document_type))
         .filter_by(id=sid).first())
    if s is None:
        return _not_found("Numbering scheme")
    return jsonify(_scheme_json(s))


# ── Approval Paths ──────────────────────────────────────────────────────────

def _path_json(path, *, detail=False):
    from app.core.approval.engine import approver_label
    levels_in_order = path.levels or []
    data = {
        "id": path.id,
        "name": path.name,
        "description": path.description,
        "is_active": bool(path.is_active),
        "level_count": len(levels_in_order),
        # The routing steps, so a screen listing many paths (or many
        # matrix rows pointing at them) can draw each sequence without
        # one detail request per row. Same labels the approval chain
        # uses -- see approver_label().
        "level_labels": [approver_label(lv) for lv in levels_in_order],
    }
    if detail:
        levels = []
        for lv in (path.levels or []):
            levels.append({
                "id": lv.id,
                "level_number": lv.level_number,
                "approver_type": lv.approver_type,
                "role_id": lv.role_id,
                "role_name": lv.role.name if lv.role else None,
                "user_id": lv.user_id,
                "user_name": (
                    getattr(lv.user, "full_name", None) or
                    (lv.user.username if lv.user else None)),
            })
        data["levels"] = levels
    return data


@bp.route("/admin/approval-paths", methods=["GET"])
@api_auth_required("approvalpath.view")
def list_approval_paths(api_user):
    from app.modules.approval_config.models import ApprovalPath, ApprovalLevel
    from sqlalchemy.orm import selectinload, joinedload
    # Role and user are eager-loaded because every row now renders its
    # approver labels; without this the payload would issue one query
    # per level while building them.
    rows = (ApprovalPath.query
            .options(selectinload(ApprovalPath.levels)
                     .joinedload(ApprovalLevel.role),
                     selectinload(ApprovalPath.levels)
                     .joinedload(ApprovalLevel.user))
            .order_by(ApprovalPath.name).all())
    return jsonify({
        "items": [_path_json(p) for p in rows],
        "total": len(rows),
    })


@bp.route("/admin/approval-paths/<int:pid>", methods=["GET"])
@api_auth_required("approvalpath.view")
def get_approval_path(api_user, pid):
    from app.modules.approval_config.models import ApprovalPath, ApprovalLevel
    from sqlalchemy.orm import selectinload, joinedload
    path = (ApprovalPath.query
            .options(selectinload(ApprovalPath.levels)
                     .joinedload(ApprovalLevel.role),
                     selectinload(ApprovalPath.levels)
                     .joinedload(ApprovalLevel.user))
            .filter_by(id=pid).first())
    if path is None:
        return _not_found("Approval path")
    return jsonify(_path_json(path, detail=True))


@bp.route("/admin/approval-matrix", methods=["GET"])
@api_auth_required("approvalmatrix.view")
def list_approval_matrix(api_user):
    from app.modules.approval_config.models import ApprovalMatrix
    from sqlalchemy.orm import joinedload
    rows = (ApprovalMatrix.query
            .options(joinedload(ApprovalMatrix.document_type),
                     joinedload(ApprovalMatrix.approval_path))
            .order_by(ApprovalMatrix.id).all())
    items = []
    for m in rows:
        items.append({
            "id": m.id,
            "document_type_id": m.document_type_id,
            "document_type_code": (
                m.document_type.code if m.document_type else None),
            "document_type_name": (
                m.document_type.name if m.document_type else None),
            "approval_path_id": m.approval_path_id,
            "approval_path_name": (
                m.approval_path.name if m.approval_path else None),
            "min_amount": float(m.min_amount) if m.min_amount is not None else None,
            "max_amount": float(m.max_amount) if m.max_amount is not None else None,
            "effective_from": (
                m.effective_from.isoformat() if m.effective_from else None),
            "effective_to": (
                m.effective_to.isoformat() if m.effective_to else None),
            "is_active": bool(m.is_active),
        })
    return jsonify({"items": items, "total": len(items)})


@bp.route("/admin/approval-paths", methods=["POST"])
@api_auth_required("approvalpath.create")
def create_approval_path(api_user):
    from app.modules.approval_config.service import ApprovalPathService
    p = request.get_json(silent=True) or {}
    name = (p.get("name") or "").strip()
    if not name:
        return _validation("name is required.", "name")
    levels = p.get("levels") or []
    # Normalize levels payload
    norm = []
    for i, lv in enumerate(levels, start=1):
        norm.append({
            "level_number": int(lv.get("level_number") or i),
            "approver_type": (lv.get("approver_type") or "ROLE").upper(),
            "role_id": lv.get("role_id") or None,
            "user_id": lv.get("user_id") or None,
        })
    try:
        path = ApprovalPathService().create(
            name=name,
            description=(p.get("description") or "").strip() or None,
            levels=norm,
        )
    except Exception as e:
        return _conflict(str(e))
    return jsonify(_path_json(path, detail=True)), 201


@bp.route("/admin/approval-paths/<int:pid>", methods=["PUT", "PATCH"])
@api_auth_required("approvalpath.update")
def update_approval_path(api_user, pid):
    from app.modules.approval_config.service import ApprovalPathService
    p = request.get_json(silent=True) or {}
    kwargs = {}
    if "name" in p:
        kwargs["name"] = (p.get("name") or "").strip()
    if "description" in p:
        kwargs["description"] = (p.get("description") or "").strip() or None
    if "levels" in p:
        norm = []
        for i, lv in enumerate(p.get("levels") or [], start=1):
            norm.append({
                "level_number": int(lv.get("level_number") or i),
                "approver_type": (lv.get("approver_type") or "ROLE").upper(),
                "role_id": lv.get("role_id") or None,
                "user_id": lv.get("user_id") or None,
            })
        kwargs["levels"] = norm
    try:
        path = ApprovalPathService().update(pid, **kwargs)
    except Exception as e:
        return _conflict(str(e))
    if path is None:
        return _not_found("Approval path")
    return jsonify(_path_json(path, detail=True))


@bp.route("/admin/approval-paths/<int:pid>/deactivate", methods=["POST"])
@api_auth_required("approvalpath.delete")
def deactivate_approval_path(api_user, pid):
    from app.modules.approval_config.service import ApprovalPathService
    ApprovalPathService().deactivate(pid)
    return jsonify({"ok": True})


@bp.route("/admin/approval-matrix", methods=["POST"])
@api_auth_required("approvalmatrix.create")
def create_approval_matrix(api_user):
    from app.modules.approval_config.service import ApprovalMatrixService
    p = request.get_json(silent=True) or {}
    if not p.get("document_type_id"):
        return _validation("document_type_id is required.", "document_type_id")
    if not p.get("approval_path_id"):
        return _validation("approval_path_id is required.", "approval_path_id")
    try:
        m = ApprovalMatrixService().create(
            document_type_id=int(p["document_type_id"]),
            approval_path_id=int(p["approval_path_id"]),
            min_amount=p.get("min_amount"),
            max_amount=p.get("max_amount"),
            effective_from=p.get("effective_from") or None,
            effective_to=p.get("effective_to") or None,
        )
    except Exception as e:
        return _conflict(str(e))
    return jsonify({"id": m.id, "ok": True}), 201


@bp.route("/admin/approval-matrix/<int:mid>", methods=["PUT", "PATCH"])
@api_auth_required("approvalmatrix.update")
def update_approval_matrix(api_user, mid):
    from app.modules.approval_config.service import ApprovalMatrixService
    p = request.get_json(silent=True) or {}
    try:
        m = ApprovalMatrixService().update(mid, **{
            k: p[k] for k in (
                "document_type_id", "approval_path_id",
                "min_amount", "max_amount",
                "effective_from", "effective_to",
            ) if k in p
        })
    except Exception as e:
        return _conflict(str(e))
    if m is None:
        return _not_found("Approval matrix")
    return jsonify({"id": m.id, "ok": True})


@bp.route("/admin/approval-matrix/<int:mid>/deactivate", methods=["POST"])
@api_auth_required("approvalmatrix.delete")
def deactivate_approval_matrix(api_user, mid):
    from app.modules.approval_config.service import ApprovalMatrixService
    ApprovalMatrixService().deactivate(mid)
    return jsonify({"ok": True})


def _doctype_json(d):
    return {
        "id": d.id,
        "code": d.code,
        "name": d.name,
        "description": d.description,
        "requires_approval": bool(d.requires_approval),
        "auto_numbering": bool(d.auto_numbering),
        "printable": bool(d.printable),
        "mobile_available": bool(d.mobile_available),
        "attachment_allowed": bool(d.attachment_allowed),
        "is_active": bool(d.is_active),
    }


@bp.route("/admin/document-types", methods=["GET"])
@api_auth_required("doctype.view")
def list_document_types(api_user):
    from app.modules.document_config.models import DocumentType
    rows = DocumentType.query.order_by(DocumentType.code).all()
    return jsonify({
        "items": [_doctype_json(d) for d in rows],
        "total": len(rows),
    })


@bp.route("/admin/document-types/<int:did>", methods=["GET"])
@api_auth_required("doctype.view")
def get_document_type(api_user, did):
    from app.modules.document_config.models import DocumentType
    from app.extensions import db
    d = db.session.get(DocumentType, did)
    if d is None:
        return _not_found("Document type")
    return jsonify(_doctype_json(d))


@bp.route("/admin/document-types", methods=["POST"])
@api_auth_required("doctype.create")
def create_document_type(api_user):
    from app.modules.document_config.service import DocumentTypeService
    p = request.get_json(silent=True) or {}
    code = (p.get("code") or "").strip().upper()
    name = (p.get("name") or "").strip()
    if not code:
        return _validation("code is required.", "code")
    if not name:
        return _validation("name is required.", "name")
    try:
        d = DocumentTypeService().create(
            code=code,
            name=name,
            description=(p.get("description") or "").strip() or None,
            requires_approval=bool(p.get("requires_approval")),
            auto_numbering=bool(p.get("auto_numbering")),
            printable=bool(p.get("printable")),
            mobile_available=bool(p.get("mobile_available")),
            attachment_allowed=bool(p.get("attachment_allowed")),
        )
    except Exception as e:
        return _conflict(str(e))
    return jsonify(_doctype_json(d)), 201


@bp.route("/admin/document-types/<int:did>", methods=["PUT", "PATCH"])
@api_auth_required("doctype.update")
def update_document_type(api_user, did):
    from app.modules.document_config.service import DocumentTypeService
    p = request.get_json(silent=True) or {}
    fields = {}
    for k in ("name", "description"):
        if k in p:
            fields[k] = (p.get(k) or "").strip() or None
    for k in ("requires_approval", "auto_numbering", "printable",
              "mobile_available", "attachment_allowed"):
        if k in p:
            fields[k] = bool(p[k])
    try:
        d = DocumentTypeService().update(did, **fields)
    except Exception as e:
        return _conflict(str(e))
    if d is None:
        return _not_found("Document type")
    return jsonify(_doctype_json(d))


@bp.route("/admin/document-types/<int:did>/deactivate", methods=["POST"])
@api_auth_required("doctype.delete")
def deactivate_document_type(api_user, did):
    from app.modules.document_config.service import DocumentTypeService
    DocumentTypeService().deactivate(did)
    return jsonify({"ok": True})


@bp.route("/admin/numbering", methods=["POST"])
@api_auth_required("numbering.create")
def create_numbering(api_user):
    from app.modules.document_config.service import NumberingSchemeService
    p = request.get_json(silent=True) or {}
    if not p.get("document_type_id"):
        return _validation("document_type_id is required.", "document_type_id")
    try:
        s = NumberingSchemeService().create(
            document_type_id=int(p["document_type_id"]),
            prefix=p.get("prefix") or "",
            suffix=p.get("suffix") or "",
            include_year=bool(p.get("include_year", True)),
            include_month=bool(p.get("include_month", False)),
            digit_count=int(p.get("digit_count") or 6),
            separator=p.get("separator") or "-",
            reset_policy=p.get("reset_policy") or "YEARLY",
        )
    except Exception as e:
        return _conflict(str(e))
    return jsonify(_scheme_json(s)), 201


# ── Organizational scope ─────────────────────────────────────────────
#
# The assignment that actually governs what a user can SEE.
#
# Two different things share the word "branch", and conflating them is
# what produced the client's report that a user "assigned only to East
# Asia Laboratories Inc." still saw every branch:
#
#   users.branch_id  -- a dropdown on the User form. Home branch,
#                       informational, read by nothing that filters.
#   UserOrgScope     -- what UserOrgScopeService.covers() reads.
#
# The scope engine was never broken. It was simply that UserOrgScope
# could only be assigned from a Jinja screen, with no API endpoint and
# so no React equivalent -- an administrator working in React set
# "Branch" on the user, reasonably believed access was restricted, and
# never touched the record the rule reads.

def _scope_json(s):
    from app.core.company_resolution import company_display, company_label
    branch = getattr(s, "branch", None)
    return {
        "id": s.id,
        "scope_type": s.scope_type,
        "branch_id": s.branch_id,
        "branch_name": branch.name if branch else None,
        # A Branch scope reaches its Branch's Company too (2026-12-08):
        # the screen says which, so the admin sees the real reach.
        "branch_company_name": company_label(getattr(branch, "company", None))
        if branch is not None else None,
        "business_unit_id": s.business_unit_id,
        "business_unit_name": (s.business_unit.name
                               if getattr(s, "business_unit", None) else None),
        "company_id": s.company_id,
        # Short names repeat across Regions/Areas ("Excellence" x5):
        # the label carries the Region / Area that tells them apart.
        # A whole-company scope (the user form's Company field) is named
        # as the dashboard names a company; a one-location scope keeps
        # its Region / Area.
        "company_name": (
            (company_display(s.company) if s.scope_type == "ORG_COMPANY_ALL"
             else company_label(s.company))
            if getattr(s, "company", None) else None),
        "region_id": s.region_id,
        "region_name": (s.region.name if getattr(s, "region", None) else None),
        "area_district_id": s.area_district_id,
        "area_district_name": (s.area_district.name
                               if getattr(s, "area_district", None) else None),
    }


@bp.route("/admin/users/<int:uid>/org-scopes", methods=["GET"])
@api_auth_required("user.view")
def user_org_scopes(api_user, uid):
    from app.modules.user_management.models import User
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)

    if db.session.get(User, uid) is None:
        return jsonify({"error": "not_found",
                        "message": "User not found."}), 404
    scopes = UserOrgScopeService().list_for_user(uid)
    return jsonify({
        "items": [_scope_json(s) for s in scopes],
        # Stated explicitly rather than left for the client to infer
        # from an empty list. "No scopes" means GLOBAL ACCESS, not "no
        # access" -- the opposite of what an empty list looks like, and
        # the exact misreading behind the original report.
        "global_access": len(scopes) == 0,
    })


@bp.route("/admin/users/<int:uid>/org-scopes", methods=["POST"])
@api_auth_required("user.update")
def user_org_scope_add(api_user, uid):
    """Grant a scope. Deciding what someone may SEE is a
    user-administration act, so this needs user.update, not user.view."""
    from app.modules.user_management.models import User
    from app.modules.user_management.org_scope_service import (
        InvalidScopeError, UserOrgScopeService)

    if db.session.get(User, uid) is None:
        return jsonify({"error": "not_found",
                        "message": "User not found."}), 404
    p = request.get_json(silent=True) or {}
    try:
        scope = UserOrgScopeService().assign(
            uid, scope_type=(p.get("scope_type") or "").upper(),
            branch_id=p.get("branch_id"),
            business_unit_id=p.get("business_unit_id"),
            company_id=p.get("company_id"),
            region_id=p.get("region_id"),
            area_district_id=p.get("area_district_id"))
    except InvalidScopeError as e:
        return jsonify({"error": "validation_error",
                        "message": str(e)}), 400
    return jsonify(_scope_json(scope)), 201


@bp.route("/admin/users/<int:uid>/org-scopes/<int:sid>", methods=["DELETE"])
@api_auth_required("user.update")
def user_org_scope_remove(api_user, uid, sid):
    """Revoke a scope.

    Removing the LAST one returns the user to global access rather than
    to no access. Surprising, and correct -- it matches the documented
    rule -- so the response says so and the screen can warn.
    """
    from app.modules.user_management.org_scope_service import (
        UserOrgScopeService)

    from app.modules.user_management.models import UserOrgScope
    scope = db.session.get(UserOrgScope, sid)
    # The scope must belong to the user in the URL (v316, SEC-04): the
    # route used to delete scope `sid` whoever it belonged to.
    if scope is None or scope.user_id != uid:
        return jsonify({"error": "not_found",
                        "message": "Scope not found for this user."}), 404
    svc = UserOrgScopeService()
    svc.remove(sid)
    remaining = svc.list_for_user(uid)
    return jsonify({"deleted": True, "id": sid,
                    "global_access": len(remaining) == 0})
