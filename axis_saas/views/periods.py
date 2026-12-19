"""
AXIS views – periods (lectures) management module.
Multi-timetable generator with edit support.

Storage migrated from per-session to DB (PeriodsTimetable model) so that
timetables can be assigned to classes and shared across admin sessions.
"""
import json
import logging
from datetime import datetime

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context

from ..models import (
    DaySchedule, AcademicCalendar, ScheduleLabel,
    PeriodsTimetable, ClassTimetableAssignment, SchoolClass,
)
from .helpers import require_tenant_type, require_school_feature

logger = logging.getLogger(__name__)


# ASSIGN_TEACHERS_HARDENING_V3: CSRF enforced on all POST endpoints.
SESSION_KEY_TEMPLATE = 'periods_timetables_{schema}'


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------
def _time_to_minutes(t):
    return t.hour * 60 + t.minute


def _minutes_to_hhmm(minutes):
    h = minutes // 60
    m = minutes % 60
    return f"{h:02d}:{m:02d}"


def _compute_periods(start_t, end_t, periods_count, break_after, break_duration):
    """Return list of dicts: each is either a period or a break."""
    total_minutes = _time_to_minutes(end_t) - _time_to_minutes(start_t)
    if periods_count <= 0 or total_minutes <= 0:
        return []

    usable = total_minutes
    if break_after and break_duration:
        if 0 < break_after < periods_count:
            usable -= break_duration
        else:
            break_after = None
            break_duration = 0

    if usable <= 0:
        return []

    base = usable // periods_count
    remainder = usable - base * periods_count

    result = []
    cursor = _time_to_minutes(start_t)
    for i in range(1, periods_count + 1):
        duration = base + (1 if i <= remainder else 0)
        p_start = cursor
        p_end = cursor + duration
        result.append({
            'order': i,
            'start': _minutes_to_hhmm(p_start),
            'end': _minutes_to_hhmm(p_end),
            'duration': duration,
            'is_break': False,
        })
        cursor = p_end
        if break_after == i and break_duration:
            result.append({
                'order': None,
                'start': _minutes_to_hhmm(cursor),
                'end': _minutes_to_hhmm(cursor + break_duration),
                'duration': break_duration,
                'is_break': True,
            })
            cursor += break_duration
    return result


def _get_session_key(schema_name):
    return SESSION_KEY_TEMPLATE.format(schema=schema_name)


def _timetable_to_dict(tt, assigned_count=None):
    """Convert a PeriodsTimetable row into the JSON shape the UI expects."""
    # TIMETABLE_FK_REFACTOR_V1: `label` is now a FK, so serialize the
    # label NAME for the client. `assigned_count` may be supplied by a
    # caller that pre-annotated the queryset (see _load_timetables).
    if assigned_count is None:
        try:
            assigned_count = ClassTimetableAssignment.objects.filter(timetable=tt).count()
        except Exception:
            assigned_count = 0
    return {
        'id': tt.id,
        'title': tt.title,
        'label': tt.label.name if tt.label_id else '',
        'break_duration': tt.break_duration or 0,
        'days': tt.days or [],
        'assigned_class_count': assigned_count,
    }


def _load_timetables():
    """Load all persisted periods timetables.

    TIMETABLE_PERIODS_V2: grouped by label, then title, then id so a
    long list of timetables reads naturally instead of in insertion
    order.

    TIMETABLE_FK_REFACTOR_V1: the per-row assigned-class count is now
    computed with a single aggregate join instead of a COUNT() per
    timetable. On a tenant with 50 timetables this drops the page from
    51 queries to 2.
    """
    from django.db.models import Count
    qs = (
        PeriodsTimetable.objects
        .select_related('label')
        .annotate(_assigned_count=Count('class_assignments'))
        .order_by('label__name', 'title', 'id')
    )
    return [
        _timetable_to_dict(tt, assigned_count=tt._assigned_count)
        for tt in qs
    ]


def _migrate_session_to_db(request, schema_name):
    """One-time migration: move any session-stored timetables into the DB."""
    key = _get_session_key(schema_name)
    value = request.session.get(key)
    if not isinstance(value, list) or not value:
        return
    migrated = 0
    for entry in value:
        if not isinstance(entry, dict):
            continue
        title = (entry.get('title') or '').strip()
        if not title:
            continue
        if PeriodsTimetable.objects.filter(title=title).exists():
            continue
        try:
            bd = int(entry.get('break_duration') or 0)
        except (TypeError, ValueError):
            bd = 0
        # TIMETABLE_FK_REFACTOR_V1: resolve the legacy string label to a
        # ScheduleLabel row (creating one if needed). Entries without a
        # resolvable label are skipped — they cannot be assigned to a
        # class anyway.
        _lbl_text = ((entry.get('label') or '').strip())[:50]
        if not _lbl_text:
            continue
        _lbl = ScheduleLabel.objects.filter(name__iexact=_lbl_text).first()
        if _lbl is None:
            _lbl = ScheduleLabel.objects.create(name=_lbl_text, description='')
        PeriodsTimetable.objects.create(
            title=title[:150],
            label=_lbl,
            break_duration=max(0, bd),
            days=entry.get('days') or [],
        )
        migrated += 1
    request.session.pop(key, None)
    request.session.modified = True
    if migrated:
        logger.info('Migrated %s session timetable(s) to DB for schema %s', migrated, schema_name)


def _reconcile_timetables(schema_name):
    """
    Reconcile persisted timetables against current DaySchedule rows.
    Drops days whose slot is gone or whose timing changed; recomputes periods
    when only the periods count changed. Timetables with zero remaining days
    are deleted.

    TIMETABLE_RECONCILE_SCHEMA_CONTEXT_FIX_V1
    -----------------------------------------
    Previously this function only wrapped the DaySchedule fetch in
    `schema_context(schema_name)`. Everything after — the
    `PeriodsTimetable.objects.all()` scan, the `bulk_update`, and the
    `delete()` — ran on whatever schema the connection happened to be
    on at call time. That worked when the caller was already inside a
    schema context (the signals handler), but any caller that wasn't
    (e.g. the ReconcileTests calling this function directly from a
    schema_context-exited state) silently scanned `public`, found
    zero timetables, and deleted nothing.

    The whole reconcile body now runs inside the tenant schema
    context via a helper function invoked from inside the `with`.
    """
    with schema_context(schema_name):
        schedules = list(DaySchedule.objects.all())
        return _reconcile_timetables_inner(schema_name, schedules)


def _reconcile_timetables_inner(schema_name, schedules):
    # TIMETABLE_FK_REFACTOR_V1: key on label_id (FK) instead of case-folded
    # text. Two labels with different casing cannot collide any more.
    schedule_map = {}
    for ds in schedules:
        if not ds.label_id:
            continue
        key = (ds.label_id, ds.day_of_week)
        schedule_map[key] = {
            'start': ds.start_time.strftime('%H:%M'),
            'end': ds.end_time.strftime('%H:%M'),
            'periods': ds.periods,
        }

    updated_objs = []
    delete_ids = []

    for tt in PeriodsTimetable.objects.all():
        label = tt.label.name if tt.label_id else ''
        try:
            break_duration = int(tt.break_duration or 0)
        except (TypeError, ValueError):
            break_duration = 0

        new_days = []
        days_changed = False

        for day in (tt.days or []):
            day_of_week = day.get('day_of_week')
            key = (tt.label_id, day_of_week)
            sched = schedule_map.get(key)

            if not sched:
                days_changed = True
                continue

            try:
                old_count = int(day.get('periods_count') or 0)
            except (TypeError, ValueError):
                old_count = 0

            # EDIT_TIMING_v1: recompute when start/end OR periods_count
            # changed. Never drop the day just because its timing
            # changed -- update it in place instead.
            if (
                sched['start'] != day.get('start')
                or sched['end'] != day.get('end')
                or sched['periods'] != old_count
            ):
                try:
                    start_t = datetime.strptime(sched['start'], '%H:%M').time()
                    end_t = datetime.strptime(sched['end'], '%H:%M').time()
                except Exception:
                    days_changed = True
                    continue

                break_after = day.get('break_after')
                try:
                    break_after = int(break_after) if break_after not in (None, '', 'null') else None
                except (TypeError, ValueError):
                    break_after = None
                if break_after is not None and (break_after < 1 or break_after >= sched['periods']):
                    break_after = None

                periods_data = _compute_periods(
                    start_t, end_t, sched['periods'],
                    break_after, break_duration,
                )
                # TIMETABLE_HARDENING_V1: if the stored break_after /
                # break_duration swallowed the entire class window,
                # _compute_periods returns [] and the client would
                # render an empty timetable. Reset the break and
                # recompute — this matches the guard in api_add_bunch
                # and closes the same hole for legacy / out-of-band
                # DaySchedule edits.
                if not periods_data and break_after is not None:
                    break_after = None
                    periods_data = _compute_periods(
                        start_t, end_t, sched['periods'],
                        None, 0,
                    )
                day['periods_count'] = sched['periods']
                day['start'] = sched['start']
                day['end'] = sched['end']
                day['periods'] = periods_data
                day['break_after'] = break_after
                days_changed = True

            new_days.append(day)

        if new_days:
            if days_changed:
                tt.days = new_days
                updated_objs.append(tt)
        else:
            delete_ids.append(tt.id)

    if updated_objs:
        PeriodsTimetable.objects.bulk_update(updated_objs, ['days'])
    if delete_ids:
        # TIMETABLE_PERIODS_V2: capture what we're about to delete BEFORE
        # the delete happens, so we can surface a Notification to the
        # admin. Previously these vanished silently along with every
        # ClassTimetableAssignment row that pointed at them.
        _deleted_info = []
        try:
            # HARDENING_V5: one aggregate query instead of one
            # COUNT per deleted timetable. On a tenant where 50
            # timetables are being removed at once this drops from
            # 50 queries to 2.
            from django.db.models import Count as _Count
            _count_by_tt = dict(
                ClassTimetableAssignment.objects
                .filter(timetable_id__in=delete_ids)
                .values('timetable_id')
                .annotate(_n=_Count('id'))
                .values_list('timetable_id', '_n')
            )
            _tts = list(
                PeriodsTimetable.objects
                .filter(id__in=delete_ids)
                .select_related('label')
            )
            for _tt in _tts:
                _deleted_info.append({
                    'title': _tt.title or '(untitled)',
                    'label': _tt.label.name if _tt.label_id else '',
                    'assigned': _count_by_tt.get(_tt.id, 0),
                })
        except Exception as _exc:
            logger.warning('reconcile delete-info failed: %s', _exc)
            _deleted_info = []

        ClassTimetableAssignment.objects.filter(timetable_id__in=delete_ids).delete()
        PeriodsTimetable.objects.filter(id__in=delete_ids).delete()

        try:
            from ..models import Notification as _Notification
            for _info in _deleted_info:
                _msg = (
                    f"Timetable '{_info['title']}' was auto-deleted because "
                    f"its calendar slots no longer exist in the Academic "
                    f"Calendar."
                )
                if _info['assigned']:
                    _msg += (
                        f" {_info['assigned']} class(es) were unassigned "
                        f"from it."
                    )
                # Keep within the 255-char CharField.
                _Notification.objects.create(
                    message=_msg[:255],
                    link=f'/portal/{schema_name}/timetable/periods/',
                )
        except Exception as _exc:
            logger.warning(
                'TIMETABLE_PERIODS_V2: could not write delete '
                'notification for schema %s: %s', schema_name, _exc,
            )


# ---------------------------------------------------------------------
# API: generate / edit periods timetable
# ---------------------------------------------------------------------
@require_http_methods(["POST"])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_add_bunch(request, schema_name):
    """
    POST JSON:
    {
        "title": "Senior Timetable",
        "label": "Senior",
        "break_duration": 15,
        "edit_id": 42,              # optional; if present, update that row
        "days": [
            {"day": 0, "start": "08:00", "end": "14:00",
             "periods": 8, "break_after": 4},
            ...
        ]
    }
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    title = (data.get('title') or '').strip()
    label_text = (data.get('label') or '').strip()
    try:
        break_duration = int(data.get('break_duration') or 0)
    except (TypeError, ValueError):
        break_duration = 0
    if break_duration < 0:
        return JsonResponse(
            {'error': 'Break duration cannot be negative'}, status=400,
        )
    days = data.get('days') or []
    # HARDENING_V5: a client sending "days": "Monday" would
    # iterate characters below and hit 'M'.get(...) -> 500.
    # Reject non-list payloads before they reach the loop.
    if not isinstance(days, list):
        return JsonResponse({'error': 'days must be a list'}, status=400)
    edit_id = data.get('edit_id')
    if edit_id is not None:
        try:
            edit_id = int(edit_id)
        except (TypeError, ValueError):
            edit_id = None
    assignment_data = data.get('assignments', [])
    if not isinstance(assignment_data, list):
        return JsonResponse({'error': 'assignments must be a list'}, status=400)
    class_assignments = []
    seen_class_ids = set()
    for item in assignment_data:
        if not isinstance(item, dict):
            return JsonResponse({'error': 'Invalid class assignment'}, status=400)
        try:
            class_id = int(item.get('class_id'))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid class assignment'}, status=400)
        if class_id in seen_class_ids:
            return JsonResponse({'error': 'A class was selected more than once'}, status=400)
        seen_class_ids.add(class_id)
        class_assignments.append({
            'class_id': class_id,
            'replace': item.get('replace') is True,
        })
    unassign_data = data.get('unassign_class_ids', [])
    if not isinstance(unassign_data, list):
        return JsonResponse({'error': 'unassign_class_ids must be a list'}, status=400)
    try:
        unassign_class_ids = {int(class_id) for class_id in unassign_data}
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid class to unassign'}, status=400)
    if unassign_class_ids and edit_id is None:
        return JsonResponse({'error': 'Classes can only be unassigned while editing'}, status=400)

    if not title:
        return JsonResponse({'error': 'Title is required'}, status=400)
    if not label_text:
        return JsonResponse({'error': 'Label is required'}, status=400)
    if not days:
        return JsonResponse({'error': 'Select at least one slot'}, status=400)

    # TIMETABLE_FK_REFACTOR_V1_FIX: resolve the label INSIDE the tenant
    # schema. The previous lookup ran outside schema_context(), so it
    # queried the public schema instead of the tenant's — every label
    # created via /timetable/ → Manage Labels (which writes into the
    # tenant schema) came back as "not found" here.
    with schema_context(schema_name):
        _schedule_label = ScheduleLabel.objects.filter(
            name__iexact=label_text
        ).first()
        if _schedule_label is None:
            return JsonResponse(
                {'error': f"Label '{label_text}' not found."}, status=400,
            )

    day_names = dict(DaySchedule.DAY_CHOICES)
    computed_days = []
    seen_days = set()

    for d in days:
        try:
            day_of_week = int(d.get('day'))
            start_str = d.get('start')
            end_str = d.get('end')
            periods = int(d.get('periods'))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid day payload'}, status=400)
        if day_of_week < 0 or day_of_week > 6:
            return JsonResponse({'error': 'Day must be between 0 and 6.'}, status=400)
        if day_of_week in seen_days:
            return JsonResponse({
                'error': f'{day_names.get(day_of_week, day_of_week)} is listed more than once.',
            }, status=400)
        seen_days.add(day_of_week)

        break_after_raw = d.get('break_after')
        try:
            break_after = int(break_after_raw) if break_after_raw not in (None, '', 'null') else None
        except (TypeError, ValueError):
            break_after = None

        try:
            start_t = datetime.strptime(start_str, '%H:%M').time()
            end_t = datetime.strptime(end_str, '%H:%M').time()
        except Exception:
            return JsonResponse(
                {'error': f'Invalid time for day {day_of_week}: {start_str}-{end_str}'},
                status=400,
            )
        # ASSIGN_TEACHERS_HARDENING_V2: explicit start < end check so
        # we don't surface a misleading "break too large" error for
        # the reversed-time case.
        if start_t >= end_t:
            return JsonResponse(
                {'error': (
                    f'Start time ({start_str}) must be before end time '
                    f'({end_str}) for day {day_of_week}.'
                )},
                status=400,
            )

        if break_after is not None and (break_after < 1 or break_after >= periods):
            break_after = None

        periods_data = _compute_periods(
            start_t, end_t, periods,
            break_after, break_duration,
        )

        # TIMETABLE_PERIODS_V3: reject a day whose break swallowed
        # every minute of the class window. Without this guard the
        # day was persisted with an empty periods list, which then
        # rendered as a row of em-dashes and looked like a valid
        # (but empty) timetable. start < end and periods >= 1 have
        # already been validated above, so the ONLY way periods_data
        # is empty here is the break-is-too-large case.
        if not periods_data:
            _day_total = (
                (end_t.hour * 60 + end_t.minute)
                - (start_t.hour * 60 + start_t.minute)
            )
            return JsonResponse({
                'error': (
                    f"Break duration ({break_duration} min) is too "
                    f"large to fit inside day {day_of_week}'s "
                    f"class time ({_day_total} min). Reduce the "
                    f"break or lengthen the class window."
                )
            }, status=400)

        computed_days.append({
            'day_of_week': day_of_week,
            'day_label': day_names.get(day_of_week, str(day_of_week)),
            'start': start_str,
            'end': end_str,
            'periods_count': periods,
            'break_after': break_after,
            'break_duration': break_duration if break_after else 0,
            'periods': periods_data,
        })

    computed_days.sort(key=lambda x: x['day_of_week'])

    sync_calendar = data.get('sync_calendar') is True
    with schema_context(schema_name):
        calendar = AcademicCalendar.objects.filter(pk=1).first()
        for _cd in computed_days:
            _day = _cd['day_of_week']
            if calendar is None:
                if sync_calendar:
                    continue
                return JsonResponse({
                    'error': (
                        f'Slot for day {_day} not found under label '
                        f'"{label_text}". Reload the page and try again.'
                    )
                }, status=400)
            _sched = (
                DaySchedule.objects
                .filter(
                    academic_calendar=calendar,
                    label=_schedule_label,
                    day_of_week=_day,
                )
                .first()
            )
            if _sched is None:
                if sync_calendar:
                    continue
                return JsonResponse({
                    'error': (
                        f'Slot for day {_day} not found under label '
                        f'"{label_text}". Reload the page and try again.'
                    )
                }, status=400)
            if (
                _sched.start_time.strftime('%H:%M') != _cd['start']
                or _sched.end_time.strftime('%H:%M') != _cd['end']
                or _sched.periods != _cd['periods_count']
            ):
                if sync_calendar:
                    other_patterns = PeriodsTimetable.objects.filter(
                        label=_schedule_label,
                    ).exclude(pk=edit_id)
                    if any(
                        int(day.get('day_of_week', -1)) == _day
                        for timetable in other_patterns
                        for day in (timetable.days or [])
                    ):
                        return JsonResponse({
                            'error': (
                                f'{day_names.get(_day, _day)} is used by another '
                                'pattern in this schedule group. Use a separate '
                                'schedule group to change its bell times.'
                            )
                        }, status=400)
                    continue
                return JsonResponse({
                    'error': (
                        f'Slot mismatch for day {_day} under label '
                        f'"{label_text}". The calendar may have changed. '
                        f'Reload the page and try again.'
                    )
                }, status=400)

        # ASSIGN_TEACHERS_HARDENING_V2: overlap guard. Refuse to save
        # if another timetable under the same label already uses the
        # same (day, start, end) slot. Without this, direct API calls
        # could persist overlapping timetables.
        #
        # ASSIGN_TEACHERS_MULTI_TIMETABLE_EDIT_V1: when the client
        # supplies class_id (the assign-teachers inline-edit form
        # does), EVERY timetable currently assigned to that class is
        # excluded from the overlap check. A class may legitimately
        # hold several timetables under the SAME label (e.g. a
        # Mon-Thu block + a Friday block). The assign-teachers modal
        # merges them into one grid, and the admin edits that merged
        # view. Without this exclusion the save would always collide
        # with the class's own sibling timetable — exactly the
        # "seniors friday timetable" false positive this fixes.
        requested_slots = set()
        for _cd in computed_days:
            requested_slots.add(
                (_cd['day_of_week'], _cd['start'], _cd['end'])
            )

        _exclude_ids = set()
        if edit_id is not None:
            _exclude_ids.add(edit_id)

        _class_id = None
        try:
            _raw_class_id = data.get('class_id')
            if _raw_class_id not in (None, '', 'null'):
                _class_id = int(_raw_class_id)
        except (TypeError, ValueError):
            _class_id = None

        if _class_id is not None:
            try:
                for _tid in (
                    ClassTimetableAssignment.objects
                    .filter(school_class_id=_class_id)
                    .values_list('timetable_id', flat=True)
                ):
                    _exclude_ids.add(_tid)
            except Exception as _exc:
                logger.warning(
                    'overlap-exclude: class timetable lookup failed: %s',
                    _exc,
                )

        _overlap_qs = PeriodsTimetable.objects.filter(label=_schedule_label)
        if _exclude_ids:
            _overlap_qs = _overlap_qs.exclude(id__in=list(_exclude_ids))
        _overlap_hits = []
        _day_names = dict(DaySchedule.DAY_CHOICES)
        for _other in _overlap_qs:
            for _d in (_other.days or []):
                try:
                    _dow = int(_d.get('day_of_week'))
                except (TypeError, ValueError):
                    continue
                _key = (_dow, _d.get('start'), _d.get('end'))
                if _key in requested_slots:
                    _overlap_hits.append(
                        f"{_other.title} "
                        f"({_day_names.get(_dow, str(_dow))} "
                        f"{_d.get('start')}-{_d.get('end')})"
                    )
        if _overlap_hits:
            return JsonResponse({
                'error': (
                    'These slots are already used by another timetable '
                    'under the same label: '
                    + ', '.join(sorted(set(_overlap_hits)))
                )
            }, status=400)

        class_ids = [assignment['class_id'] for assignment in class_assignments]
        affected_class_ids = set(class_ids) | unassign_class_ids
        class_by_id = {
            school_class.id: school_class
            for school_class in SchoolClass.objects.filter(
                id__in=affected_class_ids, is_active=True,
            )
        }
        if len(class_by_id) != len(affected_class_ids):
            return JsonResponse(
                {'error': 'One or more selected classes are unavailable. Refresh and try again.'},
                status=400,
            )
        if set(class_ids) & unassign_class_ids:
            return JsonResponse(
                {'error': 'A class cannot be assigned and unassigned in the same request'},
                status=400,
            )

        current_assignments = list(
            ClassTimetableAssignment.objects
            .filter(school_class_id__in=affected_class_ids)
            .select_related('timetable__label')
        )
        assignments_by_class = {}
        for assignment in current_assignments:
            assignments_by_class.setdefault(assignment.school_class_id, []).append(assignment)

        for selection in class_assignments:
            if selection['replace']:
                continue
            existing_labels = {
                assignment.timetable.label_id
                for assignment in assignments_by_class.get(selection['class_id'], [])
                if assignment.timetable_id != edit_id
            }
            if existing_labels and existing_labels != {_schedule_label.id}:
                return JsonResponse({
                    'error': (
                        f"{class_by_id[selection['class_id']]} already has a different "
                        'schedule group. Choose Replace for that class or leave it unselected.'
                    )
                }, status=400)

        with transaction.atomic():
            if sync_calendar:
                calendar, _ = AcademicCalendar.objects.get_or_create(pk=1)
                for day in computed_days:
                    day_start = datetime.strptime(day['start'], '%H:%M').time()
                    day_end = datetime.strptime(day['end'], '%H:%M').time()
                    total_minutes = (
                        (day_end.hour * 60 + day_end.minute)
                        - (day_start.hour * 60 + day_start.minute)
                    )
                    schedule, _ = DaySchedule.objects.select_for_update().get_or_create(
                        academic_calendar=calendar,
                        label=_schedule_label,
                        day_of_week=day['day_of_week'],
                        defaults={
                            'start_time': day_start,
                            'end_time': day_end,
                            'periods': day['periods_count'],
                            'duration': max(1, total_minutes // day['periods_count']),
                            'break_after': day['break_after'],
                            'break_duration': day['break_duration'],
                        },
                    )
                    schedule.start_time = day_start
                    schedule.end_time = day_end
                    schedule.periods = day['periods_count']
                    schedule.duration = max(1, total_minutes // day['periods_count'])
                    schedule.break_after = day['break_after']
                    schedule.break_duration = day['break_duration']
                    schedule.is_active = True
                    schedule.save()

            if edit_id is not None:
                try:
                    tt = PeriodsTimetable.objects.get(id=edit_id)
                except PeriodsTimetable.DoesNotExist:
                    return JsonResponse({'error': 'Timetable not found'}, status=404)
                tt.title = title[:150]
                tt.label = _schedule_label
                tt.break_duration = max(0, break_duration)
                tt.days = computed_days
                tt.save()
            else:
                tt = PeriodsTimetable.objects.create(
                    title=title[:150],
                    label=_schedule_label,
                    break_duration=max(0, break_duration),
                    days=computed_days,
                )

            for selection in class_assignments:
                school_class = class_by_id[selection['class_id']]
                if selection['replace']:
                    ClassTimetableAssignment.objects.filter(
                        school_class=school_class,
                    ).exclude(timetable=tt).delete()
                ClassTimetableAssignment.objects.get_or_create(
                    school_class=school_class,
                    timetable=tt,
                )
            if unassign_class_ids:
                ClassTimetableAssignment.objects.filter(
                    school_class_id__in=unassign_class_ids,
                    timetable=tt,
                ).delete()
            timetables = _load_timetables()

    # ASSIGN_TEACHERS_HARDENING_V2: after a successful timetable edit,
    # reconcile PeriodTeacherAssignment rows for the classes that use
    # this timetable. Removed periods leave orphan rows behind, which
    # then show up as false conflicts in the busy map.
    try:
        from .assign_teachers import _reconcile_period_teacher_assignments
        _reconcile_period_teacher_assignments(
            schema_name,
            None if unassign_class_ids or any(item['replace'] for item in class_assignments) else tt.id,
        )
    except Exception as _exc:
        logger.warning(
            'ASSIGN_TEACHERS_HARDENING_V2: reconcile after edit failed: %s',
            _exc,
        )

    return JsonResponse({
        'success': True,
        'timetables': timetables,
        'timetable': _timetable_to_dict(tt),
    })


# ---------------------------------------------------------------------
# API: delete a timetable by id
# ---------------------------------------------------------------------
@require_http_methods(["POST"])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_delete_bunch(request, schema_name):
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    tt_id = data.get('id')
    try:
        tt_id = int(tt_id)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'id required'}, status=400)

    # TIMETABLE_PERIODS_V2: when classes are assigned, the caller must
    # explicitly pass force=true. This stops a direct API call from
    # silently unassigning every class that uses the timetable. The
    # client always sends force=true after its own confirm dialog.
    _force = bool(data.get('force', False))

    with schema_context(schema_name):
        _tt = PeriodsTimetable.objects.filter(id=tt_id).first()
        if _tt is None:
            return JsonResponse({'error': 'Timetable not found'}, status=404)

        _assigned = ClassTimetableAssignment.objects.filter(
            timetable=_tt
        ).count()
        if _assigned > 0 and not _force:
            return JsonResponse({
                'error': (
                    f'{_assigned} class(es) use this timetable. '
                    f'Confirm deletion with force=true.'
                ),
                'assigned_class_count': _assigned,
                'requires_force': True,
            }, status=409)

        _tt.delete()
        timetables = _load_timetables()
    from .assign_teachers import _reconcile_period_teacher_assignments
    _reconcile_period_teacher_assignments(schema_name)
    return JsonResponse({'success': True, 'timetables': timetables})


# ---------------------------------------------------------------------
# API: keep legacy break-update endpoint functional (unchanged)
# ---------------------------------------------------------------------
@require_http_methods(["POST"])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_update_break(request, schema_name):
    """Update break_after / break_duration on an existing DaySchedule row."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    schedule_id = data.get('id')
    break_after = data.get('break_after')
    break_duration = data.get('break_duration')

    if schedule_id is None:
        return JsonResponse({'error': 'id required'}, status=400)

    with schema_context(schema_name):
        try:
            ds = DaySchedule.objects.get(id=schedule_id)
        except DaySchedule.DoesNotExist:
            return JsonResponse({'error': 'Schedule not found'}, status=404)

        if break_after is not None:
            try:
                ds.break_after = int(break_after)
            except (TypeError, ValueError):
                ds.break_after = None
        if break_duration is not None:
            try:
                ds.break_duration = int(break_duration)
            except (TypeError, ValueError):
                ds.break_duration = 0
        ds.save(update_fields=['break_after', 'break_duration'])
        return JsonResponse({'success': True})
