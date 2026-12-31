// Browser-side preferences. The key names match the earlier plain-JS dashboard, so
// settings saved there carry over.

export const SELECTED_KEY = "apply_selected_platforms";
export const RESUME_KEY = "naukri_resume_parsed";
export const THEME_KEY = "apply_theme"; // Keep in sync with the inline script in index.html
export const platformKey = (id: string, name: "url" | "recent" | "pacing") => `apply_${id}_${name}`;

// Keys from the two-platform version, read once so existing preferences carry over.
const LEGACY_MODE_KEY = "apply_run_mode";
const LEGACY_KEYS: Record<string, string> = {
  apply_naukri_url: "naukri_apply_url",
  apply_naukri_recent: "naukri_recent_urls",
  apply_naukri_pacing: "naukri_pacing",
  apply_wellfound_pacing: "wellfound_pacing",
};

export function readStored(key: string, fallback: string): string {
  try {
    const raw = window.localStorage.getItem(key) ?? window.localStorage.getItem(LEGACY_KEYS[key] ?? "");
    return raw ?? fallback;
  } catch {
    return fallback;
  }
}

export function readStoredJson<T>(key: string, fallback: T): T {
  try {
    return (JSON.parse(readStored(key, "null")) as T | null) ?? fallback;
  } catch {
    return fallback;
  }
}

export function writeStored(key: string, value: unknown): void {
  try {
    window.localStorage.setItem(key, typeof value === "string" ? value : JSON.stringify(value));
  } catch {
    // Storage can be full or blocked. The setting then lasts only for this visit.
  }
}

export function removeStored(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Nothing to remove when storage is blocked.
  }
}

export function storedSelection(): string[] {
  const stored = readStoredJson<string[] | null>(SELECTED_KEY, null);
  if (stored) return stored;
  const mode = readStored(LEGACY_MODE_KEY, "naukri");
  return mode === "both" ? ["naukri", "wellfound"] : [mode];
}
