import unittest
from tempfile import TemporaryDirectory
from uuid import uuid4
from werkzeug.datastructures import MultiDict

from app import create_app, cash_desk
from app.extensions import db
from app.models import User, CafeOrder, CafeTable, MenuItem, MenuCategory, CafeOrderItem
from app.coupons import DiscountCoupon, CouponRedemption, allocate_discount, new_coupon
from app.cafe import _parse_stats_filters, _build_stats_payload, _render_public_receipt


class CouponTests(unittest.TestCase):
    def test_money(self):
        for value in ('-1','0','100','101','NaN','1.222'):
            with self.assertRaises(ValueError):
                new_coupon(dict(code='TEST',kind='percent',value=value),1)
        flat=new_coupon(dict(code='off',kind='flat',value='10.99'),1)
        rows=[dict(grand_total=100) for _ in range(3)]
        self.assertEqual(allocate_discount(flat,rows),[334,333,333])
        self.assertAlmostEqual(sum(r['grand_total'] for r in rows),290)
        with self.assertRaises(ValueError):
            allocate_discount(flat,[dict(grand_total=0.05)])
        flat.units = 1199
        self.assertEqual(allocate_discount(flat,[dict(grand_total=100)]),[1500])
        with self.assertRaises(ValueError):
            allocate_discount(flat,[dict(grand_total=15)])
        percent=new_coupon(dict(code='save',kind='percent',value='10'),1)
        for gross, paise in [(10.05,500),(99.99,1000),(100,1000),(9.99,0),(457.50,4500)]:
            row=dict(grand_total=gross)
            self.assertEqual(allocate_discount(percent,[row]),[paise])
            self.assertAlmostEqual(row['grand_total'],gross-paise/100)
        self.assertEqual(allocate_discount(percent,[dict(grand_total=15),dict(grand_total=15)]),[250,250])

    def test_checkout(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            app=create_app(instance_path=folder,initialize_legacy_leaves=False)
            app.config['TESTING']=True
            client=app.test_client()
            with app.app_context():
                def user(role):
                    return User(full_name=role,email=role+'@test',role=role,password_hash='x',active=True)
                admin,cashier=user('admin'),user('cashier')
                table=CafeTable(name='COUPON',qr_slug='coupon')
                item=MenuItem(name='Coffee',category=MenuCategory(name='Coupon test'),item_type='Veg',price=100)
                db.session.add_all([admin,cashier,table,item])
                db.session.flush()
                aid,cid,tid=admin.id,cashier.id,table.id
                cash_desk.execute(MultiDict(dict(action='open',reason='Test')),cashier,uuid4().hex)
                ids=[]
                for i in range(4):
                    order=CafeOrder(table_id=tid,ordered_by_user_id=cid,status='open',total_amount=100)
                    db.session.add(order)
                    db.session.flush()
                    ids.append(order.id)
                    db.session.add(CafeOrderItem(order=order,menu_item=item,quantity=1,unit_price=100,approval_status='approved'))
                db.session.commit()

            def login(uid):
                with client.session_transaction() as s:
                    s['user_id']=uid
                    s['coupon_csrf']='csrf'
            url='/cafe/discount-coupons'
            login(aid)
            self.assertEqual(client.get(url).status_code,200)
            self.assertEqual(client.post(url,data={}).status_code,400)
            for kind,code in [('flat','LESS10'),('percent','SAVE10'),('flat','less10')]:
                client.post(url,data=dict(csrf='csrf',action='create',kind=kind,value='10',code=code))
            with app.app_context():
                self.assertEqual(DiscountCoupon.query.count(),2)
                flat,pct=[c.id for c in DiscountCoupon.query.order_by(DiscountCoupon.id)]
            login(cid)
            self.assertTrue(client.post(url,data=dict(csrf='csrf',action='disable',id=pct)).location.endswith('/dashboard'))
            page=client.get('/cafe/cashier?tab=running&table_id='+str(tid))
            self.assertIn('No coupon',page.text)
            self.assertIn('SAVE10',page.text)
            def pay(orders,coupon,amount,**fields):
                data=dict(order_ids=orders,payment_type_1='UPI',payment_amount_1=amount,
                          tax_controls_present='1',**fields)
                if coupon is not None:
                    data['coupon_id']=coupon
                client.post(f'/cafe/tables/{tid}/clear-orders',data=data)
            pay(ids[:2],pct,200)
            pay(ids[:2],99999,200)
            with app.app_context():
                self.assertEqual(CouponRedemption.query.count(),0)
                self.assertEqual(db.session.get(CafeOrder,ids[0]).status,'open')
            pay(ids[:2],pct,100,payment_row_count=2,payment_type_2='Card Tap',payment_amount_2=85,apply_service_charge='1')
            pay(ids[2:3],flat,90)
            login(aid)
            client.post(url,data=dict(csrf='csrf',action='disable',id=flat))
            self.assertIn("Save changes",client.get(f"{url}?edit={pct}").text)
            change=dict(csrf='csrf',action='edit',id=pct,code='NEW15',kind='flat',value='15')
            client.post(url,data=change)
            client.post(url,data=dict(change,id=flat,code='WIN',kind='percent'))
            client.post(url,data=dict(change,code='win'))
            client.post(url,data=dict(change,kind='percent',value='101'))
            with app.app_context():
                updated=db.session.get(DiscountCoupon,pct)
                self.assertEqual((updated.code,updated.kind,updated.units),('NEW15','flat',1500))
                self.assertFalse(db.session.get(DiscountCoupon,flat).active)
            login(cid)
            self.assertTrue(client.post(url,data=change).location.endswith('/dashboard'))
            self.assertIn('NEW15',client.get('/cafe/cashier?tab=running&table_id='+str(tid)).text)
            pay(ids[3:],flat,90)
            with app.app_context():
                self.assertEqual(db.session.get(CafeOrder,ids[3]).status,'open')
            pay(ids[3:],None,100)
            with app.test_request_context('/cafe/stats'):
                from flask import g
                g.current_user=db.session.get(User,aid)
                orders=[db.session.get(CafeOrder,i) for i in ids]
                self.assertEqual([o.total_amount for o in orders],[92.5,92.5,90,100])
                self.assertEqual(CouponRedemption.query.count(),3)
                receipt=_render_public_receipt(orders[:2],is_preview=False)
                self.assertIn('SAVE10',receipt)
                self.assertIn('25.00',receipt)
                summary=_build_stats_payload(_parse_stats_filters({}),use_cache=False)['summary']
                self.assertEqual(summary['revenue']['coupon_discounts'],35)
                self.assertEqual(summary['revenue']['total_sales'],365)
                self.assertEqual(summary['payments']['total_collected'],375)
                db.session.remove()
                db.engine.dispose()
