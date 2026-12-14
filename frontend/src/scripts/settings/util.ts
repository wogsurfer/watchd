// Shared helpers for the settings page: escaping, the message banner and the confirm modal.

export function esc(s: unknown) {
  if (s == null) return '';
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

export let messageTimeout: ReturnType<typeof setTimeout> | undefined;

export function showMessage(text: string, type = 'success', opts: { scroll?: boolean } = {}) {
  const msg = document.getElementById('js-message');
  if (!msg) return;
  msg.textContent = text;
  msg.className = `p-4 rounded-lg mb-8 ${
    type === 'success'
      ? 'bg-green-500/10 border border-green-500 text-green-500'
      : 'bg-red-500/10 border border-red-500 text-red-500'
  }`;
  msg.classList.remove('hidden');
  // Skip the scroll for actions that already show their own progress bar
  // (pull/push/sync) — scrolling to top there just hides the progress the
  // user is meant to watch and forces them to scroll back down to see it.
  if (opts.scroll !== false) {
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  // Always hide after 4 seconds
  if (messageTimeout) clearTimeout(messageTimeout);
  messageTimeout = setTimeout(() => msg.classList.add('hidden'), 4000);
}


// ── End progress tracking ─────────────────────────────────────────────────

export function formatList(items: string[]): string {
  if (items.length === 0) return '';
  if (items.length === 1) return items[0];
  if (items.length === 2) return `${items[0]} and ${items[1]}`;
  return `${items.slice(0, -1).join(', ')}, and ${items[items.length - 1]}`;
}

export function showConfirmModal(title: string, body: string, confirmLabel: string, infoOnly = false): Promise<boolean> {
  return new Promise(resolve => {
    const modal = document.getElementById('confirm-action-modal');
    const titleEl = document.getElementById('confirm-action-title');
    const bodyEl = document.getElementById('confirm-action-body');
    const confirmBtn = document.getElementById('confirm-action') as HTMLButtonElement | null;
    const cancelBtn = document.getElementById('cancel-action') as HTMLButtonElement | null;
    if (!modal || !titleEl || !bodyEl || !confirmBtn || !cancelBtn) { resolve(false); return; }
    titleEl.textContent = title;
    bodyEl.textContent = body;
    confirmBtn.textContent = confirmLabel;
    cancelBtn.classList.toggle('hidden', infoOnly);
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    const cleanup = (result: boolean) => {
      modal.classList.add('hidden');
      modal.classList.remove('flex');
      cancelBtn.classList.remove('hidden');
      confirmBtn.removeEventListener('click', onConfirm);
      cancelBtn.removeEventListener('click', onCancel);
      resolve(result);
    };
    const onConfirm = () => cleanup(infoOnly ? false : true);
    const onCancel = () => cleanup(false);
    confirmBtn.addEventListener('click', onConfirm, { once: true });
    cancelBtn.addEventListener('click', onCancel, { once: true });
  });
}

export function escapeHtml(s: string): string {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
