import { X } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { errorMessage, put } from "../lib/api";
import { toast } from "../lib/toast";
import type { SavedAnswer } from "../types";
import { Button, Card, CardHeader, cn, Input, Modal } from "./ui";

const SUGGESTED_QUESTIONS = [
  "Current salary (CTC)",
  "Expected salary (CTC)",
  "Notice period",
  "Current city",
  "Preferred work locations",
  "Willing to relocate",
  "Work authorization / need visa sponsorship",
  "LinkedIn profile URL",
  "GitHub or portfolio URL",
];

const PREVIEW_COUNT = 3;

interface AnswerRow {
  id: number;
  question: string;
  answer: string;
}

let lastRowId = 0;
const newRow = (question = "", answer = ""): AnswerRow => ({ id: ++lastRowId, question, answer });

const sameQuestion = (a: string, b: string) => a.trim().toLowerCase() === b.trim().toLowerCase();

/** The saved answers, then an empty row for each suggested question that has no answer yet. */
function rowsFor(saved: SavedAnswer[]): AnswerRow[] {
  const unanswered = SUGGESTED_QUESTIONS.filter((question) => !saved.some((item) => sameQuestion(item.question, question)));
  return [...saved.map((item) => newRow(item.question, item.answer)), ...unanswered.map((question) => newRow(question))];
}

/**
 * The rows of the answer editor.
 *
 * They are filled from the server once, then belong to the user: polling must not
 * overwrite what is being typed, and closing the dialog keeps unsaved edits.
 */
export function useAnswerEditor(saved: SavedAnswer[] | undefined) {
  const [rows, setRows] = useState<AnswerRow[] | null>(null);
  if (rows === null && saved) setRows(rowsFor(saved));

  /** Shows an answer saved elsewhere by changing one row, so edits in the other rows are kept. */
  const showSaved = useCallback(({ question, answer }: SavedAnswer) => {
    setRows((prev) => {
      if (!prev) return prev;
      const match = prev.find((row) => sameQuestion(row.question, question));
      return match
        ? prev.map((row) => (row === match ? { ...row, answer } : row))
        : [newRow(question, answer), ...prev];
    });
  }, []);

  return { rows: rows ?? [], loaded: rows !== null, setRows, showSaved };
}

interface AnswersCardProps {
  saved: SavedAnswer[] | undefined;
  editor: ReturnType<typeof useAnswerEditor>;
  refresh: () => Promise<void>;
}

export function AnswersCard({ saved = [], editor, refresh }: AnswersCardProps) {
  const { rows, setRows } = editor;
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const list = useRef<HTMLDivElement>(null);

  // Focus goes to a new row once it is on the page. When the dialog opens in the
  // same update, this still runs after it, because a child's effects run first.
  const rowToFocus = useRef<number | null>(null);
  useEffect(() => {
    if (rowToFocus.current === null) return;
    list.current?.querySelector<HTMLElement>(`[data-row="${rowToFocus.current}"] input`)?.focus();
    rowToFocus.current = null;
  });

  function addRow() {
    const row = newRow();
    rowToFocus.current = row.id;
    setRows([...rows, row]);
  }

  const patchRow = (id: number, patch: Partial<AnswerRow>) =>
    setRows(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    try {
      const res = await put<{ message: string; saved_answers: SavedAnswer[] }>("/api/answers", {
        answers: rows.map(({ question, answer }) => ({ question, answer })),
      });
      setRows(rowsFor(res.saved_answers));
      setOpen(false);
      toast(res.message, "success");
      void refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setSaving(false);
    }
  }

  const preview = saved.slice(0, PREVIEW_COUNT);
  for (const question of SUGGESTED_QUESTIONS) {
    if (preview.length >= PREVIEW_COUNT) break;
    if (!preview.some((item) => sameQuestion(item.question, question))) preview.push({ question, answer: "" });
  }

  return (
    <Card>
      <CardHeader title="Saved answers" description="Used before your resume on every platform.">
        <Button
          size="sm"
          aria-haspopup="dialog"
          disabled={!editor.loaded}
          onClick={() => {
            setOpen(true);
            addRow();
          }}
        >
          Add
        </Button>
      </CardHeader>

      <dl className="mt-4 divide-y divide-line border-t border-line text-[13px]">
        {preview.map(({ question, answer }) => (
          <div key={question} className="flex justify-between gap-3 py-2.5">
            <dt className="truncate text-muted">{question}</dt>
            <dd className={cn("max-w-[51%] truncate", answer ? "font-medium" : "text-faint")}>{answer || "Not set"}</dd>
          </div>
        ))}
      </dl>

      <button
        type="button"
        aria-haspopup="dialog"
        disabled={!editor.loaded}
        onClick={() => setOpen(true)}
        className="mt-2.5 rounded-sm text-[13px] font-medium text-accent hover:underline disabled:opacity-50"
      >
        Manage answers
      </button>

      <Modal
        open={open}
        onClose={() => setOpen(false)}
        title="Saved answers"
        description="Fill in the answers you want to reuse. For blanks, Gemini checks your resume first, then makes a guess."
        className="w-[min(92vw,46rem)]"
      >
        <form onSubmit={save} className="flex min-h-0 flex-1 flex-col">
          <div ref={list} className="mt-4 min-h-0 flex-1 space-y-2.5 overflow-y-auto px-5 py-1 sm:px-6">
            {rows.map((row) => (
              <div
                key={row.id}
                data-row={row.id}
                className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2 not-first:max-sm:border-t not-first:max-sm:pt-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]"
              >
                <Input
                  aria-label="Question"
                  placeholder="Question or topic"
                  value={row.question}
                  onChange={(e) => patchRow(row.id, { question: e.target.value })}
                />
                <Input
                  aria-label="Answer"
                  placeholder="Your answer"
                  className="max-sm:row-start-2"
                  value={row.answer}
                  onChange={(e) => patchRow(row.id, { answer: e.target.value })}
                />
                <Button
                  variant="dangerGhost"
                  size="icon"
                  aria-label="Remove question"
                  className="max-sm:col-start-2 max-sm:row-span-2 max-sm:row-start-1"
                  onClick={() => setRows(rows.filter((item) => item.id !== row.id))}
                >
                  <X aria-hidden className="size-4" />
                </Button>
              </div>
            ))}
          </div>
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line px-5 py-4 max-sm:*:flex-1 sm:px-6">
            <Button onClick={addRow}>
              Add question
            </Button>
            <Button type="submit" variant="primary" disabled={saving}>
              Save answers
            </Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}
