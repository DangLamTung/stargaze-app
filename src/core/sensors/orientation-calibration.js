/**
 * orientation-calibration.js
 *
 * Per-device mapping between the raw DeviceOrientation channels and the
 * heading/altitude pair the AR view needs.
 *
 * Phones do not agree on how roll/pitch/yaw are exposed: some mirror the yaw
 * (alpha grows counter-clockwise), some mount the sensor rotated so the tilt
 * lives in gamma instead of beta, and a few report the yaw on another channel
 * entirely. Instead of hard-coding one convention, the align wizard asks the
 * user to perform four known moves (up, down, left, right) and this module fits
 * the mapping from the measured channel response.
 */

const STORAGE_KEY = 'stargaze.orientationCalibration.v1';
const PROFILE_VERSION = 1;

/** Minimum channel response (deg) for a move to count as "detected". */
const MIN_RESPONSE_DEG = 25;
const GOOD_ERROR_DEG = 20;
const FAIR_ERROR_DEG = 35;
const GAIN_LIMIT = [0.6, 1.8];

export const ALIGN_STEPS = [
  {
    id: 'horizon',
    icon: '📱',
    instruction: 'Hold the phone upright — back camera level with the horizon',
    hint: 'Stand still, look straight ahead. This pose defines 0° altitude.',
    askDirection: true,
  },
  {
    id: 'up',
    icon: '⬆️',
    instruction: 'Point the camera straight UP at the sky',
    hint: 'Tilt the phone forward until the screen faces the ground (~90° up).',
  },
  {
    id: 'down',
    icon: '⬇️',
    instruction: 'Point the camera straight DOWN at the ground',
    hint: 'Tilt the phone back until the screen faces the sky (~90° down).',
  },
  {
    id: 'left',
    icon: '⬅️',
    instruction: 'Back to the horizon, then turn 90° to your LEFT',
    hint: 'Keep the phone upright like the first pose — only rotate your body.',
  },
  {
    id: 'right',
    icon: '➡️',
    instruction: 'Now turn 90° to your RIGHT (past the start)',
    hint: 'Keep the horizon level; only rotate your body.',
  },
];

export const ALIGN_MOVE_IDS = ALIGN_STEPS.filter(step => !step.askDirection).map(step => step.id);

export function wrap360(angle) {
  return ((angle % 360) + 360) % 360;
}

export function angleDelta(a, b) {
  let d = wrap360(a) - wrap360(b);
  if (d > 180) d -= 360;
  if (d < -180) d += 360;
  return d;
}

const isNum = value => typeof value === 'number' && Number.isFinite(value);
const clamp = (value, lo, hi) => Math.max(lo, Math.min(hi, value));
const round = (value, digits = 2) => Number(value.toFixed(digits));

/**
 * Measure each channel's response to the four guided moves.
 * Returns { alpha: { up, down, left, right }, ... } with circular deltas
 * relative to the horizon pose, or null when the channel is unusable.
 */
function measureResponses(poses, reference) {
  const responses = {};
  for (const channel of ['alpha', 'beta', 'gamma']) {
    if (!isNum(reference[channel])) continue;
    const response = {};
    let usable = true;
    for (const id of ALIGN_MOVE_IDS) {
      const pose = poses[id];
      if (!pose || !isNum(pose[channel])) {
        usable = false;
        break;
      }
      response[id] = angleDelta(pose[channel], reference[channel]);
    }
    responses[channel] = usable ? response : null;
  }
  return responses;
}

function pickChannel(responses, candidates, axis) {
  let best = null;
  for (const channel of candidates) {
    const response = responses[channel];
    if (!response) continue;
    const span =
      axis === 'pitch'
        ? Math.abs(response.up - response.down) / 2
        : Math.abs(angleDelta(response.right, response.left)) / 2;
    if (span < MIN_RESPONSE_DEG) continue;
    if (!best || span > best.span) best = { channel, span };
  }
  return best;
}

function qualityLevel(score) {
  if (score <= GOOD_ERROR_DEG) return 'good';
  if (score <= FAIR_ERROR_DEG) return 'fair';
  return 'poor';
}

/**
 * Fit a calibration profile from the recorded poses.
 *
 * @param {Object} poses  { horizon, up, down, left, right } — each pose holds the
 *                        raw channel snapshot { alpha, beta, gamma }.
 * @param {Object} options
 *   direction       compass heading (deg) the user faced in the horizon pose, or null
 *   fallbackHeading heading to keep when no absolute direction was chosen
 *   source          live sensor source, recorded so a profile is only applied to
 *                   the same kind of feed it was measured on
 * @returns {{ ok: true, profile: Object } | { ok: false, error: string }}
 */
export function computeCalibrationProfile(poses, options = {}) {
  const reference = poses && poses.horizon;
  if (!reference) return { ok: false, error: 'The reference pose is missing. Start the alignment again.' };

  const responses = measureResponses(poses, reference);
  const pitchPick = pickChannel(responses, ['beta', 'gamma', 'alpha'], 'pitch');
  if (!pitchPick) {
    return { ok: false, error: 'No up/down tilt detected. Hold each pose steady and try again.' };
  }

  const yawCandidates = ['alpha', 'beta', 'gamma'].filter(channel => channel !== pitchPick.channel);
  const yawPick = pickChannel(responses, yawCandidates, 'yaw');
  if (!yawPick) {
    return {
      ok: false,
      error: 'The left/right turn did not register separately from the tilt. Turn a full 90° and try again.',
    };
  }

  const pitch = responses[pitchPick.channel];
  const yaw = responses[yawPick.channel];

  // The "up" pose (delta is negative when handset pitches up on a standard
  // sensor) tells us which way the channel grows; fall back to "down" when the
  // up pose barely moved.
  const pitchSign = Math.sign(pitch.up) || -Math.sign(pitch.down) || 1;
  const yawSign = Math.sign(yaw.right) || -Math.sign(yaw.left) || 1;
  const pitchGain = clamp(90 / pitchPick.span, ...GAIN_LIMIT);
  const yawGain = clamp(90 / yawPick.span, ...GAIN_LIMIT);

  const checks = {
    up: Math.abs(pitchSign * pitch.up * pitchGain - 90),
    down: Math.abs(pitchSign * pitch.down * pitchGain + 90),
    left: Math.abs(yawSign * yaw.left * yawGain + 90),
    right: Math.abs(yawSign * yaw.right * yawGain - 90),
  };
  const score = Math.max(checks.up, checks.down, checks.left, checks.right);
  const level = qualityLevel(score);

  const warnings = [];
  if (level !== 'good') warnings.push('Some poses were off by a wide margin — align again for a tighter fit.');
  if (Math.abs(pitchGain - 1) > 0.35) warnings.push('The up/down tilt was much smaller than 90°.');
  if (Math.abs(yawGain - 1) > 0.35) warnings.push('The left/right turn was much smaller than 90°.');

  const rollChannel =
    ['alpha', 'beta', 'gamma'].find(
      channel => channel !== pitchPick.channel && channel !== yawPick.channel && isNum(reference[channel]),
    ) || null;

  const direction = isNum(options.direction) ? wrap360(options.direction) : null;
  const refHeading =
    direction != null ? direction : isNum(options.fallbackHeading) ? wrap360(options.fallbackHeading) : 0;

  return {
    ok: true,
    profile: {
      version: PROFILE_VERSION,
      createdAt: Date.now(),
      source: options.source || 'device-events',
      yaw: {
        channel: yawPick.channel,
        sign: yawSign,
        gain: round(yawGain, 3),
        ref: round(reference[yawPick.channel]),
      },
      pitch: {
        channel: pitchPick.channel,
        sign: pitchSign,
        gain: round(pitchGain, 3),
        ref: round(reference[pitchPick.channel]),
      },
      roll: rollChannel ? { channel: rollChannel, ref: round(reference[rollChannel]) } : null,
      refHeading: round(refHeading),
      absoluteReference: direction != null,
      quality: {
        level,
        score: round(score, 1),
        checks: {
          up: round(checks.up, 1),
          down: round(checks.down, 1),
          left: round(checks.left, 1),
          right: round(checks.right, 1),
        },
      },
      warnings,
    },
  };
}

/**
 * Apply a calibrated mapping to a raw channel snapshot.
 * Returns null when the profile does not match the live feed (or a channel is
 * missing), so callers can fall back to the default heuristic.
 */
export function applyCalibrationProfile(profile, channels) {
  if (!isValidProfile(profile) || !channels) return null;
  if (profile.source !== channels.source) return null;

  const yawRaw = channels[profile.yaw.channel];
  const pitchRaw = channels[profile.pitch.channel];
  if (!isNum(yawRaw) || !isNum(pitchRaw)) return null;

  const heading = wrap360(
    profile.refHeading + profile.yaw.sign * profile.yaw.gain * angleDelta(yawRaw, profile.yaw.ref),
  );
  const altitude = clamp(profile.pitch.sign * profile.pitch.gain * angleDelta(pitchRaw, profile.pitch.ref), -90, 90);

  let roll = null;
  if (profile.roll && isNum(channels[profile.roll.channel])) {
    roll = angleDelta(channels[profile.roll.channel], profile.roll.ref);
  }

  return { heading, altitude, roll };
}

export function isValidProfile(profile) {
  return Boolean(
    profile &&
    profile.version === PROFILE_VERSION &&
    profile.yaw &&
    isNum(profile.yaw.ref) &&
    isNum(profile.yaw.sign) &&
    isNum(profile.yaw.gain) &&
    profile.pitch &&
    isNum(profile.pitch.ref) &&
    isNum(profile.pitch.sign) &&
    isNum(profile.pitch.gain) &&
    isNum(profile.refHeading),
  );
}

/** Human readable summary used by the align wizard result card. */
export function describeCalibration(profile) {
  if (!isValidProfile(profile)) return null;
  const fmt = part => `${part.channel} × ${part.sign > 0 ? '+' : '−'}${part.gain.toFixed(2)}`;

  // W3C reference behaviour: yaw grows counter-clockwise on alpha, and a phone
  // pitched up reports a smaller beta (hence the negative sign).
  const yawIsStandard = profile.yaw.channel === 'alpha' && profile.yaw.sign < 0;
  const pitchIsStandard = profile.pitch.channel === 'beta' && profile.pitch.sign < 0;

  let headingNote = 'standard W3C yaw';
  if (!yawIsStandard) {
    headingNote = profile.yaw.channel === 'alpha' ? 'mirrored yaw — corrected' : 'yaw axis swapped — remapped';
  }

  let pitchNote = 'standard W3C pitch';
  if (!pitchIsStandard) {
    pitchNote = profile.pitch.channel === 'beta' ? 'inverted pitch — corrected' : 'pitch axis swapped — remapped';
  }

  return {
    heading: fmt(profile.yaw),
    pitch: fmt(profile.pitch),
    quality: profile.quality ? profile.quality.level : 'fair',
    score: profile.quality ? profile.quality.score : 0,
    headingNote,
    pitchNote,
    reference: profile.absoluteReference
      ? 'compass direction captured in step 1'
      : 'relative — tap 🧭 while facing north to set north',
    warnings: (profile.warnings || []).slice(),
  };
}

export function getDeviceFingerprint() {
  const ua = typeof navigator !== 'undefined' ? navigator.userAgent || 'unknown' : 'unknown';
  const size = typeof screen !== 'undefined' ? `${screen.width}x${screen.height}` : '0x0';
  return `${ua}|${size}`;
}

export function loadStoredProfile() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || parsed.version !== PROFILE_VERSION) return null;
    if (parsed.fingerprint !== getDeviceFingerprint()) return null;
    return isValidProfile(parsed.profile) ? parsed.profile : null;
  } catch (_) {
    return null;
  }
}

export function saveStoredProfile(profile) {
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ version: PROFILE_VERSION, fingerprint: getDeviceFingerprint(), profile }),
    );
    return true;
  } catch (_) {
    return false;
  }
}

export function clearStoredProfile() {
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch (_) {
    /* storage unavailable */
  }
}
