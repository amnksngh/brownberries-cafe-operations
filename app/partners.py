"""Partner delivery links, immutable commercial terms and commission accounting."""
import json
import re
import secrets
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from io import BytesIO

import qrcode
from itsdangerous import BadSignature, URLSafeTimedSerializer
from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, send_file, session, url_for)
from sqlalchemy.exc import IntegrityError

from .auth_helpers import roles_required, user_has_any_role, user_has_permission
from .extensions import db
from .models import CafeOrder, CafeTable, TimestampMixin

from .deploy_config import load_deployment_config

bp = Blueprint("partners", __name__, url_prefix="/partners")


def cafe_contact():
    return load_deployment_config(current_app.instance_path).get("CAFE_CONTACT_PHONE") or "9236056450"


class Partner(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(40), nullable=False, unique=True)
    address = db.Column(db.String(190), nullable=False)
    contact = db.Column(db.String(80), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    offers = db.relationship("PartnerOffer", order_by="PartnerOffer.id")
    multiple = db.Column(db.Boolean, nullable=False, default=False)
    commission = db.Column(db.Integer, nullable=False, default=1000)  # basis points
    fee = db.Column(db.Integer, nullable=False, default=0)  # paise
    minimum_order = db.Column(db.Integer, nullable=False, default=0, server_default="0")  # paise
    packaging_unit = db.Column(db.Integer, nullable=False, default=0, server_default="0")  # paise per unit
    kind = db.Column(db.String(12), nullable=False, default="none")
    units = db.Column(db.Integer, nullable=False, default=0)
    threshold = db.Column(db.Integer, nullable=False, default=0)
    locations = db.relationship("PartnerLocation", backref="partner", order_by="PartnerLocation.id")


class PartnerOffer(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    partner_id = db.Column(db.ForeignKey("partner.id"), nullable=False, index=True)
    name = db.Column(db.String(40), nullable=False)
    kind = db.Column(db.String(12), nullable=False)
    units = db.Column(db.Integer, nullable=False)
    threshold = db.Column(db.Integer, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    __table_args__ = (db.UniqueConstraint("partner_id", "name"),)


def offers_for(p):
    options = []
    if p.kind != "none":
        options.append(dict(key="primary", name="Partner offer", kind=p.kind, units=p.units, threshold=p.threshold))
    for offer in p.offers:
        if offer.active:
            options.append(dict(key=str(offer.id), name=offer.name, kind=offer.kind,
                                units=offer.units, threshold=offer.threshold))
    return options


class PartnerLocation(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    partner_id = db.Column(db.ForeignKey("partner.id"), nullable=False)
    label = db.Column(db.String(24), nullable=False)
    slug = db.Column(db.String(64), unique=True, nullable=False,
                     default=lambda: "partner-" + secrets.token_urlsafe(24))
    active = db.Column(db.Boolean, nullable=False, default=True)
    __table_args__ = (db.UniqueConstraint("partner_id", "label"),)

    @property
    def enabled(self):
        return self.active and self.partner.active and (self.partner.multiple or self.label == "Reception")

    @property
    def link(self):
        base = current_app.config.get("PUBLIC_BASE_URL") or request.host_url
        return base.rstrip("/") + url_for("main.table_qr_page", slug=self.slug)

    def terms(self):
        p = self.partner
        return dict(partner_id=p.id, location_id=self.id, business=p.name, location=self.label,
                    kind=p.kind, units=p.units, threshold=p.threshold, fee=p.fee, packaging_unit=p.packaging_unit, commission=p.commission)


class PartnerPayout(db.Model):
    order_id = db.Column(db.ForeignKey("cafe_order.id"), primary_key=True)
    amount = db.Column(db.Integer, nullable=False)
    reference = db.Column(db.String(100), nullable=False)
    recorded_by = db.Column(db.ForeignKey("user.id"), nullable=False)
    recorded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


def price_partner_order(terms, food, quantity=0):
    """All amounts in paise. Floor discounts to rupees, round commission to paise."""
    kind, units = terms["kind"], terms["units"]
    discount = 0
    if kind == "percent":
        discount = food * units // 10000
    elif kind == "flat" or (kind == "conditional" and food > terms["threshold"]):
        discount = units
    if kind == "conditional" and food <= terms.get("threshold", 0):
        discount = 0
    discount = min(discount, food) // 100 * 100
    net = food - discount
    packaging = terms.get("packaging_unit", 0) * quantity if food else 0
    return dict(terms, food=food, discount=discount, earned=(net * terms["commission"] + 5000) // 10000,
                packaging=packaging, due=net + packaging + (terms["fee"] if food else 0))


def _receipt_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="partner-receipt")


def receipt_token(order):
    return _receipt_signer().dumps(order.id)


def check_receipt_access(order):
    if not order.partner_data or session.get("partner_confirmation") == order.id:
        return
    actor = getattr(g, "current_user", None)
    if actor and (user_has_any_role(actor, "admin", "manager", "cashier")
                  or user_has_permission(actor, "can_manage_cashier")):
        return
    try:
        if _receipt_signer().loads(request.args.get("ticket", ""), max_age=86400) == order.id:
            return
    except BadSignature:
        pass
    abort(404)


def location_for(slug):
    loc = PartnerLocation.query.filter_by(slug=slug).first_or_404()
    if not loc.enabled:
        abort(410, "This partner ordering link is paused.")
    return loc


def guest_context(loc):
    terms = loc.terms()
    key = secrets.token_urlsafe(20)
    session["partner_cart"] = [key, loc.id, loc.updated_at.isoformat(), loc.partner.updated_at.isoformat()]
    return dict(key=key, contact_phone=cafe_contact(), address=loc.partner.address, offers=offers_for(loc.partner), fee=terms["fee"],
                packaging_unit=loc.partner.packaging_unit, minimum_order=loc.partner.minimum_order)


def _number(field, maximum):
    try:
        value = Decimal(request.form.get(field) or "0")
        if value.is_finite() and 0 <= value <= maximum and value == value.quantize(Decimal(".01")):
            return int(value * 100)
    except (InvalidOperation, ValueError):
        pass
    raise ValueError(f"Invalid {field}. Use 0 to {maximum} with up to two decimal places.")


def _field(key, limit):
    return _validated_text(request.form.get(key, ""), key, limit)


def _validated_text(raw, key, limit):
    value = " ".join(raw.split())
    if not value or len(value) > limit or any(c in value for c in "<>") or value.startswith("="):
        raise ValueError(f"Enter a valid {key} (up to {limit} characters).")
    return value


def _coordinates(p):
    lat, lng = [request.form.get(k, "").strip() for k in ("latitude", "longitude")]
    if not lat and not lng:
        p.latitude = p.longitude = None
        return
    try:
        lat, lng = float(lat), float(lng)
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            p.latitude, p.longitude = round(lat, 7), round(lng, 7)
            return
    except ValueError:
        pass
    raise ValueError("Enter both latitude (−90 to 90) and longitude (−180 to 180), or clear both.")


def _save_offer(p):
    oid = request.form.get("offer_id")
    offer = PartnerOffer(partner_id=p.id) if not oid else PartnerOffer.query.filter_by(id=oid,partner_id=p.id).first_or_404()
    offer.name = _field("coupon", 40).upper()
    if offer.name == "PARTNER OFFER":
        raise ValueError("Choose another coupon name.")
    offer.kind = request.form.get("kind")
    if offer.kind not in ("flat", "percent"):
        raise ValueError("Choose a discount type.")
    offer.units = _number("units", Decimal("99.99") if offer.kind=="percent" else 100000)
    if not offer.units or (offer.kind=="flat" and offer.units < 100):
        raise ValueError("Enter a positive discount of at least ₹1 or 0.01%.")
    offer.threshold = _number("threshold", 1000000)
    offer.active = "enabled" in request.form
    db.session.add(offer)
    p.updated_at = datetime.utcnow()


def _save(p):
    if "latitude" in request.form or "longitude" in request.form:
        _coordinates(p)
    p.name = _field("name", 40)
    p.address = _field("address", 190)
    p.contact = _field("contact", 80)
    p.multiple = "multiple" in request.form
    p.active = "active" in request.form
    p.fee = _number("fee", 10000)
    if "packaging_unit" in request.form:
        p.packaging_unit = _number("packaging_unit", 10000)
    if "minimum_order" in request.form:
        p.minimum_order = _number("minimum_order", 100000)
    p.commission = _number("commission", 100)
    p.kind = request.form.get("kind")
    if p.kind not in {"none", "percent", "flat", "conditional"}:
        raise ValueError("Select a valid discount.")
    p.units = _number("units", Decimal("99.99") if p.kind == "percent" else 100000) if p.kind != "none" else 0
    p.threshold = _number("threshold", 1000000) if p.kind == "conditional" else 0
    if p.kind != "none" and not p.units:
        raise ValueError("Set a positive discount or choose None.")


def _report(records):
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    try:
        start = date.fromisoformat(request.args.get("start") or today.replace(day=1).isoformat())
        end = date.fromisoformat(request.args.get("end") or today.isoformat())
        if start > end:
            raise ValueError
    except ValueError:
        flash("Choose a valid date range. Showing this month.", "error")
        start, end = today.replace(day=1), today
    totals = dict(count=0, food=0, discount=0, packaging=0, fee=0, due=0, earned=0, paid=0)
    locations, coupons, days = {}, {}, {}
    for order, payout in records:
        day = (order.paid_at + timedelta(hours=5, minutes=30)).date()
        if not start <= day <= end:
            continue
        d = order.partner_data
        totals["count"] += 1
        totals["packaging"] += d.get("packaging", 0)
        for key in ("food", "discount", "fee", "due", "earned"):
            totals[key] += d[key]
        totals["paid"] += payout.amount if payout else 0
        label = d.get("coupon") or "Original offer" if d["discount"] else "No coupon"
        for group, key in ((locations,d["location"]), (coupons,label), (days,day)):
            row = group.setdefault(key, dict(count=0, sales=0, discount=0, earned=0))
            row["count"] += 1
            row["sales"] += d["due"]
            row["discount"] += d["discount"]
            row["earned"] += d["earned"]
    return dict(start=start, end=end, totals=totals, locations=locations, coupons=coupons,
                days=days, peak=max((r["sales"] for r in days.values()), default=0) or 1)


@bp.route("/section/<section>", methods=["GET", "POST"])
@bp.route("", methods=["GET", "POST"])
@roles_required("admin")
def manage(section=None):
    section = section or request.args.get("section", "performance")
    if section not in {"performance", "settings", "locations", "coupons", "new"}:
        abort(404)
    csrf = session.setdefault("partners_csrf", secrets.token_hex(24))
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf", "").encode(), csrf.encode()):
            abort(400)
        action = request.form.get("action")
        p = Partner() if action == "create" else Partner.query.get_or_404(request.form.get("id", type=int))
        target = {"create": "locations", "save": "settings", "offer": "coupons",
                  "payout": "performance"}.get(action, "locations")
        try:
            if action in ("create", "save"):
                _save(p)
                if action == "create":
                    p.locations.append(PartnerLocation(label="Reception"))
                    db.session.add(p)
            elif action == "offer":
                _save_offer(p)
            elif action == "location":
                if not p.multiple and "enable_multiple" not in request.form:
                    raise ValueError("Enable additional QR codes first.")
                labels = [_validated_text(line, "location", 24)
                          for line in request.form.get("label", "").splitlines() if line.strip()]
                if not labels:
                    raise ValueError("Enter at least one location.")
                seen = {loc.label.casefold() for loc in p.locations}
                for label in labels:
                    if label.casefold() in seen:
                        raise ValueError(f"Duplicate location: {label}. No codes were added.")
                    seen.add(label.casefold())
                p.multiple = True
                p.locations.extend(PartnerLocation(label=label) for label in labels)
            elif action == "delete_qr":
                removed = PartnerLocation.query.filter_by(
                    partner_id=p.id, id=request.form.get("loc", type=int),
                    slug=request.form.get("confirm_slug")
                ).delete(synchronize_session=False)
                if not removed:
                    raise ValueError("QR changed or already deleted. Refresh and try again.")
            elif action in ("toggle", "rotate"):
                loc = PartnerLocation.query.filter_by(partner_id=p.id, id=request.form.get("loc", type=int)).first_or_404()
                if action == "toggle":
                    loc.active = not loc.active
                else:
                    if request.form.get("confirm_slug") != loc.slug:
                        raise ValueError("Refresh the page and confirm replacement of the current QR.")
                    loc.slug = "partner-" + secrets.token_urlsafe(24)
            elif action == "payout":
                order = CafeOrder.query.get_or_404(request.form.get("order", type=int))
                d = order.partner_data or {}
                if not order.paid_at or order.status != "paid" or d.get("partner_id") != p.id or not d["earned"]:
                    abort(409)
                db.session.add(PartnerPayout(order_id=order.id, amount=d["earned"],
                                            reference=_field("reference", 100), recorded_by=g.current_user.id))
            else:
                abort(400)
            db.session.commit()
            flash("QR deleted." if action == "delete_qr" else "Partner records updated.", "success")
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else "Already recorded. Check the business or payment.", "error")
            if action == "create":
                return redirect(url_for(".manage", section="new"))
        return redirect(url_for(".manage", section=target, id=p.id))
    selected = request.args.get("id", type=int) if section != "new" else None
    businesses = (Partner.query.with_entities(Partner.id, Partner.name, Partner.active)
                  .order_by(Partner.name).all()) if section != "new" else []
    if selected is None and businesses:
        selected = businesses[0].id
    partner = Partner.query.get_or_404(selected) if selected else None
    records = []
    if partner and section == "performance":
        records = (db.session.query(CafeOrder, PartnerPayout)
                   .outerjoin(PartnerPayout, PartnerPayout.order_id == CafeOrder.id)
                   .filter(CafeOrder.partner_data["partner_id"].as_integer() == partner.id,
                           CafeOrder.status == "paid", CafeOrder.paid_at.is_not(None)).order_by(CafeOrder.paid_at.desc()).all())
    earned = sum(o.partner_data["earned"] for o, _ in records)
    paid = sum(r.amount for _, r in records if r)
    from .cafe import _format_ist
    return render_template("cafe/partners.html", local_time=_format_ist,
                           p=partner, csrf=csrf, records=records, earned=earned, paid=paid,
                           report=_report(records) if partner and section == "performance" else None,
                           businesses=businesses, active_section=section)


@bp.get("/qr/<int:loc_id>")
@roles_required("admin")
def qr(loc_id):
    loc = PartnerLocation.query.get_or_404(loc_id)
    buf = BytesIO()
    qrcode.make(loc.link, box_size=14, border=4).save(buf, format="PNG")
    buf.seek(0)
    response = send_file(buf, mimetype="image/png", download_name=f"{loc.partner.name}-{loc.label}.png",
                         as_attachment="download" in request.args)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def checkout(slug):
    from .cafe import (_parse_line_items_from_request, _order_cutoff_message,
                       _get_qr_guest_user_id, create_cafe_order)
    loc = location_for(slug)
    key = request.form.get("partner_key", "")
    if session.get("partner_cart") != [key, loc.id, loc.updated_at.isoformat(), loc.partner.updated_at.isoformat()]:
        abort(409, "This session or the partner offer changed. Please reopen the QR code.")
    try:
        cutoff = _order_cutoff_message("qr")
        if cutoff:
            raise ValueError(cutoff)
        name = _field("guest", 60)
        phone = _field("mobile", 10)
        if not re.fullmatch(r"[6-9][0-9]{9}", phone):
            raise ValueError("Enter a 10-digit Indian mobile number.")
        try:
            raw = json.loads(request.form.get("cart_payload", "[]"))
        except ValueError:
            raise ValueError("Invalid cart. Refresh the menu.") from None
        if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
            raise ValueError("Please review your cart.")
        for row in raw:
            if (not isinstance(row, dict) or not isinstance(row.get("size_label", ""), str)
                    or type(row.get("quantity")) is not int or not 1 <= row["quantity"] <= 100
                    or not str(row.get("menu_item_id", "")).isdigit()
                    or len(str(row["menu_item_id"])) > 10
                    or row.get("is_parcel") or len(str(row.get("unit_price", ""))) > 20):
                raise ValueError("Invalid cart item.")
        rows = _parse_line_items_from_request()
        if len(rows) != len(raw):
            raise ValueError("An item is unavailable. Refresh the menu.")
        lines = []
        for item, qty, _, size, _ in rows:
            choices = {s["size"]: s["price"] for s in json.loads(item.size_pricing_json or "[]")} if item.has_size_variants else {}
            if (choices and size not in choices) or (not choices and size):
                raise ValueError("Choose an available size.")
            lines.append((item, qty, False, size, choices.get(size, item.price)))
        terms = loc.terms()
        food = sum(round(float(row[4])*100)*row[1] for row in lines)
        minimum = loc.partner.minimum_order
        if food < minimum:
            raise ValueError(f"Minimum order ₹{minimum/100:.2f}. Add ₹{(minimum-food)/100:.2f} more in items.")
        selection = request.form.getlist("partner_coupon")
        if len(selection) > 1:
            raise ValueError("Choose only one guest coupon.")
        chosen = selection[0] if selection else ""
        terms.update(kind="none", units=0, threshold=0, coupon="")
        if chosen:
            offer = next((o for o in offers_for(loc.partner) if o["key"] == chosen), None)
            if not offer:
                raise ValueError("That coupon is no longer available.")
            terms.update(kind=offer["kind"], units=offer["units"], threshold=offer["threshold"],
                         coupon=offer["name"], coupon_key=chosen)
        quote = price_partner_order(terms, food, sum(row[1] for row in lines))
        if chosen and not quote["discount"]:
            raise ValueError("The food subtotal does not qualify for this coupon.")
        if not food or quote["due"] <= 0 or str(quote["due"]) != request.form.get("quoted_paise"):
            raise ValueError("Check the updated prices and total before ordering.")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    guest = _get_qr_guest_user_id()
    table = CafeTable(active=False, metadata_note="internal:partner", qr_slug="dispatch-" + key,
                      name=f"{loc.partner.name} / {loc.label} · {key[:8]}", service_charge_opt_out_requested=True)
    db.session.add(table)
    try:
        db.session.flush()
        order = create_cafe_order(table.id, guest, lines, status="pending_approval", is_delivery=True,
                                  delivery_customer_name=name, delivery_customer_mobile=phone,
                                  delivery_address=loc.partner.address, partner_data=terms,
                                  delivery_lat=loc.partner.latitude, delivery_lng=loc.partner.longitude)
    except IntegrityError:
        db.session.rollback()
        abort(409, "This order may already have been received. Check before ordering again.")
    session.pop("partner_cart", None)
    session["partner_confirmation"] = order.id
    return redirect(url_for("cafe.partners.confirmation"))


@bp.get("/confirmation")
def confirmation():
    order = CafeOrder.query.get_or_404(session.get("partner_confirmation"))
    if not order.partner_data:
        abort(404)
    return render_template("cafe/partner_confirmation.html", order=order, hide_staff_nav=True,
                           contact_phone=cafe_contact())
