# Timetable workspace

Manage the school's recurring weekly schedule from **Time-Table** in the
sidebar. Calendar slots, reusable timetable patterns, class allocations,
subject/teacher assignments, holidays, and date-specific substitute cover are
available on the same workspace at `/portal/<schema_name>/timetable/`.

Older Periods, Assign to Classes, and Assign to Teachers links redirect to
this workspace. Timetable APIs remain separate endpoints for the page's
validated save operations.

## Set up the weekly schedule

1. Use **Manage Academic Calendar** to add the school's schedule groups and
   day timings. Each day can have its own start/end time, lesson count, and
   duration.
2. Select **Create timetable**, give the pattern a clear name and group, pick
   its days, and set a break where needed.
3. Review the timetable preview, then save. Use **Edit** on a saved pattern to
   update it; calendar changes can also reconcile affected timetable days.
4. In **Class timetable allocations**, assign a saved pattern to a class. A
   class may use multiple patterns only when they share the same schedule
   group. Remove an allocation from the same table.
5. In **Subject & teacher allocation**, select a class and assign its active
   class-subject/teacher pairs to weekly lesson slots. Empty slots are allowed
   while a timetable is being prepared; the page shows the assigned count.
6. Use **Today's teacher absence cover** to assign an available active teacher
   to an approved-leave teacher's scheduled lessons. These fixtures apply to
   today only. **Substitute history** shows previous cover records.

## Scheduling rules

- One class can have only one subject assignment per day/period slot.
- A subject must be assigned to that class and have an active teacher before
  it can be placed in the weekly grid.
- The server rejects malformed/duplicate slots and assignments outside the
  class's saved timetable.
- Teacher conflicts are checked by actual timetable clock-time overlap, not
  only by matching period numbers. The server rechecks conflicts on save.
- Breaks are not lesson slots and cannot receive a subject/teacher.
- An approved teacher absence and the substitute's availability are verified
  before a date-specific cover assignment is saved.
- Holiday and vacation dates continue to inform attendance and leave
  workflows; they do not erase the recurring weekly timetable.

## What this system does not generate

This workspace is a manually managed weekly timetable and conflict-checker;
it is not an automatic timetable solver. It currently does not model room
capacity/allocation, weekly subject-frequency targets, teacher preferred
times, or optimization of teacher gaps. Those are additional planning
constraints and should not be represented as if the current system enforces
them.

For complex schedules, collect those requirements before adopting an
automatic solver. FET's input guidance describes the common school-timetabling
entities (students/classes, teachers, subjects, rooms, activities, and
constraints) and recommends accurately limiting working days and periods.
See the [FET FAQ](https://lalescu.ro/liviu/fet/doc/en/faq.html) and
[FET input instructions](https://lalescu.ro/liviu/fet/doc/en/instructions.html).

## Holidays and vacations

Use **Manage Holidays** for weekly closures, annual recurring holidays, and
vacation date ranges. Keep these records current so attendance, leave, and
same-day substitute workflows do not treat a closed day as a normal school
day.

## Troubleshooting

| Problem | Check |
|---|---|
| A class is missing from teacher allocation | Assign a timetable to the class first. |
| No subject is available in a slot | Link an active subject and active teacher to the class in Classes & Subjects. |
| A teacher conflict is reported | Review both classes' start/end times; two differently numbered periods can still overlap. |
| A timetable disappears or changes after editing the calendar | Review the affected saved patterns and class allocations after changing day slots. |
| No substitute is offered | Verify approved leave, an assigned lesson today, and free active staff at that actual time. |

Related: [Classes and staff](classes-and-staff.md) · [Attendance](attendance.md) ·
[Leave management](leave.md)
