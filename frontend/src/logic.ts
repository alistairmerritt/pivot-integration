// Pure rules behind the cards: what a bank shows and which rows appear.
// Ported from the button-card templates (docs: assets/dashboard-example.yaml),
// with the fixes listed in the 0.0.93 changelog.

import {
  ANNOUNCEABLE_DOMAINS,
  DEFAULT_BANK_COLORS,
  MAX_TIMER_PRESETS,
  NUM_BANKS,
  TIMER_PRESETS,
  UNSET_STATES,
  deviceIds,
  type BankIds,
} from './const';
import type { HassEntity, HomeAssistant } from './types';

export function num(value: string | undefined, fallback: number): number {
  const n = value === undefined ? NaN : parseFloat(value);
  return Number.isFinite(n) ? n : fallback;
}

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** On a light card a near-white bank colour disappears; mix it toward grey for display. */
export function legibleOnLight(hex: string): string {
  const rgb = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
  const lum = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255;
  if (lum <= 0.82) return hex;
  return '#' + rgb.map((c) => Math.round(c * 0.45 + 0x70 * 0.55).toString(16).padStart(2, '0')).join('');
}

export function validHex(value: string | undefined): string | undefined {
  return value && /^#[0-9a-f]{6}$/i.test(value.trim()) ? value.trim() : undefined;
}

export interface BankView {
  n: number;
  ids: BankIds;
  /** The raw bank assignment (an entity ID, "timer", or empty). */
  raw: string;
  isTimer: boolean;
  entityId?: string;
  domain: string;
  bound?: HassEntity;
  value: number;
  passive: boolean;
  color: string;
  active: boolean;
  controlOn: boolean;
}

export function readBank(hass: HomeAssistant, suffix: string, n: number): BankView {
  const dev = deviceIds(suffix);
  const ids = dev.bank(n);
  const raw = (hass.states[ids.entity]?.state ?? '').trim();
  const isTimer = raw.toLowerCase() === 'timer';
  const entityId = !isTimer && raw.includes('.') && !UNSET_STATES.has(raw.toLowerCase()) ? raw : undefined;
  return {
    n,
    ids,
    raw,
    isTimer,
    entityId,
    domain: entityId ? entityId.split('.')[0] : '',
    bound: entityId ? hass.states[entityId] : undefined,
    value: clamp(num(hass.states[ids.value]?.state, 0), 0, 100),
    passive: hass.states[ids.passive]?.state === 'on',
    color: validHex(hass.states[ids.color]?.state) ?? DEFAULT_BANK_COLORS[n - 1],
    active: Math.round(num(hass.states[dev.activeBank]?.state, NaN)) === n,
    controlOn: hass.states[dev.toggle('control_mode')]?.state === 'on',
  };
}

/** The bound entity exists and has a usable state (the timer always counts). */
export function isLive(bank: BankView): boolean {
  if (bank.isTimer) return true;
  return !!bank.bound && !UNSET_STATES.has(bank.bound.state);
}

export function bankName(bank: BankView): string {
  if (bank.isTimer) return 'Timer';
  if (bank.entityId) return bank.bound?.attributes.friendly_name || bank.entityId;
  return 'No entity assigned';
}

/** The bank has an entity or the timer assigned to it. */
export const isAssigned = (bank: BankView) => bank.isTimer || !!bank.entityId;

/** The bank the dial is on, if the active-bank entity reads 1–4. */
export function activeBankNumber(hass: HomeAssistant, suffix: string): number | undefined {
  const n = Math.round(num(hass.states[deviceIds(suffix).activeBank]?.state, NaN));
  return n >= 1 && n <= NUM_BANKS ? n : undefined;
}

/** The first bank assigned to the timer. */
export function timerBankNumber(hass: HomeAssistant, suffix: string): number | undefined {
  for (let n = 1; n <= NUM_BANKS; n++) if (readBank(hass, suffix, n).isTimer) return n;
  return undefined;
}

/** Bank numbers for a list-style `banks` option ('all' or a list), optionally without the empty ones. */
export function banksToShow(hass: HomeAssistant, suffix: string, banks: 'all' | readonly number[], hideUnassigned: boolean): number[] {
  const list = banks === 'all' ? [1, 2, 3, 4] : [...new Set(banks)].sort((a, b) => a - b);
  return hideUnassigned ? list.filter((n) => isAssigned(readBank(hass, suffix, n))) : list;
}

export const showMirror = (bank: BankView) => bank.domain === 'light';
export const showAnnounce = (bank: BankView) => ANNOUNCEABLE_DOMAINS.has(bank.domain) && !bank.passive;
export const showSlider = (bank: BankView) => !bank.passive && (bank.isTimer || !!bank.entityId);

// ── Timer ──────────────────────────────────────────────────────────────────

export interface TimerView {
  /** The timer entities exist (they are disabled by default). */
  enabled: boolean;
  state: string;
  durationMin?: number;
  remainingSecs?: number;
  /** Length of the timer shown, from the state's total_seconds attribute. */
  totalSecs?: number;
}

export function readTimer(hass: HomeAssistant, suffix: string, nowMs: number): TimerView {
  const ids = deviceIds(suffix);
  const st = hass.states[ids.timerState];
  if (!st) return { enabled: false, state: 'idle' };
  const duration = num(hass.states[ids.timerDuration]?.state, NaN);
  const end = hass.states[ids.timerEnd]?.state ?? '';
  let remainingSecs: number | undefined;
  if (st.state === 'running' && /^\d{4}-\d{2}-\d{2}T/.test(end)) {
    remainingSecs = Math.max(0, Math.round((Date.parse(end) - nowMs) / 1000));
  } else if (st.state === 'paused' && /^P\d+$/.test(end)) {
    remainingSecs = parseInt(end.slice(1), 10);
  }
  const total = Number(st.attributes?.total_seconds);
  return {
    enabled: true,
    state: st.state,
    durationMin: Number.isFinite(duration) ? duration : undefined,
    remainingSecs,
    totalSecs: Number.isFinite(total) && total > 0 ? total : undefined,
  };
}

export function formatClock(totalSecs: number): string {
  const secs = Math.max(0, Math.floor(totalSecs));
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = String(secs % 60).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
}

const mins = (m: number) => `${m} ${m === 1 ? 'min' : 'mins'}`;

/** Python's round(): halves go to the even neighbour (round(30.5) == 30). */
function roundHalfEven(x: number): number {
  const r = Math.round(x);
  return Math.abs(x % 1) === 0.5 && r % 2 !== 0 ? r - 1 : r;
}

/** Minutes the integration derives from a knob value (bank_control.py, same arithmetic). */
export function minutesFromValue(value: number): number {
  return clamp(roundHalfEven(1 + (value / 100.0) * (60 - 1)), 1, 60);
}

/** Bank value whose gauge matches a duration. */
export function valueFromMinutes(minutes: number): number {
  return clamp(((minutes - 1) / 59) * 100, 0, 100);
}

/** Legacy minutes for a bank value, used only when the timer entities are disabled. */
function legacyMinutes(value: number): number {
  const preset = TIMER_PRESETS.find((p) => p.value === Math.round(value));
  return preset ? preset.minutes : Math.round((value / 100) * 60);
}

export function timerLabel(timer: TimerView, bankValue: number): string {
  if (timer.state === 'alerting') return 'Timer Finished';
  if (timer.state === 'running' && timer.remainingSecs !== undefined) return formatClock(timer.remainingSecs);
  if (timer.state === 'paused' && timer.remainingSecs !== undefined) return `Paused – ${formatClock(timer.remainingSecs)}`;
  if (timer.enabled && timer.durationMin !== undefined) return mins(Math.round(timer.durationMin));
  return mins(legacyMinutes(bankValue));
}

/** Bar position for the timer bank: the time left while counting, the duration while idle. */
export function timerBarValue(timer: TimerView, bankValue: number): number {
  // The timer's own length; the dial's duration only if Pivot didn't give it
  // (a voice timer alongside the dial's, or one under a minute, differ).
  const total = timer.totalSecs ?? (timer.durationMin !== undefined ? timer.durationMin * 60 : undefined);
  if ((timer.state === 'running' || timer.state === 'paused') && timer.remainingSecs !== undefined && total) {
    // A voice timer can run longer than the stored duration; trust the gauge then.
    if (timer.remainingSecs <= total + 2) return clamp((timer.remainingSecs / total) * 100, 0, 100);
    return bankValue;
  }
  if (timer.state === 'idle' && timer.enabled && timer.durationMin !== undefined) return valueFromMinutes(timer.durationMin);
  return bankValue;
}

export interface TimerPreset {
  minutes: number;
  /** The bank value whose duration is these minutes. */
  value: number;
  label: string;
}

/** Preset buttons for a list of minutes. The default four keep the templates' bank values. */
export function timerPresets(minutes?: readonly number[]): TimerPreset[] {
  if (!minutes) return TIMER_PRESETS;
  return minutes.map(
    (m) => TIMER_PRESETS.find((p) => p.minutes === m) ?? { minutes: m, value: Math.round(valueFromMinutes(m)), label: `${m}m` },
  );
}

/** A preset is a whole number of minutes the timer can hold. */
const isPresetMinute = (m: unknown): m is number => Number.isInteger(m) && (m as number) >= 1 && (m as number) <= 60;

/** Why a timer_presets option is unusable, or undefined when it is fine. */
export function timerPresetsError(value: unknown): string | undefined {
  if (value === undefined) return undefined;
  if (!Array.isArray(value)) return 'timer_presets must be a list of minutes, like [15, 30, 45, 60]';
  if (value.length > MAX_TIMER_PRESETS) return `timer_presets can have at most ${MAX_TIMER_PRESETS} entries`;
  const bad = value.filter((m) => !isPresetMinute(m));
  if (bad.length) return `timer_presets must be whole minutes from 1 to 60 (not ${bad.join(', ')})`;
  if (new Set(value).size !== value.length) return 'timer_presets has the same minutes twice';
  return undefined;
}

/**
 * Presets as typed into the editor, made valid: anything that isn't a whole
 * minute from 1 to 60 is dropped, repeats are dropped, the first six are
 * kept (so a seventh never pushes out one already there), then sorted.
 */
export function parseTimerPresets(values: unknown): number[] {
  const list = (Array.isArray(values) ? values : []).map((v) => Number(String(v).trim())).filter(isPresetMinute);
  return [...new Set(list)].slice(0, MAX_TIMER_PRESETS).sort((a, b) => a - b);
}

export function selectedPreset(timer: TimerView, bankValue: number, presets: readonly TimerPreset[] = TIMER_PRESETS): number | undefined {
  if (timer.state !== 'idle') return undefined;
  if (timer.enabled && timer.durationMin !== undefined) {
    return presets.find((p) => p.minutes === Math.round(timer.durationMin!))?.minutes;
  }
  return presets.find((p) => p.value === Math.round(bankValue))?.minutes;
}

// ── Value label ────────────────────────────────────────────────────────────

const COVER_STATES: Record<string, string> = { open: 'Open', closed: 'Closed', opening: 'Opening', closing: 'Closing' };

export function valueLabel(bank: BankView, timer: TimerView): string {
  if (bank.isTimer) return timerLabel(timer, bank.value);
  if (!isLive(bank)) return '';
  const state = bank.bound!.state;
  const rounded = Math.round(bank.value);
  if (bank.passive) {
    if (bank.domain === 'cover') return COVER_STATES[state] ?? '';
    if (state === 'on') return 'On';
    return bank.value === 0 ? 'Off' : 'On';
  }
  if (bank.domain === 'cover') {
    if (rounded === 0) return 'Closed';
    if (rounded === 100) return 'Open';
    return `${rounded}% Open`;
  }
  if (bank.domain === 'climate') {
    const temp = bank.bound!.attributes.temperature;
    // One decimal for a half degree: 21.5°, not 22°.
    return temp === undefined || temp === null || temp === '' ? '' : `${Math.round(Number(temp) * 10) / 10}°`;
  }
  if (state === 'off') return 'Off';
  return rounded === 0 ? '' : `${rounded}%`;
}

/** The fill is hidden while the bound entity is off (the template's transparent progress). */
export function fillHidden(bank: BankView): boolean {
  return !bank.isTimer && bank.bound?.state === 'off';
}
