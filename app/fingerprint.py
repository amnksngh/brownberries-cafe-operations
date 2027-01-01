"""Clock events are supporting evidence only. No biometric data belongs here."""
import hashlib
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, g, render_template, request
from .auth_helpers import login_required
from .extensions import db
from .models import User, StaffProfile
from .staff_operations import StaffDischarge, authorized, check_token, token

bp = Blueprint('fingerprint', __name__, url_prefix='/cafe/staff/fingerprint')


class Registration(db.Model):
    __tablename__ = 'fingerprint_registration'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    pending = db.Column(db.String(64), unique=True)
    expires = db.Column(db.DateTime)
    credential = db.Column(db.String(64), unique=True)
    enrolled = db.Column(db.DateTime)
    issuer = db.Column(db.Integer, db.ForeignKey('user.id'))


class Event(db.Model):
    __tablename__ = 'fingerprint_event'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    action = db.Column(db.String(16), nullable=False)
    at = db.Column(db.DateTime, nullable=False, index=True)
    actor = db.Column(db.Integer, db.ForeignKey('user.id'))


def now():
    return datetime.now(ZoneInfo('Asia/Kolkata')).replace(tzinfo=None)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def eligible(uid):
    profile = StaffProfile.query.filter_by(user_id=uid, archived=False).first()
    exit_record = db.session.get(StaffDischarge, uid)
    return (profile and profile.user.active and
            (not profile.joining_date or profile.joining_date <= now().date()) and
            (not exit_record or (not exit_record.completed and exit_record.last_working_day >= now().date())))


def lock():
    if db.engine.dialect.name == 'sqlite':
        db.session.execute(db.text('BEGIN IMMEDIATE'))


@bp.after_request
def private(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('', methods=['GET','POST'])
@login_required
def register():
    authorized(admin=request.method == 'POST')
    code = name = None
    if request.method == 'POST':
        check_token()
        actor = g.current_user.id
        db.session.rollback()
        lock()
        uid = request.form.get('user_id', type=int)
        if not uid or not StaffProfile.query.filter_by(user_id=uid).first():
            abort(404)
        reg = db.session.get(Registration, uid) or Registration(user_id=uid)
        action = request.form.get('action')
        if action == 'issue' and eligible(uid) and request.form.get('consent') == 'yes':
            code = secrets.token_hex(8).upper()
            name = db.session.get(User, uid).full_name
            reg.pending, reg.expires, reg.issuer = digest(code), now()+timedelta(minutes=10), actor
        elif action == 'revoke':
            reg.pending = reg.credential = reg.expires = reg.enrolled = None
        else:
            abort(400)
        db.session.add_all([reg, Event(user_id=uid, action=action, at=now(), actor=actor)])
        db.session.commit()
    return render_template('cafe/fingerprint.html', csrf=token(), code=code, name=name,
        pending_uid=uid if code else None,
        admin=g.current_user.has_any_role('admin'),
        users=User.query.join(StaffProfile).order_by(User.full_name).all(),
        regs={r.user_id:r for r in Registration.query.all()}, eligible=eligible,
        events=db.session.query(Event, User.full_name).join(User, User.id==Event.user_id)
                  .order_by(Event.id.desc()).limit(100).all())


@bp.get('/registrations')
@login_required
def registrations():
    authorized()
    stamp = now()
    return {'staff': {str(uid): {'registered': enrolled.strftime('%d %b %Y, %I:%M %p IST') if enrolled else None,
                                'pending': bool(expires and expires > stamp)}
                      for uid, enrolled, expires in db.session.query(
                          Registration.user_id, Registration.enrolled, Registration.expires)}}


@bp.post('/station/<action>')
def station(action):
    if action not in ('identify','enroll','in','out','auto','status') or not request.is_json or request.get_json() != {}:
        abort(400)
    auth = request.headers.get('Authorization','')
    if not auth.startswith('Bearer ') or not 16 <= len(auth[7:]) <= 100:
        abort(403)
    pairing = action in ('identify','enroll')
    field = Registration.pending if pairing else Registration.credential
    lock()
    reg = Registration.query.filter(field == digest(auth[7:])).with_for_update().first()
    stamp = now()
    if action == 'status':
        return dict(uid=reg.user_id if reg else 0)
    if not reg or not eligible(reg.user_id):
        abort(403)
    uid = reg.user_id
    name = db.session.get(User,uid).full_name
    key = None
    if pairing:
        issuer = db.session.get(User,reg.issuer)
        if stamp >= reg.expires or not issuer.active or not issuer.has_any_role('admin'):
            abort(403)
        if action == 'identify':
            return dict(name=name, uid=uid)
        key = secrets.token_urlsafe(32)
        reg.credential, reg.enrolled = digest(key), stamp
        reg.pending = reg.expires = None
    else:
        last = Event.query.filter(Event.user_id==uid, Event.action.in_(['in','out'])).order_by(Event.id.desc()).first()
        from .fingerprint_register import record, remind, missing
        times = record(uid,stamp.date())['times']
        expected = 'out' if len(times)%2 else 'in'
        if action=='auto':
            action=expected
        prior = datetime.fromisoformat(f'{stamp.date()}T{times[-1]}') if times else None
        if action != expected or any(t and stamp-t<timedelta(seconds=20) for t in (prior,last.at if last else None)):
            return dict(error='Check the last punch or wait 20 seconds.'), 409
        if last and last.at.date()<stamp.date() and len(record(uid,last.at.date())['times'])%2:
            remind(uid,last.at.date(),'check-out')
        if not times:
            remind(uid,stamp.date(),missing(db.session.get(User,uid).staff_profile,reg,stamp.date(),times,stamp))
    db.session.add(Event(user_id=uid, action=action, at=stamp, actor=reg.issuer if pairing else None))
    db.session.commit()
    return dict(uid=uid, name=name, key=key, action=action, time=stamp.strftime('%d %b %Y %I:%M:%S %p IST'))
