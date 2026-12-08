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

/** A labelled stepped slider for how hard Jarvis thinks, from Auto to High. */
export function EffortPanel({ id, effort, onChange, onClose }: EffortPanelProps) {
  const sliderId = React.useId();
  const aboutId = React.useId();
  const index = Math.max(0, EFFORT_LEVELS.indexOf(effort));
  const last = EFFORT_LEVELS.length - 1;
  const sliderRef = React.useRef<HTMLInputElement | null>(null);

  React.useEffect(() => {
    sliderRef.current?.focus();
  }, []);

  return (
    <div
      id={id}
      role="group"
      aria-labelledby={`${sliderId}-label`}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          onClose();
        }
      }}
      className="mb-2 grid gap-2 rounded-xl border border-border bg-subtle px-3.5 pb-3 pt-2.5"
    >
      <div className="flex items-baseline justify-between gap-3">
        <label id={`${sliderId}-label`} htmlFor={sliderId} className="text-xs font-semibold text-muted-foreground">
          Thinking effort
        </label>
        <output htmlFor={sliderId} className="text-sm font-semibold text-foreground">
          {EFFORT_LABELS[effort]}
        </output>
      </div>
      <input
        ref={sliderRef}
        id={sliderId}
        type="range"
        min={0}
        max={last}
        step={1}
        value={index}
        aria-valuetext={EFFORT_LABELS[effort]}
        aria-describedby={aboutId}
        onChange={(e) => {
          const level = EFFORT_LEVELS[Number(e.target.value)];
          if (level) onChange(level);
        }}
        className="effort-range"
        style={{ "--slider-progress": `${(index / last) * 100}%` } as React.CSSProperties}
      />
      <div aria-hidden="true" className="relative h-6 text-[0.75rem] text-muted-foreground">
        {EFFORT_LEVELS.map((level, i) => (
          <button
            key={level}
            type="button"
            tabIndex={-1}
            onClick={() => onChange(level)}
            style={{ "--stop": i / last } as React.CSSProperties}
            className={cn(
              "effort-stop absolute top-0 min-h-6 whitespace-nowrap rounded px-1 transition-colors hover:text-foreground",
              level === effort && "font-semibold text-foreground",
            )}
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
