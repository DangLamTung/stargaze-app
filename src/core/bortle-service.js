/**
 * Fetch Bortle scale from the backend scraper (clearoutside.com)
 */
const _bortleCache = new Map(); // "lat,lon" (≈1 km grid) -> Promise<number>

/** Bortle class barely changes over a kilometre and never within a session: memoise it. */
export function estimateBortleClass(lat, lon) {
  const key = `${(+lat).toFixed(2)},${(+lon).toFixed(2)}`;
  let p = _bortleCache.get(key);
  if (!p) {
    p = fetchBortleClass(lat, lon);
    _bortleCache.set(key, p);
    if (_bortleCache.size > 500) _bortleCache.delete(_bortleCache.keys().next().value);
  }
  return p;
}

async function fetchBortleClass(lat, lon) {
  try {
    const res = await fetch(`/api/bortle?lat=${lat}&lon=${lon}`, { signal: AbortSignal.timeout(6000) });
    if (res.ok) {
      const data = await res.json();
      if (data.bortle && data.bortle !== 'Unknown') return parseInt(data.bortle, 10);
    }
  } catch (err) {
    console.warn('Bortle API failed, using fallback estimate:', err);
  }
  return estimateFallbackBortle(lat, lon);
}

/**
 * Batch bortle lookup — 1 request for all places. Dramatically faster.
 * @param {Array<{latitude:number, longitude:number}>} places
 * @returns {Promise<number[]>} array of bortle values in same order
 */
export async function batchEstimateBortle(places) {
  try {
    const payload = places.map(p => ({ lat: p.latitude, lon: p.longitude }));
    const res = await fetch('/api/bortle-batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(10000),
    });
    if (res.ok) {
      const data = await res.json();
      return data.map((d, i) => {
        const b = parseInt(d.bortle, 10);
        return isNaN(b) ? estimateFallbackBortle(places[i].latitude, places[i].longitude) : b;
      });
    }
  } catch (err) {
    console.warn('Batch bortle failed, calculating fallback for all places:', err);
  }
  return places.map(p => estimateFallbackBortle(p.latitude, p.longitude));
}

function estimateFallbackBortle(lat, lon) {
  const hubs = [
    { lat: 10.7769, lon: 106.7009, pop: 9000000 }, // HCMC
    { lat: 21.0285, lon: 105.8542, pop: 8000000 }, // Hanoi
    { lat: 16.0544, lon: 108.2022, pop: 1200000 }, // Da Nang
    { lat: 20.8648, lon: 106.6835, pop: 2000000 }, // Hai Phong
    { lat: 10.0371, lon: 105.7883, pop: 1500000 }, // Can Tho
    { lat: 10.9574, lon: 106.8427, pop: 1000000 }, // Bien Hoa
    { lat: 12.2388, lon: 109.1967, pop: 500000 }, // Nha Trang
    { lat: 16.4637, lon: 107.5909, pop: 450000 }, // Hue
    { lat: 10.346, lon: 107.0843, pop: 500000 }, // Vung Tau
    { lat: 11.9404, lon: 108.4583, pop: 400000 }, // Dalat
    { lat: 12.6667, lon: 108.05, pop: 400000 }, // Buon Ma Thuot
  ];

  let maxBortle = 1;
  for (const hub of hubs) {
    const dist = haversineKm(lat, lon, hub.lat, hub.lon);
    if (hub.pop >= 5000000) {
      if (dist < 8) maxBortle = Math.max(maxBortle, 8);
      else if (dist < 20) maxBortle = Math.max(maxBortle, 6);
      else if (dist < 40) maxBortle = Math.max(maxBortle, 5);
      else if (dist < 70) maxBortle = Math.max(maxBortle, 4);
      else if (dist < 110) maxBortle = Math.max(maxBortle, 3);
      else if (dist < 160) maxBortle = Math.max(maxBortle, 2);
    } else if (hub.pop >= 1000000) {
      if (dist < 6) maxBortle = Math.max(maxBortle, 7);
      else if (dist < 15) maxBortle = Math.max(maxBortle, 6);
      else if (dist < 30) maxBortle = Math.max(maxBortle, 5);
      else if (dist < 55) maxBortle = Math.max(maxBortle, 4);
      else if (dist < 90) maxBortle = Math.max(maxBortle, 3);
      else if (dist < 130) maxBortle = Math.max(maxBortle, 2);
    } else {
      if (dist < 4) maxBortle = Math.max(maxBortle, 6);
      else if (dist < 10) maxBortle = Math.max(maxBortle, 5);
      else if (dist < 25) maxBortle = Math.max(maxBortle, 4);
      else if (dist < 45) maxBortle = Math.max(maxBortle, 3);
      else if (dist < 70) maxBortle = Math.max(maxBortle, 2);
    }
  }
  return maxBortle;
}

function haversineKm(lat1, lon1, lat2, lon2) {
  const R = 6371;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos((lat1 * Math.PI) / 180) * Math.cos((lat2 * Math.PI) / 180) * Math.sin(dLon / 2) ** 2;
  return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}
