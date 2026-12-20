# 🔭 StarGaze — Stargazing & Sightseeing Planner

Find the best nights for stargazing with real-time weather data, cloud coverage analysis, interactive sky maps, and nearby sightseeing spots.

**Live**: [stargaze-app.fly.dev](https://stargaze-app.fly.dev)

## Features

### 🌌 Sky Condition Scoring
- Real-time stargazing score (0-100) based on cloud cover, humidity, visibility, wind, moon phase, and light pollution (Bortle scale)
- 7-night forecast with hourly breakdown
- Multi-model weather consensus (ECMWF, GFS, ICON, GEM)
- Cloud cover hard cap: >90% clouds = score near 0

### 🗺️ Interactive Map
- OpenStreetMap / CartoDB / ESRI Satellite basemaps
- Live satellite cloud overlay (Himawari/GOES)
- RainViewer precipitation radar with animation
- NASA GIBS historical cloud data
- Light pollution overlay (VIIRS radiance + Bortle scale)
- View angle/bearing indicator with FOV sector

### 🔮 AR Sky View
- Real-time augmented reality using device camera
- Stellarium Web Engine (WASM) rendering stars, planets, constellations
- Compass HUD with heading calibration
- Guided sensor alignment (up / down / left / right) that learns each phone's roll/pitch/yaw axis mapping
- Time/date transport controls with daylight slider
- Moon phase, rise/set markers
- Sky darkness (Bortle) estimation from camera
- Capture sky photos with lens overlay

<p align="center">
  <img src="docs/ar-sky-view.png" width="45%" alt="AR Sky View" />
  &nbsp;
  <img src="docs/ar-controls.jpg" width="45%" alt="Weather Prediction" />
</p>
<p align="center">
  <img src="docs/ar-bortle.jpg" width="45%" alt="Sky Score & Bortle" />
  &nbsp;
  <img src="docs/ar-camera-settings.jpg" width="45%" alt="Camera lens simulation" />
</p>

### 🌊 Tide & Sea
- Tide predictions from [TidesAtlas](https://tidesatlas.com/) when `TIDESATLAS_API_KEY` is set (calibrated stations within 50 km, otherwise the FES2022 model at the exact point), cached per place per day
- Otherwise Open-Meteo Marine (`sea_level_height_msl`, Copernicus model), read at the chosen spot when it is on the coast
- Fallback to tide-forecast.com / cau-ca.com tables, then a clearly-labelled estimate
- Accurate high/low times with parabolic refinement; chart and table share one datum
- 7-day high/low table and chart curve, with a draggable 24h chart window
- Sea condition (mirror/calm/choppy/rough) based on wind + tide
- Tides data credits: TidesAtlas · FES2022 (LEGOS/NOVELTIS/CLS/AVISO+) · TICON-4 (GESLA/PANGAEA)

### 🔔 Smart Notifications
- Background weather checks for favorite locations
- Configurable check interval (10s testing / 4h recommended)
- Email + browser push notifications
- Per-day cloud/rain/score breakdown

### ⭐ Curated Dark Sky Spots
- Pre-loaded Vietnamese stargazing locations with Bortle ratings
- Nearby clear-skies finder with filters (max Bortle, cloud %, distance)
- Batch weather scoring for best spot within radius

### 📊 Weather Charts
- Interactive Chart.js charts with zoom/pan
- Cloud cover, temperature, humidity, visibility
- +/-12h scrollable time window

### 📅 Upcoming Sky Events
- Next 12 months for the selected location: meteor shower peaks, full and new moons,
  lunar and solar eclipses, planet oppositions and Mercury/Venus greatest elongations
- Local date and time, moon phase at each shower peak, and whether the event is visible from there
- Computed in the browser with [astronomy-engine](https://github.com/cosinekitty/astronomy) (MIT, vendored in `lib/`);
  meteor shower peaks (solar longitude) and rates from the
  [IMO Meteor Shower Calendar](https://www.imo.net/resources/calendar/)

## Tech Stack

- **Frontend**: Vanilla JS (ES modules), Chart.js, Leaflet, Stellarium Web Engine (WASM), astronomy-engine
- **Backend**: Python HTTP server, Fly.io deployment
- **APIs**: TidesAtlas, Open-Meteo (weather, marine/tide), OpenWeatherMap, AccuWeather, cau-ca.com, tide-forecast.com

## Deploy

```bash
flyctl deploy
```

Optional: enable TidesAtlas tides (the key stays on the server)

```bash
flyctl secrets set TIDESATLAS_API_KEY=your_key
```
