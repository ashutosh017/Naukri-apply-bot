// The per-platform run settings: what the form holds, and how it is saved in the browser.

import { platformKey, readStored, readStoredJson, writeStored } from "./storage";

export type PresetKey = "instant" | "fast" | "safe" | "custom";

/** Seconds to wait between jobs. `custom` has no delay of its own: the user types one. */
export const PRESETS: Record<PresetKey, { label: string; delay?: { min: number; max: number } }> = {
  instant: { label: "Instant", delay: { min: 0, max: 0 } },
  fast: { label: "Fast", delay: { min: 2, max: 5 } },
  safe: { label: "Safe", delay: { min: 4, max: 8 } },
  custom: { label: "Custom" },
};

/** Number fields are kept as typed, so a field can be empty while the user edits it. */
export interface PlatformForm {
  selected: boolean;
  url: string;
  recent: string[];
  preset: PresetKey;
  min: string;
  max: string;
  dailyCap: string;
  maxPages: string;
}

export const nonNegative = (value: string) => Math.max(0, Number(value) || 0);

const isPreset = (value: unknown): value is PresetKey => typeof value === "string" && value in PRESETS;

export function loadForm(id: string, selection: string[]): PlatformForm {
  const saved = readStoredJson<Record<string, unknown>>(platformKey(id, "pacing"), {});
  const preset = isPreset(saved.preset) ? saved.preset : "instant";
  const delay = PRESETS[preset].delay ?? { min: saved.min ?? 0, max: saved.max ?? 0 };
  const recent = readStoredJson<unknown>(platformKey(id, "recent"), []);
  return {
    selected: selection.includes(id),
    url: readStored(platformKey(id, "url"), ""),
    recent: Array.isArray(recent) ? recent.filter((url) => typeof url === "string") : [],
    preset,
    min: String(delay.min),
    max: String(delay.max),
    dailyCap: String(saved.dailyCap ?? 0),
    maxPages: String(saved.maxPages ?? 0),
  };
}

export function savePacing(id: string, form: PlatformForm): void {
  writeStored(platformKey(id, "pacing"), {
    preset: form.preset,
    min: nonNegative(form.min),
    max: nonNegative(form.max),
    dailyCap: nonNegative(form.dailyCap),
    maxPages: nonNegative(form.maxPages),
  });
}

/** The delay that will be used: a maximum below the minimum is raised to it. */
export function delayRange(form: PlatformForm): { min: number; max: number } {
  const min = nonNegative(form.min);
  return { min, max: Math.max(min, nonNegative(form.max)) };
}

/** One platform's entry in the `config` of `POST /api/run/start`. */
export function buildRunConfig(form: PlatformForm, options: { needsUrl: boolean; headless: boolean }) {
  const { min, max } = delayRange(form);
  return {
    search_url: options.needsUrl ? form.url.trim() : "",
    min_delay_seconds: min,
    max_delay_seconds: max,
    max_applications_per_day: nonNegative(form.dailyCap),
    max_pages: nonNegative(form.maxPages),
    headless: options.headless,
  };
}

const MAX_RECENT_URLS = 4;

export function saveRecentUrl(id: string, recent: string[], url: string): string[] {
  const next = [url, ...recent.filter((item) => item !== url)].slice(0, MAX_RECENT_URLS);
  writeStored(platformKey(id, "recent"), next);
  return next;
}
