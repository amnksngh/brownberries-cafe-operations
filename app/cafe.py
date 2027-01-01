import json
import calendar
import math
import os
import re
import secrets
from datetime import date, datetime, timedelta, time
from io import BytesIO
from uuid import uuid4
from zoneinfo import ZoneInfo

import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps
from sqlalchemy.exc import IntegrityError
from .coupons import DiscountCoupon, CouponRedemption, new_coupon, allocate_discount
from .stat_reports import limit_reports
from flask import Blueprint, Response, current_app, flash, g, has_request_context, jsonify, redirect, render_template, request, session, url_for
from openpyxl import Workbook
from sqlalchemy.orm import joinedload
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .attendance_logic import (
    ATTENDANCE_STATUS_OPTIONS,
    SELF_LEAVE_TYPE_OPTIONS,
    attendance_datetime_for,
    attendance_flags_for_row,
    attendance_pay_fraction,
    attendance_status_label,
    aggregate_attendance_rows,
    build_attendance_summary,
    refresh_attendance_row,
    worked_minutes_for_row,
    worked_hours_for_row,
)
from .auth_helpers import login_required, roles_required, user_has_any_role, user_has_permission
from .deploy_config import load_deployment_config, save_deployment_config
from .extensions import db, socketio
from .inventory_control import (
    closing_metrics,
    convert_quantity,
    coverage_metrics,
    stock_band,
)
from .reusable_inventory import (
    reported_loss_split,
    reusable_count_change,
    reusable_stock_composition,
    shared_loss_allocations,
    weighted_average_unit_price,
)
from .leave_logic import (
    apply_leave_decision,
    business_today,
    calculate_leave_duration,
    ensure_leave_defaults,
    leave_dashboard_context,
    leave_policy,
    run_leave_maintenance,
    validate_leave_request,
    weekly_off_config,
)
from .menu_schedule import menu_item_window_is_open, menu_period_settings
from .menu_deletion import menu_deletion_blockers
from .menu_classification import SERVING_HOURS_OPTIONS, is_customer_visible, navigation_label, navigation_filter_options, apply_navigation_filter
from .payment_summary import summarize_payments
from .menu_navigation import (
    COLLECTION_KINDS,
    build_menu_navigation,
    load_menu_navigation_configuration,
    recent_paid_item_frequency,
)
from .models import (
    CafeFeedback,
    CafeFeedbackItem,
    CafeOrder,
    CafeOrderItem,
    CafeTable,
    CashCounterEntry,
    CashCounterDeletionLog,
    InventoryCategory,
    InventoryExpenseLog,
    InventoryItem,
    InventoryMovement,
    InventoryDailyClosing,
    InventoryPurchase,
    InventoryPurchaseLine,
    InventoryRecipe,
    InventoryRecipeItem,
    InventoryToPurchase,
    InventoryVendor,
    InventoryWastage,
    ReusableInventoryAsset,
    ReusableInventoryCount,
    ReusableInventoryLossAllocation,
    ReusableInventoryLossEvent,
    ReusableInventoryPurchase,
    MenuCategory,
    MenuItem,
    MenuNavGroup,
    MenuNavSection,
    MenuType,
    OperationalDailyOwnershipOverride,
    OperationalDailyOwnershipParticipant,
    OperationalItem,
    StaffAttendance,
    StaffDocument,
    UserType,
    StaffLeaveRequest,
    StaffProfile,
    CompanyHoliday,
    LeaveBalance,
    LeaveTransaction,
    RoleLeaveRule,
    StaffNotification,
    AttendanceRuleBook,
    TableBooking,
    User,
    Workstation,
    WorkstationGroup,
)
from .operational_responsibility import (
    DAILY_OWNERSHIP_REASON_LABELS,
    DAILY_OWNERSHIP_REASONS,
    active_daily_ownership_override,
    apply_daily_ownership_override,
    named_responsibility_summary,
    restore_default_daily_ownership,
    set_daily_ownership_override,
    snapshot_active_daily_ownership,
)
from .sms_gateway import send_sms_from_config
from .staff_lifecycle import retire_staff_account
from .rulebook import ensure_rulebook_default, next_rulebook_version

from .partners import bp as partners_bp, price_partner_order, receipt_token, check_receipt_access, cafe_contact
bp = Blueprint("cafe", __name__, url_prefix="/cafe")
bp.register_blueprint(partners_bp)

DEFAULT_ROLE_OPTIONS = (
    "owner",
    "admin",
    "manager",
    "accountant",
    "cashier",
    "staff",
    "server",
    "chef",
    "barista",
    "librarian",
    "inventory_manager",
    "cleaner",
    "delivery_partner",
)
STAFF_ROLES = DEFAULT_ROLE_OPTIONS
DEFAULT_WORKSTATIONS = (
    ("kitchen", "Kitchen"),
    ("barista", "Barista Counter"),
)
WORKSTATION_COLOR_PALETTE = (
    "#6f4a35",
    "#2d7070",
    "#d4a574",
    "#8f6c96",
    "#4d8b53",
    "#9b5b5b",
    "#567fb5",
    "#a38656",
)
IST_TZ = ZoneInfo("Asia/Kolkata")
UTC_TZ = ZoneInfo("UTC")
PROTECTED_MENU_CATEGORY_NAMES = {"other", "utility", "breakfast"}
BREAKFAST_CATEGORY_NAME = "breakfast"
ITEM_PREP_STATUSES = ("pending", "preparing", "ready", "served")
DEFAULT_ATTENDANCE_CAFE_LAT = 25.207989477704068
DEFAULT_ATTENDANCE_CAFE_LNG = 80.87374457551877
DEFAULT_ATTENDANCE_RADIUS_METERS = 120.0
DEFAULT_RECEIPT_LOCATION = "Chitrakoot, Uttar Pradesh"
STAFF_CALL_COOLDOWN_SECONDS = 5 * 60
CASH_NOTE_DENOMINATIONS = (500, 200, 100, 50, 20, 10, 5)
CASH_COIN_DENOMINATIONS = (20, 10, 5, 2, 1)
CASH_DENOMINATION_KEYS = tuple(
    [f"note_{value}" for value in CASH_NOTE_DENOMINATIONS]
    + [f"coin_{value}" for value in CASH_COIN_DENOMINATIONS]
)
CASH_DENOMINATION_VALUES = {
    **{f"note_{value}": value for value in CASH_NOTE_DENOMINATIONS},
    **{f"coin_{value}": value for value in CASH_COIN_DENOMINATIONS},
}
CASH_COUNTER_REASON_OPTIONS = (
    "Customer Payment",
    "Return to Customer",
    "Cafe Expenses",
    "Return from Expenses",
    "Handover to Owner",
)


def _inventory_closing_snapshots(closing_date):
    """Fetch today's and the most recent preceding closing in two queries."""
    current = InventoryDailyClosing.query.filter_by(closing_date=closing_date).order_by(InventoryDailyClosing.id.asc()).all()
    latest = (
        db.session.query(
            InventoryDailyClosing.item_id,
            db.func.max(InventoryDailyClosing.closing_date).label("closing_date"),
        )
        .filter(InventoryDailyClosing.closing_date < closing_date)
        .group_by(InventoryDailyClosing.item_id)
        .subquery()
    )
    previous = InventoryDailyClosing.query.join(
        latest,
        db.and_(InventoryDailyClosing.item_id == latest.c.item_id,
                InventoryDailyClosing.closing_date == latest.c.closing_date),
    ).order_by(InventoryDailyClosing.id.asc()).all()
    # Retain the first row if a legacy database has duplicate same-day entries.
    current_map, previous_map = {}, {}
    for row in current:
        current_map.setdefault(row.item_id, row)
    for row in previous:
        previous_map.setdefault(row.item_id, row)
    return current_map, previous_map


def _slugify_workstation(value: str) -> str:
    value = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(value or "").strip())
    slug = "-".join(part for part in value.split("-") if part)
    return slug[:40]


def _all_workstation_groups(include_inactive: bool = False):
    _ensure_workstations_seeded()
    query = WorkstationGroup.query
    if not include_inactive:
        query = query.filter_by(active=True)
    return query.order_by(WorkstationGroup.display_order.asc(), WorkstationGroup.name.asc()).all()


def _workstation_group_slug_set(include_inactive: bool = False) -> set[str]:
    return {group.slug for group in _all_workstation_groups(include_inactive=include_inactive) if group.slug}


def _ensure_workstations_seeded():
    # Startup handles first-install examples. Reads must never recreate deleted stations.
    return


def _all_workstations(include_inactive: bool = False):
    _ensure_workstations_seeded()
    # GET-only, request-local caching avoids hundreds of repeated lookups in
    # sales/stock loops without hiding edits made by a later request.
    cacheable = has_request_context() and request.method == "GET"
    cache = g.setdefault("workstation_rows", {}) if cacheable else {}
    if include_inactive in cache:
        return cache[include_inactive]
    query = Workstation.query
    if not include_inactive:
        query = query.filter_by(active=True)
    rows = query.order_by(Workstation.display_order.asc(), Workstation.name.asc()).all()
    cache[include_inactive] = rows
    return rows


def _chef_options(include_inactive: bool = False) -> list[User]:
    """Return active staff who can be accountable for menu preparation.

    A menu item's preparation responsibility is not limited to the kitchen:
    Baristas own beverage and counter-prepared items as well. Keep the helper
    name for compatibility with the existing review/statistics payloads while
    applying the shared Chef-or-Barista rule in one place.
    """
    users = User.query.order_by(User.full_name.asc(), User.email.asc()).all()
    result: list[User] = []
    for user in users:
        if not include_inactive and not user.active:
            continue
        if user.has_role("chef") or user.has_role("barista"):
            result.append(user)
    return result


def _is_preparation_responsibility_user(user: User | None) -> bool:
    return bool(user and (user.has_role("chef") or user.has_role("barista")))


def _workstation_slug_set(include_inactive: bool = False) -> set[str]:
    return {station.slug for station in _all_workstations(include_inactive=include_inactive) if station.slug}


def _normalize_prep_station(value: str | None) -> str:
    station = (value or "").strip().lower()
    return station if station in _workstation_slug_set(include_inactive=True) else ""


def _workstation_display_name(slug: str | None) -> str:
    normalized = (slug or "").strip().lower()
    if not normalized:
        return "No Workstation"
    for station in _all_workstations(include_inactive=True):
        if station.slug == normalized:
            return station.name
    return normalized.replace("-", " ").title()


def _station_action_label(slug: str | None, display_name: str | None = None) -> str:
    probe = f"{slug or ''} {display_name or ''}".lower()
    if "barista" in probe or "brew" in probe or "coffee" in probe:
        return "Brewing"
    return "Preparing"


def _inventory_area_options(include_all: bool = False) -> list[dict]:
    options = []
    if include_all:
        options.append({"value": "all", "label": "All"})
    for station in _all_workstations(include_inactive=True):
        options.append({"value": station.slug, "label": station.name})
    options.append({"value": "cafe", "label": "Cafe"})
    return options


def _reusable_area_options(include_all: bool = False) -> list[dict]:
    options = []
    if include_all:
        options.append({"value": "all", "label": "All areas", "kind": "all"})
    options.append({"value": "cafe", "label": "Entire Cafe", "kind": "cafe"})
    for group in _all_workstation_groups(include_inactive=True):
        options.append(
            {
                "value": f"group:{group.slug}",
                "label": f"Group · {group.name}",
                "kind": "group",
            }
        )
    for station in _all_workstations(include_inactive=True):
        options.append(
            {
                "value": f"station:{station.slug}",
                "label": station.name,
                "kind": "station",
            }
        )
    return options


def _normalize_reusable_area(value: str | None, default: str = "cafe") -> str:
    raw = (value or default or "cafe").strip().lower()
    allowed = {row["value"] for row in _reusable_area_options(include_all=False)}
    return raw if raw in allowed else "cafe"


def _reusable_area_label(value: str | None) -> str:
    normalized = (value or "cafe").strip().lower()
    return next(
        (
            row["label"]
            for row in _reusable_area_options(include_all=False)
            if row["value"] == normalized
        ),
        "Entire Cafe",
    )


def _eligible_shared_loss_staff() -> list[User]:
    """Active staff snapshot used when an asset shortage was not reported."""
    excluded_emails = {
        "qr.guest@brownberries.local",
        "delivery.guest@brownberries.local",
    }
    eligible = []
    for user in User.query.filter_by(active=True).order_by(User.id.asc()).all():
        if (user.email or "").strip().lower() in excluded_emails:
            continue
        if user.has_role("admin") or not _is_staff_user(user):
            continue
        if user.staff_profile and user.staff_profile.archived:
            continue
        eligible.append(user)
    return eligible


def _record_reusable_loss_event(
    *,
    asset: ReusableInventoryAsset,
    count_row: ReusableInventoryCount,
    loss_type: str,
    responsible_user: User | None,
    created_by_user: User | None,
    note: str | None = None,
) -> ReusableInventoryLossEvent | None:
    """Create the policy and staff-liability snapshot for one stock-loss count."""
    quantity = max(0, int(count_row.lost_quantity or 0))
    if quantity <= 0:
        return None
    normalized_type = (
        "reported_breakage" if loss_type == "reported_breakage" else "unreported_shortage"
    )
    unit_price = round(float(count_row.unit_price_snapshot or 0), 2)
    total_loss_value = round(quantity * unit_price, 2)
    event = ReusableInventoryLossEvent(
        asset_id=asset.id,
        count=count_row,
        loss_date=count_row.count_date,
        loss_type=normalized_type,
        quantity=quantity,
        unit_price_snapshot=unit_price,
        total_loss_value=total_loss_value,
        area_scope_snapshot=count_row.area_scope_snapshot or asset.area_scope,
        responsible_user_id=(
            responsible_user.id if normalized_type == "reported_breakage" and responsible_user else None
        ),
        created_by_user_id=created_by_user.id if created_by_user else None,
        note=(note or "").strip()[:500] or None,
    )
    db.session.add(event)
    db.session.flush()

    if normalized_type == "reported_breakage" and responsible_user:
        split = reported_loss_split(total_loss_value)
        event.staff_charge_total = split["staff_charge"]
        event.cafe_share_amount = split["cafe_share"]
        event.shared_staff_count = 1
        if split["staff_charge"] > 0:
            db.session.add(
                ReusableInventoryLossAllocation(
                    loss_event_id=event.id,
                    user_id=responsible_user.id,
                    charge_amount=split["staff_charge"],
                    share_percent=50.0,
                    settlement_status="pending",
                )
            )
        return event

    eligible_staff = _eligible_shared_loss_staff()
    allocations = shared_loss_allocations(
        total_loss_value, [user.id for user in eligible_staff]
    )
    event.shared_staff_count = len(allocations)
    event.staff_charge_total = round(
        sum(float(row["charge_amount"]) for row in allocations), 2
    )
    event.cafe_share_amount = round(
        max(0.0, total_loss_value - event.staff_charge_total), 2
    )
    for row in allocations:
        db.session.add(
            ReusableInventoryLossAllocation(
                loss_event_id=event.id,
                user_id=int(row["user_id"]),
                charge_amount=float(row["charge_amount"]),
                share_percent=float(row["share_percent"]),
                settlement_status="pending",
            )
        )
    return event


def _record_reported_reusable_breakage(
    *,
    asset: ReusableInventoryAsset,
    quantity: int,
    loss_date: date,
    responsible_user: User,
    created_by_user: User,
    note: str | None,
) -> ReusableInventoryLossEvent:
    quantity_before = max(0, int(asset.current_quantity or 0))
    current_quantity = quantity_before - quantity
    metrics = reusable_count_change(
        quantity_before, current_quantity, asset.average_unit_price
    )
    count_note = f"Reported breakage by {responsible_user.full_name}" + (
        f": {note.strip()}" if note and note.strip() else ""
    )
    count_row = ReusableInventoryCount(
        asset_id=asset.id,
        count_date=loss_date,
        unit_price_snapshot=round(float(asset.average_unit_price or 0), 2),
        area_scope_snapshot=asset.area_scope,
        note=count_note[:255],
        created_by_user_id=created_by_user.id,
    )
    for key, value in metrics.items():
        setattr(count_row, key, value)
    db.session.add(count_row)
    asset.current_quantity = current_quantity
    event = _record_reusable_loss_event(
        asset=asset,
        count_row=count_row,
        loss_type="reported_breakage",
        responsible_user=responsible_user,
        created_by_user=created_by_user,
        note=note,
    )
    return event


def _latest_reusable_activity_date(asset_id: int) -> date | None:
    latest_purchase_date = db.session.query(
        db.func.max(ReusableInventoryPurchase.purchase_date)
    ).filter(ReusableInventoryPurchase.asset_id == asset_id).scalar()
    latest_count_date = db.session.query(
        db.func.max(ReusableInventoryCount.count_date)
    ).filter(ReusableInventoryCount.asset_id == asset_id).scalar()
    return max(
        [value for value in (latest_purchase_date, latest_count_date) if value],
        default=None,
    )


def _inventory_area_name_map() -> dict[str, str]:
    return {row["value"]: row["label"] for row in _inventory_area_options(include_all=False)}


def _normalize_inventory_area(value: str | None, default: str | None = None) -> str:
    raw = (value or default or "").strip().lower()
    allowed = {row["value"] for row in _inventory_area_options(include_all=False)}
    if raw in allowed:
        return raw
    first_station = next((row["value"] for row in _inventory_area_options(include_all=False) if row["value"] != "cafe"), "cafe")
    return first_station or "cafe"


def _stats_station_registry(include_unassigned: bool = True) -> list[dict]:
    stations = []
    for index, station in enumerate(_all_workstations(include_inactive=True)):
        stations.append(
            {
                "slug": station.slug,
                "label": station.name,
                "color": WORKSTATION_COLOR_PALETTE[index % len(WORKSTATION_COLOR_PALETTE)],
            }
        )
    if include_unassigned:
        stations.append(
            {
                "slug": "unassigned",
                "label": "No Workstation",
                "color": "#7b7b7b",
            }
        )
    return stations


def _station_slug_for_stats(value: str | None) -> str:
    normalized = _normalize_prep_station(value)
    return normalized or "unassigned"


def _stats_sales_source_options() -> list[dict]:
    return [{"value": "all", "label": "All"}] + [
        {"value": row["slug"], "label": row["label"]}
        for row in _stats_station_registry(include_unassigned=True)
    ]


def _kiosk_token():
    return (load_deployment_config(current_app.instance_path).get("KDS_KIOSK_TOKEN") or "").strip()


def _reception_kiosk_token():
    return (load_deployment_config(current_app.instance_path).get("RECEPTION_KIOSK_TOKEN") or "").strip()


def _attendance_settings():
    cfg = load_deployment_config(current_app.instance_path)
    try:
        cafe_lat = float(cfg.get("ATTENDANCE_CAFE_LAT") or DEFAULT_ATTENDANCE_CAFE_LAT)
    except (TypeError, ValueError):
        cafe_lat = DEFAULT_ATTENDANCE_CAFE_LAT
    try:
        cafe_lng = float(cfg.get("ATTENDANCE_CAFE_LNG") or DEFAULT_ATTENDANCE_CAFE_LNG)
    except (TypeError, ValueError):
        cafe_lng = DEFAULT_ATTENDANCE_CAFE_LNG
    try:
        radius_m = float(cfg.get("ATTENDANCE_RADIUS_METERS") or DEFAULT_ATTENDANCE_RADIUS_METERS)
    except (TypeError, ValueError):
        radius_m = DEFAULT_ATTENDANCE_RADIUS_METERS
    def _minutes(key, default, maximum=120):
        try:
            return max(0, min(maximum, int(float(cfg.get(key) or default))))
        except (TypeError, ValueError):
            return default
    return {
        "cafe_lat": cafe_lat,
        "cafe_lng": cafe_lng,
        "radius_m": max(20.0, radius_m),
        "leniency_minutes": _minutes("ATTENDANCE_LENIENCY_MINUTES", 10),
        "outside_grace_minutes": _minutes("ATTENDANCE_OUTSIDE_GRACE_MINUTES", 5),
        "offline_grace_minutes": _minutes("ATTENDANCE_OFFLINE_GRACE_MINUTES", 60, 240),
        "location_failure_grace_minutes": _minutes("ATTENDANCE_LOCATION_FAILURE_GRACE_MINUTES", 5),
    }


def _tax_settings():
    cfg = load_deployment_config(current_app.instance_path)

    def _read_rate(key: str) -> float:
        try:
            value = float(cfg.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        return round(value, 2)

    raw_service_rate = _read_rate("SERVICE_CHARGE_RATE")
    if raw_service_rate <= 0:
        raw_service_rate = _read_rate("SERVICE_TAX_RATE")
    service_charge_rate = min(max(raw_service_rate or 5.0, 5.0), 10.0)

    return {
        "service_charge_rate": service_charge_rate,
    }


def _selected_tax_flags():
    controls_present = request.form.get("tax_controls_present") == "1"

    def _flag(name: str) -> bool:
        if controls_present:
            return request.form.get(name) == "1"
        return True

    return {
        "apply_service_charge": _flag("apply_service_charge"),
    }


def _rounded_service_charge_amount(amount: float) -> float:
    """Return the cash-friendly lower multiple of five for service charge."""
    value = max(0.0, float(amount or 0.0))
    return float(math.floor((value + 1e-9) / 5.0) * 5.0)


def _order_tax_breakdown(
    order: CafeOrder,
    *,
    base_amount: float | None = None,
    flags: dict | None = None,
    service_charge_amount: float | None = None,
):
    settings = _tax_settings()
    chosen = {
        "apply_service_charge": True,
    }
    if flags:
        chosen.update({key: bool(value) for key, value in flags.items()})
    taxable_base = round(float(order.total_amount if base_amount is None else base_amount) or 0, 2)
    if service_charge_amount is None:
        service_tax_amount = _rounded_service_charge_amount(
            taxable_base * settings["service_charge_rate"] / 100.0
            if chosen["apply_service_charge"]
            else 0.0
        )
    else:
        service_tax_amount = round(max(0.0, float(service_charge_amount or 0.0)), 2)
    gst_amount = 0.0
    cst_amount = 0.0
    return {
        "base_amount": taxable_base,
        "service_charge_rate": settings["service_charge_rate"],
        "apply_service_charge": chosen["apply_service_charge"],
        "service_tax_amount": service_tax_amount,
        "gst_amount": gst_amount,
        "cst_amount": cst_amount,
        "tax_amount": 0.0,
        "grand_total": round(taxable_base + service_tax_amount, 2),
    }


def _apply_order_tax_breakdown(order: CafeOrder, flags: dict | None = None):
    breakdown = _order_tax_breakdown(order, flags=flags)
    order.service_tax_amount = breakdown["service_tax_amount"]
    order.gst_amount = breakdown["gst_amount"]
    order.cst_amount = breakdown["cst_amount"]
    order.total_amount = breakdown["grand_total"]
    return breakdown


def _settlement_tax_breakdowns(orders: list[CafeOrder], flags: dict | None = None):
    """Calculate one service charge for the whole table settlement.

    Service charge is a table-level voluntary charge. Rounding each order
    independently creates a mismatch between the cashier payment total and
    the final stored order totals when a table has multiple orders.
    """
    if not orders:
        return []

    settings = _tax_settings()
    chosen = {"apply_service_charge": True}
    if flags:
        chosen.update({key: bool(value) for key, value in flags.items()})

    bases = [round(max(0.0, float(order.total_amount or 0.0)), 2) for order in orders]
    base_total = round(sum(bases), 2)
    service_total = _rounded_service_charge_amount(
        base_total * settings["service_charge_rate"] / 100.0
        if chosen["apply_service_charge"]
        else 0.0
    )

    allocations: list[float] = []
    allocated = 0.0
    for index, base in enumerate(bases):
        if index == len(bases) - 1:
            allocation = round(service_total - allocated, 2)
        elif base_total > 0:
            allocation = round(service_total * base / base_total, 2)
        else:
            allocation = 0.0
        allocations.append(max(0.0, allocation))
        allocated = round(allocated + allocation, 2)

    return [
        _order_tax_breakdown(
            order,
            flags=flags,
            service_charge_amount=allocation,
        )
        for order, allocation in zip(orders, allocations)
    ]


def _receipt_location_text():
    return DEFAULT_RECEIPT_LOCATION


def _google_review_link() -> str:
    return "https://g.page/r/CZclLI_Be-puEAI/review"


def _clamp_star_rating(value, default: int = 3) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(5, parsed))


def _staff_call_cooldown_remaining_seconds(table: CafeTable | None) -> int:
    if not table or not table.last_staff_call_at:
        return 0
    elapsed = (datetime.utcnow() - table.last_staff_call_at).total_seconds()
    remaining = STAFF_CALL_COOLDOWN_SECONDS - int(elapsed)
    return max(0, remaining)


def _payment_breakdown_rows(order: CafeOrder) -> list[dict]:
    try:
        rows = json.loads(order.payment_breakdown_json or "[]")
        if isinstance(rows, list):
            cleaned = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cleaned.append(
                    {
                        "method": str(row.get("method") or "").strip(),
                        "amount": round(float(row.get("amount") or 0), 2),
                        "reference": str(row.get("reference") or "").strip(),
                        "cash_tendered": round(float(row.get("cash_tendered") or 0), 2) if str(row.get("method") or "").strip().lower() == "cash" else None,
                        "cash_received_denominations": row.get("cash_received_denominations") or {},
                        "cash_return_denominations": row.get("cash_return_denominations") or {},
                        "change_amount": round(float(row.get("change_amount") or 0), 2) if str(row.get("method") or "").strip().lower() == "cash" else 0,
                    }
                )
            if cleaned:
                return cleaned
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    if order.payment_type:
        return [
            {
                "method": str(order.payment_type or "").strip(),
                "amount": round(float(order.total_amount or 0), 2),
                "reference": str(order.payment_reference or "").strip(),
            }
        ]
    return []


def _receipt_orders_for_settlement(order: CafeOrder) -> list[CafeOrder]:
    if not order.paid_at:
        return [order]
    query = CafeOrder.query.options(
        joinedload(CafeOrder.table),
        joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
    ).filter(CafeOrder.status == "paid")
    if order.settlement_group_id:
        query = query.filter(CafeOrder.settlement_group_id == order.settlement_group_id)
    else:
        query = query.filter(
            CafeOrder.paid_at == order.paid_at,
            CafeOrder.table_id == order.table_id,
        )
        if order.payment_breakdown_json:
            query = query.filter(CafeOrder.payment_breakdown_json == order.payment_breakdown_json)
        else:
            query = query.filter(CafeOrder.id == order.id)
    related = query.order_by(CafeOrder.created_at.asc(), CafeOrder.id.asc()).all()
    return related or [order]


def _settlement_access_payload(
    order: CafeOrder,
    *,
    settlement_total: float | None = None,
    paid_at: datetime | None = None,
) -> dict:
    """Short-lived QR handoff emitted only to browsers present at settlement."""
    settled_at = paid_at or order.paid_at or datetime.utcnow()
    expires_at = settled_at + timedelta(minutes=5)
    return {
        "primary_order_id": order.id,
        "settlement_total": round(float(settlement_total if settlement_total is not None else order.total_amount or 0), 2),
        "receipt_url": url_for("cafe.public_receipt", order_id=order.id),
        "feedback_url": url_for("cafe.public_settlement_feedback", order_id=order.id),
        "feedback_exists": False,
        "feedback_source": "",
        "feedback_editable": True,
        "expires_at": expires_at.replace(tzinfo=UTC_TZ).isoformat(),
    }


def _all_order_settlement_groups(orders: list[CafeOrder]) -> list[dict]:
    """Build cashier All Orders groups without merging separate settlements.

    New settlements use an explicit batch id. Older paid orders predate that
    field, so the legacy paid timestamp/payment-breakdown combination remains
    a conservative fallback for those records.
    """
    grouped: dict[str, dict] = {}
    for order in orders:
        if order.status == "paid" and order.settlement_group_id:
            key = f"settlement:{order.settlement_group_id}"
        elif order.status == "paid" and order.paid_at and order.payment_breakdown_json:
            key = "legacy:{}:{}:{}".format(
                order.table_id,
                order.paid_at.isoformat(),
                order.payment_breakdown_json,
            )
        else:
            key = f"order:{order.id}"
        group = grouped.setdefault(
            key,
            {
                "key": key,
                "orders": [],
                "table_name": order.table.name if order.table else "-",
                "first_created_at": order.created_at,
            },
        )
        group["orders"].append(order)

    groups = list(grouped.values())
    for group in groups:
        group_orders = group["orders"]
        group_orders.sort(key=lambda item: (item.created_at, item.id))
        first = group_orders[0]
        group["primary_order_id"] = first.id
        group["order_ids"] = ", ".join(f"#{_format_pickup_number(item)}" for item in group_orders)
        group["internal_refs"] = ", ".join(
            item.display_code or _format_internal_order_code(item) for item in group_orders
        )
        group["total"] = round(sum(float(item.total_amount or 0) for item in group_orders), 2)
        group["status"] = (
            "Paid"
            if all(item.status == "paid" for item in group_orders)
            else (group_orders[0].status or "open").replace("_", " ").title()
        )
        paid_times = [item.paid_at for item in group_orders if item.paid_at]
        group["settled_at"] = max(paid_times) if paid_times else None
        group["settled_at_display"] = (
            _format_ist(group["settled_at"], "%I:%M:%S %p")
            if group["settled_at"]
            else "-"
        )
        group["is_settled"] = bool(paid_times) and all(item.status == "paid" for item in group_orders)
    groups.sort(key=lambda group: group["first_created_at"], reverse=True)
    return groups


def _feedback_line_items_for_orders(receipt_orders: list[CafeOrder]) -> list[dict]:
    grouped = {}
    for order in receipt_orders:
        for oi in order.order_items:
            if (oi.approval_status or "pending") == "rejected":
                continue
            key = (
                int(oi.menu_item_id or 0),
                (oi.size_label or "").strip(),
                1 if oi.is_parcel else 0,
            )
            entry = grouped.get(key)
            if not entry:
                entry = {
                    "menu_item_id": oi.menu_item_id,
                    "order_item_id": oi.id,
                    "item_name": (oi.menu_item.name if oi.menu_item else "Item"),
                    "size_label": (oi.size_label or "").strip(),
                    "is_parcel": bool(oi.is_parcel),
                    "quantity": 0,
                }
                grouped[key] = entry
            entry["quantity"] += int(oi.quantity or 0)
    rows = list(grouped.values())
    rows.sort(key=lambda row: (row["item_name"].lower(), row["size_label"].lower(), row["is_parcel"]))
    for index, row in enumerate(rows, start=1):
        extras = []
        if row["size_label"]:
            extras.append(row["size_label"])
        if row["is_parcel"]:
            extras.append("Parcel")
        row["display_name"] = row["item_name"] + (f" ({' | '.join(extras)})" if extras else "")
        row["form_key"] = f"item_{index}"
    return rows


def _feedback_for_settlement(order: CafeOrder | None) -> CafeFeedback | None:
    if not order:
        return None
    receipt_orders = _receipt_orders_for_settlement(order)
    primary_order = receipt_orders[0]
    return (
        CafeFeedback.query.options(joinedload(CafeFeedback.items), joinedload(CafeFeedback.table))
        .filter(CafeFeedback.primary_order_id == primary_order.id)
        .order_by(CafeFeedback.submitted_at.desc().nullslast(), CafeFeedback.id.desc())
        .first()
    )


def _latest_paid_order_for_table(table_id: int | None) -> CafeOrder | None:
    if not table_id:
        return None
    today_start, today_end = _current_ist_day_bounds()
    return (
        CafeOrder.query.options(joinedload(CafeOrder.table), joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item))
        .filter(
            CafeOrder.table_id == table_id,
            CafeOrder.status == "paid",
            CafeOrder.paid_at.is_not(None),
            CafeOrder.paid_at >= today_start,
            CafeOrder.paid_at < today_end,
        )
        .order_by(CafeOrder.paid_at.desc(), CafeOrder.id.desc())
        .first()
    )


def _feedback_prompt_payload(order: CafeOrder | None) -> dict | None:
    if not order:
        return None
    receipt_orders = _receipt_orders_for_settlement(order)
    primary_order = receipt_orders[0]
    feedback = _feedback_for_settlement(primary_order)
    return {
        "primary_order_id": primary_order.id,
        "table_name": primary_order.table.name if primary_order.table else "-",
        "settlement_total": round(
            sum(float(settled_order.total_amount or 0) for settled_order in receipt_orders),
            2,
        ),
        "paid_at": _format_ist(primary_order.paid_at, "%d %b %Y, %I:%M %p") if primary_order.paid_at else "",
        "feedback_exists": bool(feedback),
        "feedback_source": (feedback.source if feedback else ""),
    }


def _upsert_feedback_for_settlement(
    order: CafeOrder,
    *,
    source: str,
    item_rows: list[dict],
    default_rating: int,
    submitted_by_user: User | None = None,
    submitted_by_name: str = "",
) -> tuple[CafeFeedback, bool]:
    receipt_orders = _receipt_orders_for_settlement(order)
    primary_order = receipt_orders[0]
    feedback = _feedback_for_settlement(primary_order)
    created = False
    if not feedback:
        feedback = CafeFeedback(
            table_id=primary_order.table_id,
            primary_order_id=primary_order.id,
        )
        db.session.add(feedback)
        created = True
    feedback.order_ids_json = json.dumps([int(settled_order.id) for settled_order in receipt_orders])
    feedback.source = source
    feedback.service_rating = _clamp_star_rating(request.form.get("service_rating"), default_rating)
    feedback.summary_text = (request.form.get("summary_text") or "").strip()
    feedback.submitted_by_user_id = submitted_by_user.id if submitted_by_user else None
    feedback.submitted_by_name = (
        submitted_by_name.strip()
        or (submitted_by_user.full_name if submitted_by_user else "")
        or feedback.submitted_by_name
    )
    feedback.submitted_at = datetime.utcnow()
    existing_items = {(item.menu_item_id, item.size_label or "", bool(item.is_parcel)): item for item in feedback.items}
    seen_keys = set()
    for row in item_rows:
        key = (row["menu_item_id"], row["size_label"] or "", bool(row["is_parcel"]))
        seen_keys.add(key)
        feedback_item = existing_items.get(key)
        if not feedback_item:
            feedback_item = CafeFeedbackItem(
                feedback=feedback,
                menu_item_id=row["menu_item_id"],
                order_item_id=row["order_item_id"],
                item_name=row["item_name"],
                size_label=row["size_label"] or None,
                is_parcel=bool(row["is_parcel"]),
            )
            db.session.add(feedback_item)
        feedback_item.item_name = row["item_name"]
        feedback_item.order_item_id = row["order_item_id"]
        feedback_item.rating = _clamp_star_rating(request.form.get(f'item_rating_{row["form_key"]}'), default_rating)
    for key, stale_item in existing_items.items():
        if key not in seen_keys:
            db.session.delete(stale_item)
    return feedback, created


def _has_valid_kiosk_access(token: str | None) -> bool:
    configured = _kiosk_token()
    supplied = (token or "").strip()
    return bool(configured and supplied and secrets.compare_digest(configured, supplied))


def _has_valid_reception_kiosk_access(token: str | None) -> bool:
    configured = _reception_kiosk_token()
    supplied = (token or "").strip()
    return bool(configured and supplied and secrets.compare_digest(configured, supplied))


def _kiosk_display_url(token: str, station: str = "kitchen", group: str | None = None) -> str:
    if group:
        return url_for("cafe.kiosk_group_display", access_key=token, group_slug=group)
    return url_for("cafe.kiosk_display", access_key=token, station=station)


def _reception_kiosk_url(token: str) -> str:
    return url_for("cafe.reception_kiosk", access_key=token)


def _reception_manifest_payload(access_key: str):
    scope = f"/cafe/reception/{access_key}"
    return {
        "name": "Brownberries Reception",
        "short_name": "Reception",
        "description": "Brownberries Cafe reception cashier kiosk.",
        "id": scope,
        "start_url": scope,
        "scope": scope,
        "display": "standalone",
        "orientation": "any",
        "background_color": "#fbf8f3",
        "theme_color": "#3a2419",
        "icons": [
            {
                "src": "/static/images/pwa-icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
            },
            {
                "src": "/static/images/pwa-icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
            },
            {
                "src": "/static/images/pwa-icon-512-maskable.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }


def _order_local_date(order: CafeOrder | None) -> date:
    local_dt = _ist_from_utc_naive(order.created_at if order else None)
    return local_dt.date() if local_dt else date.today()


def _current_ist_day_bounds():
    today_ist = datetime.now(IST_TZ).date()
    start_local = datetime.combine(today_ist, time.min).replace(tzinfo=IST_TZ)
    end_local = datetime.combine(today_ist, time.max).replace(tzinfo=IST_TZ)
    return (
        start_local.astimezone(UTC_TZ).replace(tzinfo=None),
        end_local.astimezone(UTC_TZ).replace(tzinfo=None),
    )


def _order_channel_code(order: CafeOrder | None) -> str:
    if order and order.is_delivery:
        return "O"
    return "D"


def _format_internal_order_code(order: CafeOrder | None, seq: int | None = None) -> str:
    if not order:
        return "-"
    local_day = _order_local_date(order)
    running_seq = int(seq if seq is not None else (order.daily_sequence or order.id or 0))
    return f"BB-{_order_channel_code(order)}-{local_day.strftime('%y%m%d')}-{running_seq:04d}{order.partner_suffix}"


def _format_pickup_number(order: CafeOrder | None, compact: bool = False) -> str:
    if not order:
        return "-"
    running_seq = int(order.daily_sequence or order.id or 0)
    if compact:
        return f"{running_seq}{order.partner_suffix}"
    return f"{_order_channel_code(order)}{running_seq:03d}{order.partner_suffix}"


def _normalize_single_order_code(order: CafeOrder, seq: int | None = None):
    if not order:
        return
    running_seq = int(seq if seq is not None else (order.daily_sequence or 0))
    if running_seq < 1:
        running_seq = int(order.id or 0)
    order.daily_sequence = running_seq
    order.display_code = _format_internal_order_code(order, running_seq)


def _backfill_order_codes():
    changed = False
    grouped: dict[date, list[CafeOrder]] = {}
    orders = CafeOrder.query.order_by(CafeOrder.created_at.asc(), CafeOrder.id.asc()).all()
    for order in orders:
        grouped.setdefault(_order_local_date(order), []).append(order)
    for _, day_orders in grouped.items():
        for idx, order in enumerate(day_orders, start=1):
            expected = _format_internal_order_code(order, idx)
            if order.daily_sequence != idx or (order.display_code or "") != expected:
                order.daily_sequence = idx
                order.display_code = expected
                changed = True
    if changed:
        db.session.commit()


def _backfill_paid_timestamps():
    changed = False
    paid_orders = CafeOrder.query.filter(
        CafeOrder.status == "paid",
        CafeOrder.paid_at.is_(None),
    ).all()
    for order in paid_orders:
        order.paid_at = order.created_at
        changed = True
    if changed:
        db.session.commit()


def _menu_form_state_from_request():
    form = request.form
    selected_category_ids = []
    for value in form.getlist("category_ids"):
        try:
            selected_category_ids.append(int(value))
        except (TypeError, ValueError):
            continue
    selected_category_ids = list(dict.fromkeys(selected_category_ids))
    size_rows = []
    idx = 1
    while True:
        size_name = form.get(f"size_name_{idx}")
        size_price = form.get(f"size_price_{idx}")
        if size_name is None and size_price is None:
            break
        size_rows.append(
            {
                "size": (size_name or "").strip(),
                "price": (size_price or "").strip(),
                "nutrition": {k.removeprefix(f"nutrition_{idx}_"): form[k] for k in form if k.startswith(f"nutrition_{idx}_")},
            }
        )
        idx += 1
    if not size_rows:
        size_rows = [{"size": "", "price": ""}, {"size": "", "price": ""}]
    return {
        "selected_category_ids": selected_category_ids,
        "serving_hours": form.get("serving_hours", "regular"),
        "customer_visible": bool(form.get("customer_visible")),
        "menu_type_id": form.get("menu_type_id", "").strip(),
        "navigation_section_id": form.get("navigation_section_id", "").strip(),
        "name": form.get("name", "").strip(),
        "prep_station": _normalize_prep_station(form.get("prep_station")),
        "chef_user_id": form.get("chef_user_id", "").strip(),
        "image_url": form.get("image_url", "").strip(),
        "short_description": form.get("short_description", "").strip(),
        "description": form.get("description", "").strip(),
        "calories": form.get("calories", "").strip(),
        **{key: form.get(key, "") for key in ("dietary_tags","protein_pct","carbs_pct","fat_pct","protein_g","carbs_g","fat_g")},
        "price": form.get("price", "").strip(),
        "has_size_variants": True if form.get("has_size_variants") else False,
        "is_brownberries_special": True if form.get("is_brownberries_special") else False,
        "size_rows": size_rows,
        "available": True if form.get("available") else False,
    }


def _default_menu_form_state():
    return {
        "selected_category_ids": [],
        "serving_hours": "regular",
        "customer_visible": True,
        "menu_type_id": "",
        "navigation_section_id": "",
        "name": "",
        "prep_station": "",
        "chef_user_id": "",
        "image_url": "",
        "short_description": "",
        "description": "",
        "calories": "",
        "price": "",
        "has_size_variants": False,
        "is_brownberries_special": False,
        "size_rows": [{"size": "", "price": ""}, {"size": "", "price": ""}],
        "available": True,
    }


def _render_menu_page(active_menu_section: str = "catalog", add_form_state: dict | None = None):
    _ensure_workstations_seeded()
    items = MenuItem.query.filter(MenuItem.is_deleted.is_(False)).order_by(MenuItem.name).all()
    deleted_items = MenuItem.query.filter(MenuItem.is_deleted.is_(True)).order_by(MenuItem.updated_at.desc(), MenuItem.name.asc()).all()
    all_categories = MenuCategory.query.order_by(MenuCategory.name).all()
    workstation_options = _all_workstations(include_inactive=True)
    workstation_group_options = _all_workstation_groups(include_inactive=True)
    chef_options = _chef_options()
    workstation_name_map = {station.slug: station.name for station in workstation_options}
    chef_name_map = {chef.id: chef.full_name for chef in chef_options}
    navigation_groups = MenuNavGroup.query.order_by(MenuNavGroup.display_order, MenuNavGroup.id).all()
    catalog_navigation_groups = [
        (group, [section for section in group.sections if section.active and section.collection_kind == "catalog"])
        for group in navigation_groups if group.active
    ]

    item_category_map = {}
    item_size_map = {}
    for item in items + deleted_items:
        parsed = []
        if item.category_ids_json:
            try:
                raw = json.loads(item.category_ids_json)
                if isinstance(raw, list):
                    parsed = [int(x) for x in raw if str(x).isdigit()]
            except (TypeError, ValueError, json.JSONDecodeError):
                parsed = []
        if not parsed and item.category_id:
            parsed = [item.category_id]
        item_category_map[item.id] = parsed
        sizes = []
        if item.size_pricing_json:
            try:
                raw_sizes = json.loads(item.size_pricing_json)
                if isinstance(raw_sizes, list):
                    for row in raw_sizes:
                        if isinstance(row, dict) and row.get("size") and row.get("price") is not None:
                            sizes.append({"size": str(row["size"]), "price": float(row["price"])})
            except (TypeError, ValueError, json.JSONDecodeError):
                sizes = []
        item_size_map[item.id] = sizes

    selected_category_filter = request.args.get("navigation_section_id", type=int)
    availability_items = apply_navigation_filter(
        MenuItem.query.filter(MenuItem.is_deleted.is_(False)).order_by(MenuItem.name.asc()),
        selected_category_filter,
    ).all()
    availability_items = [item for item in availability_items if menu_item_window_is_open(item)]
    if active_menu_section not in [
        "catalog",
        "navigation",
        "add_item",
        "items",
        "display_sops",
        "availability",
        "deleted_items",
    ]:
        active_menu_section = "catalog"

    display_sop_recipes = []
    display_sop_menu_items = []
    display_sop_inventory_items = []
    display_sop_menu_item_meta = {}
    display_sop_recipe_payload_map = {}
    if active_menu_section == "display_sops":
        display_sop_recipes = (
            InventoryRecipe.query.options(
                joinedload(InventoryRecipe.menu_item),
                joinedload(InventoryRecipe.ingredients).joinedload(
                    InventoryRecipeItem.inventory_item
                ),
            )
            .order_by(InventoryRecipe.id.desc())
            .all()
        )
        display_sop_menu_items = (
            MenuItem.query.filter(MenuItem.is_deleted.is_(False))
            .order_by(MenuItem.name.asc())
            .all()
        )
        display_sop_inventory_items = InventoryItem.query.order_by(
            InventoryItem.category_name.asc(), InventoryItem.name.asc()
        ).all()
        display_sop_menu_item_meta = {
            item.id: {
                "name": item.name,
                "prep_station": item.prep_station,
                "prep_station_name": _workstation_display_name(item.prep_station),
                "sizes": _load_menu_item_size_variants(item),
            }
            for item in display_sop_menu_items
        }
        display_sop_recipe_payload_map = {
            recipe.menu_item_id: {
                "yield_qty": round(float(recipe.yield_qty or 0), 3),
                "chef_user_id": recipe.menu_item.chef_user_id if recipe.menu_item else None,
                "yield_unit": recipe.yield_unit or "",
                "prep_time_minutes": int(recipe.prep_time_minutes or 0),
                "ingredients_note": recipe.ingredients_note or "",
                "preparation_steps": recipe.preparation_steps or "",
                "plating_notes": recipe.plating_notes or "",
                "quality_checks": recipe.quality_checks or "",
                "allergy_alerts": recipe.allergy_alerts or "",
                "training_notes": recipe.training_notes or "",
                "sop_photo_url": recipe.sop_photo_url or "",
                "size_notes": _recipe_size_note_map(recipe),
                "ingredient_ids": [
                    int(ingredient.inventory_item_id)
                    for ingredient in recipe.ingredients
                    if ingredient.inventory_item_id
                ],
                "ingredients": {
                    int(ingredient.inventory_item_id): {
                        "qty": round(float(ingredient.qty_per_menu or 0), 3),
                        "unit": ingredient.unit
                        or (
                            ingredient.inventory_item.unit
                            if ingredient.inventory_item
                            else ""
                        ),
                    }
                    for ingredient in recipe.ingredients
                    if ingredient.inventory_item_id
                },
            }
            for recipe in display_sop_recipes
        }
    return render_template(
        "cafe/menu.html",
        items=items,
        deleted_items=deleted_items,
        deletion_blockers={item.id: menu_deletion_blockers(item.id) for item in deleted_items} if active_menu_section == "deleted_items" else {},
        categories=all_categories,
        protected_category_ids=[c.id for c in all_categories if _is_protected_menu_category(c)],
        menu_types=MenuType.query.order_by(MenuType.name).all(),
        workstation_options=workstation_options,
        workstation_group_options=workstation_group_options,
        workstation_name_map=workstation_name_map,
        chef_options=chef_options,
        chef_name_map=chef_name_map,
        navigation_groups=navigation_groups,
        catalog_navigation_groups=catalog_navigation_groups,
        serving_hours_options=SERVING_HOURS_OPTIONS,
        navigation_label=navigation_label,
        navigation_filter_options=navigation_filter_options(),
        navigation_collection_kinds=COLLECTION_KINDS,
        item_category_map=item_category_map,
        item_size_map=item_size_map,
        active_menu_section=active_menu_section,
        availability_items=availability_items,
        selected_category_filter=selected_category_filter,
        add_form=add_form_state or _default_menu_form_state(),
        display_sop_recipes=display_sop_recipes,
        display_sop_menu_items=display_sop_menu_items,
        display_sop_inventory_items=display_sop_inventory_items,
        display_sop_menu_item_meta=display_sop_menu_item_meta,
        display_sop_recipe_payload_map=display_sop_recipe_payload_map,
    )


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _parse_time_only(raw_value: str | None):
    value = (raw_value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        return None


def _parse_cutoff_time(raw_value: str | None):
    value = (raw_value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        return None


def _format_cutoff_value(raw_value: str | None) -> str:
    parsed = _parse_cutoff_time(raw_value)
    return parsed.strftime("%H:%M") if parsed else ""


def _order_cutoff_message(channel: str):
    cfg = load_deployment_config(current_app.instance_path)
    key = "QR_ORDER_CUTOFF_TIME" if channel == "qr" else "STAFF_ORDER_CUTOFF_TIME"
    label = "table QR ordering" if channel == "qr" else "staff assisted table ordering"
    parsed = _parse_cutoff_time(cfg.get(key))
    if not parsed:
        return None
    now_ist = datetime.now(IST_TZ).time().replace(second=0, microsecond=0)
    if now_ist <= parsed:
        return None
    return f"{label.title()} is closed for today after {parsed.strftime('%I:%M %p')}."


def _split_multiline(value: str | None) -> list[str]:
    if not value:
        return []
    return [line.strip() for line in str(value).splitlines() if line.strip()]


def _load_menu_item_size_variants(menu_item: MenuItem | None) -> list[dict]:
    if not menu_item or not menu_item.has_size_variants:
        return []
    try:
        raw = json.loads(menu_item.size_pricing_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        raw = []
    rows = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("size") or "").strip()
        if not label:
            continue
        rows.append(
            {
                "size": label,
                "price": round(_safe_float(entry.get("price"), 0), 2),
            }
        )
    return rows


def _parse_recipe_size_notes_from_form() -> list[dict]:
    labels = request.form.getlist("size_sop_label[]")
    notes = request.form.getlist("size_sop_note[]")
    rows = []
    for idx, raw_label in enumerate(labels):
        label = (raw_label or "").strip()
        note = (notes[idx] if idx < len(notes) else "").strip()
        if not label:
            continue
        rows.append({"size": label, "note": note})
    return rows


def _recipe_size_note_map(recipe: InventoryRecipe | None) -> dict[str, str]:
    if not recipe or not recipe.size_sop_json:
        return {}
    try:
        rows = json.loads(recipe.size_sop_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        rows = []
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = str(row.get("size") or "").strip()
        note = str(row.get("note") or "").strip()
        if label:
            result[label] = note
    return result


def _serialize_recipe_sop(recipe: InventoryRecipe | None, size_label: str | None = None) -> dict:
    recipe = recipe or None
    size_label = (size_label or "").strip()
    size_note_map = _recipe_size_note_map(recipe)
    ingredients = []
    if recipe:
        for ing in recipe.ingredients:
            if not ing.inventory_item:
                continue
            ingredients.append(
                {
                    "name": ing.inventory_item.name,
                    "qty": round(float(ing.qty_per_menu or 0), 3),
                    "unit": ing.unit or ing.inventory_item.unit or "",
                }
            )
    return {
        "prep_time_minutes": int(recipe.prep_time_minutes or 0) if recipe else 0,
        "yield_qty": round(float(recipe.yield_qty or 0), 3) if recipe else 0,
        "yield_unit": (recipe.yield_unit or "").strip() if recipe else "",
        "ingredients": ingredients,
        "ingredients_note": _split_multiline(recipe.ingredients_note if recipe else None),
        "preparation_steps": _split_multiline(recipe.preparation_steps if recipe else None),
        "plating_notes": _split_multiline(recipe.plating_notes if recipe else None),
        "quality_checks": _split_multiline(recipe.quality_checks if recipe else None),
        "allergy_alerts": _split_multiline(recipe.allergy_alerts if recipe else None),
        "training_notes": _split_multiline(recipe.training_notes if recipe else None),
        "photo_url": (recipe.sop_photo_url or "").strip() if recipe else "",
        "size_label": size_label,
        "size_note": size_note_map.get(size_label, "") if size_label else "",
        "size_notes": [{"size": key, "note": value} for key, value in size_note_map.items()],
    }


def _utc_naive_from_ist(dt_value: datetime) -> datetime:
    localized = dt_value.replace(tzinfo=IST_TZ) if dt_value.tzinfo is None else dt_value.astimezone(IST_TZ)
    return localized.astimezone(UTC_TZ).replace(tzinfo=None)


def _ist_from_utc_naive(dt_value: datetime | None):
    if not dt_value:
        return None
    aware_utc = dt_value.replace(tzinfo=UTC_TZ) if dt_value.tzinfo is None else dt_value.astimezone(UTC_TZ)
    return aware_utc.astimezone(IST_TZ)


def _format_ist(dt_value: datetime | None, fmt: str = "%Y-%m-%d %H:%M"):
    local = _ist_from_utc_naive(dt_value)
    return local.strftime(fmt) if local else "-"


def _emit_ops_notification(message: str, kind: str = "order", payload: dict | None = None):
    data = {"kind": kind, "message": message}
    if payload:
        data.update(payload)
    socketio.emit("ops_notification", data, namespace="/kitchen")
    socketio.emit("ops_notification", data, namespace="/table")


def _is_staff_user(user: User) -> bool:
    return bool(set(user.assigned_roles()) & set(_get_role_options())) and user.email != "qr.guest@brownberries.local"


def _ensure_staff_profile(user: User) -> StaffProfile:
    profile = user.staff_profile
    if not profile:
        profile = StaffProfile(user_id=user.id, archived=not user.active)
        db.session.add(profile)
        db.session.flush()
    return profile


def _is_protected_admin(user: User) -> bool:
    return user.email == "admin@brownberries.local" or (
        user_has_any_role(user, "admin") and user.full_name.strip().lower() == "cafe admin"
    )


def _get_role_options():
    names = {r for r in DEFAULT_ROLE_OPTIONS}
    names.update({(ut.name or "").strip() for ut in UserType.query.all() if (ut.name or "").strip()})
    names.update({(u.role or "").strip() for u in User.query.all() if (u.role or "").strip()})
    return tuple(sorted(names))


def _parse_roles_from_form():
    selected = []
    for value in request.form.getlist("roles"):
        role_name = (value or "").strip().lower()
        if role_name and role_name not in selected and role_name in {r.lower(): r for r in _get_role_options()}:
            selected.append(role_name)
    if not selected:
        fallback = (request.form.get("role") or "staff").strip().lower()
        if fallback:
            selected.append(fallback)
    return selected or ["staff"]


def _ensure_role_templates_exist():
    existing = {ut.name.lower(): ut for ut in UserType.query.all() if ut.name}
    changed = False
    for role_name in _get_role_options():
        if role_name.lower() not in existing:
            ut = UserType(name=role_name)
            ut.can_access_cafe = True
            ut.can_manage_orders = True
            ut.can_manage_kitchen = True
            if role_name.lower() == "delivery_partner":
                ut.can_view_delivery_locations = True
            db.session.add(ut)
            changed = True
    if changed:
        db.session.commit()


def _assign_user_type_from_role(user: User):
    primary_role = (user.role or "").strip()
    if not primary_role:
        return
    ut = UserType.query.filter(db.func.lower(UserType.name) == primary_role.lower()).first()
    user.user_type_id = ut.id if ut else None


def _save_uploaded_file(file_obj, subdir: str, prefix: str):
    if not file_obj or not file_obj.filename:
        return None
    root = current_app.config["UPLOADS_ROOT"]
    ext = os.path.splitext(secure_filename(file_obj.filename))[1].lower() or ".bin"
    filename = f"{prefix}-{uuid4().hex[:10]}{ext}"
    folder = os.path.join(root, subdir)
    os.makedirs(folder, exist_ok=True)
    full_path = os.path.join(folder, filename)
    file_obj.save(full_path)
    return os.path.relpath(full_path, root)


def _save_menu_image(file_obj):
    if not file_obj or not file_obj.filename:
        return None
    ext = os.path.splitext(secure_filename(file_obj.filename))[1].lower()
    filename = f"menu-{uuid4().hex[:12]}.webp"
    folder = os.path.join(current_app.static_folder, "uploads", "menu")
    os.makedirs(folder, exist_ok=True)
    full_path = os.path.join(folder, filename)
    try:
        img = Image.open(file_obj.stream).convert("RGB")
        img.thumbnail((900, 900))
        img.save(full_path, format="WEBP", quality=78, optimize=True, method=6)
    except Exception:
        return None
    return f"/static/uploads/menu/{filename}"


def _save_reusable_asset_image(file_obj):
    if not file_obj or not file_obj.filename:
        return None
    ext = os.path.splitext(secure_filename(file_obj.filename))[1].lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return None
    filename = f"reusable-{uuid4().hex[:12]}.webp"
    folder = os.path.join(current_app.static_folder, "uploads", "inventory-reusable")
    os.makedirs(folder, exist_ok=True)
    full_path = os.path.join(folder, filename)
    try:
        image = ImageOps.exif_transpose(Image.open(file_obj.stream)).convert("RGB")
        image.thumbnail((900, 900))
        image.save(full_path, format="WEBP", quality=80, optimize=True, method=6)
    except Exception:
        return None
    return f"/static/uploads/inventory-reusable/{filename}"


def _get_or_create_other_category():
    other = MenuCategory.query.filter(db.func.lower(MenuCategory.name) == "other").first()
    if other:
        return other
    other = MenuCategory(name="Other")
    db.session.add(other)
    db.session.flush()
    return other


def _get_or_create_utility_category():
    utility = MenuCategory.query.filter(db.func.lower(MenuCategory.name) == "utility").first()
    if utility:
        return utility
    utility = MenuCategory(name="Utility")
    db.session.add(utility)
    db.session.flush()
    return utility


def _ensure_protected_menu_categories():
    _get_or_create_other_category()
    _get_or_create_utility_category()
    if not MenuCategory.query.filter(db.func.lower(MenuCategory.name) == BREAKFAST_CATEGORY_NAME).first():
        db.session.add(MenuCategory(name="Breakfast"))
    db.session.flush()


def _is_protected_menu_category(category: MenuCategory | None) -> bool:
    return bool(category and (category.name or "").strip().lower() in PROTECTED_MENU_CATEGORY_NAMES)


def _public_menu_category_ids(item: MenuItem, category_name_by_id: dict[int, str]) -> list[int]:
    visible_ids: list[int] = []
    seen: set[int] = set()
    for cid in _menu_item_category_ids(item):
        cname = (category_name_by_id.get(cid) or "").strip().lower()
        if not cname or cname in {"other", "utility"} or cid in seen:
            continue
        visible_ids.append(cid)
        seen.add(cid)
    return visible_ids


def _menu_item_category_ids(item: MenuItem) -> list[int]:
    parsed: list[int] = []
    if item.category_ids_json:
        try:
            raw = json.loads(item.category_ids_json)
            if isinstance(raw, list):
                for value in raw:
                    try:
                        parsed.append(int(value))
                    except (TypeError, ValueError):
                        continue
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    if not parsed and item.category_id:
        parsed = [item.category_id]
    return list(dict.fromkeys(parsed))


def _get_item_category_names(item: MenuItem, category_name_by_id: dict[int, str], include_protected: bool = True) -> list[str]:
    if getattr(item, "navigation_section_id", None):
        return [navigation_label(item)]
    names: list[str] = []
    names_seen: set[str] = set()
    for cid in _menu_item_category_ids(item):
        cname = category_name_by_id.get(cid)
        normalized_name = cname.strip().lower() if cname else ""
        if not include_protected and normalized_name in {"other", "utility"}:
            continue
        if cname and cname.lower() not in names_seen:
            names.append(cname)
            names_seen.add(cname.lower())
    return names


def _visible_categories_for_available_menu(include_protected: bool = False) -> list[MenuCategory]:
    all_categories = MenuCategory.query.order_by(MenuCategory.name.asc()).all()
    category_name_by_id = {c.id: c.name for c in all_categories}
    categories = list(all_categories)
    if not include_protected:
        categories = [
            c for c in categories
            if (c.name or "").strip().lower() not in {"other", "utility"}
        ]
    available_items = MenuItem.query.filter_by(available=True, is_deleted=False).all()
    used_category_ids: set[int] = set()
    for item in available_items:
        if not menu_item_window_is_open(item):
            continue
        category_ids = (
            _menu_item_category_ids(item)
            if include_protected
            else _public_menu_category_ids(item, category_name_by_id)
        )
        for cid in category_ids:
            used_category_ids.add(cid)
    return [
        c
        for c in categories
        if c.id in used_category_ids
    ]


def _build_staff_id_card(user: User, profile: StaffProfile):
    canvas = Image.new("RGB", (960, 540), "#f6eee5")
    draw = ImageDraw.Draw(canvas)
    title_font = ImageFont.load_default()
    text_font = ImageFont.load_default()
    draw.rectangle((24, 24, 936, 516), outline="#3f2b1d", width=4)
    logo_path = os.path.join(current_app.static_folder, "images", "cafe-logo.png")
    if os.path.exists(logo_path):
        logo = Image.open(logo_path).convert("RGBA").resize((140, 140))
        canvas.paste(logo, (50, 42), logo)
    draw.text((220, 58), "Brownberries Cafe Staff ID", fill="#2b1d13", font=title_font)
    draw.text((220, 95), f"Name: {user.full_name}", fill="#2b1d13", font=text_font)
    draw.text((220, 122), f"Role: {user.display_roles()}", fill="#2b1d13", font=text_font)
    draw.text((220, 149), f"Email: {user.email}", fill="#2b1d13", font=text_font)
    draw.text((220, 176), f"Phone: {profile.phone or '-'}", fill="#2b1d13", font=text_font)
    draw.text((220, 203), f"DOB: {profile.dob or '-'}", fill="#2b1d13", font=text_font)
    draw.text((220, 230), f"Gender: {profile.gender or '-'}", fill="#2b1d13", font=text_font)
    draw.text((220, 257), f"Govt ID: {(profile.govt_id_type or '-')} / {(profile.govt_id_number or '-')}", fill="#2b1d13", font=text_font)
    draw.text((220, 284), f"Joined: {profile.joining_date or '-'}", fill="#2b1d13", font=text_font)
    photo_box = (50, 220, 180, 380)
    draw.rectangle(photo_box, outline="#7d6654", width=2)
    if profile.photo_file_path:
        photo_path = os.path.join(current_app.config["UPLOADS_ROOT"], profile.photo_file_path)
        if os.path.exists(photo_path):
            photo = Image.open(photo_path).convert("RGB").resize((120, 150))
            canvas.paste(photo, (55, 225))
    out = BytesIO()
    canvas.save(out, format="PNG")
    out.seek(0)
    return out


def _normalized_item_prep_status(item: CafeOrderItem | None) -> str:
    raw = ((item.prep_status if item else "") or "").strip().lower()
    return raw if raw in ITEM_PREP_STATUSES else "pending"


def _refresh_order_status_from_items(order: CafeOrder | None) -> str:
    if not order:
        return "open"
    pending_left = any((item.approval_status or "pending") == "pending" for item in order.order_items)
    approved_items = [item for item in order.order_items if (item.approval_status or "pending") == "approved"]
    if not approved_items:
        order.status = "pending_approval" if pending_left else "cancelled"
        return order.status

    prep_states = [_normalized_item_prep_status(item) for item in approved_items]
    if all(state == "served" for state in prep_states):
        order.status = "served"
    elif any(state == "preparing" for state in prep_states):
        order.status = "preparing"
    elif any(state == "ready" for state in prep_states):
        order.status = "ready"
    else:
        order.status = "open"
    return order.status


def _serialize_order(order: CafeOrder):
    pending_count = sum(1 for item in order.order_items if (item.approval_status or "pending") == "pending")
    try:
        payment_breakdown = json.loads(order.payment_breakdown_json or "[]")
        if not isinstance(payment_breakdown, list):
            payment_breakdown = []
    except (TypeError, ValueError, json.JSONDecodeError):
        payment_breakdown = []
    return {
        "id": order.id,
        "order_code": order.display_code or _format_internal_order_code(order),
        "pickup_no": _format_pickup_number(order),
        "pickup_no_compact": _format_pickup_number(order, compact=True),
        "table_id": order.table_id,
        "table": order.destination_label,
        "status": order.status,
        "payment_type": order.payment_type or "-",
        "payment_breakdown": payment_breakdown,
        "total_amount": round(order.total_amount, 2),
        "is_delivery": bool(order.is_delivery),
        "delivery_customer_name": None if order.partner_data else order.delivery_customer_name,
        "delivery_customer_mobile": None if order.partner_data else order.delivery_customer_mobile,
        "delivery_address": None if order.partner_data else order.delivery_address,
        "delivery_map_url": order.delivery_map_url,
        "packaging_charge": round(order.packaging_charge or 0, 2),
        "delivery_distance_km": round(order.delivery_distance_km or 0, 2),
        "delivery_charge": round(order.delivery_charge or 0, 2),
        "service_tax_amount": round(order.service_tax_amount or 0, 2),
        "gst_amount": 0.0,
        "cst_amount": 0.0,
        "tax_amount": 0.0,
        "created_at": _format_ist(order.created_at),
        "created_on_ist": _order_local_date(order).isoformat(),
        "pending_approval_count": pending_count,
        "items": [
            {
                "id": item.id,
                "menu_item_id": item.menu_item_id,
                "name": item.menu_item.name if item.menu_item else "-",
                "qty": item.quantity,
                "unit_price": round(float(item.unit_price or 0), 2),
                "size_label": item.size_label,
                "is_parcel": bool(item.is_parcel),
                "prep_station": item.menu_item.prep_station if item.menu_item else "kitchen",
                "approval_status": item.approval_status or "pending",
                "prep_status": _normalized_item_prep_status(item),
            }
            for item in order.order_items
        ],
    }


def _ensure_menu_types_seeded():
    existing_types = {t.name.lower(): t for t in MenuType.query.all()}
    item_types = (
        db.session.query(MenuItem.item_type)
        .filter(MenuItem.item_type.isnot(None), MenuItem.item_type != "")
        .distinct()
        .all()
    )
    created = False
    for row in item_types:
        name = row[0].strip()
        if name and name.lower() not in existing_types:
            db.session.add(MenuType(name=name))
            created = True
    if created:
        db.session.commit()


def _parse_category_ids_from_form():
    raw_ids = request.form.getlist("category_ids")
    parsed = []
    for value in raw_ids:
        try:
            cid = int(value)
        except (TypeError, ValueError):
            continue
        if cid not in parsed:
            parsed.append(cid)
    return parsed


def _parse_size_pricing_from_form():
    pairs = []
    indexes = []
    for key in request.form.keys():
        if key.startswith("size_name_"):
            suffix = key.removeprefix("size_name_")
            if suffix.isdigit():
                indexes.append(int(suffix))
    if not indexes:
        indexes = [1, 2]
    for i in sorted(set(indexes)):
        name = (request.form.get(f"size_name_{i}") or "").strip()
        price_raw = (request.form.get(f"size_price_{i}") or "").strip()
        if not name:
            continue
        try:
            price = float(price_raw)
        except (TypeError, ValueError):
            continue
        if price < 0:
            continue
        pairs.append({"size": name, "price": round(price, 2)})
    return pairs


def _menu_form_value(form, field: str, prefix: str = "") -> str:
    return (form.get(f"{prefix}{field}") or "").strip()


def _menu_form_has(form, field: str, prefix: str = "") -> bool:
    return f"{prefix}{field}" in form


def _menu_form_list(form, field: str, prefix: str = "") -> list[str]:
    return form.getlist(f"{prefix}{field}")


def _parse_size_pricing_from_values(form, prefix: str = ""):
    pairs = []
    indexes = []
    marker = f"{prefix}size_name_"
    for key in form.keys():
        if key.startswith(marker):
            suffix = key.removeprefix(marker)
            if suffix.isdigit():
                indexes.append(int(suffix))
    if not indexes:
        indexes = [1, 2]
    for index in sorted(set(indexes)):
        name = _menu_form_value(form, f"size_name_{index}", prefix)
        price_raw = _menu_form_value(form, f"size_price_{index}", prefix)
        if not name:
            continue
        try:
            price = float(price_raw)
        except (TypeError, ValueError):
            continue
        if price < 0:
            continue
        pairs.append({"size": name, "price": round(price, 2)})
    return pairs


def _menu_destination(value):
    # A private catalog bucket keeps category-only items compatible with reports.
    if value.isdigit():
        return db.session.get(MenuNavSection, int(value))
    if not re.fullmatch(r"group:[0-9]{1,9}", value):
        return None
    group = db.session.get(MenuNavGroup, int(value.split(":")[1]))
    if not group or not group.active:
        return None
    direct = next((s for s in group.sections if s.slug == "__direct__"), None)
    if not direct:
        direct = MenuNavSection(group=group, slug="__direct__", label="No subcategory",
                                collection_kind="catalog", active=True, display_order=-1, is_default=False)
        db.session.add(direct)
        db.session.flush()
    return direct


def _menu_nutrition(item, form, prefix=""):
    marker = prefix + "size_name_"
    if _menu_form_has(form, "has_size_variants", prefix) and any(k.startswith(prefix+"nutrition_") for k in form):
        profiles = {}
        seen = set()
        for field in form:
            if not field.startswith(marker) or not field[len(marker):].isdigit():
                continue
            size = form[field].strip().casefold()
            if not size:
                continue
            if size in seen:
                return "Give each serving size a unique name."
            seen.add(size)
            profile = {}
            for key in ("calories","protein_g","carbs_g","fat_g","protein_pct","carbs_pct","fat_pct"):
                raw = _menu_form_value(form, "nutrition_"+field[len(marker):]+"_"+key, prefix)
                if not raw:
                    continue
                if not re.fullmatch(r"[0-9]{1,5}(?:[.][0-9]{1,2})?", raw) or (key.endswith("_pct") and float(raw)>100):
                    return "Check serving nutrition. Use positive values or zero and percentages up to 100."
                profile[key] = float(raw)
            if profile:
                profiles[size] = profile
        item.variant_nutrition = profiles or None
    elif not _menu_form_has(form, "has_size_variants", prefix):
        item.variant_nutrition = None
    for key in ("protein_g", "carbs_g", "fat_g"):
        if _menu_form_has(form, key, prefix):
            raw = _menu_form_value(form, key, prefix)
            if raw and not re.fullmatch(r"[0-9]{1,5}(?:[.][0-9]{1,2})?", raw):
                return "Enter non-negative grams per serving with up to two decimal places."
            setattr(item, key, float(raw) if raw else None)
    if _menu_form_has(form, "dietary_tags", prefix):
        tags = _menu_form_value(form, "dietary_tags", prefix)
        if len(tags) > 200:
            return "Use up to 200 characters for tags."
        item.dietary_tags = ", ".join(dict.fromkeys(t.strip() for t in tags.split(",") if t.strip())) or None
    for key in ("protein_pct", "carbs_pct", "fat_pct"):
        if not _menu_form_has(form, key, prefix):
            continue
        raw = _menu_form_value(form, key, prefix)
        if raw and (not re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{1,2})?", raw) or float(raw) > 100):
            return "Nutrient percentages must be between 0 and 100."
        setattr(item, key, float(raw) if raw else None)
    return None


def _apply_menu_item_form_values(item: MenuItem, form, files, prefix: str = "") -> str | None:
    """Apply one menu editor's values and return a validation error, if any."""
    menu_type_id = _menu_form_value(form, "menu_type_id", prefix)
    if menu_type_id:
        if not menu_type_id.isdigit():
            return "Please select a valid type."
        menu_type = MenuType.query.get(int(menu_type_id))
        if not menu_type:
            return "Please select a valid type."
        item.item_type = menu_type.name

    if _menu_form_has(form, "serving_hours", prefix):
        serving_hours = _menu_form_value(form, "serving_hours", prefix)
        if serving_hours not in dict(SERVING_HOURS_OPTIONS):
            return "Please select valid serving hours."
        item.serving_hours = serving_hours
    if _menu_form_has(form, "visibility_present", prefix):
        item.customer_visible = _menu_form_has(form, "customer_visible", prefix)

    if _menu_form_has(form, "navigation_section_id", prefix):
        navigation_section_id = _menu_form_value(form, "navigation_section_id", prefix)
        section = _menu_destination(navigation_section_id)
        if not section or (section.id != item.navigation_section_id and (
            not section.active or not section.group.active or section.collection_kind != "catalog"
        )):
            return f"Please select a valid menu location for {item.name}."
        item.navigation_section_id = section.id

    item_name = _menu_form_value(form, "name", prefix)
    if _menu_form_has(form, "name", prefix):
        if not item_name:
            return "Please enter the item name."
        item.name = item_name

    uploaded_image = _save_menu_image(files.get(f"{prefix}image_file"))
    if uploaded_image:
        item.image_url = uploaded_image
    else:
        image_url = _menu_form_value(form, "image_url", prefix)
        if _menu_form_has(form, "image_url", prefix):
            item.image_url = image_url or None

    description = _menu_form_value(form, "description", prefix)
    if _menu_form_has(form, "description", prefix):
        item.description = description or None
    if _menu_form_has(form, "hindi_name", prefix):
        hindi_name = _menu_form_value(form, "hindi_name", prefix)
        if len(hindi_name) > 120:
            return "Hindi name must be at most 120 characters."
        item.hindi_name = hindi_name or None
    short_description = _menu_form_value(form, "short_description", prefix)
    if _menu_form_has(form, "short_description", prefix):
        item.short_description = short_description or None

    nutrition_error = _menu_nutrition(item, form, prefix)
    if nutrition_error:
        return nutrition_error
    calories_raw = _menu_form_value(form, "calories", prefix)
    if _menu_form_has(form, "calories", prefix) and not calories_raw:
        item.calories = None
    if calories_raw:
        try:
            item.calories = int(calories_raw)
            if item.calories < 0:
                return "Calories cannot be negative."
        except ValueError:
            return f"Calories must be a whole number for {item.name}."

    price_raw = _menu_form_value(form, "price", prefix)
    if _menu_form_has(form, "price", prefix) and not price_raw:
        return "Please enter an item price."
    if price_raw:
        try:
            item.price = float(price_raw)
            if not math.isfinite(item.price) or item.price < 0:
                return "Price must be a non-negative number."
        except ValueError:
            return f"Please enter a valid price for {item.name}."

    if _menu_form_has(form, "has_size_variants", prefix):
        item.has_size_variants = True
        size_pairs = _parse_size_pricing_from_values(form, prefix)
        if size_pairs:
            item.size_pricing_json = json.dumps(size_pairs)
    else:
        item.has_size_variants = False
        item.size_pricing_json = None

    if _menu_form_has(form, "prep_station", prefix):
        item.prep_station = _normalize_prep_station(_menu_form_value(form, "prep_station", prefix))
    if _menu_form_has(form, "chef_user_id", prefix):
        chef_user_id_raw = _menu_form_value(form, "chef_user_id", prefix)
        if not chef_user_id_raw:
            item.chef_user_id = None
        elif chef_user_id_raw.isdigit():
            chef_user = User.query.get(int(chef_user_id_raw))
            if chef_user and chef_user.active and _is_preparation_responsibility_user(chef_user):
                item.chef_user_id = chef_user.id
            else:
                return f"Please select a valid preparation responsibility for {item.name}."
        else:
            return f"Please select a valid preparation responsibility for {item.name}."

    item.available = _menu_form_has(form, "available", prefix)
    item.is_brownberries_special = _menu_form_has(form, "is_brownberries_special", prefix)
    return None


def _apply_category_filter(query, category_id: int | None):
    if not category_id:
        return query
    return query.filter(
        db.or_(
            MenuItem.category_id == category_id,
            MenuItem.category_ids_json.ilike(f"%{category_id}%"),
        )
    )


def _get_qr_guest_user_id() -> int:
    guest_email = "qr.guest@brownberries.local"
    guest = User.query.filter_by(email=guest_email).first()
    if guest:
        return guest.id
    guest = User(
        full_name="QR Guest",
        email=guest_email,
        password_hash=generate_password_hash("qr-guest"),
        role="staff",
        active=True,
    )
    db.session.add(guest)
    db.session.commit()
    return guest.id


def _parse_line_items_from_request():
    cart_payload = (request.form.get("cart_payload") or "").strip()
    cart_entries = []
    if cart_payload:
        try:
            parsed = json.loads(cart_payload)
            if isinstance(parsed, list):
                for row in parsed:
                    if not isinstance(row, dict):
                        continue
                    try:
                        menu_item_id = int(row.get("menu_item_id"))
                        quantity = int(row.get("quantity"))
                        is_parcel = True if row.get("is_parcel") else False
                        size_label = (row.get("size_label") or "").strip() or None
                        unit_price = float(row.get("unit_price")) if row.get("unit_price") is not None else None
                    except (TypeError, ValueError):
                        continue
                    if quantity > 0:
                        cart_entries.append((menu_item_id, quantity, is_parcel, size_label, unit_price))
        except (json.JSONDecodeError, TypeError):
            pass

    if not cart_entries:
        for value in request.form.getlist("menu_item_id"):
            try:
                menu_item_id = int(value)
                quantity = int(request.form.get(f"qty_{menu_item_id}", 1))
                if quantity > 0:
                    cart_entries.append((menu_item_id, quantity, False, None, None))
            except (TypeError, ValueError):
                continue

    if not cart_entries:
        return []

    merged = {}
    for menu_item_id, quantity, is_parcel, size_label, unit_price in cart_entries:
        key = (menu_item_id, bool(is_parcel), size_label or "", unit_price if unit_price is not None else -1.0)
        merged[key] = merged.get(key, 0) + quantity

    item_ids = list({key[0] for key in merged.keys()})
    items = MenuItem.query.filter(
        MenuItem.id.in_(item_ids),
        MenuItem.available.is_(True),
        MenuItem.is_deleted.is_(False),
    ).all()
    all_category_rows = MenuCategory.query.order_by(MenuCategory.name.asc()).all()
    all_category_name_by_id = {row.id: row.name for row in all_category_rows}
    items = [
        item
        for item in items
        if menu_item_window_is_open(item)
        and is_customer_visible(item, all_category_name_by_id)
    ]
    item_by_id = {item.id: item for item in items}
    line_items = []
    for (menu_item_id, is_parcel, size_label, unit_price_key), quantity in merged.items():
        menu_item = item_by_id.get(menu_item_id)
        if menu_item:
            line_items.append((menu_item, quantity, is_parcel, size_label or None, None if unit_price_key == -1.0 else unit_price_key))
    return line_items


def _find_default_water_menu_item():
    item = (
        MenuItem.query.filter(
            db.func.lower(MenuItem.name) == "water",
            MenuItem.is_deleted.is_(False),
        )
        .order_by(MenuItem.available.desc(), MenuItem.id.asc())
        .first()
    )
    if item:
        return item
    return (
        MenuItem.query.filter(
            db.func.lower(MenuItem.name).like("water%"),
            MenuItem.is_deleted.is_(False),
        )
        .order_by(MenuItem.available.desc(), MenuItem.id.asc())
        .first()
    )


def _append_auto_water_if_needed(table_id: int, line_items, force_first_cycle: bool = False):
    if not line_items:
        return line_items
    table = CafeTable.query.get(table_id)
    if not table or (table.name or "").strip().upper() == "DL":
        return line_items
    if not force_first_cycle:
        today_start, today_end = _current_ist_day_bounds()
        has_active_orders = db.session.query(CafeOrder.id).filter(
            CafeOrder.table_id == table_id,
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
        ).first()
        if has_active_orders:
            return line_items
    water_item = _find_default_water_menu_item()
    if not water_item:
        return line_items
    updated_items = list(line_items or [])
    if water_item.has_size_variants and water_item.size_pricing_json:
        try:
            variants = json.loads(water_item.size_pricing_json)
            if isinstance(variants, list) and variants:
                first = variants[0] if isinstance(variants[0], dict) else {}
                size_label = (first.get("size") or "").strip() or None
                unit_price = float(first.get("price")) if first.get("price") is not None else float(water_item.price)
                updated_items.append((water_item, 1, False, size_label, unit_price))
                return updated_items
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    updated_items.append((water_item, 1, False, None, float(water_item.price)))
    return updated_items


def _normalized_line_item_signature(line_items) -> list[tuple[int, int, int, str, float]]:
    signature = []
    for row in line_items or []:
        if len(row) == 5:
            menu_item, qty, is_parcel, size_label, unit_price = row
        elif len(row) == 3:
            menu_item, qty, is_parcel = row
            size_label = None
            unit_price = None
        else:
            menu_item, qty = row
            is_parcel = False
            size_label = None
            unit_price = None
        signature.append(
            (
                int(menu_item.id),
                int(qty or 0),
                1 if is_parcel else 0,
                (size_label or "").strip(),
                round(float(unit_price if unit_price is not None else menu_item.price or 0), 2),
            )
        )
    signature.sort()
    return signature


def _order_signature(order: CafeOrder) -> list[tuple[int, int, int, str, float]]:
    signature = []
    for item in order.order_items:
        signature.append(
            (
                int(item.menu_item_id),
                int(item.quantity or 0),
                1 if item.is_parcel else 0,
                (item.size_label or "").strip(),
                round(float(item.unit_price or 0), 2),
            )
        )
    signature.sort()
    return signature


def _cancel_orphan_active_orders(table_id: int):
    candidate_orders = (
        CafeOrder.query.options(joinedload(CafeOrder.order_items))
        .filter(
            CafeOrder.table_id == table_id,
            CafeOrder.status.notin_(["paid", "cancelled"]),
        )
        .all()
    )
    changed = False
    for order in candidate_orders:
        if order.order_items:
            continue
        order.status = "cancelled"
        changed = True
    if changed:
        db.session.commit()


def _find_recent_duplicate_order(table_id: int, ordered_by_user_id: int, status: str, allowed_signatures, window_seconds: int = 2):
    if not allowed_signatures:
        return None
    created_after = datetime.utcnow() - timedelta(seconds=window_seconds)
    candidates = (
        CafeOrder.query.options(joinedload(CafeOrder.order_items))
        .filter(
            CafeOrder.table_id == table_id,
            CafeOrder.ordered_by_user_id == ordered_by_user_id,
            CafeOrder.status == status,
            CafeOrder.created_at >= created_after,
        )
        .order_by(CafeOrder.created_at.desc())
        .all()
    )
    for order in candidates:
        if not order.order_items:
            order.status = "cancelled"
            db.session.commit()
            continue
        if tuple(_order_signature(order)) in allowed_signatures:
            return order
    return None


def _haversine_km(lat1, lng1, lat2, lng2):
    radius_km = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return radius_km * c


def _create_order(table_id: int, ordered_by_user_id: int, status: str, payment_type, payment_reference):
    raw_line_items = _parse_line_items_from_request()
    if not raw_line_items:
        return None
    _cancel_orphan_active_orders(table_id)
    allowed_signatures = {
        tuple(_normalized_line_item_signature(raw_line_items)),
        tuple(_normalized_line_item_signature(_append_auto_water_if_needed(table_id, raw_line_items, force_first_cycle=True))),
    }
    duplicate_order = _find_recent_duplicate_order(table_id, ordered_by_user_id, status, allowed_signatures)
    if duplicate_order:
        return duplicate_order
    line_items = _append_auto_water_if_needed(table_id, raw_line_items)
    return create_cafe_order(
        table_id=table_id,
        ordered_by_user_id=ordered_by_user_id,
        line_items=line_items,
        status=status,
        payment_type=payment_type,
        payment_reference=payment_reference,
    )


def _recalculate_order_totals(order: CafeOrder):
    line_total = 0.0
    packaging_charge = 0.0
    partner_quantity = 0
    order_items = (
        CafeOrderItem.query.filter_by(order_id=order.id)
        .order_by(CafeOrderItem.id.asc())
        .all()
    )
    for oi in order_items:
        if (oi.approval_status or "pending") == "rejected":
            continue
        line_total += float(oi.unit_price or 0) * int(oi.quantity or 0)
        partner_quantity += int(oi.quantity or 0)
        if order.partner_data:
            continue
        if order.is_delivery:
            packaging_charge += 20.0 * int(oi.quantity or 0)
        elif oi.is_parcel:
            packaging_charge += 20.0 * int(oi.quantity or 0)
    order.packaging_charge = round(packaging_charge, 2)
    order.service_tax_amount = 0.0
    order.gst_amount = 0.0
    order.cst_amount = 0.0
    if order.partner_data:
        order.partner_data = price_partner_order(order.partner_data, round(line_total * 100), partner_quantity)
        order.packaging_charge = order.partner_data["packaging"] / 100
        order.delivery_charge = order.partner_data["fee"] / 100 if order.partner_data["food"] else 0
        order.total_amount = order.partner_data["due"] / 100
        return
    order.total_amount = round(line_total + order.packaging_charge + float(order.delivery_charge or 0), 2)


def _apply_recipe_inventory_deduction(order: CafeOrder):
    if not order or not order.order_items:
        return
    item_qty_map: dict[int, int] = {}
    for oi in order.order_items:
        item_qty_map[oi.menu_item_id] = item_qty_map.get(oi.menu_item_id, 0) + int(oi.quantity or 0)
    if not item_qty_map:
        return
    recipes = InventoryRecipe.query.filter(
        InventoryRecipe.menu_item_id.in_(list(item_qty_map.keys())),
        InventoryRecipe.active.is_(True),
    ).all()
    recipe_by_menu = {r.menu_item_id: r for r in recipes}
    for menu_item_id, qty in item_qty_map.items():
        recipe = recipe_by_menu.get(menu_item_id)
        if not recipe:
            continue
        for ing in recipe.ingredients:
            inv_item = ing.inventory_item
            if not inv_item:
                continue
            deduct_qty = float(ing.qty_per_menu or 0) * float(qty)
            before = float(inv_item.current_amount or 0)
            inv_item.current_amount = round(max(0.0, before - deduct_qty), 3)
            _record_inventory_movement(
                inv_item,
                before=before,
                after=inv_item.current_amount,
                movement_type="consumption",
                reason=f"Recipe consumption for order {order.id}",
                reference_type="order",
                reference_id=order.id,
            )


def _receipt_link_for_order(order: CafeOrder) -> str:
    base = (current_app.config.get("PUBLIC_BASE_URL") or request.host_url.rstrip("/")).rstrip("/")
    link = f"{base}/cafe/receipt/{order.id}"
    return link + "?ticket=" + receipt_token(order) if order.partner_data else link


def _parse_cash_denominations(raw: str | None) -> dict[str, int]:
    """Parse comma-separated cash values such as ``500, note:200, coin:20``."""
    counts = {key: 0 for key in CASH_DENOMINATION_KEYS}
    for token in str(raw or "").replace("₹", "").split(","):
        token = token.strip().lower()
        if not token:
            continue
        kind = "note"
        if ":" in token:
            prefix, token = (part.strip() for part in token.split(":", 1))
            if prefix in {"coin", "coins"}:
                kind = "coin"
            elif prefix in {"note", "notes"}:
                kind = "note"
        token = token.replace("rs", "").replace(".", "").strip()
        try:
            value = int(token)
        except (TypeError, ValueError):
            continue
        key = f"{kind}_{value}"
        if key not in counts:
            # Plain 20/10/5 entries are treated as notes first because that is
            # the least surprising interpretation for cash received.
            alternate = f"coin_{value}"
            if kind == "note" and alternate in counts and value not in CASH_NOTE_DENOMINATIONS:
                key = alternate
            else:
                continue
        counts[key] += 1
    return {key: value for key, value in counts.items() if value > 0}


def _cash_denominations_amount(counts: dict[str, int] | None) -> float:
    return round(
        sum(CASH_DENOMINATION_VALUES.get(key, 0) * max(0, int(value or 0)) for key, value in (counts or {}).items()),
        2,
    )


def _cash_denominations_label(counts: dict[str, int] | None) -> str:
    labels = []
    for key in CASH_DENOMINATION_KEYS:
        count = int((counts or {}).get(key, 0) or 0)
        if count:
            kind, value = key.split("_", 1)
            labels.append(f"{kind} ₹{value} x {count}")
    return ", ".join(labels)


def _greedy_cash_denominations(amount: float, available: dict[str, int] | None = None) -> dict[str, int]:
    """Return a practical note/coin combination for a whole-rupee amount."""
    remaining = max(0, int(round(float(amount or 0))))
    result: dict[str, int] = {}
    for key in CASH_DENOMINATION_KEYS:
        value = CASH_DENOMINATION_VALUES[key]
        limit = remaining // value
        if available is not None:
            limit = min(limit, max(0, int(available.get(key, 0) or 0)))
        if limit:
            result[key] = limit
            remaining -= value * limit
    return result


def _cash_counter_snapshot() -> dict:
    counts = {key: 0 for key in CASH_DENOMINATION_KEYS}
    total = 0.0
    for entry in CashCounterEntry.query.filter(
        CashCounterEntry.is_deleted.is_(False)
    ).order_by(CashCounterEntry.occurred_at.asc(), CashCounterEntry.id.asc()).all():
        sign = 1 if entry.entry_type == "deposit" else -1
        total += sign * float(entry.amount or 0)
        try:
            raw_counts = json.loads(entry.denominations_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_counts = {}
        for key, value in raw_counts.items():
            if key in counts:
                counts[key] += sign * int(value or 0)
    return {
        "total": round(total, 2),
        "tracked_cash": round(_cash_denominations_amount(counts), 2),
        "counts": counts,
        "unallocated": round(total - _cash_denominations_amount(counts), 2),
    }


def _cash_counter_period(period: str, start_raw: str = "", end_raw: str = "") -> tuple[date, date]:
    today = datetime.now(IST_TZ).date()
    period = (period or "today").strip().lower()
    if period == "custom":
        try:
            start = date.fromisoformat(start_raw)
            end = date.fromisoformat(end_raw or start_raw)
            return min(start, end), max(start, end)
        except ValueError:
            return today, today
    if period == "yesterday":
        return today - timedelta(days=1), today - timedelta(days=1)
    if period in {"this_week", "last_week"}:
        monday = today - timedelta(days=today.weekday())
        start = monday if period == "this_week" else monday - timedelta(days=7)
        return start, start + timedelta(days=6)
    if period in {"this_month", "last_month"}:
        first = today.replace(day=1)
        if period == "last_month":
            last_month_end = first - timedelta(days=1)
            first = last_month_end.replace(day=1)
        return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])
    if period in {"this_year", "last_year"}:
        year = today.year if period == "this_year" else today.year - 1
        return date(year, 1, 1), date(year, 12, 31)
    return today, today


def _cash_counter_entries_between(start: date, end: date) -> list[CashCounterEntry]:
    start_utc = _utc_naive_from_ist(datetime.combine(start, time.min))
    end_utc = _utc_naive_from_ist(datetime.combine(end + timedelta(days=1), time.min))
    return CashCounterEntry.query.options(
        joinedload(CashCounterEntry.created_by),
        joinedload(CashCounterEntry.source_order),
        joinedload(CashCounterEntry.table),
    ).filter(
        CashCounterEntry.is_deleted.is_(False),
        CashCounterEntry.occurred_at >= start_utc,
        CashCounterEntry.occurred_at < end_utc,
    ).order_by(CashCounterEntry.occurred_at.desc(), CashCounterEntry.id.desc()).all()


def _parse_split_payment_rows():
    from .cash_desk import money
    rows = []
    drawer_counts = _cash_counter_snapshot().get("counts", {})
    available_counts = {
        key: max(0, int(drawer_counts.get(key, 0) or 0))
        for key in CASH_DENOMINATION_KEYS
    }
    try:
        row_count = int(request.form.get("payment_row_count") or 1)
    except (ValueError, TypeError):
        return None, "Invalid payment row count."
    if not 1 <= row_count <= 12:
        return None, "Use between 1 and 12 payment rows."
    for idx in range(1, row_count + 1):
        payment_type = (request.form.get(f"payment_type_{idx}") or "").strip()
        try:
            amount = money(request.form.get(f"payment_amount_{idx}") or 0)
        except ValueError as exc:
            return None, str(exc)
        reference = (request.form.get(f"payment_reference_{idx}") or "").strip()
        cash_received_raw = (request.form.get(f"cash_received_denominations_{idx}") or "").strip()
        cash_return_raw = (request.form.get(f"cash_return_denominations_{idx}") or "").strip()
        if not payment_type and amount <= 0 and not reference:
            continue
        if not payment_type or amount <= 0:
            return None, "Each payment row must have a method and an amount."
        methods = {"cash": "Cash", "card": "Card", "card tap": "Card Tap", "card dip": "Card Dip", "upi": "UPI", "qr": "QR"}
        if payment_type.lower() not in methods:
            return None, "Select Cash, Card or UPI for each payment."
        payment_type = methods[payment_type.lower()]
        if payment_type != "Cash" and (cash_received_raw or cash_return_raw):
            return None, "Cash denominations cannot be recorded against Card or UPI. Verify the payment method."
        amount = float(amount)
        row = {"method": payment_type, "amount": amount, "reference": reference}
        if payment_type.lower() == "cash":
            received_counts = _parse_cash_denominations(cash_received_raw)
            return_counts = _parse_cash_denominations(cash_return_raw)
            if not received_counts:
                return None, "Select the cash denominations received from the customer."
            cash_tendered = _cash_denominations_amount(received_counts)
            change_amount = _cash_denominations_amount(return_counts)
            if cash_tendered + 0.001 < amount:
                return None, "Cash received cannot be lower than the amount being settled."
            expected_change = round(cash_tendered - amount, 2)
            if round(change_amount - expected_change, 2) != 0:
                return None, f"Cash returned must total ₹{expected_change:.2f}."
            unavailable = [
                key for key, count in return_counts.items()
                if int(count or 0) > available_counts.get(key, 0) + received_counts.get(key, 0)
            ]
            if unavailable:
                unavailable_label = _cash_denominations_label({key: return_counts[key] for key in unavailable})
                return None, f"Cash Counter does not have enough of the selected returned denominations: {unavailable_label}."
            for key in CASH_DENOMINATION_KEYS:
                available_counts[key] = (
                    available_counts.get(key, 0)
                    + received_counts.get(key, 0)
                    - return_counts.get(key, 0)
                )
            row.update(
                {
                    "cash_tendered": round(cash_tendered, 2),
                    "cash_received_denominations": received_counts,
                    "cash_return_denominations": return_counts,
                    "change_amount": change_amount,
                }
            )
        rows.append(row)
    if not rows:
        return None, "Add at least one payment entry."
    return rows, ""


def _send_receipt_sms(country_code: str, mobile: str, message: str):
    return send_sms_from_config(current_app.instance_path, country_code, mobile, message)


def _receipt_sms_message(order: CafeOrder) -> str:
    public_no = _format_pickup_number(order)
    internal_ref = order.display_code or _format_internal_order_code(order)
    paid_label = _format_ist(order.paid_at or datetime.utcnow(), "%d %b %Y, %I:%M %p")
    total_amount = round(float(order.total_amount or 0), 2)
    payment_label = (order.payment_type or "Payment").strip()
    table_label = "Delivery" if order.is_delivery else (order.table.name if order.table else "Cafe")
    receipt_link = _receipt_link_for_order(order)
    return (
        "Brownberries Cafe\n"
        f"Receipt: Order #{public_no}\n"
        f"Ref: {internal_ref}\n"
        f"Table: {table_label}\n"
        f"Total: Rs {total_amount:.2f}\n"
        f"Paid via: {payment_label}\n"
        f"Time: {paid_label}\n"
        f"Receipt Link: {receipt_link}"
    )


def create_cafe_order(
    table_id: int,
    ordered_by_user_id: int,
    line_items,
    status: str = "open",
    payment_type=None,
    payment_reference=None,
    is_delivery: bool = False,
    delivery_customer_name: str | None = None,
    delivery_customer_mobile: str | None = None,
    delivery_address: str | None = None,
    delivery_lat: float | None = None,
    delivery_lng: float | None = None,
    delivery_map_url: str | None = None,
    partner_data=None,
):
    if not line_items:
        return None
    today = datetime.now(IST_TZ).date()
    day_start_utc = _utc_naive_from_ist(datetime.combine(today, time.min))
    day_end_utc = _utc_naive_from_ist(datetime.combine(today + timedelta(days=1), time.min))
    today_count = CafeOrder.query.filter(
        CafeOrder.created_at >= day_start_utc,
        CafeOrder.created_at < day_end_utc,
    ).count()
    daily_seq = today_count + 1

    order = CafeOrder(
        table_id=table_id,
        ordered_by_user_id=ordered_by_user_id,
        status=status,
        payment_type=payment_type,
        payment_reference=payment_reference,
        is_delivery=is_delivery,
        partner_data=partner_data,
        delivery_customer_name=delivery_customer_name,
        delivery_customer_mobile=delivery_customer_mobile,
        delivery_address=delivery_address,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        delivery_map_url=delivery_map_url,
        daily_sequence=daily_seq,
        display_code="",
    )
    db.session.add(order)
    db.session.flush()
    _normalize_single_order_code(order, daily_seq)
    if partner_data:
        order.table.name = f"{order.destination_label} · {order.id}"

    for row in line_items:
        if len(row) == 5:
            menu_item, qty, is_parcel, size_label, unit_price = row
        elif len(row) == 3:
            menu_item, qty, is_parcel = row
            size_label = None
            unit_price = None
        else:
            menu_item, qty = row
            is_parcel = False
            size_label = None
            unit_price = None
        price_to_use = float(unit_price) if unit_price is not None else float(menu_item.price)
        order_item = CafeOrderItem(
            order_id=order.id,
            menu_item_id=menu_item.id,
            quantity=qty,
            unit_price=price_to_use,
            size_label=size_label,
            is_parcel=bool(is_parcel),
            approval_status="pending" if status == "pending_approval" else "approved",
            prep_status="pending",
        )
        db.session.add(order_item)
        snapshot_active_daily_ownership(order_item, today)

    delivery_distance_km = 0.0
    delivery_charge = 0.0
    if is_delivery and not partner_data and delivery_lat is not None and delivery_lng is not None:
        cafe_lat = 25.207989477704068
        cafe_lng = 80.87374457551877
        direct_km = _haversine_km(cafe_lat, cafe_lng, float(delivery_lat), float(delivery_lng))
        delivery_distance_km = round(direct_km * 1.3, 2)
        delivery_charge = round(delivery_distance_km * 5.0, 2)

    order.delivery_distance_km = delivery_distance_km
    order.delivery_charge = partner_data["fee"] / 100 if partner_data else delivery_charge
    _recalculate_order_totals(order)
    _refresh_order_status_from_items(order)
    _apply_recipe_inventory_deduction(order)
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit("order_created", payload, namespace="/kitchen")
    socketio.emit("order_created", payload, namespace="/table")
    return order


@bp.route("/")
@login_required
def home():
    cfg = load_deployment_config(current_app.instance_path)
    tax_settings = _tax_settings()
    public_base = (current_app.config.get("PUBLIC_BASE_URL") or request.host_url.rstrip("/")).rstrip("/")
    attendance_settings = _attendance_settings()
    today_start, today_end = _current_ist_day_bounds()
    _ensure_workstations_seeded()
    workstation_options = _all_workstations()
    workstation_group_options = _all_workstation_groups()
    sms_enabled = str(cfg.get("SMS_ENABLED", "0")).strip() in ["1", "true", "True"]
    sms_ca_bundle = (cfg.get("SMS_CA_BUNDLE") or "").strip()
    fast2sms_api_key = (cfg.get("FAST2SMS_API_KEY") or "").strip()
    fast2sms_route = (cfg.get("FAST2SMS_ROUTE") or "q").strip().lower()
    fast2sms_sender_id = (cfg.get("FAST2SMS_SENDER_ID") or "").strip()
    fast2sms_template_id = (cfg.get("FAST2SMS_TEMPLATE_ID") or "").strip()
    fast2sms_entity_id = (cfg.get("FAST2SMS_ENTITY_ID") or "").strip()
    fast2sms_key_hint = f"{fast2sms_api_key[:4]}...{fast2sms_api_key[-4:]}" if len(fast2sms_api_key) >= 10 else ("Set" if fast2sms_api_key else "")
    qr_order_cutoff_time = _format_cutoff_value(cfg.get("QR_ORDER_CUTOFF_TIME"))
    staff_order_cutoff_time = _format_cutoff_value(cfg.get("STAFF_ORDER_CUTOFF_TIME"))
    serving_hours = menu_period_settings()
    kiosk_token = (cfg.get("KDS_KIOSK_TOKEN") or "").strip()
    reception_kiosk_token = (cfg.get("RECEPTION_KIOSK_TOKEN") or "").strip()
    inventory_health_settings = _inventory_settings()
    deficit_inventory_count = sum(
        _inventory_item_status(item, inventory_health_settings) == "deficit"
        for item in InventoryItem.query.all()
    )
    return render_template(
        "cafe/home.html",
        tables=CafeTable.query.filter(~CafeTable.qr_slug.startswith("dispatch-")).count(),
        open_orders=CafeOrder.query.filter(
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
        ).count(),
        low_stock=deficit_inventory_count,
        delivery_open_orders=CafeOrder.query.filter_by(is_delivery=True).filter(
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
        ).count(),
        upcoming_bookings=TableBooking.query.filter(
            TableBooking.booking_date >= date.today(),
            TableBooking.status == "booked",
        ).count(),
        public_notice_text=(cfg.get("PUBLIC_NOTICE_TEXT", "") or "").strip(),
        public_notice_enabled=(cfg.get("PUBLIC_NOTICE_ENABLED", "0") in [1, "1", True, "true", "True"]),
        sms_enabled=sms_enabled,
        sms_ca_bundle=sms_ca_bundle,
        fast2sms_key_hint=fast2sms_key_hint,
        fast2sms_route=fast2sms_route,
        fast2sms_sender_id=fast2sms_sender_id,
        fast2sms_template_id=fast2sms_template_id,
        fast2sms_entity_id=fast2sms_entity_id,
        qr_order_cutoff_time=qr_order_cutoff_time,
        staff_order_cutoff_time=staff_order_cutoff_time,
        regular_start_time=serving_hours["regular"]["start_time"],
        regular_end_time=serving_hours["regular"]["end_time"],
        breakfast_start_time=serving_hours["breakfast"]["start_time"],
        contact_phone=cafe_contact(),
        contact_csrf=session.setdefault("contact_csrf", secrets.token_hex(24)),
        breakfast_end_time=serving_hours["breakfast"]["end_time"],
        service_charge_rate=tax_settings["service_charge_rate"],
        kiosk_token=kiosk_token,
        workstation_options=workstation_options,
        workstation_kiosk_urls=[
            {
                "slug": station.slug,
                "name": station.name,
                "url": f"{public_base}{_kiosk_display_url(kiosk_token, station.slug)}" if kiosk_token else "",
            }
            for station in workstation_options
        ],
        workstation_group_kiosk_urls=[
            {
                "slug": group.slug,
                "name": group.name,
                "stations": ", ".join(
                    station.name for station in group.workstations if station.active
                ),
                "url": f"{public_base}{_kiosk_display_url(kiosk_token, group=group.slug)}" if kiosk_token else "",
            }
            for group in workstation_group_options
        ],
        reception_kiosk_token=reception_kiosk_token,
        reception_kiosk_url=f"{public_base}{_reception_kiosk_url(reception_kiosk_token)}" if reception_kiosk_token else "",
        attendance_cafe_lat=attendance_settings["cafe_lat"],
        attendance_cafe_lng=attendance_settings["cafe_lng"],
        attendance_radius_m=attendance_settings["radius_m"],
        attendance_leniency_minutes=attendance_settings["leniency_minutes"],
        attendance_outside_grace_minutes=attendance_settings["outside_grace_minutes"],
        attendance_offline_grace_minutes=attendance_settings["offline_grace_minutes"],
        attendance_location_failure_grace_minutes=attendance_settings["location_failure_grace_minutes"],
        staff_attendance_qr_url=f"{public_base}{url_for('main.staff_attendance_check_in')}",
        staff_attendance_qr_png_url=url_for("cafe.staff_attendance_qr_png"),
    )


@bp.route("/public-notice", methods=["POST"])
@roles_required("admin", "manager")
def update_public_notice():
    text = (request.form.get("notice_text") or "").strip()
    enabled = True if request.form.get("notice_enabled") else False
    save_deployment_config(
        current_app.instance_path,
        {
            "PUBLIC_NOTICE_TEXT": text,
            "PUBLIC_NOTICE_ENABLED": "1" if (enabled and text) else "0",
        },
    )
    flash("Public notification updated.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/sms-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_sms_settings():
    cfg = load_deployment_config(current_app.instance_path)
    sms_enabled = True if request.form.get("sms_enabled") else False
    ca_bundle = (request.form.get("sms_ca_bundle") or "").strip()
    fast2sms_api_key = (request.form.get("fast2sms_api_key") or "").strip()
    fast2sms_route = (request.form.get("fast2sms_route") or "q").strip().lower()
    if fast2sms_route not in {"q", "dlt_manual"}:
        fast2sms_route = "q"
    fast2sms_sender_id = (request.form.get("fast2sms_sender_id") or "").strip()
    fast2sms_template_id = (request.form.get("fast2sms_template_id") or "").strip()
    fast2sms_entity_id = (request.form.get("fast2sms_entity_id") or "").strip()

    updates = {
        "SMS_ENABLED": "1" if sms_enabled else "0",
        "SMS_CA_BUNDLE": ca_bundle or (cfg.get("SMS_CA_BUNDLE") or ""),
        "FAST2SMS_API_KEY": fast2sms_api_key or (cfg.get("FAST2SMS_API_KEY") or ""),
        "FAST2SMS_BASE_URL": "https://www.fast2sms.com/dev/bulkV2",
        "FAST2SMS_ROUTE": fast2sms_route,
        "FAST2SMS_SENDER_ID": fast2sms_sender_id,
        "FAST2SMS_TEMPLATE_ID": fast2sms_template_id,
        "FAST2SMS_ENTITY_ID": fast2sms_entity_id,
    }
    save_deployment_config(current_app.instance_path, updates)
    flash("SMS gateway settings saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/order-cutoff-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_order_cutoff_settings():
    qr_cutoff = _format_cutoff_value(request.form.get("qr_order_cutoff_time"))
    staff_cutoff = _format_cutoff_value(request.form.get("staff_order_cutoff_time"))
    save_deployment_config(
        current_app.instance_path,
        {
            "QR_ORDER_CUTOFF_TIME": qr_cutoff,
            "STAFF_ORDER_CUTOFF_TIME": staff_cutoff,
        },
    )
    flash("Order cutoff settings saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.post("/contact-settings")
@roles_required("admin", "manager")
def update_contact_settings():
    token = session.get("contact_csrf")
    if not token or not secrets.compare_digest(token.encode(), request.form.get("csrf", "").encode()):
        return "Invalid form token", 400
    phone = re.sub(r"[\s()-]", "", request.form.get("contact_phone", "")).removeprefix("+91")
    if not re.fullmatch(r"[0-9]{10}", phone):
        flash("Enter a 10-digit Indian contact number.", "error")
    else:
        save_deployment_config(current_app.instance_path, {"CAFE_CONTACT_PHONE": phone})
        flash("Brownberries contact number saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/breakfast-settings", methods=["POST"])
@bp.route("/menu-serving-hours", methods=["POST"])
@roles_required("admin", "manager")
def update_menu_serving_hours():
    regular_start = _parse_cutoff_time(request.form.get("regular_start_time"))
    regular_end = _parse_cutoff_time(request.form.get("regular_end_time"))
    breakfast_start = _parse_cutoff_time(request.form.get("breakfast_start_time"))
    breakfast_end = _parse_cutoff_time(request.form.get("breakfast_end_time"))
    if not regular_start or not regular_end or regular_start == regular_end:
        flash("Regular Hours start and end must be different valid times.", "error")
        return redirect(url_for("cafe.home"))
    if not breakfast_start or not breakfast_end or breakfast_start == breakfast_end:
        flash("Breakfast Hours start and end must be different valid times.", "error")
        return redirect(url_for("cafe.home"))
    save_deployment_config(
        current_app.instance_path,
        {
            "REGULAR_MENU_START_TIME": regular_start.strftime("%H:%M"),
            "REGULAR_MENU_END_TIME": regular_end.strftime("%H:%M"),
            "BREAKFAST_MENU_START_TIME": breakfast_start.strftime("%H:%M"),
            "BREAKFAST_MENU_END_TIME": breakfast_end.strftime("%H:%M"),
            "BREAKFAST_START_TIME": breakfast_start.strftime("%H:%M"),
            "BREAKFAST_END_TIME": breakfast_end.strftime("%H:%M"),
        },
    )
    flash("Menu serving hours saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/tax-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_tax_settings():
    try:
        service_charge_rate = round(float(request.form.get("service_charge_rate") or 0), 2)
    except (TypeError, ValueError):
        flash("Service charge must be a valid number.", "error")
        return redirect(url_for("cafe.home"))
    if service_charge_rate < 5 or service_charge_rate > 10:
        flash("Default service charge must be between 5% and 10%.", "error")
        return redirect(url_for("cafe.home"))
    save_deployment_config(
        current_app.instance_path,
        {
            "SERVICE_CHARGE_RATE": f"{service_charge_rate:.2f}",
        },
    )
    flash("Service charge setting saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/attendance-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_attendance_settings():
    raw_lat = (request.form.get("attendance_cafe_lat") or "").strip()
    raw_lng = (request.form.get("attendance_cafe_lng") or "").strip()
    raw_radius = (request.form.get("attendance_radius_m") or "").strip()
    raw_leniency = (request.form.get("attendance_leniency_minutes") or "").strip()
    raw_outside_grace = (request.form.get("attendance_outside_grace_minutes") or "").strip()
    raw_offline_grace = (request.form.get("attendance_offline_grace_minutes") or "").strip()
    raw_location_failure_grace = (request.form.get("attendance_location_failure_grace_minutes") or "").strip()
    try:
        cafe_lat = float(raw_lat)
        cafe_lng = float(raw_lng)
        radius_m = float(raw_radius)
        leniency_minutes = int(float(raw_leniency or 10))
        outside_grace_minutes = int(float(raw_outside_grace or 5))
        offline_grace_minutes = int(float(raw_offline_grace or 60))
        location_failure_grace_minutes = int(float(raw_location_failure_grace or 5))
    except (TypeError, ValueError):
        flash("Attendance geofence settings must be valid numbers.", "error")
        return redirect(url_for("cafe.home"))
    if radius_m < 20 or radius_m > 10000:
        flash("Attendance geofence radius must be between 20 and 10000 meters.", "error")
        return redirect(url_for("cafe.home"))
    if not -90 <= cafe_lat <= 90 or not -180 <= cafe_lng <= 180:
        flash("Cafe latitude must be between -90 and 90, and longitude must be between -180 and 180.", "error")
        return redirect(url_for("cafe.home"))
    if not 0 <= leniency_minutes <= 120:
        flash("Attendance leniency must be between 0 and 120 minutes.", "error")
        return redirect(url_for("cafe.home"))
    if not 1 <= outside_grace_minutes <= 120 or not 1 <= offline_grace_minutes <= 240 or not 1 <= location_failure_grace_minutes <= 120:
        flash("Attendance grace values are outside the allowed range.", "error")
        return redirect(url_for("cafe.home"))
    save_deployment_config(
        current_app.instance_path,
        {
            "ATTENDANCE_CAFE_LAT": str(cafe_lat),
            "ATTENDANCE_CAFE_LNG": str(cafe_lng),
            "ATTENDANCE_RADIUS_METERS": str(radius_m),
            "ATTENDANCE_LENIENCY_MINUTES": str(leniency_minutes),
            "ATTENDANCE_OUTSIDE_GRACE_MINUTES": str(outside_grace_minutes),
            "ATTENDANCE_OFFLINE_GRACE_MINUTES": str(offline_grace_minutes),
            "ATTENDANCE_LOCATION_FAILURE_GRACE_MINUTES": str(location_failure_grace_minutes),
        },
    )
    flash("Attendance geofence settings saved.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/attendance-checkin-qr.png")
@roles_required("admin", "manager")
def staff_attendance_qr_png():
    public_base = (current_app.config.get("PUBLIC_BASE_URL") or request.host_url.rstrip("/")).rstrip("/")
    qr_url = f"{public_base}{url_for('main.staff_attendance_check_in')}"
    qr = qrcode.QRCode(border=3, box_size=10)
    qr.add_data(qr_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return Response(
        output.getvalue(),
        headers={
            "Content-Type": "image/png",
            "Content-Disposition": 'inline; filename="brownberries-staff-attendance-qr.png"',
        },
    )


@bp.route("/kiosk-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_kiosk_settings():
    raw_token = (request.form.get("kiosk_token") or "").strip()
    if not raw_token:
        raw_token = secrets.token_urlsafe(18)
    save_deployment_config(
        current_app.instance_path,
        {
            "KDS_KIOSK_TOKEN": raw_token,
        },
    )
    flash("Prep display kiosk URLs updated.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/reception-kiosk-settings", methods=["POST"])
@roles_required("admin", "manager")
def update_reception_kiosk_settings():
    raw_token = (request.form.get("reception_kiosk_token") or "").strip()
    if not raw_token:
        raw_token = secrets.token_urlsafe(18)
    save_deployment_config(
        current_app.instance_path,
        {
            "RECEPTION_KIOSK_TOKEN": raw_token,
        },
    )
    flash("Reception kiosk URL updated.", "success")
    return redirect(url_for("cafe.home"))


@bp.route("/sms-settings/test", methods=["POST"])
@roles_required("admin", "manager")
def test_sms_settings():
    cc = (request.form.get("test_country_code") or "+91").strip()
    mobile = "".join(ch for ch in (request.form.get("test_mobile") or "") if ch.isdigit())
    message = (request.form.get("test_message") or "").strip() or "Brownberries Cafe SMS test message."
    if not mobile:
        flash("Please enter a valid test mobile number.", "error")
        return redirect(url_for("cafe.home"))
    ok, msg = _send_receipt_sms(cc, mobile, message)
    if ok:
        flash("Test SMS sent successfully.", "success")
    else:
        flash(f"Test SMS failed: {msg}", "error")
    return redirect(url_for("cafe.home"))


@bp.route("/bookings", methods=["GET", "POST"])
@roles_required("admin", "manager", "cashier")
def bookings():
    if request.method == "POST":
        booking = TableBooking.query.get_or_404(int(request.form["booking_id"]))
        new_status = (request.form.get("status") or "booked").strip().lower()
        if new_status not in ["booked", "confirmed", "arrived", "completed", "cancelled", "no_show"]:
            new_status = "booked"
        booking.status = new_status
        db.session.commit()
        flash("Booking status updated.", "success")
        return redirect(url_for("cafe.bookings", status=request.args.get("status", "")))

    status = (request.args.get("status") or "").strip().lower()
    bookings_query = TableBooking.query
    if status:
        bookings_query = bookings_query.filter(TableBooking.status == status)
    bookings_list = (
        bookings_query.order_by(TableBooking.booking_date.asc(), TableBooking.start_hour.asc(), TableBooking.created_at.asc())
        .all()
    )
    return render_template("cafe/bookings.html", bookings=bookings_list, selected_status=status)


@bp.route("/deliveries")
@roles_required("admin", "manager", "delivery_partner")
def delivery_locations():
    cafe_lat = 25.207989477704068
    cafe_lng = 80.87374457551877
    orders = (
        CafeOrder.query.options(joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item))
        .filter(CafeOrder.is_delivery.is_(True), CafeOrder.status.notin_(["paid", "cancelled"]))
        .order_by(CafeOrder.created_at.asc())
        .all()
    )
    return render_template(
        "cafe/deliveries.html",
        orders=orders,
        cafe_lat=cafe_lat,
        cafe_lng=cafe_lng,
    )


@bp.route("/tables", methods=["GET", "POST"])
@roles_required("admin", "manager")
def tables():
    if request.method == "POST":
        table = CafeTable(
            name=request.form["name"].strip(),
            seating_capacity=int(request.form["seating_capacity"]),
            metadata_note=request.form.get("metadata_note", "").strip() or None,
            qr_slug=f"{request.form['name'].strip().lower().replace(' ', '-')}-{uuid4().hex[:6]}",
            active=True if request.form.get("active") else False,
        )
        db.session.add(table)
        db.session.commit()
        flash("Table added.", "success")
        return redirect(url_for("cafe.tables"))
    return render_template("cafe/tables.html", tables=CafeTable.query.filter(~CafeTable.qr_slug.startswith("dispatch-")).order_by(CafeTable.name).all())


@bp.route("/tables/<int:table_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_table(table_id):
    table = CafeTable.query.get_or_404(table_id)
    if table.qr_slug.startswith("dispatch-"):
        return Response("Delivery record", 409)
    db.session.delete(table)
    db.session.commit()
    flash("Table deleted.", "success")
    return redirect(url_for("cafe.tables"))


@bp.route("/tables/<int:table_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_table(table_id):
    table = CafeTable.query.get_or_404(table_id)
    if table.qr_slug.startswith("dispatch-"):
        return Response("Delivery record", 409)
    table.name = request.form["name"].strip()
    table.seating_capacity = int(request.form["seating_capacity"])
    table.metadata_note = request.form.get("metadata_note", "").strip() or None
    table.active = True if request.form.get("active") else False
    db.session.commit()
    flash("Table updated.", "success")
    return redirect(url_for("cafe.tables"))


@bp.route("/tables/<int:table_id>/qr")
@roles_required("admin", "manager")
def table_qr_download(table_id):
    table = CafeTable.query.get_or_404(table_id)
    base_url = (
        request.args.get("base_url")
        or current_app.config.get("PUBLIC_BASE_URL")
        or request.host_url.rstrip("/")
    ).strip()
    qr_url = f"{base_url}/table?slug={table.qr_slug}"

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=20,
        border=4,
    )
    qr.add_data(qr_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white").convert("RGB")

    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    output.seek(0)
    safe_table_name = table.name.lower().replace(" ", "-")
    filename = f"{safe_table_name}-qr.png"
    return Response(
        output.getvalue(),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "image/png",
        },
    )


@bp.route("/menu", methods=["GET", "POST"])
@roles_required("admin", "manager")
def menu():
    _ensure_protected_menu_categories()
    _ensure_menu_types_seeded()
    _ensure_workstations_seeded()
    if request.method == "POST":
        form_state = _menu_form_state_from_request()
        menu_type_id_raw = request.form.get("menu_type_id", "").strip()
        if not menu_type_id_raw.isdigit():
            flash("Please select a valid item type.", "error")
            return _render_menu_page("add_item", form_state)
        menu_type = MenuType.query.get(int(menu_type_id_raw))
        if not menu_type:
            flash("Please select a valid item type.", "error")
            return _render_menu_page("add_item", form_state)
        serving_hours = request.form.get("serving_hours", "regular")
        if serving_hours not in dict(SERVING_HOURS_OPTIONS):
            flash("Please select valid serving hours.", "error")
            return _render_menu_page("add_item", form_state)
        # Keep the required legacy FK without using it to determine visibility.
        legacy_category = MenuCategory.query.filter(db.func.lower(MenuCategory.name) == "other").first()
        category_ids = [legacy_category.id]
        navigation_section_id_raw = request.form.get("navigation_section_id", "").strip()
        navigation_section = _menu_destination(navigation_section_id_raw)
        if (
            not navigation_section
            or not navigation_section.active
            or not navigation_section.group.active
            or navigation_section.collection_kind != "catalog"
        ):
            flash("Please select a valid menu location.", "error")
            return _render_menu_page("add_item", form_state)
        chef_user = None
        chef_user_id_raw = request.form.get("chef_user_id", "").strip()
        if chef_user_id_raw:
            if not chef_user_id_raw.isdigit():
                flash("Please select a valid preparation responsibility.", "error")
                return _render_menu_page("add_item", form_state)
            chef_user = User.query.get(int(chef_user_id_raw))
            if not chef_user or not chef_user.active or not _is_preparation_responsibility_user(chef_user):
                flash("Please select a valid preparation responsibility.", "error")
                return _render_menu_page("add_item", form_state)
        name = request.form.get("name", "").strip()
        if not name:
            flash("Please enter the item name.", "error")
            return _render_menu_page("add_item", form_state)
        price_raw = request.form.get("price", "").strip()
        if not price_raw:
            flash("Please enter the item price.", "error")
            return _render_menu_page("add_item", form_state)
        try:
            price = float(price_raw)
        except ValueError:
            flash("Please enter a valid item price.", "error")
            return _render_menu_page("add_item", form_state)
        uploaded_image = _save_menu_image(request.files.get("image_file"))
        image_url = uploaded_image or (request.form.get("image_url", "").strip() or None)
        item = MenuItem(
            category_id=category_ids[0],
            subcategory_id=None,
            item_type=menu_type.name,
            category_ids_json=json.dumps(category_ids),
            serving_hours=serving_hours,
            customer_visible=bool(request.form.get("customer_visible")),
            navigation_section_id=navigation_section.id,
            name=name,
            image_url=image_url,
            hindi_name=request.form.get("hindi_name", "").strip()[:120] or None,
            short_description=request.form.get("short_description", "").strip() or None,
            description=request.form.get("description", "").strip() or None,
            calories=int(request.form["calories"]) if request.form.get("calories") else None,
            price=price,
            has_size_variants=True if request.form.get("has_size_variants") else False,
            size_pricing_json=None,
            prep_station=_normalize_prep_station(request.form.get("prep_station")),
            chef_user_id=chef_user.id if chef_user else None,
            available=True if request.form.get("available") else False,
            is_brownberries_special=True if request.form.get("is_brownberries_special") else False,
            is_deleted=False,
        )
        nutrition_error = _menu_nutrition(item, request.form)
        if nutrition_error:
            flash(nutrition_error, "error")
            return _render_menu_page("add_item", form_state)
        if item.has_size_variants:
            size_pairs = _parse_size_pricing_from_form()
            if not size_pairs:
                flash("Please add at least one serving size with price.", "error")
                return _render_menu_page("add_item", form_state)
            item.size_pricing_json = json.dumps(size_pairs) if size_pairs else None
        db.session.add(item)
        db.session.commit()
        flash("Menu item added.", "success")
        return redirect(url_for("cafe.menu", section="items"))
    active_menu_section = (request.args.get("section") or "catalog").strip().lower()
    return _render_menu_page(active_menu_section)


@bp.route("/menu/display-sops", methods=["POST"])
@roles_required("admin", "manager")
def save_menu_display_sop():
    """Save the menu-facing recipe/SOP used by workstation display panels."""

    menu_item_id = _safe_int(request.form.get("menu_item_id"), 0)
    menu_item = db.session.get(MenuItem, menu_item_id) if menu_item_id > 0 else None
    if not menu_item or menu_item.is_deleted:
        flash("Please select a valid menu item.", "error")
        return redirect(url_for("cafe.menu", section="display_sops"))

    chef_user_id_raw = (request.form.get("chef_user_id") or "").strip()
    if chef_user_id_raw:
        chef_user = db.session.get(User, _safe_int(chef_user_id_raw, 0))
        if (
            not chef_user
            or not chef_user.active
            or not _is_preparation_responsibility_user(chef_user)
        ):
            flash(
                "Please select an active Chef or Barista for recipe responsibility.",
                "error",
            )
            return redirect(
                url_for(
                    "cafe.menu", section="display_sops", menu_item_id=menu_item.id
                )
            )
        menu_item.chef_user_id = chef_user.id
    else:
        menu_item.chef_user_id = None

    recipe = InventoryRecipe.query.filter_by(menu_item_id=menu_item.id).first()
    if not recipe:
        recipe = InventoryRecipe(menu_item_id=menu_item.id, yield_qty=1, active=True)
        db.session.add(recipe)
        db.session.flush()

    recipe.yield_qty = _safe_float(request.form.get("yield_qty"), 1)
    recipe.yield_unit = (request.form.get("yield_unit") or "").strip() or None
    recipe.prep_time_minutes = (
        _safe_int(request.form.get("prep_time_minutes"), 0) or None
    )
    recipe.ingredients_note = (
        request.form.get("ingredients_note") or ""
    ).strip() or None
    recipe.preparation_steps = (
        request.form.get("preparation_steps") or ""
    ).strip() or None
    recipe.plating_notes = (request.form.get("plating_notes") or "").strip() or None
    recipe.quality_checks = (
        request.form.get("quality_checks") or ""
    ).strip() or None
    recipe.allergy_alerts = (
        request.form.get("allergy_alerts") or ""
    ).strip() or None
    recipe.training_notes = (
        request.form.get("training_notes") or ""
    ).strip() or None
    recipe.sop_photo_url = (request.form.get("sop_photo_url") or "").strip() or None
    size_notes = _parse_recipe_size_notes_from_form()
    recipe.size_sop_json = json.dumps(size_notes) if size_notes else None

    for old_ingredient in list(recipe.ingredients):
        db.session.delete(old_ingredient)
    ingredient_ids = [
        int(value)
        for value in request.form.getlist("recipe_item_id")
        if str(value).isdigit()
    ]
    valid_inventory_ids = set()
    if ingredient_ids:
        valid_inventory_ids = {
            row.id
            for row in InventoryItem.query.filter(
                InventoryItem.id.in_(ingredient_ids)
            ).all()
        }
    for inventory_item_id in ingredient_ids:
        if inventory_item_id not in valid_inventory_ids:
            continue
        quantity = _safe_float(
            request.form.get(f"recipe_qty_{inventory_item_id}"), 0
        )
        if quantity <= 0:
            continue
        db.session.add(
            InventoryRecipeItem(
                recipe_id=recipe.id,
                inventory_item_id=inventory_item_id,
                qty_per_menu=quantity,
                unit=(
                    request.form.get(f"recipe_unit_{inventory_item_id}") or "pcs"
                ).strip(),
            )
        )

    db.session.commit()
    flash("Display recipe and SOP saved from Menu Management.", "success")
    return redirect(
        url_for("cafe.menu", section="display_sops", menu_item_id=menu_item.id)
    )


def _unique_menu_navigation_slug(label: str, model, *, group_id: int | None = None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", label.strip().lower()).strip("-") or "menu"
    candidate = base
    number = 2
    while True:
        query = model.query.filter(model.slug == candidate)
        if group_id is not None:
            query = query.filter(model.group_id == group_id)
        if not query.first():
            return candidate
        candidate = f"{base}-{number}"
        number += 1


def _navigation_redirect():
    return redirect(url_for("cafe.menu", section="navigation"))


@bp.route("/menu/navigation/order", methods=["POST"])
@roles_required("admin", "manager")
def save_menu_order():
    body = request.get_json(silent=True)
    layout = body.get("groups") if isinstance(body, dict) else None
    groups = {g.id: g for g in MenuNavGroup.query.all()}
    if not isinstance(layout, list) or len(layout) != len(groups):
        return jsonify(error="Categories changed. Reload and try again."), 409
    for rank, row in enumerate(layout, 1):
        gid = row.get("id") if isinstance(row, dict) else None
        if type(gid) is not int or gid not in groups:
            return jsonify(error="Invalid category order."), 400
        group = groups.pop(gid)
        children = {s.id: s for s in group.sections if s.slug != "__direct__"}
        ids = row.get("sections")
        if (not isinstance(ids, list) or any(type(i) is not int for i in ids)
                or len(ids) != len(children) or set(ids) != set(children)):
            return jsonify(error="Subcategories changed. Reload and try again."), 409
        group.display_order = rank * 10
        for subrank, sid in enumerate(ids, 1):
            children[sid].display_order = subrank * 10
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/menu/navigation/groups", methods=["POST"])
@roles_required("admin", "manager")
def add_menu_navigation_group():
    label = request.form.get("label", "").strip()
    if not label:
        flash("Main category name is required.", "error")
        return _navigation_redirect()
    group = MenuNavGroup(
        slug=_unique_menu_navigation_slug(label, MenuNavGroup),
        label=label,
        display_order=_safe_int(request.form.get("display_order"), 0),
        active=True,
        is_global_default=MenuNavGroup.query.count() == 0,
    )
    db.session.add(group)
    db.session.commit()
    flash("Category added. Assign dishes directly or add subcategories.", "success")
    return _navigation_redirect()


@bp.route("/menu/navigation/groups/<int:group_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_menu_navigation_group(group_id):
    group = MenuNavGroup.query.get_or_404(group_id)
    label = request.form.get("label", "").strip()
    active = bool(request.form.get("active"))
    make_default = bool(request.form.get("is_global_default"))
    if not label:
        flash("Main category name is required.", "error")
        return _navigation_redirect()
    if not active:
        group.is_global_default = False
        make_default = False
    group.label = label
    group.display_order = _safe_int(request.form.get("display_order"), group.display_order)
    group.active = active
    if make_default:
        MenuNavGroup.query.update({MenuNavGroup.is_global_default: False}, synchronize_session=False)
        group.is_global_default = True
    db.session.commit()
    flash("Menu navigation category updated.", "success")
    return _navigation_redirect()


@bp.route("/menu/navigation/groups/<int:group_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_menu_navigation_group(group_id):
    group = MenuNavGroup.query.get_or_404(group_id)
    assigned = [item for section in group.sections for item in section.menu_items]
    if assigned:
        target = _menu_destination(request.form.get("move_to", ""))
        if not target or target.group_id == group.id or not target.active or not target.group.active or target.collection_kind != "catalog":
            flash("Choose a different active category for all assigned items first.", "error")
            return _navigation_redirect()
        for item in assigned:
            item.navigation_section = target
        db.session.flush()
    if group.is_global_default:
        replacement = MenuNavGroup.query.filter(MenuNavGroup.id != group.id, MenuNavGroup.active.is_(True)).first()
        if not replacement:
            flash("At least one active main category is required.", "error")
            return _navigation_redirect()
        replacement.is_global_default = True
    db.session.delete(group)
    db.session.commit()
    flash("Menu navigation category deleted.", "success")
    return _navigation_redirect()


@bp.route("/menu/navigation/groups/<int:group_id>/layout", methods=["POST"])
@roles_required("admin", "manager")
def update_menu_navigation_layout(group_id):
    group = MenuNavGroup.query.get_or_404(group_id)
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify(ok=False, error="Invalid navigation layout."), 400
    ids = payload.get("section_ids")
    default_id = payload.get("default_section_id")
    sections = {section.id: section for section in group.sections if section.slug != "__direct__"}
    if (not isinstance(ids, list) or any(type(value) is not int for value in ids)
            or len(ids) != len(set(ids)) or set(ids) != set(sections)):
        return jsonify(ok=False, error="The subcategory list changed. Reload before saving."), 409
    if type(default_id) is not int or default_id not in sections or not sections[default_id].active:
        return jsonify(ok=False, error="Choose one active default subcategory."), 400
    for position, section_id in enumerate(ids, start=1):
        sections[section_id].display_order = position * 10
        sections[section_id].is_default = section_id == default_id
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/menu/navigation/sections", methods=["POST"])
@roles_required("admin", "manager")
def add_menu_navigation_section():
    label = request.form.get("label", "").strip()
    group_id = request.form.get("group_id", "").strip()
    group = MenuNavGroup.query.get(int(group_id)) if group_id.isdigit() else None
    kind = request.form.get("collection_kind", "catalog").strip()
    if not label or not group or kind not in COLLECTION_KINDS:
        flash("Choose a category, valid subcategory name, and collection type.", "error")
        return _navigation_redirect()
    section = MenuNavSection(
        group_id=group.id,
        slug=_unique_menu_navigation_slug(label, MenuNavSection, group_id=group.id),
        label=label,
        display_order=_safe_int(request.form.get("display_order"), 0),
        active=True,
        is_default=not any(s.slug != "__direct__" for s in group.sections),
        collection_kind=kind,
    )
    db.session.add(section)
    db.session.commit()
    flash("Menu navigation subcategory added.", "success")
    return _navigation_redirect()


@bp.route("/menu/navigation/sections/<int:section_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_menu_navigation_section(section_id):
    section = MenuNavSection.query.get_or_404(section_id)
    if section.slug == "__direct__":
        return _navigation_redirect()
    group_id_raw = request.form.get("group_id", "").strip()
    target_group = MenuNavGroup.query.get(int(group_id_raw)) if group_id_raw.isdigit() else None
    label = request.form.get("label", "").strip()
    active = bool(request.form.get("active"))
    make_default = bool(request.form.get("is_default"))
    kind = request.form.get("collection_kind", "catalog").strip()
    if not label or not target_group or kind not in COLLECTION_KINDS:
        flash("Main category, subcategory name, and collection type are required.", "error")
        return _navigation_redirect()
    if not active:
        section.is_default = False
        make_default = False
    assigned_count = MenuItem.query.filter(MenuItem.navigation_section_id == section.id).count()
    if assigned_count and kind != "catalog":
        flash("Move assigned menu items before changing this to an automatic collection.", "error")
        return _navigation_redirect()
    section.label = label
    section.display_order = _safe_int(request.form.get("display_order"), section.display_order)
    section.active = active
    section.collection_kind = kind
    if target_group.id != section.group_id:
        old_group_id = section.group_id
        if section.is_default:
            replacement = MenuNavSection.query.filter(
                MenuNavSection.group_id == old_group_id,
                MenuNavSection.id != section.id,
                MenuNavSection.active.is_(True),
            ).order_by(MenuNavSection.display_order, MenuNavSection.id).first()
            if replacement:
                replacement.is_default = True
        target_has_default = MenuNavSection.query.filter(
            MenuNavSection.group_id == target_group.id,
            MenuNavSection.is_default.is_(True),
        ).first()
        section.group_id = target_group.id
        section.slug = _unique_menu_navigation_slug(label, MenuNavSection, group_id=target_group.id)
        section.is_default = make_default or target_has_default is None
        if section.is_default:
            MenuNavSection.query.filter(
                MenuNavSection.group_id == target_group.id,
                MenuNavSection.id != section.id,
            ).update({MenuNavSection.is_default: False}, synchronize_session=False)
    elif make_default:
        MenuNavSection.query.filter(MenuNavSection.group_id == section.group_id).update(
            {MenuNavSection.is_default: False}, synchronize_session=False
        )
        section.is_default = True
    db.session.commit()
    flash("Menu navigation subcategory updated.", "success")
    return _navigation_redirect()


@bp.route("/menu/navigation/sections/<int:section_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_menu_navigation_section(section_id):
    section = MenuNavSection.query.get_or_404(section_id)
    if section.slug == "__direct__":
        return _navigation_redirect()
    assigned_count = MenuItem.query.filter(MenuItem.navigation_section_id == section.id).count()
    if assigned_count:
        direct = _menu_destination(f"group:{section.group_id}")
        if not direct:
            flash("Activate the category or move its assigned items first.", "error")
            return _navigation_redirect()
        for item in list(section.menu_items):
            item.navigation_section = direct
        db.session.flush()
    if section.is_default:
        replacement = MenuNavSection.query.filter(
            MenuNavSection.group_id == section.group_id,
            MenuNavSection.id != section.id,
            MenuNavSection.slug != "__direct__",
            MenuNavSection.active.is_(True),
        ).order_by(MenuNavSection.display_order, MenuNavSection.id).first()
        if replacement:
            replacement.is_default = True
    db.session.delete(section)
    db.session.commit()
    flash("Menu navigation subcategory deleted.", "success")
    return _navigation_redirect()


@bp.route("/menu/availability", methods=["POST"])
@login_required
def update_menu_availability():
    if request.form.get("category_filter"):
        flash("Please reload Items Availability before saving with the new navigation filters.", "error")
        return redirect(url_for("cafe.items_availability"))
    category_filter = request.form.get("navigation_section_id", "").strip()
    if category_filter and not category_filter.isdigit():
        flash("Please select a valid menu navigation location.", "error")
        return redirect(url_for("cafe.items_availability"))
    category_filter_id = int(category_filter) if category_filter.isdigit() else None
    scoped_items = apply_navigation_filter(MenuItem.query.filter(MenuItem.is_deleted.is_(False)), category_filter_id).all()
    scoped_items = [item for item in scoped_items if menu_item_window_is_open(item)]
    selected_ids = {
        int(x) for x in request.form.getlist("available_item_ids") if str(x).isdigit()
    }
    for item in scoped_items:
        item.available = item.id in selected_ids
    db.session.commit()
    flash("Menu item availability updated.", "success")
    next_url = request.form.get("next", "").strip()
    if next_url:
        return redirect(next_url)
    return redirect(url_for("cafe.items_availability", navigation_section_id=category_filter or ""))


@bp.route("/items-availability")
@login_required
def items_availability():
    selected_category_filter = request.args.get("navigation_section_id", type=int)
    categories = navigation_filter_options()
    availability_items = apply_navigation_filter(
        MenuItem.query.filter(MenuItem.is_deleted.is_(False)).order_by(MenuItem.name.asc()),
        selected_category_filter,
    ).all()
    availability_items = [item for item in availability_items if menu_item_window_is_open(item)]
    return render_template(
        "cafe/items_availability.html",
        categories=categories,
        availability_items=availability_items,
        selected_category_filter=selected_category_filter,
    )


@bp.route("/menu/categories", methods=["POST"])
@roles_required("admin", "manager")
def add_category():
    name = request.form["name"].strip()
    if not name:
        flash("Category name is required.", "error")
        return redirect(url_for("cafe.menu"))
    if name.lower() in PROTECTED_MENU_CATEGORY_NAMES:
        flash("This category already exists as a protected system category.", "error")
        return redirect(url_for("cafe.menu"))
    existing = MenuCategory.query.filter(db.func.lower(MenuCategory.name) == name.lower()).first()
    if existing:
        flash("Category already exists.", "error")
        return redirect(url_for("cafe.menu"))
    db.session.add(MenuCategory(name=name))
    db.session.commit()
    flash("Category added.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/categories/<int:category_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_category(category_id):
    category = MenuCategory.query.get_or_404(category_id)
    if _is_protected_menu_category(category):
        flash("Protected categories cannot be renamed.", "error")
        return redirect(url_for("cafe.menu"))
    name = request.form["name"].strip()
    if not name:
        flash("Category name is required.", "error")
        return redirect(url_for("cafe.menu"))
    if name.lower() in PROTECTED_MENU_CATEGORY_NAMES:
        flash("This category name is reserved for a protected system category.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate = MenuCategory.query.filter(
        db.func.lower(MenuCategory.name) == name.lower(), MenuCategory.id != category.id
    ).first()
    if duplicate:
        flash("Category with same name already exists.", "error")
        return redirect(url_for("cafe.menu"))
    category.name = name
    db.session.commit()
    flash("Category updated.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/categories/<int:category_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_category(category_id):
    category = MenuCategory.query.get_or_404(category_id)
    other = _get_or_create_other_category()
    if _is_protected_menu_category(category) or category.id == other.id:
        flash("Protected categories cannot be deleted.", "error")
        return redirect(url_for("cafe.menu"))
    linked_items = MenuItem.query.filter(
        db.or_(
            MenuItem.category_id == category.id,
            MenuItem.category_ids_json.ilike(f"%{category.id}%"),
        )
    ).all()
    for item in linked_items:
        cat_ids = []
        if item.category_ids_json:
            try:
                raw = json.loads(item.category_ids_json)
                if isinstance(raw, list):
                    cat_ids = [int(x) for x in raw if str(x).isdigit()]
            except (TypeError, ValueError, json.JSONDecodeError):
                cat_ids = []
        if not cat_ids and item.category_id:
            cat_ids = [item.category_id]
        cat_ids = [cid for cid in cat_ids if cid != category.id]
        if not cat_ids:
            cat_ids = [other.id]
        item.category_id = cat_ids[0]
        item.category_ids_json = json.dumps(cat_ids)
    if category.subcategories:
        for sub in category.subcategories:
            db.session.delete(sub)
    db.session.delete(category)
    db.session.commit()
    flash("Category deleted. Linked items moved to Other.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/types", methods=["POST"])
@roles_required("admin", "manager")
def add_type():
    name = request.form["name"].strip()
    if not name:
        flash("Type name is required.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate = MenuType.query.filter(db.func.lower(MenuType.name) == name.lower()).first()
    if duplicate:
        flash("Type already exists.", "error")
        return redirect(url_for("cafe.menu"))
    db.session.add(MenuType(name=name))
    db.session.commit()
    flash("Type added.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/types/<int:type_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_type(type_id):
    menu_type = MenuType.query.get_or_404(type_id)
    old_name = menu_type.name
    new_name = request.form["name"].strip()
    if not new_name:
        flash("Type name is required.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate = MenuType.query.filter(
        db.func.lower(MenuType.name) == new_name.lower(), MenuType.id != menu_type.id
    ).first()
    if duplicate:
        flash("Type already exists.", "error")
        return redirect(url_for("cafe.menu"))
    menu_type.name = new_name
    MenuItem.query.filter_by(item_type=old_name).update({"item_type": new_name})
    db.session.commit()
    flash("Type updated.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/types/<int:type_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_type(type_id):
    menu_type = MenuType.query.get_or_404(type_id)
    if MenuItem.query.filter_by(item_type=menu_type.name).first():
        flash("Type cannot be deleted while linked menu items exist.", "error")
        return redirect(url_for("cafe.menu"))
    db.session.delete(menu_type)
    db.session.commit()
    flash("Type deleted.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/workstations", methods=["POST"])
@roles_required("admin", "manager")
def add_workstation():
    _ensure_workstations_seeded()
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Workstation name is required.", "error")
        return redirect(url_for("cafe.menu"))
    slug = _slugify_workstation(request.form.get("slug") or name)
    if not slug:
        flash("Please enter a valid workstation name.", "error")
        return redirect(url_for("cafe.menu"))
    if Workstation.query.filter(db.func.lower(Workstation.slug) == slug.lower()).first():
        flash("Workstation slug already exists.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate_name = Workstation.query.filter(db.func.lower(Workstation.name) == name.lower()).first()
    if duplicate_name:
        flash("Workstation name already exists.", "error")
        return redirect(url_for("cafe.menu"))
    last_order = db.session.query(db.func.max(Workstation.display_order)).scalar() or 0
    db.session.add(
        Workstation(
            slug=slug,
            name=name,
            active=True,
            display_order=int(last_order) + 1,
        )
    )
    db.session.commit()
    flash("Workstation added.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/workstations/<int:workstation_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_workstation(workstation_id):
    _ensure_workstations_seeded()
    workstation = Workstation.query.get_or_404(workstation_id)
    name = (request.form.get("name") or "").strip()
    slug = _slugify_workstation(request.form.get("slug") or workstation.slug)
    if not name or not slug:
        flash("Workstation name and slug are required.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate_slug = Workstation.query.filter(
        db.func.lower(Workstation.slug) == slug.lower(),
        Workstation.id != workstation.id,
    ).first()
    if duplicate_slug:
        flash("Another workstation already uses that slug.", "error")
        return redirect(url_for("cafe.menu"))
    duplicate_name = Workstation.query.filter(
        db.func.lower(Workstation.name) == name.lower(),
        Workstation.id != workstation.id,
    ).first()
    if duplicate_name:
        flash("Another workstation already uses that name.", "error")
        return redirect(url_for("cafe.menu"))
    old_slug = workstation.slug
    workstation.name = name
    workstation.slug = slug
    workstation.active = True if request.form.get("active") else False
    if old_slug != slug:
        MenuItem.query.filter_by(prep_station=old_slug).update({"prep_station": slug}, synchronize_session=False)
        InventoryExpenseLog.query.filter_by(workstation_slug=old_slug).update({"workstation_slug": slug}, synchronize_session=False)
        InventoryToPurchase.query.filter_by(workstation_slug=old_slug).update({"workstation_slug": slug}, synchronize_session=False)
    db.session.commit()
    flash("Workstation updated.", "success")
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/workstations/<int:workstation_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_workstation(workstation_id):
    _ensure_workstations_seeded()
    workstation = Workstation.query.get_or_404(workstation_id)
    for group in list(workstation.groups):
        group.workstations.remove(workstation)
    MenuItem.query.filter_by(prep_station=workstation.slug).update({"prep_station": ""}, synchronize_session=False)
    # Preserve financial history under its original workstation slug.
    # Nullable operational/SOP links must be cleared before deleting the station.
    for table in db.metadata.sorted_tables:
        for column in table.columns:
            if column.nullable and any(fk.target_fullname == "workstation.id" for fk in column.foreign_keys):
                db.session.execute(table.update().where(column == workstation.id).values({column.name: None}))
    InventoryToPurchase.query.filter_by(workstation_slug=workstation.slug).update({"workstation_slug": "unassigned"}, synchronize_session=False)
    db.session.delete(workstation)
    db.session.commit()
    flash("Workstation deleted. Menu items, purchase-list entries and operational/SOP workstation links are now unassigned. Historical expenses are preserved.", "success")
    return redirect(url_for("cafe.menu"))


def _selected_workstations_from_form():
    raw_ids = request.form.getlist("workstation_ids")
    ids = []
    for raw_id in raw_ids:
        try:
            workstation_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if workstation_id not in ids:
            ids.append(workstation_id)
    if not ids:
        return []
    return Workstation.query.filter(Workstation.id.in_(ids), Workstation.active.is_(True)).all()


@bp.route("/menu/workstation-groups", methods=["POST"])
@roles_required("admin", "manager")
def add_workstation_group():
    _ensure_workstations_seeded()
    name = (request.form.get("name") or "").strip()
    slug = _slugify_workstation(request.form.get("slug") or name)
    workstations = _selected_workstations_from_form()
    if not name or not slug:
        flash("Group name and slug are required.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    if not workstations:
        flash("Select at least one active workstation for the group.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    if WorkstationGroup.query.filter(db.func.lower(WorkstationGroup.slug) == slug.lower()).first():
        flash("Workstation group slug already exists.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    if WorkstationGroup.query.filter(db.func.lower(WorkstationGroup.name) == name.lower()).first():
        flash("Workstation group name already exists.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    last_order = db.session.query(db.func.max(WorkstationGroup.display_order)).scalar() or 0
    group = WorkstationGroup(
        slug=slug,
        name=name,
        active=True,
        display_order=int(last_order) + 1,
        workstations=workstations,
    )
    db.session.add(group)
    db.session.commit()
    flash("Workstation group added. Its kiosk URL is available in the home settings.", "success")
    return redirect(url_for("cafe.menu", section="catalog"))


@bp.route("/menu/workstation-groups/<int:group_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_workstation_group(group_id):
    _ensure_workstations_seeded()
    group = WorkstationGroup.query.get_or_404(group_id)
    name = (request.form.get("name") or "").strip()
    slug = _slugify_workstation(request.form.get("slug") or group.slug)
    workstations = _selected_workstations_from_form()
    if not name or not slug:
        flash("Group name and slug are required.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    if not workstations:
        flash("Select at least one active workstation for the group.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    duplicate_slug = WorkstationGroup.query.filter(
        db.func.lower(WorkstationGroup.slug) == slug.lower(),
        WorkstationGroup.id != group.id,
    ).first()
    if duplicate_slug:
        flash("Another workstation group already uses that slug.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    duplicate_name = WorkstationGroup.query.filter(
        db.func.lower(WorkstationGroup.name) == name.lower(),
        WorkstationGroup.id != group.id,
    ).first()
    if duplicate_name:
        flash("Another workstation group already uses that name.", "error")
        return redirect(url_for("cafe.menu", section="catalog"))
    group.name = name
    group.slug = slug
    group.active = True if request.form.get("active") else False
    group.workstations = workstations
    db.session.commit()
    flash("Workstation group updated.", "success")
    return redirect(url_for("cafe.menu", section="catalog"))


@bp.route("/menu/workstation-groups/<int:group_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_workstation_group(group_id):
    group = WorkstationGroup.query.get_or_404(group_id)
    # Detach memberships explicitly so SQLite deployments without foreign-key
    # enforcement cannot leave orphaned group-member rows behind.
    group.workstations = []
    db.session.delete(group)
    db.session.commit()
    flash("Workstation group deleted. Individual workstation kiosks are unchanged.", "success")
    return redirect(url_for("cafe.menu", section="catalog"))


@bp.route("/menu/<int:item_id>/availability", methods=["POST"])
@roles_required("admin", "manager")
def toggle_item(item_id):
    item = MenuItem.query.get_or_404(item_id)
    item.available = not item.available
    db.session.commit()
    return redirect(url_for("cafe.menu"))


@bp.route("/menu/items/<int:item_id>/update", methods=["POST"])
@roles_required("admin", "manager")
def update_menu_item(item_id):
    item = MenuItem.query.get_or_404(item_id)
    error = _apply_menu_item_form_values(item, request.form, request.files)
    if error:
        db.session.rollback()
        if request.accept_mimetypes.best == "application/json":
            return jsonify(ok=False, error=error), 400
        flash(error, "error")
        return redirect(url_for("cafe.menu", section="items"))
    db.session.commit()
    _STATS_CACHE.clear()
    if request.accept_mimetypes.best == "application/json":
        return jsonify(ok=True, images={str(item.id): item.image_url})
    flash("Menu item updated.", "success")
    return redirect(url_for("cafe.menu", section="items"))


@bp.route("/menu/items/bulk-update", methods=["POST"])
@roles_required("admin", "manager")
def bulk_update_menu_items():
    item_ids = []
    for value in request.form.getlist("item_ids"):
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            continue
        if item_id not in item_ids:
            item_ids.append(item_id)
    if not item_ids:
        if request.accept_mimetypes.best == "application/json":
            return jsonify(ok=False, error="No changed items selected."), 400
        flash("Open an item and change at least one field before using Save All.", "error")
        return redirect(url_for("cafe.menu", section="items"))

    items = {item.id: item for item in MenuItem.query.filter(MenuItem.id.in_(item_ids)).all()}
    if len(items) != len(item_ids):
        db.session.rollback()
        if request.accept_mimetypes.best == "application/json":
            return jsonify(ok=False, error="An item could not be found. Nothing was saved."), 400
        flash("One or more menu items could not be found. Nothing was saved.", "error")
        return redirect(url_for("cafe.menu", section="items"))

    for item_id in item_ids:
        error = _apply_menu_item_form_values(
            items[item_id],
            request.form,
            request.files,
            prefix=f"{item_id}__",
        )
        if error:
            db.session.rollback()
            if request.accept_mimetypes.best == "application/json":
                return jsonify(ok=False, error=f"Nothing was saved. {error}"), 400
            flash(f"Nothing was saved. {error}", "error")
            return redirect(url_for("cafe.menu", section="items"))

    db.session.commit()
    _STATS_CACHE.clear()
    if request.accept_mimetypes.best == "application/json":
        return jsonify(ok=True, images={str(item.id): item.image_url for item in items.values()})
    flash(f"Saved {len(item_ids)} menu item(s).", "success")
    return redirect(url_for("cafe.menu", section="items"))


@bp.route("/menu/items/<int:item_id>/delete", methods=["POST"])
@roles_required("admin", "manager")
def delete_menu_item(item_id):
    item = MenuItem.query.get_or_404(item_id)
    item.is_deleted = True
    item.available = False
    db.session.commit()
    flash("Menu item moved to Deleted Items. You can restore it later.", "success")
    return redirect(url_for("cafe.menu", section="deleted_items"))


@bp.route("/menu/items/<int:item_id>/restore", methods=["POST"])
@roles_required("admin", "manager")
def restore_menu_item(item_id):
    item = MenuItem.query.get_or_404(item_id)
    item.is_deleted = False
    db.session.commit()
    flash("Menu item restored.", "success")
    return redirect(url_for("cafe.menu", section="deleted_items"))


@bp.route("/menu/items/<int:item_id>/permanent-delete", methods=["POST"])
@roles_required("admin", "manager")
def permanently_delete_menu_item(item_id):
    item = MenuItem.query.get_or_404(item_id)
    if not item.is_deleted:
        flash("Archive the item before permanently deleting it.", "error")
        return redirect(url_for("cafe.menu", section="deleted_items")), 400
    if request.form.get("confirm_permanent") != "yes":
        flash("Permanent deletion requires confirmation.", "error")
        return redirect(url_for("cafe.menu", section="deleted_items")), 400
    blockers = menu_deletion_blockers(item.id)
    if blockers:
        flash("Cannot permanently delete: linked to " + ", ".join(blockers) + ". Keep this item archived to preserve history.", "error")
        return redirect(url_for("cafe.menu", section="deleted_items")), 409
    name = item.name
    if item.operational_profile:
        item.operational_profile.menu_item = None
    db.session.delete(item)
    db.session.commit()
    _STATS_CACHE.clear()
    flash(f"{name} permanently deleted. It cannot be restored here. Operational records and image files were retained.", "success")
    return redirect(url_for("cafe.menu", section="deleted_items"))


@bp.route("/orders", methods=["GET", "POST"])
@login_required
def orders():
    return _render_orders_view(kiosk_mode=False)


def _render_orders_view(kiosk_mode: bool = False, access_key: str = ""):
    if kiosk_mode and not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    mobile_app_mode = request.args.get("mobile_app") == "1"
    if request.method == "POST":
        blocked = _cash_session_gate()
        if blocked:
            return blocked
        selected_table_id = int(request.form["table_id"])
        CafeTable.query.filter_by(id=selected_table_id, active=True).first_or_404()
        cutoff_message = _order_cutoff_message("staff")
        if cutoff_message:
            flash(cutoff_message, "error")
            if kiosk_mode:
                return redirect(url_for("cafe.reception_kiosk_orders", access_key=access_key, table_id=selected_table_id))
            return redirect(url_for("cafe.orders", table_id=selected_table_id, mobile_app="1" if mobile_app_mode else None))
        order = _create_order(
            table_id=selected_table_id,
            ordered_by_user_id=g.current_user.id if getattr(g, "current_user", None) else _get_qr_guest_user_id(),
            status="pending_approval",
            payment_type=None,
            payment_reference=None,
        )
        if not order:
            flash("Please add at least one menu item in cart.", "error")
            if kiosk_mode:
                return redirect(url_for("cafe.reception_kiosk_orders", access_key=access_key, table_id=selected_table_id))
            return redirect(url_for("cafe.orders", table_id=selected_table_id, mobile_app="1" if mobile_app_mode else None))
        flash("Order created.", "success")
        if kiosk_mode:
            return redirect(url_for("cafe.reception_kiosk_orders", access_key=access_key, table_id=selected_table_id))
        return redirect(url_for("cafe.orders", table_id=selected_table_id, mobile_app="1" if mobile_app_mode else None))

    table_id = request.args.get("table_id", type=int)
    category_id = request.args.get("navigation_section_id", type=int)
    item_type = (request.args.get("item_type") or "").strip()
    today_start, today_end = _current_ist_day_bounds()
    tables = CafeTable.query.filter_by(active=True).order_by(CafeTable.name).all()
    if not table_id and tables:
        table_id = tables[0].id

    menu_query = MenuItem.query.filter_by(available=True, is_deleted=False)
    menu_query = apply_navigation_filter(menu_query, category_id)
    if item_type:
        menu_query = menu_query.filter(MenuItem.item_type == item_type)
    all_category_rows = MenuCategory.query.order_by(MenuCategory.name.asc()).all()
    all_category_name_by_id = {row.id: row.name for row in all_category_rows}
    filtered_items = menu_query.all()
    filtered_items = [
        item
        for item in filtered_items
        if menu_item_window_is_open(item)
        and is_customer_visible(item, all_category_name_by_id)
    ]

    item_frequency = recent_paid_item_frequency()
    menu_items = sorted(
        filtered_items,
        key=lambda item: (-item_frequency.get(item.id, 0), item.name.lower()),
    )
    item_size_map = {}
    for item in menu_items:
        sizes = []
        if item.size_pricing_json:
            try:
                raw = json.loads(item.size_pricing_json)
                if isinstance(raw, list):
                    for row in raw:
                        if isinstance(row, dict) and row.get("size") and row.get("price") is not None:
                            sizes.append({"size": str(row["size"]), "price": float(row["price"])})
            except (TypeError, ValueError, json.JSONDecodeError):
                sizes = []
        item_size_map[item.id] = sizes

    categories = _visible_categories_for_available_menu(include_protected=False)
    category_name_by_id = {c.id: c.name for c in categories}
    item_category_names_map = {
        item.id: _get_item_category_names(item, category_name_by_id) for item in menu_items
    }
    menu_navigation = build_menu_navigation(
        menu_items,
        item_category_names_map,
        item_frequency,
        configuration=load_menu_navigation_configuration(),
    )
    item_types = [
        row[0]
        for row in db.session.query(MenuItem.item_type)
        .filter(MenuItem.available.is_(True))
        .distinct()
        .order_by(MenuItem.item_type.asc())
        .all()
    ]

    return render_template(
        "cafe/orders.html",
        tables=tables,
        menu_items=menu_items,
        orders=(
            CafeOrder.query.filter(CafeOrder.created_at >= today_start, CafeOrder.created_at <= today_end)
            .order_by(CafeOrder.created_at.desc())
            .limit(50)
            .all()
        ),
        categories=categories,
        item_types=item_types,
        selected_category_id=category_id,
        selected_item_type=item_type,
        item_frequency=item_frequency,
        item_size_map=item_size_map,
        item_category_names_map=item_category_names_map,
        menu_navigation=menu_navigation,
        selected_table_id=table_id,
        table_orders=CafeOrder.query.filter(
            CafeOrder.table_id == table_id,
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
        )
        .order_by(CafeOrder.created_at.desc())
        .all()
        if table_id
        else [],
        hide_staff_nav=(kiosk_mode or mobile_app_mode),
        topbar_home_url=(
            url_for("cafe.reception_kiosk", access_key=access_key)
            if kiosk_mode
            else url_for("main.dashboard")
        ),
        manifest_url=(
            url_for("cafe.reception_kiosk_manifest", access_key=access_key)
            if kiosk_mode
            else url_for("static", filename="manifest.webmanifest")
        ),
        web_app_title="Brownberries Reception" if kiosk_mode else "Brownberries Café",
        kiosk_mode=kiosk_mode,
        kiosk_access_key=access_key,
    )


@bp.route("/reception/<string:access_key>/orders", methods=["GET", "POST"])
def reception_kiosk_orders(access_key):
    return _render_orders_view(kiosk_mode=True, access_key=access_key)


@bp.route("/orders/<int:order_id>/mark-paid", methods=["POST"])
@roles_required("admin", "manager", "cashier")
def mark_order_paid(order_id):
    # Serialize settlement writes with cash-control operations on SQLite.
    db.session.rollback()
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(db.text('BEGIN IMMEDIATE'))
    blocked = _cash_session_gate(locked=True)
    if blocked:
        return blocked
    order = CafeOrder.query.get(order_id)
    if not order:
        flash("Order not found. It may have already been updated on another screen.", "error")
        return redirect(request.form.get("next") or url_for("cafe.cashier"))
    was_already_paid = order.status == "paid"
    if was_already_paid:
        db.session.rollback()
        flash('This order is already paid. Use Daily Cash Control to request an audited payment correction.', 'error')
        return redirect(url_for('cash_desk.workspace'))
    # All payments use the same validated settlement, including tender/change counts.
    db.session.rollback()
    flash('Verify the payment method and amount in the Cashier settlement form. Cash requires received and returned denominations.', 'warning')
    return redirect(url_for('cafe.cashier', table_id=order.table_id, tab='running'))


@bp.route("/orders/<int:order_id>/approve", methods=["POST"])
@roles_required("admin", "manager", "cashier", "librarian", "staff")
def approve_order(order_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _approve_order_impl(order_id, next_url)


def _include_in_kot(menu_item):
    if not menu_item:
        return True
    if getattr(menu_item, 'id', None):
        profile = OperationalItem.query.filter_by(menu_item_id=menu_item.id).first()
        if profile and (profile.production_type == 'purchased_resale' or profile.production_route == 'direct_resale'):
            return False
    if (menu_item.prep_station or '').strip().casefold() in {'barista', 'barista-counter', 'barista_counter'}:
        return False
    if re.fullmatch(r'(?:ice[ -]?creams?|ice[ -]?cream scoops?)(?:\s*\([^)]*\))?', (menu_item.name or '').strip().casefold()):
        return False
    return not _is_drinking_water(menu_item)


def _is_drinking_water(menu_item):
    # Exclude drinking water, not dishes/drinks such as watermelon juice.
    name = re.sub(r'\s+', ' ', (menu_item.name or '').strip().casefold())
    return bool(re.fullmatch(
        r'(?:water|drinking water|mineral water|packaged drinking water|bottled water|water bottle|पानी)'
        r'(?:\s*\([^)]*\)|\s+\d+(?:\.\d+)?\s*(?:ml|l|litre|liter)s?)*', name))


def _approve_order_impl(order_id: int, next_url: str = ""):
    # Serialize approval batches so double-clicks cannot produce duplicate KOTs.
    db.session.rollback()
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(db.text('BEGIN IMMEDIATE'))
    blocked = _cash_session_gate(locked=True)
    if blocked:
        return blocked
    order = CafeOrder.query.filter_by(id=order_id).with_for_update().first()
    if not order:
        flash("Order not found. It may have already been updated on another screen.", "error")
        return redirect(next_url or url_for("cafe.cashier"))
    decision = (request.form.get("decision") or "approve").strip().lower()
    if decision not in ["approve", "reject"]:
        decision = "approve"
    pending_items = [oi for oi in order.order_items if (oi.approval_status or "pending") == "pending"]
    if not pending_items:
        flash("No pending items left for action.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=order.table_id))
    selected_ids = {int(v) for v in request.form.getlist("pending_item_ids") if str(v).isdigit()}
    if not selected_ids:
        flash("Select at least one pending item.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=order.table_id))
    from .kot_table import table_state, compact_payload
    table_before = table_state(order)
    approved_names = []
    kot_lines = []
    rejected_names = []
    for oi in pending_items:
        if oi.id not in selected_ids:
            continue
        if decision == "approve":
            oi.approval_status = "approved"
            oi.prep_status = "pending"
            approved_names.append(f"{oi.menu_item.name if oi.menu_item else 'Item'} x {oi.quantity}")
            if _include_in_kot(oi.menu_item):
                kot_lines.append(dict(name=oi.menu_item.name if oi.menu_item else 'Item',
                    size=oi.size_label or '', parcel=bool(oi.is_parcel), quantity=oi.quantity))
        else:
            oi.approval_status = "rejected"
            rejected_names.append(f"{oi.menu_item.name if oi.menu_item else 'Item'} x {oi.quantity}")

    _recalculate_order_totals(order)
    _refresh_order_status_from_items(order)
    ticket = None
    kot_auto_queued = False
    if kot_lines:
        from .models import CafeKitchenTicket
        ticket = CafeKitchenTicket(token=secrets.token_urlsafe(32), order_id=order.id,
            contents_json=json.dumps(dict(table=order.destination_label if order.partner_data else (order.table.name if order.table else 'Delivery'),
                order_id=_format_pickup_number(order), reference=order.display_code or str(order.id),
                approved_at=_format_ist(datetime.utcnow(), '%d %b %Y, %I:%M %p'),
                kind='ADD ITEMS' if CafeKitchenTicket.query.filter_by(order_id=order.id).first() else 'NEW KITCHEN ORDER',
                sequence=CafeKitchenTicket.query.filter_by(order_id=order.id).count()+1, items=kot_lines)))
        payload = json.loads(ticket.contents_json)
        payload.update(compact_payload(order, table_before))
        ticket.contents_json = json.dumps(payload)
        db.session.add(ticket)
        from .kot_printing import KotPrintStation, KotPrintJob
        station = db.session.get(KotPrintStation, 1)
        if station and station.enabled and station.printer:
            db.session.flush()
            db.session.add(KotPrintJob(ticket_id=ticket.id, station_id=station.id))
            kot_auto_queued = True
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit("order_updated", payload, namespace="/kitchen")
    socketio.emit("order_updated", payload, namespace="/table")
    _emit_ops_notification(
        f"Order #{_format_pickup_number(order)} decision updated",
        kind="order_decision",
        payload={
            "order_id": order.display_code or _format_internal_order_code(order),
            "pickup_no": _format_pickup_number(order),
            "table_id": order.table_id,
            "approved_items": approved_names,
            "rejected_items": rejected_names,
        },
    )
    flash(f"Order #{_format_pickup_number(order)}: selected items {decision}d.", "success")
    if kot_auto_queued:
        flash('KOT queued automatically for the kitchen printer.', 'success')
    if ticket and not kot_auto_queued and request.form.get('print_kot') == '1':
        access_key = (request.view_args or {}).get('access_key')
        destination = url_for('cafe.reception_kiosk', access_key=access_key, table_id=order.table_id,
                              print_kot=ticket.token) if access_key else url_for(
                                  'cafe.cashier', table_id=order.table_id, print_kot=ticket.token)
        return redirect(destination)
    return redirect(next_url or url_for("cafe.cashier", table_id=order.table_id))


@bp.route('/kot/<string:token>')
def kitchen_ticket(token):
    from .models import CafeKitchenTicket
    ticket = CafeKitchenTicket.query.filter_by(token=token).first_or_404()
    from .kot_printing import KotPrintJob
    if KotPrintJob.query.filter_by(ticket_id=ticket.id, status='superseded').first():
        return Response('This ticket was superseded. Use the latest kitchen ticket.', status=409)
    response = current_app.make_response(render_template('cafe/kot.html', kot=json.loads(ticket.contents_json)))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@bp.route("/discount-coupons", methods=["GET", "POST"])
@roles_required("admin")
def discount_coupons():
    token = session.setdefault("coupon_csrf", secrets.token_hex(24))
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf", "").encode(), token.encode()):
            return Response("Reload the coupon page and try again.", 400)
        action = request.form.get("action")
        try:
            if action == "create":
                db.session.add(new_coupon(request.form, g.current_user.id))
            elif action == "edit":
                coupon = DiscountCoupon.query.get_or_404(request.form.get("id", type=int))
                changes = new_coupon(request.form, g.current_user.id)
                coupon.code, coupon.kind, coupon.units = changes.code, changes.kind, changes.units
            elif action in ("enable", "disable"):
                coupon = DiscountCoupon.query.get_or_404(request.form.get("id", type=int))
                coupon.active = action == "enable"
            else:
                return Response("Unknown action", 400)
            db.session.commit()
            flash("Coupon saved.", "success")
            return redirect(url_for("cafe.discount_coupons"))
        except ValueError as exc:
            flash(str(exc), "error")
        except IntegrityError:
            db.session.rollback()
            flash("That coupon code already exists.", "error")
        if action == "edit":
            return redirect(url_for("cafe.discount_coupons", edit=coupon.id))
        return redirect(url_for("cafe.discount_coupons"))
    editing = DiscountCoupon.query.get_or_404(request.args.get("edit", type=int)) if "edit" in request.args else None
    return render_template("cafe/coupons.html", token=token,
                           editing=editing,
                           coupons=DiscountCoupon.query.order_by(DiscountCoupon.code).all())


@bp.route("/tables/<int:table_id>/clear-orders", methods=["POST"])
@roles_required("admin", "manager", "cashier")
def clear_table_orders(table_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _clear_table_orders_impl(table_id, next_url)


def _clear_table_orders_impl(table_id: int, next_url: str = ""):
    db.session.rollback()
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(db.text('BEGIN IMMEDIATE'))
    blocked = _cash_session_gate(locked=True)
    if blocked:
        return blocked
    table = CafeTable.query.get_or_404(table_id)
    if table.metadata_note == 'internal:swiggy':
        return Response('Swiggy orders settle through the marketplace.',409)
    day_start, day_end = _current_ist_day_bounds()
    split_rows, split_error = _parse_split_payment_rows()
    if split_error:
        flash(split_error, "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=table.id, tab="running"))
    selected_order_ids = {
        int(value) for value in request.form.getlist("order_ids") if str(value).isdigit()
    }
    if not selected_order_ids:
        flash("Select at least one order to settle.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=table.id, tab="running"))
    orders = CafeOrder.query.filter(
        CafeOrder.table_id == table.id,
        CafeOrder.status.notin_(["paid", "cancelled"]),
        (CafeOrder.created_at >= day_start) | (CafeOrder.partner_data["partner_id"].as_integer().isnot(None)),
        CafeOrder.created_at < day_end,
    ).all()
    orders = [order for order in orders if order.id in selected_order_ids]
    payable_orders = [
        order for order in orders
        if not any((oi.approval_status or "pending") == "pending" for oi in order.order_items)
    ]
    if not payable_orders:
        flash("Select at least one approved order to settle.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=table.id, tab="running"))
    tax_flags = _selected_tax_flags()
    if any(o.partner_data for o in payable_orders):
        if request.form.get("coupon_id") or len(payable_orders) != 1:
            return Response("Partner orders settle separately without coupons.", 409)
        tax_flags["apply_service_charge"] = False
    settlement_breakdowns = _settlement_tax_breakdowns(payable_orders, flags=tax_flags)
    coupon_id = request.form.get("coupon_id", "").strip()
    coupon = None
    if coupon_id:
        if re.fullmatch(r"[1-9][0-9]{0,9}", coupon_id):
            coupon = DiscountCoupon.query.filter_by(id=int(coupon_id), active=True).first()
        try:
            if not coupon:
                raise ValueError("Coupon unavailable. Refresh the bill and choose again.")
            if {o.id for o in payable_orders} != selected_order_ids:
                raise ValueError("Orders changed. Review the selected orders and coupon again.")
            shares = allocate_discount(coupon, settlement_breakdowns)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(next_url or url_for("cafe.cashier", table_id=table.id, tab="running"))
    selected_total = round(sum(item["grand_total"] for item in settlement_breakdowns), 2)
    split_total = round(sum(float(row["amount"]) for row in split_rows), 2)
    if round(split_total - selected_total, 2) != 0:
        flash(f"Payment split total ₹{split_total:.2f} must match selected orders total ₹{selected_total:.2f}.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=table.id, tab="running"))
    count = 0
    paid_now = datetime.utcnow()
    summary_label = split_rows[0]["method"] if len(split_rows) == 1 else "Split Payment"
    summary_ref = ", ".join(
        [f'{row["method"]}: ₹{row["amount"]:.2f}' + (f' ({row["reference"]})' if row["reference"] else "") for row in split_rows]
    )[:120] or None
    payment_breakdown_json = json.dumps(split_rows)
    settlement_group_id = uuid4().hex
    for order, breakdown in zip(payable_orders, settlement_breakdowns):
        order.service_tax_amount = breakdown["service_tax_amount"]
        order.gst_amount = breakdown["gst_amount"]
        order.cst_amount = breakdown["cst_amount"]
        order.total_amount = breakdown["grand_total"]
        order.status = "paid"
        order.paid_at = paid_now
        order.payment_type = summary_label
        order.payment_reference = summary_ref or order.payment_reference
        order.payment_breakdown_json = payment_breakdown_json
        order.settlement_group_id = settlement_group_id
        count += 1
    if coupon and any(shares):
        for order, share in zip(payable_orders, shares):
            db.session.add(CouponRedemption(order_id=order.id, coupon_id=coupon.id, code=coupon.code,
                                           amount_paise=share, applied_by=getattr(g.current_user, "id", None)))
    settlement_label = ", ".join(f"#{_format_pickup_number(order)}" for order in payable_orders)
    for row in split_rows:
        if row["method"].lower() != "cash":
            continue
        tendered = round(float(row.get("cash_tendered") or row["amount"]), 2)
        received_counts = row.get("cash_received_denominations") or {}
        return_counts = row.get("cash_return_denominations") or {}
        settlement_note = f"Settlement {settlement_label}"
        if row.get("reference"):
            settlement_note = f"{settlement_note} • {row['reference']}"
        db.session.add(
            CashCounterEntry(
                entry_type="deposit",
                amount=tendered,
                reason="Customer Payment",
                denominations_json=json.dumps(received_counts),
                source_order_id=payable_orders[0].id,
                table_id=table.id,
                created_by_user_id=g.current_user.id if g.current_user else None,
                note=settlement_note,
            )
        )
        change_amount = round(float(row.get("change_amount") or 0), 2)
        if change_amount > 0:
            db.session.add(
                CashCounterEntry(
                    entry_type="withdrawal",
                    amount=change_amount,
                    reason="Return to Customer",
                    denominations_json=json.dumps(return_counts),
                    source_order_id=payable_orders[0].id,
                    table_id=table.id,
                    created_by_user_id=g.current_user.id if g.current_user else None,
                    note=settlement_note,
                )
            )
    table.service_charge_opt_out_requested = False
    db.session.commit()
    _STATS_CACHE.clear()
    settlement_access = _settlement_access_payload(
        payable_orders[0],
        settlement_total=selected_total,
        paid_at=paid_now,
    )
    for order in payable_orders:
        payload = _serialize_order(order)
        payload["settlement_access"] = settlement_access
        socketio.emit("order_updated", payload, namespace="/kitchen")
        socketio.emit("order_updated", payload, namespace="/table")
    sms_message = ""
    if request.form.get("send_receipt_sms"):
        cc = (request.form.get("receipt_country_code") or "+91").strip()
        mobile = "".join(ch for ch in (request.form.get("receipt_mobile") or "") if ch.isdigit())
        if mobile:
            msg = _receipt_sms_message(payable_orders[0])
            ok, sms_resp = _send_receipt_sms(cc, mobile, msg)
            sms_message = " Receipt SMS sent." if ok else f" Receipt SMS not sent: {sms_resp}"
        else:
            sms_message = " Receipt SMS not sent: mobile missing."
    flash(f"Settled {count} order(s) for {table.name}.{sms_message}", "success")
    destination = next_url or url_for("cafe.cashier", table_id=table.id)
    separator = "&" if "?" in destination else "?"
    return redirect(f"{destination}{separator}print_receipt={payable_orders[0].id}")


@bp.route("/tables/<int:table_id>/move-orders", methods=["POST"])
@roles_required("admin", "manager", "cashier")
def move_table_orders(table_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _move_table_orders_impl(table_id, next_url)


def _move_table_orders_impl(table_id: int, next_url: str = ""):
    from .kot_printing import lock, queue_table_move
    lock()
    blocked = _cash_session_gate(locked=True)
    if blocked:
        return blocked
    source_table = CafeTable.query.get_or_404(table_id)
    if source_table.qr_slug.startswith("dispatch-"):
        return Response("Partner destinations cannot be moved.",409)
    if source_table.metadata_note == 'internal:swiggy':
        return Response('Cannot move marketplace orders.',409)
    target_table_id = request.form.get("target_table_id", type=int)
    selected_order_ids = {
        int(value) for value in request.form.getlist("order_ids") if str(value).isdigit()
    }
    if not selected_order_ids:
        flash("Select at least one active order to move.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=source_table.id, tab="running"))
    if not target_table_id:
        flash("Select the destination table.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=source_table.id, tab="running"))
    if target_table_id == source_table.id:
        flash("Choose a different table to move the order(s).", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=source_table.id, tab="running"))
    target_table = CafeTable.query.filter_by(id=target_table_id, active=True).first()
    if not target_table:
        flash("Destination table was not found.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=source_table.id, tab="running"))

    today_start, today_end = _current_ist_day_bounds()
    orders = (
        CafeOrder.query.options(
            joinedload(CafeOrder.table),
            joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
        )
        .filter(
            CafeOrder.id.in_(selected_order_ids),
            CafeOrder.table_id == source_table.id,
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
        )
        .order_by(CafeOrder.created_at.asc())
        .all()
    )
    if not orders:
        flash("No movable active orders were found for the selected table.", "error")
        return redirect(next_url or url_for("cafe.cashier", table_id=source_table.id, tab="running"))

    moved_refs = []
    for order in orders:
        queue_table_move(order, source_table, target_table)
        order.table_id = target_table.id
        order.table = target_table
        moved_refs.append(order.display_code or _format_internal_order_code(order))
    db.session.commit()

    for order in orders:
        payload = _serialize_order(order)
        socketio.emit("order_updated", payload, namespace="/kitchen")
        socketio.emit("order_updated", payload, namespace="/table")

    _emit_ops_notification(
        f"Moved {len(orders)} order(s) from {source_table.name} to {target_table.name}",
        kind="order_move",
        payload={
            "source_table": source_table.name,
            "target_table": target_table.name,
            "table_id": target_table.id,
            "moved_orders": moved_refs,
        },
    )
    flash(
        f"Moved {len(orders)} active order(s) from {source_table.name} to {target_table.name}.",
        "success",
    )
    return redirect(next_url or url_for("cafe.cashier", table_id=target_table.id, tab="running"))


@bp.route("/cashier")
@roles_required("admin", "manager", "cashier")
def cashier():
    return _render_cashier_view(kiosk_mode=False)


@bp.route("/cash-counter", methods=["GET", "POST"])
@roles_required("admin", "manager", "cashier")
def cash_counter():
    return _render_cash_counter_page()


def _can_manage_cash_counter(user: User | None) -> bool:
    return bool(
        user
        and user.active
        and (
            user_has_any_role(user, "admin", "manager", "cashier")
            or user_has_permission(user, "can_manage_cashier")
        )
    )


def _cash_counter_authorized_users() -> list[User]:
    users = User.query.filter_by(active=True).order_by(User.full_name.asc(), User.email.asc()).all()
    return [user for user in users if _can_manage_cash_counter(user)]


def _cash_counter_return_url(kiosk_mode: bool, access_key: str = "") -> str:
    endpoint = (
        "cafe.reception_kiosk_cash_counter"
        if kiosk_mode
        else "cafe.cash_counter"
    )
    kwargs = {}
    if kiosk_mode:
        kwargs["access_key"] = access_key
    for key in ("period", "start", "end"):
        value = (request.form.get(key) or "").strip()
        if value:
            kwargs[key] = value
    return url_for(endpoint, **kwargs)


def _cash_session_gate(locked=False):
    from .cash_desk import require_open_session
    if not locked:
        db.session.rollback()
        if db.engine.dialect.name == 'sqlite':
            db.session.execute(db.text('BEGIN IMMEDIATE'))
    try:
        require_open_session()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'error')
        return redirect(url_for('cash_desk.workspace'))
    return None


def _delete_cash_counter_entry(entry_id: int, kiosk_mode: bool = False, access_key: str = ""):
    blocked = _cash_session_gate()
    if blocked:
        return blocked
    if not secrets.compare_digest(session.get('cash_counter_csrf', ''), request.form.get('csrf_token', '')) or not session.get('cash_counter_csrf'):
        return 'Reload Cash Counter before submitting.', 400
    db.session.rollback()
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(db.text('BEGIN IMMEDIATE'))
    actor = g.current_user if not kiosk_mode else None
    if kiosk_mode:
        email = (request.form.get("cashier_email") or "").strip().lower()
        password = request.form.get("cashier_password") or ""
        actor = User.query.filter(db.func.lower(User.email) == email).first()
        if not actor or not check_password_hash(actor.password_hash, password):
            flash("Cash record was not deleted: cashier email or password is invalid.", "error")
            return redirect(_cash_counter_return_url(True, access_key))
    if not _can_manage_cash_counter(actor):
        flash("Only an active staff member with Cashier access can delete a cash record.", "error")
        return redirect(_cash_counter_return_url(kiosk_mode, access_key))

    entry = CashCounterEntry.query.filter(
        CashCounterEntry.id == entry_id,
        CashCounterEntry.is_deleted.is_(False),
    ).first()
    if not entry:
        flash("That cash record is no longer available for deletion.", "error")
        return redirect(_cash_counter_return_url(kiosk_mode, access_key))

    from .cash_desk_models import CashDeskRecord, CashDeskSession
    controlled = any(entry.id in json.loads(row.details_json).get('entry_ids', [])
                     for row in CashDeskRecord.query.all())
    closed = CashDeskSession.query.filter(CashDeskSession.closing_id.isnot(None)).all()
    if entry.source_order_id or controlled or any(entry.occurred_at <= row.closing.occurred_at for row in closed):
        flash('Settled payments, controlled movements and closed-session entries cannot be deleted. Use Daily Cash Control for payment corrections; record a documented compensating movement for other errors.', 'error')
        return redirect(_cash_counter_return_url(kiosk_mode, access_key))
    deletion_reason = (request.form.get("deletion_reason") or "Wrong cash-counter entry").strip()
    if len(deletion_reason) > 500:
        deletion_reason = deletion_reason[:500]
    db.session.add(
        CashCounterDeletionLog(
            cash_counter_entry_id=entry.id,
            original_entry_type=entry.entry_type,
            original_amount=float(entry.amount or 0),
            original_reason=entry.reason,
            original_note=entry.note,
            original_denominations_json=entry.denominations_json,
            original_occurred_at=entry.occurred_at,
            deleted_by_user_id=actor.id,
            deleted_by_name=actor.full_name,
            deleted_by_email=actor.email,
            kiosk_mode=kiosk_mode,
            deletion_reason=deletion_reason or "Wrong cash-counter entry",
        )
    )
    entry.is_deleted = True
    entry.deleted_at = datetime.utcnow()
    entry.deleted_by_user_id = actor.id
    entry.deletion_reason = deletion_reason or "Wrong cash-counter entry"
    db.session.commit()
    flash(
        f"Cash record #{entry.id} deleted. Its ₹{float(entry.amount or 0):.2f} and denominations were restored to the live balance.",
        "success",
    )
    return redirect(_cash_counter_return_url(kiosk_mode, access_key))


@bp.route("/cash-counter/<int:entry_id>/delete", methods=["POST"])
@roles_required("admin", "manager", "cashier")
def delete_cash_counter_entry(entry_id):
    return _delete_cash_counter_entry(entry_id)


@bp.route("/reception/<string:access_key>/cash-counter/<int:entry_id>/delete", methods=["POST"])
def reception_kiosk_delete_cash_counter_entry(access_key, entry_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    return _delete_cash_counter_entry(entry_id, kiosk_mode=True, access_key=access_key)


def _cash_counter_deletion_rows():
    rows = []
    logs = CashCounterDeletionLog.query.order_by(
        CashCounterDeletionLog.deleted_at.desc(), CashCounterDeletionLog.id.desc()
    ).all()
    for log in logs:
        try:
            counts = json.loads(log.original_denominations_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            counts = {}
        rows.append({
            "log": log,
            "denominations": _cash_denominations_label(counts),
            "deleted_label": _format_ist(log.deleted_at, "%d %b %Y, %I:%M:%S %p"),
            "original_time_label": _format_ist(log.original_occurred_at, "%d %b %Y, %I:%M:%S %p"),
        })
    return rows


@bp.route("/cash-counter/deletion-log")
@roles_required("admin")
def cash_counter_deletion_log():
    return render_template(
        "cafe/cash_counter_deletion_log.html",
        cash_deletion_rows=_cash_counter_deletion_rows(),
    )


@bp.route("/cash-counter/deletion-log/export.xlsx")
@roles_required("admin")
def cash_counter_deletion_log_export():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Cash Deletion Audit"
    sheet.append([
        "Deleted At (IST)",
        "Original Entry ID",
        "Movement",
        "Amount",
        "Original Time (IST)",
        "Reason",
        "Note",
        "Denominations",
        "Deleted By",
        "Email",
        "Kiosk Authenticated",
        "Correction Reason",
    ])
    for row in _cash_counter_deletion_rows():
        log = row["log"]
        sheet.append([
            row["deleted_label"],
            log.cash_counter_entry_id,
            "Deposit" if log.original_entry_type == "deposit" else "Withdrawal",
            round(float(log.original_amount or 0), 2),
            row["original_time_label"],
            log.original_reason,
            log.original_note or "",
            row["denominations"] or "Amount only",
            log.deleted_by_name,
            log.deleted_by_email,
            "Yes" if log.kiosk_mode else "No",
            log.deletion_reason or "",
        ])

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="cash-counter-deletion-audit.xlsx"'},
    )


def _render_cash_counter_page(kiosk_mode: bool = False, access_key: str = ""):
    cash_csrf = session.setdefault('cash_counter_csrf', secrets.token_urlsafe(32))
    if request.method == "POST":
        if not secrets.compare_digest(cash_csrf, request.form.get('csrf_token', '')):
            return 'Reload Cash Counter before submitting.', 400
        flash('Record cash operations in Daily Cash Control. No movement was saved here.', 'warning')
        return redirect(url_for('cash_desk.workspace'))

    period = request.args.get("period", "today")
    start, end = _cash_counter_period(
        period,
        request.args.get("start", ""),
        request.args.get("end", ""),
    )
    entries = _cash_counter_entries_between(start, end)
    deposited = round(sum(float(entry.amount or 0) for entry in entries if entry.entry_type == "deposit"), 2)
    withdrawn = round(sum(float(entry.amount or 0) for entry in entries if entry.entry_type == "withdrawal"), 2)
    from .cash_desk import movement_breakdown
    cash_breakdown = movement_breakdown(entries)
    entry_rows = []
    for entry in entries:
        try:
            entry_counts = json.loads(entry.denominations_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            entry_counts = {}
        entry_rows.append({
            "entry": entry,
            "denominations": _cash_denominations_label(entry_counts),
            "occurred_label": _format_ist(entry.occurred_at, "%d %b, %I:%M %p"),
        })
    return render_template(
        "cafe/cash_counter.html",
        cash_snapshot=_cash_counter_snapshot(),
        cash_csrf=cash_csrf,
        cash_entries=entries,
        cash_entry_rows=entry_rows,
        cash_period=period,
        cash_period_start=start,
        cash_period_end=end,
        cash_breakdown=cash_breakdown,
        cash_period_deposited=deposited,
        cash_period_withdrawn=withdrawn,
        cash_denominations=[
            ("note", value, f"Note ₹{value}") for value in CASH_NOTE_DENOMINATIONS
        ] + [
            ("coin", value, f"Coin ₹{value}") for value in CASH_COIN_DENOMINATIONS
        ],
        cash_reason_options=CASH_COUNTER_REASON_OPTIONS,
        cash_now_local=datetime.now(IST_TZ).strftime("%Y-%m-%dT%H:%M"),
        cash_counter_back_url=(
            url_for("cafe.reception_kiosk", access_key=access_key)
            if kiosk_mode
            else url_for("cafe.cashier")
        ),
        cash_counter_kiosk_mode=kiosk_mode,
        cash_counter_access_key=access_key,
        cashier_auth_users=_cash_counter_authorized_users() if kiosk_mode else [],
        cash_counter_deletion_log_url=(
            url_for("cafe.cash_counter_deletion_log")
            if g.current_user and user_has_any_role(g.current_user, "admin")
            else ""
        ),
        hide_staff_nav=kiosk_mode,
        topbar_home_url=(
            url_for("cafe.reception_kiosk", access_key=access_key)
            if kiosk_mode
            else url_for("main.dashboard")
        ),
        manifest_url=(
            url_for("cafe.reception_kiosk_manifest", access_key=access_key)
            if kiosk_mode
            else url_for("static", filename="manifest.webmanifest")
        ),
        web_app_title="Brownberries Reception Cash Counter" if kiosk_mode else "Brownberries Cash Counter",
    )


@bp.route("/reception/<string:access_key>/cash-counter", methods=["GET", "POST"])
def reception_kiosk_cash_counter(access_key):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    return _render_cash_counter_page(kiosk_mode=True, access_key=access_key)


def _render_cashier_view(kiosk_mode: bool = False, access_key: str = ""):
    tab = (request.args.get("tab") or "running").strip().lower()
    if tab not in ["running", "all_orders"]:
        tab = "running"
    table_id = request.args.get("table_id", type=int)
    today_ist = datetime.now(IST_TZ).date()
    sel_year = request.args.get("year", type=int) or today_ist.year
    sel_month = request.args.get("month", type=int) or today_ist.month
    sel_day = request.args.get("day", type=int) or today_ist.day
    try:
        selected_date = date(sel_year, sel_month, sel_day)
    except ValueError:
        selected_date = today_ist
        sel_year, sel_month, sel_day = selected_date.year, selected_date.month, selected_date.day
    day_start = _utc_naive_from_ist(datetime.combine(selected_date, time.min))
    day_end = _utc_naive_from_ist(datetime.combine(selected_date + timedelta(days=1), time.min))
    today_day_start = _utc_naive_from_ist(datetime.combine(today_ist, time.min))
    today_day_end = _utc_naive_from_ist(datetime.combine(today_ist + timedelta(days=1), time.min))
    tax_settings = _tax_settings()
    tables = CafeTable.query.filter_by(active=True).order_by(CafeTable.name).all()
    # Do not strand an unpaid late-night delivery at the IST date boundary.
    in_window = CafeOrder.created_at >= day_start
    if selected_date == today_ist:
        in_window = in_window | CafeOrder.partner_data["partner_id"].as_integer().isnot(None)
    running_orders = (
        CafeOrder.query.options(
            joinedload(CafeOrder.table),
            joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
        )
        .filter(
            CafeOrder.status.notin_(["paid", "cancelled"]),
            in_window,
            CafeOrder.created_at < day_end,
        )
        .order_by(CafeOrder.created_at.asc())
        .all()
    )
    tables.extend(order.table for order in running_orders if order.partner_data)
    running_map = {}
    for order in running_orders:
        entry = running_map.setdefault(
            order.table_id,
            {
                "count": 0,
                "total": 0.0,
                "pending_approval_count": 0,
                "queued_count": 0,
                "preparing_count": 0,
                "ready_count": 0,
                "served_count": 0,
                "rejected_count": 0,
            },
        )
        entry["count"] += 1
        entry["total"] += float(order.total_amount or 0)
        for oi in order.order_items:
            approval = (oi.approval_status or "pending").strip().lower()
            if approval == "rejected":
                entry["rejected_count"] += int(oi.quantity or 0)
                continue
            if approval == "pending":
                entry["pending_approval_count"] += int(oi.quantity or 0)
                continue
            prep_status = _normalized_item_prep_status(oi)
            if prep_status == "preparing":
                entry["preparing_count"] += int(oi.quantity or 0)
            elif prep_status == "ready":
                entry["ready_count"] += int(oi.quantity or 0)
            elif prep_status == "served":
                entry["served_count"] += int(oi.quantity or 0)
            else:
                entry["queued_count"] += int(oi.quantity or 0)
    for running_table_id in list(running_map.keys()):
        running_map[running_table_id]["total"] = float(running_map[running_table_id]["total"])
    if not table_id and tables:
        running_table_ids = [t.id for t in tables if running_map.get(t.id, {}).get("count", 0) > 0]
        table_id = running_table_ids[0] if running_table_ids else tables[0].id
    selected_table = CafeTable.query.get(table_id) if table_id else None
    target_tables = [table for table in tables if table.active and (not selected_table or table.id != selected_table.id)]
    total_sale_today = (
        db.session.query(db.func.coalesce(db.func.sum(CafeOrder.total_amount), 0))
        .filter(
            CafeOrder.status == "paid",
            CafeOrder.paid_at.is_not(None),
            CafeOrder.paid_at >= today_day_start,
            CafeOrder.paid_at < today_day_end,
        )
        .scalar()
        or 0
    )
    unpaid_orders = []
    table_total = 0
    table_settle_total = 0
    payable_order_id_map = {}
    pending_order_item_map = {}
    latest_settled_order = None
    latest_settled_feedback = None
    if selected_table:
        unpaid_orders = (
            CafeOrder.query.options(
                joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
            ).filter(
                CafeOrder.table_id == selected_table.id,
                CafeOrder.status.notin_(["paid", "cancelled"]),
                in_window,
                CafeOrder.created_at < day_end,
            )
            .order_by(CafeOrder.created_at.asc())
            .all()
        )
        table_total = round(sum(o.total_amount for o in unpaid_orders), 2)
        payable_order_id_map = {
            o.id: (not any((oi.approval_status or "pending") == "pending" for oi in o.order_items))
            for o in unpaid_orders
        }
        pending_order_item_map = {
            o.id: [oi for oi in o.order_items if (oi.approval_status or "pending") == "pending"]
            for o in unpaid_orders
        }
        table_settle_total = round(
            sum(float(o.total_amount or 0) for o in unpaid_orders if payable_order_id_map.get(o.id)),
            2,
        )
        latest_settled_order = _latest_paid_order_for_table(selected_table.id)
        latest_settled_feedback = _feedback_for_settlement(latest_settled_order)
    running_order_time_map = {
        o.id: _format_ist(o.created_at, "%I:%M:%S %p")
        for o in unpaid_orders
    }
    all_orders = (
        CafeOrder.query.options(joinedload(CafeOrder.table), joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item))
        .filter(CafeOrder.created_at >= day_start, CafeOrder.created_at < day_end)
        .order_by(CafeOrder.created_at.desc())
        .all()
    )
    all_order_groups = _all_order_settlement_groups(all_orders)
    all_order_time_map = {
        order.id: _format_ist(order.created_at, "%I:%M:%S %p")
        for order in all_orders
    }
    all_orders_payload = []
    public_base = (current_app.config.get("PUBLIC_BASE_URL") or request.host_url.rstrip("/")).rstrip("/")
    for o in all_orders:
        line_subtotal = round(
            sum(
                float(x.unit_price or 0) * int(x.quantity or 0)
                for x in o.order_items
                if (x.approval_status or "pending") != "rejected"
            ),
            2,
        )
        all_orders_payload.append(
            {
                "id": o.id,
                "code": o.display_code or _format_internal_order_code(o),
                "pickup_no": _format_pickup_number(o),
                "pickup_no_compact": _format_pickup_number(o, compact=True),
                "table": o.table.name if o.table else "-",
                "status": o.status,
                "payment_type": o.payment_type or "-",
                "payment_reference": o.payment_reference or "-",
                "payment_breakdown": (
                    json.loads(o.payment_breakdown_json)
                    if (o.payment_breakdown_json and str(o.payment_breakdown_json).strip().startswith("["))
                    else []
                ),
                "created_at": _format_ist(o.created_at, "%I:%M:%S %p"),
                "items": [
                    {
                        "name": (oi.menu_item.name if oi.menu_item else "Item"),
                        "qty": int(oi.quantity or 0),
                        "size_label": oi.size_label or "",
                        "is_parcel": bool(oi.is_parcel),
                        "unit_price": round(float(oi.unit_price or 0), 2),
                        "approval_status": (oi.approval_status or "pending"),
                        "prep_status": _normalized_item_prep_status(oi),
                    }
                    for oi in o.order_items
                ],
                "subtotal": line_subtotal,
                "packaging_charge": round(float(o.packaging_charge or 0), 2),
                "service_tax_amount": round(float(o.service_tax_amount or 0), 2),
                "gst_amount": 0.0,
                "cst_amount": 0.0,
                "tax_amount": 0.0,
                "total_amount": round(float(o.total_amount or 0), 2),
                "receipt_link": f"{public_base}/cafe/receipt/{o.id}",
            }
        )
    years = list(range(max(2024, date.today().year - 2), date.today().year + 3))
    current_cashier_url = request.url
    return render_template(
        "cafe/cashier.html",
        coupons=DiscountCoupon.query.filter_by(active=True).order_by(DiscountCoupon.code).all() if selected_table else [],
        tab=tab,
        tables=tables,
        running_map=running_map,
        selected_table=selected_table,
        target_tables=target_tables,
        unpaid_orders=unpaid_orders,
        payable_order_id_map=payable_order_id_map,
        pending_order_item_map=pending_order_item_map,
        running_order_time_map=running_order_time_map,
        table_total=table_total,
        table_settle_total=table_settle_total,
        latest_settled_order=latest_settled_order,
        latest_settled_feedback=latest_settled_feedback,
        service_charge_rate=tax_settings["service_charge_rate"],
        cash_counter_snapshot=_cash_counter_snapshot(),
        total_sale_today=round(float(total_sale_today), 2),
        all_orders=all_orders,
        partner_tickets={str(o.id): receipt_token(o) for o in [*all_orders, latest_settled_order]
                         if o and o.partner_data and o.status == "paid"} if kiosk_mode else {},
        all_order_groups=all_order_groups,
        all_order_time_map=all_order_time_map,
        all_orders_payload=all_orders_payload,
        selected_date=selected_date,
        sel_year=sel_year,
        sel_month=sel_month,
        sel_day=sel_day,
        years=years,
        kiosk_mode=kiosk_mode,
        kiosk_access_key=access_key,
        current_cashier_url=current_cashier_url,
        cash_note_denominations=CASH_NOTE_DENOMINATIONS,
        cash_coin_denominations=CASH_COIN_DENOMINATIONS,
        hide_staff_nav=True,
        topbar_home_url=(
            url_for("cafe.reception_kiosk_orders", access_key=access_key)
            if kiosk_mode
            else url_for("main.dashboard")
        ),
        manifest_url=(
            url_for("cafe.reception_kiosk_manifest", access_key=access_key)
            if kiosk_mode
            else url_for("static", filename="manifest.webmanifest")
        ),
        web_app_title="Brownberries Reception" if kiosk_mode else "Brownberries Café",
    )


@bp.route("/reception/<string:access_key>")
def reception_kiosk(access_key):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    return _render_cashier_view(kiosk_mode=True, access_key=access_key)


@bp.route("/reception/<string:access_key>/manifest.webmanifest")
def reception_kiosk_manifest(access_key):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    return Response(
        json.dumps(_reception_manifest_payload(access_key)),
        mimetype="application/manifest+json",
    )



def _rating_card_items(orders):
    stations = {row.slug for row in Workstation.query.all()}
    unique = {}
    for order in orders:
        for line in order.order_items:
            item = line.menu_item
            if (not item or line.approval_status != 'approved' or
                    int(line.quantity or 0) <= 0 or _is_drinking_water(item) or
                    (item.prep_station or '').strip() not in stations):
                continue
            if item.id in unique or not _ticket_responsibility_summary(line).get('primary'):
                continue
            unique[item.id] = dict(id=item.id, name=item.name)
    return list(unique.values())


@bp.route('/feedback-card/<int:order_id>')
@roles_required('owner', 'admin', 'manager', 'cashier')
def feedback_card(order_id):
    return _render_rating_card(order_id)


@bp.route('/reception/<string:access_key>/feedback-card/<int:order_id>')
def reception_feedback_card(access_key, order_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response('Invalid reception kiosk access key.', status=403)
    return _render_rating_card(order_id)


def _render_rating_card(order_id):
    order = CafeOrder.query.get_or_404(order_id)
    if order.status == 'cancelled':
        return Response('Cancelled orders have no feedback card.', status=409)
    if order.status == 'paid':
        orders = _receipt_orders_for_settlement(order)
    elif request.args.get('scope') == 'table':
        day_start, day_end = _current_ist_day_bounds()
        if not day_start <= order.created_at < day_end:
            return Response('This is not a current running order.', status=409)
        orders = CafeOrder.query.options(
            joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item)
        ).filter(CafeOrder.table_id == order.table_id,
                 CafeOrder.status.notin_(['paid', 'cancelled']),
                 CafeOrder.created_at >= day_start, CafeOrder.created_at < day_end
        ).order_by(CafeOrder.created_at, CafeOrder.id).all()
    else:
        orders = [order]
    return render_template('cafe/feedback_card.html',
        table_name=order.table.name if order.table else '-',
        order_refs=', '.join(o.display_code or str(o.id) for o in orders),
        issued_at=_format_ist(datetime.utcnow(), '%d %b %Y, %I:%M %p'),
        items=_rating_card_items(orders)), 200, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}


@bp.post('/swiggy/import')
def swiggy_import():
    from .swiggy import import_visible
    return import_visible()


@bp.route('/swiggy')
@roles_required('admin','manager','cashier')
def swiggy_orders():
    from .swiggy import SwiggyOrder
    rows = SwiggyOrder.query.options(joinedload(SwiggyOrder.order)).order_by(SwiggyOrder.order_id.desc()).limit(100).all()
    return render_template('cafe/swiggy.html', rows=rows)


@bp.route('/swiggy/<external_id>/receipt')
@roles_required('admin','manager','cashier')
def swiggy_receipt(external_id):
    from .swiggy import SwiggyOrder
    row = SwiggyOrder.query.get_or_404(external_id)
    if row.stage == 'cancelled':
        return Response('Cancelled order',409)
    return _render_public_receipt([row.order], is_preview=False)


@bp.route("/receipt/<int:order_id>")
def public_receipt(order_id):
    order = CafeOrder.query.options(
        joinedload(CafeOrder.table),
        joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
    ).get_or_404(order_id)
    check_receipt_access(order)
    if order.status != "paid":
        return Response(
            "Settle the table first to generate the final receipt. Use the table bill preview before payment.",
            status=409,
            mimetype="text/plain",
        )
    receipt_orders = _receipt_orders_for_settlement(order)
    return _render_public_receipt(receipt_orders, is_preview=False)


def _render_public_receipt(receipt_orders: list[CafeOrder], *, is_preview: bool):
    primary_order = receipt_orders[0]
    swiggy_bill = None
    if primary_order.payment_type == 'Swiggy':
        from .swiggy import SwiggyBill
        bill = db.session.get(SwiggyBill,primary_order.id)
        if bill:
            swiggy_bill = {k:float(v) for k,v in json.loads(bill.details).items()}
    payment_breakdown = [] if is_preview else _payment_breakdown_rows(primary_order)
    subtotal = round(
        sum(
            float(oi.unit_price or 0) * int(oi.quantity or 0)
            for settled_order in receipt_orders
            for oi in settled_order.order_items
            if (oi.approval_status or "pending") != "rejected"
        ),
        2,
    )
    packaging_charge = round(sum(float(settled_order.packaging_charge or 0) for settled_order in receipt_orders), 2)
    delivery_charge = round(sum(float(settled_order.delivery_charge or 0) for settled_order in receipt_orders), 2)
    if is_preview:
        apply_service_charge = not bool(
            primary_order.table and primary_order.table.service_charge_opt_out_requested
        )
        preview_breakdowns = _settlement_tax_breakdowns(
            receipt_orders,
            flags={"apply_service_charge": apply_service_charge},
        )
        service_tax_amount = round(sum(float(row["service_tax_amount"] or 0) for row in preview_breakdowns), 2)
        settlement_total = round(sum(float(row["grand_total"] or 0) for row in preview_breakdowns), 2)
    else:
        service_tax_amount = round(sum(float(settled_order.service_tax_amount or 0) for settled_order in receipt_orders), 2)
        settlement_total = round(sum(float(settled_order.total_amount or 0) for settled_order in receipt_orders), 2)
    gst_amount = 0.0
    cst_amount = 0.0
    tax_amount = 0.0
    receipt_lines = []
    for settled_order in receipt_orders:
        pickup_no = _format_pickup_number(settled_order)
        for oi in settled_order.order_items:
            if (oi.approval_status or "pending") == "rejected":
                continue
            receipt_lines.append(
                {
                    "order_public_id": f"#{pickup_no}",
                    "order_internal_ref": settled_order.display_code or str(settled_order.id),
                    "item_name": oi.menu_item.name if oi.menu_item else "Item",
                    "size_label": oi.size_label or "",
                    "is_parcel": bool(oi.is_parcel),
                    "quantity": int(oi.quantity or 0),
                    "unit_price": round(float(oi.unit_price or 0), 2),
                    "line_total": round(float(oi.unit_price or 0) * int(oi.quantity or 0), 2),
                }
            )
    return render_template(
        "cafe/receipt_public.html",
        coupon_code=next((o.coupon_redemption.code for o in receipt_orders if o.coupon_redemption), None),
        coupon_discount=sum(o.coupon_redemption.amount_paise for o in receipt_orders if o.coupon_redemption) / 100,
        order=primary_order,
        receipt_orders=receipt_orders,
        receipt_lines=receipt_lines,
        swiggy_bill=swiggy_bill,
        payment_breakdown=payment_breakdown,
        subtotal=subtotal,
        packaging_charge=packaging_charge,
        delivery_charge=delivery_charge,
        service_tax_amount=service_tax_amount,
        gst_amount=gst_amount,
        cst_amount=cst_amount,
        tax_amount=tax_amount,
        settlement_total=settlement_total,
        paid_at_display=_format_ist(primary_order.paid_at, "%d %b %Y, %I:%M %p") if primary_order.paid_at else "",
        receipt_location=_receipt_location_text(),
        review_link=_google_review_link(),
        feedback_link=url_for("cafe.public_settlement_feedback", order_id=primary_order.id),
        is_preview=is_preview,
        thermal_receipt=not is_preview and request.args.get("format") == "thermal",
    )


@bp.route("/table-bill-preview")
def public_table_bill_preview():
    slug = (request.args.get("slug") or "").strip()
    table = CafeTable.query.filter_by(qr_slug=slug, active=True).first()
    if not table:
        return Response("Table not found.", status=404)
    day_start, day_end = _current_ist_day_bounds()
    current_orders = (
        CafeOrder.query.options(
            joinedload(CafeOrder.table),
            joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
        )
        .filter(
            CafeOrder.table_id == table.id,
            CafeOrder.status.notin_(["paid", "cancelled"]),
            CafeOrder.created_at >= day_start,
            CafeOrder.created_at <= day_end,
        )
        .order_by(CafeOrder.created_at.asc(), CafeOrder.id.asc())
        .all()
    )
    if not current_orders:
        return render_template(
            "cafe/bill_preview_empty.html",
            table=table,
            back_url=url_for("main.table_qr_page", slug=table.qr_slug, start=1),
        )
    return _render_public_receipt(current_orders, is_preview=True)


def _render_feedback_form(
    order: CafeOrder,
    *,
    source: str,
    kiosk_mode: bool = False,
    kiosk_access_key: str = "",
):
    receipt_orders = _receipt_orders_for_settlement(order)
    primary_order = receipt_orders[0]
    feedback = _feedback_for_settlement(primary_order)
    item_rows = _feedback_line_items_for_orders(receipt_orders)
    existing_item_map = {}
    if feedback:
        existing_item_map = {
            (item.menu_item_id, item.size_label or "", bool(item.is_parcel)): item.rating
            for item in feedback.items
        }
    default_rating = 3 if source == "offline" else 5
    for row in item_rows:
        row["current_rating"] = existing_item_map.get(
            (row["menu_item_id"], row["size_label"] or "", bool(row["is_parcel"])),
            default_rating,
        )
    feedback_locked = bool(source == "offline" and feedback and feedback.source == "online")
    if request.method == "POST":
        if feedback_locked:
            flash("Customer feedback is already submitted for this settlement.", "error")
        else:
            saved_feedback, _ = _upsert_feedback_for_settlement(
                primary_order,
                source=source,
                item_rows=item_rows,
                default_rating=default_rating,
                submitted_by_user=g.current_user if source == "offline" else None,
                submitted_by_name=("Guest Feedback" if source == "online" else (g.current_user.full_name if g.current_user else "Cashier Feedback")),
            )
            db.session.commit()
            flash("Feedback saved. Thank you.", "success")
            feedback = saved_feedback
            feedback_locked = bool(source == "offline" and feedback.source == "online")
            existing_item_map = {
                (item.menu_item_id, item.size_label or "", bool(item.is_parcel)): item.rating
                for item in feedback.items
            }
            for row in item_rows:
                row["current_rating"] = existing_item_map.get(
                    (row["menu_item_id"], row["size_label"] or "", bool(row["is_parcel"])),
                    default_rating,
                )
    pickup_numbers = [f"#{_format_pickup_number(settled_order)}" for settled_order in receipt_orders]
    settlement_total = round(sum(float(settled_order.total_amount or 0) for settled_order in receipt_orders), 2)
    back_url = (request.args.get("next") or "").strip()
    if not back_url:
        if source == "online":
            back_url = url_for("cafe.public_receipt", order_id=primary_order.id)
        elif kiosk_mode:
            back_url = url_for("cafe.reception_kiosk", access_key=kiosk_access_key, table_id=primary_order.table_id, tab="running")
        else:
            back_url = url_for("cafe.cashier", table_id=primary_order.table_id, tab="running")
    return render_template(
        "cafe/feedback_form.html",
        order=primary_order,
        receipt_orders=receipt_orders,
        pickup_numbers=pickup_numbers,
        settlement_total=settlement_total,
        paid_at_display=_format_ist(primary_order.paid_at, "%d %b %Y, %I:%M %p") if primary_order.paid_at else "",
        item_rows=item_rows,
        feedback=feedback,
        existing_item_map=existing_item_map,
        default_rating=default_rating,
        feedback_locked=feedback_locked,
        source=source,
        back_url=back_url,
        review_link=_google_review_link(),
        receipt_location=_receipt_location_text(),
        hide_staff_nav=(source == "online" or kiosk_mode),
        topbar_home_url=(
            url_for("main.public_home")
            if source == "online"
            else (url_for("cafe.reception_kiosk_orders", access_key=kiosk_access_key) if kiosk_mode else url_for("main.dashboard"))
        ),
    )


@bp.route("/receipt/<int:order_id>/feedback", methods=["GET", "POST"])
def public_settlement_feedback(order_id):
    order = CafeOrder.query.options(
        joinedload(CafeOrder.table),
        joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
    ).get_or_404(order_id)
    check_receipt_access(order)
    if order.status != "paid":
        flash("Feedback is available after settlement.", "error")
        return redirect(url_for("main.table_qr_page", slug=order.table.qr_slug) if order.table else url_for("main.public_home"))
    return _render_feedback_form(order, source="online")


@bp.route("/orders/<int:order_id>/feedback", methods=["GET", "POST"])
@roles_required("admin", "manager", "cashier")
def settlement_feedback(order_id):
    order = CafeOrder.query.options(
        joinedload(CafeOrder.table),
        joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
    ).get_or_404(order_id)
    return _render_feedback_form(order, source="offline")


@bp.route("/orders/<int:order_id>/send-receipt-sms", methods=["POST"])
@roles_required("admin", "manager", "cashier")
def send_order_receipt_sms(order_id):
    return _send_order_receipt_sms_impl(order_id)


def _send_order_receipt_sms_impl(order_id: int):
    blocked = _cash_session_gate()
    if blocked:
        return blocked
    order = CafeOrder.query.options(joinedload(CafeOrder.table)).get_or_404(order_id)
    country_code = (request.form.get("country_code") or "+91").strip()
    mobile = (request.form.get("mobile") or "").strip()
    if not mobile or not any(ch.isdigit() for ch in mobile):
        return jsonify({"ok": False, "message": "Valid mobile number is required."}), 400
    mobile_digits = "".join(ch for ch in mobile if ch.isdigit())
    message = _receipt_sms_message(order)
    ok, msg = _send_receipt_sms(country_code, mobile_digits, message)
    if ok:
        return jsonify({"ok": True, "message": "Receipt SMS sent."})
    return jsonify({"ok": False, "message": msg}), 400


@bp.route("/orders/<int:order_id>/edit-items", methods=["POST"])
@roles_required("admin", "manager", "cashier", "librarian", "staff")
def edit_order_items(order_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _edit_order_items_impl(order_id, next_url)


def _edit_order_items_impl(order_id: int, next_url: str = ""):
    from .kot_printing import check_csrf, lock, edit_version, order_snapshot, kitchen_snapshot, record_order_edit
    lock()
    blocked = _cash_session_gate(locked=True)
    if blocked:
        return blocked
    check_csrf()
    order = CafeOrder.query.get_or_404(order_id)
    destination = next_url or url_for('cafe.cashier', table_id=order.table_id, tab='running')
    if order.status in ['paid', 'cancelled']:
        flash('Paid/cancelled orders cannot be edited.', 'error')
        return redirect(destination)
    if order.payment_type == 'Swiggy':
        return Response('Update this order through Swiggy.',409)
    if request.form.get('edit_version') != edit_version(order):
        flash('Order changed on another screen. Refresh and review quantities before saving.', 'error')
        return redirect(destination)
    from .kot_printing import ORDER_CHANGE_REASONS
    reason_code = request.form.get('change_reason_code')
    reason = dict(ORDER_CHANGE_REASONS).get(reason_code, '') if reason_code is not None else (request.form.get('change_reason') or '').strip()
    if not reason or len(reason) > 500:
        flash('Select a valid reason for this order change.', 'error')
        return redirect(destination)
    from .kot_table import table_state
    table_before = table_state(order)
    before, kitchen_before = order_snapshot(order), kitchen_snapshot(order)
    for oi in order.order_items:
        if oi.approval_status == 'rejected':
            continue
        raw = (request.form.get(f'qty_{oi.id}') or '').strip()
        if not raw.isdigit() or int(raw) > 999:
            db.session.rollback()
            flash('Quantities must be whole numbers from 0 to 999.', 'error')
            return redirect(destination)
        qty = int(raw)
        if oi.approval_status == 'approved' and qty > oi.quantity:
            db.session.rollback()
            flash('Approved quantities can only decrease. Place additional items in a new order for this table.', 'error')
            return redirect(destination)
        changed = (qty != oi.quantity or '1' not in request.form.getlist(f'keep_{oi.id}')
                   or bool(request.form.get(f'is_parcel_{oi.id}')) != bool(oi.is_parcel))
        if changed and reason_code == 'change_before_preparation' and oi.approval_status == 'approved' and oi.prep_status not in (None, 'pending', 'queued'):
            db.session.rollback()
            flash('Preparation has started for a changed item. Review the change and choose the appropriate reason.', 'error')
            return redirect(destination)
        if '1' not in request.form.getlist(f'keep_{oi.id}') or qty == 0:
            oi.approval_status = 'rejected'  # Preserve original quantity and audit history.
        else:
            oi.quantity = qty
            oi.is_parcel = bool(request.form.get(f'is_parcel_{oi.id}'))
    if all(x.approval_status == 'rejected' for x in order.order_items):
        order.status = 'cancelled'
    else:
        _refresh_order_status_from_items(order)
    _recalculate_order_totals(order)
    ticket = record_order_edit(order, before, kitchen_before, reason, table_before=table_before)
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit('order_updated', payload, namespace='/kitchen')
    socketio.emit('order_updated', payload, namespace='/table')
    flash('Order updated. Kitchen change requires acknowledgement.' if ticket else 'Order updated.', 'success')
    return redirect(destination)


@bp.route("/table-order", methods=["POST"])
def table_order():
    slug = (request.form.get("slug") or "").strip()
    if slug.startswith("partner-"):
        from .partners import checkout
        return checkout(slug)
    table = CafeTable.query.filter_by(qr_slug=slug, active=True).first()
    if not table:
        flash("Invalid table QR.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    cutoff_message = _order_cutoff_message("qr")
    if cutoff_message:
        flash(cutoff_message, "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    order = _create_order(
        table_id=table.id,
        ordered_by_user_id=g.current_user.id if getattr(g, "current_user", None) else _get_qr_guest_user_id(),
        status="pending_approval",
        payment_type=None,
        payment_reference=None,
    )
    if not order:
        flash("Please add at least one menu item in cart.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    session["qr_success_toast"] = "Pick up your phone when you are ready to order again."
    return redirect(url_for("main.table_qr_page", slug=slug))


@bp.route("/table-order/<int:order_id>/delete", methods=["POST"])
def delete_pending_table_order(order_id):
    slug = (request.form.get("slug") or "").strip()
    table = CafeTable.query.filter_by(qr_slug=slug, active=True).first()
    if not table:
        flash("Invalid table QR.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    order = CafeOrder.query.get_or_404(order_id)
    active_items = [
        item for item in order.order_items
        if (item.approval_status or "pending") != "rejected"
    ]
    all_items_pending = bool(active_items) and all(
        (item.approval_status or "pending") == "pending" for item in active_items
    )
    if order.table_id != table.id or order.status != "pending_approval" or not all_items_pending:
        flash("Only orders with no approved items can be deleted. Please contact staff for approved items.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    payload = _serialize_order(order)
    payload["status"] = "cancelled"
    for oi in list(order.order_items):
        db.session.delete(oi)
    db.session.delete(order)
    db.session.commit()
    socketio.emit("order_updated", payload, namespace="/kitchen")
    socketio.emit("order_updated", payload, namespace="/table")
    flash("Pending order deleted.", "success")
    return redirect(url_for("main.table_qr_page", slug=slug))


@bp.route("/table-order/<int:order_id>/edit", methods=["POST"])
def edit_pending_table_order(order_id):
    slug = (request.form.get("slug") or "").strip()
    table = CafeTable.query.filter_by(qr_slug=slug, active=True).first()
    if not table:
        flash("Invalid table QR.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    order = CafeOrder.query.get_or_404(order_id)
    pending_items = [
        item for item in order.order_items
        if (item.approval_status or "pending") == "pending"
    ]
    if order.table_id != table.id or order.status != "pending_approval" or not pending_items:
        flash("Only items awaiting approval can be edited. Please contact staff for approved items.", "error")
        return redirect(url_for("main.table_qr_page", slug=slug))
    line_items = _parse_line_items_from_request()
    for oi in pending_items:
        db.session.delete(oi)
    for row in line_items:
        menu_item, qty, is_parcel, size_label, unit_price = row if len(row) == 5 else (*row, None, None)  # type: ignore
        price_to_use = float(unit_price) if unit_price is not None else float(menu_item.price)
        db.session.add(
            CafeOrderItem(
                order_id=order.id,
                menu_item_id=menu_item.id,
                quantity=qty,
                unit_price=price_to_use,
                size_label=size_label,
                is_parcel=bool(is_parcel),
                approval_status="pending",
                prep_status="pending",
            )
        )
    db.session.flush()
    db.session.expire(order, ["order_items"])
    remaining_items = list(order.order_items)
    if not any((item.approval_status or "pending") != "rejected" for item in remaining_items):
        order.status = "cancelled"
    else:
        _recalculate_order_totals(order)
        _refresh_order_status_from_items(order)
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit("order_updated", payload, namespace="/kitchen")
    socketio.emit("order_updated", payload, namespace="/table")
    flash("Pending items updated. Approved items were left unchanged.", "success")
    return redirect(url_for("main.table_qr_page", slug=slug))


@bp.route("/table/call-staff", methods=["POST"])
def call_staff_for_table():
    slug = (request.form.get("slug") or "").strip()
    table = CafeTable.query.filter_by(qr_slug=slug, active=True).first()
    if not table:
        return jsonify({"ok": False, "message": "Table not found."}), 404
    cooldown_remaining = _staff_call_cooldown_remaining_seconds(table)
    if cooldown_remaining > 0:
        minutes = cooldown_remaining // 60
        seconds = cooldown_remaining % 60
        return jsonify(
            {
                "ok": False,
                "message": f"Please wait {minutes}:{seconds:02d} before calling staff again.",
                "cooldown_remaining": cooldown_remaining,
            }
        ), 429
    table.last_staff_call_at = datetime.utcnow()
    db.session.commit()
    _emit_ops_notification(
        f"Staff requested at {table.name}",
        kind="staff_call",
        payload={"table_id": table.id, "table_name": table.name},
    )
    return jsonify(
        {
            "ok": True,
            "message": f"Staff has been notified for {table.name}.",
            "cooldown_remaining": STAFF_CALL_COOLDOWN_SECONDS,
        }
    )


@bp.route("/reception/<string:access_key>/orders/<int:order_id>/approve", methods=["POST"])
def reception_kiosk_approve_order(access_key, order_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _reception_kiosk_url(access_key)
    return _approve_order_impl(order_id, next_url)


@bp.route("/reception/<string:access_key>/tables/<int:table_id>/clear-orders", methods=["POST"])
def reception_kiosk_clear_table_orders(access_key, table_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _reception_kiosk_url(access_key)
    return _clear_table_orders_impl(table_id, next_url)


@bp.route("/reception/<string:access_key>/tables/<int:table_id>/move-orders", methods=["POST"])
def reception_kiosk_move_table_orders(access_key, table_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _reception_kiosk_url(access_key)
    return _move_table_orders_impl(table_id, next_url)


@bp.route("/reception/<string:access_key>/orders/<int:order_id>/edit-items", methods=["POST"])
def reception_kiosk_edit_order_items(access_key, order_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _reception_kiosk_url(access_key)
    return _edit_order_items_impl(order_id, next_url)


@bp.route("/reception/<string:access_key>/orders/<int:order_id>/send-receipt-sms", methods=["POST"])
def reception_kiosk_send_order_receipt_sms(access_key, order_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return jsonify({"ok": False, "message": "Invalid reception kiosk access key."}), 403
    return _send_order_receipt_sms_impl(order_id)


@bp.route("/reception/<string:access_key>/orders/<int:order_id>/feedback", methods=["GET", "POST"])
def reception_kiosk_settlement_feedback(access_key, order_id):
    if not _has_valid_reception_kiosk_access(access_key):
        return Response("Invalid reception kiosk access key.", status=403)
    order = CafeOrder.query.options(
        joinedload(CafeOrder.table),
        joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
    ).get_or_404(order_id)
    return _render_feedback_form(order, source="offline", kiosk_mode=True, kiosk_access_key=access_key)


def _responsibility_candidate_users(menu_item: MenuItem | None) -> list[User]:
    station = (menu_item.prep_station if menu_item else "").strip().lower()
    production_roles = {"owner", "admin", "manager"}
    production_roles.update(
        {"barista"} if station == "barista" else {"chef", "staff"}
    )
    excluded_names = {"qr guest", "delivery guest"}
    users = [
        user
        for user in User.query.filter_by(active=True).order_by(User.full_name.asc()).all()
        if (user.full_name or "").strip().lower() not in excluded_names
        and production_roles.intersection(user.assigned_roles())
    ]
    preferred_role = "barista" if station == "barista" else "chef"
    users.sort(
        key=lambda user: (
            preferred_role not in user.assigned_roles(),
            user.full_name.lower(),
        )
    )
    return users


def _ticket_responsibility_summary(order_item: CafeOrderItem) -> dict:
    profile = OperationalItem.query.filter_by(menu_item_id=order_item.menu_item_id).first()
    base = named_responsibility_summary(
        profile,
        fallback_user=order_item.menu_item.chef if order_item.menu_item else None,
    )
    override = (
        order_item.responsibility_override
        if (order_item.responsibility_assignment_mode or "default") == "override"
        else None
    )
    return apply_daily_ownership_override(base, override)


def _parse_daily_ownership_allocations(menu_item: MenuItem):
    try:
        rows = json.loads(request.form.get("allocations_json") or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "The responsibility allocation could not be read."
    if not isinstance(rows, list) or not rows:
        return None, "Choose at least one responsible person."
    candidate_map = {
        user.id: user for user in _responsibility_candidate_users(menu_item)
    }
    allocations = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return None, "Each responsibility allocation must be a person and percentage."
        try:
            employee_id = int(row.get("employee_id"))
            percentage = round(float(row.get("percentage")), 2)
        except (TypeError, ValueError):
            return None, "Every selected person needs a valid percentage."
        if employee_id in seen or employee_id not in candidate_map:
            return None, "One or more selected employees are invalid or duplicated."
        if percentage <= 0 or percentage > 100:
            return None, "Every contribution must be greater than 0% and at most 100%."
        seen.add(employee_id)
        allocations.append((candidate_map[employee_id], percentage))
    if abs(sum(percentage for _, percentage in allocations) - 100) > 0.05:
        return None, "Selected contribution percentages must total exactly 100%."
    return allocations, ""


def _update_order_item_responsibility_impl(
    item_id: int,
    *,
    actor: User | None,
    created_via: str,
):
    order_item = CafeOrderItem.query.options(
        joinedload(CafeOrderItem.order),
        joinedload(CafeOrderItem.menu_item),
        joinedload(CafeOrderItem.responsibility_override)
        .joinedload(OperationalDailyOwnershipOverride.participants)
        .joinedload(OperationalDailyOwnershipParticipant.employee),
    ).get_or_404(item_id)
    service_date = _order_local_date(order_item.order)
    today_ist = datetime.now(IST_TZ).date()
    if service_date != today_ist:
        return jsonify({"ok": False, "message": "Only today's tickets can be reassigned from the display."}), 422
    if (order_item.order.status or "").strip().lower() not in {
        "pending_approval",
        "open",
        "preparing",
        "ready",
        "served",
    }:
        return jsonify({"ok": False, "message": "Only active order tickets can be reassigned."}), 422
    if (order_item.approval_status or "pending") == "rejected":
        return jsonify({"ok": False, "message": "Rejected items cannot be reassigned."}), 422

    action = (request.form.get("action") or "assign").strip().lower()
    if action == "restore":
        restore_default_daily_ownership(
            order_item,
            service_date,
            actor_id=actor.id if actor else None,
        )
        message = (
            f"{order_item.menu_item.name} restored to its default responsibility for this "
            "ticket and new orders today."
        )
    elif action == "assign":
        allocations, error = _parse_daily_ownership_allocations(order_item.menu_item)
        if error:
            return jsonify({"ok": False, "message": error}), 422
        reason = (request.form.get("reason") or "temporary_coverage").strip().lower()
        if reason not in DAILY_OWNERSHIP_REASON_LABELS:
            return jsonify({"ok": False, "message": "Choose a valid reassignment reason."}), 422
        override = set_daily_ownership_override(
            order_item,
            service_date,
            allocations,
            reason=reason,
            note=(request.form.get("note") or "").strip()[:500],
            actor_id=actor.id if actor else None,
            created_via=created_via,
        )
        names = ", ".join(row.employee.full_name for row in override.participants)
        message = (
            f"{order_item.menu_item.name} assigned to {names} for this ticket and new "
            "orders today."
        )
    else:
        return jsonify({"ok": False, "message": "Invalid responsibility action."}), 422

    db.session.commit()
    responsibility = _ticket_responsibility_summary(order_item)
    payload = _serialize_order(order_item.order)
    socketio.emit("order_updated", payload, namespace="/kitchen")
    return jsonify(
        {
            "ok": True,
            "message": message,
            "order_item_id": order_item.id,
            "responsibility": responsibility,
        }
    )


def _render_kitchen_display(
    station: str = "kitchen",
    kiosk_mode: bool = False,
    access_key: str = "",
    workstation_group=None,
):
    _ensure_workstations_seeded()
    workstation_options = _all_workstations()
    station_lookup = {ws.slug: ws for ws in workstation_options}
    fallback_station = workstation_options[0].slug if workstation_options else "kitchen"
    if workstation_group:
        member_workstations = [ws for ws in workstation_group.workstations if ws.active]
        station_slugs = {ws.slug for ws in member_workstations if ws.slug}
        if not station_slugs:
            return Response("This workstation group has no active member workstations.", status=422)
        station = f"group:{workstation_group.slug}"
        station_name = workstation_group.name
    else:
        station = (request.args.get("station") or station or fallback_station).strip().lower()
        if station not in station_lookup:
            station = fallback_station
        station_slugs = {station}
        station_name = station_lookup.get(station).name if station in station_lookup else _workstation_display_name(station)
    today_start, today_end = _current_ist_day_bounds()
    orders = (
        CafeOrder.query.join(CafeOrderItem, CafeOrderItem.order_id == CafeOrder.id)
        .join(MenuItem, MenuItem.id == CafeOrderItem.menu_item_id)
        .filter(
            CafeOrder.status.in_(["pending_approval", "open", "preparing", "ready", "served"]),
            CafeOrder.created_at >= today_start,
            CafeOrder.created_at <= today_end,
            MenuItem.prep_station.in_(station_slugs),
        )
        .options(
            joinedload(CafeOrder.table),
            joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item),
            joinedload(CafeOrder.order_items)
            .joinedload(CafeOrderItem.responsibility_override)
            .joinedload(OperationalDailyOwnershipOverride.participants)
            .joinedload(OperationalDailyOwnershipParticipant.employee),
        )
        .distinct()
        .order_by(CafeOrder.created_at.asc())
        .all()
    )
    recipes = (
        InventoryRecipe.query.join(MenuItem, MenuItem.id == InventoryRecipe.menu_item_id)
        .filter(InventoryRecipe.active.is_(True), MenuItem.prep_station.in_(station_slugs))
        .options(joinedload(InventoryRecipe.menu_item), joinedload(InventoryRecipe.ingredients).joinedload(InventoryRecipeItem.inventory_item))
        .all()
    )
    recipe_map = {recipe.menu_item_id: recipe for recipe in recipes}
    ticket_menu_items = {
        order_item.menu_item_id: order_item.menu_item
        for order in orders
        for order_item in order.order_items
        if order_item.menu_item
        and (order_item.menu_item.prep_station or "").strip().lower() in station_slugs
    }
    operational_profiles = (
        OperationalItem.query.filter(
            OperationalItem.menu_item_id.in_(list(ticket_menu_items))
        ).all()
        if ticket_menu_items
        else []
    )
    profile_by_menu_item_id = {
        profile.menu_item_id: profile for profile in operational_profiles if profile.menu_item_id
    }
    responsibility_map = {
        menu_item_id: named_responsibility_summary(
            profile_by_menu_item_id.get(menu_item_id),
            fallback_user=menu_item.chef,
        )
        for menu_item_id, menu_item in ticket_menu_items.items()
    }
    table_cards_map = {}
    prep_minutes = []
    status_changed = False
    for order in orders:
        previous_status = (order.status or "").strip().lower()
        derived_status = _refresh_order_status_from_items(order)
        if derived_status != previous_status:
            status_changed = True
        order_expected = 0
        created_local = _ist_from_utc_naive(order.created_at)
        elapsed_minutes = max(0, int(((datetime.now(IST_TZ) - created_local).total_seconds() // 60) if created_local else 0))
        prep_minutes.append(elapsed_minutes)
        table_key = f"table-{order.table_id or 0}"
        table_label = order.table.name if order.table else "-"
        card = table_cards_map.get(table_key)
        if not card:
            card = {
                "id": table_key,
                "table_id": order.table_id or 0,
                "table_name": table_label,
                "status": "open",
                "order_count": 0,
                "created_at": _format_ist(order.created_at, "%I:%M %p"),
                "created_at_iso": created_local.isoformat() if created_local else "",
                "expected_minutes": 0,
                "items": [],
                "order_refs": [],
            }
            table_cards_map[table_key] = card
        card["order_count"] += 1
        card["expected_minutes"] = max(int(card["expected_minutes"] or 0), order_expected)
        if created_local and (not card["created_at_iso"] or created_local.isoformat() < card["created_at_iso"]):
            card["created_at_iso"] = created_local.isoformat()
            card["created_at"] = _format_ist(order.created_at, "%I:%M %p")
        card["order_refs"].append(
            {
                "pickup_no": _format_pickup_number(order),
                "display_code": order.display_code or _format_internal_order_code(order),
                "created_at": _format_ist(order.created_at, "%I:%M:%S %p"),
            }
        )
        for oi in sorted(order.order_items, key=lambda row: (row.created_at or datetime.min, row.id or 0)):
            if not oi.menu_item or (oi.menu_item.prep_station or "").strip().lower() not in station_slugs:
                continue
            if (oi.approval_status or "pending") == "rejected":
                continue
            recipe = recipe_map.get(oi.menu_item_id)
            sop = _serialize_recipe_sop(recipe, oi.size_label)
            expected_minutes = int(sop.get("prep_time_minutes") or 0)
            if expected_minutes > 0:
                order_expected = max(order_expected, expected_minutes)
            card["items"].append(
                {
                    "id": oi.id,
                    "menu_item_id": oi.menu_item_id,
                    "name": oi.menu_item.name,
                    "qty": int(oi.quantity or 0),
                    "prep_station": (oi.menu_item.prep_station or "").strip().lower(),
                    "prep_station_name": station_lookup.get(
                        (oi.menu_item.prep_station or "").strip().lower()
                    ).name
                    if station_lookup.get((oi.menu_item.prep_station or "").strip().lower())
                    else _workstation_display_name((oi.menu_item.prep_station or "").strip().lower()),
                    "size_label": oi.size_label or "",
                    "is_parcel": bool(oi.is_parcel),
                    "approval_status": oi.approval_status or "pending",
                    "prep_status": _normalized_item_prep_status(oi),
                    "order_pickup_no": _format_pickup_number(order),
                    "order_display_code": order.display_code or _format_internal_order_code(order),
                    "ordered_at": _format_ist(order.created_at, "%I:%M:%S %p"),
                    "priority_sort": created_local.isoformat() if created_local else "",
                    "sop": sop,
                    "responsibility": apply_daily_ownership_override(
                        responsibility_map.get(oi.menu_item_id)
                        or named_responsibility_summary(
                            None, fallback_user=oi.menu_item.chef
                        ),
                        oi.responsibility_override
                        if (oi.responsibility_assignment_mode or "default")
                        == "override"
                        else None,
                    ),
                }
            )
        card["expected_minutes"] = max(int(card["expected_minutes"] or 0), order_expected)
        if order.status == "preparing":
            card["status"] = "preparing"
        elif order.status == "ready" and card["status"] not in ["preparing"]:
            card["status"] = "ready"
        elif order.status == "served" and card["status"] not in ["preparing", "ready"]:
            card["status"] = "served"
        elif order.status == "pending_approval" and card["status"] == "open":
            card["status"] = "pending_approval"
    if status_changed:
        db.session.commit()

    # Priority is calculated independently for every workstation. This is
    # deliberately done after table cards are assembled so a grouped kiosk
    # can show the first three items for each member workstation, rather than
    # letting one busy station consume the entire group's priority queue.
    items_by_station = {}
    for card in table_cards_map.values():
        for item in card["items"]:
            station_slug = item.get("prep_station") or "unassigned"
            items_by_station.setdefault(station_slug, []).append(item)
    for station_items in items_by_station.values():
        station_items.sort(
            key=lambda row: (
                row.get("prep_status") == "served",
                row.get("priority_sort") or "",
                int(row.get("id") or 0),
            )
        )
        active_items = [row for row in station_items if row.get("prep_status") != "served"]
        for rank, item in enumerate(active_items[:3], start=1):
            item["priority_rank"] = rank
            item["priority_class"] = f"priority-{rank}"
        for item in station_items[3:]:
            if not item.get("priority_rank"):
                item["priority_rank"] = 0
                item["priority_class"] = ""

    order_cards = []
    for card in table_cards_map.values():
        if not card["items"]:
            continue
        card["items"] = sorted(
            card["items"],
            key=lambda row: (
                row.get("priority_rank") or 99,
                row.get("prep_status") == "served",
                row.get("priority_sort") or "",
                int(row.get("id") or 0),
            ),
        )
        pending_approval = any((item.get("approval_status") or "pending") == "pending" for item in card["items"])
        approved_items = [item for item in card["items"] if (item.get("approval_status") or "pending") == "approved"]
        if approved_items:
            prep_states = [item.get("prep_status") or "pending" for item in approved_items]
            if all(state == "served" for state in prep_states):
                card["status"] = "served"
            elif any(state == "preparing" for state in prep_states):
                card["status"] = "preparing"
            elif any(state == "ready" for state in prep_states):
                card["status"] = "ready"
            elif pending_approval:
                card["status"] = "pending_approval"
            else:
                card["status"] = "open"
        else:
            card["status"] = "pending_approval" if pending_approval else "open"
        card["order_refs"] = sorted(card["order_refs"], key=lambda row: row["created_at"])
        order_cards.append(card)
    order_cards.sort(key=lambda row: row["created_at_iso"] or "")
    sop_library = [
        {
            "menu_item_id": recipe.menu_item_id,
            "name": recipe.menu_item.name if recipe.menu_item else "Menu Item",
            "prep_station": recipe.menu_item.prep_station if recipe.menu_item else next(iter(station_slugs), station),
            "sizes": _load_menu_item_size_variants(recipe.menu_item),
            "sop": _serialize_recipe_sop(recipe),
        }
        for recipe in sorted(recipes, key=lambda r: (r.menu_item.name.lower() if r.menu_item else ""))
    ]
    avg_ticket_minutes = round(sum(prep_minutes) / len(prep_minutes), 1) if prep_minutes else 0
    responsibility_candidates = {
        str(menu_item_id): [
            {
                "id": user.id,
                "name": user.full_name,
                "roles": user.display_roles(),
            }
            for user in _responsibility_candidate_users(menu_item)
        ]
        for menu_item_id, menu_item in ticket_menu_items.items()
    }
    return render_template(
        "cafe/kitchen_display.html",
        orders=orders,
        order_cards=order_cards,
        station=station,
        station_name=station_name,
        station_action_label=_station_action_label(station, station_name),
        workstation_options=workstation_options,
        workstation_group_options=_all_workstation_groups(),
        display_workstations=[
            {"slug": ws.slug, "name": ws.name}
            for ws in (workstation_group.workstations if workstation_group else [])
            if ws.active and ws.slug
        ],
        display_group_slug=workstation_group.slug if workstation_group else "",
        display_group_name=workstation_group.name if workstation_group else "",
        active_orders=len(order_cards),
        avg_ticket_minutes=avg_ticket_minutes,
        sop_library=sop_library,
        responsibility_candidates=responsibility_candidates,
        responsibility_reasons=[
            {"value": value, "label": label}
            for value, label in DAILY_OWNERSHIP_REASONS
        ],
        responsibility_can_edit=(
            kiosk_mode
            or user_has_any_role(
                getattr(g, "current_user", None),
                "admin",
                "manager",
                "staff",
                "barista",
                "chef",
            )
        ),
        kiosk_mode=kiosk_mode,
        kiosk_access_key=access_key,
        current_page_url=(
            _kiosk_display_url(access_key, group=workstation_group.slug)
            if kiosk_mode and access_key and workstation_group
            else _kiosk_display_url(access_key, station)
            if kiosk_mode and access_key
            else url_for("cafe.kitchen_display", group=workstation_group.slug)
            if workstation_group
            else url_for("cafe.kitchen_display", station=station)
        ),
        status_update_url_template=(
            url_for("cafe.kiosk_update_order_status", access_key=access_key, order_id=0)
            if kiosk_mode and access_key
            else url_for("cafe.update_order_status", order_id=0)
        ),
        item_status_update_url_template=(
            url_for("cafe.kiosk_update_order_item_status", access_key=access_key, item_id=0)
            if kiosk_mode and access_key
            else url_for("cafe.update_order_item_status", item_id=0)
        ),
        responsibility_update_url_template=(
            url_for(
                "cafe.kiosk_update_order_item_responsibility",
                access_key=access_key,
                item_id=0,
            )
            if kiosk_mode and access_key
            else url_for("cafe.update_order_item_responsibility", item_id=0)
        ),
        hide_staff_nav=kiosk_mode,
    )


@bp.route("/kitchen")
@login_required
def kitchen_display():
    group_slug = (request.args.get("group") or "").strip().lower()
    if group_slug:
        group = WorkstationGroup.query.filter_by(slug=group_slug, active=True).first_or_404()
        return _render_kitchen_display(workstation_group=group, kiosk_mode=False)
    return _render_kitchen_display("kitchen", kiosk_mode=False)


@bp.route("/display/<string:access_key>/group/<string:group_slug>")
def kiosk_group_display(access_key, group_slug):
    if not _has_valid_kiosk_access(access_key):
        return Response("Invalid kiosk access key.", status=403)
    group = WorkstationGroup.query.filter_by(slug=group_slug.strip().lower(), active=True).first_or_404()
    return _render_kitchen_display(workstation_group=group, kiosk_mode=True, access_key=access_key)


@bp.route("/display/<string:access_key>")
@bp.route("/display/<string:access_key>/<string:station>")
def kiosk_display(access_key, station="kitchen"):
    if not _has_valid_kiosk_access(access_key):
        return Response("Invalid kiosk access key.", status=403)
    return _render_kitchen_display(station=station, kiosk_mode=True, access_key=access_key)


@bp.route("/order-items/<int:item_id>/responsibility", methods=["POST"])
@roles_required("admin", "manager", "staff", "barista", "chef")
def update_order_item_responsibility(item_id):
    return _update_order_item_responsibility_impl(
        item_id,
        actor=g.current_user,
        created_via="staff_display",
    )


@bp.route(
    "/display/<string:access_key>/order-items/<int:item_id>/responsibility",
    methods=["POST"],
)
def kiosk_update_order_item_responsibility(access_key, item_id):
    if not _has_valid_kiosk_access(access_key):
        return jsonify({"ok": False, "message": "Invalid kiosk access key."}), 403
    return _update_order_item_responsibility_impl(
        item_id,
        actor=None,
        created_via="kiosk_display",
    )


@bp.route("/barista")
@login_required
def barista_display():
    return redirect(url_for("cafe.kitchen_display", station="barista"))


@bp.route("/orders/<int:order_id>/status", methods=["POST"])
@roles_required("admin", "manager", "staff", "server", "barista", "chef", "cashier")
def update_order_status(order_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _update_order_status_impl(order_id, next_url)


def _update_order_status_impl(order_id: int, next_url: str = ""):
    order = CafeOrder.query.get_or_404(order_id)
    new_status = request.form["status"]
    if order.partner_data and (new_status == "paid" or order.status in ("paid", "pending_approval")):
        return Response("Use the cashier approval and settlement workflow.", 409)
    if new_status == 'cancelled' or order.status == 'cancelled':
        flash('Use Cashier Desk > Edit Order to cancel items with a reason and kitchen notification. Cancelled orders cannot be reopened.', 'error')
        return redirect(next_url or url_for('cafe.kitchen_display'))
    if new_status not in ["open", "preparing", "ready", "served", "cancelled", "paid"]:
        flash("Invalid status.", "error")
        return redirect(next_url or url_for("cafe.kitchen_display"))
    if new_status in ["open", "preparing", "ready", "served"]:
        for item in order.order_items:
            if (item.approval_status or "pending") == "approved":
                item.prep_status = "pending" if new_status == "open" else new_status
    order.status = new_status
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit("order_updated", payload, namespace="/kitchen")
    socketio.emit("order_updated", payload, namespace="/table")
    flash("Order status updated.", "success")
    return redirect(next_url or url_for("cafe.kitchen_display"))


@bp.route("/display/<string:access_key>/orders/<int:order_id>/status", methods=["POST"])
def kiosk_update_order_status(access_key, order_id):
    if not _has_valid_kiosk_access(access_key):
        return Response("Invalid kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _kiosk_display_url(access_key)
    return _update_order_status_impl(order_id, next_url)


@bp.route("/order-items/<int:item_id>/status", methods=["POST"])
@roles_required("admin", "manager", "staff", "server", "barista", "chef", "cashier")
def update_order_item_status(item_id):
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip()
    return _update_order_item_status_impl(item_id, next_url)


def _update_order_item_status_impl(item_id: int, next_url: str = ""):
    item = CafeOrderItem.query.options(joinedload(CafeOrderItem.order).joinedload(CafeOrder.order_items)).get_or_404(item_id)
    order = item.order
    if order.partner_data and order.status in ("paid", "cancelled"):
        return Response("This delivery is closed.", 409)
    new_status = (request.form.get("status") or "").strip().lower()
    if new_status not in ITEM_PREP_STATUSES:
        flash("Invalid item status.", "error")
        return redirect(next_url or url_for("cafe.kitchen_display"))
    if (item.approval_status or "pending") != "approved":
        flash("Only approved items can be updated from the display.", "error")
        return redirect(next_url or url_for("cafe.kitchen_display"))
    item.prep_status = new_status
    _refresh_order_status_from_items(order)
    db.session.commit()
    payload = _serialize_order(order)
    socketio.emit("order_updated", payload, namespace="/kitchen")
    socketio.emit("order_updated", payload, namespace="/table")
    flash("Item status updated.", "success")
    return redirect(next_url or url_for("cafe.kitchen_display"))


@bp.route("/display/<string:access_key>/order-items/<int:item_id>/status", methods=["POST"])
def kiosk_update_order_item_status(access_key, item_id):
    if not _has_valid_kiosk_access(access_key):
        return Response("Invalid kiosk access key.", status=403)
    next_url = request.form.get("next", "").strip() or request.args.get("next", "").strip() or _kiosk_display_url(access_key)
    return _update_order_item_status_impl(item_id, next_url)


INVENTORY_SETTINGS_DEFAULTS = {
    "stock_tolerance_percent": 15,
    "variance_warning_percent": 20,
    "default_area": "cafe",
    "default_unit": "pcs",
    "audit_page_size": 300,
}

INVENTORY_ITEM_TYPE_OPTIONS = (
    ("perishable", "Perishable"),
    ("non_perishable", "Non-perishable"),
)

INVENTORY_CATEGORY_ICON_OPTIONS = (
    ("package", "Package", "📦"),
    ("leaf", "Fresh produce", "🌿"),
    ("milk", "Dairy", "🥛"),
    ("cup-soda", "Beverages", "🥤"),
    ("coffee", "Coffee", "☕"),
    ("cake-slice", "Bakery", "🍰"),
    ("wheat", "Grains", "🌾"),
    ("apple", "Fruit", "🍎"),
    ("fish", "Seafood", "🐟"),
    ("meat", "Meat", "🥩"),
    ("snowflake", "Frozen", "❄️"),
    ("droplets", "Water", "💧"),
    ("utensils", "Kitchen", "🍴"),
    ("sparkles", "Cleaning", "✨"),
    ("box", "Storage", "🗃️"),
    ("bolt", "Utility", "⚡"),
    ("flame", "Fuel", "🔥"),
    ("cog", "Equipment", "⚙️"),
    ("armchair", "Interior", "🪑"),
    ("bottle-wine", "Bottles", "🍾"),
)

INVENTORY_CATEGORY_COLOR_OPTIONS = (
    ("#6cab7a", "Leaf green"),
    ("#8b5e3c", "Coffee brown"),
    ("#6ea8fe", "Dairy blue"),
    ("#d49a89", "Bakery rose"),
    ("#b08968", "Grocery tan"),
    ("#d6a75b", "Utility gold"),
    ("#9aa6b2", "Cleaning grey"),
    ("#a17755", "Kitchen bronze"),
    ("#de7c4a", "Fuel orange"),
    ("#6aa9c8", "Water blue"),
    ("#7c7f8a", "Equipment slate"),
    ("#b2a39b", "Interior taupe"),
)


def _normalize_inventory_item_type(raw_value: str | None, default: str = "non_perishable") -> str:
    value = (raw_value or "").strip().lower().replace("-", "_")
    return value if value in {key for key, _ in INVENTORY_ITEM_TYPE_OPTIONS} else default


def _inventory_item_category_name(item: InventoryItem) -> str | None:
    """Hide legacy perishability labels now represented by item_type."""
    value = (item.category_name or "").strip()
    if value.lower() in {"perishable", "non-perishable"}:
        return None
    return value or None


def _normalize_inventory_category_icon(raw_value: str | None) -> str:
    value = (raw_value or "").strip().lower()
    allowed = {key for key, _, _ in INVENTORY_CATEGORY_ICON_OPTIONS}
    return value if value in allowed else "package"


def _normalize_inventory_category_color(raw_value: str | None) -> str:
    value = (raw_value or "").strip().lower()
    return value if re.fullmatch(r"#[0-9a-f]{6}", value) else "#6cab7a"


def _inventory_settings() -> dict:
    """Return validated Inventory OS preferences from the deployment config."""
    cfg = load_deployment_config(current_app.instance_path)
    stock_tolerance_percent = max(
        0,
        min(
            50,
            _safe_int(
                cfg.get("INVENTORY_STOCK_TOLERANCE_PERCENT"),
                INVENTORY_SETTINGS_DEFAULTS["stock_tolerance_percent"],
            ),
        ),
    )
    variance_warning_percent = max(
        0,
        min(500, _safe_int(cfg.get("INVENTORY_VARIANCE_WARNING_PERCENT"), 20)),
    )
    audit_page_size = max(
        50,
        min(1000, _safe_int(cfg.get("INVENTORY_AUDIT_PAGE_SIZE"), 300)),
    )
    default_area = _normalize_inventory_area(
        cfg.get("INVENTORY_DEFAULT_AREA"),
        INVENTORY_SETTINGS_DEFAULTS["default_area"],
    )
    default_unit = (cfg.get("INVENTORY_DEFAULT_UNIT") or "pcs").strip()[:30] or "pcs"
    return {
        "stock_tolerance_percent": stock_tolerance_percent,
        "lower_stock_factor": 1 - stock_tolerance_percent / 100,
        "upper_stock_factor": 1 + stock_tolerance_percent / 100,
        # Compatibility keys for older callers and bookmarked templates.
        "overstock_percent": 100 + stock_tolerance_percent,
        "overstock_factor": 1 + stock_tolerance_percent / 100,
        "variance_warning_percent": variance_warning_percent,
        "default_area": default_area,
        "default_unit": default_unit,
        "audit_page_size": audit_page_size,
    }


def _inventory_item_status(item: InventoryItem, settings: dict | None = None):
    settings = settings or _inventory_settings()
    return stock_band(
        item.current_amount,
        item.required_amount,
        settings.get("stock_tolerance_percent", 15),
    )["status"]


def _inventory_date(raw_value: str | None, default: date | None = None) -> date:
    """Parse an inventory form/query date consistently and safely."""
    fallback = default or date.today()
    value = (raw_value or "").strip()
    if not value:
        return fallback
    try:
        return date.fromisoformat(value)
    except ValueError:
        return fallback


def _optional_inventory_date(raw_value: str | None) -> date | None:
    value = (raw_value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _normalize_inventory_workstation_slug(raw_value: str | None) -> str:
    """Return a valid workstation slug or the shared unassigned bucket."""
    slug = (raw_value or "").strip().lower() or "unassigned"
    if slug == "unassigned":
        return slug
    return slug if slug in _workstation_slug_set(include_inactive=True) else "unassigned"


def _next_inventory_item_code() -> str:
    """Return the next stable human-readable inventory code."""
    used_codes = {
        (value or "").strip().upper()
        for (value,) in InventoryItem.query.with_entities(InventoryItem.item_code).all()
        if (value or "").strip()
    }
    highest = 0
    for code in used_codes:
        prefix, separator, number = code.partition("-")
        if prefix == "INV" and separator and number.isdigit():
            highest = max(highest, int(number))
    next_number = highest + 1
    candidate = f"INV-{next_number:05d}"
    while candidate in used_codes:
        next_number += 1
        candidate = f"INV-{next_number:05d}"
    return candidate


def _ensure_inventory_item_codes() -> None:
    missing_items = InventoryItem.query.filter(
        db.or_(InventoryItem.item_code.is_(None), db.func.trim(InventoryItem.item_code) == "")
    ).order_by(InventoryItem.id.asc()).all()
    if not missing_items:
        return
    for item in missing_items:
        item.item_code = _next_inventory_item_code()
    db.session.commit()


def _ensure_inventory_item_categories() -> None:
    """Keep every category already used by an item manageable without rewriting data."""
    used_names = {
        (value or "").strip()
        for (value,) in InventoryItem.query.with_entities(InventoryItem.category_name).all()
        if (value or "").strip()
    }
    existing_names = {
        (value or "").strip().lower()
        for (value,) in InventoryCategory.query.with_entities(InventoryCategory.name).all()
        if (value or "").strip()
    }
    missing_names = sorted(
        (name for name in used_names if name.lower() not in existing_names),
        key=str.lower,
    )
    if not missing_names:
        return
    for name in missing_names:
        db.session.add(
            InventoryCategory(
                name=name,
                icon="box",
                color="#8a735f",
                active=True,
            )
        )
    db.session.commit()


def _record_inventory_movement(
    item: InventoryItem,
    *,
    before: float,
    after: float,
    movement_type: str,
    reason: str | None = None,
    reference_type: str | None = None,
    reference_id: int | None = None,
    workstation_slug: str | None = None,
    storage_location: str | None = None,
) -> InventoryMovement | None:
    """Record the actual stock delta after an operation has been applied."""
    before = round(float(before or 0), 3)
    after = round(float(after or 0), 3)
    delta = round(after - before, 3)
    if delta == 0:
        return None
    row = InventoryMovement(
        item_id=item.id,
        movement_type=(movement_type or "adjustment").strip().lower(),
        quantity_delta=delta,
        quantity_before=before,
        quantity_after=after,
        unit=item.unit or "pcs",
        workstation_slug=(workstation_slug or item.area or "cafe").strip().lower() or None,
        storage_location=(storage_location if storage_location is not None else item.storage_location) or None,
        reference_type=reference_type,
        reference_id=reference_id,
        reason=(reason or "").strip() or None,
        created_by_user_id=g.current_user.id if getattr(g, "current_user", None) else None,
    )
    db.session.add(row)
    return row


def _inventory_stock_band(item: InventoryItem, settings: dict | None = None) -> dict:
    settings = settings or _inventory_settings()
    return stock_band(
        item.current_amount,
        item.required_amount,
        settings.get("stock_tolerance_percent", 15),
    )


def _inventory_day_utc_bounds(target_date: date) -> tuple[datetime, datetime]:
    start = _utc_naive_from_ist(datetime.combine(target_date, time.min))
    end = _utc_naive_from_ist(
        datetime.combine(target_date + timedelta(days=1), time.min)
    )
    return start, end


def _inventory_expected_consumption_map(
    target_date: date,
) -> tuple[dict[int, float], dict[int, list[str]]]:
    """Return recipe-derived consumption from paid sales for one IST date."""
    start_utc, end_utc = _inventory_day_utc_bounds(target_date)
    order_items = (
        CafeOrderItem.query.options(
            joinedload(CafeOrderItem.menu_item)
            .joinedload(MenuItem.inventory_recipe)
            .joinedload(InventoryRecipe.ingredients)
            .joinedload(InventoryRecipeItem.inventory_item)
        )
        .join(CafeOrder, CafeOrder.id == CafeOrderItem.order_id)
        .filter(
            CafeOrder.status == "paid",
            db.func.coalesce(CafeOrder.paid_at, CafeOrder.created_at) >= start_utc,
            db.func.coalesce(CafeOrder.paid_at, CafeOrder.created_at) < end_utc,
        )
        .all()
    )
    expected: dict[int, float] = {}
    warnings: dict[int, list[str]] = {}
    for order_item in order_items:
        if (order_item.approval_status or "pending") == "rejected":
            continue
        recipe = order_item.menu_item.inventory_recipe if order_item.menu_item else None
        if not recipe or not recipe.active:
            continue
        sold_quantity = max(0, int(order_item.quantity or 0))
        for ingredient in recipe.ingredients:
            inventory_item = ingredient.inventory_item
            if not inventory_item or float(ingredient.qty_per_menu or 0) <= 0:
                continue
            recipe_quantity = float(ingredient.qty_per_menu or 0) * sold_quantity
            converted = convert_quantity(
                recipe_quantity,
                ingredient.unit,
                inventory_item.unit,
            )
            if converted is None:
                warnings.setdefault(inventory_item.id, []).append(
                    f"Cannot convert SOP unit {ingredient.unit or '-'} to {inventory_item.unit or '-'}"
                )
                continue
            expected[inventory_item.id] = round(
                expected.get(inventory_item.id, 0.0) + converted,
                3,
            )
    return expected, warnings


def _inventory_closing_activity_maps(
    target_date: date,
) -> tuple[dict[int, float], dict[int, float], dict[int, float]]:
    """Return inbound, explicit wastage, and first observed opening balances."""
    inbound: dict[int, float] = {}
    purchase_lines = (
        InventoryPurchaseLine.query.join(
            InventoryPurchase,
            InventoryPurchase.id == InventoryPurchaseLine.purchase_id,
        )
        .filter(InventoryPurchase.purchase_date == target_date)
        .all()
    )
    for line in purchase_lines:
        inbound[line.item_id] = round(
            inbound.get(line.item_id, 0.0) + max(0.0, float(line.quantity or 0)),
            3,
        )

    start_utc, end_utc = _inventory_day_utc_bounds(target_date)
    day_movements = InventoryMovement.query.filter(
        InventoryMovement.created_at >= start_utc,
        InventoryMovement.created_at < end_utc,
        InventoryMovement.movement_type != "count",
    ).order_by(InventoryMovement.created_at.asc(), InventoryMovement.id.asc()).all()
    opening_hints: dict[int, float] = {}
    for movement in day_movements:
        opening_hints.setdefault(movement.item_id, float(movement.quantity_before or 0))
        if movement.quantity_delta <= 0 or movement.movement_type == "purchase":
            continue
        inbound[movement.item_id] = round(
            inbound.get(movement.item_id, 0.0)
            + float(movement.quantity_delta or 0),
            3,
        )

    explicit_wastage: dict[int, float] = {}
    for row in InventoryWastage.query.filter_by(wastage_date=target_date).all():
        explicit_wastage[row.item_id] = round(
            explicit_wastage.get(row.item_id, 0.0)
            + max(0.0, float(row.quantity or 0)),
            3,
        )
    return inbound, explicit_wastage, opening_hints


def _sync_closing_purchase_recommendations(
    closing_rows: list[InventoryDailyClosing],
    target_date: date,
    actor_id: int | None,
) -> dict:
    """Refresh the open auto-restock list from one saved physical closing."""
    current_auto_rows = (
        InventoryToPurchase.query.filter_by(
            active=True,
            status="open",
            source_type="daily_closing",
        )
        .order_by(InventoryToPurchase.id.asc())
        .all()
    )
    by_item = {row.inventory_item_id: row for row in current_auto_rows if row.inventory_item_id}
    evaluated_ids = {row.item_id for row in closing_rows}
    deficit_ids: set[int] = set()
    created = 0
    updated = 0
    total_quantity = 0.0

    category_by_name = {
        row.name.strip().lower(): row.id
        for row in InventoryCategory.query.all()
        if (row.name or "").strip()
    }
    for closing in closing_rows:
        suggested_quantity = round(
            max(0.0, float(closing.suggested_purchase_amount or 0)),
            3,
        )
        if closing.stock_status != "deficit" or suggested_quantity <= 0 or not closing.item:
            continue
        item = closing.item
        manual_requested = (
            db.session.query(
                db.func.coalesce(db.func.sum(InventoryToPurchase.quantity_amount), 0.0)
            )
            .filter(
                InventoryToPurchase.active.is_(True),
                InventoryToPurchase.status == "open",
                InventoryToPurchase.inventory_item_id == item.id,
                db.or_(
                    InventoryToPurchase.source_type.is_(None),
                    InventoryToPurchase.source_type != "daily_closing",
                ),
            )
            .scalar()
            or 0.0
        )
        quantity = round(max(0.0, suggested_quantity - float(manual_requested)), 3)
        if quantity <= 0:
            continue
        deficit_ids.add(item.id)
        total_quantity = round(total_quantity + quantity, 3)
        note = (
            f"Auto-restock from {target_date.isoformat()} closing; "
            f"counted {float(closing.closing_stock or 0):g}, "
            f"adequate target {float(item.required_amount or 0):g}."
        )
        row = by_item.get(item.id)
        if row:
            row.item_name = item.name
            row.workstation_slug = _normalize_inventory_workstation_slug(item.area)
            row.quantity_amount = quantity
            row.quantity_unit = item.unit or "pcs"
            row.source_date = target_date
            row.note = note[:255]
            updated += 1
            continue
        row = InventoryToPurchase(
            item_name=item.name,
            inventory_item_id=item.id,
            workstation_slug=_normalize_inventory_workstation_slug(item.area),
            quantity_amount=quantity,
            quantity_unit=item.unit or "pcs",
            category_id=category_by_name.get((item.category_name or "").strip().lower()),
            note=note[:255],
            status="open",
            active=True,
            source_type="daily_closing",
            source_date=target_date,
            created_by_user_id=actor_id,
        )
        db.session.add(row)
        created += 1

    resolved = 0
    now_utc = datetime.utcnow()
    for row in current_auto_rows:
        if row.inventory_item_id in evaluated_ids and row.inventory_item_id not in deficit_ids:
            row.active = False
            row.status = "resolved"
            row.closed_at = now_utc
            row.closed_by_user_id = actor_id
            resolved += 1
    return {
        "created": created,
        "updated": updated,
        "resolved": resolved,
        "quantity": total_quantity,
    }


def _inventory_filtered_items(
    items,
    search_text: str,
    area_filter: str,
    category_filter: str,
    type_filter: str,
    status_filter: str,
    settings: dict | None = None,
):
    filtered = []
    settings = settings or _inventory_settings()
    q = search_text.strip().lower()
    for item in items:
        status_key = _inventory_item_status(item, settings)
        if q:
            hay = " ".join(
                [
                    item.name or "",
                    item.item_code or "",
                    item.category_name or "",
                    item.item_type or "",
                    item.subcategory_name or "",
                    item.storage_location or "",
                    item.selling_relation or "",
                ]
            ).lower()
            if q not in hay:
                continue
        if area_filter != "all" and (item.area or "").lower() != area_filter:
            continue
        if category_filter != "all" and (item.category_name or "").strip().lower() != category_filter:
            continue
        if type_filter != "all" and _normalize_inventory_item_type(item.item_type) != type_filter:
            continue
        if status_filter != "all" and status_key != status_filter:
            continue
        filtered.append(item)
    return filtered


def _inventory_period_bounds(period_key: str, today: date | None = None) -> tuple[date, date]:
    today = today or date.today()
    period = (period_key or "today").strip().lower()
    if period == "yesterday":
        target = today - timedelta(days=1)
        return target, target
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, today
    if period == "last_week":
        end = today - timedelta(days=today.weekday() + 1)
        start = end - timedelta(days=6)
        return start, end
    if period == "month":
        start = today.replace(day=1)
        return start, today
    if period == "last_month":
        this_month_start = today.replace(day=1)
        end = this_month_start - timedelta(days=1)
        start = end.replace(day=1)
        return start, end
    if period == "quarter":
        quarter_start_month = ((today.month - 1) // 3) * 3 + 1
        start = date(today.year, quarter_start_month, 1)
        return start, today
    if period == "last_quarter":
        quarter_start_month = ((today.month - 1) // 3) * 3 + 1
        this_quarter_start = date(today.year, quarter_start_month, 1)
        prev_quarter_end = this_quarter_start - timedelta(days=1)
        prev_quarter_start_month = ((prev_quarter_end.month - 1) // 3) * 3 + 1
        start = date(prev_quarter_end.year, prev_quarter_start_month, 1)
        return start, prev_quarter_end
    if period == "year":
        start = date(today.year, 1, 1)
        return start, today
    return today, today


def _normalize_inventory_section(raw_value: str | None) -> str:
    """Map legacy Inventory OS links to the consolidated information architecture."""
    requested = (raw_value or "dashboard").strip().lower()
    section = {
        "items": "items_stock",
        "stock_levels": "items_stock",
        "categories": "items_stock",
        "analytics": "dashboard",
        "movements": "audit",
    }.get(requested, requested)
    allowed = {
        "dashboard",
        "items_stock",
        "purchases",
        "vendors",
        "daily_closing",
        "wastage",
        "reusable_assets",
        "audit",
        "settings",
    }
    return section if section in allowed else "dashboard"


def _inventory_period_options() -> list[tuple[str, str]]:
    return [
        ("today", "Today"),
        ("yesterday", "Yesterday"),
        ("week", "This Week"),
        ("last_week", "Last Week"),
        ("month", "This Month"),
        ("last_month", "Last Month"),
        ("quarter", "This Quarter"),
        ("last_quarter", "Last Quarter"),
        ("year", "This Year"),
    ]


def _purchase_todo_payload(row: InventoryToPurchase) -> dict:
    quantity_unit = row.quantity_unit or (
        row.inventory_item.unit if row.inventory_item else ""
    )
    quantity_display = (
        f"{float(row.quantity_amount):g} {quantity_unit}".strip()
        if row.quantity_amount is not None
        else (row.quantity_note or "")
    )
    return {
        "id": row.id,
        "item_name": row.item_name,
        "category_name": row.category.name if row.category else "",
        "quantity_note": row.quantity_note or "",
        "inventory_item_id": row.inventory_item_id,
        "workstation_slug": row.workstation_slug or "unassigned",
        "workstation_name": _workstation_display_name(row.workstation_slug),
        "quantity_amount": (
            float(row.quantity_amount) if row.quantity_amount is not None else None
        ),
        "quantity_unit": quantity_unit,
        "purchase_price": (
            float(row.inventory_item.purchase_price or 0) if row.inventory_item else 0.0
        ),
        "quantity_display": quantity_display,
        "note": row.note or "",
        "source_type": row.source_type or "manual",
        "source_date": row.source_date.isoformat() if row.source_date else "",
        "is_automatic": row.source_type == "daily_closing",
        "status": row.status,
        "status_label": (row.status or "open").replace("_", " ").title(),
        "created_by_name": row.created_by.full_name if row.created_by else "-",
        "created_at_ist": _format_ist(row.created_at, "%d %b %Y, %I:%M %p"),
        "completed_by_name": row.completed_by.full_name if row.completed_by else "",
        "completed_at_ist": (
            _format_ist(row.completed_at, "%d %b %Y, %I:%M %p")
            if row.completed_at
            else ""
        ),
        "closed_by_name": row.closed_by.full_name if row.closed_by else "-",
        "closed_at_ist": (
            _format_ist(row.closed_at, "%d %b %Y, %I:%M %p")
            if row.closed_at
            else "-"
        ),
    }


def _purchase_todo_payloads(*, include_history: bool = True):
    base_query = InventoryToPurchase.query.options(
        joinedload(InventoryToPurchase.category),
        joinedload(InventoryToPurchase.inventory_item),
        joinedload(InventoryToPurchase.created_by),
        joinedload(InventoryToPurchase.completed_by),
        joinedload(InventoryToPurchase.closed_by),
    )
    active_rows = (
        base_query
        .filter_by(active=True)
        .order_by(
            db.case((InventoryToPurchase.status == "purchased", 1), else_=0).asc(),
            InventoryToPurchase.created_at.asc(),
        )
        .all()
    )
    active_payload = [_purchase_todo_payload(row) for row in active_rows]
    if not include_history:
        return active_payload, []
    history_rows = (
        base_query
        .filter_by(active=False)
        .order_by(InventoryToPurchase.closed_at.desc(), InventoryToPurchase.updated_at.desc())
        .limit(30)
        .all()
    )
    return active_payload, [_purchase_todo_payload(row) for row in history_rows]


def _purchase_request_summaries(active_rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Build the aggregate and workstation views from the canonical active payload."""
    accumulated = {}
    workstation_map = {}
    for row in active_rows:
        if row["status"] == "purchased" or row.get("quantity_amount") is None:
            continue
        item_key = row.get("inventory_item_id") or row["item_name"].strip().lower()
        unit = row.get("quantity_unit") or "unit"
        item_data = accumulated.setdefault(
            item_key,
            {
                "item_name": row["item_name"],
                "unit": unit,
                "quantity": 0.0,
                "estimated_cost": 0.0,
                "workstations": set(),
            },
        )
        item_data["quantity"] = round(
            item_data["quantity"] + float(row["quantity_amount"] or 0), 3
        )
        item_data["estimated_cost"] = round(
            item_data["estimated_cost"]
            + float(row["quantity_amount"] or 0)
            * float(row.get("purchase_price") or 0),
            2,
        )
        item_data["workstations"].add(row["workstation_name"])
        station_data = workstation_map.setdefault(
            row["workstation_slug"],
            {"label": row["workstation_name"], "items": {}},
        )
        station_item = station_data["items"].setdefault(
            item_key,
            {"item_name": row["item_name"], "unit": unit, "quantity": 0.0},
        )
        station_item["quantity"] = round(
            station_item["quantity"] + float(row["quantity_amount"] or 0), 3
        )

    accumulated_rows = [
        {**data, "workstations": ", ".join(sorted(data["workstations"]))}
        for data in accumulated.values()
    ]
    accumulated_rows.sort(key=lambda row: row["item_name"].lower())
    by_workstation = [
        {
            "label": station_data["label"],
            "items": sorted(
                station_data["items"].values(),
                key=lambda row: row["item_name"].lower(),
            ),
        }
        for station_data in workstation_map.values()
    ]
    by_workstation.sort(key=lambda row: row["label"].lower())
    return accumulated_rows, by_workstation


def _toggle_purchase_todo(row: InventoryToPurchase, actor_id: int | None) -> None:
    if row.status == "purchased":
        row.status = "open"
        row.completed_at = None
        row.completed_by_user_id = None
        return
    row.status = "purchased"
    row.completed_at = datetime.utcnow()
    row.completed_by_user_id = actor_id


def _apply_logged_purchase_to_todos(
    inventory_item_id: int,
    purchased_quantity: float,
    actor_id: int | None,
) -> dict:
    """Complete or reduce open requests using the quantity actually purchased."""
    remaining = max(0.0, float(purchased_quantity or 0))
    completed = 0
    partially_filled = 0
    rows = (
        InventoryToPurchase.query.filter_by(
            active=True,
            status="open",
            inventory_item_id=inventory_item_id,
        )
        .order_by(InventoryToPurchase.created_at.asc(), InventoryToPurchase.id.asc())
        .all()
    )
    for row in rows:
        if remaining <= 0:
            break
        requested = max(0.0, float(row.quantity_amount or 0))
        if requested <= 0:
            continue
        if remaining + 1e-9 >= requested:
            remaining = round(remaining - requested, 3)
            _toggle_purchase_todo(row, actor_id)
            completed += 1
            continue
        row.quantity_amount = round(requested - remaining, 3)
        row.note = "; ".join(
            filter(None, [row.note, f"Partially filled; {remaining:g} received"])
        )[:255]
        remaining = 0.0
        partially_filled += 1
    return {"completed": completed, "partial": partially_filled}


def _remove_purchase_todo(row: InventoryToPurchase, actor_id: int | None) -> None:
    row.active = False
    row.status = "removed"
    row.closed_at = datetime.utcnow()
    row.closed_by_user_id = actor_id


def _clear_purchase_todos(actor_id: int | None) -> int:
    active_rows = InventoryToPurchase.query.filter_by(active=True).all()
    now_utc = datetime.utcnow()
    for row in active_rows:
        row.active = False
        if row.status not in {"purchased", "removed"}:
            row.status = "cleared"
        row.closed_at = now_utc
        row.closed_by_user_id = actor_id
    return len(active_rows)


def _dedupe_active_purchase_todos():
    rows = (
        InventoryToPurchase.query.filter_by(active=True)
        .order_by(InventoryToPurchase.created_at.asc(), InventoryToPurchase.id.asc())
        .all()
    )
    seen: dict[tuple[str, str, str, str], InventoryToPurchase] = {}
    changed = False
    for row in rows:
        key = (
            str(row.inventory_item_id or (row.item_name or "").strip().lower()),
            (row.workstation_slug or "unassigned").strip().lower(),
            (row.quantity_unit or row.quantity_note or "").strip().lower(),
            (row.source_type or "manual").strip().lower(),
        )
        if not key[0]:
            continue
        if key in seen:
            kept = seen[key]
            if row.quantity_amount is not None:
                if row.source_type == "daily_closing":
                    kept.quantity_amount = max(
                        float(kept.quantity_amount or 0),
                        float(row.quantity_amount or 0),
                    )
                else:
                    kept.quantity_amount = round(
                        float(kept.quantity_amount or 0)
                        + float(row.quantity_amount or 0),
                        3,
                    )
            if row.note and row.note not in (kept.note or ""):
                kept.note = "; ".join(filter(None, [kept.note, row.note]))[:255]
            row.active = False
            row.status = "removed"
            row.closed_at = row.closed_at or datetime.utcnow()
            changed = True
            continue
        seen[key] = row
    if changed:
        db.session.commit()


@bp.route("/to-purchase", methods=["GET", "POST"])
@roles_required("owner", "admin", "manager", "accountant", "cashier", "staff", "server", "barista", "chef", "inventory_manager", "cleaner", "librarian", "delivery_partner")
def to_purchase():
    if request.method == "POST":
        action = (request.form.get("action") or "add_batch_to_purchase").strip().lower()
        actor_id = g.current_user.id if g.current_user else None

        if action == "add_batch_to_purchase":
            item_ids = request.form.getlist("inventory_item_id[]")
            item_names = request.form.getlist("item_name[]")
            quantities = request.form.getlist("quantity_amount[]")
            quantity_notes = request.form.getlist("quantity_note[]")
            units = request.form.getlist("quantity_unit[]")
            workstations = request.form.getlist("workstation_slug[]")
            notes = request.form.getlist("note[]")
            added = 0
            for idx, raw_id in enumerate(item_ids):
                item = InventoryItem.query.get(_safe_int(raw_id, 0)) if raw_id else None
                item_name = item.name if item else ((item_names[idx] if idx < len(item_names) else "") or "").strip()
                raw_quantity = (quantities[idx] if idx < len(quantities) else "").strip()
                quantity_note = (quantity_notes[idx] if idx < len(quantity_notes) else "").strip()
                workstation_slug = _normalize_inventory_workstation_slug(
                    workstations[idx] if idx < len(workstations) else ""
                )
                quantity_unit = (units[idx] if idx < len(units) else "").strip() or (item.unit if item else "pcs")
                quantity_amount = _safe_float(raw_quantity, 0) if raw_quantity else 0
                note = (notes[idx] if idx < len(notes) else "").strip() or None
                if not item_name or (quantity_amount <= 0 and not quantity_note):
                    continue
                existing = None
                if item and quantity_amount > 0:
                    existing = InventoryToPurchase.query.filter_by(
                        active=True,
                        inventory_item_id=item.id,
                        workstation_slug=workstation_slug,
                        quantity_unit=quantity_unit,
                        status="open",
                    ).first()
                if existing:
                    existing.quantity_amount = round(float(existing.quantity_amount or 0) + quantity_amount, 3)
                    if note:
                        existing.note = "; ".join(filter(None, [existing.note, note]))[:255]
                else:
                    db.session.add(
                        InventoryToPurchase(
                            item_name=item_name,
                            inventory_item_id=item.id if item else None,
                            workstation_slug=workstation_slug,
                            quantity_amount=round(quantity_amount, 3) if quantity_amount > 0 else None,
                            quantity_unit=quantity_unit if quantity_amount > 0 else None,
                            quantity_note=quantity_note or None,
                            note=note,
                            category_id=item.category_id if item and hasattr(item, "category_id") else None,
                            status="open",
                            active=True,
                            created_by_user_id=actor_id,
                        )
                    )
                added += 1
            if added == 0:
                flash("Please enter at least one item with quantity.", "error")
                return redirect(url_for("cafe.to_purchase"))
            db.session.commit()
            flash(f"Added {added} item(s) to purchase list.", "success")
            return redirect(url_for("cafe.to_purchase"))

        if action == "toggle_to_purchase":
            row = InventoryToPurchase.query.get_or_404(_safe_int(request.form.get("todo_id"), 0))
            _toggle_purchase_todo(row, actor_id)
            db.session.commit()
            flash("Purchase item updated.", "success")
            return redirect(url_for("cafe.to_purchase"))

        if action == "remove_to_purchase":
            row = InventoryToPurchase.query.get_or_404(_safe_int(request.form.get("todo_id"), 0))
            _remove_purchase_todo(row, actor_id)
            db.session.commit()
            flash("Purchase item removed.", "success")
            return redirect(url_for("cafe.to_purchase"))

        if action == "clear_to_purchase":
            changed = _clear_purchase_todos(actor_id)
            db.session.commit()
            flash(f"Cleared {changed} purchase item(s).", "success")
            return redirect(url_for("cafe.to_purchase"))

    _dedupe_active_purchase_todos()
    purchase_todos_active, purchase_todos_history = _purchase_todo_payloads()
    purchase_accumulated_rows, purchase_by_workstation = _purchase_request_summaries(
        purchase_todos_active
    )
    inventory_items = InventoryItem.query.order_by(InventoryItem.name.asc()).all()
    workstation_options = _all_workstations()
    inventory_category_options = sorted(
        {
            (item.category_name or "Uncategorized").strip() or "Uncategorized"
            for item in inventory_items
        },
        key=str.lower,
    )
    return render_template(
        "cafe/to_purchase.html",
        purchase_todos_active=purchase_todos_active,
        purchase_todos_history=purchase_todos_history,
        inventory_items=inventory_items,
        inventory_category_options=inventory_category_options,
        workstation_options=workstation_options,
        purchase_accumulated_rows=purchase_accumulated_rows,
        purchase_by_workstation=purchase_by_workstation,
    )


@bp.route("/reusable-assets/report-breakage", methods=["GET", "POST"])
@login_required
def reusable_breakage_report():
    user = g.current_user
    if not user.active or not _is_staff_user(user):
        flash("This page is available only to active cafe staff.", "error")
        return redirect(url_for("main.dashboard"))
    assets = ReusableInventoryAsset.query.filter(
        ReusableInventoryAsset.active.is_(True),
        ReusableInventoryAsset.current_quantity > 0,
    ).order_by(ReusableInventoryAsset.name.asc()).all()
    if request.method == "POST":
        asset = ReusableInventoryAsset.query.get_or_404(
            _safe_int(request.form.get("asset_id"), 0)
        )
        if asset.lifecycle:
            flash("This item uses separate store/in-use stock. Submit its report in Stock Lifecycle.", "info")
            return redirect(url_for("asset_lifecycle.workspace", asset_id=asset.id))
        quantity = max(0, _safe_int(request.form.get("quantity"), 0))
        loss_date = _inventory_date(request.form.get("loss_date"))
        if not asset.active:
            flash("This reusable item is no longer active.", "error")
            return redirect(url_for("cafe.reusable_breakage_report"))
        if quantity <= 0 or quantity > int(asset.current_quantity or 0):
            flash("Breakage quantity must be between 1 and the current usable stock.", "error")
            return redirect(url_for("cafe.reusable_breakage_report"))
        if loss_date > date.today():
            flash("Breakage date cannot be in the future.", "error")
            return redirect(url_for("cafe.reusable_breakage_report"))
        latest_activity_date = _latest_reusable_activity_date(asset.id)
        if latest_activity_date and loss_date < latest_activity_date:
            flash("Breakage date cannot be earlier than the latest purchase or count.", "error")
            return redirect(url_for("cafe.reusable_breakage_report"))
        if request.form.get("policy_confirmed") != "1":
            flash("Please confirm the displayed 50/50 breakage policy.", "error")
            return redirect(url_for("cafe.reusable_breakage_report"))
        event = _record_reported_reusable_breakage(
            asset=asset,
            quantity=quantity,
            loss_date=loss_date,
            responsible_user=user,
            created_by_user=user,
            note=(request.form.get("note") or "").strip() or None,
        )
        db.session.commit()
        flash(
            f"Thank you for reporting it. Your charge is ₹{event.staff_charge_total:.2f} "
            f"and the cafe share is ₹{event.cafe_share_amount:.2f}.",
            "success",
        )
        return redirect(url_for("cafe.reusable_breakage_report"))

    personal_allocations = (
        ReusableInventoryLossAllocation.query.options(
            joinedload(ReusableInventoryLossAllocation.loss_event).joinedload(
                ReusableInventoryLossEvent.asset
            )
        )
        .join(ReusableInventoryLossEvent)
        .filter(ReusableInventoryLossAllocation.user_id == user.id)
        .order_by(
            ReusableInventoryLossEvent.loss_date.desc(),
            ReusableInventoryLossAllocation.id.desc(),
        )
        .limit(100)
        .all()
    )
    personal_pending_charge = round(
        sum(
            float(row.charge_amount or 0)
            for row in personal_allocations
            if row.settlement_status in {"pending", "deducted"}
        ),
        2,
    )
    return render_template(
        "cafe/reusable_breakage_report.html",
        reusable_assets=assets,
        personal_allocations=personal_allocations,
        personal_pending_charge=personal_pending_charge,
        today_date=date.today(),
    )


@bp.route("/inventory", methods=["GET", "POST"])
@roles_required("owner", "admin", "manager", "accountant", "barista", "inventory_manager")
def inventory():
    section = _normalize_inventory_section(request.args.get("section"))

    _ensure_inventory_item_codes()
    _ensure_inventory_item_categories()
    inventory_settings = _inventory_settings()

    if request.method == "POST":
        action = (request.form.get("action") or "").strip().lower()
        if action in {"add_reusable_purchase", "count_reusable_asset", "report_reusable_breakage"}:
            managed_asset = db.session.get(ReusableInventoryAsset, _safe_int(request.form.get("asset_id"), 0))
            if managed_asset and managed_asset.lifecycle:
                flash("Use Stock Lifecycle for this item's purchases, counts and losses so all stock buckets stay balanced.", "info")
                return redirect(url_for("asset_lifecycle.workspace", asset_id=managed_asset.id))
        if action == "add_reusable_asset":
            name = (request.form.get("name") or "").strip()
            purchased_quantity = max(
                0, _safe_int(request.form.get("purchased_quantity"), 0)
            )
            unit_price = max(0.0, _safe_float(request.form.get("unit_price"), 0))
            purchase_date = _inventory_date(request.form.get("purchase_date"))
            unit = (request.form.get("unit") or "pcs").strip()[:20] or "pcs"
            payment_mode = (request.form.get("payment_mode") or "upi").strip().lower()
            if payment_mode not in {"cash", "card", "upi"}:
                payment_mode = "upi"
            funding_source = (request.form.get("funding_source") or "cafe_operations").strip().lower()
            if funding_source not in {"cafe_operations", "owner_personal"}:
                funding_source = "cafe_operations"
            if not name:
                flash("Reusable item name is required.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if purchased_quantity <= 0:
                flash("Purchased quantity must be greater than zero.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if purchase_date > date.today():
                flash("Purchase date cannot be in the future.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            duplicate = ReusableInventoryAsset.query.filter(
                db.func.lower(ReusableInventoryAsset.name) == name.lower(),
                ReusableInventoryAsset.active.is_(True),
            ).first()
            if duplicate:
                flash("This reusable item already exists. Add a purchase batch instead.", "error")
                return redirect(
                    url_for(
                        "cafe.inventory",
                        section="reusable_assets",
                        edit_asset_id=duplicate.id,
                    )
                )
            image_file = request.files.get("image_file")
            image_url = _save_reusable_asset_image(image_file)
            if image_file and image_file.filename and not image_url:
                flash("Use a valid JPG, PNG, or WebP image.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            actor_id = g.current_user.id if g.current_user else None
            asset = ReusableInventoryAsset(
                name=name,
                image_url=image_url,
                area_scope=_normalize_reusable_area(request.form.get("area_scope")),
                unit=unit,
                purchased_quantity=purchased_quantity,
                current_quantity=purchased_quantity,
                average_unit_price=round(unit_price, 2),
                note=(request.form.get("note") or "").strip() or None,
                active=True,
            )
            db.session.add(asset)
            db.session.flush()
            db.session.add(
                ReusableInventoryPurchase(
                    asset_id=asset.id,
                    purchase_date=purchase_date,
                    quantity=purchased_quantity,
                    unit_price=round(unit_price, 2),
                    total_amount=round(purchased_quantity * unit_price, 2),
                    area_scope_snapshot=asset.area_scope,
                    payment_mode=payment_mode,
                    funding_source=funding_source,
                    note="Initial purchase",
                    created_by_user_id=actor_id,
                )
            )
            db.session.add(
                ReusableInventoryCount(
                    asset_id=asset.id,
                    count_date=purchase_date,
                    quantity_before=purchased_quantity,
                    current_quantity=purchased_quantity,
                    lost_quantity=0,
                    recovered_quantity=0,
                    unit_price_snapshot=round(unit_price, 2),
                    loss_value=0,
                    area_scope_snapshot=asset.area_scope,
                    note="Opening purchase count",
                    created_by_user_id=actor_id,
                )
            )
            db.session.commit()
            flash("Reusable item and opening purchase recorded.", "success")
            return redirect(url_for("cafe.inventory", section="reusable_assets"))

        if action == "update_reusable_asset":
            asset = ReusableInventoryAsset.query.get_or_404(
                _safe_int(request.form.get("asset_id"), 0)
            )
            name = (request.form.get("name") or "").strip()
            if not name:
                flash("Reusable item name is required.", "error")
                return redirect(
                    url_for("cafe.inventory", section="reusable_assets", edit_asset_id=asset.id)
                )
            duplicate = ReusableInventoryAsset.query.filter(
                db.func.lower(ReusableInventoryAsset.name) == name.lower(),
                ReusableInventoryAsset.id != asset.id,
                ReusableInventoryAsset.active.is_(True),
            ).first()
            if duplicate:
                flash("Another reusable item already uses this name.", "error")
                return redirect(
                    url_for("cafe.inventory", section="reusable_assets", edit_asset_id=asset.id)
                )
            image_file = request.files.get("image_file")
            image_url = _save_reusable_asset_image(image_file)
            if image_file and image_file.filename and not image_url:
                flash("Use a valid JPG, PNG, or WebP image.", "error")
                return redirect(
                    url_for("cafe.inventory", section="reusable_assets", edit_asset_id=asset.id)
                )
            asset.name = name
            asset.area_scope = _normalize_reusable_area(request.form.get("area_scope"))
            asset.unit = (request.form.get("unit") or asset.unit or "pcs").strip()[:20] or "pcs"
            asset.average_unit_price = round(
                max(0.0, _safe_float(request.form.get("unit_price"), asset.average_unit_price or 0)),
                2,
            )
            asset.note = (request.form.get("note") or "").strip() or None
            if image_url:
                asset.image_url = image_url
            db.session.commit()
            flash("Reusable item details updated.", "success")
            return redirect(
                url_for("cafe.inventory", section="reusable_assets", edit_asset_id=asset.id)
            )

        if action == "add_reusable_purchase":
            asset = ReusableInventoryAsset.query.get_or_404(
                _safe_int(request.form.get("asset_id"), 0)
            )
            quantity = max(0, _safe_int(request.form.get("quantity"), 0))
            unit_price = max(0.0, _safe_float(request.form.get("unit_price"), 0))
            purchase_date = _inventory_date(request.form.get("purchase_date"))
            payment_mode = (request.form.get("payment_mode") or "upi").strip().lower()
            if payment_mode not in {"cash", "card", "upi"}:
                payment_mode = "upi"
            funding_source = (request.form.get("funding_source") or "cafe_operations").strip().lower()
            if funding_source not in {"cafe_operations", "owner_personal"}:
                funding_source = "cafe_operations"
            if quantity <= 0:
                flash("Purchase quantity must be greater than zero.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if purchase_date > date.today():
                flash("Purchase date cannot be in the future.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            latest_count_date = db.session.query(
                db.func.max(ReusableInventoryCount.count_date)
            ).filter(ReusableInventoryCount.asset_id == asset.id).scalar()
            if latest_count_date and purchase_date < latest_count_date:
                flash("Purchase date cannot be earlier than the latest physical count.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            previous_purchased = int(asset.purchased_quantity or 0)
            asset.average_unit_price = weighted_average_unit_price(
                previous_purchased,
                asset.average_unit_price,
                quantity,
                unit_price,
            )
            asset.purchased_quantity = previous_purchased + quantity
            asset.current_quantity = int(asset.current_quantity or 0) + quantity
            db.session.add(
                ReusableInventoryPurchase(
                    asset_id=asset.id,
                    purchase_date=purchase_date,
                    quantity=quantity,
                    unit_price=round(unit_price, 2),
                    total_amount=round(quantity * unit_price, 2),
                    area_scope_snapshot=asset.area_scope,
                    payment_mode=payment_mode,
                    funding_source=funding_source,
                    note=(request.form.get("note") or "").strip() or None,
                    created_by_user_id=g.current_user.id if g.current_user else None,
                )
            )
            db.session.commit()
            flash("Additional reusable-item purchase recorded.", "success")
            return redirect(url_for("cafe.inventory", section="reusable_assets"))

        if action == "report_reusable_breakage":
            if not g.current_user or not g.current_user.has_any_role(
                "owner", "admin", "manager", "inventory_manager"
            ):
                flash("Only managers and inventory managers can report for another staff member.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            asset = ReusableInventoryAsset.query.get_or_404(
                _safe_int(request.form.get("asset_id"), 0)
            )
            responsible_user = User.query.get_or_404(
                _safe_int(request.form.get("responsible_user_id"), 0)
            )
            quantity = max(0, _safe_int(request.form.get("quantity"), 0))
            loss_date = _inventory_date(request.form.get("loss_date"))
            if not responsible_user.active or not _is_staff_user(responsible_user):
                flash("Choose an active staff member.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if quantity <= 0 or quantity > int(asset.current_quantity or 0):
                flash("Breakage quantity must be between 1 and the current usable stock.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if loss_date > date.today():
                flash("Breakage date cannot be in the future.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            latest_activity_date = _latest_reusable_activity_date(asset.id)
            if latest_activity_date and loss_date < latest_activity_date:
                flash("Breakage date cannot be earlier than the latest purchase or count.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if request.form.get("policy_confirmed") != "1":
                flash("Confirm that the staff member was informed about the 50% charge.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            event = _record_reported_reusable_breakage(
                asset=asset,
                quantity=quantity,
                loss_date=loss_date,
                responsible_user=responsible_user,
                created_by_user=g.current_user,
                note=(request.form.get("note") or "").strip() or None,
            )
            db.session.commit()
            flash(
                f"Reported breakage saved. {responsible_user.full_name}: "
                f"₹{event.staff_charge_total:.2f}; cafe: ₹{event.cafe_share_amount:.2f}.",
                "success",
            )
            return redirect(url_for("cafe.inventory", section="reusable_assets"))

        if action == "update_reusable_loss_charge":
            if not g.current_user or not g.current_user.has_any_role(
                "owner", "admin", "manager"
            ):
                flash("Only owners, admins, and managers can update charge recovery.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            allocation = ReusableInventoryLossAllocation.query.get_or_404(
                _safe_int(request.form.get("allocation_id"), 0)
            )
            settlement_status = (request.form.get("settlement_status") or "pending").strip().lower()
            if settlement_status not in {"pending", "deducted", "paid", "waived"}:
                settlement_status = "pending"
            allocation.settlement_status = settlement_status
            allocation.settlement_note = (
                request.form.get("settlement_note") or ""
            ).strip()[:255] or None
            if settlement_status == "pending":
                allocation.settled_at = None
                allocation.settled_by_user_id = None
            else:
                allocation.settled_at = datetime.utcnow()
                allocation.settled_by_user_id = g.current_user.id
            db.session.commit()
            flash("Asset-loss charge status updated.", "success")
            return redirect(url_for("cafe.inventory", section="reusable_assets"))

        if action == "count_reusable_asset":
            asset = ReusableInventoryAsset.query.get_or_404(
                _safe_int(request.form.get("asset_id"), 0)
            )
            count_date = _inventory_date(request.form.get("count_date"))
            current_quantity = max(
                0, _safe_int(request.form.get("current_quantity"), 0)
            )
            if count_date > date.today():
                flash("Count date cannot be in the future.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            if current_quantity > int(asset.purchased_quantity or 0):
                flash("Current stock cannot exceed the total quantity purchased.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            latest_activity_date = _latest_reusable_activity_date(asset.id)
            if latest_activity_date and count_date < latest_activity_date:
                flash("Count date cannot be earlier than the latest purchase or count.", "error")
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            quantity_before = int(asset.current_quantity or 0)
            metrics = reusable_count_change(
                quantity_before,
                current_quantity,
                asset.average_unit_price,
            )
            if (
                metrics["lost_quantity"] > 0
                and request.form.get("loss_policy_confirmed") != "1"
            ):
                flash(
                    "Confirm the unreported-loss sharing rule before saving a lower physical count.",
                    "error",
                )
                return redirect(url_for("cafe.inventory", section="reusable_assets"))
            row = ReusableInventoryCount(
                asset_id=asset.id,
                count_date=count_date,
                created_by_user_id=g.current_user.id if g.current_user else None,
            )
            for key, value in metrics.items():
                setattr(row, key, value)
            row.unit_price_snapshot = round(float(asset.average_unit_price or 0), 2)
            row.area_scope_snapshot = asset.area_scope
            row.note = (request.form.get("note") or "").strip() or None
            db.session.add(row)
            asset.current_quantity = current_quantity
            loss_event = _record_reusable_loss_event(
                asset=asset,
                count_row=row,
                loss_type="unreported_shortage",
                responsible_user=None,
                created_by_user=g.current_user,
                note=row.note,
            )
            db.session.commit()
            message = (
                f"Weekly count saved: {metrics['lost_quantity']} lost, "
                f"{metrics['recovered_quantity']} recovered."
            )
            if loss_event:
                if loss_event.shared_staff_count:
                    message += (
                        f" Unreported loss of ₹{loss_event.total_loss_value:.2f} was shared "
                        f"across {loss_event.shared_staff_count} non-admin staff."
                    )
                else:
                    message += " No eligible non-admin staff were found, so the cafe bears this loss."
            flash(message, "success")
            return redirect(url_for("cafe.inventory", section="reusable_assets"))

        if action == "log_expense":
            category_id = _safe_int(request.form.get("category_id"), 0)
            vendor_id = _safe_int(request.form.get("vendor_id"), 0) or None
            amount = _safe_float(request.form.get("amount"), 0)
            transaction_mode = (request.form.get("transaction_mode") or "upi").strip().lower()
            if transaction_mode == "qr":
                transaction_mode = "upi"
            if transaction_mode not in {"cash", "card", "upi"}:
                transaction_mode = "upi"
            funding_source = (request.form.get("funding_source") or "cafe_operations").strip().lower()
            if funding_source not in {"cafe_operations", "owner_personal"}:
                funding_source = "cafe_operations"
            workstation_slug = _normalize_inventory_workstation_slug(
                request.form.get("workstation_slug")
            )
            entry_date = _inventory_date(request.form.get("entry_date"))
            if category_id <= 0:
                flash("Please select an inventory category.", "error")
                return redirect(url_for("cafe.inventory", section="dashboard"))
            if amount <= 0:
                flash("Please enter a valid inventory amount.", "error")
                return redirect(url_for("cafe.inventory", section="dashboard"))
            log_row = InventoryExpenseLog(
                entry_date=entry_date,
                category_id=category_id,
                vendor_id=vendor_id,
                workstation_slug=workstation_slug,
                amount=round(amount, 2),
                transaction_mode=transaction_mode,
                funding_source=funding_source,
                note=(request.form.get("note") or "").strip() or None,
                created_by_user_id=g.current_user.id if g.current_user else None,
            )
            db.session.add(log_row)
            db.session.commit()
            flash("Inventory expense logged.", "success")
            return redirect(url_for("cafe.inventory", section="dashboard", period=request.args.get("period") or "today"))

        if action == "add_item":
            item_name = (request.form.get("name") or "").strip()
            category_name = (request.form.get("category_name") or "").strip()
            item_type = _normalize_inventory_item_type(request.form.get("item_type"))
            unit = (request.form.get("unit") or inventory_settings["default_unit"]).strip()
            storage_location = (request.form.get("storage_location") or "").strip() or None
            if not item_name:
                flash("Item name is required.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            valid_category_names = {
                row.name.strip().lower()
                for row in InventoryCategory.query.filter_by(active=True).all()
                if row.name.strip().lower() not in {"perishable", "non-perishable"}
            }
            if not category_name or category_name.lower() not in valid_category_names:
                flash("Choose an active inventory category.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            if not unit:
                flash("Unit is required.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            item = InventoryItem(
                area=_normalize_inventory_area(
                    request.form.get("area"), inventory_settings["default_area"]
                ),
                name=item_name,
                category_name=category_name,
                item_type=item_type,
                unit=unit,
                storage_location=storage_location,
                required_amount=max(0.0, _safe_float(request.form.get("required_amount"), 0)),
            )
            item.reorder_level = round(
                float(item.required_amount or 0)
                * inventory_settings["lower_stock_factor"],
                3,
            )
            db.session.add(item)
            item.item_code = _next_inventory_item_code()
            db.session.commit()
            flash("Inventory item added.", "success")
            return redirect(url_for("cafe.inventory", section="items_stock", edit_item_id=item.id))

        if action == "update_item":
            item = InventoryItem.query.get_or_404(_safe_int(request.form.get("item_id"), 0))
            new_category_name = (request.form.get("category_name") or "").strip() or None
            if new_category_name:
                valid_category = InventoryCategory.query.filter(
                    db.func.lower(InventoryCategory.name) == new_category_name.lower(),
                    InventoryCategory.active.is_(True),
                ).first()
                if not valid_category or valid_category.name.strip().lower() in {
                    "perishable",
                    "non-perishable",
                }:
                    flash("Choose an active inventory category.", "error")
                    return redirect(url_for("cafe.inventory", section="items_stock", edit_item_id=item.id))
                new_category_name = valid_category.name
            if new_category_name or _inventory_item_category_name(item):
                item.category_name = new_category_name
            item.item_type = _normalize_inventory_item_type(
                request.form.get("item_type"), item.item_type or "non_perishable"
            )
            item.subcategory_name = (request.form.get("subcategory_name") or "").strip() or None
            item.area = _normalize_inventory_area(request.form.get("area"), item.area)
            item.unit = (request.form.get("unit") or item.unit or "pcs").strip()
            previous_amount = float(item.current_amount or 0)
            item.current_amount = max(0.0, _safe_float(request.form.get("current_amount"), previous_amount))
            item.required_amount = max(
                0.0,
                _safe_float(request.form.get("required_amount"), item.required_amount or 0),
            )
            item.reorder_level = round(
                item.required_amount * inventory_settings["lower_stock_factor"],
                3,
            )
            item.average_daily_usage = _safe_float(request.form.get("average_daily_usage"), item.average_daily_usage or 0)
            item.purchase_price = _safe_float(request.form.get("purchase_price"), item.purchase_price or 0)
            item.shelf_life_days = _safe_int(request.form.get("shelf_life_days"), 0) if request.form.get("shelf_life_days") else None
            item.expiry_tracking = True if request.form.get("expiry_tracking") else False
            item.vendor_id = _safe_int(request.form.get("vendor_id"), 0) or None
            item.storage_location = (request.form.get("storage_location") or "").strip() or None
            item.selling_relation = (request.form.get("selling_relation") or "").strip() or None
            item.note = (request.form.get("note") or "").strip() or None
            _record_inventory_movement(
                item,
                before=previous_amount,
                after=item.current_amount,
                movement_type="correction",
                reason="Inventory item edit",
                reference_type="inventory_item",
                reference_id=item.id,
            )
            db.session.commit()
            flash("Inventory item updated.", "success")
            return redirect(url_for("cafe.inventory", section="items_stock", edit_item_id=item.id))

        if action in {"bulk_update_adequate_stock", "bulk_update_required_stock"}:
            item_ids = [
                int(value)
                for value in request.form.getlist("adequate_item_id")
                if str(value).isdigit()
            ]
            save_item_id = _safe_int(request.form.get("save_item_id"), 0)
            if save_item_id:
                item_ids = [save_item_id]
            changed = 0
            saved_item = None
            for item_id in item_ids:
                raw_value = (request.form.get(f"adequate_{item_id}") or "").strip()
                if not raw_value:
                    continue
                item = InventoryItem.query.get(item_id)
                if not item:
                    continue
                required = max(0.0, _safe_float(raw_value, item.required_amount or 0))
                lower = round(required * inventory_settings["lower_stock_factor"], 3)
                saved_item = item
                if float(item.required_amount or 0) != required or float(item.reorder_level or 0) != lower:
                    item.required_amount = required
                    item.reorder_level = lower
                    changed += 1
            db.session.commit()
            if save_item_id and saved_item:
                flash(f"Required Stock saved for {saved_item.name}.", "success")
            else:
                flash(f"Updated Required Stock for {changed} item(s).", "success")
            return redirect(
                url_for(
                    "cafe.inventory",
                    section="items_stock",
                    q=request.form.get("return_q") or "",
                    area=request.form.get("return_area") or "all",
                    category=request.form.get("return_category") or "all",
                    item_type=request.form.get("return_item_type") or "all",
                    status=request.form.get("return_status") or "all",
                )
            )

        if action == "adjust_stock":
            item = InventoryItem.query.get_or_404(_safe_int(request.form.get("item_id"), 0))
            adjustment = _safe_float(request.form.get("adjustment"), 0)
            if adjustment == 0:
                flash("Enter a stock adjustment value.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            before = float(item.current_amount or 0)
            if adjustment < 0 and before + adjustment < 0:
                flash(f"Insufficient stock for {item.name}. Stock cannot go below zero.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock", edit_item_id=item.id))
            item.current_amount = round(max(0.0, before + adjustment), 3)
            _record_inventory_movement(
                item,
                before=before,
                after=item.current_amount,
                movement_type="adjustment",
                reason="Manual stock adjustment",
                reference_type="inventory_item",
                reference_id=item.id,
            )
            db.session.commit()
            flash("Stock adjusted.", "success")
            return redirect(url_for("cafe.inventory", section="items_stock", edit_item_id=item.id))

        if action == "daily_closing_save":
            closing_date = _inventory_date(request.form.get("closing_date"))
            item_ids = [int(v) for v in request.form.getlist("item_id") if str(v).isdigit()]
            expected_map, _ = _inventory_expected_consumption_map(closing_date)
            inbound_map, explicit_wastage_map, opening_hints = (
                _inventory_closing_activity_maps(closing_date)
            )
            saved_rows: list[InventoryDailyClosing] = []
            for item_id in item_ids:
                item = InventoryItem.query.get(item_id)
                if not item:
                    continue
                closing_raw = (request.form.get(f"closing_stock_{item_id}") or "").strip()
                if closing_raw == "":
                    continue
                closing_stock = max(0.0, _safe_float(closing_raw, 0))
                row = InventoryDailyClosing.query.filter_by(
                    item_id=item_id,
                    closing_date=closing_date,
                ).first()
                prev_row = (
                    InventoryDailyClosing.query.filter(
                        InventoryDailyClosing.item_id == item_id,
                        InventoryDailyClosing.closing_date < closing_date,
                    )
                    .order_by(InventoryDailyClosing.closing_date.desc())
                    .first()
                )
                opening_stock = (
                    float(row.opening_stock)
                    if row
                    else (
                        float(prev_row.closing_stock)
                        if prev_row
                        else float(opening_hints.get(item_id, item.current_amount or 0))
                    )
                )
                inbound_amount = float(inbound_map.get(item_id, 0))
                expected_consumption = float(expected_map.get(item_id, 0))
                explicit_wastage = float(explicit_wastage_map.get(item_id, 0))
                metrics = closing_metrics(
                    opening_stock=opening_stock,
                    inbound_amount=inbound_amount,
                    closing_stock=closing_stock,
                    expected_consumption=expected_consumption,
                    explicit_wastage=explicit_wastage,
                    unit_price=item.purchase_price,
                )
                band = stock_band(
                    closing_stock,
                    item.required_amount,
                    inventory_settings["stock_tolerance_percent"],
                )
                if not row:
                    row = InventoryDailyClosing(item_id=item_id, closing_date=closing_date)
                    db.session.add(row)
                    db.session.flush()
                row.opening_stock = opening_stock
                row.inbound_amount = inbound_amount
                row.closing_stock = closing_stock
                row.consumed_amount = metrics["physical_consumption"]
                row.expected_consumption_amount = metrics["expected_consumption"]
                row.explicit_wastage_amount = metrics["explicit_wastage"]
                row.variance_amount = metrics["variance"]
                row.unexplained_variance_amount = metrics["unexplained_variance"]
                row.variance_value = metrics["unexplained_wastage_value"]
                row.stock_status = band["status"]
                row.suggested_purchase_amount = band["suggested_purchase"]
                row.note = (request.form.get(f"closing_note_{item_id}") or "").strip() or None
                before = float(item.current_amount or 0)
                item.current_amount = closing_stock
                _record_inventory_movement(
                    item,
                    before=before,
                    after=item.current_amount,
                    movement_type="count",
                    reason=row.note or f"Daily closing {closing_date.isoformat()}",
                    reference_type="daily_closing",
                    reference_id=row.id if row.id else None,
                )
                saved_rows.append(row)
            auto_summary = None
            if request.form.get("auto_add_deficits"):
                auto_summary = _sync_closing_purchase_recommendations(
                    saved_rows,
                    closing_date,
                    g.current_user.id if g.current_user else None,
                )
            db.session.commit()
            if auto_summary:
                flash(
                    "Daily closing saved. Purchase list refreshed: "
                    f"{auto_summary['created']} added, {auto_summary['updated']} updated, "
                    f"{auto_summary['resolved']} resolved.",
                    "success",
                )
            else:
                flash("Daily closing saved. Review deficits before adding them to purchase.", "success")
            return redirect(url_for("cafe.inventory", section="daily_closing", closing_date=closing_date.isoformat()))

        if action == "add_closing_deficits_to_purchase":
            closing_date = _inventory_date(request.form.get("closing_date"))
            rows = InventoryDailyClosing.query.options(
                joinedload(InventoryDailyClosing.item)
            ).filter_by(closing_date=closing_date).all()
            if not rows:
                flash("Save the daily closing before generating a purchase list.", "error")
                return redirect(
                    url_for(
                        "cafe.inventory",
                        section="daily_closing",
                        closing_date=closing_date.isoformat(),
                    )
                )
            summary = _sync_closing_purchase_recommendations(
                rows,
                closing_date,
                g.current_user.id if g.current_user else None,
            )
            db.session.commit()
            flash(
                "Purchase list refreshed from closing: "
                f"{summary['created']} added, {summary['updated']} updated, "
                f"{summary['resolved']} resolved.",
                "success",
            )
            return redirect(url_for("cafe.to_purchase"))

        if action == "add_vendor":
            vendor = InventoryVendor(
                name=(request.form.get("name") or "").strip(),
                vendor_category=(request.form.get("vendor_category") or "").strip() or None,
                contact_person=(request.form.get("contact_person") or "").strip() or None,
                phone=(request.form.get("phone") or "").strip() or None,
                email=(request.form.get("email") or "").strip() or None,
                gst_number=(request.form.get("gst_number") or "").strip() or None,
                payment_terms=(request.form.get("payment_terms") or "").strip() or None,
                outstanding_balance=_safe_float(request.form.get("outstanding_balance"), 0),
                average_rate_note=(request.form.get("average_rate_note") or "").strip() or None,
                note=(request.form.get("note") or "").strip() or None,
                active=True,
            )
            if not vendor.name:
                flash("Vendor name is required.", "error")
                return redirect(url_for("cafe.inventory", section="vendors"))
            if InventoryVendor.query.filter(
                db.func.lower(InventoryVendor.name) == vendor.name.lower()
            ).first():
                flash("A vendor with that name already exists.", "error")
                return redirect(url_for("cafe.inventory", section="vendors"))
            db.session.add(vendor)
            db.session.commit()
            flash("Vendor added.", "success")
            return redirect(url_for("cafe.inventory", section="vendors"))

        if action == "update_vendor":
            vendor = InventoryVendor.query.get_or_404(_safe_int(request.form.get("vendor_id"), 0))
            vendor_name = (request.form.get("name") or "").strip() or vendor.name
            duplicate_vendor = InventoryVendor.query.filter(
                db.func.lower(InventoryVendor.name) == vendor_name.lower(),
                InventoryVendor.id != vendor.id,
            ).first()
            if duplicate_vendor:
                flash("A vendor with that name already exists.", "error")
                return redirect(url_for("cafe.inventory", section="vendors", edit_vendor_id=vendor.id))
            vendor.name = vendor_name
            vendor.vendor_category = (request.form.get("vendor_category") or "").strip() or None
            vendor.contact_person = (request.form.get("contact_person") or "").strip() or None
            vendor.phone = (request.form.get("phone") or "").strip() or None
            vendor.email = (request.form.get("email") or "").strip() or None
            vendor.gst_number = (request.form.get("gst_number") or "").strip() or None
            vendor.payment_terms = (request.form.get("payment_terms") or "").strip() or None
            vendor.outstanding_balance = _safe_float(request.form.get("outstanding_balance"), vendor.outstanding_balance or 0)
            vendor.average_rate_note = (request.form.get("average_rate_note") or "").strip() or None
            vendor.note = (request.form.get("note") or "").strip() or None
            db.session.commit()
            flash("Vendor updated.", "success")
            return redirect(url_for("cafe.inventory", section="vendors", edit_vendor_id=vendor.id))

        if action == "add_purchase":
            purchase_lines = []
            item_ids = [int(v) for v in request.form.getlist("purchase_item_id") if str(v).isdigit()]
            for item_id in item_ids:
                item = InventoryItem.query.get(item_id)
                qty = _safe_float(request.form.get(f"purchase_qty_{item_id}"), 0)
                unit_price = max(0.0, _safe_float(request.form.get(f"purchase_price_{item_id}"), 0))
                if item and qty > 0:
                    purchase_lines.append((item, qty, unit_price))
            if not purchase_lines:
                flash("Select at least one item and enter a purchase quantity.", "error")
                return redirect(url_for("cafe.inventory", section="purchases"))
            payment_status = (request.form.get("payment_status") or "pending").strip().lower()
            if payment_status not in {"pending", "paid", "partial"}:
                payment_status = "pending"
            payment_mode = (request.form.get("payment_mode") or "upi").strip().lower()
            if payment_mode == "qr":
                payment_mode = "upi"
            if payment_mode not in {"cash", "card", "upi"}:
                payment_mode = "upi"
            funding_source = (request.form.get("funding_source") or "cafe_operations").strip().lower()
            if funding_source not in {"cafe_operations", "owner_personal"}:
                funding_source = "cafe_operations"
            purchase = InventoryPurchase(
                purchase_date=_inventory_date(request.form.get("purchase_date")),
                vendor_id=_safe_int(request.form.get("vendor_id"), 0) or None,
                invoice_number=(request.form.get("invoice_number") or "").strip() or None,
                tax_amount=max(0.0, _safe_float(request.form.get("tax_amount"), 0)),
                payment_status=payment_status,
                payment_mode=payment_mode,
                funding_source=funding_source,
                created_by_user_id=g.current_user.id if g.current_user else None,
                note=(request.form.get("note") or "").strip() or None,
            )
            db.session.add(purchase)
            db.session.flush()
            subtotal = 0.0
            for item, qty, unit_price in purchase_lines:
                line_total = round(qty * unit_price, 2)
                db.session.add(
                    InventoryPurchaseLine(
                        purchase_id=purchase.id,
                        item_id=item.id,
                        quantity=qty,
                        unit_price=unit_price,
                        line_total=line_total,
                    )
                )
                before = float(item.current_amount or 0)
                item.current_amount = round(before + qty, 3)
                if unit_price > 0:
                    item.purchase_price = unit_price
                _record_inventory_movement(
                    item,
                    before=before,
                    after=item.current_amount,
                    movement_type="purchase",
                    reason=f"Purchase #{purchase.id}",
                    reference_type="purchase",
                    reference_id=purchase.id,
                )
                _apply_logged_purchase_to_todos(
                    item.id,
                    qty,
                    g.current_user.id if g.current_user else None,
                )
                subtotal += line_total
            purchase.subtotal = round(subtotal, 2)
            purchase.total_amount = round(subtotal + float(purchase.tax_amount or 0), 2)
            db.session.commit()
            flash("Purchase logged and stock updated.", "success")
            return redirect(url_for("cafe.inventory", section="purchases"))

        if action == "add_wastage":
            item_id = _safe_int(request.form.get("item_id"), 0)
            qty = _safe_float(request.form.get("quantity"), 0)
            if item_id <= 0 or qty <= 0:
                flash("Select item and quantity.", "error")
                return redirect(url_for("cafe.inventory", section="wastage"))
            wastage = InventoryWastage(
                wastage_date=_inventory_date(request.form.get("wastage_date")),
                item_id=item_id,
                quantity=qty,
                reason=(request.form.get("reason") or "").strip() or None,
            )
            db.session.add(wastage)
            item = InventoryItem.query.get(item_id)
            if item:
                before = float(item.current_amount or 0)
                if qty > before:
                    flash(f"Insufficient stock for {item.name}. Stock cannot go below zero.", "error")
                    db.session.rollback()
                    return redirect(url_for("cafe.inventory", section="wastage"))
                item.current_amount = round(max(0.0, before - qty), 3)
                db.session.flush()
                _record_inventory_movement(
                    item,
                    before=before,
                    after=item.current_amount,
                    movement_type="wastage",
                    reason=wastage.reason or "Wastage logged",
                    reference_type="wastage",
                    reference_id=wastage.id if wastage.id else None,
                )
            db.session.commit()
            flash("Wastage logged.", "success")
            return redirect(url_for("cafe.inventory", section="wastage"))

        if action == "add_category":
            name = (request.form.get("name") or "").strip()
            if not name:
                flash("Category name is required.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            if InventoryCategory.query.filter(db.func.lower(InventoryCategory.name) == name.lower()).first():
                flash("Category already exists.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock"))
            db.session.add(
                InventoryCategory(
                    name=name,
                    icon=_normalize_inventory_category_icon(request.form.get("icon")),
                    color=_normalize_inventory_category_color(request.form.get("color")),
                    active=True,
                )
            )
            db.session.commit()
            flash("Category added.", "success")
            return redirect(url_for("cafe.inventory", section="items_stock"))

        if action == "update_category":
            category = InventoryCategory.query.get_or_404(_safe_int(request.form.get("category_id"), 0))
            old_name = category.name
            new_name = (request.form.get("name") or "").strip() or old_name
            duplicate = InventoryCategory.query.filter(
                db.func.lower(InventoryCategory.name) == new_name.lower(),
                InventoryCategory.id != category.id,
            ).first()
            if duplicate:
                flash("Another category already uses that name.", "error")
                return redirect(url_for("cafe.inventory", section="items_stock", edit_category_id=category.id))
            category.name = new_name
            category.icon = _normalize_inventory_category_icon(request.form.get("icon"))
            category.color = _normalize_inventory_category_color(request.form.get("color"))
            category.active = True if request.form.get("active") else False
            if new_name.lower() != old_name.lower():
                InventoryItem.query.filter(
                    db.func.lower(InventoryItem.category_name) == old_name.lower()
                ).update(
                    {InventoryItem.category_name: new_name},
                    synchronize_session=False,
                )
            db.session.commit()
            flash("Category updated.", "success")
            return redirect(url_for("cafe.inventory", section="items_stock", edit_category_id=category.id))

        if action == "save_inventory_settings":
            if not g.current_user or not g.current_user.has_any_role(
                "owner", "admin", "manager", "inventory_manager"
            ):
                flash("Only managers and inventory managers can change inventory settings.", "error")
                return redirect(url_for("cafe.inventory", section="settings"))
            stock_tolerance_percent = max(
                0,
                min(50, _safe_int(request.form.get("stock_tolerance_percent"), 15)),
            )
            variance_warning_percent = max(
                0,
                min(500, _safe_int(request.form.get("variance_warning_percent"), 20)),
            )
            audit_page_size = max(
                50,
                min(1000, _safe_int(request.form.get("audit_page_size"), 300)),
            )
            default_area = _normalize_inventory_area(
                request.form.get("default_area"), "cafe"
            )
            default_unit = (request.form.get("default_unit") or "pcs").strip()[:30] or "pcs"
            save_deployment_config(
                current_app.instance_path,
                {
                    "INVENTORY_STOCK_TOLERANCE_PERCENT": stock_tolerance_percent,
                    "INVENTORY_VARIANCE_WARNING_PERCENT": variance_warning_percent,
                    "INVENTORY_DEFAULT_AREA": default_area,
                    "INVENTORY_DEFAULT_UNIT": default_unit,
                    "INVENTORY_AUDIT_PAGE_SIZE": audit_page_size,
                },
            )
            lower_factor = 1 - stock_tolerance_percent / 100
            for item in InventoryItem.query.all():
                item.reorder_level = round(
                    max(0.0, float(item.required_amount or 0)) * lower_factor,
                    3,
                )
            db.session.commit()
            flash("Inventory settings saved.", "success")
            return redirect(url_for("cafe.inventory", section="settings"))

    closing_date = _inventory_date(request.args.get("closing_date"))
    inventory_search = (request.args.get("q") or "").strip()
    inventory_period = (request.args.get("period") or "today").strip().lower()
    if inventory_period not in {key for key, _ in _inventory_period_options()}:
        inventory_period = "today"
    inventory_period_start, inventory_period_end = _inventory_period_bounds(inventory_period)
    movement_start_utc = _utc_naive_from_ist(datetime.combine(inventory_period_start, time.min))
    movement_end_utc = _utc_naive_from_ist(
        datetime.combine(inventory_period_end + timedelta(days=1), time.min)
    )
    movement_rows = (
        InventoryMovement.query.options(
            joinedload(InventoryMovement.item),
            joinedload(InventoryMovement.created_by),
        )
        .filter(
            InventoryMovement.created_at >= movement_start_utc,
            InventoryMovement.created_at < movement_end_utc,
        )
        .order_by(InventoryMovement.created_at.desc(), InventoryMovement.id.desc())
        .limit(inventory_settings["audit_page_size"])
        .all()
    )
    movement_summary = {
        "inbound": round(sum(float(row.quantity_delta or 0) for row in movement_rows if row.quantity_delta > 0), 3),
        "outbound": round(sum(abs(float(row.quantity_delta or 0)) for row in movement_rows if row.quantity_delta < 0), 3),
        "entries": len(movement_rows),
    }
    movement_time_map = {
        row.id: _format_ist(row.created_at, "%d %b %Y, %I:%M:%S %p")
        for row in movement_rows
    }
    inventory_tracking_category_id = request.args.get("track_category_id", type=int) or 0
    inventory_area_options = _inventory_area_options(include_all=True)
    inventory_area_name_map = _inventory_area_name_map()
    inventory_area = (request.args.get("area") or "all").strip().lower()
    if inventory_area not in {row["value"] for row in inventory_area_options}:
        inventory_area = "all"
    inventory_category_filter = (request.args.get("category") or "all").strip().lower()
    inventory_type_filter = (request.args.get("item_type") or "all").strip().lower().replace("-", "_")
    if inventory_type_filter not in {"all", "perishable", "non_perishable"}:
        inventory_type_filter = "all"
    inventory_status_filter = (request.args.get("status") or "all").strip().lower()
    inventory_status_filter = {
        "healthy": "adequate",
        "low": "deficit",
    }.get(inventory_status_filter, inventory_status_filter)
    if inventory_status_filter not in ["all", "adequate", "deficit", "overstock", "unconfigured"]:
        inventory_status_filter = "all"
    inventory_categories_all = InventoryCategory.query.order_by(InventoryCategory.name.asc()).all()
    categories = [row for row in inventory_categories_all if row.active]
    item_categories = [
        row
        for row in categories
        if row.name.strip().lower() not in {"perishable", "non-perishable"}
    ]
    vendors = InventoryVendor.query.filter_by(active=True).order_by(InventoryVendor.name.asc()).all()
    items = InventoryItem.query.order_by(InventoryItem.category_name.asc(), InventoryItem.name.asc()).all()

    reusable_area_options = _reusable_area_options(include_all=True)
    reusable_area_labels = {
        row["value"]: row["label"]
        for row in _reusable_area_options(include_all=False)
    }
    reusable_area_filter = (request.args.get("reusable_area") or "all").strip().lower()
    if reusable_area_filter not in {row["value"] for row in reusable_area_options}:
        reusable_area_filter = "all"
    reusable_search = (request.args.get("reusable_q") or "").strip()
    reusable_purchase_from = _optional_inventory_date(
        request.args.get("purchase_from")
    )
    reusable_purchase_to = _optional_inventory_date(request.args.get("purchase_to"))
    if (
        reusable_purchase_from
        and reusable_purchase_to
        and reusable_purchase_to < reusable_purchase_from
    ):
        reusable_purchase_from, reusable_purchase_to = (
            reusable_purchase_to,
            reusable_purchase_from,
        )
    reusable_query = ReusableInventoryAsset.query.filter_by(active=True)
    if reusable_search:
        reusable_query = reusable_query.filter(
            ReusableInventoryAsset.name.ilike(f"%{reusable_search}%")
        )
    if reusable_area_filter != "all":
        reusable_query = reusable_query.filter(
            ReusableInventoryAsset.area_scope == reusable_area_filter
        )
    if reusable_purchase_from or reusable_purchase_to:
        reusable_query = reusable_query.join(ReusableInventoryPurchase)
        if reusable_purchase_from:
            reusable_query = reusable_query.filter(
                ReusableInventoryPurchase.purchase_date >= reusable_purchase_from
            )
        if reusable_purchase_to:
            reusable_query = reusable_query.filter(
                ReusableInventoryPurchase.purchase_date <= reusable_purchase_to
            )
        reusable_query = reusable_query.distinct()
    reusable_assets = reusable_query.order_by(
        ReusableInventoryAsset.name.asc()
    ).all()
    reusable_asset_ids = [row.id for row in reusable_assets]
    reusable_purchase_rows = (
        ReusableInventoryPurchase.query.filter(
            ReusableInventoryPurchase.asset_id.in_(reusable_asset_ids)
        )
        .order_by(
            ReusableInventoryPurchase.purchase_date.asc(),
            ReusableInventoryPurchase.id.asc(),
        )
        .all()
        if reusable_asset_ids
        else []
    )
    reusable_purchase_dates: dict[int, list[date]] = {}
    reusable_purchase_count_map: dict[int, int] = {}
    reusable_investment_map: dict[int, float] = {}
    for purchase in reusable_purchase_rows:
        reusable_purchase_dates.setdefault(purchase.asset_id, []).append(
            purchase.purchase_date
        )
        reusable_purchase_count_map[purchase.asset_id] = (
            reusable_purchase_count_map.get(purchase.asset_id, 0) + 1
        )
        reusable_investment_map[purchase.asset_id] = round(
            reusable_investment_map.get(purchase.asset_id, 0.0)
            + float(purchase.total_amount or 0),
            2,
        )
    reusable_count_rows = (
        ReusableInventoryCount.query.options(
            joinedload(ReusableInventoryCount.asset),
            joinedload(ReusableInventoryCount.created_by),
        )
        .filter(ReusableInventoryCount.asset_id.in_(reusable_asset_ids))
        .order_by(
            ReusableInventoryCount.count_date.desc(),
            ReusableInventoryCount.id.desc(),
        )
        .all()
        if reusable_asset_ids
        else []
    )
    reusable_last_count_map: dict[int, ReusableInventoryCount] = {}
    for count_row in reusable_count_rows:
        reusable_last_count_map.setdefault(count_row.asset_id, count_row)
    reusable_asset_rows = []
    for asset in reusable_assets:
        composition = reusable_stock_composition(
            asset.purchased_quantity, asset.current_quantity
        )
        if asset.lifecycle:
            composition["lost"] = asset.lifecycle.broken + asset.lifecycle.unusable
            composition["lost_percent"] = round(composition["lost"] * 100 / max(1, asset.purchased_quantity), 2)
        dates = reusable_purchase_dates.get(asset.id, [])
        last_count = reusable_last_count_map.get(asset.id)
        reusable_asset_rows.append(
            {
                "asset": asset,
                "area_label": reusable_area_labels.get(
                    asset.area_scope, _reusable_area_label(asset.area_scope)
                ),
                "composition": composition,
                "first_purchase_date": min(dates) if dates else None,
                "last_purchase_date": max(dates) if dates else None,
                "purchase_count": reusable_purchase_count_map.get(asset.id, 0),
                "investment": reusable_investment_map.get(asset.id, 0.0),
                "last_count": last_count,
                "count_due": not last_count
                or last_count.count_date <= date.today() - timedelta(days=7),
                "lost_value": round(
                    composition["lost"] * float(asset.average_unit_price or 0), 2
                ),
            }
        )
    reusable_summary = {
        "item_types": len(reusable_asset_rows),
        "purchased_units": sum(
            row["composition"]["purchased"] for row in reusable_asset_rows
        ),
        "current_units": sum(
            row["composition"]["current"] for row in reusable_asset_rows
        ),
        "lost_units": sum(
            row["composition"]["lost"] for row in reusable_asset_rows
        ),
        "investment": round(sum(row["investment"] for row in reusable_asset_rows), 2),
        "current_value": round(
            sum(
                row["composition"]["current"]
                * float(row["asset"].average_unit_price or 0)
                for row in reusable_asset_rows
            ),
            2,
        ),
        "lost_value": round(sum(row["lost_value"] for row in reusable_asset_rows), 2),
        "count_due": sum(1 for row in reusable_asset_rows if row["count_due"]),
    }
    reusable_composition_chart = [
        {
            "name": row["asset"].name,
            "current_percent": row["composition"]["current_percent"],
            "lost_percent": row["composition"]["lost_percent"],
            "current": row["composition"]["current"],
            "lost": row["composition"]["lost"],
            "purchased": row["composition"]["purchased"],
        }
        for row in reusable_asset_rows
    ]
    reusable_loss_from = _optional_inventory_date(request.args.get("loss_from")) or date.today().replace(day=1)
    reusable_loss_to = _optional_inventory_date(request.args.get("loss_to")) or date.today()
    if reusable_loss_to < reusable_loss_from:
        reusable_loss_from, reusable_loss_to = reusable_loss_to, reusable_loss_from
    reusable_loss_area = (request.args.get("loss_area") or "all").strip().lower()
    if reusable_loss_area not in {row["value"] for row in reusable_area_options}:
        reusable_loss_area = "all"
    reusable_loss_asset_id = request.args.get("loss_asset_id", type=int) or 0
    reusable_loss_query = (
        ReusableInventoryCount.query.options(
            joinedload(ReusableInventoryCount.asset),
            joinedload(ReusableInventoryCount.created_by),
        )
        .join(ReusableInventoryAsset)
        .filter(
            ReusableInventoryCount.count_date >= reusable_loss_from,
            ReusableInventoryCount.count_date <= reusable_loss_to,
            ReusableInventoryAsset.active.is_(True),
        )
    )
    if reusable_loss_area != "all":
        reusable_loss_query = reusable_loss_query.filter(
            ReusableInventoryCount.area_scope_snapshot == reusable_loss_area
        )
    if reusable_loss_asset_id:
        reusable_loss_query = reusable_loss_query.filter(
            ReusableInventoryCount.asset_id == reusable_loss_asset_id
        )
    reusable_loss_counts = reusable_loss_query.order_by(
        ReusableInventoryCount.count_date.desc(),
        ReusableInventoryCount.id.desc(),
    ).all()
    reusable_loss_grouped: dict[int, dict] = {}
    for count_row in reusable_loss_counts:
        if int(count_row.lost_quantity or 0) <= 0 and float(count_row.loss_value or 0) <= 0:
            continue
        grouped = reusable_loss_grouped.setdefault(
            count_row.asset_id,
            {
                "name": count_row.asset.name if count_row.asset else "Unknown",
                "lost_units": 0,
                "recovered_units": 0,
                "loss_value": 0.0,
            },
        )
        grouped["lost_units"] += int(count_row.lost_quantity or 0)
        grouped["recovered_units"] += int(count_row.recovered_quantity or 0)
        grouped["loss_value"] = round(
            grouped["loss_value"] + float(count_row.loss_value or 0), 2
        )
    reusable_loss_chart = sorted(
        reusable_loss_grouped.values(),
        key=lambda row: (-row["loss_value"], row["name"].lower()),
    )
    reusable_loss_max = max(
        (float(row["loss_value"] or 0) for row in reusable_loss_chart),
        default=0.0,
    )
    for row in reusable_loss_chart:
        row["bar_percent"] = round(
            (float(row["loss_value"] or 0) / reusable_loss_max) * 100, 2
        ) if reusable_loss_max else 0.0
    reusable_loss_summary = {
        "loss_value": round(
            sum(float(row.loss_value or 0) for row in reusable_loss_counts), 2
        ),
        "lost_units": sum(int(row.lost_quantity or 0) for row in reusable_loss_counts),
        "recovered_units": sum(
            int(row.recovered_quantity or 0) for row in reusable_loss_counts
        ),
        "count_events": len(reusable_loss_counts),
    }
    reusable_policy_loss_query = (
        ReusableInventoryLossEvent.query.options(
            joinedload(ReusableInventoryLossEvent.asset),
            joinedload(ReusableInventoryLossEvent.responsible_user),
            joinedload(ReusableInventoryLossEvent.created_by),
            joinedload(ReusableInventoryLossEvent.allocations).joinedload(
                ReusableInventoryLossAllocation.user
            ),
        )
        .filter(
            ReusableInventoryLossEvent.loss_date >= reusable_loss_from,
            ReusableInventoryLossEvent.loss_date <= reusable_loss_to,
        )
    )
    if reusable_loss_area != "all":
        reusable_policy_loss_query = reusable_policy_loss_query.filter(
            ReusableInventoryLossEvent.area_scope_snapshot == reusable_loss_area
        )
    if reusable_loss_asset_id:
        reusable_policy_loss_query = reusable_policy_loss_query.filter(
            ReusableInventoryLossEvent.asset_id == reusable_loss_asset_id
        )
    reusable_policy_loss_rows = reusable_policy_loss_query.order_by(
        ReusableInventoryLossEvent.loss_date.desc(),
        ReusableInventoryLossEvent.id.desc(),
    ).limit(100).all()
    reusable_policy_allocations = [
        allocation
        for loss_event in reusable_policy_loss_rows
        for allocation in loss_event.allocations
    ]
    reusable_policy_summary = {
        "reported_value": round(
            sum(
                float(row.total_loss_value or 0)
                for row in reusable_policy_loss_rows
                if row.loss_type == "reported_breakage"
            ),
            2,
        ),
        "unreported_value": round(
            sum(
                float(row.total_loss_value or 0)
                for row in reusable_policy_loss_rows
                if row.loss_type == "unreported_shortage"
            ),
            2,
        ),
        "staff_charge": round(
            sum(float(row.staff_charge_total or 0) for row in reusable_policy_loss_rows),
            2,
        ),
        "cafe_share": round(
            sum(float(row.cafe_share_amount or 0) for row in reusable_policy_loss_rows),
            2,
        ),
        "pending_charge": round(
            sum(
                float(row.charge_amount or 0)
                for row in reusable_policy_allocations
                if row.settlement_status == "pending"
            ),
            2,
        ),
        "recovered_charge": round(
            sum(
                float(row.charge_amount or 0)
                for row in reusable_policy_allocations
                if row.settlement_status in {"deducted", "paid"}
            ),
            2,
        ),
    }
    reusable_loss_staff_options = [
        user
        for user in User.query.filter_by(active=True).order_by(User.full_name.asc()).all()
        if _is_staff_user(user)
        and (user.email or "").strip().lower()
        not in {"qr.guest@brownberries.local", "delivery.guest@brownberries.local"}
        and not (user.staff_profile and user.staff_profile.archived)
    ]
    selected_reusable_asset = None
    edit_asset_id = request.args.get("edit_asset_id", type=int) or 0
    if edit_asset_id:
        selected_reusable_asset = ReusableInventoryAsset.query.filter_by(
            id=edit_asset_id, active=True
        ).first()
    expense_logs = (
        InventoryExpenseLog.query.options(
            joinedload(InventoryExpenseLog.category),
            joinedload(InventoryExpenseLog.vendor),
            joinedload(InventoryExpenseLog.created_by),
        )
        .filter(
            InventoryExpenseLog.entry_date >= inventory_period_start,
            InventoryExpenseLog.entry_date <= inventory_period_end,
        )
        .order_by(InventoryExpenseLog.entry_date.desc(), InventoryExpenseLog.id.desc())
        .all()
    )
    if inventory_tracking_category_id:
        expense_logs = [row for row in expense_logs if row.category_id == inventory_tracking_category_id]
    filtered_items = _inventory_filtered_items(
        items,
        inventory_search,
        inventory_area,
        inventory_category_filter,
        inventory_type_filter,
        inventory_status_filter,
        inventory_settings,
    )
    purchases = (
        InventoryPurchase.query.options(
            joinedload(InventoryPurchase.lines).joinedload(InventoryPurchaseLine.item),
            joinedload(InventoryPurchase.vendor),
            joinedload(InventoryPurchase.created_by),
        )
        .order_by(InventoryPurchase.purchase_date.desc(), InventoryPurchase.id.desc())
        .limit(80)
        .all()
    )
    period_purchases = (
        InventoryPurchase.query.options(
            joinedload(InventoryPurchase.lines).joinedload(InventoryPurchaseLine.item),
            joinedload(InventoryPurchase.vendor),
            joinedload(InventoryPurchase.created_by),
        )
        .filter(
            InventoryPurchase.purchase_date >= inventory_period_start,
            InventoryPurchase.purchase_date <= inventory_period_end,
        )
        .all()
    )
    period_reusable_purchases = (
        ReusableInventoryPurchase.query.options(
            joinedload(ReusableInventoryPurchase.asset),
            joinedload(ReusableInventoryPurchase.created_by),
        )
        .filter(
            ReusableInventoryPurchase.purchase_date >= inventory_period_start,
            ReusableInventoryPurchase.purchase_date <= inventory_period_end,
        )
        .all()
    )
    wastage_rows = InventoryWastage.query.order_by(InventoryWastage.wastage_date.desc(), InventoryWastage.id.desc()).limit(120).all()
    purchase_todos_active, _ = _purchase_todo_payloads(include_history=False)
    purchase_prefill_map: dict[int, float] = {}
    for row in purchase_todos_active:
        if (
            row["status"] == "open"
            and row.get("inventory_item_id")
            and row.get("quantity_amount") is not None
        ):
            item_id = int(row["inventory_item_id"])
            purchase_prefill_map[item_id] = round(
                purchase_prefill_map.get(item_id, 0.0)
                + float(row["quantity_amount"] or 0),
                3,
            )
    edit_item_id = request.args.get("edit_item_id", type=int)
    selected_item = InventoryItem.query.get(edit_item_id) if edit_item_id else (filtered_items[0] if filtered_items else None)
    edit_vendor_id = request.args.get("edit_vendor_id", type=int)
    selected_vendor = InventoryVendor.query.get(edit_vendor_id) if edit_vendor_id else (vendors[0] if vendors else None)
    edit_category_id = request.args.get("edit_category_id", type=int)
    selected_category = InventoryCategory.query.get(edit_category_id) if edit_category_id else (inventory_categories_all[0] if inventory_categories_all else None)

    category_stats = []
    for cat in inventory_categories_all:
        cat_items = [
            x
            for x in items
            if (_inventory_item_category_name(x) or "").lower() == cat.name.lower()
        ]
        stock_value = round(sum(float(x.current_amount or 0) * float(x.purchase_price or 0) for x in cat_items), 2)
        category_stats.append({"category": cat, "item_count": len(cat_items), "stock_value": stock_value})

    item_status_map = {x.id: _inventory_item_status(x, inventory_settings) for x in items}
    item_stock_band_map = {
        x.id: _inventory_stock_band(x, inventory_settings) for x in items
    }
    low_stock_items = [x for x in items if item_status_map[x.id] == "deficit"]
    overstock_items = [x for x in items if item_status_map[x.id] == "overstock"]
    unconfigured_stock_items = [x for x in items if item_status_map[x.id] == "unconfigured"]
    items_without_vendor = [x for x in items if not x.vendor_id]
    total_stock_value = round(sum(float(x.current_amount or 0) * float(x.purchase_price or 0) for x in items), 2)
    today_purchase_spend = round(
        sum(float(p.total_amount or 0) for p in purchases if p.purchase_date == date.today()),
        2,
    )
    today_wastage_value = round(
        sum(float(w.quantity or 0) * float((w.item.purchase_price if w.item else 0) or 0) for w in wastage_rows if w.wastage_date == date.today()),
        2,
    )

    expected_map, expected_unit_warnings = _inventory_expected_consumption_map(closing_date)
    inbound_map, explicit_wastage_map, opening_hints = _inventory_closing_activity_maps(
        closing_date
    )
    current_closings, previous_closings = _inventory_closing_snapshots(closing_date)
    daily_rows = []
    for item in items:
        existing = current_closings.get(item.id)
        prev_row = previous_closings.get(item.id)
        opening = (
            float(existing.opening_stock)
            if existing
            else (
                float(prev_row.closing_stock)
                if prev_row
                else float(opening_hints.get(item.id, item.current_amount or 0))
            )
        )
        current_for_band = (
            float(existing.closing_stock) if existing else float(item.current_amount or 0)
        )
        band = stock_band(
            current_for_band,
            item.required_amount,
            inventory_settings["stock_tolerance_percent"],
        )
        preview_metrics = closing_metrics(
            opening_stock=opening,
            inbound_amount=inbound_map.get(item.id, 0),
            closing_stock=current_for_band,
            expected_consumption=expected_map.get(item.id, 0),
            explicit_wastage=explicit_wastage_map.get(item.id, 0),
            unit_price=item.purchase_price,
        )
        metrics = {
            "physical_consumption": float(existing.consumed_amount or 0),
            "expected_consumption": float(existing.expected_consumption_amount or 0),
            "explicit_wastage": float(existing.explicit_wastage_amount or 0),
            "variance": float(existing.variance_amount or 0),
            "unexplained_variance": float(existing.unexplained_variance_amount or 0),
            "unexplained_wastage_value": float(existing.variance_value or 0),
        } if existing else preview_metrics
        warning_base = max(float(metrics["expected_consumption"] or 0), 0.001)
        daily_rows.append({
            "item": item,
            "opening": opening,
            "existing": existing,
            "inbound": float(existing.inbound_amount or 0) if existing else float(inbound_map.get(item.id, 0)),
            "metrics": metrics,
            "band": band,
            "unit_warnings": sorted(set(expected_unit_warnings.get(item.id, []))),
            "variance_warning": bool(
                existing
                and abs(float(metrics["unexplained_variance"] or 0))
                >= warning_base
                * inventory_settings["variance_warning_percent"]
                / 100
            ),
        })
    daily_rows_grouped = {}
    for row in daily_rows:
        key = _inventory_item_category_name(row["item"]) or "Uncategorized"
        daily_rows_grouped.setdefault(key, []).append(row)

    closing_summary = {
        "configured": sum(row["band"]["status"] != "unconfigured" for row in daily_rows),
        "deficit": sum(row["band"]["status"] == "deficit" for row in daily_rows),
        "overstock": sum(row["band"]["status"] == "overstock" for row in daily_rows),
        "adequate": sum(row["band"]["status"] == "adequate" for row in daily_rows),
        "unconfigured": sum(row["band"]["status"] == "unconfigured" for row in daily_rows),
        "suggested_purchase_value": round(
            sum(
                row["band"]["suggested_purchase"]
                * float(row["item"].purchase_price or 0)
                for row in daily_rows
            ),
            2,
        ),
        "unexplained_wastage_value": round(
            sum(max(0.0, float(row["metrics"]["unexplained_wastage_value"] or 0)) for row in daily_rows),
            2,
        ),
    }

    usage_start_date = closing_date - timedelta(days=29)
    usage_rows = InventoryDailyClosing.query.filter(
        InventoryDailyClosing.closing_date >= usage_start_date,
        InventoryDailyClosing.closing_date <= closing_date,
    ).all()
    usage_by_item: dict[int, list[float]] = {}
    for closing in usage_rows:
        physical = max(0.0, float(closing.consumed_amount or 0))
        if physical > 0:
            usage_by_item.setdefault(closing.item_id, []).append(physical)
    item_coverage_map = {}
    coverage_rows = []
    for item in items:
        samples = usage_by_item.get(item.id, [])
        learned_usage = (
            sum(samples) / len(samples)
            if samples
            else float(item.average_daily_usage or 0)
        )
        coverage = coverage_metrics(
            current_amount=item.current_amount,
            adequate_amount=item.required_amount,
            average_daily_usage=learned_usage,
            shelf_life_days=item.shelf_life_days,
        )
        coverage["learned_daily_usage"] = round(learned_usage, 3)
        item_coverage_map[item.id] = coverage
        coverage_rows.append({"item": item, **coverage})
    spoilage_risk_rows = sorted(
        [row for row in coverage_rows if row["spoilage_risk"]],
        key=lambda row: (row["coverage_days"] or 0) - (row["shelf_life_days"] or 0),
        reverse=True,
    )[:20]

    period_closing_rows = (
        InventoryDailyClosing.query.options(joinedload(InventoryDailyClosing.item))
        .filter(
            InventoryDailyClosing.closing_date >= inventory_period_start,
            InventoryDailyClosing.closing_date <= inventory_period_end,
        )
        .all()
    )
    efficiency_by_date = {}
    closing_variance_rows = []
    tracked_category_name = next(
        (
            row.name.strip().lower()
            for row in categories
            if row.id == inventory_tracking_category_id
        ),
        None,
    )
    for closing in period_closing_rows:
        item = closing.item
        if not item:
            continue
        if tracked_category_name and (item.category_name or "").strip().lower() != tracked_category_name:
            continue
        unit_price = max(0.0, float(item.purchase_price or 0))
        data = efficiency_by_date.setdefault(
            closing.closing_date,
            {"actual_value": 0.0, "expected_value": 0.0, "explicit_waste_value": 0.0, "unexplained_value": 0.0},
        )
        data["actual_value"] += max(0.0, float(closing.consumed_amount or 0)) * unit_price
        data["expected_value"] += max(0.0, float(closing.expected_consumption_amount or 0)) * unit_price
        data["explicit_waste_value"] += max(0.0, float(closing.explicit_wastage_amount or 0)) * unit_price
        data["unexplained_value"] += max(0.0, float(closing.unexplained_variance_amount or 0)) * unit_price
        if abs(float(closing.unexplained_variance_amount or 0)) > 0:
            closing_variance_rows.append(
                {
                    "date": closing.closing_date,
                    "item": item,
                    "actual": round(float(closing.consumed_amount or 0), 3),
                    "expected": round(float(closing.expected_consumption_amount or 0), 3),
                    "explicit_wastage": round(float(closing.explicit_wastage_amount or 0), 3),
                    "unexplained": round(float(closing.unexplained_variance_amount or 0), 3),
                    "value": round(max(0.0, float(closing.unexplained_variance_amount or 0)) * unit_price, 2),
                }
            )
    closing_efficiency_timeline = []
    cursor = inventory_period_start
    while cursor <= inventory_period_end:
        values = efficiency_by_date.get(cursor, {})
        closing_efficiency_timeline.append(
            {
                "date": cursor.strftime("%d %b"),
                "actual_value": round(values.get("actual_value", 0.0), 2),
                "expected_value": round(values.get("expected_value", 0.0), 2),
                "explicit_waste_value": round(values.get("explicit_waste_value", 0.0), 2),
                "unexplained_value": round(values.get("unexplained_value", 0.0), 2),
            }
        )
        cursor += timedelta(days=1)
    closing_variance_rows.sort(key=lambda row: (row["value"], abs(row["unexplained"])), reverse=True)
    closing_variance_rows = closing_variance_rows[:25]

    vendor_purchase_map = {}
    for purchase in purchases:
        if purchase.vendor_id:
            data = vendor_purchase_map.setdefault(purchase.vendor_id, {"count": 0, "spend": 0.0})
            data["count"] += 1
            data["spend"] = round(data["spend"] + float(purchase.total_amount or 0), 2)

    top_stock_value_items = sorted(
        items,
        key=lambda x: float(x.current_amount or 0) * float(x.purchase_price or 0),
        reverse=True,
    )[:8]
    top_consumption_rows = sorted(
        daily_rows,
        key=lambda x: float(x["metrics"]["physical_consumption"] or 0),
        reverse=True,
    )[:8]
    recent_purchase_lines = (
        InventoryPurchaseLine.query.options(joinedload(InventoryPurchaseLine.item), joinedload(InventoryPurchaseLine.purchase))
        .order_by(InventoryPurchaseLine.created_at.desc())
        .limit(12)
        .all()
    )

    inventory_analytics = {
        "total_items": len(items),
        "low_stock_count": len(low_stock_items),
        "overstock_count": len(overstock_items),
        "adequate_stock_count": sum(status == "adequate" for status in item_status_map.values()),
        "unconfigured_stock_count": len(unconfigured_stock_items),
        "unassigned_vendor_count": len(items_without_vendor),
        "total_stock_value": total_stock_value,
        "today_purchase_spend": today_purchase_spend,
        "today_wastage_value": today_wastage_value,
        "closing_consumption_value": round(
            sum(
                max(0.0, float(row["metrics"]["physical_consumption"] or 0))
                * float(row["item"].purchase_price or 0)
                for row in daily_rows
            ),
            2,
        ),
        "closing_expected_value": round(
            sum(
                max(0.0, float(row["metrics"]["expected_consumption"] or 0))
                * float(row["item"].purchase_price or 0)
                for row in daily_rows
            ),
            2,
        ),
        "to_purchase_count": len([row for row in purchase_todos_active if row["status"] != "purchased"]),
    }

    category_spend_map = {cat.id: 0.0 for cat in categories}
    category_entry_count_map = {cat.id: 0 for cat in categories}
    timeline_map: dict[date, float] = {}
    for log_row in expense_logs:
        category_spend_map[log_row.category_id] = round(category_spend_map.get(log_row.category_id, 0.0) + float(log_row.amount or 0), 2)
        category_entry_count_map[log_row.category_id] = category_entry_count_map.get(log_row.category_id, 0) + 1
        timeline_map[log_row.entry_date] = round(timeline_map.get(log_row.entry_date, 0.0) + float(log_row.amount or 0), 2)

    category_id_by_name = {
        row.name.strip().lower(): row.id
        for row in categories
        if (row.name or "").strip()
    }
    period_purchase_expense = 0.0
    period_reusable_purchase_expense = 0.0
    purchase_expense_by_workstation: dict[str, float] = {}
    purchase_ledger_rows = []
    purchase_funding_totals = {"cafe_operations": 0.0, "owner_personal": 0.0}
    for purchase in period_purchases:
        matching_lines = [
            line
            for line in purchase.lines
            if line.item
            and (
                not tracked_category_name
                or (line.item.category_name or "").strip().lower() == tracked_category_name
            )
        ]
        if tracked_category_name:
            purchase_amount = round(sum(float(line.line_total or 0) for line in matching_lines), 2)
        else:
            purchase_amount = round(float(purchase.total_amount or 0), 2)
        if purchase_amount <= 0:
            continue
        period_purchase_expense = round(period_purchase_expense + purchase_amount, 2)
        timeline_map[purchase.purchase_date] = round(
            timeline_map.get(purchase.purchase_date, 0.0) + purchase_amount,
            2,
        )
        funding_key = (
            purchase.funding_source
            if purchase.funding_source in purchase_funding_totals
            else "cafe_operations"
        )
        purchase_funding_totals[funding_key] = round(
            purchase_funding_totals[funding_key] + purchase_amount,
            2,
        )
        for line in matching_lines:
            line_amount = round(float(line.line_total or 0), 2)
            category_id = category_id_by_name.get(
                (line.item.category_name or "").strip().lower()
            )
            if category_id:
                category_spend_map[category_id] = round(
                    category_spend_map.get(category_id, 0.0) + line_amount,
                    2,
                )
                category_entry_count_map[category_id] = category_entry_count_map.get(category_id, 0) + 1
            station_slug = _normalize_inventory_workstation_slug(line.item.area)
            purchase_expense_by_workstation[station_slug] = round(
                purchase_expense_by_workstation.get(station_slug, 0.0) + line_amount,
                2,
            )
        if not tracked_category_name:
            tax_amount = max(0.0, float(purchase.tax_amount or 0))
            purchase_expense_by_workstation["unassigned"] = round(
                purchase_expense_by_workstation.get("unassigned", 0.0) + tax_amount,
                2,
            )
        purchase_ledger_rows.append(
            {
                "sort_date": purchase.purchase_date,
                "expense_date": purchase.purchase_date.strftime("%d %b %Y"),
                "source": f"Purchase #{purchase.id}",
                "category_name": "Inventory purchase" if not tracked_category_name else tracked_category_name.title(),
                "vendor_name": purchase.vendor.name if purchase.vendor else "Other",
                "amount": purchase_amount,
                "transaction_mode": (purchase.payment_mode or "upi").upper(),
                "funding_source": "Owner personal" if purchase.funding_source == "owner_personal" else "Cafe operations",
                "logged_by": purchase.created_by.full_name if purchase.created_by else "-",
                "workstation_name": "Allocated by purchased item",
                "logged_at_ist": _format_ist(purchase.created_at, "%d %b %Y, %I:%M:%S %p"),
                "note": purchase.note or purchase.invoice_number or "",
            }
        )

    period_stock_purchase_expense = period_purchase_expense
    if not tracked_category_name:
        for reusable_purchase in period_reusable_purchases:
            purchase_amount = round(float(reusable_purchase.total_amount or 0), 2)
            if purchase_amount <= 0:
                continue
            period_reusable_purchase_expense = round(
                period_reusable_purchase_expense + purchase_amount, 2
            )
            period_purchase_expense = round(
                period_purchase_expense + purchase_amount, 2
            )
            timeline_map[reusable_purchase.purchase_date] = round(
                timeline_map.get(reusable_purchase.purchase_date, 0.0)
                + purchase_amount,
                2,
            )
            funding_key = (
                reusable_purchase.funding_source
                if reusable_purchase.funding_source in purchase_funding_totals
                else "cafe_operations"
            )
            purchase_funding_totals[funding_key] = round(
                purchase_funding_totals[funding_key] + purchase_amount, 2
            )
            asset_scope = reusable_purchase.area_scope_snapshot or (
                reusable_purchase.asset.area_scope
                if reusable_purchase.asset
                else "cafe"
            )
            station_slug = "unassigned"
            if asset_scope.startswith("station:"):
                station_slug = _normalize_inventory_workstation_slug(
                    asset_scope.split(":", 1)[1]
                )
            purchase_expense_by_workstation[station_slug] = round(
                purchase_expense_by_workstation.get(station_slug, 0.0)
                + purchase_amount,
                2,
            )
            purchase_ledger_rows.append(
                {
                    "sort_date": reusable_purchase.purchase_date,
                    "expense_date": reusable_purchase.purchase_date.strftime("%d %b %Y"),
                    "source": f"Reusable purchase #{reusable_purchase.id}",
                    "category_name": "Reusable assets",
                    "vendor_name": "Other",
                    "amount": purchase_amount,
                    "transaction_mode": (reusable_purchase.payment_mode or "upi").upper(),
                    "funding_source": "Owner personal"
                    if reusable_purchase.funding_source == "owner_personal"
                    else "Cafe operations",
                    "logged_by": reusable_purchase.created_by.full_name
                    if reusable_purchase.created_by
                    else "-",
                    "workstation_name": _reusable_area_label(asset_scope),
                    "logged_at_ist": _format_ist(
                        reusable_purchase.created_at, "%d %b %Y, %I:%M:%S %p"
                    ),
                    "note": reusable_purchase.note
                    or (
                        reusable_purchase.asset.name
                        if reusable_purchase.asset
                        else "Reusable item"
                    ),
                }
            )

    category_spend_rows = []
    for cat in categories:
        total = round(category_spend_map.get(cat.id, 0.0), 2)
        if inventory_tracking_category_id and cat.id != inventory_tracking_category_id:
            continue
        category_spend_rows.append(
            {
                "category": cat,
                "amount": total,
                "entry_count": category_entry_count_map.get(cat.id, 0),
            }
        )
    category_spend_rows.sort(key=lambda row: row["amount"], reverse=True)
    max_category_spend = max([row["amount"] for row in category_spend_rows], default=0.0)

    timeline_rows = []
    cursor = inventory_period_start
    while cursor <= inventory_period_end:
        timeline_rows.append({"date": cursor, "amount": round(timeline_map.get(cursor, 0.0), 2)})
        cursor += timedelta(days=1)
    max_timeline_amount = max([row["amount"] for row in timeline_rows], default=0.0)

    paid_orders = (
        CafeOrder.query.options(joinedload(CafeOrder.order_items).joinedload(CafeOrderItem.menu_item))
        .filter(
            CafeOrder.status == "paid",
            db.func.coalesce(CafeOrder.paid_at, CafeOrder.created_at) >= movement_start_utc,
            db.func.coalesce(CafeOrder.paid_at, CafeOrder.created_at) < movement_end_utc,
        )
        .all()
    )
    period_revenue = 0.0
    workstation_sales = {row["slug"]: 0.0 for row in _stats_station_registry(include_unassigned=True)}
    for order in paid_orders:
        revenue_dt = order.paid_at or order.created_at
        revenue_local = _ist_from_utc_naive(revenue_dt)
        if not revenue_local:
            continue
        revenue_date = revenue_local.date()
        if inventory_period_start <= revenue_date <= inventory_period_end:
            period_revenue = round(period_revenue + float(order.total_amount or 0), 2)
            for order_item in order.order_items:
                if (order_item.approval_status or "pending") == "rejected" or not order_item.menu_item:
                    continue
                station_slug = _station_slug_for_stats(order_item.menu_item.prep_station)
                workstation_sales[station_slug] = round(
                    workstation_sales.get(station_slug, 0.0)
                    + float(order_item.unit_price or 0) * int(order_item.quantity or 0),
                    2,
                )

    manual_period_expense = round(sum(float(row.amount or 0) for row in expense_logs), 2)
    total_period_expense = round(manual_period_expense + period_purchase_expense, 2)
    manual_funding_totals = {"cafe_operations": 0.0, "owner_personal": 0.0}
    for row in expense_logs:
        funding_key = (
            row.funding_source
            if row.funding_source in manual_funding_totals
            else "cafe_operations"
        )
        manual_funding_totals[funding_key] = round(
            manual_funding_totals[funding_key] + float(row.amount or 0),
            2,
        )
    expense_funding_totals = {
        key: round(manual_funding_totals[key] + purchase_funding_totals[key], 2)
        for key in manual_funding_totals
    }
    expense_vs_earning = {
        "expense": total_period_expense,
        "manual_expense": manual_period_expense,
        "purchase_expense": period_purchase_expense,
        "stock_purchase_expense": period_stock_purchase_expense,
        "reusable_purchase_expense": period_reusable_purchase_expense,
        "revenue": period_revenue,
        "difference": round(period_revenue - total_period_expense, 2),
        "cafe_funded": expense_funding_totals["cafe_operations"],
        "owner_funded": expense_funding_totals["owner_personal"],
    }
    workstation_expenses = {row["slug"]: 0.0 for row in _stats_station_registry(include_unassigned=True)}
    for log_row in expense_logs:
        station_slug = (log_row.workstation_slug or "unassigned").strip().lower() or "unassigned"
        workstation_expenses[station_slug] = round(
            workstation_expenses.get(station_slug, 0.0) + float(log_row.amount or 0),
            2,
        )
    for station_slug, amount in purchase_expense_by_workstation.items():
        workstation_expenses[station_slug] = round(
            workstation_expenses.get(station_slug, 0.0) + amount,
            2,
        )
    workstation_financial_rows = []
    for station in _stats_station_registry(include_unassigned=True):
        sales = round(workstation_sales.get(station["slug"], 0.0), 2)
        expenses = round(workstation_expenses.get(station["slug"], 0.0), 2)
        workstation_financial_rows.append(
            {
                "slug": station["slug"],
                "label": station["label"],
                "sales": sales,
                "expenses": expenses,
                "net": round(sales - expenses, 2),
                "expense_pct": round((expenses / sales) * 100, 2) if sales else 0.0,
                "color": station["color"],
            }
        )
    _, purchase_by_workstation = _purchase_request_summaries(
        purchase_todos_active
    )
    average_daily_expense = round(total_period_expense / max((inventory_period_end - inventory_period_start).days + 1, 1), 2)
    manual_ledger_rows = [
        {
            "sort_date": row.entry_date,
            "expense_date": row.entry_date.strftime("%d %b %Y"),
            "source": "Manual expense",
            "category_name": row.category.name if row.category else "-",
            "vendor_name": row.vendor.name if row.vendor else "Other",
            "amount": round(float(row.amount or 0), 2),
            "transaction_mode": (
                "UPI"
                if (row.transaction_mode or "").strip().lower() in {"", "qr", "upi"}
                else (row.transaction_mode or "").strip().upper()
            ),
            "funding_source": "Owner personal" if row.funding_source == "owner_personal" else "Cafe operations",
            "logged_by": row.created_by.full_name if row.created_by else "-",
            "workstation_name": _workstation_display_name(row.workstation_slug),
            "logged_at_ist": _format_ist(row.created_at, "%d %b %Y, %I:%M:%S %p"),
            "note": row.note or "",
        }
        for row in expense_logs
    ]
    recent_expense_logs = sorted(
        manual_ledger_rows + purchase_ledger_rows,
        key=lambda row: row["sort_date"],
        reverse=True,
    )[:20]

    return render_template(
        "cafe/inventory.html",
        section=section,
        categories=categories,
        inventory_categories_all=inventory_categories_all,
        item_categories=item_categories,
        category_stats=category_stats,
        vendors=vendors,
        items=items,
        purchases=purchases,
        recent_purchase_lines=recent_purchase_lines,
        wastage_rows=wastage_rows,
        low_stock_items=low_stock_items,
        overstock_items=overstock_items,
        unconfigured_stock_items=unconfigured_stock_items,
        items_without_vendor=items_without_vendor,
        daily_rows=daily_rows,
        daily_rows_grouped=daily_rows_grouped,
        closing_summary=closing_summary,
        closing_date=closing_date,
        inventory_analytics=inventory_analytics,
        filtered_items=filtered_items,
        selected_item=selected_item,
        selected_vendor=selected_vendor,
        selected_category=selected_category,
        inventory_search=inventory_search,
        inventory_period=inventory_period,
        inventory_period_options=_inventory_period_options(),
        inventory_period_start=inventory_period_start,
        inventory_period_end=inventory_period_end,
        inventory_tracking_category_id=inventory_tracking_category_id,
        workstation_options=_all_workstations(),
        inventory_area=inventory_area,
        inventory_area_options=inventory_area_options,
        inventory_area_name_map=inventory_area_name_map,
        inventory_category_filter=inventory_category_filter,
        inventory_status_filter=inventory_status_filter,
        inventory_type_filter=inventory_type_filter,
        inventory_item_type_options=INVENTORY_ITEM_TYPE_OPTIONS,
        inventory_category_icon_options=INVENTORY_CATEGORY_ICON_OPTIONS,
        inventory_category_icon_map={key: {"label": label, "glyph": glyph} for key, label, glyph in INVENTORY_CATEGORY_ICON_OPTIONS},
        inventory_category_color_options=INVENTORY_CATEGORY_COLOR_OPTIONS,
        inventory_settings=inventory_settings,
        item_status_map=item_status_map,
        item_stock_band_map=item_stock_band_map,
        item_coverage_map=item_coverage_map,
        spoilage_risk_rows=spoilage_risk_rows,
        closing_efficiency_timeline=closing_efficiency_timeline,
        closing_variance_rows=closing_variance_rows,
        item_category_display_map={x.id: _inventory_item_category_name(x) for x in items},
        top_stock_value_items=top_stock_value_items,
        top_consumption_rows=top_consumption_rows,
        vendor_purchase_map=vendor_purchase_map,
        expense_logs=expense_logs,
        recent_expense_logs=recent_expense_logs,
        movement_rows=movement_rows,
        movement_summary=movement_summary,
        movement_time_map=movement_time_map,
        purchase_todos_active=purchase_todos_active,
        purchase_prefill_map=purchase_prefill_map,
        category_spend_rows=category_spend_rows,
        max_category_spend=max_category_spend,
        timeline_rows=timeline_rows,
        max_timeline_amount=max_timeline_amount,
        expense_vs_earning=expense_vs_earning,
        average_daily_expense=average_daily_expense,
        workstation_financial_rows=workstation_financial_rows,
        purchase_by_workstation=purchase_by_workstation,
        reusable_area_options=reusable_area_options,
        reusable_area_labels=reusable_area_labels,
        reusable_area_filter=reusable_area_filter,
        reusable_search=reusable_search,
        reusable_purchase_from=reusable_purchase_from,
        reusable_purchase_to=reusable_purchase_to,
        reusable_assets_all=ReusableInventoryAsset.query.filter_by(active=True).order_by(
            ReusableInventoryAsset.name.asc()
        ).all(),
        reusable_asset_rows=reusable_asset_rows,
        reusable_summary=reusable_summary,
        reusable_composition_chart=reusable_composition_chart,
        reusable_loss_from=reusable_loss_from,
        reusable_loss_to=reusable_loss_to,
        reusable_loss_area=reusable_loss_area,
        reusable_loss_asset_id=reusable_loss_asset_id,
        reusable_loss_counts=reusable_loss_counts[:100],
        reusable_loss_chart=reusable_loss_chart,
        reusable_loss_summary=reusable_loss_summary,
        reusable_policy_loss_rows=reusable_policy_loss_rows,
        reusable_policy_summary=reusable_policy_summary,
        reusable_loss_staff_options=reusable_loss_staff_options,
        selected_reusable_asset=selected_reusable_asset,
        can_manage_reusable_losses=bool(
            g.current_user
            and g.current_user.has_any_role(
                "owner", "admin", "manager", "inventory_manager"
            )
        ),
        can_manage_inventory_settings=bool(
            g.current_user
            and g.current_user.has_any_role(
                "owner", "admin", "manager", "inventory_manager"
            )
        ),
    )


def _dashboard_report(export=False):
    from . import stat_reports
    section = request.args.get("section", "overview")
    if section not in stat_reports.SECTIONS:
        section = "overview"
    selected = request.args.get("item_id", type=int) if section == "items" else None
    if selected is not None:
        MenuItem.query.get_or_404(selected)
    payload = _build_stats_payload(_parse_stats_filters(request.args), section=section, export=export,
                                   selected=selected)
    return payload, payload["section_report"]


@bp.route("/stats")
@roles_required("admin", "manager")
@limit_reports
def stats():
    from .stat_reports import SECTIONS
    payload, report = _dashboard_report()
    category_options = _stats_category_options()
    return render_template(
        "cafe/stats.html",
        sections=SECTIONS, report=report, section=report["section"],
        item_choices=MenuItem.query.with_entities(MenuItem.id, MenuItem.name, MenuItem.is_deleted)
            .filter_by(is_deleted=False).order_by(MenuItem.name).all() if report["section"]=="items" else [],
        chart_data={key: payload[key] for key in ("filters", "item_analytics", "category_analytics",
                    "orders_analytics", "kitchen_vs_barista", "revenue")},
        stats_payload=payload,
        filters=payload["filters"],
        category_options=category_options,
        sales_source_options=_stats_sales_source_options(),
    )


@bp.route("/stats/export")
@roles_required("admin", "manager")
@limit_reports
def export_stats():
    from . import stat_reports
    is_pdf = request.args.get("format") == "pdf"
    payload, report = _dashboard_report(export=not is_pdf)
    filters = payload["filters"]
    start, end = stat_reports.dates(payload)
    filename = f"cafe_{report['section']}_{start}_{end}"
    if is_pdf:
        return Response(stat_reports.pdf(report, payload), mimetype="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})
    if report["section"] != "overview":
        subset = Workbook(write_only=True)
        stat_reports.excel(subset, report, payload)
        from io import BytesIO
        stream = BytesIO()
        subset.save(stream)
        return Response(stream.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'})
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Orders")
    stat_reports.append_row(ws,
        [
            "Order",
            "Table",
            "Order Type",
            "Sales Source Mix",
            "Status",
            "Payment Type",
            "Subtotal",
            "Packaging",
            "Delivery",
            "Total",
            "Created At",
        ]
    )
    for order in payload["orders"]:
        stat_reports.append_row(ws,
            [
                order["code"],
                order["table"],
                order["order_type_label"],
                order["sales_source_mix"],
                order["status"],
                order["payment_type"],
                order["line_subtotal"],
                order["packaging_charge"],
                order["delivery_charge"],
                order["total_amount"],
                order["created_at"],
            ]
        )
    ws2 = wb.create_sheet(title="Top Items")
    stat_reports.append_row(ws2, ["Rank", "Item", "Category", "Qty", "Revenue", "Avg Price", "Contribution %"])
    for row in payload["item_analytics"]["top_items"]:
        stat_reports.append_row(ws2,
            [
                row["rank"],
                row["name"],
                row["category"],
                row["qty"],
                row["revenue"],
                row["avg_price"],
                row["contribution_pct"],
            ]
        )
    ws3 = wb.create_sheet(title="Summary")
    stat_reports.append_row(ws3, ["Period", payload["period"]["label"]])
    stat_reports.append_row(ws3, ["Preset", filters["preset"]])
    stat_reports.append_row(ws3, ["Sales Source", filters["salesSource"]])
    stat_reports.append_row(ws3, ["Order Type", filters["orderType"]])
    stat_reports.append_row(ws3, ["Category", filters["category"]])
    stat_reports.append_row(ws3, [])
    kpi = payload["summary"]
    stat_reports.append_row(ws3, ["Total Sales", kpi["revenue"]["total_sales"]])
    partners_sheet = wb.create_sheet("Partner deliveries")
    stat_reports.append_row(partners_sheet, ["Business", "Orders", "Net sales", "Guest discounts", "Commission"])
    for business in kpi["partners"]:
        stat_reports.append_row(partners_sheet, [business[key] for key in ("name", "orders", "sales", "discounts", "commission")])
    stat_reports.append_row(ws3, ["Coupon Discounts", kpi["revenue"]["coupon_discounts"]])
    for key in ("partner_sales", "partner_count", "partner_discounts", "partner_commission"):
        stat_reports.append_row(ws3, [key.replace("_", " ").title(), kpi["revenue"][key]])
    stat_reports.append_row(ws3, ["Total Orders", kpi["revenue"]["total_orders"]])
    stat_reports.append_row(ws3, ["Average Order Value", kpi["revenue"]["average_order_value"]])
    stat_reports.append_row(ws3, ["Total Payments Collected", kpi["payments"]["total_collected"]])
    for payment in kpi["payments"]["rows"]:
        stat_reports.append_row(ws3, [f'{payment["label"]} Payments', payment["amount"]])
    stat_reports.append_row(ws3, ["Payment basis", "Paid order totals including service charge; category/workstation filters are proportionally allocated."])
    for row in kpi["operations"]["workstation_rows"]:
        stat_reports.append_row(ws3, [f'{row["label"]} Sales', row["sales"]])
    ws4 = wb.create_sheet(title="Sales Patterns")
    stat_reports.append_row(ws4, ["Day of Week", "Revenue", "Orders"])
    weekday_data = payload["orders_analytics"]["weekday_sales"]
    for label, revenue, orders_count in zip(weekday_data["labels"], weekday_data["revenue"], weekday_data["orders"]):
        stat_reports.append_row(ws4, [label, revenue, orders_count])
    stat_reports.append_row(ws4, [])
    stat_reports.append_row(ws4, ["Week of Month", "Revenue", "Orders"])
    week_data = payload["orders_analytics"]["week_of_month_sales"]
    for label, revenue, orders_count in zip(week_data["labels"], week_data["revenue"], week_data["orders"]):
        stat_reports.append_row(ws4, [label, revenue, orders_count])
    ws5 = wb.create_sheet(title="Responsibility")
    stat_reports.append_row(ws5, ["Staff Member", "Assigned Dishes", "Mapped Recipes", "Quantity Sold", "Paid Sales", "Contribution %"])
    for row in payload["item_analytics"]["responsibility"]:
        stat_reports.append_row(ws5, [row["name"], row["assigned_dishes"], row["recipe_mapped_dishes"], row["sold_qty"], row["sales"], row["contribution_pct"]])
    stat_reports.excel(wb, report, payload)
    from io import BytesIO

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return Response(
        output.getvalue(),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}.xlsx"',
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    )


@bp.route("/reviews")
@roles_required("admin")
def review_summary():
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    table_filter = request.args.get("table_id", type=int)
    today_ist = datetime.now(IST_TZ).date()
    default_start = today_ist - timedelta(days=29)
    start_value = _parse_date_only(start_date) or default_start
    end_value = _parse_date_only(end_date) or today_ist
    if end_value < start_value:
        start_value, end_value = end_value, start_value
    payload = _build_review_summary_payload(start_value, end_value, table_filter)
    return render_template(
        "cafe/review_summary.html",
        table_options=CafeTable.query.filter_by(active=True).order_by(CafeTable.name.asc()).all(),
        selected_table_id=table_filter,
        start_date=start_value.isoformat(),
        end_date=end_value.isoformat(),
        export_url=url_for(
            "cafe.review_summary_export",
            start_date=start_value.isoformat(),
            end_date=end_value.isoformat(),
            table_id=table_filter,
        ),
        **payload,
    )


def _build_review_summary_payload(start_value: date, end_value: date, table_filter: int | None):
    if end_value < start_value:
        start_value, end_value = end_value, start_value
    start_dt = _utc_naive_from_ist(datetime.combine(start_value, time.min))
    end_dt = _utc_naive_from_ist(datetime.combine(end_value + timedelta(days=1), time.min))
    query = CafeFeedback.query.options(
        joinedload(CafeFeedback.table),
        joinedload(CafeFeedback.primary_order),
        joinedload(CafeFeedback.items),
        joinedload(CafeFeedback.items).joinedload(CafeFeedbackItem.menu_item),
    ).filter(
        CafeFeedback.submitted_at.is_not(None),
        CafeFeedback.submitted_at >= start_dt,
        CafeFeedback.submitted_at < end_dt,
    )
    if table_filter:
        query = query.filter(CafeFeedback.table_id == table_filter)
    feedback_entries = query.order_by(CafeFeedback.submitted_at.desc(), CafeFeedback.id.desc()).all()
    total_feedback_count = len(feedback_entries)
    average_service_rating = round(
        sum(int(entry.service_rating or 0) for entry in feedback_entries) / total_feedback_count,
        2,
    ) if total_feedback_count else 0.0
    item_rollup = {}
    table_rollup = {}
    day_rollup = {}
    chef_rollup = {}
    recent_reviews = []
    all_reviews = []
    source_rollup = {}
    total_item_ratings = 0
    total_item_score = 0
    reviews_with_comments = 0
    low_service_count = 0
    item_issue_count = 0
    positive_feedback_count = 0
    for chef in _chef_options(include_inactive=True):
        chef_rollup[chef.id] = {
            "chef_name": chef.full_name,
            "assigned_items": 0,
            "sales_total": 0.0,
            "sold_qty": 0,
            "review_count": 0,
            "rating_sum": 0,
            "complaint_count": 0,
        }
    for item in MenuItem.query.filter(
        MenuItem.chef_user_id.is_not(None),
        MenuItem.is_deleted.is_(False),
    ).all():
        row = chef_rollup.setdefault(
            item.chef_user_id,
            {
                "chef_name": item.chef.full_name if item.chef else "Unknown Staff",
                "assigned_items": 0,
                "sales_total": 0.0,
                "sold_qty": 0,
                "review_count": 0,
                "rating_sum": 0,
                "complaint_count": 0,
            },
        )
        row["assigned_items"] += 1
    paid_order_items = CafeOrderItem.query.options(
        joinedload(CafeOrderItem.menu_item),
        joinedload(CafeOrderItem.order),
    ).join(CafeOrder).filter(
        CafeOrder.status == "paid",
        CafeOrder.created_at >= start_dt,
        CafeOrder.created_at < end_dt,
    ).all()
    for order_item in paid_order_items:
        menu_item = order_item.menu_item
        if not menu_item or not menu_item.chef_user_id:
            continue
        row = chef_rollup.setdefault(
            menu_item.chef_user_id,
            {
                "chef_name": menu_item.chef.full_name if menu_item.chef else "Unknown Staff",
                "assigned_items": 0,
                "sales_total": 0.0,
                "sold_qty": 0,
                "review_count": 0,
                "rating_sum": 0,
                "complaint_count": 0,
            },
        )
        quantity = int(order_item.quantity or 0)
        row["sold_qty"] += quantity
        row["sales_total"] += float(order_item.unit_price or 0) * quantity
    for entry in feedback_entries:
        entry_day = _format_ist(entry.submitted_at or entry.created_at, "%Y-%m-%d")
        day_info = day_rollup.setdefault(entry_day, {"count": 0, "service_sum": 0, "item_sum": 0, "item_count": 0})
        day_info["count"] += 1
        service_rating = int(entry.service_rating or 0)
        day_info["service_sum"] += service_rating
        table_name = entry.table.name if entry.table else "Unknown"
        table_info = table_rollup.setdefault(
            table_name,
            {"count": 0, "service_sum": 0, "item_sum": 0, "item_count": 0, "low_service_count": 0, "item_issue_count": 0},
        )
        table_info["count"] += 1
        table_info["service_sum"] += service_rating
        source_label = (entry.source or "online").replace("_", " ").title()
        source_rollup[source_label] = source_rollup.get(source_label, 0) + 1
        has_comment = bool((entry.summary_text or "").strip())
        if has_comment:
            reviews_with_comments += 1
        if service_rating <= 2:
            low_service_count += 1
            table_info["low_service_count"] += 1
        raw_order_ids = []
        if entry.order_ids_json:
            try:
                parsed_order_ids = json.loads(entry.order_ids_json)
                if isinstance(parsed_order_ids, list):
                    raw_order_ids = [int(order_id) for order_id in parsed_order_ids if str(order_id).isdigit()]
            except Exception:
                raw_order_ids = []
        if not raw_order_ids and entry.primary_order_id:
            raw_order_ids = [int(entry.primary_order_id)]
        entry_item_ratings = []
        entry_items_preview = []
        entry_item_details = []
        for item in entry.items:
            item_rating = int(item.rating or 0)
            total_item_ratings += 1
            total_item_score += item_rating
            entry_item_ratings.append(item_rating)
            entry_items_preview.append(item.item_name)
            entry_item_details.append(
                {
                    "name": item.item_name,
                    "rating": item_rating,
                    "size_label": item.size_label or "",
                    "is_parcel": bool(item.is_parcel),
                }
            )
            item_key = item.menu_item_id or item.item_name
            item_info = item_rollup.setdefault(
                item_key,
                {"name": item.item_name, "count": 0, "rating_sum": 0, "parcel_count": 0, "low_rating_count": 0},
            )
            item_info["count"] += 1
            item_info["rating_sum"] += item_rating
            if item.is_parcel:
                item_info["parcel_count"] += 1
            if item_rating <= 2:
                item_info["low_rating_count"] += 1
            if item.menu_item and item.menu_item.chef_user_id:
                chef_row = chef_rollup.setdefault(
                    item.menu_item.chef_user_id,
                    {
                        "chef_name": item.menu_item.chef.full_name if item.menu_item.chef else "Unknown Staff",
                        "assigned_items": 0,
                        "sales_total": 0.0,
                        "sold_qty": 0,
                        "review_count": 0,
                        "rating_sum": 0,
                        "complaint_count": 0,
                    },
                )
                chef_row["review_count"] += 1
                chef_row["rating_sum"] += item_rating
                if item_rating <= 2:
                    chef_row["complaint_count"] += 1
            day_info["item_sum"] += item_rating
            day_info["item_count"] += 1
            table_info["item_sum"] += item_rating
            table_info["item_count"] += 1
        if any(rating <= 2 for rating in entry_item_ratings):
            item_issue_count += 1
            table_info["item_issue_count"] += 1
        item_average = round(sum(entry_item_ratings) / len(entry_item_ratings), 2) if entry_item_ratings else 0.0
        if service_rating >= 4 and (not entry_item_ratings or item_average >= 4):
            positive_feedback_count += 1
        recent_reviews.append(
            {
                "id": entry.id,
                "table": table_name,
                "service_rating": service_rating,
                "item_average": item_average,
                "summary_text": (entry.summary_text or "").strip(),
                "source": source_label,
                "submitted_at": _format_ist(entry.submitted_at or entry.created_at, "%d %b %Y, %I:%M %p"),
                "items": ", ".join(item.item_name for item in entry.items[:4]),
            }
        )
        all_reviews.append(
            {
                "id": entry.id,
                "table": table_name,
                "service_rating": service_rating,
                "item_average": item_average,
                "summary_text": (entry.summary_text or "").strip(),
                "summary_excerpt": ((entry.summary_text or "").strip()[:120] + "…") if len((entry.summary_text or "").strip()) > 120 else (entry.summary_text or "").strip(),
                "source": source_label,
                "submitted_at": _format_ist(entry.submitted_at or entry.created_at, "%d %b %Y, %I:%M %p"),
                "items_preview": ", ".join(entry_items_preview[:4]),
                "item_count": len(entry_item_details),
                "has_comment": has_comment,
                "order_count": len(raw_order_ids),
                "submitted_by_name": (entry.submitted_by_name or (entry.submitted_by_user.full_name if entry.submitted_by_user else "") or "-"),
            }
        )
    avg_item_rating = round(total_item_score / total_item_ratings, 2) if total_item_ratings else 0.0
    item_rows = sorted(
        [
            {
                "name": row["name"],
                "count": row["count"],
                "average_rating": round(row["rating_sum"] / row["count"], 2) if row["count"] else 0.0,
                "parcel_count": row["parcel_count"],
                "low_rating_count": row["low_rating_count"],
            }
            for row in item_rollup.values()
        ],
        key=lambda row: (-row["average_rating"], -row["count"], row["name"].lower()),
    )
    table_rows = sorted(
        [
            {
                "name": name,
                "count": row["count"],
                "service_average": round(row["service_sum"] / row["count"], 2) if row["count"] else 0.0,
                "item_average": round(row["item_sum"] / row["item_count"], 2) if row["item_count"] else 0.0,
                "low_service_count": row["low_service_count"],
                "item_issue_count": row["item_issue_count"],
            }
            for name, row in table_rollup.items()
        ],
        key=lambda row: (-row["count"], row["name"].lower()),
    )
    day_rows = sorted(
        [
            {
                "day": day,
                "count": row["count"],
                "service_average": round(row["service_sum"] / row["count"], 2) if row["count"] else 0.0,
                "item_average": round(row["item_sum"] / row["item_count"], 2) if row["item_count"] else 0.0,
            }
            for day, row in day_rollup.items()
        ],
        key=lambda row: row["day"],
        reverse=True,
    )
    chef_rows = sorted(
        [
            {
                "chef_name": row["chef_name"],
                "assigned_items": row["assigned_items"],
                "sales_total": round(row["sales_total"], 2),
                "sold_qty": row["sold_qty"],
                "review_count": row["review_count"],
                "average_rating": round(row["rating_sum"] / row["review_count"], 2) if row["review_count"] else 0.0,
                "complaint_count": row["complaint_count"],
            }
            for row in chef_rollup.values()
            if row["assigned_items"] or row["sold_qty"] or row["review_count"]
        ],
        key=lambda row: (-row["sales_total"], row["chef_name"].lower()),
    )
    source_rows = sorted(
        [{"source": source, "count": count} for source, count in source_rollup.items()],
        key=lambda row: (-row["count"], row["source"].lower()),
    )
    attention_item_rows = sorted(
        [row for row in item_rows if row["low_rating_count"] or row["average_rating"] <= 3],
        key=lambda row: (-row["low_rating_count"], row["average_rating"], -row["count"], row["name"].lower()),
    )
    comments_rate = round((reviews_with_comments / total_feedback_count) * 100, 1) if total_feedback_count else 0.0
    positive_rate = round((positive_feedback_count / total_feedback_count) * 100, 1) if total_feedback_count else 0.0
    attention_table = None
    if table_rows:
        attention_table = sorted(
            table_rows,
            key=lambda row: (-row["low_service_count"], -row["item_issue_count"], row["service_average"], -row["count"], row["name"].lower()),
        )[0]
    best_table = None
    if table_rows:
        best_table = sorted(
            table_rows,
            key=lambda row: (-row["service_average"], -row["item_average"], -row["count"], row["name"].lower()),
        )[0]
    top_issue_item = attention_item_rows[0] if attention_item_rows else None
    return {
        "feedback_entries": feedback_entries,
        "total_feedback_count": total_feedback_count,
        "average_service_rating": average_service_rating,
        "average_item_rating": avg_item_rating,
        "low_service_count": low_service_count,
        "item_issue_count": item_issue_count,
        "reviews_with_comments": reviews_with_comments,
        "comments_rate": comments_rate,
        "positive_feedback_count": positive_feedback_count,
        "positive_rate": positive_rate,
        "item_rows": item_rows,
        "attention_item_rows": attention_item_rows,
        "table_rows": table_rows,
        "day_rows": day_rows,
        "chef_rows": chef_rows,
        "recent_reviews": recent_reviews[:20],
        "all_reviews": all_reviews,
        "source_rows": source_rows,
        "top_issue_item": top_issue_item,
        "attention_table": attention_table,
        "best_table": best_table,
    }


@bp.route("/reviews/export")
@roles_required("admin")
def review_summary_export():
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    table_filter = request.args.get("table_id", type=int)
    today_ist = datetime.now(IST_TZ).date()
    default_start = today_ist - timedelta(days=29)
    start_value = _parse_date_only(start_date) or default_start
    end_value = _parse_date_only(end_date) or today_ist
    if end_value < start_value:
        start_value, end_value = end_value, start_value
    payload = _build_review_summary_payload(start_value, end_value, table_filter)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Review Dashboard Export"])
    ws.append(["Start Date", start_value.isoformat()])
    ws.append(["End Date", end_value.isoformat()])
    ws.append(["Table Filter", next((table.name for table in CafeTable.query.filter_by(active=True).all() if table.id == table_filter), "All Tables") if table_filter else "All Tables"])
    ws.append([])
    ws.append(["Total Feedback", payload["total_feedback_count"]])
    ws.append(["Average Service Rating", payload["average_service_rating"]])
    ws.append(["Average Item Rating", payload["average_item_rating"]])
    ws.append(["Low Service Alerts", payload["low_service_count"]])
    ws.append(["Item Issue Alerts", payload["item_issue_count"]])
    ws.append(["Reviews With Comments", payload["reviews_with_comments"]])
    ws.append(["Positive Review Rate %", payload["positive_rate"]])

    ws_reviews = wb.create_sheet(title="Reviews")
    ws_reviews.append(["When", "Table", "Source", "Submitted By", "Service Rating", "Item Average", "Order Count", "Items", "Summary"])
    for row in payload["all_reviews"]:
        ws_reviews.append([
            row["submitted_at"],
            row["table"],
            row["source"],
            row["submitted_by_name"],
            row["service_rating"],
            row["item_average"],
            row["order_count"],
            row["items_preview"],
            row["summary_text"],
        ])

    ws_items = wb.create_sheet(title="Items")
    ws_items.append(["Item", "Average Rating", "Reviews", "Parcel Count", "Low Rating Count"])
    for row in payload["item_rows"]:
        ws_items.append([row["name"], row["average_rating"], row["count"], row["parcel_count"], row["low_rating_count"]])

    ws_tables = wb.create_sheet(title="Tables")
    ws_tables.append(["Table", "Feedback Count", "Service Average", "Item Average", "Low Service Count", "Item Issue Count"])
    for row in payload["table_rows"]:
        ws_tables.append([row["name"], row["count"], row["service_average"], row["item_average"], row["low_service_count"], row["item_issue_count"]])

    ws_days = wb.create_sheet(title="Days")
    ws_days.append(["Day", "Feedback Count", "Service Average", "Item Average"])
    for row in payload["day_rows"]:
        ws_days.append([row["day"], row["count"], row["service_average"], row["item_average"]])

    ws_chefs = wb.create_sheet(title="Preparation Staff")
    ws_chefs.append(["Responsible Staff", "Assigned Items", "Paid Sales", "Qty Sold", "Review Count", "Average Rating", "Complaints"])
    for row in payload["chef_rows"]:
        ws_chefs.append([row["chef_name"], row["assigned_items"], row["sales_total"], row["sold_qty"], row["review_count"], row["average_rating"], row["complaint_count"]])

    ws_sources = wb.create_sheet(title="Sources")
    ws_sources.append(["Source", "Count"])
    for row in payload["source_rows"]:
        ws_sources.append([row["source"], row["count"]])

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    filename_suffix = f"{start_value.isoformat()}_{end_value.isoformat()}"
    return Response(
        output.getvalue(),
        headers={
            "Content-Disposition": f'attachment; filename="cafe_reviews_{filename_suffix}.xlsx"',
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    )


@bp.route("/reviews/<int:feedback_id>")
@roles_required("admin")
def review_summary_detail(feedback_id):
    entry = CafeFeedback.query.options(
        joinedload(CafeFeedback.table),
        joinedload(CafeFeedback.primary_order),
        joinedload(CafeFeedback.submitted_by_user),
        joinedload(CafeFeedback.items).joinedload(CafeFeedbackItem.menu_item),
    ).filter(CafeFeedback.id == feedback_id).first()
    if not entry:
        return jsonify({"ok": False, "error": "Review not found."}), 404
    order_ids = []
    if entry.order_ids_json:
        try:
            parsed = json.loads(entry.order_ids_json)
            if isinstance(parsed, list):
                order_ids = [str(order_id) for order_id in parsed]
        except Exception:
            order_ids = []
    if not order_ids and entry.primary_order_id:
        order_ids = [str(entry.primary_order_id)]
    item_rows = []
    item_ratings = []
    for item in entry.items:
        rating = int(item.rating or 0)
        item_ratings.append(rating)
        item_rows.append(
            {
                "name": item.item_name,
                "rating": rating,
                "size_label": item.size_label or "",
                "is_parcel": bool(item.is_parcel),
            }
        )
    item_average = round(sum(item_ratings) / len(item_ratings), 2) if item_ratings else 0.0
    return jsonify(
        {
            "ok": True,
            "review": {
                "id": entry.id,
                "table": entry.table.name if entry.table else "Unknown",
                "submitted_at": _format_ist(entry.submitted_at or entry.created_at, "%d %b %Y, %I:%M %p"),
                "source": (entry.source or "online").replace("_", " ").title(),
                "submitted_by_name": (entry.submitted_by_name or (entry.submitted_by_user.full_name if entry.submitted_by_user else "") or "-"),
                "service_rating": int(entry.service_rating or 0),
                "item_average": item_average,
                "summary_text": (entry.summary_text or "").strip(),
                "order_ids": order_ids,
                "primary_order_reference": (
                    (entry.primary_order.display_code or _format_internal_order_code(entry.primary_order))
                    if entry.primary_order
                    else ""
                ),
                "items": item_rows,
            },
        }
    )


_STATS_CACHE = {}
_STATS_CACHE_TTL_SECONDS = 120
_STAT_FILTER_PRESETS = {
    "today": "Today",
    "yesterday": "Yesterday",
    "last_7_days": "Last 7 Days",
    "last_30_days": "Last 30 Days",
    "this_month": "This Month",
    "last_month": "Last Month",
    "this_quarter": "This Quarter",
    "last_quarter": "Last Quarter",
    "this_year": "This Year",
    "custom": "Custom Date Range",
}


def _parse_date_only(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except (TypeError, ValueError, AttributeError):
        return None


def _parse_datetime_flexible(value):
    if not value:
        return None
    raw = value.strip()
    for parser in (datetime.fromisoformat,):
        try:
            return parser(raw)
        except ValueError:
            continue
    parsed_date = _parse_date_only(raw)
    if parsed_date:
        return datetime.combine(parsed_date, time.min)
    return None


def _quarter_start(d: date):
    q = ((d.month - 1) // 3) * 3 + 1
    return date(d.year, q, 1)


def _month_start(d: date):
    return date(d.year, d.month, 1)


def _next_month_start(d: date):
    if d.month == 12:
        return date(d.year + 1, 1, 1)
    return date(d.year, d.month + 1, 1)


def _resolve_period_from_filters(filters):
    today = datetime.now(IST_TZ).date()
    preset = filters["preset"]
    if preset == "yesterday":
        start = datetime.combine(today - timedelta(days=1), time.min)
        end = start + timedelta(days=1)
        label = "Yesterday"
        granularity = "hour"
    elif preset == "last_7_days":
        start = datetime.combine(today - timedelta(days=6), time.min)
        end = datetime.combine(today + timedelta(days=1), time.min)
        label = "Last 7 Days"
        granularity = "day"
    elif preset == "last_30_days":
        start = datetime.combine(today - timedelta(days=29), time.min)
        end = datetime.combine(today + timedelta(days=1), time.min)
        label = "Last 30 Days"
        granularity = "day"
    elif preset == "this_month":
        month_start = _month_start(today)
        start = datetime.combine(month_start, time.min)
        end = datetime.combine(today + timedelta(days=1), time.min)
        label = today.strftime("%B %Y")
        granularity = "day"
    elif preset == "last_month":
        this_month_start = _month_start(today)
        prev_month_end = this_month_start - timedelta(days=1)
        prev_month_start = _month_start(prev_month_end)
        start = datetime.combine(prev_month_start, time.min)
        end = datetime.combine(this_month_start, time.min)
        label = prev_month_start.strftime("%B %Y")
        granularity = "day"
    elif preset == "this_quarter":
        qstart = _quarter_start(today)
        start = datetime.combine(qstart, time.min)
        end = datetime.combine(today + timedelta(days=1), time.min)
        quarter_no = ((today.month - 1) // 3) + 1
        label = f"Q{quarter_no} {today.year}"
        granularity = "day"
    elif preset == "last_quarter":
        this_q_start = _quarter_start(today)
        prev_q_end = this_q_start - timedelta(days=1)
        prev_q_start = _quarter_start(prev_q_end)
        start = datetime.combine(prev_q_start, time.min)
        end = datetime.combine(this_q_start, time.min)
        quarter_no = ((prev_q_start.month - 1) // 3) + 1
        label = f"Q{quarter_no} {prev_q_start.year}"
        granularity = "day"
    elif preset == "this_year":
        year_start = date(today.year, 1, 1)
        start = datetime.combine(year_start, time.min)
        end = datetime.combine(today + timedelta(days=1), time.min)
        label = str(today.year)
        granularity = "month"
    elif preset == "custom":
        start_date = _parse_date_only(filters.get("startDate"))
        end_date = _parse_date_only(filters.get("endDate"))
        if not start_date:
            start_date = today
        if not end_date:
            end_date = start_date
        if end_date < start_date:
            start_date, end_date = end_date, start_date
        start = datetime.combine(start_date, time.min)
        end = datetime.combine(end_date + timedelta(days=1), time.min)
        label = f"{start_date.isoformat()} to {end_date.isoformat()}"
        days = (end - start).days
        granularity = "hour" if days <= 1 else ("day" if days <= 92 else "month")
    else:
        start = datetime.combine(today, time.min)
        end = start + timedelta(days=1)
        label = "Today"
        granularity = "hour"
    return start, end, label, granularity


def _parse_stats_filters(args):
    mode = (args.get("mode") or "").strip().lower()
    day_str = (args.get("day") or "").strip()
    from_str = (args.get("from") or "").strip()
    to_str = (args.get("to") or "").strip()
    preset = (args.get("preset") or "").strip().lower()
    if not preset and mode in ["day", "week", "month", "range"]:
        if mode == "day":
            preset = "custom" if day_str else "today"
            if day_str:
                args = dict(args)
                args["startDate"] = day_str
                args["endDate"] = day_str
        elif mode == "week":
            preset = "last_7_days"
        elif mode == "month":
            preset = "this_month"
        else:
            preset = "custom"
            if from_str:
                parsed = _parse_datetime_flexible(from_str)
                if parsed:
                    args = dict(args)
                    args["startDate"] = parsed.date().isoformat()
            if to_str:
                parsed = _parse_datetime_flexible(to_str)
                if parsed:
                    args = dict(args)
                    args["endDate"] = parsed.date().isoformat()
    if preset not in _STAT_FILTER_PRESETS:
        preset = "today"
    sales_source = (args.get("salesSource") or "all").strip().lower()
    if sales_source not in {row["value"] for row in _stats_sales_source_options()}:
        sales_source = "all"
    order_type = (args.get("orderType") or "all").strip().lower()
    if order_type not in ["all", "dine_in", "takeaway", "online_order", "partner"]:
        order_type = "all"
    category = (args.get("category") or "all").strip()
    return {
        "preset": preset,
        "startDate": (args.get("startDate") or "").strip(),
        "endDate": (args.get("endDate") or "").strip(),
        "salesSource": sales_source,
        "orderType": order_type,
        "category": category or "all",
    }


def _stats_category_options():
    return [row["name"] for row in navigation_filter_options()] + ["Unassigned"]


def _menu_item_category_names_for_stats(item: MenuItem, category_map: dict[int, str]):
    # One canonical placement avoids double counting multi-category items.
    return [navigation_label(item)]


def _order_type_key(order: CafeOrder, approved_items):
    if order.partner_data:
        return "partner"
    if order.is_delivery:
        return "online_order"
    if approved_items and all(bool(x.is_parcel) for x in approved_items):
        return "takeaway"
    return "dine_in"


def _order_type_label(key):
    return {
        "dine_in": "Dine In",
        "takeaway": "Takeaway",
        "online_order": "Online Order",
        "partner": "Partner delivery",
    }.get(key, "Dine In")


def _growth(curr, prev):
    if prev == 0:
        if curr == 0:
            return 0.0
        return 100.0
    return round(((curr - prev) / prev) * 100.0, 2)


def _bucket_key(dt: datetime, granularity: str):
    if granularity == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    if granularity == "month":
        return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _bucket_label(dt: datetime, granularity: str):
    if granularity == "hour":
        return dt.strftime("%H:00")
    if granularity == "month":
        return dt.strftime("%b %Y")
    return dt.strftime("%d %b")


def _build_stats_payload(filters, use_cache=True, section=None, export=False, selected=None):
    start_dt, end_dt, period_label, granularity = _resolve_period_from_filters(filters)
    query_start_dt = _utc_naive_from_ist(start_dt)
    query_end_dt = _utc_naive_from_ist(end_dt)
    prev_start = start_dt - (end_dt - start_dt)
    prev_end = start_dt
    prev_query_start = _utc_naive_from_ist(prev_start)
    prev_query_end = _utc_naive_from_ist(prev_end)
    cache_key = (
        start_dt.isoformat(),
        end_dt.isoformat(),
        filters["salesSource"],
        filters["orderType"],
        filters["category"].strip().lower(),
    )
    now_ts = datetime.utcnow().timestamp()
    cache_key += (section,)
    if use_cache and not export and section != "items":
        existing = _STATS_CACHE.get(cache_key)
        if existing and (now_ts - existing["ts"] < _STATS_CACHE_TTL_SECONDS):
            return existing["payload"]

    category_rows = MenuCategory.query.order_by(MenuCategory.name.asc()).all()
    category_map = {c.id: c.name for c in category_rows}
    selected_category = (filters["category"] or "all").strip().lower()
    sales_source = filters["salesSource"]
    order_type_filter = filters["orderType"]
    station_registry = _stats_station_registry(include_unassigned=True)
    station_label_map = {row["slug"]: row["label"] for row in station_registry}
    station_color_map = {row["slug"]: row["color"] for row in station_registry}
    station_slugs = [row["slug"] for row in station_registry]

    from .stat_reports import sales
    menu = {m.id: m for m in MenuItem.query.all()}
    classifications = {m.id: (_station_slug_for_stats(m.prep_station),
                               _menu_item_category_names_for_stats(m, category_map))
                       for m in menu.values()}
    orders = sales(query_start_dt, query_end_dt, menu)
    prev_orders = sales(prev_query_start, prev_query_end, menu)

    def _filtered_rows(order_rows):
        for order in order_rows:
            approved_items = [oi for oi in order.order_items if (oi.approval_status or "pending") != "rejected" and oi.menu_item]
            if not approved_items:
                continue
            otype = _order_type_key(order, approved_items)
            if order_type_filter != "all" and otype != order_type_filter:
                continue
            all_line_subtotal = round(sum(float(oi.unit_price or 0) * int(oi.quantity or 0) for oi in approved_items), 2)
            matched_items = []
            for oi in approved_items:
                station_slug, categories = classifications[oi.menu_item_id]
                if sales_source != "all" and station_slug != sales_source:
                    continue
                if selected_category != "all" and selected_category not in [c.lower() for c in categories]:
                    continue
                matched_items.append((oi, categories, station_slug))
            if not matched_items:
                continue
            matched_subtotal = round(sum(float(oi.unit_price or 0) * int(oi.quantity or 0) for oi, _categories, _station_slug in matched_items), 2)
            extra = float(order.packaging_charge or 0) + float(order.delivery_charge or 0)
            ratio = (matched_subtotal / all_line_subtotal) if all_line_subtotal > 0 else 1.0
            if order.payment_type == 'Swiggy':
                extra = order.total_amount - all_line_subtotal - float(order.gst_amount or 0)
            discount = round(order.coupon_paise * ratio) / 100
            partner = order.partner_data or {}
            guest_discount = round(partner.get("discount", 0) * ratio) / 100
            matched_total = max(0, round(matched_subtotal + (extra * ratio) - discount - guest_discount, 2))
            yield (
                {
                    "order": order,
                    "order_type": otype,
                    "matched_items": matched_items,
                    "matched_subtotal": matched_subtotal,
                    "matched_total": matched_total,
                    "coupon_discount": discount,
                    "guest_discount": guest_discount,
                    "commission": round(partner.get("earned", 0) * ratio) / 100,
                    "ratio": ratio,
                }
            )

    filtered_orders = list(_filtered_rows(orders))

    total_sales = round(sum(row["matched_total"] for row in filtered_orders), 2)
    total_orders = len(filtered_orders)
    avg_order_value = round(total_sales / total_orders, 2) if total_orders else 0.0
    highest_order = round(max((row["matched_total"] for row in filtered_orders), default=0), 2)
    lowest_order = round(min((row["matched_total"] for row in filtered_orders), default=0), 2)
    prev_total_sales = 0.0
    prev_total_orders = 0

    station_sales = {slug: 0.0 for slug in station_slugs}
    station_order_counts = {slug: 0 for slug in station_slugs}
    station_items = {slug: {} for slug in station_slugs}

    total_items_sold = 0
    unique_item_ids = set()
    item_stats = {}
    orders_payload = []
    order_type_counts = {"dine_in": 0, "takeaway": 0, "online_order": 0, "partner": 0}
    bucket_sales = {}
    bucket_orders = {}
    station_trend_buckets = {slug: {} for slug in station_slugs}
    peak_hour_orders = {h: 0 for h in range(24)}
    peak_hour_sales = {h: 0.0 for h in range(24)}

    category_stats = {}
    category_order_ids = {}
    customers = set()
    mobile_customers = set()
    weekday_sales = {day_name: {"revenue": 0.0, "orders": 0} for day_name in calendar.day_name}
    week_of_month_sales = {f"Week {week_number}": {"revenue": 0.0, "orders": 0} for week_number in range(1, 6)}
    responsibility_stats = {}
    assigned_menu_items = MenuItem.query.options(joinedload(MenuItem.chef)).filter(
        MenuItem.chef_user_id.is_not(None),
        MenuItem.is_deleted.is_(False),
    ).all()
    for assigned_item in assigned_menu_items:
        if not assigned_item.chef:
            continue
        row = responsibility_stats.setdefault(
            assigned_item.chef_user_id,
            {
                "user_id": assigned_item.chef_user_id,
                "name": assigned_item.chef.full_name,
                "assigned_dishes": 0,
                "sold_qty": 0,
                "sales": 0.0,
                "recipe_mapped_dishes": 0,
            },
        )
        row["assigned_dishes"] += 1

    for row_index, row in enumerate(filtered_orders):
        order = row["order"]
        revenue_dt = order.paid_at or order.created_at
        order_local_dt = _ist_from_utc_naive(revenue_dt)
        order_type_counts[row["order_type"]] += 1
        bucket = _bucket_key(order_local_dt.replace(tzinfo=None), granularity)
        bucket_sales[bucket] = round(bucket_sales.get(bucket, 0.0) + row["matched_total"], 2)
        bucket_orders[bucket] = bucket_orders.get(bucket, 0) + 1
        weekday_name = calendar.day_name[order_local_dt.weekday()]
        weekday_sales[weekday_name]["revenue"] = round(weekday_sales[weekday_name]["revenue"] + row["matched_total"], 2)
        weekday_sales[weekday_name]["orders"] += 1
        week_name = f"Week {min(((order_local_dt.day - 1) // 7) + 1, 5)}"
        week_of_month_sales[week_name]["revenue"] = round(week_of_month_sales[week_name]["revenue"] + row["matched_total"], 2)
        week_of_month_sales[week_name]["orders"] += 1
        peak_hour_orders[order_local_dt.hour] += 1
        peak_hour_sales[order_local_dt.hour] = round(peak_hour_sales[order_local_dt.hour] + row["matched_total"], 2)
        if order.is_delivery and (order.delivery_customer_mobile or "").strip():
            key = f"m:{order.delivery_customer_mobile.strip()}"
            customers.add(key)
            mobile_customers.add(order.delivery_customer_mobile.strip())
        else:
            customers.add(f"o:{order.id}")

        order_station_mix = {slug: 0.0 for slug in station_slugs}
        for oi, categories, station_slug in row["matched_items"]:
            qty = int(oi.quantity or 0)
            line_amount = round(float(oi.unit_price or 0) * qty, 2)
            total_items_sold += qty
            unique_item_ids.add(oi.menu_item_id)
            assigned_row = responsibility_stats.get(oi.menu_item.chef_user_id)
            if assigned_row:
                assigned_row["sold_qty"] += qty
                assigned_row["sales"] = round(assigned_row["sales"] + line_amount, 2)

            stat = item_stats.setdefault(
                oi.menu_item_id,
                {
                    "id": oi.menu_item_id,
                    "name": oi.menu_item.name,
                    "category": ", ".join(categories[:2]),
                    "qty": 0,
                    "revenue": 0.0,
                    "order_ids": set(),
                    "station": station_slug,
                },
            )
            stat["qty"] += qty
            stat["revenue"] = round(stat["revenue"] + line_amount, 2)
            stat["order_ids"].add(order.id)

            order_station_mix[station_slug] = round(order_station_mix.get(station_slug, 0.0) + line_amount, 2)
            st_item = station_items[station_slug].setdefault(
                oi.menu_item_id,
                {"name": oi.menu_item.name, "qty": 0, "revenue": 0.0},
            )
            st_item["qty"] += qty
            st_item["revenue"] = round(st_item["revenue"] + line_amount, 2)

            cats_for_agg = categories or ["Other"]
            split = 1.0 / len(cats_for_agg)
            for cname in cats_for_agg:
                c = category_stats.setdefault(cname, {"revenue": 0.0, "qty": 0.0})
                c["revenue"] = round(c["revenue"] + line_amount * split, 2)
                c["qty"] = round(c["qty"] + qty * split, 2)
                category_order_ids.setdefault(cname, set()).add(order.id)

        order_mix_parts = []
        for station in station_slugs:
            val = order_station_mix[station]
            if val > 0:
                order_mix_parts.append(f"{station_label_map.get(station, _workstation_display_name(station))} ₹{val:.2f}")
                station_order_counts[station] += 1
        mix_label = ", ".join(order_mix_parts) if order_mix_parts else "-"

        if section in (None, "overview") and (export or row_index >= total_orders - 400):
            line_subtotal = round(sum(float(oi.unit_price or 0) * int(oi.quantity or 0) for oi, _categories, _station_slug in row["matched_items"]), 2)
            ratio = (line_subtotal / row["matched_subtotal"]) if row["matched_subtotal"] > 0 else 0
            packaging_m = round(float(order.packaging_charge or 0) * row["ratio"], 2)
            delivery_m = round(float(order.delivery_charge or 0) * row["ratio"], 2)
            orders_payload.append(
                {
                    "id": order.id,
                    "code": order.display_code or _format_internal_order_code(order),
                    "pickup_no": _format_pickup_number(order),
                    "table": order.destination_label,
                    "order_type": row["order_type"],
                    "order_type_label": _order_type_label(row["order_type"]),
                    "sales_source_mix": mix_label,
                    "status": order.status,
                    "payment_type": order.payment_type or "-",
                    "line_subtotal": line_subtotal,
                    "packaging_charge": packaging_m,
                    "delivery_charge": delivery_m,
                    "total_amount": row["matched_total"],
                    "created_at": _format_ist(order.created_at),
                    "settled_at": _format_ist(revenue_dt),
                    "items": [] if export else [
                        {
                            "name": oi.menu_item.name,
                            "qty": int(oi.quantity or 0),
                            "unit_price": float(oi.unit_price or 0),
                            "size_label": oi.size_label or "",
                            "is_parcel": bool(oi.is_parcel),
                        }
                        for oi, _, _station_slug in row["matched_items"]
                    ],
                }
            )

        total_line_revenue_for_alloc = sum(order_station_mix.values())
        if total_line_revenue_for_alloc <= 0:
            total_line_revenue_for_alloc = 1.0
        extra = row["matched_total"] - row["matched_subtotal"]
        for station in station_slugs:
            station_line = order_station_mix[station]
            alloc = extra * (station_line / total_line_revenue_for_alloc)
            station_total = station_line + alloc
            station_sales[station] = round(station_sales.get(station, 0.0) + station_total, 2)
            station_trend_buckets[station][bucket] = round(
                station_trend_buckets[station].get(bucket, 0.0) + station_total,
                2,
            )

    prev_station_sales = {slug: 0.0 for slug in station_slugs}
    for row in _filtered_rows(prev_orders):
        prev_total_sales += row["matched_total"]
        prev_total_orders += 1
        order_station_mix = {slug: 0.0 for slug in station_slugs}
        for oi, _categories, station_slug in row["matched_items"]:
            order_station_mix[station_slug] = round(
                order_station_mix[station_slug] + float(oi.unit_price or 0) * int(oi.quantity or 0),
                2,
            )
        total_line_revenue = sum(order_station_mix.values()) or 1.0
        extra = row["matched_total"] - row["matched_subtotal"]
        for station in station_slugs:
            prev_station_sales[station] = round(
                prev_station_sales[station]
                + order_station_mix[station]
                + (extra * (order_station_mix[station] / total_line_revenue)),
                2,
            )

    prev_total_sales = round(prev_total_sales, 2)
    prev_avg = round(prev_total_sales / prev_total_orders, 2) if prev_total_orders else 0.0
    recurring_mobile_set = set()
    if mobile_customers:
        prior_mobile_rows = (
            db.session.query(CafeOrder.delivery_customer_mobile)
            .filter(
                CafeOrder.delivery_customer_mobile.in_(list(mobile_customers)),
                CafeOrder.status == "paid",
                CafeOrder.paid_at.is_not(None),
                CafeOrder.paid_at < query_start_dt,
            )
            .all()
        )
        recurring_mobile_set = {row[0].strip() for row in prior_mobile_rows if row and row[0]}
    returning = len(recurring_mobile_set)
    new_customers = max(len(customers) - returning, 0)

    item_rows = []
    for _, s in item_stats.items():
        avg_price = round((s["revenue"] / s["qty"]), 2) if s["qty"] else 0.0
        contribution = round((s["revenue"] / total_sales) * 100, 2) if total_sales else 0.0
        item_rows.append(
            {
                "id": s["id"],
                "name": s["name"],
                "category": s["category"] or "Other",
                "qty": int(s["qty"]),
                "revenue": round(float(s["revenue"]), 2),
                "avg_price": avg_price,
                "contribution_pct": contribution,
                "station": s["station"],
                "order_count": len(s["order_ids"]),
            }
        )
    top_by_qty = sorted(item_rows, key=lambda x: (-x["qty"], -x["revenue"], x["name"].lower()))
    for idx, row in enumerate(top_by_qty, start=1):
        row["rank"] = idx
    top_items = top_by_qty[:15]
    bottom_items = sorted(item_rows, key=lambda x: (x["qty"], x["revenue"], x["name"].lower()))[:10]
    menu_q = MenuItem.query.filter(MenuItem.available.is_(True), MenuItem.is_deleted.is_(False))
    if sales_source == "unassigned":
        menu_q = menu_q.filter(db.or_(MenuItem.prep_station.is_(None), MenuItem.prep_station == ""))
    elif sales_source != "all":
        menu_q = menu_q.filter(MenuItem.prep_station == sales_source)
    menu_all = menu_q.all()
    zero_sales = []
    sold_ids = {x["id"] for x in item_rows}
    for item in menu_all:
        if item.id in sold_ids:
            continue
        c_names = _menu_item_category_names_for_stats(item, category_map)
        if selected_category != "all" and selected_category not in [c.lower() for c in c_names]:
            continue
        zero_sales.append({"id": item.id, "name": item.name, "category": ", ".join(c_names[:2])})
    zero_sales = sorted(zero_sales, key=lambda x: x["name"].lower())[:20]

    sorted_buckets = sorted(bucket_sales.keys())
    revenue_trend_labels = [_bucket_label(b, granularity) for b in sorted_buckets]
    revenue_trend_values = [round(bucket_sales.get(b, 0.0), 2) for b in sorted_buckets]
    order_trend_values = [int(bucket_orders.get(b, 0)) for b in sorted_buckets]
    station_trends = {
        slug: [round(station_trend_buckets[slug].get(b, 0.0), 2) for b in sorted_buckets]
        for slug in station_slugs
    }
    station_contribution_datasets = []
    for station in station_slugs:
        values = []
        trend_values = station_trends[station]
        for index in range(len(sorted_buckets)):
            total_bucket = sum(station_trends[slug][index] for slug in station_slugs)
            values.append(round((trend_values[index] / total_bucket) * 100, 2) if total_bucket > 0 else 0.0)
        station_contribution_datasets.append(
            {
                "slug": station,
                "label": station_label_map.get(station, _workstation_display_name(station)),
                "values": values,
                "color": station_color_map.get(station, "#6f4a35"),
            }
        )

    peak_hours = [
        {
            "hour": f"{h:02d}:00-{(h + 1) % 24:02d}:00",
            "orders": int(peak_hour_orders[h]),
            "sales": round(peak_hour_sales[h], 2),
        }
        for h in range(24)
    ]

    def _best_day_for_range(day_start_dt, day_end_dt):
        day_start_query = _utc_naive_from_ist(day_start_dt)
        day_end_query = _utc_naive_from_ist(day_end_dt)
        rows = (
            db.session.query(
                db.func.date(CafeOrder.paid_at).label("day"),
                db.func.count(CafeOrder.id),
                db.func.coalesce(db.func.sum(CafeOrder.total_amount), 0.0),
            )
            .filter(
                CafeOrder.status == "paid",
                CafeOrder.paid_at.is_not(None),
                CafeOrder.paid_at >= day_start_query,
                CafeOrder.paid_at < day_end_query,
            )
            .group_by(db.func.date(CafeOrder.paid_at))
            .all()
        )
        if not rows:
            return {"day": "-", "revenue": 0.0, "orders": 0}
        remapped = []
        for row_day, row_count, row_revenue in rows:
            parsed_day = datetime.fromisoformat(str(row_day))
            remapped.append(
                {
                    "day": _format_ist(parsed_day, "%Y-%m-%d"),
                    "revenue": round(float(row_revenue or 0), 2),
                    "orders": int(row_count or 0),
                }
            )
        best = max(remapped, key=lambda x: x["revenue"])
        return best

    today = datetime.now(IST_TZ).date()
    month_start = datetime.combine(_month_start(today), time.min)
    month_end = datetime.combine(_next_month_start(today), time.min)
    prev_month_start_date = _month_start(_month_start(today) - timedelta(days=1))
    prev_month_start = datetime.combine(prev_month_start_date, time.min)
    prev_month_end = datetime.combine(_month_start(today), time.min)
    best_day_ever = _best_day_for_range(datetime(2020, 1, 1), datetime.combine(today + timedelta(days=1), time.min))
    best_day_this_month = _best_day_for_range(month_start, month_end)
    best_day_last_month = _best_day_for_range(prev_month_start, prev_month_end)

    category_rows_out = []
    for name, data in sorted(category_stats.items(), key=lambda kv: kv[1]["revenue"], reverse=True):
        qty = float(data["qty"])
        rev = float(data["revenue"])
        category_rows_out.append(
            {
                "name": name,
                "revenue": round(rev, 2),
                "orders": len(category_order_ids.get(name, set())),
                "qty": round(qty, 2),
                "avg_price": round(rev / qty, 2) if qty else 0.0,
            }
        )

    def _best_station_item(station):
        rows = list(station_items[station].values())
        if not rows:
            return {"name": "-", "qty": 0, "revenue": 0.0}
        best = max(rows, key=lambda x: x["revenue"])
        return {"name": best["name"], "qty": int(best["qty"]), "revenue": round(best["revenue"], 2)}

    recipes = (
        InventoryRecipe.query.options(joinedload(InventoryRecipe.ingredients).joinedload(InventoryRecipeItem.inventory_item))
        .filter(InventoryRecipe.active.is_(True))
        .all()
    )
    recipe_map = {r.menu_item_id: r for r in recipes}
    for recipe in recipes:
        if recipe.menu_item and recipe.menu_item.chef_user_id in responsibility_stats:
            responsibility_stats[recipe.menu_item.chef_user_id]["recipe_mapped_dishes"] += 1
    responsibility_rows = sorted(
        [
            {
                **row,
                "sales": round(row["sales"], 2),
                "contribution_pct": round((row["sales"] / total_sales) * 100, 2) if total_sales else 0.0,
            }
            for row in responsibility_stats.values()
        ],
        key=lambda row: (-row["sales"], row["name"].lower()),
    )
    ingredient_usage = {}
    for row in filtered_orders:
        for oi, _categories, _station_slug in row["matched_items"]:
            recipe = recipe_map.get(oi.menu_item_id)
            if not recipe:
                continue
            for ing in recipe.ingredients:
                if not ing.inventory_item:
                    continue
                key = ing.inventory_item.name
                total_qty = float(ing.qty_per_menu or 0) * int(oi.quantity or 0)
                u = ingredient_usage.setdefault(
                    key,
                    {
                        "ingredient": key,
                        "unit": ing.unit or ing.inventory_item.unit or "unit",
                        "consumption": 0.0,
                    },
                )
                u["consumption"] = round(u["consumption"] + total_qty, 3)
    inventory_consumption_rows = sorted(ingredient_usage.values(), key=lambda x: x["consumption"], reverse=True)

    item_contrib_rows = sorted(item_rows, key=lambda x: x["revenue"], reverse=True)
    top10 = item_contrib_rows[:10]
    top10_sum = sum(x["revenue"] for x in top10)
    others_sum = round(max(total_sales - top10_sum, 0), 2)

    workstation_rows = []
    for station in station_slugs:
        sales = round(station_sales.get(station, 0.0), 2)
        contribution_pct = round((sales / total_sales) * 100, 2) if total_sales else 0.0
        order_count = int(station_order_counts.get(station, 0))
        workstation_rows.append(
            {
                "slug": station,
                "label": station_label_map.get(station, _workstation_display_name(station)),
                "sales": sales,
                "contribution_pct": contribution_pct,
                "order_count": order_count,
                "best_item": _best_station_item(station),
                "average_ticket_size": round(sales / order_count, 2) if order_count else 0.0,
                "growth_pct": _growth(sales, prev_station_sales.get(station, 0.0)),
                "color": station_color_map.get(station, "#6f4a35"),
            }
        )

    partner_rows = {}
    for row in filtered_orders:
        partner = row["order"].partner_data
        if not partner:
            continue
        business = partner_rows.setdefault(partner["partner_id"], dict(
            name=partner["business"], orders=0, sales=0, discounts=0, commission=0))
        business["orders"] += 1
        for field, source in (("sales", "matched_total"), ("discounts", "guest_discount"), ("commission", "commission")):
            business[field] = round(business[field] + row[source], 2)
    summary = {
        "partners": list(partner_rows.values()),
        "payments": summarize_payments(
            filtered_orders, allocated=(sales_source != "all" or selected_category != "all")
        ),
        "revenue": {
            "total_sales": round(total_sales, 2),
            "partner_sales": round(sum(r["matched_total"] for r in filtered_orders if r["order"].partner_data), 2),
            "partner_count": sum(1 for r in filtered_orders if r["order"].partner_data),
            "partner_discounts": round(sum(r["guest_discount"] for r in filtered_orders), 2),
            "partner_commission": round(sum(r["commission"] for r in filtered_orders), 2),
            "coupon_discounts": round(sum(r["coupon_discount"] for r in filtered_orders), 2),
            "total_orders": total_orders,
            "average_order_value": round(avg_order_value, 2),
            "highest_order_value": highest_order,
            "lowest_order_value": lowest_order,
        },
        "customers": {
            "total_customers_served": len(customers),
            "new_customers": int(new_customers),
            "returning_customers": int(returning),
        },
        "products": {
            "total_items_sold": int(total_items_sold),
            "unique_items_sold": len(unique_item_ids),
        },
        "operations": {
            "workstation_rows": workstation_rows,
        },
        "growth": {
            "total_sales_pct": _growth(total_sales, prev_total_sales),
            "orders_pct": _growth(total_orders, prev_total_orders),
            "average_order_value_pct": _growth(avg_order_value, prev_avg),
        },
    }

    payload = {
        "filters": filters,
        "period": {
            "label": period_label,
            "start": query_start_dt.isoformat(),
            "end": query_end_dt.isoformat(),
            "previous_start": prev_query_start.isoformat(),
            "previous_end": prev_query_end.isoformat(),
            "granularity": granularity,
            "display_start_ist": start_dt.isoformat(),
            "display_end_ist": end_dt.isoformat(),
        },
        "summary": summary,
        "revenue": {
            "trend": {"labels": revenue_trend_labels, "values": revenue_trend_values},
            "split": {
                "labels": [row["label"] for row in workstation_rows if row["sales"] > 0],
                "values": [row["sales"] for row in workstation_rows if row["sales"] > 0],
                "colors": [row["color"] for row in workstation_rows if row["sales"] > 0],
            },
            "comparison": {
                "labels": [row["label"] for row in workstation_rows],
                "values": [row["sales"] for row in workstation_rows],
                "colors": [row["color"] for row in workstation_rows],
            },
            "contribution_trend": {
                "labels": revenue_trend_labels,
                "datasets": station_contribution_datasets,
            },
        },
        "orders_analytics": {
            "orders_over_time": {"labels": revenue_trend_labels, "values": order_trend_values},
            "order_type_distribution": order_type_counts,
            "peak_hours": peak_hours,
            "weekday_sales": {
                "labels": list(calendar.day_name),
                "revenue": [round(weekday_sales[name]["revenue"], 2) for name in calendar.day_name],
                "orders": [int(weekday_sales[name]["orders"]) for name in calendar.day_name],
            },
            "week_of_month_sales": {
                "labels": list(week_of_month_sales.keys()),
                "revenue": [round(week_of_month_sales[name]["revenue"], 2) for name in week_of_month_sales],
                "orders": [int(week_of_month_sales[name]["orders"]) for name in week_of_month_sales],
            },
            "best_sales_days": {
                "best_day_ever": best_day_ever,
                "best_day_this_month": best_day_this_month,
                "best_day_last_month": best_day_last_month,
            },
        },
        "item_analytics": {
            "top_items": top_items,
            "bottom_items": bottom_items,
            "zero_sales_items": zero_sales,
            "item_revenue_contribution": {
                "labels": [x["name"] for x in top10] + (["Others"] if others_sum > 0 else []),
                "values": [round(x["revenue"], 2) for x in top10] + ([others_sum] if others_sum > 0 else []),
            },
            "profitability": [
                {
                    "item_id": x["id"],
                    "name": x["name"],
                    "revenue": x["revenue"],
                    "estimated_cost": 0.0,
                    "profit": x["revenue"],
                    "profit_margin_pct": 100.0 if x["revenue"] > 0 else 0.0,
                }
                for x in top_items[:20]
            ],
            "responsibility": responsibility_rows,
        },
        "category_analytics": {
            "rows": category_rows_out,
            "pie": {"labels": [x["name"] for x in category_rows_out], "values": [x["revenue"] for x in category_rows_out]},
            "bar": {"labels": [x["name"] for x in category_rows_out], "values": [x["revenue"] for x in category_rows_out]},
            "trend": {"labels": revenue_trend_labels, "values": revenue_trend_values},
        },
        "kitchen_vs_barista": {
            "workstation_rows": workstation_rows,
            "contribution_trend": {
                "labels": revenue_trend_labels,
                "datasets": station_contribution_datasets,
            },
        },
        "inventory_consumption": {
            "estimated_consumption": inventory_consumption_rows[:30],
            "most_consumed": inventory_consumption_rows[:10],
            "trend": {"labels": revenue_trend_labels, "values": [0 for _ in revenue_trend_labels]},
        },
        "orders": list(reversed(orders_payload))[:None if export else 400],
        "generated_at": _format_ist(datetime.utcnow()),
    }

    if section:
        from .stat_reports import build
        if section == "items" and selected is None:
            active_ids = [r.id for r in MenuItem.query.with_entities(MenuItem.id).filter_by(is_deleted=False).order_by(MenuItem.name)]
            active_set = set(active_ids)
            selected = next((r["id"] for r in top_by_qty if r["id"] in active_set), next(iter(active_ids), None))
        payload["section_report"] = build(section, filtered_orders, station_label_map,
                                          _ticket_responsibility_summary, _ist_from_utc_naive, raw=export,
                                          selected=selected)
        if section == "overview":
            payload["section_report"]["ranking"] = top_by_qty
    if export or not use_cache or section == "items":
        return payload
    for key, entry in list(_STATS_CACHE.items()):
        if now_ts - entry["ts"] >= _STATS_CACHE_TTL_SECONDS:
            _STATS_CACHE.pop(key, None)
    _STATS_CACHE[cache_key] = {"ts": now_ts, "payload": payload}
    while len(_STATS_CACHE) > 6:
        _STATS_CACHE.pop(next(iter(_STATS_CACHE)), None)
    return payload


@bp.route("/api/statistics/summary")
@roles_required("admin", "manager")
@limit_reports
def api_stats_summary():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "period": payload["period"], "filters": payload["filters"], "summary": payload["summary"]})


@bp.route("/api/statistics/revenue")
@roles_required("admin", "manager")
@limit_reports
def api_stats_revenue():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "period": payload["period"], "filters": payload["filters"], "revenue": payload["revenue"]})


@bp.route("/api/statistics/orders")
@roles_required("admin", "manager")
@limit_reports
def api_stats_orders():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "period": payload["period"], "filters": payload["filters"], "orders_analytics": payload["orders_analytics"]})


@bp.route("/api/statistics/items")
@roles_required("admin", "manager")
@limit_reports
def api_stats_items():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    item_id = request.args.get("itemId", type=int)
    data = payload["item_analytics"]
    if item_id:
        start_dt = datetime.fromisoformat(payload["period"]["start"])
        end_dt = datetime.fromisoformat(payload["period"]["end"])
        rows = (db.session.query(CafeOrder.paid_at, CafeOrderItem.quantity, CafeOrderItem.unit_price)
                .join(CafeOrderItem, CafeOrderItem.order_id == CafeOrder.id)
                .filter(CafeOrder.status == "paid", CafeOrder.paid_at >= start_dt,
                        CafeOrder.paid_at < end_dt, CafeOrderItem.menu_item_id == item_id,
                        db.func.coalesce(CafeOrderItem.approval_status, "pending") != "rejected")
                .order_by(CafeOrder.paid_at, CafeOrder.created_at).yield_per(256))
        daily = {}
        for paid_at, qty, price in rows:
            key = _format_ist(paid_at, "%Y-%m-%d")
            d = daily.setdefault(key, {"qty": 0, "revenue": 0.0})
            d["qty"] += int(qty or 0)
            d["revenue"] = round(d["revenue"] + float(price or 0) * int(qty or 0), 2)
        labels = sorted(daily.keys())
        trend = {
            "labels": labels,
            "qty_values": [daily[k]["qty"] for k in labels],
            "revenue_values": [daily[k]["revenue"] for k in labels],
        }
        return jsonify({"ok": True, "filters": payload["filters"], "item_trend": trend, "item_analytics": data})
    return jsonify({"ok": True, "filters": payload["filters"], "item_analytics": data})


@bp.route("/api/statistics/categories")
@roles_required("admin", "manager")
@limit_reports
def api_stats_categories():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "filters": payload["filters"], "category_analytics": payload["category_analytics"]})


@bp.route("/api/statistics/kitchen-vs-barista")
@roles_required("admin", "manager")
@limit_reports
def api_stats_kitchen_barista():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "filters": payload["filters"], "kitchen_vs_barista": payload["kitchen_vs_barista"]})


@bp.route("/api/statistics/inventory-consumption")
@roles_required("admin", "manager")
@limit_reports
def api_stats_inventory_consumption():
    payload = _build_stats_payload(_parse_stats_filters(request.args))
    return jsonify({"ok": True, "filters": payload["filters"], "inventory_consumption": payload["inventory_consumption"]})


@bp.route("/staff", methods=["GET", "POST"])
@roles_required("admin", "manager")
def staff():
    _ensure_role_templates_exist()
    ensure_leave_defaults()
    run_leave_maintenance()
    allowed_sections = {
        "add_new_staff",
        "active_staff",
        "archived_staff",
        "attendance_calendar",
        "attendance_entry",
        "leave_requests",
        "leave_settings",
        "rulebook",
        "docs_review",
        "payroll_summary",
    }
    active_staff_section = (request.args.get("section") or "add_new_staff").strip().lower()
    if active_staff_section not in allowed_sections:
        active_staff_section = "add_new_staff"

    def _staff_redirect(section=None, **kwargs):
        target_section = (section or active_staff_section).strip().lower()
        if target_section not in allowed_sections:
            target_section = "add_new_staff"
        params = {"section": target_section}
        params.update(kwargs)
        return redirect(url_for("cafe.staff", **params))

    if request.method == "POST":
        action = request.form.get("action", "create")

        if action == "save_rulebook":
            if not user_has_any_role(g.current_user, "admin"):
                flash("Only Cafe Admin can publish attendance rule-book updates.", "error")
                return _staff_redirect("rulebook")
            title = request.form.get("rulebook_title", "Staff Attendance Rule Book").strip()
            content_text = request.form.get("rulebook_content", "").strip()
            uploaded = request.files.get("rulebook_file")
            if not title:
                title = "Staff Attendance Rule Book"
            if not content_text and (not uploaded or not uploaded.filename):
                flash("Add rule-book text or upload an updated rule-book file.", "error")
                return _staff_redirect("rulebook")
            file_path = None
            file_name = None
            if uploaded and uploaded.filename:
                extension = os.path.splitext(secure_filename(uploaded.filename))[1].lower()
                if extension not in {".pdf", ".txt", ".md", ".doc", ".docx"}:
                    flash("Rule-book uploads must be PDF, TXT, MD, DOC, or DOCX files.", "error")
                    return _staff_redirect("rulebook")
                version = next_rulebook_version()
                file_path = _save_uploaded_file(uploaded, "rulebooks", f"attendance-rules-v{version}")
                file_name = secure_filename(uploaded.filename)
            else:
                version = next_rulebook_version()
            AttendanceRuleBook.query.filter_by(active=True).update({"active": False})
            db.session.add(
                AttendanceRuleBook(
                    version=version,
                    title=title,
                    content_text=content_text or None,
                    file_path=file_path,
                    file_name=file_name,
                    active=True,
                    published_by_user_id=g.current_user.id,
                )
            )
            db.session.commit()
            flash(f"Attendance rule book v{version} is now published.", "success")
            return _staff_redirect("rulebook")

        if action == "create":
            from .staff_operations import check_token
            check_token()
            import re
            username = request.form.get('username', '').strip().lower()
            # Validate on the server as well as in the browser; existing IDs remain unchanged.
            if not re.fullmatch(r'[a-z0-9]+(?:\.[a-z0-9]+)*', username) or len(username) > 64:
                flash('Use a username such as firstName.lastName or firstName123 (letters, digits and single dots).', 'error')
                return _staff_redirect('add_new_staff')
            email = username + '@brownberriescafe.com'
            existing = User.query.filter_by(email=email).first()
            if existing:
                flash("A user with this email already exists.", "error")
                return _staff_redirect("add_new_staff")
            if len(request.form.get('password','')) < 12 or len(request.form.get('password','')) > 128:
                flash('Use a password with 12–128 characters.', 'error')
                return _staff_redirect('add_new_staff')
            roles = _parse_roles_from_form()

            new_user = User(
                full_name=request.form["full_name"].strip(),
                email=email,
                password_hash=generate_password_hash(request.form["password"]),
                role=roles[0],
                active=True,
            )
            new_user.set_assigned_roles(roles)
            _assign_user_type_from_role(new_user)
            db.session.add(new_user)
            db.session.flush()

            profile = _ensure_staff_profile(new_user)
            profile.joining_date = (
                date.fromisoformat(request.form["joining_date"])
                if request.form.get("joining_date")
                else None
            )
            profile.dob = date.fromisoformat(request.form["dob"]) if request.form.get("dob") else None
            profile.marital_status = request.form.get("marital_status", "").strip() or None
            profile.gender = request.form.get("gender", "").strip() or None
            profile.shift_start_time = _parse_time_only(request.form.get("shift_start_time"))
            profile.shift_end_time = _parse_time_only(request.form.get("shift_end_time"))
            profile.salary_type = request.form.get("salary_type", "").strip() or "monthly"
            salary_amount_raw = request.form.get("salary_amount", "").strip()
            profile.salary_amount = float(salary_amount_raw) if salary_amount_raw else None
            profile.probation_end_date = date.fromisoformat(request.form["probation_end_date"]) if request.form.get("probation_end_date") else None
            profile.emergency_contact = request.form.get("emergency_contact", "").strip() or None
            profile.archived = False
            db.session.commit()
            if request.headers.get('X-Staff-Onboarding') == '1':
                return jsonify(ok=True, user_id=new_user.id, email=new_user.email)
            flash("Staff member added.", "success")
            return _staff_redirect("active_staff")

        if action == "update":
            user = User.query.get_or_404(int(request.form["user_id"]))
            profile = _ensure_staff_profile(user)

            user.full_name = request.form["full_name"].strip()
            user.email = request.form["email"].strip().lower()
            duplicate = User.query.filter(User.email == user.email, User.id != user.id).first()
            if duplicate:
                flash("Another user already has this email.", "error")
                return _staff_redirect("active_staff")
            roles = _parse_roles_from_form()
            user.set_assigned_roles(roles)
            _assign_user_type_from_role(user)
            user.active = True if request.form.get("active") else False
            new_password = request.form.get("password", "").strip()
            if new_password:
                user.password_hash = generate_password_hash(new_password)

            profile.joining_date = (
                date.fromisoformat(request.form["joining_date"])
                if request.form.get("joining_date")
                else None
            )
            profile.dob = date.fromisoformat(request.form["dob"]) if request.form.get("dob") else None
            profile.marital_status = request.form.get("marital_status", "").strip() or None
            profile.gender = request.form.get("gender", "").strip() or None
            profile.shift_start_time = _parse_time_only(request.form.get("shift_start_time"))
            profile.shift_end_time = _parse_time_only(request.form.get("shift_end_time"))
            profile.phone = request.form.get("phone", "").strip() or None
            profile.alternate_contact = request.form.get("alternate_contact", "").strip() or None
            profile.emergency_contact = request.form.get("emergency_contact", "").strip() or None
            profile.address = request.form.get("address", "").strip() or None
            profile.salary_type = request.form.get("salary_type", "").strip() or None
            salary_amount_raw = request.form.get("salary_amount", "").strip()
            profile.salary_amount = float(salary_amount_raw) if salary_amount_raw else None
            profile.probation_end_date = date.fromisoformat(request.form["probation_end_date"]) if request.form.get("probation_end_date") else None
            profile.pan_number = request.form.get("pan_number", "").strip() or None
            profile.bank_account_name = request.form.get("bank_account_name", "").strip() or None
            profile.bank_account_number = request.form.get("bank_account_number", "").strip() or None
            profile.bank_ifsc = request.form.get("bank_ifsc", "").strip() or None
            profile.bank_name = request.form.get("bank_name", "").strip() or None
            profile.govt_id_type = request.form.get("govt_id_type", "").strip() or None
            profile.govt_id_number = request.form.get("govt_id_number", "").strip() or None
            govt_doc = request.files.get("govt_id_file")
            if govt_doc and govt_doc.filename:
                profile.govt_id_file_path = _save_uploaded_file(govt_doc, "staff_docs", f"govt-{user.id}")
            photo_file = request.files.get("photo_file")
            if photo_file and photo_file.filename:
                profile.photo_file_path = _save_uploaded_file(photo_file, "staff_photos", f"photo-{user.id}")
            profile.archived = not user.active
            db.session.commit()
            flash("Staff member updated.", "success")
            return _staff_redirect("active_staff")

        if action == "delete":
            user = User.query.get_or_404(int(request.form["user_id"]))
            if _is_protected_admin(user):
                flash("Cafe Admin cannot be deleted.", "error")
                return _staff_redirect("active_staff")
            result = retire_staff_account(user)
            if result == "archived":
                flash("Staff member has historical records, so the login was disabled and the account was archived.", "success")
            else:
                flash("Staff member deleted.", "success")
            return _staff_redirect("active_staff")

        if action == "archive":
            user = User.query.get_or_404(int(request.form["user_id"]))
            if user_has_any_role(user, "admin") and user.email == "admin@brownberries.local":
                flash("Cafe Admin cannot be archived.", "error")
                return _staff_redirect("active_staff")
            profile = _ensure_staff_profile(user)
            profile.archived = True
            user.active = False
            db.session.commit()
            flash("Staff member archived.", "success")
            return _staff_redirect("active_staff")

        if action == "restore":
            user = User.query.get_or_404(int(request.form["user_id"]))
            profile = _ensure_staff_profile(user)
            profile.archived = False
            user.active = True
            db.session.commit()
            flash("Staff member restored.", "success")
            return _staff_redirect("archived_staff")

        if action == "leave_decision":
            leave = StaffLeaveRequest.query.get_or_404(int(request.form["leave_id"]))
            decision = request.form.get("decision", "pending")
            if decision not in ["approved", "rejected", "pending", "requested_changes", "cancelled"]:
                decision = "pending"
            leave.admin_remarks = request.form.get("admin_remarks", "").strip() or None
            success, errors = apply_leave_decision(leave, decision, g.current_user)
            if not success:
                db.session.rollback()
                flash(" ".join(errors), "error")
                return _staff_redirect("leave_requests")
            db.session.add(
                StaffNotification(
                    user_id=leave.user_id,
                    category="leave",
                    message=f"Leave request #{leave.id} is now {leave.status.replace('_', ' ').title()}.",
                )
            )
            db.session.commit()
            flash("Leave request updated and attendance/balance records synchronized.", "success")
            return _staff_redirect("leave_requests")

        if action == "save_leave_settings":
            if not user_has_any_role(g.current_user, "admin"):
                flash("Only Cafe Admin can change leave policy settings.", "error")
                return _staff_redirect("leave_settings")
            policy = leave_policy()
            try:
                policy.monthly_earned_credit = max(0, float(request.form.get("monthly_earned_credit", 1)))
                policy.month_end_earned_credit = max(0, float(request.form.get("month_end_earned_credit", 1)))
                policy.max_continuous_days = max(1, int(request.form.get("max_continuous_days", 7)))
                policy.max_company_leaves = max(1, int(request.form.get("max_company_leaves", 2)))
                policy.urgent_leaves_per_year = max(0, float(request.form.get("urgent_leaves_per_year", 12)))
                policy.max_monthly_urgent_leaves = max(0, float(request.form.get("max_monthly_urgent_leaves", 3)))
                policy.role_cooldown_days = max(0, int(request.form.get("role_cooldown_days", 1)))
            except (TypeError, ValueError):
                db.session.rollback()
                flash("Leave policy values must be valid numbers.", "error")
                return _staff_redirect("leave_settings")
            policy.urgent_requires_probation = bool(request.form.get("urgent_requires_probation"))
            weekly = weekly_off_config()
            weekly.enabled = bool(request.form.get("weekly_off_enabled"))
            try:
                weekly.weekday = min(6, max(0, int(request.form.get("weekly_off_weekday", 6))))
            except (TypeError, ValueError):
                weekly.weekday = 6
            weekly.label = request.form.get("weekly_off_label", "Weekly Off").strip() or "Weekly Off"
            db.session.commit()
            flash("Leave policy and weekly-off settings saved.", "success")
            return _staff_redirect("leave_settings")

        if action == "add_holiday":
            if not user_has_any_role(g.current_user, "admin"):
                flash("Only Cafe Admin can manage company holidays.", "error")
                return _staff_redirect("leave_settings")
            try:
                holiday_date = date.fromisoformat(request.form["holiday_date"])
            except (KeyError, TypeError, ValueError):
                flash("Please enter a valid holiday date.", "error")
                return _staff_redirect("leave_settings")
            if CompanyHoliday.query.filter_by(holiday_date=holiday_date).first():
                flash("A company holiday already exists for that date.", "error")
                return _staff_redirect("leave_settings")
            db.session.add(CompanyHoliday(holiday_date=holiday_date, name=request.form.get("holiday_name", "").strip() or "Company Holiday", active=True))
            db.session.commit()
            flash("Company holiday added.", "success")
            return _staff_redirect("leave_settings")

        if action == "delete_holiday":
            if not user_has_any_role(g.current_user, "admin"):
                flash("Only Cafe Admin can manage company holidays.", "error")
                return _staff_redirect("leave_settings")
            holiday = CompanyHoliday.query.get_or_404(int(request.form["holiday_id"]))
            db.session.delete(holiday)
            db.session.commit()
            flash("Company holiday removed.", "success")
            return _staff_redirect("leave_settings")

        if action == "update_role_leave_rule":
            if not user_has_any_role(g.current_user, "admin"):
                flash("Only Cafe Admin can manage role leave rules.", "error")
                return _staff_redirect("leave_settings")
            role_name = request.form.get("role_name", "").strip().lower()
            if not role_name:
                flash("Role name is required.", "error")
                return _staff_redirect("leave_settings")
            rule = RoleLeaveRule.query.filter_by(role_name=role_name).first()
            if not rule:
                rule = RoleLeaveRule(role_name=role_name)
                db.session.add(rule)
            rule.enabled = bool(request.form.get("enabled"))
            try:
                rule.max_concurrent_on_leave = max(1, int(request.form.get("max_concurrent_on_leave", 1)))
                rule.cooldown_days = max(0, int(request.form.get("cooldown_days", 1)))
            except (TypeError, ValueError):
                db.session.rollback()
                flash("Role rule values must be valid numbers.", "error")
                return _staff_redirect("leave_settings")
            db.session.commit()
            flash("Role leave rule updated.", "success")
            return _staff_redirect("leave_settings")

        if action == "attendance_for_user":
            target_user_id = int(request.form["target_user_id"])
            try:
                attendance_date = date.fromisoformat(request.form["attendance_date"])
                check_in_time = attendance_datetime_for(attendance_date, request.form.get("check_in_time"))
                check_out_time = attendance_datetime_for(attendance_date, request.form.get("check_out_time"))
            except (KeyError, TypeError, ValueError):
                flash("Enter a valid attendance date and time values.", "error")
                return _staff_redirect("attendance_entry", attendance_user_id=target_user_id)
            status = (request.form.get("status") or "").strip()
            valid_statuses = {value for value, _ in ATTENDANCE_STATUS_OPTIONS if value}
            if status and status not in valid_statuses:
                status = ""
            notes = request.form.get("notes", "").strip() or None
            if check_in_time and check_out_time and check_out_time < check_in_time:
                flash("Check-out time cannot be before check-in time.", "error")
                return _staff_redirect("attendance_entry", attendance_user_id=target_user_id)
            existing = StaffAttendance.query.filter_by(
                user_id=target_user_id, attendance_date=attendance_date
            ).first()
            if existing:
                existing.check_in_at = check_in_time
                existing.check_out_at = check_out_time
                existing.notes = notes
                existing.manager_override = True
                refresh_attendance_row(
                    existing,
                    manual_status=status,
                    leniency_minutes=_attendance_settings()["leniency_minutes"],
                    force_recalculate=not bool(status),
                )
            else:
                existing = StaffAttendance(
                    user_id=target_user_id,
                    attendance_date=attendance_date,
                    status=status or "absent",
                    check_in_at=check_in_time,
                    check_out_at=check_out_time,
                    manager_override=True,
                    notes=notes,
                )
                db.session.add(existing)
                refresh_attendance_row(
                    existing,
                    manual_status=status,
                    leniency_minutes=_attendance_settings()["leniency_minutes"],
                    force_recalculate=not bool(status),
                )
            db.session.commit()
            flash("Attendance override saved for selected staff member.", "success")
            return _staff_redirect("attendance_entry", attendance_user_id=target_user_id)

        if action == "checkout_active_session":
            attendance_id = int(request.form["attendance_id"])
            existing = StaffAttendance.query.get_or_404(attendance_id)
            if not existing.check_in_at or existing.check_out_at:
                flash("This session is already closed.", "error")
                return _staff_redirect("attendance_entry", attendance_user_id=existing.user_id)
            try:
                checkout_time = attendance_datetime_for(
                    existing.attendance_date,
                    request.form.get("check_out_time"),
                )
            except (TypeError, ValueError):
                flash("Enter a valid check-out time.", "error")
                return _staff_redirect("attendance_entry", attendance_user_id=existing.user_id)
            checkout_time = checkout_time or datetime.now(IST_TZ).replace(tzinfo=None)
            if checkout_time < existing.check_in_at:
                checkout_time = existing.check_in_at
            existing.check_out_at = checkout_time
            existing.check_out_method = "admin_override"
            existing.manager_override = True
            admin_note = f"Checked out by {g.current_user.full_name}"
            existing.notes = (
                f"{existing.notes} | {admin_note}"[:255]
                if existing.notes
                else admin_note
            )
            refresh_attendance_row(existing, leniency_minutes=_attendance_settings()["leniency_minutes"], force_recalculate=True)
            db.session.commit()
            flash("Active session checked out.", "success")
            return _staff_redirect("attendance_entry", attendance_user_id=existing.user_id)

        if action == "checkout_all_active_sessions":
            rows = StaffAttendance.query.filter(
                StaffAttendance.check_in_at.is_not(None),
                StaffAttendance.check_out_at.is_(None),
            ).all()
            if not rows:
                flash("There are no active sessions to close.", "error")
                return _staff_redirect("attendance_entry")
            raw_time = request.form.get("bulk_check_out_time")
            for existing in rows:
                try:
                    checkout_time = attendance_datetime_for(existing.attendance_date, raw_time)
                except (TypeError, ValueError):
                    checkout_time = None
                if not checkout_time:
                    checkout_time = datetime.now(IST_TZ).replace(tzinfo=None) if existing.attendance_date == datetime.now(IST_TZ).date() else datetime.combine(existing.attendance_date, time(18, 0))
                if checkout_time < existing.check_in_at:
                    checkout_time = existing.check_in_at
                existing.check_out_at = checkout_time
                existing.check_out_method = "admin_bulk_checkout"
                existing.manager_override = True
                admin_note = f"Bulk checked out by {g.current_user.full_name}"
                existing.notes = (
                    f"{existing.notes} | {admin_note}"[:255]
                    if existing.notes
                    else admin_note
                )
                refresh_attendance_row(existing, leniency_minutes=_attendance_settings()["leniency_minutes"], force_recalculate=True)
            db.session.commit()
            flash(f"Closed {len(rows)} active session(s).", "success")
            return _staff_redirect("attendance_entry")

    excluded_staff_emails = ["qr.guest@brownberries.local", "delivery.guest@brownberries.local"]
    staff_users = (
        User.query.filter(~User.email.in_(excluded_staff_emails))
        .order_by(User.full_name.asc())
        .all()
    )
    for staff_user in staff_users:
        _ensure_staff_profile(staff_user)
    db.session.commit()
    staff_profiles = [u.staff_profile for u in staff_users if u.staff_profile]
    active_profiles = [s for s in staff_profiles if not s.archived and s.user.active]
    archived_profiles = [s for s in staff_profiles if s.archived or not s.user.active]
    active_staff_ids = [s.user_id for s in active_profiles]
    today_ist = datetime.now(IST_TZ).date()
    attendance_today = {
        row.user_id: row
        for row in StaffAttendance.query.filter_by(attendance_date=today_ist).all()
    }
    attendance_latest = {}
    latest_rows = (
        StaffAttendance.query.order_by(
            StaffAttendance.user_id.asc(), StaffAttendance.attendance_date.desc()
        ).all()
    )
    for row in latest_rows:
        if row.user_id not in attendance_latest:
            attendance_latest[row.user_id] = row
    leave_summary = {}
    for staff_user in staff_users:
        pending = StaffLeaveRequest.query.filter_by(user_id=staff_user.id, status="pending").count()
        approved = StaffLeaveRequest.query.filter_by(user_id=staff_user.id, status="approved").count()
        leave_summary[staff_user.id] = {"pending": pending, "approved": approved}
    leave_requests = (
        StaffLeaveRequest.query.join(User, StaffLeaveRequest.user_id == User.id)
        .filter(User.id.in_(active_staff_ids))
        .order_by(StaffLeaveRequest.created_at.desc())
        .all()
    )
    active_attendance_sessions = (
        StaffAttendance.query.join(User, StaffAttendance.user_id == User.id)
        .options(joinedload(StaffAttendance.user))
        .filter(
            User.active.is_(True),
            User.id.in_(active_staff_ids),
            StaffAttendance.check_in_at.is_not(None),
            StaffAttendance.check_out_at.is_(None),
        )
        .order_by(StaffAttendance.check_in_at.asc())
        .all()
    )

    selected_user_id = request.args.get("attendance_user_id", type=int)
    selected_month = request.args.get("attendance_month", type=int) or today_ist.month
    selected_year = request.args.get("attendance_year", type=int) or today_ist.year
    if selected_month < 1 or selected_month > 12:
        selected_month = today_ist.month
    if selected_year < 2000 or selected_year > 2100:
        selected_year = today_ist.year
    if selected_user_id not in active_staff_ids:
        selected_user_id = None
    if not selected_user_id and active_profiles:
        selected_user_id = active_profiles[0].user_id

    days_in_month = calendar.monthrange(selected_year, selected_month)[1]
    calendar_month_rows = calendar.Calendar(firstweekday=0).monthdayscalendar(selected_year, selected_month)
    selected_start = date(selected_year, selected_month, 1)
    selected_end = date(selected_year, selected_month, days_in_month)
    now_ist_naive = datetime.now(IST_TZ).replace(tzinfo=None)
    selected_attendance_map = {}
    if selected_user_id:
        rows = StaffAttendance.query.filter(
            StaffAttendance.user_id == selected_user_id,
            StaffAttendance.attendance_date >= selected_start,
            StaffAttendance.attendance_date <= selected_end,
        ).all()
        selected_days = aggregate_attendance_rows(rows, now=now_ist_naive)
        selected_attendance_map = {row.attendance_date.day: row.status for row in selected_days}
        for holiday in CompanyHoliday.query.filter(
            CompanyHoliday.active.is_(True),
            CompanyHoliday.holiday_date >= selected_start,
            CompanyHoliday.holiday_date <= selected_end,
        ).all():
            selected_attendance_map.setdefault(holiday.holiday_date.day, "company_holiday")
        weekly_config = weekly_off_config()
        if weekly_config.enabled:
            for day_number in range(1, days_in_month + 1):
                day_value = date(selected_year, selected_month, day_number)
                if day_value.weekday() == weekly_config.weekday:
                    selected_attendance_map.setdefault(day_number, "weekly_off")

    shared_leave_map = {}
    approved_month_leaves = StaffLeaveRequest.query.filter(
        StaffLeaveRequest.user_id.in_(active_staff_ids),
        StaffLeaveRequest.status == "approved",
        StaffLeaveRequest.start_date <= selected_end,
        StaffLeaveRequest.end_date >= selected_start,
    ).options(joinedload(StaffLeaveRequest.user)).all()
    for leave in approved_month_leaves:
        cursor = max(leave.start_date, selected_start)
        finish = min(leave.end_date, selected_end)
        while cursor <= finish:
            shared_leave_map.setdefault(cursor.isoformat(), []).append(
                f"{leave.user.full_name} · {leave.leave_type.title()}"
            )
            cursor += timedelta(days=1)
    for holiday in CompanyHoliday.query.filter(
        CompanyHoliday.active.is_(True),
        CompanyHoliday.holiday_date >= selected_start,
        CompanyHoliday.holiday_date <= selected_end,
    ).all():
        shared_leave_map.setdefault(holiday.holiday_date.isoformat(), []).append(f"Everyone · {holiday.name}")
    weekly_config = weekly_off_config()
    if weekly_config.enabled:
        for day_number in range(1, days_in_month + 1):
            day_value = date(selected_year, selected_month, day_number)
            if day_value.weekday() == weekly_config.weekday:
                shared_leave_map.setdefault(day_value.isoformat(), []).append(f"Everyone · {weekly_config.label}")

    payroll_month = request.args.get("payroll_month", type=int) or today_ist.month
    payroll_year = request.args.get("payroll_year", type=int) or today_ist.year
    if payroll_month < 1 or payroll_month > 12:
        payroll_month = today_ist.month
    if payroll_year < 2000 or payroll_year > 2100:
        payroll_year = today_ist.year
    payroll_days = calendar.monthrange(payroll_year, payroll_month)[1]
    payroll_start = date(payroll_year, payroll_month, 1)
    payroll_end = date(payroll_year, payroll_month, payroll_days)
    payroll_rows = []
    total_payroll_estimate = 0.0
    total_asset_charge = 0.0
    total_net_payroll_estimate = 0.0
    today_attendance_rows = StaffAttendance.query.filter(
        StaffAttendance.attendance_date == today_ist, StaffAttendance.user_id.in_(active_staff_ids)).all()
    doc_pending_count = StaffDocument.query.filter(
        StaffDocument.verification_status.in_(["pending", "rejected"])
    ).count()
    pending_leave_count = StaffLeaveRequest.query.filter(
        StaffLeaveRequest.status == "pending", StaffLeaveRequest.user_id.in_(active_staff_ids)).count()
    pending_documents = (
        StaffDocument.query.join(User, StaffDocument.user_id == User.id)
        .options(joinedload(StaffDocument.user), joinedload(StaffDocument.uploaded_by))
        .filter(StaffDocument.verification_status.in_(["pending", "rejected"]))
        .order_by(StaffDocument.created_at.desc())
        .all()
    )
    leave_policy_row = leave_policy()
    weekly_off_row = weekly_off_config()
    current_rulebook = ensure_rulebook_default()
    rulebook_versions = AttendanceRuleBook.query.order_by(AttendanceRuleBook.version.desc()).limit(20).all()
    company_holidays = CompanyHoliday.query.filter_by(active=True).order_by(CompanyHoliday.holiday_date.asc()).all()
    role_leave_rules = RoleLeaveRule.query.order_by(RoleLeaveRule.role_name.asc()).all()
    staff_leave_balances = {
        row.user_id: row
        for row in LeaveBalance.query.join(User).filter(User.active.is_(True)).all()
    }
    payroll_asset_allocations = (
        ReusableInventoryLossAllocation.query.join(ReusableInventoryLossEvent)
        .filter(
            ReusableInventoryLossEvent.loss_date >= payroll_start,
            ReusableInventoryLossEvent.loss_date <= payroll_end,
            ReusableInventoryLossAllocation.settlement_status.in_(["pending", "deducted"]),
        )
        .all()
    )
    payroll_asset_charge_map: dict[int, float] = {}
    for allocation in payroll_asset_allocations:
        payroll_asset_charge_map[allocation.user_id] = round(
            payroll_asset_charge_map.get(allocation.user_id, 0.0)
            + float(allocation.charge_amount or 0),
            2,
        )
    from .payroll_periods import salary_periods
    payroll_period = salary_periods(payroll_year, payroll_month, 0)
    for profile in active_profiles:
        staff_user = profile.user
        payroll_attendance_rows = StaffAttendance.query.filter(
            StaffAttendance.user_id == staff_user.id,
            StaffAttendance.attendance_date >= payroll_start,
            StaffAttendance.attendance_date <= payroll_end,
        ).all()
        payroll_attendance_rows = aggregate_attendance_rows(payroll_attendance_rows, now=now_ist_naive)
        present_days = sum(1 for row in payroll_attendance_rows if row.status in ["present_all_day", "late_entry", "early_exit", "weekly_off", "on_leave", "earned_leave", "company_holiday"])
        half_days = sum(1 for row in payroll_attendance_rows if row.status in ["first_half", "second_half", "half_day_leave", "half_day_earned_leave", "half_day_urgent_leave"])
        sick_days = sum(1 for row in payroll_attendance_rows if row.status == "sick_leave")
        unpaid_days = sum(max(0.0, 1.0 - attendance_pay_fraction(row.status)) for row in payroll_attendance_rows)
        payable_days = sum(attendance_pay_fraction(row.status) for row in payroll_attendance_rows)
        salary_amount = float(profile.salary_amount or 0)
        per_day_salary = round((salary_amount / payroll_days), 2) if salary_amount else 0.0
        periods = salary_periods(payroll_year, payroll_month, salary_amount,
            [(row.attendance_date, attendance_pay_fraction(row.status)) for row in payroll_attendance_rows])
        from .staff_operations import penalty_totals
        penalty_first, penalty_second = penalty_totals(staff_user.id,periods['first_due'],periods['second_due'])
        penalty_charge=float(penalty_first+penalty_second)
        estimated_pay = float(periods['gross'])
        asset_charge = payroll_asset_charge_map.get(staff_user.id, 0.0)
        net_estimated_pay = round(max(0.0, estimated_pay - asset_charge - penalty_charge), 2)
        outstanding_asset_charge = round(max(0.0, asset_charge - estimated_pay), 2)
        total_payroll_estimate += estimated_pay
        total_asset_charge += asset_charge
        total_net_payroll_estimate += net_estimated_pay
        payroll_rows.append(
            {
                "user": staff_user,
                "profile": profile,
                "present_days": present_days,
                "half_days": half_days,
                "sick_days": sick_days,
                "unpaid_days": round(unpaid_days, 2),
                "payable_days": round(payable_days, 2),
                "per_day_salary": per_day_salary,
                "estimated_pay": estimated_pay,
                "first_half_estimate": float(periods['first']),
                "second_half_estimate": float(periods['second']),
                "penalty_charge": penalty_charge,
                "penalty_first":float(penalty_first),"penalty_second":float(penalty_second),
                "asset_charge": asset_charge,
                "net_estimated_pay": net_estimated_pay,
                "outstanding_asset_charge": outstanding_asset_charge,
            }
        )

    from .staff_operations import StaffDischarge, StaffDayEntry, token as staff_ops_token
    discharge_map={r.user_id:r for r in StaffDischarge.query.all()}
    half_day_map={r.day.day:r for r in StaffDayEntry.query.filter_by(user_id=selected_user_id).filter(StaffDayEntry.day>=selected_start,StaffDayEntry.day<=selected_end)}
    for half_entry in StaffDayEntry.query.filter(StaffDayEntry.user_id.in_(active_staff_ids),StaffDayEntry.day>=selected_start,StaffDayEntry.day<=selected_end):
        off=[label+': '+value for label,value in [('1st',half_entry.first_half),('2nd',half_entry.second_half)]] if half_entry.first_half!='P' or half_entry.second_half!='P' else []
        if off:
            person=next((p.user.full_name for p in active_profiles if p.user_id==half_entry.user_id),'Staff')
            shared_leave_map.setdefault(half_entry.day.isoformat(),[]).append(person+' ('+', '.join(off)+')')

    from .fingerprint import Registration
    return render_template(
        "cafe/staff_admin.html",
        fingerprint_dates=dict(db.session.query(Registration.user_id, Registration.enrolled).all())
            if active_staff_section == 'active_staff' else {},
        discharge_map=discharge_map, staff_ops_csrf=staff_ops_token(), half_day_map=half_day_map,
        active_profiles=active_profiles,
        archived_profiles=archived_profiles,
        attendance_today=attendance_today,
        attendance_latest=attendance_latest,
        leave_summary=leave_summary,
        leave_requests=leave_requests,
        attendance_user_id=selected_user_id,
        attendance_month=selected_month,
        attendance_year=selected_year,
        attendance_month_rows=calendar_month_rows,
        today_date=today_ist.isoformat(),
        selected_attendance_map=selected_attendance_map,
        shared_leave_map=shared_leave_map,
        staff_role_options=_get_role_options(),
        user_types=UserType.query.order_by(UserType.name.asc()).all(),
        active_staff_section=active_staff_section,
        attendance_status_options=ATTENDANCE_STATUS_OPTIONS,
        active_attendance_sessions=active_attendance_sessions,
        payroll_rows=payroll_rows,
        payroll_period=payroll_period,
        first_half_total=sum(row['first_half_estimate'] for row in payroll_rows),
        second_half_total=sum(row['second_half_estimate'] for row in payroll_rows),
        payroll_month=payroll_month,
        payroll_year=payroll_year,
        total_payroll_estimate=round(total_payroll_estimate, 2),
        total_asset_charge=round(total_asset_charge, 2),
        total_net_payroll_estimate=round(total_net_payroll_estimate, 2),
        today_attendance_count=len(today_attendance_rows),
        document_pending_count=doc_pending_count,
        pending_documents=pending_documents,
        pending_leave_count=pending_leave_count,
        leave_policy=leave_policy_row,
        weekly_off_config=weekly_off_row,
        company_holidays=company_holidays,
        role_leave_rules=role_leave_rules,
        staff_leave_balances=staff_leave_balances,
        current_rulebook=current_rulebook,
        rulebook_versions=rulebook_versions,
    )


@bp.route("/user-types", methods=["GET", "POST"])
@roles_required("admin")
def user_types():
    _ensure_role_templates_exist()
    if request.method == "POST":
        action = request.form.get("action", "create")
        if action == "create":
            name = request.form.get("name", "").strip()
            if not name:
                flash("User type name is required.", "error")
                return redirect(url_for("cafe.user_types"))
            if UserType.query.filter(db.func.lower(UserType.name) == name.lower()).first():
                flash("User type already exists.", "error")
                return redirect(url_for("cafe.user_types"))
            ut = UserType(name=name)
            for field in [
                "can_access_cafe", "can_access_library", "can_manage_staff", "can_manage_menu",
                "can_manage_orders", "can_manage_kitchen", "can_manage_inventory", "can_manage_cashier",
                "can_manage_stats", "can_manage_library_members", "can_manage_library_books",
                "can_manage_library_loans", "can_manage_library_payments", "can_manage_library_plans",
                "can_view_staff_profiles", "can_upload_salary", "can_view_delivery_locations",
            ]:
                setattr(ut, field, True if request.form.get(field) else False)
            # Operational requirement: all roles can take orders and view running orders.
            ut.can_manage_orders = True
            ut.can_manage_kitchen = True
            db.session.add(ut)
            db.session.commit()
            flash("User type created.", "success")
            return redirect(url_for("cafe.user_types"))
        if action == "update":
            ut = UserType.query.get_or_404(int(request.form["user_type_id"]))
            ut.name = request.form.get("name", ut.name).strip() or ut.name
            for field in [
                "can_access_cafe", "can_access_library", "can_manage_staff", "can_manage_menu",
                "can_manage_orders", "can_manage_kitchen", "can_manage_inventory", "can_manage_cashier",
                "can_manage_stats", "can_manage_library_members", "can_manage_library_books",
                "can_manage_library_loans", "can_manage_library_payments", "can_manage_library_plans",
                "can_view_staff_profiles", "can_upload_salary", "can_view_delivery_locations",
            ]:
                setattr(ut, field, True if request.form.get(f"{field}_{ut.id}") else False)
            ut.can_manage_orders = True
            ut.can_manage_kitchen = True
            db.session.commit()
            flash("User type updated.", "success")
            return redirect(url_for("cafe.user_types"))
        if action == "delete":
            ut = UserType.query.get_or_404(int(request.form["user_type_id"]))
            in_use = User.query.filter(
                db.or_(User.user_type_id == ut.id, db.func.lower(User.role) == ut.name.lower())
            ).count()
            if in_use > 0:
                flash(
                    f"Cannot delete role '{ut.name}' because it is assigned to {in_use} user(s). Reassign users first.",
                    "error",
                )
                return redirect(url_for("cafe.user_types"))
            db.session.delete(ut)
            db.session.commit()
            flash("Role template deleted.", "success")
            return redirect(url_for("cafe.user_types"))
    return render_template("cafe/user_types.html", user_types=UserType.query.order_by(UserType.name.asc()).all())


@bp.route("/staff/attendance/export")
@roles_required("admin", "manager")
def export_staff_attendance():
    user_id = request.args.get("user_id", type=int)
    month = request.args.get("month", type=int)
    year = request.args.get("year", type=int)
    user = User.query.get_or_404(user_id)
    today_ist = datetime.now(IST_TZ).date()
    if month is None or month < 1 or month > 12:
        month = today_ist.month
    if year is None or year < 2000 or year > 2100:
        year = today_ist.year
    days_in_month = calendar.monthrange(year, month)[1]
    from_dt = date(year, month, 1)
    to_dt = date(year, month, days_in_month)
    logs = (
        StaffAttendance.query.filter(
            StaffAttendance.user_id == user.id,
            StaffAttendance.attendance_date >= from_dt,
            StaffAttendance.attendance_date <= to_dt,
        )
        .order_by(StaffAttendance.attendance_date.asc())
        .all()
    )
    logs = sorted(
        aggregate_attendance_rows(logs, now=datetime.now(IST_TZ).replace(tzinfo=None)),
        key=lambda row: row.attendance_date,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "Attendance"
    ws.append(["Staff Name", "Email", "Date", "Status", "Check In", "Check Out", "Worked Hours", "Flags", "Notes"])
    for row in logs:
        ws.append([
            user.full_name,
            user.email,
            row.attendance_date.isoformat(),
            attendance_status_label(row.status),
            row.check_in_at.strftime("%I:%M:%S %p") if row.check_in_at else "",
            row.check_out_at.strftime("%I:%M:%S %p") if row.check_out_at else "",
            worked_hours_for_row(row),
            ", ".join(attendance_flags_for_row(row)),
            row.notes or "",
        ])
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    safe_name = user.full_name.lower().replace(" ", "-")
    filename = f"{safe_name}-attendance-{year}-{month:02d}.xlsx"
    return Response(
        output.getvalue(),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    )


@bp.route("/staff/<int:user_id>/id-card")
@roles_required("admin", "manager")
def download_staff_id_card(user_id):
    user = User.query.get_or_404(user_id)
    profile = _ensure_staff_profile(user)
    output = _build_staff_id_card(user, profile)
    filename = f"{user.full_name.lower().replace(' ', '-')}-staff-id.png"
    return Response(
        output.getvalue(),
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "image/png",
        },
    )


@bp.route("/staff/<int:user_id>/govt-id")
@roles_required("admin", "manager")
def download_staff_govt_id(user_id):
    user = User.query.get_or_404(user_id)
    profile = _ensure_staff_profile(user)
    if not profile.govt_id_file_path:
        flash("No Govt ID file uploaded for this staff member.", "error")
        return redirect(url_for("cafe.staff"))
    full_path = os.path.join(current_app.config["UPLOADS_ROOT"], profile.govt_id_file_path)
    if not os.path.exists(full_path):
        flash("Govt ID file is missing from storage.", "error")
        return redirect(url_for("cafe.staff"))
    with open(full_path, "rb") as f:
        data = f.read()
    filename = os.path.basename(full_path)
    return Response(
        data,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "application/octet-stream",
        },
    )


@bp.route("/my-staff", methods=["GET", "POST"])
@login_required
def my_staff():
    user = g.current_user
    run_leave_maintenance()
    if _is_staff_user(user):
        profile = _ensure_staff_profile(user)
        db.session.commit()
    else:
        profile = user.staff_profile
    if request.method == "POST":
        action = request.form.get("action")
        if action == "check_in":
            flash("Please use the staff attendance QR to check in from the cafe premises.", "error")
            return redirect(url_for("main.staff_attendance_check_in"))

        if action == "check_out":
            existing = (
                StaffAttendance.query.filter(
                    StaffAttendance.user_id == user.id,
                    StaffAttendance.check_in_at.is_not(None),
                    StaffAttendance.check_out_at.is_(None),
                )
                .order_by(StaffAttendance.attendance_date.desc(), StaffAttendance.check_in_at.desc())
                .first()
            )
            if not existing or not existing.check_in_at:
                flash("No active check-in session found.", "error")
                return redirect(url_for("cafe.my_staff"))
            existing.check_out_at = datetime.now(IST_TZ).replace(tzinfo=None)
            existing.check_out_method = "profile"
            existing.manager_override = False
            refresh_attendance_row(existing, leniency_minutes=_attendance_settings()["leniency_minutes"])
            flash("Check-out recorded.", "success")
            db.session.commit()
            return redirect(url_for("cafe.my_staff"))

        if action == "leave":
            try:
                start_date = date.fromisoformat(request.form["start_date"])
                end_date = date.fromisoformat(request.form["end_date"])
            except (KeyError, TypeError, ValueError):
                flash("Please enter valid leave dates.", "error")
                return redirect(url_for("cafe.my_staff"))
            leave_type = request.form.get("leave_type", "earned").strip().lower()
            from_shift = request.form.get("from_shift", "first_half").strip().lower()
            to_shift = request.form.get("to_shift", "second_half").strip().lower()
            errors, duration = validate_leave_request(user, leave_type, start_date, end_date, from_shift, to_shift)
            if errors:
                db.session.rollback()
                flash(" ".join(errors), "error")
                return redirect(url_for("cafe.my_staff"))
            db.session.add(
                StaffLeaveRequest(
                    user_id=user.id,
                    leave_type=leave_type,
                    start_date=start_date,
                    end_date=end_date,
                    from_shift=from_shift,
                    to_shift=to_shift,
                    duration_days=duration,
                    reason=request.form.get("reason", "").strip() or None,
                    status="pending",
                )
            )
            db.session.commit()
            flash("Leave request submitted.", "success")
            return redirect(url_for("cafe.my_staff"))

        if action == "change_password":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            if not check_password_hash(user.password_hash, current_password):
                flash("Current password is incorrect.", "error")
                return redirect(url_for("cafe.my_staff"))
            if len(new_password) < 6:
                flash("New password must be at least 6 characters.", "error")
                return redirect(url_for("cafe.my_staff"))
            if new_password != confirm_password:
                flash("New password and confirmation do not match.", "error")
                return redirect(url_for("cafe.my_staff"))
            user.password_hash = generate_password_hash(new_password)
            db.session.commit()
            flash("Password changed successfully.", "success")
            return redirect(url_for("cafe.my_staff"))

    attendance_logs = (
        StaffAttendance.query.filter_by(user_id=user.id)
        .order_by(StaffAttendance.attendance_date.desc())
        .all()
    )
    attendance_changed = False
    for row in attendance_logs:
        before = row.status
        refresh_attendance_row(
            row,
            manual_status=before if (row.manager_override and not (row.check_in_at or row.check_out_at)) else None,
            leniency_minutes=_attendance_settings()["leniency_minutes"],
        )
        if row.status != before:
            attendance_changed = True
    if attendance_changed:
        db.session.commit()
    attendance_logs = aggregate_attendance_rows(
        attendance_logs,
        now=datetime.now(IST_TZ).replace(tzinfo=None),
    )
    leave_logs = (
        StaffLeaveRequest.query.filter_by(user_id=user.id)
        .order_by(StaffLeaveRequest.created_at.desc())
        .limit(40)
        .all()
    )
    today_ist = datetime.now(IST_TZ).date()
    month_start = today_ist.replace(day=1)
    month_logs = [row for row in attendance_logs if row.attendance_date >= month_start]
    attendance_settings = _attendance_settings()
    attendance_summary = build_attendance_summary(
        month_logs,
        leniency_minutes=attendance_settings["leniency_minutes"],
    )
    today_attendance = next((row for row in attendance_logs if row.attendance_date == today_ist), None)
    active_attendance_session = next((row for row in attendance_logs if row.check_in_at and not row.check_out_at), None)
    next_attendance_action = "completed"
    if active_attendance_session:
        next_attendance_action = "check_out"
    elif not today_attendance or not today_attendance.check_in_at:
        next_attendance_action = "check_in"
    return render_template(
        "cafe/staff_self.html",
        profile=profile,
        attendance_logs=attendance_logs,
        leave_logs=leave_logs,
        attendance_summary=attendance_summary,
        today_attendance=today_attendance,
        active_attendance_session=active_attendance_session,
        next_attendance_action=next_attendance_action,
        attendance_status_label=attendance_status_label,
        attendance_flags_for_row=lambda row: attendance_flags_for_row(
            row,
            leniency_minutes=attendance_settings["leniency_minutes"],
        ),
        worked_hours_for_row=worked_hours_for_row,
        leave_type_options=SELF_LEAVE_TYPE_OPTIONS,
    )
