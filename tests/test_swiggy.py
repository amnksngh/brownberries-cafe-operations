import json
import unittest
from tempfile import TemporaryDirectory
from datetime import datetime
from app import create_app
from app.extensions import db
from app.models import User,MenuItem,MenuCategory,CafeKitchenTicket,CashCounterEntry
from app.kot_printing import KotPrintStation,KotPrintJob
from app.swiggy import ingest,SwiggyEvent
from app.payment_summary import summarize_payments


class TestSwiggy(unittest.TestCase):
    def test_two_orders(self):
        with TemporaryDirectory() as folder:
            app=create_app(instance_path=folder,initialize_legacy_leaves=False)
            app.config['TESTING']=True
            with app.app_context():
                try:
                    user=User(full_name='Test',role='cashier',email='swiggy@test',password_hash='x')
                    item=MenuItem(category=MenuCategory(name='Fixture'),name='Dosa',price=90,item_type='veg')
                    db.session.add_all([user,item,KotPrintStation(id=1,enabled=True,name='test',printer='test',token_hash='x')])
                    db.session.commit()
                    lines=[dict(item_id=item.id,quantity=2,unit_price='135.50')]
                    def send(key,rev,stage):
                        link=ingest(key,rev,stage,lines,user.id,datetime.utcnow())
                        db.session.commit()
                        return link
                    a=send('111',1,'accepted')
                    send('222',1,'accepted')
                    send('111',1,'accepted')
                    send('111',2,'ready')
                    self.assertEqual(KotPrintJob.query.count(),2)
                    lines[0]['quantity']=1
                    send('111',3,'ready')
                    send('222',2,'cancelled')
                    send('111',4,'delivered')
                    tickets=[json.loads(x.contents_json) for x in CafeKitchenTicket.query.order_by(CafeKitchenTicket.id)]
                    self.assertEqual([x['print_label'] for x in tickets],['NEW ORDER','NEW ORDER','MODIFIED','CANCELLED'])
                    self.assertEqual(tickets[2]['table_items'][0]['previous'],2)
                    self.assertEqual(tickets[3]['order_id'],'222')
                    self.assertEqual(item.price,90)
                    self.assertEqual(SwiggyEvent.query.count(),6)
                    self.assertEqual(CashCounterEntry.query.count(),0)
                    self.assertEqual(summarize_payments([dict(order=a.order)])['rows'][-1]['amount'],135.5)
                    client=app.test_client()
                    with client.session_transaction() as session:
                        session['user_id']=user.id
                    self.assertIn(b'111',client.get('/cafe/swiggy').data)
                    self.assertIn(b'Swiggy #111',client.get('/cafe/swiggy/111/receipt?format=thermal').data)
                    self.assertEqual(client.get('/cafe/swiggy/222/receipt').status_code,409)
                finally:
                    db.session.remove()
                    db.engine.dispose()
