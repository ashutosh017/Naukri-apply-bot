import { useLayoutEffect, useRef } from "react";
import { buttonClass, Card, CardHeader, cn } from "./ui";

const LEVEL = /\|\s*(WARNING|ERROR|CRITICAL)\s*\|/;
const LEVEL_CLASSES: Record<string, string> = {
  WARNING: "text-amber-300",
  ERROR: "text-rose-300",
  CRITICAL: "text-rose-300",
};

export function LogsPage({ logs }: { logs: string[] }) {
  const output = useRef<HTMLPreElement>(null);
  const atBottom = useRef(true);

  // New lines scroll into view, unless the user has scrolled up to read older ones.
  useLayoutEffect(() => {
    const el = output.current;
    if (el && atBottom.current) el.scrollTop = el.scrollHeight;
  }, [logs]);

  return (
    <Card id="logsPage">
      <CardHeader as="h1" title="Activity logs" description="The latest lines from the bot, newest last.">
        <a href="#dashboard" className={buttonClass("secondary", "sm")}>
          Back to dashboard
        </a>
      </CardHeader>
      <pre
        id="logsOutput"
        ref={output}
        tabIndex={0}
        onScroll={(e) => {
          const el = e.currentTarget;
          atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
        }}
        className="mt-4 max-h-[70dvh] overflow-auto rounded-lg bg-[#111113] p-4 font-mono text-[12.5px] leading-[1.7] wrap-anywhere whitespace-pre-wrap text-zinc-300 dark:border dark:border-line"
      >
        {logs.length === 0
          ? "No logs yet."
          : logs.map((line, index) => (
              <div key={index} className={cn(LEVEL_CLASSES[LEVEL.exec(line)?.[1] ?? ""])}>
                {line || " "}
              </div>
            ))}
      </pre>
    </Card>
  );
}
