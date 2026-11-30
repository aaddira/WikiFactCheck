from flask import Blueprint, jsonify, request, current_app
from models import db, User, Pair, Annotation, Config, TestSubmission, Skip, TestSampleSet, TestSampleSetMembership
from auth import login_required, get_current_user, admin_required
from assignment import get_next_pair, release_claim, get_annotators_per_sample
from email_utils import send_test_submission_notification, send_test_receipt_email
from i18n.web import t
from data_language import content_lang
from datetime import datetime
import uuid

annotate_bp = Blueprint("annotate", __name__, url_prefix="/api")


@annotate_bp.route("/pair/preview", methods=["GET"])
def api_pair_preview():
    """Get a random non-test pair for landing page preview (public access)."""
    # Random non-test pair IN THE VIEWER'S DATA LANGUAGE (no fallback to the other language)
    import random
    pool = Pair.query.filter_by(is_test_sample=False, language=content_lang())
    total = pool.count()
    if total == 0:
        pair = None
    else:
        offset = random.randint(0, max(0, total - 1))
        pair = pool.offset(offset).first()

    if not pair:
        return jsonify({
            "status": "no_samples",
            "pair": None
        }), 200

    return jsonify({
        "status": "ok",
        "pair": {
            "id": pair.id,
            "pair_id": pair.pair_id,
            "language": pair.language,
            "passage_text": pair.passage_text,
            "passage_context": pair.passage_context,
            "passage_word_count": pair.passage_word_count,
            "article_title": pair.article_title,
            "citation_raw_text": pair.citation_raw_text,
            "citation_title": pair.citation_title,
            "citation_source_url": pair.citation_source_url,
            "citation_journal": pair.citation_journal,
            "citation_authors": pair.citation_authors,
            "citation_year": pair.citation_year,
            "citation_raw_word_count": pair.citation_raw_word_count,
        }
    })


@annotate_bp.route("/user/status")
@login_required
def api_user_status():
    """Get user qualification/annotation status."""
    user = get_current_user()
    actual_count = Annotation.query.filter_by(user_id=user.id).count()
    cap = user.max_annotations_cap
    remaining = cap - actual_count if cap else None

    return jsonify({
        "user_id": user.id,
        "email": user.email,
        "qualification_passed": user.qualification_passed,
        "qualification_score": user.qualification_score,
        "annotations_count": actual_count,
        "max_annotations_cap": cap,
        "remaining_until_cap": remaining,
        "annotation_target": user.annotation_target,
    })


@annotate_bp.route("/user/target", methods=["GET", "PUT"])
@login_required
def api_user_target():
    """Get or set user's personal annotation target."""
    user = get_current_user()

    if request.method == "GET":
        actual_count = Annotation.query.filter_by(user_id=user.id).count()
        return jsonify({
            "annotation_target": user.annotation_target,
            "annotations_count": actual_count,
        })

    # PUT: set target
    data = request.get_json() or {}
    target = data.get("target")

    if target is not None:
        target = int(target) if target else None
        if target is not None and target < 1:
            return jsonify({"error": str(t("api.err_target_min"))}), 400
        user.annotation_target = target
        db.session.commit()

    return jsonify({
        "status": "updated",
        "annotation_target": user.annotation_target,
    })


@annotate_bp.route("/pair/next", methods=["GET"])
@login_required
def api_pair_next():
    """Get the next pair to annotate using smart assignment."""
    user = get_current_user()

    if not user.test_approved_by_admin:
        return jsonify({"error": str(t("api.err_not_approved"))}), 403

    result = get_next_pair(user.id, lang=content_lang())
    status = result["status"]
    pair = result["pair"]

    if status in ["cap_reached", "project_complete", "no_candidates"]:
        return jsonify({"status": status}), 200

    if status == "error":
        return jsonify({"error": str(t("api.err_next_pair"))}), 500

    # status == "ok"
    return jsonify({
        "status": "ok",
        "pair": {
            "id": pair.id,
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
            "citation_raw_word_count": pair.citation_raw_word_count,
        }
    })


@annotate_bp.route("/pair/<int:pair_id>", methods=["GET"])
@login_required
def api_pair_get(pair_id):
    """Get a specific pair by ID."""
    pair = Pair.query.get(pair_id)
    if not pair or pair.language != content_lang():
        return jsonify({"error": str(t("api.err_pair_not_found"))}), 404

    return jsonify({
        "id": pair.id,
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
        "citation_raw_word_count": pair.citation_raw_word_count,
    })


@annotate_bp.route("/pair/<int:pair_id>/annotation", methods=["GET"])
@login_required
def api_pair_annotation(pair_id):
    """Get the current user's annotation for a specific pair (for editing)."""
    user = get_current_user()
    annotation = Annotation.query.filter_by(pair_id=pair_id, user_id=user.id).first()

    if not annotation:
        return jsonify({"annotation": None}), 200

    return jsonify({
        "annotation": {
            "id": annotation.id,
            "label": annotation.label,
            "quote": annotation.quote,
            "explanation": annotation.explanation,
            "created_at": annotation.created_at.isoformat() if annotation.created_at else None,
            "updated_at": annotation.updated_at.isoformat() if annotation.updated_at else None,
        }
    })


@annotate_bp.route("/annotation", methods=["POST"])
@login_required
def api_annotation_save():
    """Save an annotation (label, quote, explanation). Handles both create and update."""
    user = get_current_user()
    data = request.get_json() or {}

    annotation_id = data.get("annotation_id")
    pair_id = data.get("pair_id")
    label = data.get("label")
    quote = data.get("quote", "").strip()
    explanation = data.get("explanation", "").strip()

    if not label:
        return jsonify({"error": str(t("api.err_missing_label"))}), 400

    # Validate label
    valid_labels = ["Supported", "Not Supported", "Mixed", "Unverifiable", "Source link error"]
    if label not in valid_labels:
        return jsonify({"error": str(t("api.err_invalid_label"))}), 400

    # Case 1: Updating existing annotation via history page
    if annotation_id:
        annotation = Annotation.query.filter_by(id=annotation_id, user_id=user.id).first()
        if not annotation:
            return jsonify({"error": str(t("api.err_annotation_not_found"))}), 404

        annotation.label = label
        annotation.quote = quote
        annotation.explanation = explanation
        annotation.updated_at = datetime.utcnow()
        db.session.commit()

        return jsonify({
            "status": "updated",
            "annotation_id": annotation_id,
            "label": label,
        })

    # Case 2: Creating or updating annotation via annotate page
    if not pair_id:
        return jsonify({"error": str(t("api.err_missing_pair_or_annotation"))}), 400

    pair = Pair.query.get(pair_id)
    if not pair or pair.language != content_lang():
        return jsonify({"error": str(t("api.err_pair_not_found"))}), 404

    # Check if already annotated
    existing = Annotation.query.filter_by(pair_id=pair_id, user_id=user.id).first()
    if existing:
        # Update existing annotation
        existing.label = label
        existing.quote = quote
        existing.explanation = explanation
        existing.updated_at = datetime.utcnow()
    else:
        # Create new annotation
        annotation = Annotation(
            pair_id=pair_id,
            user_id=user.id,
            label=label,
            quote=quote,
            explanation=explanation,
        )
        db.session.add(annotation)
        pair.annotation_count += 1
        user.annotations_count += 1

    # Release the claim
    release_claim(pair_id, user.id)

    db.session.commit()

    return jsonify({
        "status": "saved",
        "pair_id": pair_id,
        "label": label,
    })


@annotate_bp.route("/annotation/skip", methods=["POST"])
@login_required
def api_annotation_skip():
    """Skip a pair (remove from queue for this user)."""
    user = get_current_user()
    data = request.get_json() or {}
    pair_id = data.get("pair_id")

    if not pair_id:
        return jsonify({"error": str(t("api.err_missing_pair_id"))}), 400

    pair = Pair.query.get(pair_id)
    if not pair or pair.language != content_lang():
        return jsonify({"error": str(t("api.err_pair_not_found"))}), 404

    # Check if already skipped
    from models import Skip
    existing_skip = Skip.query.filter_by(pair_id=pair_id, user_id=user.id).first()
    if not existing_skip:
        skip = Skip(pair_id=pair_id, user_id=user.id)
        db.session.add(skip)

    # Release the claim
    release_claim(pair_id, user.id)

    db.session.commit()

    return jsonify({"status": "skipped", "pair_id": pair_id})


@annotate_bp.route("/progress")
@login_required
def api_progress():
    """Get user's annotation progress."""
    user = get_current_user()

    # Query actual annotation count from DB instead of cached user.annotations_count
    actual_count = Annotation.query.filter_by(user_id=user.id).count()

    # Get all test pairs
    lang = content_lang()
    test_pairs_count = Pair.query.filter_by(is_test_sample=True, language=lang).count()

    # Get active dataset pairs (non-test), this language only
    active_pairs_count = Pair.query.filter_by(is_test_sample=False, language=lang).count()

    cap = user.max_annotations_cap
    remaining = cap - actual_count if cap else None

    return jsonify({
        "annotations_count": actual_count,
        "max_annotations_cap": cap,
        "remaining_until_cap": remaining,
        "test_pairs_count": test_pairs_count,
        "active_pairs_count": active_pairs_count,
    })


@annotate_bp.route("/test/save-progress", methods=["POST"])
@login_required
def api_test_save_progress():
    """Save test answers without submitting (resumes later)."""
    user = get_current_user()
    data = request.get_json() or {}
    answers = data.get("answers", {})  # {pair_id_str: {label, quote, explanation}, ...}

    if not answers:
        return jsonify({"error": str(t("api.err_no_answers"))}), 400

    # Use or create a batch ID for this test attempt
    batch_id = request.headers.get("X-Test-Batch-ID") or str(uuid.uuid4())

    try:
        for pair_id_str, answer_data in answers.items():
            pair_id = int(pair_id_str)
            pair = Pair.query.get(pair_id)
            if not pair or not pair.is_test_sample:
                continue

            label = answer_data.get("label")
            quote = answer_data.get("quote", "").strip()
            explanation = answer_data.get("explanation", "").strip()

            # Check if already exists
            existing = TestSubmission.query.filter_by(
                user_id=user.id,
                pair_id=pair_id,
                submission_batch_id=batch_id
            ).first()

            if existing:
                existing.label = label
                existing.quote = quote
                existing.explanation = explanation
                existing.updated_at = datetime.utcnow()
            else:
                submission = TestSubmission(
                    user_id=user.id,
                    pair_id=pair_id,
                    label=label,
                    quote=quote,
                    explanation=explanation,
                    submission_batch_id=batch_id,
                    is_submitted=False,
                )
                db.session.add(submission)

        db.session.commit()
        return jsonify({
            "status": "saved",
            "batch_id": batch_id,
            "answers_saved": len(answers)
        })
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error saving test answers")
        error_msg = str(e) if current_app.debug else str(t("api.err_generic"))
        return jsonify({"error": error_msg}), 500


@annotate_bp.route("/test/submit", methods=["POST"])
@login_required
def api_test_submit():
    """Submit qualification test answers for grading."""
    user = get_current_user()
    data = request.get_json() or {}
    answers = data.get("answers", {})  # {pair_id_str: label, ...}

    if not answers:
        return jsonify({"error": str(t("api.err_no_answers"))}), 400

    # Get active test set - required
    active_set = TestSampleSet.query.filter_by(is_active=True, language=content_lang()).first()
    if not active_set:
        return jsonify({"error": str(t("api.err_no_active_test"))}), 503

    # Load test pairs and required labels
    memberships = TestSampleSetMembership.query.filter_by(test_set_id=active_set.id).all()
    if not memberships:
        return jsonify({"error": str(t("api.err_test_empty"))}), 503

    # Build lookup: pair_id -> membership (has correct_label)
    test_pairs_dict = {m.pair_id: m for m in memberships}
    total = len(test_pairs_dict)

    # Validate that all questions were answered
    answered_pair_ids = set(int(pid) for pid in answers.keys())
    expected_pair_ids = set(test_pairs_dict.keys())

    if answered_pair_ids != expected_pair_ids:
        missing = expected_pair_ids - answered_pair_ids
        extra = answered_pair_ids - expected_pair_ids
        error_msg = f"Invalid submission: "
        if missing:
            error_msg += f"Missing answers for questions {sorted(missing)}. "
        if extra:
            error_msg += f"Unexpected questions {sorted(extra)}. "
        current_app.logger.warning(f"Test validation failed for user {user.id}: {error_msg}")
        return jsonify({"error": str(t("api.err_invalid_submission"))}), 400  # details stay in the log above

    # Grade the test
    batch_id = str(uuid.uuid4())
    correct = 0

    try:
        for pair_id_str, answer_label in answers.items():
            pair_id = int(pair_id_str)
            membership = test_pairs_dict.get(pair_id)

            if not membership:
                current_app.logger.error(f"Pair {pair_id} not in active test set {active_set.id}")
                continue

            # Handle answer - can be string directly or nested in object
            if isinstance(answer_label, dict):
                label = answer_label.get("label", "")
            else:
                label = str(answer_label) if answer_label else ""

            # Grade this question
            if membership.correct_label == label:
                correct += 1

            # Save submission record
            submission = TestSubmission(
                user_id=user.id,
                pair_id=pair_id,
                label=label,
                quote="",
                explanation="",
                submission_batch_id=batch_id,
                is_submitted=True,
            )
            db.session.add(submission)

        # Mark user test as submitted for admin review (a participant may re-submit to revise: latest batch wins)
        first_submission = not user.test_submitted
        user.test_submitted = True
        user.test_submission_date = datetime.utcnow()
        user.qualification_score = correct

        db.session.commit()

        current_app.logger.info(f"Test {'submitted' if first_submission else 're-submitted'} by user {user.id} (score {correct}/{total}, visible to admins only)")

        # Notify admins of a NEW submission (edits are picked up by the review screen, which shows the latest batch)
        if first_submission:
            try:
                app_url = current_app.config.get("APP_URL", "https://wikifactcheck.up.railway.app")
                send_test_submission_notification(user, correct, total, app_url)
            except Exception as e:
                current_app.logger.warning(f"Failed to send test submission notification: {str(e)}")

        # Receipt to the participant after EVERY submission or edit, in the language of the test they took
        try:
            app_url = current_app.config.get("APP_URL", "https://wikifactcheck.up.railway.app")
            send_test_receipt_email(user, app_url, active_set.language, update=not first_submission)
        except Exception as e:
            current_app.logger.warning(f"Failed to send test receipt email: {str(e)}")

        # Participants never see a score or verdict: the team reviews every submission.
        return jsonify({
            "status": "submitted",
            "message": str(t("api.msg_test_submitted"))
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error during test submission for user {user.id}: {str(e)}", exc_info=True)
        return jsonify({"error": str(t("api.err_processing_submission"))}), 500
        current_app.logger.exception("Error submitting test")
        error_msg = str(e) if current_app.debug else str(t("api.err_generic"))
        return jsonify({"error": error_msg}), 500


@annotate_bp.route("/test/retake", methods=["POST"])
@login_required
def api_test_retake():
    """Reset test submission to allow retaking."""
    user = get_current_user()

    try:
        # Delete all test submissions for this user
        TestSubmission.query.filter_by(user_id=user.id).delete()

        # Reset test submitted flag (but keep scores for history)
        user.test_submitted = False
        user.test_submission_date = None

        db.session.commit()
        return jsonify({"status": "reset"})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error resetting test")
        error_msg = str(e) if current_app.debug else str(t("api.err_generic"))
        return jsonify({"error": error_msg}), 500


@annotate_bp.route("/last-annotation", methods=["GET"])
@login_required
def api_last_annotation():
    """Get the pair ID of the user's most recent annotation."""
    user = get_current_user()
    annotation = (
        Annotation.query.join(Pair, Pair.id == Annotation.pair_id)
        .filter(Annotation.user_id == user.id, Pair.language == content_lang())
        .order_by(Annotation.created_at.desc()).first()
    )

    if not annotation:
        return jsonify({"pair_id": None}), 200

    return jsonify({"pair_id": annotation.pair_id}), 200


@annotate_bp.route("/annotation-history", methods=["GET"])
@login_required
def api_annotation_history():
    """Get all annotations for current user."""
    user = get_current_user()
    annotations = (
        Annotation.query.join(Pair, Pair.id == Annotation.pair_id)
        .filter(Annotation.user_id == user.id, Pair.language == content_lang())
        .order_by(Annotation.created_at.desc()).all()
    )

    result = []
    for ann in annotations:
        pair = Pair.query.get(ann.pair_id)
        if pair:
            result.append({
                "id": ann.id,
                "pair_id": pair.id,
                "article_title": pair.article_title,
                "passage_text": pair.passage_text,
                "label": ann.label,
                "quote": ann.quote,
                "explanation": ann.explanation,
                "created_at": ann.created_at.isoformat() if ann.created_at else None
            })

    return jsonify(result)


@annotate_bp.route("/annotation/<int:annotation_id>", methods=["GET"])
@login_required
def api_get_annotation(annotation_id):
    """Get annotation detail."""
    user = get_current_user()
    annotation = Annotation.query.filter_by(id=annotation_id, user_id=user.id).first()

    if not annotation:
        return jsonify({"error": str(t("api.err_annotation_not_found"))}), 404

    pair = Pair.query.get(annotation.pair_id)
    return jsonify({
        "id": annotation.id,
        "article_title": pair.article_title if pair else None,
        "passage_text": pair.passage_text if pair else None,
        "label": annotation.label,
        "quote": annotation.quote,
        "explanation": annotation.explanation
    })


@annotate_bp.route("/annotation/<int:annotation_id>", methods=["DELETE"])
@login_required
def api_delete_annotation(annotation_id):
    """Delete an annotation."""
    user = get_current_user()
    annotation = Annotation.query.filter_by(id=annotation_id, user_id=user.id).first()

    if not annotation:
        return jsonify({"error": str(t("api.err_annotation_not_found"))}), 404

    try:
        pair = Pair.query.get(annotation.pair_id)
        if pair:
            pair.annotation_count = max(0, pair.annotation_count - 1)
        user.annotations_count = max(0, user.annotations_count - 1)

        db.session.delete(annotation)
        db.session.commit()
        return jsonify({"status": "deleted"})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error deleting annotation")
        return jsonify({"error": str(t("api.err_delete_failed"))}), 500
