import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { shareStructure } from "../lib/share";
import type { AppState } from "../types";

const POLL_MS = 1500;

interface Loaded {
  data: AppState;
  /** The query this data answers. Data for another page or filter is still shown until the new answer arrives. */
  query: string;
}

/**
 * Polls `/api/state?{query}`. A change of query, or a call to `refresh`, fetches immediately.
 *
 * `onData` runs for every answer, including ones equal to the last.
 */
export function useServerState(query: string, onData: (data: AppState) => void) {
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [connection, setConnection] = useState<"connecting" | "online" | "offline">("connecting");

  const queryRef = useRef(query);
  const onDataRef = useRef(onData);
  const requestId = useRef(0);
  const timer = useRef<number>(undefined);

  useEffect(() => {
    onDataRef.current = onData;
  });

  const refresh = useCallback(async () => {
    // A slow answer for an earlier page or filter must not replace more recent data.
    const id = ++requestId.current;
    window.clearTimeout(timer.current);
    const requested = queryRef.current;
    try {
      const data = await api<AppState>(`/api/state?${requested}`);
      if (id !== requestId.current) return;
      setConnection("online");
      setLoaded((prev) => ({ data: shareStructure(prev?.data, data), query: requested }));
      onDataRef.current(data);
    } catch (err) {
      if (id !== requestId.current) return;
      setConnection("offline");
      console.error("Could not refresh state", err);
    } finally {
      if (id === requestId.current) timer.current = window.setTimeout(refresh, POLL_MS);
    }
  }, []);

  useEffect(() => {
    queryRef.current = query;
    void refresh();
  }, [query, refresh]);

  useEffect(
    () => () => {
      requestId.current++;
      window.clearTimeout(timer.current);
    },
    [],
  );

  return { data: loaded?.data ?? null, dataQuery: loaded?.query ?? null, connection, refresh };
}
