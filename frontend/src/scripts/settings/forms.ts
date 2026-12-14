// The settings and password forms, API key, heal, sessions, accent colour and collapsible rows.

import { startHealPoller } from './progress';
import { showMessage } from './util';

export function setupPasswordToggles() {
  const toggles = document.querySelectorAll('.password-toggle');
  toggles.forEach(toggle => {
    toggle.addEventListener('click', () => {
      const input = toggle.parentElement?.querySelector('input');
      if (!input) return;

      const isPassword = input.type === 'password';
      input.type = isPassword ? 'text' : 'password';

      const eyeIcon = toggle.querySelector('.eye-icon');
      const eyeSlashIcon = toggle.querySelector('.eye-slash-icon');

      if (isPassword) {
        eyeIcon?.classList.add('hidden');
        eyeSlashIcon?.classList.remove('hidden');
      } else {
        eyeIcon?.classList.remove('hidden');
        eyeSlashIcon?.classList.add('hidden');
      }
    });
  });
}

export function setupAccentSwatches() {
  const saved = localStorage.getItem('accentTheme') || 'blue';

  function applyAccent(id: string) {
    if (id === 'blue') {
      document.documentElement.removeAttribute('data-accent');
    } else {
      document.documentElement.setAttribute('data-accent', id);
    }
    localStorage.setItem('accentTheme', id);

    document.querySelectorAll('.accent-swatch').forEach(btn => {
      const isActive = btn.getAttribute('data-accent-id') === id;
      btn.classList.toggle('border-zinc-100', isActive);
      btn.classList.toggle('text-zinc-100', isActive);
      btn.classList.toggle('border-zinc-800', !isActive);
      btn.classList.toggle('text-zinc-400', !isActive);
    });
  }

  applyAccent(saved);

  document.querySelectorAll('.accent-swatch').forEach(btn => {
    btn.addEventListener('click', () => applyAccent(btn.getAttribute('data-accent-id') ?? ''));
  });
}


export function setupSettingsForm() {
  const form = document.getElementById('settings-form') as HTMLFormElement | null;
  const saveBtn = document.getElementById('save-settings-btn') as HTMLButtonElement | null;
  if (!form || !saveBtn) return;

  // Plex "Also monitor users" — toggle picker visibility and lazy-load friends
  async function loadPlexFriends(picker: HTMLElement) {
    const connId = picker.getAttribute('data-conn-id');
    const monitored: string[] = JSON.parse(picker.getAttribute('data-monitored') || '[]');
    const list = picker.querySelector('.plex-user-list') as HTMLElement;
    if (!list || list.querySelector('.plex-user-checkbox')) return; // already loaded
    list.innerHTML = '<p class="text-xs text-zinc-500 italic">Loading users…</p>';
    try {
      const res = await fetch(`/api/proxy/sync/connection/${connId}/plex-friends`);
      if (!res.ok) throw new Error('Failed to load users');
      const data = await res.json();
      if (!data.friends?.length) {
        list.innerHTML = '<p class="text-xs text-zinc-500 italic">No friends found.</p>';
        return;
      }
      list.innerHTML = data.friends.map((f: any) => `
        <label class="flex items-center gap-3 cursor-pointer group">
          <input type="checkbox" class="plex-user-checkbox w-4 h-4 rounded cursor-pointer"
            data-user-id="${f.watchlist_id}"
            ${monitored.includes(f.watchlist_id) ? 'checked' : ''}
          />
          <span class="text-sm text-zinc-300 group-hover:text-zinc-100 transition-colors">
            ${f.display_name || f.username}
          </span>
        </label>
      `).join('');
    } catch {
      list.innerHTML = '<p class="text-xs text-red-400 italic">Could not load users.</p>';
    }
  }

  document.querySelectorAll('.plex-user-picker-toggle').forEach((btn) => {
    const connId = btn.getAttribute('data-conn-id');
    const picker = document.querySelector(`.plex-user-picker[data-conn-id="${connId}"]`) as HTMLElement | null;
    const chevron = btn.querySelector('.plex-user-picker-chevron') as HTMLElement | null;
    if (!picker) return;

    btn.addEventListener('click', () => {
      const open = !picker.classList.contains('hidden');
      picker.classList.toggle('hidden', open);
      if (chevron) chevron.style.transform = open ? '' : 'rotate(180deg)';
      if (!open) loadPlexFriends(picker);
    });
  });

  // Show/hide the watchlist split sub-option based on the Lists checkbox
  const syncListsCb = document.getElementById('trakt_sync_lists') as HTMLInputElement | null;
  const splitRow = document.getElementById('trakt-watchlist-split-row');
  if (syncListsCb && splitRow) {
    syncListsCb.addEventListener('change', () => {
      splitRow.classList.toggle('hidden', !syncListsCb.checked);
    });
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    
    saveBtn.disabled = true;
    const originalText = saveBtn.textContent;
    saveBtn.textContent = 'Saving...';

    try {
      const saves = [];

      // Gather general settings
      const formData = new FormData(form);
      const settings = {
        tmdb_api_key: formData.get('tmdb_api_key') || null,
        tvdb_api_key: formData.get('tvdb_api_key') || null,

        radarr_url: formData.get('radarr_url') || null,
        radarr_token: formData.get('radarr_token') || null,
        radarr_root_folder: formData.get('radarr_root_folder') || null,
        radarr_quality_profile: formData.get('radarr_quality_profile') ? parseInt(formData.get('radarr_quality_profile') as string) : null,
        radarr_tags: formData.getAll('radarr_tags').map(id => parseInt(id as string)),

        sonarr_url: formData.get('sonarr_url') || null,
        sonarr_token: formData.get('sonarr_token') || null,
        sonarr_root_folder: formData.get('sonarr_root_folder') || null,
        sonarr_quality_profile: formData.get('sonarr_quality_profile') ? parseInt(formData.get('sonarr_quality_profile') as string) : null,
        sonarr_tags: formData.getAll('sonarr_tags').map(id => parseInt(id as string)),
        sonarr_season_folder: formData.get('sonarr_season_folder') === 'true',

        trakt_client_id: formData.get('trakt_client_id') || null,
        trakt_client_secret: formData.get('trakt_client_secret') || null,

        simkl_client_id: formData.get('simkl_client_id') || null,
        mdblist_api_key: formData.get('mdblist_api_key') || null,
      };

      // Collect boolean checkboxes (cloud sync preferences + app preferences)
      const syncKeys = [
        'trakt_sync_watched', 'trakt_sync_ratings', 'trakt_sync_lists', 'trakt_watchlist_split',
        'trakt_push_watched', 'trakt_push_ratings', 'trakt_push_collection', 'trakt_push_lists', 'trakt_scrobble',
        'simkl_sync_watched', 'simkl_sync_ratings', 'simkl_sync_lists',
        'simkl_push_watched', 'simkl_push_ratings', 'simkl_scrobble',
        'mdblist_sync_watched', 'mdblist_sync_ratings', 'mdblist_sync_watchlist',
        'mdblist_push_watched', 'mdblist_push_ratings', 'mdblist_push_watchlist', 'mdblist_push_collection', 'mdblist_scrobble',
        'blur_explicit',
        'use_hls_player',
      ] as const;
      const syncPrefs: Record<string, boolean> = {};
      for (const key of syncKeys) {
        const el = form.querySelector<HTMLInputElement>(`[name="${key}"]`);
        if (el) syncPrefs[key] = el.checked;
      }

      // Sync blur_explicit to a cookie (read server-side by Base.astro) and apply immediately
      const blurEl = form.querySelector<HTMLInputElement>('[name="blur_explicit"]');
      if (blurEl) {
        const val = blurEl.checked ? 'true' : 'false';
        document.cookie = `blur_explicit=${val}; path=/; SameSite=Lax; Max-Age=31536000`;
        document.documentElement.classList.toggle('blur-explicit', blurEl.checked);
      }

      saves.push(fetch(`/api/proxy/auth/settings`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...settings, ...syncPrefs }),
      }));

      const results = await Promise.all(saves);
      const failed = results.find(r => !r.ok);
      
      if (failed) {
        const data = await failed.json();
        throw new Error(data.detail || 'Failed to update settings');
      }

      showMessage('Settings updated successfully!');
    } catch (e: any) {
      showMessage(e.message, 'error');
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = originalText;
    }
  });
}

export function setupPasswordForm() {
  const form = document.getElementById('password-form') as HTMLFormElement | null;
  const updateBtn = document.getElementById('update-password-btn') as HTMLButtonElement | null;
  if (!form || !updateBtn) return;

  form.addEventListener('submit', async (e) => {
    e.preventDefault();

    const formData = new FormData(form);
    const current_password = formData.get('current_password') || null;
    const new_password = formData.get('new_password');
    const confirm_password = formData.get('confirm_password');

    if (new_password !== confirm_password) {
      showMessage('New passwords do not match', 'error');
      return;
    }

    updateBtn.disabled = true;
    const originalText = updateBtn.textContent;
    updateBtn.textContent = 'Updating...';

    try {
      const res = await fetch(`/api/proxy/auth/change-password`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ current_password, new_password }),
      });

      if (res.ok) {
        showMessage('Password updated successfully!');
        form.reset();
      } else {
        const data = await res.json();
        throw new Error(data.detail || 'Failed to update password');
      }
    } catch (e: any) {
      showMessage(e.message, 'error');
    } finally {
      updateBtn.disabled = false;
      updateBtn.textContent = originalText;
    }
  });
}

export const COPY_ICON = `<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-5 h-5"><path stroke-linecap="round" stroke-linejoin="round" d="M15.666 3.888A2.25 2.25 0 0013.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 01-.75.75H9a.75.75 0 01-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 01-2.25 2.25H6.75A2.25 2.25 0 014.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 011.927-.184" /></svg>`;
export const CHECK_ICON = `<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-5 h-5"><path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12.75l6 6 9-13.5" /></svg>`;

export async function copyToClipboard(text: string): Promise<void> {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  // Fallback for HTTP (non-secure context) — works in all browsers
  const el = document.createElement('textarea');
  el.value = text;
  el.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0';
  document.body.appendChild(el);
  el.focus();
  el.select();
  const ok = document.execCommand('copy');
  document.body.removeChild(el);
  if (!ok) throw new Error('execCommand copy failed');
}

export function flashCopied(btn: HTMLElement): void {
  btn.innerHTML = CHECK_ICON;
  btn.classList.add('bg-green-900', 'border-green-700', 'text-green-400');
  btn.classList.remove('bg-zinc-800', 'hover:bg-zinc-700', 'border-zinc-700', 'text-zinc-300');
  setTimeout(() => {
    btn.innerHTML = COPY_ICON;
    btn.classList.remove('bg-green-900', 'border-green-700', 'text-green-400');
    btn.classList.add('bg-zinc-800', 'hover:bg-zinc-700', 'border-zinc-700', 'text-zinc-300');
  }, 2000);
}

export function setupApiKey() {
  const copyBtn = document.getElementById('copy-api-key-btn');
  const regenBtn = document.getElementById('regenerate-api-key-btn') as HTMLButtonElement | null;
  const keyInput = document.getElementById('scrob_api_key') as HTMLInputElement | null;

  if (copyBtn && keyInput) {
    copyBtn.addEventListener('click', async () => {
      try {
        await copyToClipboard((keyInput as HTMLInputElement).value);
        flashCopied(copyBtn as HTMLElement);
      } catch {
        showMessage('Could not copy to clipboard', 'error');
      }
    });
  }

  if (regenBtn && keyInput) {
    regenBtn.addEventListener('click', async () => {
      if (!confirm('Are you sure you want to regenerate your API key? The old key will stop working immediately.')) return;

      regenBtn.disabled = true;
      const originalText = regenBtn.textContent;
      regenBtn.textContent = 'Regenerating...';

      try {
        const res = await fetch(`/api/proxy/auth/api-key/regenerate`, {
          method: 'POST',
        });
        if (!res.ok) {
          const data = await res.json();
          throw new Error(data.detail || 'Failed to regenerate key');
        }
        const data = await res.json();
        keyInput.value = data.api_key;
        showMessage('API key regenerated successfully!');
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        regenBtn.disabled = false;
        regenBtn.textContent = originalText;
      }
    });
  }
}

export function setupHealButton() {
  const btn = document.getElementById('heal-btn') as HTMLButtonElement | null;
  const modal = document.getElementById('heal-modal');
  const cancelBtn = document.getElementById('cancel-heal');
  const confirmBtn = document.getElementById('confirm-heal');
  if (!btn || !modal || !cancelBtn || !confirmBtn) return;

  btn.addEventListener('click', () => {
    modal.classList.remove('hidden');
    modal.classList.add('flex');
  });

  cancelBtn.addEventListener('click', () => {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
  });

  confirmBtn.addEventListener('click', async () => {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    btn.disabled = true;
    const originalText = btn.textContent;
    btn.textContent = 'Healing...';
    try {
      const res = await fetch('/api/proxy/sync/heal', {
        method: 'POST',
      });
      if (res.ok) {
        startHealPoller();
      } else {
        const data = await res.json();
        throw new Error(data.detail || 'Failed to start heal');
      }
    } catch (e: any) {
      showMessage(e.message, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  });
}

export function setupClearSessionsButton() {
  const healStubBtn = document.getElementById('heal-stub-titles-btn');
  if (healStubBtn) {
    healStubBtn.addEventListener('click', async () => {
      const original = healStubBtn.textContent;
      healStubBtn.textContent = 'Healing…';
      (healStubBtn as HTMLButtonElement).disabled = true;
      try {
        const res = await fetch('/api/proxy/sync/heal-stub-show-titles', {
          method: 'POST',
        });
        if (!res.ok) throw new Error('Failed');
        const data = await res.json();
        healStubBtn.textContent = data.healed > 0 ? `Healed ${data.healed}` : 'Nothing to heal';
        setTimeout(() => { healStubBtn.textContent = original; (healStubBtn as HTMLButtonElement).disabled = false; }, 3000);
      } catch {
        healStubBtn.textContent = 'Error';
        setTimeout(() => { healStubBtn.textContent = original; (healStubBtn as HTMLButtonElement).disabled = false; }, 2000);
      }
    });
  }
}

export function setupCollapsibleRows() {
  document.querySelectorAll('.collapsible-header').forEach(header => {
    header.addEventListener('click', () => {
      const targetId = header.getAttribute('data-target');
      const body = targetId ? document.getElementById(targetId) : null;
      if (!body) return;
      const isOpen = !body.classList.contains('hidden');
      if (isOpen) {
        body.classList.add('hidden');
        header.querySelector('.collapsible-chevron')?.classList.remove('rotate-180');
      } else {
        body.classList.remove('hidden');
        header.querySelector('.collapsible-chevron')?.classList.add('rotate-180');
      }
    });
  });
}
