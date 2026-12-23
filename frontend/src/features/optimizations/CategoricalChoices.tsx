import { useState, type KeyboardEvent } from "react";

import { Button, Input } from "../../ui";

interface CategoricalChoicesProps {
  name: string;
  choices: string[];
  currentValue: string;
  onChange: (choices: string[]) => void;
}

/**
 * Choice list for a text parameter. Strategies do not publish their option
 * lists, so the operator types each choice. One choice pins the value; two or
 * more are swept.
 */
export function CategoricalChoices({ name, choices, currentValue, onChange }: Readonly<CategoricalChoicesProps>) {
  const [draft, setDraft] = useState("");
  const current = currentValue.trim();

  const addChoice = (raw: string) => {
    const choice = raw.trim();
    if (!choice || choices.includes(choice)) {
      return;
    }
    onChange([...choices, choice]);
  };

  const commitDraft = () => {
    addChoice(draft);
    setDraft("");
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      commitDraft();
    }
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap gap-1.5">
        {choices.map((choice) => (
          <span
            key={choice}
            className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/60 px-2 py-0.5 font-mono text-xs"
          >
            {choice}
            <button
              type="button"
              aria-label={`Remove ${choice} from ${name}`}
              onClick={() => onChange(choices.filter((item) => item !== choice))}
              className="text-muted-foreground hover:text-foreground"
            >
              ×
            </button>
          </span>
        ))}
        {choices.length === 0 ? (
          <span className="text-xs text-muted-foreground">Not optimized. Add choices to sweep them.</span>
        ) : null}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          aria-label={`Add a choice for ${name}`}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Type a choice, press Enter"
          className="w-56"
        />
        {current && !choices.includes(current) ? (
          <Button variant="outline" size="sm" onClick={() => addChoice(current)}>
            Add current “{current}”
          </Button>
        ) : null}
      </div>
    </div>
  );
}
