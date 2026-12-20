from django.http import HttpResponseForbidden
from django.test import Client, SimpleTestCase, override_settings


def csrf_failure(request, reason=''):
    return HttpResponseForbidden()


@override_settings(
    SESSION_ENGINE='django.contrib.sessions.backends.signed_cookies',
    CSRF_FAILURE_VIEW='axis_saas.tests.test_fee_generation_csrf.csrf_failure',
)
class FeeGenerationCsrfTests(SimpleTestCase):
    def test_manual_fee_generation_rejects_requests_without_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        session = client.session
        session['school_admin_authenticated'] = True
        session['school_admin_schema'] = 'csrf-test-school'
        session.save()

        response = client.post(
            '/api/manual-generate/',
            data='{}',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403)
