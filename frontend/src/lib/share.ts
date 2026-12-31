const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/**
 * Returns `next`, but with every part that equals `prev` replaced by the `prev` object.
 *
 * The server state is polled, so most of each response is unchanged. Keeping the old
 * objects lets React skip the components and effects that depend on them.
 */
export function shareStructure<T>(prev: unknown, next: T): T {
  if (prev === next) return next;

  if (Array.isArray(prev) && Array.isArray(next)) {
    let same = prev.length === next.length;
    const merged = next.map((item, index) => {
      const shared = shareStructure(prev[index], item);
      if (shared !== prev[index]) same = false;
      return shared;
    });
    return (same ? prev : merged) as T;
  }

  if (isRecord(prev) && isRecord(next)) {
    const keys = Object.keys(next);
    let same = keys.length === Object.keys(prev).length;
    const merged: Record<string, unknown> = {};
    for (const key of keys) {
      merged[key] = shareStructure(prev[key], next[key]);
      if (!(key in prev) || merged[key] !== prev[key]) same = false;
    }
    return (same ? prev : merged) as T;
  }

  return next;
}
