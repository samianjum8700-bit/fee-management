"""Timetable API behaviour tests (TIMETABLE_HARDENING_V1_PHASE2).

The first timetable test file (``test_timetable.py``) covers DB-level
constraints only: case-insensitive label uniqueness, ScheduleLabel.name
uniqueness, PeriodsTimetable defaults. Five tests, roughly 5% of the
actual behaviour.

This file covers the actual view and API behaviour:

  * ``api_save_day_schedules``
      - create + update + delete in a single POST
      - empty-payload guard (default refuses; ``allow_empty=True`` allows)
      - optimistic-lock conflict -> HTTP 409
      - duplicate (label, day) inside one payload -> HTTP 400
  * ``api_add_bunch``
      - break that swallows the whole class window -> HTTP 400
      - stale slot mismatch vs the current calendar -> HTTP 400
  * ``api_update_label``
      - rename cascades to DaySchedule and PeriodsTimetable
      - rename collision on the same (calendar, day) -> HTTP 400
  * ``_reconcile_timetables``
      - orphaned timetable auto-deleted
      - delete notification created
  * ``api_batch_update_label_times``
      - multi-day timing update + duration recompute
      - unknown label -> HTTP 404
  * ``ClassTimetableAssignment`` (ASSIGN_MULTI_TIMETABLE_V1)
      - a class may hold MULTIPLE timetables
      - same timetable twice -> IntegrityError
      - cascade delete
      - GET /available-timetables/ filter by existing label
      - POST /assign/submit/ same-label enforcement + duplicate guard
      - assignment page renders with 2+ assignments

Run:

    python manage.py test axis_saas.tests.test_timetable_api

If the test database cannot be created, grant ``CREATEDB`` to the role
in ``DATABASE_URL`` (a different PostgreSQL role from your OS user):

    sudo -u postgres psql -c "ALTER ROLE fee_user CREATEDB;"
"""

import json

from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase, TestCase
from django_tenants.utils import schema_context

from axis_saas.models import (
    AcademicCalendar,
    ClassSubject,
    ClassTimetableAssignment,
    DaySchedule,
    Notification,
    PeriodTeacherAssignment,
    PeriodsTimetable,
    ScheduleLabel,
    SchoolClass,
    SchoolClient,
    Staff,
    Subject,
    TimetablePublication,
    TimetableRoom,
    TimetableTeacherAvailability,
)
from axis_saas.views.timetable_workspace import _solve_timetable_blocks
from axis_saas.utils.timetable_display import (
    get_class_weekly_timetable,
    get_teacher_weekly_timetable,
)


class TimetableGeneratorSolverTests(SimpleTestCase):

    @staticmethod
    def _block(target_id, class_id, teacher_id, positions):
        return {
            'target_id': target_id,
            'subject_id': target_id,
            'class_id': class_id,
            'teacher_id': teacher_id,
            'lesson_length': 1,
            'block_number': 0,
            'domains': [{
                'position': (day, order),
                'slots': ((day, order, (interval,)),),
            } for day, order, interval in positions],
        }

    def test_solver_finds_an_alternate_slot_to_avoid_teacher_collision(self):
        blocks = [
            self._block(1, 1, 9, [
                (0, 1, (480, 525)),
                (0, 2, (525, 570)),
            ]),
            self._block(2, 2, 9, [
                (0, 1, (480, 525)),
            ]),
        ]

        solved, plan, _, exhausted = _solve_timetable_blocks(blocks)

        self.assertTrue(solved)
        self.assertFalse(exhausted)
        self.assertEqual(len(plan), 2)
        placements = {
            placement['block']['class_id']: placement['position']
            for placement in plan
        }
        self.assertEqual(placements[1], (0, 2))
        self.assertEqual(placements[2], (0, 1))

    def test_solver_rejects_an_unavoidable_teacher_collision(self):
        blocks = [
            self._block(1, 1, 9, [(0, 1, (480, 525))]),
            self._block(2, 2, 9, [(0, 1, (480, 525))]),
        ]

        solved, plan, _, exhausted = _solve_timetable_blocks(blocks)

        self.assertFalse(solved)
        self.assertFalse(exhausted)
        self.assertEqual(plan, [])


# =====================================================================
# Base class — one tenant, one authenticated admin session
# =====================================================================

class TimetableAPITestBase(TestCase):
    """One tenant, one authenticated admin session.

    TIMETABLE_API_TESTS_FIX_V1
    --------------------------
    django-tenants TestCase rolls back the SchoolClient ROW but not
    the physical PostgreSQL schema, AND it does not reset
    ``connection.schema_name`` between test methods. The original
    setUp therefore left the connection on ``tt-api-test`` after the
    first test and every subsequent setUp failed with::

        Exception: Can't create tenant outside the public schema.
        Current schema is tt-api-test.

    We force public before create, force public after create, and
    explicitly drop the tenant schema in tearDown so the suite is
    repeatable.
    """

    def setUp(self):
        from django.db import connection as _conn
        _conn.set_schema_to_public()

        self.tenant = SchoolClient.objects.create(
            schema_name="tt-api-test",
            name="TT API Test School",
            admin_username="admin",
            admin_password="admin123",
            enabled_features=[
                "timetable_management",
                "classes_management",
                "dashboard",
            ],
        )
        # SchoolClient.save() with auto_create_schema=True leaves the
        # connection on the freshly-created tenant schema. Switch back
        # so the rest of setUp runs on public.
        _conn.set_schema_to_public()

        self.client = Client()
        session = self.client.session
        session["school_admin_authenticated"] = True
        session["school_admin_schema"] = self.tenant.schema_name
        session["school_admin_username"] = "admin"
        session.save()

    def tearDown(self):
        from django.db import connection as _conn
        _conn.set_schema_to_public()
        try:
            self.tenant.delete(force_drop=True)
        except TypeError:
            try:
                self.tenant.delete()
            except Exception:
                pass
        except Exception:
            pass
        _conn.set_schema_to_public()

    # --- helpers --------------------------------------------------

    def url(self, path):
        return f"/portal/{self.tenant.schema_name}/{path.lstrip('/')}"

    def _ensure_calendar(self):
        with schema_context(self.tenant.schema_name):
            cal, _ = AcademicCalendar.objects.get_or_create(pk=1)
            return cal

    def _post_json(self, path, payload):
        return self.client.post(
            self.url(path),
            data=json.dumps(payload),
            content_type="application/json",
        )


# =====================================================================
# api_save_day_schedules
# =====================================================================

class CentralTimetableWorkspaceTests(TimetableAPITestBase):

    def test_workspace_shows_timetable_inventory_and_setup_actions(self):
        with schema_context(self.tenant.schema_name):
            label = ScheduleLabel.objects.create(name="Senior")
            PeriodsTimetable.objects.create(
                title="Senior Morning",
                label=label,
                days=[{
                    "day_of_week": 0,
                    "day_label": "Monday",
                    "start": "08:00",
                    "end": "12:00",
                    "periods_count": 4,
                    "periods": [
                        {"order": 1, "start": "08:00", "end": "09:00", "is_break": False},
                        {"order": 2, "start": "09:00", "end": "10:00", "is_break": False},
                    ],
                }],
            )

        response = self.client.get(self.url("timetable/"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Timetable studio")
        self.assertContains(response, "Create a weekly period pattern")
        self.assertContains(response, "Senior Morning")
        self.assertContains(response, "Readiness check")
        self.assertContains(response, "Build schedule")
        self.assertContains(response, "Rooms &amp; teaching loads")
        self.assertContains(response, "Daily cover")
        self.assertContains(response, "Class setup status")
        self.assertEqual(len(response.context["timetable_cards"]), 1)
        self.assertEqual(response.context["timetable_cards"][0]["period_count"], 2)

    def test_workspace_script_is_rendered_in_the_supported_base_block(self):
        response = self.client.get(self.url("timetable/"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "document.querySelectorAll('.tt-tab')")
        self.assertContains(response, "id=\"generateSchedule\"")
        self.assertContains(response, 'data-open-panel="periods"')
        self.assertContains(response, 'data-open-panel="resources"')
        self.assertContains(response, 'data-open-panel="builder"')
        self.assertContains(response, "function activatePanel(name)")
        self.assertContains(response, "button.dataset.openPanel")
        self.assertContains(response, 'id="patternDialog"')
        self.assertContains(response, 'id="openPatternCreate"')
        self.assertContains(response, 'id="roomDialog"')
        self.assertContains(response, 'id="targetDialog"')


class TimetableDisplayTests(TimetableAPITestBase):

    def test_class_and_teacher_sheets_merge_patterns_and_use_current_subject_teacher(self):
        with schema_context(self.tenant.schema_name):
            school_class = SchoolClass.objects.create(name='Grade 6', section='A')
            teacher = Staff.objects.create(
                first_name='Amina',
                last_name='Teacher',
                email='amina.teacher@example.com',
                job_title='Teacher',
                department='teaching',
                phone='03000000000',
                role='teacher',
                status='active',
            )
            subject = Subject.objects.create(name='Science')
            ClassSubject.objects.create(
                school_class=school_class,
                subject=subject,
                teacher=teacher,
            )
            label = ScheduleLabel.objects.create(name='Main')
            monday = PeriodsTimetable.objects.create(
                title='Monday pattern',
                label=label,
                days=[{
                    'day_of_week': 0,
                    'day_label': 'Monday',
                    'periods': [
                        {'order': 1, 'start': '08:00', 'end': '08:45', 'is_break': False},
                        {'order': 2, 'start': '08:45', 'end': '09:30', 'is_break': False},
                    ],
                }],
            )
            tuesday = PeriodsTimetable.objects.create(
                title='Tuesday pattern',
                label=label,
                days=[{
                    'day_of_week': 1,
                    'day_label': 'Tuesday',
                    'periods': [
                        {'order': 1, 'start': '08:00', 'end': '08:45', 'is_break': False},
                    ],
                }],
            )
            ClassTimetableAssignment.objects.create(
                school_class=school_class, timetable=monday,
            )
            ClassTimetableAssignment.objects.create(
                school_class=school_class, timetable=tuesday,
            )
            PeriodTeacherAssignment.objects.create(
                school_class=school_class,
                day_of_week=0,
                period_order=1,
                subject=subject,
            )
            PeriodTeacherAssignment.objects.create(
                school_class=school_class,
                day_of_week=1,
                period_order=1,
                subject=subject,
            )

            class_days = get_class_weekly_timetable(school_class)
            teacher_entries = get_teacher_weekly_timetable(teacher, 'school')

        self.assertEqual([day['name'] for day in class_days], ['Monday', 'Tuesday'])
        self.assertEqual(class_days[0]['periods'][0]['teacher'], teacher.full_name)
        self.assertEqual(len(teacher_entries), 2)
        self.assertEqual([entry['day_name'] for entry in teacher_entries], ['Monday', 'Tuesday'])
        self.assertTrue(all('Grade 6' in entry['class_name'] for entry in teacher_entries))


class TimetableWorkspaceBackendTests(TimetableAPITestBase):

    def _make_teacher(self, first, last):
        with schema_context(self.tenant.schema_name):
            return Staff.objects.create(
                first_name=first,
                last_name=last,
                email=f'{first.lower()}.{last.lower()}@example.com',
                job_title='Teacher',
                department='teaching',
                phone='03000000000',
                role='teacher',
                status='active',
            )

    def test_room_endpoint_persists_capacity_and_type(self):
        response = self._post_json(
            'api/timetable/rooms/',
            {
                'name': 'Science Lab',
                'code': 'LAB-01',
                'room_type': 'science_lab',
                'capacity': 28,
            },
        )

        self.assertEqual(response.status_code, 200)
        with schema_context(self.tenant.schema_name):
            room = TimetableRoom.objects.get(name='Science Lab')
        self.assertEqual(room.room_type, 'science_lab')
        self.assertEqual(room.capacity, 28)

    def test_room_names_are_case_insensitive_within_a_location(self):
        created = self._post_json(
            'api/timetable/rooms/',
            {'name': 'Main Hall'},
        )
        duplicate = self._post_json(
            'api/timetable/rooms/',
            {'name': 'main hall'},
        )

        self.assertEqual(created.status_code, 200)
        self.assertEqual(duplicate.status_code, 409)

    def test_workspace_pattern_creation_also_creates_the_weekly_calendar(self):
        with schema_context(self.tenant.schema_name):
            ScheduleLabel.objects.create(name='Main school')

        response = self._post_json(
            'api/timetable/periods/bunch/add/',
            {
                'title': 'Main school day',
                'label': 'Main school',
                'break_duration': 15,
                'sync_calendar': True,
                'days': [{
                    'day': 0,
                    'start': '08:00',
                    'end': '12:00',
                    'periods': 4,
                    'break_after': 2,
                }],
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        with schema_context(self.tenant.schema_name):
            schedule = DaySchedule.objects.get(day_of_week=0)
            self.assertEqual(schedule.label.name, 'Main school')
            self.assertEqual(schedule.periods, 4)
            self.assertEqual(schedule.break_after, 2)

    def test_weekly_target_must_fit_complete_lesson_blocks(self):
        with schema_context(self.tenant.schema_name):
            school_class = SchoolClass.objects.create(name='Grade 6', section='A')
            subject = Subject.objects.create(name='Science')
            class_subject = ClassSubject.objects.create(
                school_class=school_class,
                subject=subject,
            )

        invalid = self._post_json(
            'api/timetable/load-targets/',
            {
                'class_id': school_class.id,
                'targets': [{
                    'class_subject_id': class_subject.id,
                    'weekly_periods': 5,
                    'periods_per_lesson': 2,
                }],
            },
        )

        self.assertEqual(invalid.status_code, 400)
        class_subject.refresh_from_db()
        self.assertEqual(class_subject.weekly_periods, 0)

        valid = self._post_json(
            'api/timetable/load-targets/',
            {
                'class_id': school_class.id,
                'targets': [{
                    'class_subject_id': class_subject.id,
                    'weekly_periods': 6,
                    'periods_per_lesson': 2,
                }],
            },
        )

        self.assertEqual(valid.status_code, 200)
        class_subject.refresh_from_db()
        self.assertEqual(class_subject.weekly_periods, 6)
        self.assertEqual(class_subject.periods_per_lesson, 2)

    def test_teacher_availability_rules_cannot_overlap(self):
        teacher = self._make_teacher('Sana', 'Teacher')
        first = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'teacher_id': teacher.id,
                'day': 0,
                'start': '08:00',
                'end': '09:00',
                'reason': 'Part time',
            },
        )
        overlapping = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'teacher_id': teacher.id,
                'day': 0,
                'start': '08:45',
                'end': '09:30',
            },
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(overlapping.status_code, 409)
        with schema_context(self.tenant.schema_name):
            self.assertEqual(TimetableTeacherAvailability.objects.count(), 1)

    def test_teacher_availability_rule_can_be_edited_without_self_overlap(self):
        teacher = self._make_teacher('Sana', 'Teacher')
        created = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'teacher_id': teacher.id,
                'day': 0,
                'start': '08:00',
                'end': '09:00',
                'reason': 'Part time',
            },
        )
        self.assertEqual(created.status_code, 201)
        neighboring = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'teacher_id': teacher.id,
                'day': 0,
                'start': '10:00',
                'end': '11:00',
            },
        )
        self.assertEqual(neighboring.status_code, 201)

        overlapping_update = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'id': created.json()['availability']['id'],
                'teacher_id': teacher.id,
                'day': 0,
                'start': '10:30',
                'end': '11:30',
            },
        )
        self.assertEqual(overlapping_update.status_code, 409)

        updated = self._post_json(
            'api/timetable/teacher-availability/',
            {
                'id': created.json()['availability']['id'],
                'teacher_id': teacher.id,
                'day': 0,
                'start': '09:00',
                'end': '10:00',
                'reason': 'Updated hours',
            },
        )

        self.assertEqual(updated.status_code, 200, updated.content)
        with schema_context(self.tenant.schema_name):
            row = TimetableTeacherAvailability.objects.get(
                pk=created.json()['availability']['id'],
            )
            self.assertEqual(TimetableTeacherAvailability.objects.count(), 2)
        self.assertEqual(row.start_time.strftime('%H:%M'), '09:00')
        self.assertEqual(row.reason, 'Updated hours')

    def test_room_overlap_is_reported_and_prevents_publication(self):
        with schema_context(self.tenant.schema_name):
            first_class = SchoolClass.objects.create(name='Grade 7', section='A')
            second_class = SchoolClass.objects.create(name='Grade 8', section='A')
            first_teacher = self._make_teacher('Ayesha', 'Khan')
            second_teacher = self._make_teacher('Bilal', 'Ahmed')
            first_subject = Subject.objects.create(name='Biology')
            second_subject = Subject.objects.create(name='Chemistry')
            ClassSubject.objects.create(
                school_class=first_class,
                subject=first_subject,
                teacher=first_teacher,
            )
            ClassSubject.objects.create(
                school_class=second_class,
                subject=second_subject,
                teacher=second_teacher,
            )
            label = ScheduleLabel.objects.create(name='Main')
            timetable = PeriodsTimetable.objects.create(
                title='Main school day',
                label=label,
                days=[{
                    'day_of_week': 0,
                    'day_label': 'Monday',
                    'start': '08:00',
                    'end': '09:00',
                    'periods_count': 1,
                    'periods': [{
                        'order': 1,
                        'start': '08:00',
                        'end': '09:00',
                        'duration': 60,
                        'is_break': False,
                    }],
                }],
            )
            ClassTimetableAssignment.objects.create(
                school_class=first_class,
                timetable=timetable,
            )
            ClassTimetableAssignment.objects.create(
                school_class=second_class,
                timetable=timetable,
            )
            room = TimetableRoom.objects.create(name='Shared Lab')
            PeriodTeacherAssignment.objects.create(
                school_class=first_class,
                day_of_week=0,
                period_order=1,
                subject=first_subject,
                teacher=first_teacher,
                room=room,
            )
            PeriodTeacherAssignment.objects.create(
                school_class=second_class,
                day_of_week=0,
                period_order=1,
                subject=second_subject,
                teacher=second_teacher,
                room=room,
            )

        audit = self.client.get(self.url('api/timetable/validate/'))
        self.assertEqual(audit.status_code, 200)
        self.assertIn('room_overlap', {
            issue['code'] for issue in audit.json()['issues']
        })

        publish = self._post_json(
            'api/timetable/publications/',
            {'title': '2026-27', 'academic_year': '2026-2027'},
        )

        self.assertEqual(publish.status_code, 409)
        with schema_context(self.tenant.schema_name):
            self.assertEqual(TimetablePublication.objects.count(), 0)

    def test_publication_stores_a_retrievable_schedule_snapshot(self):
        with schema_context(self.tenant.schema_name):
            school_class = SchoolClass.objects.create(
                name='Grade 5',
                section='A',
            )
            teacher = self._make_teacher('Mina', 'Iqbal')
            subject = Subject.objects.create(name='Mathematics')
            ClassSubject.objects.create(
                school_class=school_class,
                subject=subject,
                teacher=teacher,
            )
            label = ScheduleLabel.objects.create(name='Primary')
            timetable = PeriodsTimetable.objects.create(
                title='Primary day',
                label=label,
                days=[{
                    'day_of_week': 0,
                    'day_label': 'Monday',
                    'start': '08:00',
                    'end': '08:45',
                    'periods_count': 1,
                    'periods': [{
                        'order': 1,
                        'start': '08:00',
                        'end': '08:45',
                        'duration': 45,
                        'is_break': False,
                    }],
                }],
            )
            ClassTimetableAssignment.objects.create(
                school_class=school_class,
                timetable=timetable,
            )
            room = TimetableRoom.objects.create(name='Room 5')
            PeriodTeacherAssignment.objects.create(
                school_class=school_class,
                day_of_week=0,
                period_order=1,
                subject=subject,
                teacher=teacher,
                room=room,
            )

        response = self._post_json(
            'api/timetable/publications/',
            {'title': 'Approved timetable', 'academic_year': '2026-2027'},
        )

        self.assertEqual(response.status_code, 201, response.content)
        publication_id = response.json()['publication']['id']
        detail = self.client.get(
            self.url(f'api/timetable/publications/{publication_id}/'),
        )

        self.assertEqual(detail.status_code, 200)
        snapshot = detail.json()['publication']['snapshot']
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]['subject'], 'Mathematics')
        self.assertEqual(snapshot[0]['teacher'], teacher.full_name)
        self.assertEqual(snapshot[0]['room'], 'Room 5')

    def test_empty_school_cannot_publish_an_empty_schedule(self):
        response = self._post_json(
            'api/timetable/publications/',
            {'title': 'Empty timetable', 'academic_year': '2026-2027'},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('no_active_classes', {
            issue['code'] for issue in response.json()['issues']
        })

    def test_generator_creates_a_conflict_free_draft(self):
        with schema_context(self.tenant.schema_name):
            school_class = SchoolClass.objects.create(
                name='Grade 4',
                section='A',
            )
            teacher = self._make_teacher('Hira', 'Khan')
            subject = Subject.objects.create(name='English')
            ClassSubject.objects.create(
                school_class=school_class,
                subject=subject,
                teacher=teacher,
                weekly_periods=2,
            )
            label = ScheduleLabel.objects.create(name='Primary')
            timetable = PeriodsTimetable.objects.create(
                title='Primary day',
                label=label,
                days=[{
                    'day_of_week': 0,
                    'day_label': 'Monday',
                    'start': '08:00',
                    'end': '10:00',
                    'periods_count': 2,
                    'periods': [
                        {'order': 1, 'start': '08:00', 'end': '09:00', 'is_break': False},
                        {'order': 2, 'start': '09:00', 'end': '10:00', 'is_break': False},
                    ],
                }],
            )
            ClassTimetableAssignment.objects.create(
                school_class=school_class,
                timetable=timetable,
            )

        response = self._post_json(
            'api/timetable/generate/',
            {'replace_existing': True},
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['generated_periods'], 2)
        with schema_context(self.tenant.schema_name):
            self.assertEqual(
                PeriodTeacherAssignment.objects.filter(
                    school_class=school_class,
                    subject=subject,
                ).count(),
                2,
            )

    def test_generator_rejects_impossible_teacher_overlap_without_partial_writes(self):
        with schema_context(self.tenant.schema_name):
            teacher = self._make_teacher('Shared', 'Teacher')
            label = ScheduleLabel.objects.create(name='Shared')
            timetable = PeriodsTimetable.objects.create(
                title='One period',
                label=label,
                days=[{
                    'day_of_week': 0,
                    'day_label': 'Monday',
                    'start': '08:00',
                    'end': '09:00',
                    'periods_count': 1,
                    'periods': [{
                        'order': 1,
                        'start': '08:00',
                        'end': '09:00',
                        'is_break': False,
                    }],
                }],
            )
            classes = [
                SchoolClass.objects.create(name=f'Grade {number}', section='A')
                for number in (2, 3)
            ]
            subjects = [
                Subject.objects.create(name=f'Subject {number}')
                for number in (2, 3)
            ]
            for school_class, subject in zip(classes, subjects):
                ClassSubject.objects.create(
                    school_class=school_class,
                    subject=subject,
                    teacher=teacher,
                    weekly_periods=1,
                )
                ClassTimetableAssignment.objects.create(
                    school_class=school_class,
                    timetable=timetable,
                )
                PeriodTeacherAssignment.objects.create(
                    school_class=school_class,
                    day_of_week=0,
                    period_order=1,
                    subject=subject,
                    teacher=teacher,
                )

        response = self._post_json(
            'api/timetable/generate/',
            {'replace_existing': True},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('cannot fit together', response.json()['error'])
        with schema_context(self.tenant.schema_name):
            self.assertEqual(PeriodTeacherAssignment.objects.count(), 2)

class SaveDaySchedulesTests(TimetableAPITestBase):

    def test_create_update_delete_in_one_call(self):
        """One POST creates Wed, updates Tue, deletes Mon."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _senior = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_senior, start_time="08:00", end_time="14:00",
                periods=8,
            )
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=1, order=1,
                label=_senior, start_time="08:00", end_time="14:00",
                periods=8,
            )

        payload = {
            "schedules": [
                {"day": 1, "label": "Senior",
                 "start": "08:30", "end": "14:00", "periods": 8},
                {"day": 2, "label": "Senior",
                 "start": "08:00", "end": "14:00", "periods": 8},
            ],
        }
        response = self._post_json("api/timetable/day-schedules/", payload)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["created"], 1)
        self.assertEqual(body["updated"], 1)
        self.assertEqual(body["deleted"], 1)

        with schema_context(self.tenant.schema_name):
            self.assertEqual(DaySchedule.objects.count(), 2)
            tue = DaySchedule.objects.get(day_of_week=1)
            self.assertEqual(tue.start_time.strftime("%H:%M"), "08:30")
            self.assertTrue(DaySchedule.objects.filter(day_of_week=2).exists())
            self.assertFalse(DaySchedule.objects.filter(day_of_week=0).exists())

    def test_empty_payload_refused_by_default(self):
        """Empty schedules payload with existing rows -> HTTP 400."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )

        response = self._post_json(
            "api/timetable/day-schedules/", {"schedules": []}
        )
        self.assertEqual(response.status_code, 400, response.content)
        with schema_context(self.tenant.schema_name):
            self.assertEqual(DaySchedule.objects.count(), 1)

    def test_empty_payload_allowed_with_explicit_flag(self):
        """allow_empty=True lets the client deliberately wipe."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )

        response = self._post_json(
            "api/timetable/day-schedules/",
            {"schedules": [], "allow_empty": True},
        )
        self.assertEqual(response.status_code, 200, response.content)
        with schema_context(self.tenant.schema_name):
            self.assertEqual(DaySchedule.objects.count(), 0)

    def test_optimistic_lock_conflict_returns_409(self):
        """A stale client_updated_at aborts the entire save."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )

        payload = {
            "schedules": [
                {
                    "day": 0, "label": "Senior",
                    "start": "08:00", "end": "14:00", "periods": 8,
                    "client_updated_at": "2000-01-01T00:00:00+00:00",
                },
            ],
        }
        response = self._post_json("api/timetable/day-schedules/", payload)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("conflicts", response.json())

    def test_duplicate_label_same_day_in_one_payload_rejected(self):
        """Two rows with the same label on the same day -> HTTP 400."""
        # api_save_day_schedules resolves every row's `label` via
        # ScheduleLabel.objects.get(name__iexact=...) BEFORE it runs
        # the duplicate check, so the label must exist.
        self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            ScheduleLabel.objects.create(name="Senior")

        payload = {
            "schedules": [
                {"day": 0, "label": "Senior",
                 "start": "08:00", "end": "14:00", "periods": 8},
                {"day": 0, "label": "Senior",
                 "start": "09:00", "end": "15:00", "periods": 8},
            ],
        }
        response = self._post_json("api/timetable/day-schedules/", payload)
        self.assertEqual(response.status_code, 400, response.content)


# =====================================================================
# api_add_bunch  (periods timetable generator)
# =====================================================================

class AddBunchTests(TimetableAPITestBase):

    def test_negative_break_duration_returns_400(self):
        with schema_context(self.tenant.schema_name):
            ScheduleLabel.objects.create(name="Senior")

        response = self._post_json(
            "api/timetable/periods/bunch/add/",
            {
                "title": "Negative Break",
                "label": "Senior",
                "break_duration": -10,
                "days": [
                    {"day": 0, "start": "08:00", "end": "14:00",
                     "periods": 8, "break_after": 4},
                ],
            },
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("negative", response.json()["error"].lower())

    def _class_with_existing_timetable(self, label_name="Junior"):
        with schema_context(self.tenant.schema_name):
            label = ScheduleLabel.objects.create(name=label_name)
            existing = PeriodsTimetable.objects.create(
                title="Existing Schedule", label=label, days=[],
            )
            school_class = SchoolClass.objects.create(name="Grade 5", section="A")
            ClassTimetableAssignment.objects.create(
                school_class=school_class, timetable=existing,
            )
            return school_class, existing

    def _assignment_payload(self, school_class, replace=False):
        return {
            "title": "Senior Schedule",
            "label": "Senior",
            "break_duration": 0,
            "assignments": [{"class_id": school_class.id, "replace": replace}],
            "days": [
                {"day": 0, "start": "08:00", "end": "14:00",
                 "periods": 8, "break_after": None},
            ],
        }

    def test_different_label_requires_explicit_replace(self):
        cal = self._ensure_calendar()
        school_class, _existing = self._class_with_existing_timetable()
        with schema_context(self.tenant.schema_name):
            senior = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=senior, start_time="08:00", end_time="14:00",
                periods=8,
            )

        response = self._post_json(
            "api/timetable/periods/bunch/add/",
            self._assignment_payload(school_class),
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("replace", response.json()["error"].lower())
        with schema_context(self.tenant.schema_name):
            self.assertEqual(PeriodsTimetable.objects.count(), 1)
            self.assertEqual(ClassTimetableAssignment.objects.count(), 1)

    def test_explicit_replace_assigns_new_timetable_to_class(self):
        cal = self._ensure_calendar()
        school_class, existing = self._class_with_existing_timetable()
        with schema_context(self.tenant.schema_name):
            senior = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=senior, start_time="08:00", end_time="14:00",
                periods=8,
            )

        response = self._post_json(
            "api/timetable/periods/bunch/add/",
            self._assignment_payload(school_class, replace=True),
        )

        self.assertEqual(response.status_code, 200, response.content)
        with schema_context(self.tenant.schema_name):
            assignments = ClassTimetableAssignment.objects.filter(school_class=school_class)
            self.assertEqual(assignments.count(), 1)
            self.assertNotEqual(assignments.get().timetable_id, existing.id)
            self.assertEqual(assignments.get().timetable.title, "Senior Schedule")

    def test_edit_can_unassign_timetable_from_selected_class(self):
        cal = self._ensure_calendar()
        school_class, existing = self._class_with_existing_timetable("Senior")
        with schema_context(self.tenant.schema_name):
            senior = ScheduleLabel.objects.get(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=senior, start_time="08:00", end_time="14:00",
                periods=8,
            )
        payload = self._assignment_payload(school_class)
        payload.update({
            "edit_id": existing.id,
            "assignments": [],
            "unassign_class_ids": [school_class.id],
        })

        response = self._post_json(
            "api/timetable/periods/bunch/add/", payload,
        )

        self.assertEqual(response.status_code, 200, response.content)
        with schema_context(self.tenant.schema_name):
            self.assertFalse(
                ClassTimetableAssignment.objects.filter(
                    school_class=school_class, timetable=existing,
                ).exists()
            )

    def test_break_swallows_entire_day_returns_400(self):
        """A break that eats the whole class window -> HTTP 400."""
        # api_add_bunch resolves `label` via
        # ScheduleLabel.objects.filter(name__iexact=label_text).first()
        # and returns 400 "Label not found" if it doesn't exist. We
        # create it first so the request reaches the break-size check.
        with schema_context(self.tenant.schema_name):
            ScheduleLabel.objects.create(name="Senior")

        payload = {
            "title": "Bad TT",
            "label": "Senior",
            "break_duration": 60,
            "days": [
                {"day": 0, "start": "08:00", "end": "08:30",
                 "periods": 8, "break_after": 4},
            ],
        }
        response = self._post_json(
            "api/timetable/periods/bunch/add/", payload
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("too", response.json()["error"].lower())

    def test_slot_mismatch_returns_400(self):
        """Day whose timing does not match the calendar -> HTTP 400."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )
        payload = {
            "title": "Mismatch TT",
            "label": "Senior",
            "break_duration": 0,
            "days": [
                {"day": 0, "start": "08:00", "end": "13:00",
                 "periods": 8, "break_after": None},
            ],
        }
        response = self._post_json(
            "api/timetable/periods/bunch/add/", payload
        )
        self.assertEqual(response.status_code, 400, response.content)


# =====================================================================
# api_update_label  (rename cascade)
# =====================================================================

class UpdateLabelTests(TimetableAPITestBase):

    def test_rename_cascades_to_dayschedule_and_timetable(self):
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            label = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=label, start_time="08:00", end_time="14:00",
                periods=8,
            )
            PeriodsTimetable.objects.create(
                title="Senior TT", label=label,
                break_duration=0, days=[],
            )
            label_id = label.id

        response = self._post_json(
            "api/timetable/labels/update/",
            {"id": label_id, "name": "Seniors", "description": ""},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["success"])
        # TIMETABLE_RECONCILE_SCHEMA_CONTEXT_FIX_V1:
        # TIMETABLE_FK_REFACTOR_V1 changed the shape of the
        # `cascaded` payload — `label` is now a ForeignKey, so
        # renaming a ScheduleLabel.name propagates to every
        # referencing DaySchedule / PeriodsTimetable automatically.
        # The endpoint therefore reports the literal string
        # `'auto (FK)'` instead of an integer count.
        self.assertEqual(
            body["cascaded"]["day_schedules_updated"], "auto (FK)",
        )
        self.assertEqual(
            body["cascaded"]["timetables_updated"], "auto (FK)",
        )

        with schema_context(self.tenant.schema_name):
            # label is now a FK, so compare .label.name not .label.
            self.assertEqual(DaySchedule.objects.get().label.name, "Seniors")
            self.assertEqual(PeriodsTimetable.objects.get().label.name, "Seniors")
            self.assertEqual(ScheduleLabel.objects.get().name, "Seniors")

    def test_rename_collision_blocked(self):
        """Senior -> Junior when Junior is on the same day -> HTTP 400."""
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            label = ScheduleLabel.objects.create(name="Senior")
            junior_lbl = ScheduleLabel.objects.create(name="Junior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=label, start_time="08:00", end_time="14:00",
                periods=8,
            )
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=1,
                label=junior_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )
            label_id = label.id

        response = self._post_json(
            "api/timetable/labels/update/",
            {"id": label_id, "name": "Junior", "description": ""},
        )
        self.assertEqual(response.status_code, 400, response.content)


# =====================================================================
# _reconcile_timetables
# =====================================================================

class ReconcileTests(TimetableAPITestBase):

    def test_orphaned_timetable_deleted_and_notification_created(self):
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            DaySchedule.objects.create(
                academic_calendar=cal, day_of_week=0, order=0,
                label=_lbl, start_time="08:00", end_time="14:00",
                periods=8,
            )
            tt = PeriodsTimetable.objects.create(
                title="Senior TT", label=_lbl,
                break_duration=0,
                days=[{
                    "day_of_week": 0,
                    "day_label": "Monday",
                    "start": "08:00",
                    "end": "14:00",
                    "periods_count": 8,
                    "break_after": None,
                    "break_duration": 0,
                    "periods": [
                        {"order": i, "start": "08:00", "end": "08:45",
                         "duration": 45, "is_break": False}
                        for i in range(1, 9)
                    ],
                }],
            )
            tt_id = tt.id

            # Remove the calendar slot the timetable depends on.
            DaySchedule.objects.all().delete()

        # Trigger reconcile directly: signals use on_commit, which does
        # not fire inside a plain TestCase transaction.
        from axis_saas.views.periods import _reconcile_timetables
        _reconcile_timetables(self.tenant.schema_name)

        with schema_context(self.tenant.schema_name):
            self.assertFalse(
                PeriodsTimetable.objects.filter(id=tt_id).exists(),
                "Orphaned timetable should have been deleted",
            )
            self.assertTrue(
                Notification.objects.exists(),
                "Reconcile should have created a Notification",
            )


# =====================================================================
# api_batch_update_label_times
# =====================================================================

class BatchUpdateLabelTimesTests(TimetableAPITestBase):

    def test_batch_update_recomputes_duration(self):
        cal = self._ensure_calendar()
        with schema_context(self.tenant.schema_name):
            _lbl = ScheduleLabel.objects.create(name="Senior")
            for day in (0, 1, 2):
                DaySchedule.objects.create(
                    academic_calendar=cal, day_of_week=day, order=day,
                    label=_lbl, start_time="08:00", end_time="14:00",
                    periods=8, duration=45,
                )

        payload = {
            "label": "Senior",
            "updates": [
                {"day_of_week": 0, "start": "09:00", "end": "15:00"},
                {"day_of_week": 1, "start": "09:00", "end": "15:00"},
            ],
        }
        response = self._post_json(
            "api/timetable/day-schedules/batch-update/", payload
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["updated"], 2)

        with schema_context(self.tenant.schema_name):
            mon = DaySchedule.objects.get(day_of_week=0)
            tue = DaySchedule.objects.get(day_of_week=1)
            wed = DaySchedule.objects.get(day_of_week=2)
            self.assertEqual(mon.start_time.strftime("%H:%M"), "09:00")
            self.assertEqual(mon.end_time.strftime("%H:%M"), "15:00")
            # 6 hours = 360 minutes / 8 periods = 45 min per period.
            self.assertEqual(mon.duration, 45)
            self.assertEqual(tue.start_time.strftime("%H:%M"), "09:00")
            # Wednesday was not in the updates list -> unchanged.
            self.assertEqual(wed.start_time.strftime("%H:%M"), "08:00")

    def test_unknown_label_returns_404(self):
        self._ensure_calendar()
        payload = {
            "label": "DoesNotExist",
            "updates": [
                {"day_of_week": 0, "start": "09:00", "end": "15:00"},
            ],
        }
        response = self._post_json(
            "api/timetable/day-schedules/batch-update/", payload
        )
        self.assertEqual(response.status_code, 404, response.content)


# =====================================================================
# ASSIGN_MULTI_TIMETABLE_V1_TESTS
# ---------------------------------------------------------------------
# A class may hold MANY timetables, all sharing the SAME ScheduleLabel.
# The exact same timetable cannot be assigned twice to the same class
# (enforced by a DB UniqueConstraint on (school_class, timetable)).
# =====================================================================


class TimetableAssignmentMultiTests(TimetableAPITestBase):
    """DB-level rules for the multi-assignment model."""

    def _mk_class(self, name="Grade 1", section="A"):
        with schema_context(self.tenant.schema_name):
            return SchoolClass.objects.create(name=name, section=section)

    def _mk_label(self, name):
        with schema_context(self.tenant.schema_name):
            return ScheduleLabel.objects.get_or_create(name=name)[0]

    def _mk_tt(self, title, label):
        with schema_context(self.tenant.schema_name):
            return PeriodsTimetable.objects.create(
                title=title, label=label, break_duration=0, days=[],
            )

    def test_one_to_one_constraint_is_gone(self):
        """A class can hold MULTIPLE distinct timetables now."""
        cls = self._mk_class()
        lbl = self._mk_label("Senior")
        tt_a = self._mk_tt("TT-A", lbl)
        tt_b = self._mk_tt("TT-B", lbl)

        with schema_context(self.tenant.schema_name):
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_a,
            )
            # No IntegrityError — the OneToOneField is now a ForeignKey.
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_b,
            )
            self.assertEqual(
                ClassTimetableAssignment.objects.filter(
                    school_class=cls,
                ).count(),
                2,
            )

    def test_same_timetable_twice_rejected(self):
        """Same (class, timetable) pair is refused by the DB."""
        cls = self._mk_class()
        lbl = self._mk_label("Senior")
        tt_a = self._mk_tt("TT-A", lbl)

        with schema_context(self.tenant.schema_name):
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_a,
            )
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    ClassTimetableAssignment.objects.create(
                        school_class=cls, timetable=tt_a,
                    )

    def test_timetable_delete_cascades_to_all_assignments(self):
        """Deleting a timetable removes every assignment that pointed
        at it, even when the same class held several assignments."""
        cls = self._mk_class()
        lbl = self._mk_label("Senior")
        tt_a = self._mk_tt("TT-A", lbl)
        tt_b = self._mk_tt("TT-B", lbl)

        with schema_context(self.tenant.schema_name):
            a1 = ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_a,
            )
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_b,
            )
            a1_id = a1.id
            tt_a.delete()
            self.assertFalse(
                ClassTimetableAssignment.objects.filter(id=a1_id).exists()
            )
            # The other assignment survives.
            self.assertTrue(
                ClassTimetableAssignment.objects.filter(
                    school_class=cls, timetable=tt_b,
                ).exists()
            )


class AvailableTimetablesAPITests(TimetableAPITestBase):
    """GET /api/timetable/class/<id>/available-timetables/."""

    def _mk_class(self, name="Grade 1", section="A"):
        with schema_context(self.tenant.schema_name):
            return SchoolClass.objects.create(name=name, section=section)

    def _mk_label(self, name):
        with schema_context(self.tenant.schema_name):
            return ScheduleLabel.objects.get_or_create(name=name)[0]

    def _mk_tt(self, title, label):
        with schema_context(self.tenant.schema_name):
            return PeriodsTimetable.objects.create(
                title=title, label=label, break_duration=0, days=[],
            )

    def _url(self, class_id):
        return self.url(
            f"api/timetable/class/{class_id}/available-timetables/"
        )

    def test_all_timetables_returned_when_no_assignment(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        j_lbl = self._mk_label("Junior")
        self._mk_tt("Senior-A", s_lbl)
        self._mk_tt("Junior-A", j_lbl)

        response = self.client.get(
            self._url(cls.id),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["has_assignments"])
        self.assertEqual(body["assigned_count"], 0)
        titles = sorted(tt["title"] for tt in body["timetables"])
        self.assertEqual(titles, ["Junior-A", "Senior-A"])

    def test_only_same_label_returned_after_first_assignment(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        j_lbl = self._mk_label("Junior")
        tt_s1 = self._mk_tt("Senior-A", s_lbl)
        self._mk_tt("Senior-B", s_lbl)
        self._mk_tt("Junior-A", j_lbl)

        with schema_context(self.tenant.schema_name):
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_s1,
            )

        response = self.client.get(
            self._url(cls.id),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        body = response.json()
        self.assertTrue(body["has_assignments"])
        self.assertEqual(body["assigned_count"], 1)
        self.assertEqual(body["label_name"], "Senior")
        titles = sorted(tt["title"] for tt in body["timetables"])
        # Senior-A already assigned -> excluded.
        # Junior-A different label -> excluded.
        self.assertEqual(titles, ["Senior-B"])

    def test_already_assigned_timetable_excluded(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        tt_s1 = self._mk_tt("Senior-A", s_lbl)

        with schema_context(self.tenant.schema_name):
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_s1,
            )

        response = self.client.get(
            self._url(cls.id),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        body = response.json()
        self.assertEqual(body["timetables"], [])

    def test_unknown_class_404(self):
        response = self.client.get(
            self._url(99999),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 404)


class AssignTimetablePOSTTests(TimetableAPITestBase):
    """POST /timetable/assign/submit/ — same-label rule enforcement."""

    def _mk_class(self, name="Grade 1", section="A"):
        with schema_context(self.tenant.schema_name):
            return SchoolClass.objects.create(name=name, section=section)

    def _mk_label(self, name):
        with schema_context(self.tenant.schema_name):
            return ScheduleLabel.objects.get_or_create(name=name)[0]

    def _mk_tt(self, title, label):
        with schema_context(self.tenant.schema_name):
            return PeriodsTimetable.objects.create(
                title=title, label=label, break_duration=0, days=[],
            )

    def _post(self, class_id, timetable_id):
        return self.client.post(
            self.url("timetable/assign/submit/"),
            data={
                "class_id": class_id,
                "timetable_id": timetable_id,
            },
        )

    def _count(self, cls):
        with schema_context(self.tenant.schema_name):
            return ClassTimetableAssignment.objects.filter(
                school_class_id=cls.id,
            ).count()

    def test_first_assignment_succeeds(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        tt = self._mk_tt("Senior-A", s_lbl)

        response = self._post(cls.id, tt.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._count(cls), 1)

    def test_second_same_label_assignment_allowed(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        tt_a = self._mk_tt("Senior-A", s_lbl)
        tt_b = self._mk_tt("Senior-B", s_lbl)

        self._post(cls.id, tt_a.id)
        self._post(cls.id, tt_b.id)
        self.assertEqual(self._count(cls), 2)

    def test_third_same_label_assignment_allowed(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        titles = ["Senior-A", "Senior-B", "Senior-C"]
        tts = [self._mk_tt(t, s_lbl) for t in titles]
        for tt in tts:
            self._post(cls.id, tt.id)
        self.assertEqual(self._count(cls), 3)

    def test_different_label_assignment_refused(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        j_lbl = self._mk_label("Junior")
        tt_s = self._mk_tt("Senior-A", s_lbl)
        tt_j = self._mk_tt("Junior-A", j_lbl)

        self._post(cls.id, tt_s.id)
        self._post(cls.id, tt_j.id)
        # Junior is refused -> only the Senior assignment exists.
        self.assertEqual(self._count(cls), 1)
        with schema_context(self.tenant.schema_name):
            first = ClassTimetableAssignment.objects.get(
                school_class=cls,
            )
            self.assertEqual(first.timetable.label.name, "Senior")

    def test_duplicate_assignment_refused(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        tt = self._mk_tt("Senior-A", s_lbl)

        self._post(cls.id, tt.id)
        self._post(cls.id, tt.id)  # exact same timetable again
        self.assertEqual(self._count(cls), 1)

    def test_missing_class_or_timetable_is_redirected(self):
        # A POST with no class_id / timetable_id must not 500 — it
        # redirects back to the page with an error message.
        response = self.client.post(
            self.url("timetable/assign/submit/"),
            data={},
        )
        self.assertEqual(response.status_code, 302)


class MultiTimetableRenderTests(TimetableAPITestBase):
    """The assignment page must render cleanly with multiple
    timetables attached to one class."""

    def _mk_class(self, name="Grade 1", section="A"):
        with schema_context(self.tenant.schema_name):
            return SchoolClass.objects.create(name=name, section=section)

    def _mk_label(self, name):
        with schema_context(self.tenant.schema_name):
            return ScheduleLabel.objects.get_or_create(name=name)[0]

    def _mk_tt(self, title, label):
        with schema_context(self.tenant.schema_name):
            return PeriodsTimetable.objects.create(
                title=title, label=label, break_duration=0, days=[],
            )

    def test_page_renders_with_multiple_assignments(self):
        cls = self._mk_class()
        s_lbl = self._mk_label("Senior")
        tt_a = self._mk_tt("Senior-A", s_lbl)
        tt_b = self._mk_tt("Senior-B", s_lbl)
        with schema_context(self.tenant.schema_name):
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_a,
            )
            ClassTimetableAssignment.objects.create(
                school_class=cls, timetable=tt_b,
            )

        response = self.client.get(self.url("timetable/assign/"))
        self.assertRedirects(response, self.url("timetable/"))
        central_response = self.client.get(self.url("timetable/"))
        self.assertEqual(central_response.status_code, 200, central_response.content)
        self.assertEqual(len(central_response.context["class_assignment_rows"][0]["assignments"]), 2)
        titles = sorted(
            assignment.timetable.title
            for assignment in central_response.context["class_assignment_rows"][0]["assignments"]
        )
        self.assertEqual(titles, ["Senior-A", "Senior-B"])

    def test_page_renders_with_no_assignments(self):
        response = self.client.get(self.url("timetable/assign/"))
        self.assertRedirects(response, self.url("timetable/"))
