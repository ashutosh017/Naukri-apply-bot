import type { AppState, JobStatus, Page } from "../types";

// The element ids are the hooks used by tests/test_dashboard.py.
const STATS: { id: string; status: JobStatus; label: string }[] = [
  { id: "statApplied", status: "APPLIED", label: "Total applied" },
  { id: "statAlready", status: "ALREADY_APPLIED", label: "Already applied" },
  { id: "statExternal", status: "SKIPPED_EXTERNAL", label: "External skipped" },
  { id: "statFailed", status: "FAILED", label: "Failed" },
];

export function Overview({ page, data }: { page: Page; data: AppState | null }) {
  const appliedToday = data?.platforms.reduce((sum, platform) => sum + platform.applied_24h, 0);

  return (
    <section>
      <h1 className="text-xl font-semibold tracking-tight">
        {page === "history" ? "Job history" : "Application overview"}
      </h1>
      <p className="mt-1 text-muted">
        {appliedToday === undefined
          ? "Loading your applications…"
          : `${appliedToday} ${appliedToday === 1 ? "application" : "applications"} sent in the last 24 hours`}
      </p>

      {/* The gaps show the list's own background, which draws the lines between the cells. */}
      <dl className="mt-4 grid grid-cols-2 gap-px overflow-hidden rounded-lg border border-line bg-line lg:grid-cols-4">
        {STATS.map(({ id, status, label }) => (
          <div key={id} className="bg-surface px-4 py-3.5 sm:px-5">
            <dt className="text-[13px] text-muted">{label}</dt>
            <dd id={id} className="mt-1 text-2xl font-semibold tracking-tight tabular-nums">
              {data ? (data.counts[status] ?? 0) : "—"}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
