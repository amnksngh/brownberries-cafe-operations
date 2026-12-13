import json
from test_kot_printing import KitchenPrintQueueTests
from app.extensions import db
from app.models import CafeOrder,CafeOrderItem,CafeKitchenTicket,MenuItem
from app.kot_printing import KotPrintJob,KotOrderEdit,edit_version
from scripts.kitchen_print_agent import render

class KotChangesTests(KitchenPrintQueueTests):
    def form(self, quantities):
        with self.app.app_context():
            order=db.session.get(CafeOrder,self.oid)
            data=dict(csrf_token='csrf-test',edit_version=edit_version(order),change_reason='Guest request')
            for line in order.order_items:
                qty=quantities.get(line.id,line.quantity)
                data[f'qty_{line.id}']=str(qty)
                data[f'keep_{line.id}']='1' if qty else '0'
            return data

    def edit(self,data):
        return self.client.post(f'/cafe/orders/{self.oid}/edit-items',data=data)

    def latest(self):
        with self.app.app_context():
            return json.loads(CafeKitchenTicket.query.order_by(CafeKitchenTicket.id.desc()).first().contents_json)

    def test_approved_increase_rejected_atomically(self):
        from app.models import User
        self.ticket()
        with self.app.app_context():
            db.session.get(User,self.uid).role='cashier'
            db.session.commit()
        data=self.form({self.ids[0]:0,self.ids[1]:3})
        self.edit(data)
        with self.app.app_context():
            self.assertEqual(KotOrderEdit.query.count(),0)
            self.assertEqual(KotPrintJob.query.count(),1)
            self.assertEqual(db.session.get(CafeOrderItem,self.ids[0]).approval_status,'approved')
            self.assertEqual(db.session.get(CafeOrderItem,self.ids[1]).quantity,2)
        data=self.form({self.ids[1]:1})
        self.edit(data)
        self.edit(data)
        with self.app.app_context():
            self.assertEqual(KotOrderEdit.query.count(),1)
            self.assertEqual(KotPrintJob.query.count(),2)

    def test_unclaimed_tickets_preserve_table_count_sequence(self):
        token=self.ticket();self.enqueue(token)
        self.edit(self.form({self.ids[1]:1}))
        with self.app.app_context():
            self.assertEqual(KotPrintJob.query.order_by(KotPrintJob.id).first().status,'queued')
        self.assertEqual(self.client.get('/cafe/kot/'+token).status_code,200)
        item=self.latest()['table_items'][0]
        self.assertEqual((item['previous'],item['current']),(2,1))

    def test_reduce_cancel_preserved_and_acknowledged(self):
        self.enqueue(self.ticket());self.poll()
        self.edit(self.form({self.ids[1]:1}))
        self.assertEqual(self.latest()['items'][0]['action'],'REDUCE BY')
        self.assertEqual(self.latest()['print_label'],'MODIFIED')
        self.edit(self.form({self.ids[0]:0,self.ids[1]:0}))
        self.assertEqual(self.latest()['kind'],'CANCEL KITCHEN ORDER')
        with self.app.app_context():
            self.assertEqual(CafeOrderItem.query.count(),2)
            self.assertEqual(db.session.get(CafeOrder,self.oid).status,'cancelled')
            eid=KotOrderEdit.query.order_by(KotOrderEdit.id.desc()).first().id
        self.assertEqual(self.client.get('/cafe/kot-changes').status_code,200)
        self.client.post('/cafe/kot-changes',data={'csrf_token':'csrf-test','edit_id':eid})
        with self.app.app_context():self.assertIsNotNone(db.session.get(KotOrderEdit,eid).acknowledged_at)

    def test_non_kitchen_changes_and_reason_required(self):
        with self.app.app_context():
            db.session.get(MenuItem,self.mid).name='Water';db.session.commit()
        self.approve(self.ids)
        data=self.form({self.ids[1]:1});data['change_reason']=''
        self.edit(data)
        with self.app.app_context():self.assertEqual(db.session.get(CafeOrderItem,self.ids[0]).quantity,1)
        data['change_reason']='Water quantity';self.edit(data)
        with self.app.app_context():
            self.assertEqual(CafeKitchenTicket.query.count(),0)
            self.assertEqual(KotOrderEdit.query.count(),1)

    def test_layout_commands_and_changes_are_unambiguous(self):
        ticket=dict(kind='ORDER CHANGE',protocol=2,items=[dict(name='Paneer Tikka Sandwich',quantity=2,previous=3,current=1,action='REDUCE BY',size='Regular')])
        payload=render(ticket)
        self.assertIn(b'REDUCE BY: 2',payload)
        self.assertNotIn(b'NEW TOTAL',payload)
        self.assertIn(b'\x1dL\x18\x00',payload)
        self.assertIn(b'\x1dW\x10\x02',payload)
        self.assertIn(b'\x1d!\x01',payload)
        self.assertNotIn(b'\x1d!\x11',payload)

    def test_sequential_changes_remain_actionable(self):
        from app.kot_printing import pending_changes
        self.enqueue(self.ticket())
        self.edit(self.form({self.ids[1]:1}))
        self.edit(self.form({self.ids[1]:0}))
        with self.app.app_context():self.assertEqual(pending_changes().count(),2)
        item=self.latest()['table_items'][0]
        self.assertEqual((item['previous'],item['current']),(1,0))

    def test_staff_table_order_approval_edit_and_cashier_sync(self):
        from app.models import User
        with self.app.app_context():
            db.session.get(User,self.uid).role='staff'
            table_id=db.session.get(CafeOrder,self.oid).table_id
            db.session.commit()
        page=self.client.get(f'/cafe/orders?table_id={table_id}')
        self.assertEqual(page.status_code,200)
        self.assertIn(f'/cafe/orders/{self.oid}/edit-items'.encode(),page.data)
        self.assertIn(b'change_reason',page.data)
        self.approve(self.ids)
        with self.app.app_context():self.assertEqual(KotPrintJob.query.count(),1)
        self.poll()
        self.edit(self.form({self.ids[1]:1}))
        with self.app.app_context():
            self.assertEqual(db.session.get(CafeOrderItem,self.ids[1]).quantity,1)
            self.assertEqual(KotPrintJob.query.count(),2)
            db.session.get(User,self.uid).role='cashier';db.session.commit()
        page=self.client.get(f'/cafe/cashier?table_id={table_id}')
        self.assertEqual(page.status_code,200)
        self.assertIn(f'name="qty_{self.ids[1]}" value="1"'.encode(),page.data)

    def test_dropdown_reason_validation_and_preparation_guard(self):
        self.approve(self.ids)
        data=self.form({self.ids[1]:1});data.pop('change_reason')
        data['change_reason_code']='invalid'
        self.edit(data)
        with self.app.app_context():
            self.assertEqual(db.session.get(CafeOrderItem,self.ids[0]).quantity,1)
            db.session.get(CafeOrderItem,self.ids[1]).prep_status='preparing';db.session.commit()
        data['change_reason_code']='change_before_preparation';self.edit(data)
        with self.app.app_context():self.assertEqual(db.session.get(CafeOrderItem,self.ids[0]).quantity,1)
        data['change_reason_code']='more';self.edit(data)
        with self.app.app_context():
            self.assertEqual(KotOrderEdit.query.one().reason,'Customer wants more!')
            self.assertEqual(db.session.get(CafeOrderItem,self.ids[1]).quantity,1)

    def test_isolated_totals_across_orders_and_settlement_reset(self):
        from app.kot_table import table_state
        from datetime import datetime
        with self.app.app_context():
            from app.kot_printing import KotPrintStation
            db.session.get(KotPrintStation,1).hindi_enabled=True
            item=db.session.get(MenuItem,self.mid);item.hindi_name='चाय'
            # Identical variants on separate orders must remain independent.
            for line in CafeOrderItem.query.all():line.size_label='Regular'
            db.session.get(CafeOrderItem,self.ids[0]).quantity=2
            db.session.commit()
        self.approve(self.ids[:1])
        self.assertEqual(self.latest()['print_label'],'NEW ORDER')
        with self.app.app_context():
            first=db.session.get(CafeOrder,self.oid)
            tid=first.table_id
            second=CafeOrder(table_id=first.table_id,ordered_by_user_id=self.uid,status='pending_approval')
            db.session.add(second);db.session.flush()
            line=CafeOrderItem(order_id=second.id,menu_item_id=self.mid,quantity=3,unit_price=100,approval_status='pending',size_label='Regular')
            db.session.add(line);db.session.commit();sid=second.id;lid=line.id
        self.client.post(f'/cafe/orders/{sid}/approve',data={'pending_item_ids':[str(lid)],'decision':'approve'})
        self.assertEqual((self.latest()['table_items'][0]['previous'],self.latest()['table_items'][0]['current']),(0,3))
        self.assertEqual(self.latest()['print_label'],'RUNNING ORDER')
        self.edit(self.form({self.ids[0]:1}))
        item=self.latest()['table_items'][0]
        self.assertEqual((item['previous'],item['current']),(2,1))
        self.assertEqual(item['hindi_name'],'चाय')
        self.assertEqual(self.latest()['print_label'],'MODIFIED')
        self.edit(self.form({self.ids[0]:0,self.ids[1]:0}))
        self.assertEqual(self.latest()['print_label'],'CANCELLED')
        self.assertEqual(self.latest()['table_items'][0]['current'],0)
        with self.app.app_context():
            for order in CafeOrder.query.all():order.status='paid';order.paid_at=datetime.utcnow()
            db.session.commit()
            fresh=CafeOrder(table_id=tid,ordered_by_user_id=self.uid,status='pending_approval')
            db.session.add(fresh);db.session.flush()
            self.assertFalse(table_state(fresh)['has_ticket'])

    def test_language_toggle_access_and_english_content(self):
        from app.models import User
        from app.kot_printing import KotPrintStation
        with self.app.app_context():
            db.session.get(MenuItem,self.mid).hindi_name='चाय'
            db.session.commit()
        token=self.ticket()
        self.assertFalse(self.latest()['hindi_enabled'])
        self.assertEqual(self.latest()['table_items'][0]['hindi_name'],'')
        data=self.form({self.ids[1]:1});data['change_reason']='Customer wants more!'
        self.edit(data)
        payload=self.latest()
        self.assertEqual(payload['print_label'],'MODIFIED')
        self.assertEqual(payload['reason_hindi'],'')
        with self.app.app_context():
            ticket=CafeKitchenTicket.query.order_by(CafeKitchenTicket.id.desc()).first()
            token=ticket.token
        page=self.client.get('/cafe/kot/'+token).get_data(as_text=True)
        self.assertIn('Reason: Customer wants more!',page)
        self.assertNotIn('Previous',page)
        self.assertFalse(any('\u0900' <= c <= '\u097f' for c in page))
        self.client.post('/cafe/kot-print',data={'csrf_token':'csrf-test','action':'language','hindi_enabled':'yes'})
        with self.app.app_context():
            self.assertTrue(db.session.get(KotPrintStation,1).hindi_enabled)
            db.session.get(User,self.uid).role='cashier';db.session.commit()
        self.assertEqual(self.client.post('/cafe/kot-print',data={'csrf_token':'csrf-test','action':'language'}).status_code,403)
        with self.app.app_context():
            self.assertTrue(db.session.get(KotPrintStation,1).hindi_enabled)
            db.session.get(User,self.uid).role='admin';db.session.commit()
        self.client.post('/cafe/kot-print',data={'csrf_token':'csrf-test','action':'language'})
        with self.app.app_context():self.assertFalse(db.session.get(KotPrintStation,1).hindi_enabled)

    def test_later_approval_same_order_is_modified(self):
        self.approve(self.ids[:1])
        self.assertEqual(self.latest()['print_label'],'NEW ORDER')
        self.approve(self.ids[1:])
        self.assertEqual(self.latest()['print_label'],'MODIFIED')

    def test_move_tickets_per_order_no_items_and_no_repeat(self):
        from app.models import CafeTable
        with self.app.app_context():
            first=db.session.get(CafeOrder,self.oid)
            source=first.table_id
            target=CafeTable(name='T12',qr_slug='test-move')
            second=CafeOrder(table_id=source,ordered_by_user_id=self.uid,status='open',daily_sequence=2)
            db.session.add_all([target,second])
            db.session.commit()
            tid,sid=target.id,second.id
        url=f'/cafe/tables/{source}/move-orders'
        data={'order_ids':[str(self.oid),str(sid)],'target_table_id':str(tid)}
        for _ in range(2):
            self.assertEqual(self.client.post(url,data=data).status_code,302)
        with self.app.app_context():
            tickets=CafeKitchenTicket.query.all()
            self.assertEqual({t.order_id for t in tickets},{self.oid,sid})
            self.assertEqual(KotPrintJob.query.count(),2)
            token=tickets[0].token
            for ticket in tickets:
                info=json.loads(ticket.contents_json)
                self.assertEqual((info['previous_table'],info['table']),('T08','T12'))
                self.assertEqual(info['table_items'],[])
                self.assertEqual(info['items'],[])
                self.assertEqual(db.session.get(CafeOrder,ticket.order_id).table_id,tid)
        html=self.client.get('/cafe/kot/'+token).get_data(as_text=True)
        for label in ('TABLE MOVED','Previous table: T08','Current table: T12','Order #'):
            self.assertIn(label,html)
        self.assertNotIn('Coffee',html)
        legacy=self.poll().json['job']['ticket']
        self.assertEqual((legacy['table'],legacy['print_time']),('From T08','To T12'))
        self.approve(self.ids)
        self.assertEqual(self.latest()['print_label'],'NEW ORDER')
