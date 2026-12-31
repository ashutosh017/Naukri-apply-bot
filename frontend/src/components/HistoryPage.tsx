import { ChevronDown, Search } from "lucide-react";
import { useState } from "react";
import { api, errorMessage } from "../lib/api";
import { toast } from "../lib/toast";
import type { HistoryFilters, Job, Platform, QaItem } from "../types";
import { PlatformName } from "./LiveStrip";
import { Badge, Button, Card, CardHeader, ConfirmDialog, IconInput, Select, Skeleton, type Tone } from "./ui";

const STATUSES: Record<string, { tone: Tone; text: string }> = {
  APPLIED: { tone: "green", text: "Applied" },
  ALREADY_APPLIED: { tone: "muted", text: "Already applied" },
  SKIPPED_EXTERNAL: { tone: "amber", text: "External skipped" },
  SKIPPED_UNAVAILABLE: { tone: "muted", text: "Unavailable" },
  FAILED: { tone: "red", text: "Failed" },
};

function SourceBadge({ source }: { source: string }) {
  if (source === "saved") return <Badge tone="green">Saved answer</Badge>;
  if (source === "resume") return <Badge>From resume</Badge>;
  return <Badge tone="amber">AI guess</Badge>;
}

/** The server stores times in UTC, as `YYYY-MM-DD HH:MM:SS`. */
function parseUtc(value: string): Date | null {
  const date = new Date(`${value.replace(" ", "T")}Z`);
  return Number.isNaN(date.getTime()) ? null : date;
}

function timeAgo(date: Date): string {
  const minutes = Math.max(0, Math.round((Date.now() - date.getTime()) / 60_000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  return hours < 24 ? `${hours}h ago` : `${Math.round(hours / 24)}d ago`;
}

function JobRow({ job, platform }: { job: Job; platform: Platform | undefined }) {
  const status = STATUSES[job.status] ?? { tone: "muted" as const, text: job.status };
  const meta = [job.company, job.location, job.salary].filter(Boolean).join(" · ");
  const answers: QaItem[] = Array.isArray(job.qa) ? job.qa : [];
  const updated = parseUtc(job.updated_at ?? "");
  // Job links come from pages the bot visited. Only web links are made clickable.
  const isWebLink = /^https?:\/\//i.test(job.url ?? "");

  return (
    <article className="py-4 wrap-anywhere first:pt-0 last:pb-0">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
        <div className="min-w-0">
          {isWebLink ? (
            <a
              href={job.url}
              target="_blank"
              rel="noopener noreferrer"
              className="font-semibold hover:underline"
            >
              {job.title}
            </a>
          ) : (
            <span className="font-semibold">{job.title}</span>
          )}
          {meta && <p className="mt-0.5 text-[13px] text-muted">{meta}</p>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1.5">
          <PlatformName platform={platform} fallback={job.platform} />
          <Badge tone={status.tone}>{status.text}</Badge>
          {updated && (
            <time dateTime={updated.toISOString()} title={updated.toLocaleString()} className="text-xs text-faint">
              {timeAgo(updated)}
            </time>
          )}
        </div>
      </div>

      {job.detail && <p className="mt-1.5 text-[13px] text-muted">{job.detail}</p>}

      {answers.length > 0 && (
        <details className="group mt-2">
          <summary className="inline-flex items-center gap-1 text-[13px] font-medium text-accent">
            {answers.length} application {answers.length === 1 ? "answer" : "answers"}
            <ChevronDown aria-hidden className="size-3.5 transition-transform group-open:rotate-180" />
          </summary>
          <div className="mt-2 divide-y divide-line rounded-lg bg-subtle">
            {answers.map((item, index) => (
              <div key={index} className="px-3.5 py-2.5">
                <p className="text-[13px] text-muted">{item.question}</p>
                <div className="mt-1 flex items-start justify-between gap-3">
                  <span>{item.answer}</span>
                  <SourceBadge source={item.source} />
                </div>
              </div>
            ))}
          </div>
        </details>
      )}
    </article>
  );
}

interface HistoryPageProps {
  platforms: Platform[];
  /** `null` while the list for the current filters is still loading. */
  jobs: Job[] | null;
  filters: HistoryFilters;
  onFilters: (filters: HistoryFilters) => void;
  refresh: () => Promise<void>;
}

export function HistoryPage({ platforms, jobs, filters, onFilters, refresh }: HistoryPageProps) {
  const [confirmingClear, setConfirmingClear] = useState(false);
  const byId = (id: string) => platforms.find((platform) => platform.id === id);
  const scope = byId(filters.platform)?.label ?? "all platforms";
  const filtered = filters.status !== "ALL" || filters.platform !== "ALL" || filters.search !== "";

  async function clearHistory() {
    const query = filters.platform !== "ALL" ? `?platform=${encodeURIComponent(filters.platform)}` : "";
    try {
      const res = await api(`/api/jobs${query}`, { method: "DELETE" });
      toast(res.message);
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    }
  }

  return (
    <Card id="historyPage">
      <CardHeader title="Applied in the last 24 hours">
        <Button variant="dangerGhost" size="sm" onClick={() => setConfirmingClear(true)}>
          Clear history
        </Button>
      </CardHeader>

      <dl className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-[13px]">
        {platforms.map((platform) => (
          <div key={platform.id} className="flex gap-1.5">
            <dt className="text-muted">{platform.label}</dt>
            <dd className="font-medium tabular-nums">{platform.applied_24h}</dd>
          </div>
        ))}
      </dl>

      <div className="mt-5 grid grid-cols-2 gap-3 md:grid-cols-[minmax(0,1fr)_180px_180px]">
        <div className="col-span-full md:col-span-1">
          <IconInput
            icon={Search}
            type="search"
            placeholder="Search by title or company"
            aria-label="Search by title or company"
            value={filters.search}
            onChange={(e) => onFilters({ ...filters, search: e.target.value })}
          />
        </div>
        <Select
          aria-label="Filter by platform"
          value={filters.platform}
          onChange={(e) => onFilters({ ...filters, platform: e.target.value })}
        >
          <option value="ALL">All platforms</option>
          {platforms.map((platform) => (
            <option key={platform.id} value={platform.id}>
              {platform.label}
            </option>
          ))}
        </Select>
        <Select
          aria-label="Filter by status"
          value={filters.status}
          onChange={(e) => onFilters({ ...filters, status: e.target.value })}
        >
          <option value="ALL">All statuses</option>
          <option value="APPLIED">Applied</option>
          <option value="ALREADY_APPLIED">Already applied</option>
          <option value="SKIPPED_EXTERNAL">External skipped</option>
          <option value="SKIPPED_UNAVAILABLE">Unavailable</option>
          <option value="FAILED">Failed</option>
        </Select>
      </div>

      <div id="jobsList" className="mt-5 divide-y divide-line border-t border-line pt-4">
        {jobs === null ? (
          <div className="space-y-3">
            {[0, 1, 2].map((key) => (
              <Skeleton key={key} className="h-14" />
            ))}
          </div>
        ) : jobs.length === 0 ? (
          <div className="py-10 text-center text-muted">
            {filtered ? (
              <p>No matching jobs. Try another search or filter.</p>
            ) : (
              <p>
                No jobs recorded yet. Start a run from the{" "}
                <a href="#dashboard" className="font-medium text-accent hover:underline">
                  dashboard
                </a>
                .
              </p>
            )}
          </div>
        ) : (
          jobs.map((job) => <JobRow key={`${job.platform}:${job.job_id}`} job={job} platform={byId(job.platform)} />)
        )}
      </div>

      <ConfirmDialog
        open={confirmingClear}
        onClose={() => setConfirmingClear(false)}
        onConfirm={() => void clearHistory()}
        title="Clear job history?"
        message={`This clears all job history for ${scope}, including jobs hidden by search and status filters.`}
        confirmLabel="Clear history"
      />
    </Card>
  );
}
