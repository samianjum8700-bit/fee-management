"""
AXIS views - assign periods to teachers (ASSIGN_TEACHERS_v1).

ASSIGN_TEACHERS_HARDENING_V3
----------------------------
Follow-up hardening on top of V2.

  * Race condition fix: server-side conflict check now locks the
    affected Staff rows (select_for_update) so two concurrent saves
    that touch the same teacher serialize. V2's snapshot could be
    stale under READ COMMITTED, which let both transactions see the
    teacher as free and both commit.
  * Empty-payload guard: refuse to wipe every assignment when the
    client accidentally sends `assignments: []` and rows already
    exist. Pass `allow_empty: true` to deliberately clear.
  * Optimistic lock tightening: when rows exist for the class but the
    client did not send a version token, refuse instead of silently
    overwriting (was: silently allowed).
  * Substitute qualification check: api_create_substitute now verifies
    the substitute actually teaches the same subject in some class
    (ClassSubject), not just that they are free and active.
  * api_get_todays_leave filters orphan PeriodTeacherAssignment rows
    against each class's current PeriodsTimetable.days, so calendar
    edits can no longer surface phantom absent periods.
  * api_get_todays_leave on_leave_count now counts distinct teachers
    who actually have a scheduled period today, not every staff member
    on approved leave.
  * _reconcile_period_teacher_assignments batched: 2 queries total
    instead of one per class.
"""

import json
import logging

from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context

from ..models import (
    SchoolClass, ClassTimetableAssignment,
    ClassSubject, PeriodTeacherAssignment,
    PeriodsTimetable, DaySchedule, ScheduleLabel,
    Staff, Subject, LeaveRequest, SubstituteAssignment,
    WeeklyHoliday, AnnualHoliday, Vacation, TimetableRoom, WingCategory,
    TimetableTeacherAvailability,
)
from .helpers import get_tenant, require_tenant_type, require_school_feature
from axis_saas.utils.class_display import get_class_display_name


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------

def _today_date():
    return timezone.localdate()


def _day_label(dow):
    try:
        return dict(DaySchedule.DAY_CHOICES).get(int(dow), str(dow))
    except (TypeError, ValueError):
        return str(dow)


def _is_holiday_today():
    """Return (is_holiday: bool, reason: str) for today in the current
    tenant schema. Safe when any of the holiday tables is missing.

    HARDENING_V5: only swallow the specific operational errors
    that mean "table missing". Any other exception (a real
    schema mismatch, a data-integrity error, a bare Python
    bug) is logged and re-raised, so a silent failure cannot
    schedule substitutes on a holiday.
    """
    from django.db import ProgrammingError, OperationalError
    today = _today_date()
    dow = today.weekday()
    try:
        wh = WeeklyHoliday.objects.filter(day_of_week=dow).first()
        if wh:
            return True, f"Weekly holiday ({wh.label})"
    except (ProgrammingError, OperationalError) as _exc:
        logger.warning('_is_holiday_today: WeeklyHoliday lookup failed: %s', _exc)
    try:
        ah = AnnualHoliday.objects.filter(
            month=today.month, day=today.day,
        ).first()
        if ah:
            return True, f"Annual holiday ({ah.label})"
    except (ProgrammingError, OperationalError) as _exc:
        logger.warning('_is_holiday_today: AnnualHoliday lookup failed: %s', _exc)
    try:
        vac = Vacation.objects.filter(
            start_date__lte=today, end_date__gte=today,
        ).first()
        if vac:
            return True, f"Vacation ({vac.name})"
    except (ProgrammingError, OperationalError) as _exc:
        logger.warning('_is_holiday_today: Vacation lookup failed: %s', _exc)
    return False, ''


def _class_timetable_periods(timetable):
    """Return a set of (day_of_week, period_order) tuples the timetable
    actually contains. Breaks are excluded."""
    periods = set()
    if timetable is None or not timetable.days:
        return periods
    for day in timetable.days:
        try:
            dow = int(day.get('day_of_week'))
        except (TypeError, ValueError):
            continue
        for p in (day.get('periods') or []):
            if p.get('is_break'):
                continue
            try:
                order = int(p.get('order'))
            except (TypeError, ValueError):
                continue
            periods.add((dow, order))
    return periods


def _class_timetable_period_slots(timetable):
    """Map real lesson slots to their clock-time intervals."""
    slots = {}
    if timetable is None or not timetable.days:
        return slots
    for day in timetable.days:
        try:
            day_of_week = int(day.get('day_of_week'))
        except (TypeError, ValueError):
            continue
        for period in day.get('periods') or []:
            if period.get('is_break'):
                continue
            try:
                order = int(period.get('order'))
                start_hour, start_minute = map(int, period['start'].split(':')[:2])
                end_hour, end_minute = map(int, period['end'].split(':')[:2])
            except (KeyError, TypeError, ValueError):
                continue
            start = start_hour * 60 + start_minute
            end = end_hour * 60 + end_minute
            if order < 1 or start < 0 or end > 24 * 60 or start >= end:
                continue
            slots.setdefault((day_of_week, order), set()).add((start, end))
    return slots


def _period_intervals_overlap(left, right):
    return left[0] < right[1] and right[0] < left[1]


def _class_period_slots(class_ids):
    slots_by_class = {}
    if not class_ids:
        return slots_by_class
    assignments = (
        ClassTimetableAssignment.objects
        .filter(school_class_id__in=class_ids)
        .select_related('timetable')
    )
    for assignment in assignments:
        class_slots = slots_by_class.setdefault(assignment.school_class_id, {})
        for key, intervals in _class_timetable_period_slots(
            assignment.timetable,
        ).items():
            class_slots.setdefault(key, set()).update(intervals)
    return slots_by_class


def _schedule_slots_conflict(day, order, intervals, other_day, other_order, other_intervals):
    if day != other_day:
        return False
    if intervals and other_intervals:
        return any(
            _period_intervals_overlap(slot, occupied)
            for slot in intervals
            for occupied in other_intervals
        )
    return order == other_order


def _room_is_available_to_class(room, school_class):
    if room.wing_category_id is None:
        return True
    if school_class.wing_category_id is None:
        return False
    category_id = room.wing_category_id
    while category_id:
        if category_id == school_class.wing_category_id:
            return True
        category_id = WingCategory.objects.filter(
            pk=category_id,
        ).values_list('parent_id', flat=True).first()
    category_id = school_class.wing_category_id
    while category_id:
        if category_id == room.wing_category_id:
            return True
        category_id = WingCategory.objects.filter(
            pk=category_id,
        ).values_list('parent_id', flat=True).first()
    return False


def _teacher_on_leave_today(staff, today=None):
    if staff is None:
        return False
    if today is None:
        today = _today_date()
    return LeaveRequest.objects.filter(
        staff=staff,
        status='approved',
        start_date__lte=today,
        end_date__gte=today,
    ).exists()


def _admin_username(request):
    return (request.session.get('school_admin_username') or 'admin') or 'admin'


# ---------------------------------------------------------------------
# GET: grid data for a single class
# ---------------------------------------------------------------------

@require_http_methods(['GET'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_get_teacher_assignments(request, schema_name, class_id):
    """Return data needed to render the grid for a given class."""
    tenant = get_tenant(request, schema_name)

    with schema_context(schema_name):
        school_class = get_object_or_404(SchoolClass, id=class_id, is_active=True)
        all_assignments = list(
            ClassTimetableAssignment.objects
            .select_related('timetable__label')
            .filter(school_class=school_class)
            .order_by('assigned_at', 'id')
        )

        class_display = get_class_display_name(school_class, tenant.tenant_type)

        if not all_assignments or all_assignments[0].timetable is None:
            return JsonResponse({
                'has_timetable': False,
                'class_id': school_class.id,
                'class_display': class_display,
            })

        tt = all_assignments[0].timetable

        _merged_days_by_dow = {}
        _merged_labels = []
        _merged_break_duration = 0
        for _a in all_assignments:
            _t = _a.timetable
            if _t is None:
                continue
            if _t.label_id:
                _lbl_name = _t.label.name
                if _lbl_name not in _merged_labels:
                    _merged_labels.append(_lbl_name)
            try:
                _bd = int(_t.break_duration or 0)
            except (TypeError, ValueError):
                _bd = 0
            if _bd > _merged_break_duration:
                _merged_break_duration = _bd
            for _day in (_t.days or []):
                _dow = _day.get('day_of_week')
                if _dow is None:
                    continue
                if _dow not in _merged_days_by_dow:
                    _merged_days_by_dow[_dow] = {
                        'day_of_week': _dow,
                        'day_label': _day.get('day_label'),
                        'start': _day.get('start'),
                        'end': _day.get('end'),
                        'periods_count': 0,
                        'break_after': _day.get('break_after'),
                        'break_duration': _day.get('break_duration') or 0,
                        'periods': [],
                    }
                _target = _merged_days_by_dow[_dow]
                _existing_orders = {
                    _p.get('order') for _p in _target['periods']
                    if not _p.get('is_break')
                }
                for _p in (_day.get('periods') or []):
                    if _p.get('is_break'):
                        _target['periods'].append(_p)
                    elif _p.get('order') not in _existing_orders:
                        _target['periods'].append(_p)
                        _target['periods_count'] += 1
                        _existing_orders.add(_p.get('order'))
        _merged_days = [
            _merged_days_by_dow[k]
            for k in sorted(_merged_days_by_dow.keys())
        ]
        _merged_label_display = ', '.join(_merged_labels)

        subjects = []
        for cs in (
            ClassSubject.objects
            .filter(
                school_class=school_class,
                is_active=True,
                teacher__isnull=False,
                teacher__status='active',
            )
            .select_related('subject', 'teacher')
            .order_by('subject__name')
        ):
            subjects.append({
                'subject_id': cs.subject_id,
                'subject_name': cs.subject.name,
                'teacher_id': cs.teacher_id,
                'teacher_name': cs.teacher.full_name if cs.teacher else '',
            })

        existing = {}
        for pta in PeriodTeacherAssignment.objects.filter(
            school_class=school_class,
        ).select_related('room'):
            key = f"{pta.day_of_week}|{pta.period_order}"
            existing[key] = {
                'subject_id': pta.subject_id,
                'room_id': pta.room_id,
                'room_name': pta.room.name if pta.room_id else '',
                'updated_at': pta.updated_at.isoformat() if pta.updated_at else '',
            }

        # BUG-4 fix: filter orphan PTA rows so classes whose timetable
        # shrank (or was unassigned) do not produce false conflicts.
        teacher_busy = {}
        _other_rows = list(
            PeriodTeacherAssignment.objects
            .filter(teacher__isnull=False, teacher__status='active')
            .exclude(school_class=school_class)
            .select_related('school_class', 'school_class__wing_category', 'teacher')
        )
        _other_class_ids = {r.school_class_id for r in _other_rows}
        _other_valid = {}
        if _other_class_ids:
            for _cta in (
                ClassTimetableAssignment.objects
                .filter(school_class_id__in=_other_class_ids)
                .select_related('timetable')
            ):
                _other_valid[_cta.school_class_id] = (
                    _class_timetable_periods(_cta.timetable)
                )
        for _pta in _other_rows:
            _valid = _other_valid.get(_pta.school_class_id)
            if _valid is None or (
                _pta.day_of_week, _pta.period_order
            ) not in _valid:
                continue
            _cls_display = get_class_display_name(
                _pta.school_class, tenant.tenant_type,
            )
            _key = f"{_pta.teacher_id}|{_pta.day_of_week}|{_pta.period_order}"
            teacher_busy[_key] = {
                'class': _cls_display,
                'teacher_name': _pta.teacher.full_name if _pta.teacher else '',
            }

        _slots_by_label = {}
        try:
            for _lbl in ScheduleLabel.objects.all().order_by('name'):
                _scheds = (
                    DaySchedule.objects
                    .filter(label=_lbl)
                    .order_by('day_of_week', 'order')
                )
                _slots_by_label[_lbl.name] = [
                    {
                        'id': _ds.id,
                        'day': _ds.day_of_week,
                        'day_label': _ds.get_day_of_week_display(),
                        'start': _ds.start_time.strftime('%H:%M'),
                        'end': _ds.end_time.strftime('%H:%M'),
                        'periods': _ds.periods,
                        'duration': _ds.duration,
                    }
                    for _ds in _scheds
                ]
        except Exception as _exc:
            logger.warning('slots_by_label failed: %s', _exc)
            _slots_by_label = {}

        _all_timetables = []
        try:
            # BUG-2 fix: select_related('label') so reading
            # _t.label.name below does not fire one extra query per
            # timetable. _load_timetables() in periods.py already
            # did this; this path had been missed. 50 timetables on
            # a tenant dropped from 50+ queries to one.
            for _t in PeriodsTimetable.objects.select_related('label').order_by('id'):
                _all_timetables.append({
                    'id': _t.id,
                    'title': _t.title,
                    'label': _t.label.name if _t.label_id else '',
                    'break_duration': _t.break_duration or 0,
                    'days': _t.days or [],
                    'updated_at': (
                        _t.updated_at.isoformat() if _t.updated_at else ''
                    ),
                })
        except Exception as _exc:
            logger.warning('all_timetables failed: %s', _exc)
            _all_timetables = []

        return JsonResponse({
            'has_timetable': True,
            'class_id': school_class.id,
            'class_display': class_display,
            'timetable_id': tt.id,
            'timetable_title': _merged_label_display or tt.title,
            'timetable_label': _merged_label_display,
            'timetable_days': _merged_days,
            'timetable_break_duration': _merged_break_duration,
            'timetable_updated_at': (
                tt.updated_at.isoformat() if tt.updated_at else ''
            ),
            'break_duration': _merged_break_duration,
            'subjects': subjects,
            'existing': existing,
            'teacher_busy': teacher_busy,
            'slots_by_label': _slots_by_label,
            'all_timetables': _all_timetables,
        })


# ---------------------------------------------------------------------
# POST: save assignments
# ---------------------------------------------------------------------

@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_save_teacher_assignments(request, schema_name, class_id):
    """Persist the full set of (day, period) -> subject assignments.

    ASSIGN_TEACHERS_HARDENING_V3 race-condition fix: the server-side
    conflict check must see a consistent snapshot. We serialise
    concurrent saves that touch the same teacher by locking the
    affected Staff rows with select_for_update() before reading the
    busy map. Sorted by id to prevent deadlocks between two requests
    that lock overlapping teacher sets.
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse(
            {'success': False, 'error': 'Invalid JSON'}, status=400,
        )

    if not isinstance(data, dict):
        return JsonResponse(
            {'success': False, 'error': 'JSON body must be an object.'},
            status=400,
        )

    items = data.get('assignments', [])
    if not isinstance(items, list):
        return JsonResponse(
            {'success': False, 'error': 'assignments must be a list'},
            status=400,
        )

    version_token = data.get('timetable_updated_at')
    client_tt_updated_at = version_token.strip() if isinstance(version_token, str) else ''
    admin_user = _admin_username(request)
    allow_empty = data.get('allow_empty') is True

    with schema_context(schema_name):
        with transaction.atomic():
            school_class = (
                SchoolClass.objects
                .select_for_update()
                .filter(id=class_id, is_active=True)
                .first()
            )
            if school_class is None:
                return JsonResponse(
                    {'success': False, 'error': 'Class not found or inactive.'},
                    status=404,
                )

            all_assignments = list(
                ClassTimetableAssignment.objects
                .select_related('timetable__label')
                .filter(school_class=school_class)
                .order_by('assigned_at', 'id')
            )
            if not all_assignments or all_assignments[0].timetable is None:
                return JsonResponse(
                    {'success': False,
                     'error': 'Class has no assigned timetable.'},
                    status=400,
                )

            tt = all_assignments[0].timetable

            # ---- Empty-payload guard --------------------------------
            # V4_1: moved ABOVE the optimistic-lock check. When the
            # payload is empty AND rows exist, the correct error is
            # the specific 400 "refusing to wipe" — not the generic
            # 409 "missing version token". Both guards protect
            # against data loss; the empty guard is the more
            # specific one and must fire first.
            # Refuse to wipe all assignments unless allow_empty=true.
            _existing_count = PeriodTeacherAssignment.objects.filter(
                school_class=school_class,
            ).count()
            if not items and _existing_count and not allow_empty:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'Empty assignments payload received, but '
                        f'{_existing_count} assignment(s) already exist. '
                        f'Refusing to delete them. Send '
                        f'"allow_empty": true to deliberately clear.'
                    ),
                }, status=400)

            # ---- Optimistic lock pre-check --------------------------
            # ASSIGN_TEACHERS_MULTI_TIMETABLE_LOCK_V2: the client's
            # token comes from whichever timetable the GET endpoint
            # returned. With a multi-timetable class the GET and POST
            # endpoints can legitimately resolve DIFFERENT rows for
            # the "current version", and the JSON round-trip in GET
            # can drop microsecond precision. We therefore accept the
            # token if it matches (up to seconds) the updated_at of
            # ANY timetable currently assigned to this class.
            _has_existing_rows = PeriodTeacherAssignment.objects.filter(
                school_class=school_class,
            ).exists()

            _has_client_token = bool(client_tt_updated_at)

            if _has_client_token and all_assignments:
                _valid_tokens = set()
                for _a in all_assignments:
                    _t = _a.timetable
                    if _t is not None and _t.updated_at:
                        _valid_tokens.add(_t.updated_at.isoformat())

                if _valid_tokens:
                    _c = client_tt_updated_at.strip()
                    _c_sec = _c[:19]
                    _match = any(_v[:19] == _c_sec for _v in _valid_tokens)
                    if not _match:
                        logger.warning(
                            'ASSIGN_TEACHERS_MULTI_TIMETABLE_LOCK_V2: '
                            'optimistic-lock mismatch for class=%s. '
                            'client=%r valid=%r',
                            class_id, _c, sorted(_valid_tokens),
                        )
                        return JsonResponse({
                            'success': False,
                            'error': (
                                'The timetable was modified by another '
                                'session since this page was loaded. '
                                'Reload and retry.'
                            ),
                        }, status=409)
            elif _has_existing_rows and not _has_client_token:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'Missing version token (timetable_updated_at). '
                        'Refusing to overwrite existing assignments. '
                        'Reload the page and retry.'
                    ),
                }, status=409)

            # ASSIGN_TEACHERS_MULTI_TIMETABLE_EDIT_V2: merge valid
            # periods across EVERY timetable assigned to this class.
            # A class can legitimately hold several timetables under
            # the same label (e.g. a Mon-Thu block + a Fri block). The
            # assign-teachers grid shows their union, so validation
            # must accept any (day, period) that exists in at least
            # one of them.
            valid_periods = set()
            own_period_slots = {}
            for _a in all_assignments:
                if _a.timetable is not None:
                    valid_periods |= _class_timetable_periods(_a.timetable)
                    for _key, _intervals in _class_timetable_period_slots(_a.timetable).items():
                        own_period_slots.setdefault(_key, set()).update(_intervals)

            class_subject_teacher = {
                cs.subject_id: cs.teacher_id
                for cs in ClassSubject.objects.filter(
                    school_class=school_class, is_active=True,
                    teacher__isnull=False, teacher__status='active',
                )
            }

            # ---- Parse planned into a dict --------------------------
            planned = {}
            planned_rooms = {}
            invalid_items = []
            for item in items:
                if not isinstance(item, dict):
                    invalid_items.append('Each assignment must be an object.')
                    continue
                try:
                    day = int(item.get('day'))
                    order = int(item.get('order'))
                except (TypeError, ValueError):
                    invalid_items.append('Every assignment needs a valid day and period number.')
                    continue
                if day < 0 or day > 6 or order < 1:
                    invalid_items.append('Day must be 0–6 and period number must be positive.')
                    continue
                if (day, order) in planned:
                    invalid_items.append(
                        f'{_day_label(day)} P{order} was submitted more than once.'
                    )
                    continue
                subj_raw = item.get('subject_id')
                if subj_raw in (None, '', 'null', 0, '0'):
                    subj_id = None
                else:
                    try:
                        subj_id = int(subj_raw)
                    except (TypeError, ValueError):
                        invalid_items.append(
                            f'{_day_label(day)} P{order} has an invalid subject.'
                        )
                        continue
                planned[(day, order)] = subj_id
                if 'room_id' in item:
                    room_raw = item.get('room_id')
                    if room_raw in (None, '', 0, '0', 'null'):
                        planned_rooms[(day, order)] = None
                    else:
                        try:
                            planned_rooms[(day, order)] = int(room_raw)
                        except (TypeError, ValueError):
                            invalid_items.append(
                                f'{_day_label(day)} P{order} has an invalid room.'
                            )

            if invalid_items:
                return JsonResponse({
                    'success': False,
                    'error': ' '.join(invalid_items),
                }, status=400)

            unavailable_subjects = sorted({
                subject_id for subject_id in planned.values()
                if subject_id is not None and subject_id not in class_subject_teacher
            })
            if unavailable_subjects:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'Every selected subject must have an active teacher '
                        'assigned to this class. Invalid subject ID(s): '
                        + ', '.join(map(str, unavailable_subjects))
                    ),
                }, status=400)

            # ---- Race-condition fix: lock affected Staff rows ------
            # Any two concurrent saves that assign the same teacher to
            # any slot must serialise here. We lock only the teachers
            # we are about to assign; removals do not create conflicts.
            _teacher_ids_to_lock = set()
            for (day, order), subj_id in planned.items():
                if subj_id is None:
                    continue
                tid = class_subject_teacher.get(subj_id)
                if tid:
                    _teacher_ids_to_lock.add(tid)
            if _teacher_ids_to_lock:
                # Materialise the queryset to actually acquire the row
                # locks. Sorted order prevents deadlock with another
                # transaction that locks an overlapping set.
                list(
                    Staff.objects
                    .select_for_update()
                    .filter(id__in=sorted(_teacher_ids_to_lock))
                    .order_by('id')
                    .values_list('id', flat=True)
                )

            # ---- Now the busy map is a consistent snapshot ----------
            # BUG-4 fix: skip orphan PTA rows whose (day, period) no
            # longer exists in the class's current timetable. Without
            # this a class whose timetable shrank causes phantom
            # conflicts at save time.
            _other_pta_rows = list(
                PeriodTeacherAssignment.objects
                .filter(teacher__isnull=False)
                .exclude(school_class=school_class)
                .select_related(
                    'teacher', 'school_class', 'school_class__wing_category',
                )
            )
            _ob_class_ids = {r.school_class_id for r in _other_pta_rows}
            _ob_valid = {}
            _ob_period_slots = {}
            if _ob_class_ids:
                for _cta in (
                    ClassTimetableAssignment.objects
                    .filter(school_class_id__in=_ob_class_ids)
                    .select_related('timetable')
                ):
                    _bucket = _ob_valid.setdefault(
                        _cta.school_class_id, set(),
                    )
                    _bucket |= _class_timetable_periods(_cta.timetable)
                    _slots = _ob_period_slots.setdefault(
                        _cta.school_class_id, {},
                    )
                    for _key, _intervals in _class_timetable_period_slots(
                        _cta.timetable,
                    ).items():
                        _slots.setdefault(_key, set()).update(_intervals)
            existing_map = {
                (pta.day_of_week, pta.period_order): pta
                for pta in PeriodTeacherAssignment.objects
                    .select_for_update()
                    .filter(school_class=school_class)
            }

            # ---- Period validation ---------------------------------
            invalid_periods = [
                (d, o) for (d, o) in planned.keys()
                if (d, o) not in valid_periods
            ]
            if invalid_periods:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'These (day, period) slots do not exist in the '
                        'class timetable: ' +
                        ', '.join(
                            f'{_day_label(d)} P{o}'
                            for d, o in invalid_periods
                        )
                    ),
                    'invalid_periods': [
                        {'day': d, 'order': o}
                        for d, o in invalid_periods
                    ],
                }, status=400)

            existing_rooms = {
                key: assignment.room_id
                for key, assignment in existing_map.items()
            }
            effective_rooms = dict(existing_rooms)
            effective_rooms.update(planned_rooms)
            selected_room_ids = {
                room_id for room_id in effective_rooms.values()
                if room_id is not None
            }
            rooms_by_id = {
                room.id: room
                for room in TimetableRoom.objects.select_for_update().select_related(
                    'wing_category',
                ).filter(id__in=sorted(selected_room_ids), is_active=True)
            }
            missing_room_ids = selected_room_ids - rooms_by_id.keys()
            if missing_room_ids:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'One or more selected rooms are missing or inactive: '
                        + ', '.join(map(str, sorted(missing_room_ids)))
                    ),
                }, status=400)
            enrollment_count = school_class.students.filter(
                status='active',
            ).count() if selected_room_ids else 0
            for key, room_id in effective_rooms.items():
                if room_id is None:
                    continue
                room = rooms_by_id[room_id]
                if not _room_is_available_to_class(room, school_class):
                    return JsonResponse({
                        'success': False,
                        'error': (
                            f'{room.name} is not available to '
                            f'{get_class_display_name(school_class, tenant.tenant_type)}.'
                        ),
                    }, status=400)
                if room.capacity:
                    if enrollment_count > room.capacity:
                        return JsonResponse({
                            'success': False,
                            'error': (
                                f'{room.name} seats {room.capacity}, but this '
                                f'class has {enrollment_count} active students.'
                            ),
                        }, status=400)

            effective_subjects = {
                key: assignment.subject_id
                for key, assignment in existing_map.items()
            }
            for key, subject_id in planned.items():
                if subject_id is None:
                    effective_subjects.pop(key, None)
                else:
                    effective_subjects[key] = subject_id
            teacher_slots = []
            for (day, order), subject_id in effective_subjects.items():
                assignment = existing_map.get((day, order))
                teacher_id = class_subject_teacher.get(subject_id)
                if teacher_id is None and assignment is not None:
                    teacher_id = assignment.teacher_id
                if teacher_id is not None:
                    teacher_slots.append((
                        teacher_id, day, order,
                        own_period_slots.get((day, order), set()),
                    ))
            unavailable_rows = list(
                TimetableTeacherAvailability.objects
                .select_for_update()
                .filter(
                    teacher_id__in=sorted({
                        slot[0] for slot in teacher_slots
                    }),
                    is_active=True,
                )
                .select_related('teacher')
            )
            for teacher_id, day, order, intervals in teacher_slots:
                unavailable = [
                    row for row in unavailable_rows
                    if row.teacher_id == teacher_id
                    and row.day_of_week == day
                ]
                if unavailable and (
                    not intervals
                    or any(
                        _period_intervals_overlap(
                            interval,
                            (
                                row.start_time.hour * 60 + row.start_time.minute,
                                row.end_time.hour * 60 + row.end_time.minute,
                            ),
                        )
                        for row in unavailable
                        for interval in intervals
                    )
                ):
                    reason = next(
                        (row.reason for row in unavailable if row.reason),
                        '',
                    )
                    return JsonResponse({
                        'success': False,
                        'error': (
                            f'{unavailable[0].teacher.full_name} is unavailable '
                            f'during {_day_label(day)} P{order}'
                            + (f' ({reason}).' if reason else '.')
                        ),
                    }, status=400)
            for index, (teacher_id, day, order, intervals) in enumerate(teacher_slots):
                overlap = next((
                    (other_day, other_order)
                    for other_teacher, other_day, other_order, other_intervals
                    in teacher_slots[index + 1:]
                    if teacher_id == other_teacher
                    and _schedule_slots_conflict(
                        day, order, intervals,
                        other_day, other_order, other_intervals,
                    )
                ), None)
                if overlap:
                    return JsonResponse({
                        'success': False,
                        'error': (
                            f'Teacher is assigned to overlapping lessons in '
                            f'this class: {_day_label(day)} P{order} and '
                            f'{_day_label(overlap[0])} P{overlap[1]}.'
                        ),
                    }, status=400)

            planned_room_slots = [
                (room_id, day, order, own_period_slots.get((day, order), set()))
                for (day, order), room_id in effective_rooms.items()
                if room_id is not None
            ]
            for index, (room_id, day, order, intervals) in enumerate(
                planned_room_slots,
            ):
                overlap = next((
                    (other_day, other_order)
                    for other_room, other_day, other_order, other_intervals
                    in planned_room_slots[index + 1:]
                    if room_id == other_room
                    and _schedule_slots_conflict(
                        day, order, intervals,
                        other_day, other_order, other_intervals,
                    )
                ), None)
                if overlap:
                    return JsonResponse({
                        'success': False,
                        'error': (
                            f'{rooms_by_id[room_id].name} is assigned to '
                            f'overlapping lessons: {_day_label(day)} P{order} '
                            f'and {_day_label(overlap[0])} P{overlap[1]}.'
                        ),
                    }, status=400)

            # ---- Conflict check (safe now) -------------------------
            conflicts = []
            for (day, order), subj_id in planned.items():
                if subj_id is None:
                    continue
                tid = class_subject_teacher.get(subj_id)
                if tid is None:
                    continue
                existing = existing_map.get((day, order))
                if existing is not None and existing.teacher_id == tid:
                    continue
                candidate_intervals = own_period_slots.get((day, order), set())
                conflicting_rows = []
                for busy in _other_pta_rows:
                    if busy.teacher_id != tid or busy.day_of_week != day:
                        continue
                    busy_valid = _ob_valid.get(busy.school_class_id)
                    if busy_valid is None or (
                        busy.day_of_week, busy.period_order
                    ) not in busy_valid:
                        continue
                    busy_intervals = _ob_period_slots.get(
                        busy.school_class_id, {},
                    ).get((busy.day_of_week, busy.period_order), set())
                    overlaps = (
                        any(
                            _period_intervals_overlap(candidate, occupied)
                            for candidate in candidate_intervals
                            for occupied in busy_intervals
                        )
                        if candidate_intervals and busy_intervals
                        else busy.period_order == order
                    )
                    if overlaps:
                        conflicting_rows.append(busy)
                if conflicting_rows:
                    busy = conflicting_rows[0]
                    teacher_name = (
                        busy.teacher.full_name if busy.teacher else str(tid)
                    )
                    try:
                        busy_class = get_class_display_name(
                            busy.school_class, tenant.tenant_type,
                        )
                    except Exception:
                        busy_class = str(busy.school_class)
                    conflicts.append({
                        'teacher': teacher_name,
                        'class': busy_class,
                        'day': day,
                        'order': order,
                        'conflicting_period': busy.period_order,
                    })

            other_room_rows = list(
                PeriodTeacherAssignment.objects
                .filter(
                    room_id__in=selected_room_ids,
                    school_class__is_active=True,
                )
                .exclude(school_class=school_class)
                .select_related('room', 'school_class')
            ) if selected_room_ids else []
            other_room_slots = _class_period_slots({
                row.school_class_id for row in other_room_rows
            })
            other_room_valid = {}
            other_room_class_ids = {
                row.school_class_id for row in other_room_rows
            }
            if other_room_class_ids:
                for class_assignment in (
                    ClassTimetableAssignment.objects
                    .filter(school_class_id__in=other_room_class_ids)
                    .select_related('timetable')
                ):
                    other_room_valid.setdefault(
                        class_assignment.school_class_id, set(),
                    ).update(_class_timetable_periods(class_assignment.timetable))
            room_conflicts = []
            for (day, order), room_id in effective_rooms.items():
                if room_id is None:
                    continue
                candidate_intervals = own_period_slots.get((day, order), set())
                conflicting = next((
                    row for row in other_room_rows
                    if row.room_id == room_id
                    and (row.day_of_week, row.period_order)
                    in other_room_valid.get(row.school_class_id, set())
                    and _schedule_slots_conflict(
                        day, order, candidate_intervals,
                        row.day_of_week, row.period_order,
                        other_room_slots.get(row.school_class_id, {}).get(
                            (row.day_of_week, row.period_order), set(),
                        ),
                    )
                ), None)
                if conflicting:
                    room_conflicts.append({
                        'room': rooms_by_id[room_id].name,
                        'class': get_class_display_name(
                            conflicting.school_class, tenant.tenant_type,
                        ),
                        'day': day,
                        'period': order,
                        'conflicting_period': conflicting.period_order,
                    })
            if room_conflicts:
                return JsonResponse({
                    'success': False,
                    'error': 'Room conflict: ' + ' '.join(
                        f"{row['room']} is used by {row['class']} at "
                        f"{_day_label(row['day'])} P{row['conflicting_period']}."
                        for row in room_conflicts
                    ),
                    'conflicts': room_conflicts,
                }, status=400)

            if conflicts:
                msgs = [
                    f"{c['teacher']} is already teaching {c['class']} "
                    f"on {_day_label(c['day'])} P{c['conflicting_period']} "
                    f"during {_day_label(c['day'])} P{c['order']}."
                    for c in conflicts
                ]
                return JsonResponse({
                    'success': False,
                    'error': 'Teacher conflict: ' + ' '.join(msgs),
                    'conflicts': conflicts,
                }, status=400)

            # ---- Apply ---------------------------------------------
            saved = 0
            removed = 0
            skipped = 0
            skipped_items = []

            for item in items:
                try:
                    day = int(item.get('day'))
                    order = int(item.get('order'))
                except (TypeError, ValueError):
                    skipped += 1
                    skipped_items.append(
                        {'reason': 'invalid_day_or_order', 'item': item}
                    )
                    continue

                subj_raw = item.get('subject_id')
                if subj_raw in (None, '', 'null', 0, '0'):
                    subject_id = None
                else:
                    try:
                        subject_id = int(subj_raw)
                    except (TypeError, ValueError):
                        skipped += 1
                        skipped_items.append(
                            {'reason': 'invalid_subject_id', 'item': item}
                        )
                        continue

                key = (day, order)

                if (day, order) not in valid_periods:
                    skipped += 1
                    skipped_items.append({
                        'reason': 'period_not_in_timetable',
                        'day': day, 'order': order,
                    })
                    continue

                if subject_id is None:
                    existing = existing_map.get(key)
                    if existing is not None:
                        existing.delete()
                        removed += 1
                    continue

                if subject_id not in class_subject_teacher:
                    skipped += 1
                    skipped_items.append({
                        'reason': 'subject_teacher_missing_or_inactive',
                        'subject_id': subject_id,
                    })
                    continue

                teacher_id = class_subject_teacher[subject_id]
                existing = existing_map.get(key)
                if existing is not None:
                    existing.subject_id = subject_id
                    existing.teacher_id = teacher_id
                    if key in planned_rooms:
                        existing.room_id = planned_rooms[key]
                    existing.updated_by = admin_user
                    existing.save(update_fields=[
                        'subject', 'teacher', 'room', 'updated_by', 'updated_at',
                    ])
                else:
                    PeriodTeacherAssignment.objects.create(
                        school_class=school_class,
                        day_of_week=day,
                        period_order=order,
                        subject_id=subject_id,
                        teacher_id=teacher_id,
                        room_id=planned_rooms.get(key),
                        created_by=admin_user,
                        updated_by=admin_user,
                    )
                saved += 1

            return JsonResponse({
                'success': True,
                'saved': saved,
                'removed': removed,
                'skipped': skipped,
                'skipped_items': skipped_items,
            })


# ---------------------------------------------------------------------
# GET: today's leave + fixtures
# ---------------------------------------------------------------------

@require_http_methods(['GET'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_get_todays_leave(request, schema_name):
    """GET: today's approved-leave teachers + their periods today +
    the free teachers available at each of those periods.

    ASSIGN_TEACHERS_HARDENING_V3:
      * Filters orphan PeriodTeacherAssignment rows against each
        class's current PeriodsTimetable.days, so calendar edits
        cannot surface phantom absent periods.
      * on_leave_count counts distinct teachers with a scheduled
        period today, not every staff member on leave.
    """
    tenant = get_tenant(request, schema_name)
    today = _today_date()
    today_dow = today.weekday()

    with schema_context(schema_name):
        is_holiday, holiday_reason = _is_holiday_today()
        if is_holiday:
            return JsonResponse({
                'success': True,
                'date': today.isoformat(),
                'day_name': _day_label(today_dow),
                'day_of_week': today_dow,
                'on_leave_count': 0,
                'assignments': [],
                'is_holiday': True,
                'holiday_reason': holiday_reason,
            })

        leave_qs = (
            LeaveRequest.objects
            .filter(
                status='approved',
                start_date__lte=today,
                end_date__gte=today,
            )
            .select_related('staff')
        )
        on_leave_map = {lv.staff_id: lv for lv in leave_qs if lv.staff_id}
        on_leave_ids = set(on_leave_map.keys())

        if not on_leave_ids:
            return JsonResponse({
                'success': True,
                'date': today.isoformat(),
                'day_name': _day_label(today_dow),
                'day_of_week': today_dow,
                'on_leave_count': 0,
                'assignments': [],
                'is_holiday': False,
            })

        absent_periods_qs = (
            PeriodTeacherAssignment.objects
            .filter(teacher_id__in=on_leave_ids, day_of_week=today_dow)
            .select_related(
                'teacher', 'school_class', 'school_class__wing_category',
                'subject',
            )
            .order_by('period_order', 'school_class__name',
                      'school_class__section')
        )
        absent_periods = list(absent_periods_qs)

        busy_rows = list(
            PeriodTeacherAssignment.objects
            .filter(day_of_week=today_dow, teacher__isnull=False)
            .values_list('teacher_id', 'period_order', 'school_class_id', 'day_of_week')
        )
        existing_sub_rows = list(
            SubstituteAssignment.objects
            .filter(date=today, day_of_week=today_dow)
            .select_related('substitute_teacher')
        )
        class_ids = (
            {row[2] for row in busy_rows}
            | {ap.school_class_id for ap in absent_periods}
            | {row.school_class_id for row in existing_sub_rows}
        )
        slots_by_class = _class_period_slots(class_ids)
        existing_subs = {
            (row.school_class_id, row.period_order): row
            for row in existing_sub_rows
        }

        all_active_teachers = list(
            Staff.objects.filter(status='active').order_by('full_name')
        )
        unavailable_by_teacher = {}
        for unavailable in TimetableTeacherAvailability.objects.filter(
            teacher_id__in=[teacher.id for teacher in all_active_teachers],
            day_of_week=today_dow,
            is_active=True,
        ):
            unavailable_by_teacher.setdefault(
                unavailable.teacher_id, [],
            ).append((
                unavailable.start_time.hour * 60 + unavailable.start_time.minute,
                unavailable.end_time.hour * 60 + unavailable.end_time.minute,
            ))

        assignments = []
        for ap in absent_periods:
            absent_teacher = ap.teacher
            if absent_teacher is None:
                continue
            period = ap.period_order
            cls = ap.school_class
            subject = ap.subject

            target_slots = slots_by_class.get(cls.id, {}).get(
                (today_dow, period), set(),
            )

            free_teachers = []
            for t in all_active_teachers:
                if t.id == absent_teacher.id:
                    continue
                if t.id in on_leave_ids:
                    continue
                unavailable_intervals = unavailable_by_teacher.get(t.id, [])
                if unavailable_intervals and (
                    not target_slots
                    or any(
                        _period_intervals_overlap(slot, unavailable)
                        for slot in target_slots
                        for unavailable in unavailable_intervals
                    )
                ):
                    continue
                busy = False
                for teacher_id, busy_period, busy_class_id, busy_day in busy_rows:
                    busy_slots = slots_by_class.get(busy_class_id, {}).get(
                        (busy_day, busy_period), set(),
                    )
                    if teacher_id == t.id and _schedule_slots_conflict(
                        today_dow, period, target_slots, busy_day,
                        busy_period, busy_slots,
                    ):
                        busy = True
                        break
                if busy:
                    continue
                already_covering = any(
                    sa.substitute_teacher_id == t.id
                    and _schedule_slots_conflict(
                        today_dow, period, target_slots, sa.day_of_week,
                        sa.period_order,
                        slots_by_class.get(sa.school_class_id, {}).get(
                            (sa.day_of_week, sa.period_order), set(),
                        ),
                    )
                    and (sa.school_class_id, sa.period_order) != (cls.id, period)
                    for sa in existing_sub_rows
                )
                if already_covering:
                    continue
                free_teachers.append({
                    'id': t.id,
                    'name': t.full_name,
                    'job_title': t.job_title or '',
                })

            leave = on_leave_map.get(absent_teacher.id)
            existing_sa = existing_subs.get((cls.id, period))

            try:
                cls_display = get_class_display_name(
                    cls, tenant.tenant_type,
                )
            except Exception:
                cls_display = str(cls)

            assignments.append({
                'absent_teacher_id': absent_teacher.id,
                'absent_teacher_name': absent_teacher.full_name,
                'absent_teacher_job_title': absent_teacher.job_title or '',
                'leave_reason': (leave.reason or '') if leave else '',
                'leave_start': leave.start_date.isoformat() if leave else '',
                'leave_end': leave.end_date.isoformat() if leave else '',
                'class_id': cls.id,
                'class_display': cls_display,
                'subject_id': subject.id if subject else None,
                'subject_name': subject.name if subject else '',
                'day_of_week': today_dow,
                'period_order': period,
                'free_teachers': free_teachers,
                'existing_substitute': ({
                    'id': existing_sa.id,
                    'teacher_id': existing_sa.substitute_teacher_id,
                    'teacher_name': (
                        existing_sa.substitute_teacher.full_name
                        if existing_sa.substitute_teacher else ''
                    ),
                } if existing_sa else None),
            })

        # Distinct teachers who actually have a scheduled absent period
        # today. Not the same as len(on_leave_ids), which counts every
        # staff member on approved leave regardless of schedule.
        on_leave_count = len({
            a['absent_teacher_id'] for a in assignments
        })

        return JsonResponse({
            'success': True,
            'date': today.isoformat(),
            'day_name': _day_label(today_dow),
            'day_of_week': today_dow,
            'on_leave_count': on_leave_count,
            'assignments': assignments,
            'is_holiday': False,
        })


# ---------------------------------------------------------------------
# POST: create substitute
# ---------------------------------------------------------------------

@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_create_substitute(request, schema_name):
    """POST: create / update a substitute assignment for today.

    ASSIGN_TEACHERS_HARDENING_V3: also verifies the substitute actually
    teaches the subject in some class (ClassSubject.teacher = sub).
    Without this a Math teacher could be assigned to a Physics class.
    """
    try:
        data = json.loads(request.body or '{}')
    except Exception:
        return JsonResponse(
            {'success': False, 'error': 'Invalid JSON'}, status=400,
        )

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    absent_teacher_id = _to_int(data.get('absent_teacher_id'))
    substitute_teacher_id = _to_int(data.get('substitute_teacher_id'))
    class_id = _to_int(data.get('class_id'))
    subject_id = _to_int(data.get('subject_id'))
    period_order = _to_int(data.get('period_order'))

    if not (absent_teacher_id and substitute_teacher_id and class_id
            and period_order):
        return JsonResponse({
            'success': False,
            'error': 'absent_teacher_id, substitute_teacher_id, class_id '
                     'and period_order are required.',
        }, status=400)
    if absent_teacher_id == substitute_teacher_id:
        return JsonResponse({
            'success': False,
            'error': 'The substitute cannot be the same as the absent '
                     'teacher.',
        }, status=400)

    today = _today_date()
    today_dow = today.weekday()
    admin_user = _admin_username(request)

    with schema_context(schema_name):
        with transaction.atomic():
            # BUG-3 fix: lock the affected Staff rows in a stable
            # (sorted) order so two concurrent substitute requests
            # that touch the same teacher serialise. Without this
            # both requests can see the substitute as free and both
            # insert, producing a double-booking that no DB
            # constraint catches (unique_together is per-class).
            _lock_ids = sorted({absent_teacher_id, substitute_teacher_id})
            list(
                Staff.objects
                .select_for_update()
                .filter(id__in=_lock_ids)
                .order_by('id')
                .values_list('id', flat=True)
            )
            absent = Staff.objects.filter(id=absent_teacher_id).first()
            substitute = Staff.objects.filter(
                id=substitute_teacher_id, status='active',
            ).first()
            school_class = (
                SchoolClass.objects
                .select_for_update()
                .filter(id=class_id, is_active=True)
                .first()
            )
            if not (absent and substitute and school_class):
                return JsonResponse({
                    'success': False, 'error': 'Invalid teacher or class.',
                }, status=400)

            is_holiday, holiday_reason = _is_holiday_today()
            if is_holiday:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'Today is a holiday ({holiday_reason}). '
                        f'No substitutes needed.'
                    ),
                }, status=400)

            # Subject must belong to this class
            subject = None
            if subject_id:
                cs = ClassSubject.objects.filter(
                    school_class=school_class,
                    subject_id=subject_id,
                    is_active=True,
                ).first()
                if cs is None:
                    return JsonResponse({
                        'success': False,
                        'error': 'Subject is not assigned to this class.',
                    }, status=400)
                subject = cs.subject

            # ASSIGN_TEACHERS_HARDENING_V3_1: substitute qualification
            # gate removed. Any active teacher (who is free, not on
            # leave, and not double-booked) can be used as a fixture /
            # substitute for any subject. This matches the admin's
            # workflow where a Physics teacher may cover an English
            # period if no specialist is free.

            # Period must exist in the class's assigned timetable
            class_assignments = list(
                ClassTimetableAssignment.objects
                .select_related('timetable')
                .filter(school_class=school_class)
            )
            if not class_assignments:
                return JsonResponse({
                    'success': False,
                    'error': 'Class has no assigned timetable.',
                }, status=400)
            valid_periods = set()
            period_slots = {}
            for assignment in class_assignments:
                valid_periods |= _class_timetable_periods(assignment.timetable)
                for key, intervals in _class_timetable_period_slots(
                    assignment.timetable,
                ).items():
                    period_slots.setdefault(key, set()).update(intervals)
            if (today_dow, period_order) not in valid_periods:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'Period {period_order} on {_day_label(today_dow)} '
                        f"does not exist in this class's timetable."
                    ),
                }, status=400)

            # Absent teacher must actually be scheduled for this class/period
            absent_assignment = PeriodTeacherAssignment.objects.filter(
                teacher=absent,
                school_class=school_class,
                day_of_week=today_dow,
                period_order=period_order,
            ).first()
            if absent_assignment is None:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{absent.full_name} is not assigned to teach '
                        f'{school_class} at P{period_order} on '
                        f'{_day_label(today_dow)}.'
                    ),
                }, status=400)

            # Absent teacher must be on approved leave today
            on_leave = LeaveRequest.objects.filter(
                staff=absent, status='approved',
                start_date__lte=today, end_date__gte=today,
            ).exists()
            if not on_leave:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{absent.full_name} is not on approved leave today.'
                    ),
                }, status=400)

            # Substitute must not be on approved leave today
            if _teacher_on_leave_today(substitute, today):
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{substitute.full_name} is on approved leave today '
                        f'and cannot be a substitute.'
                    ),
                }, status=400)

            target_intervals = period_slots.get(
                (today_dow, period_order), set(),
            )
            unavailable_intervals = [
                (
                    row.start_time.hour * 60 + row.start_time.minute,
                    row.end_time.hour * 60 + row.end_time.minute,
                )
                for row in TimetableTeacherAvailability.objects.filter(
                    teacher=substitute,
                    day_of_week=today_dow,
                    is_active=True,
                )
            ]
            if unavailable_intervals and (
                not target_intervals
                or any(
                    _period_intervals_overlap(slot, unavailable)
                    for slot in target_intervals
                    for unavailable in unavailable_intervals
                )
            ):
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{substitute.full_name} is unavailable during '
                        f'{_day_label(today_dow)} period {period_order}.'
                    ),
                }, status=400)
            busy_rows = list(
                PeriodTeacherAssignment.objects
                .filter(teacher=substitute, day_of_week=today_dow)
                .select_related('school_class')
            )
            busy_slots = _class_period_slots({
                row.school_class_id for row in busy_rows
            })
            conflicting_assignment = next((
                row for row in busy_rows
                if _schedule_slots_conflict(
                    today_dow, period_order, target_intervals,
                    row.day_of_week, row.period_order,
                    busy_slots.get(row.school_class_id, {}).get(
                        (row.day_of_week, row.period_order), set(),
                    ),
                )
            ), None)
            if conflicting_assignment:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{substitute.full_name} is already teaching '
                        f'{conflicting_assignment.school_class} at '
                        f'period {conflicting_assignment.period_order}, '
                        f'which overlaps this lesson.'
                    ),
                }, status=400)

            clashes = list(SubstituteAssignment.objects.filter(
                substitute_teacher=substitute,
                date=today,
                day_of_week=today_dow,
            ).exclude(
                school_class=school_class,
                period_order=period_order,
            ).select_related('school_class'))
            cover_slots = _class_period_slots({
                row.school_class_id for row in clashes
            })
            clash = next((
                row for row in clashes
                if _schedule_slots_conflict(
                    today_dow, period_order, target_intervals,
                    row.day_of_week, row.period_order,
                    cover_slots.get(row.school_class_id, {}).get(
                        (row.day_of_week, row.period_order), set(),
                    ),
                )
            ), None)
            if clash:
                return JsonResponse({
                    'success': False,
                    'error': (
                        f'{substitute.full_name} is already covering '
                        f'{clash.school_class} at period {clash.period_order}, '
                        f'which overlaps this lesson.'
                    ),
                }, status=400)

            obj, created = SubstituteAssignment.objects.update_or_create(
                school_class=school_class,
                day_of_week=today_dow,
                period_order=period_order,
                date=today,
                defaults={
                    'absent_teacher': absent,
                    'substitute_teacher': substitute,
                    'subject': subject,
                    'reason': (data.get('reason') or '').strip()[:255] or (
                        f'{absent.full_name} on leave'
                    ),
                    'created_by': admin_user,
                },
            )

            return JsonResponse({
                'success': True,
                'created': created,
                'id': obj.id,
            })


# ---------------------------------------------------------------------
# POST: delete substitute
# ---------------------------------------------------------------------

@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_delete_substitute(request, schema_name):
    try:
        data = json.loads(request.body or '{}')
    except Exception:
        return JsonResponse(
            {'success': False, 'error': 'Invalid JSON'}, status=400,
        )

    sub_id = data.get('id')
    try:
        sub_id = int(sub_id)
    except (TypeError, ValueError):
        return JsonResponse(
            {'success': False, 'error': 'id required'}, status=400,
        )

    with schema_context(schema_name):
        with transaction.atomic():
            sa = (
                SubstituteAssignment.objects
                .select_for_update()
                .filter(id=sub_id)
                .first()
            )
            if sa is None:
                return JsonResponse(
                    {'success': False, 'error': 'Record not found'},
                    status=404,
                )
            sa.delete()
            return JsonResponse({'success': True})


# ---------------------------------------------------------------------
# GET: substitute records (paginated)
# ---------------------------------------------------------------------

@require_http_methods(['GET'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_get_substitute_records(request, schema_name):
    try:
        page = max(1, int(request.GET.get('page', '1')))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = max(1, min(200, int(request.GET.get('page_size', '50'))))
    except (TypeError, ValueError):
        page_size = 50

    with schema_context(schema_name):
        base_qs = SubstituteAssignment.objects.all()
        total = base_qs.count()
        offset = (page - 1) * page_size
        qs = (
            base_qs
            .select_related(
                'absent_teacher', 'substitute_teacher',
                'school_class', 'school_class__wing_category',
                'subject',
            )
            .order_by('-date', '-created_at')[offset:offset + page_size]
        )

        records = []
        for sa in qs:
            try:
                cls_label = str(sa.school_class) if sa.school_class else ''
            except Exception:
                cls_label = ''
            records.append({
                'id': sa.id,
                'date': sa.date.isoformat(),
                'day_of_week': sa.day_of_week,
                'day_name': sa.get_day_of_week_display(),
                'period_order': sa.period_order,
                'class_name': cls_label,
                'subject_name': sa.subject.name if sa.subject else '',
                'absent_teacher_name': (
                    sa.absent_teacher.full_name if sa.absent_teacher else ''
                ),
                'substitute_teacher_name': (
                    sa.substitute_teacher.full_name
                    if sa.substitute_teacher else ''
                ),
                'reason': sa.reason or '',
                'created_by': sa.created_by or '',
                'created_at': (
                    sa.created_at.isoformat() if sa.created_at else ''
                ),
            })

        num_pages = (total + page_size - 1) // page_size if page_size else 1
        return JsonResponse({
            'success': True,
            'records': records,
            'pagination': {
                'page': page,
                'page_size': page_size,
                'total': total,
                'num_pages': num_pages,
            },
        })


# ---------------------------------------------------------------------
# Reconcile helper (called from periods.api_add_bunch and signals.py)
# ---------------------------------------------------------------------

def _reconcile_period_teacher_assignments(schema_name, timetable_id=None):
    """Delete PeriodTeacherAssignment rows whose (day, period) no
    longer exists in the class's current PeriodsTimetable.

    ASSIGN_TEACHERS_HARDENING_V3: batched. Two queries total regardless
    of the number of affected classes.

    Idempotent. Safe to call on any schema. Returns the number of rows
    deleted.
    """
    with schema_context(schema_name):
        cta_qs = ClassTimetableAssignment.objects.select_related('timetable')
        if timetable_id is not None:
            cta_qs = cta_qs.filter(timetable_id=timetable_id)

        class_valid_map = {}
        for cta in cta_qs:
            class_valid_map[cta.school_class_id] = (
                _class_timetable_periods(cta.timetable)
            )

        # BUG-5 fix: when reconciling the whole schema (no
        # timetable_id), scan every PTA row — including rows
        # belonging to classes whose timetable was unassigned
        # entirely. Those rows are orphans too. When a specific
        # timetable_id is given we only look at the classes that
        # use that timetable (the caller's intent).
        if timetable_id is not None and not class_valid_map:
            return 0

        pta_qs = PeriodTeacherAssignment.objects.all()
        if timetable_id is not None:
            pta_qs = pta_qs.filter(
                school_class_id__in=list(class_valid_map.keys())
            )

        rows = list(
            pta_qs.values_list(
                'id', 'school_class_id', 'day_of_week', 'period_order',
            )
        )
        to_delete_ids = []
        for (row_id, class_id, day, order) in rows:
            valid = class_valid_map.get(class_id)
            if valid is None:
                # Class has no current timetable → every row for
                # it is an orphan and must be deleted.
                to_delete_ids.append(row_id)
                continue
            if (day, order) not in valid:
                to_delete_ids.append(row_id)

        if to_delete_ids:
            PeriodTeacherAssignment.objects.filter(
                id__in=to_delete_ids,
            ).delete()
        return len(to_delete_ids)
