/**
 * TideService — Tide prediction backed by /api/tide (Open-Meteo Marine model).
 *
 * The local harmonic model is only a last-resort fallback when the backend is
 * unreachable. It uses approximate M2/S2/K1/O1 phases anchored to lunar transit.
 *
 * Vietnam's coast has three tidal regimes:
 *   North (Gulf of Tonkin): Diurnal — 1 high, 1 low per day
 *   Central: Mixed — 1-2 of each
 *   South: Semidiurnal — 2 highs, 2 lows per day
 */

const BACKEND_TIDE_URL = '/api/tide';

// Vietnam tide reference stations with regime and max range
export const VN_TIDE_STATIONS = [
  { name: 'Hòn Dấu (Hải Phòng)', lat: 20.67, lon: 106.8, regime: 'diurnal', maxRange: 3.8 },
  { name: 'Hòn Gai (Hạ Long)', lat: 20.95, lon: 107.08, regime: 'diurnal', maxRange: 4.2 },
  { name: 'Cửa Ông', lat: 21.03, lon: 107.36, regime: 'diurnal', maxRange: 4.0 },
  { name: 'Bạch Long Vĩ', lat: 20.13, lon: 107.73, regime: 'diurnal', maxRange: 3.5 },
  { name: 'Sầm Sơn (Thanh Hóa)', lat: 19.74, lon: 105.9, regime: 'diurnal', maxRange: 3.2 },
  { name: 'Cửa Hội (Vinh)', lat: 18.75, lon: 105.73, regime: 'diurnal', maxRange: 2.8 },
  { name: 'Đà Nẵng (Tiên Sa)', lat: 16.12, lon: 108.22, regime: 'mixed', maxRange: 1.8 },
  { name: 'Thuận An (Huế)', lat: 16.55, lon: 107.63, regime: 'mixed', maxRange: 1.5 },
  { name: 'Quy Nhơn', lat: 13.77, lon: 109.25, regime: 'mixed', maxRange: 2.0 },
  { name: 'Nha Trang', lat: 12.25, lon: 109.2, regime: 'mixed', maxRange: 2.2 },
  { name: 'Hòn Đỏ (Nha Trang)', lat: 12.2666, lon: 109.2085, regime: 'mixed', maxRange: 2.2 },
  { name: 'Cam Ranh', lat: 11.9, lon: 109.15, regime: 'mixed', maxRange: 2.0 },
  { name: 'Phan Thiết (Mũi Né)', lat: 10.93, lon: 108.1, regime: 'semidiurnal', maxRange: 2.4 },
  { name: 'Vũng Tàu', lat: 10.35, lon: 107.08, regime: 'semidiurnal', maxRange: 3.8 },
  { name: 'Côn Đảo', lat: 8.69, lon: 106.61, regime: 'semidiurnal', maxRange: 3.0 },
  { name: 'Cần Giờ (TP.HCM)', lat: 10.42, lon: 106.88, regime: 'semidiurnal', maxRange: 3.5 },
  { name: 'Phú Quốc (Dương Đông)', lat: 10.22, lon: 103.97, regime: 'mixed', maxRange: 0.8 },
  { name: 'Hà Tiên', lat: 10.38, lon: 104.48, regime: 'mixed', maxRange: 0.7 },
  { name: 'Rạch Giá', lat: 10.02, lon: 105.08, regime: 'mixed', maxRange: 0.8 },
  { name: 'Cà Mau (Năm Căn)', lat: 8.77, lon: 105.02, regime: 'mixed', maxRange: 1.2 },
];

// ─── Helpers ───

function haversineKm(lat1, lon1, lat2, lon2) {
  var R = 6371;
  var dLat = ((lat2 - lat1) * Math.PI) / 180;
  var dLon = ((lon2 - lon1) * Math.PI) / 180;
  var a =
    Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos((lat1 * Math.PI) / 180) * Math.cos((lat2 * Math.PI) / 180) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
  return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function getNearestStation(lat, lon) {
  var best = null,
    bestDist = Infinity;
  for (var i = 0; i < VN_TIDE_STATIONS.length; i++) {
    var d = haversineKm(lat, lon, VN_TIDE_STATIONS[i].lat, VN_TIDE_STATIONS[i].lon);
    if (d < bestDist) {
      bestDist = d;
      best = VN_TIDE_STATIONS[i];
    }
  }
  if (best && bestDist <= 300) {
    return { station: best, distanceKm: Math.round(bestDist) };
  }
  // Global fallback: check if near water
  if (isNearWater(lat, lon)) {
    return { station: { name: null, regime: 'semidiurnal', maxRange: 1.5 }, distanceKm: null };
  }
  return null;
}

function isNearWater(lat, lon) {
  // Rough check against major ocean bounding boxes
  var oceans = [
    { minLat: -60, maxLat: 60, minLon: -180, maxLon: -60 },
    { minLat: -60, maxLat: 60, minLon: 100, maxLon: 180 },
    { minLat: -60, maxLat: 60, minLon: -60, maxLon: 20 },
    { minLat: -40, maxLat: 30, minLon: 20, maxLon: 100 },
    { minLat: 0, maxLat: 25, minLon: 100, maxLon: 122 },
  ];
  for (var i = 0; i < oceans.length; i++) {
    var o = oceans[i];
    var cl = Math.max(o.minLat, Math.min(lat, o.maxLat));
    var cn = Math.max(o.minLon, Math.min(lon, o.maxLon));
    if (haversineKm(lat, lon, cl, cn) <= 100) return true;
  }
  return false;
}

// ─── Estimated tide (last resort) ───
// Only used when the backend cannot be reached. Mirrors the backend estimate:
// the equilibrium tide from low-precision Moon and Sun positions, shaped by the
// station's regime and scaled to its spring range. It follows the lunar day
// (high water ~50 min later each day), spring/neap and the Moon's declination,
// but not each port's lag behind the Moon, so times are approximate.
// (The previous version repeated the same times every day and jumped at local
// midnight because the lunar phase was taken modulo a 24 h clock.)

var REGIME_WEIGHTS = { diurnal: [0.25, 1.6], mixed: [0.8, 1.0], semidiurnal: [1.0, 0.25] };
var J2000_MS = Date.UTC(2000, 0, 1, 12);

function equilibriumTide(ms, lon, wSemi, wDiur) {
  var d = (ms - J2000_MS) / 86400000;
  var rad = Math.PI / 180;
  var eps = 23.439 * rad;
  var mm = (134.963 + 13.064993 * d) * rad;
  var fm = (93.272 + 13.22935 * d) * rad;
  var lamM = (218.316 + 13.176396 * d + 6.289 * Math.sin(mm)) * rad;
  var betaM = 5.128 * Math.sin(fm) * rad;
  var ms_ = (357.529 + 0.98560028 * d) * rad;
  var lamS = (280.459 + 0.98564736 * d + 1.915 * Math.sin(ms_)) * rad;
  var gmst = ((280.46061837 + 360.98564736629 * d) % 360) * rad;
  var bodies = [
    [lamM, betaM, Math.pow(1 + 0.0549 * Math.cos(mm), 3)],
    [lamS, 0, 0.46 * Math.pow(1 + 0.0167 * Math.cos(ms_), 3)],
  ];
  var total = 0;
  for (var i = 0; i < bodies.length; i++) {
    var lam = bodies[i][0],
      beta = bodies[i][1];
    var x = Math.cos(beta) * Math.cos(lam);
    var y = Math.cos(eps) * Math.cos(beta) * Math.sin(lam) - Math.sin(eps) * Math.sin(beta);
    var z = Math.sin(eps) * Math.cos(beta) * Math.sin(lam) + Math.cos(eps) * Math.sin(beta);
    var ra = Math.atan2(y, x),
      dec = Math.asin(z);
    var ha = gmst + lon * rad - ra;
    var semi = Math.cos(dec) * Math.cos(dec) * Math.cos(2 * ha);
    var diur = Math.sin(2 * dec) * Math.cos(ha);
    total += bodies[i][2] * (wSemi * semi + wDiur * diur);
  }
  return total;
}

function computeHarmonicTides(lat, lon, date, days) {
  var info = getNearestStation(lat, lon);
  if (!info) return null;
  var regime = info.station.regime;
  var maxRange = info.station.maxRange;
  var w = REGIME_WEIGHTS[regime] || REGIME_WEIGHTS.mixed;
  var t0 = date.getTime() - 24 * 3600000;

  // Scale so that the range over the coming month equals the spring range.
  var lo = Infinity,
    hi = -Infinity;
  for (var i = 0; i < 24 * 30; i++) {
    var v = equilibriumTide(t0 + i * 3600000, lon, w[0], w[1]);
    if (v < lo) lo = v;
    if (v > hi) hi = v;
  }
  if (!(hi > lo)) return null;
  var scale = maxRange / (hi - lo);

  var stepMs = 15 * 60000;
  var curve = [];
  for (var k = 0; k <= ((days + 2) * 24 * 3600000) / stepMs; k++) {
    var tm = t0 + k * stepMs;
    curve.push({ t: tm, h: (equilibriumTide(tm, lon, w[0], w[1]) - lo) * scale });
  }

  var raw = [];
  for (var j = 1; j < curve.length - 1; j++) {
    var prev = curve[j - 1].h,
      curr = curve[j].h,
      next = curve[j + 1].h;
    if (curr > prev && curr >= next) raw.push({ t: curve[j].t, h: curr, type: 'high' });
    else if (curr < prev && curr <= next) raw.push({ t: curve[j].t, h: curr, type: 'low' });
  }
  var significant = [];
  for (var n = 0; n < raw.length; n++) {
    var e = raw[n];
    var last = significant[significant.length - 1];
    if (!last) significant.push(e);
    else if (e.type !== last.type) {
      if (Math.abs(e.h - last.h) >= 0.01) significant.push(e);
    } else if ((e.type === 'high' && e.h > last.h) || (e.type === 'low' && e.h < last.h)) {
      significant[significant.length - 1] = e;
    }
  }

  var from = date.getTime() - 12 * 3600000,
    to = date.getTime() + days * 24 * 3600000;
  var tides = significant
    .filter(function (e) {
      return e.t >= from && e.t <= to;
    })
    .map(function (e) {
      return { time: new Date(e.t), height: Math.round(e.h * 100) / 100, type: e.type };
    });

  return {
    tides: tides,
    source: 'harmonic (estimated)',
    stationName: info.station.name,
    stationDistance: info.distanceKm,
    regime: regime,
    maxRange: maxRange,
  };
}

// ─── Public API ───

/**
 * Get tide extremes for a location.
 * Tries backend API first, falls back to local harmonic computation.
 * @param {number} lat
 * @param {number} lon
 * @param {Date} [date] - Reference date (defaults to now)
 * @param {number} [days=3] - Number of days to predict
 * @param {string} [stationName] - Optional: force a specific station name
 * @returns {Promise<{tides: Array<{time:Date, height:number, type:string}>, source:string, ...}>}
 */
export async function getTideExtremes(lat, lon, date, days, stationName) {
  date = date || new Date();
  days = days || 3;

  // Try backend API first
  try {
    var url = BACKEND_TIDE_URL + '?lat=' + lat + '&lon=' + lon + '&days=' + days;
    if (stationName) url += '&station=' + encodeURIComponent(stationName);
    var resp = await fetch(url);
    if (resp.ok) {
      var data = await resp.json();
      if (data && data.tides && data.tides.length) {
        // Convert time strings to Date objects, preserve usingConstants flag
        data.tides = data.tides.map(function (t) {
          return { time: new Date(t.time), height: t.height, type: t.type };
        });
        return data;
      }
      // Backend reachable but has no tide data for this location (inland, or
      // all upstream sources failed). Do not fabricate a harmonic tide.
      if (data && data.source) return { tides: [], source: data.source };
    }
  } catch (e) {
    console.warn('Backend tide API unavailable, using local harmonic:', e.message);
  }

  // Fallback: local harmonic computation
  var result = computeHarmonicTides(lat, lon, date, days);
  if (result) {
    // Normalize heights relative to lowest trough so high > low always
    result.tides = _normalizeTideHeights(result.tides);
    return result;
  }

  // No tide data available
  return { tides: [], source: 'none' };
}

function _normalizeTideHeights(tides) {
  if (!tides || tides.length < 2) return tides;
  // Find the global minimum height across ALL tides
  var absMin = Infinity;
  for (var i = 0; i < tides.length; i++) {
    if (tides[i].height < absMin) absMin = tides[i].height;
  }
  if (absMin >= 0) return tides;
  // Shift everything up so the lowest point is at 0.05m
  var shift = Math.abs(absMin) + 0.05;
  for (var j = 0; j < tides.length; j++) {
    tides[j].height = Math.round((tides[j].height + shift) * 100) / 100;
  }
  return tides;
}

/**
 * Get the full tide curve points for chart rendering.
 * Returns [{time: Date, height: number}] at 15-min intervals, normalized to datum.
 */
export function getTideCurve(lat, lon, date, days, stationName) {
  date = date || new Date();
  days = days || 3;

  // Use backend API for accurate published constants
  var url = BACKEND_TIDE_URL + '-curve?lat=' + lat + '&lon=' + lon + '&days=' + days;
  if (stationName) url += '&station=' + encodeURIComponent(stationName);
  return fetch(url)
    .then(function (r) {
      if (!r.ok) throw new Error('Curve API failed');
      return r.json();
    })
    .then(function (data) {
      if (data && data.points && data.points.length) {
        return data.points.map(function (p) {
          return { time: new Date(p.time), height: p.height };
        });
      }
      return [];
    })
    .catch(function () {
      // Fallback: return empty, chart will just show table data
      return [];
    });
}

/**
 * Get tide station info for a location (without computing full predictions).
 */
export function getTideStationInfo(lat, lon) {
  return getNearestStation(lat, lon);
}
