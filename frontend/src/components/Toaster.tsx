import { CircleCheck, CircleX, Info, X } from "lucide-react";
import { useEffect, useRef, useSyncExternalStore } from "react";
import { dismissToast, getToasts, subscribeToasts, type ToastType } from "../lib/toast";

const ICONS: Record<ToastType, { icon: typeof Info; className: string }> = {
  info: { icon: Info, className: "text-sky-400 dark:text-sky-600" },
  success: { icon: CircleCheck, className: "text-emerald-400 dark:text-emerald-600" },
  error: { icon: CircleX, className: "text-rose-400 dark:text-rose-600" },
};

export function Toaster() {
  const toasts = useSyncExternalStore(subscribeToasts, getToasts);
  const region = useRef<HTMLDivElement>(null);

  // A modal dialog covers everything except popovers opened after it. Reopening the
  // region for each change keeps the toasts readable while a dialog is open.
  useEffect(() => {
    const el = region.current;
    if (!el?.showPopover) return;
    if (el.matches(":popover-open")) el.hidePopover();
    if (toasts.length) el.showPopover();
  }, [toasts]);

  return (
    <div
      ref={region}
      popover="manual"
      role="status"
      // `flex` also stops the closed popover from being hidden, so reopening it does not replay animations.
      className="pointer-events-none fixed inset-auto bottom-6 left-1/2 flex w-max max-w-[calc(100vw-2rem)] -translate-x-1/2 flex-col items-center gap-2 overflow-visible bg-transparent"
    >
      {toasts.map(({ id, message, type }) => {
        const { icon: Icon, className } = ICONS[type];
        return (
          <div
            key={id}
            className="pointer-events-auto flex max-w-full animate-pop-in items-center gap-2.5 rounded-lg bg-fg py-2 pr-2 pl-3 text-[13px] font-medium text-canvas shadow-lg"
          >
            <Icon aria-hidden className={`size-4 shrink-0 ${className}`} />
            <span className="min-w-0 wrap-anywhere">{message}</span>
            <button
              type="button"
              aria-label="Dismiss notification"
              onClick={() => dismissToast(id)}
              className="grid size-6 shrink-0 place-items-center rounded-md opacity-60 transition-opacity hover:opacity-100"
            >
              <X aria-hidden className="size-3.5" />
            </button>
          </div>
        );
      })}
    </div>
  );
}
