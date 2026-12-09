import * as React from "react";
import { Gauge } from "lucide-react";
import { DEFAULT_EFFORT, EFFORT_ABOUT, EFFORT_LABELS, EFFORT_LEVELS } from "@/lib/effort";
import { cn } from "@/lib/utils";
import type { EffortLevel } from "@/types";

interface EffortTriggerProps {
  effort: EffortLevel;
  open: boolean;
  iconOnly?: boolean;
  controlsId: string;
  onToggle: () => void;
  triggerRef: React.RefObject<HTMLButtonElement | null>;
}

/** The composer button that shows the effort the next message starts at and opens its slider. */
export function EffortTrigger({
  effort,
  open,
  iconOnly = false,
  controlsId,
  onToggle,
  triggerRef,
}: EffortTriggerProps) {
  const label = EFFORT_LABELS[effort];
  return (
    <button
      ref={triggerRef}
      type="button"
      aria-expanded={open}
      aria-controls={controlsId}
      aria-label={`Thinking effort: ${label}`}
      title="Thinking effort for this chat"
      onClick={onToggle}
      className={cn(
        "hit-expand composer-control inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-full border text-xs font-semibold motion-safe:active:scale-[0.96] sm:h-9.5 sm:rounded-xl",
        iconOnly ? "w-9 sm:w-9.5" : "px-2.5",
        open && "border-accent-border bg-accent-tint text-foreground",
      )}
    >
      <Gauge className="size-4 shrink-0" aria-hidden="true" />
      <span className={cn(iconOnly && "sr-only")}>{label}</span>
    </button>
  );
}

interface EffortPanelProps {
  id: string;
  effort: EffortLevel;
  onChange: (level: EffortLevel) => void;
  onClose: () => void;
}

/** Where an arrow key moves the choice among `count` options, as a radio group does. */
export function stepChoice(index: number, key: string, count: number, rtl = false): number | null {
  const back = rtl ? "ArrowRight" : "ArrowLeft";
  const ahead = rtl ? "ArrowLeft" : "ArrowRight";
  if (key === back || key === "ArrowUp") return (index + count - 1) % count;
  if (key === ahead || key === "ArrowDown") return (index + 1) % count;
  if (key === "Home") return 0;
  if (key === "End") return count - 1;
  return null;
}

/** How hard Jarvis thinks, from Off to High: four choices side by side, one click each. */
export function EffortPanel({ id, effort, onChange, onClose }: EffortPanelProps) {
  const labelId = React.useId();
  const aboutId = React.useId();
  const index = Math.max(0, EFFORT_LEVELS.indexOf(effort));
  const refs = React.useRef<(HTMLButtonElement | null)[]>([]);

  React.useEffect(() => {
    refs.current[index]?.focus();
    // Focus goes to the chosen effort once, when the panel opens.
  }, []);

  const choose = (next: number) => {
    const level = EFFORT_LEVELS[next];
    if (!level) return;
    onChange(level);
    refs.current[next]?.focus();
  };

  return (
    <div
      id={id}
      role="group"
      aria-labelledby={labelId}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          onClose();
        }
      }}
      className="mb-2 grid gap-2 rounded-xl border border-border bg-subtle px-3 pb-3 pt-2.5"
    >
      <span id={labelId} className="text-xs font-semibold text-muted-foreground">
        Thinking effort
      </span>
      <div role="radiogroup" aria-labelledby={labelId} aria-describedby={aboutId} className="effort-choices">
        {EFFORT_LEVELS.map((level, i) => (
          <button
            key={level}
            ref={(el) => { refs.current[i] = el; }}
            type="button"
            role="radio"
            aria-checked={level === effort}
            tabIndex={level === effort ? 0 : -1}
            onClick={() => choose(i)}
            onKeyDown={(e) => {
              const rtl = getComputedStyle(e.currentTarget).direction === "rtl";
              const next = stepChoice(i, e.key, EFFORT_LEVELS.length, rtl);
              if (next === null) return;
              e.preventDefault();
              choose(next);
            }}
            className="effort-choice"
          >
            {EFFORT_LABELS[level]}
          </button>
        ))}
      </div>
      <p id={aboutId} className="m-0 text-xs text-muted-foreground">
        {EFFORT_ABOUT[effort]} Kept with this chat; new chats start at {EFFORT_LABELS[DEFAULT_EFFORT]}.
      </p>
    </div>
  );
}
