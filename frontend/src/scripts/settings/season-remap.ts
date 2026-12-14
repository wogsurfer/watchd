// The season remap modal.

import { loadSyncWarnings } from './sync-warnings';
import { escapeHtml } from './util';

// ── Season remap modal ────────────────────────────────────────────────────

export function setupSeasonRemap() {
  const modal = document.getElementById('season-remap-modal') as HTMLElement;
  if (!modal) return;

  let srcTmdbId = 0;
  let srcSeason = 0;
  let targetTmdbId = 0;
  let targetTvdbId = 0;
  let targetSeasonNumber = 0;
  let modalMode: 'remap' | 'match' | 'match-movie' = 'remap';
  let matchSeriesName = '';
  let matchMovieTitle = '';

  const closeModal = () => {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    (document.getElementById('remap-search-input') as HTMLInputElement).value = '';
    (document.getElementById('remap-tvdb-input') as HTMLInputElement).value = '';
    (document.getElementById('remap-search-results') as HTMLElement).innerHTML = '';
    (document.getElementById('remap-tvdb-results') as HTMLElement).innerHTML = '';
    (document.getElementById('remap-seasons-list') as HTMLElement).innerHTML = '';
    (document.getElementById('remap-selected-area') as HTMLElement).classList.add('hidden');
    (document.getElementById('match-tab-bar') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-save') as HTMLButtonElement).disabled = true;
    (document.getElementById('remap-error') as HTMLElement).classList.add('hidden');
    targetTmdbId = 0;
    targetTvdbId = 0;
    targetSeasonNumber = 0;
    modalMode = 'remap';
    matchSeriesName = '';
    matchMovieTitle = '';
  };

  const setMatchTab = (tab: 'tvdb' | 'tmdb') => {
    const tvdbBtn = document.getElementById('match-tab-tvdb') as HTMLElement;
    const tmdbBtn = document.getElementById('match-tab-tmdb') as HTMLElement;
    const tvdbSection = document.getElementById('remap-tvdb-section') as HTMLElement;
    const tmdbSection = document.getElementById('remap-tmdb-section') as HTMLElement;
    const selectedArea = document.getElementById('remap-selected-area') as HTMLElement;
    const saveBtn = document.getElementById('remap-save') as HTMLButtonElement;
    // Reset selection
    selectedArea.classList.add('hidden');
    saveBtn.disabled = true;
    targetTmdbId = 0;
    targetTvdbId = 0;
    if (tab === 'tvdb') {
      tvdbBtn.className = 'flex-1 px-3 py-1.5 text-sm font-medium rounded-lg transition-colors cursor-pointer bg-zinc-800 text-zinc-100';
      tmdbBtn.className = 'flex-1 px-3 py-1.5 text-sm font-medium rounded-lg transition-colors cursor-pointer text-zinc-400 hover:text-zinc-200';
      tvdbSection.classList.remove('hidden');
      tmdbSection.classList.add('hidden');
      (document.getElementById('remap-tvdb-results') as HTMLElement).innerHTML = '';
      const tvdbInput = document.getElementById('remap-tvdb-input') as HTMLInputElement;
      tvdbInput.focus();
      if (tvdbInput.value.trim()) doTvdbSearch();
    } else {
      tmdbBtn.className = 'flex-1 px-3 py-1.5 text-sm font-medium rounded-lg transition-colors cursor-pointer bg-zinc-800 text-zinc-100';
      tvdbBtn.className = 'flex-1 px-3 py-1.5 text-sm font-medium rounded-lg transition-colors cursor-pointer text-zinc-400 hover:text-zinc-200';
      tmdbSection.classList.remove('hidden');
      tvdbSection.classList.add('hidden');
      (document.getElementById('remap-search-results') as HTMLElement).innerHTML = '';
      const tmdbInput = document.getElementById('remap-search-input') as HTMLInputElement;
      tmdbInput.focus();
      if (tmdbInput.value.trim()) doSearch();
    }
  };

  document.getElementById('match-tab-tvdb')?.addEventListener('click', () => setMatchTab('tvdb'));
  document.getElementById('match-tab-tmdb')?.addEventListener('click', () => setMatchTab('tmdb'));

  document.getElementById('remap-close')?.addEventListener('click', closeModal);
  document.getElementById('remap-cancel')?.addEventListener('click', closeModal);
  modal.addEventListener('click', (e) => { if (e.target === modal) closeModal(); });

  document.getElementById('remap-clear-selection')?.addEventListener('click', () => {
    (document.getElementById('remap-selected-area') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-seasons-list') as HTMLElement).innerHTML = '';
    (document.getElementById('remap-save') as HTMLButtonElement).disabled = true;
    targetTmdbId = 0;
    targetTvdbId = 0;
    targetSeasonNumber = 0;
  });

  const searchInput = document.getElementById('remap-search-input') as HTMLInputElement;
  const searchBtn = document.getElementById('remap-search-btn') as HTMLButtonElement;

  const renderSearchResult = (r: any, resultsEl: HTMLElement) => {
    resultsEl.innerHTML = '';
    const year = String(r.first_air_date ?? r.release_date ?? '').slice(0, 4);
    resultsEl.innerHTML = `
      <button type="button" class="remap-result w-full flex items-center gap-3 px-3 py-2 rounded-lg hover:bg-zinc-800 transition-colors cursor-pointer text-left"
        data-tmdb="${r.tmdb_id}" data-title="${escapeHtml(r.title ?? '')}" data-year="${escapeHtml(year)}" data-poster="${escapeHtml(r.poster_path ?? '')}">
        <img src="${escapeHtml(r.poster_path ?? '')}" alt="" class="w-8 h-11 object-cover rounded bg-zinc-700 shrink-0" onerror="this.style.display='none'" />
        <div class="flex-1 min-w-0">
          <p class="text-sm text-zinc-100 truncate">${escapeHtml(r.title ?? '')}</p>
          <p class="text-xs text-zinc-500">${escapeHtml(year)}</p>
        </div>
      </button>`;
    resultsEl.querySelectorAll('.remap-result').forEach(btn => wireResultClick(btn as HTMLElement));
  };

  const wireResultClick = (btn: HTMLElement) => {
    btn.addEventListener('click', async () => {
      const tmdbId = parseInt(btn.dataset.tmdb ?? '0');
      const tvdbId = parseInt(btn.dataset.tvdb ?? '0');
      if (tvdbId) {
        targetTvdbId = tvdbId;
        targetTmdbId = 0;
      } else {
        targetTmdbId = tmdbId;
        targetTvdbId = 0;
      }
      targetSeasonNumber = 0;
      (document.getElementById('remap-selected-poster') as HTMLImageElement).src = btn.dataset.poster ?? '';
      (document.getElementById('remap-selected-title') as HTMLElement).textContent = btn.dataset.title ?? '';
      (document.getElementById('remap-selected-year') as HTMLElement).textContent = btn.dataset.year ?? '';
      (document.getElementById('remap-selected-area') as HTMLElement).classList.remove('hidden');
      (document.getElementById('remap-search-results') as HTMLElement).innerHTML = '';
      (document.getElementById('remap-tvdb-results') as HTMLElement).innerHTML = '';
      searchInput.value = '';

      const saveBtn = document.getElementById('remap-save') as HTMLButtonElement;
      const seasonsArea = document.getElementById('remap-seasons-area') as HTMLElement;

      if (modalMode === 'match' || modalMode === 'match-movie') {
        // No season selection needed for show/movie matching — enable save immediately
        seasonsArea.classList.add('hidden');
        saveBtn.disabled = false;
        return;
      }

      // Remap mode: fetch and render season list
      saveBtn.disabled = true;
      seasonsArea.classList.remove('hidden');
      const seasonsList = document.getElementById('remap-seasons-list') as HTMLElement;
      const seasonsLoading = document.getElementById('remap-seasons-loading') as HTMLElement;
      seasonsList.innerHTML = '';
      seasonsLoading.classList.remove('hidden');
      try {
        const showRes = await fetch(`/api/proxy/shows/${tmdbId}`);
        const showData = showRes.ok ? await showRes.json() : null;
        const seasons: any[] = (showData?.seasons_meta ?? []).filter((s: any) => s.season_number > 0);
        seasonsLoading.classList.add('hidden');
        if (!seasons.length) {
          seasonsList.innerHTML = '<p class="text-xs text-zinc-500 py-1">No seasons found.</p>';
          return;
        }
        seasons.forEach((s: any) => {
          const seasonBtn = document.createElement('button');
          seasonBtn.type = 'button';
          seasonBtn.className = 'remap-season-pick w-full flex items-center gap-3 px-3 py-2 rounded-lg border border-transparent hover:border-blue-600/50 hover:bg-blue-600/10 transition-colors cursor-pointer text-left';
          seasonBtn.dataset.season = String(s.season_number);
          seasonBtn.innerHTML = `
            <img src="${escapeHtml(s.poster_path ?? '')}" alt="" class="w-8 h-11 object-cover rounded bg-zinc-700 shrink-0" onerror="this.style.display='none'" />
            <div class="flex-1 min-w-0">
              <p class="text-sm text-zinc-100">${escapeHtml(s.name ?? `Season ${s.season_number}`)}</p>
              <p class="text-xs text-zinc-500">Season ${s.season_number}${s.episode_count ? ` · ${s.episode_count} eps` : ''}</p>
            </div>`;
          seasonBtn.addEventListener('click', () => {
            targetSeasonNumber = s.season_number;
            seasonsList.querySelectorAll('.remap-season-pick').forEach(b => {
              b.classList.remove('border-blue-600/50', 'bg-blue-600/10');
              b.classList.add('border-transparent');
            });
            seasonBtn.classList.add('border-blue-600/50', 'bg-blue-600/10');
            seasonBtn.classList.remove('border-transparent');
            saveBtn.disabled = false;
          });
          seasonsList.appendChild(seasonBtn);
        });
      } catch (_) {
        seasonsLoading.classList.add('hidden');
        seasonsList.innerHTML = '<p class="text-xs text-red-400 py-1">Could not load seasons.</p>';
      }
    });
  };

  const doSearch = async () => {
    const q = searchInput.value.trim();
    if (!q) return;
    const resultsEl = document.getElementById('remap-search-results') as HTMLElement;
    resultsEl.innerHTML = '<p class="text-xs text-zinc-500 py-2">Searching…</p>';
    try {
      const searchType = modalMode === 'match-movie' ? 'movie' : 'series';
      const res = await fetch(`/api/proxy/media/search?q=${encodeURIComponent(q)}&type=${searchType}`);
      if (!res.ok) throw new Error('Search failed');
      const data = await res.json();
      const results: any[] = data.results?.slice(0, 8) ?? [];
      if (!results.length) {
        resultsEl.innerHTML = '<p class="text-xs text-zinc-500 py-2">No results.</p>';
        return;
      }
      resultsEl.innerHTML = results.map((r: any) => {
        const year = escapeHtml(String(r.release_date ?? r.first_air_date ?? '').slice(0, 4));
        return `
        <button type="button" class="remap-result w-full flex items-center gap-3 px-3 py-2 rounded-lg hover:bg-zinc-800 transition-colors cursor-pointer text-left"
          data-tmdb="${r.tmdb_id}" data-title="${escapeHtml(r.title ?? '')}" data-year="${year}" data-poster="${escapeHtml(r.poster_path ?? '')}">
          <img src="${escapeHtml(r.poster_path ?? '')}" alt="" class="w-8 h-11 object-cover rounded bg-zinc-700 shrink-0" onerror="this.style.display='none'" />
          <div class="flex-1 min-w-0">
            <p class="text-sm text-zinc-100 truncate">${escapeHtml(r.title ?? '')}</p>
            <p class="text-xs text-zinc-500">${year}</p>
          </div>
        </button>`;
      }).join('');
      resultsEl.querySelectorAll('.remap-result').forEach(btn => wireResultClick(btn as HTMLElement));
    } catch (_) {
      resultsEl.innerHTML = '<p class="text-xs text-red-400 py-2">Search failed.</p>';
    }
  };

  const doTvdbSearch = async () => {
    const q = (document.getElementById('remap-tvdb-input') as HTMLInputElement).value.trim();
    if (!q) return;
    const resultsEl = document.getElementById('remap-tvdb-results') as HTMLElement;
    resultsEl.innerHTML = '<p class="text-xs text-zinc-500 py-2">Searching…</p>';
    try {
      const res = await fetch(`/api/proxy/media/search-tvdb?q=${encodeURIComponent(q)}`);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        const detail: string = err.detail ?? 'Search failed';
        if (detail.toLowerCase().includes('api key')) {
          resultsEl.innerHTML = `<div class="py-2 space-y-1">
            <p class="text-xs text-amber-400">A TVDB API key is required to search. Set one in <a href="/settings" class="underline hover:text-amber-300">Settings</a> or ask your admin to configure a global key.</p>
          </div>`;
        } else {
          resultsEl.innerHTML = `<p class="text-xs text-red-400 py-2">${escapeHtml(detail)}</p>`;
        }
        return;
      }
      const results: any[] = await res.json();
      if (!results.length) {
        resultsEl.innerHTML = '<p class="text-xs text-zinc-500 py-2">No results found on TVDB.</p>';
        return;
      }
      resultsEl.innerHTML = results.slice(0, 8).map((r: any) => `
        <button type="button" class="remap-result w-full flex items-center gap-3 px-3 py-2 rounded-lg hover:bg-zinc-800 transition-colors cursor-pointer text-left"
          data-tvdb="${r.tvdb_id}" data-title="${escapeHtml(r.title ?? '')}" data-year="${escapeHtml(String(r.year ?? ''))}" data-poster="${escapeHtml(r.image_url ?? '')}">
          <img src="${escapeHtml(r.image_url ?? '')}" alt="" class="w-8 h-11 object-cover rounded bg-zinc-700 shrink-0" onerror="this.style.display='none'" />
          <div class="flex-1 min-w-0">
            <p class="text-sm text-zinc-100 truncate">${escapeHtml(r.title ?? '')}</p>
            <p class="text-xs text-zinc-500">${escapeHtml(String(r.year ?? ''))}${r.network ? ` · ${escapeHtml(r.network)}` : ''}</p>
          </div>
        </button>`).join('');
      resultsEl.querySelectorAll('.remap-result').forEach(btn => wireResultClick(btn as HTMLElement));
    } catch (e: any) {
      resultsEl.innerHTML = `<p class="text-xs text-red-400 py-2">Search failed: ${escapeHtml(e.message ?? '')}</p>`;
    }
  };

  searchBtn.addEventListener('click', doSearch);
  searchInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
  document.getElementById('remap-tvdb-search-btn')?.addEventListener('click', doTvdbSearch);
  (document.getElementById('remap-tvdb-input') as HTMLInputElement)?.addEventListener('keydown', (e) => { if (e.key === 'Enter') doTvdbSearch(); });

  document.getElementById('remap-save')?.addEventListener('click', async () => {
    const saveBtn = document.getElementById('remap-save') as HTMLButtonElement;
    const errEl = document.getElementById('remap-error') as HTMLElement;
    errEl.classList.add('hidden');
    saveBtn.disabled = true;

    if (modalMode === 'match') {
      if (!targetTvdbId && !targetTmdbId) return;
      saveBtn.textContent = 'Matching…';
      try {
        const body: any = { show_title: matchSeriesName };
        if (targetTvdbId) body.tvdb_id = targetTvdbId;
        else body.tmdb_id = targetTmdbId;
        const res = await fetch('/api/proxy/sync/match-unmatched-show', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!res.ok) throw new Error(await res.text());
        closeModal();
        loadSyncWarnings();
      } catch (e: any) {
        errEl.textContent = `Error: ${e.message ?? 'Unknown error'}`;
        errEl.classList.remove('hidden');
        saveBtn.disabled = false;
        saveBtn.textContent = 'Match & Apply';
      }
      return;
    }

    if (modalMode === 'match-movie') {
      if (!targetTmdbId) return;
      saveBtn.textContent = 'Matching…';
      try {
        const res = await fetch('/api/proxy/sync/match-unmatched-movie', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ movie_title: matchMovieTitle, tmdb_id: targetTmdbId }),
        });
        if (!res.ok) throw new Error(await res.text());
        closeModal();
        loadSyncWarnings();
      } catch (e: any) {
        errEl.textContent = `Error: ${e.message ?? 'Unknown error'}`;
        errEl.classList.remove('hidden');
        saveBtn.disabled = false;
        saveBtn.textContent = 'Match & Apply';
      }
      return;
    }

    // Remap mode
    if (!targetTmdbId || !targetSeasonNumber) return;
    saveBtn.textContent = 'Saving…';
    try {
      const createRes = await fetch('/api/proxy/sync/season-overrides', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          source_show_tmdb_id: srcTmdbId,
          source_season_number: srcSeason,
          target_show_tmdb_id: targetTmdbId,
          target_season_number: targetSeasonNumber,
        }),
      });
      if (!createRes.ok) throw new Error(await createRes.text());
      const override = await createRes.json();

      saveBtn.textContent = 'Applying…';
      const applyRes = await fetch(`/api/proxy/sync/season-overrides/${override.id}/apply`, {
        method: 'POST',
      });
      if (!applyRes.ok) throw new Error(await applyRes.text());

      closeModal();
      loadSyncWarnings();
    } catch (e: any) {
      errEl.textContent = `Error: ${e.message ?? 'Unknown error'}`;
      errEl.classList.remove('hidden');
      saveBtn.disabled = false;
      saveBtn.textContent = 'Save & Apply';
    }
  });

  (window as any).openRemapModal = (tmdbId: number, season: number, title: string) => {
    modalMode = 'remap';
    srcTmdbId = tmdbId;
    srcSeason = season;
    (document.getElementById('remap-modal-title') as HTMLElement).textContent = 'Remap Season';
    (document.getElementById('remap-source-label') as HTMLElement).textContent = `"${title}" — Season ${season}`;
    (document.getElementById('remap-tmdb-label') as HTMLElement).textContent = 'Search for the correct TMDB show';
    (document.getElementById('remap-tmdb-section') as HTMLElement).classList.remove('hidden');
    (document.getElementById('remap-tvdb-section') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-seasons-area') as HTMLElement).classList.remove('hidden');
    (document.getElementById('remap-save') as HTMLButtonElement).textContent = 'Save & Apply';
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    searchInput.focus();
  };

  (window as any).openMatchModal = (seriesName: string) => {
    modalMode = 'match';
    matchSeriesName = seriesName;
    (document.getElementById('remap-modal-title') as HTMLElement).textContent = 'Match Show';
    (document.getElementById('remap-source-label') as HTMLElement).textContent = `"${seriesName}"`;
    (document.getElementById('remap-seasons-area') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-save') as HTMLButtonElement).textContent = 'Match & Apply';
    (document.getElementById('remap-tmdb-label') as HTMLElement).textContent = 'Search for the correct TMDB show';
    (document.getElementById('match-tab-bar') as HTMLElement).classList.remove('hidden');
    const tvdbInput = document.getElementById('remap-tvdb-input') as HTMLInputElement;
    tvdbInput.value = seriesName;
    (document.getElementById('remap-search-input') as HTMLInputElement).value = seriesName;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    // Default to TVDB tab and auto-search
    setMatchTab('tvdb');
    doTvdbSearch();
  };

  (window as any).openMatchMovieModal = (movieTitle: string) => {
    modalMode = 'match-movie';
    matchMovieTitle = movieTitle;
    (document.getElementById('remap-modal-title') as HTMLElement).textContent = 'Match Movie on TMDB';
    (document.getElementById('remap-source-label') as HTMLElement).textContent = `"${movieTitle}"`;
    (document.getElementById('remap-tmdb-label') as HTMLElement).textContent = 'Search for the correct TMDB movie';
    (document.getElementById('remap-tmdb-section') as HTMLElement).classList.remove('hidden');
    (document.getElementById('remap-tvdb-section') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-seasons-area') as HTMLElement).classList.add('hidden');
    (document.getElementById('remap-save') as HTMLButtonElement).textContent = 'Match & Apply';
    searchInput.value = movieTitle;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    searchInput.focus();
    // Auto-search immediately so results appear right away
    doSearch();
  };
}
