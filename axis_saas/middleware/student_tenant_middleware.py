from django.core.cache import cache
from django.db import connection
from django.shortcuts import redirect
from django_tenants.utils import get_tenant_model, schema_context

from axis_saas.models import Student, StudentBiometricCredential, SchoolClient


class StudentTenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path_info.startswith('/portal/student/'):
            return self.get_response(request)

        public_paths = {
            '/portal/student/login/',
            '/portal/student/logout/',
            '/portal/student/biometric/status/',
            '/portal/student/biometric/registration-options/',
            '/portal/student/biometric/register/',
            '/portal/student/biometric/disable/',
            '/portal/student/biometric/prepare-login/',
            '/portal/student/biometric/complete-login/',
            '/portal/student/biometric/setup/',
        }
        if request.path_info in public_paths:
            connection.set_schema_to_public()
            return self.get_response(request)

        student_id = request.session.get('student_id')
        schema_name = request.session.get('student_schema_name')
        if not student_id or not schema_name:
            request.session.flush()
            return redirect('student_login')

        cached = cache.get(f'student_session_token:{schema_name}:{student_id}')
        token = request.session.get('student_session_token')
        if not token or cached in ('logged_out', None) or cached != token:
            request.session.flush()
            return redirect('student_login')

        TenantModel = get_tenant_model()
        try:
            tenant = TenantModel.objects.get(schema_name=schema_name)
        except TenantModel.DoesNotExist:
            request.session.flush()
            return redirect('student_login')
        with schema_context('public'):
            public_tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
        if public_tenant is None or not public_tenant.is_channel_enabled('student_portal'):
            request.session.flush()
            return redirect('student_login')
        connection.set_tenant(tenant)

        with schema_context(schema_name):
            student = Student.objects.filter(pk=student_id, status='active').first()
        if student is None:
            request.session.flush()
            return redirect('student_login')

        with schema_context('public'):
            biometric_enabled = StudentBiometricCredential.objects.filter(
                student_id=student_id,
                schema_name=schema_name,
                enabled=True,
            ).exists()

        if (
            getattr(student, 'biometric_login_enabled', True)
            and not biometric_enabled
            and request.path_info != '/portal/student/biometric/setup/'
        ):
            return redirect('student_biometric_setup')
        request.student = student
        return self.get_response(request)
