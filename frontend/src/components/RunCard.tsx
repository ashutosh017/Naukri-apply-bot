import { useEffect, useRef, useState, type FormEvent } from "react";
import { useLatestState } from "../hooks/useLatestState";
import { ApiError, errorMessage, post, put } from "../lib/api";
import { buildRunConfig, loadForm, savePacing, saveRecentUrl, type PlatformForm } from "../lib/platformForm";
import { platformKey, SELECTED_KEY, storedSelection, writeStored } from "../lib/storage";
import { toast } from "../lib/toast";
import type { AiProvider, AiProviders, AppState, Platform, Resume } from "../types";
import { LiveStrip } from "./LiveStrip";
import { isSigningIn, PlatformPanel } from "./PlatformPanel";
import { Button, Card, CardHeader, Skeleton, StatusDot } from "./ui";

const AI_TASKS: { key: keyof AiProviders; label: string }[] = [
  { key: "resume", label: "Resume" },
  { key: "qa", label: "Q&A" },
  { key: "note", label: "Notes" },
];

interface RunPayload {
  platforms: string[];
  config: Record<string, ReturnType<typeof buildRunConfig>>;
  resume: Resume["parsed"];
}

/** A run that waits for the user to sign in to each platform in `queue`, first one first. */
interface PendingStart {
  payload: RunPayload;
  queue: string[];
}

const NO_PLATFORMS: Platform[] = [];

interface RunCardProps {
  data: AppState | null;
  online: boolean;
  resume: Resume | null;
  refresh: () => Promise<void>;
}

export function RunCard({ data, online, resume, refresh }: RunCardProps) {
  const platforms = data?.platforms ?? NO_PLATFORMS;
  const run = data?.run;

  const [forms, setForms, formsRef] = useLatestState<Record<string, PlatformForm>>({});
  const [pending, setPending, pendingRef] = useLatestState<PendingStart | null>(null);
  const [starting, setStarting] = useState(false);
  // The choice a user has just made, shown until the server state includes it.
  const [headlessChoice, setHeadlessChoice] = useState<Record<string, boolean>>({});
  const [providerChoice, setProviderChoice] = useState<Partial<AiProviders>>({});

  // The forms are filled from browser storage once, when the server first lists the platforms.
  useEffect(() => {
    const added = platforms.filter((platform) => !formsRef.current[platform.id]);
    if (!added.length) return;
    const selection = storedSelection();
    setForms({
      ...formsRef.current,
      ...Object.fromEntries(added.map(({ id }) => [id, loadForm(id, selection)])),
    });
  }, [platforms, formsRef, setForms]);

  // Closing the sign-in window without saving ends the wait, so the user can try again.
  const wasSigningIn = useRef<Record<string, boolean>>({});
  useEffect(() => {
    for (const { id, session } of platforms) {
      const signingIn = isSigningIn(session);
      if (pendingRef.current?.queue[0] === id && !signingIn && wasSigningIn.current[id] && !session.auth_exists) {
        setPending(null);
        toast(session.login_message || "Sign-in ended without saving.");
      }
      wasSigningIn.current[id] = signingIn;
    }
  }, [platforms, pendingRef, setPending]);

  const patchForm = (id: string, patch: Partial<PlatformForm>): PlatformForm => {
    const next = { ...formsRef.current[id]!, ...patch };
    setForms({ ...formsRef.current, [id]: next });
    return next;
  };

  const isHeadless = (platform: Platform) => headlessChoice[platform.id] ?? platform.headless;

  async function saveHeadless(id: string, hidden: boolean) {
    setHeadlessChoice((prev) => ({ ...prev, [id]: hidden }));
    try {
      await put("/api/settings", { headless: { [id]: hidden } });
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setHeadlessChoice(({ [id]: _, ...rest }) => rest);
    }
  }

  const activeProvider = (task: keyof AiProviders): AiProvider =>
    providerChoice[task] ?? data?.env.ai_providers[task] ?? (task === "resume" ? "gemini" : "local");

  async function toggleProvider(task: keyof AiProviders) {
    const next: AiProvider = activeProvider(task) === "local" ? "gemini" : "local";
    setProviderChoice((prev) => ({ ...prev, [task]: next }));
    try {
      await put("/api/settings", { ai_providers: { [task]: next } });
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setProviderChoice(({ [task]: _, ...rest }) => rest);
    }
  }

  // --- Signing in, on its own or as a step before a run ---

  async function startLogin(id: string) {
    const res = await post(`/api/${id}/login/start`);
    toast(res.message);
    await refresh();
  }

  async function beginPendingLogin() {
    const id = pendingRef.current?.queue[0];
    if (!id) return;
    try {
      await startLogin(id);
    } catch (err) {
      setPending(null);
      toast(errorMessage(err), "error");
    }
  }

  async function startRun(payload: RunPayload) {
    try {
      const res = await post("/api/run/start", payload);
      setPending(null);
      toast(res.message, "success");
      await refresh();
    } catch (err) {
      const missing = err instanceof ApiError ? err.data.missing_platforms : undefined;
      if (!Array.isArray(missing) || !missing.length) {
        setPending(null);
        toast(errorMessage(err), "error");
        return;
      }
      setPending({ payload, queue: missing.map(String) });
      await beginPendingLogin();
    }
  }

  async function saveSession(id: string) {
    const res = await post(`/api/${id}/login/save`);
    toast(res.message, "success");
    const waiting = pendingRef.current;
    if (waiting?.queue[0] !== id) return refresh();
    const queue = waiting.queue.slice(1);
    setPending({ ...waiting, queue });
    return queue.length ? beginPendingLogin() : startRun(waiting.payload);
  }

  async function cancelLogin(id: string) {
    const res = await post(`/api/${id}/login/cancel`);
    if (pendingRef.current?.queue[0] === id) setPending(null);
    toast(res.message);
    await refresh();
  }

  const reportingErrors = (action: () => Promise<void>) => () => {
    action().catch((err: unknown) => toast(errorMessage(err), "error"));
  };

  // --- Starting and stopping a run ---

  const startDisabled = !online || starting || pending !== null;

  async function handleStart(event: FormEvent) {
    event.preventDefault();
    if (startDisabled || run?.running) return;
    const selected = platforms.filter(({ id }) => forms[id]?.selected);
    if (!selected.length) {
      toast("Select at least one platform.", "error");
      return;
    }

    const config: RunPayload["config"] = {};
    for (const platform of selected) {
      const { id, needs_search_url: needsUrl } = platform;
      const form = formsRef.current[id]!;
      const platformConfig = buildRunConfig(form, { needsUrl, headless: isHeadless(platform) });
      config[id] = platformConfig;
      savePacing(id, form);
      if (!needsUrl) continue;
      if (!platformConfig.search_url) {
        toast(`Enter your ${platform.label} job search URL first.`, "error");
        document.getElementById(`search-url-${id}`)?.focus();
        return;
      }
      patchForm(id, { recent: saveRecentUrl(id, form.recent, platformConfig.search_url) });
    }

    setStarting(true);
    try {
      await startRun({ platforms: selected.map(({ id }) => id), config, resume: resume?.parsed ?? null });
    } finally {
      setStarting(false);
    }
  }

  async function handleStop() {
    try {
      const res = await post("/api/run/stop");
      toast(res.message);
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    }
  }

  const waitingFor = platforms.find(({ id }) => id === pending?.queue[0]);
  const saveLabel = (id: string) =>
    pending?.queue[0] !== id
      ? "Save session"
      : pending.queue.length > 1
        ? "Save session & next"
        : "Save session & start";

  return (
    <Card>
      <CardHeader
        title="Run configuration"
        description="Platforms run one at a time. Jobs on external sites are skipped."
        stackActions
      >
        {run?.running ? (
          <Button variant="danger" disabled={run.phase === "stopping"} onClick={handleStop}>
            Stop run
          </Button>
        ) : (
          <Button type="submit" form="launchForm" variant="primary" disabled={startDisabled}>
            Start applying
          </Button>
        )}
      </CardHeader>

      {run && <LiveStrip run={run} platforms={platforms} />}

      {data && (
        <div className="mt-4 flex flex-wrap items-center gap-2 rounded-lg border border-line bg-subtle px-3 py-2">
          <span className="mr-1 text-xs font-medium text-muted">AI providers</span>
          {AI_TASKS.map(({ key, label }) => {
            const current = activeProvider(key);
            const ready = current === "local" ? data.env.local_llm_online : data.env.gemini_configured;
            return (
              <button
                key={key}
                type="button"
                disabled={!online}
                title={`Switch ${label} to ${current === "local" ? "Gemini" : "Local"}`}
                onClick={() => void toggleProvider(key)}
                className="inline-flex items-center gap-1.5 rounded-md border border-line bg-surface px-2 py-1 text-xs font-medium text-fg transition-colors hover:bg-fg/5 disabled:opacity-50"
              >
                <StatusDot tone={ready ? "green" : "amber"} />
                <span className="text-muted">{label}:</span>
                <span>{current === "local" ? "Local" : "Gemini"}</span>
              </button>
            );
          })}
        </div>
      )}

      <form id="launchForm" noValidate onSubmit={handleStart} className="mt-4 space-y-3">
        {waitingFor && (
          <p role="status" className="rounded-lg bg-warning-soft px-3.5 py-2.5 text-[13px] text-warning">
            Sign in to {waitingFor.label} in the browser window that opened, then click “{saveLabel(waitingFor.id)}”.
          </p>
        )}

        {/* One list, with a line between platforms. */}
        <div className="divide-y divide-line overflow-hidden rounded-lg border border-line">
          {!data &&
            [0, 1, 2].map((key) => (
              <div key={key} className="flex h-14 items-center px-3.5 sm:px-4">
                <Skeleton className="h-4 w-36" />
              </div>
            ))}

          {platforms.map((platform) => {
            const { id } = platform;
            const form = forms[id];
            if (!form) return null;
            return (
              <PlatformPanel
                key={id}
                platform={platform}
                form={form}
                headless={isHeadless(platform)}
                saveLabel={saveLabel(id)}
                onSelect={(selected) => {
                  patchForm(id, { selected });
                  writeStored(
                    SELECTED_KEY,
                    platforms.map((item) => item.id).filter((item) => formsRef.current[item]?.selected),
                  );
                }}
                onUrl={(url) => {
                  patchForm(id, { url });
                  writeStored(platformKey(id, "url"), url.trim());
                }}
                onPacing={(patch) => savePacing(id, patchForm(id, patch))}
                onHeadless={(hidden) => void saveHeadless(id, hidden)}
                onLogin={reportingErrors(() => startLogin(id))}
                onSave={reportingErrors(() => saveSession(id))}
                onCancel={reportingErrors(() => cancelLogin(id))}
              />
            );
          })}
        </div>
      </form>
    </Card>
  );
}
