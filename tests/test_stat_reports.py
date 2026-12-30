from types import SimpleNamespace as NS
from datetime import datetime
import unittest

from app.stat_reports import build


class ReportChecks(unittest.TestCase):
    def test_report_slot_released_after_failure(self):
        from app.stat_reports import limit_reports
        @limit_reports
        def report(fail=False):
            if fail:
                raise ValueError()
            return "ready"
        with self.assertRaises(ValueError):
            report(True)
        self.assertEqual(report(), "ready")

    def test_streamed_export_preserves_text_and_numbers(self):
        from io import BytesIO
        from openpyxl import Workbook, load_workbook
        from app.stat_reports import append_row
        wb = Workbook(write_only=True)
        ws = wb.create_sheet("Orders")
        append_row(ws, ["=1+1", 125.5])
        out = BytesIO()
        wb.save(out)
        row = load_workbook(out).active[1]
        self.assertEqual((row[0].data_type, row[0].value, row[1].value), ("s", "=1+1", 125.5))

    def test_variant_profiles(self):
        from app.cafe import _menu_nutrition
        from app.models import MenuItem
        from app.stat_reports import item_details
        item = MenuItem(calories=100,protein_pct=14)
        form = dict(row_has_size_variants="on", row_size_name_1="Standard",
                    row_size_name_2="With Ice Cream", row_nutrition_1_calories="190",
                    row_nutrition_2_calories="340", row_nutrition_2_protein_g="23",
                    row_nutrition_2_protein_pct="35")
        self.assertIsNone(_menu_nutrition(item,form,"row_"))
        small = item.serving_profile("standard")
        large = item.serving_profile("With Ice Cream")
        self.assertEqual(large["protein_pct"],35)
        self.assertEqual(item.serving_profile("unknown"),{})
        nutrition = item_details(None,{1:(small,2),2:(large,1)}, {}, {})["nutrition"]
        self.assertEqual(nutrition[0]["total"],720)
        self.assertEqual((nutrition[1]["total"],nutrition[1]["coverage"]),(23,1))
        form["row_nutrition_2_protein_pct"]="101"
        self.assertTrue(_menu_nutrition(item,form,"row_"))

    def report(self, section, count=1):
        line = NS(id=1, menu_item_id=1, menu_item=NS(name="Coffee"), unit_price=50,
                  quantity=2, size_label="", responsibility_override_id=None,
                  responsibility_assignment_mode="default")
        def ticket(_):
            return dict(contributors=[dict(employee_id=i, name="Test", percentage=50) for i in [1,2]])
        rows = []
        for i in range(count):
            order = NS(id=i, paid_at=datetime(2026,10,3), payment_type=["Swiggy","Zomato","UPI"][i%3],
                       payment_reference=str(i), partner_data=None, table=None,
                       display_code=str(i), is_delivery=True)
            rows.append(dict(order=order, matched_items=[(line,[], "bar")], matched_total=90.01))
        return build(section, rows, {"bar":"Barista"},ticket,lambda dt:dt,raw=True)

    def test_split(self):
        report = self.report("people")
        self.assertEqual(report["orders"],1)
        self.assertEqual([r["units"] for r in report["rows"]],[1,1])
        self.assertEqual([r["sales"] for r in report["rows"]],[45.01,45])

    def test_channels_and_large_export(self):
        report = self.report("delivery",402)
        self.assertEqual(len(report["raw"]),402)
        self.assertEqual({r["name"]:r["units"] for r in report["rows"]},
                         {"Swiggy":268,"Zomato":268,"Direct / unspecified":268})
