import json
from functools import wraps
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context
from webauthn import generate_authentication_options, generate_registration_options, verify_authentication_response, verify_registration_response
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json_dict
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialType,
    UserVerificationRequirement,
)
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
    InvalidJSONStructure,
    InvalidRegistrationResponse,
)

from axis_saas.models import SchoolClient, Student, StudentCredential, StudentBiometricCredential


def _rp_id(request):
    host = request.get_host().split(':')[0].lower()
    configured = (getattr(settings, 'WEBAUTHN_RP_ID', None) or '').lower()
    return configured if configured == host else (host or 'localhost')


def _origin(request):
    origin = f"{'https' if request.is_secure() else 'http'}://{request.get_host()}"
    configured = getattr(settings, 'WEBAUTHN_ORIGIN', None)
    if configured:
        parsed = urlparse(configured.rstrip('/'))
        if parsed.scheme in ('http', 'https') and parsed.netloc.lower() == request.get_host().lower():
            return f'{parsed.scheme}://{parsed.netloc}'
    return origin


def _student_session(request):
    return request.session.get('student_id'), request.session.get('student_schema_name')


def biometric_errors(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except Exception as error:
            return JsonResponse({'ok': False, 'error': f'Biometric service failed ({error.__class__.__name__}): {error}'}, status=500)
    return wrapped


@biometric_errors
@require_http_methods(['GET'])
def student_biometric_status(request):
    student_id, schema_name = _student_session(request)
    if not student_id or not schema_name:
        return JsonResponse({'enabled': False, 'status': 'not_logged_in'}, status=401)
    with schema_context('public'):
        enabled = StudentBiometricCredential.objects.filter(
            student_id=student_id, schema_name=schema_name, enabled=True,
        ).exists()
    return JsonResponse({'enabled': enabled, 'status': 'ok'})


@biometric_errors
@require_http_methods(['POST'])
def student_biometric_registration_options(request):
    student_id, schema_name = _student_session(request)
    if not student_id or not schema_name:
        return JsonResponse({'error': 'Login required.'}, status=401)
    with schema_context(schema_name):
        student = Student.objects.filter(pk=student_id).first()
    if not student:
        return JsonResponse({'error': 'Student not found.'}, status=404)
    if not getattr(student, 'biometric_login_enabled', True):
        return JsonResponse({'ok': False, 'error': 'Biometric login is disabled for this student.'}, status=403)
    with schema_context('public'):
        credential = StudentCredential.objects.filter(student_id=student_id, schema_name=schema_name).first()
    options = generate_registration_options(
        rp_id=_rp_id(request),
        rp_name='AXIS Student Portal',
        user_name=credential.username if credential else f'student.{student.roll_number}',
        user_id=str(student_id).encode('utf-8'),
        user_display_name=student.name,
        timeout=60000,
        attestation=AttestationConveyancePreference.NONE,
    )
    serialized = options_to_json_dict(options)
    request.session['student_biometric_challenge'] = bytes_to_base64url(options.challenge)
    return JsonResponse({'ok': True, 'options': serialized})


@biometric_errors
@require_http_methods(['POST'])
def student_biometric_register(request):
    student_id, schema_name = _student_session(request)
    if not student_id or not schema_name:
        return JsonResponse({'error': 'Login required.'}, status=401)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid payload.'}, status=400)
    credential = payload.get('credential') or payload
    credential_id = credential.get('id') or credential.get('credential_id') or ''
    raw_id = credential.get('rawId') or credential.get('rawID') or credential_id
    if not credential_id:
        return JsonResponse({'error': 'Registration response missing credential id.'}, status=400)
    challenge = request.session.get('student_biometric_challenge')
    try:
        verified = verify_registration_response(
            credential={
                'id': credential_id,
                'rawId': raw_id,
                'response': {
                    'clientDataJSON': credential.get('response', {}).get('clientDataJSON', ''),
                    'attestationObject': credential.get('response', {}).get('attestationObject', ''),
                },
                'type': 'public-key',
            },
            expected_challenge=base64url_to_bytes(challenge) if challenge else b'',
            expected_rp_id=_rp_id(request),
            expected_origin=_origin(request),
            require_user_verification=False,
        )
    except (InvalidJSONStructure, InvalidRegistrationResponse) as error:
        return JsonResponse({'ok': False, 'error': f'Biometric registration rejected: {error}'}, status=400)
    with schema_context('public'):
        StudentBiometricCredential.objects.update_or_create(
            student_id=student_id,
            schema_name=schema_name,
            credential_id=credential_id,
            defaults={'public_key': bytes_to_base64url(verified.credential_public_key), 'enabled': True, 'sign_count': verified.sign_count},
        )
    request.session.pop('student_biometric_challenge', None)
    return JsonResponse({'ok': True, 'enabled': True, 'message': 'Biometric enabled successfully.'})


@biometric_errors
@require_http_methods(['POST'])
def student_biometric_disable(request):
    student_id, schema_name = _student_session(request)
    if not student_id or not schema_name:
        return JsonResponse({'ok': False, 'error': 'Login required.'}, status=401)
    with schema_context('public'):
        StudentBiometricCredential.objects.filter(student_id=student_id, schema_name=schema_name).update(enabled=False)
    request.session.flush()
    return JsonResponse({'ok': True, 'redirect': '/portal/student/login/'})


@biometric_errors
@require_http_methods(['POST'])
def student_biometric_prepare_login(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid login payload.'}, status=400)
    username = (payload.get('username') or '').strip()
    password = payload.get('password') or ''
    with schema_context('public'):
        credential = StudentCredential.objects.filter(username=username).first()
    if not credential or not credential.is_active or (credential.locked_until and credential.locked_until > timezone.now()):
        return JsonResponse({'ok': False, 'error': 'Invalid username or password.'}, status=401)
    if not credential.check_password(password):
        credential.increment_failed_attempts()
        return JsonResponse({'ok': False, 'error': 'Invalid username or password.'}, status=401)
    with schema_context('public'):
        tenant = SchoolClient.objects.filter(schema_name=credential.schema_name).first()
    if tenant is None or not tenant.is_channel_enabled('student_portal'):
        return JsonResponse({'error': 'Invalid username or password.'}, status=401)
    with schema_context(credential.schema_name):
        student = Student.objects.filter(pk=credential.student_id).first()
    if not student or student.status != 'active':
        return JsonResponse({'ok': False, 'error': 'Student account is inactive or missing.'}, status=403)
    if not getattr(student, 'biometric_login_enabled', True):
        return JsonResponse({'ok': True, 'biometric_enabled': False})
    with schema_context('public'):
        biometrics = list(StudentBiometricCredential.objects.filter(
            student_id=student.pk, schema_name=credential.schema_name, enabled=True,
        ))
    if not biometrics:
        return JsonResponse({'ok': True, 'biometric_enabled': False})
    options = generate_authentication_options(
        rp_id=_rp_id(request),
        challenge=None,
        timeout=60000,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=item.credential_id_bytes, type=PublicKeyCredentialType.PUBLIC_KEY)
            for item in biometrics
        ],
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    request.session['student_pending_biometric_login'] = {
        'credential_id': credential.pk,
        'username': credential.username,
        'student_id': student.pk,
        'schema_name': credential.schema_name,
        'challenge': bytes_to_base64url(options.challenge),
        'credential_ids': [item.credential_id for item in biometrics],
    }
    return JsonResponse({'ok': True, 'biometric_enabled': True, 'options': options_to_json_dict(options)})


@biometric_errors
@require_http_methods(['POST'])
def student_biometric_complete_login(request):
    pending = request.session.get('student_pending_biometric_login') or {}
    if not pending:
        return JsonResponse({'ok': False, 'error': 'No pending biometric login.'}, status=400)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid payload.'}, status=400)
    with schema_context('public'):
        tenant = SchoolClient.objects.filter(schema_name=pending.get('schema_name')).first()
    if tenant is None or not tenant.is_channel_enabled('student_portal'):
        request.session.pop('student_pending_biometric_login', None)
        return JsonResponse({'ok': False, 'error': 'Invalid username or password.'}, status=401)
    with schema_context('public'):
        credential = StudentCredential.objects.filter(
            username=pending.get('username'),
            schema_name=pending.get('schema_name'),
        ).first()
    if not credential:
        request.session.pop('student_pending_biometric_login', None)
        return JsonResponse({'ok': False, 'error': 'Credential not found.'}, status=401)
    if not credential.is_active or (credential.locked_until and credential.locked_until > timezone.now()):
        request.session.pop('student_pending_biometric_login', None)
        return JsonResponse({'ok': False, 'error': 'Student account is inactive or locked.'}, status=403)
    assertion = payload.get('assertion') or payload
    credential_id = assertion.get('id') or assertion.get('credential_id') or ''
    if credential_id not in pending.get('credential_ids', []):
        request.session.pop('student_pending_biometric_login', None)
        return JsonResponse({'ok': False, 'error': 'This device is not registered for this account.'}, status=403)
    with schema_context('public'):
        biometric = StudentBiometricCredential.objects.filter(
            student_id=pending['student_id'],
            schema_name=pending['schema_name'],
            credential_id=credential_id,
            enabled=True,
        ).first()
    if not biometric:
        return JsonResponse({'ok': False, 'error': 'Biometric credential not found.'}, status=401)
    try:
        verified = verify_authentication_response(
            credential={
                'id': credential_id,
                'rawId': assertion.get('rawId') or assertion.get('rawID') or credential_id,
                'response': {
                    'clientDataJSON': assertion.get('response', {}).get('clientDataJSON', ''),
                    'authenticatorData': assertion.get('response', {}).get('authenticatorData', ''),
                    'signature': assertion.get('response', {}).get('signature', ''),
                    'userHandle': assertion.get('response', {}).get('userHandle') or None,
                },
                'type': 'public-key',
            },
            expected_challenge=base64url_to_bytes(pending.get('challenge') or ''),
            expected_rp_id=_rp_id(request),
            expected_origin=_origin(request),
            credential_public_key=base64url_to_bytes(biometric.public_key),
            credential_current_sign_count=biometric.sign_count,
            require_user_verification=False,
        )
    except (InvalidJSONStructure, InvalidAuthenticationResponse) as error:
        return JsonResponse({'ok': False, 'error': f'Biometric authentication rejected: {error}'}, status=400)
    with schema_context('public'):
        biometric.sign_count = verified.new_sign_count
        biometric.save(update_fields=['sign_count', 'updated_at'])
    with schema_context(credential.schema_name):
        student = Student.objects.filter(pk=credential.student_id).first()
    if not student or student.status != 'active':
        return JsonResponse({'ok': False, 'error': 'Student account is inactive.'}, status=403)
    if not getattr(student, 'biometric_login_enabled', True):
        request.session.pop('student_pending_biometric_login', None)
        return JsonResponse({'ok': False, 'error': 'Biometric login is disabled for this student.'}, status=403)
    credential.reset_failed_attempts()
    credential.last_login = timezone.now()
    credential.save(update_fields=['last_login', 'failed_attempts', 'locked_until'])
    request.session.flush()
    request.session['student_id'] = student.pk
    request.session['student_schema_name'] = credential.schema_name
    request.session['student_username'] = credential.username
    request.session['student_name'] = student.name
    request.session['student_session_token'] = __import__('uuid').uuid4().hex
    request.session.set_expiry(1800)
    cache.set(f'student_session_token:{credential.schema_name}:{student.pk}', request.session['student_session_token'], 1800)
    request.session.pop('student_pending_biometric_login', None)
    return JsonResponse({'ok': True, 'redirect': '/portal/student/dashboard/'})
