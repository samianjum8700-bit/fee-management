# axis_saas/views/staff.py
"""
AXIS views – staff module.
"""

import logging
import re
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, Http404
from django.contrib import messages
from django.db.models import Q, Sum, Count
from django.core.paginator import Paginator
from django.db import connection
from django_tenants.utils import schema_context
from decimal import Decimal
from datetime import date, timedelta, datetime
from collections import defaultdict
import json
from functools import wraps
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache

from ..models import (
    SchoolClient, Staff, StaffCredential, StaffBiometricCredential,
    SchoolClass, ClassSubject,
)
from ..models import SchoolClass
from ..forms import StaffForm
from .helpers import (
    get_tenant, is_mobile_user_agent, require_tenant_type, require_school_feature,
    MOBILE_AGENT_RE
)
from axis_saas.utils.class_display import get_class_display_name
from axis_saas.utils.timetable_display import get_teacher_weekly_timetable

# ========== STAFF LIST ==========

@never_cache
@require_tenant_type(['school'])
@require_school_feature('staff_management')
def staff_list(request, schema_name):
    """List all staff members."""
    logger = logging.getLogger(__name__)
    logger.info('staff_list called for schema=%s', schema_name)
    if is_mobile_user_agent(request):
        return redirect('mobile_staff_list', schema_name=schema_name)

    tenant = get_tenant(request, schema_name)
    context = get_staff_list_context(request, schema_name)
    return render(request, 'tenant/staff_list.html', context)

@never_cache
@require_tenant_type(['school'])
@require_school_feature('staff_management')
def mobile_staff_list(request, schema_name):
    """Mobile version of staff list."""
    logger = logging.getLogger(__name__)
    logger.info('mobile_staff_list called for schema=%s', schema_name)
    context = get_staff_list_context(request, schema_name)
    return render(request, 'mobile/staff_list.html', context)

def get_staff_list_context(request, schema_name):
    from datetime import date as _date
    from django.utils import timezone as _tz
    from ..models import (
        ClassSubject, SchoolClass as _SchoolClass,
        LeaveRequest as _LR, LeaveSuspension as _LS,
    )

    class_id = request.GET.get('class_id')
    section = request.GET.get('section')

    tenant = get_tenant(request, schema_name)
    # STAFF_LIST_INTERMITTENT_EMPTY_FIX_V1: force the connection
    # into the tenant's schema before any Staff / SchoolClass query
    # runs. On an idle or freshly-pooled connection the search_path
    # can still point at `public` for the very first request of a
    # worker, which made the staff list render the empty-state block
    # until the user hit refresh a second time. `schema_context`
    # below only sets the schema on entry; this call guarantees the
    # tenant is also stored on the connection so nothing downstream
    # can race it back to public.
    try:
        from django.db import connection as _db_conn
        _db_conn.set_tenant(tenant)
    except Exception:
        pass
    query = request.GET.get('q', '')
    department = request.GET.get('department', '')
    status = request.GET.get('status', '')
    page_number = request.GET.get('page', 1)

    with schema_context(schema_name):
        staff_qs = Staff.objects.all()
        if class_id:
            staff_qs = staff_qs.filter(
                Q(class_teacher_of__id=class_id) |
                Q(class_subjects__school_class_id=class_id)
            ).distinct()
        if section:
            class_ids_with_section = SchoolClass.objects.filter(
                section=section,
            ).values_list('id', flat=True)
            staff_qs = staff_qs.filter(
                Q(class_teacher_of__id__in=class_ids_with_section) |
                Q(class_subjects__school_class_id__in=class_ids_with_section)
            ).distinct()

        if query:
            staff_qs = staff_qs.filter(
                Q(full_name__icontains=query) |
                Q(staff_id__icontains=query) |
                Q(email__icontains=query) |
                Q(job_title__icontains=query) |
                Q(phone__icontains=query)
            )
        if department:
            staff_qs = staff_qs.filter(department=department)
        if status:
            staff_qs = staff_qs.filter(status=status)

        staff_qs = staff_qs.prefetch_related(
            'class_teacher_of',
            'class_subjects__subject',
            'class_subjects__school_class',
        ).annotate(
            subject_count=Count(
                'class_subjects',
                filter=Q(class_subjects__is_active=True),
                distinct=True,
            ),
            class_teacher_count=Count(
                'class_teacher_of',
                filter=Q(class_teacher_of__is_active=True),
                distinct=True,
            ),
        ).order_by('-created_on')

        classes = SchoolClass.objects.filter(
            is_active=True,
        ).order_by('name', 'section')
        sections = classes.values_list(
            'section', flat=True,
        ).distinct().order_by('section')

        paginator = Paginator(staff_qs, 50)
        page_obj = paginator.get_page(page_number)

        today = _tz.localdate()
        total = Staff.objects.count()
        active_total = Staff.objects.filter(status='active').count()
        inactive_total = total - active_total
        teaching = Staff.objects.filter(department='teaching').count()
        admin_count = Staff.objects.filter(department='admin').count()
        support = Staff.objects.filter(department='support').count()
        other = total - teaching - admin_count - support

        top_department_key = None
        top_department_count = 0
        for key, count in (
            ('Teaching', teaching),
            ('Administration', admin_count),
            ('Support', support),
            ('Other', other),
        ):
            if count > top_department_count:
                top_department_count = count
                top_department_key = key

        class_teachers = SchoolClass.objects.filter(
            is_active=True, class_teacher__isnull=False,
        ).count()
        unassigned_classes = SchoolClass.objects.filter(
            is_active=True, class_teacher__isnull=True,
        ).count()
        subject_assignments = ClassSubject.objects.filter(
            is_active=True, teacher__isnull=False,
        ).count()

        on_leave_today = _LR.objects.filter(
            status='approved',
            start_date__lte=today,
            end_date__gte=today,
        ).values('staff_id').distinct().count()

        on_suspension = _LS.objects.filter(
            is_active=True, start_date__lte=today,
        ).filter(
            Q(end_date__isnull=True) | Q(end_date__gte=today),
        ).values('staff_id').distinct().count()

    with schema_context('public'):
        with_credentials = StaffCredential.objects.filter(
            schema_name=schema_name, is_active=True,
        ).count()

    analytics = {
        'total': total,
        'active': active_total,
        'inactive': inactive_total,
        'teaching': teaching,
        'admin': admin_count,
        'support': support,
        'with_credentials': with_credentials,
        'class_teachers': class_teachers,
        'unassigned_classes': unassigned_classes,
        'subject_assignments': subject_assignments,
        'on_leave_today': on_leave_today,
        'on_suspension': on_suspension,
        'top_department': top_department_key,
    }

    pagination_parts = []
    if query:
        pagination_parts.append('q=' + query)
    if department:
        pagination_parts.append('department=' + department)
    if status:
        pagination_parts.append('status=' + status)
    if class_id:
        pagination_parts.append('class_id=' + str(class_id))
    pagination_qs = ('&' + '&'.join(pagination_parts)) if pagination_parts else ''

    return {
        'tenant': tenant,
        'classes': classes,
        'sections': sections,
        'selected_class_id': class_id,
        'selected_section': section,
        'staff': page_obj,
        'department_choices': Staff.DEPARTMENT_CHOICES,
        'status_choices': Staff.STATUS_CHOICES,
        'search_query': query,
        'department_filter': department,
        'status_filter': status,
        'class_filter': str(class_id or ''),
        'pagination_qs': pagination_qs,
        'analytics': analytics,
        'logo_url': tenant.school_logo.url if tenant.school_logo else None,
    }
# ========== STAFF PROFILE ==========

@require_tenant_type(['school'])
@require_school_feature('staff_management')
def staff_profile(request, schema_name, staff_id):
    if is_mobile_user_agent(request):
        return redirect('mobile_staff_profile', schema_name=schema_name, staff_id=staff_id)
    context = get_staff_profile_context(request, schema_name, staff_id)
    return render(request, 'tenant/staff_profile.html', context)

@require_tenant_type(['school'])
@require_school_feature('staff_management')
def mobile_staff_profile(request, schema_name, staff_id):
    context = get_staff_profile_context(request, schema_name, staff_id)
    return render(request, 'mobile/staff_profile.html', context)

def get_staff_profile_context(request, schema_name, staff_id):
    tenant = get_tenant(request, schema_name)
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, id=staff_id)
        classes = SchoolClass.objects.filter(is_active=True).order_by('name', 'section')
        sections = classes.values_list('section', flat=True).distinct().order_by('section')
        class_id = request.GET.get('class_id')
        section = request.GET.get('section')
    with schema_context('public'):
        credential = StaffCredential.objects.filter(staff_id=staff.id, schema_name=schema_name).first()
        # STAFF_BIOMETRIC_ADMIN_CONTROL_V1: count devices so the admin
        # can see whether any biometric credential is currently
        # registered for this staff member.
        biometric_device_count = StaffBiometricCredential.objects.filter(
            staff_id=staff.id,
            schema_name=schema_name,
            enabled=True,
        ).count()
    if credential is not None:
        is_school_admin_context = bool(request.session.get('school_admin_authenticated')) and request.session.get('school_admin_schema') == schema_name
        if is_school_admin_context:
            credential.visible_password = credential.visible_password or getattr(credential, 'raw_password', None)
            credential.raw_password = credential.visible_password or getattr(credential, 'raw_password', None)
        else:
            credential.visible_password = None
            credential.raw_password = None

    # ---- Compute assigned classes and class-teacher classes ----
    with schema_context(schema_name):
        assigned_classes = list(ClassSubject.objects.filter(
            teacher=staff, is_active=True
        ).select_related(
            'school_class__wing_category', 'subject',
        ).order_by('school_class__name', 'school_class__section'))
        class_teacher_classes = list(SchoolClass.objects.filter(
            class_teacher=staff, is_active=True
        ).select_related('wing_category').order_by('name', 'section'))

        for cls in assigned_classes:
            cls.display_name = get_class_display_name(cls.school_class, tenant.tenant_type)

        for cls in class_teacher_classes:
            cls.display_name = get_class_display_name(cls, tenant.tenant_type)

        teacher_weekly_timetable = get_teacher_weekly_timetable(staff, tenant.tenant_type)

    return {
        'tenant': tenant,
        'classes': classes,
        'sections': sections,
        'selected_class_id': class_id,
        'selected_section': section,
        'staff': staff,
        'credential': credential,
        'logo_url': tenant.school_logo.url if tenant.school_logo else None,
        'assigned_classes': assigned_classes,
        'class_teacher_classes': class_teacher_classes,
        'teacher_weekly_timetable': teacher_weekly_timetable,
        # STAFF_BIOMETRIC_ADMIN_CONTROL_V1
        'biometric_login_enabled': getattr(staff, 'biometric_login_enabled', True),
        'biometric_device_count': biometric_device_count,
    }

@require_tenant_type(['school'])
@require_school_feature('staff_management')
@require_http_methods(['POST'])
def staff_toggle_status(request, schema_name, staff_id):
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, id=staff_id)
        new_status = request.POST.get('status')
        if new_status not in ['active', 'inactive']:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': 'Invalid status.'}, status=400)
            messages.error(request, 'Invalid status.')
            return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)
        staff.status = new_status
        staff.save(update_fields=['status'])
        if new_status != 'active':
            staff.logout_session()
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'status': staff.status, 'message': 'Staff status updated.'})
    messages.success(request, 'Staff status updated.')
    return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)

@require_tenant_type(['school'])
@require_school_feature('staff_management')
@require_http_methods(['POST'])
def staff_force_logout(request, schema_name, staff_id):
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, id=staff_id)
        staff.logout_session()
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'message': 'Staff account has been logged out.'})
    messages.success(request, 'Staff account has been logged out.')
    return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)

@require_tenant_type(['school'])
@require_school_feature('staff_management')
@require_http_methods(['POST'])
def staff_reset_password(request, schema_name, staff_id):
    new_password = request.POST.get('new_password')
    confirm_password = request.POST.get('confirm_password')

    if not new_password or not confirm_password:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': 'All fields are required.'}, status=400)
        messages.error(request, 'All fields are required.')
        return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)

    with schema_context('public'):
        credential = StaffCredential.objects.filter(staff_id=staff_id, schema_name=schema_name).first()
        if credential is None:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': 'Staff credential not found.'}, status=404)
            messages.error(request, 'Staff credential not found.')
            return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)
        if new_password != confirm_password:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': 'New passwords do not match.'}, status=400)
            messages.error(request, 'New passwords do not match.')
            return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)
        if len(new_password) < 12 or not any(ch.isupper() for ch in new_password) or not any(ch.isdigit() for ch in new_password) or not any(ch in '!@#$%^&*' for ch in new_password):
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': 'Password must contain at least 12 chars, one uppercase, one digit, and one symbol.'}, status=400)
            messages.error(request, 'Password must contain at least 12 chars, one uppercase, one digit, and one symbol.')
            return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)
        credential.set_password(new_password)
        # STAFF_PASSWORD_VISIBILITY_FIX_V1: write both the
        # hashed password and the plaintext visible_password
        # with a direct queryset .update(). The previous
        # credential.save(update_fields=['password',
        # 'visible_password']) call was silently dropping the
        # visible_password column write on some deployments,
        # leaving the admin's staff profile showing the
        # original auto-generated password even though the
        # teacher's login with the new password already worked.
        StaffCredential.objects.filter(pk=credential.pk).update(
            password=credential.password,
            visible_password=new_password,
        )

    # PASSWORD_CHANGE_LOGOUT_V1: log out every active session for
    # the target staff member ONLY. Nobody else is affected. Any
    # other device that is still signed in is forced to
    # re-authenticate with the new password.
    with schema_context(schema_name):
        _staff_to_logout = Staff.objects.filter(id=staff_id).first()
        if _staff_to_logout is not None:
            _staff_to_logout.logout_session()

    _reset_msg = (
        'Password reset successfully. '
        'The staff member has been signed out of all devices.'
    )
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'message': _reset_msg})
    messages.success(request, _reset_msg)
    return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)

def staff_add(request, schema_name):
    tenant = get_tenant(request, schema_name)
    with schema_context(schema_name):
        if request.method == 'POST':
            form = StaffForm(request.POST, request.FILES)
            if form.is_valid():
                staff = form.save()
                credential = staff.ensure_staff_credential(force_new=True)
                password = getattr(credential, 'raw_password', None)
                if password:
                    messages.success(request, f"Staff {staff.full_name} added successfully. Username: {credential.username} | Password: {password}")
                else:
                    messages.success(request, f"Staff {staff.full_name} added successfully. ID: {staff.staff_id}")
                return redirect('staff_list', schema_name=schema_name)
        else:
            form = StaffForm()
        departments = Staff.DEPARTMENT_CHOICES
    context = {
        'tenant': tenant,
        'form': form,
        'departments': departments,
        'logo_url': tenant.school_logo.url if tenant.school_logo else None}
    return render(request, 'tenant/staff_form.html', context)

@require_tenant_type(['school'])
@require_school_feature('staff_management')
def staff_add_mobile(request, schema_name):
    tenant = get_tenant(request, schema_name)
    with schema_context(schema_name):
        if request.method == 'POST':
            form = StaffForm(request.POST, request.FILES)
            if form.is_valid():
                staff = form.save()
                messages.success(request, f"Staff {staff.full_name} added successfully.")
                return redirect('mobile_staff_list', schema_name=schema_name)
        else:
            form = StaffForm()
        departments = Staff.DEPARTMENT_CHOICES
    context = {
        'tenant': tenant,
        'form': form,
        'departments': departments,
        'logo_url': tenant.school_logo.url if tenant.school_logo else None}
    return render(request, 'mobile/staff_form.html', context)

@require_tenant_type(['school'])
@require_school_feature('staff_management')
def staff_edit(request, schema_name, staff_id):
    tenant = get_tenant(request, schema_name)
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, id=staff_id)
        if request.method == 'POST':
            form = StaffForm(request.POST, request.FILES, instance=staff)
            if form.is_valid():
                form.save()
                messages.success(request, f"Staff {staff.full_name} updated successfully.")
                if is_mobile_user_agent(request):
                    return redirect('mobile_staff_profile', schema_name=schema_name, staff_id=staff.id)
                return redirect('staff_profile', schema_name=schema_name, staff_id=staff.id)
        else:
            form = StaffForm(instance=staff)
        departments = Staff.DEPARTMENT_CHOICES
    context = {
        'tenant': tenant,
        'form': form,
        'staff': staff,
        'departments': departments,
        'logo_url': tenant.school_logo.url if tenant.school_logo else None}
    return render(request, 'tenant/staff_form.html', context)

# ========== STAFF SEARCH API ==========

@require_tenant_type(['school'])
@require_school_feature('staff_management')
def staff_search_api(request, schema_name):
    q = request.GET.get('q', '')
    with schema_context(schema_name):
        staff = Staff.objects.filter(
            Q(full_name__icontains=q) |
            Q(staff_id__icontains=q) |
            Q(email__icontains=q) |
            Q(phone__icontains=q)
        )[:10]
        data = [{'id': s.id, 'name': s.full_name, 'staff_id': s.staff_id, 'job_title': s.job_title} for s in staff]
    return JsonResponse(data, safe=False)


# =====================================================================
# STAFF_BIOMETRIC_ADMIN_CONTROL_V1
# ---------------------------------------------------------------------
# Admin-only endpoint: flip Staff.biometric_login_enabled for a single
# staff member from their profile page.
# =====================================================================

@require_tenant_type(['school'])
@require_school_feature('staff_management')
@require_http_methods(['POST'])
def staff_toggle_biometric(request, schema_name, staff_id):
    """Enable / disable biometric login for a specific staff member.

    POST param:
        enabled : "true"/"1"/"yes"/"on"  -> enable
                  anything else           -> disable
    """
    raw = request.POST.get('enabled', '')
    enabled = str(raw).strip().lower() in ('true', '1', 'yes', 'on')

    with schema_context(schema_name):
        staff = get_object_or_404(Staff, id=staff_id)
        staff.biometric_login_enabled = enabled
        staff.save(update_fields=['biometric_login_enabled'])

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'enabled': enabled,
            'message': (
                'Biometric login enabled for this staff member.'
                if enabled else
                'Biometric login disabled — staff can now sign in with '
                'username and password only.'
            ),
        })

    messages.success(
        request,
        'Biometric login updated successfully.' if enabled
        else 'Biometric login disabled for this staff member.'
    )
    return redirect('staff_profile', schema_name=schema_name, staff_id=staff_id)
