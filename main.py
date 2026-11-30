import os
from pathlib import Path
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, current_app
from flask_sqlalchemy import SQLAlchemy
from flask_mail import Mail
from flask_migrate import Migrate
from dotenv import load_dotenv
from datetime import datetime, timedelta
import logging
import sys
import time

from models import db, User, Dataset, Pair, Annotation, Claim, Skip, Config, TestSubmission, AuditLog, TestSampleSet, TestSampleSetMembership
from auth import do_login, do_logout, login_required, admin_required, get_current_user, is_admin_email
from data_loader import parse_jsonl_file, seed_default_config
from email_utils import send_confirmation_email
from i18n.web import init_i18n, t, apply_lang_cookie, current_lang
from data_language import content_lang, set_admin_data_lang
from i18n import catalog as _catalog
from scheduler import init_scheduler
import secrets

# Load environment variables
load_dotenv()

app = Flask(__name__)

# Configure Whitenoise for static file serving in production (gunicorn)
from whitenoise import WhiteNoise
app.wsgi_app = WhiteNoise(app.wsgi_app, root=os.path.join(os.path.dirname(__file__), 'static'))


# Database configuration
# Priority: DATABASE_URL env var > DB_PATH env var > local dev default
database_url = os.getenv("DATABASE_URL")
if database_url:
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
else:
    # Fall back to DB_PATH env var (absolute path, e.g. /data/app.db on Railway)
    # or local dev path relative to this file
    db_path = os.getenv("DB_PATH")
    if db_path:
        # Use provided absolute path as-is
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path.replace(chr(92), '/')}"
    else:
        # Default: local dev path (relative to this file)
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "app.db")
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path.replace(chr(92), '/')}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key-change-in-production")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"

# Email configuration
app.config["MAIL_SERVER"] = os.getenv("MAIL_SERVER", "smtp.gmail.com")
app.config["MAIL_PORT"] = int(os.getenv("MAIL_PORT", 587))
app.config["MAIL_USE_TLS"] = os.getenv("MAIL_USE_TLS", "True").lower() == "true"
app.config["MAIL_USERNAME"] = os.getenv("MAIL_USERNAME", "")
app.config["MAIL_PASSWORD"] = os.getenv("MAIL_PASSWORD", "")
# Default to the authenticated account. Most SMTP providers (Gmail included)
# refuse to send as an address you haven't verified, so falling back to
# noreply@wikifactcheck.com produced mail that was rewritten or rejected.
app.config["MAIL_DEFAULT_SENDER"] = (
    os.getenv("MAIL_DEFAULT_SENDER")
    or os.getenv("MAIL_USERNAME")
    or "noreply@wikifactcheck.com"
)
# Socket timeout for SMTP. Without this smtplib blocks forever on a filtered
# port and the sender thread hangs silently.
app.config["MAIL_TIMEOUT"] = int(os.getenv("MAIL_TIMEOUT", 20))
app.config["APP_URL"] = os.getenv("APP_URL", "http://localhost:5000")

mail = Mail(app)

db.init_app(app)
migrate = Migrate(app, db, render_as_batch=True)  # render_as_batch=True required for SQLite ALTER TABLE support

# Verify Flask-Migrate is properly initialized
if 'migrate' not in app.extensions:
    app.logger.warning("Flask-Migrate not found in app.extensions")
else:
    app.logger.info("Flask-Migrate initialized successfully")

# Configure logging (outputs to stdout, Railway captures automatically)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    stream=sys.stdout
)
app.config["DEBUG"] = os.getenv("FLASK_DEBUG", "false").lower() == "true"

# Report SMTP config at boot. Without this, a missing MAIL_USERNAME/MAIL_PASSWORD
# looks identical to a working system until someone checks an inbox.
if app.config["MAIL_USERNAME"] and app.config["MAIL_PASSWORD"]:
    app.logger.info(
        f"SMTP configured: {app.config['MAIL_SERVER']}:{app.config['MAIL_PORT']} "
        f"user={app.config['MAIL_USERNAME']} sender={app.config['MAIL_DEFAULT_SENDER']} "
        f"tls={app.config['MAIL_USE_TLS']}"
    )
else:
    app.logger.error(
        "SMTP NOT CONFIGURED - no email will be delivered. "
        f"MAIL_USERNAME={'set' if app.config['MAIL_USERNAME'] else 'MISSING'}, "
        f"MAIL_PASSWORD={'set' if app.config['MAIL_PASSWORD'] else 'MISSING'}"
    )

# Bilingual UI (English + Arabic). Off by default: the switcher only appears, and Arabic is only
# served, when ARABIC_UI_ENABLED=true. Validates the catalogs and refuses to boot if they disagree.
# Tolerant parsing: Railway values are often pasted with quotes or stray spaces ("true", true ).
app.config["ARABIC_UI_ENABLED"] = os.getenv("ARABIC_UI_ENABLED", "").strip().strip("\"'").strip().lower() in ("true", "1", "yes", "on")
app.logger.info("ARABIC_UI_ENABLED raw=%r -> %s", os.getenv("ARABIC_UI_ENABLED"), app.config["ARABIC_UI_ENABLED"])
init_i18n(app)

# Scheduler configuration (P4: Progress Notifications)
app.config["SCHEDULER_ENABLED"] = os.getenv("SCHEDULER_ENABLED", "true").lower() == "true"
app.config["DIGEST_ENABLED"] = os.getenv("DIGEST_ENABLED", "false").lower() == "true"  # weekly newsletter off by default
app.config["DIGEST_SCHEDULE_DAY"] = int(os.getenv("DIGEST_SCHEDULE_DAY", "0"))  # 0 = Monday
app.config["DIGEST_SCHEDULE_HOUR"] = int(os.getenv("DIGEST_SCHEDULE_HOUR", "9"))  # 9 AM UTC
scheduler = init_scheduler(app)
app.extensions["scheduler"] = scheduler


# CLI Commands

# Verify static files are accessible
@app.before_request
def verify_static_files():
    """Check static files exist and log their status on first request."""
    import os
    if not hasattr(app, '_static_files_checked'):
        static_dir = os.path.join(app.root_path, 'static')
        if not os.path.exists(static_dir):
            app.logger.error(f"CRITICAL: Static directory not found at {static_dir}")
        else:
            css_file = os.path.join(static_dir, 'css', 'style.css')
            js_file = os.path.join(static_dir, 'js', 'annotate.js')
            
            if os.path.exists(css_file):
                size = os.path.getsize(css_file)
                if size == 0:
                    app.logger.error(f"CRITICAL: CSS file is EMPTY at {css_file}")
                else:
                    app.logger.info(f"Static files OK: style.css is {size} bytes")
            else:
                app.logger.error(f"CRITICAL: CSS file not found at {css_file}")
            
            if os.path.exists(js_file):
                size = os.path.getsize(js_file)
                if size == 0:
                    app.logger.error(f"CRITICAL: JS file is EMPTY at {js_file}")
                else:
                    app.logger.info(f"Static files OK: annotate.js is {size} bytes")
            else:
                app.logger.error(f"CRITICAL: JS file not found at {js_file}")
        
        app._static_files_checked = True

@app.cli.command()
def init_db():
    """Initialize the database."""
    db.create_all()
    print("[OK] Database initialized")
    seed_default_config()
    print("[OK] Default config seeded")


@app.cli.command()
def import_jsonl():
    """Import a JSONL file into a new dataset (uses sys.argv for args)."""
    import sys
    if len(sys.argv) < 3:
        print("Usage: flask import-jsonl <path> <dataset_name> [en|ar]")
        return

    jsonl_path = sys.argv[1]
    dataset_name = sys.argv[2]
    language = _catalog.normalize_lang(sys.argv[3]) if len(sys.argv) > 3 else "en"

    path = Path(jsonl_path)
    if not path.exists():
        print(f"[ERROR] File not found: {jsonl_path}")
        return

    dataset = Dataset(name=dataset_name, is_active=True, language=language)
    db.session.add(dataset)
    db.session.commit()
    print(f"[OK] Created dataset: {dataset_name} (ID: {dataset.id})")

    result = parse_jsonl_file(str(path), dataset)
    print(f"[OK] Loaded: {result['loaded']}")
    print(f"[SKIP] Skipped duplicates: {result['skipped_duplicates']}")
    if result["errors"]:
        print(f"[ERROR] Errors: {len(result['errors'])}")
        for error in result["errors"][:5]:  # Show first 5
            print(f"  - {error}")


@app.cli.command()
def send_test_digest():
    """Send test digest email to first confirmed annotator (for testing)."""
    from scheduler import send_weekly_digests_job
    user = User.query.filter(User.is_admin == False, User.email_confirmed == True).first()
    if not user:
        print("[ERROR] No confirmed annotators found")
        return

    try:
        from email_utils import send_weekly_digest_email
        # background=False: a daemon thread would be killed when the CLI exits.
        send_weekly_digest_email(user, app.config["APP_URL"], app=app, background=False)
        print(f"[OK] Test digest sent to {user.email}")
    except Exception as e:
        print(f"[ERROR] Failed to send digest: {str(e)}")


@app.cli.command()
def test_email():
    """Test email configuration and send a test email to admin."""
    print("\n📧 Testing Email Configuration...")
    print(f"  MAIL_SERVER: {app.config.get('MAIL_SERVER')}")
    print(f"  MAIL_PORT: {app.config.get('MAIL_PORT')}")
    print(f"  MAIL_USE_TLS: {app.config.get('MAIL_USE_TLS')}")
    print(f"  MAIL_USERNAME: {'✓ Set' if app.config.get('MAIL_USERNAME') else '✗ Not set'}")
    print(f"  MAIL_PASSWORD: {'✓ Set' if app.config.get('MAIL_PASSWORD') else '✗ Not set'}")
    print(f"  MAIL_DEFAULT_SENDER: {app.config.get('MAIL_DEFAULT_SENDER')}")
    print(f"  APP_URL: {app.config.get('APP_URL')}")

    if not app.config.get('MAIL_USERNAME') or not app.config.get('MAIL_PASSWORD'):
        print("\n❌ Email configuration incomplete. Set MAIL_USERNAME and MAIL_PASSWORD environment variables.")
        return

    print("\n✓ Configuration looks valid. Sending test email...")

    try:
        from email_utils import send_email
        recipient = app.config.get('MAIL_DEFAULT_SENDER', 'noreply@wikifactcheck.com')
        test_html = """
        <h2>✓ WikiFactCheck Email Test</h2>
        <p>If you received this email, the email system is working correctly!</p>
        <p><strong>Sent:</strong> """ + datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S') + """ UTC</p>
        <p style="color: #666; font-size: 0.9em; margin-top: 2em;">
            You can safely delete this test email.
        </p>
        """

        success = send_email(recipient, "✓ WikiFactCheck Email System Test", test_html,
                             app=app, background=False)

        if success:
            print(f"\n✓ Test email sent successfully to {recipient}")
        else:
            print(f"\n❌ Failed to send test email. Check logs for details.")
    except Exception as e:
        print(f"\n❌ Error: {str(e)}")
        app.logger.error(f"Email test failed: {str(e)}", exc_info=True)


# ============================================================================
# HTML Routes
# ============================================================================


@app.route("/")
def index():
    """Home page — landing page if not logged in, dashboard if logged in."""
    user = get_current_user()
    if not user:
        return render_template("landing.html")
    # Check if session has admin token auth (from /admin/login)
    if session.get("admin_authenticated"):
        return redirect(url_for("admin_page"))
    # All logged-in annotators go to dashboard (test is optional, taken when user decides)
    return redirect(url_for("dashboard_page"))


@app.route("/register", methods=["GET", "POST"])
def register_page():
    """Registration page — new users register with email + wiki_username."""
    if get_current_user():
        return redirect(url_for("dashboard_page"))  # Already logged in

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        wiki_username = request.form.get("wiki_username", "").strip()

        # Validation
        if not email or not wiki_username:
            return render_template("register.html", error=t("register.err_required"))

        if "@" not in email or "." not in email:
            return render_template("register.html", error=t("register.err_invalid_email"))

        # Check if email already registered
        existing = User.query.filter_by(email=email).first()
        if existing:
            return render_template("register.html", error=t("register.err_email_exists"))

        # Check if username taken (by confirmed users)
        username_taken = User.query.filter_by(wiki_username=wiki_username, wiki_username_provided=True).first()
        if username_taken:
            return render_template("register.html", error=t("register.err_username_taken"))

        # Reject admin emails
        if is_admin_email(email):
            return render_template("register.html", error=t("register.err_admin"))

        # Create user with confirmation token
        confirmation_token = secrets.token_hex(16)
        expires_at = datetime.utcnow() + timedelta(hours=24)

        user = User(
            email=email,
            wiki_username=wiki_username,
            wiki_username_provided=True,
            confirmation_token=confirmation_token,
            confirmation_token_expires_at=expires_at,
            email_confirmed=False,
            # Accounts created through the Arabic UI default to Arabic UI + Arabic emails.
            language=current_lang(),
            email_language=current_lang(),
        )
        db.session.add(user)
        db.session.commit()

        # Send confirmation email
        send_confirmation_email(user, confirmation_token, app.config["APP_URL"], app=app)

        return render_template("register.html", success=True, email=email)

    return render_template("register.html")


@app.route("/confirm/<token>", methods=["GET", "POST"])
def confirm_email_page(token):
    """Confirm email with token."""
    user = User.query.filter_by(confirmation_token=token).first()

    if not user:
        return render_template("confirm_email.html", error=t("confirm.err_invalid"))

    if user.email_confirmed:
        return render_template("confirm_email.html", message=t("confirm.msg_already"))

    if user.confirmation_token_expired():
        return render_template("confirm_email.html", error=t("confirm.err_expired"))

    if request.method == "POST":
        # Confirm the email
        user.email_confirmed = True
        user.confirmation_token = None
        user.confirmation_token_expires_at = None
        db.session.commit()
        return render_template("confirm_email.html", success=True)

    return render_template("confirm_email.html", token=token)


@app.route("/resend-confirmation", methods=["GET", "POST"])
def resend_confirmation_page():
    """Resend confirmation email to user."""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()

        if not email:
            return render_template("resend_confirmation.html", error=t("resend.err_email_required"))

        user = User.query.filter_by(email=email).first()

        if not user:
            # Security: Don't reveal if email exists
            return render_template("resend_confirmation.html",
                message=t("resend.msg_if_registered"))

        if user.email_confirmed:
            return render_template("resend_confirmation.html",
                message=t("resend.msg_already_confirmed"),
                already_confirmed=True)

        # Generate new confirmation token
        confirmation_token = secrets.token_hex(16)
        expires_at = datetime.utcnow() + timedelta(hours=24)

        user.confirmation_token = confirmation_token
        user.confirmation_token_expires_at = expires_at
        db.session.commit()

        # Send confirmation email
        send_confirmation_email(user, confirmation_token, app.config["APP_URL"], app=app)

        return render_template("resend_confirmation.html",
            message=t("resend.msg_sent"),
            success=True)

    return render_template("resend_confirmation.html")


@app.route("/forgot-username", methods=["GET", "POST"])
def forgot_username_page():
    """Send username reminder to email."""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()

        if not email:
            return render_template("forgot_username.html", error=t("resend.err_email_required"))

        user = User.query.filter_by(email=email).first()

        if not user:
            # Security: Don't reveal if email exists
            return render_template("forgot_username.html",
                message=t("forgot.msg_if_registered"))

        # Send username reminder email in the user's chosen EMAIL language
        from email_utils import send_email
        from email_templates import email_lang, render_username_reminder
        subject, html_content = render_username_reminder(user, app.config["APP_URL"], email_lang(user))
        send_email(user.email, subject, html_content, app=app)

        return render_template("forgot_username.html",
            message=t("forgot.msg_sent"),
            success=True)

    return render_template("forgot_username.html")


@app.route("/login", methods=["GET", "POST"])
def login_page():
    """Login page (annotators only — admins use /admin/login with token)."""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        wiki_username = request.form.get("wiki_username", "").strip()
        if not email:
            return render_template("login.html", error=t("login.err_email_required"))
        if not wiki_username:
            return render_template("login.html", error=t("login.err_username_required"))

        # Reject admin emails from regular login
        if is_admin_email(email):
            return render_template("login.html", error=t("login.err_admin_use_admin_login"))

        # Check if user exists and is confirmed
        user = User.query.filter_by(email=email, wiki_username=wiki_username).first()
        if not user:
            return render_template("login.html", error=t("login.err_not_found"))

        if not user.email_confirmed:
            return render_template("login.html",
                error=t("login.err_not_confirmed"),
                unconfirmed_email=email)

        do_login(email, wiki_username=wiki_username)
        # All logged-in annotators go to dashboard (test is optional). Sync the language cookie
        # to the saved preference so the logged-out pages match after they log out.
        return apply_lang_cookie(redirect(url_for("dashboard_page")), user.language)
    return render_template("login.html")


def _test_edit_context(user):
    """Template context for the qualification test: a participant who already submitted sees their saved
    answers again (and may revise them) until the team decides."""
    if not user.test_submitted:
        return {"edit_mode": False, "prefill": {}}
    submissions = TestSubmission.query.filter_by(user_id=user.id, is_submitted=True).order_by(TestSubmission.created_at.desc()).all()
    latest_batch = submissions[0].submission_batch_id if submissions else None
    return {"edit_mode": True, "prefill": {s.pair_id: s.label for s in submissions if s.submission_batch_id == latest_batch}}


@app.route("/test/post-login")
@login_required
def test_post_login_page():
    """Qualification test page (after login, before test submission).

    This is an alias for /test to provide a consistent experience.
    Uses the same template and logic as the /test route.
    """
    user = get_current_user()
    # If already approved, show banner instead of hiding the page
    if user.test_approved_by_admin:
        return render_template("test_approved.html")

    # Get active test sample set (new versioning system)
    active_set = TestSampleSet.query.filter_by(is_active=True, language=content_lang()).first()
    current_app.logger.info(f"test_post_login_page: checking for active test set...")

    if active_set:
        current_app.logger.info(f"  Found active set: '{active_set.name}' (id={active_set.id})")
        # Use the active test set exclusively
        memberships = TestSampleSetMembership.query.filter_by(test_set_id=active_set.id).all()
        current_app.logger.info(f"  Found {len(memberships)} memberships")

        test_pairs = []
        for i, m in enumerate(memberships):
            if m.pair:
                test_pairs.append(m.pair)
                # Log first sample's fields for debugging
                if i == 0:
                    current_app.logger.info(f"    Sample 1 fields: pair_id={m.pair.pair_id}, has_url={bool(m.pair.citation_source_url)}, url={m.pair.citation_source_url[:50] if m.pair.citation_source_url else 'NULL'}")
            else:
                current_app.logger.warning(f"  Membership {m.id}: pair_id={m.pair_id} but pair is NULL")

        current_app.logger.info(f"  Final result: {len(test_pairs)} pairs available")
    else:
        # No active test set exists
        current_app.logger.warning(f"  No active test set found")
        test_pairs = []

    # Use the same test.html template as /test route for consistency
    return render_template("test.html", test_pairs=test_pairs, **_test_edit_context(user))


@app.route("/test/results")
@login_required
def test_results_page():
    """Show test results (after submission, waiting for admin review)."""
    user = get_current_user()
    # If approved, go to annotation
    if user.test_approved_by_admin:
        return redirect(url_for("annotate_page"))
    # If never submitted, go back to test
    if not user.test_submitted:
        return redirect(url_for("test_post_login_page"))
    return render_template("test_results.html", user=user)


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login_page():
    """Secret token-based admin login."""
    if request.method == "POST":
        token = request.form.get("token", "").strip()
        admin_token = os.getenv("ADMIN_SECRET_TOKEN", "")

        if token and admin_token and token == admin_token:
            # Create/get system admin user for tracking dataset uploads
            admin_user = User.query.filter_by(email="admin@system.internal").first()
            if not admin_user:
                admin_user = User(email="admin@system.internal", is_admin=True)
                db.session.add(admin_user)
                db.session.commit()

            # Log admin login
            AuditLog.record(
                action="admin_login",
                actor_user_id=admin_user.id,
                actor_email=admin_user.email,
                details=request.remote_addr
            )
            db.session.commit()

            # Set session
            session["admin_authenticated"] = True
            session["is_admin"] = True
            session["user_id"] = admin_user.id  # Required for get_current_user()
            return redirect(url_for("admin_page"))
        else:
            return render_template("admin_login.html", error="Invalid token")

    return render_template("admin_login.html")


@app.route("/admin/preview")
@admin_required
def admin_preview():
    """Admin preview of annotation interface (read-only, no qualification required).
    `?lang=ar|en` picks which language's data is previewed (remembered for this admin session)."""
    if request.args.get("lang"):
        set_admin_data_lang(request.args["lang"])
    return render_template("annotate.html", preview_mode=True, preview_data_lang=content_lang())


@app.route("/admin/preview-test")
@admin_required
def admin_preview_test():
    """Admin preview of the active qualification test of one language (`?lang=ar|en`)."""
    if request.args.get("lang"):
        set_admin_data_lang(request.args["lang"])
    active_set = TestSampleSet.query.filter_by(is_active=True, language=content_lang()).first()
    if active_set:
        # Use the active test set exclusively (ignore old is_test_sample=True pairs)
        memberships = TestSampleSetMembership.query.filter_by(test_set_id=active_set.id).all()
        test_pairs = [m.pair for m in memberships]
        current_app.logger.info(f"Admin preview: loading active test set '{active_set.name}' with {len(test_pairs)} samples")
    else:
        # Fallback to old system only if no active test set exists
        test_pairs = Pair.query.filter_by(is_test_sample=True, language=content_lang()).all()
        current_app.logger.info(f"Admin preview: no active test set; using legacy is_test_sample=True system with {len(test_pairs)} samples")

    return render_template("test.html", test_pairs=test_pairs, preview_mode=True, preview_data_lang=content_lang())


@app.route("/logout")
def logout():
    """Logout."""
    do_logout()
    return redirect(url_for("index"))


@app.route("/test")
@login_required
def test_page():
    """Qualification test page."""
    user = get_current_user()
    if user.qualification_passed:
        return redirect(url_for("annotate_page"))

    # Get active test sample set (new versioning system)
    active_set = TestSampleSet.query.filter_by(is_active=True, language=content_lang()).first()
    current_app.logger.info(f"test_page: checking for active test set...")

    if active_set:
        current_app.logger.info(f"  Found active set: '{active_set.name}' (id={active_set.id})")
        # Use the active test set exclusively (ignore old is_test_sample=True pairs)
        memberships = TestSampleSetMembership.query.filter_by(test_set_id=active_set.id).all()
        current_app.logger.info(f"  Found {len(memberships)} memberships")

        test_pairs = []
        for i, m in enumerate(memberships):
            if m.pair:
                test_pairs.append(m.pair)
                current_app.logger.info(f"    [{i+1}] Membership {m.id}: pair_id={m.pair_id}, pair loaded: {m.pair.pair_id if m.pair else 'NULL'}")
            else:
                current_app.logger.warning(f"    [{i+1}] Membership {m.id}: pair_id={m.pair_id} but pair is NULL")

        current_app.logger.info(f"  Final result: {len(test_pairs)} pairs available")
    else:
        # Fallback to old system only if no active test set exists
        current_app.logger.warning(f"  No active test set found. Falling back to legacy is_test_sample=True system")
        test_pairs = Pair.query.filter_by(is_test_sample=True, language=content_lang()).all()
        current_app.logger.info(f"  Legacy system returned {len(test_pairs)} samples")

    return render_template("test.html", test_pairs=test_pairs, **_test_edit_context(user))


@app.route("/annotate")
@login_required
def annotate_page():
    """Annotation interface — full if approved, read-only preview if not."""
    user = get_current_user()
    preview_mode = not user.test_approved_by_admin
    return render_template("annotate.html", preview_mode=preview_mode)


@app.route("/history")
@login_required
def history_page():
    """View and manage past annotations."""
    return render_template("history.html")


@app.route("/dashboard")
@login_required
def dashboard_page():
    """Dashboard — personal stats for annotators. Admins must use /admin instead."""
    user = get_current_user()
    if user.is_admin:
        # Redirect admins to admin panel
        return redirect(url_for("admin_page"))
    else:
        # Personal dashboard for annotators
        return render_template("dashboard_personal.html")


@app.route("/settings")
@login_required
def settings_page():
    """User settings page."""
    return render_template("settings.html")


@app.route("/admin")
@admin_required
def admin_page():
    """Admin control panel."""
    return render_template("admin.html")


# ============================================================================
# API Routes
# ============================================================================


@app.route("/auth/me")
@login_required
def api_auth_me():
    """Get current user info."""
    user = get_current_user()
    return jsonify({
        "id": user.id,
        "email": user.email,
        "is_admin": user.is_admin,
        "qualification_passed": user.qualification_passed,
    })



@app.route("/api/resend-confirmation", methods=["POST"])
def api_resend_confirmation():
    """Resend confirmation email with 60-second rate limiting."""
    from datetime import datetime, timedelta
    import secrets
    
    data = request.get_json() or {}
    email = data.get('email', '').strip().lower()
    
    if not email:
        return jsonify({"success": False, "error": str(t("api.err_email_required"))}), 400

    user = User.query.filter_by(email=email).first()
    if not user:
        return jsonify({"success": False, "error": str(t("api.err_user_not_found"))}), 404

    if user.email_confirmed:
        return jsonify({"success": False, "error": str(t("api.err_already_confirmed"))}), 400

    # Rate limit: check if resend was requested in last 60 seconds
    now = datetime.utcnow()
    if user.last_confirmation_resend_at:
        seconds_since_last = (now - user.last_confirmation_resend_at).total_seconds()
        if seconds_since_last < 60:
            return jsonify({"success": False, "error": str(t("api.err_wait_resend", s=int(60 - seconds_since_last)))}), 429
    
    # Generate new token
    user.confirmation_token = secrets.token_urlsafe(32)
    user.confirmation_token_expires_at = datetime.utcnow() + timedelta(hours=24)
    user.last_confirmation_resend_at = now
    db.session.commit()
    
    # Queue confirmation email
    from email_utils import send_confirmation_email
    send_confirmation_email(user, user.confirmation_token, app.config["APP_URL"], app=app)
    
    return jsonify({"success": True, "message": str(t("api.msg_resent"))}), 200


@app.route("/api/admin/smtp-diagnostic", methods=["GET"])
@admin_required
def api_smtp_diagnostic():
    """Probe SMTP synchronously and report which phase fails.

    Background sends can only report into the logs, which makes a hung or
    rejected connection hard to see. This runs inline and returns the result,
    so the failing phase is visible from the browser. Add ?send=1 to also
    deliver a real test email to MAIL_DEFAULT_SENDER.
    """
    import smtplib, time as _time
    from email_utils import smtp_transport
    from flask_mail import Message

    phases = []

    def record(name, fn):
        started = _time.monotonic()
        try:
            fn()
            phases.append({"phase": name, "ok": True,
                           "seconds": round(_time.monotonic() - started, 2)})
            return True
        except Exception as e:
            phases.append({"phase": name, "ok": False,
                           "seconds": round(_time.monotonic() - started, 2),
                           "error": f"{type(e).__name__}: {e}"})
            return False

    server = app.config["MAIL_SERVER"]
    port = int(app.config["MAIL_PORT"])
    timeout = app.config.get("MAIL_TIMEOUT", 20)
    state = {}

    ok = record("connect", lambda: state.update(
        smtp=smtplib.SMTP(server, port, timeout=timeout)))

    if ok and app.config.get("MAIL_USE_TLS"):
        ok = record("starttls", lambda: state["smtp"].starttls())

    if ok and app.config.get("MAIL_USERNAME"):
        ok = record("login", lambda: state["smtp"].login(
            app.config["MAIL_USERNAME"], app.config["MAIL_PASSWORD"]))

    if state.get("smtp"):
        try:
            state["smtp"].quit()
        except Exception:
            pass

    sent = None
    if ok and request.args.get("send") == "1":
        recipient = app.config.get("MAIL_DEFAULT_SENDER")
        msg = Message(subject="✓ WikiFactCheck SMTP diagnostic",
                      recipients=[recipient],
                      html="<p>SMTP is working. You can delete this.</p>",
                      sender=recipient)
        sent = record("send", lambda: smtp_transport(app, msg))

    return jsonify({
        "target": f"{server}:{port}",
        "timeout_seconds": timeout,
        "use_tls": app.config.get("MAIL_USE_TLS"),
        "username": app.config.get("MAIL_USERNAME"),
        "all_ok": ok and (sent is not False),
        "phases": phases,
    }), 200


REMINDER_JOB_NAME = "verification_reminder_blast"
# Gmail's daily send cap is ~500; refuse a blast that would approach it unless forced.
REMINDER_MAX_RECIPIENTS = 450


def _unverified_users():
    return User.query.filter(User.email_confirmed == False).order_by(User.created_at).all()


@app.route("/api/admin/verification-reminders", methods=["GET"])
@admin_required
def api_verification_reminders_preview():
    """Dry run: who would receive the one-time verification reminder."""
    from models import JobRun

    users = _unverified_users()
    prior = JobRun.query.filter_by(job_name=REMINDER_JOB_NAME).order_by(
        JobRun.claimed_at.desc()).first()

    return jsonify({
        "dry_run": True,
        "unverified_count": len(users),
        "recipients": [
            {"email": u.email,
             "wiki_username": u.wiki_username,
             "is_admin": u.is_admin,
             "registered": u.created_at.isoformat() if u.created_at else None,
             "token_expired": u.confirmation_token_expired()}
            for u in users
        ],
        "already_sent": bool(prior),
        "previous_blast": None if not prior else {
            "status": prior.status,
            "claimed_at": prior.claimed_at.isoformat(),
            "completed_at": prior.completed_at.isoformat() if prior.completed_at else None,
            "detail": prior.detail,
        },
        "to_send": "POST to this URL with ?confirm=SEND",
    }), 200


@app.route("/api/admin/verification-reminders", methods=["POST"])
@admin_required
def api_verification_reminders_send():
    """Send the one-time verification reminder. Requires ?confirm=SEND.

    Guarded by a job_runs claim so it cannot fire twice. Runs on a background
    thread because a paced bulk send would outlive the gunicorn worker timeout.
    """
    import threading
    from sqlalchemy.exc import IntegrityError
    from models import JobRun
    from email_utils import send_verification_reminders

    if request.args.get("confirm") != "SEND":
        return jsonify({"error": "Refusing to send. Add ?confirm=SEND to confirm.",
                        "hint": "GET this URL first to preview recipients."}), 400

    days = int(request.args.get("days", 7))
    pace = float(request.args.get("pace_seconds", 1.0))
    users = _unverified_users()

    if not users:
        return jsonify({"error": "No unverified users to email."}), 400

    if len(users) > REMINDER_MAX_RECIPIENTS and request.args.get("force") != "1":
        return jsonify({
            "error": f"{len(users)} recipients exceeds the {REMINDER_MAX_RECIPIENTS} safety cap "
                     f"(Gmail allows ~500/day). Add &force=1 to override.",
        }), 400

    # One-time claim: a unique (job_name, run_key) makes a second call impossible.
    claim = JobRun(job_name=REMINDER_JOB_NAME, run_key="one-time")
    db.session.add(claim)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "This one-time reminder has already been sent.",
            "hint": "Delete the job_runs row (job_name='verification_reminder_blast') to re-run.",
        }), 409

    claim_id = claim.id
    total = len(users)
    real_app = app  # module-level Flask app; never hand a LocalProxy to a thread

    def blast():
        sent = failed = considered = 0
        aborted = False
        try:
            sent, failed, considered = send_verification_reminders(
                real_app, days=days, pace=pace)
        except Exception as e:
            aborted = True
            real_app.logger.error(f"[{REMINDER_JOB_NAME}] aborted: {e}", exc_info=True)
        with real_app.app_context():
            row = db.session.get(JobRun, claim_id)
            # Status describes the RUN, not individual recipients. Undeliverable
            # addresses (dead domains, typos) are expected and must not make a
            # completed blast look like it never happened -- reading "failed"
            # later would invite a re-run that re-mails everyone who did get it.
            if aborted:
                row.status = "failed"
            elif failed and not sent:
                row.status = "failed"
            elif failed:
                row.status = "partial"
            else:
                row.status = "success"
            row.detail = f"reminders sent {sent}/{considered}, {failed} undeliverable"
            row.completed_at = datetime.utcnow()
            db.session.commit()
            real_app.logger.info(f"[{REMINDER_JOB_NAME}] {row.status}: {row.detail}")

    threading.Thread(target=blast, name="verification-reminder-blast", daemon=True).start()

    return jsonify({
        "started": True,
        "recipients": total,
        "token_validity_days": days,
        "estimated_seconds": int(total * (pace + 2)),
        "check": "GET this URL to see the result once complete.",
    }), 202


# Import blueprint routes
from routes_annotate import annotate_bp
from routes_admin import admin_bp
from routes_dashboard import dashboard_bp
from routes_settings import settings_bp

app.register_blueprint(annotate_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(dashboard_bp)
app.register_blueprint(settings_bp)


# Context processors
@app.context_processor
def inject_current_user():
    """Inject current_user into all templates for nav bar and auth checks."""
    return {"current_user": get_current_user()}


# Error handlers
@app.errorhandler(404)
def not_found(error):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(500)
def internal_error(error):
    app.logger.exception("Unhandled exception")
    db.session.rollback()
    return jsonify({"error": str(t("api.err_server"))}), 500


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True, host="0.0.0.0", port=5000)
