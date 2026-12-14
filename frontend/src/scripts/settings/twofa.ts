// Two-factor sign-in setup: QR code, confirming the code, backup codes.

import QRCode from 'qrcode';

import { escapeHtml } from './util';


let pendingTotpSecret = '';

function show2faSetupError(msg: string) {
  const el = document.getElementById('2fa-setup-error');
  if (!el) return;
  el.textContent = msg;
  el.classList.remove('hidden');
}

function hide2faSetupError() {
  document.getElementById('2fa-setup-error')?.classList.add('hidden');
}

function show2faDisableError(msg: string) {
  const el = document.getElementById('2fa-disable-error');
  if (!el) return;
  el.textContent = msg;
  el.classList.remove('hidden');
}

function setup2fa() {
  // Enable flow
  const enableBtn = document.getElementById('enable-2fa-btn');
  const setupPanel = document.getElementById('2fa-setup-panel');
  const cancelSetupBtn = document.getElementById('cancel-2fa-setup-btn');
  const confirmEnableBtn = document.getElementById('confirm-enable-2fa-btn') as HTMLButtonElement | null;
  const verifyInput = document.getElementById('totp-verify-code') as HTMLInputElement | null;
  const secretDisplay = document.getElementById('totp-secret-display');
  const qrCanvas = document.getElementById('totp-qr-canvas') as HTMLCanvasElement | null;
  const newCodesPanel = document.getElementById('2fa-new-codes-panel');
  const newCodesGrid = document.getElementById('2fa-new-codes-grid');
  const newCodesDoneBtn = document.getElementById('2fa-new-codes-done-btn');

  enableBtn?.addEventListener('click', async () => {
    enableBtn.textContent = 'Loading...';
    (enableBtn as HTMLButtonElement).disabled = true;
    hide2faSetupError();

    try {
      const res = await fetch(`/api/proxy/auth/2fa/setup`, {
        method: 'POST',
      });
      if (!res.ok) {
        const data = await res.json();
        throw new Error(data.detail || 'Failed to start 2FA setup');
      }
      const data = await res.json() as { provisioning_uri: string; secret: string };
      pendingTotpSecret = data.secret;

      if (secretDisplay) secretDisplay.textContent = data.secret;

      if (qrCanvas) {
        await QRCode.toCanvas(qrCanvas, data.provisioning_uri, {
          width: 160,
          margin: 1,
          color: { dark: '#000000', light: '#ffffff' },
        });
      }

      setupPanel?.classList.remove('hidden');
    } catch (e: unknown) {
      show2faSetupError(e instanceof Error ? e.message : 'Setup failed');
    } finally {
      enableBtn.textContent = 'Enable 2FA';
      (enableBtn as HTMLButtonElement).disabled = false;
    }
  });

  cancelSetupBtn?.addEventListener('click', () => {
    setupPanel?.classList.add('hidden');
    pendingTotpSecret = '';
    hide2faSetupError();
    if (verifyInput) verifyInput.value = '';
  });

  confirmEnableBtn?.addEventListener('click', async () => {
    const code = verifyInput?.value.trim() ?? '';
    if (!code || !pendingTotpSecret) return;

    confirmEnableBtn.disabled = true;
    const orig = confirmEnableBtn.textContent;
    confirmEnableBtn.textContent = 'Verifying...';
    hide2faSetupError();

    try {
      const res = await fetch(`/api/proxy/auth/2fa/enable`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ secret: pendingTotpSecret, code }),
      });
      if (!res.ok) {
        const data = await res.json();
        throw new Error(data.detail || 'Invalid code');
      }
      const data = await res.json() as { codes: { id: number; code: string; used: boolean }[] };

      setupPanel?.classList.add('hidden');

      if (newCodesGrid) {
        newCodesGrid.innerHTML = data.codes
          .map(bc => `<span class="font-mono text-sm px-3 py-1.5 rounded-lg border border-zinc-700 bg-zinc-900 text-zinc-300">${escapeHtml(bc.code)}</span>`)
          .join('');
      }
      newCodesPanel?.classList.remove('hidden');
    } catch (e: unknown) {
      show2faSetupError(e instanceof Error ? e.message : 'Failed to enable 2FA');
    } finally {
      confirmEnableBtn.disabled = false;
      confirmEnableBtn.textContent = orig;
    }
  });

  newCodesDoneBtn?.addEventListener('click', () => {
    window.location.reload();
  });

  // Disable flow
  const disableBtn = document.getElementById('disable-2fa-btn');
  const disablePanel = document.getElementById('2fa-disable-panel');
  const cancelDisableBtn = document.getElementById('cancel-disable-2fa-btn');
  const confirmDisableBtn = document.getElementById('confirm-disable-2fa-btn') as HTMLButtonElement | null;
  const disableCodeInput = document.getElementById('totp-disable-code') as HTMLInputElement | null;

  disableBtn?.addEventListener('click', () => {
    disablePanel?.classList.remove('hidden');
    disableBtn.classList.add('hidden');
  });

  cancelDisableBtn?.addEventListener('click', () => {
    disablePanel?.classList.add('hidden');
    disableBtn?.classList.remove('hidden');
    if (disableCodeInput) disableCodeInput.value = '';
    document.getElementById('2fa-disable-error')?.classList.add('hidden');
  });

  confirmDisableBtn?.addEventListener('click', async () => {
    const code = disableCodeInput?.value.trim() ?? '';
    if (!code) return;

    confirmDisableBtn.disabled = true;
    const orig = confirmDisableBtn.textContent;
    confirmDisableBtn.textContent = 'Disabling...';
    document.getElementById('2fa-disable-error')?.classList.add('hidden');

    try {
      const res = await fetch(`/api/proxy/auth/2fa/disable`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      });
      if (!res.ok) {
        const data = await res.json();
        throw new Error(data.detail || 'Failed to disable 2FA');
      }
      window.location.reload();
    } catch (e: unknown) {
      show2faDisableError(e instanceof Error ? e.message : 'Failed to disable 2FA');
      confirmDisableBtn.disabled = false;
      confirmDisableBtn.textContent = orig;
    }
  });
}

setup2fa();
document.addEventListener('astro:after-swap', setup2fa);
