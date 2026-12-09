const APP_CFG = window.__DVR_CONFIG__ || { appTitle: 'Tvheadend DVR', basePath: '', timeFormat: '12h', primeHour: 19 };
document.querySelectorAll('.brand-text').forEach(el => { el.textContent = APP_CFG.appTitle || 'Tvheadend DVR'; });

let epgEvents = [];
let channels = [];
let channelTags = [];
let dvrConfigs = [];
let upcoming = [];
let finished = [];
let autorecs = [];
let favoriteSet = new Set();
let userPrefs = {
  time_format: 'auto',
  prime_hour: null,
  density: 'comfortable',
  default_filter: 'guide',
  default_dvr_config: '',
  default_pad_start: 0,
  default_pad_stop: 0,
  default_series_btype: 1
};
let statusData = {
  tuner_count: 4,
  tuners: [],
  subscriptions: [],
  disk: {},
  postproc: { jobs: [], tail: '' },
  capabilities: { epg_sync_sources: [], postproc_enabled: false, epg_sync_interval_hours: 0 },
  last_epg_sync: {}
};
let gridStartSec = 0;
let gridEndSec = 0;
let selectedDayOffset = 0;
let catFilter = 'all';
let appliedInitialFilter = false;
let draftFavs = new Set();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('sw.js').catch(() => {});
  });
}

function pxPerMin() {
  return userPrefs.density === 'compact' ? 4.5 : 6;
}

function is24h() {
  if (userPrefs.time_format === '24h') return true;
  if (userPrefs.time_format === '12h') return false;
  return APP_CFG.timeFormat === '24h';
}

function primeHour() {
  if (userPrefs.prime_hour !== null && userPrefs.prime_hour !== undefined) return userPrefs.prime_hour;
  return Number.isFinite(APP_CFG.primeHour) ? APP_CFG.primeHour : 19;
}

function applyVisualPrefs() {
  document.body.classList.toggle('is-compact', userPrefs.density === 'compact');
  const pBtn = document.getElementById('primeBtn');
  const ph = primeHour();
  if (pBtn) {
    pBtn.textContent = is24h() ? `${String(ph).padStart(2, '0')}:00` : (ph === 0 ? '12a' : ph < 12 ? `${ph}a` : ph === 12 ? '12p' : `${ph - 12}p`);
  }
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._tt);
  window._tt = setTimeout(() => el.style.display = 'none', 3600);
}

function fmtTime(unixSec) {
  if (!unixSec) return '';
  const d = new Date(unixSec * 1000);
  return d.toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', hour12: !is24h() });
}

function fmtShortTime(unixSec) {
  if (!unixSec) return '';
  const d = new Date(unixSec * 1000);
  return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: !is24h() });
}

function fmtSlotLabel(unixSec) {
  const d = new Date(unixSec * 1000);
  const mins = d.getMinutes();
  const hr = d.getHours();
  if (hr === 0 && mins === 0) {
    return d.toLocaleDateString([], { weekday: 'short', month: 'numeric', day: 'numeric' }) + (is24h() ? ' 00:00' : ' 12a');
  }
  return d.toLocaleTimeString([], { hour: is24h() ? '2-digit' : 'numeric', minute: mins || is24h() ? '2-digit' : undefined, hour12: !is24h() });
}

function fmtSize(bytes) {
  if (!bytes) return '';
  const gb = bytes / (1024 * 1024 * 1024);
  return gb >= 1 ? gb.toFixed(2) + ' GB' : (bytes / (1024 * 1024)).toFixed(0) + ' MB';
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function emptyBox(title, hint) {
  return `
    <div class="empty" style="grid-column:1/-1">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3" y="5" width="18" height="14" rx="3"/><path d="M8 21h8M12 19v2"/><circle cx="9" cy="12" r="2"/></svg>
      <strong>${esc(title)}</strong>
      <span>${esc(hint)}</span>
    </div>
  `;
}

function isMovieEvent(ev) {
  if (ev.copyright_year && !ev.seasonNumber && !ev.episodeNumber) return true;
  if (ev.channelNumber === '13.3') return true;
  return Array.isArray(ev.genre) && ev.genre.some(g => (g & 0xF0) === 16) && !ev.episodeOnscreen && !ev.seasonNumber;
}

function isSportsEvent(ev) {
  if (Array.isArray(ev.genre) && ev.genre.some(g => (g & 0xF0) === 64)) return true;
  return /\b(NFL|NBA|NHL|MLB|PGA|NCAA|UFC|WWE|MLS|WNBA|Football|Basketball|Baseball|Hockey|Soccer|Golf|Tennis|NASCAR|Formula 1|Boxing)\b/i.test(`${ev.title || ''} ${ev.subtitle || ''}`);
}

function isNewsEvent(ev) {
  if (Array.isArray(ev.genre) && ev.genre.some(g => (g & 0xF0) === 32)) return true;
  return /\b(News|Action News|Today|Dateline|60 Minutes|Meet the Press|Face the Nation|Nightline|World News|20\/20|PBS News)\b/i.test(ev.title || '');
}

function eventCatClass(ev) {
  if (isMovieEvent(ev)) return ' cat-movie';
  if (isSportsEvent(ev)) return ' cat-sports';
  if (isNewsEvent(ev)) return ' cat-news';
  return '';
}

function matchesCategoryFilter(ev) {
  if (catFilter === 'all') return true;
  if (catFilter === 'new') return !ev.repeat;
  if (catFilter === 'movies') return isMovieEvent(ev);
  if (catFilter === 'sports') return isSportsEvent(ev);
  if (catFilter === 'news') return isNewsEvent(ev);
  return true;
}

function setCatFilter(cat) {
  catFilter = cat;
  document.querySelectorAll('.pill-btn').forEach(b => b.classList.toggle('active', b.dataset.cat === cat));
  renderGuide();
}

function showLogin() {
  document.getElementById('appView').style.display = 'none';
  document.getElementById('loginView').style.display = 'flex';
  document.getElementById('lUser').focus();
}

function showApp(authMode = 'password') {
  document.getElementById('loginView').style.display = 'none';
  document.getElementById('appView').style.display = 'block';
  const loBtn = document.getElementById('logoutBtn');
  if (loBtn) loBtn.style.display = (authMode === 'password') ? 'inline-block' : 'none';
}

function switchTab(name) {
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  ['guide', 'upcoming', 'finished', 'autorec'].forEach(t => {
    document.getElementById('tab-' + t).style.display = t === name ? 'block' : 'none';
  });
  const pills = document.getElementById('guidePills');
  if (pills) pills.style.display = name === 'guide' ? 'flex' : 'none';
}

async function api(url, method = 'GET', body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  if (res.status === 401 && url !== 'api/login') {
    showLogin();
    throw new Error('Authentication required');
  }
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || 'Request failed');
  return data;
}

async function doLogin(e) {
  e.preventDefault();
  const errEl = document.getElementById('loginErr');
  errEl.style.display = 'none';
  try {
    await api('api/login', 'POST', {
      username: document.getElementById('lUser').value.trim(),
      password: document.getElementById('lPass').value
    });
    document.getElementById('lPass').value = '';
    showApp('password');
    loadAll();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.style.display = 'block';
  }
}

async function doLogout() {
  try { await api('api/logout', 'POST'); } catch (_) {}
  showLogin();
}

async function toggleFavorite(uuid, ev) {
  if (ev) ev.stopPropagation();
  if (favoriteSet.has(uuid)) {
    favoriteSet.delete(uuid);
  } else {
    favoriteSet.add(uuid);
  }
  const cfSel = document.getElementById('channelFilter');
  if (cfSel) cfSel.options[0].textContent = `Favorites (${favoriteSet.size})`;
  renderGuide();
  try {
    await api('api/prefs', 'POST', { favorites: Array.from(favoriteSet) });
  } catch (e) {
    toast('Could not save favorite: ' + e.message);
  }
}

async function syncGuideNow() {
  const btn = document.getElementById('syncGuideBtn');
  btn.disabled = true;
  btn.textContent = 'Syncing...';
  try {
    const res = await api('api/epg/sync', 'POST', {});
    toast(res.output ? res.output.split('\n')[0] : 'Guide synced!');
    await loadAll();
  } catch (e) {
    toast('Sync failed: ' + e.message);
  } finally {
    btn.disabled = false;
    updateCapabilityControls();
  }
}

function computeUpcomingConflicts() {
  const tunerCount = statusData.tuner_count || 4;
  const points = [];
  upcoming.forEach(r => {
    if (r.enabled === false) return;
    const s = r.start_real || r.start || 0;
    const e = r.stop_real || r.stop || 0;
    if (e > s) {
      points.push({ t: s, d: 1 });
      points.push({ t: e, d: -1 });
    }
  });
  points.sort((a, b) => a.t - b.t || a.d - b.d);

  const conflicts = new Map();
  upcoming.forEach(r => {
    if (r.enabled === false) return;
    const s = r.start_real || r.start || 0;
    const e = r.stop_real || r.stop || 0;
    let maxSim = 0;
    let cur = 0;
    for (const p of points) {
      cur += p.d;
      if (p.t >= s && p.t < e) {
        if (cur > maxSim) maxSim = cur;
      }
    }
    let atStart = upcoming.filter(x => x.enabled !== false && (x.start_real || x.start) <= s && (x.stop_real || x.stop) > s).length;
    maxSim = Math.max(maxSim, atStart);
    if (maxSim > tunerCount) conflicts.set(r.uuid, maxSim);
  });
  return conflicts;
}

function updateCapabilityControls() {
  const caps = (statusData && statusData.capabilities) || {};
  const sources = caps.epg_sync_sources || [];
  const btn = document.getElementById('syncGuideBtn');
  if (btn) {
    if (sources.length) {
      btn.style.display = 'inline-flex';
      const labels = sources.map(s => s.charAt(0).toUpperCase() + s.slice(1));
      btn.innerHTML = `&#x21bb; Sync ${labels.join('/')} Guide`;
    } else {
      btn.style.display = 'none';
    }
  }
  const ppBox = document.getElementById('postprocDetails');
  if (ppBox) {
    ppBox.style.display = caps.postproc_enabled ? 'block' : 'none';
  }
  const sPill = document.getElementById('statSync');
  const ls = statusData.last_epg_sync || {};
  if (sPill) {
    if (caps.epg_sync_interval_hours > 0 || ls.timestamp) {
      sPill.style.display = 'inline-flex';
      sPill.className = 'stat-pill' + (ls.ok === false ? ' is-warn' : '');
      if (ls.timestamp) {
        sPill.textContent = `Guide Sync: ${fmtShortTime(ls.timestamp)}` + (caps.epg_sync_interval_hours > 0 ? ` (every ${caps.epg_sync_interval_hours}h)` : '');
      } else {
        sPill.textContent = `Auto-Sync: every ${caps.epg_sync_interval_hours}h`;
      }
    } else {
      sPill.style.display = 'none';
    }
  }
}

function renderStatusStrip(conflictsMap) {
  const tunerCount = statusData.tuner_count || 4;
  const activeTuners = (statusData.tuners || []).filter(t => (t.subs || 0) > 0).length;
  const recNow = upcoming.filter(u => u.sched_status === 'recording').length;

  const tEl = document.getElementById('statTuners');
  tEl.className = 'stat-pill' + (activeTuners > 0 || recNow > 0 ? ' is-busy' : ' is-ok');
  tEl.innerHTML = `<span class="stat-dot"></span> Tuners: ${Math.max(activeTuners, recNow)}/${tunerCount} active` + (recNow ? ` (${recNow} recording)` : '');

  const d = statusData.disk || {};
  const dEl = document.getElementById('statDisk');
  dEl.textContent = d.free_gb ? `TV Drive: ${d.free_gb} GB free (${(100 - d.used_pct).toFixed(1)}% avail)` : 'TV Drive: --';

  const cEl = document.getElementById('statConflicts');
  if (conflictsMap.size > 0) {
    cEl.style.display = 'inline-flex';
    cEl.className = 'stat-pill is-warn';
    cEl.textContent = `⚠ ${conflictsMap.size} Tuner Conflict(s)`;
  } else {
    cEl.style.display = 'none';
  }
  updateCapabilityControls();
}

function chBadgeHtml(chUuid, fallbackName) {
  const c = channels.find(x => x.uuid === chUuid) || channels.find(x => x.name === fallbackName);
  const label = c ? `${c.number ? c.number + ' ' : ''}${c.name}`.trim() : (fallbackName || 'Any Channel');
  const icon = c && c.icon_public_url
    ? `<img src="tvh/${esc(c.icon_public_url)}" alt="" onerror="this.remove()" />`
    : '';
  return `<span class="ch-badge">${icon}<span>${esc(label)}</span></span>`;
}

async function loadAll() {
  try {
    const [epgRes, chRes, tagRes, cfgRes, upRes, finRes, autoRes, prefRes, stRes] = await Promise.all([
      api('api/epg?limit=15000'),
      api('api/channels'),
      api('api/channeltags').catch(() => ({ entries: [] })),
      api('api/dvr/configs'),
      api('api/dvr/upcoming'),
      api('api/dvr/finished'),
      api('api/dvr/autorec'),
      api('api/prefs').catch(() => ({})),
      api('api/status').catch(() => statusData)
    ]);

    epgEvents = (epgRes.entries || []).sort((a, b) => a.start - b.start);
    channels = (chRes.entries || []).filter(c => c.enabled !== false).sort((a, b) => (parseFloat(a.number) || 9999) - (parseFloat(b.number) || 9999));
    channelTags = (tagRes.entries || []).filter(t => t.enabled !== false && !t.internal);
    dvrConfigs = cfgRes.entries || [];
    upcoming = upRes.entries || [];
    finished = (finRes.entries || []).sort((a, b) => b.start - a.start);
    autorecs = autoRes.entries || [];

    userPrefs = Object.assign({}, userPrefs, prefRes || {});
    favoriteSet = new Set(userPrefs.favorites || []);
    statusData = stRes || statusData;
    if (statusData.defaults) {
      APP_CFG.timeFormat = statusData.defaults.time_format || APP_CFG.timeFormat;
      APP_CFG.primeHour = statusData.defaults.prime_hour ?? APP_CFG.primeHour;
    }
    applyVisualPrefs();

    const profSel = document.getElementById('dvrProfile');
    const curProf = profSel.value;
    profSel.innerHTML = dvrConfigs.map(c => `<option value="${esc(c.uuid)}">${esc(c.name || 'Default Profile')}</option>`).join('');
    if (curProf) profSel.value = curProf;
    else if (userPrefs.default_dvr_config) profSel.value = userPrefs.default_dvr_config;

    const chOpts = channels.map(c => `<option value="${esc(c.uuid)}">${esc(c.number || '')} ${esc(c.name)}</option>`).join('');
    document.getElementById('mChannel').innerHTML = chOpts;
    document.getElementById('arChannel').innerHTML = `<option value="">Any Channel</option>${chOpts}`;

    const cfSel = document.getElementById('channelFilter');
    const favOpt = cfSel.querySelector('option[value="fav"]');
    if (favOpt) favOpt.textContent = `Favorites (${favoriteSet.size})`;
    const favGuideOpt = cfSel.querySelector('option[value="fav_guide"]');
    if (favGuideOpt) favGuideOpt.textContent = `Fav w/ Guide`;
    if (!appliedInitialFilter && userPrefs.default_filter) {
      cfSel.value = userPrefs.default_filter;
      appliedInitialFilter = true;
    }

    const tagSel = document.getElementById('tagFilter');
    const curTag = tagSel.value;
    if (channelTags.length > 0) {
      tagSel.style.display = '';
      tagSel.innerHTML = `<option value="">All Tags</option>` + channelTags.map(t => `<option value="${esc(t.uuid)}">${esc(t.name)}</option>`).join('');
      if (curTag) tagSel.value = curTag;
    } else {
      tagSel.style.display = 'none';
    }

    document.getElementById('cnt-upcoming').textContent = upcoming.length;
    document.getElementById('cnt-finished').textContent = finished.length;
    document.getElementById('cnt-autorec').textContent = autorecs.length;

    const conflictsMap = computeUpcomingConflicts();
    renderStatusStrip(conflictsMap);
    populateDaySelect();
    renderGuide();
    renderUpcoming(conflictsMap);
    renderFinished();
    renderAutorec();
  } catch (e) {
    if (e.message !== 'Authentication required') {
      toast('Error loading Tvheadend: ' + e.message);
      const shell = document.getElementById('epgShell');
      if (shell && !channels.length) {
        shell.innerHTML = `<div class="empty-state" style="padding:36px 20px;text-align:left;max-width:620px;margin:18px auto">`
          + `<div style="font-size:15px;font-weight:700;color:#fca5a5;margin-bottom:8px">Unable to reach Tvheadend</div>`
          + `<div style="margin-bottom:12px;color:var(--text)">${esc(e.message)}</div>`
          + `<ul style="margin:0 0 14px 18px;line-height:1.6;font-size:13px">`
          + `<li>Verify <code>TVH_URL</code> is reachable from this container (use your LAN IP instead of <code>127.0.0.1</code> in bridge mode).</li>`
          + `<li>Verify <code>TVH_USER</code> and <code>TVH_PASS</code> belong to a Tvheadend user with admin/DVR access.</li>`
          + `<li>In Tvheadend, ensure Digest/Basic HTTP auth is allowed for API access.</li>`
          + `</ul>`
          + `<button class="primary" onclick="loadAll()">Retry Connection</button>`
          + `</div>`;
      }
    }
  }
}

function renderGuide() {
  const shell = document.getElementById('epgShell');
  const prevLeft = shell.scrollLeft;
  const ppm = pxPerMin();
  const slotPx = Math.round(30 * ppm);
  const now = Math.floor(Date.now() / 1000);
  if (selectedDayOffset === 0) {
    gridStartSec = Math.floor(now / 1800) * 1800 - 1800;
  } else {
    const d0 = new Date();
    d0.setHours(0, 0, 0, 0);
    d0.setDate(d0.getDate() + selectedDayOffset);
    gridStartSec = Math.floor(d0.getTime() / 1000);
  }
  const maxStop = epgEvents.reduce((m, e) => Math.max(m, e.stop || 0), gridStartSec + 24 * 3600);
  gridEndSec = Math.min(Math.ceil(maxStop / 1800) * 1800, gridStartSec + 48 * 3600);
  if (gridEndSec <= gridStartSec) gridEndSec = gridStartSec + 24 * 3600;
  const totalWidth = ((gridEndSec - gridStartSec) / 60) * ppm;

  const q = document.getElementById('searchBox').value.trim().toLowerCase();
  const chMode = document.getElementById('channelFilter').value;
  const selectedTag = document.getElementById('tagFilter').value;
  const hasActiveFilter = Boolean(q) || catFilter !== 'all';

  const allowedChUuids = new Set();
  channels.forEach(c => {
    if ((chMode === 'fav' || chMode === 'fav_guide') && !favoriteSet.has(c.uuid)) return;
    if (selectedTag && !(c.tags || []).includes(selectedTag)) return;
    allowedChUuids.add(c.uuid);
  });

  const byCh = new Map();
  const byChAllTime = new Map();
  for (const ev of epgEvents) {
    if (!byChAllTime.has(ev.channelUuid)) byChAllTime.set(ev.channelUuid, true);
    if (ev.stop <= gridStartSec || ev.start >= gridEndSec) continue;
    if (!byCh.has(ev.channelUuid)) byCh.set(ev.channelUuid, []);
    byCh.get(ev.channelUuid).push(ev);
  }

  const evMatches = ev => {
    if (!matchesCategoryFilter(ev)) return false;
    if (!q) return true;
    const hay = `${ev.title || ''} ${ev.subtitle || ''} ${ev.description || ''} ${ev.channelName || ''} ${ev.channelNumber || ''}`.toLowerCase();
    return hay.includes(q);
  };

  const strip = document.getElementById('searchStrip');
  if (hasActiveFilter) {
    const matches = epgEvents.filter(ev => {
      if (ev.stop < now) return false;
      if (!allowedChUuids.has(ev.channelUuid)) return false;
      return evMatches(ev);
    });
    strip.style.display = 'block';
    document.getElementById('searchCount').textContent = `${matches.length} matching upcoming program(s)`;
    document.getElementById('searchChips').innerHTML = matches.slice(0, 30).map(ev => `
      <div class="search-chip" onclick="openProgramModal(${ev.eventId})">
        <div style="font-size:11px;color:#60a5fa;font-weight:700">${esc(ev.channelNumber || '')} ${esc(ev.channelName)} &bull; ${fmtTime(ev.start)}</div>
        <div style="font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px">${!ev.repeat && ev.episodeOnscreen ? '<span class="new-tag" style="margin-right:4px">NEW</span>' : ''}${esc(ev.title)}</div>
      </div>
    `).join('') || '<div style="font-size:13px;color:var(--muted)">No upcoming matches.</div>';
  } else {
    strip.style.display = 'none';
  }

  const visibleChannels = channels.filter(c => {
    if (!allowedChUuids.has(c.uuid)) return false;
    const list = byCh.get(c.uuid) || [];
    if ((chMode === 'guide' || chMode === 'fav_guide') && list.length === 0) return false;
    if (hasActiveFilter) {
      const chMatch = q && `${c.number || ''} ${c.name || ''}`.toLowerCase().includes(q);
      const evMatch = list.some(evMatches);
      return chMatch || evMatch;
    }
    return true;
  });

  const noticeEl = document.getElementById('guideNotice');
  if (noticeEl) {
    const channelsWithData = channels.filter(c => (byCh.get(c.uuid) || []).length > 0).length;
    const topSlice = visibleChannels.slice(0, 8);
    const topHasEvents = topSlice.some(c => (byCh.get(c.uuid) || []).length > 0);
    if (!hasActiveFilter && visibleChannels.length > 0 && !topHasEvents && channelsWithData > 0) {
      noticeEl.style.display = 'flex';
      noticeEl.innerHTML = `<span>Top channels currently have no guide data (${channelsWithData} other channels have programs right now).</span>`
        + `<span style="display:flex;gap:8px;flex-wrap:wrap">`
        + (favoriteSet.size > 0 ? `<button class="ghost" style="padding:5px 10px" onclick="document.getElementById('channelFilter').value='fav_guide';renderGuide()">Favorites with Guide</button>` : '')
        + `<button class="primary" style="padding:5px 10px" onclick="document.getElementById('channelFilter').value='guide';renderGuide()">Show Channels with Guide</button>`
        + `</span>`;
    } else {
      noticeEl.style.display = 'none';
    }
  }

  if (!visibleChannels.length) {
    shell.innerHTML = emptyBox('No matching channels or programs', 'Try clearing your search or switching channel filters.');
    return;
  }

  let timeLabelsHtml = '';
  for (let t = gridStartSec; t < gridEndSec; t += 1800) {
    const left = ((t - gridStartSec) / 60) * ppm;
    timeLabelsHtml += `<div class="epg-slot-label" style="left:${left}px;width:${slotPx}px">${esc(fmtSlotLabel(t))}</div>`;
  }
  const nowLeft = ((now - gridStartSec) / 60) * ppm;
  const showNow = nowLeft >= 0 && nowLeft <= totalWidth;
  const trackBg = `repeating-linear-gradient(to right, transparent, transparent ${slotPx - 1}px, rgba(148, 163, 184, 0.1) ${slotPx - 1}px, rgba(148, 163, 184, 0.1) ${slotPx}px)`;

  const rowsHtml = visibleChannels.map(c => {
    const list = byCh.get(c.uuid) || [];
    const isFav = favoriteSet.has(c.uuid);
    const iconHtml = c.icon_public_url
      ? `<img src="tvh/${esc(c.icon_public_url)}" alt="${esc(c.name)}" onerror="this.remove()" />`
      : '';

    const blocksHtml = list.map(ev => {
      const s = Math.max(ev.start, gridStartSec);
      const e = Math.min(ev.stop, gridEndSec);
      const left = ((s - gridStartSec) / 60) * ppm;
      const width = Math.max(((e - s) / 60) * ppm - 2, 24);
      const isLive = ev.start <= now && ev.stop >= now;
      const isRec = ev.dvrState === 'scheduled' || ev.dvrState === 'recording';
      const isNew = !ev.repeat && Boolean(ev.episodeOnscreen || ev.subtitle);
      const catCls = isRec || isLive ? '' : eventCatClass(ev);
      let matchCls = '';
      if (hasActiveFilter) {
        matchCls = evMatches(ev) ? ' is-match' : ' is-dim';
      }
      const epPart = ev.episodeOnscreen ? ` (${esc(ev.episodeOnscreen)})` : '';
      return `
        <div class="epg-prog${catCls}${isLive ? ' is-live' : ''}${isRec ? ' is-rec' : ''}${matchCls}"
             style="left:${left}px;width:${width}px"
             onclick="openProgramModal(${ev.eventId})"
             title="${esc(ev.title)} (${fmtShortTime(ev.start)} - ${fmtShortTime(ev.stop)})">
          <div class="epg-prog-content">
            <div class="epg-prog-title">
              ${isRec ? '<span class="rec-pill" title="Scheduled/Recording"></span>' : ''}
              ${isNew ? '<span class="new-tag">NEW</span>' : ''}
              <span>${esc(ev.title)}</span>
            </div>
            <div class="epg-prog-sub">${fmtShortTime(ev.start)}–${fmtShortTime(ev.stop)}${epPart}${ev.subtitle ? ' &bull; ' + esc(ev.subtitle) : ''}</div>
          </div>
        </div>
      `;
    }).join('');

    return `
      <div class="epg-row">
        <div class="epg-ch">
          <button class="star-btn${isFav ? ' is-fav' : ''}" title="${isFav ? 'Remove from Favorites' : 'Add to Favorites'}" onclick="toggleFavorite('${esc(c.uuid)}', event)">${isFav ? '&#9733;' : '&#9734;'}</button>
          <div class="epg-ch-click" onclick="openChannelModal('${esc(c.uuid)}')" title="Watch live or download .m3u">
            ${iconHtml}
            <div class="epg-ch-meta">
              <span class="epg-ch-num">${esc(c.number || '')}</span>
              <span class="epg-ch-name">${esc(c.name)}</span>
            </div>
          </div>
        </div>
        <div class="epg-track" style="width:${totalWidth}px;background:${trackBg}">
          ${blocksHtml || '<div style="position:sticky;left:calc(var(--ch-width) + 18px);display:inline-flex;align-items:center;height:100%;font-size:12px;color:var(--muted);opacity:0.65;pointer-events:none">No guide data available in this window</div>'}
          ${showNow ? `<div class="now-line" style="left:${nowLeft}px"></div>` : ''}
        </div>
      </div>
    `;
  }).join('');

  shell.innerHTML = `
    <div class="epg-canvas">
      <div class="epg-time-row">
        <div class="epg-corner">Channel</div>
        <div class="epg-times" style="width:${totalWidth}px">
          ${timeLabelsHtml}
          ${showNow ? `<div class="now-line" style="left:${nowLeft}px"></div><div class="now-badge" style="left:${nowLeft}px">${esc(fmtShortTime(now))}</div>` : ''}
        </div>
      </div>
      ${rowsHtml}
    </div>
  `;

  if (prevLeft > 0) {
    shell.scrollLeft = prevLeft;
  } else if (selectedDayOffset === 0) {
    const nowOffset = Math.max(0, ((now - gridStartSec) / 60) * ppm - 150);
    shell.scrollLeft = nowOffset;
  } else {
    shell.scrollLeft = Math.max(0, 7 * 60 * ppm);
  }
  shell.onscroll = updateStickyTitles;
  updateStickyTitles();
}

function updateStickyTitles() {
  const shell = document.getElementById('epgShell');
  if (!shell) return;
  const sl = shell.scrollLeft;
  shell.querySelectorAll('.epg-prog').forEach(el => {
    const left = parseFloat(el.style.left) || 0;
    const w = parseFloat(el.style.width) || 0;
    const inner = el.firstElementChild;
    if (!inner) return;
    if (sl > left && left + w > sl + 110) {
      inner.style.paddingLeft = Math.min(sl - left + 6, Math.max(0, w - 130)) + 'px';
    } else {
      inner.style.paddingLeft = '0px';
    }
  });
}

function openChannelModal(chUuid) {
  const c = channels.find(x => x.uuid === chUuid);
  if (!c) return;
  const now = Math.floor(Date.now() / 1000);
  const curEv = epgEvents.find(e => e.channelUuid === chUuid && e.start <= now && e.stop >= now);
  const chLabel = `${c.number || ''} ${c.name || ''}`.trim();
  document.getElementById('chModalBadge').textContent = c.number || 'Channel';
  document.getElementById('chModalTitle').textContent = c.name || chLabel;
  document.getElementById('chModalNow').textContent = curEv
    ? `On Now: ${curEv.title} (${fmtShortTime(curEv.start)} – ${fmtShortTime(curEv.stop)})`
    : 'Live TV Stream';
  const profSel = document.getElementById('chStreamProfile');
  const m3uLink = document.getElementById('chM3uLink');
  m3uLink.href = `api/channels/${encodeURIComponent(c.uuid)}.m3u?profile=pass&name=${encodeURIComponent(chLabel)}`;
  document.getElementById('chPlayBtn').onclick = () => {
    document.getElementById('channelModal').close();
    openPlayer(`stream/channel/${encodeURIComponent(c.uuid)}?profile=${encodeURIComponent(profSel.value)}`, `Live: ${chLabel}`);
  };
  document.getElementById('channelModal').showModal();
}

function populateDaySelect() {
  const sel = document.getElementById('dayJump');
  if (!sel) return;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const maxStop = epgEvents.reduce((m, e) => Math.max(m, e.stop || 0), Math.floor(Date.now() / 1000));
  const maxDays = Math.min(14, Math.max(1, Math.ceil((maxStop - Math.floor(today.getTime() / 1000)) / 86400)));
  let opts = '';
  for (let i = 0; i < maxDays; i++) {
    const d = new Date(today.getTime());
    d.setDate(today.getDate() + i);
    const label = i === 0
      ? 'Today'
      : i === 1
        ? 'Tomorrow'
        : d.toLocaleDateString([], { weekday: 'short', month: 'numeric', day: 'numeric' });
    opts += `<option value="${i}"${i === selectedDayOffset ? ' selected' : ''}>${esc(label)}</option>`;
  }
  sel.innerHTML = opts;
}

function selectDay(dayOffset) {
  selectedDayOffset = Number.isFinite(dayOffset) ? dayOffset : 0;
  const shell = document.getElementById('epgShell');
  if (shell) shell.scrollLeft = 0;
  renderGuide();
}

function jumpToTime(offsetHours) {
  if (selectedDayOffset !== 0) {
    selectedDayOffset = 0;
    const sel = document.getElementById('dayJump');
    if (sel) sel.value = '0';
    const shell = document.getElementById('epgShell');
    if (shell) shell.scrollLeft = 0;
    renderGuide();
    return;
  }
  const shell = document.getElementById('epgShell');
  const now = Math.floor(Date.now() / 1000) + offsetHours * 3600;
  const targetLeft = Math.max(0, ((now - gridStartSec) / 60) * pxPerMin() - 150);
  shell.scrollTo({ left: targetLeft, behavior: 'smooth' });
}

function scrollHours(delta) {
  const shell = document.getElementById('epgShell');
  shell.scrollBy({ left: delta * 60 * pxPerMin(), behavior: 'smooth' });
}

function jumpTonight() {
  const d = new Date();
  d.setHours(primeHour(), 0, 0, 0);
  d.setDate(d.getDate() + selectedDayOffset);
  const sec = Math.floor(d.getTime() / 1000);
  const shell = document.getElementById('epgShell');
  const targetLeft = Math.max(0, ((sec - gridStartSec) / 60) * pxPerMin() - 40);
  shell.scrollTo({ left: targetLeft, behavior: 'smooth' });
}

function setNumericSelect(id, val) {
  const sel = document.getElementById(id);
  const sVal = String(val ?? 0);
  if (!Array.from(sel.options).some(o => o.value === sVal)) {
    const opt = document.createElement('option');
    opt.value = sVal;
    opt.textContent = `${sVal} min`;
    sel.appendChild(opt);
  }
  sel.value = sVal;
}

function openProgramModal(eventId) {
  const ev = epgEvents.find(x => x.eventId === eventId);
  if (!ev) return;
  const now = Math.floor(Date.now() / 1000);
  const isLive = ev.start <= now && ev.stop >= now;
  const isSched = ev.dvrState === 'scheduled' || ev.dvrState === 'recording';

  document.getElementById('pChannel').outerHTML = chBadgeHtml(ev.channelUuid, `${ev.channelNumber || ''} ${ev.channelName || ''}`.trim()).replace('class="ch-badge"', 'id="pChannel" class="ch-badge"');

  const tagEl = document.getElementById('pTag');
  if (ev.repeat) {
    tagEl.style.display = 'inline-block';
    tagEl.className = 'status-badge status-muted';
    tagEl.textContent = 'Repeat';
  } else if (ev.episodeOnscreen || ev.subtitle) {
    tagEl.style.display = 'inline-block';
    tagEl.className = 'status-badge status-completed';
    tagEl.textContent = 'New';
  } else {
    tagEl.style.display = 'none';
  }

  const stEl = document.getElementById('pStatus');
  if (isSched) {
    stEl.style.display = 'inline-block';
    stEl.className = 'status-badge status-scheduled';
    stEl.textContent = ev.dvrState;
  } else if (isLive) {
    stEl.style.display = 'inline-block';
    stEl.className = 'status-badge status-recording';
    stEl.textContent = 'LIVE NOW';
  } else {
    stEl.style.display = 'none';
  }

  document.getElementById('pTitle').textContent = ev.title || 'Untitled';
  const metaParts = [ev.episodeOnscreen, ev.subtitle, ev.copyright_year ? String(ev.copyright_year) : '', ev.ageRating].filter(Boolean);
  document.getElementById('pSub').textContent = metaParts.join(' • ');
  document.getElementById('pTime').textContent = `${fmtTime(ev.start)} – ${fmtShortTime(ev.stop)}`;
  document.getElementById('pDesc').textContent = ev.description || 'No description available.';

  const matchingUpcoming = upcoming.find(u => u.broadcast === ev.eventId || (u.disp_title === ev.title && Math.abs((u.start || 0) - ev.start) < 300));
  setNumericSelect('pPadStart', matchingUpcoming ? (matchingUpcoming.start_extra || 0) : (userPrefs.default_pad_start || 0));
  setNumericSelect('pPadStop', matchingUpcoming ? (matchingUpcoming.stop_extra || 0) : (userPrefs.default_pad_stop || 0));
  document.getElementById('pSeriesBtype').value = String(userPrefs.default_series_btype ?? 1);

  const actionsEl = document.getElementById('pActions');
  actionsEl.innerHTML = '';

  const closeBtn = document.createElement('button');
  closeBtn.className = 'ghost';
  closeBtn.textContent = 'Close';
  closeBtn.onclick = () => document.getElementById('progModal').close();
  actionsEl.appendChild(closeBtn);

  const seriesBtn = document.createElement('button');
  seriesBtn.className = 'ghost';
  seriesBtn.textContent = '↻ Record Series';
  seriesBtn.onclick = async () => {
    await recordSeries(
      ev.title || '',
      ev.channelUuid || '',
      parseInt(document.getElementById('pSeriesBtype').value, 10),
      parseInt(document.getElementById('pPadStart').value, 10),
      parseInt(document.getElementById('pPadStop').value, 10)
    );
    document.getElementById('progModal').close();
  };
  actionsEl.appendChild(seriesBtn);

  if (isSched && matchingUpcoming) {
    const savePadBtn = document.createElement('button');
    savePadBtn.className = 'primary';
    savePadBtn.textContent = 'Save Padding';
    savePadBtn.onclick = async () => {
      await updateEntryPadding(
        matchingUpcoming.uuid,
        parseInt(document.getElementById('pPadStart').value, 10),
        parseInt(document.getElementById('pPadStop').value, 10)
      );
      document.getElementById('progModal').close();
    };
    actionsEl.appendChild(savePadBtn);

    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'rec';
    cancelBtn.textContent = 'Cancel Recording';
    cancelBtn.onclick = async () => {
      await cancelRecording(matchingUpcoming.uuid);
      document.getElementById('progModal').close();
    };
    actionsEl.appendChild(cancelBtn);
  } else {
    const recBtn = document.createElement('button');
    recBtn.className = 'rec';
    recBtn.disabled = isSched;
    recBtn.textContent = isSched ? 'Scheduled' : '● Record';
    recBtn.onclick = async () => {
      await recordEvent(
        ev.eventId,
        parseInt(document.getElementById('pPadStart').value, 10),
        parseInt(document.getElementById('pPadStop').value, 10)
      );
      document.getElementById('progModal').close();
    };
    actionsEl.appendChild(recBtn);
  }

  document.getElementById('progModal').showModal();
}

function openSettingsModal() {
  document.getElementById('sTimeFormat').value = userPrefs.time_format || 'auto';
  document.getElementById('sPrimeHour').value = String(primeHour());
  document.getElementById('sDensity').value = userPrefs.density || 'comfortable';
  document.getElementById('sDefaultFilter').value = userPrefs.default_filter || 'guide';
  document.getElementById('sPadStart').value = String(userPrefs.default_pad_start || 0);
  document.getElementById('sPadStop').value = String(userPrefs.default_pad_stop || 0);
  document.getElementById('sSeriesBtype').value = String(userPrefs.default_series_btype ?? 1);
  const sd = document.getElementById('sDvrConfig');
  sd.innerHTML = `<option value="">First Available</option>` + dvrConfigs.map(c => `<option value="${esc(c.uuid)}">${esc(c.name || 'Default Profile')}</option>`).join('');
  sd.value = userPrefs.default_dvr_config || '';

  draftFavs = new Set(favoriteSet);
  document.getElementById('sFavSearch').value = '';
  renderSettingsFavList();
  document.getElementById('settingsModal').showModal();
}

function renderSettingsFavList() {
  const q = document.getElementById('sFavSearch').value.trim().toLowerCase();
  const box = document.getElementById('sFavList');
  const items = channels.filter(c => !q || `${c.number || ''} ${c.name || ''}`.toLowerCase().includes(q));
  document.getElementById('sFavCount').textContent = draftFavs.size;
  box.innerHTML = items.map(c => `
    <label class="fav-item">
      <input type="checkbox" ${draftFavs.has(c.uuid) ? 'checked' : ''} onchange="onDraftFavToggle('${esc(c.uuid)}', this.checked)" />
      <span><b style="color:#60a5fa">${esc(c.number || '')}</b> ${esc(c.name)}</span>
    </label>
  `).join('');
}

function onDraftFavToggle(uuid, checked) {
  if (checked) draftFavs.add(uuid);
  else draftFavs.delete(uuid);
  document.getElementById('sFavCount').textContent = draftFavs.size;
}

function bulkFavs(selectAll) {
  const q = document.getElementById('sFavSearch').value.trim().toLowerCase();
  channels.filter(c => !q || `${c.number || ''} ${c.name || ''}`.toLowerCase().includes(q)).forEach(c => {
    if (selectAll) draftFavs.add(c.uuid);
    else draftFavs.delete(c.uuid);
  });
  renderSettingsFavList();
}

async function saveSettings() {
  const payload = {
    time_format: document.getElementById('sTimeFormat').value,
    prime_hour: parseInt(document.getElementById('sPrimeHour').value, 10),
    density: document.getElementById('sDensity').value,
    default_filter: document.getElementById('sDefaultFilter').value,
    default_dvr_config: document.getElementById('sDvrConfig').value,
    default_pad_start: parseInt(document.getElementById('sPadStart').value || '0', 10),
    default_pad_stop: parseInt(document.getElementById('sPadStop').value || '0', 10),
    default_series_btype: parseInt(document.getElementById('sSeriesBtype').value, 10),
    favorites: Array.from(draftFavs),
  };
  try {
    const res = await api('api/prefs', 'POST', payload);
    userPrefs = Object.assign({}, userPrefs, res.prefs || payload);
    favoriteSet = new Set(userPrefs.favorites || []);
    const cfSel = document.getElementById('channelFilter');
    cfSel.options[0].textContent = `Favorites (${favoriteSet.size})`;
    if (userPrefs.default_dvr_config) document.getElementById('dvrProfile').value = userPrefs.default_dvr_config;
    applyVisualPrefs();
    document.getElementById('settingsModal').close();
    renderGuide();
    toast('Settings saved!');
  } catch (e) {
    toast('Failed to save settings: ' + e.message);
  }
}

function renderUpcoming(conflictsMap = new Map()) {
  const grid = document.getElementById('upcomingGrid');
  if (!upcoming.length) {
    grid.innerHTML = emptyBox('No upcoming scheduled recordings', 'Tap any program in the Program Guide to schedule a recording or series.');
    return;
  }
  const tunerCount = statusData.tuner_count || 4;
  grid.innerHTML = upcoming.map(r => {
    const sim = conflictsMap.get(r.uuid);
    const padInfo = [];
    if (r.start_extra) padInfo.push(`+${r.start_extra}m early`);
    if (r.stop_extra) padInfo.push(`+${r.stop_extra}m late`);
    return `
      <div class="card${sim ? ' is-conflict' : ''}">
        <div>
          <div class="card-head">
            ${chBadgeHtml(r.channel, r.channelname)}
            <div style="display:flex;gap:6px;align-items:center">
              ${sim ? `<span class="status-badge status-recording">⚠ Conflict (${sim}/${tunerCount})</span>` : ''}
              <span class="status-badge ${r.sched_status === 'recording' ? 'status-recording' : 'status-scheduled'}">${esc(r.sched_status || r.status || 'scheduled')}</span>
            </div>
          </div>
          <div class="title">${esc(r.disp_title)}</div>
          ${r.disp_subtitle ? `<div class="sub">${esc(r.disp_subtitle)}</div>` : ''}
          <div class="sub" style="margin-top:4px">${fmtTime(r.start_real || r.start)} – ${fmtShortTime(r.stop_real || r.stop)}</div>
          ${padInfo.length ? `<div class="sub" style="margin-top:3px;color:#93c5fd">Padding: ${padInfo.join(', ')}</div>` : ''}
        </div>
        <div class="actions">
          <button class="ghost" style="color:#fca5a5" onclick="cancelRecording('${esc(r.uuid)}')">Cancel Recording</button>
        </div>
      </div>
    `;
  }).join('');
}

function matchPostprocJob(rec) {
  const jobs = (statusData.postproc && statusData.postproc.jobs) || [];
  const t = (rec.disp_title || '').toLowerCase();
  return jobs.find(j => (j.title || '').toLowerCase() === t || (j.input || '').toLowerCase().includes(t));
}

function renderFinished() {
  const pp = statusData.postproc || { jobs: [], tail: '' };
  const badgeEl = document.getElementById('postprocBadge');
  const jobsEl = document.getElementById('postprocJobs');
  const tailEl = document.getElementById('postprocLogTail');

  if (pp.jobs && pp.jobs.length) {
    const latest = pp.jobs[0];
    badgeEl.className = 'status-badge ' + (latest.state === 'done' ? 'status-completed' : latest.state === 'error' ? 'status-recording' : 'status-scheduled');
    badgeEl.textContent = `${pp.jobs.length} recent job(s)`;
    jobsEl.innerHTML = pp.jobs.slice(0, 6).map(j => `
      <div style="display:flex;justify-content:space-between;gap:8px;font-size:12px;background:#080c12;padding:7px 11px;border-radius:8px;border:1px solid var(--border)">
        <span><b>${esc(j.title || j.input)}</b> &bull; <span style="color:var(--muted)">${esc(j.started)}</span></span>
        <span style="color:${j.state === 'done' ? '#86efac' : j.state === 'error' ? '#fca5a5' : '#fcd34d'}">${esc(j.state)} (${esc(j.comskip)})</span>
      </div>
    `).join('');
  } else {
    badgeEl.className = 'status-badge status-muted';
    badgeEl.textContent = 'No recent jobs';
    jobsEl.innerHTML = '<div class="sub">No post-processing runs logged yet.</div>';
  }
  tailEl.textContent = pp.tail || 'Log file is empty.';

  const grid = document.getElementById('finishedGrid');
  if (!finished.length) {
    grid.innerHTML = emptyBox('No finished recordings yet', 'Completed recordings will appear here once they finish and post-process.');
    return;
  }
  grid.innerHTML = finished.map(r => {
    const ppJob = matchPostprocJob(r);
    const ppText = ppJob ? `MKV: ${ppJob.state} (${ppJob.comskip})` : '';
    return `
      <div class="card">
        <div>
          <div class="card-head">
            ${chBadgeHtml(r.channel, r.channelname)}
            <span class="status-badge status-completed">${fmtSize(r.filesize) || esc(r.sched_status)}</span>
          </div>
          <div class="title">${esc(r.disp_title)}</div>
          ${r.disp_subtitle ? `<div class="sub">${esc(r.disp_subtitle)}</div>` : ''}
          <div class="sub">${fmtTime(r.start)}</div>
          ${ppText ? `<div class="sub" style="margin-top:4px;color:#86efac">${esc(ppText)}</div>` : ''}
        </div>
        <div class="actions">
          ${r.url ? `<button class="primary" onclick="openPlayer('${esc(r.url)}', '${esc(r.disp_title)}')">▶ Play</button>` : ''}
          ${r.url ? `<a class="ghost" style="border:1px solid var(--border);border-radius:8px;color:var(--text)" href="tvh/${esc(r.url)}" download>Download</a>` : ''}
          <button class="ghost" style="color:#fca5a5" onclick="deleteItem('${esc(r.uuid)}')">Delete</button>
        </div>
      </div>
    `;
  }).join('');
}

function openPlayer(tvhPath, title) {
  const vid = document.getElementById('playerVideo');
  document.getElementById('playerTitle').textContent = title || 'Playback';
  vid.src = 'tvh/' + tvhPath.replace(/^\/+/, '');
  document.getElementById('playerModal').showModal();
  vid.play().catch(() => {});
}

function closePlayer() {
  const vid = document.getElementById('playerVideo');
  vid.pause();
  vid.removeAttribute('src');
  vid.load();
  document.getElementById('playerModal').close();
}

function btypeLabel(btype) {
  if (btype === 1 || btype === 3) return 'New episodes only';
  if (btype === 2) return 'Repeats Only';
  return 'All Episodes';
}

function renderAutorec() {
  const grid = document.getElementById('autorecGrid');
  if (!autorecs.length) {
    grid.innerHTML = emptyBox('No series recording rules yet', 'Open any show in the guide and click "Record Series" to create a rule.');
    return;
  }
  grid.innerHTML = autorecs.map(a => {
    const pads = [];
    if (a.start_extra) pads.push(`+${a.start_extra}m early`);
    if (a.stop_extra) pads.push(`+${a.stop_extra}m late`);
    return `
      <div class="card">
        <div>
          <div class="card-head">
            ${chBadgeHtml(a.channel, 'Any Channel')}
            <span class="status-badge ${a.enabled ? 'status-completed' : 'status-muted'}">${a.enabled ? 'Enabled' : 'Paused'}</span>
          </div>
          <div class="title">${esc(a.name || a.title)}</div>
          <div class="sub">Matches: ${esc(a.title)} &bull; ${esc(btypeLabel(a.btype))}</div>
          ${pads.length ? `<div class="sub" style="margin-top:3px;color:#93c5fd">Padding: ${pads.join(', ')}</div>` : ''}
        </div>
        <div class="actions">
          <button class="ghost" onclick="openAutorecModal('${esc(a.uuid)}')">Edit Rule</button>
          <button class="ghost" style="color:#fca5a5" onclick="deleteItem('${esc(a.uuid)}')">Delete Rule</button>
        </div>
      </div>
    `;
  }).join('');
}

function openAutorecModal(uuid) {
  const a = autorecs.find(x => x.uuid === uuid);
  if (!a) return;
  document.getElementById('arUuid').value = a.uuid;
  document.getElementById('arTitle').value = a.title || a.name || '';
  document.getElementById('arEnabled').value = a.enabled ? '1' : '0';
  document.getElementById('arChannel').value = a.channel || '';
  document.getElementById('arBtype').value = String((a.btype === 3 ? 1 : a.btype) ?? 0);
  document.getElementById('arPadStart').value = String(a.start_extra || 0);
  document.getElementById('arPadStop').value = String(a.stop_extra || 0);
  document.getElementById('autorecModal').showModal();
}

async function saveAutorec() {
  try {
    await api('api/dvr/autorec_update', 'POST', {
      uuid: document.getElementById('arUuid').value,
      title: document.getElementById('arTitle').value.trim(),
      name: document.getElementById('arTitle').value.trim(),
      enabled: document.getElementById('arEnabled').value === '1',
      channel: document.getElementById('arChannel').value,
      btype: parseInt(document.getElementById('arBtype').value, 10),
      start_extra: parseInt(document.getElementById('arPadStart').value || '0', 10),
      stop_extra: parseInt(document.getElementById('arPadStop').value || '0', 10)
    });
    document.getElementById('autorecModal').close();
    toast('Series rule updated!');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

async function recordEvent(eventId, start_extra = 0, stop_extra = 0) {
  try {
    const config_uuid = document.getElementById('dvrProfile').value;
    await api('api/dvr/record_event', 'POST', { event_id: eventId, config_uuid, start_extra, stop_extra });
    toast('Recording scheduled!');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

async function updateEntryPadding(uuid, start_extra, stop_extra) {
  try {
    await api('api/dvr/entry_update', 'POST', { uuid, start_extra, stop_extra });
    toast('Recording padding updated!');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

async function recordSeries(title, channel_uuid, btype = 1, start_extra = 0, stop_extra = 0) {
  if (!title) return;
  try {
    const config_uuid = document.getElementById('dvrProfile').value;
    await api('api/dvr/record_series', 'POST', { title, channel_uuid, config_uuid, btype, start_extra, stop_extra });
    toast(`Series rule created for "${title}"`);
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

async function cancelRecording(uuid) {
  try {
    await api('api/dvr/cancel', 'POST', { uuid });
    toast('Recording canceled');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

async function deleteItem(uuid) {
  try {
    await api('api/dvr/delete', 'POST', { uuid });
    toast('Deleted');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

function openManualModal() {
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  const toLocal = d => `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  document.getElementById('mStart').value = toLocal(now);
  document.getElementById('mStop').value = toLocal(new Date(now.getTime() + 3600000));
  document.getElementById('mPadStart').value = String(userPrefs.default_pad_start || 0);
  document.getElementById('mPadStop').value = String(userPrefs.default_pad_stop || 0);
  document.getElementById('manualModal').showModal();
}

async function submitManual() {
  try {
    const start = Math.floor(new Date(document.getElementById('mStart').value).getTime() / 1000);
    const stop = Math.floor(new Date(document.getElementById('mStop').value).getTime() / 1000);
    const channel_uuid = document.getElementById('mChannel').value;
    const title = document.getElementById('mTitle').value.trim() || 'Manual Recording';
    const config_uuid = document.getElementById('dvrProfile').value;
    const start_extra = parseInt(document.getElementById('mPadStart').value || '0', 10);
    const stop_extra = parseInt(document.getElementById('mPadStop').value || '0', 10);
    if (!start || !stop || stop <= start) throw new Error('End time must be after start time');
    await api('api/dvr/record_manual', 'POST', { start, stop, channel_uuid, title, config_uuid, start_extra, stop_extra });
    document.getElementById('manualModal').close();
    toast('Manual recording scheduled!');
    loadAll();
  } catch (e) {
    toast('Failed: ' + e.message);
  }
}

(async () => {
  try {
    const me = await api('api/me');
    showApp(me.auth_mode || 'password');
    loadAll();
  } catch (_) {
    showLogin();
  }
})();
