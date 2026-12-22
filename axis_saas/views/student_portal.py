import secrets
import uuid
import calendar
from datetime import timedelta
from functools import wraps
from collections import Counter, defaultdict

from django.core.cache import cache
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache
from django_tenants.utils import schema_context

from axis_saas.models import (
    FeeRecord,
    SchoolClient,
    Student,
    StudentAttendance,
    StudentCredential,
    StudentBiometricCredential,
)


def get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    return forwarded.split(',')[0].strip() if forwarded else request.META.get('REMOTE_ADDR', 'unknown')


def require_student_login(view_func):
    def wrapped(request, *args, **kwargs):
        student_id = request.session.get('student_id')
        schema_name = request.session.get('student_schema_name')
        if not student_id or not schema_name:
            return redirect('student_login')
        with schema_context('public'):
            tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
        if tenant is None or not tenant.is_student_portal_enabled():
            request.session.flush()
            request.session['student_portal_error'] = 'The student portal is suspended. Please contact school administration.'
            return redirect('student_login')
        token = request.session.get('student_session_token')
        cached = cache.get(f'student_session_token:{schema_name}:{student_id}')
        if not token or cached in ('logged_out', None) or cached != token:
            request.session.flush()
            return redirect('student_login')
        return view_func(request, *args, **kwargs)
    return wrapped


def require_student_feature(feature_key):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            schema_name = request.session.get('student_schema_name')
            with schema_context('public'):
                tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
            if tenant is None or not tenant.is_student_portal_enabled():
                request.session.flush()
                return redirect('student_login')
            if isinstance(tenant.enabled_features, list):
                feature_enabled = (
                    tenant.is_feature_enabled('attendance_management')
                    if feature_key == 'student_attendance'
                    else bool(tenant.enabled_features)
                )
                if not feature_enabled:
                    raise Http404('This student portal feature is not enabled for this tenant.')
            else:
                if (
                    isinstance(tenant.enabled_features, dict)
                    and 'student_portal' in tenant.enabled_features
                ):
                    feature_enabled = tenant.is_feature_enabled(feature_key, 'student_portal')
                elif feature_key == 'student_attendance':
                    feature_enabled = tenant.is_student_attendance_enabled()
                else:
                    feature_enabled = (
                        tenant.is_feature_enabled('students', 'desktop')
                        or tenant.is_feature_enabled('students', 'mobile')
                    )
                if not feature_enabled:
                    raise Http404('This student portal feature is not enabled for this tenant.')
            return view_func(request, *args, **kwargs)
        return wrapped
    return decorator


@never_cache
def student_login(request):
    portal_error = request.session.pop('student_portal_error', None)
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        ip_key = f'student_login_{get_client_ip(request)}'
        blocked_until = cache.get(f'{ip_key}_blocked_until')
        if blocked_until and blocked_until > timezone.now():
            return render(request, 'mobile/student/login.html', {'error': 'Too many failed login attempts. Please try again in 15 minutes.', 'biometric_available': True})
        attempts = cache.get(ip_key, 0)
        if attempts >= 10:
            cache.set(f'{ip_key}_blocked_until', timezone.now() + timedelta(minutes=15), 900)
            return render(request, 'mobile/student/login.html', {'error': 'Too many failed login attempts.', 'biometric_available': True})

        credential = StudentCredential.objects.filter(username=username).first()
        if credential and credential.is_active and (
            not credential.locked_until or credential.locked_until <= timezone.now()
        ) and credential.check_password(password):
            with schema_context(credential.schema_name):
                student = Student.objects.filter(pk=credential.student_id).first()
            if student is None or student.status != 'active':
                cache.set(ip_key, cache.get(ip_key, 0) + 1, 60)
                return render(request, 'mobile/student/login.html', {'error': 'Your student account is inactive or missing.', 'biometric_available': True})
            with schema_context('public'):
                tenant = SchoolClient.objects.filter(schema_name=credential.schema_name).first()
                biometric_enabled = StudentBiometricCredential.objects.filter(
                    student_id=student.pk,
                    schema_name=credential.schema_name,
                    enabled=True,
                ).exists()
            if tenant is None or not tenant.is_student_portal_enabled():
                return render(request, 'mobile/student/login.html', {'error': 'The student portal is suspended.', 'biometric_available': False})
            if biometric_enabled and getattr(student, 'biometric_login_enabled', True):
                return render(request, 'mobile/student/login.html', {
                    'error': 'Biometric verification is required. Please use a registered device.',
                    'biometric_available': True,
                })

            cache.delete(ip_key)
            cache.delete(f'{ip_key}_blocked_until')
            credential.reset_failed_attempts()
            credential.last_login = timezone.now()
            credential.save(update_fields=['last_login', 'failed_attempts', 'locked_until'])
            request.session.flush()
            request.session['student_id'] = student.pk
            request.session['student_schema_name'] = credential.schema_name
            request.session['student_username'] = credential.username
            request.session['student_name'] = student.name
            request.session['student_session_token'] = uuid.uuid4().hex
            request.session.set_expiry(1800)
            cache.set(f'student_session_token:{credential.schema_name}:{student.pk}', request.session['student_session_token'], 1800)
            return redirect('student_dashboard')

        cache.set(ip_key, cache.get(ip_key, 0) + 1, 60)
        if credential:
            credential.increment_failed_attempts()
        return render(request, 'mobile/student/login.html', {'error': 'Invalid username or password.', 'biometric_available': True})
    return render(request, 'mobile/student/login.html', {'error': portal_error, 'biometric_available': True})


@never_cache
def student_logout(request):
    student_id = request.session.get('student_id')
    schema_name = request.session.get('student_schema_name')
    if student_id and schema_name:
        cache.set(f'student_session_token:{schema_name}:{student_id}', 'logged_out', 1800)
    request.session.flush()
    return redirect('student_login')


@never_cache
@require_student_login
@require_http_methods(['GET'])
@require_student_feature('student_profile')
def student_biometric_setup(request):
    schema_name = request.session['student_schema_name']
    with schema_context(schema_name):
        student = get_object_or_404(Student, pk=request.session['student_id'])
    if not getattr(student, 'biometric_login_enabled', True):
        return redirect('student_dashboard')
    return render(request, 'mobile/student/biometric_setup.html', {'student': student})


@never_cache
@require_student_login
@require_student_feature('student_dashboard')
def student_dashboard(request):
    schema_name = request.session['student_schema_name']
    with schema_context(schema_name):
        student = get_object_or_404(Student, pk=request.session['student_id'])
        fee_records = list(FeeRecord.objects.filter(student=student).order_by('-year', '-month')[:6])
        all_fee_records = FeeRecord.objects.filter(student=student)
        today = timezone.localdate()
        attendance_today = StudentAttendance.objects.filter(student=student, date=today).first()
        total_fee = sum((record.total_amount for record in all_fee_records), 0)
        paid_fee = sum((record.paid_amount for record in all_fee_records), 0)
    with schema_context('public'):
        tenant = SchoolClient.objects.filter(schema_name=schema_name).first()
    attendance_enabled = bool(
        tenant and tenant.is_student_attendance_enabled()
    )
    attendance_context = (
        _student_attendance_context(request, student, schema_name)
        if attendance_enabled else {}
    )
    return render(request, 'mobile/student/dashboard.html', {
        'student': student,
        'fee_records': fee_records,
        'attendance_today': attendance_today,
        'total_fee': total_fee,
        'paid_fee': paid_fee,
        'pending_fee': total_fee - paid_fee,
        'schema_name': schema_name,
        'attendance_context': attendance_context,
        'student_attendance_enabled': attendance_enabled,
    })


@never_cache
@require_student_login
@require_http_methods(['GET'])
@require_student_feature('student_profile')
def student_profile(request):
    schema_name = request.session['student_schema_name']
    with schema_context(schema_name):
        student = get_object_or_404(Student, pk=request.session['student_id'])
    with schema_context('public'):
        credential = StudentCredential.objects.filter(
            student_id=student.pk,
            schema_name=schema_name,
        ).first()
        biometric_enabled = StudentBiometricCredential.objects.filter(
            student_id=student.pk,
            schema_name=schema_name,
            enabled=True,
        ).exists()
    return render(request, 'mobile/student/profile.html', {
        'student': student,
        'credential': credential,
        'biometric_enabled': biometric_enabled,
    })


def _student_attendance_context(request, student, schema_name):
    today = timezone.localdate()
    month_value = (request.GET.get('month') or today.strftime('%Y-%m')).strip()
    try:
        year, month = (int(part) for part in month_value.split('-', 1))
        if month < 1 or month > 12 or year < 2000 or year > today.year + 1:
            raise ValueError
    except (TypeError, ValueError):
        raise Http404('Invalid attendance month.')

    first_day = today.replace(year=year, month=month, day=1)
    last_day = today.replace(year=year, month=month, day=calendar.monthrange(year, month)[1])
    with schema_context(schema_name):
        records = list(
            StudentAttendance.objects
            .filter(student_id=student.pk, date__gte=first_day, date__lte=last_day)
            .select_related('school_class', 'teacher', 'marked_by', 'period_timetable')
            .order_by('-date', 'period_order')
        )

    by_date = defaultdict(list)
    for record in records:
        by_date[record.date].append(record)

    days = []
    status_counts = Counter()
    summary_record_count = 0
    for day, day_records in sorted(by_date.items(), reverse=True):
        full_day_record = next((row for row in day_records if row.period_order is None), None)
        summary_records = [full_day_record] if full_day_record else [
            row for row in day_records if row.period_order is not None
        ]
        day_counts = Counter(row.status for row in summary_records)
        status_counts.update(day_counts)
        summary_record_count += len(summary_records)
        day_eligible = sum(day_counts[key] for key in ('present', 'late', 'half_day', 'absent'))
        day_points = day_counts['present'] + day_counts['late'] + day_counts['half_day'] * 0.5
        days.append({
            'date': day,
            'weekday': day.strftime('%A'),
            'records': day_records,
            'full_day': full_day_record,
            'period_records': [row for row in day_records if row.period_order is not None],
            'summary_records': summary_records,
            'present_count': day_counts['present'],
            'absent_count': day_counts['absent'],
            'late_count': day_counts['late'],
            'half_day_count': day_counts['half_day'],
            'day_rate': round(day_points / day_eligible * 100) if day_eligible else None,
        })

    eligible = sum(status_counts[key] for key in ('present', 'late', 'half_day', 'absent'))
    attendance_points = (
        status_counts['present']
        + status_counts['late']
        + (status_counts['half_day'] * 0.5)
    )
    return {
        'attendance_month': month_value,
        'attendance_month_label': first_day.strftime('%B %Y'),
        'attendance_previous_month': (
            (first_day - timedelta(days=1)).strftime('%Y-%m')
        ),
        'attendance_next_month': (
            (last_day + timedelta(days=1)).strftime('%Y-%m')
        ),
        'attendance_days': days,
        'attendance_record_count': len(records),
        'attendance_mark_count': summary_record_count,
        'attendance_day_count': len(days),
        'attendance_status_counts': status_counts,
        'attendance_present': status_counts['present'],
        'attendance_absent': status_counts['absent'],
        'attendance_late': status_counts['late'],
        'attendance_half_day': status_counts['half_day'],
        'attendance_excused': status_counts['excused'],
        'attendance_holiday': status_counts['holiday'],
        'attendance_rate': round(attendance_points / eligible * 100, 1) if eligible else None,
        'attendance_has_data': bool(records),
    }


@never_cache
@require_student_login
@require_student_feature('student_attendance')
def student_attendance(request):
    schema_name = request.session['student_schema_name']
    with schema_context(schema_name):
        student = get_object_or_404(Student, pk=request.session['student_id'])
    context = _student_attendance_context(request, student, schema_name)
    return render(request, 'mobile/student/attendance.html', {'student': student, **context})


@never_cache
@require_student_login
@require_http_methods(['GET'])
@require_student_feature('student_attendance')
def student_attendance_api(request):
    schema_name = request.session['student_schema_name']
    with schema_context(schema_name):
        student = get_object_or_404(Student, pk=request.session['student_id'])
    context = _student_attendance_context(request, student, schema_name)
    return JsonResponse({
        'ok': True,
        'student': {
            'id': student.pk,
            'name': student.name,
            'roll_number': student.roll_number,
        },
        'month': context['attendance_month'],
        'summary': {
            'days_recorded': context['attendance_day_count'],
            'attendance_rate': context['attendance_rate'],
            'present': context['attendance_present'],
            'absent': context['attendance_absent'],
            'late': context['attendance_late'],
            'half_day': context['attendance_half_day'],
            'excused': context['attendance_excused'],
            'holiday': context['attendance_holiday'],
        },
        'days': [{
            'date': day['date'].isoformat(),
            'weekday': day['weekday'],
            'records': [{
                'period': row.period_order,
                'status': row.status,
                'status_display': row.get_status_display(),
                'source': row.source,
                'remarks': row.remarks,
                'class': str(row.school_class) if row.school_class else '',
                'marked_by': row.marked_by.full_name if row.marked_by else (
                    row.teacher.full_name if row.teacher else ''
                ),
            } for row in day['records']],
        } for day in context['attendance_days']],
    })
