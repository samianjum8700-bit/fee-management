document.addEventListener('DOMContentLoaded', function () {
  const loginForm = document.getElementById('studentLoginForm');
  const setupButton = document.getElementById('enableStudentBiometricBtn');

  function csrf() {
    return (document.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
  }

  function toBytes(value) {
    if (!value) return new Uint8Array();
    const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64 + '='.repeat((4 - (base64.length % 4)) % 4);
    const binary = atob(padded);
    return Uint8Array.from(binary, char => char.charCodeAt(0));
  }

  function toBase64Url(buffer) {
    let binary = '';
    new Uint8Array(buffer).forEach(byte => { binary += String.fromCharCode(byte); });
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  async function jsonFetch(url, options) {
    const response = await fetch(url, options);
    const data = await response.json().catch(() => ({ ok: false, error: 'Invalid server response.' }));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  }

  function showError(message) {
    const box = document.getElementById('studentBiometricError');
    if (box) {
      box.textContent = message;
      box.style.display = 'block';
    }
  }

  if (loginForm && window.PublicKeyCredential) {
    loginForm.addEventListener('submit', async function (event) {
      const username = loginForm.querySelector('[name=username]').value.trim();
      const password = loginForm.querySelector('[name=password]').value;
      if (!username || !password) return;
      event.preventDefault();
      try {
        let prepared;
        try {
          prepared = await jsonFetch('/portal/student/biometric/prepare-login/', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
            body: JSON.stringify({username, password}),
          });
        } catch (error) {
          loginForm.submit();
          return;
        }
        if (!prepared.biometric_enabled) {
          loginForm.submit();
          return;
        }
        const credential = await navigator.credentials.get({
          publicKey: {
            challenge: toBytes(prepared.options.challenge),
            timeout: prepared.options.timeout || 60000,
            rpId: prepared.options.rpId,
            allowCredentials: (prepared.options.allowCredentials || []).map(item => ({
              id: toBytes(item.id),
              type: item.type,
            })),
            userVerification: prepared.options.userVerification || 'preferred',
          },
        });
        const completed = await jsonFetch('/portal/student/biometric/complete-login/', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
          body: JSON.stringify({
            assertion: {
              id: credential.id,
              rawId: toBase64Url(credential.rawId),
              response: {
                clientDataJSON: toBase64Url(credential.response.clientDataJSON),
                authenticatorData: toBase64Url(credential.response.authenticatorData),
                signature: toBase64Url(credential.response.signature),
                userHandle: credential.response.userHandle ? toBase64Url(credential.response.userHandle) : null,
              },
              type: credential.type,
            },
          }),
        });
        if (completed.redirect) window.location.href = completed.redirect;
      } catch (error) {
        showError(error.message || 'Biometric login could not be completed.');
      }
    });
  }

  if (setupButton) {
    setupButton.addEventListener('click', async function () {
      if (!window.isSecureContext) {
        showError('Biometric setup requires HTTPS or localhost.');
        return;
      }
      setupButton.disabled = true;
      try {
        const prepared = await jsonFetch('/portal/student/biometric/registration-options/', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
          body: '{}',
        });
        const options = prepared.options;
        const credential = await navigator.credentials.create({
          publicKey: {
            challenge: toBytes(options.challenge),
            rp: options.rp,
            user: {
              id: toBytes(options.user.id),
              name: options.user.name,
              displayName: options.user.displayName,
            },
            pubKeyCredParams: options.pubKeyCredParams || [
              {type: 'public-key', alg: -7},
              {type: 'public-key', alg: -257},
            ],
            timeout: options.timeout || 60000,
            attestation: options.attestation || 'none',
            authenticatorSelection: options.authenticatorSelection || {
              userVerification: 'preferred',
              authenticatorAttachment: 'platform',
            },
          },
        });
        await jsonFetch('/portal/student/biometric/register/', {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
          body: JSON.stringify({
            registration: {
              id: credential.id,
              rawId: toBase64Url(credential.rawId),
              response: {
                clientDataJSON: toBase64Url(credential.response.clientDataJSON),
                attestationObject: toBase64Url(credential.response.attestationObject),
              },
              type: credential.type,
            },
          }),
        });
        window.location.href = '/portal/student/dashboard/';
      } catch (error) {
        setupButton.disabled = false;
        showError(error.message || 'Biometric setup could not be completed.');
      }
    });
  }
});
