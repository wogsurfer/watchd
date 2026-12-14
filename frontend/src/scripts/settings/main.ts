// Settings page entry point: wires up every section.
// Imports run in order, so each section's top-level setup happens
// before the setup calls below, as it did in the page's single script.

import { setupActions } from './actions';
import { checkConnections } from './connection-status';
import { setupConnections, setupScrobbleConnections } from './connections';
import { setupAccentSwatches, setupApiKey, setupClearSessionsButton, setupCollapsibleRows, setupHealButton, setupPasswordForm, setupPasswordToggles, setupSettingsForm } from './forms';
import { setupSeasonRemap } from './season-remap';
import { loadLastSynced, loadSyncWarnings } from './sync-warnings';

setupAccentSwatches();
setupActions();
setupPasswordToggles();
setupConnections();
setupScrobbleConnections();
setupSettingsForm();
setupPasswordForm();

// Sync blur_explicit cookie from the server-rendered value on page load.
// Picks up changes made on another device/browser.
export const blurToggle = document.getElementById('blur-explicit-toggle') as HTMLInputElement | null;
if (blurToggle) {
  const val = blurToggle.checked ? 'true' : 'false';
  document.cookie = `blur_explicit=${val}; path=/; SameSite=Lax; Max-Age=31536000`;
  document.documentElement.classList.toggle('blur-explicit', blurToggle.checked);

  blurToggle.addEventListener('change', async () => {
    const v = blurToggle.checked ? 'true' : 'false';
    document.cookie = `blur_explicit=${v}; path=/; SameSite=Lax; Max-Age=31536000`;
    document.documentElement.classList.toggle('blur-explicit', blurToggle.checked);
    await fetch('/api/proxy/auth/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ blur_explicit: blurToggle.checked }),
    });
  });
}

// Sync use_hls_player cookie from the server-rendered value on page load.
export const hlsPlayerToggle = document.getElementById('use-hls-player-toggle') as HTMLInputElement | null;
if (hlsPlayerToggle) {
  document.cookie = `use_hls_player=${hlsPlayerToggle.checked ? 'true' : 'false'}; path=/; SameSite=Lax; Max-Age=31536000`;

  hlsPlayerToggle.addEventListener('change', async () => {
    document.cookie = `use_hls_player=${hlsPlayerToggle.checked ? 'true' : 'false'}; path=/; SameSite=Lax; Max-Age=31536000`;
    await fetch('/api/proxy/auth/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ use_hls_player: hlsPlayerToggle.checked }),
    });
  });
}
setupApiKey();
setupHealButton();
setupClearSessionsButton();
setupCollapsibleRows();
checkConnections();
loadSyncWarnings();
loadLastSynced();
setupSeasonRemap();

document.addEventListener('astro:after-swap', () => {
  setupAccentSwatches();
  setupActions();
  setupPasswordToggles();
  setupConnections();
  setupSettingsForm();
  setupPasswordForm();
  setupApiKey();
  setupHealButton();
  setupClearSessionsButton();
  setupCollapsibleRows();
  checkConnections();
  loadSyncWarnings();
  loadLastSynced();
  setupSeasonRemap();
});
