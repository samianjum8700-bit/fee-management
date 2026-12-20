from django.test import TestCase
from django_tenants.utils import schema_context

from axis_saas.models import (
    SchoolClass,
    SchoolClient,
    Student,
    StudentBiometricCredential,
    StudentCredential,
)


class StudentPortalTests(TestCase):
    def setUp(self):
        self.tenant = SchoolClient.objects.create(
            schema_name='studentportal-test',
            name='Student Portal Test School',
            admin_username='admin',
            admin_password='Admin@123',
            enabled_features={
                'desktop': ['students'],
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
        session = self.client.session
        session['school_admin_authenticated'] = True
        session['school_admin_schema'] = self.tenant.schema_name
        session['school_admin_username'] = 'admin'
        session.save()

        response = self.client.get(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/'
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Student Portal Access')
        self.assertContains(response, 'Username')
        self.assertContains(response, 'Password')

    def test_admin_can_disable_and_reset_student_portal_access(self):
        credential = StudentCredential.objects.get(
            student_id=self.student.id,
            schema_name=self.tenant.schema_name,
        )
        session = self.client.session
        session['school_admin_authenticated'] = True
        session['school_admin_schema'] = self.tenant.schema_name
        session.save()

        toggle = self.client.post(
            f'/portal/{self.tenant.schema_name}/students/{self.student.id}/toggle-biometric/',
            {'enabled': 'false'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(toggle.status_code, 200)
        self.assertFalse(toggle.json()['enabled'])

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
