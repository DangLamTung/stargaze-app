/**
 * DeviceOrientationAdapter.js
 * Standardized orientation adapter handling:
 * - W3C DeviceOrientation API (alpha, beta, gamma)
 * - iOS Safari specific webkitCompassHeading (true north)
 * - AbsoluteOrientationSensor API (Sensor API spec)
 * - Mock/Simulated orientation events for testing on non-mobile devices
 * - Per-device axis mapping learnt from the guided up/down/left/right alignment
 */

import { emit } from '../events.js';
import {
  angleDelta,
  applyCalibrationProfile,
  clearStoredProfile,
  loadStoredProfile,
  saveStoredProfile,
  wrap360,
} from './orientation-calibration.js';

let adapterInstance = null;

export class DeviceOrientationAdapter {
  constructor() {
    this.smoothHeading = 0;
    this.smoothAltitude = 45;
    this.smoothRoll = 0;
    this.headingOffset = 0;
    this.lpFactor = 0.1;
    this.isSensorReady = false;
    this.sensorType = 'none';
    this.listeners = new Set();
    this.absSensor = null;

    // Latest raw channel snapshot ({ alpha, beta, gamma, source, absolute }).
    // Normalized to the W3C convention so one mapping covers every sensor source.
    this.rawChannels = { alpha: null, beta: null, gamma: null, source: 'none', absolute: false };
    // Measured per-device axis mapping (null = built-in heuristic).
    this.calibration = loadStoredProfile();

    // Simulation / Mock state
    this.isMocking = false;
    this.mockHeading = 0;
    this.mockAltitude = 45;
    this.mockRoll = 0;

    this.boundHandleDeviceOrientation = this.handleDeviceOrientation.bind(this);
  }

  static getInstance() {
    if (!adapterInstance) {
      adapterInstance = new DeviceOrientationAdapter();
    }
    return adapterInstance;
  }

  // --- Helper Math ---
  static angleDelta(a, b) {
    return angleDelta(a, b);
  }

  static quatToHdg(q) {
    const x = q[0],
      y = q[1],
      z = q[2],
      w = q[3];
    return ((Math.atan2(2 * (x * y + w * z), 1 - 2 * (y * y + z * z)) * 180) / Math.PI + 360) % 360;
  }

  static quatToAlt(q) {
    const x = q[0],
      y = q[1];
    return (Math.asin(Math.max(-1, Math.min(1, 1 - 2 * (x * x + y * y)))) * 180) / Math.PI;
  }

  /**
   * Request iOS orientation permissions if required by Safari
   */
  async requestPermission() {
    if (
      typeof DeviceOrientationEvent !== 'undefined' &&
      typeof DeviceOrientationEvent.requestPermission === 'function'
    ) {
      try {
        const response = await DeviceOrientationEvent.requestPermission();
        return response === 'granted';
      } catch (err) {
        console.warn('[DeviceOrientationAdapter] iOS permission request failed:', err);
        return false;
      }
    }
    return true; // No permission required (Android / Desktop / Chrome)
  }

  /**
   * Start listening to orientation sensors (or simulation)
   */
  async start() {
    if (this.isMocking) {
      this.isSensorReady = true;
      this.sensorType = 'mock';
      return 'mock';
    }

    if (!this.calibration) this.calibration = loadStoredProfile();

    // 1. Try W3C AbsoluteOrientationSensor
    if (typeof window.AbsoluteOrientationSensor !== 'undefined') {
      try {
        this.absSensor = new window.AbsoluteOrientationSensor({ frequency: 60 });
        this.absSensor.addEventListener('reading', () => {
          if (this.isMocking) return;
          const q = this.absSensor.quaternion;
          if (q) {
            this.isSensorReady = true;
            this.sensorType = 'absolute-sensor';
            const heading = DeviceOrientationAdapter.quatToHdg(q);
            const altitude = DeviceOrientationAdapter.quatToAlt(q);
            this.applyChannels(
              { alpha: heading, beta: altitude, gamma: null, source: 'absolute-sensor', absolute: true },
              { heading, altitude, roll: null },
            );
          }
        });
        this.absSensor.addEventListener('error', () => {
          this.absSensor = null;
          this.fallbackToDeviceEvents();
        });
        this.absSensor.start();
        this.isSensorReady = true;
        this.sensorType = 'absolute-sensor';
        return 'absolute-sensor';
      } catch (e) {
        this.absSensor = null;
      }
    }

    // 2. Fall back to window deviceorientation / deviceorientationabsolute
    return this.fallbackToDeviceEvents();
  }

  fallbackToDeviceEvents() {
    window.addEventListener('deviceorientationabsolute', this.boundHandleDeviceOrientation, true);
    window.addEventListener('deviceorientation', this.boundHandleDeviceOrientation, true);
    this.sensorType = 'device-events';
    return 'device-events';
  }

  /**
   * Primary event handler processing W3C and iOS webkitCompassHeading events
   */
  handleDeviceOrientation(event) {
    if (this.isMocking) return;
    const channels = this.readEventChannels(event);
    this.applyChannels(channels, this.legacyOrientation(channels));
  }

  /**
   * Normalize a DeviceOrientation event into W3C alpha/beta/gamma channels.
   * iOS exposes a true-north compass heading instead of alpha; convert it so the
   * same calibration mapping applies to every phone.
   */
  readEventChannels(event) {
    const hasCompass = event.webkitCompassHeading !== undefined && event.webkitCompassHeading !== null;
    let alpha = null;
    if (hasCompass) {
      alpha = wrap360(360 - event.webkitCompassHeading);
      this.sensorType = 'ios-webkit-compass';
    } else if (event.alpha !== null && event.alpha !== undefined) {
      alpha = wrap360(event.alpha);
    }
    return {
      alpha,
      beta: event.beta === undefined ? null : event.beta,
      gamma: event.gamma === undefined ? null : event.gamma,
      source: 'device-events',
      absolute: hasCompass || event.absolute === true,
      compass: hasCompass,
    };
  }

  /**
   * Built-in (uncalibrated) heading/altitude estimate. Used until the user runs
   * the align wizard and as a fallback if a calibrated channel is missing.
   */
  legacyOrientation(channels) {
    let isLandscape = false;
    try {
      if (screen.orientation?.type) {
        isLandscape = String(screen.orientation.type).startsWith('landscape');
      }
    } catch (e) {
      // Ignored: screen orientation fallback
    }

    let heading = null;
    if (channels.alpha !== null) {
      // webkitCompassHeading is already a screen-relative compass heading.
      let screenAngle = 0;
      if (!channels.compass) {
        try {
          screenAngle = screen.orientation?.angle ?? window.orientation ?? 0;
        } catch (e) {
          // Ignored: fallback angle
        }
      }
      heading = wrap360(channels.alpha - screenAngle);
    }

    const pitchAngle = isLandscape ? 90 - Math.abs(channels.gamma || 0) : 90 - (channels.beta || 0);
    const altitude = Math.max(-90, Math.min(90, pitchAngle));

    return { heading, altitude, roll: channels.gamma };
  }

  /**
   * Smooth the incoming sample and publish it.
   * @param {Object} channels raw channel snapshot
   * @param {Object} fallback heading/altitude/roll from the built-in heuristic
   */
  applyChannels(channels, fallback) {
    this.rawChannels = channels;

    let heading = fallback.heading;
    let altitude = fallback.altitude;
    let roll = fallback.roll;

    if (this.calibration) {
      const mapped = applyCalibrationProfile(this.calibration, channels);
      if (mapped) {
        heading = mapped.heading;
        altitude = mapped.altitude;
        if (mapped.roll !== null) roll = mapped.roll;
      }
    }

    if (heading !== null && !isNaN(heading)) {
      this.isSensorReady = true;
      this.smoothHeading += this.lpFactor * angleDelta(heading, this.smoothHeading);
    }

    if (altitude !== null && !isNaN(altitude)) {
      this.smoothAltitude += this.lpFactor * (altitude - this.smoothAltitude);
    }

    if (roll !== null && !isNaN(roll)) {
      this.smoothRoll += this.lpFactor * (roll - this.smoothRoll);
    }

    this.notifyListeners();
  }

  /**
   * Enable/disable simulator mode
   */
  setMockMode(enabled) {
    this.isMocking = enabled;
    if (enabled) {
      this.isSensorReady = true;
      this.sensorType = 'mock';
      this.smoothHeading = this.mockHeading;
      this.smoothAltitude = this.mockAltitude;
      this.smoothRoll = this.mockRoll;
      this.notifyListeners();
    }
  }

  /**
   * Set simulated orientation values
   */
  setMockValues(heading, altitude, roll = 0) {
    this.mockHeading = ((heading % 360) + 360) % 360;
    this.mockAltitude = Math.max(-90, Math.min(90, altitude));
    this.mockRoll = roll;

    if (this.isMocking) {
      this.smoothHeading = this.mockHeading;
      this.smoothAltitude = this.mockAltitude;
      this.smoothRoll = this.mockRoll;
      this.notifyListeners();
    }
  }

  stop() {
    if (this.absSensor) {
      this.absSensor.stop();
      this.absSensor = null;
    }
    window.removeEventListener('deviceorientationabsolute', this.boundHandleDeviceOrientation, true);
    window.removeEventListener('deviceorientation', this.boundHandleDeviceOrientation, true);
    this.isSensorReady = false;
    this.sensorType = 'none';
  }

  getHeading() {
    return (this.smoothHeading - this.headingOffset + 360) % 360;
  }

  getAltitude() {
    return this.smoothAltitude;
  }

  getRoll() {
    return this.smoothRoll;
  }

  /** Latest raw channel snapshot — consumed by the align wizard. */
  getRawChannels() {
    return { ...this.rawChannels };
  }

  getCalibration() {
    return this.calibration;
  }

  hasCalibration() {
    return Boolean(this.calibration);
  }

  /** True when a stored mapping is actually driving the live feed. */
  isCalibrationActive() {
    return Boolean(this.calibration && this.calibration.source === this.rawChannels.source);
  }

  /**
   * Install a measured axis mapping. Values jump straight to the mapped pose so
   * the sky does not crawl towards the corrected orientation.
   */
  setCalibration(profile, { persist = true } = {}) {
    this.calibration = profile || null;
    if (persist) {
      if (profile) saveStoredProfile(profile);
      else clearStoredProfile();
    }
    this.snapToCalibration();
    this.notifyListeners();
  }

  clearCalibration() {
    this.setCalibration(null);
  }

  snapToCalibration() {
    if (!this.calibration) return;
    const mapped = applyCalibrationProfile(this.calibration, this.rawChannels);
    if (!mapped) return;
    this.smoothHeading = mapped.heading;
    this.smoothAltitude = mapped.altitude;
    if (mapped.roll !== null) this.smoothRoll = mapped.roll;
    // The profile already carries the absolute (or inherited) yaw reference.
    this.headingOffset = 0;
  }

  resetHeadingOffset() {
    this.headingOffset = this.smoothHeading;
  }

  addListener(callback) {
    this.listeners.add(callback);
  }

  removeListener(callback) {
    this.listeners.delete(callback);
  }

  notifyListeners() {
    const data = {
      heading: this.getHeading(),
      altitude: this.getAltitude(),
      roll: this.getRoll(),
      sensorType: this.sensorType,
      isMock: this.isMocking,
      calibrated: this.isCalibrationActive(),
    };
    this.listeners.forEach(fn => fn(data));
    emit('sensor:orientation', data);
  }
}

export const orientationAdapter = DeviceOrientationAdapter.getInstance();
