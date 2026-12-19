import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta  # TIMETABLE_HARDENING_V1_PHASE3

from django.conf import settings
from django.contrib.auth.hashers import make_password

from django.core.cache import cache
from django.db import connection
from django.db import transaction
from django.contrib import messages
from django.db.models import Count, Q
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context

from axis_saas.models import Notification, SchoolClient, SchoolClass, Staff, StaffBiometricCredential, StaffCredential, Student, StudentAttendance
from axis_saas.utils.timetable_display import get_teacher_weekly_timetable

logger = logging.getLogger(__name__)


def get_client_ip(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')



def staff_login(request):
    portal_error = request.session.pop('staff_portal_error', None)
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        ip_key = f'staff_login_{get_client_ip(request)}'
        blocked_until = cache.get(f'{ip_key}_blocked_until')
        if blocked_until and blocked_until > timezone.now():
            return render(request, 'mobile/staff/login.html', {'error': 'Too many failed login attempts. Please try again in 15 minutes.'})

        attempts = cache.get(ip_key, 0)
        if attempts >= 10:
            # TIMETABLE_HARDENING_V1_PHASE3: django.utils.timezone does
            # not re-export timedelta. Use the stdlib import added at
            # the top of this module instead.
            cache.set(f'{ip_key}_blocked_until', timezone.now() + timedelta(minutes=15), 900)
            return render(request, 'mobile/staff/login.html', {'error': 'Too many failed login attempts. Please try again in 15 minutes.'})

        credential = StaffCredential.objects.filter(username=username).first()
        if credential and credential.is_active and (not credential.locked_until or credential.locked_until <= timezone.now()):
            if credential.check_password(password):
                with schema_context(credential.schema_name):
                    staff = Staff.objects.filter(pk=credential.staff_id).first()
                if staff is None or staff.status != 'active':
                    cache.set(ip_key, attempts + 1, 60)
                    return render(request, 'mobile/staff/login.html', {'error': 'Your staff account is inactive or missing.'})

                with schema_context('public'):
                    tenant = SchoolClient.objects.filter(schema_name=credential.schema_name).first()
                if tenant is None or not tenant.is_channel_enabled('staff_portal'):
                    return render(request, 'mobile/staff/login.html', {
                        'error': 'Your staff portal is suspended. Please contact your school administration.',
                        'biometric_available': False,
                    })

                with schema_context('public'):
                    biometric_enabled = StaffBiometricCredential.objects.filter(
                        staff_id=staff.pk,
                        schema_name=credential.schema_name,
                        enabled=True,
                    ).exists()
                # STAFF_BIOMETRIC_ADMIN_CONTROL_V1: only force biometric when
                # the school admin has left biometric enabled for this
                # specific staff member. If disabled, allow password login
                # to succeed exactly as if no biometric credential existed.
                _staff_biometric_allowed = getattr(
                    staff, 'biometric_login_enabled', True,
                )
                if biometric_enabled and _staff_biometric_allowed:
                    return render(request, 'mobile/staff/login.html', {
                        'error': 'Biometric verification is required for this account. Please use a registered device.',
                        'biometric_available': True,
                    })

                cache.delete(ip_key)
                cache.delete(f'{ip_key}_blocked_until')
                credential.reset_failed_attempts()
                credential.last_login = timezone.now()
                credential.save(update_fields=['last_login', 'failed_attempts', 'locked_until'])

                request.session.flush()
                request.session['school_admin_authenticated'] = False
                request.session['school_admin_schema'] = ''
                request.session['staff_id'] = staff.pk
                request.session['staff_schema_name'] = credential.schema_name
                request.session['staff_username'] = credential.username
                request.session['staff_role'] = staff.role
                request.session['staff_name'] = staff.full_name
                request.session['staff_session_token'] = uuid.uuid4().hex
                request.session.set_expiry(1800)
                request.session.modified = True
                session_keys = cache.get(f'staff_session_keys:{credential.schema_name}:{staff.pk}', [])
                if isinstance(session_keys, str):
                    session_keys = [session_keys]
                session_keys = [k for k in list(session_keys) if k]
                if request.session.session_key:
                    session_keys.append(request.session.session_key)
                cache.set(f'staff_session_keys:{credential.schema_name}:{staff.pk}', list(dict.fromkeys(session_keys)), 1800)
                cache.set(f'staff_online:{credential.schema_name}:{staff.pk}', request.session.session_key, 1800)
                cache.set(f'staff_session_token:{credential.schema_name}:{staff.pk}', request.session['staff_session_token'], 1800)
                return redirect('staff_dashboard')

        cache.set(ip_key, attempts + 1, 60)
        if credential:
            credential.increment_failed_attempts()
        return render(request, 'mobile/staff/login.html', {'error': 'Invalid username or password.'})

    return render(request, 'mobile/staff/login.html', {
        'error': portal_error,
        'biometric_available': True,
    })


def staff_logout(request):
    staff_id = request.session.get('staff_id')
    schema_name = request.session.get('staff_schema_name')
    if staff_id and schema_name:
        try:
            from django_tenants.utils import schema_context
            with schema_context(schema_name):
                staff = Staff.objects.filter(pk=staff_id).first()
                if staff:
                    staff.logout_session()
        except Exception:
            pass
    request.session.flush()
    request.session.pop('school_admin_authenticated', None)
    request.session.pop('school_admin_schema', None)
    request.session.pop('staff_session_token', None)
    request.session.modified = True
    return redirect('staff_login')


def require_staff_login(view_func):
    def wrapped(request, *args, **kwargs):
        staff_id = request.session.get('staff_id')
        schema_name = request.session.get('staff_schema_name')

        if not staff_id or not schema_name:
            return redirect('staff_login')

        with schema_context('public'):
            tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
        if tenant is None or not tenant.is_channel_enabled('staff_portal'):
            request.session.flush()
            request.session['staff_portal_error'] = (
                'Your staff portal is suspended. Please contact your school administration.'
            )
            return redirect('staff_login')

        # LEAVE_MANAGEMENT_HARDENING_V3: never bypass the cached-token
        # check. Previous code short-circuited it entirely when DEBUG
        # was on, which let an attacker guess staff_id.
        session_token = request.session.get('staff_session_token')
        cached_token = (
            cache.get(f'staff_session_token:{schema_name}:{staff_id}')
            if schema_name and staff_id else None
        )
        token_invalid = (
            not session_token
            or cached_token in ('logged_out', None)
            or cached_token != session_token
        )
        if token_invalid:
            request.session.flush()
            return redirect('staff_login')
        return view_func(request, *args, **kwargs)
    return wrapped


def require_staff_feature(feature_key):
    def decorator(view_func):
        def wrapped(request, *args, **kwargs):
            schema_name = request.session.get('staff_schema_name')
            with schema_context('public'):
                tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
            if tenant is None or not tenant.is_channel_enabled('staff_portal') or (
                not isinstance(tenant.enabled_features, list)
                and not tenant.is_feature_enabled(feature_key, 'staff_portal')
            ):
                raise Http404('This staff portal feature is not enabled for this tenant.')
            return view_func(request, *args, **kwargs)
        return wrapped
    return decorator


@require_staff_login
@require_http_methods(['GET'])
@require_staff_feature('staff_profile')
def staff_biometric_setup(request):
    schema_name = request.session['staff_schema_name']
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
    # STAFF_BIOMETRIC_ADMIN_CONTROL_V1: if the school admin disabled
    # biometric for this staff member, do not force the setup page on
    # them — send them straight to the dashboard.
    if not getattr(staff, 'biometric_login_enabled', True):
        return redirect('staff_dashboard')
    return render(request, 'mobile/staff/biometric_setup.html', {'staff': staff})


def staff_accessible_classes(staff, schema_name):
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        classes = SchoolClass.objects.filter(Q(class_teacher=staff) | Q(class_subjects__teacher=staff)).distinct().order_by('name', 'section')
    return classes


@require_staff_login
@require_staff_feature('staff_dashboard')
def staff_dashboard(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
        # Classes where staff is class teacher
        class_teacher_classes = SchoolClass.objects.filter(
            class_teacher=staff, is_active=True
        ).annotate(student_count=Count('students')).order_by('name', 'section')
        # Classes where staff is subject teacher (distinct)
        subject_teacher_classes = SchoolClass.objects.filter(
            class_subjects__teacher=staff, is_active=True
        ).distinct().annotate(student_count=Count('students')).order_by('name', 'section')
        # Combined for total counts.
        #
        # STAFF_DASHBOARD_QSET_COMBINE_FIX_01:
        #   The previous implementation combined two annotated querysets
        #   with `|`:
        #
        #       all_classes = class_teacher_classes | subject_teacher_classes
        #
        #   `subject_teacher_classes` carries `.distinct()` because the
        #   `class_subjects__teacher` M2M join fans out per subject, so
        #   it is flagged as a "unique" query. `class_teacher_classes`
        #   is not. Django's QuerySet.__or__ refuses to merge a unique
        #   query with a non-unique one and raises:
        #
        #       TypeError: Cannot combine a unique query with a
        #                  non-unique query.
        #
        #   We now build a single queryset with Q() and `.distinct()`
        #   on the merged query. Same result set, one SQL query, no
        #   combine step. The two intermediate lists (used by the
        #   template for the "Class Teacher" / "Subject Teacher"
        #   sections) are untouched above.
        all_classes = (
            SchoolClass.objects
            .filter(
                Q(class_teacher=staff) | Q(class_subjects__teacher=staff),
                is_active=True,
            )
            .distinct()
        )
        student_count = Student.objects.filter(school_class__in=all_classes).count()
        today = timezone.localdate()
        attendance_today = StudentAttendance.objects.filter(date=today, school_class__in=all_classes).count()
        notifications = Notification.objects.filter(is_read=False).order_by('-created_at')[:5]

    return render(
        request,
        'mobile/staff/dashboard.html',
        {
            'staff': staff,
            'class_teacher_classes': class_teacher_classes,
            'subject_teacher_classes': subject_teacher_classes,
            'student_count': student_count,
            'attendance_today': attendance_today,
            'notifications': notifications,
            'schema_name': schema_name,
        },
    )
    # TIMETABLE_HARDENING_V1_PHASE3: a second staff_dashboard() lived
    # here. Python keeps the last definition, so that one silently
    # overrode this one. It had no @require_staff_login decorator
    # (reachable without auth) and returned 'classes' in the context
    # instead of the 'class_teacher_classes' / 'subject_teacher_classes'
    # the template expects. Deleted.


@require_staff_login
@require_staff_feature('staff_classes')
def staff_classes(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
        classes = SchoolClass.objects.filter(Q(class_teacher=staff) | Q(class_subjects__teacher=staff)).distinct().order_by('name', 'section')
        classes = list(classes)
        for school_class in classes:
            school_class.student_count = Student.objects.filter(school_class=school_class).count()
    return render(request, 'mobile/staff/classes.html', {'staff': staff, 'classes': classes})


@require_staff_login
@require_staff_feature('staff_classes')
def staff_timetable(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context('public'):
        tenant = get_object_or_404(SchoolClient, schema_name=schema_name)
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
        timetable_entries = get_teacher_weekly_timetable(staff, tenant.tenant_type)
    return render(
        request,
        'mobile/staff/timetable.html',
        {'staff': staff, 'timetable_entries': timetable_entries},
    )


@require_staff_login
@require_staff_feature('staff_classes')
def staff_class_students(request, class_id):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
        school_class = get_object_or_404(SchoolClass, pk=class_id)
        if not (school_class.class_teacher_id == staff.pk or school_class.class_subjects.filter(teacher=staff).exists()):
            return render(request, 'mobile/staff/403.html', status=403)
        students = Student.objects.filter(school_class=school_class).order_by('roll_number')
        today = timezone.localdate()
        attendance_map = dict(
            StudentAttendance.objects.filter(school_class=school_class, date=today).values_list('student_id', 'status')
        )
        for student in students:
            student.attendance_status = attendance_map.get(student.pk, 'present')
    return render(request, 'mobile/staff/class_students.html', {'staff': staff, 'school_class': school_class, 'students': students, 'attendance_map': attendance_map})


@require_staff_login
@require_http_methods(['GET'])
@require_staff_feature('staff_profile')
def staff_profile(request):
    try:
        schema_name = request.session.get('staff_schema_name')
        staff_id = request.session.get('staff_id')
        logger.info('PROFILE - schema_name=%s staff_id=%s', schema_name, staff_id)
        if not schema_name or not staff_id:
            logger.warning('PROFILE - missing schema or staff_id, flushing session')
            request.session.flush()
            return redirect('staff_login')

        from django_tenants.utils import schema_context
        try:
            with schema_context(schema_name):
                staff = Staff.objects.get(pk=staff_id)
        except Exception as e:
            logger.exception('PROFILE - failed to fetch staff: %s', e)
            request.session.flush()
            return redirect('staff_login')

        with schema_context('public'):
            credential = StaffCredential.objects.filter(staff_id=staff.pk, schema_name=schema_name).first()
            biometric_enabled = StaffBiometricCredential.objects.filter(
                staff_id=staff.pk,
                schema_name=schema_name,
                enabled=True,
            ).exists()
        if credential is not None:
            credential.raw_password = None
        try:
            response = render(request, 'mobile/staff/profile.html', {
                'staff': staff,
                'credential': credential,
                'biometric_enabled': biometric_enabled,
            })
            logger.info('PROFILE - render successful, returning response')
            return response
        except Exception as e:
            logger.exception('PROFILE - render failed: %s', e)
            return redirect('staff_dashboard')
    except Exception as e:
        logger.exception('PROFILE - unexpected error: %s', e)
        return redirect('staff_login')


@require_staff_login
@require_http_methods(['POST'])
@require_staff_feature('staff_profile')
def staff_change_password(request):
    """Change the signed-in staff member's portal password.

    Self-service flow (verify_type == 'self_reset'):
        * Requires CNIC + date_of_birth to match the staff record.
        * Old password is NOT required.
        * New password rules: min 8 chars, 1 uppercase, 1 digit, 1 symbol.
    Returns JSON when called via AJAX; otherwise falls back to messages +
    redirect so the plain-HTML form still works without JS.
    """
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context

    new_password = request.POST.get('new_password') or ''
    confirm_password = request.POST.get('confirm_password') or ''
    cnic = (request.POST.get('cnic') or '').strip()
    dob = request.POST.get('date_of_birth') or ''

    is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest'

    def _fail(message, status=400):
        if is_ajax:
            return JsonResponse({'success': False, 'message': message}, status=status)
        messages.error(request, message)
        return redirect('staff_profile_page')

    def _ok(message):
        if is_ajax:
            return JsonResponse({'success': True, 'message': message})
        messages.success(request, message)
        return redirect('staff_profile_page')

    # ---- staff lookup + status check -------------------------------------
    with schema_context(schema_name):
        staff = Staff.objects.filter(pk=request.session['staff_id']).first()
        if staff is None:
            return _fail('Staff account not found.', status=404)
        if staff.status != 'active':
            return _fail(
                'This account is suspended and cannot change password.',
                status=403,
            )

        # ---- identity check (CNIC + DOB) ---------------------------------
        if request.POST.get('verify_type') == 'self_reset':
            cnic_clean = str(cnic).replace('-', '').replace(' ', '').lower()
            staff_cnic_clean = (
                str(staff.cnic).replace('-', '').replace(' ', '').lower()
                if staff.cnic else ''
            )
            cnic_ok = bool(staff_cnic_clean) and staff_cnic_clean == cnic_clean
            dob_ok = (
                bool(staff.date_of_birth)
                and staff.date_of_birth.isoformat() == str(dob)
            )
            if not cnic_ok or not dob_ok:
                return _fail(
                    'Your CNIC and date of birth do not match the staff record.',
                )

    # ---- credential lookup + password rules ------------------------------
    with schema_context('public'):
        credential = StaffCredential.objects.filter(
            staff_id=request.session['staff_id'],
            schema_name=schema_name,
        ).first()

        if not credential:
            return _fail('Portal credential not found.', status=404)

        if new_password != confirm_password:
            return _fail('New passwords do not match.')

        if (
            len(new_password) < 8
            or not any(ch.isupper() for ch in new_password)
            or not any(ch.isdigit() for ch in new_password)
            or not any(ch in '!@#$%^&*' for ch in new_password)
        ):
            return _fail(
                'Password must contain at least 8 chars, one uppercase, '
                'one digit, and one symbol.'
            )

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
    # THIS staff member only. Nobody else is affected. Any other
    # device that is still signed in is forced to re-authenticate
    # with the new password.
    with schema_context(schema_name):
        _staff_to_logout = Staff.objects.filter(
            pk=request.session.get('staff_id'),
        ).first()
        if _staff_to_logout is not None:
            _staff_to_logout.logout_session()

    _ok_msg = (
        'Password updated successfully. '
        'You have been signed out of all devices; please sign in '
        'again with your new password.'
    )
    if is_ajax:
        return JsonResponse({
            'success': True,
            'message': _ok_msg,
            'redirect': '/portal/staff/login/',
        })
    messages.success(request, _ok_msg)
    return redirect('staff_login')


@require_staff_login
@require_http_methods(['GET'])
@require_staff_feature('staff_notifications')
def staff_notifications(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        notifications = Notification.objects.all().order_by('-created_at')
    return render(request, 'mobile/staff/notifications.html', {'notifications': notifications})


@require_staff_login
@require_http_methods(['GET'])
@require_staff_feature('staff_more')
def staff_more(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = Staff.objects.get(pk=request.session['staff_id'])
        notifications_count = Notification.objects.filter(is_read=False).count()
        # ATTENDANCE_SYSTEM_REBUILD_V1_FIX: the "Mark Attendance" link in
        # mobile/staff/more.html is only rendered for class teachers.
        is_class_teacher = SchoolClass.objects.filter(
            class_teacher=staff, is_active=True,
        ).exists()
    return render(request, 'mobile/staff/more.html', {
        'staff': staff,
        'notifications_count': notifications_count,
        'is_class_teacher': is_class_teacher,
    })


@require_staff_login
@require_http_methods(['POST'])
@require_staff_feature('staff_notifications')
def staff_mark_notification_read(request, notif_id):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        notification = get_object_or_404(Notification, pk=notif_id)
        notification.is_read = True
        notification.save(update_fields=['is_read'])
    return JsonResponse({'success': True})


@require_staff_login
@require_staff_feature('staff_classes')
def staff_student_profile(request, student_id):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
        student = get_object_or_404(Student, pk=student_id)
        if student.school_class and not (student.school_class.class_teacher_id == staff.pk or student.school_class.class_subjects.filter(teacher=staff).exists()):
            return render(request, 'mobile/staff/403.html', status=403)
        attendance_summary = StudentAttendance.objects.filter(student=student).order_by('-date')[:10]
    return render(request, 'mobile/staff/student_profile.html', {'staff': staff, 'student': student, 'attendance_summary': attendance_summary})


@require_staff_login
@require_staff_feature('staff_classes')
def staff_api_classes(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = Staff.objects.get(pk=request.session['staff_id'])
        classes = SchoolClass.objects.filter(Q(class_teacher=staff) | Q(class_subjects__teacher=staff)).distinct().annotate(student_count=Count('students')).order_by('name', 'section')
        payload = [
            {'id': cls.pk, 'name': str(cls), 'student_count': cls.student_count}
            for cls in classes
        ]
    return JsonResponse({'classes': payload})


@require_staff_login
@require_staff_feature('staff_profile')
def staff_api_profile(request):
    schema_name = request.session['staff_schema_name']
    from django_tenants.utils import schema_context
    with schema_context(schema_name):
        staff = get_object_or_404(Staff, pk=request.session['staff_id'])
    return JsonResponse({'id': staff.pk, 'name': staff.full_name, 'role': staff.role, 'email': staff.email, 'phone': staff.phone})