from flask import Blueprint, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from auth import login_required, get_current_user, is_admin_email
from models import db, User, Annotation
from i18n import SUPPORTED_LANGS, LANG_NAMES
from i18n.web import t, apply_lang_cookie
from sqlalchemy.exc import IntegrityError

settings_bp = Blueprint("settings", __name__, url_prefix="/api/settings")


@settings_bp.route("/profile", methods=["GET"])
@login_required
def api_settings_profile():
    """Get current user's profile info."""
    user = get_current_user()
    actual_count = Annotation.query.filter_by(user_id=user.id).count()
    return jsonify({
        "id": user.id,
        "email": user.email,
        "wiki_username": user.wiki_username,
        "wiki_username_provided": user.wiki_username_provided,
        "qualification_passed": user.qualification_passed,
        "qualification_score": user.qualification_score,
        "test_submitted": user.test_submitted,
        "test_approved_by_admin": user.test_approved_by_admin,
        "annotations_count": actual_count,
        "annotation_target": user.annotation_target,
        "language": user.language,
        "email_language": user.email_language,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "last_login": user.last_login.isoformat() if user.last_login else None,
    })


@settings_bp.route("/profile", methods=["PUT"])
@login_required
def api_settings_profile_update():
    """Update user's wiki username."""
    user = get_current_user()
    data = request.get_json() or {}

    wiki_username = data.get("wiki_username", "").strip()
    if wiki_username:
        user.wiki_username = wiki_username
        user.wiki_username_provided = True

    db.session.commit()
    return jsonify({"status": "success"}), 200


@settings_bp.route("/email", methods=["POST"])
@login_required
def api_settings_email():
    """Change user's email address."""
    user = get_current_user()
    data = request.get_json() or {}

    new_email = data.get("new_email", "").strip().lower()
    if not new_email:
        return jsonify({"error": str(t("api.err_email_required"))}), 400

    # Basic email validation
    if "@" not in new_email or "." not in new_email:
        return jsonify({"error": str(t("api.err_email_invalid"))}), 400

    # Check if email already exists (by another user)
    existing_user = User.query.filter_by(email=new_email).first()
    if existing_user and existing_user.id != user.id:
        return jsonify({"error": str(t("api.err_email_in_use"))}), 409

    try:
        user.email = new_email
        # Check if new email is in admin list and update is_admin accordingly
        user.is_admin = is_admin_email(new_email)
        db.session.commit()
        return jsonify({"status": "success"}), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": str(t("api.err_email_in_use"))}), 409


@settings_bp.route("/language", methods=["GET"])
@login_required
def api_settings_language_get():
    """Current language preferences (UI language and email language)."""
    user = get_current_user()
    return jsonify({
        "language": user.language,
        "email_language": user.email_language,
        "supported": [{"code": c, "name": LANG_NAMES[c]} for c in SUPPORTED_LANGS],
    })


@settings_bp.route("/language", methods=["PUT"])
@login_required
def api_settings_language_update():
    """Set UI language and/or email language. Either field may be omitted."""
    user = get_current_user()
    data = request.get_json() or {}

    updates = {}
    for field in ("language", "email_language"):
        if field in data:
            if data[field] not in SUPPORTED_LANGS:
                return jsonify({"error": str(t("settings.lang_err_invalid"))}), 400
            updates[field] = data[field]

    for field, value in updates.items():
        setattr(user, field, value)
    db.session.commit()

    response = jsonify({"status": "success", "language": user.language, "email_language": user.email_language})
    return apply_lang_cookie(response, user.language)


@settings_bp.route("/target", methods=["POST"])
@login_required
def api_settings_target():
    """Set user's annotation target."""
    user = get_current_user()
    data = request.get_json() or {}

    target = data.get("target")
    if target is None:
        return jsonify({"error": str(t("api.err_target_required"))}), 400

    try:
        target = int(target)
        if target < 1:
            return jsonify({"error": str(t("api.err_target_min"))}), 400
    except (ValueError, TypeError):
        return jsonify({"error": str(t("api.err_target_invalid"))}), 400

    user.annotation_target = target
    db.session.commit()
    return jsonify({"status": "success"}), 200
