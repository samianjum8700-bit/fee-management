from collections import defaultdict

from axis_saas.models import (
    ClassSubject,
    ClassTimetableAssignment,
    PeriodTeacherAssignment,
)
from axis_saas.utils.class_display import get_class_display_name


DAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')


def _build_class_days(timetable_assignments, period_assignments, teacher_by_subject):
    day_slots = defaultdict(dict)
    day_names = {}

    for assignment in timetable_assignments:
        timetable = assignment.timetable
        for day in timetable.days or []:
            day_number = int(day.get('day_of_week', 0))
            day_names.setdefault(day_number, day.get('day_label') or DAY_NAMES[day_number])
            for period in day.get('periods') or []:
                order = period.get('order')
                key = ('break', period.get('start'), period.get('end')) if period.get('is_break') else ('period', int(order))
                day_slots[day_number].setdefault(key, {
                    'order': order,
                    'start': period.get('start', ''),
                    'end': period.get('end', ''),
                    'is_break': bool(period.get('is_break')),
                    'subject': '',
                    'teacher': '',
                    'teacher_id': None,
                    'room': '',
                })

    for assignment in period_assignments:
        slot = day_slots.get(assignment.day_of_week, {}).get(('period', assignment.period_order))
        if slot is None:
            continue
        slot['subject'] = assignment.subject.name if assignment.subject else ''
        if assignment.subject_id in teacher_by_subject:
            subject_teacher = teacher_by_subject[assignment.subject_id]
            slot['teacher'] = subject_teacher.full_name if subject_teacher else ''
            slot['teacher_id'] = subject_teacher.id if subject_teacher else None
        else:
            slot['teacher'] = assignment.teacher.full_name if assignment.teacher else ''
            slot['teacher_id'] = assignment.teacher_id
        slot['room'] = assignment.room.name if assignment.room else ''

    return [
        {
            'day': day_number,
            'name': day_names[day_number],
            'periods': sorted(
                day_slots[day_number].values(),
                key=lambda slot: (slot['start'], slot['end'], slot['order'] or 0),
            ),
        }
        for day_number in sorted(day_slots)
    ]


def get_class_weekly_timetable(school_class):
    timetable_assignments = list(
        ClassTimetableAssignment.objects
        .filter(school_class_id=school_class.id)
        .select_related('timetable')
        .order_by('assigned_at', 'id')
    )
    period_assignments = list(
        PeriodTeacherAssignment.objects
        .filter(school_class_id=school_class.id)
        .select_related('subject', 'teacher', 'room')
    )
    teacher_by_subject = {
        row.subject_id: row.teacher
        for row in ClassSubject.objects
        .filter(school_class_id=school_class.id, is_active=True)
        .select_related('teacher')
    }
    return _build_class_days(
        timetable_assignments,
        period_assignments,
        teacher_by_subject,
    )


def get_teacher_weekly_timetable(teacher, tenant_type):
    class_subjects = list(
        ClassSubject.objects
        .filter(teacher_id=teacher.id, is_active=True, school_class__is_active=True)
        .select_related('school_class__wing_category', 'teacher')
        .order_by('school_class__name', 'school_class__section', 'subject__name')
    )
    class_ids = {row.school_class_id for row in class_subjects}
    if not class_ids:
        return []

    all_class_subjects = list(
        ClassSubject.objects
        .filter(school_class_id__in=class_ids, is_active=True)
        .select_related('teacher')
    )
    subjects_by_class = defaultdict(dict)
    for row in all_class_subjects:
        subjects_by_class[row.school_class_id][row.subject_id] = row.teacher

    timetable_assignments = list(
        ClassTimetableAssignment.objects
        .filter(school_class_id__in=class_ids)
        .select_related('timetable')
        .order_by('assigned_at', 'id')
    )
    assignments_by_class = defaultdict(list)
    for assignment in timetable_assignments:
        assignments_by_class[assignment.school_class_id].append(assignment)

    period_assignments = list(
        PeriodTeacherAssignment.objects
        .filter(school_class_id__in=class_ids)
        .select_related('subject', 'teacher', 'room')
    )
    periods_by_class = defaultdict(list)
    for assignment in period_assignments:
        periods_by_class[assignment.school_class_id].append(assignment)

    classes = {}
    for row in class_subjects:
        classes[row.school_class_id] = row.school_class

    entries = []
    for class_id, school_class in classes.items():
        days = _build_class_days(
            assignments_by_class[class_id],
            periods_by_class[class_id],
            subjects_by_class[class_id],
        )
        class_name = get_class_display_name(school_class, tenant_type)
        for day in days:
            for period in day['periods']:
                if period['teacher_id'] != teacher.id or not period['subject']:
                    continue
                entries.append({
                    **period,
                    'day': day['day'],
                    'day_name': day['name'],
                    'class_name': class_name,
                })
    return sorted(
        entries,
        key=lambda row: (row['day'], row['start'], row['class_name'], row['order'] or 0),
    )
