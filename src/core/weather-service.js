/**
 * WeatherService — fetches, parses, and patches weather from 7 sources.
 * Source fetchers live in ./weather-sources.js.
 */

import {
  fetchSatelliteCloud,
  fetchMetarCurrent,
  fetchWeatherApiCurrent,
  fetchWeatherApiForecast,
  fetchAccuWeatherCurrent,
  fetchOwmCurrent,
  fetchMetNoCurrent,
  fetchMetNoForecast,
  fetchWindyCurrent,
  fetchWindyForecast,
} from './weather-sources.js';

// ─── AccuWeather toggle (paid — OFF by default) ───
export function isAccuWeatherEnabled() {
  try {
    const val = localStorage.getItem('use_accuweather');
    return val === null || val === 'true';
  } catch (_) {
    return true;
  }
}
export function setAccuWeatherEnabled(on) {
  try {
    localStorage.setItem('use_accuweather', on ? 'true' : 'false');
  } catch (_) {
    /* ignore storage errors */
  }
}

const BASE_URL = 'https://api.open-meteo.com/v1';
const AIR_QUALITY_URL = 'https://air-quality-api.open-meteo.com/v1/air-quality';

/** Fetch with timeout using AbortSignal.timeout() — rejects with TimeoutError if no response */
function fetchWithTimeout(url, ms = 20000) {
  return fetch(url, { signal: AbortSignal.timeout(ms) });
}

const HOURLY_PARAMS = [
  'temperature_2m',
  'relative_humidity_2m',
  'dew_point_2m',
  'cloud_cover',
  'cloud_cover_low',
  'cloud_cover_mid',
  'cloud_cover_high',
  'visibility',
  'wind_speed_10m',
  'wind_direction_10m',
  'precipitation_probability',
  'precipitation',
  'weather_code',
  'apparent_temperature',
  'is_day',
].join(',');

const DAILY_PARAMS = [
  'weather_code',
  'temperature_2m_max',
  'temperature_2m_min',
  'sunrise',
  'sunset',
  'uv_index_max',
  'precipitation_sum',
  'precipitation_probability_max',
  'wind_speed_10m_max',
].join(',');

const CURRENT_PARAMS = [
  'temperature_2m',
  'relative_humidity_2m',
  'apparent_temperature',
  'cloud_cover',
  'visibility',
  'wind_speed_10m',
  'wind_direction_10m',
  'precipitation',
  'weather_code',
  'is_day',
].join(',');

// Pressure level parameters for seeing estimation
const PRESSURE_LEVEL_PARAMS = [
  'wind_speed_200hPa',
  'wind_speed_850hPa',
  'temperature_200hPa',
  'temperature_850hPa',
].join(',');

// Air quality parameters
const AIR_QUALITY_PARAMS = ['pm2_5', 'pm10', 'dust', 'european_aqi'].join(',');

/** WMO Weather Code descriptions */
const WEATHER_CODES = {
  0: { description: 'Clear sky', icon: '☀️', night: '🌙' },
  1: { description: 'Mainly clear', icon: '🌤️', night: '🌙' },
  2: { description: 'Partly cloudy', icon: '⛅', night: '☁️' },
  3: { description: 'Overcast', icon: '☁️', night: '☁️' },
  45: { description: 'Foggy', icon: '🌫️', night: '🌫️' },
  48: { description: 'Rime fog', icon: '🌫️', night: '🌫️' },
  51: { description: 'Light drizzle', icon: '🌦️', night: '🌧️' },
  53: { description: 'Moderate drizzle', icon: '🌦️', night: '🌧️' },
  55: { description: 'Dense drizzle', icon: '🌦️', night: '🌧️' },
  61: { description: 'Slight rain', icon: '🌧️', night: '🌧️' },
  63: { description: 'Moderate rain', icon: '🌧️', night: '🌧️' },
  65: { description: 'Heavy rain', icon: '🌧️', night: '🌧️' },
  71: { description: 'Slight snow', icon: '🌨️', night: '🌨️' },
  73: { description: 'Moderate snow', icon: '🌨️', night: '🌨️' },
  75: { description: 'Heavy snow', icon: '🌨️', night: '🌨️' },
  77: { description: 'Snow grains', icon: '🌨️', night: '🌨️' },
  80: { description: 'Rain showers', icon: '🌦️', night: '🌧️' },
  81: { description: 'Moderate showers', icon: '🌦️', night: '🌧️' },
  82: { description: 'Violent showers', icon: '🌦️', night: '🌧️' },
  85: { description: 'Snow showers', icon: '🌨️', night: '🌨️' },
  86: { description: 'Heavy snow showers', icon: '🌨️', night: '🌨️' },
  95: { description: 'Thunderstorm', icon: '⛈️', night: '⛈️' },
  96: { description: 'Thunderstorm + hail', icon: '⛈️', night: '⛈️' },
  99: { description: 'Severe thunderstorm', icon: '⛈️', night: '⛈️' },
};

export function getWeatherDescription(code, isNight = false) {
  const w = WEATHER_CODES[code] || { description: 'Unknown', icon: '❓', night: '❓' };
  return { description: w.description, icon: isNight ? w.night : w.icon };
}

/**
 * Search for locations by name via our backend (which uses Google if key set)
 */
export async function searchLocations(query, count = 8) {
  if (!query || query.trim().length < 2) return [];
  const trimmed = query.trim();

  // If query is in coordinate format e.g. "10.763, 106.660"
  const coordMatch = trimmed.match(/^([-+]?\d+(?:\.\d+)?),\s*([-+]?\d+(?:\.\d+)?)$/);
  if (coordMatch) {
    const lat = parseFloat(coordMatch[1]);
    const lon = parseFloat(coordMatch[2]);
    if (!isNaN(lat) && !isNaN(lon)) {
      const rev = await reverseGeocode(lat, lon);
      return [
        {
          id: `${lat},${lon}`,
          name: rev?.name || `${lat.toFixed(3)}, ${lon.toFixed(3)}`,
          country: rev?.country || '',
          countryCode: rev?.countryCode || '',
          admin1: rev?.admin1 || '',
          latitude: lat,
          longitude: lon,
          timezone: rev?.timezone || 'auto',
        },
      ];
    }
  }

  const q = encodeURIComponent(trimmed);

  try {
    const r = await fetch(`/api/geocode?q=${q}&count=${count}`);
    if (r.ok) {
      const d = await r.json();
      if (d?.length) return d;
    }
  } catch (_) {
    /* fallback to open-meteo */
  }

  // Fallback: direct Open-Meteo if backend is down
  try {
    const r = await fetch(
      `https://geocoding-api.open-meteo.com/v1/search?name=${q}&count=${count}&language=en&format=json`,
    );
    if (r.ok) {
      const d = await r.json();
      if (d.results?.length)
        return d.results.map(r => ({
          id: String(r.id),
          name: r.name,
          country: r.country || '',
          countryCode: r.country_code || '',
          admin1: r.admin1 || '',
          latitude: r.latitude,
          longitude: r.longitude,
          timezone: r.timezone || 'auto',
          population: r.population || 0,
          elevation: r.elevation || 0,
        }));
    }
  } catch (_) {
    /* fallback empty */
  }

  return [];
}

/**
 * Reverse geocode latitude and longitude to get a location name
 */
export async function reverseGeocode(lat, lon) {
  // Use backend which prefers Google Maps when key is available
  try {
    const r = await fetch(`/api/reverse-geocode?lat=${lat}&lon=${lon}`);
    if (r.ok) {
      const d = await r.json();
      if (d?.name && d.name !== 'Unknown') return d;
    }
  } catch (_) {
    /* fallback to nominatim */
  }

  // Fallback: Nominatim directly
  const url = `https://nominatim.openstreetmap.org/reverse?format=json&lat=${lat}&lon=${lon}&zoom=10&accept-language=en`;
  try {
    const res = await fetch(url);
    const data = await res.json();
    if (data && data.address) {
      const name =
        data.address.city ||
        data.address.town ||
        data.address.village ||
        data.address.county ||
        data.address.state ||
        'Selected Location';
      const country = data.address.country || '';
      const countryCode = (data.address.country_code || '').toUpperCase();
      return { name, country, countryCode };
    }
    return { name: 'Selected Location', country: '' };
  } catch (err) {
    console.error('Reverse geocode error:', err);
    return { name: 'Selected Location', country: '' };
  }
}

function findNearestHourlyIndex(hourly, time = Date.now()) {
  if (!hourly?.length) return -1;
  let idx = 0;
  let best = Infinity;
  hourly.forEach((h, i) => {
    const diff = Math.abs(h.time - time);
    if (diff < best) {
      best = diff;
      idx = i;
    }
  });
  return idx;
}

function patchCurrentConditions(parsed, patch) {
  if (!patch || !parsed.hourly?.length) return;

  const idx = findNearestHourlyIndex(parsed.hourly); // cloudCover = (OM * 2 + WAPI * 2 + Met.no * 1) / total_weight
  if (idx < 0) return;

  const slot = parsed.hourly[idx];
  if (patch.cloudCover != null) slot.cloudCover = patch.cloudCover;
  if (patch.cloudCoverLow != null) slot.cloudCoverLow = patch.cloudCoverLow;
  if (patch.cloudCoverMid != null) slot.cloudCoverMid = patch.cloudCoverMid;
  if (patch.cloudCoverHigh != null) slot.cloudCoverHigh = patch.cloudCoverHigh;
  if (patch.temperature != null) slot.temperature = patch.temperature;
  if (patch.humidity != null) slot.humidity = patch.humidity;
  if (patch.windSpeed != null) slot.windSpeed = patch.windSpeed;
  if (patch.visibility != null) slot.visibility = patch.visibility;
  if (patch.precipitation != null) slot.precipitation = patch.precipitation;
  if (patch.weatherCode != null) slot.weatherCode = patch.weatherCode;

  if (!parsed.current) {
    parsed.current = { ...slot, time: new Date() };
  }
  if (patch.cloudCover != null) parsed.current.cloudCover = patch.cloudCover;
  if (patch.cloudCoverLow != null) parsed.current.cloudCoverLow = patch.cloudCoverLow;
  if (patch.cloudCoverMid != null) parsed.current.cloudCoverMid = patch.cloudCoverMid;
  if (patch.cloudCoverHigh != null) parsed.current.cloudCoverHigh = patch.cloudCoverHigh;
  if (patch.temperature != null) parsed.current.temperature = patch.temperature;
  if (patch.humidity != null) parsed.current.humidity = patch.humidity;
  if (patch.windSpeed != null) parsed.current.windSpeed = patch.windSpeed;
  if (patch.visibility != null) parsed.current.visibility = patch.visibility;
  if (patch.precipitation != null) parsed.current.precipitation = patch.precipitation;
  if (patch.weatherCode != null) parsed.current.weatherCode = patch.weatherCode;
  if (patch.allCloudSources) parsed.current.allCloudSources = patch.allCloudSources;
  if (patch.cloudBaseFt != null) parsed.current.cloudBaseFt = patch.cloudBaseFt;
}

/**
 * Build a live "right now" snapshot using priority fallback.
 *
 * Priority chain (AccuWeather at the TOP when available):
 *   1. AccuWeather    — commercial-grade observations (TOP priority when key is set)
 *   2. METAR          — real airport observation, free, no key
 *   3. WeatherAPI.com — observation-blended global, 1M free calls/mo (needs WEATHERAPI_KEY env)
 *   4. Open-Meteo     — ECMWF ensemble 9km, best free model
 *   5. OpenWeatherMap — station + satellite blend (needs OWM_KEY env)
 *   6. Satellite IR   — Himawari-8 B13 infrared
 *   7. Met.no         — model nowcast
 *
 * Cloud cover is validated against the recent trend.
 */
function buildLivePatch(satData, metarData, weatherapiData, owmData, metNoData, accuWeatherData, windyData, parsed) {
  const chain = [
    { label: 'accuweather', data: accuWeatherData }, // 1. Paid commercial — TOP priority
    { label: 'windy', data: windyData }, // 2. Windy Point Forecast (ECMWF/GFS)
    { label: 'open-meteo', data: openMeteoCurrent() }, // 3. ECMWF ensemble 9km — #3 priority
    { label: 'metar', data: metarData }, // 4. Airport obs — real measurement
    { label: 'weatherapi', data: weatherapiData }, // 5. Paid commercial — 15-min refresh
    { label: 'owm', data: owmData }, // 6. OpenWeatherMap — free station+satellite
    { label: 'satellite', data: satData }, // 7. Real-time IR — Himawari-8
    { label: 'metno', data: metNoData }, // 8. ECMWF nowcast
  ].filter(s => s.data);

  function openMeteoCurrent() {
    if (!parsed.current) return null;
    return {
      cloudCover: parsed.current.cloudCover,
      humidity: parsed.current.humidity,
      visibility: parsed.current.visibility,
      windSpeed: parsed.current.windSpeed,
      temperature: parsed.current.temperature,
      precipitation: parsed.current.precipitation,
      weatherCode: parsed.current.weatherCode,
    };
  }

  if (!chain.length) return null;

  const first = key => {
    for (const s of chain) {
      if (s.data[key] != null) return s.data[key];
    }
    return null;
  };

  // Validate cloud cover against recent trend
  let cloudCover = first('cloudCover');
  if (cloudCover != null && parsed.hourly?.length) {
    cloudCover = validateAgainstTrend(cloudCover, parsed.hourly);
  }

  // Rain override: satellite IR (B13) cannot see warm tropical rain clouds.
  // If other sources agree on high cloud/rain but satellite says clear, ignore satellite.
  if (cloudCover != null && chain[0].label === 'satellite' && cloudCover < 30) {
    const nonSatClouds = chain
      .filter(s => s.label !== 'satellite' && s.data.cloudCover != null)
      .map(s => s.data.cloudCover);
    if (nonSatClouds.length >= 2) {
      const avgOther = nonSatClouds.reduce((a, b) => a + b, 0) / nonSatClouds.length;
      if (avgOther > 60) {
        cloudCover = Math.round(avgOther);
        chain[0].label = chain[1]?.label || 'metno';
      }
    }
  }

  // Sanity check: if a single source says 0% but 2+ others say >30%, ignore the 0%
  // (wtth.in and other free APIs sometimes report 0% when data is stale/missing)
  if (cloudCover != null && cloudCover === 0) {
    const otherClouds = chain
      .filter(s => s.data.cloudCover != null && s.data.cloudCover > 0)
      .map(s => ({ label: s.label, v: s.data.cloudCover }));
    if (otherClouds.length >= 2) {
      const nonZeroCount = otherClouds.filter(s => s.v > 30).length;
      if (nonZeroCount >= 2) {
        cloudCover = Math.round(otherClouds.reduce((a, b) => a + b.v, 0) / otherClouds.length);
        chain[0].label = otherClouds[0].label; // attribute to first non-zero source
      }
    }
  }

  // ─── Active-rain override ───
  // Warm tropical convective rain is frequently under-reported by cloud
  // products (IR satellite can't see it; some models under-report total cloud).
  // If any live source reports meaningful precipitation, the sky is overcast —
  // never "clear". This is what made rainy Đà Lạt nights read as clear skies.
  const precipValues = chain.map(s => s.data.precipitation).filter(v => v != null && !isNaN(v));
  const maxPrecip = precipValues.length ? Math.max(...precipValues) : null;
  const rainingNow = maxPrecip != null && maxPrecip >= 0.2;
  if (rainingNow && (cloudCover == null || cloudCover < 90)) {
    cloudCover = Math.max(cloudCover ?? 0, 92);
  }

  // Keep the weather code consistent with observed rain so the UI never shows
  // a "Clear sky" icon while it is actually raining.
  let weatherCode = first('weatherCode');
  if (rainingNow && (weatherCode == null || weatherCode <= 3)) {
    weatherCode = 63; // moderate rain
  }

  // Collect all source cloud values for consensus display
  const allSources = {};
  for (const s of chain) {
    if (s.data.cloudCover != null) {
      allSources[s.label] = s.data.cloudCover;
    }
  }

  return {
    cloudCover,
    cloudCoverLow: first('cloudCoverLow'),
    cloudCoverMid: first('cloudCoverMid'),
    cloudCoverHigh: first('cloudCoverHigh'),
    temperature: first('temperature'),
    humidity: first('humidity'),
    windSpeed: first('windSpeed'),
    visibility: first('visibility'),
    precipitation: maxPrecip,
    weatherCode,
    source: chain[0].label,
    allCloudSources: allSources,
    cloudBaseFt: first('cloudBaseFt'), // from METAR when available
  };
}

/**
 * Cloud cover is continuous — it doesn't jump from clear to overcast instantly.
 * Models tend to overestimate clouds; sudden clearing is usually real.
 *
 * Only cap UPWARD jumps: if live says 100% but trend says 0-20%, cap it.
 * Downward jumps (live says 0% while trend says 80%) are trusted —
 * the model was probably wrong all along and the live observation is correct.
 */
function validateAgainstTrend(liveCloud, hourly, lookbackHours = 4, maxJump = 35) {
  const now = Date.now();
  const cutoff = now - lookbackHours * 60 * 60 * 1000;

  const recent = [];
  for (const h of hourly) {
    const t = h.time.getTime();
    if (t >= cutoff && t <= now && h.cloudCover != null) {
      recent.push(h.cloudCover);
    }
  }

  if (recent.length < 2) return liveCloud;

  // Median of recent observations
  const sorted = [...recent].sort((a, b) => a - b);
  const median =
    sorted.length % 2 === 0
      ? (sorted[sorted.length / 2 - 1] + sorted[sorted.length / 2]) / 2
      : sorted[Math.floor(sorted.length / 2)];

  // Only cap if live is suspiciously HIGHER than recent trend.
  // If live is lower (clearing), trust it — models overestimate clouds.
  if (liveCloud > median + maxJump) {
    return Math.round(Math.min(100, median + maxJump));
  }

  return liveCloud;
}

/**
 * Blend multiple forecast sources into Open-Meteo hourly cloud data.
 * Sources are matched to the nearest hour (±30 min tolerance).
 * Weights: Open-Meteo 2×, WeatherAPI 2×, Windy 2×, Met.no 1×
 */
function blendForecastClouds(hourly, metNoTimeseries, wapiTimeseries, windyTimeseries) {
  if (!hourly?.length) return;
  const sources = [
    { data: metNoTimeseries, weight: 1 },
    { data: wapiTimeseries, weight: 2 },
    { data: windyTimeseries, weight: 2 },
  ].filter(s => s.data?.length);

  if (!sources.length) return;

  for (const h of hourly) {
    const t = h.time.getTime();
    if (h.cloudCover == null) continue;

    let weightedSum = h.cloudCover * 2; // Open-Meteo base weight
    let totalWeight = 2;

    let lowSum = h.cloudCoverLow != null ? h.cloudCoverLow * 2 : null;
    let lowWeight = h.cloudCoverLow != null ? 2 : 0;

    let midSum = h.cloudCoverMid != null ? h.cloudCoverMid * 2 : null;
    let midWeight = h.cloudCoverMid != null ? 2 : 0;

    let highSum = h.cloudCoverHigh != null ? h.cloudCoverHigh * 2 : null;
    let highWeight = h.cloudCoverHigh != null ? 2 : 0;

    for (const src of sources) {
      let best = null;
      let bestDiff = Infinity;
      for (const entry of src.data) {
        const diff = Math.abs(entry.time.getTime() - t);
        if (diff < bestDiff) {
          bestDiff = diff;
          best = entry;
        }
      }
      if (best && bestDiff < 30 * 60 * 1000) {
        if (best.cloudCover != null) {
          weightedSum += best.cloudCover * src.weight;
          totalWeight += src.weight;
        }
        if (best.cloudCoverLow != null) {
          lowSum = (lowSum || 0) + best.cloudCoverLow * src.weight;
          lowWeight += src.weight;
        }
        if (best.cloudCoverMid != null) {
          midSum = (midSum || 0) + best.cloudCoverMid * src.weight;
          midWeight += src.weight;
        }
        if (best.cloudCoverHigh != null) {
          highSum = (highSum || 0) + best.cloudCoverHigh * src.weight;
          highWeight += src.weight;
        }
      }
    }

    h.cloudCover = Math.round(weightedSum / totalWeight);
    if (lowWeight > 0) h.cloudCoverLow = Math.round(lowSum / lowWeight);
    if (midWeight > 0) h.cloudCoverMid = Math.round(midSum / midWeight);
    if (highWeight > 0) h.cloudCoverHigh = Math.round(highSum / highWeight);
  }
}

/**
 * Merge pressure-level data (200hPa, 850hPa) into hourly slots.
 * Used for seeing/turbulence estimation.
 */
function mergePressureData(hourly, pressureHourly) {
  if (!hourly?.length || !pressureHourly?.time?.length) return;
  for (const h of hourly) {
    const t = h.time.getTime();
    let best = null,
      bestDiff = Infinity;
    for (let i = 0; i < pressureHourly.time.length; i++) {
      const diff = Math.abs(new Date(pressureHourly.time[i]).getTime() - t);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = i;
      }
    }
    if (best != null && bestDiff < 60 * 60 * 1000) {
      h.wind200hPa = pressureHourly.wind_speed_200hPa?.[best] ?? null;
      h.wind850hPa = pressureHourly.wind_speed_850hPa?.[best] ?? null;
      h.temp200hPa = pressureHourly.temperature_200hPa?.[best] ?? null;
      h.temp850hPa = pressureHourly.temperature_850hPa?.[best] ?? null;
    }
  }
}

/**
 * Merge air quality data (PM2.5, PM10, dust, AQI) into hourly slots.
 */
function mergeAirQualityData(hourly, aqHourly) {
  if (!hourly?.length || !aqHourly?.time?.length) return;
  for (const h of hourly) {
    const t = h.time.getTime();
    let best = null,
      bestDiff = Infinity;
    for (let i = 0; i < aqHourly.time.length; i++) {
      const diff = Math.abs(new Date(aqHourly.time[i]).getTime() - t);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = i;
      }
    }
    if (best != null && bestDiff < 60 * 60 * 1000) {
      h.pm25 = aqHourly.pm2_5?.[best] ?? null;
      h.pm10 = aqHourly.pm10?.[best] ?? null;
      h.dust = aqHourly.dust?.[best] ?? null;
      h.aqi = aqHourly.european_aqi?.[best] ?? null;
    }
  }
}

/** Return the best available snapshot for "right now". */
export function getCurrentConditions(weatherData) {
  if (weatherData?.current) return weatherData.current;
  if (!weatherData?.hourly?.length) return null;
  const now = Date.now();
  return weatherData.hourly.reduce((closest, h) =>
    Math.abs(h.time - now) < Math.abs(closest.time - now) ? h : closest,
  );
}

/**
 * Fetch combined weather data: past 7 days + next N forecast days (default: 7, max: 16)
 */
// ─── Request cache ───
// The same forecast used to be downloaded again and again: once when a
// location is picked, again for the "current location" favourite check that
// ran right after, and again for every model/forecast toggle. Each download is
// 13 requests, so keep results for a few minutes and share in-flight calls.
const WEATHER_TTL_MS = 4 * 60 * 1000;
const WEATHER_CACHE_MAX = 30;
const _weatherCache = new Map(); // key -> { t, promise }

/** Supplementary sources only refine "now"; never let a slow one hold up the page. */
const SUPPLEMENTARY_TIMEOUT_MS = 3000;
function soft(load, ms = SUPPLEMENTARY_TIMEOUT_MS) {
  const controller = new AbortController();
  let timer;
  return Promise.race([
    Promise.resolve()
      .then(() => load(controller.signal))
      .catch(() => null),
    new Promise(resolve => {
      timer = setTimeout(() => {
        controller.abort();
        resolve(null);
      }, ms);
    }),
  ]).finally(() => clearTimeout(timer));
}

export function getWeatherData(lat, lon, timezone = 'auto', model = 'ecmwf_ifs025', forecastDays = 7, opts = {}) {
  const key = [(+lat).toFixed(3), (+lon).toFixed(3), timezone, model, forecastDays].join('|');
  const now = Date.now();
  const hit = _weatherCache.get(key);
  if (!opts.fresh && hit && now - hit.t < WEATHER_TTL_MS) return hit.promise;

  const promise = fetchWeatherData(lat, lon, timezone, model, forecastDays);
  _weatherCache.set(key, { t: now, promise });
  promise.catch(() => {
    if (_weatherCache.get(key)?.promise === promise) _weatherCache.delete(key);
  });
  if (_weatherCache.size > WEATHER_CACHE_MAX) {
    _weatherCache.delete(_weatherCache.keys().next().value);
  }
  return promise;
}

async function fetchWeatherData(lat, lon, timezone = 'auto', model = 'ecmwf_ifs025', forecastDays = 7) {
  const numLat = parseFloat(lat);
  const numLon = parseFloat(lon);
  if (isNaN(numLat) || isNaN(numLon) || numLat < -90 || numLat > 90 || numLon < -180 || numLon > 180) {
    throw new Error('Invalid lat lng');
  }

  const isEnsemble = model.includes('ensemble') || model.includes('weathernext');
  const forecastEndpoint = isEnsemble ? 'https://ensemble-api.open-meteo.com/v1/ensemble' : `${BASE_URL}/forecast`;
  // Request N + 1 days so every night (sunset to next day's sunrise) has complete boundary data
  const apiForecastDays = Math.min(16, forecastDays + 1);

  const url =
    `${forecastEndpoint}?` +
    new URLSearchParams({
      latitude: numLat,
      longitude: numLon,
      hourly: HOURLY_PARAMS,
      daily: DAILY_PARAMS,
      current: CURRENT_PARAMS,
      past_days: 7,
      forecast_days: apiForecastDays,
      timezone: timezone,
      models: model,
    });

  // Pressure level data for seeing estimation
  const pressureUrl =
    `${BASE_URL}/forecast?` +
    new URLSearchParams({
      latitude: numLat,
      longitude: numLon,
      hourly: PRESSURE_LEVEL_PARAMS,
      forecast_days: apiForecastDays,
      timezone: timezone,
      models: model,
    });

  // Air quality data
  const aqUrl =
    `${AIR_QUALITY_URL}?` +
    new URLSearchParams({
      latitude: numLat,
      longitude: numLon,
      hourly: AIR_QUALITY_PARAMS,
      forecast_days: apiForecastDays,
      timezone: timezone,
    });

  try {
    let [
      weatherRes,
      satData,
      metarData,
      weatherapiData,
      owmData,
      metNoData,
      metNoForecast,
      wapiForecast,
      accuWeatherData,
      windyData,
      windyForecast,
      pressureRes,
      airQualityRes,
    ] = await Promise.all([
      fetchWithTimeout(url, 20000),
      soft(signal => fetchSatelliteCloud(numLat, numLon, signal)),
      soft(signal => fetchMetarCurrent(numLat, numLon, signal)),
      soft(signal => fetchWeatherApiCurrent(numLat, numLon, signal)),
      soft(signal => fetchOwmCurrent(numLat, numLon, signal)),
      soft(signal => fetchMetNoCurrent(numLat, numLon, signal)),
      soft(signal => fetchMetNoForecast(numLat, numLon, signal)),
      soft(signal => fetchWeatherApiForecast(numLat, numLon, signal)),
      soft(signal => fetchAccuWeatherCurrent(numLat, numLon, signal)),
      soft(signal => fetchWindyCurrent(numLat, numLon, signal)),
      soft(signal => fetchWindyForecast(numLat, numLon, signal)),
      soft(signal => fetch(pressureUrl, { signal }).then(r => (r.ok ? r.json() : null))),
      soft(signal => fetch(aqUrl, { signal }).then(r => (r.ok ? r.json() : null))),
    ]);
    if (!weatherRes.ok) throw new Error(`Weather API error: ${weatherRes.status}`);
    const weatherJson = await weatherRes.json();

    const parsed = parseWeatherData(weatherJson);

    // Merge pressure-level data into hourly slots
    if (pressureRes?.hourly) {
      mergePressureData(parsed.hourly, pressureRes.hourly);
    }

    // Merge air quality data into hourly slots
    if (airQualityRes?.hourly) {
      mergeAirQualityData(parsed.hourly, airQualityRes.hourly);
    }

    // Blend multiple forecast sources into Open-Meteo hourly data
    blendForecastClouds(parsed.hourly, metNoForecast, wapiForecast, windyForecast);

    // If Windy's "current" endpoint failed but the Windy timeseries is
    // available, derive the snapshot from the timeseries — that is still real
    // Windy data. Never fabricate a "windy" entry from another model, which
    // would mislabel Open-Meteo data as Windy in the consensus bar and hide
    // the fact that Windy was actually unavailable.
    if (!windyData && windyForecast?.length) {
      const nowTs = Date.now();
      let best = null;
      let bestDiff = Infinity;
      for (const pt of windyForecast) {
        const d = Math.abs(pt.time.getTime() - nowTs);
        if (d < bestDiff) {
          bestDiff = d;
          best = pt;
        }
      }
      if (best && best.cloudCover != null) {
        windyData = {
          cloudCover: best.cloudCover,
          cloudCoverLow: best.cloudCoverLow,
          cloudCoverMid: best.cloudCoverMid,
          cloudCoverHigh: best.cloudCoverHigh,
          convectiveClouds: best.convectiveClouds ?? null,
          temperature: best.temperature,
          windSpeed: best.windSpeed,
          humidity: best.humidity,
          precipitation: best.precip ?? null,
        };
      }
    }

    const livePatch = buildLivePatch(
      satData,
      metarData,
      weatherapiData,
      owmData,
      metNoData,
      accuWeatherData,
      windyData,
      parsed,
    );

    if (livePatch) {
      patchCurrentConditions(parsed, livePatch);
    }

    return parsed;
  } catch (err) {
    console.error('Weather fetch failed:', err);
    throw err;
  }
}

export function parseWeatherData(raw) {
  const hourly = (raw.hourly?.time || []).map((t, i) => ({
    time: new Date(t),
    temperature: raw.hourly.temperature_2m?.[i],
    apparentTemp: raw.hourly.apparent_temperature?.[i],
    humidity: raw.hourly.relative_humidity_2m?.[i],
    dewPoint: raw.hourly.dew_point_2m?.[i],
    cloudCover: raw.hourly.cloud_cover?.[i],
    cloudCoverLow: raw.hourly.cloud_cover_low?.[i],
    cloudCoverMid: raw.hourly.cloud_cover_mid?.[i],
    cloudCoverHigh: raw.hourly.cloud_cover_high?.[i],
    visibility: raw.hourly.visibility?.[i],
    windSpeed: raw.hourly.wind_speed_10m?.[i],
    windDirection: raw.hourly.wind_direction_10m?.[i],
    precipProbability: raw.hourly.precipitation_probability?.[i],
    precipitation: raw.hourly.precipitation?.[i],
    weatherCode: raw.hourly.weather_code?.[i],
    isDaytime: raw.hourly.is_day?.[i] === 1,
    // Advanced metrics (populated by merge functions)
    wind200hPa: null,
    wind850hPa: null,
    temp200hPa: null,
    temp850hPa: null,
    pm25: null,
    pm10: null,
    dust: null,
    aqi: null,
  }));

  const daily = (raw.daily?.time || []).map((t, i) => {
    const d = {
      date: t,
      weatherCode: raw.daily.weather_code?.[i],
      tempMax: raw.daily.temperature_2m_max?.[i],
      tempMin: raw.daily.temperature_2m_min?.[i],
      sunrise: raw.daily.sunrise?.[i],
      sunset: raw.daily.sunset?.[i],
      uvIndexMax: raw.daily.uv_index_max?.[i],
      precipSum: raw.daily.precipitation_sum?.[i],
      precipProbMax: raw.daily.precipitation_probability_max?.[i],
      windSpeedMax: raw.daily.wind_speed_10m_max?.[i],
    };
    d.moonPhase = calculateMoonPhase(new Date(t));
    d.moonPhaseName = getMoonPhaseName(d.moonPhase);
    d.moonPhaseIcon = getMoonPhaseIcon(d.moonPhase);
    return d;
  });

  let current = null;
  if (raw.current?.time) {
    current = {
      time: new Date(raw.current.time),
      temperature: raw.current.temperature_2m,
      apparentTemp: raw.current.apparent_temperature,
      humidity: raw.current.relative_humidity_2m,
      cloudCover: raw.current.cloud_cover,
      visibility: raw.current.visibility,
      windSpeed: raw.current.wind_speed_10m,
      windDirection: raw.current.wind_direction_10m,
      precipitation: raw.current.precipitation,
      weatherCode: raw.current.weather_code,
      isDay: raw.current.is_day,
    };
  }

  return {
    hourly,
    daily,
    current,
    timezone: raw.timezone,
    timezoneAbbr: raw.timezone_abbreviation,
    latitude: raw.latitude,
    longitude: raw.longitude,
    elevation: raw.elevation,
  };
}

/** Calculate moon phase (0=new, 0.5=full, 1=new) */
export function calculateMoonPhase(date) {
  const knownNew = new Date('2000-01-06T18:14:00Z');
  const synodic = 29.53058770576;
  const days = (date.getTime() - knownNew.getTime()) / 86400000;
  const phase = ((days % synodic) + synodic) % synodic;
  return phase / synodic;
}

export function getMoonPhaseName(p) {
  if (p < 0.0625 || p >= 0.9375) return 'New Moon';
  if (p < 0.1875) return 'Waxing Crescent';
  if (p < 0.3125) return 'First Quarter';
  if (p < 0.4375) return 'Waxing Gibbous';
  if (p < 0.5625) return 'Full Moon';
  if (p < 0.6875) return 'Waning Gibbous';
  if (p < 0.8125) return 'Last Quarter';
  return 'Waning Crescent';
}

export function getMoonPhaseIcon(p) {
  if (p < 0.0625 || p >= 0.9375) return '🌑';
  if (p < 0.1875) return '🌒';
  if (p < 0.3125) return '🌓';
  if (p < 0.4375) return '🌔';
  if (p < 0.5625) return '🌕';
  if (p < 0.6875) return '🌖';
  if (p < 0.8125) return '🌗';
  return '🌘';
}

/** Moon illumination percentage */
export function getMoonIllumination(phase) {
  return Math.round(((1 - Math.cos(phase * 2 * Math.PI)) / 2) * 100);
}
