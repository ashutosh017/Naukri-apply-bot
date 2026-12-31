import { WifiOff } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { AnswersCard, useAnswerEditor } from "./components/AnswersCard";
import { GuessesCard } from "./components/GuessesCard";
import { Header } from "./components/Header";
import { HistoryPage } from "./components/HistoryPage";
import { LogsPage } from "./components/LogsPage";
import { Overview } from "./components/Overview";
import { ResumeCard } from "./components/ResumeCard";
import { RunCard } from "./components/RunCard";
import { SettingsDialog } from "./components/SettingsDialog";
import { Toaster } from "./components/Toaster";
import { useLatestState } from "./hooks/useLatestState";
import { usePage } from "./hooks/usePage";
import { useServerState } from "./hooks/useServerState";
import { useTheme } from "./hooks/useTheme";
import { api, post } from "./lib/api";
import { readStoredJson, removeStored, RESUME_KEY, writeStored } from "./lib/storage";
import type { AppState, HistoryFilters, Resume } from "./types";

const SEARCH_DEBOUNCE_MS = 200;
const DASHBOARD_QUERY = "limit=1"; // The dashboard shows counts, not the job list.

function useDebounced<T>(value: T, ms: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), ms);
    return () => window.clearTimeout(timer);
  }, [value, ms]);
  return debounced;
}

function storedResume(): Resume | null {
  const saved = readStoredJson<Resume | null>(RESUME_KEY, null);
  return saved?.parsed ? saved : null;
}

export default function App() {
  const page = usePage();
  const theme = useTheme();
  const [settingsOpen, setSettingsOpen] = useState(false);

  const [filters, setFilters] = useState<HistoryFilters>({ platform: "ALL", status: "ALL", search: "" });
  const search = useDebounced(filters.search, SEARCH_DEBOUNCE_MS);
  const query =
    page === "history"
      ? new URLSearchParams({ status: filters.status, platform: filters.platform, q: search }).toString()
      : DASHBOARD_QUERY;

  // The resume is also kept in the browser, so it can be put back if the server loses its copy.
  const [resume, setResumeState, resumeRef] = useLatestState<Resume | null>(storedResume);
  const clearingResume = useRef(false);

  const setResume = useCallback(
    (next: Resume | null) => {
      setResumeState(next);
      if (next) writeStored(RESUME_KEY, next);
      else removeStored(RESUME_KEY);
    },
    [setResumeState],
  );

  const syncResume = useCallback(
    (data: AppState) => {
      const local = resumeRef.current;
      if (data.resume?.parsed) {
        if (JSON.stringify(local) !== JSON.stringify(data.resume)) setResume(data.resume);
      } else if (local?.parsed && !clearingResume.current) {
        post("/api/resume/save", local).catch(() => {});
      }
    },
    [resumeRef, setResume],
  );

  const { data, dataQuery, connection, refresh } = useServerState(query, syncResume);

  const clearResume = useCallback(async () => {
    // Without this, a poll answered between the delete and the lines after it
    // would see "server has no resume, browser has one" and restore it.
    clearingResume.current = true;
    try {
      await api("/api/resume", { method: "DELETE" });
      setResume(null);
    } finally {
      clearingResume.current = false;
    }
    await refresh();
  }, [refresh, setResume]);

  const answerEditor = useAnswerEditor(data?.saved_answers);
  const platforms = data?.platforms ?? [];

  return (
    <>
      <Header
        page={page}
        env={data?.env}
        dark={theme.dark}
        onToggleTheme={theme.toggle}
        onOpenSettings={() => setSettingsOpen(true)}
      />

      <main className="mx-auto max-w-6xl space-y-5 px-4 py-5 sm:space-y-6 sm:px-6 sm:py-8">
        {connection === "offline" && (
          <div role="alert" className="flex items-center gap-2.5 rounded-lg bg-danger-soft px-4 py-3 text-[13px] text-danger">
            <WifiOff aria-hidden className="size-4 shrink-0" />
            Dashboard updates paused. Reconnecting to the local server…
          </div>
        )}

        {page !== "logs" && <Overview page={page} data={data} />}

        {/* The dashboard stays mounted while hidden, so navigating away keeps what was typed into it. */}
        <div
          hidden={page !== "dashboard"}
          className="grid grid-cols-[minmax(0,1fr)] items-start gap-5 sm:gap-6 lg:grid-cols-[minmax(0,1.65fr)_minmax(340px,1fr)]"
        >
          <RunCard data={data} online={connection === "online"} resume={resume} refresh={refresh} />
          <aside
            aria-label="Application details"
            className="grid min-w-0 grid-cols-[minmax(0,1fr)] items-start gap-5 sm:gap-6 md:max-lg:grid-cols-2"
          >
            <ResumeCard resume={resume} onParsed={setResume} onClear={clearResume} />
            <GuessesCard
              guesses={data?.guesses ?? []}
              platforms={platforms}
              onSaved={answerEditor.showSaved}
              refresh={refresh}
            />
            <AnswersCard saved={data?.saved_answers} editor={answerEditor} refresh={refresh} />
          </aside>
        </div>

        {page === "history" && (
          <HistoryPage
            platforms={platforms}
            jobs={data && dataQuery !== DASHBOARD_QUERY ? data.jobs : null}
            filters={filters}
            onFilters={setFilters}
            refresh={refresh}
          />
        )}

        {page === "logs" && <LogsPage logs={data?.logs ?? []} />}
      </main>

      <SettingsDialog open={settingsOpen} onClose={() => setSettingsOpen(false)} env={data?.env} refresh={refresh} />
      <Toaster />
    </>
  );
}
