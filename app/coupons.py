"""Coupon face values use paise or hundredths of a percent."""
from datetime import datetime
from decimal import Decimal
import re

from .extensions import db


class DiscountCoupon(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False)
    kind = db.Column(db.String(10), nullable=False)
    units = db.Column(db.Integer, nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_by = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self):
        value = f"{self.units / 100:.2f}".rstrip("0").rstrip(".")
        return f"{self.code} · " + (f"₹{value} off" if self.kind == "flat" else f"{value}% off")


class CouponRedemption(db.Model):
    order_id = db.Column(db.Integer, db.ForeignKey("cafe_order.id"), primary_key=True)
    coupon_id = db.Column(db.Integer, db.ForeignKey("discount_coupon.id"), nullable=False, index=True)
    code = db.Column(db.String(32), nullable=False)
    amount_paise = db.Column(db.Integer, nullable=False)
    applied_by = db.Column(db.Integer)
    applied_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    order = db.relationship("CafeOrder", backref=db.backref("coupon_redemption", uselist=False, cascade="all, delete-orphan"))


def new_coupon(form, actor):
    code = form.get("code", "").strip().upper()
    kind = form.get("kind")
    value = form.get("value", "").strip()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,31}", code):
        raise ValueError("Use up to 32 letters, numbers, underscores or hyphens, starting with a letter or number.")
    if kind not in ("flat", "percent") or not re.fullmatch(r"\d{1,7}(?:\.\d{1,2})?", value):
        raise ValueError("Choose a discount type and enter an amount with up to two decimal places.")
    units = int(Decimal(value) * 100)
    if units <= 0 or (kind == "percent" and units >= 10000):
        raise ValueError("Enter a positive discount. Percentages must be below 100%.")
    return DiscountCoupon(code=code, kind=kind, units=units, created_by=actor)


def allocate_discount(coupon, breakdowns):
    """Floor the bill discount to whole rupees once and distribute remaining paise by largest remainder."""
    amounts = [round(row["grand_total"] * 100) for row in breakdowns]
    total = sum(amounts)
    rupees = coupon.units // 100 if coupon.kind == "flat" else total * coupon.units // 1_000_000
    discount = rupees * 100
    if discount >= total:
        raise ValueError("Choose a coupon that leaves a positive amount to pay, or select No coupon.")
    parts = [divmod(amount * discount, total) for amount in amounts]
    shares = [part[0] for part in parts]
    for i in sorted(range(len(parts)), key=lambda i: -parts[i][1])[:discount - sum(shares)]:
        shares[i] += 1
    for row, gross, share in zip(breakdowns, amounts, shares):
        row["grand_total"] = (gross - share) / 100
    return shares
