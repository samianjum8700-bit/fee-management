from django.urls import path

from axis_saas.views.student_biometric import (
    student_biometric_status,
    student_biometric_registration_options,
    student_biometric_register,
    student_biometric_disable,
    student_biometric_prepare_login,
    student_biometric_complete_login,
)

urlpatterns = [
    path('status/', student_biometric_status, name='student_biometric_status'),
    path('registration-options/', student_biometric_registration_options, name='student_biometric_registration_options'),
    path('register/', student_biometric_register, name='student_biometric_register'),
    path('disable/', student_biometric_disable, name='student_biometric_disable'),
    path('prepare-login/', student_biometric_prepare_login, name='student_biometric_prepare_login'),
    path('complete-login/', student_biometric_complete_login, name='student_biometric_complete_login'),
]
