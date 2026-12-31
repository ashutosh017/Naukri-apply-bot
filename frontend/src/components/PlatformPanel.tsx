import { Check } from "lucide-react";
import { delayRange, PRESETS, type PlatformForm, type PresetKey } from "../lib/platformForm";
import type { Platform, Session } from "../types";
import { Button, cn, Input, LABEL, Select, StatusDot } from "./ui";

export const isSigningIn = (session: Session) =>
  session.login_status === "launching" || session.login_status === "awaiting_login" || session.login_status === "saving";

const SIGN_IN_TEXT: Partial<Record<Session["login_status"], string>> = {
  launching: "Opening browser…",
  saving: "Saving…",
};

interface PlatformPanelProps {
  platform: Platform;
  form: PlatformForm;
  headless: boolean;
  /** What the save button says while this platform's sign-in window is open. */
  saveLabel: string;
  onSelect: (selected: boolean) => void;
  onUrl: (url: string) => void;
  onPacing: (patch: Partial<PlatformForm>) => void;
  onHeadless: (hidden: boolean) => void;
  onLogin: () => void;
  onSave: () => void;
  onCancel: () => void;
}

export function PlatformPanel({
  platform,
  form,
  headless,
  saveLabel,
  onSelect,
  onUrl,
  onPacing,
  onHeadless,
  onLogin,
  onSave,
  onCancel,
}: PlatformPanelProps) {
  const { id, label, session } = platform;
  const signingIn = isSigningIn(session);
  const signedIn = session.auth_exists && !signingIn;

  const { min, max } = delayRange(form);
  const delayText = max ? `${min}–${max}s between jobs.` : "No extra wait between jobs.";
  const pagesLabel = platform.pages_label.replace(
    /^Max (Pages|Batches)$/,
    (_, unit: string) => `Max ${unit.toLowerCase()}`,
  );

  const choosePreset = (preset: PresetKey) => {
    const delay = PRESETS[preset].delay;
    onPacing(delay ? { preset, min: String(delay.min), max: String(delay.max) } : { preset });
  };

  return (
    <section>
      <div className="flex min-h-14 flex-wrap items-center justify-between gap-x-4 gap-y-2 px-3.5 py-2.5 sm:px-4">
        <label className="flex min-w-0 flex-auto items-center gap-3 font-medium">
          <span className="relative grid shrink-0 place-items-center">
            <input
              type="checkbox"
              checked={form.selected}
              onChange={(e) => onSelect(e.target.checked)}
              className="peer size-4 appearance-none rounded border border-line-strong bg-surface transition-colors checked:border-primary checked:bg-primary hover:border-primary forced-colors:appearance-auto"
            />
            <Check
              aria-hidden
              strokeWidth={3.5}
              className="pointer-events-none absolute size-2.5 text-white opacity-0 peer-checked:opacity-100 forced-colors:hidden"
            />
          </span>
          <span className="truncate">{label}</span>
        </label>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <span
            title={signingIn ? session.login_message : session.updated_at ? `Saved ${session.updated_at}` : undefined}
            className="flex items-center gap-2 text-[13px] text-muted"
          >
            <StatusDot tone={signingIn ? "amber" : signedIn ? "green" : "idle"} />
            {signingIn
              ? (SIGN_IN_TEXT[session.login_status] ?? "Waiting for sign-in")
              : signedIn
                ? "Session saved"
                : "Signed out"}
          </span>
          {signingIn ? (
            <>
              <Button variant="primary" size="sm" disabled={session.login_status !== "awaiting_login"} onClick={onSave}>
                {saveLabel}
              </Button>
              <Button variant="ghost" size="sm" disabled={session.login_status === "saving"} onClick={onCancel}>
                Cancel
              </Button>
            </>
          ) : (
            <Button size="sm" onClick={onLogin}>
              {session.auth_exists ? "Sign in again" : "Sign in"}
            </Button>
          )}
        </div>
      </div>

      {form.selected && (
        <div className="@container space-y-3.5 border-t border-line bg-subtle/60 px-3.5 pt-3.5 pb-4 sm:px-4">
          {platform.needs_search_url && (
            <div>
              <label htmlFor={`search-url-${id}`} className={LABEL}>
                Job search URL
              </label>
              <div className="mt-1.5">
                <Input
                  id={`search-url-${id}`}
                  type="text"
                  inputMode="url"
                  aria-label={`${label} job search URL`}
                  placeholder={platform.url_placeholder || `Paste your ${label} search link`}
                  value={form.url}
                  onChange={(e) => onUrl(e.target.value)}
                />
              </div>
              {form.recent.length > 0 && (
                <div className="mt-2 flex min-w-0 flex-wrap items-center gap-1.5 text-xs">
                  <span className="text-muted">Recent:</span>
                  {form.recent.map((url) => (
                    <button
                      key={url}
                      type="button"
                      title={url}
                      onClick={() => onUrl(url)}
                      className="max-w-[min(230px,100%)] truncate rounded-md border border-line bg-surface px-2 py-0.5 text-muted transition-colors hover:border-line-strong hover:text-fg"
                    >
                      {url.replace(/^https?:\/\/[^/]+\//, "")}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

          {platform.note && <p className="text-[13px] text-muted">{platform.note}</p>}

          <div className="grid grid-cols-2 gap-3 @sm:grid-cols-3 @xl:grid-cols-[minmax(0,1.9fr)_repeat(3,minmax(0,1fr))]">
            <div className="col-span-full @xl:col-span-1">
              <span className={LABEL}>Pacing</span>
              <div role="group" aria-label={`${label} pacing`} className="mt-1.5 flex h-9 rounded-md bg-fg/6 p-0.5">
                {(Object.keys(PRESETS) as PresetKey[]).map((preset) => {
                  const { label: presetLabel, delay } = PRESETS[preset];
                  const active = form.preset === preset;
                  return (
                    <button
                      key={preset}
                      type="button"
                      aria-pressed={active}
                      title={delay ? `${delay.min}–${delay.max}s between jobs` : "Set your own delay"}
                      onClick={() => choosePreset(preset)}
                      className={cn(
                        "flex-1 rounded-[4px] px-1 text-[13px] font-medium transition-colors",
                        active ? "bg-surface text-fg shadow-xs" : "text-muted hover:text-fg",
                      )}
                    >
                      {presetLabel}
                    </button>
                  );
                })}
              </div>
            </div>
            <label className={LABEL} title={`Maximum ${label} applications in 24h (0 = unlimited)`}>
              Daily cap
              <Input
                type="number"
                min={0}
                step={1}
                className="mt-1.5"
                value={form.dailyCap}
                onChange={(e) => onPacing({ dailyCap: e.target.value })}
              />
            </label>
            <label className={LABEL} title="0 = unlimited">
              {pagesLabel}
              <Input
                type="number"
                min={0}
                step={1}
                className="mt-1.5"
                value={form.maxPages}
                onChange={(e) => onPacing({ maxPages: e.target.value })}
              />
            </label>
            <label
              className={cn(LABEL, "col-span-full @sm:col-span-1")}
              title="Hidden browsers are blocked more often. Keep this on Visible if you can."
            >
              Browser
              <span className="mt-1.5 block">
                <Select
                  aria-label={`${label} browser`}
                  value={headless ? "hidden" : "visible"}
                  onChange={(e) => onHeadless(e.target.value === "hidden")}
                >
                  <option value="visible">Visible</option>
                  <option value="hidden">Hidden</option>
                </Select>
              </span>
            </label>
            {form.preset === "custom" && (
              <div className="col-span-full grid max-w-60 grid-cols-2 gap-3">
                <label className={LABEL}>
                  Min (s)
                  <Input
                    type="number"
                    min={0}
                    step={1}
                    className="mt-1.5"
                    value={form.min}
                    onChange={(e) => onPacing({ min: e.target.value })}
                  />
                </label>
                <label className={LABEL}>
                  Max (s)
                  <Input
                    type="number"
                    min={0}
                    step={1}
                    className="mt-1.5"
                    value={form.max}
                    onChange={(e) => onPacing({ max: e.target.value })}
                  />
                </label>
              </div>
            )}
          </div>

          <p className="text-[13px] text-muted">{delayText} Set limits to 0 for unlimited.</p>
        </div>
      )}
    </section>
  );
}
