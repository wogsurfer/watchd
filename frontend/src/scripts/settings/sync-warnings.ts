// Last-synced times and sync warnings.

import { escapeHtml } from './util';

export async function loadLastSynced() {

  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();

    function parseUTC(dateStr: string): Date {
      return new Date(dateStr.endsWith('Z') || dateStr.includes('+') ? dateStr : dateStr + 'Z');
    }
    function timeAgo(dateStr: string): string {
      const diff = Math.floor((Date.now() - parseUTC(dateStr).getTime()) / 1000);
      if (diff < 60) return 'just now';
      if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
      if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
      return `${Math.floor(diff / 86400)}d ago`;
    }

    for (const source of ['jellyfin', 'emby', 'plex', 'nuvio'] as const) {
      const el = document.getElementById(`${source}-last-sync`);
      if (!el) continue;
      const job = jobs.find(j => j.source === source && (j.status === 'completed' || j.status === 'failed'));
      if (!job) continue;
      const label = job.status === 'failed' ? `failed ${timeAgo(job.updated_at)}` : `synced ${timeAgo(job.updated_at)}`;
      el.textContent = label;
      el.classList.remove('hidden');
    }
  } catch {
    // non-fatal
  }
}

export async function loadSyncWarnings() {

  try {
    // Remember which warning detail panes are currently open so we can restore them after rebuild
    const expandedDetails = new Set<string>();
    document.querySelectorAll('[id^="conn-warnings-details-"]').forEach(el => {
      if (!el.classList.contains('hidden')) expandedDetails.add(el.id);
    });

    const [statusRes, overridesRes, matchedRes] = await Promise.all([
      fetch('/api/proxy/sync/status'),
      fetch('/api/proxy/sync/season-overrides'),
      fetch('/api/proxy/sync/matched-shows'),
    ]);
    if (!statusRes.ok) return;
    const jobs: any[] = await statusRes.json();
    const overrides: any[] = overridesRes.ok ? await overridesRes.json() : [];
    const matchedShows: any[] = matchedRes.ok ? await matchedRes.json() : [];

    // Build a lookup: lowercase show_title → matched show info
    // Used to overlay matched state onto SyncJob warnings that lack matched:true stamps
    const matchedShowMap = new Map<string, any>();
    for (const m of matchedShows) {
      if (m.show_title) matchedShowMap.set(m.show_title.toLowerCase(), m);
    }

    const overrideMap = new Map<string, any>();
    for (const o of overrides) {
      overrideMap.set(`${o.source_show_tmdb_id}:${o.source_season_number}`, o);
    }

    // Find all connection warning containers on the page
    const containers = document.querySelectorAll<HTMLElement>('[id^="conn-warnings-"]');
    containers.forEach(container => {
      const connId = container.id.replace('conn-warnings-', '');
      const job = jobs.find(j => String(j.connection_id) === connId && j.status === 'completed' && j.warnings?.length > 0);
      if (!job) { container.classList.add('hidden'); container.innerHTML = ''; return; }

      const warnings: any[] = job.warnings;
      const _updatedAt = job.updated_at.endsWith('Z') || job.updated_at.includes('+') ? job.updated_at : job.updated_at + 'Z';
      const date = new Date(_updatedAt).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short', hourCycle: 'h23' });
      const detailsId = `conn-warnings-details-${connId}`;

      const enrichmentWarnings = warnings.filter((w: any) => w.tmdb_id !== undefined && w.season !== undefined);
      const unmatchedWarnings = warnings.filter((w: any) => w.title !== undefined);

      const renderEnrichment = enrichmentWarnings.length > 0 ? `
        <div class="space-y-1">
          <p class="text-xs text-zinc-500 mb-2">These seasons weren't found on TMDB — the show may be split into separate series there. Use "Remap" to point each season to the correct TMDB show.</p>
          ${enrichmentWarnings.map((w: any) => {
            const key = `${w.tmdb_id}:${w.season}`;
            const existing = overrideMap.get(key);
            const remapAttr = `data-src-tmdb="${w.tmdb_id}" data-src-season="${w.season}" data-src-title="${escapeHtml(w.show)}"`;
            return `
            <div class="flex items-center gap-3 py-1.5 border-b border-zinc-800/60 last:border-0">
              <div class="flex-1 min-w-0">
                <span class="text-sm text-zinc-200 font-medium">${escapeHtml(w.show)}</span>
                <span class="ml-2 text-xs text-zinc-500">Season ${w.season}</span>
                ${existing ? `<span class="ml-2 text-xs text-green-500">→ remapped</span>` : ''}
              </div>
              <span class="text-xs text-zinc-600 shrink-0 mr-2">${w.affected_episodes} ep${w.affected_episodes !== 1 ? 's' : ''}</span>
              <button type="button" class="remap-season-btn text-xs px-2.5 py-1 rounded-lg border cursor-pointer transition-colors shrink-0 ${existing ? 'border-green-700/50 text-green-400 hover:bg-green-900/20' : 'bg-amber-500/15 border-amber-500/40 text-amber-500 hover:bg-amber-500/25 hover:border-amber-500/60'}" ${remapAttr}>
                ${existing ? 'Edit remap' : 'Remap'}
              </button>
            </div>`;
          }).join('')}
        </div>
      ` : '';

      // Group episode warnings by series_name to avoid N identical rows for the same show.
      // Series-level warnings for the same show are merged in (to carry their GUIDs) rather
      // than rendered as a separate row. Matched state is read directly from warning entries,
      // with a fallback to matchedShowMap for warnings created before auto-stamping existed.
      type GroupEntry = {count: number, reason: string, plex_guids: string[], matched: boolean, matched_tvdb_id?: number, matched_show_id?: number, matched_show_title?: string};
      const groupedEpisodeWarnings: Map<string, GroupEntry> = new Map();
      const standaloneUnmatched: any[] = [];
      for (const w of unmatchedWarnings) {
        if (w.media_type === 'episode' && w.series_name) {
          // Always overlay DB state — it reflects the current show linkage regardless of stamp age
          const dbMatch = matchedShowMap.get((w.series_name ?? '').toLowerCase());
          const isMatched = !!w.matched || !!dbMatch;
          const existing = groupedEpisodeWarnings.get(w.series_name);
          if (existing) {
            existing.count++;
            if (isMatched) {
              existing.matched = true;
              // Prefer tvdb_id: DB > stamp (stamps from old `already_linked` runs may have null tvdb_id)
              existing.matched_tvdb_id = dbMatch?.tvdb_id ?? w.matched_tvdb_id ?? existing.matched_tvdb_id;
              existing.matched_show_id = dbMatch?.show_id ?? w.matched_show_id ?? existing.matched_show_id;
              existing.matched_show_title = dbMatch?.show_title_matched ?? w.matched_show_title ?? existing.matched_show_title;
            }
          } else {
            groupedEpisodeWarnings.set(w.series_name, {
              count: 1,
              reason: w.reason ?? 'unknown reason',
              plex_guids: w.plex_guids ?? [],
              matched: isMatched,
              matched_tvdb_id: dbMatch?.tvdb_id ?? w.matched_tvdb_id,
              matched_show_id: dbMatch?.show_id ?? w.matched_show_id,
              matched_show_title: dbMatch?.show_title_matched ?? w.matched_show_title,
            });
          }
        } else {
          standaloneUnmatched.push(w);
        }
      }

      // Merge series-level standalone warnings into grouped episode entries where the title
      // matches, absorbing their GUIDs. Suppress the standalone row to avoid duplication.
      // Also apply matchedShowMap overlay to standalone series-level warnings.
      const trueStandaloneUnmatched = standaloneUnmatched.filter((w: any) => {
        const grouped = groupedEpisodeWarnings.get(w.title);
        if (grouped) {
          if (w.plex_guids?.length && !grouped.plex_guids.length) {
            grouped.plex_guids = w.plex_guids;
          }
          return false; // suppress — already shown in grouped section
        }
        // Apply matchedShowMap overlay for series-type standalone warnings
        if (!w.matched && (w.media_type === 'series' || w.media_type === 'episode')) {
          const dbMatch = matchedShowMap.get((w.title ?? '').toLowerCase());
          if (dbMatch) {
            w.matched = true;
            w.matched_tvdb_id = dbMatch.tvdb_id;
            w.matched_show_id = dbMatch.show_id;
            w.matched_show_title = dbMatch.show_title_matched;
          }
        }
        return true;
      });

      const hasUnmatched = groupedEpisodeWarnings.size > 0 || trueStandaloneUnmatched.length > 0;
      const displayCount = enrichmentWarnings.length + groupedEpisodeWarnings.size + trueStandaloneUnmatched.length;
      const renderUnmatched = hasUnmatched ? `
        <div class="space-y-1 ${enrichmentWarnings.length > 0 ? 'mt-4 pt-4 border-t border-zinc-800/60' : ''}">
          <p class="text-xs text-zinc-500 mb-2">Items that couldn't be matched to TMDB:</p>
          ${[...groupedEpisodeWarnings.entries()].map(([seriesName, {count, reason, plex_guids, matched, matched_tvdb_id, matched_show_id, matched_show_title}]) => {
            const isMatched = matched;
            const matchedTitle = matched_show_title ?? '';
            const matchHref = matched_show_id ? `/show/${matched_show_id}` : '';
            return `
            <div class="flex items-center gap-3 py-1.5 border-b border-zinc-800/60 last:border-0">
              <div class="flex-1 min-w-0">
                <span class="text-sm text-zinc-200 font-medium">${escapeHtml(seriesName)}</span>
                <span class="ml-2 text-xs text-zinc-600">${count} episode${count !== 1 ? 's' : ''}</span>
                ${isMatched
                  ? `<span class="ml-2 text-xs text-green-500">→ matched${matchedTitle && matchedTitle.toLowerCase() !== seriesName.toLowerCase() ? ` as "${escapeHtml(matchedTitle)}"` : ''}</span>`
                  : `<p class="text-xs text-zinc-500 mt-0.5">${escapeHtml(reason)}</p>`
                }
                ${plex_guids.length ? `<p class="text-xs text-zinc-600 font-mono mt-0.5">${plex_guids.map((g: string) => escapeHtml(g)).join(' · ')}</p>` : ''}
              </div>
              <div class="flex items-center gap-1.5 shrink-0">
                ${isMatched && matchHref ? `<a href="${escapeHtml(matchHref)}" class="text-xs px-2.5 py-1 rounded-lg border border-green-700/40 text-green-400 hover:bg-green-900/20 transition-colors">View</a>` : ''}
                ${isMatched
                  ? `<button type="button" class="unmatch-show-btn text-xs px-2.5 py-1 rounded-lg border border-zinc-700 text-zinc-400 hover:bg-zinc-800 cursor-pointer transition-colors"
                      data-series-name="${escapeHtml(seriesName)}">Unmatch</button>`
                  : `<button type="button" class="match-show-btn text-xs px-2.5 py-1 rounded-lg border bg-amber-500/15 border-amber-500/40 text-amber-500 hover:bg-amber-500/25 hover:border-amber-500/60 cursor-pointer transition-colors"
                      data-series-name="${escapeHtml(seriesName)}">Match</button>`
                }
              </div>
            </div>`;
          }).join('')}
          ${trueStandaloneUnmatched.map((w: any) => {
            const wMatched = !!w.matched;
            const wMatchedTitle = w.matched_movie_title ?? w.matched_show_title ?? '';
            const wMatchHref = w.media_type === 'movie' && w.matched_tmdb_id
              ? `/movie/${w.matched_tmdb_id}`
              : (w.matched_show_id ? `/show/${w.matched_show_id}` : '');
            return `
            <div class="flex items-center gap-3 py-1.5 border-b border-zinc-800/60 last:border-0">
              <div class="flex-1 min-w-0">
                <span class="text-sm text-zinc-200 font-medium">${escapeHtml(w.title)}</span>
                ${w.media_type ? `<span class="ml-2 text-xs text-zinc-600">${escapeHtml(w.media_type)}</span>` : ''}
                ${wMatched
                  ? `<span class="ml-2 text-xs text-green-500">→ matched${wMatchedTitle && wMatchedTitle.toLowerCase() !== (w.title ?? '').toLowerCase() ? ` as "${escapeHtml(wMatchedTitle)}"` : ''}</span>`
                  : `<p class="text-xs text-zinc-500 mt-0.5">${escapeHtml(w.reason ?? 'unknown reason')}</p>`
                }
                ${w.plex_guids?.length ? `<p class="text-xs text-zinc-600 font-mono mt-0.5">${w.plex_guids.map((g: string) => escapeHtml(g)).join(' · ')}</p>` : ''}
              </div>
              <div class="flex items-center gap-1.5 shrink-0">
                ${wMatched && wMatchHref ? `<a href="${escapeHtml(wMatchHref)}" class="text-xs px-2.5 py-1 rounded-lg border border-green-700/40 text-green-400 hover:bg-green-900/20 transition-colors">View</a>` : ''}
                ${wMatched
                  ? `<button type="button" class="unmatch-show-btn text-xs px-2.5 py-1 rounded-lg border border-zinc-700 text-zinc-400 hover:bg-zinc-800 cursor-pointer transition-colors"
                      data-series-name="${escapeHtml(w.title)}" data-media-type="${escapeHtml(w.media_type ?? '')}">Unmatch</button>`
                  : `<button type="button" class="match-show-btn text-xs px-2.5 py-1 rounded-lg border bg-amber-500/15 border-amber-500/40 text-amber-500 hover:bg-amber-500/25 hover:border-amber-500/60 cursor-pointer transition-colors shrink-0"
                      data-series-name="${escapeHtml(w.title)}" data-media-type="${escapeHtml(w.media_type ?? '')}">Match</button>`
                }
              </div>
            </div>`;
          }).join('')}
        </div>
      ` : '';

      container.classList.remove('hidden');
      container.innerHTML = `
        <div class="rounded-xl border border-amber-500/20 bg-amber-500/5 overflow-hidden">
          <button
            type="button"
            class="w-full flex items-center justify-between px-4 py-3 text-left hover:bg-amber-500/10 transition-colors cursor-pointer"
            onclick="const d=document.getElementById('${detailsId}');const c=this.querySelector('.warn-chevron');d.classList.toggle('hidden');c.classList.toggle('rotate-180');"
          >
            <div class="flex items-center gap-2">
              <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-amber-400 shrink-0"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>
              <span class="text-xs font-semibold uppercase tracking-wider text-amber-400">${displayCount} item${displayCount > 1 ? 's' : ''} couldn't be fully synced</span>
              <span class="text-xs text-zinc-500">· ${escapeHtml(date)}</span>
            </div>
            <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="warn-chevron w-4 h-4 text-amber-500/60 transition-transform shrink-0">
              <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
            </svg>
          </button>
          <div id="${detailsId}" class="hidden border-t border-amber-500/15 px-4 py-3">
            ${renderEnrichment}
            ${renderUnmatched}
          </div>
        </div>
      `;

      // Restore expanded state if this pane was open before the rebuild
      if (expandedDetails.has(detailsId)) {
        document.getElementById(detailsId)?.classList.remove('hidden');
        container.querySelector('.warn-chevron')?.classList.add('rotate-180');
      }

      container.querySelectorAll('.remap-season-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          const el = btn as HTMLElement;
          (window as any).openRemapModal(
            parseInt(el.dataset.srcTmdb ?? '0'),
            parseInt(el.dataset.srcSeason ?? '0'),
            el.dataset.srcTitle ?? '',
          );
        });
      });

      container.querySelectorAll('.match-show-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          const el = btn as HTMLElement;
          const mediaType = el.dataset.mediaType ?? '';
          if (mediaType === 'movie') {
            (window as any).openMatchMovieModal(el.dataset.seriesName ?? '');
          } else {
            (window as any).openMatchModal(el.dataset.seriesName ?? '');
          }
        });
      });

      container.querySelectorAll('.unmatch-show-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const el = btn as HTMLButtonElement;
          const seriesName = el.dataset.seriesName ?? '';
          const mediaType = el.dataset.mediaType ?? '';
          if (!seriesName) return;
          el.disabled = true;
          el.textContent = 'Removing…';
          try {
            const isMovie = mediaType === 'movie';
            const res = await fetch(`/api/proxy/sync/${isMovie ? 'unmatch-movie' : 'unmatch-show'}`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(isMovie ? { movie_title: seriesName } : { show_title: seriesName }),
            });
            if (!res.ok) throw new Error(await res.text());
            loadSyncWarnings();
          } catch (e: any) {
            el.disabled = false;
            el.textContent = 'Unmatch';
            alert(`Failed to unmatch: ${e.message ?? 'Unknown error'}`);
          }
        });
      });
    });

    // Wire up static (SSR-rendered) season remap rows in the active remaps panel
    document.querySelectorAll<HTMLElement>('#season-remaps-list .remap-season-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        (window as any).openRemapModal(
          parseInt(btn.dataset.srcTmdb ?? '0'),
          parseInt(btn.dataset.srcSeason ?? '0'),
          btn.dataset.srcTitle ?? '',
        );
      });
    });
    document.querySelectorAll<HTMLButtonElement>('#season-remaps-list .delete-override-btn').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const overrideId = btn.dataset.overrideId;
        if (!overrideId || !confirm('Remove this season remap?')) return;
        btn.disabled = true;
        btn.textContent = 'Removing…';
        try {
          const res = await fetch(`/api/proxy/sync/season-overrides/${overrideId}`, {
            method: 'DELETE',
          });
          if (res.ok) {
            btn.closest('[data-override-id]')?.remove();
            const list = document.getElementById('season-remaps-list');
            if (list && list.children.length === 0) {
              document.getElementById('season-remaps-panel')?.remove();
            }
          } else {
            btn.disabled = false;
            btn.textContent = 'Remove';
          }
        } catch (_) {
          btn.disabled = false;
          btn.textContent = 'Remove';
        }
      });
    });
  } catch (_) { /* non-critical */ }
}
