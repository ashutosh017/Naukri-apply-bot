import { ChevronDown } from "lucide-react";
import { useRef, useState, type DragEvent } from "react";
import { errorMessage, post } from "../lib/api";
import { toast } from "../lib/toast";
import type { Resume } from "../types";
import { Button, buttonClass, Card, CardHeader, cn, ConfirmDialog, Spinner, Textarea } from "./ui";

const MAX_RESUME_BYTES = 10 * 1024 * 1024; // Keep in sync with MAX_RESUME_BYTES in src/server.py
const MAX_SKILLS_SHOWN = 14;

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result ?? "");
      resolve(result.slice(result.indexOf(",") + 1));
    };
    reader.onerror = () => reject(new Error("Failed to read file."));
    reader.readAsDataURL(file);
  });
}

interface ResumeCardProps {
  resume: Resume | null;
  onParsed: (resume: Resume) => void;
  /** Removes the resume from the server and the browser. Rejects if the server refuses. */
  onClear: () => Promise<void>;
}

export function ResumeCard({ resume, onParsed, onClear }: ResumeCardProps) {
  const [pasteOpen, setPasteOpen] = useState(false);
  const [text, setText] = useState("");
  const [parsing, setParsing] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [confirmingClear, setConfirmingClear] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  const parsed = resume?.parsed;

  async function parse(payload: Record<string, string>) {
    setParsing(true);
    try {
      const res = await post<{ resume: Resume }>("/api/resume/parse", payload);
      onParsed(res.resume);
      setPasteOpen(false);
      setText("");
      toast("Resume parsed with Gemini.", "success");
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setParsing(false);
    }
  }

  async function handleFile(file: File | undefined) {
    if (!file) return;
    if (file.size > MAX_RESUME_BYTES) {
      toast("Resume file must be 10 MB or smaller.", "error");
      return;
    }
    try {
      await parse({ filename: file.name, mime_type: file.type, content_base64: await fileToBase64(file) });
    } catch (err) {
      toast(errorMessage(err), "error");
    }
  }

  function handleDrop(event: DragEvent) {
    event.preventDefault();
    setDragging(false);
    void handleFile(event.dataTransfer.files[0]);
  }

  function parseText() {
    const trimmed = text.trim();
    if (!trimmed) {
      toast("Paste your resume text first.", "error");
      return;
    }
    void parse({ text: trimmed, filename: "Pasted resume" });
  }

  async function clear() {
    try {
      await onClear();
      toast("Resume cleared.");
    } catch (err) {
      toast(errorMessage(err), "error");
    }
  }

  const facts = parsed && [
    parsed.current_role,
    typeof parsed.total_experience_years === "number" ? `${parsed.total_experience_years} yrs exp` : "",
    parsed.location,
  ].filter(Boolean);

  return (
    <Card>
      <CardHeader title="Resume" description="Parsed by Gemini and shared across platforms.">
        <Button
          size="sm"
          aria-expanded={pasteOpen}
          aria-controls="resumePasteBox"
          onClick={() => setPasteOpen(!pasteOpen)}
        >
          Paste text
        </Button>
      </CardHeader>

      <input
        ref={fileInput}
        type="file"
        accept=".pdf,.docx,.doc,.txt,.md,.rtf"
        hidden
        onChange={(e) => {
          void handleFile(e.target.files?.[0]);
          e.target.value = "";
        }}
      />

      {parsed && (
        <div className="mt-4 border-t border-line pt-4 wrap-anywhere">
          <strong className="block truncate font-semibold">{parsed.full_name || "Parsed resume"}</strong>
          {facts && facts.length > 0 && <p className="mt-0.5 text-[13px] text-muted">{facts.join(" · ")}</p>}
          {resume.filename && <p className="mt-0.5 truncate text-[13px] text-faint">{resume.filename}</p>}
          <details className="group mt-2.5">
            <summary className="inline-flex items-center gap-1 text-[13px] font-medium text-accent">
              Resume details
              <ChevronDown aria-hidden className="size-3.5 transition-transform group-open:rotate-180" />
            </summary>
            <p className="mt-2 text-[13px] text-muted">{parsed.summary || (parsed.raw_text ?? "").slice(0, 220)}</p>
            {parsed.skills && parsed.skills.length > 0 && (
              <div className="mt-2.5 flex flex-wrap gap-1.5">
                {parsed.skills.slice(0, MAX_SKILLS_SHOWN).map((skill, index) => (
                  <span key={index} className="rounded-md border border-line bg-surface px-2 py-0.5 text-xs text-muted">
                    {skill}
                  </span>
                ))}
              </div>
            )}
          </details>
        </div>
      )}

      <div className="mt-4 flex items-center gap-2">
        <button
          type="button"
          id="resumeUploadZone"
          disabled={parsing}
          onClick={() => fileInput.current?.click()}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={handleDrop}
          className={
            parsed
              ? buttonClass("secondary", "sm", dragging ? "border-primary bg-subtle" : undefined)
              : cn(
                  "flex min-w-0 flex-1 flex-col items-center gap-1 rounded-lg border border-dashed px-3 py-6 text-center transition-colors disabled:pointer-events-none disabled:opacity-60",
                  dragging ? "border-primary bg-subtle" : "border-line-strong hover:border-faint hover:bg-subtle",
                )
          }
        >
          {parsed ? (
            "Replace resume"
          ) : (
            <>
              <span className="font-medium">
                Drop your resume here or <span className="text-accent">browse</span>
              </span>
              <span className="text-xs text-muted">PDF, DOCX, DOC, RTF, TXT or MD · Up to 10 MB</span>
            </>
          )}
        </button>
        {parsed && (
          <Button variant="dangerGhost" size="sm" onClick={() => setConfirmingClear(true)}>
            Clear
          </Button>
        )}
      </div>

      {pasteOpen && (
        <div id="resumePasteBox" className="mt-3 space-y-2">
          <Textarea
            autoFocus
            rows={5}
            aria-label="Resume text"
            placeholder="Paste your full resume text here…"
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
          <Button variant="primary" size="sm" disabled={parsing} onClick={parseText}>
            Parse with Gemini
          </Button>
        </div>
      )}

      {parsing && (
        <p role="status" className="mt-3 flex items-center gap-2 text-[13px] text-muted">
          <Spinner />
          Parsing resume with Gemini…
        </p>
      )}

      <ConfirmDialog
        open={confirmingClear}
        onClose={() => setConfirmingClear(false)}
        onConfirm={() => void clear()}
        title="Clear resume?"
        message="This removes your resume from AutoApply. Your saved answers are kept."
        confirmLabel="Clear resume"
      />
    </Card>
  );
}
