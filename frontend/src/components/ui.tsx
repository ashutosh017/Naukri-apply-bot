import { ChevronDown, LoaderCircle, X, type LucideIcon } from "lucide-react";
import {
  useEffect,
  useId,
  useRef,
  type ButtonHTMLAttributes,
  type ComponentProps,
  type ReactNode,
} from "react";
import { twMerge } from "tailwind-merge";
import { raiseToasts } from "../lib/toast";

/** Joins class names. When two set the same property, the later one wins. */
export const cn = (...parts: (string | false | null | undefined)[]) => twMerge(parts.filter(Boolean).join(" "));

// --- Buttons ---

type ButtonVariant = "primary" | "secondary" | "ghost" | "danger" | "dangerGhost";
type ButtonSize = "md" | "sm" | "icon";

const BUTTON_VARIANTS: Record<ButtonVariant, string> = {
  primary: "bg-primary text-white hover:bg-primary-hover",
  secondary: "border border-line-strong bg-surface text-fg hover:bg-subtle",
  ghost: "text-muted hover:bg-fg/6 hover:text-fg",
  danger: "bg-danger-solid text-white hover:bg-danger-solid-hover",
  dangerGhost: "text-muted hover:bg-danger-soft hover:text-danger",
};

const BUTTON_SIZES: Record<ButtonSize, string> = {
  md: "h-9 gap-2 rounded-md px-3.5 text-sm",
  sm: "h-8 gap-1.5 rounded-md px-2.5 text-[13px]",
  icon: "size-8 rounded-md",
};

export function buttonClass(variant: ButtonVariant = "secondary", size: ButtonSize = "md", className?: string) {
  return cn(
    "inline-flex shrink-0 items-center justify-center font-medium whitespace-nowrap transition-colors",
    "disabled:pointer-events-none disabled:opacity-50",
    BUTTON_VARIANTS[variant],
    BUTTON_SIZES[size],
    className,
  );
}

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
}

export function Button({ variant, size, className, type = "button", ...props }: ButtonProps) {
  return <button type={type} className={buttonClass(variant, size, className)} {...props} />;
}

// --- Small display pieces ---

export type Tone = "green" | "amber" | "red" | "muted";

const BADGE_TONES: Record<Tone, string> = {
  green: "bg-success-soft text-success",
  amber: "bg-warning-soft text-warning",
  red: "bg-danger-soft text-danger",
  muted: "bg-fg/6 text-muted",
};

export function Badge({ tone = "muted", className, children }: { tone?: Tone; className?: string; children: ReactNode }) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-md px-1.5 py-0.5 text-xs font-medium whitespace-nowrap",
        BADGE_TONES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

const DOT_TONES = {
  green: "bg-emerald-500",
  amber: "bg-amber-500",
  idle: "bg-faint/60",
};

export function StatusDot({ tone }: { tone: keyof typeof DOT_TONES }) {
  return <span className={cn("size-2 shrink-0 rounded-full", DOT_TONES[tone])} />;
}

export function Spinner({ className }: { className?: string }) {
  return <LoaderCircle aria-hidden className={cn("size-4 shrink-0 animate-spin", className)} />;
}

export function Skeleton({ className }: { className?: string }) {
  return (
    <div aria-hidden className={cn("animate-pulse rounded-md bg-fg/8", className)} />
  );
}

// --- Cards ---

export function Card({ className, ...props }: ComponentProps<"section">) {
  return (
    <section
      className={cn("min-w-0 rounded-lg border border-line bg-surface p-4 sm:p-5", className)}
      {...props}
    />
  );
}

interface CardHeaderProps {
  title: string;
  description?: string;
  /** The logs page has no overview above it, so its card title is the page heading. */
  as?: "h1" | "h2";
  /** On narrow screens, put the actions on a full-width line below the description. */
  stackActions?: boolean;
  /** Actions, shown at the end of the title line. */
  children?: ReactNode;
}

export function CardHeader({ title, description, as: Heading = "h2", stackActions, children }: CardHeaderProps) {
  return (
    <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1">
      <Heading className="text-[15px] font-semibold">{title}</Heading>
      {children && (
        <div
          className={cn(
            "flex items-center gap-2",
            stackActions && "max-sm:col-span-full max-sm:row-start-3 max-sm:mt-2 max-sm:*:flex-1",
          )}
        >
          {children}
        </div>
      )}
      {description && <p className="col-span-full text-[13px] text-muted">{description}</p>}
    </div>
  );
}

// --- Form controls ---

const CONTROL =
  "block h-9 w-full min-w-0 rounded-md border border-line-strong bg-surface px-3 text-sm text-fg " +
  "outline-none transition-colors focus:border-primary focus:ring-1 focus:ring-primary disabled:opacity-60";

export function Input({ className, ...props }: ComponentProps<"input">) {
  return <input className={cn(CONTROL, className)} {...props} />;
}

export function Textarea({ className, ...props }: ComponentProps<"textarea">) {
  return <textarea className={cn(CONTROL, "h-auto resize-y py-2", className)} {...props} />;
}

export function Select({ className, children, ...props }: ComponentProps<"select">) {
  return (
    <span className="relative block min-w-0">
      <select className={cn(CONTROL, "appearance-none pr-9", className)} {...props}>
        {children}
      </select>
      <ChevronDown
        aria-hidden
        className="pointer-events-none absolute top-1/2 right-3 size-4 -translate-y-1/2 text-faint"
      />
    </span>
  );
}

/** A text input with an icon inside its left edge. */
export function IconInput({ icon: Icon, className, ...props }: ComponentProps<"input"> & { icon: LucideIcon }) {
  return (
    <span className="relative block min-w-0">
      <Icon aria-hidden className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-faint" />
      <Input className={cn("pl-9", className)} {...props} />
    </span>
  );
}

export const LABEL = "block text-[13px] font-medium text-muted";

// --- Dialogs ---

interface ModalProps {
  open: boolean;
  onClose: () => void;
  title: string;
  description?: string;
  /** Width classes, for dialogs wider than the default. */
  className?: string;
  children: ReactNode;
}

/**
 * A native modal dialog, so Escape, the focus trap, and the inert page come from the browser.
 * Its content exists only while it is open, which also resets any state inside it.
 * Focus starts on the element marked `data-autofocus`, or else on the close button.
 */
export function Modal({ open, onClose, title, description, className, children }: ModalProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const pressedBackdrop = useRef(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      dialog.showModal();
      dialog.querySelector<HTMLElement>("[data-autofocus]")?.focus();
      raiseToasts();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      onClose={onClose}
      // A click counts as outside only if it also started outside, so dragging a
      // text selection out of the dialog does not close it.
      onMouseDown={(e) => (pressedBackdrop.current = e.target === ref.current)}
      onClick={(e) => e.target === ref.current && pressedBackdrop.current && onClose()}
      className={cn(
        "m-auto max-h-[88dvh] w-[min(92vw,30rem)] overflow-hidden rounded-xl border border-line bg-surface p-0 text-fg shadow-xl",
        "backdrop:bg-black/45 open:flex open:animate-pop-in open:flex-col",
        className,
      )}
    >
      {open && (
        <>
          <div className="flex items-start justify-between gap-4 px-5 pt-5 sm:px-6 sm:pt-6">
            <div className="min-w-0">
              <h2 id={titleId} className="text-base font-semibold">
                {title}
              </h2>
              {description && <p className="mt-1 text-[13px] text-muted">{description}</p>}
            </div>
            <Button variant="ghost" size="icon" className="-mt-1.5 -mr-2" aria-label="Close" onClick={onClose}>
              <X aria-hidden className="size-4" />
            </Button>
          </div>
          {children}
        </>
      )}
    </dialog>
  );
}

interface ConfirmDialogProps {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  message: string;
  confirmLabel: string;
}

export function ConfirmDialog({ open, onClose, onConfirm, title, message, confirmLabel }: ConfirmDialogProps) {
  return (
    <Modal open={open} onClose={onClose} title={title} description={message} className="w-[min(92vw,26rem)]">
      <div className="flex justify-end gap-2 px-5 pt-6 pb-5 sm:px-6 sm:pb-6">
        <Button data-autofocus onClick={onClose}>
          Cancel
        </Button>
        <Button
          variant="danger"
          onClick={() => {
            onClose();
            onConfirm();
          }}
        >
          {confirmLabel}
        </Button>
      </div>
    </Modal>
  );
}
