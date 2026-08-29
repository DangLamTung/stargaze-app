/**
 * ar-app.js
 * Standalone AR Application entry point for ar.html
 */

import { startARMode, stopARMode } from './ui/ar-mode.js';
import { estimateBortleClass } from './core/bortle-service.js';

document.addEventListener('DOMContentLoaded', async () => {
  const urlParams = new URLSearchParams(window.location.search);
  
  let lat = parseFloat(urlParams.get('lat'));
  let lon = parseFloat(urlParams.get('lon'));
  let name = urlParams.get('name') || '';
  let bortle = urlParams.get('bortle') ? parseInt(urlParams.get('bortle'), 10) : null;

  const nameEl = document.getElementById('ar-loc-name');
  const coordsEl = document.getElementById('ar-loc-coords');
  const backBtn = document.getElementById('ar-back-btn');
  const closeBtn = document.getElementById('ar-close-btn');

  // Handle back/close navigation
  const navigateBack = () => {
    stopARMode();
    if (window.history.length > 1 && document.referrer.includes(window.location.host)) {
      window.history.back();
    } else {
      window.location.href = `index.html${lat && lon ? `?lat=${lat}&lon=${lon}` : ''}`;
    }
  };

  if (backBtn) backBtn.addEventListener('click', (e) => {
    e.preventDefault();
    navigateBack();
  });

  if (closeBtn) closeBtn.addEventListener('click', (e) => {
    e.preventDefault();
    navigateBack();
  });

  // Fallback to geolocation or default coordinates if missing
  if (isNaN(lat) || isNaN(lon)) {
    if (nameEl) nameEl.textContent = 'Acquiring GPS...';
    try {
      const pos = await new Promise((resolve, reject) => {
        if (!navigator.geolocation) return reject(new Error('Geolocation unavailable'));
        navigator.geolocation.getCurrentPosition(resolve, reject, { timeout: 8000, enableHighAccuracy: true });
      });
      lat = pos.coords.latitude;
      lon = pos.coords.longitude;
      if (!name) name = 'Your Location';
    } catch (_) {
      // Default to Tokyo if GPS fails/denied
      lat = 35.6762;
      lon = 139.6503;
      if (!name) name = 'Tokyo, Japan';
    }
  }

  if (nameEl) nameEl.textContent = name || `${lat.toFixed(2)}°, ${lon.toFixed(2)}°`;
  if (coordsEl) coordsEl.textContent = `(${lat.toFixed(4)}°, ${lon.toFixed(4)}°)`;

  if (!bortle) {
    try {
      bortle = await estimateBortleClass(lat, lon);
    } catch (_) {
      bortle = 4;
    }
  }

  // Update Bortle badge display if present
  const bortleDisplay = document.getElementById('ar-bortle-display');
  if (bortleDisplay) {
    bortleDisplay.textContent = `Bortle: Class ${bortle}`;
  }

  // Start AR Mode on page load
  startARMode(lat, lon, (err) => {
    if (err) {
      console.warn('[Standalone AR] Camera/sensor note:', err);
      const debugEl = document.getElementById('ar-debug');
      if (debugEl) {
        debugEl.textContent = `📷 Sky View Mode (${err})`;
      }
    }
  });
});
