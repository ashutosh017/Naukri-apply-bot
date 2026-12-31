import { Eye, EyeOff } from "lucide-react";
import { useId, useState, type FormEvent } from "react";
import { errorMessage, put } from "../lib/api";
import { toast } from "../lib/toast";
import type { EnvStatus } from "../types";
import { Button, Input, LABEL, Modal } from "./ui";

const DEFAULT_MODEL = "gemini-3.5-flash-lite";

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
  const [showKey, setShowKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const keyId = useId();
  const KeyIcon = showKey ? EyeOff : Eye;

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    try {
      const res = await put("/api/settings", { gemini_api_key: apiKey, gemini_model: model });
      onClose();
      toast(res.message, "success");
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
      setSaving(false);
    }
  }

  return (
    <form onSubmit={save} className="space-y-4 px-5 pt-5 pb-5 sm:px-6 sm:pb-6">
      <div>
        <label htmlFor={keyId} className={LABEL}>
          Gemini API key{" "}
          <span className="font-normal text-faint">{env?.gemini_masked ? `(${env.gemini_masked})` : "(missing)"}</span>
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
    <Modal open={open} onClose={form.onClose} title="Gemini settings">
      <SettingsForm {...form} />
    </Modal>
  );
}
