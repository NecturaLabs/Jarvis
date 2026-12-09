import * as React from "react";
import { DEFAULT_EFFORT, EFFORT_ABOUT, EFFORT_LABELS, EFFORT_LEVELS } from "@/lib/effort";
import { cn } from "@/lib/utils";
import type { EffortLevel } from "@/types";

/** The level a slider position or a stop's name stands for, or null when it is the level already set. */
export function changedLevel(current: EffortLevel, picked: EffortLevel | undefined): EffortLevel | null {
  return picked === undefined || picked === current ? null : picked;
}

/**
 * Whether focus leaving the trigger or the panel (for `next`, or nowhere) closes the panel: it
 * stays open while focus moves between them, and a click outside closes it anyway.
 */
export function blurCloses(next: Node | null, picker: { contains: (node: Node) => boolean }[]): boolean {
  return next !== null && !picker.some((part) => part.contains(next));
}

/** Three rising bars, as many lit as the level is high: none for Off, all three for High. */
export function EffortGlyph({ level, className }: { level: EffortLevel; className?: string }) {
  const lit = Math.max(0, EFFORT_LEVELS.indexOf(level));
  return (
    <svg viewBox="0 0 16 16" aria-hidden="true" className={cn("size-4 shrink-0", className)}>
      {[5, 8.5, 12].map((height, i) => (
        <rect
          key={height}
          x={2 + i * 4.5}
          y={14 - height}
          width={3}
          height={height}
          rx={1}
          fill="currentColor"
          data-lit={i < lit || undefined}
          opacity={i < lit ? 1 : 0.28}
        />
      ))}
    </svg>
  );
}

/**
 * The trigger's names: "Medium" is twice the length of the others, so a button sized for it
 * leaves the rest overly padded. The short forms are near one width; the full name stays in the
 * button's label and in the panel.
 */
export const EFFORT_SHORT: Record<EffortLevel, string> = { none: "Off", low: "Low", medium: "Med", high: "High" };

/** Anchor positioning, where the browser has it; elsewhere the panel is placed from script. */
const anchoredInCss = typeof CSS !== "undefined" && CSS.supports?.("position-area", "block-start");

/** Above the trigger, its end edge on the trigger's (left to right or right to left), inside the window. */
function placeByScript(panel: HTMLElement, trigger: HTMLElement) {
  const gap = 8;
  const edge = 16;
  const t = trigger.getBoundingClientRect();
  // Measure the panel at its full height, not the cap left by the last placement.
  panel.style.maxHeight = "";
  // Layout size, not the box mid-way through the opening animation's scale.
  const width = panel.offsetWidth;
  const height = panel.offsetHeight;
  const rtl = getComputedStyle(trigger).direction === "rtl";
  const start = rtl ? t.left : t.right - width;
  const left = Math.min(Math.max(edge, start), window.innerWidth - width - edge);
  // A short window: the panel takes the room above the trigger and scrolls within it.
  const room = Math.max(0, t.top - gap - edge);
  panel.style.maxHeight = `${Math.round(room)}px`;
  const top = t.top - gap - Math.min(height, room);
  panel.style.left = `${Math.round(left)}px`;
  panel.style.top = `${Math.round(top)}px`;
}

interface EffortPickerProps {
  effort: EffortLevel;
  onChange: (level: EffortLevel) => void;
  /** Show only the bars, for a crowded composer on a phone. */
  iconOnly?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/**
 * The composer's thinking-effort control: a button that shows the level the next message starts
 * at, and above it a small panel with a stepped slider from Off to High.
 */
export function EffortPicker({ effort, onChange, iconOnly = false, onOpenChange }: EffortPickerProps) {
  const panelId = React.useId();
  const titleId = React.useId();
  const aboutId = React.useId();
  const anchorName = `--effort-${panelId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const triggerRef = React.useRef<HTMLButtonElement | null>(null);
  const panelRef = React.useRef<HTMLDivElement | null>(null);
  const sliderRef = React.useRef<HTMLInputElement | null>(null);
  /** Set when the keyboard opens the panel, so the slider shows its focus ring once it has it. */
  const byKeyRef = React.useRef(false);
  const [open, setOpen] = React.useState(false);
  const index = Math.max(0, EFFORT_LEVELS.indexOf(effort));
  const last = EFFORT_LEVELS.length - 1;
  const openChangeRef = React.useRef(onOpenChange);
  openChangeRef.current = onOpenChange;
  const openRef = React.useRef(false);

  React.useEffect(() => {
    const panel = panelRef.current;
    if (!panel) return;
    const place = () => {
      if (triggerRef.current) placeByScript(panel, triggerRef.current);
    };
    const onToggle = (event: Event) => {
      const isOpen = (event as ToggleEvent).newState === "open";
      openRef.current = isOpen;
      setOpen(isOpen);
      openChangeRef.current?.(isOpen);
      if (!anchoredInCss) {
        if (isOpen) window.addEventListener("resize", place);
        else window.removeEventListener("resize", place);
      }
      if (!isOpen) {
        byKeyRef.current = false;
        return;
      }
      if (!anchoredInCss) place();
      // The slider is the panel's one control: it takes the focus however the panel opened, so
      // the arrow keys move the level at once; a pointer open draws no ring. Chromium ignores
      // focusVisible and reaches the same result by its own heuristic; Firefox needs it.
      sliderRef.current?.focus({ preventScroll: true, focusVisible: byKeyRef.current });
      byKeyRef.current = false;
    };
    panel.addEventListener("toggle", onToggle);
    return () => {
      panel.removeEventListener("toggle", onToggle);
      window.removeEventListener("resize", place);
      // Unmounted while open: the composer must not go on treating Escape as closing it.
      if (openRef.current) openChangeRef.current?.(false);
    };
  }, []);

  const close = (refocus: boolean) => {
    const panel = panelRef.current;
    if (panel?.matches(":popover-open")) panel.hidePopover();
    if (refocus) triggerRef.current?.focus({ preventScroll: true });
  };

  const pick = (level: EffortLevel | undefined) => {
    const next = changedLevel(effort, level);
    if (next) onChange(next);
  };

  /** Tab away from the trigger or the panel closes it, so Escape in the composer stops a reply again. */
  const closeOnLeave = (e: React.FocusEvent) => {
    const parts: HTMLElement[] = [];
    if (panelRef.current) parts.push(panelRef.current);
    if (triggerRef.current) parts.push(triggerRef.current);
    if (openRef.current && blurCloses(e.relatedTarget as Node | null, parts)) close(false);
  };

  const label = EFFORT_LABELS[effort];

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        popoverTarget={panelId}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={panelId}
        aria-label={`Thinking effort: ${label}`}
        title="Thinking effort for this chat"
        onBlur={closeOnLeave}
        style={{ "--effort-anchor": anchorName } as React.CSSProperties}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            // A held key's repeats would toggle the panel shut and open again.
            if (e.repeat) e.preventDefault();
            else byKeyRef.current = !open;
            return;
          }
          if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
          e.preventDefault();
          const panel = panelRef.current;
          if (!panel) return;
          if (panel.matches(":popover-open")) {
            sliderRef.current?.focus({ preventScroll: true });
          } else {
            byKeyRef.current = true;
            panel.showPopover();
          }
        }}
        className={cn(
          "effort-trigger composer-control hit-expand inline-flex h-9 shrink-0 items-center justify-center rounded-full border text-xs font-semibold motion-safe:active:scale-[0.96] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-9.5 sm:rounded-xl",
          iconOnly ? "w-9 sm:w-9.5" : "px-3",
          open && "effort-trigger-open",
        )}
      >
        {iconOnly ? (
          <EffortGlyph level={effort} />
        ) : (
          // The bars, then every short name stacked in one cell with only the current one shown:
          // the widest sets the width, so changing the level never resizes the button. The
          // button's own label names the level in full.
          <span aria-hidden="true" className="inline-flex items-center gap-1.5">
            <EffortGlyph level={effort} />
            <span className="grid justify-items-center">
              {EFFORT_LEVELS.map((level) => (
                <span key={level} className={cn("[grid-area:1/1]", level !== effort && "invisible")}>
                  {EFFORT_SHORT[level]}
                </span>
              ))}
            </span>
          </span>
        )}
      </button>

      <div
        ref={panelRef}
        id={panelId}
        popover="auto"
        role="dialog"
        aria-labelledby={titleId}
        style={{ "--effort-anchor": anchorName } as React.CSSProperties}
        onBlur={closeOnLeave}
        onKeyDown={(e) => {
          if (e.key === "Escape" || (e.key === "Enter" && e.target === sliderRef.current)) {
            // Escape, or Enter on the slider once the level is set, closes the panel. A held
            // Enter's repeats are swallowed, or they would reopen it from the refocused button.
            if (e.repeat) {
              e.preventDefault();
              return;
            }
            e.preventDefault();
            e.stopPropagation();
            close(true);
          }
        }}
        className="effort-panel animate-popover-enter grid w-[17.5rem] max-w-[calc(100vw-2rem)] gap-2.5 rounded-xl border border-border-strong bg-elevated px-4 pb-3.5 pt-3 text-start text-foreground shadow-dialog"
      >
        {/* The level shows once: on the slider and in its stop's name, not again in a heading. */}
        <label id={titleId} htmlFor={`${panelId}-slider`} className="text-xs font-semibold text-muted-foreground">
          Thinking effort
        </label>

        <div className="grid gap-1">
          <input
            ref={sliderRef}
            id={`${panelId}-slider`}
            type="range"
            min={0}
            max={last}
            step={1}
            value={index}
            aria-valuetext={label}
            aria-describedby={aboutId}
            onChange={(e) => pick(EFFORT_LEVELS[Number(e.target.value)])}
            className="effort-range"
            style={{ "--slider-progress": `${(index / last) * 100}%` } as React.CSSProperties}
          />
          {/* Each stop's name sits under it and sets it with a click; the slider itself carries
              the level for keyboards and screen readers. */}
          <div aria-hidden="true" className="effort-stops relative h-6 text-xs text-muted-foreground">
            {EFFORT_LEVELS.map((level, i) => (
              <button
                key={level}
                type="button"
                tabIndex={-1}
                onClick={() => {
                  pick(level);
                  sliderRef.current?.focus({ preventScroll: true, focusVisible: false });
                }}
                style={{ "--stop": i / last } as React.CSSProperties}
                data-edge={i === 0 ? "start" : i === last ? "end" : undefined}
                className={cn(
                  "effort-stop absolute top-0 min-h-6 whitespace-nowrap rounded px-0.5 transition-colors hover:text-foreground",
                  level === effort && "font-semibold text-foreground",
                )}
              >
                {EFFORT_LABELS[level]}
              </button>
            ))}
          </div>
        </div>

        <p id={aboutId} className="effort-about m-0 text-xs leading-snug text-muted-foreground">
          {EFFORT_ABOUT[effort]}
        </p>
        <p className="m-0 border-t border-border pt-2.5 text-xs text-muted-foreground">
          Kept with this chat. New chats start at {EFFORT_LABELS[DEFAULT_EFFORT]}.
        </p>
      </div>
    </>
  );
}
