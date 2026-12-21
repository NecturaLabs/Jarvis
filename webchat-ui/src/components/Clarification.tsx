import * as React from "react";
import { Button } from "@/components/ui/button";

interface Question {
  title: string;
  options: string[];
}

// Parse only complete assistant replies. Ordinary lists and partial streams stay text.
export function questionsFor(reply: string): Question[] {
  const normalized = reply.trim().replace(/\?\r?\n\s*\r?\n(?=1\. )/g, "?\n");
  const groups = normalized.split(/\r?\n\s*\r?\n/);
  if (groups.length > 5) return [];
  const questions: Question[] = [];
  for (const group of groups) {
    const [title, ...rows] = group.split(/\r?\n/).map(line => line.trim());
    if (!title?.endsWith("?") || /^[!/]/.test(title) || rows.length < 3 || rows.length > 8) return [];
    const options: string[] = [];
    for (const [i, row] of rows.entries()) {
      const prefix = `${i + 1}. `;
      if (!row.startsWith(prefix) || row.endsWith(" (Recommended)") !== (i === 0)) return [];
      const label = row.slice(prefix.length).replace(/ \(Recommended\)$/, "").trim();
      if (!label || options.includes(label)) return [];
      options.push(label);
    }
    questions.push({ title, options });
  }
  return questions;
}

export function responseFor(questions: Question[], data: FormData): string {
  return questions.map(({ title }, i) => {
    const answer = String(data.get(`text${i}`) ?? "").trim() || data.get(`choice${i}`);
    return `${title} ${answer}`;
  }).join("\n");
}

export function Clarification({ questions, send }: { questions: Question[]; send: (text: string) => void }) {
  const [custom, setCustom] = React.useState<Record<number, string>>({});
  return (
    <form className="grid gap-4" onSubmit={event => {
      event.preventDefault();
      send(responseFor(questions, new FormData(event.currentTarget)));
    }}>
      {questions.map(({ title, options }, i) => (
        <fieldset key={i} className="grid min-w-0 gap-1">
          <legend className="mb-2 font-medium">{title}</legend>
          {options.map((label, index) => (
            <label key={label} className="flex min-h-11 cursor-pointer items-center gap-3 rounded-lg border border-border px-3 py-2 hover:bg-hover has-checked:bg-accent-tint">
              <input type="radio" name={`choice${i}`} value={label} defaultChecked={!index}
                onClick={() => setCustom(prev => ({ ...prev, [i]: "" }))} />
              <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{label}</span>
              {index === 0 && <span className="text-xs text-muted-foreground">(Recommended)</span>}
            </label>
          ))}
          <input name={`text${i}`} value={custom[i] ?? ""} maxLength={1000}
            onChange={event => setCustom({ ...custom, [i]: event.target.value })}
            aria-label={`Describe your own answer to ${title}`} placeholder="Describe what you want instead…"
            className="mt-1 min-h-11 min-w-0 rounded-lg border border-border bg-transparent px-3" />
        </fieldset>
      ))}
      <Button type="submit" className="justify-self-start">Send answer</Button>
    </form>
  );
}
