import { useEffect, useSyncExternalStore } from "react";
import type { Page } from "../types";

export const PAGE_TITLES: Record<Page, string> = {
  dashboard: "Dashboard",
  history: "Job history",
  logs: "Activity logs",
};

function currentPage(): Page {
  const hash = window.location.hash.slice(1);
  return hash === "history" || hash === "logs" ? hash : "dashboard";
}

function subscribe(listener: () => void): () => void {
  window.addEventListener("hashchange", listener);
  return () => window.removeEventListener("hashchange", listener);
}

/** The page named by the URL hash, so that links and the back button work without a router. */
export function usePage(): Page {
  const page = useSyncExternalStore(subscribe, currentPage);

  useEffect(() => {
    document.title = `${PAGE_TITLES[page]} · AutoApply`;
    window.scrollTo(0, 0);
  }, [page]);

  return page;
}
