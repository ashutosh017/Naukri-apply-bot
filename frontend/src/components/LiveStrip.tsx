import { CircleCheck, Info, TriangleAlert } from "lucide-react";
import { useState } from "react";
import type { Platform, RunState } from "../types";
import { Badge, cn, Spinner, type Tone } from "./ui";

const OUTCOMES: Record<string, { tone: Tone; text: string }> = {
  completed: { tone: "green", text: "Finished" },
  session_expired: { tone: "amber", text: "Session expired, skipped" },
  blocked: { tone: "red", text: "Blocked, skipped" },
  error: { tone: "red", text: "Error" },
  stopped: { tone: "muted", text: "Stopped" },
  not_run: { tone: "muted", text: "Not run" },
};

/** A platform's name, or its id when the server no longer lists it. */
export function PlatformName({ platform, fallback }: { platform: Platform | undefined; fallback: string }) {
  return <span className="text-[13px] font-medium whitespace-nowrap text-muted">{platform?.label ?? fallback}</span>;
}

function EndIcon({ phase }: { phase: string }) {
  if (phase === "completed") return <CircleCheck aria-hidden className="size-4 shrink-0 text-success" />;
  if (phase === "error") return <TriangleAlert aria-hidden className="size-4 shrink-0 text-danger" />;
  return <Info aria-hidden className="size-4 shrink-0 text-muted" />;
}

/** The progress of the current run, or the result of the last one. */
export function LiveStrip({ run, platforms }: { run: RunState; platforms: Platform[] }) {
  const countdown =
    run.running && typeof run.countdown_seconds === "number" && run.countdown_seconds > 0 ? run.countdown_seconds : 0;

  // The server reports only the seconds left. The longest wait seen since the
  // countdown began stands in for its full length.
  const [longestWait, setLongestWait] = useState(0);
  if (countdown === 0 ? longestWait !== 0 : countdown > longestWait) setLongestWait(countdown);

  const ended = !run.running && Boolean(run.phase) && run.phase !== "idle" && Boolean(run.message);
  if (!run.running && !ended) return null;

  const byId = (id: string | null) => platforms.find((platform) => platform.id === id);
  const active = run.running ? byId(run.active_platform) : undefined;
  const progress = Math.max(5, Math.min(100, ((longestWait - countdown) / Math.max(1, longestWait)) * 100));
  const results = run.results ?? [];

  return (
    <div className="mt-4 animate-fade-in rounded-lg bg-subtle px-3.5 py-3 sm:px-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        {run.running ? <Spinner className="text-muted" /> : <EndIcon phase={run.phase} />}
        {active && <PlatformName platform={active} fallback={active.label} />}
        {/* Beside a platform badge there is little room on a phone, so there the message takes its own line. */}
        <span
          role="status"
          className={cn("min-w-0 flex-1 font-medium wrap-anywhere", active && "max-sm:order-last max-sm:basis-full")}
        >
          {run.running ? run.message || "Running…" : run.message}
        </span>
        {countdown > 0 && <span className="ml-auto text-[13px] text-muted tabular-nums">{countdown}s</span>}
      </div>

      {countdown > 0 && (
        <div className="mt-3 h-1 overflow-hidden rounded-full bg-fg/10">
          <div
            className="h-full rounded-full bg-primary transition-[width] duration-500 ease-linear"
            style={{ width: `${progress}%` }}
          />
        </div>
      )}

      {results.length > 0 && (
        <ul className="mt-3 space-y-2 border-t border-line pt-3">
          {results.map((result) => {
            const outcome = OUTCOMES[result.outcome] ?? { tone: "muted" as const, text: result.outcome };
            return (
              <li key={result.platform} className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5 text-[13px]">
                <PlatformName platform={byId(result.platform)} fallback={result.platform} />
                <Badge tone={outcome.tone}>{outcome.text}</Badge>
                <strong className="font-semibold">{Number(result.stats.applied) || 0} applied</strong>
                <span className="text-muted wrap-anywhere">{result.reason}</span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
