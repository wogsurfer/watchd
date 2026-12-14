// Adding, testing and editing media-server and scrobble connections.

import { copyToClipboard, flashCopied } from './forms';
import { esc, showMessage } from './util';

export function renderLibraryCheckboxes(containerId: string, libraries: any[], idKey: string) {
  const container = document.getElementById(containerId);
  if (!container) return;
  
  // Clear loading state
  container.classList.remove('italic', 'text-zinc-500');
  
  if (!libraries.length) {
    container.innerHTML = '<span class="not-italic text-zinc-500 text-sm">No supported libraries found.</span>';
    return;
  }
  
  container.innerHTML = libraries.map(lib => `
    <label class="flex items-center gap-2 cursor-pointer group px-2 py-1.5 rounded-lg border border-transparent hover:bg-zinc-800/50 transition-colors">
      <input
        type="checkbox"
        class="library-checkbox w-4 h-4 rounded accent-blue-500 cursor-pointer"
        data-id="${esc(String(lib[idKey]))}"
        ${lib.selected ? 'checked' : ''}
      />
      <span class="text-zinc-300 group-hover:text-zinc-100 transition-colors not-italic">
        ${esc(lib.name)}
        <span class="text-zinc-400 text-xs ml-1">${lib.type === 'movies' || lib.type === 'movie' ? 'Movies' : 'Shows'}</span>
      </span>
    </label>
  `).join('');

  // Add click listeners to update styling for visual feedback
  container.querySelectorAll('label').forEach(label => {
    const cb = label.querySelector('input') as HTMLInputElement;
    const updateStyle = () => {
      if (cb.checked) {
        label.classList.add('bg-blue-500/10', 'border-blue-500/30');
        label.classList.remove('hover:bg-zinc-800/50', 'border-transparent');
      } else {
        label.classList.remove('bg-blue-500/10', 'border-blue-500/30');
        label.classList.add('hover:bg-zinc-800/50', 'border-transparent');
      }
    };
    
    cb.addEventListener('change', updateStyle);
    updateStyle(); // init
  });
}

export function setupConnections() {
  const apiKey = (document.getElementById('scrob_api_key') as HTMLInputElement | null)?.value ?? '';

  // Set webhook URLs and wire copy buttons for all existing connection cards
  document.querySelectorAll('[data-connection-id]').forEach(card => {
    const connId = card.getAttribute('data-connection-id');
    const webhookInput = card.querySelector('.conn-webhook-url') as HTMLInputElement | null;
    const connType = webhookInput?.getAttribute('data-conn-type') ?? '';
    if (webhookInput && connId && connType) {
      webhookInput.value = `${window.location.origin}/api/proxy/webhooks/${connType}/${connId}?api_key=${encodeURIComponent(apiKey)}`;
    }
    const copyBtn = card.querySelector('.conn-copy-webhook');
    if (copyBtn && webhookInput) {
      copyBtn.addEventListener('click', async () => {
        try {
          await copyToClipboard(webhookInput.value);
          flashCopied(copyBtn as HTMLElement);
        } catch {
          showMessage('Could not copy to clipboard', 'error');
        }
      });
    }
  });

  // Add Connection toggle
  const addBtn = document.getElementById('add-connection-btn');
  const addForm = document.getElementById('add-connection-form');
  const cancelBtn = document.getElementById('cancel-add-connection-btn');
  if (addBtn && addForm) {
    addBtn.addEventListener('click', () => {
      addForm.classList.toggle('hidden');
    });
  }
  if (cancelBtn && addForm) {
    cancelBtn.addEventListener('click', () => addForm.classList.add('hidden'));
  }

  // Provider-specific fields for a new connection
  const typeSelect = document.getElementById('new-conn-type') as HTMLSelectElement | null;
  const userIdRow = document.getElementById('new-conn-user-id-row');
  const usernameRow = document.getElementById('new-conn-username-row');
  const nuvioEmailRow = document.getElementById('new-nuvio-email-row');
  const nuvioProfileRow = document.getElementById('new-nuvio-profile-row');
  const urlInput = document.getElementById('new-conn-url') as HTMLInputElement | null;
  const urlLabel = document.getElementById('new-conn-url-label');
  const tokenInput = document.getElementById('new-conn-token') as HTMLInputElement | null;
  const tokenLabel = document.getElementById('new-conn-token-label');
  const nuvioProfileSelect = document.getElementById('new-nuvio-profile') as HTMLSelectElement | null;
  let pendingNuvioRefreshToken = '';
  let previousType = typeSelect?.value ?? 'jellyfin';

  const updateTypeFields = () => {
    const type = typeSelect?.value ?? 'jellyfin';
    const isPlex = type === 'plex';
    const isNuvio = type === 'nuvio';
    userIdRow?.classList.toggle('hidden', isPlex || isNuvio);
    usernameRow?.classList.toggle('hidden', !isPlex);
    nuvioEmailRow?.classList.toggle('hidden', !isNuvio);
    nuvioProfileRow?.classList.toggle('hidden', !isNuvio);
    if (urlInput) {
      if (isNuvio) {
        urlInput.value = 'https://api.nuvio.tv';
        urlInput.disabled = true;
      } else {
        if (previousType === 'nuvio' && urlInput.value === 'https://api.nuvio.tv') urlInput.value = '';
        urlInput.disabled = false;
      }
    }
    if (urlLabel) urlLabel.textContent = isNuvio ? 'Cloud API URL' : 'Server URL';
    if (tokenLabel) tokenLabel.textContent = isNuvio ? 'Nuvio Password' : 'Token';
    if (tokenInput) tokenInput.autocomplete = isNuvio ? 'current-password' : 'off';
    const syncRatings = document.getElementById('new-sync-ratings') as HTMLInputElement | null;
    const pushRatings = document.getElementById('new-push-ratings') as HTMLInputElement | null;
    const pushPlayback = document.getElementById('new-push-playback') as HTMLInputElement | null;
    pushPlayback?.closest('label')?.classList.toggle('hidden', !isNuvio);
    if (pushPlayback) pushPlayback.disabled = !isNuvio;
    const pushCollection = document.getElementById('new-push-collection') as HTMLInputElement | null;
    pushCollection?.closest('label')?.classList.toggle('hidden', !isNuvio);
    if (pushCollection) pushCollection.disabled = !isNuvio;
    for (const checkbox of [syncRatings, pushRatings]) {
      checkbox?.closest('label')?.classList.toggle('hidden', isNuvio);
      if (checkbox) checkbox.disabled = isNuvio;
    }
    const playbackLabel = document.getElementById('new-sync-playback-label');
    if (playbackLabel) playbackLabel.textContent = isNuvio ? 'Playback progress' : 'Playback events';
    const pullHeading = document.getElementById('new-pull-heading');
    const pushHeading = document.getElementById('new-push-heading');
    if (pullHeading) pullHeading.textContent = isNuvio ? 'Nuvio → Scrob' : 'Server → Scrob';
    if (pushHeading) pushHeading.textContent = isNuvio ? 'Scrob → Nuvio' : 'Scrob → Server';
    if (type !== previousType) pendingNuvioRefreshToken = '';
    previousType = type;
  };
  typeSelect?.addEventListener('change', updateTypeFields);
  updateTypeFields();

  const authenticateNuvio = async () => {
    const email = (document.getElementById('new-nuvio-email') as HTMLInputElement | null)?.value.trim() || '';
    const password = tokenInput?.value || '';
    const url = urlInput?.value || 'https://api.nuvio.tv';
    if (!email || !password) throw new Error('Nuvio email and password are required.');
    const selectedProfile = nuvioProfileSelect?.value || '';
    const response = await fetch('/api/proxy/auth/nuvio-login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, password, url }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'Nuvio sign-in failed');
    pendingNuvioRefreshToken = data.refresh_token;
    if (nuvioProfileSelect) {
      nuvioProfileSelect.innerHTML = (data.profiles || []).map((profile: any) =>
        `<option value="${esc(String(profile.profile_index))}">${esc(profile.name || `Profile ${profile.profile_index}`)} (#${esc(String(profile.profile_index))})</option>`
      ).join('');
      if (selectedProfile && [...nuvioProfileSelect.options].some(option => option.value === selectedProfile)) {
        nuvioProfileSelect.value = selectedProfile;
      }
    }
    if (!nuvioProfileSelect?.value) throw new Error('No Nuvio profile is available for this account.');
    return data;
  };

  // Test new connection button
  const testNewBtn = document.getElementById('test-new-connection-btn') as HTMLButtonElement | null;
  if (testNewBtn) {
    testNewBtn.addEventListener('click', async () => {
      const type = typeSelect?.value ?? 'jellyfin';
      const u = (document.getElementById('new-conn-url') as HTMLInputElement)?.value || '';
      const t = (document.getElementById('new-conn-token') as HTMLInputElement)?.value || '';
      const ui = (document.getElementById('new-conn-user-id') as HTMLInputElement)?.value || '';
      testNewBtn.disabled = true;
      const orig = testNewBtn.textContent;
      testNewBtn.textContent = '...';
      try {
        if (type === 'nuvio') {
          await authenticateNuvio();
          showMessage('Nuvio connection successful. Select the profile to sync.');
        } else {
          let ep: string;
          if (type === 'plex') {
            ep = `/api/proxy/auth/test-plex?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`;
          } else if (type === 'emby') {
            ep = `/api/proxy/auth/test-emby?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}&user_id=${encodeURIComponent(ui)}`;
          } else {
            ep = `/api/proxy/auth/test-jellyfin?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}&user_id=${encodeURIComponent(ui)}`;
          }
          const res = await fetch(ep, { method: 'POST' });
          const data = await res.json();
          if (res.ok) showMessage(data.message || 'Connection successful!');
          else throw new Error(data.detail || 'Connection test failed');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        testNewBtn.disabled = false;
        testNewBtn.textContent = orig;
      }
    });
  }

  // Create connection button
  const createBtn = document.getElementById('create-connection-btn') as HTMLButtonElement | null;
  if (createBtn) {
    createBtn.addEventListener('click', async () => {
      const name = (document.getElementById('new-conn-name') as HTMLInputElement)?.value.trim();
      const type = typeSelect?.value ?? 'jellyfin';
      const u = (document.getElementById('new-conn-url') as HTMLInputElement)?.value.trim();
      let connectionToken = (document.getElementById('new-conn-token') as HTMLInputElement)?.value.trim();
      let userId = (document.getElementById('new-conn-user-id') as HTMLInputElement)?.value.trim() || null;
      const username = (document.getElementById('new-conn-username') as HTMLInputElement)?.value.trim() || null;
      if (!name || !u || !connectionToken) {
        showMessage(type === 'nuvio' ? 'Name, Nuvio email and password are required.' : 'Name, URL and Token are required.', 'error');
        return;
      }

      createBtn.disabled = true;
      const orig = createBtn.textContent;
      createBtn.textContent = 'Adding…';

      try {
        if (type === 'nuvio') {
          await authenticateNuvio();
          connectionToken = pendingNuvioRefreshToken;
          userId = nuvioProfileSelect?.value || null;
        }
        const body: Record<string, any> = {
          name, type, url: u, token: connectionToken,
          sync_collection: (document.getElementById('new-sync-collection') as HTMLInputElement)?.checked ?? true,
          sync_watched: (document.getElementById('new-sync-watched') as HTMLInputElement)?.checked ?? true,
          sync_ratings: type === 'nuvio' ? false : ((document.getElementById('new-sync-ratings') as HTMLInputElement)?.checked ?? true),
          sync_playback: (document.getElementById('new-sync-playback') as HTMLInputElement)?.checked ?? true,
          push_watched: (document.getElementById('new-push-watched') as HTMLInputElement)?.checked ?? false,
          push_collection: type === 'nuvio' && ((document.getElementById('new-push-collection') as HTMLInputElement)?.checked ?? false),
          push_playback: type === 'nuvio' && ((document.getElementById('new-push-playback') as HTMLInputElement)?.checked ?? false),
          push_ratings: type === 'nuvio' ? false : ((document.getElementById('new-push-ratings') as HTMLInputElement)?.checked ?? false),
          auto_sync_interval: (() => {
            const value = (document.getElementById('new-auto-sync') as HTMLSelectElement)?.value;
            return value ? parseFloat(value) : null;
          })(),
          auto_push_interval: (() => {
            const value = (document.getElementById('new-auto-push') as HTMLSelectElement)?.value;
            return value ? parseFloat(value) : null;
          })(),
        };
        if (type === 'plex') body.server_username = username;
        else body.server_user_id = userId;

        const res = await fetch('/api/proxy/auth/connections', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          const err = await res.json();
          throw new Error(err.detail || 'Failed to create connection');
        }
        showMessage('Connection added! Reloading…');
        setTimeout(() => window.location.reload(), 1000);
      } catch (e: any) {
        showMessage(e.message, 'error');
        createBtn.disabled = false;
        createBtn.textContent = orig;
      }
    });
  }
}

export function setupScrobbleConnections() {
  const apiKey = (document.getElementById('scrob_api_key') as HTMLInputElement | null)?.value ?? '';

  // Set webhook URLs and wire copy buttons for scrobble connection cards
  document.querySelectorAll('[data-scrobble-conn-id]').forEach(card => {
    const connId = card.getAttribute('data-scrobble-conn-id');
    const webhookInput = card.querySelector('.scrobble-webhook-url') as HTMLInputElement | null;
    const connType = webhookInput?.getAttribute('data-conn-type') ?? '';
    if (webhookInput && connId && connType) {
      webhookInput.value = `${window.location.origin}/api/proxy/webhooks/${connType}/scrobble/${connId}?api_key=${encodeURIComponent(apiKey)}`;
    }
    const copyBtn = card.querySelector('.scrobble-copy-webhook');
    if (copyBtn && webhookInput) {
      copyBtn.addEventListener('click', async () => {
        try {
          await copyToClipboard(webhookInput.value);
          flashCopied(copyBtn as HTMLElement);
        } catch {
          showMessage('Could not copy to clipboard', 'error');
        }
      });
    }
  });

  // Show/hide user_id vs username based on new scrobble connection type
  const scrobbleTypeSelect = document.getElementById('new-scrobble-type') as HTMLSelectElement | null;
  const scrobbleUserIdRow = document.getElementById('new-scrobble-user-id-row');
  const scrobbleUsernameRow = document.getElementById('new-scrobble-username-row');
  const updateScrobbleTypeFields = () => {
    const isPlex = scrobbleTypeSelect?.value === 'plex';
    scrobbleUserIdRow?.classList.toggle('hidden', isPlex);
    scrobbleUsernameRow?.classList.toggle('hidden', !isPlex);
  };
  scrobbleTypeSelect?.addEventListener('change', updateScrobbleTypeFields);
  updateScrobbleTypeFields();

  // Create scrobble connection button
  const createScrobbleBtn = document.getElementById('create-scrobble-conn-btn');
  if (createScrobbleBtn) {
    createScrobbleBtn.addEventListener('click', async () => {
      const name = (document.getElementById('new-scrobble-name') as HTMLInputElement)?.value.trim();
      const type = scrobbleTypeSelect?.value ?? 'jellyfin';
      const ui = (document.getElementById('new-scrobble-user-id') as HTMLInputElement)?.value.trim() || null;
      const un = (document.getElementById('new-scrobble-username') as HTMLInputElement)?.value.trim() || null;
      if (!name) { showMessage('Name is required.', 'error'); return; }

      createScrobbleBtn.setAttribute('disabled', 'true');
      const orig = createScrobbleBtn.textContent;
      createScrobbleBtn.textContent = 'Adding…';

      const body: Record<string, any> = { name, type };
      if (type === 'plex') body.server_username = un;
      else body.server_user_id = ui;

      try {
        const res = await fetch('/api/proxy/auth/scrobble-connections', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          const err = await res.json();
          throw new Error(err.detail || 'Failed to create scrobble connection');
        }
        showMessage('Scrobble connection added! Reloading…');
        setTimeout(() => window.location.reload(), 1000);
      } catch (e: any) {
        showMessage(e.message, 'error');
        createScrobbleBtn.removeAttribute('disabled');
        createScrobbleBtn.textContent = orig;
      }
    });
  }
}
