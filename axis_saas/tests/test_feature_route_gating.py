from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.http import HttpResponse, Http404
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve

from axis_saas.public_urls import login_required_for_schema, portal_wrapper
from axis_saas.views.fee_collection import fee_status_api, manual_generate_api


class PortalFeatureRouteGatingTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.tenant = SimpleNamespace(
            schema_name='feature-test',
            is_feature_enabled=Mock(return_value=False),
        )
        self.view_called = False

    def _view(self, path, *, user_agent=''):
        request = self.factory.get(path, HTTP_USER_AGENT=user_agent)
        request.session = {
            'school_admin_authenticated': True,
            'school_admin_schema': 'feature-test',
        }
        protected_view = portal_wrapper(
            login_required_for_schema(
                lambda *_args, **_kwargs: self._mark_view_called()
            )
        )
        with patch('axis_saas.public_urls.ensure_schoolclient', return_value=self.tenant):
            return protected_view(request, schema_name='feature-test')

    def _mark_view_called(self):
        self.view_called = True
        return HttpResponse('ok')

    def test_disabled_feature_blocks_direct_page_and_api_routes(self):
        for path in (
            '/portal/feature-test/students/',
            '/portal/feature-test/api/student/42/fee-records/',
            '/portal/feature-test/api/sync-offline-student/',
        ):
            with self.subTest(path=path):
                self.tenant.is_feature_enabled.reset_mock()
                self.view_called = False
                with self.assertRaises(Http404):
                    self._view(path)
                self.assertFalse(self.view_called)
                self.tenant.is_feature_enabled.assert_called_once_with(
                    'students',
                    'desktop',
                )

    def test_mobile_routes_check_mobile_feature_channel(self):
        self.tenant.is_feature_enabled.return_value = True

        response = self._view('/portal/feature-test/students/mobile/')

        self.assertEqual(response.status_code, 200)
        self.tenant.is_feature_enabled.assert_called_once_with('students', 'mobile')

    def test_route_without_feature_gate_keeps_existing_access(self):
        response = self._view('/portal/feature-test/settings/')

        self.assertEqual(response.status_code, 200)
        self.tenant.is_feature_enabled.assert_not_called()

    def test_fee_generation_endpoint_does_not_mutate_on_get(self):
        request = self.factory.get('/api/manual-generate-single/?student_id=42')
        response = resolve(request.path_info).func(request)

        self.assertEqual(response.status_code, 405)

    def test_root_fee_api_rejects_disabled_feature_before_database_work(self):
        request = self.factory.get('/api/fee-status/')
        request.session = {
            'school_admin_authenticated': True,
            'school_admin_schema': 'feature-test',
        }
        with patch(
            'axis_saas.views.fee_collection.SchoolClient.objects.get',
            return_value=self.tenant,
        ):
            response = fee_status_api(request)

        self.assertEqual(response.status_code, 404)
        self.tenant.is_feature_enabled.assert_called_once_with(
            'fee_settings',
            'desktop',
        )

    def test_fee_generation_api_rejects_when_both_related_features_are_disabled(self):
        request = self.factory.post('/api/manual-generate/', data={})
        request.session = {
            'school_admin_authenticated': True,
            'school_admin_schema': 'feature-test',
        }
        with patch(
            'axis_saas.views.fee_collection.SchoolClient.objects.get',
            return_value=self.tenant,
        ):
            response = manual_generate_api(request)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.tenant.is_feature_enabled.call_args_list,
            [
                call('fee_collection', 'desktop'),
                call('fee_settings', 'desktop'),
            ],
        )
