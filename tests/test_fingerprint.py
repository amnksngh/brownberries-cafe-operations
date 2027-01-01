import re
from datetime import timedelta
from unittest.mock import patch
from tests import test_staff_operations as base
from app.fingerprint import now, Event
from app.extensions import db
from app.models import User, StaffAttendance


class FingerprintTests(base.unittest.TestCase):
    setUp = base.StaffOperationsTests.setUp
    tearDown = base.StaffOperationsTests.tearDown
    login = base.StaffOperationsTests.login
    path = '/cafe/staff/fingerprint'

    def station(self, action, key):
        return self.client.post(self.path+'/station/'+action, json={}, headers={'Authorization':'Bearer '+key})

    def issue(self):
        return self.client.post(self.path, data=dict(csrf_token='test', action='issue',
            user_id=self.staff, consent='yes'))

    def test_auto_direction(self):
        pin = re.search(r'<code[^>]*>([A-F0-9]{16})</code>', self.issue().text)[1]
        key = self.station('enroll',pin).json['key']
        start = now().replace(hour=9, minute=0)
        for seconds, expected in [(0,'in'),(1,None),(19,None),(30,'out'),(60,'in'),(86400,'in')]:
            with patch('app.fingerprint.now',return_value=start+timedelta(seconds=seconds)):
                response=self.station('auto',key)
                if expected:
                    self.assertEqual(response.json['action'],expected)
                else:
                    self.assertEqual(response.status_code,409)
        with self.app.app_context():
            self.assertEqual([e.action for e in Event.query.order_by(Event.id)],['issue','enroll','in','out','in','in'])
        self.client.post(self.path,data=dict(action='revoke',user_id=self.staff,csrf_token='test'))
        self.assertEqual(self.station('auto',key).status_code,403)

    def test_missing_punch_reminders_once(self):
        from app.models import StaffNotification, StaffProfile
        from datetime import time
        pin = re.search(r'<code[^>]*>([A-F0-9]{16})</code>',self.issue().text)[1]
        key = self.station('enroll',pin).json['key']
        with self.app.app_context():
            profile = StaffProfile.query.filter_by(user_id=self.staff).one()
            profile.shift_start_time=time(9)
            profile.shift_end_time=time(18)
            db.session.commit()
        day=now().replace(hour=9,minute=0,second=0)+timedelta(days=1)
        self.login(self.staff)
        for minutes, expected in [(29,0),(31,1),(32,1),(60,1),(571,2),(580,2)]:
            stamp=day+timedelta(minutes=minutes)
            with patch('app.fingerprint.now',return_value=stamp), patch('app.fingerprint_register.now',return_value=stamp):
                if minutes==60:
                    self.assertEqual(self.station('auto',key).json['action'],'in')
                self.assertEqual(self.client.get(self.path+'/daily').status_code,200)
                with self.app.app_context():
                    self.assertEqual(StaffNotification.query.filter_by(category='fingerprint').count(),expected)

    def test_correction_and_warning(self):
        from app.models import StaffNotification
        pin = re.search(r'<code[^>]*>([A-F0-9]{16})</code>', self.issue().text)[1]
        key = self.station('enroll',pin).json['key']
        start = now().replace(hour=8,minute=0,second=0) + timedelta(days=1)
        with patch('app.fingerprint.now',return_value=start):
            self.assertEqual(self.station('auto',key).json['action'],'in')
        with patch('app.fingerprint_register.now',return_value=start+timedelta(hours=6)):
            page=self.client.get(self.path+'/daily')
            self.assertIn('08:00:00',page.text)
            fields=dict(user_id=self.staff,day=str(start.date()),csrf_token='test',
                        reason='Forgot to scan on leaving',time=['08:00','12:00'],
                        revision=re.search(r'name="revision" value="([^"]+)"',page.text)[1])
            self.login(self.staff)
            self.assertEqual(self.client.post(self.path+'/correct',data=fields).status_code,403)
            self.login(self.manager)
            self.assertEqual(self.client.post(self.path+'/correct',data=dict(fields,time=['','12:00'])).status_code,400)
            self.assertEqual(self.client.post(self.path+'/correct',data=fields).status_code,302)
            self.assertEqual(self.client.post(self.path+'/correct',data=fields).status_code,409)
            self.login(self.staff)
            page=self.client.get(self.path+'/daily')
            self.assertIn('Fingerprint test warning',page.text)
            self.assertNotIn('Save correction',page.text)
            self.assertIn('12:00:00',page.text)
            with self.app.app_context():
                self.assertEqual(StaffNotification.query.filter_by(category='fingerprint').count(),1)
                self.assertEqual(StaffAttendance.query.filter_by(user_id=self.staff).count(),0)
                self.assertEqual(Event.query.filter_by(action='out').count(),0)
        with patch('app.fingerprint.now',return_value=start+timedelta(hours=7)):
            self.assertEqual(self.station('auto',key).json['action'],'in')

    def test_workflow(self):
        # This scenario represents a single IST workday, even on evening deployments.
        start = now().replace(hour=9, minute=0, second=0, microsecond=0)
        clock = patch('app.fingerprint.now', return_value=start)
        clock.start()
        self.addCleanup(clock.stop)
        self.login(self.manager)
        self.assertEqual(self.issue().status_code,403)
        self.login(self.admin)
        page = self.issue()
        self.assertEqual(page.status_code,200)
        pin = re.search(r'<code[^>]*>([A-F0-9]{16})</code>',page.text)[1]
        self.assertEqual(self.station('identify', pin).json['uid'],self.staff)
        with patch('app.fingerprint.now',return_value=start+timedelta(minutes=11)):
            self.assertEqual(self.station('enroll',pin).status_code,403)
        key = self.station('enroll',pin).json['key']
        status = self.client.get(self.path+'/registrations').json['staff'][str(self.staff)]
        self.assertTrue(status['registered'])
        self.assertFalse(status['pending'])
        self.assertIn('✓ Registered', self.client.get(self.path).text)
        self.assertIn('✓ Registered', self.client.get('/cafe/staff?section=active_staff').text)
        self.assertEqual(self.station('enroll',pin).status_code,403)
        self.assertEqual(self.station('out',key).status_code,409)
        self.assertEqual(self.station('in',key).status_code,200)
        self.assertEqual(self.station('in',key).status_code,409)
        self.assertEqual(self.station('out',key).status_code,409)
        with patch('app.fingerprint.now',return_value=start+timedelta(hours=8)):
            self.assertEqual(self.station('out',key).status_code,200)
        grid=self.client.get('/cafe/staff/attendance-grid',query_string=dict(user_id=self.staff,month=now().strftime('%Y-%m')))
        self.assertNotIn('Fingerprint register · IST', grid.text)
        with self.app.app_context():
            self.assertEqual(StaffAttendance.query.filter_by(user_id=self.staff).count(),0)
            self.assertEqual(Event.query.filter_by(user_id=self.staff).count(),4)
            db.session.get(User,self.staff).active=False
            db.session.commit()
        self.assertEqual(self.station('in',key).status_code,403)
        self.assertEqual(self.client.post(self.path,data=dict(action='revoke',user_id=self.staff,csrf_token='test')).status_code,200)
        with self.app.app_context():
            db.session.get(User,self.staff).active=True
            db.session.commit()
        self.assertEqual(self.station('in',key).status_code,403)
