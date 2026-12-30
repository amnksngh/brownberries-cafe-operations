import json
from datetime import date, datetime

from .extensions import db


class TimestampMixin:
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class User(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(50), nullable=False, default="staff")
    roles_json = db.Column(db.Text, nullable=True)
    user_type_id = db.Column(db.Integer, db.ForeignKey("user_type.id"), nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    user_type = db.relationship("UserType", backref="users")

    def assigned_roles(self) -> list[str]:
        roles: list[str] = []
        if self.roles_json:
            try:
                raw = json.loads(self.roles_json)
                if isinstance(raw, list):
                    for value in raw:
                        role_name = str(value or "").strip().lower()
                        if role_name and role_name not in roles:
                            roles.append(role_name)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        primary = (self.role or "").strip().lower()
        if primary and primary not in roles:
            roles.insert(0, primary)
        return roles or ["staff"]

    def set_assigned_roles(self, roles: list[str] | tuple[str, ...]):
        normalized: list[str] = []
        for value in roles or []:
            role_name = str(value or "").strip().lower()
            if role_name and role_name not in normalized:
                normalized.append(role_name)
        if not normalized:
            normalized = ["staff"]
        self.role = normalized[0]
        self.roles_json = json.dumps(normalized)

    def has_role(self, role_name: str) -> bool:
        return str(role_name or "").strip().lower() in self.assigned_roles()

    def has_any_role(self, *role_names: str) -> bool:
        assigned = set(self.assigned_roles())
        return any(str(role_name or "").strip().lower() in assigned for role_name in role_names)

    def display_roles(self) -> str:
        return ", ".join(role.replace("_", " ").title() for role in self.assigned_roles())


class UserType(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    can_access_cafe = db.Column(db.Boolean, default=False, nullable=False)
    can_access_library = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_staff = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_menu = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_orders = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_kitchen = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_inventory = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_cashier = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_stats = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_library_members = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_library_books = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_library_loans = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_library_payments = db.Column(db.Boolean, default=False, nullable=False)
    can_manage_library_plans = db.Column(db.Boolean, default=False, nullable=False)
    can_view_staff_profiles = db.Column(db.Boolean, default=False, nullable=False)
    can_upload_salary = db.Column(db.Boolean, default=False, nullable=False)
    can_view_delivery_locations = db.Column(db.Boolean, default=False, nullable=False)


class CafeTable(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    seating_capacity = db.Column(db.Integer, nullable=False, default=2)
    metadata_note = db.Column(db.String(255), nullable=True)
    qr_slug = db.Column(db.String(120), unique=True, nullable=False)
    last_staff_call_at = db.Column(db.DateTime, nullable=True)
    service_charge_opt_out_requested = db.Column(db.Boolean, default=False, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)


class MenuCategory(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)


class MenuSubcategory(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("menu_category.id"), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    category = db.relationship("MenuCategory", backref="subcategories")


class MenuType(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)


class MenuNavGroup(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), nullable=False, unique=True)
    label = db.Column(db.String(80), nullable=False)
    display_order = db.Column(db.Integer, default=0, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    is_global_default = db.Column(db.Boolean, default=False, nullable=False)
    sections = db.relationship(
        "MenuNavSection",
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="MenuNavSection.display_order, MenuNavSection.id",
    )


class MenuNavSection(TimestampMixin, db.Model):
    __table_args__ = (db.UniqueConstraint("group_id", "slug", name="uq_menu_nav_section_group_slug"),)

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("menu_nav_group.id"), nullable=False)
    slug = db.Column(db.String(80), nullable=False)
    label = db.Column(db.String(80), nullable=False)
    display_order = db.Column(db.Integer, default=0, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    is_default = db.Column(db.Boolean, default=False, nullable=False)
    collection_kind = db.Column(db.String(40), default="catalog", nullable=False)
    group = db.relationship("MenuNavGroup", back_populates="sections")


class Workstation(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(40), nullable=False, unique=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    display_order = db.Column(db.Integer, default=0, nullable=False)
    groups = db.relationship(
        "WorkstationGroup",
        secondary="workstation_group_member",
        back_populates="workstations",
    )


class InitialSetupState(db.Model):
    key = db.Column(db.String(80), primary_key=True)


workstation_group_member = db.Table(
    "workstation_group_member",
    db.Column("group_id", db.Integer, db.ForeignKey("workstation_group.id"), primary_key=True),
    db.Column("workstation_id", db.Integer, db.ForeignKey("workstation.id"), primary_key=True),
)


class WorkstationGroup(TimestampMixin, db.Model):
    """A named display that aggregates one or more preparation workstations."""

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(40), nullable=False, unique=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    display_order = db.Column(db.Integer, default=0, nullable=False)
    workstations = db.relationship(
        "Workstation",
        secondary=workstation_group_member,
        back_populates="groups",
    )


class MenuItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("menu_category.id"), nullable=False)
    subcategory_id = db.Column(
        db.Integer, db.ForeignKey("menu_subcategory.id"), nullable=True
    )
    item_type = db.Column(db.String(80), nullable=False)
    category_ids_json = db.Column(db.String(500), nullable=True)
    # Nullable during migration; legacy fields remain available for rollback.
    serving_hours = db.Column(db.String(20), nullable=True)
    customer_visible = db.Column(db.Boolean, nullable=True)
    navigation_section_id = db.Column(db.Integer, db.ForeignKey("menu_nav_section.id"), nullable=True)
    dietary_tags = db.Column(db.String(200))
    protein_pct = db.Column(db.Float)
    carbs_pct = db.Column(db.Float)
    fat_pct = db.Column(db.Float)
    protein_g = db.Column(db.Float)
    carbs_g = db.Column(db.Float)
    fat_g = db.Column(db.Float)
    variant_nutrition = db.Column(db.JSON)

    def serving_profile(self, size=None):
        key = (size or "").strip().casefold()
        profile = (self.variant_nutrition or {}).get(key) if key else None
        if profile:
            return profile
        if key and self.variant_nutrition:
            return {}
        return {field: getattr(self, field) for field in (
            "calories", "protein_g", "carbs_g", "fat_g", "protein_pct", "carbs_pct", "fat_pct")}
    name = db.Column(db.String(120), nullable=False)
    hindi_name = db.Column(db.String(120), nullable=True)
    image_url = db.Column(db.String(255), nullable=True)
    short_description = db.Column(db.String(140), nullable=True)
    description = db.Column(db.String(500), nullable=True)
    calories = db.Column(db.Integer, nullable=True)
    price = db.Column(db.Float, nullable=False, default=0)
    has_size_variants = db.Column(db.Boolean, default=False, nullable=False)
    size_pricing_json = db.Column(db.String(1000), nullable=True)
    prep_station = db.Column(db.String(40), nullable=False, default="kitchen")
    chef_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    available = db.Column(db.Boolean, default=True, nullable=False)
    is_brownberries_special = db.Column(db.Boolean, default=False, nullable=False)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    category = db.relationship("MenuCategory", backref="items")
    subcategory = db.relationship("MenuSubcategory", backref="items")
    navigation_section = db.relationship("MenuNavSection", backref="menu_items")
    chef = db.relationship("User", foreign_keys=[chef_user_id])


class CafeOrder(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    table_id = db.Column(db.Integer, db.ForeignKey("cafe_table.id"), nullable=False)
    ordered_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    status = db.Column(db.String(40), default="open", nullable=False)
    paid_at = db.Column(db.DateTime, nullable=True)
    payment_type = db.Column(db.String(40), nullable=True)
    payment_reference = db.Column(db.String(120), nullable=True)
    payment_breakdown_json = db.Column(db.Text, nullable=True)
    # Shared by every order settled in one cashier transaction.  This keeps
    # settlement grouping reliable even when timestamps or payment text differ.
    settlement_group_id = db.Column(db.String(80), nullable=True, index=True)
    is_delivery = db.Column(db.Boolean, default=False, nullable=False)
    delivery_customer_name = db.Column(db.String(120), nullable=True)
    delivery_customer_mobile = db.Column(db.String(20), nullable=True)
    delivery_address = db.Column(db.String(255), nullable=True)
    delivery_lat = db.Column(db.Float, nullable=True)
    delivery_lng = db.Column(db.Float, nullable=True)
    delivery_map_url = db.Column(db.String(500), nullable=True)
    packaging_charge = db.Column(db.Float, default=0, nullable=False)
    delivery_distance_km = db.Column(db.Float, default=0, nullable=False)
    delivery_charge = db.Column(db.Float, default=0, nullable=False)
    service_tax_amount = db.Column(db.Float, default=0, nullable=False)
    gst_amount = db.Column(db.Float, default=0, nullable=False)
    cst_amount = db.Column(db.Float, default=0, nullable=False)
    daily_sequence = db.Column(db.Integer, nullable=True)
    display_code = db.Column(db.String(80), nullable=True)
    partner_data = db.Column(db.JSON, nullable=True)

    @property
    def partner_suffix(self):
        return "_" + self.partner_data["location"] if self.partner_data else ""

    @property
    def destination_label(self):
        if self.partner_data:
            return self.partner_data["business"] + " / " + self.partner_data["location"]
        return "For Delivery" if self.is_delivery else (self.table.name if self.table else "-")

    total_amount = db.Column(db.Float, default=0, nullable=False)
    table = db.relationship("CafeTable", backref="orders")
    ordered_by = db.relationship("User", backref="orders")


class CashCounterEntry(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    entry_type = db.Column(db.String(30), nullable=False, default="deposit")
    amount = db.Column(db.Float, nullable=False, default=0)
    reason = db.Column(db.String(255), nullable=False)
    denominations_json = db.Column(db.Text, nullable=True)
    source_order_id = db.Column(db.Integer, db.ForeignKey("cafe_order.id"), nullable=True)
    table_id = db.Column(db.Integer, db.ForeignKey("cafe_table.id"), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    occurred_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    note = db.Column(db.String(500), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    deletion_reason = db.Column(db.String(500), nullable=True)
    source_order = db.relationship("CafeOrder", backref="cash_counter_entries")
    table = db.relationship("CafeTable", backref="cash_counter_entries")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], backref="cash_counter_entries")


class CashCounterDeletionLog(db.Model):
    """Immutable audit record for a cash-counter correction.

    The original movement remains in the database but is marked deleted. This
    preserves an auditable trail while allowing the live denomination balance
    to be recalculated without the mistaken movement.
    """

    id = db.Column(db.Integer, primary_key=True)
    cash_counter_entry_id = db.Column(
        db.Integer, db.ForeignKey("cash_counter_entry.id"), nullable=False
    )
    original_entry_type = db.Column(db.String(30), nullable=False)
    original_amount = db.Column(db.Float, nullable=False, default=0)
    original_reason = db.Column(db.String(255), nullable=False)
    original_note = db.Column(db.String(500), nullable=True)
    original_denominations_json = db.Column(db.Text, nullable=True)
    original_occurred_at = db.Column(db.DateTime, nullable=False)
    deleted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    deleted_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    deleted_by_name = db.Column(db.String(120), nullable=False)
    deleted_by_email = db.Column(db.String(120), nullable=False)
    kiosk_mode = db.Column(db.Boolean, nullable=False, default=False)
    deletion_reason = db.Column(db.String(500), nullable=True)
    cash_counter_entry = db.relationship("CashCounterEntry", backref="deletion_logs")
    deleted_by_user = db.relationship("User", backref="cash_counter_deletion_logs")


class CafeOrderItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("cafe_order.id"), nullable=False)
    menu_item_id = db.Column(db.Integer, db.ForeignKey("menu_item.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    unit_price = db.Column(db.Float, nullable=False, default=0)
    size_label = db.Column(db.String(80), nullable=True)
    is_parcel = db.Column(db.Boolean, nullable=False, default=False)
    approval_status = db.Column(db.String(20), nullable=False, default="pending")
    prep_status = db.Column(db.String(20), nullable=False, default="pending")
    responsibility_override_id = db.Column(
        db.Integer,
        db.ForeignKey("operational_daily_ownership_override.id"),
        nullable=True,
    )
    responsibility_assignment_mode = db.Column(
        db.String(20), nullable=False, default="default"
    )
    order = db.relationship("CafeOrder", backref="order_items")
    menu_item = db.relationship("MenuItem")
    responsibility_override = db.relationship(
        "OperationalDailyOwnershipOverride",
        foreign_keys=[responsibility_override_id],
    )


class CafeKitchenTicket(TimestampMixin, db.Model):
    """Immutable snapshot of one successful item approval batch."""
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), nullable=False, unique=True)
    order_id = db.Column(db.Integer, db.ForeignKey('cafe_order.id'), nullable=False)
    contents_json = db.Column(db.Text, nullable=False)


class CafeFeedback(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    table_id = db.Column(db.Integer, db.ForeignKey("cafe_table.id"), nullable=True)
    primary_order_id = db.Column(db.Integer, db.ForeignKey("cafe_order.id"), nullable=False)
    order_ids_json = db.Column(db.Text, nullable=True)
    source = db.Column(db.String(20), nullable=False, default="online")
    service_rating = db.Column(db.Integer, nullable=False, default=3)
    summary_text = db.Column(db.Text, nullable=True)
    submitted_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    submitted_by_name = db.Column(db.String(120), nullable=True)
    submitted_at = db.Column(db.DateTime, nullable=True)
    table = db.relationship("CafeTable", backref="feedback_entries")
    primary_order = db.relationship("CafeOrder", backref="feedback_entries")
    submitted_by_user = db.relationship("User", backref="submitted_feedback_entries")


class CafeFeedbackItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    feedback_id = db.Column(db.Integer, db.ForeignKey("cafe_feedback.id"), nullable=False)
    menu_item_id = db.Column(db.Integer, db.ForeignKey("menu_item.id"), nullable=True)
    order_item_id = db.Column(db.Integer, db.ForeignKey("cafe_order_item.id"), nullable=True)
    item_name = db.Column(db.String(160), nullable=False)
    size_label = db.Column(db.String(80), nullable=True)
    is_parcel = db.Column(db.Boolean, nullable=False, default=False)
    rating = db.Column(db.Integer, nullable=False, default=3)
    feedback = db.relationship("CafeFeedback", backref=db.backref("items", cascade="all, delete-orphan"))
    menu_item = db.relationship("MenuItem")
    order_item = db.relationship("CafeOrderItem")


class InventoryItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_code = db.Column(db.String(40), unique=True, nullable=True)
    area = db.Column(db.String(40), nullable=False)  # barista/kitchen/cafe
    name = db.Column(db.String(120), nullable=False)
    category_name = db.Column(db.String(80), nullable=True)
    item_type = db.Column(db.String(30), nullable=False, default="non_perishable")
    subcategory_name = db.Column(db.String(80), nullable=True)
    unit = db.Column(db.String(20), nullable=False, default="pcs")
    current_amount = db.Column(db.Float, nullable=False, default=0)
    required_amount = db.Column(db.Float, nullable=False, default=0)
    reorder_level = db.Column(db.Float, nullable=False, default=0)
    average_daily_usage = db.Column(db.Float, nullable=False, default=0)
    purchase_price = db.Column(db.Float, nullable=False, default=0)
    selling_relation = db.Column(db.String(120), nullable=True)
    shelf_life_days = db.Column(db.Integer, nullable=True)
    expiry_tracking = db.Column(db.Boolean, default=False, nullable=False)
    storage_location = db.Column(db.String(120), nullable=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey("inventory_vendor.id"), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    vendor = db.relationship("InventoryVendor", backref="items")


class InventoryMovement(TimestampMixin, db.Model):
    """Immutable audit entry for every operational stock change."""

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    movement_type = db.Column(db.String(30), nullable=False)
    quantity_delta = db.Column(db.Float, nullable=False, default=0)
    quantity_before = db.Column(db.Float, nullable=False, default=0)
    quantity_after = db.Column(db.Float, nullable=False, default=0)
    unit = db.Column(db.String(20), nullable=False, default="pcs")
    workstation_slug = db.Column(db.String(80), nullable=True)
    storage_location = db.Column(db.String(120), nullable=True)
    reference_type = db.Column(db.String(40), nullable=True)
    reference_id = db.Column(db.Integer, nullable=True)
    reason = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    item = db.relationship("InventoryItem", backref="movements")
    created_by = db.relationship("User", backref="inventory_movements")


class InventoryCategory(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    icon = db.Column(db.String(40), nullable=True)
    color = db.Column(db.String(20), nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)


class InventoryVendor(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    vendor_category = db.Column(db.String(80), nullable=True)
    contact_person = db.Column(db.String(120), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    gst_number = db.Column(db.String(40), nullable=True)
    payment_terms = db.Column(db.String(120), nullable=True)
    outstanding_balance = db.Column(db.Float, nullable=False, default=0)
    average_rate_note = db.Column(db.String(255), nullable=True)
    note = db.Column(db.String(500), nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)


class InventoryPurchase(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    purchase_date = db.Column(db.Date, nullable=False, default=date.today)
    vendor_id = db.Column(db.Integer, db.ForeignKey("inventory_vendor.id"), nullable=True)
    invoice_number = db.Column(db.String(80), nullable=True)
    invoice_file_path = db.Column(db.String(255), nullable=True)
    subtotal = db.Column(db.Float, nullable=False, default=0)
    tax_amount = db.Column(db.Float, nullable=False, default=0)
    total_amount = db.Column(db.Float, nullable=False, default=0)
    payment_status = db.Column(db.String(20), nullable=False, default="pending")
    payment_mode = db.Column(db.String(20), nullable=True)
    funding_source = db.Column(db.String(30), nullable=False, default="cafe_operations")
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    vendor = db.relationship("InventoryVendor", backref="purchases")
    created_by = db.relationship("User", backref="inventory_purchases")


class InventoryPurchaseLine(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    purchase_id = db.Column(db.Integer, db.ForeignKey("inventory_purchase.id"), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    quantity = db.Column(db.Float, nullable=False, default=0)
    unit_price = db.Column(db.Float, nullable=False, default=0)
    line_total = db.Column(db.Float, nullable=False, default=0)
    purchase = db.relationship("InventoryPurchase", backref="lines")
    item = db.relationship("InventoryItem", backref="purchase_lines")


class InventoryDailyClosing(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    closing_date = db.Column(db.Date, nullable=False, default=date.today)
    item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    opening_stock = db.Column(db.Float, nullable=False, default=0)
    inbound_amount = db.Column(db.Float, nullable=False, default=0)
    closing_stock = db.Column(db.Float, nullable=False, default=0)
    consumed_amount = db.Column(db.Float, nullable=False, default=0)
    expected_consumption_amount = db.Column(db.Float, nullable=False, default=0)
    explicit_wastage_amount = db.Column(db.Float, nullable=False, default=0)
    variance_amount = db.Column(db.Float, nullable=False, default=0)
    unexplained_variance_amount = db.Column(db.Float, nullable=False, default=0)
    variance_value = db.Column(db.Float, nullable=False, default=0)
    stock_status = db.Column(db.String(20), nullable=True)
    suggested_purchase_amount = db.Column(db.Float, nullable=False, default=0)
    note = db.Column(db.String(255), nullable=True)
    item = db.relationship("InventoryItem", backref="daily_closing_rows")


class InventoryRecipe(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    menu_item_id = db.Column(db.Integer, db.ForeignKey("menu_item.id"), nullable=False, unique=True)
    yield_qty = db.Column(db.Float, nullable=False, default=1)
    yield_unit = db.Column(db.String(20), nullable=True)
    prep_time_minutes = db.Column(db.Integer, nullable=True)
    ingredients_note = db.Column(db.Text, nullable=True)
    preparation_steps = db.Column(db.Text, nullable=True)
    plating_notes = db.Column(db.Text, nullable=True)
    quality_checks = db.Column(db.Text, nullable=True)
    allergy_alerts = db.Column(db.Text, nullable=True)
    training_notes = db.Column(db.Text, nullable=True)
    sop_photo_url = db.Column(db.String(500), nullable=True)
    size_sop_json = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    menu_item = db.relationship("MenuItem", backref=db.backref("inventory_recipe", uselist=False))


class InventoryRecipeItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    recipe_id = db.Column(db.Integer, db.ForeignKey("inventory_recipe.id"), nullable=False)
    inventory_item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    qty_per_menu = db.Column(db.Float, nullable=False, default=0)
    unit = db.Column(db.String(20), nullable=False, default="pcs")
    recipe = db.relationship("InventoryRecipe", backref="ingredients")
    inventory_item = db.relationship("InventoryItem", backref="recipe_links")


class OperationalItem(TimestampMixin, db.Model):
    """Internal master record for anything bought, prepared, stocked, or sold.

    Customer visibility deliberately remains owned by MenuItem.  An operational
    item can link to a menu item, an inventory item, both, or neither without
    changing what appears in any customer-facing menu.
    """

    __tablename__ = "operational_item"
    __table_args__ = (
        db.CheckConstraint(
            "stock_tracking IN ('none', 'unit', 'batch')",
            name="ck_operational_item_stock_tracking",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    internal_code = db.Column(db.String(50), nullable=False, unique=True)
    name = db.Column(db.String(160), nullable=False)
    item_type = db.Column(db.String(40), nullable=False, default="prepared_item")
    production_type = db.Column(db.String(40), nullable=False, default="unclassified")
    production_route = db.Column(db.String(50), nullable=False, default="prepare_on_order")
    sellable = db.Column(db.Boolean, nullable=False, default=False)
    purchasable = db.Column(db.Boolean, nullable=False, default=False)
    internally_produced = db.Column(db.Boolean, nullable=False, default=False)
    stock_tracking = db.Column(db.String(20), nullable=False, default="none")
    menu_item_id = db.Column(db.Integer, db.ForeignKey("menu_item.id"), nullable=True, unique=True)
    inventory_item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=True, unique=True)
    default_workstation_id = db.Column(db.Integer, db.ForeignKey("workstation.id"), nullable=True)
    active_from = db.Column(db.Date, nullable=True)
    active_to = db.Column(db.Date, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    notes = db.Column(db.Text, nullable=True)
    menu_item = db.relationship("MenuItem", backref=db.backref("operational_profile", uselist=False))
    inventory_item = db.relationship("InventoryItem", backref=db.backref("operational_profile", uselist=False))
    default_workstation = db.relationship("Workstation")
    variants = db.relationship(
        "OperationalItemVariant",
        back_populates="item",
        cascade="all, delete-orphan",
        order_by="OperationalItemVariant.id",
    )


class OperationalItemVariant(TimestampMixin, db.Model):
    __tablename__ = "operational_item_variant"
    __table_args__ = (
        db.UniqueConstraint("item_id", "name", name="uq_operational_variant_item_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("operational_item.id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    serving_quantity = db.Column(db.Float, nullable=False, default=1)
    serving_unit = db.Column(db.String(30), nullable=False, default="portion")
    active = db.Column(db.Boolean, nullable=False, default=True)
    item = db.relationship("OperationalItem", back_populates="variants")


class OperationalRecipeVersion(TimestampMixin, db.Model):
    __tablename__ = "operational_recipe_version"
    __table_args__ = (
        db.UniqueConstraint("item_id", "version_number", name="uq_operational_recipe_item_version"),
    )

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("operational_item.id"), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey("operational_item_variant.id"), nullable=True)
    version_number = db.Column(db.Integer, nullable=False, default=1)
    yield_quantity = db.Column(db.Float, nullable=False, default=1)
    yield_unit = db.Column(db.String(30), nullable=False, default="portion")
    status = db.Column(db.String(20), nullable=False, default="draft")
    effective_from = db.Column(db.DateTime, nullable=True)
    effective_to = db.Column(db.DateTime, nullable=True)
    approved_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    item = db.relationship("OperationalItem", backref="recipe_versions")
    variant = db.relationship("OperationalItemVariant")
    approved_by = db.relationship("User")
    lines = db.relationship(
        "OperationalRecipeLine",
        foreign_keys="OperationalRecipeLine.recipe_version_id",
        back_populates="recipe_version",
        cascade="all, delete-orphan",
        order_by="OperationalRecipeLine.id",
    )


class OperationalRecipeLine(TimestampMixin, db.Model):
    __tablename__ = "operational_recipe_line"

    id = db.Column(db.Integer, primary_key=True)
    recipe_version_id = db.Column(db.Integer, db.ForeignKey("operational_recipe_version.id"), nullable=False)
    input_item_id = db.Column(db.Integer, db.ForeignKey("operational_item.id"), nullable=False)
    input_variant_id = db.Column(db.Integer, db.ForeignKey("operational_item_variant.id"), nullable=True)
    required_component_version_id = db.Column(db.Integer, db.ForeignKey("operational_recipe_version.id"), nullable=True)
    quantity = db.Column(db.Float, nullable=False, default=0)
    unit = db.Column(db.String(30), nullable=False, default="unit")
    yield_loss_percent = db.Column(db.Float, nullable=False, default=0)
    preparation_timing = db.Column(db.String(30), nullable=False, default="during_order")
    substitution_allowed = db.Column(db.Boolean, nullable=False, default=False)
    recipe_version = db.relationship(
        "OperationalRecipeVersion",
        foreign_keys=[recipe_version_id],
        back_populates="lines",
    )
    input_item = db.relationship("OperationalItem")
    input_variant = db.relationship("OperationalItemVariant")
    required_component_version = db.relationship(
        "OperationalRecipeVersion", foreign_keys=[required_component_version_id]
    )


class OperationalSkill(TimestampMixin, db.Model):
    __tablename__ = "operational_skill"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    description = db.Column(db.String(500), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)


class EmployeeOperationalSkill(TimestampMixin, db.Model):
    __tablename__ = "employee_operational_skill"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    skill_id = db.Column(db.Integer, db.ForeignKey("operational_skill.id"), nullable=False)
    competency_level = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(20), nullable=False, default="active")
    valid_from = db.Column(db.Date, nullable=True)
    valid_to = db.Column(db.Date, nullable=True)
    certified_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    user = db.relationship("User", foreign_keys=[user_id], backref="operational_skills")
    skill = db.relationship("OperationalSkill", backref="employee_certifications")
    certified_by = db.relationship("User", foreign_keys=[certified_by_user_id])


class OperationalSopVersion(TimestampMixin, db.Model):
    __tablename__ = "operational_sop_version"
    __table_args__ = (
        db.UniqueConstraint("item_id", "version_number", name="uq_operational_sop_item_version"),
    )

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("operational_item.id"), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey("operational_item_variant.id"), nullable=True)
    recipe_version_id = db.Column(db.Integer, db.ForeignKey("operational_recipe_version.id"), nullable=True)
    version_number = db.Column(db.Integer, nullable=False, default=1)
    name = db.Column(db.String(180), nullable=False)
    production_mode = db.Column(db.String(40), nullable=False, default="prepare_on_order")
    yield_quantity = db.Column(db.Float, nullable=False, default=1)
    yield_unit = db.Column(db.String(30), nullable=False, default="portion")
    standard_duration_seconds = db.Column(db.Integer, nullable=False, default=0)
    standard_labour_seconds = db.Column(db.Integer, nullable=False, default=0)
    required_equipment = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="draft")
    effective_from = db.Column(db.DateTime, nullable=True)
    effective_to = db.Column(db.DateTime, nullable=True)
    approved_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    item = db.relationship("OperationalItem", backref="sop_versions")
    variant = db.relationship("OperationalItemVariant")
    recipe_version = db.relationship("OperationalRecipeVersion")
    approved_by = db.relationship("User")
    stages = db.relationship(
        "OperationalSopStage",
        back_populates="sop_version",
        cascade="all, delete-orphan",
        order_by="OperationalSopStage.sequence, OperationalSopStage.id",
    )


class OperationalSopStage(TimestampMixin, db.Model):
    __tablename__ = "operational_sop_stage"

    id = db.Column(db.Integer, primary_key=True)
    sop_version_id = db.Column(db.Integer, db.ForeignKey("operational_sop_version.id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    sequence = db.Column(db.Integer, nullable=False, default=1)
    sop_version = db.relationship("OperationalSopVersion", back_populates="stages")
    steps = db.relationship(
        "OperationalSopStep",
        back_populates="stage",
        cascade="all, delete-orphan",
        order_by="OperationalSopStep.sequence, OperationalSopStep.id",
    )


class OperationalSopStep(TimestampMixin, db.Model):
    __tablename__ = "operational_sop_step"

    id = db.Column(db.Integer, primary_key=True)
    stage_id = db.Column(db.Integer, db.ForeignKey("operational_sop_stage.id"), nullable=False)
    sequence = db.Column(db.Integer, nullable=False, default=1)
    instruction = db.Column(db.Text, nullable=False)
    active_time_seconds = db.Column(db.Integer, nullable=False, default=0)
    passive_time_seconds = db.Column(db.Integer, nullable=False, default=0)
    skill_id = db.Column(db.Integer, db.ForeignKey("operational_skill.id"), nullable=True)
    minimum_skill_level = db.Column(db.Integer, nullable=False, default=1)
    workstation_id = db.Column(db.Integer, db.ForeignKey("workstation.id"), nullable=True)
    is_critical = db.Column(db.Boolean, nullable=False, default=False)
    criticality_weight = db.Column(db.Float, nullable=False, default=1)
    can_run_parallel = db.Column(db.Boolean, nullable=False, default=False)
    quality_checkpoint = db.Column(db.String(500), nullable=True)
    evidence_required = db.Column(db.String(30), nullable=False, default="none")
    stage = db.relationship("OperationalSopStage", back_populates="steps")
    skill = db.relationship("OperationalSkill")
    workstation = db.relationship("Workstation")
    role_requirements = db.relationship(
        "OperationalStepRoleRequirement",
        back_populates="step",
        cascade="all, delete-orphan",
        order_by="OperationalStepRoleRequirement.id",
    )


class OperationalStepRoleRequirement(TimestampMixin, db.Model):
    __tablename__ = "operational_step_role_requirement"

    id = db.Column(db.Integer, primary_key=True)
    step_id = db.Column(db.Integer, db.ForeignKey("operational_sop_step.id"), nullable=False)
    role_name = db.Column(db.String(80), nullable=False)
    responsibility_type = db.Column(db.String(30), nullable=False, default="responsible")
    participation_factor = db.Column(db.Float, nullable=False, default=1)
    skill_weight = db.Column(db.Float, nullable=False, default=1)
    headcount = db.Column(db.Integer, nullable=False, default=1)
    step = db.relationship("OperationalSopStep", back_populates="role_requirements")


class OperationalResponsibilityPlanVersion(TimestampMixin, db.Model):
    __tablename__ = "operational_responsibility_plan_version"
    __table_args__ = (
        db.UniqueConstraint("sop_version_id", "version_number", name="uq_operational_plan_sop_version"),
    )

    id = db.Column(db.Integer, primary_key=True)
    sop_version_id = db.Column(db.Integer, db.ForeignKey("operational_sop_version.id"), nullable=False)
    version_number = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(20), nullable=False, default="draft")
    effective_from = db.Column(db.DateTime, nullable=True)
    effective_to = db.Column(db.DateTime, nullable=True)
    approved_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    sop_version = db.relationship("OperationalSopVersion", backref="responsibility_plans")
    approved_by = db.relationship("User")
    assignments = db.relationship(
        "OperationalResponsibilityAssignment",
        back_populates="plan_version",
        cascade="all, delete-orphan",
        order_by="OperationalResponsibilityAssignment.step_role_requirement_id, OperationalResponsibilityAssignment.priority",
    )


class OperationalResponsibilityAssignment(TimestampMixin, db.Model):
    __tablename__ = "operational_responsibility_assignment"

    id = db.Column(db.Integer, primary_key=True)
    plan_version_id = db.Column(db.Integer, db.ForeignKey("operational_responsibility_plan_version.id"), nullable=False)
    step_role_requirement_id = db.Column(db.Integer, db.ForeignKey("operational_step_role_requirement.id"), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    assignment_type = db.Column(db.String(30), nullable=False, default="primary")
    priority = db.Column(db.Integer, nullable=False, default=1)
    effective_from = db.Column(db.DateTime, nullable=True)
    effective_to = db.Column(db.DateTime, nullable=True)
    plan_version = db.relationship("OperationalResponsibilityPlanVersion", back_populates="assignments")
    step_role_requirement = db.relationship("OperationalStepRoleRequirement")
    employee = db.relationship("User")


class OperationalDailyOwnershipOverride(TimestampMixin, db.Model):
    """Effective-dated service ownership without changing the approved plan."""

    __tablename__ = "operational_daily_ownership_override"
    __table_args__ = (
        db.Index(
            "idx_daily_ownership_item_date_effective",
            "menu_item_id",
            "service_date",
            "effective_from",
            "effective_to",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    menu_item_id = db.Column(db.Integer, db.ForeignKey("menu_item.id"), nullable=False)
    service_date = db.Column(db.Date, nullable=False)
    # Deliberately retained as an audit reference without an FK: CafeOrderItem
    # already points to this override, and a second FK in the opposite direction
    # creates a schema cycle on SQLite deployments.
    source_order_item_id = db.Column(db.Integer, nullable=True)
    reason = db.Column(db.String(40), nullable=False, default="temporary_coverage")
    note = db.Column(db.String(500), nullable=True)
    effective_from = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    effective_to = db.Column(db.DateTime, nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    ended_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_via = db.Column(db.String(30), nullable=False, default="staff_display")
    menu_item = db.relationship("MenuItem")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    ended_by = db.relationship("User", foreign_keys=[ended_by_user_id])
    participants = db.relationship(
        "OperationalDailyOwnershipParticipant",
        back_populates="override",
        cascade="all, delete-orphan",
        order_by="OperationalDailyOwnershipParticipant.display_order, OperationalDailyOwnershipParticipant.id",
    )


class OperationalDailyOwnershipParticipant(TimestampMixin, db.Model):
    __tablename__ = "operational_daily_ownership_participant"
    __table_args__ = (
        db.UniqueConstraint(
            "override_id", "employee_id", name="uq_daily_ownership_employee"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    override_id = db.Column(
        db.Integer,
        db.ForeignKey("operational_daily_ownership_override.id"),
        nullable=False,
    )
    employee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    percentage = db.Column(db.Float, nullable=False, default=100)
    display_order = db.Column(db.Integer, nullable=False, default=1)
    override = db.relationship(
        "OperationalDailyOwnershipOverride", back_populates="participants"
    )
    employee = db.relationship("User")


class InventoryWastage(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    wastage_date = db.Column(db.Date, nullable=False, default=date.today)
    item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    quantity = db.Column(db.Float, nullable=False, default=0)
    reason = db.Column(db.String(255), nullable=True)
    item = db.relationship("InventoryItem", backref="wastage_rows")


class InventoryExpenseLog(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    entry_date = db.Column(db.Date, nullable=False, default=date.today)
    category_id = db.Column(db.Integer, db.ForeignKey("inventory_category.id"), nullable=False)
    vendor_id = db.Column(db.Integer, db.ForeignKey("inventory_vendor.id"), nullable=True)
    workstation_slug = db.Column(db.String(80), nullable=True)
    amount = db.Column(db.Float, nullable=False, default=0)
    transaction_mode = db.Column(db.String(20), nullable=True)
    funding_source = db.Column(db.String(30), nullable=False, default="cafe_operations")
    note = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    category = db.relationship("InventoryCategory", backref="expense_logs")
    vendor = db.relationship("InventoryVendor", backref="expense_logs")
    created_by = db.relationship("User", backref="inventory_expense_logs")


class InventoryToPurchase(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_name = db.Column(db.String(120), nullable=False)
    inventory_item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=True)
    workstation_slug = db.Column(db.String(80), nullable=True)
    quantity_amount = db.Column(db.Float, nullable=True)
    quantity_unit = db.Column(db.String(20), nullable=True)
    source_type = db.Column(db.String(40), nullable=True)
    source_date = db.Column(db.Date, nullable=True)
    category_id = db.Column(db.Integer, db.ForeignKey("inventory_category.id"), nullable=True)
    quantity_note = db.Column(db.String(80), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="open")
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    completed_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    closed_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    category = db.relationship("InventoryCategory", backref="purchase_todos")
    inventory_item = db.relationship("InventoryItem", backref="purchase_todos")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], backref="created_inventory_purchase_todos")
    completed_by = db.relationship("User", foreign_keys=[completed_by_user_id], backref="completed_inventory_purchase_todos")
    closed_by = db.relationship("User", foreign_keys=[closed_by_user_id], backref="closed_inventory_purchase_todos")


class ReusableInventoryAsset(TimestampMixin, db.Model):
    """Reusable serviceware or equipment counted periodically, not consumed by recipes."""

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    image_url = db.Column(db.String(255), nullable=True)
    area_scope = db.Column(db.String(100), nullable=False, default="cafe")
    unit = db.Column(db.String(20), nullable=False, default="pcs")
    purchased_quantity = db.Column(db.Integer, nullable=False, default=0)
    current_quantity = db.Column(db.Integer, nullable=False, default=0)
    average_unit_price = db.Column(db.Float, nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    note = db.Column(db.String(500), nullable=True)


class ReusableInventoryPurchase(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("reusable_inventory_asset.id"), nullable=False)
    purchase_date = db.Column(db.Date, nullable=False, default=date.today)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price = db.Column(db.Float, nullable=False, default=0)
    total_amount = db.Column(db.Float, nullable=False, default=0)
    area_scope_snapshot = db.Column(db.String(100), nullable=False, default="cafe")
    payment_mode = db.Column(db.String(20), nullable=False, default="upi")
    funding_source = db.Column(db.String(30), nullable=False, default="cafe_operations")
    note = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    asset = db.relationship(
        "ReusableInventoryAsset",
        backref=db.backref("purchases", cascade="all, delete-orphan"),
    )
    created_by = db.relationship("User", backref="reusable_inventory_purchases")


class ReusableInventoryCount(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("reusable_inventory_asset.id"), nullable=False)
    count_date = db.Column(db.Date, nullable=False, default=date.today)
    quantity_before = db.Column(db.Integer, nullable=False, default=0)
    current_quantity = db.Column(db.Integer, nullable=False, default=0)
    lost_quantity = db.Column(db.Integer, nullable=False, default=0)
    recovered_quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price_snapshot = db.Column(db.Float, nullable=False, default=0)
    loss_value = db.Column(db.Float, nullable=False, default=0)
    area_scope_snapshot = db.Column(db.String(100), nullable=False, default="cafe")
    note = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    asset = db.relationship(
        "ReusableInventoryAsset",
        backref=db.backref("stock_counts", cascade="all, delete-orphan"),
    )
    created_by = db.relationship("User", backref="reusable_inventory_counts")


class ReusableInventoryLossEvent(TimestampMixin, db.Model):
    """Immutable policy snapshot for a reported breakage or an unreported shortage."""

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(
        db.Integer, db.ForeignKey("reusable_inventory_asset.id"), nullable=False
    )
    count_id = db.Column(
        db.Integer, db.ForeignKey("reusable_inventory_count.id"), nullable=False, unique=True
    )
    loss_date = db.Column(db.Date, nullable=False, default=date.today)
    loss_type = db.Column(db.String(30), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price_snapshot = db.Column(db.Float, nullable=False, default=0)
    total_loss_value = db.Column(db.Float, nullable=False, default=0)
    staff_charge_total = db.Column(db.Float, nullable=False, default=0)
    cafe_share_amount = db.Column(db.Float, nullable=False, default=0)
    shared_staff_count = db.Column(db.Integer, nullable=False, default=0)
    area_scope_snapshot = db.Column(db.String(100), nullable=False, default="cafe")
    responsible_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    note = db.Column(db.String(500), nullable=True)
    asset = db.relationship(
        "ReusableInventoryAsset", backref="loss_events"
    )
    count = db.relationship(
        "ReusableInventoryCount",
        backref=db.backref("loss_event", uselist=False),
    )
    responsible_user = db.relationship(
        "User", foreign_keys=[responsible_user_id], backref="reported_reusable_losses"
    )
    created_by = db.relationship(
        "User", foreign_keys=[created_by_user_id], backref="created_reusable_losses"
    )


class ReusableInventoryLossAllocation(TimestampMixin, db.Model):
    """One staff member's recoverable share of a reusable-asset loss."""

    id = db.Column(db.Integer, primary_key=True)
    loss_event_id = db.Column(
        db.Integer, db.ForeignKey("reusable_inventory_loss_event.id"), nullable=False
    )
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    charge_amount = db.Column(db.Float, nullable=False, default=0)
    share_percent = db.Column(db.Float, nullable=False, default=0)
    settlement_status = db.Column(db.String(20), nullable=False, default="pending")
    settlement_note = db.Column(db.String(255), nullable=True)
    settled_at = db.Column(db.DateTime, nullable=True)
    settled_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    loss_event = db.relationship(
        "ReusableInventoryLossEvent",
        backref=db.backref("allocations", cascade="all, delete-orphan"),
    )
    user = db.relationship(
        "User", foreign_keys=[user_id], backref="reusable_loss_allocations"
    )
    settled_by = db.relationship("User", foreign_keys=[settled_by_user_id])
    __table_args__ = (
        db.UniqueConstraint(
            "loss_event_id", "user_id", name="uq_reusable_loss_event_user"
        ),
    )


class StaffProfile(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    joining_date = db.Column(db.Date, nullable=True)
    dob = db.Column(db.Date, nullable=True)
    marital_status = db.Column(db.String(40), nullable=True)
    gender = db.Column(db.String(20), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    alternate_contact = db.Column(db.String(20), nullable=True)
    emergency_contact = db.Column(db.String(120), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    salary_type = db.Column(db.String(40), nullable=True)
    salary_amount = db.Column(db.Float, nullable=True)
    probation_end_date = db.Column(db.Date, nullable=True)
    pan_number = db.Column(db.String(20), nullable=True)
    bank_account_name = db.Column(db.String(120), nullable=True)
    bank_account_number = db.Column(db.String(40), nullable=True)
    bank_ifsc = db.Column(db.String(20), nullable=True)
    bank_name = db.Column(db.String(120), nullable=True)
    govt_id_type = db.Column(db.String(40), nullable=True)
    govt_id_number = db.Column(db.String(80), nullable=True)
    govt_id_file_path = db.Column(db.String(255), nullable=True)
    photo_file_path = db.Column(db.String(255), nullable=True)
    shift_start_time = db.Column(db.Time, nullable=True)
    shift_end_time = db.Column(db.Time, nullable=True)
    archived = db.Column(db.Boolean, default=False, nullable=False)
    user = db.relationship("User", backref=db.backref("staff_profile", uselist=False))


class StaffAttendance(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    attendance_date = db.Column(db.Date, nullable=False, default=date.today)
    status = db.Column(db.String(20), nullable=False, default="present")
    check_in_at = db.Column(db.DateTime, nullable=True)
    check_out_at = db.Column(db.DateTime, nullable=True)
    manager_override = db.Column(db.Boolean, default=False, nullable=False)
    check_in_lat = db.Column(db.Float, nullable=True)
    check_in_lng = db.Column(db.Float, nullable=True)
    check_in_distance_m = db.Column(db.Float, nullable=True)
    check_in_method = db.Column(db.String(40), nullable=True)
    check_out_lat = db.Column(db.Float, nullable=True)
    check_out_lng = db.Column(db.Float, nullable=True)
    check_out_distance_m = db.Column(db.Float, nullable=True)
    check_out_method = db.Column(db.String(40), nullable=True)
    last_heartbeat_at = db.Column(db.DateTime, nullable=True)
    last_heartbeat_lat = db.Column(db.Float, nullable=True)
    last_heartbeat_lng = db.Column(db.Float, nullable=True)
    last_heartbeat_distance_m = db.Column(db.Float, nullable=True)
    mobile_device_id = db.Column(db.String(120), nullable=True)
    auto_checkout_reason = db.Column(db.String(120), nullable=True)
    notes = db.Column(db.String(255), nullable=True)
    user = db.relationship("User", backref="attendance_logs")


class StaffMobileSession(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    device_id = db.Column(db.String(120), nullable=False)
    device_name = db.Column(db.String(120), nullable=True)
    platform = db.Column(db.String(40), nullable=False, default="android")
    app_version = db.Column(db.String(40), nullable=True)
    token_hash = db.Column(db.String(128), nullable=False, unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_lat = db.Column(db.Float, nullable=True)
    last_lng = db.Column(db.Float, nullable=True)
    last_distance_m = db.Column(db.Float, nullable=True)
    last_sync_status = db.Column(db.String(40), nullable=True)
    last_sync_message = db.Column(db.String(255), nullable=True)
    user = db.relationship("User", backref="mobile_sessions")


class StaffLeaveRequest(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    leave_type = db.Column(db.String(40), nullable=False, default="casual")
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    from_shift = db.Column(db.String(20), nullable=False, default="first_half")
    to_shift = db.Column(db.String(20), nullable=False, default="second_half")
    duration_days = db.Column(db.Float, nullable=False, default=1)
    reason = db.Column(db.String(500), nullable=True)
    supporting_document_path = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending")
    admin_remarks = db.Column(db.String(255), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    decided_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    debited_amount = db.Column(db.Float, nullable=False, default=0)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    user = db.relationship("User", foreign_keys=[user_id], backref="leave_requests")
    decided_by = db.relationship("User", foreign_keys=[decided_by_user_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_user_id])


class LeaveType(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False, unique=True)
    name = db.Column(db.String(80), nullable=False)
    paid = db.Column(db.Boolean, nullable=False, default=True)
    uses_balance = db.Column(db.Boolean, nullable=False, default=True)
    active = db.Column(db.Boolean, nullable=False, default=True)


class LeavePolicy(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    monthly_earned_credit = db.Column(db.Float, nullable=False, default=1)
    month_end_earned_credit = db.Column(db.Float, nullable=False, default=1)
    max_continuous_days = db.Column(db.Integer, nullable=False, default=7)
    max_company_leaves = db.Column(db.Integer, nullable=False, default=2)
    urgent_leaves_per_year = db.Column(db.Float, nullable=False, default=12)
    max_monthly_urgent_leaves = db.Column(db.Float, nullable=False, default=3)
    urgent_requires_probation = db.Column(db.Boolean, nullable=False, default=True)
    role_cooldown_days = db.Column(db.Integer, nullable=False, default=1)


class WeeklyOffConfig(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    weekday = db.Column(db.Integer, nullable=False, default=6)
    label = db.Column(db.String(80), nullable=False, default="Weekly Off")


class CompanyHoliday(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    holiday_date = db.Column(db.Date, nullable=False, unique=True)
    name = db.Column(db.String(120), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)


class RoleLeaveRule(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    role_name = db.Column(db.String(80), nullable=False, unique=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    max_concurrent_on_leave = db.Column(db.Integer, nullable=False, default=1)
    cooldown_days = db.Column(db.Integer, nullable=False, default=1)


class AttendanceRuleBook(TimestampMixin, db.Model):
    """Versioned attendance policy published to staff profiles."""

    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.Integer, nullable=False, unique=True)
    title = db.Column(db.String(160), nullable=False, default="Staff Attendance Rule Book")
    content_text = db.Column(db.Text, nullable=True)
    file_path = db.Column(db.String(255), nullable=True)
    file_name = db.Column(db.String(255), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    published_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    published_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    published_by = db.relationship("User", foreign_keys=[published_by_user_id])


class LeaveBalance(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    earned_balance = db.Column(db.Float, nullable=False, default=0)
    urgent_balance = db.Column(db.Float, nullable=False, default=0)
    urgent_year = db.Column(db.Integer, nullable=True)
    user = db.relationship("User", backref=db.backref("leave_balance", uselist=False))


class ManualLeaveOpeningReset(TimestampMixin, db.Model):
    """One-time cutover audit. Never delete historical leave transactions."""
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), primary_key=True)
    effective_date = db.Column(db.Date, nullable=False)
    previous_earned = db.Column(db.Float, nullable=False)
    previous_urgent = db.Column(db.Float, nullable=False)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)


class LeaveTransaction(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    leave_request_id = db.Column(db.Integer, db.ForeignKey("staff_leave_request.id"), nullable=True)
    leave_type = db.Column(db.String(40), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0)
    transaction_type = db.Column(db.String(40), nullable=False)
    period_key = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    user = db.relationship("User", foreign_keys=[user_id], backref="leave_transactions")
    leave_request = db.relationship("StaffLeaveRequest", backref="leave_transactions")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class StaffNotification(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    category = db.Column(db.String(40), nullable=False, default="staff")
    message = db.Column(db.String(500), nullable=False)
    read_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship("User", backref="staff_notifications")


class Customer(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    mobile = db.Column(db.String(20), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    default_address = db.Column(db.String(255), nullable=True)
    default_lat = db.Column(db.Float, nullable=True)
    default_lng = db.Column(db.Float, nullable=True)
    default_map_url = db.Column(db.String(500), nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)


class StaffDocument(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    uploaded_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    doc_type = db.Column(db.String(80), nullable=False)
    doc_number = db.Column(db.String(120), nullable=True)
    file_path = db.Column(db.String(255), nullable=False)
    released_by_admin = db.Column(db.Boolean, default=False, nullable=False)
    verification_status = db.Column(db.String(20), nullable=False, default="pending")
    verification_note = db.Column(db.String(255), nullable=True)
    user = db.relationship("User", foreign_keys=[user_id], backref="documents")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id])


class SalaryReceipt(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    uploaded_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    salary_month = db.Column(db.Integer, nullable=False)
    salary_year = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Float, nullable=True)
    file_path = db.Column(db.String(255), nullable=False)
    note = db.Column(db.String(255), nullable=True)
    user = db.relationship("User", foreign_keys=[user_id], backref="salary_receipts")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id])


class SubscriptionPlan(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(40), nullable=False, unique=True)  # monthly/quarterly/yearly
    duration_days = db.Column(db.Integer, nullable=False)
    weekly_reissue_fee_per_book = db.Column(db.Float, nullable=False, default=10)
    late_fee_per_day = db.Column(db.Float, nullable=False, default=5)
    active = db.Column(db.Boolean, default=True, nullable=False)


class LibraryMember(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    member_code = db.Column(db.String(30), unique=True, nullable=True)
    phone = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(120), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    subscription_plan_id = db.Column(
        db.Integer, db.ForeignKey("subscription_plan.id"), nullable=True
    )
    subscription_start_date = db.Column(db.Date, nullable=True)
    subscription_end_date = db.Column(db.Date, nullable=True)
    card_number = db.Column(db.String(50), nullable=True)
    govt_id_image_path = db.Column(db.String(255), nullable=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    subscription_plan = db.relationship("SubscriptionPlan", backref="members")


class LibraryAuthor(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)


class Book(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(160), nullable=False)
    author = db.Column(db.String(120), nullable=False)
    genre = db.Column(db.String(80), nullable=True)
    category = db.Column(db.String(80), nullable=True)
    shelf_no = db.Column(db.String(40), nullable=False)
    total_copies = db.Column(db.Integer, nullable=False, default=1)
    available_copies = db.Column(db.Integer, nullable=False, default=1)


class LibraryLoan(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey("library_member.id"), nullable=False)
    book_id = db.Column(db.Integer, db.ForeignKey("book.id"), nullable=False)
    issue_date = db.Column(db.Date, nullable=False, default=date.today)
    due_date = db.Column(db.Date, nullable=False)
    return_date = db.Column(db.Date, nullable=True)
    reissue_count = db.Column(db.Integer, nullable=False, default=0)
    weekly_fee_per_book = db.Column(db.Float, nullable=False, default=10)
    late_fee_per_day = db.Column(db.Float, nullable=False, default=5)
    damage_fee = db.Column(db.Float, nullable=False, default=0)
    lost_fee = db.Column(db.Float, nullable=False, default=0)
    total_charge = db.Column(db.Float, nullable=False, default=0)
    due_reminder_sent_on = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(40), nullable=False, default="issued")
    member = db.relationship("LibraryMember", backref="loans")
    book = db.relationship("Book", backref="loans")


class LibraryPayment(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey("library_member.id"), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_type = db.Column(db.String(40), nullable=False)
    reference = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    member = db.relationship("LibraryMember", backref="payments")


class TableBooking(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    people_count = db.Column(db.Integer, nullable=False, default=2)
    booking_date = db.Column(db.Date, nullable=False)
    start_hour = db.Column(db.Integer, nullable=False)  # 8..21
    end_hour = db.Column(db.Integer, nullable=False)  # 9..22
    note = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="booked")


class JobOpening(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(140), nullable=False)
    department = db.Column(db.String(80), nullable=False)
    employment_type = db.Column(db.String(40), nullable=False, default="Full Time")
    location_type = db.Column(db.String(40), nullable=False, default="Brownberries Cafe")
    salary_min = db.Column(db.Float, nullable=True)
    salary_max = db.Column(db.Float, nullable=True)
    salary_display = db.Column(db.String(120), nullable=True)
    vacancies = db.Column(db.Integer, nullable=False, default=1)
    priority = db.Column(db.String(30), nullable=False, default="Normal")
    experience_required = db.Column(db.String(40), nullable=True)
    education_required = db.Column(db.String(80), nullable=True)
    description = db.Column(db.Text, nullable=True)
    responsibilities = db.Column(db.Text, nullable=True)
    requirements = db.Column(db.Text, nullable=True)
    benefits = db.Column(db.Text, nullable=True)
    working_hours = db.Column(db.Text, nullable=True)
    weekly_off = db.Column(db.Text, nullable=True)
    perks = db.Column(db.Text, nullable=True)
    growth_opportunities = db.Column(db.Text, nullable=True)
    skills_json = db.Column(db.Text, nullable=True)
    require_resume = db.Column(db.Boolean, default=True, nullable=False)
    require_cover_letter = db.Column(db.Boolean, default=False, nullable=False)
    require_photograph = db.Column(db.Boolean, default=False, nullable=False)
    require_aadhaar = db.Column(db.Boolean, default=False, nullable=False)
    require_driving_license = db.Column(db.Boolean, default=False, nullable=False)
    auto_close_days = db.Column(db.Integer, nullable=True)
    max_applicants = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="draft")
    career_slug = db.Column(db.String(160), nullable=False, unique=True)
    meta_title = db.Column(db.String(160), nullable=True)
    meta_description = db.Column(db.String(255), nullable=True)
    published_at = db.Column(db.DateTime, nullable=True)
    archived_at = db.Column(db.DateTime, nullable=True)


class JobApplication(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("job_opening.id"), nullable=False)
    application_code = db.Column(db.String(30), nullable=False, unique=True)
    status = db.Column(db.String(40), nullable=False, default="applied")
    source = db.Column(db.String(80), nullable=True, default="Public Website")
    full_name = db.Column(db.String(120), nullable=False)
    gender = db.Column(db.String(20), nullable=True)
    dob = db.Column(db.Date, nullable=True)
    mobile = db.Column(db.String(20), nullable=False)
    whatsapp = db.Column(db.String(20), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    city = db.Column(db.String(80), nullable=True)
    state = db.Column(db.String(80), nullable=True)
    pincode = db.Column(db.String(20), nullable=True)
    highest_qualification = db.Column(db.String(80), nullable=True)
    school_college = db.Column(db.String(160), nullable=True)
    passing_year = db.Column(db.String(20), nullable=True)
    percentage = db.Column(db.String(20), nullable=True)
    currently_working = db.Column(db.Boolean, default=False, nullable=False)
    previous_employer = db.Column(db.String(160), nullable=True)
    current_salary = db.Column(db.String(80), nullable=True)
    expected_salary = db.Column(db.String(80), nullable=True)
    notice_period = db.Column(db.String(80), nullable=True)
    experience = db.Column(db.String(80), nullable=True)
    skills_json = db.Column(db.Text, nullable=True)
    immediate_joining = db.Column(db.Boolean, default=False, nullable=False)
    available_from = db.Column(db.Date, nullable=True)
    cover_letter = db.Column(db.Text, nullable=True)
    declaration_confirmed = db.Column(db.Boolean, default=False, nullable=False)
    resume_file_path = db.Column(db.String(255), nullable=True)
    photo_file_path = db.Column(db.String(255), nullable=True)
    aadhaar_file_path = db.Column(db.String(255), nullable=True)
    driving_license_file_path = db.Column(db.String(255), nullable=True)
    certificates_file_path = db.Column(db.String(255), nullable=True)
    admin_notes = db.Column(db.Text, nullable=True)
    job = db.relationship("JobOpening", backref="applications")


class JobApplicationTimeline(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("job_application.id"), nullable=False)
    status = db.Column(db.String(40), nullable=False)
    note = db.Column(db.String(255), nullable=True)
    changed_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    application = db.relationship("JobApplication", backref="timeline_entries")
    changed_by = db.relationship("User", backref="job_application_timeline_entries")
