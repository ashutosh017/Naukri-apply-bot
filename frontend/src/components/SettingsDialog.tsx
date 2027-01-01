import { Eye, EyeOff } from "lucide-react";
import { useId, useState, type FormEvent } from "react";
import { errorMessage, put } from "../lib/api";
import { toast } from "../lib/toast";
import type { AiProvider, AiProviders, EnvStatus } from "../types";
import { Button, Input, LABEL, Modal, StatusDot } from "./ui";

const DEFAULT_MODEL = "gemini-3.5-flash-lite";
const DEFAULT_LOCAL_URL = "http://127.0.0.1:8080/v1";
const DEFAULT_LOCAL_MODEL = "/Users/ashutosh/Llama-3.1-8B-4bit";
const DEFAULT_PROVIDERS: AiProviders = { resume: "gemini", qa: "local", note: "local" };

const TASK_ROWS: { key: keyof AiProviders; label: string }[] = [
  { key: "resume", label: "Resume parsing" },
  { key: "qa", label: "Screening Q&A" },
  { key: "note", label: "Hiring notes" },
];

interface ProviderToggleProps {
  value: AiProvider;
  label: string;
  onChange: (next: AiProvider) => void;
}

function ProviderToggle({ value, label, onChange }: ProviderToggleProps) {
  return (
    <div role="group" aria-label={label} className="inline-flex rounded-md border border-line bg-subtle p-0.5">
      {(["gemini", "local"] as const).map((option) => {
        const active = value === option;
        return (
          <button
            key={option}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(option)}
            className={`rounded px-2.5 py-1 text-xs font-medium transition-colors ${
              active ? "bg-surface text-fg shadow-xs" : "text-muted hover:text-fg"
            }`}
          >
            {option === "gemini" ? "Gemini" : "Local"}
          </button>
        );
      })}
    </div>
  );
}

interface SettingsFormProps {
  env: EnvStatus | undefined;
  onClose: () => void;
  refresh: () => Promise<void>;
}

// Mounted only while the dialog is open, so each opening starts from the saved
// settings with the key field empty.
function SettingsForm({ env, onClose, refresh }: SettingsFormProps) {
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState(env?.gemini_model || DEFAULT_MODEL);
  const [localUrl, setLocalUrl] = useState(env?.local_llm_url || DEFAULT_LOCAL_URL);
  const [localModel, setLocalModel] = useState(env?.local_llm_model || DEFAULT_LOCAL_MODEL);
  const [providers, setProviders] = useState<AiProviders>(env?.ai_providers || DEFAULT_PROVIDERS);
  const [showKey, setShowKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const keyId = useId();
  const KeyIcon = showKey ? EyeOff : Eye;

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    try {
      const res = await put("/api/settings", {
        gemini_api_key: apiKey,
        gemini_model: model,
        local_llm_url: localUrl,
        local_llm_model: localModel,
        ai_providers: providers,
      });
      onClose();
      toast(res.message, "success");
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
      setSaving(false);
    }
  }

  return (
    <form onSubmit={save} className="space-y-5 px-5 pt-5 pb-5 sm:px-6 sm:pb-6">
      <div className="space-y-3">
        <p className="text-xs font-semibold tracking-wide text-muted uppercase">Task routing</p>
        <div className="divide-y divide-line rounded-lg border border-line">
          {TASK_ROWS.map(({ key, label }) => (
            <div key={key} className="flex items-center justify-between gap-3 px-3 py-2.5">
              <span className="text-[13px] font-medium text-fg">{label}</span>
              <ProviderToggle
                value={providers[key]}
                label={`${label} provider`}
                onChange={(next) => setProviders((prev) => ({ ...prev, [key]: next }))}
              />
            </div>
          ))}
        </div>
      </div>

      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs font-semibold tracking-wide text-muted uppercase">Local LLM (mlx_lm.server)</p>
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted">
            <StatusDot tone={!env ? "idle" : env.local_llm_online ? "green" : "amber"} />
            {!env ? "Checking…" : env.local_llm_online ? "Online" : "Offline"}
          </span>
        </div>
        {env && !env.local_llm_online && env.local_llm_error && (
          <p className="rounded-md bg-warning-soft px-3 py-2 text-xs text-warning">{env.local_llm_error}</p>
        )}
        <label className={LABEL}>
          Server URL
          <Input
            type="url"
            placeholder={DEFAULT_LOCAL_URL}
            className="mt-1.5"
            value={localUrl}
            onChange={(e) => setLocalUrl(e.target.value)}
          />
        </label>
        <label className={LABEL}>
          Model path / name
          <Input
            type="text"
            placeholder={DEFAULT_LOCAL_MODEL}
            className="mt-1.5"
            value={localModel}
            onChange={(e) => setLocalModel(e.target.value)}
          />
        </label>
      </div>

      <div className="space-y-3">
        <p className="text-xs font-semibold tracking-wide text-muted uppercase">Gemini API</p>
        <div>
          <label htmlFor={keyId} className={LABEL}>
            Gemini API key{" "}
            <span className="font-normal text-faint">
              {env?.gemini_masked ? `(${env.gemini_masked})` : "(missing)"}
            </span>
          </label>
          <div className="relative mt-1.5">
            <Input
              id={keyId}
              data-autofocus
              type={showKey ? "text" : "password"}
              autoComplete="off"
              placeholder="Leave blank to keep the existing key"
              className="pr-10"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
            />
            <Button
              variant="ghost"
              size="icon"
              className="absolute top-0.5 right-0.5"
              aria-label={showKey ? "Hide API key" : "Show API key"}
              onClick={() => setShowKey(!showKey)}
            >
              <KeyIcon aria-hidden className="size-4" />
            </Button>
          </div>
        </div>
        <label className={LABEL}>
          Gemini model
          <Input
            type="text"
            placeholder={DEFAULT_MODEL}
            className="mt-1.5"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
        </label>
      </div>

      <div className="flex justify-end pt-1">
        <Button type="submit" variant="primary" disabled={saving}>
          Save settings
        </Button>
      </div>
    </form>
  );
}

interface SettingsDialogProps extends SettingsFormProps {
  open: boolean;
}

export function SettingsDialog({ open, ...form }: SettingsDialogProps) {
  return (
    <Modal open={open} onClose={form.onClose} title="AI settings">
      <SettingsForm {...form} />
    </Modal>
  );
}
