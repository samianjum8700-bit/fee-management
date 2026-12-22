from django_tenants.utils import get_public_schema_name
from django_tenants.utils import schema_context
from django.conf import settings
from .models import SchoolClient, STAFF_PORTAL_FEATURE_CHOICES

class DummyTenant:
    """Fake tenant used when request.tenant is None (public schema)."""
    def __init__(self):
        self.schema_name = get_public_schema_name()
        self.name = 'AXIS Public Portal'


def tenant_processor(request):
    """Ensure request.tenant is never None for public and shared templates."""
    if not hasattr(request, 'tenant') or request.tenant is None:
        request.tenant = DummyTenant()
    return {'tenant': request.tenant}


def staff_portal_features(request):
    schema_name = request.session.get('staff_schema_name')
    enabled = set()
    if schema_name:
        with schema_context('public'):
            tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
        if tenant and tenant.is_channel_enabled('staff_portal'):
            enabled = {
                key for key, _ in STAFF_PORTAL_FEATURE_CHOICES
                if tenant.is_feature_enabled(key, 'staff_portal')
                or (isinstance(tenant.enabled_features, list) and bool(tenant.enabled_features))
            }
    return {'staff_portal_features': enabled}


def student_portal_navigation(request):
    schema_name = request.session.get('student_schema_name')
    features = set()
    if schema_name:
        with schema_context('public'):
            tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
        if tenant and tenant.is_student_portal_enabled():
            portal_features = tenant.enabled_features.get('student_portal') if isinstance(tenant.enabled_features, dict) else None
            if portal_features is None:
                features.update(('student_dashboard', 'student_profile'))
                if tenant.is_student_attendance_enabled():
                    features.add('student_attendance')
            else:
                features.update(portal_features)
                if not tenant.is_student_attendance_enabled():
                    features.discard('student_attendance')
    return {'student_portal_features': features}


def ai_assistant_context(request):
    provider_ready = bool(
        getattr(settings, 'AI_ASSISTANT_API_KEY', '')
        and getattr(settings, 'AI_ASSISTANT_MODEL', '')
    )
    platform_sharing_allowed = bool(
        provider_ready
        and getattr(settings, 'AI_ASSISTANT_ALLOW_SCHOOL_DATA_TO_PROVIDER', False)
    )
    return {
        'ai_assistant_provider_ready': provider_ready,
        'ai_assistant_provider_data_enabled': platform_sharing_allowed,
    }