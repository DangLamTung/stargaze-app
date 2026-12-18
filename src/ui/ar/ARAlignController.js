/**
 * ARAlignController.js
 * Guided sensor alignment wizard.
 *
 * Phones expose roll/pitch/yaw differently, so instead of trusting one fixed
 * mapping the wizard walks the user through four known poses — horizon, up,
 * down, left, right — and hands the captured samples to the calibration module,
 * which learns this phone's channel order and sign.
 */

import {
  ALIGN_STEPS,
  angleDelta,
  computeCalibrationProfile,
  describeCalibration,
  wrap360,
} from '../../core/sensors/orientation-calibration.js';
import { orientationAdapter } from '../../core/sensors/DeviceOrientationAdapter.js';

const SAMPLE_BUFFER = 20;
const STABLE_MS = 900;
const MOVE_THRESHOLD_DEG = 25;
const SPREAD_TOLERANCE_DEG = 2.5;
const BANNER_DISMISS_KEY = 'stargaze.arAlignBannerDismissed';
const BANNER_TIMEOUT_MS = 15000;

const QUALITY_LABELS = { good: 'Excellent', fair: 'Fair', poor: 'Poor' };
const CHANNELS = ['alpha', 'beta', 'gamma'];

function circularSpread(samples, key) {
  if (!samples.length) return 0;
  const ref = samples[samples.length - 1][key];
  let spread = 0;
  for (const sample of samples) {
    if (sample[key] === null) continue;
    spread = Math.max(spread, Math.abs(angleDelta(sample[key], ref)));
  }
  return spread;
}

function linearSpread(samples, key) {
  let min = Infinity;
  let max = -Infinity;
  for (const sample of samples) {
    if (sample[key] === null) continue;
    min = Math.min(min, sample[key]);
    max = Math.max(max, sample[key]);
  }
  return min === Infinity ? 0 : max - min;
}

export class ARAlignController {
  constructor() {
    this.initialized = false;
    this.isOpen = false;
    this.status = 'idle';
    this.stepIndex = 0;
    this.poses = {};
    this.samples = [];
    this.steadySince = 0;
    this.lastPose = null;
    this.direction = null;
    this.profile = null;
    this.liveCheckEl = null;
    this.bannerTimer = null;
    this.dom = null;
    this.boundOnSensor = sensorData => this.onSensor(sensorData);
  }

  init() {
    if (this.initialized) return this.dom;
    this.initialized = true;

    const $ = id => document.getElementById(id);
    this.dom = {
      overlay: $('ar-align-overlay'),
      icon: $('ar-align-icon'),
      stepLabel: $('ar-align-step-label'),
      instruction: $('ar-align-instruction'),
      hint: $('ar-align-hint'),
      progressBar: $('ar-align-progress-bar'),
      direction: $('ar-align-direction'),
      directionRow: $('ar-align-direction-row'),
      alpha: $('ar-align-alpha'),
      beta: $('ar-align-beta'),
      gamma: $('ar-align-gamma'),
      steadyBar: $('ar-align-steady-bar'),
      status: $('ar-align-status'),
      result: $('ar-align-result'),
      record: $('ar-align-record'),
      back: $('ar-align-back'),
      close: $('ar-align-close'),
      apply: $('ar-align-apply'),
      retry: $('ar-align-retry'),
      banner: $('ar-align-banner'),
      bannerStart: $('ar-align-banner-start'),
      bannerDismiss: $('ar-align-banner-dismiss'),
    };

    if (!this.dom.overlay) {
      this.dom = null;
      return null;
    }

    this.bindEvents();
    this.syncButtons();
    return this.dom;
  }

  bindEvents() {
    const dom = this.dom;
    dom.record?.addEventListener('click', () => this.record());
    dom.back?.addEventListener('click', () => this.goBack());
    dom.close?.addEventListener('click', () => this.close());
    dom.retry?.addEventListener('click', () => this.open());
    dom.apply?.addEventListener('click', () => this.apply());
    dom.directionRow?.addEventListener('click', event => {
      const chip = event.target.closest('.ar-align-dir');
      if (!chip) return;
      this.direction = chip.dataset.dir === '' ? null : Number(chip.dataset.dir);
      this.markDirectionChips();
    });
    dom.bannerStart?.addEventListener('click', () => this.open());
    dom.bannerDismiss?.addEventListener('click', () => {
      dom.banner?.classList.add('hidden');
      try {
        localStorage.setItem(BANNER_DISMISS_KEY, '1');
      } catch (_) {
        /* storage unavailable */
      }
    });
  }

  /** Prompts first-time users whose sensors have never been aligned. */
  maybeShowHint() {
    const dom = this.init();
    if (!dom) return;
    this.syncButtons();
    if (orientationAdapter.isMocking || orientationAdapter.hasCalibration()) return;
    try {
      if (localStorage.getItem(BANNER_DISMISS_KEY) === '1') return;
    } catch (_) {
      /* storage unavailable */
    }
    dom.banner?.classList.remove('hidden');
    clearTimeout(this.bannerTimer);
    this.bannerTimer = setTimeout(() => dom.banner?.classList.add('hidden'), BANNER_TIMEOUT_MS);
  }

  open() {
    const dom = this.init();
    if (!dom) return;

    this.isOpen = true;
    this.status = 'capturing';
    this.stepIndex = 0;
    this.poses = {};
    this.direction = null;
    this.lastPose = null;
    this.profile = null;

    clearTimeout(this.bannerTimer);
    dom.banner?.classList.add('hidden');
    dom.overlay.classList.remove('hidden');
    dom.result.classList.add('hidden');
    dom.result.textContent = '';
    this.liveCheckEl = null;
    dom.record.classList.remove('hidden');
    dom.apply.classList.add('hidden');
    dom.retry.classList.add('hidden');

    orientationAdapter.addListener(this.boundOnSensor);
    this.renderStep();
  }

  close() {
    if (!this.isOpen) return;
    this.isOpen = false;
    this.status = 'idle';
    orientationAdapter.removeListener(this.boundOnSensor);
    this.dom?.overlay.classList.add('hidden');
    this.syncButtons();
  }

  renderStep() {
    const dom = this.dom;
    const step = ALIGN_STEPS[this.stepIndex];

    this.samples = [];
    this.steadySince = 0;

    dom.icon.textContent = step.icon;
    dom.stepLabel.textContent = `Step ${this.stepIndex + 1} of ${ALIGN_STEPS.length}`;
    dom.instruction.textContent = step.instruction;
    dom.hint.textContent = step.hint;
    dom.progressBar.style.width = `${(this.stepIndex / ALIGN_STEPS.length) * 100}%`;
    dom.direction.classList.toggle('hidden', !step.askDirection);
    dom.steadyBar.style.width = '0%';
    dom.back.disabled = this.stepIndex === 0;
    dom.record.textContent = step.askDirection ? 'Set reference' : 'Record pose';
    this.markDirectionChips();
    this.setStatus(
      step.askDirection ? 'Pick the direction you face, then hold still.' : 'Move into the pose, then hold still.',
    );
  }

  markDirectionChips() {
    const chips = this.dom.directionRow ? this.dom.directionRow.querySelectorAll('.ar-align-dir') : [];
    chips.forEach(chip => {
      const value = chip.dataset.dir === '' ? null : Number(chip.dataset.dir);
      chip.classList.toggle('active', value === this.direction);
    });
  }

  onSensor(sensorData) {
    if (!this.isOpen) return;
    const raw = orientationAdapter.getRawChannels();
    if (raw.alpha === null || raw.alpha === undefined) {
      this.setStatus('Waiting for motion sensors…');
      return;
    }

    this.renderReadout(raw);
    if (this.status === 'result') {
      this.renderLiveCheck(sensorData);
      return;
    }
    if (this.status !== 'capturing') return;

    this.samples.push({ alpha: raw.alpha, beta: raw.beta, gamma: raw.gamma });
    if (this.samples.length > SAMPLE_BUFFER) this.samples.shift();
    this.updateSteadiness(Date.now());
  }

  renderReadout(raw) {
    const dom = this.dom;
    if (dom.alpha) dom.alpha.textContent = `${raw.alpha.toFixed(0)}°`;
    if (dom.beta) dom.beta.textContent = raw.beta === null ? '--' : `${raw.beta.toFixed(0)}°`;
    if (dom.gamma) dom.gamma.textContent = raw.gamma === null ? '--' : `${raw.gamma.toFixed(0)}°`;
  }

  updateSteadiness(now) {
    const steady = this.isSteady();
    const moved = this.lastPose ? this.hasMoved() : true;

    if (steady && moved) {
      if (!this.steadySince) this.steadySince = now;
    } else {
      this.steadySince = 0;
    }

    const elapsed = this.steadySince ? now - this.steadySince : 0;
    const progress = Math.min(1, elapsed / STABLE_MS);
    this.dom.steadyBar.style.width = `${(progress * 100).toFixed(0)}%`;

    if (progress >= 1) {
      this.record();
      return;
    }
    if (!steady) this.setStatus('Hold still — the sensors are still moving.');
    else if (!moved) this.setStatus('Move further into the pose…');
    else this.setStatus('Hold steady…');
  }

  isSteady() {
    if (this.samples.length < 6) return false;
    return (
      circularSpread(this.samples, 'alpha') <= SPREAD_TOLERANCE_DEG &&
      linearSpread(this.samples, 'beta') <= SPREAD_TOLERANCE_DEG &&
      linearSpread(this.samples, 'gamma') <= SPREAD_TOLERANCE_DEG
    );
  }

  hasMoved() {
    const pose = this.averagePose();
    if (!pose || !this.lastPose) return true;
    let largest = 0;
    for (const channel of CHANNELS) {
      if (this.lastPose[channel] === null || pose[channel] === null) continue;
      largest = Math.max(largest, Math.abs(angleDelta(pose[channel], this.lastPose[channel])));
    }
    return largest >= MOVE_THRESHOLD_DEG;
  }

  averagePose() {
    if (!this.samples.length) return null;
    let sin = 0;
    let cos = 0;
    const betas = [];
    const gammas = [];
    for (const sample of this.samples) {
      const rad = (sample.alpha * Math.PI) / 180;
      sin += Math.sin(rad);
      cos += Math.cos(rad);
      if (sample.beta !== null) betas.push(sample.beta);
      if (sample.gamma !== null) gammas.push(sample.gamma);
    }
    const mean = values => (values.length ? values.reduce((a, b) => a + b, 0) / values.length : null);
    return {
      alpha: wrap360((Math.atan2(sin, cos) * 180) / Math.PI),
      beta: mean(betas),
      gamma: mean(gammas),
    };
  }

  record() {
    if (this.status !== 'capturing') return;
    const pose = this.averagePose();
    if (!pose) {
      this.setStatus('No sensor samples yet — wait a moment.');
      return;
    }

    const step = ALIGN_STEPS[this.stepIndex];
    this.poses[step.id] = pose;
    this.lastPose = pose;
    this.samples = [];
    this.steadySince = 0;
    this.dom.steadyBar.style.width = '0%';

    if (this.stepIndex < ALIGN_STEPS.length - 1) {
      this.stepIndex += 1;
      this.renderStep();
    } else {
      this.finish();
    }
  }

  goBack() {
    if (this.stepIndex === 0) return;
    this.stepIndex -= 1;
    const previous = ALIGN_STEPS[this.stepIndex];
    delete this.poses[previous.id];
    this.lastPose = this.stepIndex > 0 ? this.poses[ALIGN_STEPS[this.stepIndex - 1].id] || null : null;
    this.status = 'capturing';
    this.dom.result.classList.add('hidden');
    this.dom.result.textContent = '';
    this.dom.record.classList.remove('hidden');
    this.dom.apply.classList.add('hidden');
    this.dom.retry.classList.add('hidden');
    this.renderStep();
  }

  finish() {
    this.status = 'result';
    this.dom.record.classList.add('hidden');
    this.dom.progressBar.style.width = '100%';
    this.dom.direction.classList.add('hidden');
    this.dom.instruction.textContent = 'All four poses captured';
    this.dom.hint.textContent = 'Check the mapping below, then tap Apply to use it in AR.';
    this.dom.icon.textContent = '✅';

    const raw = orientationAdapter.getRawChannels();
    const result = computeCalibrationProfile(this.poses, {
      direction: this.direction,
      fallbackHeading: orientationAdapter.getHeading(),
      source: raw.source || 'device-events',
    });

    if (!result.ok) {
      this.showError(result.error);
      return;
    }

    this.profile = result.profile;
    this.renderResult(result.profile);
    this.dom.apply.classList.remove('hidden');
    this.dom.retry.classList.remove('hidden');
  }

  showError(message) {
    const dom = this.dom;
    dom.result.classList.remove('hidden');
    dom.result.textContent = '';
    const title = document.createElement('div');
    title.className = 'ar-align-result-title error';
    title.textContent = message;
    dom.result.append(title);
    dom.retry.classList.remove('hidden');
    dom.apply.classList.add('hidden');
    this.setStatus('Alignment failed — tap Retry.');
  }

  renderResult(profile) {
    const dom = this.dom;
    const info = describeCalibration(profile);
    dom.result.classList.remove('hidden');
    dom.result.textContent = '';

    const title = document.createElement('div');
    title.className = `ar-align-result-title ${info.quality}`;
    title.textContent = `Alignment captured · ${QUALITY_LABELS[info.quality] || info.quality}`;
    dom.result.append(title);

    const rows = [
      ['Heading axis', info.heading, info.headingNote],
      ['Pitch axis', info.pitch, info.pitchNote],
      ['North reference', info.reference],
      ['Accuracy', `±${info.score.toFixed(0)}°`, 'max pose error'],
    ];
    for (const [label, value, note] of rows) {
      const row = document.createElement('div');
      row.className = 'ar-align-result-row';
      const key = document.createElement('span');
      key.textContent = label;
      const val = document.createElement('b');
      val.textContent = value;
      row.append(key, val);
      if (note) {
        const small = document.createElement('em');
        small.textContent = note;
        row.append(small);
      }
      dom.result.append(row);
    }

    for (const warning of info.warnings) {
      const line = document.createElement('p');
      line.className = 'ar-align-warning';
      line.textContent = warning;
      dom.result.append(line);
    }

    this.liveCheckEl = document.createElement('p');
    this.liveCheckEl.className = 'ar-align-live-check';
    this.liveCheckEl.textContent = 'Live check: point at a known star to verify.';
    dom.result.append(this.liveCheckEl);
    this.renderLiveCheck({
      heading: orientationAdapter.getHeading(),
      altitude: orientationAdapter.getAltitude(),
    });
    this.setStatus('Apply to use this mapping.');
  }

  renderLiveCheck(sensorData) {
    if (!this.liveCheckEl || !sensorData) return;
    this.liveCheckEl.textContent = `Live: ${sensorData.heading.toFixed(0)}° heading · ${sensorData.altitude.toFixed(
      0,
    )}° altitude`;
  }

  apply() {
    if (!this.profile) return;
    orientationAdapter.setCalibration(this.profile);
    this.profile = null;
    this.syncButtons();
    this.close();
  }

  setStatus(message) {
    if (this.dom && this.dom.status) this.dom.status.textContent = message;
  }

  syncButtons() {
    const hasCalibration = orientationAdapter.hasCalibration();
    document.getElementById('ar-calibrate-btn')?.classList.toggle('calibrated', hasCalibration);
    const alignBtn = document.getElementById('ar-align-btn');
    if (alignBtn) {
      alignBtn.classList.toggle('aligned', hasCalibration);
      alignBtn.classList.toggle('pulse', !hasCalibration);
    }
  }

  destroy() {
    clearTimeout(this.bannerTimer);
    this.close();
  }
}

export const arAlignController = new ARAlignController();
