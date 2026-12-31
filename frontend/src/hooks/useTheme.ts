import { useCallback, useState } from "react";
import { THEME_KEY, writeStored } from "../lib/storage";

/** The inline script in index.html applies the saved or system theme before the first paint. */
export function useTheme() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));

  const toggle = useCallback(() => {
    const next = !document.documentElement.classList.contains("dark");
    document.documentElement.classList.toggle("dark", next);
    writeStored(THEME_KEY, next ? "dark" : "light");
    setDark(next);
  }, []);

  return { dark, toggle };
}
