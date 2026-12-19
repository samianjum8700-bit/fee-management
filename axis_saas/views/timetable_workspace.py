import json
import logging
from datetime import datetime
from time import monotonic

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context

from ..models import (
    ClassSubject,
    ClassTimetableAssignment,
    PeriodTeacherAssignment,
    SchoolClass,
    Staff,
    TimetablePublication,
    TimetableRoom,
    TimetableTeacherAvailability,
    WingCategory,
)
from ..utils.class_display import get_class_display_name
from .assign_teachers import (
    _class_period_slots,
    _schedule_slots_conflict,
)
from .helpers import (
    get_tenant,
    require_school_feature,
    require_tenant_type,
)

logger = logging.getLogger(__name__)


def _read_json_object(request):
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse(
            {'success': False, 'error': 'Request body must be valid JSON.'},
            status=400,
        )
    if not isinstance(data, dict):
        return None, JsonResponse({
            'success': False,
            'error': 'Request body must be a JSON object.',
        }, status=400)
    return data, None


def _room_payload(room):
    return {
        'id': room.id,
        'name': room.name,
        'code': room.code,
        'room_type': room.room_type,
        'room_type_label': room.get_room_type_display(),
        'capacity': room.capacity,
        'wing_category_id': room.wing_category_id,
        'wing_category_name': room.wing_category.name if room.wing_category_id else '',
        'is_active': room.is_active,
    }


@require_http_methods(['GET', 'POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_rooms(request, schema_name):
    with schema_context(schema_name):
        if request.method == 'GET':
            queryset = TimetableRoom.objects.select_related('wing_category')
            class_id = request.GET.get('class_id')
            if class_id:
                try:
                    school_class = SchoolClass.objects.get(
                        pk=int(class_id), is_active=True,
                    )
                except (TypeError, ValueError, SchoolClass.DoesNotExist):
                    return JsonResponse({
                        'success': False,
                        'error': 'Class not found or inactive.',
                    }, status=404)
                parent_map = dict(
                    WingCategory.objects.values_list('id', 'parent_id'),
                )
                rooms = [
                    room for room in queryset.select_related('wing_category')
                    if _category_is_related(
                        room.wing_category_id,
                        school_class.wing_category_id,
                        parent_map,
                    )
                ]
                return JsonResponse({
                    'success': True,
                    'rooms': [_room_payload(room) for room in rooms],
                })
            rooms = [_room_payload(room) for room in queryset.select_related(
                'wing_category',
            ).order_by(
                'wing_category__name', 'name',
            )]
            return JsonResponse({'success': True, 'rooms': rooms})

        data, error_response = _read_json_object(request)
        if error_response:
            return error_response
        name = (data.get('name') or '').strip()
        code = (data.get('code') or '').strip()
        room_type = data.get('room_type') or 'classroom'
        capacity_raw = data.get('capacity')
        category_raw = data.get('wing_category_id')
        room_id = data.get('id')

        if not name or len(name) > 100:
            return JsonResponse({
                'success': False,
                'error': 'Room name is required and must be at most 100 characters.',
            }, status=400)
        if len(code) > 30:
            return JsonResponse({
                'success': False,
                'error': 'Room code must be at most 30 characters.',
            }, status=400)
        if room_type not in dict(TimetableRoom.ROOM_TYPES):
            return JsonResponse({
                'success': False,
                'error': 'Choose a valid room type.',
            }, status=400)
        try:
            capacity = int(capacity_raw) if capacity_raw not in (None, '') else None
        except (TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'Capacity must be a whole number.',
            }, status=400)
        if capacity is not None and capacity < 1:
            return JsonResponse({
                'success': False,
                'error': 'Capacity must be at least one.',
            }, status=400)
        try:
            category_id = int(category_raw) if category_raw not in (None, '') else None
        except (TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'Choose a valid campus or wing.',
            }, status=400)

        with transaction.atomic():
            room = None
            if room_id not in (None, ''):
                try:
                    room = TimetableRoom.objects.select_for_update().get(pk=int(room_id))
                except (TypeError, ValueError, TimetableRoom.DoesNotExist):
                    return JsonResponse({
                        'success': False,
                        'error': 'Room not found.',
                    }, status=404)
            category = None
            if category_id is not None:
                try:
                    category = WingCategory.objects.get(
                        pk=category_id, is_active=True,
                    )
                except WingCategory.DoesNotExist:
                    return JsonResponse({
                        'success': False,
                        'error': 'Campus or wing not found or inactive.',
                    }, status=404)
            duplicate = TimetableRoom.objects.filter(
                name__iexact=name,
                wing_category=category,
            )
            if room is not None:
                duplicate = duplicate.exclude(pk=room.pk)
            if duplicate.exists():
                return JsonResponse({
                    'success': False,
                    'error': 'A room with this name already exists at that location.',
                }, status=409)
            if room is None:
                room = TimetableRoom()
            room.name = name
            room.code = code
            room.room_type = room_type
            room.capacity = capacity
            room.wing_category = category
            room.is_active = data.get('is_active', room.is_active if room.pk else True) is True
            try:
                with transaction.atomic():
                    room.save()
            except IntegrityError:
                return JsonResponse({
                    'success': False,
                    'error': 'A room with this name already exists at that location.',
                }, status=409)
        return JsonResponse({'success': True, 'room': _room_payload(room)})


@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_room_archive(request, schema_name):
    data, error_response = _read_json_object(request)
    if error_response:
        return error_response
    try:
        room_id = int(data.get('id'))
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'A valid room ID is required.',
        }, status=400)
    with schema_context(schema_name), transaction.atomic():
        try:
            room = TimetableRoom.objects.select_for_update().get(pk=room_id)
        except TimetableRoom.DoesNotExist:
            return JsonResponse({
                'success': False,
                'error': 'Room not found.',
            }, status=404)
        room.is_active = False
        room.save(update_fields=['is_active', 'updated_at'])
    return JsonResponse({'success': True})


def _clock_minutes(value):
    return value.hour * 60 + value.minute


@require_http_methods(['GET', 'POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_teacher_availability(request, schema_name):
    with schema_context(schema_name):
        if request.method == 'GET':
            queryset = TimetableTeacherAvailability.objects.filter(
                is_active=True,
            ).select_related('teacher')
            teacher_id = request.GET.get('teacher_id')
            if teacher_id:
                try:
                    queryset = queryset.filter(teacher_id=int(teacher_id))
                except (TypeError, ValueError):
                    return JsonResponse({
                        'success': False,
                        'error': 'Choose a valid teacher.',
                    }, status=400)
            return JsonResponse({
                'success': True,
                'availability': [{
                    'id': row.id,
                    'teacher_id': row.teacher_id,
                    'teacher': row.teacher.full_name,
                    'day': row.day_of_week,
                    'day_name': row.get_day_of_week_display(),
                    'start': row.start_time.strftime('%H:%M'),
                    'end': row.end_time.strftime('%H:%M'),
                    'reason': row.reason,
                } for row in queryset],
            })

        data, error_response = _read_json_object(request)
        if error_response:
            return error_response
        try:
            teacher_id = int(data.get('teacher_id'))
            day = int(data.get('day'))
            start = datetime.strptime(data.get('start', ''), '%H:%M').time()
            end = datetime.strptime(data.get('end', ''), '%H:%M').time()
        except (TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'Teacher, day, and valid start/end times are required.',
            }, status=400)
        if day not in dict(TimetableTeacherAvailability.DAY_CHOICES):
            return JsonResponse({
                'success': False,
                'error': 'Choose a valid weekday.',
            }, status=400)
        if start >= end:
            return JsonResponse({
                'success': False,
                'error': 'Unavailable start time must be before end time.',
            }, status=400)
        reason = (data.get('reason') or '').strip()
        if len(reason) > 150:
            return JsonResponse({
                'success': False,
                'error': 'Reason must be at most 150 characters.',
            }, status=400)
        try:
            availability_id = int(data['id']) if data.get('id') not in (None, '') else None
        except (TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'A valid availability ID is required.',
            }, status=400)

        with transaction.atomic():
            teacher = Staff.objects.select_for_update().filter(
                pk=teacher_id, status='active',
            ).first()
            if teacher is None:
                return JsonResponse({
                    'success': False,
                    'error': 'Active teacher not found.',
                }, status=404)
            new_interval = (_clock_minutes(start), _clock_minutes(end))
            existing = TimetableTeacherAvailability.objects.filter(
                teacher=teacher,
                day_of_week=day,
                is_active=True,
            )
            if availability_id is not None:
                existing = existing.exclude(pk=availability_id)
            if any(
                new_interval[0] < _clock_minutes(row.end_time)
                and _clock_minutes(row.start_time) < new_interval[1]
                for row in existing
            ):
                return JsonResponse({
                    'success': False,
                    'error': 'This unavailable time overlaps an existing rule for the teacher.',
                }, status=409)
            if availability_id is None:
                row = TimetableTeacherAvailability.objects.create(
                    teacher=teacher,
                    day_of_week=day,
                    start_time=start,
                    end_time=end,
                    reason=reason,
                )
                status_code = 201
            else:
                row = TimetableTeacherAvailability.objects.select_for_update().filter(
                    pk=availability_id,
                    is_active=True,
                ).first()
                if row is None:
                    return JsonResponse({
                        'success': False,
                        'error': 'Availability rule not found.',
                    }, status=404)
                row.teacher = teacher
                row.day_of_week = day
                row.start_time = start
                row.end_time = end
                row.reason = reason
                row.save(update_fields=[
                    'teacher', 'day_of_week', 'start_time', 'end_time',
                    'reason', 'updated_at',
                ])
                status_code = 200
        return JsonResponse({
            'success': True,
            'availability': {
                'id': row.id,
                'teacher': teacher.full_name,
                'day_name': row.get_day_of_week_display(),
                'start': start.strftime('%H:%M'),
                'end': end.strftime('%H:%M'),
                'reason': row.reason,
            },
        }, status=status_code)


@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_teacher_availability_delete(request, schema_name):
    data, error_response = _read_json_object(request)
    if error_response:
        return error_response
    try:
        availability_id = int(data.get('id'))
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'A valid availability ID is required.',
        }, status=400)
    with schema_context(schema_name), transaction.atomic():
        deleted, _ = TimetableTeacherAvailability.objects.filter(
            pk=availability_id,
        ).delete()
    if not deleted:
        return JsonResponse({
            'success': False,
            'error': 'Availability rule not found.',
        }, status=404)
    return JsonResponse({'success': True})


@require_http_methods(['GET', 'POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_load_targets(request, schema_name):
    with schema_context(schema_name):
        if request.method == 'GET':
            try:
                class_id = int(request.GET.get('class_id'))
                school_class = SchoolClass.objects.get(
                    pk=class_id, is_active=True,
                )
            except (TypeError, ValueError, SchoolClass.DoesNotExist):
                return JsonResponse({
                    'success': False,
                    'error': 'Class not found or inactive.',
                }, status=404)
            rows = ClassSubject.objects.filter(
                school_class=school_class,
                is_active=True,
            ).select_related('subject', 'teacher').order_by('subject__name')
            return JsonResponse({
                'success': True,
                'targets': [{
                    'class_subject_id': row.id,
                    'subject_id': row.subject_id,
                    'subject': row.subject.name,
                    'teacher_id': row.teacher_id,
                    'teacher': row.teacher.full_name if row.teacher_id else '',
                    'weekly_periods': row.weekly_periods,
                    'periods_per_lesson': row.periods_per_lesson,
                } for row in rows],
            })

        data, error_response = _read_json_object(request)
        if error_response:
            return error_response
        targets = data.get('targets')
        if not isinstance(targets, list):
            return JsonResponse({
                'success': False,
                'error': 'targets must be a list.',
            }, status=400)
        parsed = []
        seen_ids = set()
        for item in targets:
            if not isinstance(item, dict):
                return JsonResponse({
                    'success': False,
                    'error': 'Every target must be an object.',
                }, status=400)
            try:
                row_id = int(item.get('class_subject_id'))
                weekly_periods = int(item.get('weekly_periods'))
                periods_per_lesson = int(item.get('periods_per_lesson', 1))
            except (TypeError, ValueError):
                return JsonResponse({
                    'success': False,
                    'error': 'Target values must be whole numbers.',
                }, status=400)
            if row_id in seen_ids:
                return JsonResponse({
                    'success': False,
                    'error': 'A subject target was submitted more than once.',
                }, status=400)
            seen_ids.add(row_id)
            if not 0 <= weekly_periods <= 60:
                return JsonResponse({
                    'success': False,
                    'error': 'Weekly periods must be between 0 and 60.',
                }, status=400)
            if not 1 <= periods_per_lesson <= 4:
                return JsonResponse({
                    'success': False,
                    'error': 'Periods per lesson must be between 1 and 4.',
                }, status=400)
            if weekly_periods and weekly_periods % periods_per_lesson:
                return JsonResponse({
                    'success': False,
                    'error': 'Weekly periods must be divisible by periods per lesson.',
                }, status=400)
            parsed.append((row_id, weekly_periods, periods_per_lesson))

        class_id = data.get('class_id')
        try:
            class_id = int(class_id)
        except (TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'A valid class ID is required.',
            }, status=400)
        with transaction.atomic():
            school_class = SchoolClass.objects.select_for_update().filter(
                pk=class_id, is_active=True,
            ).first()
            if school_class is None:
                return JsonResponse({
                    'success': False,
                    'error': 'Class not found or inactive.',
                }, status=404)
            rows = {
                row.id: row
                for row in ClassSubject.objects.select_for_update().filter(
                    school_class=school_class,
                    is_active=True,
                    id__in=seen_ids,
                )
            }
            if rows.keys() != seen_ids:
                return JsonResponse({
                    'success': False,
                    'error': 'One or more subject assignments do not belong to this class.',
                }, status=400)
            for row_id, weekly_periods, periods_per_lesson in parsed:
                row = rows[row_id]
                row.weekly_periods = weekly_periods
                row.periods_per_lesson = periods_per_lesson
            ClassSubject.objects.bulk_update(
                rows.values(),
                ['weekly_periods', 'periods_per_lesson'],
            )
        return JsonResponse({'success': True})


def _category_is_related(left_id, right_id, parent_map):
    if not left_id:
        return True
    if not right_id:
        return False

    def ancestors(category_id):
        found = set()
        current_id = category_id
        while current_id and current_id not in found:
            found.add(current_id)
            current_id = parent_map.get(current_id)
        return found

    return left_id in ancestors(right_id) or right_id in ancestors(left_id)


def _solve_timetable_blocks(blocks, node_limit=50000, time_limit=5):
    blocks.sort(key=lambda block: (
        len(block['domains']),
        -block['lesson_length'],
        block['teacher_id'],
        block['class_id'],
        block['subject_id'],
        block['block_number'],
    ))
    occupied_by_class = {}
    occupied_by_teacher = {}
    class_slot_keys = set()
    subject_day_counts = {}
    class_day_counts = {}
    teacher_day_counts = {}
    last_position_by_target = {}
    plan = []
    started = monotonic()
    search_nodes = 0
    exhausted = False

    def place_block(index):
        nonlocal search_nodes, exhausted
        if index == len(blocks):
            return True
        if search_nodes >= node_limit or monotonic() - started > time_limit:
            exhausted = True
            return False

        block = blocks[index]
        subject_key = (block['class_id'], block['subject_id'])
        target_id = block['target_id']
        previous = last_position_by_target.get(target_id)
        candidates = []
        for domain in block['domains']:
            if previous is not None and domain['position'] <= previous:
                continue
            conflict = False
            for day, order, intervals in domain['slots']:
                if (block['class_id'], day, order) in class_slot_keys:
                    conflict = True
                    break
                for occupied_day, occupied_order, occupied_intervals in (
                    occupied_by_class.get(block['class_id'], [])
                ):
                    if _schedule_slots_conflict(
                        day, order, intervals,
                        occupied_day, occupied_order, occupied_intervals,
                    ):
                        conflict = True
                        break
                if conflict:
                    break
                for occupied_day, occupied_order, occupied_intervals in (
                    occupied_by_teacher.get(block['teacher_id'], [])
                ):
                    if _schedule_slots_conflict(
                        day, order, intervals,
                        occupied_day, occupied_order, occupied_intervals,
                    ):
                        conflict = True
                        break
                if conflict:
                    break
            if not conflict:
                candidates.append(domain)

        candidates.sort(key=lambda domain: (
            subject_day_counts.get((subject_key, domain['position'][0]), 0),
            class_day_counts.get((block['class_id'], domain['position'][0]), 0),
            teacher_day_counts.get((block['teacher_id'], domain['position'][0]), 0),
            domain['position'],
        ))

        for candidate in candidates:
            search_nodes += 1
            if search_nodes >= node_limit or monotonic() - started > time_limit:
                exhausted = True
                return False
            plan.append({'block': block, **candidate})
            for day, order, intervals in candidate['slots']:
                class_slot_keys.add((block['class_id'], day, order))
                occupied_by_class.setdefault(block['class_id'], []).append(
                    (day, order, intervals),
                )
                occupied_by_teacher.setdefault(block['teacher_id'], []).append(
                    (day, order, intervals),
                )
            subject_day = (subject_key, candidate['position'][0])
            class_day = (block['class_id'], candidate['position'][0])
            teacher_day = (block['teacher_id'], candidate['position'][0])
            subject_day_counts[subject_day] = subject_day_counts.get(subject_day, 0) + 1
            class_day_counts[class_day] = class_day_counts.get(class_day, 0) + block['lesson_length']
            teacher_day_counts[teacher_day] = teacher_day_counts.get(teacher_day, 0) + block['lesson_length']
            last_position_by_target[target_id] = candidate['position']
            if place_block(index + 1):
                return True
            plan.pop()
            subject_day_counts[subject_day] -= 1
            class_day_counts[class_day] -= block['lesson_length']
            teacher_day_counts[teacher_day] -= block['lesson_length']
            for day, order, intervals in reversed(candidate['slots']):
                class_slot_keys.remove((block['class_id'], day, order))
                occupied_by_class[block['class_id']].pop()
                occupied_by_teacher[block['teacher_id']].pop()
            if previous is None:
                last_position_by_target.pop(target_id, None)
            else:
                last_position_by_target[target_id] = previous
            if exhausted:
                return False
        return False

    success = place_block(0)
    return success, plan if success else [], search_nodes, exhausted


def _timetable_audit(schema_name, tenant_type):
    with schema_context(schema_name):
        category_parent_map = dict(
            WingCategory.objects.values_list('id', 'parent_id'),
        )
        classes = list(
            SchoolClass.objects.filter(is_active=True)
            .select_related('wing_category')
            .annotate(active_student_count=Count(
                'students',
                filter=Q(students__status='active'),
            ))
            .order_by('name', 'section')
        )
        class_ids = {row.id for row in classes}
        slot_map = _class_period_slots(class_ids)
        assignments = list(
            PeriodTeacherAssignment.objects
            .filter(school_class_id__in=class_ids, subject__isnull=False)
            .select_related(
                'school_class', 'school_class__wing_category', 'subject',
                'teacher', 'room', 'room__wing_category',
            )
            .order_by('day_of_week', 'period_order', 'id')
        )
        class_subjects = {
            (row.school_class_id, row.subject_id): row
            for row in ClassSubject.objects.filter(
                school_class_id__in=class_ids,
                is_active=True,
            ).select_related('teacher', 'subject')
        }
        teacher_ids = {
            row.teacher_id for row in class_subjects.values()
            if row.teacher_id
        } | {
            row.teacher_id for row in assignments if row.teacher_id
        }
        unavailable_by_teacher_day = {}
        for unavailable in TimetableTeacherAvailability.objects.filter(
            teacher_id__in=teacher_ids,
            is_active=True,
        ).select_related('teacher'):
            unavailable_by_teacher_day.setdefault(
                (unavailable.teacher_id, unavailable.day_of_week), [],
            ).append((
                _clock_minutes(unavailable.start_time),
                _clock_minutes(unavailable.end_time),
                unavailable.reason,
            ))
        issues = []
        if not classes:
            issues.append({
                'severity': 'error',
                'code': 'no_active_classes',
                'message': 'Add at least one active class before publishing a timetable.',
            })
        valid_entries = []
        for assignment in assignments:
            school_class = assignment.school_class
            key = (assignment.day_of_week, assignment.period_order)
            intervals = slot_map.get(school_class.id, {}).get(key, set())
            class_name = get_class_display_name(
                school_class, tenant_type,
            )
            if not intervals:
                issues.append({
                    'severity': 'error',
                    'code': 'invalid_slot',
                    'message': (
                        f'{class_name}: {assignment.get_day_of_week_display()} '
                        f'period {assignment.period_order} is not in its assigned timetable.'
                    ),
                    'class_id': school_class.id,
                })
                continue
            class_subject = class_subjects.get(
                (school_class.id, assignment.subject_id),
            )
            teacher = class_subject.teacher if class_subject else assignment.teacher
            if class_subject is None or teacher is None or teacher.status != 'active':
                issues.append({
                    'severity': 'error',
                    'code': 'unassigned_teacher',
                    'message': f'{class_name}: {assignment.subject.name} has no active assigned teacher.',
                    'class_id': school_class.id,
                    'subject_id': assignment.subject_id,
                })
                continue
            unavailable = unavailable_by_teacher_day.get(
                (teacher.id, assignment.day_of_week), [],
            )
            blocked_intervals = [
                (start, end) for start, end, _ in unavailable
            ]
            if unavailable and (
                not intervals
                or any(
                    start < occupied_end and occupied_start < end
                    for occupied_start, occupied_end in intervals
                    for start, end in blocked_intervals
                )
            ):
                reasons = ', '.join(
                    reason for _, _, reason in unavailable if reason
                )
                issues.append({
                    'severity': 'error',
                    'code': 'teacher_unavailable',
                    'message': (
                        f'{teacher.full_name} is unavailable during '
                        f'{assignment.get_day_of_week_display()} period '
                        f'{assignment.period_order}'
                        + (f' ({reasons})' if reasons else '.')
                    ),
                    'class_id': school_class.id,
                    'teacher_id': teacher.id,
                    'day': assignment.day_of_week,
                    'period': assignment.period_order,
                })
            room = assignment.room
            if room and not room.is_active:
                issues.append({
                    'severity': 'error',
                    'code': 'inactive_room',
                    'message': f'{class_name}: {room.name} is archived but still assigned.',
                    'class_id': school_class.id,
                    'room_id': room.id,
                })
            if room and not _category_is_related(
                room.wing_category_id,
                school_class.wing_category_id,
                category_parent_map,
            ):
                issues.append({
                    'severity': 'error',
                    'code': 'room_campus_mismatch',
                    'message': f'{class_name}: {room.name} is outside this class campus/wing.',
                    'class_id': school_class.id,
                    'room_id': room.id,
                })
            if room and room.capacity:
                enrollment = school_class.active_student_count
                if enrollment > room.capacity:
                    issues.append({
                        'severity': 'error',
                        'code': 'room_capacity',
                        'message': (
                            f'{class_name}: {room.name} seats {room.capacity}, '
                            f'but the class has {enrollment} active students.'
                        ),
                        'class_id': school_class.id,
                        'room_id': room.id,
                    })
            valid_entries.append({
                'assignment': assignment,
                'class_subject': class_subject,
                'teacher': teacher,
                'room': room,
                'intervals': intervals,
                'class_name': class_name,
            })

        for index, entry in enumerate(valid_entries):
            assignment = entry['assignment']
            for other in valid_entries[index + 1:]:
                other_assignment = other['assignment']
                if not _schedule_slots_conflict(
                    assignment.day_of_week,
                    assignment.period_order,
                    entry['intervals'],
                    other_assignment.day_of_week,
                    other_assignment.period_order,
                    other['intervals'],
                ):
                    continue
                conflicts = []
                if assignment.school_class_id == other_assignment.school_class_id:
                    conflicts.append((
                        'class_overlap',
                        f'{entry["class_name"]} has two lessons at the same time.',
                    ))
                if entry['teacher'].id == other['teacher'].id:
                    conflicts.append((
                        'teacher_overlap',
                        f'{entry["teacher"].full_name} is double-booked: '
                        f'{entry["class_name"]} and {other["class_name"]}.',
                    ))
                if (
                    entry['room'] and other['room']
                    and entry['room'].id == other['room'].id
                ):
                    conflicts.append((
                        'room_overlap',
                        f'{entry["room"].name} is double-booked: '
                        f'{entry["class_name"]} and {other["class_name"]}.',
                    ))
                for code, message in conflicts:
                    issues.append({
                        'severity': 'error',
                        'code': code,
                        'message': message,
                        'class_id': assignment.school_class_id,
                        'day': assignment.day_of_week,
                        'period': assignment.period_order,
                    })

        target_rows = list(
            ClassSubject.objects.filter(
                school_class_id__in=class_ids,
                is_active=True,
                weekly_periods__gt=0,
            ).select_related('school_class', 'subject')
        )
        entries_by_subject = {}
        for entry in valid_entries:
            assignment = entry['assignment']
            subject_days = entries_by_subject.setdefault(
                (assignment.school_class_id, assignment.subject_id), {},
            )
            subject_days.setdefault(assignment.day_of_week, []).append(entry)

        for target in target_rows:
            lesson_length = target.periods_per_lesson
            if lesson_length <= 1:
                continue
            for day, day_entries in entries_by_subject.get(
                (target.school_class_id, target.subject_id), {},
            ).items():
                day_entries.sort(
                    key=lambda entry: entry['assignment'].period_order,
                )
                run = []
                runs = []
                for entry in day_entries:
                    if run:
                        previous = run[-1]
                        previous_assignment = previous['assignment']
                        current_assignment = entry['assignment']
                        adjacent = (
                            current_assignment.period_order
                            == previous_assignment.period_order + 1
                            and any(
                                end == start
                                for _, end in previous['intervals']
                                for start, _ in entry['intervals']
                            )
                        )
                        if not adjacent:
                            runs.append(run)
                            run = []
                    run.append(entry)
                if run:
                    runs.append(run)
                broken_run = next(
                    (len(period_run) for period_run in runs
                     if len(period_run) % lesson_length),
                    None,
                )
                if broken_run is not None:
                    issues.append({
                        'severity': 'error',
                        'code': 'lesson_block_split',
                        'message': (
                            f'{get_class_display_name(target.school_class, tenant_type)}: '
                            f'{target.subject.name} requires {lesson_length}-period '
                            f'lessons, but a {broken_run}-period block is scheduled '
                            f'on {dict(PeriodTeacherAssignment.DAY_CHOICES).get(day, day)}.'
                        ),
                        'class_id': target.school_class_id,
                        'subject_id': target.subject_id,
                        'day': day,
                    })

        actual_counts = {}
        for assignment in assignments:
            actual_counts[(assignment.school_class_id, assignment.subject_id)] = (
                actual_counts.get(
                    (assignment.school_class_id, assignment.subject_id), 0,
                ) + 1
            )
        for target in target_rows:
            actual = actual_counts.get(
                (target.school_class_id, target.subject_id), 0,
            )
            if actual != target.weekly_periods:
                issues.append({
                    'severity': 'warning',
                    'code': 'weekly_load_mismatch',
                    'message': (
                        f'{get_class_display_name(target.school_class, tenant_type)}: '
                        f'{target.subject.name} has {actual}/{target.weekly_periods} '
                        f'planned periods per week.'
                    ),
                    'class_id': target.school_class_id,
                    'subject_id': target.subject_id,
                })
        assigned_class_ids = set(
            ClassTimetableAssignment.objects.filter(
                school_class_id__in=class_ids,
            ).values_list('school_class_id', flat=True)
        )
        classes_with_lessons = {
            entry['assignment'].school_class_id for entry in valid_entries
        }
        classes_without_schedule = [
            get_class_display_name(school_class, tenant_type)
            for school_class in classes
            if school_class.id not in assigned_class_ids
        ]
        for school_class in classes:
            if school_class.id not in assigned_class_ids:
                issues.append({
                    'severity': 'error',
                    'code': 'class_missing_pattern',
                    'message': (
                        f'{get_class_display_name(school_class, tenant_type)} '
                        'has no assigned period pattern.'
                    ),
                    'class_id': school_class.id,
                })
            elif school_class.id not in classes_with_lessons:
                issues.append({
                    'severity': 'error',
                    'code': 'class_no_lessons',
                    'message': (
                        f'{get_class_display_name(school_class, tenant_type)} '
                        'has a period pattern but no scheduled lessons.'
                    ),
                    'class_id': school_class.id,
                })
        return {
            'issues': issues,
            'entries': valid_entries,
            'classes_without_schedule': classes_without_schedule,
            'class_count': len(classes),
            'entry_count': len(assignments),
            'error_count': sum(issue['severity'] == 'error' for issue in issues),
            'warning_count': sum(issue['severity'] == 'warning' for issue in issues),
        }


@require_http_methods(['GET'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_validate(request, schema_name):
    tenant = get_tenant(request, schema_name)
    audit = _timetable_audit(schema_name, tenant.tenant_type)
    return JsonResponse({
        'success': True,
        'summary': {
            'classes': audit['class_count'],
            'scheduled_periods': audit['entry_count'],
            'errors': audit['error_count'],
            'warnings': audit['warning_count'],
            'classes_without_schedule': audit['classes_without_schedule'],
        },
        'issues': audit['issues'],
    })


@require_http_methods(['POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_generate(request, schema_name):
    data, error_response = _read_json_object(request)
    if error_response:
        return error_response
    if data.get('replace_existing') is not True:
        return JsonResponse({
            'success': False,
            'error': 'Confirm that the existing draft may be replaced.',
        }, status=400)

    tenant = get_tenant(request, schema_name)
    tenant_type = tenant.tenant_type
    with transaction.atomic(), schema_context(schema_name):
        classes = list(
            SchoolClass.objects.select_for_update(of=('self',))
            .filter(is_active=True)
            .select_related('wing_category')
            .order_by('id')
        )
        if not classes:
            return JsonResponse({
                'success': False,
                'error': 'Add at least one active class before generating a timetable.',
            }, status=409)

        class_ids = {row.id for row in classes}
        class_subjects = list(
            ClassSubject.objects.select_for_update(of=('self',))
            .filter(school_class_id__in=class_ids, is_active=True)
            .select_related('school_class', 'subject', 'teacher')
            .order_by('school_class_id', 'subject__name')
        )
        class_subjects_by_class = {}
        setup_errors = []
        for class_subject in class_subjects:
            class_name = get_class_display_name(
                class_subject.school_class, tenant_type,
            )
            class_subjects_by_class.setdefault(
                class_subject.school_class_id, [],
            ).append(class_subject)
            if class_subject.teacher_id is None or class_subject.teacher.status != 'active':
                setup_errors.append(
                    f'{class_name}: assign an active teacher to {class_subject.subject.name}.'
                )
            if not 1 <= class_subject.periods_per_lesson <= 4:
                setup_errors.append(
                    f'{class_name}: {class_subject.subject.name} has an invalid lesson-block length.'
                )
            if class_subject.weekly_periods <= 0:
                setup_errors.append(
                    f'{class_name}: set a weekly period target for {class_subject.subject.name}.'
                )
            elif (
                1 <= class_subject.periods_per_lesson <= 4
                and class_subject.weekly_periods % class_subject.periods_per_lesson
            ):
                setup_errors.append(
                    f'{class_name}: {class_subject.subject.name} target must fit complete lesson blocks.'
                )

        for school_class in classes:
            if school_class.id not in class_subjects_by_class:
                setup_errors.append(
                    f'{get_class_display_name(school_class, tenant_type)}: '
                    'assign subjects and teachers first.'
                )

        slots_by_class = _class_period_slots(class_ids)
        assignments = list(
            ClassTimetableAssignment.objects.select_for_update()
            .filter(school_class_id__in=class_ids)
            .select_related('timetable')
        )
        classes_with_patterns = {
            assignment.school_class_id for assignment in assignments
            if assignment.timetable_id
        }
        for school_class in classes:
            if school_class.id not in classes_with_patterns:
                setup_errors.append(
                    f'{get_class_display_name(school_class, tenant_type)}: '
                    'assign a period pattern first.'
                )
            elif not slots_by_class.get(school_class.id):
                setup_errors.append(
                    f'{get_class_display_name(school_class, tenant_type)}: '
                    'the assigned pattern has no usable periods.'
                )

        if setup_errors:
            return JsonResponse({
                'success': False,
                'error': 'Finish the required setup before generating.',
                'issues': setup_errors,
            }, status=409)

        teacher_ids = sorted({
            row.teacher_id for row in class_subjects if row.teacher_id
        })
        list(
            Staff.objects.select_for_update()
            .filter(id__in=teacher_ids)
            .order_by('id')
            .values_list('id', flat=True)
        )
        unavailable_by_teacher_day = {}
        for row in TimetableTeacherAvailability.objects.select_for_update().filter(
            teacher_id__in=teacher_ids,
            is_active=True,
        ):
            unavailable_by_teacher_day.setdefault(
                (row.teacher_id, row.day_of_week), [],
            ).append((
                _clock_minutes(row.start_time),
                _clock_minutes(row.end_time),
            ))

        blocks = []
        required_periods_by_class = {}
        for class_subject in class_subjects:
            school_class_id = class_subject.school_class_id
            teacher_id = class_subject.teacher_id
            lesson_length = class_subject.periods_per_lesson
            class_slots = slots_by_class.get(school_class_id, {})
            required_periods = class_subject.weekly_periods
            required_periods_by_class[school_class_id] = (
                required_periods_by_class.get(school_class_id, 0)
                + required_periods
            )
            if required_periods > len(class_slots):
                setup_errors.append(
                    f'{get_class_display_name(class_subject.school_class, tenant_type)}: '
                    f'{class_subject.subject.name} needs {required_periods} periods, '
                    f'but only {len(class_slots)} periods are available.'
                )
                continue

            domains = []
            by_day = {}
            for (day, order), intervals in class_slots.items():
                by_day.setdefault(day, []).append((order, intervals))
            for day, period_rows in by_day.items():
                period_rows.sort(key=lambda row: row[0])
                for order, intervals in period_rows:
                    placement = []
                    previous_intervals = None
                    for offset in range(lesson_length):
                        period_intervals = class_slots.get((day, order + offset))
                        if not period_intervals:
                            break
                        if previous_intervals is not None and not any(
                            left_end == right_start
                            for _, left_end in previous_intervals
                            for right_start, _ in period_intervals
                        ):
                            break
                        blocked = unavailable_by_teacher_day.get(
                            (teacher_id, day), [],
                        )
                        if any(
                            blocked_start < occupied_end
                            and occupied_start < blocked_end
                            for occupied_start, occupied_end in period_intervals
                            for blocked_start, blocked_end in blocked
                        ):
                            break
                        placement.append((
                            day,
                            order + offset,
                            tuple(sorted(period_intervals)),
                        ))
                        previous_intervals = period_intervals
                    if len(placement) == lesson_length:
                        domains.append({
                            'position': (day, order),
                            'slots': tuple(placement),
                        })

            lesson_count = required_periods // lesson_length
            if not domains:
                setup_errors.append(
                    f'{get_class_display_name(class_subject.school_class, tenant_type)}: '
                    f'no valid {lesson_length}-period block is available for {class_subject.subject.name}.'
                )
                continue
            for block_number in range(lesson_count):
                blocks.append({
                    'class_subject': class_subject,
                    'target_id': class_subject.id,
                    'subject_id': class_subject.subject_id,
                    'class_id': school_class_id,
                    'teacher_id': teacher_id,
                    'lesson_length': lesson_length,
                    'block_number': block_number,
                    'domains': domains,
                })

        for school_class in classes:
            required = required_periods_by_class.get(school_class.id, 0)
            available = len(slots_by_class.get(school_class.id, {}))
            if required > available:
                setup_errors.append(
                    f'{get_class_display_name(school_class, tenant_type)}: '
                    f'{required} required teaching periods exceed {available} available periods.'
                )

        if setup_errors:
            return JsonResponse({
                'success': False,
                'error': 'The current period patterns cannot satisfy the teaching requirements.',
                'issues': setup_errors,
            }, status=409)

        if len(blocks) > 700:
            return JsonResponse({
                'success': False,
                'error': (
                    'This timetable is too large for one automatic generation run. '
                    'Reduce its scope and try again.'
                ),
            }, status=422)

        solved, plan, search_nodes, exhausted = _solve_timetable_blocks(blocks)
        if not solved:
            return JsonResponse({
                'success': False,
                'error': (
                    'No conflict-free timetable could be found within the search limit.'
                    if exhausted else
                    'The requirements cannot fit together. Review teacher availability, '
                    'weekly loads, lesson blocks, and period patterns.'
                ),
                'search_nodes': search_nodes,
            }, status=422 if exhausted else 409)

        username = (
            request.session.get('school_admin_username') or 'admin'
        )[:150]
        generated = [
            PeriodTeacherAssignment(
                school_class_id=placement['block']['class_id'],
                day_of_week=day,
                period_order=order,
                subject_id=placement['block']['class_subject'].subject_id,
                teacher_id=placement['block']['teacher_id'],
                created_by=username,
                updated_by=username,
            )
            for placement in plan
            for day, order, _ in placement['slots']
        ]
        PeriodTeacherAssignment.objects.filter(
            school_class_id__in=class_ids,
        ).delete()
        PeriodTeacherAssignment.objects.bulk_create(generated)
        audit = _timetable_audit(
            schema_name,
            tenant_type,
        )
        if audit['error_count']:
            transaction.set_rollback(True)
            return JsonResponse({
                'success': False,
                'error': 'The generated draft failed the final validation and was not saved.',
                'issues': audit['issues'],
            }, status=409)

        assigned_periods = len(generated)
        available_periods = sum(len(slots) for slots in slots_by_class.values())

    return JsonResponse({
        'success': True,
        'generated_periods': assigned_periods,
        'unused_periods': available_periods - assigned_periods,
        'classes': len(classes),
        'search_nodes': search_nodes,
        'rooms_note': 'Rooms are left unassigned; choose rooms in the schedule editor.',
    })


@require_http_methods(['GET', 'POST'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_publications(request, schema_name):
    if request.method == 'GET':
        with schema_context(schema_name):
            publications = list(TimetablePublication.objects.all()[:20])
        return JsonResponse({
            'success': True,
            'publications': [{
                'id': row.id,
                'title': row.title,
                'academic_year': row.academic_year,
                'entry_count': row.entry_count,
                'published_by': row.published_by,
                'published_at': row.published_at.isoformat(),
            } for row in publications],
        })

    data, error_response = _read_json_object(request)
    if error_response:
        return error_response
    title = (data.get('title') or '').strip()
    academic_year = (data.get('academic_year') or '').strip()
    if not title or len(title) > 120:
        return JsonResponse({
            'success': False,
            'error': 'Publication name is required and must be at most 120 characters.',
        }, status=400)
    if len(academic_year) > 20:
        return JsonResponse({
            'success': False,
            'error': 'Academic year must be at most 20 characters.',
        }, status=400)

    with transaction.atomic(), schema_context(schema_name):
        tenant = get_tenant(request, schema_name)
        audit = _timetable_audit(schema_name, tenant.tenant_type)
        if audit['error_count']:
            return JsonResponse({
                'success': False,
                'error': 'Resolve all timetable errors before publishing.',
                'issues': audit['issues'],
            }, status=409)
        snapshot = []
        for entry in audit['entries']:
            assignment = entry['assignment']
            intervals = sorted(entry['intervals'])
            snapshot.append({
                'class_id': assignment.school_class_id,
                'class_name': entry['class_name'],
                'day': assignment.day_of_week,
                'period': assignment.period_order,
                'intervals': [
                    {'start_minute': interval[0], 'end_minute': interval[1]}
                    for interval in intervals
                ],
                'subject_id': assignment.subject_id,
                'subject': assignment.subject.name,
                'teacher_id': entry['teacher'].id,
                'teacher': entry['teacher'].full_name,
                'room_id': entry['room'].id if entry['room'] else None,
                'room': entry['room'].name if entry['room'] else '',
                'campus_id': assignment.school_class.wing_category_id,
                'campus': (
                    assignment.school_class.wing_category.name
                    if assignment.school_class.wing_category_id else ''
                ),
            })
        publication = TimetablePublication.objects.create(
            title=title,
            academic_year=academic_year,
            snapshot=snapshot,
            entry_count=len(snapshot),
            published_by=(
                request.session.get('school_admin_username') or 'admin'
            )[:150],
        )
    return JsonResponse({
        'success': True,
        'publication': {
            'id': publication.id,
            'title': publication.title,
            'entry_count': publication.entry_count,
            'published_at': publication.published_at.isoformat(),
        },
        'warnings': audit['warning_count'],
    }, status=201)


@require_http_methods(['GET'])
@require_tenant_type(['school', 'wing_school', 'single_small_school'])
@require_school_feature('timetable_management')
def api_timetable_publication_detail(request, schema_name, publication_id):
    with schema_context(schema_name):
        publication = TimetablePublication.objects.filter(
            pk=publication_id,
        ).first()
        if publication is None:
            return JsonResponse({
                'success': False,
                'error': 'Published timetable version not found.',
            }, status=404)
        return JsonResponse({
            'success': True,
            'publication': {
                'id': publication.id,
                'title': publication.title,
                'academic_year': publication.academic_year,
                'entry_count': publication.entry_count,
                'published_by': publication.published_by,
                'published_at': publication.published_at.isoformat(),
                'snapshot': publication.snapshot,
            },
        })
