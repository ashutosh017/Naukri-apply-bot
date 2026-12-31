import { ChevronDown } from "lucide-react";
import { useState } from "react";
import { errorMessage, post } from "../lib/api";
import { toast } from "../lib/toast";
import type { Guess, Platform, SavedAnswer } from "../types";
import { Badge, Button, Card, Input, Textarea } from "./ui";

interface GuessRowProps {
  guess: Guess;
  platformLabel: string;
  onSaved: (answer: SavedAnswer) => void;
  refresh: () => Promise<void>;
}

function GuessRow({ guess, platformLabel, onSaved, refresh }: GuessRowProps) {
  const [question, setQuestion] = useState(guess.question);
  const [answer, setAnswer] = useState(guess.answer);
  const [busy, setBusy] = useState(false);

  // A field the user has not edited follows the server. An edited field is never overwritten.
  const [seen, setSeen] = useState({ question: guess.question, answer: guess.answer });
  if (seen.question !== guess.question || seen.answer !== guess.answer) {
    if (question === seen.question) setQuestion(guess.question);
    if (answer === seen.answer) setAnswer(guess.answer);
    setSeen({ question: guess.question, answer: guess.answer });
  }

  async function review(action: "save" | "dismiss") {
    setBusy(true);
    try {
      const res = await post<{ message: string; saved?: SavedAnswer }>(`/api/guesses/${action}`, {
        key: guess.key,
        question,
        answer,
      });
      if (res.saved) onSaved(res.saved);
      toast(res.message, "success");
      await refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      setBusy(false);
    }
  }

  const times = guess.times_asked === 1 ? "Asked once" : `Asked ${guess.times_asked} times`;

  return (
    <div className="space-y-2 py-3.5 first:pt-0 last:pb-0">
      {/* Questions are often a full sentence, so the field grows to show all of it where the browser allows. */}
      <Textarea
        aria-label="Question"
        title={question}
        rows={1}
        className="field-sizing-content resize-none"
        value={question}
        onChange={(e) => setQuestion(e.target.value)}
      />
      <div className="flex flex-wrap gap-2">
        <Input
          aria-label="Answer"
          title={answer}
          className="min-w-32 flex-1"
          value={answer}
          onChange={(e) => setAnswer(e.target.value)}
        />
        <Button className="h-9" size="sm" disabled={busy} onClick={() => void review("save")}>
          Save
        </Button>
        <Button className="h-9" variant="ghost" size="sm" disabled={busy} onClick={() => void review("dismiss")}>
          Dismiss
        </Button>
      </div>
      <p className="text-xs text-muted">
        {times} · last on {platformLabel}
      </p>
    </div>
  );
}

interface GuessesCardProps {
  guesses: Guess[];
  platforms: Platform[];
  onSaved: (answer: SavedAnswer) => void;
  refresh: () => Promise<void>;
}

/** Answers Gemini had to guess, waiting for the user to save or dismiss them. */
export function GuessesCard({ guesses, platforms, onSaved, refresh }: GuessesCardProps) {
  if (!guesses.length) return null;
  return (
    // Where the side column is two cards wide, this card takes a whole row below the other two.
    <Card className="md:max-lg:col-span-full md:max-lg:row-start-2">
      <details className="group">
        <summary className="flex items-center gap-2.5 rounded-sm">
          <span className="text-[15px] font-semibold">Needs review</span>
          <Badge tone="amber">{guesses.length}</Badge>
          <ChevronDown aria-hidden className="ml-auto size-4 text-muted transition-transform group-open:rotate-180" />
        </summary>
        <p className="mt-1 text-[13px] text-muted">
          Check Gemini’s guesses. Save answers to reuse them or dismiss them.
        </p>
        <div className="mt-4 max-h-[390px] divide-y divide-line overflow-y-auto border-t border-line pt-3.5">
          {guesses.map((guess) => (
            <GuessRow
              key={guess.key}
              guess={guess}
              platformLabel={platforms.find((platform) => platform.id === guess.platform)?.label ?? guess.platform}
              onSaved={onSaved}
              refresh={refresh}
            />
          ))}
        </div>
      </details>
    </Card>
  );
}
