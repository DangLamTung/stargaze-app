/**
 * "Upcoming Sky Events" panel + the quick-jump section nav of the info panel.
 * The astronomy library (~44 KB gzipped) is only loaded once a location is shown.
 */

const PAGE_SIZE = 8;
const ui = { filter: 'all', visibleOnly: false, shown: PAGE_SIZE, events: [], tz: undefined, reqId: 0 };

const esc = v =>
  String(v ?? '').replace(
    /[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );

function validTimeZone(tz) {
  if (!tz) return undefined;
  try {
    new Intl.DateTimeFormat('en-GB', { timeZone: tz });
    return tz;
  } catch (_) {
    return undefined;
  }
}

function fmt(date, opts) {
  return new Intl.DateTimeFormat('en-GB', { timeZone: ui.tz, ...opts }).format(date);
}

/** Calendar-day difference in the location's time zone ("today", "in 3 days"). */
function relativeDay(date) {
  const day = d => fmt(d, { year: 'numeric', month: '2-digit', day: '2-digit' }).split('/').reverse().join('-');
  const diff = Math.round((Date.parse(day(date)) - Date.parse(day(new Date()))) / 86400000);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Tomorrow';
  if (diff === -1) return 'Yesterday';
  if (diff < 0) return `${-diff} days ago`;
  if (diff < 45) return `in ${diff} days`;
  return `in ${Math.round(diff / 30.4)} months`;
}

function badgesFor(ev) {
  const b = [];
  if (ev.type === 'meteor') {
    b.push(`<span class="ev-badge">ZHR ${ev.zhr}</span>`);
    const moonPct = Math.round(ev.moonLit * 100);
    const tone = moonPct <= 30 ? 'good' : moonPct >= 70 ? 'bad' : 'mid';
    b.push(`<span class="ev-badge ev-${tone}">Moon ${moonPct}%</span>`);
  }
  if (!ev.visible) b.push('<span class="ev-badge ev-muted">Not visible here</span>');
  else if (ev.sunAlt != null && ev.sunAlt < -12 && (ev.type === 'eclipse' || ev.type === 'meteor'))
    b.push('<span class="ev-badge ev-good">Dark sky at peak</span>');
  return b.join('');
}

function renderList() {
  const list = document.getElementById('events-list');
  const more = document.getElementById('events-more');
  if (!list) return;
  const items = ui.events.filter(
    ev => (ui.filter === 'all' || ev.type === ui.filter) && (!ui.visibleOnly || ev.visible),
  );
  if (!items.length) {
    list.innerHTML = '<li class="events-empty">No events of this kind in the next 12 months.</li>';
    more?.classList.add('hidden');
    return;
  }
  list.innerHTML = items
    .slice(0, ui.shown)
    .map(ev => {
      const time = fmt(ev.date, { hour: '2-digit', minute: '2-digit', hour12: false });
      return `
      <li class="event-item event-${ev.type}${ev.visible ? '' : ' is-dim'}">
        <div class="event-date" aria-hidden="true">
          <span class="event-day">${fmt(ev.date, { day: 'numeric' })}</span>
          <span class="event-month">${fmt(ev.date, { month: 'short' })}</span>
        </div>
        <div class="event-body">
          <div class="event-title"><span class="event-icon">${ev.icon}</span>${esc(ev.title)}</div>
          <div class="event-when">${fmt(ev.date, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' })} · ${time} · ${relativeDay(ev.date)}</div>
          <p class="event-detail">${esc(ev.detail)}</p>
          <div class="event-badges">${badgesFor(ev)}</div>
        </div>
      </li>`;
    })
    .join('');
  more?.classList.toggle('hidden', items.length <= ui.shown);
}

let wired = false;
function wireControls() {
  if (wired) return;
  wired = true;
  document.querySelectorAll('.events-filters .chip').forEach(btn => {
    btn.addEventListener('click', () => {
      ui.filter = btn.dataset.filter;
      ui.shown = PAGE_SIZE;
      document.querySelectorAll('.events-filters .chip').forEach(b => {
        const on = b === btn;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      renderList();
    });
  });
  document.getElementById('events-visible-only')?.addEventListener('change', e => {
    ui.visibleOnly = e.target.checked;
    ui.shown = PAGE_SIZE;
    renderList();
  });
  document.getElementById('events-more')?.addEventListener('click', () => {
    ui.shown += PAGE_SIZE;
    renderList();
  });
}

/** Render events for the selected location. Safe to call on every location change. */
export async function renderEventsPanel(state) {
  const loc = state?.location;
  const list = document.getElementById('events-list');
  if (!loc || !list) return;
  wireControls();
  const reqId = ++ui.reqId;
  ui.tz = validTimeZone(state.weatherData?.timezone);
  // Never show the previous location's events while the new ones are computed.
  ui.events = [];
  list.innerHTML = '<li class="events-empty">Calculating…</li>';
  try {
    const { getUpcomingEvents } = await import('../core/astro-events.js');
    // ~70 ms of maths: let the weather panels paint first
    await new Promise(r =>
      window.requestIdleCallback ? requestIdleCallback(r, { timeout: 1500 }) : setTimeout(r, 50),
    );
    if (reqId !== ui.reqId) return;
    const events = await getUpcomingEvents({
      lat: loc.latitude,
      lon: loc.longitude,
      elevation: state.weatherData?.elevation || 0,
      days: 365,
    });
    if (reqId !== ui.reqId) return; // a newer location was picked meanwhile
    ui.events = events;
    ui.shown = PAGE_SIZE;
    renderList();
  } catch (err) {
    console.error('[events] failed', err);
    if (reqId === ui.reqId) list.innerHTML = '<li class="events-empty">Could not calculate events.</li>';
  }
}

/** Quick-jump nav at the top of the info panel; highlights the section in view. */
export function initPanelNav() {
  const nav = document.getElementById('panel-nav');
  const panel = document.getElementById('info-panel');
  if (!nav || !panel) return;
  const links = [...nav.querySelectorAll('a[href^="#"]')];

  nav.addEventListener('click', e => {
    const a = e.target.closest('a[href^="#"]');
    if (!a) return;
    const target = document.getElementById(a.getAttribute('href').slice(1));
    if (!target) return;
    e.preventDefault();
    const navH = nav.offsetHeight + 8;
    const top = target.getBoundingClientRect().top - panel.getBoundingClientRect().top + panel.scrollTop - navH;
    const smooth = !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    panel.scrollTo({ top, behavior: smooth ? 'smooth' : 'auto' });
  });

  if (!('IntersectionObserver' in window)) return;
  const visible = new Map();
  const io = new IntersectionObserver(
    entries => {
      for (const en of entries) visible.set(en.target.id, en.isIntersecting ? en.intersectionRatio : 0);
      let best = null;
      let bestRatio = 0;
      for (const a of links) {
        const id = a.getAttribute('href').slice(1);
        const r = visible.get(id) || 0;
        if (r > bestRatio) {
          best = a;
          bestRatio = r;
        }
      }
      links.forEach(a => a.classList.toggle('is-active', a === best));
    },
    { root: panel, threshold: [0, 0.25, 0.5, 1] },
  );
  for (const a of links) {
    const el = document.getElementById(a.getAttribute('href').slice(1));
    if (el) io.observe(el);
  }
}

/** Hide nav links whose section is hidden (e.g. Tide for inland places). */
export function syncPanelNav() {
  document.querySelectorAll('#panel-nav a[href^="#"]').forEach(a => {
    const el = document.getElementById(a.getAttribute('href').slice(1));
    const hidden = !el || el.classList.contains('hidden') || getComputedStyle(el).display === 'none';
    a.hidden = hidden;
  });
}
