// The sync action buttons (pull, push, sync, clear) for every connection.

import { persistMdblistPreferences, renderTags, setConnStatus } from './connection-status';
import { renderConnProgress, startConnPoller, startMdblistPoller, startSimklPoller, startTraktPoller } from './progress';
import { esc, formatList, showConfirmModal, showMessage } from './util';

export function setupActions() {
  const btns = document.querySelectorAll('.js-action-btn');
  btns.forEach(btn => {
    // Clean up previous listeners if any (important for Astro View Transitions)
    const newBtn = btn.cloneNode(true) as HTMLButtonElement;
    if (btn.parentNode) {
      btn.parentNode.replaceChild(newBtn, btn);
    }
    
    newBtn.addEventListener('click', async () => {
      const action = newBtn.getAttribute('data-action') ?? '';
      newBtn.disabled = true;
      const originalHTML = newBtn.innerHTML;
      newBtn.textContent = '...';

      try {
        let url = '';
        let method = 'POST';
        let syncConnId: string | null = null; // set for sync/push actions to start progress poller

        if (action === 'test_tmdb') {
          const val = (document.getElementById('tmdb_api_key') as HTMLInputElement).value;
          url = `/api/proxy/auth/test-tmdb?key=${encodeURIComponent(val)}`;
        } else if (action === 'test_tvdb') {
          const val = (document.getElementById('tvdb_api_key') as HTMLInputElement).value;
          url = `/api/proxy/auth/test-tvdb?key=${encodeURIComponent(val)}`;
        } else if (action === 'test_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const connType = newBtn.getAttribute('data-conn-type');
          const card = document.querySelector(`[data-connection-id="${connId}"]`);
          const u = (card?.querySelector('.conn-url-input') as HTMLInputElement)?.value || '';
          const t = (card?.querySelector('.conn-token-input') as HTMLInputElement)?.value || '';
          const ui = (card?.querySelector('.conn-user-id-input') as HTMLInputElement)?.value || '';
          let testRes: Response;
          if (connType === 'nuvio') {
            testRes = await fetch('/api/proxy/auth/test-nuvio', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ url: u, token: t, profile_id: parseInt(ui) }),
            });
          } else {
            let testEndpoint: string;
            if (connType === 'plex') {
              testEndpoint = `/api/proxy/auth/test-plex?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`;
            } else if (connType === 'emby') {
              testEndpoint = `/api/proxy/auth/test-emby?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}&user_id=${encodeURIComponent(ui)}`;
            } else {
              testEndpoint = `/api/proxy/auth/test-jellyfin?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}&user_id=${encodeURIComponent(ui)}`;
            }
            testRes = await fetch(testEndpoint, { method: 'POST' });
          }
          const testData = await testRes.json();
          if (testRes.ok) {
            showMessage(testData.message || 'Connection successful!');
            if (connId) setConnStatus(`conn-status-${connId}`, 'connected');
            if (connType === 'nuvio' && connId) {
              const saveTokenRes = await fetch(`/api/proxy/auth/connections/${connId}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token: testData.refresh_token }),
              });
              if (!saveTokenRes.ok) throw new Error('Nuvio session was validated but could not be saved');
              const savedConnection = await saveTokenRes.json();
              const tokenInput = card?.querySelector('.conn-token-input') as HTMLInputElement | null;
              if (tokenInput) tokenInput.value = savedConnection.token;
            }
          } else {
            if (connId) setConnStatus(`conn-status-${connId}`, 'disconnected');
            throw new Error(testData.detail || 'Connection test failed');
          }
          return;
        } else if (action === 'save_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const card = document.querySelector(`[data-connection-id="${connId}"]`);
          const body: Record<string, any> = {
            url: (card?.querySelector('.conn-url-input') as HTMLInputElement)?.value || undefined,
            token: (card?.querySelector('.conn-token-input') as HTMLInputElement)?.value || undefined,
            server_user_id: (card?.querySelector('.conn-user-id-input') as HTMLInputElement)?.value || null,
            server_username: (card?.querySelector('.conn-username-input') as HTMLInputElement)?.value || null,
            auto_sync_interval: (() => {
              const v = (card?.querySelector('.conn-auto-sync') as HTMLSelectElement)?.value;
              return v ? parseFloat(v) : null;
            })(),
            auto_push_interval: (() => {
              const v = (card?.querySelector('.conn-auto-push') as HTMLSelectElement)?.value;
              return v ? parseFloat(v) : null;
            })(),
          };
          card?.querySelectorAll('.conn-pref-checkbox').forEach((cb: any) => {
            body[cb.getAttribute('data-pref')] = cb.checked;
          });
          // Collect selected Plex monitored users
          const userPicker = card?.querySelector('.plex-user-picker');
          if (userPicker) {
            const selected = [...userPicker.querySelectorAll('.plex-user-checkbox:checked')].map((cb: any) => cb.getAttribute('data-user-id'));
            body.watchlist_monitored_users = selected;
          }
          const saveRes = await fetch(`/api/proxy/auth/connections/${connId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          if (!saveRes.ok) {
            const err = await saveRes.json();
            throw new Error(err.detail || 'Failed to save connection');
          }
          const savedConnection = await saveRes.json();
          const savedTokenInput = card?.querySelector('.conn-token-input') as HTMLInputElement | null;
          if (savedTokenInput && savedConnection.token) savedTokenInput.value = savedConnection.token;
          // Save libraries if they've been loaded
          const libList = card?.querySelector('.conn-libraries-list');
          if (libList && libList.querySelector('.library-checkbox')) {
            const picker = card?.querySelector('.conn-library-picker');
            const pickerType = picker?.getAttribute('data-conn-type');
            const ids = [...libList.querySelectorAll('.library-checkbox:checked')].map((cb: any) => cb.getAttribute('data-id'));
            const libPayload = pickerType === 'plex' ? { library_keys: ids } : { library_ids: ids };
            await fetch(`/api/proxy/sync/connection/${connId}/libraries`, {
              method: 'PUT',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(libPayload),
            });
          }
          showMessage('Connection saved!');
          return;
        } else if (action === 'save_scrobble_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const card = document.querySelector(`[data-scrobble-conn-id="${connId}"]`);
          const body: Record<string, boolean> = {};
          card?.querySelectorAll('.scrobble-pref-checkbox').forEach(el => {
            const cb = el as HTMLInputElement;
            const pref = cb.getAttribute('data-pref');
            if (pref) body[pref] = cb.checked;
          });
          const res = await fetch(`/api/proxy/auth/scrobble-connections/${connId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          if (!res.ok) {
            const err = await res.json();
            throw new Error(err.detail || 'Failed to save');
          }
          showMessage('Saved.');
          return;
        } else if (action === 'delete_scrobble_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const connName = newBtn.getAttribute('data-conn-name');
          if (!confirm(`Delete scrobble connection "${connName}"? This cannot be undone.`)) return;
          const delRes = await fetch(`/api/proxy/auth/scrobble-connections/${connId}`, {
            method: 'DELETE',
          });
          if (!delRes.ok) {
            const err = await delRes.json();
            throw new Error(err.detail || 'Failed to delete scrobble connection');
          }
          document.querySelector(`[data-scrobble-conn-id="${connId}"]`)?.remove();
          showMessage('Scrobble connection deleted.');
          return;
        } else if (action === 'delete_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const connName = newBtn.getAttribute('data-conn-name');
          if (!confirm(`Delete connection "${connName}"? This cannot be undone.`)) return;
          const delRes = await fetch(`/api/proxy/auth/connections/${connId}`, {
            method: 'DELETE',
          });
          if (!delRes.ok) {
            const err = await delRes.json();
            throw new Error(err.detail || 'Failed to delete connection');
          }
          document.querySelector(`[data-connection-id="${connId}"]`)?.remove();
          showMessage('Connection deleted.');
          return;
        } else if (action === 'scan_libraries') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          url = `/api/proxy/sync/connection/${connId}/scan`;
        } else if (action === 'sync_connection') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const connName = newBtn.getAttribute('data-conn-name') || 'this server';
          const card = document.querySelector(`[data-connection-id="${connId}"]`);
          const pullPrefLabels: Record<string, string> = {
            sync_collection: 'collection status',
            sync_watched: 'watched status',
            sync_ratings: 'ratings',
            sync_playback: 'playback events',
            plex_sync_watchlist: 'watchlist',
          };
          const pulling: string[] = [];
          card?.querySelectorAll('.conn-pref-checkbox').forEach((el: any) => {
            const pref = el.getAttribute('data-pref');
            if (pref && pullPrefLabels[pref] && el.checked) pulling.push(pullPrefLabels[pref]);
          });
          const noPull = pulling.length === 0;
          const ok = await showConfirmModal(
            noPull ? 'Nothing to pull' : `Pull from ${connName}?`,
            noPull
              ? `Your current settings have nothing selected to pull from ${connName}. Enable at least one option in the "${connName} → Scrob" section.`
              : `This will import ${formatList(pulling)} from ${connName} into Scrob.`,
            noPull ? 'Got it' : 'Pull',
            noPull
          );
          if (!ok) return;
          // Show "queued" state immediately — don't wait for the first poll
          renderConnProgress(connId, { status: 'pending', job_type: 'pull', processed_items: 0, total_items: 0, updated_at: new Date().toISOString() });
          url = `/api/proxy/sync/connection/${connId}`;
          syncConnId = connId;
        } else if (action === 'push_upstream') {
          const connId = newBtn.getAttribute('data-conn-id') ?? '';
          const connName = newBtn.getAttribute('data-conn-name') || 'this server';
          const card = document.querySelector(`[data-connection-id="${connId}"]`);
          const pushPrefLabels: Record<string, string> = {
            push_watched: 'watched status',
            push_ratings: 'ratings',
            push_playback: 'playback progress',
            plex_push_watchlist: 'watchlist',
          };
          const pushing: string[] = [];
          card?.querySelectorAll('.conn-pref-checkbox').forEach((el: any) => {
            const pref = el.getAttribute('data-pref');
            if (pref && pushPrefLabels[pref] && el.checked) pushing.push(pushPrefLabels[pref]);
          });
          const noPush = pushing.length === 0;
          const ok = await showConfirmModal(
            noPush ? 'Nothing to push' : `Push to ${connName}?`,
            noPush
              ? `Your current settings have nothing selected to push to ${connName}. Enable at least one option in the "Scrob → ${connName}" section.`
              : `This will push your ${formatList(pushing)} from Scrob to ${connName}. Existing data on the server may be overwritten.`,
            noPush ? 'Got it' : 'Push',
            noPush
          );
          if (!ok) return;
          url = `/api/proxy/sync/connection/${connId}/push`;
          syncConnId = connId;
        } else if (action === 'test_radarr') {
          const u = (document.getElementById('radarr_url') as HTMLInputElement).value;
          const t = (document.getElementById('radarr_token') as HTMLInputElement).value;
          setConnStatus('radarr-conn-status', 'checking');
          // First test connection
          const testRes = await fetch(`/api/proxy/auth/test-radarr?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`, {
            method: 'POST',
          });
          if (!testRes.ok) {
            setConnStatus('radarr-conn-status', 'disconnected');
            throw new Error((await testRes.json()).detail || 'Failed to connect to Radarr');
          }
          
          // Then fetch profiles
          const profRes = await fetch(`/api/proxy/auth/radarr/profiles?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`);
          const profData = await profRes.json();
          
          // Populate selects
          const rootSelect = document.getElementById('radarr_root_folder') as HTMLSelectElement | null;
          const qualSelect = document.getElementById('radarr_quality_profile') as HTMLSelectElement | null;
          if (rootSelect) {
            const current = rootSelect.value;
            rootSelect.innerHTML = '<option value="">-- Select Folder --</option>' + 
              profData.root_folders.map((f: any) => `<option value="${esc(f.path)}" ${f.path === current ? 'selected' : ''}>${esc(f.path)} (${(f.freeSpace / 1024**3).toFixed(1)}GB free)</option>`).join('');
          }
          if (qualSelect) {
            const current = qualSelect.value;
            qualSelect.innerHTML = '<option value="">-- Select Profile --</option>' + 
              profData.quality_profiles.map((p: any) => `<option value="${esc(String(p.id))}" ${String(p.id) === current ? 'selected' : ''}>${esc(p.name)}</option>`).join('');
          }
          
          // Populate tags
          const tagContainer = document.getElementById('radarr_tags_list');
          const selectedTags = Array.from(tagContainer?.querySelectorAll<HTMLInputElement>('input[name="radarr_tags"]') ?? []).map(i => parseInt(i.value));
          renderTags('radarr_tags_list', profData.tags, selectedTags, 'radarr');

          setConnStatus('radarr-conn-status', 'connected');
          showMessage('Radarr connection successful and profiles fetched!');
          return;
        } else if (action === 'test_sonarr') {
          const u = (document.getElementById('sonarr_url') as HTMLInputElement).value;
          const t = (document.getElementById('sonarr_token') as HTMLInputElement).value;
          setConnStatus('sonarr-conn-status', 'checking');
          // First test connection
          const testRes = await fetch(`/api/proxy/auth/test-sonarr?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`, {
            method: 'POST',
          });
          if (!testRes.ok) {
            setConnStatus('sonarr-conn-status', 'disconnected');
            throw new Error((await testRes.json()).detail || 'Failed to connect to Sonarr');
          }
          
          // Then fetch profiles
          const profRes = await fetch(`/api/proxy/auth/sonarr/profiles?url=${encodeURIComponent(u)}&token=${encodeURIComponent(t)}`);
          const profData = await profRes.json();
          
          // Populate selects
          const rootSelect = document.getElementById('sonarr_root_folder') as HTMLSelectElement | null;
          const qualSelect = document.getElementById('sonarr_quality_profile') as HTMLSelectElement | null;
          if (rootSelect) {
            const current = rootSelect.value;
            rootSelect.innerHTML = '<option value="">-- Select Folder --</option>' + 
              profData.root_folders.map((f: any) => `<option value="${esc(f.path)}" ${f.path === current ? 'selected' : ''}>${esc(f.path)} (${(f.freeSpace / 1024**3).toFixed(1)}GB free)</option>`).join('');
          }
          if (qualSelect) {
            const current = qualSelect.value;
            qualSelect.innerHTML = '<option value="">-- Select Profile --</option>' + 
              profData.quality_profiles.map((p: any) => `<option value="${esc(String(p.id))}" ${String(p.id) === current ? 'selected' : ''}>${esc(p.name)}</option>`).join('');
          }

          // Populate tags
          const tagContainer = document.getElementById('sonarr_tags_list');
          const selectedTags = Array.from(tagContainer?.querySelectorAll<HTMLInputElement>('input[name="sonarr_tags"]') ?? []).map(i => parseInt(i.value));
          renderTags('sonarr_tags_list', profData.tags, selectedTags, 'sonarr');

          setConnStatus('sonarr-conn-status', 'connected');
          showMessage('Sonarr connection successful and profiles fetched!');
          return;
        } else if (action === 'sync_trakt' || action === 'full_sync_trakt') {
          const fullResync = action === 'full_sync_trakt';
          const traktPullLabels: Record<string, string> = {
            trakt_sync_watched: 'watched history',
            trakt_sync_ratings: 'ratings',
            trakt_sync_lists: 'lists',
          };
          const pulling: string[] = [];
          document.querySelectorAll('.sync-pref-checkbox').forEach((el: any) => {
            const name = el.getAttribute('name');
            if (name && traktPullLabels[name] && el.checked) pulling.push(traktPullLabels[name]);
          });
          const noPull = pulling.length === 0;
          const ok = await showConfirmModal(
            noPull ? 'Nothing to pull' : fullResync ? 'Full resync from Trakt?' : 'Pull from Trakt?',
            noPull
              ? 'Your current settings have nothing selected to pull from Trakt. Enable at least one option in the "Trakt → Scrob" section.'
              : fullResync
                ? `This will scan your complete ${formatList(pulling)} on Trakt again. Existing Scrob events are retained and deduplicated.`
                : `This will import new ${formatList(pulling)} from Trakt since the last successful pull.`,
            noPull ? 'Got it' : fullResync ? 'Full resync' : 'Pull',
            noPull
          );
          if (!ok) return;
          url = `/api/proxy/trakt/sync${fullResync ? '?full=true' : ''}`;
        } else if (action === 'sync_simkl') {
          const simklPullLabels: Record<string, string> = {
            simkl_sync_watched: 'watched history',
            simkl_sync_ratings: 'ratings',
            simkl_sync_lists: 'lists',
          };
          const pulling: string[] = [];
          document.querySelectorAll('.sync-pref-checkbox').forEach((el: any) => {
            const name = el.getAttribute('name');
            if (name && simklPullLabels[name] && el.checked) pulling.push(simklPullLabels[name]);
          });
          const noPull = pulling.length === 0;
          const ok = await showConfirmModal(
            noPull ? 'Nothing to pull' : 'Pull from Simkl?',
            noPull
              ? 'Your current settings have nothing selected to pull from Simkl. Enable at least one option in the "Simkl → Scrob" section.'
              : `This will import your ${formatList(pulling)} from Simkl into Scrob.`,
            noPull ? 'Got it' : 'Pull',
            noPull
          );
          if (!ok) return;
          url = `/api/proxy/simkl/sync`;
        } else if (action === 'push_simkl') {
          const simklPushLabels: Record<string, string> = {
            simkl_push_watched: 'watched history',
            simkl_push_ratings: 'ratings',
          };
          const pushing: string[] = [];
          document.querySelectorAll('.sync-pref-checkbox').forEach((el: any) => {
            const name = el.getAttribute('name');
            if (name && simklPushLabels[name] && el.checked) pushing.push(simklPushLabels[name]);
          });
          const noPush = pushing.length === 0;
          const ok = await showConfirmModal(
            noPush ? 'Nothing to push' : 'Push to Simkl?',
            noPush
              ? 'Your current settings have nothing selected to push to Simkl. Enable at least one option in the "Scrob → Simkl" section.'
              : `This will push your ${formatList(pushing)} from Scrob to Simkl. Existing data on Simkl may be overwritten.`,
            noPush ? 'Got it' : 'Push',
            noPush
          );
          if (!ok) return;
          url = `/api/proxy/simkl/push`;
        } else if (action === 'push_trakt') {
          const traktPushLabels: Record<string, string> = {
            trakt_push_watched: 'watched history',
            trakt_push_ratings: 'ratings',
            trakt_push_collection: 'collection',
            trakt_push_lists: 'lists',
          };
          const pushing: string[] = [];
          document.querySelectorAll('.sync-pref-checkbox').forEach((el: any) => {
            const name = el.getAttribute('name');
            if (name && traktPushLabels[name] && el.checked) pushing.push(traktPushLabels[name]);
          });
          const noPush = pushing.length === 0;
          const ok = await showConfirmModal(
            noPush ? 'Nothing to push' : 'Push to Trakt?',
            noPush
              ? 'Your current settings have nothing selected to push to Trakt. Enable at least one option in the "Scrob → Trakt" section.'
              : `This will push your ${formatList(pushing)} from Scrob to Trakt. Existing data on Trakt may be overwritten.`,
            noPush ? 'Got it' : 'Push',
            noPush
          );
          if (!ok) return;
          url = `/api/proxy/trakt/push`;
        } else if (action === 'sync_mdblist') {
          const labels: Record<string, string> = {
            mdblist_sync_watched: 'watched history',
            mdblist_sync_ratings: 'ratings',
            mdblist_sync_watchlist: 'watchlist',
          };
          const selected = Array.from(document.querySelectorAll<HTMLInputElement>('.sync-pref-checkbox'))
            .filter(el => el.checked && labels[el.name])
            .map(el => labels[el.name]);
          const empty = selected.length === 0;
          const ok = await showConfirmModal(
            empty ? 'Nothing to pull' : 'Pull from MDBList?',
            empty
              ? 'Enable at least one option in the "MDBList → Scrob" section.'
              : `This will import your ${formatList(selected)} from MDBList into Scrob.`,
            empty ? 'Got it' : 'Pull',
            empty
          );
          if (!ok) return;
          await persistMdblistPreferences(Object.keys(labels));
          url = '/api/proxy/mdblist/sync';
        } else if (action === 'push_mdblist') {
          const labels: Record<string, string> = {
            mdblist_push_watched: 'watched history',
            mdblist_push_ratings: 'ratings',
            mdblist_push_watchlist: 'watchlist',
            mdblist_push_collection: 'collection',
          };
          const selected = Array.from(document.querySelectorAll<HTMLInputElement>('.sync-pref-checkbox'))
            .filter(el => el.checked && labels[el.name])
            .map(el => labels[el.name]);
          const empty = selected.length === 0;
          const ok = await showConfirmModal(
            empty ? 'Nothing to push' : 'Push to MDBList?',
            empty
              ? 'Enable at least one option in the "Scrob → MDBList" section.'
              : `This will add or update your ${formatList(selected)} on MDBList. Existing remote items are retained.`,
            empty ? 'Got it' : 'Push',
            empty
          );
          if (!ok) return;
          await persistMdblistPreferences(Object.keys(labels));
          url = '/api/proxy/mdblist/push';
        }

        const res = await fetch(url, {
          method,
        });
        const data = await res.json();

        if (res.ok) {
          const showsProgressBar = !!syncConnId || [
            'sync_trakt', 'full_sync_trakt', 'push_trakt', 'sync_simkl', 'push_simkl', 'sync_mdblist', 'push_mdblist',
          ].includes(action);
          showMessage(data.message || 'Action successful!', 'success', { scroll: !showsProgressBar });
          if (syncConnId) startConnPoller(syncConnId);
          if (action === 'sync_simkl' || action === 'push_simkl') startSimklPoller();
          if (action === 'sync_trakt' || action === 'full_sync_trakt' || action === 'push_trakt') startTraktPoller();
          if (action === 'sync_mdblist' || action === 'push_mdblist') startMdblistPoller();
        } else {
          if (syncConnId) renderConnProgress(syncConnId, null);
          throw new Error(data.detail || 'Action failed');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        newBtn.disabled = false;
        newBtn.innerHTML = originalHTML;
      }
    });
  });

  // Trakt Device Auth
  function setupTraktAuth() {
    const connectBtn = document.getElementById('trakt-connect-btn') as HTMLButtonElement | null;
    const disconnectBtn = document.getElementById('trakt-disconnect-btn') as HTMLButtonElement | null;

    if (connectBtn) {
      connectBtn.onclick = async () => {
        connectBtn.disabled = true;
        connectBtn.textContent = 'Starting…';
        try {
          // If credentials aren't saved yet, save them from the input fields first
          const clientIdInput = document.getElementById('trakt_client_id') as HTMLInputElement | null;
          const clientSecretInput = document.getElementById('trakt_client_secret') as HTMLInputElement | null;
          const clientId = clientIdInput?.value.trim() || '';
          const clientSecret = clientSecretInput?.value.trim() || '';
          if (clientId && clientSecret) {
            const saveRes = await fetch('/api/proxy/auth/settings', {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ trakt_client_id: clientId, trakt_client_secret: clientSecret }),
            });
            if (!saveRes.ok) {
              const err = await saveRes.json();
              throw new Error(err.detail || 'Failed to save Trakt credentials');
            }
          }

          const res = await fetch('/api/proxy/trakt/auth/device/start', {
            method: 'POST',
          });
          if (!res.ok) {
            const err = await res.json();
            throw new Error(err.detail || 'Failed to start Trakt auth');
          }
          const data = await res.json();

          const panel = document.getElementById('trakt-auth-panel');
          const urlEl = document.getElementById('trakt-verify-url');
          const codeEl = document.getElementById('trakt-user-code');
          const statusEl = document.getElementById('trakt-auth-status');
          if (panel) panel.classList.remove('hidden');
          if (urlEl) urlEl.textContent = data.verification_url;
          if (codeEl) codeEl.textContent = data.user_code;
          connectBtn.textContent = 'Waiting…';

          // Poll for token
          const interval = (data.interval || 5) * 1000;
          const deadline = Date.now() + data.expires_in * 1000;
          const poll = async () => {
            if (Date.now() > deadline) {
              if (statusEl) statusEl.textContent = 'Authorization timed out. Please try again.';
              connectBtn.disabled = false;
              connectBtn.textContent = 'Connect Trakt';
              return;
            }
            try {
              const pollRes = await fetch('/api/proxy/trakt/auth/device/poll', {
                method: 'POST',
              });
              if (pollRes.ok) {
                const pollData = await pollRes.json();
                if (pollData.status === 'connected') {
                  if (statusEl) statusEl.textContent = 'Connected! Reloading…';
                  window.location.reload();
                  return;
                }
              } else {
                const err = await pollRes.json();
                if (statusEl) statusEl.textContent = `Error: ${err.detail || 'Authorization failed'}`;
                connectBtn.disabled = false;
                connectBtn.textContent = 'Connect Trakt';
                return;
              }
            } catch (e: any) {}
            setTimeout(poll, interval);
          };
          setTimeout(poll, interval);
        } catch (e: any) {
          showMessage(e.message, 'error');
          connectBtn.disabled = false;
          connectBtn.textContent = 'Connect Trakt';
        }
      };
    }

    if (disconnectBtn) {
      disconnectBtn.onclick = async () => {
        if (!confirm('Disconnect Trakt? This will remove your Trakt tokens from Scrob.')) return;
        disconnectBtn.disabled = true;
        disconnectBtn.textContent = 'Disconnecting…';
        try {
          await fetch('/api/proxy/trakt/auth/disconnect', {
            method: 'DELETE',
          });
          window.location.reload();
        } catch (e: any) {
          showMessage('Failed to disconnect Trakt', 'error');
          disconnectBtn.disabled = false;
          disconnectBtn.textContent = 'Disconnect';
        }
      };
    }
  }
  setupTraktAuth();

  // Simkl PIN Auth
  function setupSimklAuth() {
    const connectBtn = document.getElementById('simkl-connect-btn') as HTMLButtonElement | null;
    const disconnectBtn = document.getElementById('simkl-disconnect-btn') as HTMLButtonElement | null;

    if (connectBtn) {
      connectBtn.onclick = async () => {
        connectBtn.disabled = true;
        connectBtn.textContent = 'Starting…';
        try {
          // Auto-save client_id if not yet persisted
          const clientIdInput = document.getElementById('simkl_client_id') as HTMLInputElement | null;
          const clientId = clientIdInput?.value.trim() || '';
          if (clientId) {
            const saveRes = await fetch('/api/proxy/auth/settings', {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ simkl_client_id: clientId }),
            });
            if (!saveRes.ok) {
              const err = await saveRes.json();
              throw new Error(err.detail || 'Failed to save Simkl Client ID');
            }
          }

          const res = await fetch('/api/proxy/simkl/auth/pin/start', {
            method: 'POST',
          });
          if (!res.ok) {
            const err = await res.json();
            throw new Error(err.detail || 'Failed to start Simkl auth');
          }
          const data = await res.json();

          const panel   = document.getElementById('simkl-auth-panel');
          const urlEl   = document.getElementById('simkl-verify-url');
          const codeEl  = document.getElementById('simkl-user-code');
          const statusEl = document.getElementById('simkl-auth-status');
          if (panel)  panel.classList.remove('hidden');
          if (urlEl)  urlEl.textContent = data.url;
          if (codeEl) codeEl.textContent = data.user_code;
          connectBtn.textContent = 'Waiting…';

          const interval = (data.interval || 5) * 1000;
          const deadline = Date.now() + data.expires_in * 1000;
          const poll = async () => {
            if (Date.now() > deadline) {
              if (statusEl) statusEl.textContent = 'Authorization timed out. Please try again.';
              connectBtn.disabled = false;
              connectBtn.textContent = 'Connect Simkl';
              return;
            }
            try {
              const pollRes = await fetch('/api/proxy/simkl/auth/pin/poll', {
                method: 'POST',
              });
              if (pollRes.ok) {
                const pollData = await pollRes.json();
                if (pollData.status === 'connected') {
                  if (statusEl) statusEl.textContent = 'Connected! Reloading…';
                  window.location.reload();
                  return;
                }
              } else {
                const err = await pollRes.json();
                if (statusEl) statusEl.textContent = `Error: ${err.detail || 'Authorization failed'}`;
                connectBtn.disabled = false;
                connectBtn.textContent = 'Connect Simkl';
                return;
              }
            } catch (e: any) {}
            setTimeout(poll, interval);
          };
          setTimeout(poll, interval);
        } catch (e: any) {
          showMessage(e.message, 'error');
          connectBtn.disabled = false;
          connectBtn.textContent = 'Connect Simkl';
        }
      };
    }

    if (disconnectBtn) {
      disconnectBtn.onclick = async () => {
        if (!confirm('Disconnect Simkl? This will remove your Simkl token from Scrob.')) return;
        disconnectBtn.disabled = true;
        disconnectBtn.textContent = 'Disconnecting…';
        try {
          await fetch('/api/proxy/simkl/auth/disconnect', {
            method: 'DELETE',
          });
          window.location.reload();
        } catch (e: any) {
          showMessage('Failed to disconnect Simkl', 'error');
          disconnectBtn.disabled = false;
          disconnectBtn.textContent = 'Disconnect';
        }
      };
    }
  }
  setupSimklAuth();

  // MDBList disconnect
  function setupMdblistAuth() {
    const disconnectBtn = document.getElementById('mdblist-disconnect-btn') as HTMLButtonElement | null;
    if (disconnectBtn) {
      disconnectBtn.onclick = async () => {
        if (!confirm('Disconnect MDBList? This will remove your MDBList API key from Scrob.')) return;
        disconnectBtn.disabled = true;
        disconnectBtn.textContent = 'Disconnecting…';
        try {
          await fetch('/api/proxy/mdblist/auth/disconnect', {
            method: 'DELETE',
          });
          window.location.reload();
        } catch (e: any) {
          showMessage('Failed to disconnect MDBList', 'error');
          disconnectBtn.disabled = false;
          disconnectBtn.textContent = 'Disconnect';
        }
      };
    }
  }
  setupMdblistAuth();

  // Delete Account Logic
  const deleteBtn = document.getElementById('delete-account-btn');
  const modal = document.getElementById('delete-modal');
  const cancelBtn = document.getElementById('cancel-delete');
  const confirmBtn = document.getElementById('confirm-delete') as HTMLButtonElement | null;
  const clearHistoryBtn = document.getElementById('clear-history-btn') as HTMLButtonElement | null;

  if (clearHistoryBtn) {
    clearHistoryBtn.onclick = async () => {
      if (!confirm('Are you sure you want to clear your entire watch history? This cannot be undone.')) return;
      
      clearHistoryBtn.disabled = true;
      clearHistoryBtn.textContent = 'Clearing...';
      
      try {
        const res = await fetch(`/api/proxy/history`, {
          method: 'DELETE',
        });
        if (res.ok) {
          showMessage('Watch history cleared successfully!');
        } else {
          const data = await res.json();
          throw new Error(data.detail || 'Failed to clear history');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        clearHistoryBtn.disabled = false;
        clearHistoryBtn.textContent = 'Clear History';
      }
    };
  }

  const clearRatingsBtn = document.getElementById('clear-ratings-btn') as HTMLButtonElement | null;
  if (clearRatingsBtn) {
    clearRatingsBtn.onclick = async () => {
      if (!confirm('Are you sure you want to clear all your ratings? This cannot be undone.')) return;
      clearRatingsBtn.disabled = true;
      clearRatingsBtn.textContent = 'Clearing...';
      try {
        const res = await fetch(`/api/proxy/ratings/all`, {
          method: 'DELETE',
        });
        if (res.ok) {
          showMessage('Ratings cleared successfully!');
        } else {
          const data = await res.json();
          throw new Error(data.detail || 'Failed to clear ratings');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        clearRatingsBtn.disabled = false;
        clearRatingsBtn.textContent = 'Clear Ratings';
      }
    };
  }

  const clearCollectionBtn = document.getElementById('clear-collection-btn') as HTMLButtonElement | null;
  if (clearCollectionBtn) {
    clearCollectionBtn.onclick = async () => {
      if (!confirm('Are you sure you want to clear your entire collection? This cannot be undone.')) return;
      clearCollectionBtn.disabled = true;
      clearCollectionBtn.textContent = 'Clearing...';
      try {
        const res = await fetch(`/api/proxy/media/collect/all`, {
          method: 'DELETE',
        });
        if (res.ok) {
          showMessage('Collection cleared successfully!');
        } else {
          const data = await res.json();
          throw new Error(data.detail || 'Failed to clear collection');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
      } finally {
        clearCollectionBtn.disabled = false;
        clearCollectionBtn.textContent = 'Clear Collection';
      }
    };
  }

  if (deleteBtn && modal && cancelBtn && confirmBtn) {
    deleteBtn.onclick = () => {
      modal.classList.remove('hidden');
      modal.classList.add('flex');
    };

    cancelBtn.onclick = () => {
      modal.classList.add('hidden');
      modal.classList.remove('flex');
    };

    confirmBtn.onclick = async () => {
      confirmBtn.disabled = true;
      confirmBtn.textContent = 'Deleting...';
      try {
        const res = await fetch(`/api/proxy/auth/me`, {
          method: 'DELETE',
        });
        if (res.ok) {
          window.location.href = '/logout';
        } else {
          const data = await res.json();
          throw new Error(data.detail || 'Failed to delete account');
        }
      } catch (e: any) {
        showMessage(e.message, 'error');
        modal.classList.add('hidden');
        modal.classList.remove('flex');
        confirmBtn.disabled = false;
        confirmBtn.textContent = 'Yes, delete';
      }
    };
  }
}
