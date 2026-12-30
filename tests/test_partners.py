import json
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from flask import g
from werkzeug.datastructures import MultiDict

from app import create_app, cash_desk
from app.cafe import _build_stats_payload, _parse_stats_filters, _render_public_receipt
from app.extensions import db
from app.models import CafeOrder, CafeKitchenTicket, MenuCategory, MenuItem, User
from app.partners import Partner, PartnerPayout, price_partner_order


class PartnerTests(unittest.TestCase):
    def test_prices(self):
        terms = dict(kind='conditional', units=10000, threshold=200000, commission=1000, fee=3000)
        self.assertEqual(price_partner_order(terms, 200000)['discount'], 0)
        self.assertEqual(price_partner_order(terms, 200001)['discount'], 10000)
        self.assertEqual(price_partner_order(terms, 210000)['earned'], 20000)
        reduced = price_partner_order(price_partner_order(terms, 210000), 190000)
        self.assertEqual((reduced["discount"], reduced["earned"], reduced["due"]), (0,19000,193000))
        packed = price_partner_order(dict(terms, packaging_unit=1000), 200000, 3)
        self.assertEqual((packed["due"], packed["packaging"], packed["earned"]), (206000,3000,20000))
        terms.update(kind='percent', units=1250)
        self.assertEqual(price_partner_order(terms, 99999)['discount'], 12400)
        terms.update(kind='flat', units=1044)
        self.assertEqual(price_partner_order(terms, 1100)['due'], 3100)
        self.assertEqual(price_partner_order(terms, 0)['earned'], 0)

    @patch("app.cafe._order_cutoff_message", return_value=None)
    @patch("app.cafe.menu_item_window_is_open", return_value=True)
    @patch("app.main.menu_item_window_is_open", return_value=True)
    def test_partner_flow(self, *_):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            app = create_app(instance_path=folder, initialize_legacy_leaves=False)
            app.config.update(TESTING=True)
            admin, guest = app.test_client(), app.test_client()
            with app.app_context():
                a = User(full_name='Admin', role='admin', active=True, email='adm@test', password_hash='x')
                item = MenuItem(name='Partner dosa', price=220, calories=250, protein_g=8.5, fat_g=0,
                                category=MenuCategory(name='Partner food'),
                                available=True, customer_visible=True, item_type='Veg', prep_station='kitchen')
                db.session.add_all([a,item])
                db.session.flush()
                aid, mid = a.id, item.id
                cash_desk.execute(MultiDict(dict(action='open',reason='Test')),a,uuid4().hex)
                db.session.commit()
            with admin.session_transaction() as s:
                s['user_id'] = aid
                s['partners_csrf'] = 'csrf'
            url = '/cafe/partners'
            self.assertNotEqual(guest.get(url).status_code, 200)
            self.assertEqual(admin.get(url).status_code, 200)
            data = dict(csrf='csrf', name='Hill Inn', contact='Reception', address='Karwi', active='on',
                        fee=25, kind='percent', units=10, commission=10, action='create')
            pages = url + '/section/'
            self.assertIn('No businesses registered', admin.get(url).text)
            created = admin.post(pages+'new', data=data, follow_redirects=True)
            self.assertIn('Reception QR', created.text)
            markers = dict(new='Register and create Reception QR', settings='Save settings',
                           locations='Download PNG', coupons='Coupon name', performance='Commission ledger')
            for page, marker in markers.items():
                response = admin.get(pages+page)
                self.assertEqual(response.status_code, 200)
                for value in markers.values():
                    self.assertEqual(value in response.text, marker == value, (page, value))
            with app.app_context():
                p = Partner.query.one()
                pid = p.id
                self.assertTrue(p.locations[0].enabled)
            qr = pages+'locations'
            base = dict(csrf='csrf', id=pid)
            admin.post(qr, data=dict(base, action='location', enable_multiple='on', label='Lobby\nRoom 202'))
            admin.post(qr, data=dict(base, action='location', label='Unused\nlobby'))
            with app.app_context():
                locations = Partner.query.one().locations
                self.assertEqual([l.label for l in locations], ['Reception','Lobby','Room 202'])
                old, location_id = locations[1].slug, locations[1].id
            toggle = dict(base, action='toggle', loc=location_id)
            admin.post(qr, data=toggle)
            self.assertEqual(guest.get('/table?slug='+old).status_code,410)
            admin.post(qr, data=toggle)
            self.assertEqual(guest.get('/table?slug='+old).status_code,200)
            rotate = dict(toggle, action='rotate')
            admin.post(qr, data=rotate)
            self.assertEqual(guest.get('/table?slug='+old).status_code,200)
            admin.post(qr, data=dict(rotate, confirm_slug=old))
            with app.app_context():
                new = Partner.query.one().locations[1].slug
                self.assertNotEqual(new, old)
            admin.post(qr, data=dict(rotate, confirm_slug=old))
            self.assertEqual(guest.get('/table?slug='+new).status_code,200)
            settings = dict(data, id=pid, action='save', multiple='on', packaging_unit='10', minimum_order='220.01')
            admin.post(pages+'settings', data=settings)
            coupon = admin.post(pages+'coupons', data=dict(csrf='csrf', id=pid, action='offer',
                                coupon='WELCOME', kind='flat', units=5, threshold=0), follow_redirects=True)
            self.assertIn('WELCOME', coupon.text)
            admin.post(pages+'locations', data=dict(csrf='csrf', id=pid, action='location', label='Room 201'))
            with app.app_context():
                loc = Partner.query.one().locations[-1]
                lid, slug = loc.id, loc.slug
            self.assertEqual(admin.get(f'{url}/qr/{lid}').mimetype, 'image/png')
            self.assertIn('Room 201',guest.get('/table?slug='+slug).text)
            self.assertIn('tel:+919236056450', guest.get('/table?slug='+slug).text)
            self.assertIn('9236056450', admin.get('/cafe/').text)
            with admin.session_transaction() as s:
                csrf = s['contact_csrf']
            for phone in ('+91 98765 43210', 'invalid'):
                admin.post('/cafe/contact-settings', data=dict(csrf=csrf, contact_phone=phone))
                self.assertEqual(guest.get('/table?slug='+slug).text.count('tel:+919876543210'), 2)
            with guest.session_transaction() as s:
                token = s['partner_cart'][0]
            cart = dict(slug=slug, guest='Visitor', mobile='9999999999', partner_key=token, partner_coupon='primary', quoted_paise='23300',
                        cart_payload=json.dumps([dict(menu_item_id=mid, quantity=1, unit_price=1)]))
            blocked = guest.post('/cafe/table-order',data=cart,follow_redirects=True)
            self.assertIn('Add ₹0.01 more', blocked.text)
            with app.app_context():
                self.assertEqual(CafeOrder.query.count(), 0)
            admin.post(pages+'settings', data=dict(settings, minimum_order='220'))
            guest.get('/table?slug='+slug)
            with guest.session_transaction() as s:
                cart['partner_key'] = s['partner_cart'][0]
            confirmation = guest.post('/cafe/table-order',data=cart,follow_redirects=True)
            self.assertIn('_Room 201',confirmation.text)
            self.assertIn('tel:+919876543210', confirmation.text)
            self.assertEqual(guest.post('/cafe/table-order',data=cart).status_code,409)
            with app.app_context():
                o = CafeOrder.query.one()
                oid,tid,line = o.id,o.table_id,o.order_items[0].id
                self.assertEqual(o.total_amount,233)
                self.assertFalse(o.table.active)
            # Two guests can independently check out from the same room.
            other = app.test_client()
            self.assertNotIn("Visitor", other.get("/table?slug="+slug).text)
            with other.session_transaction() as s:
                token2 = s["partner_cart"][0]
            other.post("/cafe/table-order", data=dict(cart,partner_key=token2))
            with app.app_context():
                other_order = CafeOrder.query.filter(CafeOrder.id != oid).one()
                self.assertNotEqual(tid,other_order.table_id)
                other_id = other_order.id
                other_line = other_order.order_items[0].id
            admin.post(f"/cafe/orders/{other_id}/approve",data=dict(pending_item_ids=[other_line],decision="reject"))
            with app.app_context():
                rejected = db.session.get(CafeOrder,other_id)
                self.assertEqual(rejected.status,"cancelled")
                self.assertEqual(rejected.partner_data["earned"],0)
                self.assertEqual(rejected.total_amount,0)
            page=admin.get(f'/cafe/cashier?tab=running&table_id={tid}')
            self.assertIn('Hill Inn / Room 201',page.text)
            self.assertNotIn('Move Selected Orders', page.text)
            admin.post(url, data=dict(data, id=pid, action='save', commission=50))
            self.assertEqual(guest.get('/table?slug='+slug).status_code,410)
            admin.post(f'/cafe/orders/{oid}/approve',data=dict(pending_item_ids=[line]))
            with app.app_context():
                payload=json.loads(CafeKitchenTicket.query.one().contents_json)
                self.assertEqual(payload['table'],'Hill Inn / Room 201')
                self.assertTrue(payload['order_id'].endswith('_Room 201'))
            payment=dict(order_ids=[oid],payment_type_1='UPI',payment_amount_1=233)
            self.assertEqual(admin.post(f'/cafe/tables/{tid}/clear-orders',data=dict(payment,coupon_id='1')).status_code,409)
            admin.post(f'/cafe/tables/{tid}/clear-orders',data=payment)
            with app.test_request_context('/cafe/stats'):
                g.current_user=db.session.get(User,aid)
                order=db.session.get(CafeOrder,oid)
                self.assertEqual(order.status,'paid')
                receipt=_render_public_receipt([order],is_preview=False)
                self.assertIn('Hill Inn / Room 201',receipt)
                self.assertIn('Guest discount',receipt)
                self.assertIn("Packaging Charges",receipt)
                rev=_build_stats_payload(_parse_stats_filters({}),use_cache=False)['summary']['revenue']
                self.assertEqual(rev['partner_sales'],233)
                self.assertEqual(rev['total_sales'],233)
                self.assertEqual(rev['partner_commission'],19.80)
            self.assertEqual(other.get(f"/cafe/receipt/{oid}").status_code,404)
            self.assertEqual(guest.get(f"/cafe/receipt/{oid}").status_code,200)
            self.assertEqual(admin.get(f"/cafe/receipt/{oid}?format=thermal").status_code,200)
            self.assertIn("Hill Inn", admin.get("/cafe/stats?orderType=partner").text)
            self.assertEqual(admin.get("/cafe/stats/export?orderType=partner").status_code, 200)
            from io import BytesIO
            from openpyxl import load_workbook
            selection = f"?section=items&item_id={mid}&preset=this_month"
            item_page = admin.get("/cafe/stats"+selection).text
            self.assertIn("250 kcal", item_page)
            self.assertIn("8.5 g", item_page)
            self.assertIn("0.0 g", item_page)
            self.assertIn("Sales by day", item_page)
            self.assertIn("Responsibility distribution", item_page)
            self.assertNotIn('id="top-sellers"', item_page)
            overview = admin.get("/cafe/stats?preset=this_month").text
            self.assertIn('id="top-sellers"',overview)
            self.assertIn("Nutrition for all items sold",overview)
            self.assertIn("250 kcal",overview)
            self.assertNotIn("Responsibility distribution",overview)
            self.assertNotIn("Bottom Performing",item_page)
            selected_book = load_workbook(BytesIO(admin.get("/cafe/stats/export"+selection).data))
            self.assertEqual(selected_book["Nutrition"]["D2"].value,250)
            self.assertEqual(selected_book["Nutrition"]["E4"].value,0)
            self.assertEqual(selected_book["Responsibility split"]["B2"].value,100)
            self.assertEqual(admin.get("/cafe/stats/export"+selection+"&format=pdf").status_code,200)
            for section in ("overview", "stations", "items", "people", "partners", "delivery"):
                query = "?preset=this_month&section=" + section
                page = admin.get("/cafe/stats"+query)
                self.assertEqual(page.status_code, 200)
                self.assertIn('aria-current="page"', page.text)
                download = admin.get("/cafe/stats/export"+query)
                book = load_workbook(BytesIO(download.data))
                self.assertEqual(book["Raw lines"].max_row, 1 if section=="delivery" else 2)
                if section!="delivery":
                    self.assertEqual(book["Raw lines"]["L2"].value, 233)
                pdf = admin.get("/cafe/stats/export"+query+"&format=pdf")
                self.assertTrue(pdf.data.startswith(b"%PDF-"))
            for _ in range(2):
                admin.post(url,data=dict(csrf='csrf',action='payout',order=oid,id=pid,reference='UPI test'))
            deletion = dict(base, action='delete_qr', loc=lid)
            admin.post(qr, data=dict(deletion, confirm_slug=old))
            self.assertEqual(admin.get(f'{url}/qr/{lid}').status_code, 200)
            result = admin.post(qr, data=dict(deletion, confirm_slug=slug), follow_redirects=True)
            self.assertNotIn('Room 201</strong>', result.text)
            self.assertIn('Room 202</strong>', result.text)
            self.assertEqual(guest.get('/table?slug='+slug).status_code, 404)
            self.assertEqual(admin.get(f'{url}/qr/{lid}').status_code, 404)
            self.assertIn('UPI test',admin.get(f'{url}?id={pid}').text)
            with app.app_context():
                self.assertEqual(PartnerPayout.query.one().amount,1980)
                db.session.remove()
                db.engine.dispose()
