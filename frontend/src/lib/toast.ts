// A small toast store, so any module can report a result without passing callbacks around.

export type ToastType = "info" | "success" | "error";

export interface Toast {
  id: number;
  message: string;
  type: ToastType;
}

const VISIBLE_MS = 5500;
const MAX_VISIBLE = 3;

let toasts: Toast[] = [];
let nextId = 1;
const listeners = new Set<() => void>();

function emit(next: Toast[]) {
  toasts = next;
  listeners.forEach((listener) => listener());
}

export function toast(message: string, type: ToastType = "info"): void {
  if (!message) return;
  const id = nextId++;
  emit([...toasts, { id, message, type }].slice(-MAX_VISIBLE));
  window.setTimeout(() => dismissToast(id), VISIBLE_MS);
}

export function dismissToast(id: number): void {
  if (toasts.some((item) => item.id === id)) emit(toasts.filter((item) => item.id !== id));
}

/** Puts the toasts back on top, for when a modal dialog has just opened above them. */
export function raiseToasts(): void {
  if (toasts.length) emit([...toasts]);
}

export function subscribeToasts(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export const getToasts = () => toasts;
