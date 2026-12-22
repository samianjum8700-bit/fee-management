# Student portal and sign-in

## Overview

The AXIS Student Portal is a separate sign-in for students. It shows a personal dashboard, the student's attendance overview and daily details, and the student's profile. It does not use the school administrator or staff login.

The student portal is available at `/portal/student/`; the sign-in page is `/portal/student/login/`. Ask the school administrator for the school's correct website address and the username and first password shown on the student's school profile.

## Sign in

1. Open the student portal link supplied by the school.
2. Enter the student's own username and password.
3. If prompted, complete biometric/passkey setup on a device the student or family trusts.
4. After sign-in, use the bottom menu to open **Dashboard**, **Attendance**, or **Profile**.

```text
Bottom menu:  [Dashboard]       [Attendance]       [Profile]
```

Student credentials are separate from school-admin and staff accounts. The school administrator can view the generated username/password on the student's profile, reset the password, and enable or disable the biometric-login requirement.

!!! warning "Keep student credentials private"
    Do not share a student's password in a public group or save it on a shared/public device. If the password may have been exposed, ask the school administrator to reset it. A reset signs out the student's tracked portal sessions.

## Dashboard

The dashboard identifies the signed-in student and shows fee totals and recent fee records. When attendance is enabled for the school, it also shows the current month's attendance percentage and a short present/absent/late summary. Choose **View details** or **Attendance** for the full attendance history.

## Attendance

The Attendance page shows one selected month at a time. Use the month controls to review another month. The overview includes days with marks, status counts, and the attendance rate. Each date can be expanded to review the full-day or individual-period marks and any available remarks.

If both a full-day mark and period marks exist for one date, the full-day mark is used for that date's monthly summary to avoid counting the same day twice. The detail view still shows the underlying period records. Without a full-day mark, period marks contribute individually. Present and late count as full credit, half-day as half credit, and absent as no credit; excused and holiday marks are excluded from the percentage.

Attendance appears only when the school has enabled attendance for students. If the Attendance tab is missing, ask the school administrator to check the school's Students and Attendance Management features.

## Profile

The profile page shows the signed-in student's school details, username, and biometric status, including class, roll number, guardian, and contact information. Tell the school administrator if a detail is incorrect; students cannot edit the school's official record from this page.

## Biometric/passkey sign-in

AXIS uses the device/browser's passkey capability. The device verifies a fingerprint, face, or screen lock locally; AXIS does not receive the student's fingerprint or face image. Passkeys require a supported browser and the correct secure website origin.

- On first sign-in, AXIS may ask the student to register a passkey before opening the portal.
- If a passkey is already registered and biometric login is enabled, the student must approve that passkey during sign-in.
- If the passkey is unavailable, contact the school administrator. They can temporarily disable the requirement so the student can sign in with a password. To register a replacement, coordinate with the administrator to re-enable the requirement before completing passkey setup.
- Never register a passkey on a public or untrusted device. A passkey may sync to other devices using the same Apple, Google, or Microsoft account.

The student profile currently reports biometric status but does not provide a visible control for removing a registered passkey. If a passkey is lost or suspected compromised, tell the school administrator promptly; they can turn off the requirement while the school arranges the appropriate credential response.

## Common situations

- **The username or password is rejected:** Check the correct school URL and student's own credentials. Ask the administrator to confirm the account is active or reset the password.
- **Too many login attempts:** Wait for the temporary sign-in block to expire, then contact the administrator if access is still blocked.
- **The portal asks for a passkey:** Use the device where the passkey was registered, or ask the administrator to help with a replacement device.
- **The Attendance tab is missing:** The school may not have enabled student attendance or Attendance Management.
- **A student's profile looks wrong:** Ask the school administrator to correct the official student record.
- **The student is signed out after a password reset:** This is expected. Sign in again using the new password.

## Related guides

[Student records](students.md) · [Attendance](attendance.md) · [Account security](account-security.md) · [Mobile and installed apps](mobile-app.md)
