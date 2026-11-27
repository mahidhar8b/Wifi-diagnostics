/* Dashboard front end.
 *
 * Plain browser JavaScript -- no framework, no build step, nothing to compile.
 * The whole job is: ask Flask for JSON, put the numbers on the page, redraw
 * four charts. Everything below is in that order.
 */

'use strict';

const REFRESH_MS = 15000;   // how often to re-fetch while the page is open
const STALE_AFTER_S = 90;   // last sample older than this = logger may be down
const BROKEN_AFTER_S = 600;

let currentRange = 'hour';
const charts = {};

/* ---------------------------------------------------------------------------
 * Theme
 *
 * Chart.js draws on a canvas, so it cannot use CSS variables directly -- it
 * needs actual colour strings. We read them out of the stylesheet instead of
 * repeating the hex codes here, so the charts and the page can never disagree,
 * and the dark theme needs no JavaScript of its own.
 * ------------------------------------------------------------------------ */
function theme() {
  const styles = getComputedStyle(document.documentElement);
  const read = (name) => styles.getPropertyValue(name).trim();
  return {
    gateway: read('--series-gateway'),
    internet: read('--series-internet'),
    signal: read('--series-signal'),
    others: read('--series-others'),
    ours: read('--series-ours'),
    text: read('--text-secondary'),
    muted: read('--text-muted'),
    grid: read('--gridline'),
    surface: read('--surface'),
  };
}

/* --------------------------------------------------------------------------
 * Small helpers
 * ------------------------------------------------------------------------ */
const el = (id) => document.getElementById(id);
const setText = (id, value) => { el(id).textContent = value; };

function formatAge(seconds) {
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} d ago`;
}

/* Timestamps arrive as "2026-08-28T19:15:12Z". The trailing Z means UTC, so
 * the browser converts to the viewer's own timezone automatically. */
function formatTime(iso, range) {
  const when = new Date(iso);
  if (range === 'week') {
    return when.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' });
  }
  return when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function describeBucket(seconds) {
  if (!seconds) return 'every sample';
  if (seconds < 3600) return `${seconds / 60}-minute averages`;
  return `${seconds / 3600}-hour averages`;
}

/* --------------------------------------------------------------------------
 * Chart setup
 *
 * One shared options object, so the four charts are visually consistent by
 * construction rather than by remembering to copy settings around.
 * ------------------------------------------------------------------------ */
function baseOptions(colors, yLabel, yMax) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,                     // redrawing every 15s should not wobble
    /* Hovering anywhere on the chart shows every series at that moment, which
     * is the whole point of putting gateway and internet on one axis. */
    interaction: { mode: 'index', intersect: false },
    plugins: {
      legend: {
        display: false,                   // switched on per chart when >1 series
        position: 'bottom',
        labels: { color: colors.text, boxWidth: 10, boxHeight: 10, usePointStyle: false },
      },
      tooltip: {
        backgroundColor: colors.surface,
        titleColor: colors.text,
        bodyColor: colors.text,
        borderColor: colors.grid,
        borderWidth: 1,
        padding: 10,
        displayColors: true,
      },
    },
    scales: {
      x: {
        grid: { display: false },
        border: { color: colors.grid },
        ticks: { color: colors.muted, maxTicksLimit: 8, autoSkip: true, maxRotation: 0 },
      },
      y: {
        beginAtZero: true,
        max: yMax,
        title: { display: true, text: yLabel, color: colors.muted },
        grid: { color: colors.grid },
        border: { display: false },
        ticks: { color: colors.muted, maxTicksLimit: 6 },
      },
    },
  };
}

function lineDataset(label, color, data) {
  return {
    label,
    data,
    borderColor: color,
    backgroundColor: color,
    borderWidth: 2,          // thin marks; the data is the ink
    pointRadius: 0,          // a point per sample would be a solid smear
    pointHoverRadius: 4,
    tension: 0.2,
    spanGaps: false,         // a gap in the data draws as a gap, not a guess
  };
}

function renderChart(key, canvasId, datasets, labels, yLabel, yMax, showLegend) {
  const colors = theme();
  const options = baseOptions(colors, yLabel, yMax);
  options.plugins.legend.display = showLegend;

  if (charts[key]) {
    charts[key].destroy();     // simpler and fast enough at this size
  }
  charts[key] = new Chart(el(canvasId), {
    type: 'line',
    data: { labels, datasets },
    options,
  });
}

/* --------------------------------------------------------------------------
 * Current status
 * ------------------------------------------------------------------------ */
async function loadStatus() {
  const response = await fetch('/api/status');
  const payload = await response.json();

  if (!payload.database || !payload.status) {
    el('empty-state').hidden = false;
    el('dashboard').hidden = true;
    setText('network-line', 'waiting for the first sample');
    return null;
  }

  el('empty-state').hidden = true;
  el('dashboard').hidden = false;

  const s = payload.status;
  const connected = s.status === 'connected';

  setText('network-line', connected
    ? `Connected to ${s.ssid}`
    : `Adapter is ${s.status.replace('_', ' ')}`);

  /* Freshness. Three states, each with words as well as a colour. */
  const age = s.age_seconds;
  const dot = el('freshness-dot');
  dot.className = 'dot ' + (age > BROKEN_AFTER_S ? 'broken' : age > STALE_AFTER_S ? 'stale' : 'live');
  setText('freshness-text', age > STALE_AFTER_S
    ? `last sample ${formatAge(age)} - is the logger running?`
    : `updated ${formatAge(age)}`);
  el('freshness').hidden = false;

  setText('tile-ssid', s.ssid || '--');
  setText('tile-bssid', s.bssid || '');

  setText('tile-signal', s.signal_percent === null ? '--' : `${s.signal_percent}%`);
  /* The tilde marks an estimate: a dBm converted from the percentage rather
   * than one the adapter actually reported. */
  setText('tile-signal-dbm', s.signal_dbm === null
    ? ''
    : `${s.signal_dbm_measured ? '' : '~'}${s.signal_dbm} dBm${s.signal_dbm_measured ? '' : ' (estimated)'}`);

  setText('tile-channel', s.channel === null ? '--' : String(s.channel));
  setText('tile-radio', [s.band_ghz ? `${s.band_ghz} GHz` : null, s.radio_type].filter(Boolean).join(' - '));

  const latency = (ms) => (ms === null || ms === undefined ? 'lost' : `${ms} ms`);
  const loss = (percent) => (percent === null ? '' : percent > 0 ? `${percent}% packet loss` : 'no loss');

  setText('tile-gateway', latency(s.gateway_avg_ms));
  setText('tile-gateway-loss', loss(s.gateway_loss_percent));
  setText('tile-internet', latency(s.internet_avg_ms));
  setText('tile-internet-loss', loss(s.internet_loss_percent));

  setText('tile-dns', s.dns_resolved ? `${Math.round(s.dns_ms)} ms` : 'failed');
  setText('tile-dns-note', s.dns_hostname
    ? `${s.dns_hostname}${s.dns_likely_cached ? ' (cached)' : ''}`
    : '');

  const warnings = el('warnings');
  warnings.textContent = s.warnings || '';
  warnings.hidden = !s.warnings;

  const summary = payload.summary;
  setText('footer', summary && summary.samples
    ? `${summary.samples.toLocaleString()} samples logged, from ${formatTime(summary.first_sample, 'week')} to ${formatTime(summary.last_sample, 'week')}.`
    : '');

  return payload;
}

/* --------------------------------------------------------------------------
 * Time-series charts
 * ------------------------------------------------------------------------ */
async function loadHistory() {
  const response = await fetch(`/api/history?range=${currentRange}`);
  const payload = await response.json();
  const points = payload.points || [];
  const colors = theme();

  const labels = points.map((p) => formatTime(p.bucket, payload.range));
  const pick = (key) => points.map((p) => p[key]);

  /* Say plainly what is on screen. An averaged chart and a raw one look
   * identical, and confusing the two is how people conclude things the data
   * does not support. */
  const bucketNote = describeBucket(payload.bucket_seconds);
  setText('coverage', points.length
    ? `${points.length} points - ${bucketNote}`
    : 'no samples in this range yet');

  el('note-signal').textContent =
    `Higher is better. Gaps mean the adapter was disconnected. Showing ${bucketNote}.`;
  el('note-latency').textContent =
    'Gateway is the WiFi hop to your router. Internet is that hop plus everything beyond it. '
    + (payload.bucket_seconds ? 'Lines are averages within each bucket.' : 'Every sample is shown.');
  el('note-loss').textContent = payload.bucket_seconds
    ? 'Anything above zero means packets went missing. Showing the WORST moment in each bucket, '
      + 'because averaging would hide a short outage.'
    : 'Anything above zero means packets went missing.';

  renderChart('signal', 'chart-signal',
    [lineDataset('Signal', colors.signal, pick('signal_percent'))],
    labels, 'percent', 100, false);   // one series: the title names it, no legend

  renderChart('latency', 'chart-latency', [
    lineDataset('Gateway (router)', colors.gateway, pick('gateway_avg_ms')),
    lineDataset('Internet (1.1.1.1)', colors.internet, pick('internet_avg_ms')),
  ], labels, 'milliseconds', undefined, true);

  renderChart('loss', 'chart-loss', [
    lineDataset('Gateway', colors.gateway, pick('gateway_loss_percent')),
    lineDataset('Internet', colors.internet, pick('internet_loss_percent')),
  ], labels, 'percent lost', 100, true);
}

/* --------------------------------------------------------------------------
 * Airwaves: who else is on which channel
 * ------------------------------------------------------------------------ */
async function loadChannels() {
  const response = await fetch('/api/channels');
  const payload = await response.json();
  const colors = theme();
  const channels = payload.channels || [];
  const ours = payload.our_channel;

  el('note-channels').textContent = channels.length
    ? `Radios heard on each channel across ${payload.scans_merged} scans in the last `
      + `${payload.window_minutes} minutes.` + (ours ? ` You are on channel ${ours}.` : '')
    : 'No scan data yet.';

  if (charts.channels) charts.channels.destroy();
  charts.channels = new Chart(el('chart-channels'), {
    type: 'bar',
    data: {
      labels: channels.map((c) => `ch ${c.channel}`),
      datasets: [{
        label: 'radios on this channel',
        data: channels.map((c) => c.radios),
        /* Two categories, not a rank: your channel versus everyone else.
         * The table below and the caption say which is which, so the colour
         * is never the only thing carrying the meaning. */
        backgroundColor: channels.map((c) => (c.channel === ours ? colors.ours : colors.others)),
        borderRadius: 4,
        borderSkipped: 'bottom',   // round the data end, keep the baseline flat
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: colors.surface,
          titleColor: colors.text,
          bodyColor: colors.text,
          borderColor: colors.grid,
          borderWidth: 1,
          padding: 10,
          callbacks: {
            afterBody: (items) => {
              const channel = channels[items[0].dataIndex];
              const parts = [`${channel.band_ghz} GHz`];
              if (channel.channel === ours) parts.push('this is your channel');
              return parts.join(' - ');
            },
          },
        },
      },
      scales: {
        x: { grid: { display: false }, border: { color: colors.grid }, ticks: { color: colors.muted } },
        y: {
          beginAtZero: true,
          title: { display: true, text: 'radios', color: colors.muted },
          grid: { color: colors.grid },
          border: { display: false },
          ticks: { color: colors.muted, precision: 0, maxTicksLimit: 6 },
        },
      },
    },
  });

  /* The table is also the accessible alternative to the bar chart: the same
   * numbers, readable without seeing colour at all. */
  const body = el('networks-table').querySelector('tbody');
  body.innerHTML = '';
  (payload.networks || []).forEach((network) => {
    const row = document.createElement('tr');
    if (network.channel === ours) row.className = 'ours';

    const name = document.createElement('td');
    if (network.ssid) {
      name.textContent = network.ssid;
    } else {
      const hidden = document.createElement('span');
      hidden.className = 'hidden-ssid';
      hidden.textContent = 'hidden network';
      name.appendChild(hidden);
    }
    if (network.channel === ours) {
      const badge = document.createElement('span');
      badge.className = 'badge';
      badge.textContent = 'your channel';
      name.appendChild(badge);
    }

    row.appendChild(name);
    [
      network.signal_percent === null ? '--' : `${network.signal_percent}%`,
      network.channel === null ? '--' : network.channel,
      network.band_ghz === null ? '--' : `${network.band_ghz} GHz`,
    ].forEach((value, index) => {
      const cell = document.createElement('td');
      cell.className = index < 3 ? 'num' : '';
      cell.textContent = value;
      row.appendChild(cell);
    });

    const radio = document.createElement('td');
    radio.textContent = network.radio_type || '--';
    row.appendChild(radio);

    body.appendChild(row);
  });
}

/* --------------------------------------------------------------------------
 * Wiring
 * ------------------------------------------------------------------------ */
async function refresh() {
  const status = await loadStatus();
  if (!status) return;             // no database yet; nothing to chart
  await Promise.all([loadHistory(), loadChannels(), loadFindings()]);
}

document.querySelectorAll('.range').forEach((button) => {
  button.addEventListener('click', () => {
    currentRange = button.dataset.range;
    document.querySelectorAll('.range').forEach((other) => {
      other.setAttribute('aria-pressed', String(other === button));
    });
    loadHistory();
  });
});

/* Redraw when the operating system switches between light and dark, so the
 * canvas colours follow the rest of the page instead of staying behind. */
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', refresh);

refresh();
setInterval(refresh, REFRESH_MS);

/* --------------------------------------------------------------------------
 * Findings (Phase 5)
 *
 * The analysis has already decided what can honestly be said; this only
 * renders it. No thresholds and no judgements live here -- putting any in
 * would mean the page could claim something the statistics never backed.
 * ------------------------------------------------------------------------ */
const CONFIDENCE_WORDS = {
  supported: 'supported',
  tentative: 'tentative',
  none: 'no pattern',
  insufficient: 'need more data',
};

async function loadFindings() {
  const response = await fetch('/api/findings');
  const payload = await response.json();
  if (!payload.database) return;

  const c = payload.coverage || {};
  renderVerdict(payload);
  renderFixes(payload.fixes || []);

  setText('findings-coverage', c.samples
    ? `Based on ${c.samples.toLocaleString()} samples over ${c.span_hours} hours `
      + `(${c.days} calendar day${c.days === 1 ? '' : 's'}), in ${payload.blocks_analysed} five-minute blocks.`
    : 'No samples yet.');

  const list = el('finding-list');
  list.innerHTML = '';
  (payload.findings || []).forEach((finding) => {
    const item = document.createElement('li');
    item.className = `finding ${finding.confidence}`;

    const headline = document.createElement('div');
    headline.className = 'finding-headline';

    const badge = document.createElement('span');
    badge.className = 'confidence';
    badge.textContent = CONFIDENCE_WORDS[finding.confidence] || finding.confidence;

    const text = document.createElement('span');
    text.textContent = finding.headline;

    headline.append(badge, text);

    const detail = document.createElement('p');
    detail.className = 'finding-detail';
    detail.textContent = finding.detail;

    item.append(headline, detail);
    list.appendChild(item);
  });

  renderEvents(payload.events || []);
}

function renderEvents(events) {
  const card = el('events-card');
  card.hidden = events.length === 0;
  if (!events.length) return;

  setText('events-note',
    `${events.length} period${events.length === 1 ? '' : 's'} where something was wrong, newest first. `
    + 'The cause is what the readings looked like at the time, not a certainty.');

  const body = el('events-table').querySelector('tbody');
  body.innerHTML = '';

  events.slice(0, 25).forEach((event) => {
    const row = document.createElement('tr');
    const when = new Date(event.started_at);

    /* Show the single reading that best explains the verdict, rather than
     * every number -- a row of six figures is not a diagnosis. */
    const w = event.worst || {};
    let worst = '--';
    if (event.category === 'disconnected') worst = 'no connection';
    else if (event.category === 'dns') worst = `DNS ${Math.round(w.max_dns_ms)} ms`;
    else if (event.category === 'upstream') worst = `internet ${Math.round(w.max_internet_ms)} ms`;
    else if (event.category === 'weak_signal') worst = `signal ${w.min_signal_percent}%`;
    else if (w.max_gateway_ms != null) worst = `router ${Math.round(w.max_gateway_ms)} ms`;
    if (w.max_loss_percent > 0) worst += `, ${w.max_loss_percent}% loss`;

    [
      when.toLocaleString([], { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }),
      event.duration_text,
      event.label,
      worst,
    ].forEach((value) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.appendChild(cell);
    });
    body.appendChild(row);
  });
}


/* --------------------------------------------------------------------------
 * The verdict and the fix list
 *
 * All the judgement happens in Python. This only renders what the analysis
 * decided -- no thresholds, no ranking, no wording choices here. If any of
 * that leaked into the browser, the page could claim something the
 * statistics never supported.
 * ------------------------------------------------------------------------ */
const CERTAINTY_WORDS = {
  certain: 'measured',
  likely: 'likely',
  unknown: 'cause unconfirmed',
};

function renderVerdict(payload) {
  const verdict = payload.verdict;
  const section = el('verdict');
  if (!verdict || !verdict.headline) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  const allClear = (payload.fixes || []).every((f) => f.bad_samples === 0);
  section.classList.toggle('all-clear', allClear);
  setText('verdict-headline', verdict.headline);
  setText('verdict-detail', verdict.detail || '');
}

function renderFixes(fixes) {
  const section = el('fixes-section');
  const list = el('fix-list');
  list.innerHTML = '';

  if (!fixes.length) {
    section.hidden = true;
    return;
  }
  section.hidden = false;

  fixes.forEach((fix, index) => {
    const card = document.createElement('div');
    card.className = 'fix';

    const head = document.createElement('div');
    head.className = 'fix-head';

    const rank = document.createElement('span');
    rank.className = 'fix-rank';
    rank.textContent = index === 0 ? 'Do this first' : `Then #${index + 1}`;

    const share = document.createElement('span');
    share.className = 'fix-share';
    share.textContent = fix.bad_samples > 0
      ? `${fix.share_percent}% of samples`
      : 'preventative';

    const certainty = document.createElement('span');
    certainty.className = `fix-certainty ${fix.certainty}`;
    certainty.textContent = CERTAINTY_WORDS[fix.certainty] || fix.certainty;

    head.append(rank, share, certainty);

    const summary = document.createElement('p');
    summary.className = 'fix-summary';
    summary.textContent = fix.summary;

    const evidence = document.createElement('p');
    evidence.className = 'fix-evidence';
    evidence.textContent = fix.evidence;

    const steps = document.createElement('ol');
    steps.className = 'fix-steps';
    (fix.steps || []).forEach((step) => {
      const item = document.createElement('li');
      item.textContent = step;
      steps.appendChild(item);
    });

    card.append(head, summary, evidence, steps);

    if (fix.verify) {
      const verify = document.createElement('p');
      verify.className = 'fix-verify';
      verify.textContent = `How to check it worked: ${fix.verify}`;
      card.appendChild(verify);
    }

    list.appendChild(card);
  });
}
