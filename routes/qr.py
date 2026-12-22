from flask import Blueprint, Response, abort, g, redirect, render_template, request, url_for

from database.models import FoodBatch, utcnow
from modules.authentication import login_required, owned_or_404
from modules.qr_generator import make_qr_png
from modules.waste_logic import days_to_expiry

bp = Blueprint("qr", __name__)


@bp.route("/qr")
@login_required
def qr_management():
    return redirect(url_for("core.inventory"))


@bp.route("/qr/<int:batch_id>.png")
@login_required
def qr_image(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    png = make_qr_png(url_for("qr.batch_by_token", token=b.qr_token, _external=True))
    disp = "attachment" if request.args.get("download") else "inline"
    return Response(png, mimetype="image/png", headers={
        "Content-Disposition": f'{disp}; filename="qr_{b.batch_code}.png"', "Cache-Control": "private, no-store"})


@bp.route("/b/<token>")
@login_required
def batch_by_token(token):
    """The QR target. The token is unguessable AND the viewer must be signed in as the owner,
    so a leaked/photographed code reveals nothing to anyone else (404, same as a bad token)."""
    b = FoodBatch.query.filter_by(qr_token=token).first()
    if b is None or b.owner_id != g.user.workspace_owner_id:
        abort(404)
    return render_template("qr/qr_details.html", batch=b, days_left=days_to_expiry(b.expiry_date, utcnow().date()))
