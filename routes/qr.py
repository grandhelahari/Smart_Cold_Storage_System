from flask import Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, url_for

from database.models import FoodBatch, utcnow
from modules.authentication import login_required, owned_or_404
from modules.qr_generator import make_qr_png
from modules.waste_logic import days_to_expiry

bp = Blueprint("qr", __name__)


def _qr_base_url():
    configured = current_app.config.get("PUBLIC_BASE_URL", "")
    if configured:
        return configured.rstrip("/")
    return request.host_url.rstrip("/")


@bp.route("/qr")
@login_required
def qr_management():
    return redirect(url_for("core.inventory"))


@bp.route("/qr/<int:batch_id>.png")
@login_required
def qr_image(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    qr_path = url_for("qr.batch_by_token", token=b.qr_token)
    png = make_qr_png(f"{_qr_base_url()}{qr_path}")
    disp = "attachment" if request.args.get("download") else "inline"
    return Response(png, mimetype="image/png", headers={
        "Content-Disposition": f'{disp}; filename="qr_{b.batch_code}.png"', "Cache-Control": "private, no-store"})


@bp.route("/b/<token>")
def batch_by_token(token):
    """The QR target. The token is unguessable AND the viewer must be signed in as the owner,
    so a leaked/photographed code reveals nothing to anyone else."""
    b = FoodBatch.query.filter_by(qr_token=token).first()
    if b is None:
        return render_template("error.html", code=404, message="Batch not found"), 404
    if g.get("user") is None:
        flash("Please sign in to continue.", "warning")
        return redirect(url_for("auth.login", next=request.path))
    if b.owner_id != g.user.workspace_owner_id:
        return render_template("error.html", code=404, message="Batch not found"), 404
    return render_template("qr/qr_details.html", batch=b, days_left=days_to_expiry(b.expiry_date, utcnow().date()))
