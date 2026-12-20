import functools
import logging
import re

from django.contrib import admin
from django.urls import path, re_path, include
from django.conf import settings as django_settings
from django.conf.urls.static import static
from django.http import HttpResponse, Http404, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.http import Http404
from django_tenants.utils import schema_context

from .models import SchoolClient
from .help_views import help_home, help_asset
from .help_views import help_cache_manifest, help_service_worker

from .views.teachers_management import (teachers_management_view, teachers_management_redirect)
from .views import mobile_fee_structure, add_student, add_student_mobile, dashboard, debug_payments_api, defaulters, edit_student, family_payment, fee_collection, mobile_fee_collection, fee_receipt, mobile_fee_receipt, fee_settings, fee_status_api, fee_structure, manual_generate_api, manual_generate_single_api, reports, settings, student_fee_records_api, student_list, student_payments_api, student_current_fee_status_api, student_profile, student_search_api, stock_management, product_detail, mobile_stock_management, mobile_product_detail, add_category, delete_category, add_product, delete_product, sell_separately, mobile_sell_separately, mobile_dashboard, mobile_more, mobile_student_list, mobile_student_profile, mobile_defaulters, mobile_reports, mobile_fee_settings, mobile_settings, vouchers_list, mobile_vouchers_list, dismiss_notification, notifications_list_api, mark_notification_read_api, mark_all_notifications_read_api, global_search_api, product_list_api, student_list_api, receipt_list_api, fee_collection_list_api, sync_offline_student_api, class_management, mobile_class_management, add_class, edit_class, delete_class, add_subject, edit_subject, delete_subject, assign_subject, edit_assignment, delete_assignment, classes_management_view, class_detailed_view
from .views.timetable import (
    timetable_management, api_update_calendar, api_add_holiday, api_delete_holiday,
    api_add_period, api_delete_period, api_update_period, api_get_timetable,
    api_save_timetable, api_save_day_schedules, api_update_holiday,
    api_list_labels, api_add_label, api_update_label, api_delete_label,
    api_batch_update_label_times,
)
from .views.periods import api_update_break, api_add_bunch, api_delete_bunch
from .views.timetable_assignments import (
    api_assign_timetable, api_unassign_timetable,
    api_class_available_timetables,
)
from .views.class_staff import (
    api_assign_class_teacher as api_class_assign_class_teacher,
    api_assign_subject_teacher as api_class_assign_subject_teacher,
)
from .views.assign_teachers import (
    api_get_teacher_assignments,
    api_save_teacher_assignments,
    api_get_todays_leave,
    api_create_substitute,
    api_delete_substitute,
    api_get_substitute_records,
)
from .views.timetable_workspace import (
    api_timetable_rooms,
    api_timetable_room_archive,
    api_timetable_teacher_availability,
    api_timetable_teacher_availability_delete,
    api_timetable_load_targets,
    api_timetable_validate,
    api_timetable_generate,
    api_timetable_publications,
    api_timetable_publication_detail,
)
from .views.staff import staff_list, mobile_staff_list, staff_profile, mobile_staff_profile, staff_add, staff_add_mobile, staff_edit, staff_search_api, staff_toggle_status, staff_force_logout, staff_reset_password, staff_toggle_biometric
from .views.staff_extras import (
    staff_subject_assignments_api,
    staff_assign_subject_teacher_api,
    staff_unassign_subject_teacher_api,
    staff_class_teacher_management_api,
    staff_assign_class_teacher_api,
    staff_quick_stats_api,
)
from .views.staff_portal import staff_login, staff_logout
from .views.classes import class_strength_api, assign_class_teacher
from .views.students import (
    students_by_teacher,
    student_reset_password,
    student_toggle_biometric,
)
from .pwa_views import manifest, service_worker
from .views import voucher_status_api, generate_voucher_api, voucher_html_api, global_search_api
from .views import fee_logs, mobile_fee_logs, global_search_api
from .views.reports.attedence import attedence_report
from .views.ai.assistant import assistant_api
from .views.admin_attendence import (
    admin_attendance_view,
    admin_attendance_students_api,
    admin_attendance_mark_api,
    admin_attendance_records_api,
    admin_attendance_summary_api,
    admin_attendance_student_history_api,
    # STUDENT_PROFILE_ATTENDANCE_MANAGER_V1
    admin_attendance_student_history_paginated_api,
    admin_attendance_bulk_mark_api,
    admin_attendance_compliance_api,
    admin_attendance_audit_api,
    admin_attendance_low_defaulters_api,
    admin_attendance_policy_get_api,
    admin_attendance_policy_save_api,
    admin_staff_attendance_list_api,
    admin_staff_attendance_mark_api,
    admin_attendance_auto_marked_dates_api,
    # STAFF_ATTENDANCE_OVERHAUL_V1
    admin_attendance_class_teacher_permissions_list_api,
    admin_attendance_class_teacher_permissions_save_api,
    # ATTENDANCE_PERMS_UNIVERSAL_V1
    admin_attendance_class_teacher_permissions_bulk_save_api,
    admin_attendance_daily_logs_api,
    # ATTENDANCE_DATE_ANALYTICS_V1
    admin_attendance_recent_summary_api,
)
from .views.leave_management import (
    leave_management, leave_detail_api, leave_approve, leave_reject,
    leave_policy_save, leave_staff_summary_api,
    staff_suspend, staff_unsuspend, staff_suspensions_api,
)

PORTAL_FEATURE_PATHS = (
    ('/api/attendance/', ('attendance_management',)),
    ('/attendance/', ('attendance_management',)),
    ('/api/timetable/', ('timetable_management',)),
    ('/timetable/', ('timetable_management',)),
    ('/leave/', ('leave_management',)),
    ('/api/staff/', ('staff_management',)),
    ('/staff/', ('staff_management',)),
    ('/stock/', ('stock_management',)),
    ('/sell/', ('stock_management',)),
    ('/api/products/', ('stock_management',)),
    ('/fee/structure/', ('fee_structure',)),
    ('/fee/settings/', ('fee_settings',)),
    ('/fee/', ('fee_collection',)),
    ('/vouchers/', ('fee_collection',)),
    ('/api/fee-collection/', ('fee_collection',)),
    ('/api/receipts/', ('fee_collection',)),
    ('/api/student-search/', ('students',)),
    ('/api/students/', ('students',)),
    ('/api/sync-offline-student/', ('students',)),
    ('/api/student/', ('students',)),
    ('/students/', ('students',)),
    ('/defaulters/', ('defaulters',)),
    ('/reports/', ('reports',)),
    ('/teachers/', ('class_management',)),
    ('/subjects/', ('class_management',)),
    ('/assignments/', ('class_management',)),
    ('/classes/', ('class_management',)),
    ('/my-classes/', ('classes_management',)),
    ('/api/class-strength/', ('classes_management',)),
    ('/dashboard/', ('dashboard',)),
)


def saas_homepage(request):
    return HttpResponse('''
    <h1>AXIS School Management System</h1>
    <p>Welcome to Multi-Tenant Platform</p>
    <p>Go to <a href="/admin/">Admin Panel</a> to manage schools</p>
    ''')

def ensure_schoolclient(schema_name):
    """Fetch tenant from public schema; raise 404 if not found.

    TIMETABLE_HARDENING_V1: removed an unreachable block that referenced
    an undefined name (schema_exists). The try/except above always exits
    (return or raise), so the trailing if/else never executed.
    """
    with schema_context('public'):
        try:
            return SchoolClient.objects.get(schema_name=schema_name)
        except SchoolClient.DoesNotExist:
            raise Http404(f"Tenant '{schema_name}' does not exist.")

def portal_wrapper(view_func):
    """Wrapper that ensures SchoolClient exists before calling the view.

    LEAVE_ADMIN_APPROVE_FIX_02: use `functools.wraps` so that any view
    attributes (notably `csrf_exempt`) propagate to the URL-resolved
    callable. Without this, Django's CSRF middleware could not see the
    `csrf_exempt` flag set on the inner view, and every POST to those
    endpoints would be CSRF-checked regardless.
    """
    @functools.wraps(view_func)
    def wrapper(request, schema_name, *args, **kwargs):
        tenant = ensure_schoolclient(schema_name)
        if tenant is None:
            raise Http404(f"Tenant schema '{schema_name}' does not exist.")
        # Store tenant in request for convenience
        request.tenant = tenant

        route_parts = request.path_info.strip('/').split('/')
        tenant_path = '/' + '/'.join(route_parts[2:]) + '/'
        required_features = list(getattr(view_func, 'required_school_features', ()))
        for prefix, feature_keys in PORTAL_FEATURE_PATHS:
            if tenant_path.startswith(prefix):
                required_features.extend(feature_keys)
                break

        if required_features:
            user_agent = request.META.get('HTTP_USER_AGENT', '')
            channel = (
                'mobile'
                if 'mobile' in route_parts or re.search(
                    r'Mobile|Android|iP(hone|od|ad)|Opera Mini|IEMobile|BlackBerry|webOS|Fennec|Silk',
                    user_agent,
                    re.I,
                )
                else 'desktop'
            )
            if any(
                not tenant.is_feature_enabled(feature_key, channel)
                for feature_key in dict.fromkeys(required_features)
            ):
                raise Http404('This school feature is not enabled for this tenant.')
        return view_func(request, schema_name, *args, **kwargs)
    return wrapper

def get_school_default_route(tenant):
    mapping = [
        ('dashboard', 'dashboard'),
        ('students', 'student_list'),
        ('fee_collection', 'fee_collection'),
        ('defaulters', 'defaulters'),
        ('reports', 'reports'),
        ('stock_management', 'stock_management'),
        ('fee_structure', 'fee_structure'),
        ('fee_settings', 'fee_settings'),
        ('family_payment', 'family_payment'),
    ]
    if tenant.tenant_type != 'school':
        return 'dashboard'
    for feature, route_name in mapping:
        if tenant.is_feature_enabled(feature):
            return route_name
    return 'settings'


def school_login(request, schema_name):
    # Ensure tenant exists
    tenant = ensure_schoolclient(schema_name)
    if tenant is None:
        raise Http404(f"Tenant schema '{schema_name}' does not exist.")

    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        if username == tenant.admin_username and tenant.check_password(password):
            request.session.flush()
            request.session['school_admin_authenticated'] = True
            request.session['school_admin_schema'] = tenant.schema_name
            request.session['school_admin_username'] = username
            request.session.pop('staff_id', None)
            request.session.pop('staff_schema_name', None)
            request.session.pop('staff_username', None)
            request.session.pop('staff_role', None)
            request.session.pop('staff_name', None)
            request.session.save()
            return redirect(get_school_default_route(tenant), schema_name=tenant.schema_name)
        return render(request, 'tenant/login.html', {'tenant': tenant, 'error': 'Invalid credentials'})
    return render(request, 'tenant/login.html', {'tenant': tenant})

def school_logout(request, schema_name):
    request.session.flush()
    request.session.pop('staff_id', None)
    request.session.pop('staff_schema_name', None)
    request.session.pop('staff_username', None)
    request.session.pop('staff_role', None)
    request.session.pop('staff_name', None)
    return redirect('school_login', schema_name=schema_name)

def login_required_for_schema(view_func):
    """Ensure the admin session is authenticated for this schema.

    LEAVE_ADMIN_APPROVE_FIX_02: `functools.wraps` is required so that
    `csrf_exempt` on the wrapped view survives the indirection. See
    `portal_wrapper` above.
    """
    @functools.wraps(view_func)
    def wrapper(request, schema_name, *args, **kwargs):
        if not request.session.get('school_admin_authenticated') or request.session.get('school_admin_schema') != schema_name:
            return redirect('school_login', schema_name=schema_name)
        return view_func(request, schema_name, *args, **kwargs)
    return wrapper

# Wrap all portal views with portal_wrapper to ensure SchoolClient exists
dashboard_view = portal_wrapper(login_required_for_schema(dashboard))
mobile_dashboard_view = portal_wrapper(login_required_for_schema(mobile_dashboard))
mobile_more_view = portal_wrapper(login_required_for_schema(mobile_more))
mobile_student_list_view = portal_wrapper(login_required_for_schema(mobile_student_list))
mobile_student_profile_view = portal_wrapper(login_required_for_schema(mobile_student_profile))
student_list_view = portal_wrapper(login_required_for_schema(student_list))
student_profile_view = portal_wrapper(login_required_for_schema(student_profile))
fee_collection_view = portal_wrapper(login_required_for_schema(fee_collection))
mobile_fee_collection_view = portal_wrapper(login_required_for_schema(mobile_fee_collection))
fee_receipt_view = portal_wrapper(login_required_for_schema(fee_receipt))
mobile_fee_receipt_view = portal_wrapper(login_required_for_schema(mobile_fee_receipt))
defaulters_view = portal_wrapper(login_required_for_schema(defaulters))
reports_view = portal_wrapper(login_required_for_schema(reports))
settings_view = portal_wrapper(login_required_for_schema(settings))
fee_structure_view = portal_wrapper(login_required_for_schema(fee_structure))
mobile_fee_structure_view = portal_wrapper(login_required_for_schema(mobile_fee_structure))
fee_settings_view = portal_wrapper(login_required_for_schema(fee_settings))
family_payment_view = portal_wrapper(login_required_for_schema(family_payment))
student_search_api_view = portal_wrapper(login_required_for_schema(student_search_api))
add_student_view = portal_wrapper(login_required_for_schema(add_student))
add_student_mobile_view = portal_wrapper(login_required_for_schema(add_student_mobile))
edit_student_view = portal_wrapper(login_required_for_schema(edit_student))
student_fee_records_api_view = portal_wrapper(login_required_for_schema(student_fee_records_api))
student_payments_api_view = portal_wrapper(login_required_for_schema(student_payments_api))
student_current_fee_status_api_view = portal_wrapper(login_required_for_schema(student_current_fee_status_api))
mobile_defaulters_view = portal_wrapper(login_required_for_schema(mobile_defaulters))
mobile_reports_view = portal_wrapper(login_required_for_schema(mobile_reports))
mobile_fee_settings_view = portal_wrapper(login_required_for_schema(mobile_fee_settings))
mobile_settings_view = portal_wrapper(login_required_for_schema(mobile_settings))


def tenant_root_redirect(request, schema_name):
    """Redirect to appropriate dashboard based on tenant_type."""
    tenant = ensure_schoolclient(schema_name)
    if tenant is None:
        raise Http404("Tenant not found")
    return redirect(get_school_default_route(tenant), schema_name=schema_name)


def timetable_workspace_redirect(request, schema_name):
    return redirect('timetable_management', schema_name=schema_name)


urlpatterns = [
    path('help/cache-manifest.json', help_cache_manifest, name='help_cache_manifest'),
    path('help/sw.js', help_service_worker, name='help_service_worker'),
    path('help/', help_home, name='help_home'),
    path('help/<path:resource>', help_asset, name='help_asset'),
    path('portal/staff/', include('axis_saas.staff_urls')),
    path('portal/student/', include('axis_saas.student_urls')),
    path('portal/<slug:schema_name>/students/teacher/<int:teacher_id>/', portal_wrapper(login_required_for_schema(students_by_teacher)), name='students_by_teacher'),
    path('portal/<slug:schema_name>/api/fee-collection/', portal_wrapper(login_required_for_schema(fee_collection_list_api)), name='fee_collection_list_api'),
    path('portal/<slug:schema_name>/api/receipts/', portal_wrapper(login_required_for_schema(receipt_list_api)), name='receipt_list_api'),
    path('portal/<slug:schema_name>/api/students/', portal_wrapper(login_required_for_schema(student_list_api)), name='student_list_api'),
    path('portal/<slug:schema_name>/api/products/', portal_wrapper(login_required_for_schema(product_list_api)), name='product_list_api'),
    path('portal/<slug:schema_name>/api/student/<int:student_id>/current-fee-status/', student_current_fee_status_api_view, name='student_current_fee_status'),
    path('api/debug-payments/', debug_payments_api, name='debug_payments_api'),
    path('', saas_homepage),
    path('admin/', admin.site.urls),
    path('api/fee-status/', fee_status_api, name='fee_status_api'),
    path('api/manual-generate/', manual_generate_api, name='manual_generate_api'),
    path('api/manual-generate-single/', manual_generate_single_api, name='manual_generate_single_api'),
    
    # Auth
    path('portal/<slug:schema_name>/login/', school_login, name='school_login'),
    path('portal/<slug:schema_name>/login/', school_login, name='tenant_login'),
    path('portal/<slug:schema_name>/logout/', school_logout, name='school_logout'),
    path('portal/<slug:schema_name>/logout/', school_logout, name='tenant_logout'),
    
    # Core - using the wrapped views
    
    path('portal/<slug:schema_name>/dashboard/mobile/more/', mobile_more_view, name='mobile_more'),
    path('portal/<slug:schema_name>/dashboard/mobile/', mobile_dashboard_view, name='mobile_dashboard'),
    path('portal/<slug:schema_name>/students/mobile/', mobile_student_list_view, name='mobile_student_list'),
# Staff Management
    path('portal/<slug:schema_name>/staff/', portal_wrapper(login_required_for_schema(staff_list)), name='staff_list'),
    path('portal/<slug:schema_name>/staff/mobile/', portal_wrapper(login_required_for_schema(mobile_staff_list)), name='mobile_staff_list'),
    path('portal/<slug:schema_name>/staff/add/', portal_wrapper(login_required_for_schema(staff_add)), name='staff_add'),
    path('portal/<slug:schema_name>/staff/add/mobile/', portal_wrapper(login_required_for_schema(staff_add_mobile)), name='staff_add_mobile'),
    path('portal/<slug:schema_name>/staff/edit/<int:staff_id>/', portal_wrapper(login_required_for_schema(staff_edit)), name='staff_edit'),
    path('portal/<slug:schema_name>/staff/<int:staff_id>/toggle-status/', portal_wrapper(login_required_for_schema(staff_toggle_status)), name='staff_toggle_status'),
    path('portal/<slug:schema_name>/staff/<int:staff_id>/force-logout/', portal_wrapper(login_required_for_schema(staff_force_logout)), name='staff_force_logout'),
    path('portal/<slug:schema_name>/staff/<int:staff_id>/reset-password/', portal_wrapper(login_required_for_schema(staff_reset_password)), name='staff_reset_password'),
    # ===== STAFF_BIOMETRIC_ADMIN_CONTROL_V1 =====
    path('portal/<slug:schema_name>/staff/<int:staff_id>/toggle-biometric/', portal_wrapper(login_required_for_schema(staff_toggle_biometric)), name='staff_toggle_biometric'),
    # ===== STAFF_LIST_MEGA_V1 =====
    path('portal/<slug:schema_name>/api/staff/subject-assignments/', portal_wrapper(login_required_for_schema(staff_subject_assignments_api)), name='staff_subject_assignments_api'),
    path('portal/<slug:schema_name>/api/staff/assign-subject-teacher/', portal_wrapper(login_required_for_schema(staff_assign_subject_teacher_api)), name='staff_assign_subject_teacher_api'),
    path('portal/<slug:schema_name>/api/staff/unassign-subject-teacher/', portal_wrapper(login_required_for_schema(staff_unassign_subject_teacher_api)), name='staff_unassign_subject_teacher_api'),
    path('portal/<slug:schema_name>/api/staff/class-teacher-management/', portal_wrapper(login_required_for_schema(staff_class_teacher_management_api)), name='staff_class_teacher_management_api'),
    path('portal/<slug:schema_name>/api/staff/assign-class-teacher/', portal_wrapper(login_required_for_schema(staff_assign_class_teacher_api)), name='staff_assign_class_teacher_api'),
    path('portal/<slug:schema_name>/api/staff/quick-stats/', portal_wrapper(login_required_for_schema(staff_quick_stats_api)), name='staff_quick_stats_api'),
    path('portal/<slug:schema_name>/staff/<int:staff_id>/', portal_wrapper(login_required_for_schema(staff_profile)), name='staff_profile'),
    path('portal/<slug:schema_name>/staff/<int:staff_id>/mobile/', portal_wrapper(login_required_for_schema(mobile_staff_profile)), name='mobile_staff_profile'),
    path('portal/<slug:schema_name>/api/staff-search/', portal_wrapper(login_required_for_schema(staff_search_api)), name='staff_search_api'),
    path('portal/<slug:schema_name>/students/mobile/<int:student_id>/', mobile_student_profile_view, name='mobile_student_profile'),
    path('portal/<slug:schema_name>/fee/collection/mobile/', mobile_fee_collection_view, name='mobile_fee_collection'),
    path('portal/<slug:schema_name>/fee/collection/mobile/<int:student_id>/', mobile_fee_collection_view, name='mobile_fee_collection'),
    path('portal/<slug:schema_name>/fee/receipt/mobile/<int:receipt_id>/', mobile_fee_receipt_view, name='mobile_fee_receipt'),
    path('portal/<slug:schema_name>/dashboard/', dashboard_view, name='dashboard'),
    path('portal/<slug:schema_name>/students/', student_list_view, name='student_list'),
    path('portal/<slug:schema_name>/students/add/', add_student_view, name='add_student'),
    path('portal/<slug:schema_name>/students/add/mobile/', add_student_mobile_view, name='add_student_mobile'),
    path('portal/<slug:schema_name>/students/edit/<int:student_id>/', edit_student_view, name='edit_student'),
    path('portal/<slug:schema_name>/students/<int:student_id>/', student_profile_view, name='student_profile'),
    path('portal/<slug:schema_name>/students/<int:student_id>/reset-password/', portal_wrapper(login_required_for_schema(student_reset_password)), name='student_reset_password'),
    path('portal/<slug:schema_name>/students/<int:student_id>/toggle-biometric/', portal_wrapper(login_required_for_schema(student_toggle_biometric)), name='student_toggle_biometric'),
    
    # Fee collection
    # Global Search API
    path('portal/<slug:schema_name>/api/global-search/', portal_wrapper(login_required_for_schema(global_search_api)), name='global_search_api'),
    path('portal/<slug:schema_name>/api/class-strength/', portal_wrapper(login_required_for_schema(class_strength_api)), name='class_strength_api'),
    re_path(r'^portal/(?P<schema_name>[a-zA-Z0-9_-]+)/fee/collection/(?:(?P<student_id>\d+)/)?$', fee_collection_view, name='fee_collection'),
    path('portal/<slug:schema_name>/fee/receipt/<int:receipt_id>/', fee_receipt_view, name='fee_receipt'),
    path('portal/<slug:schema_name>/defaulters/', defaulters_view, name='defaulters'),
    path('portal/<slug:schema_name>/defaulters/mobile/', mobile_defaulters_view, name='mobile_defaulters'),
    path('portal/<slug:schema_name>/reports/', reports_view, name='reports'),
    path('portal/<slug:schema_name>/api/ai/assistant/', portal_wrapper(login_required_for_schema(assistant_api)), name='ai_assistant_api'),
    path('portal/<slug:schema_name>/reports/attedence/', portal_wrapper(login_required_for_schema(attedence_report)), name='attendance_report'),
    path('portal/<slug:schema_name>/reports/mobile/', mobile_reports_view, name='mobile_reports'),
    path('portal/<slug:schema_name>/settings/', settings_view, name='settings'),
    path('portal/<slug:schema_name>/fee/structure/', fee_structure_view, name='fee_structure'),
    path('portal/<slug:schema_name>/fee/structure/mobile/', mobile_fee_structure_view, name='mobile_fee_structure'),
    path('portal/<slug:schema_name>/fee/settings/', fee_settings_view, name='fee_settings'),
    path('portal/<slug:schema_name>/fee/settings/mobile/', mobile_fee_settings_view, name='mobile_fee_settings'),
    path('portal/<slug:schema_name>/settings/mobile/', mobile_settings_view, name='mobile_settings'),
    path('portal/<slug:schema_name>/fee/family-payment/', family_payment_view, name='family_payment'),
    path('portal/<slug:schema_name>/api/student-search/', student_search_api_view, name='student_search_api'),
    path('portal/<slug:schema_name>/api/sync-offline-student/', portal_wrapper(login_required_for_schema(sync_offline_student_api)), name='sync_offline_student_api'),
    path('portal/<slug:schema_name>/api/student/<int:student_id>/fee-records/', student_fee_records_api_view, name='student_fee_records_api'),
    path('portal/<slug:schema_name>/api/student/<int:student_id>/payments/', student_payments_api_view, name='student_payments_api'),
    
    path('portal/<slug:schema_name>/', tenant_root_redirect, name='tenant_root'),

    # ===== STOCK MANAGEMENT ROUTES =====
    path('portal/<slug:schema_name>/stock/', portal_wrapper(login_required_for_schema(stock_management)), name='stock_management'),
    path('portal/<slug:schema_name>/stock/product/<int:product_id>/', portal_wrapper(login_required_for_schema(product_detail)), name='product_detail'),
    path('portal/<slug:schema_name>/stock/category/add/', portal_wrapper(login_required_for_schema(add_category)), name='add_category'),
    path('portal/<slug:schema_name>/stock/category/delete/<int:category_id>/', portal_wrapper(login_required_for_schema(delete_category)), name='delete_category'),
    path('portal/<slug:schema_name>/stock/product/add/', portal_wrapper(login_required_for_schema(add_product)), name='add_product'),
    path('portal/<slug:schema_name>/stock/product/delete/<int:product_id>/', portal_wrapper(login_required_for_schema(delete_product)), name='delete_product'),
    # Mobile stock routes
    path('portal/<slug:schema_name>/stock/mobile/', portal_wrapper(login_required_for_schema(mobile_stock_management)), name='mobile_stock_management'),
    path('portal/<slug:schema_name>/stock/product/<int:product_id>/mobile/', portal_wrapper(login_required_for_schema(mobile_product_detail)), name='mobile_product_detail'),

    
    # ===== VOUCHERS (central listing) =====
    path('portal/<slug:schema_name>/vouchers/', portal_wrapper(login_required_for_schema(vouchers_list)), name='vouchers_list'),
    
    path('portal/<slug:schema_name>/fee/logs/', portal_wrapper(login_required_for_schema(fee_logs)), name='fee_logs'),
    path('portal/<slug:schema_name>/fee/logs/mobile/', portal_wrapper(login_required_for_schema(mobile_fee_logs)), name='mobile_fee_logs'),
    path('portal/<slug:schema_name>/api/dismiss-notification/', portal_wrapper(login_required_for_schema(dismiss_notification)), name='dismiss_notification'),
    path('portal/<slug:schema_name>/vouchers/mobile/', portal_wrapper(login_required_for_schema(mobile_vouchers_list)), name='mobile_vouchers_list'),

# ===== SELL SEPARATELY (standalone student search) =====
    path('portal/<slug:schema_name>/sell/', portal_wrapper(login_required_for_schema(sell_separately)), name='sell_separately'),
    path('portal/<slug:schema_name>/sell/mobile/', portal_wrapper(login_required_for_schema(mobile_sell_separately)), name='mobile_sell_separately'),
    path('sw.js', service_worker, name='service_worker'),
    path('portal/<slug:schema_name>/manifest.json', manifest, name='pwa_manifest'),

    # VOUCHER_API_AUTH_WRAPPER_V1: all three voucher APIs now require an
    # authenticated admin session for the tenant schema.
    # generate_voucher_api's @csrf_exempt was also removed.
    # Voucher endpoints
    path('portal/<slug:schema_name>/api/student/<int:student_id>/voucher-status/', portal_wrapper(login_required_for_schema(voucher_status_api)), name='voucher_status_api'),
    path('portal/<slug:schema_name>/api/student/<int:student_id>/generate-voucher/', portal_wrapper(login_required_for_schema(generate_voucher_api)), name='generate_voucher_api'),
    path('portal/<slug:schema_name>/api/student/<int:student_id>/voucher-html/', portal_wrapper(login_required_for_schema(voucher_html_api)), name='voucher_html_api'),

    # Notification API endpoints
    path('portal/<slug:schema_name>/api/notifications/', portal_wrapper(login_required_for_schema(notifications_list_api)), name='notifications_list_api'),
    path('portal/<slug:schema_name>/api/notifications/mark-read/', portal_wrapper(login_required_for_schema(mark_notification_read_api)), name='mark_notification_read_api'),
    path('portal/<slug:schema_name>/api/notifications/mark-all-read/', portal_wrapper(login_required_for_schema(mark_all_notifications_read_api)), name='mark_all_notifications_read_api'),

    # ===== CLASS & SUBJECT MANAGEMENT =====
    # TEACHERS_MANAGEMENT_V1: legacy /classes/ redirects to /teachers/
    path('portal/<slug:schema_name>/classes/', portal_wrapper(login_required_for_schema(teachers_management_redirect)), name='class_management'),
    path('portal/<slug:schema_name>/teachers/', portal_wrapper(login_required_for_schema(teachers_management_view)), name='teachers_management'),
    path('portal/<slug:schema_name>/teachers/subjects/', portal_wrapper(login_required_for_schema(teachers_management_view)), {'active_tab': 'subjects'}, name='teachers_management_subjects'),
    path('portal/<slug:schema_name>/teachers/assignments/', portal_wrapper(login_required_for_schema(teachers_management_view)), {'active_tab': 'assignments'}, name='teachers_management_assignments'),
    path('portal/<slug:schema_name>/teachers/class-teachers/', portal_wrapper(login_required_for_schema(teachers_management_view)), {'active_tab': 'class-teachers'}, name='teachers_management_class_teachers'),
    path('portal/<slug:schema_name>/my-classes/', portal_wrapper(login_required_for_schema(classes_management_view)), name='classes_management'),
    path('portal/<slug:schema_name>/my-classes/<int:class_id>/', portal_wrapper(login_required_for_schema(class_detailed_view)), name='class_detailed'),
    # ===== CLASS_STAFF_MANAGEMENT_v1 =====
    path('portal/<slug:schema_name>/my-classes/<int:class_id>/assign-class-teacher/',
         portal_wrapper(login_required_for_schema(api_class_assign_class_teacher)),
         name='api_class_assign_class_teacher'),
    path('portal/<slug:schema_name>/my-classes/<int:class_id>/assign-subject-teacher/',
         portal_wrapper(login_required_for_schema(api_class_assign_subject_teacher)),
         name='api_class_assign_subject_teacher'),
    path('portal/<slug:schema_name>/classes/mobile/', portal_wrapper(login_required_for_schema(mobile_class_management)), name='mobile_class_management'),
    path('portal/<slug:schema_name>/classes/add/', portal_wrapper(login_required_for_schema(add_class)), name='add_class'),
    path('portal/<slug:schema_name>/classes/edit/<int:class_id>/', portal_wrapper(login_required_for_schema(edit_class)), name='edit_class'),
    path('portal/<slug:schema_name>/classes/delete/<int:class_id>/', portal_wrapper(login_required_for_schema(delete_class)), name='delete_class'),
    path('portal/<slug:schema_name>/subjects/add/', portal_wrapper(login_required_for_schema(add_subject)), name='add_subject'),
    path('portal/<slug:schema_name>/subjects/edit/<int:subject_id>/', portal_wrapper(login_required_for_schema(edit_subject)), name='edit_subject'),
    path('portal/<slug:schema_name>/subjects/delete/<int:subject_id>/', portal_wrapper(login_required_for_schema(delete_subject)), name='delete_subject'),
    path('portal/<slug:schema_name>/assignments/add/', portal_wrapper(login_required_for_schema(assign_subject)), name='assign_subject'),
    path('portal/<slug:schema_name>/assignments/edit/<int:assignment_id>/', portal_wrapper(login_required_for_schema(edit_assignment)), name='edit_assignment'),
    path('portal/<slug:schema_name>/assignments/delete/<int:assignment_id>/', portal_wrapper(login_required_for_schema(delete_assignment)), name='delete_assignment'),

    path('portal/<slug:schema_name>/classes/assign-teacher/', portal_wrapper(login_required_for_schema(assign_class_teacher)), name='assign_class_teacher'),


    # ===== TIME-TABLE MANAGEMENT =====
    path('portal/<slug:schema_name>/timetable/', portal_wrapper(login_required_for_schema(timetable_management)), name='timetable_management'),
    path('portal/<slug:schema_name>/timetable/periods/', portal_wrapper(login_required_for_schema(timetable_workspace_redirect)), name='timetable_periods'),
    path('portal/<slug:schema_name>/timetable/assign/', portal_wrapper(login_required_for_schema(timetable_workspace_redirect)), name='timetable_assignments'),
    path('portal/<slug:schema_name>/timetable/assign/submit/', portal_wrapper(login_required_for_schema(api_assign_timetable)), name='api_assign_timetable'),
    path('portal/<slug:schema_name>/timetable/assign/unassign/', portal_wrapper(login_required_for_schema(api_unassign_timetable)), name='api_unassign_timetable'),
    # ASSIGN_MULTI_TIMETABLE_V1
    path('portal/<slug:schema_name>/api/timetable/class/<int:class_id>/available-timetables/', portal_wrapper(login_required_for_schema(api_class_available_timetables)), name='api_class_available_timetables'),
    # ===== ASSIGN_TEACHERS_v1 =====
    path('portal/<slug:schema_name>/timetable/assign-teachers/',
         portal_wrapper(login_required_for_schema(timetable_workspace_redirect)),
         name='timetable_assign_teachers'),
    path('portal/<slug:schema_name>/api/timetable/teacher-assignments/<int:class_id>/',
         portal_wrapper(login_required_for_schema(api_get_teacher_assignments)),
         name='api_get_teacher_assignments'),
    path('portal/<slug:schema_name>/api/timetable/teacher-assignments/<int:class_id>/save/',
         portal_wrapper(login_required_for_schema(api_save_teacher_assignments)),
         name='api_save_teacher_assignments'),
    # ===== SUBSTITUTE_FIXTURE_V1 =====
    path('portal/<slug:schema_name>/api/timetable/todays-leave/',
         portal_wrapper(login_required_for_schema(api_get_todays_leave)),
         name='api_timetable_todays_leave'),
    path('portal/<slug:schema_name>/api/timetable/substitute/create/',
         portal_wrapper(login_required_for_schema(api_create_substitute)),
         name='api_timetable_substitute_create'),
    path('portal/<slug:schema_name>/api/timetable/substitute/delete/',
         portal_wrapper(login_required_for_schema(api_delete_substitute)),
         name='api_timetable_substitute_delete'),
    path('portal/<slug:schema_name>/api/timetable/substitute/records/',
         portal_wrapper(login_required_for_schema(api_get_substitute_records)),
         name='api_timetable_substitute_records'),
    path('portal/<slug:schema_name>/api/timetable/rooms/',
         portal_wrapper(login_required_for_schema(api_timetable_rooms)),
         name='api_timetable_rooms'),
    path('portal/<slug:schema_name>/api/timetable/rooms/archive/',
         portal_wrapper(login_required_for_schema(api_timetable_room_archive)),
         name='api_timetable_room_archive'),
    path('portal/<slug:schema_name>/api/timetable/teacher-availability/',
         portal_wrapper(login_required_for_schema(api_timetable_teacher_availability)),
         name='api_timetable_teacher_availability'),
    path('portal/<slug:schema_name>/api/timetable/teacher-availability/delete/',
         portal_wrapper(login_required_for_schema(api_timetable_teacher_availability_delete)),
         name='api_timetable_teacher_availability_delete'),
    path('portal/<slug:schema_name>/api/timetable/load-targets/',
         portal_wrapper(login_required_for_schema(api_timetable_load_targets)),
         name='api_timetable_load_targets'),
    path('portal/<slug:schema_name>/api/timetable/validate/',
         portal_wrapper(login_required_for_schema(api_timetable_validate)),
         name='api_timetable_validate'),
    path('portal/<slug:schema_name>/api/timetable/generate/',
         portal_wrapper(login_required_for_schema(api_timetable_generate)),
         name='api_timetable_generate'),
    path('portal/<slug:schema_name>/api/timetable/publications/',
         portal_wrapper(login_required_for_schema(api_timetable_publications)),
         name='api_timetable_publications'),
    path('portal/<slug:schema_name>/api/timetable/publications/<int:publication_id>/',
         portal_wrapper(login_required_for_schema(api_timetable_publication_detail)),
         name='api_timetable_publication_detail'),
    path('portal/<slug:schema_name>/api/timetable/periods/break/update/', portal_wrapper(login_required_for_schema(api_update_break)), name='api_timetable_periods_break_update'),
    path('portal/<slug:schema_name>/api/timetable/periods/bunch/add/', portal_wrapper(login_required_for_schema(api_add_bunch)), name='api_timetable_periods_bunch_add'),
    path('portal/<slug:schema_name>/api/timetable/periods/bunch/delete/', portal_wrapper(login_required_for_schema(api_delete_bunch)), name='api_timetable_periods_bunch_delete'),
    # API endpoints
    path('portal/<slug:schema_name>/api/timetable/holiday/add/', portal_wrapper(login_required_for_schema(api_add_holiday)), name='api_timetable_holiday_add'),
    path('portal/<slug:schema_name>/api/timetable/holiday/delete/', portal_wrapper(login_required_for_schema(api_delete_holiday)), name='api_timetable_holiday_delete'),
    path('portal/<slug:schema_name>/api/timetable/holiday/update/', portal_wrapper(login_required_for_schema(api_update_holiday)), name='api_timetable_holiday_update'),


    path('portal/<slug:schema_name>/api/timetable/day-schedules/', portal_wrapper(login_required_for_schema(api_save_day_schedules)), name='api_timetable_day_schedules'),
    # ===== EDIT_TIMING_v1 =====
    path('portal/<slug:schema_name>/api/timetable/day-schedules/batch-update/', portal_wrapper(login_required_for_schema(api_batch_update_label_times)), name='api_timetable_day_schedules_batch_update'),

    # ===== SCHEDULE LABEL API =====
    path('portal/<slug:schema_name>/api/timetable/labels/list/', portal_wrapper(login_required_for_schema(api_list_labels)), name='api_timetable_labels_list'),
    path('portal/<slug:schema_name>/api/timetable/labels/add/', portal_wrapper(login_required_for_schema(api_add_label)), name='api_timetable_labels_add'),
    path('portal/<slug:schema_name>/api/timetable/labels/update/', portal_wrapper(login_required_for_schema(api_update_label)), name='api_timetable_labels_update'),
    path('portal/<slug:schema_name>/api/timetable/labels/delete/', portal_wrapper(login_required_for_schema(api_delete_label)), name='api_timetable_labels_delete'),
    # TIMETABLE_FK_REFACTOR_V1: audit/repair endpoints removed.

    # ===== ATTENDANCE_SYSTEM_REBUILD_V1 (admin) =====
    path('portal/<slug:schema_name>/attendance/', portal_wrapper(login_required_for_schema(admin_attendance_view)), name='admin_attendance'),
    path('portal/<slug:schema_name>/api/attendance/students/', portal_wrapper(login_required_for_schema(admin_attendance_students_api)), name='admin_attendance_students_api'),
    path('portal/<slug:schema_name>/api/attendance/mark/', portal_wrapper(login_required_for_schema(admin_attendance_mark_api)), name='admin_attendance_mark_api'),
    path('portal/<slug:schema_name>/api/attendance/records/', portal_wrapper(login_required_for_schema(admin_attendance_records_api)), name='admin_attendance_records_api'),
    path('portal/<slug:schema_name>/api/attendance/summary/', portal_wrapper(login_required_for_schema(admin_attendance_summary_api)), name='admin_attendance_summary_api'),
    path('portal/<slug:schema_name>/api/attendance/student/<int:student_id>/history/', portal_wrapper(login_required_for_schema(admin_attendance_student_history_api)), name='admin_attendance_student_history_api'),
    # STUDENT_PROFILE_ATTENDANCE_MANAGER_V1
    path('portal/<slug:schema_name>/api/attendance/student/<int:student_id>/history-paginated/', portal_wrapper(login_required_for_schema(admin_attendance_student_history_paginated_api)), name='admin_attendance_student_history_paginated_api'),
    # ===== ATTENDANCE_PRODUCTION_V2 =====
    path('portal/<slug:schema_name>/api/attendance/bulk-mark/', portal_wrapper(login_required_for_schema(admin_attendance_bulk_mark_api)), name='admin_attendance_bulk_mark_api'),
    path('portal/<slug:schema_name>/api/attendance/compliance/', portal_wrapper(login_required_for_schema(admin_attendance_compliance_api)), name='admin_attendance_compliance_api'),
    path('portal/<slug:schema_name>/api/attendance/audit/', portal_wrapper(login_required_for_schema(admin_attendance_audit_api)), name='admin_attendance_audit_api'),
    path('portal/<slug:schema_name>/api/attendance/low-defaulters/', portal_wrapper(login_required_for_schema(admin_attendance_low_defaulters_api)), name='admin_attendance_low_defaulters_api'),
    path('portal/<slug:schema_name>/api/attendance/policy/', portal_wrapper(login_required_for_schema(admin_attendance_policy_get_api)), name='admin_attendance_policy_get_api'),
    path('portal/<slug:schema_name>/api/attendance/policy/save/', portal_wrapper(login_required_for_schema(admin_attendance_policy_save_api)), name='admin_attendance_policy_save_api'),
    path('portal/<slug:schema_name>/api/attendance/staff/', portal_wrapper(login_required_for_schema(admin_staff_attendance_list_api)), name='admin_staff_attendance_list_api'),
    path('portal/<slug:schema_name>/api/attendance/staff/mark/', portal_wrapper(login_required_for_schema(admin_staff_attendance_mark_api)), name='admin_staff_attendance_mark_api'),
    path('portal/<slug:schema_name>/api/attendance/auto-marked-dates/', portal_wrapper(login_required_for_schema(admin_attendance_auto_marked_dates_api)), name='admin_attendance_auto_marked_dates_api'),
    # ===== STAFF_ATTENDANCE_OVERHAUL_V1 =====
    path('portal/<slug:schema_name>/api/attendance/class-teacher-permissions/', portal_wrapper(login_required_for_schema(admin_attendance_class_teacher_permissions_list_api)), name='admin_attendance_class_teacher_permissions_list_api'),
    path('portal/<slug:schema_name>/api/attendance/class-teacher-permissions/save/', portal_wrapper(login_required_for_schema(admin_attendance_class_teacher_permissions_save_api)), name='admin_attendance_class_teacher_permissions_save_api'),
    # ATTENDANCE_PERMS_UNIVERSAL_V1
    path('portal/<slug:schema_name>/api/attendance/class-teacher-permissions/bulk-save/', portal_wrapper(login_required_for_schema(admin_attendance_class_teacher_permissions_bulk_save_api)), name='admin_attendance_class_teacher_permissions_bulk_save_api'),
    path('portal/<slug:schema_name>/api/attendance/daily-logs/', portal_wrapper(login_required_for_schema(admin_attendance_daily_logs_api)), name='admin_attendance_daily_logs_api'),
    # ATTENDANCE_DATE_ANALYTICS_V1
    path('portal/<slug:schema_name>/api/attendance/recent-summary/', portal_wrapper(login_required_for_schema(admin_attendance_recent_summary_api)), name='admin_attendance_recent_summary_api'),
    # ===== LEAVE MANAGEMENT =====
    path('portal/<slug:schema_name>/leave/', portal_wrapper(login_required_for_schema(leave_management)), name='leave_management'),
    path('portal/<slug:schema_name>/leave/<int:leave_id>/detail/', portal_wrapper(login_required_for_schema(leave_detail_api)), name='leave_detail_api'),
    path('portal/<slug:schema_name>/leave/<int:leave_id>/approve/', portal_wrapper(login_required_for_schema(leave_approve)), name='leave_approve'),
    path('portal/<slug:schema_name>/leave/<int:leave_id>/reject/', portal_wrapper(login_required_for_schema(leave_reject)), name='leave_reject'),
    path('portal/<slug:schema_name>/leave/policy/save/', portal_wrapper(login_required_for_schema(leave_policy_save)), name='leave_policy_save'),
    path('portal/<slug:schema_name>/leave/staff/<int:staff_id>/summary/', portal_wrapper(login_required_for_schema(leave_staff_summary_api)), name='leave_staff_summary_api'),
    # ===== LEAVE_SUSPENSION_V1 =====
    path('portal/<slug:schema_name>/leave/staff/<int:staff_id>/suspend/', portal_wrapper(login_required_for_schema(staff_suspend)), name='staff_suspend'),
    path('portal/<slug:schema_name>/leave/staff/<int:staff_id>/unsuspend/', portal_wrapper(login_required_for_schema(staff_unsuspend)), name='staff_unsuspend'),
    path('portal/<slug:schema_name>/leave/staff/<int:staff_id>/suspensions/', portal_wrapper(login_required_for_schema(staff_suspensions_api)), name='staff_suspensions_api'),
]
