import * as React from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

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

const MARK = " My answer: ";

/** One answer is sent as it is. Several each name their question, as does one that would read as a
 *  command. The CLI sends the same words (`reply` in cli-rs/terminal/src/menu.rs). */
export function responseFor(questions: Question[], data: FormData): string {
  const answers = questions.map((_, i) =>
    String(data.get(`text${i}`) ?? "").trim() || String(data.get(`choice${i}`) ?? ""));
  if (answers.length === 1 && !/^[!/]/.test(answers[0])) return answers[0];
  return questions.map(({ title }, i) => title + MARK + answers[i]).join("\n");
}

/** What the message after a picker answered, or null when it cannot be told from any other message.
 *  Chats saved before the answer was sent alone hold "question answer". */
export function answersIn(questions: Question[], message: string): string[] | null {
  const text = message.trim();
  if (questions.length === 1 && questions[0].options.includes(text)) return [text];
  const lines = text.split(/\r?\n/);
  if (lines.length !== questions.length) return null;
  const answers = questions.map(({ title }, i) => {
    if (lines[i].startsWith(title + MARK)) return lines[i].slice((title + MARK).length).trim();
    return lines[i].startsWith(`${title} `) ? lines[i].slice(title.length).trim() : "";
  });
  return answers.every(Boolean) ? answers : null;
}

/** A picker. `reply` is the message sent after it: the card then only shows what was chosen.
 *  `blocked` keeps a live one in place while it cannot be sent, and says why. */
export function Clarification({ questions, send, reply, blocked }: {
  questions: Question[];
  send?: (text: string) => void;
  reply?: string;
  blocked?: "busy" | "draft";
}) {
  const [custom, setCustom] = React.useState<Record<number, string>>({});
  const [choice, setChoice] = React.useState<Record<number, string>>({});
  const settled = reply !== undefined;
  const answers = settled ? answersIn(questions, reply) : null;
  const off = settled || !send || blocked !== undefined;
  return (
    <form className="grid gap-4" onSubmit={event => {
      event.preventDefault();
      if (!off) send(responseFor(questions, new FormData(event.currentTarget)));
    }}>
      {questions.map(({ title, options }, i) => {
        const chosen = settled ? answers?.[i] : choice[i] ?? options[0];
        const own = settled && chosen !== undefined && !options.includes(chosen);
        return (
          <fieldset key={i} disabled={off} className="grid min-w-0 gap-1">
            <legend className="mb-2 font-medium">{title}</legend>
            {options.map((label, index) => (
              <label key={label} className={cn(
                "flex min-h-11 items-center gap-3 rounded-lg border border-border px-3 py-2 has-checked:bg-accent-tint",
                off ? "text-muted-foreground has-checked:text-foreground" : "cursor-pointer hover:bg-hover",
              )}>
                <input type="radio" name={`choice${i}`} value={label} checked={chosen === label}
                  onChange={() => setChoice(prev => ({ ...prev, [i]: label }))}
                  onClick={() => setCustom(prev => ({ ...prev, [i]: "" }))} />
                <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{label}</span>
                {index === 0 && !settled && <span className="text-xs text-muted-foreground">(Recommended)</span>}
              </label>
            ))}
            {own && <p className="mt-1 rounded-lg border border-border bg-accent-tint px-3 py-2 [overflow-wrap:anywhere]">{chosen}</p>}
            {!settled && <input name={`text${i}`} value={custom[i] ?? ""} maxLength={1000}
              onChange={event => setCustom({ ...custom, [i]: event.target.value })}
              aria-label={`Describe your own answer to ${title}`} placeholder="Describe what you want instead…"
              className="mt-1 min-h-11 min-w-0 rounded-lg border border-border bg-transparent px-3" />}
          </fieldset>
        );
      })}
      {!settled && (
        <div className="flex flex-wrap items-center gap-3">
          <Button type="submit" disabled={off}>Send answer</Button>
          {blocked === "draft" && <span className="text-xs text-muted-foreground">Send or clear your message to answer here.</span>}
        </div>
      )}
    </form>
  );
}
