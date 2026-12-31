import { useCallback, useRef, useState } from "react";

/**
 * State with a ref that always holds the newest value.
 *
 * Handlers that continue after an `await` read the ref, because the value they
 * captured when they started may be out of date by then.
 */
export function useLatestState<T>(initial: T | (() => T)) {
  const [state, setState] = useState(initial);
  const ref = useRef(state);
  const set = useCallback((next: T) => {
    ref.current = next;
    setState(next);
  }, []);
  return [state, set, ref] as const;
}
