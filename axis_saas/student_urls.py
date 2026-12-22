from django.urls import include, path

from axis_saas.views.student_portal import (
    student_biometric_setup,
    student_attendance,
    student_attendance_api,
    student_dashboard,
    student_login,
    student_logout,
    student_profile,
)

urlpatterns = [
    path('', student_dashboard, name='student_dashboard_root'),
    path('login/', student_login, name='student_login'),
    path('logout/', student_logout, name='student_logout'),
    path('dashboard/', student_dashboard, name='student_dashboard'),
    path('attendance/', student_attendance, name='student_attendance'),
    path('api/attendance/', student_attendance_api, name='student_attendance_api'),
    path('profile/', student_profile, name='student_profile_portal'),
    path('biometric/setup/', student_biometric_setup, name='student_biometric_setup'),
    path('biometric/', include('axis_saas.student_biometric_urls')),
]
