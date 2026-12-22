import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.utils import secure_filename

from database.models import (Dataset, FoodBatch, FoodCategory, ModelVersion, PreprocessingRun, SpoilagePrediction,
                             StorageRoom, VerifiedOutcome, utcnow)
from extensions import db
from ml_models.train_model import InsufficientData
from modules import model_management as mm
from modules.authentication import audit, login_required, owned_or_404, write_required
from modules.reference_data import CLASSES
from modules.spoilage_prediction import predict_batch, shelf_life_for_batch
from modules.vision_check import analyze_image

bp = Blueprint("ml", __name__)


# ------------------------------------------------------------------ predictions
@bp.route("/camera-check")
@login_required
def camera_check():
    return render_template("predictions/camera_check.html")


@bp.route("/camera-check", methods=["POST"])
@write_required
def camera_check_analyze():
    upload = request.files.get("image")
    if upload is None or not upload.filename:
        return jsonify(error="Choose an image file or capture one from the camera."), 400
    if upload.mimetype and not upload.mimetype.startswith("image/"):
        return jsonify(error="The selected file is not an image."), 400

    try:
        result = analyze_image(upload.read())
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    return jsonify(result)


@bp.route("/predictions")
@login_required
def predictions():
    uid = g.user.workspace_owner_id
    a = request.args
    q = FoodBatch.query.filter_by(owner_id=uid, lifecycle="in_storage")
    if a.get("room_id", type=int):
        q = q.filter_by(room_id=a.get("room_id", type=int))
    cls = a.get("cls", "")
    if cls == "Unknown":
        q = q.filter(FoodBatch.effective_class.is_(None))
    elif cls in CLASSES:
        q = q.filter(FoodBatch.effective_class == cls)
    batches = q.order_by(FoodBatch.batch_code).all()
    latest = {}
    for b in batches:
        latest[b.id] = (SpoilagePrediction.query.filter_by(batch_id=b.id).order_by(SpoilagePrediction.predicted_at.desc()).first())
    return render_template("predictions/spoilage_prediction.html", batches=batches, latest=latest,
                           model=mm.production_model(uid), args=a,
                           today=utcnow().date(),
                           rooms=StorageRoom.query.filter_by(owner_id=uid, is_active=True).order_by(StorageRoom.code).all(),
                           loads=SpoilagePrediction.loads)


@bp.route("/predictions/run", methods=["POST"])
@write_required
def predictions_run():
    uid = g.user.workspace_owner_id
    bid = request.form.get("batch_id", type=int)
    batches = ([owned_or_404(FoodBatch, bid)] if bid else
               FoodBatch.query.filter_by(owner_id=uid, lifecycle="in_storage").all())
    batch_ids = [b.id for b in batches]
    if batch_ids:
        (SpoilagePrediction.query
         .filter(SpoilagePrediction.batch_id.in_(batch_ids),
                 SpoilagePrediction.status == "insufficient_data")
         .delete(synchronize_session=False))
    ok = 0
    for b in batches:
        try:
            p = predict_batch(b)
            if p is None or p.status != "ok":
                raise RuntimeError("Prediction did not return a classified result.")
            ok += 1
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Prediction could not be saved for batch id=%s (owner id=%s)",
                                         b.id, uid)
            flash("Predictions could not be saved because of a database error.", "danger")
            return redirect(request.referrer or url_for("ml.predictions"))
    audit("prediction_run", "FoodBatch", bid, f"{ok} classified")
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not save prediction run results")
        flash("Predictions could not be saved because of a database error.", "danger")
        return redirect(request.referrer or url_for("ml.predictions"))
    flash(f"Predictions run: {ok} classified.", "success" if ok else "warning")
    return redirect(request.referrer or url_for("ml.predictions"))


@bp.route("/predictions/history")
@login_required
def prediction_history():
    a = request.args
    q = SpoilagePrediction.query.filter_by(owner_id=g.user.workspace_owner_id)
    q = q.filter(SpoilagePrediction.batch_id.isnot(None))
    if a.get("batch"):
        q = q.join(FoodBatch, SpoilagePrediction.batch_id == FoodBatch.id).filter(FoodBatch.batch_code.contains(a["batch"].strip()))
    if a.get("cls") in CLASSES:
        q = q.filter(SpoilagePrediction.predicted_class == a["cls"])
    if a.get("status") in ("ok", "insufficient_data"):
        q = q.filter(SpoilagePrediction.status == a["status"])
    page = db.paginate(q.order_by(SpoilagePrediction.predicted_at.desc()).statement, page=a.get("page", 1, type=int),
                       per_page=int(g.user.prefs.get("page_size", 15)), error_out=False)
    return render_template("predictions/prediction_history.html", page=page, args=a, loads=SpoilagePrediction.loads)


@bp.route("/expiry")
@login_required
def expiry():
    uid = g.user.workspace_owner_id
    batches = (FoodBatch.query.filter_by(owner_id=uid, lifecycle="in_storage")
               .order_by(FoodBatch.expiry_date, FoodBatch.batch_code).all())
    rows = [{"batch": batch, "est": shelf_life_for_batch(batch)} for batch in batches]
    return render_template("predictions/expiry_prediction.html", status=mm.shelf_life_status(uid),
                           rows=rows, today=utcnow().date())


@bp.route("/outcomes", methods=["GET", "POST"])
@login_required
def outcomes():
    uid = g.user.workspace_owner_id
    if request.method == "POST":
        if not g.user.can_write:
            return redirect(url_for("ml.outcomes"))
        batch = owned_or_404(FoodBatch, request.form.get("batch_id", type=int))
        outcome_class = request.form.get("outcome_class", "")
        if outcome_class not in CLASSES:
            flash("Choose a valid verified outcome.", "danger")
            return redirect(url_for("ml.outcomes"))
        try:
            inspected_at = datetime.fromisoformat(request.form.get("inspected_at", ""))
        except ValueError:
            flash("Enter a valid inspection date and time.", "danger")
            return redirect(url_for("ml.outcomes"))
        prediction = (SpoilagePrediction.query
                      .filter_by(batch_id=batch.id, status="ok")
                      .filter(SpoilagePrediction.predicted_at <= inspected_at)
                      .order_by(SpoilagePrediction.predicted_at.desc()).first())
        outcome = VerifiedOutcome(owner_id=uid, batch_id=batch.id,
                                  prediction_id=prediction.id if prediction else None,
                                  outcome_class=outcome_class, inspector_id=g.user.id,
                                  inspected_at=inspected_at, notes=request.form.get("notes", "").strip())
        db.session.add(outcome)
        audit("verified_outcome", "FoodBatch", batch.id, outcome_class)
        db.session.commit()
        flash("Verified outcome saved.", "success")
        return redirect(url_for("ml.outcomes"))

    rows = (VerifiedOutcome.query.filter_by(owner_id=uid)
            .order_by(VerifiedOutcome.inspected_at.desc()).all())
    batches = (FoodBatch.query.filter_by(owner_id=uid)
               .order_by(FoodBatch.batch_code).all())
    return render_template("predictions/outcomes.html", rows=rows, batches=batches, classes=CLASSES,
                           ev=mm.outcome_evaluation(uid), now_local=utcnow().strftime("%Y-%m-%dT%H:%M"))



@bp.route("/preprocessing", methods=["GET", "POST"])
@login_required
def preprocessing():
    uid = g.user.workspace_owner_id
    if request.method == "POST":
        if not g.user.can_write:
            return redirect(url_for("ml.preprocessing"))
        f = request.files.get("file")
        name = request.form.get("name", "").strip()
        if f is None or not f.filename:
            flash("Choose a CSV file to import.", "danger")
        elif f.filename.rsplit(".", 1)[-1].lower() not in current_app.config["ALLOWED_UPLOAD_EXTENSIONS"]:
            flash("Only .csv files are accepted.", "danger")
        elif len(name) < 3:
            flash("Give the dataset a name (at least 3 characters).", "danger")
        else:
            safe = secure_filename(f.filename) or "upload.csv"
            path = Path(current_app.config["UPLOAD_DIR"]) / f"{uuid.uuid4().hex[:10]}_{safe}"
            f.save(path)
            try:
                raw = pd.read_csv(path)
            except Exception:
                path.unlink(missing_ok=True)
                flash("That file could not be read as CSV.", "danger")
                return redirect(url_for("ml.preprocessing"))
            try:
                category_mapping = {}
                for line in request.form.get("category_mapping", "").splitlines():
                    line = line.strip()
                    if "=" not in line:
                        continue
                    source, target = (part.strip() for part in line.split("=", 1))
                    if source and target:
                        category_mapping[source.lower()] = target
                ds, run, report = mm.import_dataframe(
                    uid, raw, name, request.form.get("version", "v1").strip() or "v1",
                    request.form.get("provenance", "").strip(), request.form.get("is_synthetic") == "on", str(path),
                    config={"category_mapping": category_mapping})
                audit("dataset_import", "Dataset", ds.id, name)
                db.session.commit()
                flash("Dataset imported and preprocessed." if not report["errors"] else
                      "Import finished with errors: " + "; ".join(report["errors"]), "success" if not report["errors"] else "danger")
                return redirect(url_for("ml.preprocessing", run=run.id))
            except ValueError as e:
                db.session.rollback()
                flash(str(e), "danger")
    runs = PreprocessingRun.query.filter_by(owner_id=uid).order_by(PreprocessingRun.id.desc()).limit(20).all()
    sel = None
    if request.args.get("run", type=int):
        sel = owned_or_404(PreprocessingRun, request.args.get("run", type=int))
    elif runs:
        sel = runs[0]
    return render_template("preprocessing/data_preprocessing.html", runs=runs, sel=sel,
                           report=sel.loads(sel.report_json) if sel else None)


@bp.route("/datasets/<int:dataset_id>/download")
@login_required
def download_dataset(dataset_id):
    ds = owned_or_404(Dataset, dataset_id)
    if not ds.processed_path or not Path(ds.processed_path).is_file():
        flash("This dataset's cleaned CSV is unavailable.", "danger")
        return redirect(url_for("ml.preprocessing"))
    audit("dataset_download", "Dataset", ds.id, ds.name)
    db.session.commit()
    safe_name = secure_filename(ds.name) or f"dataset_{ds.id}"
    return send_file(ds.processed_path, mimetype="text/csv", as_attachment=True,
                     download_name=f"{safe_name}_cleaned.csv")


@bp.route("/datasets/<int:dataset_id>/delete", methods=["POST"])
@write_required
def delete_dataset(dataset_id):
    ds = owned_or_404(Dataset, dataset_id)
    name = ds.name
    for run in PreprocessingRun.query.filter_by(dataset_id=ds.id).all():
        db.session.delete(run)
    ModelVersion.query.filter_by(dataset_id=ds.id).update({"dataset_id": None})
    for path in (ds.raw_path, ds.processed_path):
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
    db.session.delete(ds)
    audit("dataset_delete", "Dataset", ds.id, name)
    db.session.commit()
    flash(f"Dataset '{name}' deleted.", "success")
    return redirect(url_for("ml.preprocessing"))


@bp.route("/preprocessing/sample", methods=["POST"])
@write_required
def preprocessing_sample():
    ds, run, _ = mm.load_sample_dataset(g.user.workspace_owner_id)
    audit("dataset_sample", "Dataset", ds.id, "bundled synthetic sample")
    db.session.commit()
    flash("Bundled SYNTHETIC sample dataset loaded and preprocessed. It is not real spoilage data.", "warning")
    return redirect(url_for("ml.preprocessing", run=run.id))


# ------------------------------------------------------------------ model management
@bp.route("/models")
@login_required
def models():
    uid = g.user.workspace_owner_id
    prod = mm.production_model(uid)
    return render_template("model_management/model_dashboard.html", prod=prod,
                           datasets=Dataset.query.filter_by(owner_id=uid).order_by(Dataset.id.desc()).all(),
                           versions=ModelVersion.query.filter_by(owner_id=uid).order_by(ModelVersion.id.desc()).limit(5).all(),
                           mt=prod.loads(prod.metrics_json) if prod else None,
                           base=prod.loads(prod.baseline_json) if prod else None,
                           shelf=mm.shelf_life_status(uid), ev=mm.outcome_evaluation(uid))


@bp.route("/models/versions")
@login_required
def model_versions():
    vs = ModelVersion.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(ModelVersion.id.desc()).all()
    return render_template("model_management/model_versions.html", versions=vs, loads=ModelVersion.loads)


@bp.route("/models/train", methods=["POST"])
@write_required
def model_train():
    ds = owned_or_404(Dataset, request.form.get("dataset_id", type=int) or 0)
    try:
        mv = mm.train_candidate(g.user.workspace_owner_id, ds, g.user, seed=request.form.get("seed", 42, type=int))
        db.session.commit()
        if mv.status == "candidate":
            flash(f"Candidate {mv.version_tag} trained and passed acceptance criteria. Review it, then promote.", "success")
        else:
            flash(f"Candidate {mv.version_tag} FAILED the acceptance criteria and cannot be promoted.", "danger")
    except InsufficientData as e:
        db.session.rollback()
        flash(f"Not enough suitable data to train: {e}", "danger")
    return redirect(url_for("ml.model_versions"))


@bp.route("/models/<int:mid>/promote", methods=["POST"])
@write_required
def model_promote(mid):
    mv = owned_or_404(ModelVersion, mid)
    try:
        mm.promote(mv, g.user)
        db.session.commit()
        flash(f"{mv.version_tag} is now the production model. The previous one is kept for rollback.", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("ml.model_versions"))


@bp.route("/models/rollback", methods=["POST"])
@write_required
def model_rollback():
    kind = request.form.get("kind", "classifier")
    try:
        mv = mm.rollback(g.user.workspace_owner_id, kind if kind in ("classifier", "shelf_life") else "classifier", g.user)
        db.session.commit()
        flash(f"Rolled back: {mv.version_tag} is production again.", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("ml.model_versions"))
