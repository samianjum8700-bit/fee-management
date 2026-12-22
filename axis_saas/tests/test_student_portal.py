import json
from types import SimpleNamespace
from unittest.mock import patch
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tenants.utils import schema_context

from axis_saas.models import (
    SchoolClass,
    SchoolClient,
    Student,
    StudentBiometricCredential,
    StudentCredential,
    StudentAttendance,
)


@override_settings(CACHES={
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'student-portal-tests',
    },
})
class StudentPortalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tenant = SchoolClient.objects.create(
            schema_name='studentportal-test',
            name='Student Portal Test School',
            admin_username='admin',
            admin_password='Admin@123',
            enabled_features={
                'desktop': ['students', 'attendance_management'],
                'mobile': ['students'],
                'staff_portal': [],
            },
        )
        with schema_context(self.tenant.schema_name):
            school_class = SchoolClass.objects.create(name='Grade 5', section='A')
            self.student = Student.objects.create(
                name='Ayesha Khan',
                father_name='Naseer Khan',
                father_cnic='35202-1234567-8',
                parent_mobile='03001234567',
                grade='Grade 5',
                section='A',
                school_class=school_class,
            )

    def get_student_credential(self):
        return StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )

    def login_student(self, disable_biometrics=True):
        if disable_biometrics:
            with schema_context(self.tenant.schema_name):
                self.student.biometric_login_enabled = False
                self.student.save(update_fields=['biometric_login_enabled'])
        credential = self.get_student_credential()
        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        })
        self.assertEqual(response.status_code, 302)
        return credential

    def authenticate_school_admin(self):
        session = self.client.session
        session['school_admin_authenticated'] = True
        session['school_admin_schema'] = self.tenant.schema_name
        session['school_admin_username'] = 'admin'
        session.save()

    def test_student_credentials_are_generated_and_login_works(self):
        credential = StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        self.assertTrue(credential.username.startswith('ayesha.khan'))
        self.assertTrue(credential.check_password(credential.raw_password or credential.visible_password))
        self.assertNotEqual(credential.password, credential.visible_password)

        response = self.client.post(
            '/portal/student/login/',
            {'username': credential.username, 'password': credential.visible_password},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get('student_id'), self.student.id)
        self.assertEqual(self.client.session.get('student_schema_name'), self.tenant.schema_name)
        self.assertContains(response, 'Ayesha Khan')
        self.assertEqual(
            response.redirect_chain[-1][0],
            '/portal/student/biometric/setup/',
        )

    def test_biometric_blocks_password_login_until_verified(self):
        credential = StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='student-device',
            public_key='student-key',
        )
        response = self.client.post(
            '/portal/student/login/',
            {'username': credential.username, 'password': credential.visible_password},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Biometric verification is required')
        self.assertIsNone(self.client.session.get('student_id'))

    def test_biometric_status_endpoint_requires_student_session(self):
        response = self.client.get('/portal/student/biometric/status/')
        self.assertEqual(response.status_code, 401)

    def test_existing_students_feature_enables_student_portal_and_biometric_prepare(self):
        credential = StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        response = self.client.post(
            '/portal/student/biometric/prepare-login/',
            data='{"username": "%s", "password": "%s"}' % (
                credential.username,
                credential.visible_password,
            ),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['biometric_enabled'])

    def test_student_profile_contains_admin_username_password_and_biometric_controls(self):
        self.authenticate_school_admin()

        response = self.client.get(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/'
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Student Portal Access')
        self.assertContains(response, 'Username')
        self.assertContains(response, 'Password')

    def test_admin_can_disable_and_reset_student_portal_access(self):
        credential = self.get_student_credential()
        self.authenticate_school_admin()

        toggle = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/toggle-biometric/',
            {'enabled': 'false'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(toggle.status_code, 200)
        self.assertFalse(toggle.json()['enabled'])
        with schema_context(self.tenant.schema_name):
            self.student.refresh_from_db()
        self.assertFalse(self.student.biometric_login_enabled)

        reset = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/reset-password/',
            {'new_password': 'StrongPass123!', 'confirm_password': 'StrongPass123!'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(reset.status_code, 200)
        self.assertTrue(reset.json()['success'])
        credential.refresh_from_db()
        self.assertTrue(credential.check_password('StrongPass123!'))

    def test_disabled_biometric_bypasses_setup_and_redirects_dashboard(self):
        credential = StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        with schema_context(self.tenant.schema_name):
            self.student.biometric_login_enabled = False
            self.student.save(update_fields=['biometric_login_enabled'])
        StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='disabled-device',
            public_key='device-key',
        )

        response = self.client.post(
            '/portal/student/login/',
            {'username': credential.username, 'password': credential.visible_password},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], '/portal/student/dashboard/')
        self.assertEqual(self.client.session.get('student_id'), self.student.id)

    def test_student_attendance_page_shows_monthly_overview_and_details(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        with schema_context(self.tenant.schema_name):
            StudentAttendance.objects.create(
                student=self.student,
                school_class=self.student.school_class,
                date=today,
                status='present',
                source='teacher',
            )
            StudentAttendance.objects.create(
                student=self.student,
                school_class=self.student.school_class,
                date=today,
                period_order=1,
                status='absent',
                source='teacher',
            )
            StudentAttendance.objects.create(
                student=self.student,
                school_class=self.student.school_class,
                date=yesterday,
                period_order=1,
                status='late',
                source='teacher',
                remarks='Arrived after the bell',
            )

        self.login_student()
        response = self.client.get('/portal/student/attendance/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Attendance overview')
        self.assertContains(response, 'Full-day attendance')
        self.assertContains(response, 'Arrived after the bell')
        self.assertEqual(response.context['attendance_present'], 1)
        self.assertEqual(response.context['attendance_absent'], 0)
        self.assertEqual(response.context['attendance_late'], 1)
        self.assertEqual(response.context['attendance_rate'], 100)

    def test_attendance_api_only_returns_authenticated_students_records(self):
        today = timezone.localdate()
        with schema_context(self.tenant.schema_name):
            other_student = Student.objects.create(
                name='Other Student',
                father_name='Other Parent',
                father_cnic='35202-7654321-8',
                parent_mobile='03007654321',
                grade='Grade 5',
                section='A',
                school_class=self.student.school_class,
            )
            StudentAttendance.objects.create(
                student=self.student,
                school_class=self.student.school_class,
                date=today,
                status='present',
            )
            StudentAttendance.objects.create(
                student=other_student,
                school_class=self.student.school_class,
                date=today,
                status='absent',
            )
        self.login_student()

        response = self.client.get(
            '/portal/student/api/attendance/',
            {'month': today.strftime('%Y-%m')},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['student']['id'], self.student.id)
        self.assertEqual(response.json()['summary']['present'], 1)
        self.assertEqual(len(response.json()['days']), 1)
        self.assertEqual(len(response.json()['days'][0]['records']), 1)
        self.assertEqual(response.json()['days'][0]['records'][0]['status'], 'present')

    def test_attendance_routes_and_navigation_are_hidden_when_school_disables_attendance(self):
        self.tenant.enabled_features = {
            'desktop': ['students'],
            'mobile': ['students'],
            'staff_portal': [],
        }
        self.tenant.save(update_fields=['enabled_features'])
        self.login_student()

        dashboard = self.client.get('/portal/student/dashboard/')

        self.assertEqual(dashboard.status_code, 200)
        self.assertNotContains(dashboard, 'Attendance')
        self.assertEqual(self.client.get('/portal/student/attendance/').status_code, 404)
        self.assertEqual(self.client.get('/portal/student/api/attendance/').status_code, 404)

    def test_student_credential_is_strong_hashed_and_stable_on_profile_updates(self):
        credential = self.get_student_credential()
        password = credential.visible_password
        self.assertEqual(len(password), 14)
        self.assertTrue(any(char.isupper() for char in password))
        self.assertTrue(any(char.islower() for char in password))
        self.assertTrue(any(char.isdigit() for char in password))
        self.assertTrue(any(char in '!@#$%^&*' for char in password))
        self.assertNotEqual(credential.password, password)

        with schema_context(self.tenant.schema_name):
            self.student.father_name = 'Updated Guardian'
            self.student.save(update_fields=['father_name'])

        credential.refresh_from_db()
        self.assertEqual(credential.visible_password, password)
        self.assertTrue(credential.check_password(password))

    def test_student_routes_require_a_valid_student_session_and_logout_revokes_token(self):
        for path in (
            '/portal/student/dashboard/',
            '/portal/student/attendance/',
            '/portal/student/profile/',
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/portal/student/login/', response.url)

        self.login_student(disable_biometrics=False)
        cache_key = f'student_session_token:{self.tenant.schema_name}:{self.student.id}'
        token = cache.get(cache_key)
        self.assertTrue(token)

        response = self.client.get('/portal/student/logout/')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(cache.get(cache_key), 'logged_out')
        self.assertIsNone(self.client.session.get('student_id'))

    def test_revoked_student_session_is_rejected_on_protected_page(self):
        self.login_student(disable_biometrics=False)
        cache.set(
            f'student_session_token:{self.tenant.schema_name}:{self.student.id}',
            'logged_out',
            1800,
        )

        response = self.client.get('/portal/student/dashboard/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/portal/student/login/', response.url)
        self.assertIsNone(self.client.session.get('student_id'))

    def test_portal_suspension_invalidates_an_existing_student_session(self):
        self.login_student()
        self.tenant.enabled_features = {}
        self.tenant.save(update_fields=['enabled_features'])

        response = self.client.get('/portal/student/dashboard/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/portal/student/login/', response.url)
        self.assertIsNone(self.client.session.get('student_id'))

    def test_failed_password_attempts_lock_student_credential(self):
        credential = self.get_student_credential()

        for _ in range(5):
            response = self.client.post('/portal/student/login/', {
                'username': credential.username,
                'password': 'wrong-password',
            })
            self.assertEqual(response.status_code, 200)

        credential.refresh_from_db()
        self.assertEqual(credential.failed_attempts, 5)
        self.assertGreater(credential.locked_until, timezone.now())
        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.client.session.get('student_id'))

    def test_ip_login_rate_limit_blocks_requests_before_password_check(self):
        credential = self.get_student_credential()
        cache.set('student_login_127.0.0.1', 10, 60)

        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Too many failed login attempts')
        credential.refresh_from_db()
        self.assertEqual(credential.failed_attempts, 0)
        self.assertIsNone(self.client.session.get('student_id'))

    def test_inactive_student_credential_cannot_authenticate(self):
        credential = self.get_student_credential()
        credential.is_active = False
        credential.save(update_fields=['is_active'])

        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid username or password')
        self.assertIsNone(self.client.session.get('student_id'))

    def test_non_active_student_cannot_authenticate_with_valid_credentials(self):
        with schema_context(self.tenant.schema_name):
            self.student.status = 'suspended'
            self.student.save(update_fields=['status'])
        credential = self.get_student_credential()

        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'inactive or missing')
        self.assertIsNone(self.client.session.get('student_id'))

    def test_student_profile_shows_the_authenticated_students_own_details(self):
        self.login_student()

        response = self.client.get('/portal/student/profile/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ayesha Khan')
        self.assertContains(response, 'Naseer Khan')
        self.assertContains(response, '03001234567')

    def test_dashboard_renders_student_identity_and_attendance_preview(self):
        today = timezone.localdate()
        with schema_context(self.tenant.schema_name):
            StudentAttendance.objects.create(
                student=self.student,
                school_class=self.student.school_class,
                date=today,
                status='present',
            )
        self.login_student()

        response = self.client.get('/portal/student/dashboard/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ayesha Khan')
        self.assertContains(response, 'Attendance')
        self.assertEqual(
            response.context['attendance_context']['attendance_present'],
            1,
        )
        self.assertEqual(
            response.context['attendance_context']['attendance_rate'],
            100,
        )

    def test_biometric_setup_gate_is_skipped_when_admin_disables_biometrics(self):
        with schema_context(self.tenant.schema_name):
            self.student.biometric_login_enabled = False
            self.student.save(update_fields=['biometric_login_enabled'])

        credential = self.get_student_credential()
        response = self.client.post('/portal/student/login/', {
            'username': credential.username,
            'password': credential.visible_password,
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], '/portal/student/dashboard/')

    def test_password_reset_rejects_mismatch_and_weak_password(self):
        credential = self.get_student_credential()
        old_hash = credential.password
        self.authenticate_school_admin()

        mismatch = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/reset-password/',
            {'new_password': 'StrongPass123!', 'confirm_password': 'DifferentPass123!'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        weak = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/reset-password/',
            {'new_password': 'short', 'confirm_password': 'short'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(mismatch.status_code, 400)
        self.assertEqual(weak.status_code, 400)
        credential.refresh_from_db()
        self.assertEqual(credential.password, old_hash)

    def test_password_reset_revokes_student_session(self):
        credential = self.login_student()
        self.authenticate_school_admin()

        response = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/reset-password/',
            {'new_password': 'StrongPass123!', 'confirm_password': 'StrongPass123!'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            cache.get(f'student_session_token:{self.tenant.schema_name}:{self.student.id}'),
            'logged_out',
        )
        protected = self.client.get('/portal/student/dashboard/')
        self.assertEqual(protected.status_code, 302)

    def test_student_biometric_registration_and_status(self):
        self.login_student(disable_biometrics=False)
        with patch(
            'axis_saas.views.student_biometric.generate_registration_options',
            return_value=SimpleNamespace(challenge=b'registration-challenge'),
        ), patch(
            'axis_saas.views.student_biometric.options_to_json_dict',
            return_value={'challenge': 'registration-challenge'},
        ):
            options = self.client.post(
                '/portal/student/biometric/registration-options/'
            )

        self.assertEqual(options.status_code, 200)
        self.assertTrue(self.client.session.get('student_biometric_challenge'))
        payload = {
            'credential': {
                'id': 'ZGV2aWNlLTAx',
                'rawId': 'ZGV2aWNlLTAx',
                'response': {
                    'clientDataJSON': 'client-data',
                    'attestationObject': 'attestation',
                },
            },
        }
        with patch(
            'axis_saas.views.student_biometric.verify_registration_response',
            return_value=SimpleNamespace(
                credential_public_key=b'\x01\x02',
                sign_count=4,
            ),
        ):
            registered = self.client.post(
                '/portal/student/biometric/register/',
                data=json.dumps(payload),
                content_type='application/json',
            )

        self.assertEqual(registered.status_code, 200)
        self.assertTrue(registered.json()['enabled'])
        self.assertIsNone(self.client.session.get('student_biometric_challenge'))
        biometric = StudentBiometricCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        self.assertEqual(biometric.public_key_bytes, b'\x01\x02')
        self.assertEqual(biometric.sign_count, 4)
        status = self.client.get('/portal/student/biometric/status/')
        self.assertTrue(status.json()['enabled'])

    def test_student_biometric_registration_rejects_missing_id_and_disabled_login(self):
        self.login_student(disable_biometrics=False)
        invalid_json = self.client.post(
            '/portal/student/biometric/register/',
            data='{',
            content_type='application/json',
        )
        missing_id = self.client.post(
            '/portal/student/biometric/register/',
            data=json.dumps({'credential': {}}),
            content_type='application/json',
        )
        self.assertEqual(invalid_json.status_code, 400)
        self.assertEqual(missing_id.status_code, 400)

        with schema_context(self.tenant.schema_name):
            self.student.biometric_login_enabled = False
            self.student.save(update_fields=['biometric_login_enabled'])
        disabled = self.client.post(
            '/portal/student/biometric/registration-options/'
        )
        self.assertEqual(disabled.status_code, 403)

    def test_biometric_login_challenge_and_completion_authenticate_student(self):
        biometric = StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='ZGV2aWNlLTAx',
            public_key='AQID',
            sign_count=2,
        )
        credential = self.get_student_credential()
        with patch(
            'axis_saas.views.student_biometric.generate_authentication_options',
            return_value=SimpleNamespace(challenge=b'login-challenge'),
        ), patch(
            'axis_saas.views.student_biometric.options_to_json_dict',
            return_value={'challenge': 'login-challenge'},
        ):
            prepared = self.client.post(
                '/portal/student/biometric/prepare-login/',
                data=json.dumps({
                    'username': credential.username,
                    'password': credential.visible_password,
                }),
                content_type='application/json',
            )

        self.assertEqual(prepared.status_code, 200)
        self.assertTrue(prepared.json()['biometric_enabled'])
        self.assertEqual(
            self.client.session['student_pending_biometric_login']['credential_ids'],
            [biometric.credential_id],
        )
        assertion = {
            'assertion': {
                'id': biometric.credential_id,
                'rawId': biometric.credential_id,
                'response': {
                    'clientDataJSON': 'client-data',
                    'authenticatorData': 'authenticator-data',
                    'signature': 'signature',
                },
            },
        }
        with patch(
            'axis_saas.views.student_biometric.verify_authentication_response',
            return_value=SimpleNamespace(new_sign_count=3),
        ):
            completed = self.client.post(
                '/portal/student/biometric/complete-login/',
                data=json.dumps(assertion),
                content_type='application/json',
            )

        self.assertEqual(completed.status_code, 200)
        self.assertTrue(completed.json()['ok'])
        self.assertEqual(completed.json()['redirect'], '/portal/student/dashboard/')
        self.assertEqual(self.client.session.get('student_id'), self.student.id)
        self.assertIsNone(self.client.session.get('student_pending_biometric_login'))
        biometric.refresh_from_db()
        self.assertEqual(biometric.sign_count, 3)

    def test_biometric_login_rejects_unknown_device_and_no_pending_challenge(self):
        no_pending = self.client.post(
            '/portal/student/biometric/complete-login/',
            data='{}',
            content_type='application/json',
        )
        self.assertEqual(no_pending.status_code, 400)

        biometric = StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='ZGV2aWNlLTAx',
            public_key='AQID',
        )
        credential = self.get_student_credential()
        with patch(
            'axis_saas.views.student_biometric.generate_authentication_options',
            return_value=SimpleNamespace(challenge=b'login-challenge'),
        ), patch(
            'axis_saas.views.student_biometric.options_to_json_dict',
            return_value={'challenge': 'login-challenge'},
        ):
            self.client.post(
                '/portal/student/biometric/prepare-login/',
                data=json.dumps({
                    'username': credential.username,
                    'password': credential.visible_password,
                }),
                content_type='application/json',
            )

        malformed = self.client.post(
            '/portal/student/biometric/complete-login/',
            data='{',
            content_type='application/json',
        )
        self.assertEqual(malformed.status_code, 400)
        response = self.client.post(
            '/portal/student/biometric/complete-login/',
            data=json.dumps({'assertion': {'id': 'not-registered'}}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.client.session.get('student_pending_biometric_login'))
        biometric.refresh_from_db()
        self.assertEqual(biometric.sign_count, 0)

    def test_biometric_disable_only_affects_current_student_and_ends_session(self):
        self.login_student()
        with schema_context(self.tenant.schema_name):
            other_student = Student.objects.create(
                name='Other Student',
                father_name='Other Parent',
                father_cnic='35202-7654321-8',
                parent_mobile='03007654321',
                grade='Grade 5',
                section='A',
                school_class=self.student.school_class,
            )
        current = StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='Y3VycmVudC1kZXZpY2U=',
            public_key='AQID',
        )
        other = StudentBiometricCredential.objects.create(
            student_id=other_student.id,
            schema_name=self.tenant.schema_name,
            credential_id='b3RoZXItZGV2aWNl',
            public_key='AQID',
        )

        response = self.client.post('/portal/student/biometric/disable/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        self.assertIsNone(self.client.session.get('student_id'))
        current.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(current.enabled)
        self.assertTrue(other.enabled)

    def test_explicit_student_portal_features_gate_attendance_route_and_tab(self):
        self.tenant.enabled_features = {
            'desktop': ['students', 'attendance_management'],
            'mobile': ['students'],
            'student_portal': ['student_dashboard', 'student_profile'],
        }
        self.tenant.save(update_fields=['enabled_features'])
        self.login_student()

        dashboard = self.client.get('/portal/student/dashboard/')

        self.assertEqual(dashboard.status_code, 200)
        self.assertNotContains(dashboard, '>Attendance<')
        self.assertEqual(self.client.get('/portal/student/attendance/').status_code, 404)

    def test_biometric_login_preparation_rejects_wrong_password(self):
        credential = self.get_student_credential()
        StudentBiometricCredential.objects.create(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
            credential_id='ZGV2aWNlLTAx',
            public_key='AQID',
        )

        malformed = self.client.post(
            '/portal/student/biometric/prepare-login/',
            data='{',
            content_type='application/json',
        )
        response = self.client.post(
            '/portal/student/biometric/prepare-login/',
            data=json.dumps({
                'username': credential.username,
                'password': 'wrong-password',
            }),
            content_type='application/json',
        )

        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('student_pending_biometric_login', self.client.session)
        credential.refresh_from_db()
        self.assertEqual(credential.failed_attempts, 1)

    def test_attendance_summary_weights_half_days_and_excludes_excused_holidays(self):
        today = timezone.localdate()
        with schema_context(self.tenant.schema_name):
            for offset, status in enumerate(
                ('present', 'half_day', 'absent', 'excused', 'holiday'),
                start=1,
            ):
                StudentAttendance.objects.create(
                    student=self.student,
                    school_class=self.student.school_class,
                    date=today.replace(day=offset),
                    status=status,
                )

        self.login_student()
        response = self.client.get('/portal/student/attendance/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['attendance_day_count'], 5)
        self.assertEqual(response.context['attendance_present'], 1)
        self.assertEqual(response.context['attendance_half_day'], 1)
        self.assertEqual(response.context['attendance_absent'], 1)
        self.assertEqual(response.context['attendance_excused'], 1)
        self.assertEqual(response.context['attendance_holiday'], 1)
        self.assertEqual(response.context['attendance_rate'], 50)

    def test_invalid_attendance_month_returns_not_found(self):
        self.login_student()

        response = self.client.get('/portal/student/attendance/', {'month': '2026-99'})

        self.assertEqual(response.status_code, 404)
