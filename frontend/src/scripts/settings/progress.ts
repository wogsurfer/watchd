// Progress bars and pollers for sync jobs: per connection, Simkl, Trakt, MDBList and heal.

import { loadLastSynced, loadSyncWarnings } from './sync-warnings';

// ── Shared sync-job cancellation ──────────────────────────────────────────
// The background job only notices on its next cooperative checkpoint, so the
// strip keeps showing "Cancelling…" until the next poll reflects status=cancelled.
export async function cancelSyncJob(jobId: number, btn: HTMLButtonElement | null) {
  if (btn) { btn.disabled = true; btn.textContent = 'Cancelling…'; }
  try {
    await fetch(`/api/proxy/sync/${jobId}/cancel`, {
      method: 'POST',
    });
  } catch {
    // best-effort — the next poll reflects the real state either way
  }
}

export function wireCancelButton(btn: HTMLButtonElement | null, job: any) {
  if (!btn) return;
  btn.classList.remove('hidden');
  btn.disabled = false;
  btn.textContent = 'Cancel';
  btn.onclick = () => cancelSyncJob(job.id, btn);
}

// ── Per-connection progress tracking ─────────────────────────────────────
export const connPollers = new Map<string, ReturnType<typeof setTimeout>>();

export function renderConnProgress(connId: string, job: any) {
  const strip = document.getElementById(`conn-progress-${connId}`);
  const bar   = document.getElementById(`conn-job-bar-${connId}`);
  const pctEl = document.getElementById(`conn-job-pct-${connId}`);
  const label = document.getElementById(`conn-job-label-${connId}`);
  const items = document.getElementById(`conn-job-items-${connId}`);
  const statusEl = document.getElementById(`conn-job-status-${connId}`);
  const cancelBtn = document.getElementById(`conn-job-cancel-${connId}`) as HTMLButtonElement | null;
  if (!strip) return;

  if (!job) { strip.classList.add('hidden'); return; }

  strip.classList.remove('hidden');

  const isPush = job.job_type === 'push';
  const isFailed = job.status === 'failed';
  const isCancelled = job.status === 'cancelled';
  const isCompleted = job.status === 'completed';
  const isPending = job.status === 'pending';

  if (isFailed || isCancelled) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isCancelled ? (isPush ? 'Push cancelled' : 'Pull cancelled') : (isPush ? 'Push failed' : 'Pull failed');
    if (pctEl) pctEl.textContent = '';
    if (items) items.textContent = isCancelled ? '' : (job.error_message || 'Unknown error');
    if (statusEl) statusEl.textContent = '';
    return;
  }

  if (isCompleted) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = `h-1.5 rounded-full transition-all duration-500 ${isPush ? 'bg-amber-500' : 'bg-blue-600'}`; bar.style.width = '100%'; }
    if (label) label.textContent = isPush ? 'Push complete' : 'Pull complete';
    if (pctEl) pctEl.textContent = '100%';
    const s = job.stats;
    if (items) items.textContent = s ? `${s.succeeded ?? 0} ok, ${s.failed ?? 0} failed` : `${job.processed_items} items`;
    if (statusEl) statusEl.textContent = '';
    return;
  }

  wireCancelButton(cancelBtn, job);
  // pending / running
  const pct = job.total_items > 0
    ? Math.min(100, Math.round((job.processed_items / job.total_items) * 100))
    : 0;
  const barColor = isPush ? 'bg-amber-500' : 'bg-blue-600';

  if (bar) {
    bar.className = `h-1.5 rounded-full transition-all duration-500 ${barColor}${isPending || job.total_items === 0 ? ' animate-pulse' : ''}`;
    bar.style.width = isPending || job.total_items === 0 ? '100%' : `${pct}%`;
  }
  if (label) label.textContent = isPush
    ? (isPending ? 'Push queued…' : 'Pushing…')
    : (isPending ? 'Pull queued…' : 'Pulling…');
  if (pctEl) pctEl.textContent = job.total_items > 0 ? `${pct}%` : '';
  if (items) items.textContent = job.total_items > 0
    ? `${job.processed_items} / ${job.total_items} items`
    : 'Loading…';
  if (statusEl) statusEl.textContent = '';
}

export async function pollConnJob(connId: string) {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();

    // Most-recent job for this connection
    const job = jobs.find(j => String(j.connection_id) === connId);

    const isActive = job && (job.status === 'pending' || job.status === 'running');
    const isRecentDone = job && (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled')
      && new Date(job.updated_at).getTime() > Date.now() - 8000;

    renderConnProgress(connId, (isActive || isRecentDone) ? job : null);

    if (isActive) {
      connPollers.set(connId, setTimeout(() => pollConnJob(connId), 2000));
    } else if (isRecentDone) {
      // Refresh warnings/last-synced now that the job finished
      loadSyncWarnings();
      loadLastSynced();
      // Show completion state briefly then hide
      connPollers.set(connId, setTimeout(() => {
        renderConnProgress(connId, null);
        connPollers.delete(connId);
      }, 4000));
    } else {
      connPollers.delete(connId);
    }
  } catch {
    connPollers.delete(connId);
  }
}

export function startConnPoller(connId: string) {
  const existing = connPollers.get(connId);
  if (existing != null) clearTimeout(existing);
  pollConnJob(connId);
}

// ── Simkl progress tracking ───────────────────────────────────────────────
export let simklPoller: ReturnType<typeof setTimeout> | null = null;

export function renderSimklProgress(job: any) {
  const strip  = document.getElementById('simkl-progress');
  const bar    = document.getElementById('simkl-job-bar');
  const pctEl  = document.getElementById('simkl-job-pct');
  const label  = document.getElementById('simkl-job-label');
  const items  = document.getElementById('simkl-job-items');
  const cancelBtn = document.getElementById('simkl-job-cancel') as HTMLButtonElement | null;
  if (!strip) return;

  if (!job) { strip.classList.add('hidden'); return; }
  strip.classList.remove('hidden');

  const isPush     = job.job_type === 'push';
  const isFailed   = job.status === 'failed';
  const isCancelled = job.status === 'cancelled';
  const isCompleted = job.status === 'completed';
  const isPending  = job.status === 'pending';

  if (isFailed || isCancelled) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isCancelled ? (isPush ? 'Push cancelled' : 'Pull cancelled') : (isPush ? 'Push failed' : 'Pull failed');
    if (pctEl) pctEl.textContent = '';
    if (items) items.textContent = isCancelled ? '' : (job.error_message || 'Unknown error');
    return;
  }

  if (isCompleted) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = `h-1.5 rounded-full transition-all duration-500 ${isPush ? 'bg-amber-500' : 'bg-blue-600'}`; bar.style.width = '100%'; }
    if (label) label.textContent = isPush ? 'Push complete' : 'Pull complete';
    if (pctEl) pctEl.textContent = '100%';
    const s = job.stats;
    if (items) items.textContent = s
      ? `${s.movies ?? 0} movies, ${s.episodes ?? 0} episodes, ${s.ratings ?? 0} ratings`
      : `${job.processed_items} items`;
    return;
  }

  wireCancelButton(cancelBtn, job);
  const pct = job.total_items > 0 ? Math.min(100, Math.round((job.processed_items / job.total_items) * 100)) : 0;
  const barColor = isPush ? 'bg-amber-500' : 'bg-blue-600';
  const indeterminate = isPending || pct === 0;
  if (bar) {
    bar.className = `h-1.5 rounded-full transition-all duration-500 ${barColor}${indeterminate ? ' animate-pulse' : ''}`;
    bar.style.width = indeterminate ? '100%' : `${pct}%`;
  }
  if (label) label.textContent = isPush ? (isPending ? 'Push queued…' : 'Pushing…') : (isPending ? 'Pull queued…' : 'Pulling…');
  if (pctEl) pctEl.textContent = pct > 0 ? `${pct}%` : '';
  if (items) items.textContent = job.total_items > 0 ? `${job.processed_items} / ${job.total_items} items` : 'Loading…';
}

export async function pollSimklJob() {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();
    const job = jobs.find(j => j.source === 'simkl');
    const isActive = job && (job.status === 'pending' || job.status === 'running');
    const isRecentDone = job && (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled')
      && new Date(job.updated_at).getTime() > Date.now() - 8000;
    renderSimklProgress((isActive || isRecentDone) ? job : null);
    if (isActive) {
      simklPoller = setTimeout(pollSimklJob, 2000);
    } else if (isRecentDone) {
      simklPoller = setTimeout(() => { renderSimklProgress(null); simklPoller = null; }, 4000);
    } else {
      simklPoller = null;
    }
  } catch {
    simklPoller = null;
  }
}

export function startSimklPoller() {
  if (simklPoller != null) clearTimeout(simklPoller);
  pollSimklJob();
}

// ── Trakt progress tracking ───────────────────────────────────────────────
export let traktPoller: ReturnType<typeof setTimeout> | null = null;

export function renderTraktProgress(job: any) {
  const strip  = document.getElementById('trakt-progress');
  const bar    = document.getElementById('trakt-job-bar');
  const pctEl  = document.getElementById('trakt-job-pct');
  const label  = document.getElementById('trakt-job-label');
  const items  = document.getElementById('trakt-job-items');
  const cancelBtn = document.getElementById('trakt-job-cancel') as HTMLButtonElement | null;
  if (!strip) return;

  if (!job) { strip.classList.add('hidden'); return; }
  strip.classList.remove('hidden');

  const isPush      = job.job_type === 'push';
  const isFailed    = job.status === 'failed';
  const isCancelled = job.status === 'cancelled';
  const isCompleted = job.status === 'completed';
  const isPending   = job.status === 'pending';

  if (isFailed || isCancelled) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isCancelled ? (isPush ? 'Push cancelled' : 'Pull cancelled') : (isPush ? 'Push failed' : 'Pull failed');
    if (pctEl) pctEl.textContent = '';
    if (items) items.textContent = isCancelled ? '' : (job.error_message || 'Unknown error');
    return;
  }

  if (isCompleted) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isPush ? 'Push complete' : 'Pull complete';
    if (pctEl) pctEl.textContent = '100%';
    const s = job.stats;
    if (items) items.textContent = !s
      ? `${job.processed_items} items`
      : s.movies !== undefined
        ? `${s.movies} film plays, ${s.episodes} episode plays, ${s.ratings} ratings, ${s.list_items} list items added${s.errors ? ` · ${s.errors} couldn't be matched` : ''}`
        : `${s.succeeded ?? 0} ok, ${s.failed ?? 0} failed`;
    return;
  }

  wireCancelButton(cancelBtn, job);
  const pct = job.total_items > 0 ? Math.min(100, Math.round((job.processed_items / job.total_items) * 100)) : 0;
  const indeterminate = isPending || pct === 0;
  if (bar) {
    bar.className = `h-1.5 rounded-full transition-all duration-500 bg-red-500${indeterminate ? ' animate-pulse' : ''}`;
    bar.style.width = indeterminate ? '100%' : `${pct}%`;
  }
  if (label) label.textContent = isPush ? (isPending ? 'Push queued…' : 'Pushing…') : (isPending ? 'Pull queued…' : 'Pulling…');
  if (pctEl) pctEl.textContent = pct > 0 ? `${pct}%` : '';
  if (items) items.textContent = job.total_items > 0 ? `${job.processed_items} / ${job.total_items} items` : 'Loading…';
}

export async function pollTraktJob() {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();
    const job = jobs.find(j => j.source === 'trakt');
    const isActive = job && (job.status === 'pending' || job.status === 'running');
    const isRecentDone = job && (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled')
      && new Date(job.updated_at).getTime() > Date.now() - 8000;
    renderTraktProgress((isActive || isRecentDone) ? job : null);
    if (isActive) {
      traktPoller = setTimeout(pollTraktJob, 2000);
    } else if (isRecentDone) {
      traktPoller = setTimeout(() => { renderTraktProgress(null); traktPoller = null; }, 4000);
    } else {
      traktPoller = null;
    }
  } catch {
    traktPoller = null;
  }
}

export function startTraktPoller() {
  if (traktPoller != null) clearTimeout(traktPoller);
  pollTraktJob();
}

// Importing a Trakt data export (no Trakt connection needed): the upload
// starts a Trakt job, followed by the same progress strip as a Pull.
export const traktExportBtn = document.getElementById('trakt-export-btn') as HTMLButtonElement | null;
traktExportBtn?.addEventListener('click', async () => {
  const input = document.getElementById('trakt-export-file') as HTMLInputElement | null;
  const status = document.getElementById('trakt-export-status');
  const file = input?.files?.[0];
  if (!status) return;
  if (!file) { status.textContent = 'Choose the ZIP Trakt emailed you first.'; return; }
  traktExportBtn.disabled = true;
  status.className = 'text-xs text-zinc-400';
  status.textContent = 'Reading the export…';
  try {
    const body = new FormData();
    body.append('file', file);
    const res = await fetch('/api/proxy/trakt/import-export', { method: 'POST', body });
    const result = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(result.detail || 'The import failed.');
    const f = result.found || {};
    status.className = 'text-xs text-emerald-400';
    status.textContent = `Found ${f.movie_plays ?? 0} film plays, ${f.episode_plays ?? 0} episode plays, ${f.ratings ?? 0} ratings, ${f.watchlist ?? 0} on the watchlist and ${f.lists ?? 0} lists. Importing now; this can take a while for a big history.`;
    startTraktPoller();
  } catch (e: any) {
    status.className = 'text-xs text-red-400';
    status.textContent = e?.message || 'The import failed.';
  } finally {
    traktExportBtn.disabled = false;
  }
});

// ── MDBList progress tracking ─────────────────────────────────────────────
export let mdblistPoller: ReturnType<typeof setTimeout> | null = null;
export let mdblistHideTimer: ReturnType<typeof setTimeout> | null = null;
// The job id we last observed as pending/running. If that exact job later shows
// up as completed/failed, we show it regardless of how much wall-clock time has
// passed — comparing against job.updated_at alone is unreliable because browsers
// throttle setTimeout in backgrounded tabs (e.g. the user switching away to check
// mdblist.com while the push runs), which can delay the next poll well past any
// fixed "recently completed" window and make the job look stale when it isn't.
export let mdblistTrackedJobId: number | null = null;

export function renderMdblistProgress(job: any) {
  const strip = document.getElementById('mdblist-progress');
  const bar = document.getElementById('mdblist-job-bar');
  const pctEl = document.getElementById('mdblist-job-pct');
  const label = document.getElementById('mdblist-job-label');
  const items = document.getElementById('mdblist-job-items');
  const cancelBtn = document.getElementById('mdblist-job-cancel') as HTMLButtonElement | null;
  if (!strip) return;
  if (!job) { strip.classList.add('hidden'); return; }
  strip.classList.remove('hidden');

  const isPush = job.job_type === 'push';
  const isFailed = job.status === 'failed';
  const isCancelled = job.status === 'cancelled';
  const isCompleted = job.status === 'completed';
  const isPending = job.status === 'pending';

  if (isFailed || isCancelled) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isCancelled ? (isPush ? 'Push cancelled' : 'Pull cancelled') : (isPush ? 'Push failed' : 'Pull failed');
    if (pctEl) pctEl.textContent = '';
    if (items) items.textContent = isCancelled ? '' : (job.error_message || 'Unknown error');
    return;
  }
  if (isCompleted) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-violet-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isPush ? 'Push complete' : 'Pull complete';
    if (pctEl) pctEl.textContent = '100%';
    if (items) items.textContent = `${job.processed_items ?? 0} items`;
    return;
  }

  wireCancelButton(cancelBtn, job);
  const pct = job.total_items > 0 ? Math.min(100, Math.round((job.processed_items / job.total_items) * 100)) : 0;
  const indeterminate = isPending || pct === 0;
  if (bar) {
    bar.className = `h-1.5 rounded-full transition-all duration-500 bg-violet-500${indeterminate ? ' animate-pulse' : ''}`;
    bar.style.width = indeterminate ? '100%' : `${pct}%`;
  }
  if (label) label.textContent = isPush ? (isPending ? 'Push queued…' : 'Pushing…') : (isPending ? 'Pull queued…' : 'Pulling…');
  if (pctEl) pctEl.textContent = pct > 0 ? `${pct}%` : '';
  if (items) items.textContent = job.total_items > 0 ? `${job.processed_items} / ${job.total_items} items` : 'Loading…';
}

export async function pollMdblistJob() {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();
    const job = jobs.find(j => j.source === 'mdblist');
    const isActive = job && (job.status === 'pending' || job.status === 'running');
    const isDone = job && (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled');
    const isFresh = job && new Date(job.updated_at).getTime() > Date.now() - 8000;
    const isTrackedJobDone = isDone && job.id === mdblistTrackedJobId;

    if (isActive) {
      mdblistTrackedJobId = job.id;
      renderMdblistProgress(job);
      mdblistPoller = setTimeout(pollMdblistJob, 2000);
      return;
    }

    if (isDone && (isTrackedJobDone || isFresh)) {
      renderMdblistProgress(job);
      if (mdblistHideTimer != null) clearTimeout(mdblistHideTimer);
      mdblistHideTimer = setTimeout(() => { renderMdblistProgress(null); mdblistHideTimer = null; }, 8000);
    } else {
      renderMdblistProgress(null);
    }
    mdblistTrackedJobId = null;
    mdblistPoller = null;
  } catch {
    mdblistPoller = null;
  }
}

export function startMdblistPoller() {
  if (mdblistPoller != null) clearTimeout(mdblistPoller);
  pollMdblistJob();
}

document.addEventListener('visibilitychange', () => {
  // Backgrounded tabs get their setTimeout throttled, which can delay the next
  // poll long enough that a completed push silently disappears (see note above).
  // Re-check immediately when the user comes back so they get the real state
  // right away instead of whatever the delayed timer eventually catches.
  if (document.visibilityState === 'visible' && mdblistTrackedJobId != null) {
    if (mdblistPoller != null) clearTimeout(mdblistPoller);
    pollMdblistJob();
  }
});

// ── Heal progress tracking ────────────────────────────────────────────────
export let healPoller: ReturnType<typeof setTimeout> | null = null;

export function renderHealProgress(job: any) {
  const strip = document.getElementById('heal-progress');
  const bar   = document.getElementById('heal-job-bar');
  const pctEl = document.getElementById('heal-job-pct');
  const label = document.getElementById('heal-job-label');
  const items = document.getElementById('heal-job-items');
  const cancelBtn = document.getElementById('heal-job-cancel') as HTMLButtonElement | null;
  if (!strip) return;

  if (!job) { strip.classList.add('hidden'); return; }
  strip.classList.remove('hidden');

  const isFailed    = job.status === 'failed';
  const isCancelled = job.status === 'cancelled';
  const isCompleted = job.status === 'completed';
  const isPending   = job.status === 'pending';

  if (isFailed || isCancelled) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-red-500'; bar.style.width = '100%'; }
    if (label) label.textContent = isCancelled ? 'Heal cancelled' : 'Heal failed';
    if (pctEl) pctEl.textContent = '';
    if (items) items.textContent = isCancelled ? '' : (job.error_message || 'Unknown error');
    return;
  }

  if (isCompleted) {
    if (cancelBtn) cancelBtn.classList.add('hidden');
    if (bar) { bar.className = 'h-1.5 rounded-full transition-all duration-500 bg-blue-600'; bar.style.width = '100%'; }
    if (label) label.textContent = 'Heal complete';
    if (pctEl) pctEl.textContent = '100%';
    if (items) items.textContent = `${job.processed_items} item${job.processed_items !== 1 ? 's' : ''} healed`;
    return;
  }

  wireCancelButton(cancelBtn, job);
  const pct = job.total_items > 0 ? Math.min(100, Math.round((job.processed_items / job.total_items) * 100)) : 0;
  const indeterminate = isPending || pct === 0;
  if (bar) {
    bar.className = `h-1.5 rounded-full transition-all duration-500 bg-blue-600${indeterminate ? ' animate-pulse' : ''}`;
    bar.style.width = indeterminate ? '100%' : `${pct}%`;
  }
  if (label) label.textContent = isPending ? 'Heal queued…' : 'Healing…';
  if (pctEl) pctEl.textContent = pct > 0 ? `${pct}%` : '';
  if (items) items.textContent = job.total_items > 0 ? `${job.processed_items} / ${job.total_items} items` : 'Loading…';
}

export async function pollHealJob() {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();
    const job = jobs.find((j: any) => j.source === 'tmdb' && j.job_type === 'heal');
    const isActive = job && (job.status === 'pending' || job.status === 'running');
    const isRecentDone = job && (job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled')
      && new Date(job.updated_at).getTime() > Date.now() - 8000;
    renderHealProgress((isActive || isRecentDone) ? job : null);
    if (isActive) {
      healPoller = setTimeout(pollHealJob, 2000);
    } else if (isRecentDone) {
      healPoller = setTimeout(() => { renderHealProgress(null); healPoller = null; }, 4000);
    } else {
      healPoller = null;
    }
  } catch {
    healPoller = null;
  }
}

export function startHealPoller() {
  if (healPoller != null) clearTimeout(healPoller);
  pollHealJob();
}

// On page load, resume any in-progress jobs
(async () => {
  try {
    const res = await fetch('/api/proxy/sync/status');
    if (!res.ok) return;
    const jobs: any[] = await res.json();
    for (const job of jobs) {
      if (job.connection_id && (job.status === 'pending' || job.status === 'running')) {
        startConnPoller(String(job.connection_id));
      }
      if (job.source === 'simkl' && (job.status === 'pending' || job.status === 'running')) {
        startSimklPoller();
      }
      if (job.source === 'trakt' && (job.status === 'pending' || job.status === 'running')) {
        startTraktPoller();
      }
      if (job.source === 'mdblist' && (job.status === 'pending' || job.status === 'running')) {
        startMdblistPoller();
      }
      if (job.source === 'tmdb' && job.job_type === 'heal' && (job.status === 'pending' || job.status === 'running')) {
        startHealPoller();
      }
    }
  } catch { /* non-fatal */ }
})();
