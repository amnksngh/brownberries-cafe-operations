"""Isolated test register. Never write attendance, leave or payroll tables."""
from datetime import date, datetime, timedelta
from flask import abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError
from .extensions import db
from .models import User, StaffProfile, StaffNotification
from .auth_helpers import login_required
from .staff_operations import authorized, token, check_token
from .fingerprint import bp, Event, Registration, now, lock


class Correction(db.Model):
    __tablename__ = 'fingerprint_correction'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False)
    through = db.Column(db.Integer, nullable=False)
    times = db.Column(db.JSON, nullable=False)
    reason = db.Column(db.String(250), nullable=False)
    actor = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    at = db.Column(db.DateTime, nullable=False)


class Reminder(db.Model):
    __tablename__ = 'fingerprint_reminder'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    day = db.Column(db.Date, primary_key=True)
    kind = db.Column(db.String(16), primary_key=True)


def record(uid, day):
    start = datetime.combine(day, datetime.min.time())
    scans = Event.query.filter(Event.user_id==uid, Event.action.in_(['in','out']),
        Event.at>=start, Event.at<start+timedelta(days=1)).order_by(Event.id).all()
    edits = Correction.query.filter_by(user_id=uid, day=day).order_by(Correction.id.desc()).all()
    edit = edits[0] if edits else None
    times = list(edit.times) if edit else []
    times.extend(e.at.strftime('%H:%M:%S') for e in scans if not edit or e.id>edit.through)
    through = scans[-1].id if scans else 0
    return dict(times=times, scans=scans, edits=edits, through=through,
                revision=f'{through}-{edit.id if edit else 0}')


def missing(profile, reg, day, times, stamp):
    if not reg or not reg.enrolled or day < reg.enrolled.date() or day > stamp.date():
        return None
    start, end = profile.shift_start_time, profile.shift_end_time
    grace = timedelta(minutes=30)
    if len(times)%2:
        if day < stamp.date() or (end and (not start or end>start) and stamp >= datetime.combine(day,end)+grace):
            return 'check-out'
    elif not times and start and day == stamp.date():
        scheduled = datetime.combine(day,start)
        if reg.enrolled <= scheduled and stamp >= scheduled+grace:
            return 'check-in'
    return None


def remind(uid, day, kind):
    if not kind or db.session.get(Reminder,(uid,day,kind)):
        return False
    try:
        with db.session.begin_nested():
            db.session.add(Reminder(user_id=uid,day=day,kind=kind))
            db.session.flush()
            db.session.add(StaffNotification(user_id=uid,category='fingerprint',
                message=f'Fingerprint test warning · {day}: no {kind} recorded. If you worked, contact a manager to correct your times. No payroll impact.'))
        return True
    except IntegrityError:
        return False


def staff_alerts():
    if request.method!='GET' or request.endpoint not in ('main.profile','main.dashboard','fingerprint.daily'):
        return
    user = getattr(g,'current_user',None)
    if not user:
        return
    reg = db.session.get(Registration,user.id)
    if not reg or not reg.credential or not user.staff_profile:
        return
    stamp = now()
    changed = False
    for day in (stamp.date()-timedelta(days=1), stamp.date()):
        times = record(user.id,day)['times']
        kind = missing(user.staff_profile,reg,day,times,stamp)
        changed |= remind(user.id,day,kind)
    if changed:
        db.session.commit()
    g.fingerprint_notices = StaffNotification.query.filter_by(user_id=user.id,
        category='fingerprint',read_at=None).order_by(StaffNotification.id.desc()).limit(10).all()


@bp.get('/daily')
@login_required
def daily():
    stamp = now()
    try:
        day = date.fromisoformat(request.args.get('day',stamp.date().isoformat()))
    except ValueError:
        abort(400)
    if day>stamp.date() or day.year<2000:
        abort(400)
    manage = g.current_user.has_any_role('admin','manager')
    people = StaffProfile.query.join(User).join(Registration,Registration.user_id==User.id)
    if not manage:
        people = people.filter(User.id==g.current_user.id)
    rows = []
    changed = False
    for profile in people.order_by(User.full_name):
        uid = profile.user_id
        reg = db.session.get(Registration,uid)
        row = record(uid,day)
        if not row['times'] and not row['edits'] and (not reg.enrolled or reg.enrolled.date()>day):
            continue
        kind = missing(profile,reg,day,row['times'],stamp)
        if profile.user.active and not profile.archived:
            changed |= remind(uid,day,kind)
        rows.append(dict(row,person=profile.user,warning=kind))
    if changed:
        db.session.commit()
    return render_template('cafe/fingerprint_daily.html', rows=rows, day=day, today=stamp.date(),
                           manage=manage, csrf=token(), previous=day-timedelta(days=1))


@bp.post('/correct')
@login_required
def correct():
    authorized()
    check_token()
    actor = g.current_user.id
    uid = request.form.get('user_id',type=int)
    reason = request.form.get('reason','').strip()
    stamp = now()
    try:
        day = date.fromisoformat(request.form['day'])
        raw = request.form.getlist('time')
        while raw and not raw[-1]:
            raw.pop()
        entries = [datetime.combine(day,datetime.strptime(x,'%H:%M:%S' if len(x)>5 else '%H:%M').time())
                   for x in raw]
    except (ValueError,KeyError):
        abort(400,'Invalid date or time.')
    if not uid or not reason or len(reason)>250 or not entries or len(entries)>48 or day>stamp.date():
        abort(400,'Provide the actual punch times and a reason.')
    if entries!=sorted(set(entries)) or entries[-1]>stamp or (day<stamp.date() and len(entries)%2):
        abort(400,'Use increasing times, no future punches and complete pairs for past days.')
    db.session.rollback()
    lock()
    reg = Registration.query.filter_by(user_id=uid).with_for_update().first()
    row = record(uid,day)
    if not reg or (not row['scans'] and (not reg.enrolled or reg.enrolled.date()>day)):
        abort(400,'No registration on that date.')
    if row['revision']!=request.form.get('revision'):
        abort(409,'Register changed. Reload and review the new times.')
    times = [v.strftime('%H:%M:%S') for v in entries]
    if times==row['times']:
        abort(400,'No changes to save.')
    db.session.add(Correction(user_id=uid,day=day,through=row['through'],times=times,
                              actor=actor,reason=reason,at=stamp))
    db.session.add(StaffNotification(user_id=uid,category='fingerprint',
        message=f'Fingerprint test warning · {day}: {g.current_user.full_name} corrected your punches to {", ".join(times)} IST. Please remember to scan on arrival and departure.'))
    db.session.commit()
    flash('Fingerprint register corrected. Employee notified. Payroll unchanged.','success')
    return redirect(url_for('.daily',day=day.isoformat()))


@bp.post('/acknowledge')
@login_required
def acknowledge():
    check_token()
    StaffNotification.query.filter_by(user_id=g.current_user.id,category='fingerprint',read_at=None).update({'read_at':now()})
    db.session.commit()
    return redirect(url_for('.daily'))
