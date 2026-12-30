"""Section reports from the same settled lines and filters as the café dashboard."""
from collections import defaultdict, namedtuple
from itertools import groupby
from functools import wraps
from threading import BoundedSemaphore
import json
from datetime import datetime, timedelta
from io import BytesIO
from xml.sax.saxutils import escape

SECTIONS = {
    "overview": "Overview", "stations": "Workstations", "people": "Assigned individuals",
    "items": "Items", "partners": "Business partners", "delivery": "Delivery channels",
}
HEADINGS = dict(overview="Day (IST)", stations="Workstation", people="Assigned individual",
                items="Menu item", partners="Business", delivery="Delivery channel")


_report_slot = BoundedSemaphore(1)


def limit_reports(view):
    """Reserve the remaining web workers for cafe operations."""
    @wraps(view)
    def guarded(*args, **kwargs):
        if not _report_slot.acquire(timeout=1):
            return "Another statistics report is being prepared. Please retry shortly.", 429, {"Retry-After": "3"}
        try:
            return view(*args, **kwargs)
        finally:
            _report_slot.release()
    return guarded


_order_fields = """id paid_at created_at status daily_sequence display_code partner_data
    payment_type payment_reference payment_breakdown_json settlement_group_id
    total_amount packaging_charge delivery_charge gst_amount is_delivery delivery_customer_mobile""".split()
_line_fields = """id menu_item_id quantity unit_price size_label is_parcel approval_status
    responsibility_override_id responsibility_assignment_mode""".split()


class SaleLine(namedtuple("SaleLine", _line_fields + ["menu_item"])):
    __slots__ = ()

    @property
    def responsibility_override(self):
        from .extensions import db
        from .models import OperationalDailyOwnershipOverride
        if self.responsibility_override_id:
            return db.session.get(OperationalDailyOwnershipOverride, self.responsibility_override_id)


def sales(start, end, menu):
    """Read narrow rows in batches. Never join the menu image onto each sale."""
    from .extensions import db
    from .models import CafeOrder as Order, CafeOrderItem as Line, CafeTable
    from .coupons import CouponRedemption

    class Sale(namedtuple("Sale", _order_fields + ["table", "coupon_paise", "order_items"])):
        __slots__ = ()
        destination_label = Order.destination_label
        partner_suffix = Order.partner_suffix

    tables = {t.id: t for t in db.session.query(CafeTable.id, CafeTable.name, CafeTable.metadata_note)}
    rows = (db.session.query(*(getattr(Order, key) for key in _order_fields),
                             Order.table_id, CouponRedemption.amount_paise,
                             *(getattr(Line, key) for key in _line_fields))
            .select_from(Order).join(Line, Line.order_id == Order.id)
            .outerjoin(CouponRedemption, CouponRedemption.order_id == Order.id)
            .filter(Order.status == "paid", Order.paid_at >= start, Order.paid_at < end)
            .order_by(Order.paid_at, Order.created_at, Order.id, Line.id).yield_per(256))
    n = len(_order_fields)
    for _, group in groupby(rows, key=lambda r: r[0]):
        lines = []
        for row in group:
            fields = row[n+2:]
            lines.append(SaleLine(*fields, menu.get(fields[1])))
        yield Sale(*row[:n], tables.get(row[n]), row[n+1] or 0, lines)


def channel(order):
    if order.partner_data:
        return "Partner QR"
    payment = (order.payment_type or "").strip().lower()
    if payment in ("swiggy", "zomato"):
        return payment.title()
    if not order.is_delivery:
        return "Outlet"
    note = (order.table.metadata_note or "") if order.table else ""
    if note.startswith("internal:") and note[9:].lower() in ("swiggy", "zomato"):
        return note[9:].title()
    if note.startswith("delivery:") and note[9:].strip():
        return note[9:].strip()
    return "Direct / unspecified"


def shares(summary):
    weights = [(f"{p['name']} (#{p['employee_id']})", round(p['percentage']*100))
               for p in summary['contributors'] if p['percentage'] > 0]
    missing = round(summary.get("unassigned_percentage", 0)*100)
    if missing or not weights:
        weights.append(("Unassigned", missing or 10000))
    return weights


def split(paise, weights):
    """Allocate integer paise without losing the final rounding remainder."""
    total = sum(weights)
    if not total:
        weights = [1]*len(weights)
        total = len(weights)
    cumulative = previous = 0
    for weight in weights:
        cumulative += weight
        target = (paise*cumulative + total//2)//total
        yield target-previous
        previous = target


NUTRIENTS = (("calories","Calories","kcal"), ("protein_g","Protein","g"),
             ("carbs_g","Carbs","g"), ("fat_g","Fat","g"))


def item_details(selected, sold, days, stations):
    from .models import MenuItem
    item = MenuItem.query.get_or_404(selected) if selected else None
    metadata = []
    variants = []
    if item:
        section = item.navigation_section
        metadata = [("Menu ID", item.id), ("Type", item.item_type),
                    ("Menu location", f"{section.group.label} / {section.label}" if section else "Unassigned"),
                    ("Workstation", stations.get(item.prep_station, item.prep_station)),
                    ("Assigned staff", item.chef.full_name if item.chef else "Unassigned"),
                    ("Base price", f"INR {item.price:.2f}"), ("Serving hours", item.serving_hours or "Default"),
                    ("Status", "Archived" if item.is_deleted else "Available" if item.available else "Unavailable"),
                    ("Tags", item.dietary_tags or "—"), ("Description", item.short_description or item.description or "—")]
        if item.has_size_variants:
            for option in json.loads(item.size_pricing_json or "[]"):
                size = option["size"]
                profile = item.serving_profile(size)
                values = [size,profile.get("calories","—")]
                for macro in ("protein","carbs","fat"):
                    grams, pct = profile.get(macro+"_g"), profile.get(macro+"_pct")
                    label = f"{grams:g}g" if grams is not None else ("0g*" if pct is not None else "—")
                    values.append(label + (f" ({pct:g}%)" if pct is not None else ""))
                variants.append(values)
        for key in (() if variants else ("protein", "carbs", "fat")):
            value = getattr(item, key+"_pct")
            if value is not None:
                metadata.append((key.title()+" (menu)", f"{value:g}%"))
    nutrition = []
    for key, label, unit in NUTRIENTS:
        known = [(profile[key],qty) for profile,qty in sold.values() if profile.get(key) is not None]
        coverage = sum(qty for _,qty in known)
        total = round(sum(value*qty for value,qty in known),2) if known else None
        nutrition.append(dict(label=label,unit=unit,coverage=coverage,total=total,
                              serving=getattr(item,key) if item and not variants else None))
    return dict(selected=selected, item_name=item.name if item else "", metadata=metadata, nutrition=nutrition, variants=variants,
                daily=[(day,qty,amount/100) for day,(qty,amount) in sorted(days.items())],
                )


def build(section, filtered, stations, responsibility, local_time, raw=False, selected=None):
    sold, days = {}, defaultdict(lambda:[0,0])
    groups = {}
    lines = []
    owners = {}
    credit = defaultdict(lambda: [0.0, 0])
    order_ids = set()
    def add(name, order, quantity, amount, item, line, station, source, weight):
        identity = line.menu_item_id if section=="items" else name
        group = groups.setdefault(identity, dict(name=name, identity=identity, orders=set(), units=0, cents=0, dishes=defaultdict(float)))
        group["orders"].add(order.id)
        group["units"] += quantity
        group["cents"] += amount
        group["dishes"][item] += quantity
        if raw:
            lines.append([order.id, order.display_code, local_time(order.paid_at).strftime("%Y-%m-%d %H:%M:%S"),
                          name, source, (order.partner_data or {}).get("location", ""), station,
                          item, line.size_label or "", weight, quantity, amount/100,
                          line.id, line.menu_item_id, line.unit_price, (order.partner_data or {}).get("business", ""),
                          order.payment_reference if source=="Swiggy" else ""])

    for row in filtered:
        order = row["order"]
        partner = order.partner_data or {}
        source = channel(order)
        if section == "partners" and not partner:
            continue
        if section == "delivery" and source in ("Outlet", "Partner QR"):
            continue
        matches = row["matched_items"]
        amounts = split(round(row["matched_total"]*100),
                        [round(oi.unit_price*100)*oi.quantity for oi, _, _ in matches])
        for (oi, _, slug), cents in zip(matches, amounts):
            if selected and oi.menu_item_id != selected:
                continue
            order_ids.add(order.id)
            if section in ("items", "overview"):
                size_key = (oi.menu_item_id,oi.size_label)
                if size_key not in sold:
                    sold[size_key] = [oi.menu_item.serving_profile(oi.size_label),0]
                sold[size_key][1] += oi.quantity
                day = days[local_time(order.paid_at).date().isoformat()]
                day[0] += oi.quantity
                day[1] += cents
            station = stations.get(slug, slug)
            item = oi.menu_item.name
            if section == "people" or selected:
                key = (oi.menu_item_id, oi.responsibility_override_id, oi.responsibility_assignment_mode)
                if key not in owners:
                    owners[key] = shares(responsibility(oi))
                weights = owners[key]
                if selected:
                    values = [w for _, w in weights]
                    for (person, weight), amount in zip(weights, split(cents, values)):
                        credit[person][0] += oi.quantity*weight/sum(values)
                        credit[person][1] += amount
            if section != "people":
                name = {"overview": local_time(order.paid_at).date().isoformat(), "stations": station,
                        "partners": partner.get("business"), "items": item, "delivery": source}[section]
                weights = [(name, 10000)]
            values = [w for _, w in weights]
            for (name, weight), allocated in zip(weights, split(cents, values)):
                fraction = weight/sum(values)
                add(name, order, oi.quantity*fraction, allocated, item, oi,
                    station, source, fraction)
    rows = []
    for g in groups.values():
        dishes = sorted(g["dishes"].items(), key=lambda x: -x[1])
        rows.append(dict(name=g["name"], identity=g["identity"], units=round(g["units"], 4), sales=g["cents"]/100,
                         count=len(g["orders"]), top=dishes[0][0],
                         dishes=[(k, round(v,4)) for k,v in dishes]))
    rows.sort(key=lambda r: r["name"] if section=="overview" else -r["sales"])
    details = item_details(selected,sold,days,stations) if section in ("items","overview") else {}
    if selected:
        total_units = sum(qty for qty,_ in credit.values())
        details["distribution"] = [
            (person,round(qty*100/total_units,2),round(qty,4),amount/100)
            for person,(qty,amount) in sorted(credit.items(),key=lambda pair:-pair[1][0])
        ] if total_units else []
    return dict(section=section, title=SECTIONS[section], heading=HEADINGS[section], rows=rows, **details,
                orders=len(order_ids), units=round(sum(g["units"] for g in groups.values()),2),
                sales=sum(g["cents"] for g in groups.values())/100, raw=lines,
                peak=max((r["sales"] for r in rows),default=0) or 1)


def dates(payload):
    period = payload["period"]
    end = datetime.fromisoformat(period["display_end_ist"]) - timedelta(days=1)
    return period["display_start_ist"][:10], end.date().isoformat()


def tables(report, payload):
    if report["section"] in ("items","overview"):
        if report["section"]=="overview":
            yield "Top 15 by quantity", ["Item","Units","Orders","Gross INR","Avg price INR"], [
                [r["name"],r["qty"],r["order_count"],r["revenue"],r["avg_price"]] for r in report["ranking"][:15]]
        if report["selected"]:
            yield "Item profile", ["Field","Value"], [["Item",report["item_name"]], *report["metadata"]]
            if report["variants"]:
                yield "Serving options", ["Variant","kcal","Protein","Carbs","Fat"], report["variants"]
        yield "Nutrition", ["Nutrient","Unit","Per unit","Known total","Units with data"], [
            [r["label"],r["unit"],r["serving"] if r["serving"] is not None else "—",
             r["total"] if r["total"] is not None else "—", r["coverage"]] for r in report["nutrition"]]
        if report["selected"]:
            yield "Daily item sales", ["Day (IST)","Units","Sales (INR)"],report["daily"]
            yield "Responsibility split", ["Assigned individual","Share %","Units","Sales INR"],report["distribution"]
    yield report["title"], [report["heading"], "Orders", "Units", "Sales (INR)", "Top item by units"], [
        [r["name"], r["count"], r["units"], r["sales"], r["top"]] for r in report["rows"]]
    if report["section"] != "items":
        yield "Item quantities", [report["heading"], "Item", "Units"], [
            [r["name"], item, qty] for r in report["rows"] for item,qty in r["dishes"]]
    summary = payload["summary"]
    if report["section"] == "partners":
        yield "Partner finances", ["Business","Orders","Sales (INR)","Discounts","Commission"], [
            [r[k] for k in ("name","orders","sales","discounts","commission")] for r in summary["partners"]]
    if report["section"] == "overview":
        yield "Overview metrics", ["Measure", "Value"], [
            [key.replace("_"," ").capitalize(), value] for group in ("revenue","customers","products","growth")
            for key,value in summary[group].items()]
        yield "Payments collected", ["Payment method", "INR"], [
            [r["label"], r["amount"]] for r in summary["payments"]["rows"]]


def append_row(ws, values, header=False):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import PatternFill, Font
    row = []
    for value in values:
        if header or isinstance(value, str) and value.startswith("="):
            cell = WriteOnlyCell(ws, value=value)
            cell.data_type = "s"
            if header:
                cell.fill = PatternFill("solid", fgColor="194D40")
                cell.font = Font(color="FFFFFF", bold=True)
            value = cell
        row.append(value)
    ws.append(row)


def excel(wb, report, payload):
    from openpyxl.utils import get_column_letter
    sheets = list(tables(report, payload))
    sheets.append(("Raw lines", ["Order ID","Order","Settled IST",report["heading"],"Channel","Location",
                   "Station","Item","Variant","Share","Units","Allocated INR","Line ID","Item ID",
                   "Unit price INR","Business","Swiggy order ID"], report["raw"]))
    sheets.append(("Selection", ["Filter","Value"], [["Start IST",dates(payload)[0]],["Through IST",dates(payload)[1]],
                  *[[k,v] for k,v in payload["filters"].items() if k in ("salesSource","orderType","category")]]))
    for idx, (title, headings, rows) in enumerate(sheets):
        ws = wb.create_sheet(title, idx)
        ws.freeze_panes = "B2"
        for i, heading in enumerate(headings, 1):
            width = max([len(heading)] + [len(str(row[i-1])) for row in rows[:100] if len(row) >= i])
            ws.column_dimensions[get_column_letter(i)].width = min(60, max(14, width + 3))
        append_row(ws, headings, header=True)
        for row in rows:
            append_row(ws, row)
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headings))}{len(rows)+1}"
    wb.active = 0


def pdf(report, payload):
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, LongTable, TableStyle, Spacer
    from reportlab.lib.pagesizes import A4
    out = BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=38, rightMargin=38, topMargin=40, bottomMargin=42)
    styles = getSampleStyleSheet()
    green = colors.HexColor("#194D40")
    styles["Title"].textColor = green
    styles["Title"].alignment = 0
    def cell(value):
        return Paragraph(escape(str(value)), styles["BodyText"])
    def footer(canvas, doc):
        canvas.setFont("Helvetica",9)
        canvas.drawString(38,22,"Brownberries Cafe   /   Settled sales in INR")
        canvas.drawRightString(555,22, f"Page {doc.page}")
    filters = payload["filters"]
    story = [cell("BROWNBERRIES CAFE"), Paragraph(report["title"],styles["Title"]),
             cell(" to ".join(dates(payload))+" (IST)"),
             cell(f"Workstation: {filters['salesSource']}   /   Order type: {filters['orderType']}   /   Category: {filters['category']}"),
             Paragraph(f"INR {report['sales']:,.2f}   /   {report['orders']} orders   /   {report['units']:g} units",styles["Heading2"])]
    if report.get("item_name"):
        story.append(cell(report["item_name"]))
    if report["section"]=="people":
        story.append(cell("Weighted by ticket overrides or current responsibility plans. Historical defaults may change."))
    if report["rows"] and not report.get("selected"):
        from reportlab.graphics.shapes import Drawing, Rect, String
        leaders = sorted(report["rows"], key=lambda r:-r["sales"])[:6]
        chart = Drawing(505, 18*len(leaders)+8)
        for i, row in enumerate(leaders):
            y = chart.height-18*(i+1)
            chart.add(String(0,y,row["name"][:29],fontSize=9))
            chart.add(Rect(170,y,245*row["sales"]/report["peak"],8,fillColor=green,strokeColor=None))
            chart.add(String(500,y,f"{row['sales']:,.2f}",textAnchor="end",fontSize=9))
        story.extend([Paragraph("Highest sales (INR)",styles["Heading3"]),chart])
    for title, headers, rows in tables(report,payload):
        story.extend([Spacer(1,10),Paragraph(title,styles["Heading2"])])
        if not rows:
            story.append(cell("No matching sales."))
            continue
        data = [headers]+[[cell(f"{v:,.2f}" if isinstance(v,float) else v) for v in row] for row in rows]
        widths = {2:[320,185],3:[180,245,80],4:[210,85,90,120],5:[141,53,61,99,151]}[len(headers)]
        table = LongTable(data, colWidths=widths, repeatRows=1)
        table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),green),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#EEF4F1")]),
            ("FONTSIZE",(0,0),(-1,0),9),("VALIGN",(0,0),(-1,-1),"TOP")]))
        story.append(table)
    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    return out.getvalue()
