from flask import Blueprint, jsonify, request, send_file, g, current_app
from models import db, Dataset, Pair, Annotation, User, Config, TestSubmission, AuditLog, Claim, Skip, TestSampleSet, TestSampleSetMembership
from auth import admin_required, get_current_user
from data_loader import parse_jsonl_file
from io import StringIO, BytesIO
import json
import csv
from datetime import datetime, timedelta
from sqlalchemy import func, select
import os
import re

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


# ============================================================================
# Dataset Management
# ============================================================================


@admin_bp.route("/dataset/list", methods=["GET"])
@admin_required
def api_dataset_list():
    """List all datasets."""
    datasets = Dataset.query.all()
    return jsonify([
        {
            "id": d.id,
            "name": d.name,
            "description": d.description,
            "citation_type": d.citation_type,
            "language": d.language,
            "is_qualification": Pair.query.filter_by(dataset_id=d.id, is_test_sample=True).count() > 0,
            "is_active": d.is_active,
            "sample_count": d.sample_count,
            "created_at": d.created_at.isoformat() if d.created_at else None,
        }
        for d in datasets
    ])


@admin_bp.route("/dataset/upload", methods=["POST"])
@admin_required
def api_dataset_upload():
    """Upload a JSONL file and create a new dataset."""
    user = g.user  # Injected by @admin_required decorator
    name = request.form.get("name", "").strip()
    citation_type = request.form.get("citation_type", "JOURNAL").upper()
    language = request.form.get("language", "en").strip().lower()
    qualification = request.form.get("purpose", "annotation") == "qualification"
    file = request.files.get("file")

    if not name:
        return jsonify({"error": "Missing dataset name"}), 400
    if not file:
        return jsonify({"error": "Missing file"}), 400
    if citation_type not in ("JOURNAL", "WEB"):
        return jsonify({"error": "Invalid citation_type. Must be JOURNAL or WEB"}), 400
    if language not in ("en", "ar"):
        return jsonify({"error": "Invalid language. Must be en or ar"}), 400

    # Create dataset
    dataset = Dataset(name=name, citation_type=citation_type, language=language,
                      is_active=not qualification,   # qualification data is never served to annotators
                      created_by_user_id=user.id)
    db.session.add(dataset)
    db.session.commit()

    # Parse file
    try:
        file_content = file.read().decode("utf-8")
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False, encoding="utf-8") as tmp:
            tmp.write(file_content)
            tmp_path = tmp.name

        result = parse_jsonl_file(tmp_path, dataset, citation_type=citation_type, qualification=qualification)
        if result["missing_citation_url"]:
            # every pair needs its citation link: reject the whole file instead of loading holes
            raise ValueError(f"{result['missing_citation_url']} record(s) have no valid citation link; nothing was kept. {result['errors'][:3]}")
        if qualification and result["errors"]:
            # a qualification test must load completely or not at all
            raise ValueError(f"Qualification dataset rejected, nothing kept: {result['errors'][:3]}")

        import os
        os.unlink(tmp_path)

        # Log audit entry
        AuditLog.record(
            action="dataset_upload",
            actor_user_id=user.id,
            actor_email=user.email,
            target_type="Dataset",
            target_id=str(dataset.id),
            details=json.dumps({
                "name": name,
                "citation_type": citation_type,
                "language": language,
                "purpose": "qualification" if qualification else "annotation",
                "skipped_qualification_leak": result["skipped_qualification_leak"],
                "loaded": result["loaded"],
                "skipped_duplicates": result["skipped_duplicates"]
            })
        )
        db.session.commit()

        return jsonify({
            "dataset_id": dataset.id,
            "citation_type": citation_type,
            "language": language,
            "purpose": "qualification" if qualification else "annotation",
            "skipped_qualification_leak": result["skipped_qualification_leak"],
            "loaded": result["loaded"],
            "skipped_duplicates": result["skipped_duplicates"],
            "errors": result["errors"][:10],  # Return first 10 errors
        })

    except Exception as e:
        db.session.delete(dataset)
        db.session.commit()
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/dataset/<int:dataset_id>/create-test-set", methods=["POST"])
@admin_required
def api_dataset_create_test_set(dataset_id):
    """Build a qualification test set from a qualification dataset (every pair with its correct_label), optionally activate it."""
    admin = g.user
    dataset = Dataset.query.get(dataset_id)
    if not dataset:
        return jsonify({"error": "Dataset not found"}), 404
    data = request.get_json() or {}
    name = (data.get("name") or "").strip() or f"{dataset.name} (qualification)"
    pairs = Pair.query.filter_by(dataset_id=dataset_id, is_test_sample=True).all()
    if not pairs or any(not p.correct_label for p in pairs):
        return jsonify({"error": "Dataset has no qualification pairs with correct labels"}), 400
    if TestSampleSet.query.filter_by(name=name).first():
        return jsonify({"error": f"Test set '{name}' already exists"}), 400

    test_set = TestSampleSet(name=name, description=f"From dataset '{dataset.name}'", language=dataset.language,
                             sample_count=len(pairs), created_by_user_id=admin.id)
    db.session.add(test_set)
    db.session.flush()
    for p in pairs:
        db.session.add(TestSampleSetMembership(test_set_id=test_set.id, pair_id=p.id, correct_label=p.correct_label))
    activate = bool(data.get("activate", True))
    if activate:
        test_set.activate()
    AuditLog.record(action="test_set_create", actor_user_id=admin.id, actor_email=admin.email, target_type="TestSampleSet",
                    target_id=str(test_set.id),
                    details=json.dumps({"name": name, "count": len(pairs), "language": dataset.language,
                                        "from_dataset": dataset_id, "activated": activate}))
    db.session.commit()
    return jsonify({"status": "created", "test_set_id": test_set.id, "name": name,
                    "sample_count": len(pairs), "language": dataset.language, "is_active": test_set.is_active}), 201


@admin_bp.route("/audit/citations", methods=["GET"])
@admin_required
def api_audit_citations():
    """Data-quality audit: pairs without a citation link / title / source text, per dataset."""
    out = []
    for d in Dataset.query.order_by(Dataset.id).all():
        pairs = Pair.query.filter_by(dataset_id=d.id).all()

        def blank(value):
            return not (value or "").strip()
        no_url = [p for p in pairs if blank(p.citation_source_url)]
        bad_url = [p for p in pairs if not blank(p.citation_source_url) and not re.match(r"https?://", p.citation_source_url.strip())]
        out.append({
            "dataset_id": d.id, "name": d.name, "language": d.language, "pairs": len(pairs),
            "missing_url": len(no_url), "invalid_url": len(bad_url),
            "missing_title": sum(blank(p.citation_title) for p in pairs),
            "missing_source_text": sum(blank(p.citation_raw_text) for p in pairs),
            "missing_url_pair_ids": [p.pair_id for p in no_url[:15]],
        })
    return jsonify(out)


@admin_bp.route("/dataset/<int:dataset_id>", methods=["PUT"])
@admin_required
def api_dataset_update(dataset_id):
    """Update dataset (name, active status)."""
    user = g.user
    dataset = Dataset.query.get(dataset_id)
    if not dataset:
        return jsonify({"error": "Dataset not found"}), 404

    data = request.get_json() or {}
    if "name" in data:
        dataset.name = data["name"]
    if "is_active" in data:
        dataset.is_active = data["is_active"]

    AuditLog.record(
        action="dataset_update",
        actor_user_id=user.id,
        actor_email=user.email,
        target_type="Dataset",
        target_id=str(dataset_id),
        details=json.dumps(data)
    )
    db.session.commit()
    return jsonify({"status": "updated"})


@admin_bp.route("/dataset/<int:dataset_id>", methods=["DELETE"])
@admin_required
def api_dataset_delete(dataset_id):
    """Delete a dataset and all its pairs (with cascading annotations)."""
    user = g.user
    dataset = Dataset.query.get(dataset_id)
    if not dataset:
        return jsonify({"error": "Dataset not found"}), 404

    try:
        # Get all pairs in this dataset for cascading deletion
        pairs = Pair.query.filter_by(dataset_id=dataset_id).all()
        pair_ids = [p.id for p in pairs]
        annotation_count = 0

        # Delete in proper cascade order to avoid foreign key constraints
        # 1. Delete annotations for all pairs in this dataset
        if pair_ids:
            from models import Annotation, Claim, Skip
            annotation_count = Annotation.query.filter(
                Annotation.pair_id.in_(pair_ids)
            ).delete(synchronize_session=False)

            # 2. Delete claims for all pairs in this dataset
            Claim.query.filter(
                Claim.pair_id.in_(pair_ids)
            ).delete(synchronize_session=False)

            # 3. Delete skips for all pairs in this dataset
            Skip.query.filter(
                Skip.pair_id.in_(pair_ids)
            ).delete(synchronize_session=False)

            # 4. Delete test submissions for all pairs in this dataset
            TestSubmission.query.filter(
                TestSubmission.pair_id.in_(pair_ids)
            ).delete(synchronize_session=False)

        # 5. Delete all pairs in this dataset
        Pair.query.filter_by(dataset_id=dataset_id).delete(synchronize_session=False)

        # 6. Finally, delete the dataset
        db.session.delete(dataset)
        db.session.commit()

        # Snapshot dataset info after successful deletion
        AuditLog.record(
            action="dataset_delete",
            actor_user_id=user.id,
            actor_email=user.email,
            target_type="Dataset",
            target_id=str(dataset_id),
            details=json.dumps({
                "name": dataset.name,
                "citation_type": dataset.citation_type,
                "sample_count": dataset.sample_count,
                "annotations_deleted": annotation_count
            })
        )
        db.session.commit()

        return jsonify({
            "status": "deleted",
            "dataset_id": dataset_id,
            "annotations_deleted": annotation_count,
            "pairs_deleted": len(pair_ids)
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Error deleting dataset {dataset_id}")
        return jsonify({"error": f"Failed to delete dataset: {str(e)}"}), 500


# ============================================================================
# Configuration
# ============================================================================


@admin_bp.route("/config", methods=["GET"])
@admin_required
def api_config_get():
    """Get all config values."""
    configs = Config.query.all()
    return jsonify({
        c.key: json.loads(c.value) if c.value and c.value.startswith('{') else c.value
        for c in configs
    })


@admin_bp.route("/config/<key>", methods=["PUT"])
@admin_required
def api_config_set(key):
    """Set a config value."""
    user = g.user
    data = request.get_json() or {}
    value = data.get("value")

    if value is None:
        return jsonify({"error": "Missing value"}), 400

    # Capture old value before update
    old_config = Config.query.filter_by(key=key).first()
    old_value = old_config.value if old_config else None

    Config.set(key, value)

    # Log audit entry
    AuditLog.record(
        action="config_set",
        actor_user_id=user.id,
        actor_email=user.email,
        target_type="Config",
        target_id=key,
        details=json.dumps({
            "old_value": old_value,
            "new_value": str(value)
        })
    )
    db.session.commit()

    return jsonify({"status": "updated", "key": key, "value": value})


# ============================================================================
# Test Sample Management
# ============================================================================


@admin_bp.route("/test/random", methods=["GET"])
@admin_required
def api_test_random():
    """Get random pairs from a dataset for test sample selection."""
    dataset_id = request.args.get("dataset_id", type=int)
    count = request.args.get("count", default=5, type=int)

    if not dataset_id:
        return jsonify({"error": "Missing dataset_id"}), 400

    dataset = Dataset.query.get(dataset_id)
    if not dataset:
        return jsonify({"error": "Dataset not found"}), 404

    import random
    # Get random pairs from dataset (exclude already-marked test samples)
    pairs = Pair.query.filter_by(dataset_id=dataset_id, is_test_sample=False).all()
    if not pairs:
        return jsonify({"error": "No unmarked pairs in dataset"}), 404

    selected = random.sample(pairs, min(count, len(pairs)))
    return jsonify({
        "pairs": [
            {
                "id": p.id,
                "pair_id": p.pair_id,
                "passage_text": p.passage_text,
                "citation_raw_text": p.citation_raw_text,
                "article_title": p.article_title,
            }
            for p in selected
        ]
    })


@admin_bp.route("/test/pair", methods=["GET"])
@admin_required
def api_test_pair():
    """Get a specific pair by pair_id from a dataset for test sample selection."""
    dataset_id = request.args.get("dataset_id", type=int)
    pair_id = request.args.get("pair_id", type=str)

    if not dataset_id or not pair_id:
        return jsonify({"error": "Missing dataset_id or pair_id"}), 400

    pair = Pair.query.filter_by(dataset_id=dataset_id, pair_id=pair_id, is_test_sample=False).first()
    if not pair:
        return jsonify({"error": "Pair not found in dataset"}), 404

    return jsonify({
        "pair": {
            "id": pair.id,
            "pair_id": pair.pair_id,
            "passage_text": pair.passage_text,
            "citation_raw_text": pair.citation_raw_text,
            "article_title": pair.article_title,
        }
    })


@admin_bp.route("/test/mark-samples", methods=["POST"])
@admin_required
def api_test_mark_samples():
    """
    Mark/update individual test samples with correct labels.
    IMPORTANT: Only updates the specified samples, never removes others.
    """
    admin = g.user
    data = request.get_json() or {}
    samples = data.get("samples", [])  # [{pair_id: int, correct_label: str}, ...]
    dataset_id = data.get("dataset_id")
    test_name = data.get("test_name", "qualification_test")

    if not dataset_id:
        return jsonify({"error": "dataset_id required"}), 400

    updated_count = 0
    errors = []

    try:
        for sample in samples:
            pair_id = sample.get("pair_id")
            correct_label = sample.get("correct_label")

            if not pair_id or not correct_label:
                errors.append(f"Sample missing pair_id or correct_label: {sample}")
                continue

            pair = Pair.query.get(pair_id)
            if pair and pair.dataset_id == dataset_id:
                # Only update if it exists and belongs to this dataset
                pair.is_test_sample = True
                pair.correct_label = correct_label
                updated_count += 1
            elif not pair:
                errors.append(f"Pair {pair_id} not found")
            else:
                errors.append(f"Pair {pair_id} belongs to different dataset")

        db.session.commit()

        # Auto-backup after update
        from qualification_test_manager import save_qualification_config
        save_qualification_config(dataset_id, test_name)

        # Log to audit
        AuditLog.record(
            action="test_samples_update",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="Dataset",
            target_id=str(dataset_id),
            details=json.dumps({
                "updated_count": updated_count,
                "test_name": test_name,
                "errors": errors if errors else None
            })
        )
        db.session.commit()

        return jsonify({
            "status": "updated",
            "count": updated_count,
            "errors": errors if errors else None
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error updating test samples")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/test/existing-samples", methods=["GET"])
@admin_required
def api_test_existing_samples():
    """Get existing test samples. If dataset_id provided, get samples from that dataset only. Otherwise get global test."""
    dataset_id = request.args.get("dataset_id", type=int)

    if dataset_id:
        # Get test samples from specific dataset (for editing pairs within that dataset)
        test_pairs = Pair.query.filter_by(
            dataset_id=dataset_id,
            is_test_sample=True
        ).all()
    else:
        # Get ALL test samples globally (current global qualification test)
        test_pairs = Pair.query.filter_by(
            is_test_sample=True
        ).all()

    return jsonify({
        "dataset_id": dataset_id,
        "count": len(test_pairs),
        "samples": [
            {
                "id": p.id,
                "pair_id": p.pair_id,
                "article_title": p.article_title,
                "correct_label": p.correct_label,
                "passage_text": p.passage_text or "",  # Full text
                "dataset_id": p.dataset_id,
            }
            for p in test_pairs
        ]
    })


@admin_bp.route("/test/available-pairs", methods=["GET"])
@admin_required
def api_test_available_pairs():
    """Get all available pairs in a dataset for dropdown selection."""
    dataset_id = request.args.get("dataset_id", type=int)
    search = request.args.get("search", "").lower()
    limit = request.args.get("limit", default=50, type=int)

    if not dataset_id:
        return jsonify({"error": "dataset_id required"}), 400

    query = Pair.query.filter_by(dataset_id=dataset_id)

    if search:
        query = query.filter(Pair.article_title.ilike(f"%{search}%"))

    pairs = query.limit(limit).all()

    return jsonify({
        "dataset_id": dataset_id,
        "count": len(pairs),
        "pairs": [
            {
                "id": p.id,
                "pair_id": p.pair_id,
                "article_title": p.article_title,
                "is_test_sample": p.is_test_sample,
                "correct_label": p.correct_label,
            }
            for p in pairs
        ]
    })


@admin_bp.route("/test/backups", methods=["GET"])
@admin_required
def api_test_backups():
    """List available qualification test configuration backups."""
    from qualification_test_manager import list_qualification_backups
    backups = list_qualification_backups()
    return jsonify({
        "count": len(backups),
        "backups": backups
    })


@admin_bp.route("/test/restore-backup", methods=["POST"])
@admin_required
def api_test_restore_backup():
    """Restore a qualification test configuration from backup."""
    admin = g.user
    data = request.get_json() or {}
    backup_file = data.get("backup_file")

    if not backup_file:
        return jsonify({"error": "backup_file required"}), 400

    try:
        from qualification_test_manager import restore_qualification_config
        restored = restore_qualification_config(backup_file)

        AuditLog.record(
            action="test_samples_restore",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="Backup",
            target_id=backup_file,
            details=json.dumps({"restored_count": restored})
        )
        db.session.commit()

        return jsonify({
            "status": "restored",
            "restored_count": restored,
            "backup_file": backup_file
        })

    except Exception as e:
        current_app.logger.exception("Error restoring qualification backup")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/test/results", methods=["GET"])
@admin_required
def api_test_results():
    """Get test results for all users."""
    users = User.query.filter(User.qualification_score.isnot(None)).all()
    return jsonify([
        {
            "user_id": u.id,
            "email": u.email,
            "score": u.qualification_score,
            "passed": u.qualification_passed,
            "qualification_date": u.qualification_date.isoformat() if u.qualification_date else None,
        }
        for u in users
    ])


@admin_bp.route("/test/<int:user_id>/override", methods=["PUT"])
@admin_required
def api_test_override(user_id):
    """Manually override a user's qualification status."""
    user = User.query.get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json() or {}
    passed = data.get("passed", False)

    user.qualification_passed = passed
    db.session.commit()

    return jsonify({"status": "updated", "user_id": user_id, "passed": passed})


# ============================================================================
# Test Submission Review
# ============================================================================


def get_latest_test_submission_answers(user_id):
    """Get answers from the most recent test submission batch for a user."""
    submissions = TestSubmission.query.filter_by(
        user_id=user_id,
        is_submitted=True
    ).order_by(TestSubmission.created_at.desc()).all()

    if not submissions:
        return None, []

    # Get the most recent batch ID
    latest_batch_id = submissions[0].submission_batch_id
    latest_batch = [s for s in submissions if s.submission_batch_id == latest_batch_id]

    answers = []
    for sub in latest_batch:
        pair = Pair.query.get(sub.pair_id)
        answers.append({
            "pair_id": sub.pair_id,
            "passage_text": pair.passage_text if pair else None,
            "article_title": pair.article_title if pair else None,
            "user_answer": sub.label,
            "correct_answer": pair.correct_label if pair else None,
            "quote": sub.quote,
            "explanation": sub.explanation,
            "is_correct": sub.label == pair.correct_label if pair else False,
        })

    return latest_batch_id, answers


@admin_bp.route("/test/submissions/pending", methods=["GET"])
@admin_required
def api_test_submissions_pending():
    """Get all pending test submissions (submitted but not approved)."""
    users = User.query.filter(
        User.test_submitted == True,
        User.test_approved_by_admin == False
    ).all()

    result = []
    for user in users:
        _, answers = get_latest_test_submission_answers(user.id)

        result.append({
            "user_id": user.id,
            "email": user.email,
            "score": user.qualification_score,
            "submitted_at": user.test_submission_date.isoformat() if user.test_submission_date else None,
            "answers": answers,
        })

    return jsonify(result)


@admin_bp.route("/test/submissions/<int:user_id>/approve", methods=["POST"])
@admin_required
def api_test_submission_approve(user_id):
    """Approve a user's test submission and send approval email."""
    admin = g.user
    user = User.query.get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    if not user.test_submitted:
        return jsonify({"error": "User has not submitted test"}), 400

    user.test_approved_by_admin = True
    user.test_approval_date = datetime.utcnow()

    AuditLog.record(
        action="test_submission_approve",
        actor_user_id=admin.id,
        actor_email=admin.email,
        target_type="User",
        target_id=str(user_id),
        details=json.dumps({
            "email": user.email,
            "score": user.qualification_score
        })
    )
    db.session.commit()

    # Send approval email (async, non-blocking)
    send_approval_email(user)

    return jsonify({
        "status": "approved",
        "user_id": user_id,
        "email": user.email,
    })


@admin_bp.route("/test/submissions/<int:user_id>/reject", methods=["POST"])
@admin_required
def api_test_submission_reject(user_id):
    """Reject a user's test submission and send rejection email."""
    admin = g.user
    user = User.query.get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    if not user.test_submitted:
        return jsonify({"error": "User has not submitted test"}), 400

    data = request.get_json() or {}
    custom_reason = (data.get("reason") or "").strip()  # admin-written; None -> standard reason in the user's language
    reason = custom_reason or "Your test submission was not approved. Please review the instructions and retake the test."

    # Snapshot latest submission answers before deletion
    _, answers = get_latest_test_submission_answers(user_id)

    # Log audit entry (before deletion so we have the data)
    AuditLog.record(
        action="test_submission_reject",
        actor_user_id=admin.id,
        actor_email=admin.email,
        target_type="User",
        target_id=str(user_id),
        details=json.dumps({
            "email": user.email,
            "reason": reason,
            "answers": answers
        })
    )

    # Reset test submission to allow retaking
    TestSubmission.query.filter_by(user_id=user_id).delete()
    user.test_submitted = False
    user.test_submission_date = None
    db.session.commit()

    # Send rejection email (async, non-blocking)
    send_rejection_email(user, custom_reason or None)

    return jsonify({
        "status": "rejected",
        "user_id": user_id,
        "email": user.email,
    })


def send_approval_email(user):
    """Send approval email to user (non-blocking, background thread)."""
    from flask import current_app
    import os
    import threading
    from sendgrid import SendGridAPIClient

    app = current_app._get_current_object()
    config = {
        'api_key': os.getenv('SENDGRID_API_KEY'),
        'from_email': os.getenv('SENDGRID_FROM_EMAIL', 'noreply@wikifactcheck.com'),
        'app_url': app.config.get('APP_URL'),
        'user_email': user.email,
        'cc_admin': os.getenv("MAIL_CC_ADMIN", "").strip()
    }

    # Rendered on the request thread, in the user's chosen EMAIL language (not the admin's UI language).
    from email_templates import email_lang, render_approval
    email_subject, html_content = render_approval(user, config['app_url'], email_lang(user))

    def _send_in_background():
        try:
            with app.app_context():
                sg = SendGridAPIClient(config['api_key'])

                to_list = [{"email": config['user_email']}]
                cc_list = []
                if config['cc_admin']:
                    cc_list.append({"email": config['cc_admin']})

                payload = {
                    "personalizations": [
                        {
                            "to": to_list,
                            "cc": cc_list if cc_list else None,
                            "subject": email_subject
                        }
                    ],
                    "from": {"email": config['from_email']},
                    "content": [
                        {
                            "type": "text/html",
                            "value": html_content
                        }
                    ]
                }

                # Remove None values
                if not payload['personalizations'][0]['cc']:
                    del payload['personalizations'][0]['cc']

                response = sg.client.mail.send.post(request_body=payload)
                app.logger.info(f"Approval email sent to {config['user_email']} (status: {response.status_code})")
        except Exception as e:
            app.logger.error(f"Error sending approval email to {config['user_email']}: {type(e).__name__}: {str(e)}")

    thread = threading.Thread(target=_send_in_background, daemon=True)
    thread.start()


def send_rejection_email(user, reason):
    """Send rejection email to user (non-blocking, background thread)."""
    from flask import current_app
    import os
    import threading
    from sendgrid import SendGridAPIClient

    app = current_app._get_current_object()
    config = {
        'api_key': os.getenv('SENDGRID_API_KEY'),
        'from_email': os.getenv('SENDGRID_FROM_EMAIL', 'noreply@wikifactcheck.com'),
        'app_url': app.config.get('APP_URL'),
        'user_email': user.email,
        'reason': reason,
        'cc_admin': os.getenv("MAIL_CC_ADMIN", "").strip()
    }

    # Rendered on the request thread, in the user's chosen EMAIL language (not the admin's UI language).
    from email_templates import email_lang, render_rejection
    email_subject, html_content = render_rejection(
        user, config['app_url'], email_lang(user), reason=config['reason'])

    def _send_in_background():
        try:
            with app.app_context():
                sg = SendGridAPIClient(config['api_key'])

                to_list = [{"email": config['user_email']}]
                cc_list = []
                if config['cc_admin']:
                    cc_list.append({"email": config['cc_admin']})

                payload = {
                    "personalizations": [
                        {
                            "to": to_list,
                            "cc": cc_list if cc_list else None,
                            "subject": email_subject
                        }
                    ],
                    "from": {"email": config['from_email']},
                    "content": [
                        {
                            "type": "text/html",
                            "value": html_content
                        }
                    ]
                }

                # Remove None values
                if not payload['personalizations'][0]['cc']:
                    del payload['personalizations'][0]['cc']

                response = sg.client.mail.send.post(request_body=payload)
                app.logger.info(f"Rejection email sent to {config['user_email']} (status: {response.status_code})")
        except Exception as e:
            app.logger.error(f"Error sending rejection email to {config['user_email']}: {type(e).__name__}: {str(e)}")

    thread = threading.Thread(target=_send_in_background, daemon=True)
    thread.start()

    # Start email send in background thread (non-blocking)
    thread = threading.Thread(target=_send_in_background, daemon=True)
    thread.start()


# ============================================================================
# Test Sample Set Management (Versioning)
# ============================================================================

from models import TestSampleSet, TestSampleSetMembership

@admin_bp.route("/test-sets/list", methods=["GET"])
@admin_required
def api_test_sets_list():
    """List all test sample sets."""
    sets = TestSampleSet.query.order_by(TestSampleSet.updated_at.desc()).all()
    return jsonify([
        {
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "is_active": s.is_active,
            "language": s.language,
            "sample_count": s.sample_count,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "updated_at": s.updated_at.isoformat() if s.updated_at else None,
        }
        for s in sets
    ])


@admin_bp.route("/test-sets/create", methods=["POST"])
@admin_required
def api_test_set_create():
    """Create a new test sample set from selected pairs."""
    admin = g.user
    data = request.get_json() or {}
    current_app.logger.info(f"test-sets/create request: {data}")

    name = data.get("name", "").strip()
    description = data.get("description", "").strip()
    pair_labels = data.get("samples", [])  # [{pair_id: int, correct_label: str}, ...]

    current_app.logger.info(f"  name='{name}', samples count={len(pair_labels)}")

    if not name:
        current_app.logger.warning("Test set name is required")
        return jsonify({"error": "Test set name is required"}), 400

    # Check if name already exists
    if TestSampleSet.query.filter_by(name=name).first():
        current_app.logger.warning(f"Test set '{name}' already exists")
        return jsonify({"error": f"Test set '{name}' already exists"}), 400

    if not pair_labels:
        current_app.logger.warning("No samples provided")
        return jsonify({"error": "Must provide at least 1 sample"}), 400

    # A test set belongs to exactly one data language, taken from its pairs (mixing is refused).
    pair_languages = {
        p.language for p in Pair.query.filter(Pair.id.in_([s.get("pair_id") for s in pair_labels])).all()
    }
    if len(pair_languages) > 1:
        return jsonify({"error": "A test set cannot mix Arabic and English samples"}), 400
    set_language = pair_languages.pop() if pair_languages else "en"

    try:
        # Create new test set
        test_set = TestSampleSet(
            name=name,
            description=description,
            language=set_language,
            sample_count=len(pair_labels),
            created_by_user_id=admin.id
        )
        db.session.add(test_set)
        db.session.flush()  # Get the ID

        # Add memberships
        for sample in pair_labels:
            pair_id = sample.get("pair_id")
            correct_label = sample.get("correct_label")

            pair = Pair.query.get(pair_id)
            if not pair:
                db.session.rollback()
                return jsonify({"error": f"Pair {pair_id} not found"}), 404

            membership = TestSampleSetMembership(
                test_set_id=test_set.id,
                pair_id=pair_id,
                correct_label=correct_label
            )
            db.session.add(membership)

        db.session.commit()

        # Log audit
        AuditLog.record(
            action="test_set_create",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="TestSampleSet",
            target_id=str(test_set.id),
            details=json.dumps({"name": name, "count": len(pair_labels), "language": set_language})
        )
        db.session.commit()

        return jsonify({
            "status": "created",
            "test_set_id": test_set.id,
            "name": name,
            "sample_count": len(pair_labels)
        }), 201

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error creating test set")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/test-sets/<int:set_id>/activate", methods=["POST"])
@admin_required
def api_test_set_activate(set_id):
    """Activate a test sample set (deactivates the other sets of the SAME language). Uses database locking to prevent races."""
    admin = g.user

    try:
        # Atomic operation: lock the set before checking/activating
        test_set = db.session.execute(
            select(TestSampleSet).where(TestSampleSet.id == set_id).with_for_update()
        ).scalar_one_or_none()

        if not test_set:
            return jsonify({"error": "Test set not found"}), 404

        test_set.activate()

        # Log audit - atomically committed with activation
        AuditLog.record(
            action="test_set_activate",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="TestSampleSet",
            target_id=str(set_id),
            details=json.dumps({"name": test_set.name, "sample_count": test_set.sample_count, "language": test_set.language})
        )
        db.session.commit()

        current_app.logger.info(f"Test set '{test_set.name}' (id={set_id}) activated by {admin.email}")

        return jsonify({
            "status": "activated",
            "test_set_id": set_id,
            "name": test_set.name,
            "sample_count": test_set.sample_count
        })
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Error activating test set {set_id}: {str(e)}")
        return jsonify({"error": "Failed to activate test set"}), 500
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/test-sets/<int:set_id>/delete", methods=["DELETE"])
@admin_required
def api_test_set_delete(set_id):
    """Delete a test sample set (cannot delete active set). Uses locking to prevent race conditions."""
    admin = g.user

    try:
        # Lock the row before checking/deleting to prevent another admin from activating it
        test_set = db.session.execute(
            select(TestSampleSet).where(TestSampleSet.id == set_id).with_for_update()
        ).scalar_one_or_none()

        if not test_set:
            return jsonify({"error": "Test set not found"}), 404

        if test_set.is_active:
            return jsonify({"error": "Cannot delete the active test set. Activate another set first."}), 400

        set_name = test_set.name
        sample_count = test_set.sample_count

        # Delete memberships first (due to foreign key constraint)
        TestSampleSetMembership.query.filter_by(test_set_id=set_id).delete()
        db.session.delete(test_set)

        # Log audit atomically
        AuditLog.record(
            action="test_set_delete",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="TestSampleSet",
            target_id=str(set_id),
            details=json.dumps({"name": set_name, "sample_count": sample_count})
        )
        db.session.commit()

        current_app.logger.info(f"Test set '{set_name}' (id={set_id}) deleted by {admin.email}")

        return jsonify({"status": "deleted", "test_set_id": set_id, "name": set_name})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Error deleting test set {set_id}: {str(e)}")
        return jsonify({"error": "Failed to delete test set"}), 500
        current_app.logger.exception("Error deleting test set")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/test-sets/<int:set_id>/samples", methods=["GET"])
@admin_required
def api_test_set_samples(set_id):
    """Get samples in a test set."""
    test_set = TestSampleSet.query.get(set_id)

    if not test_set:
        return jsonify({"error": "Test set not found"}), 404

    memberships = TestSampleSetMembership.query.filter_by(test_set_id=set_id).all()

    return jsonify({
        "test_set_id": set_id,
        "name": test_set.name,
        "is_active": test_set.is_active,
        "samples": [
            {
                "pair_id": m.pair_id,
                "pair_id_str": m.pair.pair_id,
                "article_title": m.pair.article_title,
                "correct_label": m.correct_label,
                "passage_text": m.pair.passage_text
            }
            for m in memberships
        ]
    })


# ============================================================================
# Audit Log
# ============================================================================


@admin_bp.route("/audit-log", methods=["GET"])
@admin_required
def api_audit_log():
    """Get paginated audit log with filtering."""
    try:
        page = request.args.get("page", 1, type=int)
        per_page = min(request.args.get("per_page", 50, type=int), 200)  # Cap at 200
        action = request.args.get("action", None, type=str)
        actor_email = request.args.get("actor_email", None, type=str)
        target_type = request.args.get("target_type", None, type=str)
        date_from = request.args.get("date_from", None, type=str)
        date_to = request.args.get("date_to", None, type=str)

        # Build query
        query = AuditLog.query
    except Exception as e:
        current_app.logger.exception("Error building audit log query parameters")
        return jsonify({"error": f"Failed to parse parameters: {str(e)}"}), 400

    if action:
        query = query.filter(AuditLog.action == action)
    if actor_email:
        query = query.filter(AuditLog.actor_email.ilike(f"%{actor_email}%"))
    if target_type:
        query = query.filter(AuditLog.target_type == target_type)
    if date_from:
        from datetime import datetime
        try:
            dt_from = datetime.fromisoformat(date_from)
            query = query.filter(AuditLog.created_at >= dt_from)
        except ValueError:
            pass
    if date_to:
        from datetime import datetime
        try:
            dt_to = datetime.fromisoformat(date_to)
            query = query.filter(AuditLog.created_at <= dt_to)
        except ValueError:
            pass

    try:
        # Paginate
        paginated = query.order_by(AuditLog.created_at.desc()).paginate(
            page=page, per_page=per_page, error_out=False
        )
    except Exception as e:
        current_app.logger.exception("Error paginating audit logs")
        return jsonify({"error": f"Failed to fetch audit logs: {str(e)}"}), 500

    def parse_details(details_str):
        """Safely parse details JSON, fallback to string if invalid."""
        if not details_str:
            return None
        try:
            return json.loads(details_str)
        except (json.JSONDecodeError, ValueError):
            return details_str

    try:
        return jsonify({
            "logs": [
                {
                    "id": log.id,
                    "action": log.action,
                    "actor_user_id": log.actor_user_id,
                    "actor_email": log.actor_email,
                    "target_type": log.target_type,
                    "target_id": log.target_id,
                    "details": parse_details(log.details),
                    "created_at": log.created_at.isoformat() if log.created_at else None,
                }
                for log in paginated.items
            ],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": paginated.total,
                "pages": paginated.pages,
                "has_prev": paginated.has_prev,
                "has_next": paginated.has_next,
            }
        })
    except Exception as e:
        current_app.logger.exception("Error formatting audit log response")
        return jsonify({"error": f"Failed to format response: {str(e)}"}), 500


# ============================================================================
# Export
# ============================================================================


@admin_bp.route("/export/jsonl", methods=["GET"])
@admin_required
def api_export_jsonl():
    """Export all annotations as JSONL."""
    annotations = Annotation.query.all()

    lines = []
    for ann in annotations:
        pair = ann.pair
        user = ann.annotator

        record = {
            "pair_id": pair.pair_id,
            "language": pair.language,
            "article_title": pair.article_title,
            "passage_text": pair.passage_text,
            "passage_context": pair.passage_context,
            "passage_word_count": pair.passage_word_count,
            "citation_title": pair.citation_title,
            "citation_journal": pair.citation_journal,
            "citation_doi": pair.citation_doi,
            "citation_year": pair.citation_year,
            "citation_authors": pair.citation_authors,
            "citation_raw_text": pair.citation_raw_text,
            "citation_source_url": pair.citation_source_url,
            "label": ann.label,
            "quote": ann.quote,
            "explanation": ann.explanation,
            "annotator": user.email,
            "timestamp": ann.created_at.isoformat() if ann.created_at else None,
        }
        lines.append(json.dumps(record))

    content = "\n".join(lines)
    return send_file(
        BytesIO(content.encode("utf-8")),
        mimetype="application/jsonl",
        as_attachment=True,
        download_name=f"annotations_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.jsonl",
    )


@admin_bp.route("/export/csv", methods=["GET"])
@admin_required
def api_export_csv():
    """Export all annotations as CSV."""
    annotations = Annotation.query.all()

    output = StringIO()
    fieldnames = [
        "pair_id",
        "article_title",
        "passage_text",
        "citation_title",
        "citation_journal",
        "label",
        "quote",
        "explanation",
        "annotator",
        "timestamp",
    ]

    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    for ann in annotations:
        pair = ann.pair
        user = ann.annotator

        writer.writerow({
            "pair_id": pair.pair_id,
            "article_title": pair.article_title,
            "passage_text": pair.passage_text,
            "citation_title": pair.citation_title,
            "citation_journal": pair.citation_journal,
            "label": ann.label,
            "quote": ann.quote,
            "explanation": ann.explanation,
            "annotator": user.email,
            "timestamp": ann.created_at.isoformat() if ann.created_at else None,
        })

    csv_content = output.getvalue()
    return send_file(
        BytesIO(csv_content.encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"annotations_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.csv",
    )


@admin_bp.route("/export/test-results", methods=["GET"])
@admin_required
def api_export_test_results():
    """Export test results as CSV."""
    users = User.query.filter(User.qualification_score.isnot(None)).all()

    output = StringIO()
    fieldnames = ["email", "score", "passed", "qualification_date"]

    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    for user in users:
        writer.writerow({
            "email": user.email,
            "score": user.qualification_score,
            "passed": user.qualification_passed,
            "qualification_date": user.qualification_date.isoformat() if user.qualification_date else None,
        })

    csv_content = output.getvalue()
    return send_file(
        BytesIO(csv_content.encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"test_results_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.csv",
    )


# ============================================================================
# User Management (Admin Testing & Cleanup)
# ============================================================================


@admin_bp.route("/users", methods=["GET"])
@admin_required
def api_users_list():
    """List all users (for admin testing and management)."""
    users = User.query.order_by(User.created_at.desc()).all()
    return jsonify([
        {
            "id": u.id,
            "email": u.email,
            "wiki_username": u.wiki_username,
            "is_admin": u.is_admin,
            "qualification_passed": u.qualification_passed,
            "qualification_score": u.qualification_score,
            "test_submitted": u.test_submitted,
            "test_approved_by_admin": u.test_approved_by_admin,
            "annotations_count": len(u.annotations) if u.annotations else 0,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login": u.last_login.isoformat() if u.last_login else None,
        }
        for u in users
    ])


@admin_bp.route("/user/<int:user_id>", methods=["DELETE"])
@admin_required
def api_user_delete(user_id):
    """Delete a user and all their related data (annotations, claims, skips, test submissions)."""
    admin = g.user
    user = User.query.get(user_id)

    if not user:
        return jsonify({"error": "User not found"}), 404

    # Prevent deleting the system admin user
    if user.email == "admin@system.internal":
        return jsonify({"error": "Cannot delete system admin user"}), 403

    # Snapshot user data before deletion
    user_snapshot = {
        "email": user.email,
        "wiki_username": user.wiki_username,
        "qualification_score": user.qualification_score,
        "test_approved_by_admin": user.test_approved_by_admin,
        "annotations_count": len(user.annotations) if user.annotations else 0,
    }

    # Log deletion (before cascading deletes happen)
    AuditLog.record(
        action="user_delete",
        actor_user_id=admin.id,
        actor_email=admin.email,
        target_type="User",
        target_id=str(user_id),
        details=json.dumps(user_snapshot)
    )

    # Manually delete all related records (in proper order) to avoid cascade issues
    Annotation.query.filter_by(user_id=user_id).delete()
    Claim.query.filter_by(user_id=user_id).delete()
    Skip.query.filter_by(user_id=user_id).delete()
    TestSubmission.query.filter_by(user_id=user_id).delete()

    # Now delete the user
    db.session.delete(user)
    db.session.commit()

    return jsonify({
        "status": "deleted",
        "user_id": user_id,
        "email": user_snapshot["email"],
        "message": "User account and all related data deleted"
    })


# ============================================================================
# P1: Unified Annotators Dashboard
# ============================================================================


@admin_bp.route("/annotators/dashboard", methods=["GET"])
@admin_required
def api_annotators_dashboard():
    """Get unified annotators dashboard with all users and stats."""
    from sqlalchemy import and_, func

    try:
        # Get all annotators (non-admin)
        annotators = User.query.filter(User.is_admin == False).order_by(User.created_at.desc()).all()

        result = []
        total_approved = 0
        total_pending = 0
        agreement_rates = []

        for user in annotators:
            # Annotation count
            ann_count = Annotation.query.filter_by(user_id=user.id).count()

            # Calculate agreement rate (pairwise matches with other annotators)
            # Get all pairs where this user has annotated
            user_pairs = db.session.query(Annotation.pair_id).filter_by(user_id=user.id).subquery()
            total_pairs_with_overlap = db.session.query(func.count(Annotation.pair_id)).filter(
                Annotation.pair_id.in_(
                    db.session.query(Annotation.pair_id).group_by(Annotation.pair_id).having(
                        func.count(Annotation.id) > 1
                    )
                ),
                Annotation.user_id == user.id
            ).scalar() or 0

            # Count matching annotations with other annotators on same pair
            matching = db.session.query(func.count(Annotation.id)).filter(
                Annotation.user_id == user.id,
                Annotation.pair_id.in_(
                    db.session.query(Annotation.pair_id).filter(
                        Annotation.user_id != user.id
                    ).subquery()
                )
            ).scalar() or 0

            agreement_rate = 0
            if total_pairs_with_overlap > 0:
                agreement_rate = (matching / total_pairs_with_overlap) * 100

            if agreement_rate > 0:
                agreement_rates.append(agreement_rate)

            # Test status
            test_status = "not_submitted"
            if user.test_approved_by_admin:
                test_status = "approved"
                total_approved += 1
            elif user.test_submitted:
                test_status = "pending"
                total_pending += 1

            # Active status (logged in last 7 days)
            from datetime import timedelta
            recently_active = user.last_login and user.last_login > datetime.utcnow() - timedelta(days=7)

            result.append({
                "id": user.id,
                "email": user.email,
                "wiki_username": user.wiki_username or "—",
                "qualification_score": user.qualification_score or 0,
                "agreement_rate": round(agreement_rate, 1),
                "annotations_count": ann_count,
                "annotation_target": user.annotation_target or 300,
                "target_progress_pct": (ann_count / max(user.annotation_target or 300, 1)) * 100,
                "test_status": test_status,
                "test_submitted_at": user.test_submission_date.isoformat() if user.test_submission_date else None,
                "test_approval_date": user.test_approval_date.isoformat() if user.test_approval_date else None,
                "recent_activity": user.last_login.isoformat() if user.last_login else None,
                "is_active": recently_active,
                "actions": {
                    "can_approve": test_status == "pending",
                    "can_reject": test_status == "pending",
                    "can_view_answers": test_status in ("pending", "approved")
                }
            })

        # Summary stats
        avg_agreement = sum(agreement_rates) / len(agreement_rates) if agreement_rates else 0

        return jsonify({
            "annotators": result,
            "summary": {
                "total_annotators": len(annotators),
                "approved": total_approved,
                "pending_review": total_pending,
                "rejected": len(annotators) - total_approved - total_pending,
                "average_agreement_rate": round(avg_agreement, 1)
            }
        })

    except Exception as e:
        current_app.logger.exception("Error fetching annotators dashboard")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/annotators/<int:user_id>/test-answers", methods=["GET"])
@admin_required
def api_annotators_test_answers(user_id):
    """Get test answers for a specific user."""
    try:
        user = User.query.get(user_id)
        if not user:
            return jsonify({"error": "User not found"}), 404

        # Use existing helper function (defined earlier in this file)
        batch_id, answers = get_latest_test_submission_answers(user_id)

        return jsonify({
            "user_id": user_id,
            "email": user.email,
            "wiki_username": user.wiki_username or "—",
            "score": user.qualification_score or 0,
            "submitted_at": user.test_submission_date.isoformat() if user.test_submission_date else None,
            "batch_id": batch_id,
            "total_questions": len(answers),
            "correct_answers": sum(1 for a in answers if a.get("is_correct")),
            "accuracy_pct": round((sum(1 for a in answers if a.get("is_correct")) / max(len(answers), 1)) * 100, 1),
            "answers": answers
        })

    except Exception as e:
        current_app.logger.exception(f"Error fetching test answers for user {user_id}")
        return jsonify({"error": str(e)}), 500


# ============================================================================
# Email Confirmation Recovery (Admin)
# ============================================================================


@admin_bp.route("/users/fix-unconfirmed", methods=["POST"])
@admin_required
def api_fix_unconfirmed_users():
    """
    Fix users stuck with unconfirmed emails (old users from before confirmation was added).
    Marks them as confirmed if they have no valid confirmation token.
    """
    admin = g.user

    try:
        # Find users who are unconfirmed but have no valid token (or expired token)
        unconfirmed_users = User.query.filter_by(email_confirmed=False).all()

        fixed_count = 0
        for user in unconfirmed_users:
            # If no token or token is expired, mark as confirmed (they're old users)
            if not user.confirmation_token or user.confirmation_token_expired():
                user.email_confirmed = True
                user.confirmation_token = None
                user.confirmation_token_expires_at = None
                fixed_count += 1

        db.session.commit()

        AuditLog.record(
            action="fix_unconfirmed_users",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="User",
            target_id="bulk",
            details=json.dumps({"fixed_count": fixed_count})
        )
        db.session.commit()

        return jsonify({
            "status": "success",
            "message": f"Fixed {fixed_count} unconfirmed users",
            "fixed_count": fixed_count
        })

    except Exception as e:
        current_app.logger.exception("Error fixing unconfirmed users")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/user/<int:user_id>/confirm-email", methods=["POST"])
@admin_required
def api_confirm_user_email(user_id):
    """Manually confirm a specific user's email."""
    admin = g.user
    user = User.query.get(user_id)

    if not user:
        return jsonify({"error": "User not found"}), 404

    try:
        user.email_confirmed = True
        user.confirmation_token = None
        user.confirmation_token_expires_at = None

        AuditLog.record(
            action="confirm_user_email",
            actor_user_id=admin.id,
            actor_email=admin.email,
            target_type="User",
            target_id=str(user_id),
            details=json.dumps({"user_email": user.email})
        )

        db.session.commit()

        return jsonify({
            "status": "success",
            "message": f"Confirmed email for {user.email}",
            "user_id": user_id
        })

    except Exception as e:
        current_app.logger.exception(f"Error confirming email for user {user_id}")
        return jsonify({"error": str(e)}), 500
