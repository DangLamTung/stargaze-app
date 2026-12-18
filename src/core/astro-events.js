/**
 * Upcoming sky events — computed locally, nothing is hard-coded by date.
 *
 * Sources
 *  - Moon phases, eclipses, planet oppositions and elongations: computed with
 *    astronomy-engine 2.1.19 by Don Cross (MIT), vendored in lib/astronomy.min.mjs.
 *    https://github.com/cosinekitty/astronomy
 *  - Meteor showers: International Meteor Organization (IMO) 2027 Meteor Shower
 *    Calendar, Table 5 "Working list of visual meteor showers"
 *    (https://www.imo.net/files/meteor-shower/cal2027.pdf). Each shower peaks at a
 *    fixed solar longitude (λ☉, J2000), so the peak time for any year is found by
 *    searching for the moment the Sun reaches that longitude.
 */

const ASTRONOMY_URL = new URL('../../lib/astronomy.min.mjs', import.meta.url).href;
let _astro = null;
function loadAstronomy() {
  if (!_astro) _astro = import(ASTRONOMY_URL);
  return _astro;
}

/**
 * IMO 2027 working list (major showers only). lambda = solar longitude of the
 * maximum (J2000), ra/dec = radiant at maximum (degrees), zhr = zenithal hourly
 * rate, start/end = activity period as [month, day].
 */
export const METEOR_SHOWERS = [
  { code: 'QUA', name: 'Quadrantids', lambda: 283.15, ra: 230, dec: 49, v: 41, zhr: 80, start: [12, 28], end: [1, 12] },
  { code: 'LYR', name: 'Lyrids', lambda: 32.32, ra: 271, dec: 34, v: 49, zhr: 18, start: [4, 14], end: [4, 30] },
  { code: 'ETA', name: 'η-Aquariids', lambda: 45.5, ra: 338, dec: -1, v: 66, zhr: 50, start: [4, 19], end: [5, 28] },
  {
    code: 'SDA',
    name: 'Southern δ-Aquariids',
    lambda: 128,
    ra: 340,
    dec: -16,
    v: 41,
    zhr: 25,
    start: [7, 12],
    end: [8, 23],
  },
  { code: 'CAP', name: 'α-Capricornids', lambda: 128, ra: 307, dec: -10, v: 23, zhr: 5, start: [7, 3], end: [8, 15] },
  { code: 'PER', name: 'Perseids', lambda: 140.0, ra: 48, dec: 58, v: 59, zhr: 110, start: [7, 17], end: [8, 24] },
  { code: 'DRA', name: 'Draconids', lambda: 195.4, ra: 263, dec: 56, v: 20, zhr: 5, start: [10, 6], end: [10, 10] },
  { code: 'ORI', name: 'Orionids', lambda: 208, ra: 95, dec: 16, v: 66, zhr: 20, start: [10, 2], end: [11, 7] },
  { code: 'STA', name: 'Southern Taurids', lambda: 223, ra: 52, dec: 15, v: 27, zhr: 7, start: [9, 20], end: [11, 20] },
  {
    code: 'NTA',
    name: 'Northern Taurids',
    lambda: 230,
    ra: 58,
    dec: 22,
    v: 29,
    zhr: 5,
    start: [10, 20],
    end: [12, 10],
  },
  { code: 'LEO', name: 'Leonids', lambda: 235.27, ra: 152, dec: 22, v: 71, zhr: 15, start: [11, 6], end: [11, 30] },
  { code: 'GEM', name: 'Geminids', lambda: 262.2, ra: 112, dec: 33, v: 35, zhr: 150, start: [12, 4], end: [12, 20] },
  { code: 'URS', name: 'Ursids', lambda: 270.7, ra: 217, dec: 76, v: 33, zhr: 10, start: [12, 17], end: [12, 26] },
];

const DAY_MS = 86400000;
const OUTER_PLANETS = ['Mars', 'Jupiter', 'Saturn', 'Uranus', 'Neptune'];
const INNER_PLANETS = ['Mercury', 'Venus'];

function norm360(x) {
  return ((x % 360) + 360) % 360;
}

let _eqjToEcl = null;
/**
 * Solar longitude λ☉ in degrees on the J2000 mean ecliptic (the frame IMO uses).
 * Note: astronomy-engine's Ecliptic() returns the ecliptic *of date*, which is
 * ~0.38° (≈9 h of solar motion) off in 2027, so rotate EQJ -> ECL explicitly.
 */
function solarLongitudeJ2000(A, time) {
  if (!_eqjToEcl) _eqjToEcl = A.Rotation_EQJ_ECL();
  const ecl = A.RotateVector(_eqjToEcl, A.GeoVector(A.Body.Sun, time, true));
  return A.SphereFromVector(ecl).lon;
}

/** Next moment after `from` when the Sun reaches solar longitude `lambda`. */
function searchSolarLongitude(A, lambda, from) {
  const t0 = A.MakeTime(from);
  // The Sun moves ~0.9856°/day; start a short window before the estimate.
  const dist = norm360(lambda - solarLongitudeJ2000(A, t0));
  const guess = t0.AddDays(dist / 0.9856);
  const f = t => {
    let d = solarLongitudeJ2000(A, t) - lambda;
    if (d > 180) d -= 360;
    if (d < -180) d += 360;
    return d;
  };
  return A.Search(f, guess.AddDays(-4), guess.AddDays(4));
}

/** Highest altitude a radiant (or any fixed point) reaches from latitude `lat`. */
function maxAltitude(lat, dec) {
  return 90 - Math.abs(lat - dec);
}

function moonLitFraction(A, date) {
  return A.Illumination(A.Body.Moon, A.MakeTime(date)).phase_fraction;
}

function moonAltitude(A, date, observer) {
  const t = A.MakeTime(date);
  const eq = A.Equator(A.Body.Moon, t, observer, true, true);
  return A.Horizon(t, observer, eq.ra, eq.dec, 'normal').altitude;
}

function sunAltitude(A, date, observer) {
  const t = A.MakeTime(date);
  const eq = A.Equator(A.Body.Sun, t, observer, true, true);
  return A.Horizon(t, observer, eq.ra, eq.dec, 'normal').altitude;
}

function meteorEvents(A, from, until, lat) {
  const out = [];
  for (const s of METEOR_SHOWERS) {
    // Search from a few days back so a peak happening right now is included.
    let t = searchSolarLongitude(A, s.lambda, new Date(from.getTime() - 2 * DAY_MS));
    while (t && t.date <= until) {
      const peak = t.date;
      if (peak >= new Date(from.getTime() - 2 * DAY_MS)) {
        const radiantMax = maxAltitude(lat, s.dec);
        const moon = moonLitFraction(A, peak);
        out.push({
          id: `meteor-${s.code}-${peak.getUTCFullYear()}`,
          type: 'meteor',
          icon: '☄️',
          title: `${s.name} peak`,
          date: peak,
          zhr: s.zhr,
          moonLit: moon,
          radiantMaxAlt: radiantMax,
          active: s,
          visible: radiantMax > 10,
          detail:
            `Up to ~${s.zhr} meteors/hour under ideal dark skies. ` +
            (radiantMax > 10
              ? `Radiant climbs to ${Math.round(radiantMax)}° here.`
              : 'Radiant stays too low at this latitude.') +
            ` Moon ${Math.round(moon * 100)}% lit.`,
          source: 'IMO 2027 calendar',
        });
      }
      t = searchSolarLongitude(A, s.lambda, new Date(peak.getTime() + 300 * DAY_MS));
    }
  }
  return out;
}

function moonPhaseEvents(A, from, until) {
  const out = [];
  let q = A.SearchMoonQuarter(A.MakeTime(from));
  const limit = Math.min(until.getTime(), from.getTime() + 62 * DAY_MS);
  while (q && q.time.date.getTime() <= limit) {
    if (q.quarter === 0 || q.quarter === 2) {
      const isNew = q.quarter === 0;
      out.push({
        id: `moon-${q.quarter}-${q.time.date.toISOString().slice(0, 10)}`,
        type: 'moon',
        icon: isNew ? '🌑' : '🌕',
        title: isNew ? 'New Moon' : 'Full Moon',
        date: q.time.date,
        visible: true,
        detail: isNew
          ? 'Darkest skies of the month: the best nights for the Milky Way and faint galaxies.'
          : 'Bright moonlight all night washes out faint stars. Good for the Moon itself.',
        source: 'astronomy-engine',
      });
    }
    q = A.NextMoonQuarter(q);
  }
  return out;
}

function lunarEclipseEvents(A, from, until, observer) {
  const out = [];
  let e = A.SearchLunarEclipse(A.MakeTime(from));
  while (e && e.peak.date <= until) {
    const peak = e.peak.date;
    const alt = moonAltitude(A, peak, observer);
    const kind = String(e.kind);
    const kindLabel = kind.charAt(0).toUpperCase() + kind.slice(1);
    out.push({
      id: `lunar-${peak.toISOString().slice(0, 10)}`,
      type: 'eclipse',
      icon: '🌘',
      title: `${kindLabel} lunar eclipse`,
      date: peak,
      visible: alt > 0,
      detail:
        (alt > 0
          ? `Moon is ${Math.round(alt)}° above your horizon at mid-eclipse.`
          : 'Moon is below your horizon at mid-eclipse.') +
        (kind === 'penumbral' ? ' Penumbral eclipses only dim the Moon slightly.' : '') +
        (e.sd_total > 0 ? ` Totality lasts about ${Math.round(e.sd_total * 2)} min.` : ''),
      source: 'astronomy-engine',
    });
    e = A.NextLunarEclipse(e.peak);
  }
  return out;
}

function solarEclipseEvents(A, from, until, observer) {
  const out = [];
  const seen = new Set();
  // Eclipses that can be seen from this location (partial, annular or total).
  let le = A.SearchLocalSolarEclipse(A.MakeTime(from), observer);
  while (le && le.peak.time.date <= until) {
    const peak = le.peak.time.date;
    seen.add(peak.toISOString().slice(0, 10));
    const kind = String(le.kind);
    const up = le.peak.altitude > 0;
    out.push({
      id: `solar-${peak.toISOString().slice(0, 10)}`,
      type: 'eclipse',
      icon: '🌒',
      title: up ? `Solar eclipse (${kind} from here)` : 'Solar eclipse',
      date: peak,
      visible: up,
      detail: up
        ? `Sun ${Math.round(le.peak.altitude)}° up at maximum, ${Math.round(le.obscuration * 100)}% of its disc covered. Never look at the Sun without certified eclipse glasses.`
        : 'Happens while the Sun is below your horizon, so it cannot be seen from here.',
      source: 'astronomy-engine',
    });
    le = A.NextLocalSolarEclipse(le.peak.time, observer);
  }
  // Other solar eclipses on Earth, listed as not visible from here.
  let ge = A.SearchGlobalSolarEclipse(A.MakeTime(from));
  while (ge && ge.peak.date <= until) {
    const day = ge.peak.date.toISOString().slice(0, 10);
    if (!seen.has(day)) {
      const kind = String(ge.kind);
      out.push({
        id: `solar-${day}`,
        type: 'eclipse',
        icon: '🌒',
        title: `${kind.charAt(0).toUpperCase() + kind.slice(1)} solar eclipse`,
        date: ge.peak.date,
        visible: false,
        detail:
          ge.latitude != null
            ? `Not visible from here. Greatest eclipse near ${ge.latitude.toFixed(0)}°, ${ge.longitude.toFixed(0)}°.`
            : 'Not visible from here.',
        source: 'astronomy-engine',
      });
    }
    ge = A.NextGlobalSolarEclipse(ge.peak);
  }
  return out;
}

function planetEvents(A, from, until) {
  const out = [];
  const t0 = A.MakeTime(from);
  for (const name of OUTER_PLANETS) {
    const t = A.SearchRelativeLongitude(A.Body[name], 0, t0);
    if (t && t.date <= until) {
      const elong = A.Elongation(A.Body[name], t);
      out.push({
        id: `opp-${name}-${t.date.toISOString().slice(0, 10)}`,
        type: 'planet',
        icon: '🪐',
        title: `${name} at opposition`,
        date: t.date,
        visible: true,
        detail: `${name} is opposite the Sun: up all night, closest and brightest for the year (${elong.elongation.toFixed(0)}° from the Sun).`,
        source: 'astronomy-engine',
      });
    }
  }
  for (const name of INNER_PLANETS) {
    let t = t0;
    for (let i = 0; i < 4; i++) {
      const ev = A.SearchMaxElongation(A.Body[name], t);
      if (!ev || ev.time.date > until) break;
      const evening = ev.visibility === 'evening';
      out.push({
        id: `elong-${name}-${ev.time.date.toISOString().slice(0, 10)}`,
        type: 'planet',
        icon: name === 'Venus' ? '✨' : '☿️',
        title: `${name} at greatest ${evening ? 'eastern' : 'western'} elongation`,
        date: ev.time.date,
        visible: true,
        detail: `${name} is ${ev.elongation.toFixed(0)}° from the Sun. Look ${evening ? 'west after sunset' : 'east before sunrise'}.`,
        source: 'astronomy-engine',
      });
      t = ev.time.AddDays(10);
    }
  }
  return out;
}

/**
 * List sky events between `from` and `from + days`, sorted by date.
 * @param {{lat:number, lon:number, from?:Date, days?:number, elevation?:number}} opts
 */
export async function getUpcomingEvents({ lat, lon, from = new Date(), days = 365, elevation = 0 }) {
  const A = await loadAstronomy();
  const until = new Date(from.getTime() + days * DAY_MS);
  const observer = new A.Observer(lat, lon, elevation || 0);
  const groups = [
    () => meteorEvents(A, from, until, lat),
    () => moonPhaseEvents(A, from, until),
    () => lunarEclipseEvents(A, from, until, observer),
    () => solarEclipseEvents(A, from, until, observer),
    () => planetEvents(A, from, until),
  ];
  const events = [];
  for (const g of groups) {
    try {
      events.push(...g());
    } catch (err) {
      console.warn('[events] calculation failed:', err);
    }
  }
  // Is it dark at the event time? (useful for meteor peaks and eclipses)
  for (const ev of events) {
    try {
      ev.sunAlt = sunAltitude(A, ev.date, observer);
    } catch (_) {
      ev.sunAlt = null;
    }
  }
  return events.sort((a, b) => a.date - b.date);
}
