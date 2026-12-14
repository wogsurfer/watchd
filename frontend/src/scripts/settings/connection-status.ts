// Radarr/Sonarr connection checks, library and tag pickers, MDBList preferences.

import { esc } from './util';

export function setConnStatus(id: string, state: string) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.remove('hidden');
  if (state === 'checking') {
    el.textContent = 'Checking…';
    el.className = 'text-xs font-normal px-1.5 py-0.5 rounded bg-zinc-700 text-zinc-400';
  } else if (state === 'connected') {
    el.textContent = '● Connected';
    el.className = 'text-xs font-normal px-1.5 py-0.5 rounded bg-green-500/15 text-green-400';
  } else if (state === 'disconnected') {
    el.textContent = '● Disconnected';
    el.className = 'text-xs font-normal px-1.5 py-0.5 rounded bg-red-500/15 text-red-400';
  }
}

export function populateSelect(selectId: string, options: any[], currentValue: string | null | undefined) {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  sel.innerHTML = '<option value="">-- Select --</option>' + options.map(o => {
    const val = String(o.value ?? o.path ?? o.id ?? '');
    const label = o.label ?? o.name ?? o.path ?? val;
    const selected = val === String(currentValue ?? '') ? 'selected' : '';
    return `<option value="${esc(val)}" ${selected}>${esc(label)}</option>`;
  }).join('');
}

export async function checkConnections() {
  const traktConnected = !!document.getElementById('trakt-disconnect-btn');
  const simklConnected = !!document.getElementById('simkl-disconnect-btn');
  const mdblistConfigured = !!(document.getElementById('mdblist_api_key') as HTMLInputElement | null)?.value;
  const radarrConfigured = !!(document.getElementById('radarr_url') as HTMLInputElement | null)?.value;
  const sonarrConfigured = !!(document.getElementById('sonarr_url') as HTMLInputElement | null)?.value;
  const mediaServerIds = Array.from(document.querySelectorAll<HTMLElement>('[data-connection-id]'))
    .map(el => el.getAttribute('data-connection-id'))
    .filter(Boolean) as string[];
  if (!radarrConfigured && !sonarrConfigured && !traktConnected && !simklConnected && !mdblistConfigured && mediaServerIds.length === 0) return;

  if (radarrConfigured) setConnStatus('radarr-conn-status', 'checking');
  if (sonarrConfigured) setConnStatus('sonarr-conn-status', 'checking');
  if (traktConnected) setConnStatus('trakt-conn-status', 'checking');
  if (simklConnected) setConnStatus('simkl-conn-status', 'checking');
  if (mdblistConfigured) setConnStatus('mdblist-conn-status', 'checking');
  for (const id of mediaServerIds) setConnStatus(`conn-status-${id}`, 'checking');

  try {
    const res = await fetch('/api/proxy/auth/connection-status');
    if (!res.ok) return;
    const data = await res.json();

    if (data.radarr?.configured) {
      setConnStatus('radarr-conn-status', data.radarr.connected ? 'connected' : 'disconnected');
      if (data.radarr.connected) {
        const currentFolder = (document.getElementById('radarr_root_folder') as HTMLSelectElement | null)?.value;
        const currentProfile = (document.getElementById('radarr_quality_profile') as HTMLSelectElement | null)?.value;
        populateSelect('radarr_root_folder', (data.radarr.root_folders ?? []).map((f: any) => ({
          value: f.path,
          label: `${f.path} (${(f.freeSpace / 1024 ** 3).toFixed(1)} GB free)`
        })), currentFolder);
        populateSelect('radarr_quality_profile', data.radarr.quality_profiles ?? [], currentProfile);
        const tagContainer = document.getElementById('radarr_tags_list');
        const selectedTags = Array.from(tagContainer?.querySelectorAll<HTMLInputElement>('input[name="radarr_tags"]') ?? []).map(i => parseInt(i.value));
        renderTags('radarr_tags_list', data.radarr.tags, selectedTags, 'radarr');
      }
    }
    if (data.sonarr?.configured) {
      setConnStatus('sonarr-conn-status', data.sonarr.connected ? 'connected' : 'disconnected');
      if (data.sonarr.connected) {
        const currentFolder = (document.getElementById('sonarr_root_folder') as HTMLSelectElement | null)?.value;
        const currentProfile = (document.getElementById('sonarr_quality_profile') as HTMLSelectElement | null)?.value;
        populateSelect('sonarr_root_folder', (data.sonarr.root_folders ?? []).map((f: any) => ({
          value: f.path,
          label: `${f.path} (${(f.freeSpace / 1024 ** 3).toFixed(1)} GB free)`
        })), currentFolder);
        populateSelect('sonarr_quality_profile', data.sonarr.quality_profiles ?? [], currentProfile);
        const tagContainer = document.getElementById('sonarr_tags_list');
        const selectedTags = Array.from(tagContainer?.querySelectorAll<HTMLInputElement>('input[name="sonarr_tags"]') ?? []).map(i => parseInt(i.value));
        renderTags('sonarr_tags_list', data.sonarr.tags, selectedTags, 'sonarr');
      }
    }
    if (data.trakt?.configured) {
      setConnStatus('trakt-conn-status', data.trakt.connected ? 'connected' : 'disconnected');
    }
    if (data.simkl?.configured) {
      setConnStatus('simkl-conn-status', data.simkl.connected ? 'connected' : 'disconnected');
    }
    if (data.mdblist?.configured) {
      setConnStatus('mdblist-conn-status', data.mdblist.connected ? 'connected' : 'disconnected');
    }
    for (const cs of (data.connections ?? [])) {
      setConnStatus(`conn-status-${cs.id}`, cs.connected ? 'connected' : 'disconnected');
      if (cs.token) {
        const card = document.querySelector(`[data-connection-id="${cs.id}"]`);
        const tokenInput = card?.querySelector('.conn-token-input') as HTMLInputElement | null;
        if (tokenInput) tokenInput.value = cs.token;
      }
      if (cs.profiles?.length) {
        const card = document.querySelector(`[data-connection-id="${cs.id}"]`);
        const profileSelect = card?.querySelector('.conn-user-id-input') as HTMLSelectElement | null;
        if (profileSelect) {
          const selectedProfile = profileSelect.value;
          profileSelect.innerHTML = cs.profiles.map((profile: any) =>
            `<option value="${esc(String(profile.profile_index))}">${esc(profile.name || `Profile ${profile.profile_index}`)} (#${esc(String(profile.profile_index))})</option>`
          ).join('');
          if ([...profileSelect.options].some(option => option.value === selectedProfile)) {
            profileSelect.value = selectedProfile;
          }
        }
      }
      if (cs.connected) loadLibraries(String(cs.id));
    }
  } catch {
    // Non-fatal — status badges stay hidden
  }
}

export async function loadLibraries(connId: string) {
  const card = document.querySelector(`[data-connection-id="${connId}"]`);
  const picker = card?.querySelector('.conn-library-picker');
  const connType = picker?.getAttribute('data-conn-type') ?? '';
  const listEl = card?.querySelector('.conn-libraries-list') as HTMLElement | null;
  if (!listEl) return;
  listEl.textContent = 'Loading…';
  listEl.classList.add('italic', 'text-zinc-500');
  try {
    const res = await fetch(`/api/proxy/sync/connection/${connId}/libraries`);
    if (res.ok) {
      const data = await res.json();
      const idKey = connType === 'plex' ? 'key' : 'id';
      listEl.classList.remove('italic', 'text-zinc-500');
      if (!data.libraries?.length) {
        listEl.innerHTML = '<span class="not-italic text-zinc-500 text-sm">No supported libraries found.</span>';
        return;
      }
      listEl.innerHTML = data.libraries.map((lib: any) => `
        <label class="flex items-center gap-2 cursor-pointer group px-2 py-1.5 rounded-lg border border-transparent hover:bg-zinc-800/50 transition-colors">
          <input type="checkbox" class="library-checkbox w-4 h-4 rounded accent-blue-500 cursor-pointer" data-id="${esc(String(lib[idKey]))}" ${lib.selected ? 'checked' : ''} />
          <span class="text-zinc-300 group-hover:text-zinc-100 transition-colors not-italic">
            ${esc(lib.name)}
            <span class="text-zinc-400 text-xs ml-1">${lib.type === 'movies' || lib.type === 'movie' ? 'Movies' : 'Shows'}</span>
          </span>
        </label>
      `).join('');
      listEl.querySelectorAll('label').forEach(label => {
        const cb = label.querySelector('input') as HTMLInputElement;
        const updateStyle = () => {
          label.classList.toggle('bg-blue-500/10', cb.checked);
          label.classList.toggle('border-blue-500/30', cb.checked);
          label.classList.toggle('hover:bg-zinc-800/50', !cb.checked);
          label.classList.toggle('border-transparent', !cb.checked);
        };
        cb.addEventListener('change', updateStyle);
        updateStyle();
      });
    } else {
      listEl.classList.remove('italic');
      listEl.textContent = 'Could not load libraries.';
    }
  } catch {
    listEl.classList.remove('italic');
    listEl.textContent = 'Could not reach server.';
  }
}

export function renderTags(containerId: string, tags: any[], selectedIds: number[], prefix: string) {
  const container = document.getElementById(containerId);
  if (!container) return;
  
  if (!tags || tags.length === 0) {
    container.innerHTML = '<span class="text-xs text-zinc-500 italic px-2 py-1">No tags found</span>';
    return;
  }

  container.innerHTML = tags.map(tag => {
    const isSelected = selectedIds.includes(tag.id);
    return `
      <label class="group relative flex items-center gap-1.5 px-2 py-1 bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded-md cursor-pointer transition-colors ${isSelected ? 'ring-1 ring-blue-500 border-blue-500/50 bg-blue-500/10' : ''}">
        <input type="checkbox" name="${prefix}_tags" value="${esc(String(tag.id))}" ${isSelected ? 'checked' : ''} class="hidden tag-checkbox" />
        <span class="text-xs font-medium text-zinc-300 group-hover:text-zinc-100">${esc(tag.label)}</span>
      </label>
    `;
  }).join('');

  // Add click listeners to update styling
  container.querySelectorAll('label').forEach(label => {
    const cb = label.querySelector('input')!;
    cb.addEventListener('change', () => {
      if (cb.checked) {
        label.classList.add('ring-1', 'ring-blue-500', 'border-blue-500/50', 'bg-blue-500/10');
      } else {
        label.classList.remove('ring-1', 'ring-blue-500', 'border-blue-500/50', 'bg-blue-500/10');
      }
    });
  });
}

export async function persistMdblistPreferences(keys: string[]) {
  const preferences = Object.fromEntries(keys.map(key => {
    const input = document.querySelector<HTMLInputElement>(`input[name="${key}"]`);
    return [key, input?.checked ?? false];
  }));
  const res = await fetch('/api/proxy/auth/settings', {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(preferences),
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.detail || 'Failed to save MDBList options');
  }
}
