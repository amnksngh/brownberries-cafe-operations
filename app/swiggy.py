"""Trusted internal boundary for mapped, verified restaurant order snapshots."""
import json
import re
import secrets
from datetime import datetime
from decimal import Decimal
from .extensions import db
from .models import CafeOrder, CafeOrderItem, CafeTable, CafeKitchenTicket, MenuItem
from .kot_printing import KotPrintStation, KotPrintJob
from .cash_desk import money


class SwiggyOrder(db.Model):
    external_id = db.Column(db.String(32), primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('cafe_order.id'), unique=True, nullable=False)
    order = db.relationship(CafeOrder)
    stage = db.Column(db.String(24), nullable=False)
    revision = db.Column(db.Integer, nullable=False)


class SwiggyEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    external_id = db.Column(db.String(32), nullable=False, index=True)
    revision = db.Column(db.Integer, nullable=False)
    stage = db.Column(db.String(24), nullable=False)
    snapshot = db.Column(db.Text, nullable=False)
    received_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('external_id','revision'),)


def ingest(external_id, revision, stage, lines, actor_id, completed_at=None):
    """Caller serializes writes and commits or rolls back the whole transaction.
    Prices are net restaurant item prices in INR. Completion time is UTC naive.
    """
    from .cafe import _include_in_kot, _format_ist
    stages = ['accepted','preparing','ready','picked_up','delivered','cancelled']
    if not re.fullmatch(r'[A-Za-z0-9-]{1,32}',external_id) or type(revision) is not int or revision < 1 or stage not in stages:
        raise ValueError('Invalid order identity or stage')
    link = db.session.get(SwiggyOrder,external_id)
    if link and revision <= link.revision:
        return link
    if not link and stage != 'accepted':
        raise ValueError('Missing acceptance event')
    if link and (link.stage in stages[-2:] or stages.index(stage)<stages.index(link.stage)):
        raise ValueError('Invalid transition')
    if stage == 'delivered' and (not isinstance(completed_at,datetime) or completed_at.tzinfo):
        raise ValueError('Supply completion time in UTC')
    mapped = {}
    for line in lines:
        item = db.session.get(MenuItem,line['item_id'])
        qty = line['quantity']
        size = line.get('size','')
        if not item or item.is_deleted or type(qty) is not int or not 1<=qty<=999 or len(size)>80:
            raise ValueError('Check menu mapping and quantity')
        key = item.id,size
        if key in mapped:
            raise ValueError('Combine duplicate variants first')
        mapped[key] = (item,qty,money(line['unit_price']))
    if not mapped and stage!='cancelled':
        raise ValueError('Full order snapshot required')
    if not link:
        table = CafeTable.query.filter_by(metadata_note='internal:swiggy',active=False).first()
        if not table:
            table = CafeTable(name='Swiggy',active=False,metadata_note='internal:swiggy',qr_slug=secrets.token_hex(24))
        order = CafeOrder(table=table,ordered_by_user_id=actor_id,is_delivery=True,
            payment_type='Swiggy',payment_reference=external_id,status='open')
        link = SwiggyOrder(external_id=external_id,order=order,stage=stage,revision=revision)
        db.session.add(link)
        db.session.flush()
    order = link.order
    if order.status!='open':
        raise ValueError('Order already closed')
    old = {(x.menu_item_id,x.size_label or ''):x for x in order.order_items if x.approval_status=='approved'}
    changes = []
    if stage=='cancelled':
        mapped = {}
    for key in dict.fromkeys([*old,*mapped]):
        prior = old.get(key)
        previous = prior.quantity if prior else 0
        item,qty,price = mapped[key] if key in mapped else (prior.menu_item,0,0)
        if previous != qty and _include_in_kot(item):
            changes.append(dict(name=item.name,size=key[1],parcel=True,previous=previous,current=qty,
                quantity=qty,delta=qty-previous,cancelled=not qty,hindi_name=item.hindi_name or ''))
        if not qty:
            prior.approval_status='rejected'
        elif not prior or previous!=qty or money(prior.unit_price)!=price:
            if prior:
                prior.approval_status='rejected'
            db.session.add(CafeOrderItem(order=order,menu_item=item,size_label=key[1],quantity=qty,
                unit_price=float(price),approval_status='approved',is_parcel=True))
    order.total_amount=float(sum((qty*price for _,qty,price in mapped.values()), Decimal(0)))
    if stage=='delivered':
        order.status,order.paid_at,order.settlement_group_id='paid',completed_at,secrets.token_hex(16)
    elif stage=='cancelled':
        order.status='cancelled'
    link.stage,link.revision=stage,revision
    db.session.add(SwiggyEvent(external_id=external_id,revision=revision,stage=stage,
        snapshot=json.dumps(lines,default=str)))
    if changes:
        station=db.session.get(KotPrintStation,1)
        if not station or not station.enabled or not station.printer:
            raise ValueError('Configure the kitchen station before accepting kitchen orders')
        seq=CafeKitchenTicket.query.filter_by(order_id=order.id).count()+1
        label='NEW ORDER' if seq==1 else ('MODIFIED' if any(_include_in_kot(i) for i,_,_ in mapped.values()) else 'CANCELLED')
        now=datetime.utcnow()
        payload=dict(table='Swiggy',order_id=external_id,reference=external_id,
            print_label=label,kind=label,protocol=3,sequence=seq,print_time=_format_ist(order.created_at,'%I:%M:%S %p'),
            approved_at=_format_ist(now,'%d %b %Y, %I:%M %p'),hindi_enabled=station.hindi_enabled,
            items=changes,table_items=changes,reason='',reason_hindi='')
        ticket=CafeKitchenTicket(order_id=order.id,token=secrets.token_urlsafe(32),contents_json=json.dumps(payload))
        db.session.add(ticket)
        db.session.flush()
        db.session.add(KotPrintJob(ticket_id=ticket.id,station_id=station.id))
    db.session.flush()
    return link

def register_preview(app):
    import click
    from .models import User
    from .kot_printing import lock

    @app.cli.command('swiggy-preview')
    @click.argument('snapshot', type=click.File('r',encoding='utf-8-sig'))
    def preview(snapshot):
        """Simulate mapped events in a rolled-back transaction without printing."""
        events=json.load(snapshot)
        lock()
        try:
            actor=User.query.filter_by(active=True,role='admin').first()
            if not actor:
                raise click.ClickException('An active admin is needed in the test database.')
            for event in events:
                if event.get('completed_at'):
                    event['completed_at']=datetime.fromisoformat(event['completed_at'])
                link=ingest(actor_id=actor.id,**event)
                click.echo(f'{link.external_id} {link.stage} INR {link.order.total_amount:.2f}')
                for ticket in CafeKitchenTicket.query.filter_by(order_id=link.order_id).all():
                    data=json.loads(ticket.contents_json)
                    click.echo(f"{data['table']} {data['print_label']} {data['table_items']}")
        finally:
            db.session.rollback()

class SwiggyBill(db.Model):
    order_id = db.Column(db.Integer, db.ForeignKey('cafe_order.id'), primary_key=True)
    details = db.Column(db.Text, nullable=False)


def import_visible():
    from flask import request, current_app, jsonify
    from .kot_printing import lock
    from .models import User
    from .cafe import _STATS_CACHE
    key = current_app.config.get('SWIGGY_LOCAL_KEY')
    if (not key or request.remote_addr != '127.0.0.1' or
            not secrets.compare_digest(request.headers.get('Authorization','').encode(), ('Bearer '+key).encode())):
        return jsonify(message='Local pairing required'),403
    if not request.content_length or request.content_length > 64000:
        return jsonify(message='Invalid order size'),400
    data = request.get_json(silent=True)
    lock()
    try:
        actor = db.session.get(User,current_app.config['SWIGGY_LOCAL_ACTOR'])
        if not actor or not actor.active or not actor.has_role('admin'):
            raise ValueError('Invalid test operator')
        ref, stage = data['external_id'],data['stage']
        if not re.fullmatch(r'[0-9]{8,24}',ref):
            raise ValueError('Invalid order number')
        link = db.session.get(SwiggyOrder,ref)
        if not link and stage not in ('accepted','preparing'):
            raise ValueError('History only. No accepted order on file.')
        if link and link.stage in ('cancelled','delivered'):
            return jsonify(message='Already closed. No changes.')
        if stage == 'cancelled':
            lines=[]
            bill={}
        else:
            bill={k:money(data['bill'][k]) for k in ('subtotal','packing','service','discount','restaurant_tax','platform_tax','total','collect')}
            if bill['collect']:
                raise ValueError('Cash collection requires manual review')
            if bill['subtotal']+bill['packing']+bill['service']-bill['discount']+bill['restaurant_tax']+bill['platform_tax']!=bill['total']:
                raise ValueError('Bill does not balance')
            menu={}
            for item in MenuItem.query.filter_by(is_deleted=False):
                menu.setdefault(' '.join(item.name.casefold().split()),[]).append(item.id)
            lines=[]
            for line in data['lines']:
                name=' '.join(line['name'].casefold().split())
                ids=menu.get(name,[])
                if len(ids)!=1:
                    raise ValueError('Needs menu mapping: '+name[:100])
                qty=line['quantity']
                if type(qty)!=int or not 1<=qty<=999:
                    raise ValueError('Invalid quantity')
                lines.append(dict(item_id=ids[0],quantity=qty,unit_price=money(money(line['amount'])/qty)))
            if sum(x['quantity']*x['unit_price'] for x in lines)!=bill['subtotal']:
                raise ValueError('Check item quantities and subtotal')
        revision=link.revision+1 if link else 1
        if link and link.stage==stage:
            prior=SwiggyEvent.query.filter_by(external_id=ref,revision=link.revision).one()
            oldbill=db.session.get(SwiggyBill,link.order_id)
            if json.loads(prior.snapshot)==json.loads(json.dumps(lines,default=str)) and oldbill and json.loads(oldbill.details)=={k:str(v) for k,v in bill.items()}:
                return jsonify(message='Already synced')
        if not link and stage=='preparing':
            ingest(ref,revision,'accepted',lines,actor.id)
            revision+=1
        link=ingest(ref,revision,stage,lines,actor.id,datetime.utcnow())
        if bill:
            order=link.order
            order.packaging_charge=float(bill['packing'])
            order.service_tax_amount=float(bill['service'])
            order.gst_amount=float(bill['restaurant_tax']+bill['platform_tax'])
            order.total_amount=float(bill['total'])
            db.session.merge(SwiggyBill(order_id=order.id,details=json.dumps(bill,default=str)))
        db.session.commit()
        _STATS_CACHE.clear()
        return jsonify(message='Synced to local test server')
    except (KeyError,TypeError,ValueError,AttributeError,ArithmeticError) as exc:
        db.session.rollback()
        return jsonify(message=str(exc) if isinstance(exc,ValueError) else 'Expand Show breakup and verify the order'),422
