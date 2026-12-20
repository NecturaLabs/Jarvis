import * as React from "react";
import { EFFORT_ABOUT, EFFORT_LABELS, EFFORT_LEVELS } from "@/lib/effort";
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

/**
 * Whether a click on the trigger closes the panel itself, given whether the panel was open when the
 * press began (`null`: no press, as from the keyboard, where the browser toggles it). Some engines'
 * light dismiss closes an open popover on the press, and the click's own toggle would then open it
 * again; the trigger handles that click instead.
 */
export function clickCloses(openAtPress: boolean | null): boolean {
  return openAtPress === true;
}

/**
 * Whether a pointer leaving the trigger forgets the press (`buttons`: the pointer's buttons still
 * down as it leaves). Only one still down has been dragged off, so the click will not come. A
 * pointer that cannot hover, a finger above all, fires `pointerleave` right after `pointerup` with
 * nothing down, before the click the tap makes; forgetting the press there left that click to the
 * browser's toggle, which re-opened a panel the press had just dismissed.
 */
export function forgetsPressOnLeave(buttons: number): boolean {
  return buttons !== 0;
}

/**
 * Whether a pointer lifted at (`x`, `y`) missed the trigger, so no click will follow. A finger
 * keeps its press's target however far it moves, so it can lift off the button with no
 * `pointerleave` or `pointercancel` to say so.
 */
export function liftedOff(box: Pick<DOMRect, "left" | "right" | "top" | "bottom">, x: number, y: number): boolean {
  return x < box.left || x > box.right || y < box.top || y > box.bottom;
}

export function MobileEffort({ name, level, onOpen }: {
  name: string;
  level: EffortLevel;
  onOpen: () => void;
}) {
  const label = EFFORT_LABELS[level];
  return (
    <button type="button" className="draft-effort min-w-0 items-center gap-1 px-1 text-[0.9375rem]"
      aria-haspopup="dialog" aria-label={`${name} ${label}, open Chat options`} onClick={onOpen}>
      <span className="truncate font-medium text-foreground" translate="no">{name}</span>
      <span className="shrink-0 text-muted-foreground">{label}</span>
    </button>
  );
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

/** Below the `sm` breakpoint the panel sits on the message box, as the stylesheet places it. */
const PHONE = "(width < 40rem)";

type Box = Pick<DOMRect, "left" | "right" | "top">;

/**
 * Where the script puts the panel when the browser has no anchor positioning, as the stylesheet
 * would: above its trigger with their right edges together (their left edges when the message box
 * is right to left, its buttons at its left end), inside the window; on a phone, above the message
 * box (`box`) at the box's width. A short window caps the panel to the room above and lets it scroll.
 */
export function scriptPlacement(
  trigger: Box,
  box: Box | null,
  panel: { width: number; height: number },
  viewportWidth: number,
  rtlBox = false,
): { left: number; top: number; width: number | null; maxHeight: number } {
  const gap = 8;
  const edge = 16;
  const above = box ?? trigger;
  const room = Math.max(0, above.top - gap - edge);
  const top = Math.round(above.top - gap - Math.min(panel.height, room));
  if (box) return { left: Math.round(box.left), top, width: Math.round(box.right - box.left), maxHeight: Math.round(room) };
  const start = rtlBox ? trigger.left : trigger.right - panel.width;
  const left = Math.min(Math.max(edge, start), viewportWidth - panel.width - edge);
  return { left: Math.round(left), top, width: null, maxHeight: Math.round(room) };
}

function placeByScript(panel: HTMLElement, trigger: HTMLElement) {
  const composer = trigger.closest<HTMLElement>(".composer-field");
  const boxRect = composer && window.matchMedia(PHONE).matches ? composer.getBoundingClientRect() : null;
  // Measure the panel at its placed width and full height, not the cap left by the last placement.
  panel.style.maxHeight = "";
  panel.style.width = boxRect ? `${Math.round(boxRect.width)}px` : "";
  // Layout size, not the box mid-way through the opening animation's scale.
  const place = scriptPlacement(
    trigger.getBoundingClientRect(),
    boxRect,
    { width: panel.offsetWidth, height: panel.offsetHeight },
    window.innerWidth,
    composer ? getComputedStyle(composer).direction === "rtl" : false,
  );
  panel.style.maxHeight = `${place.maxHeight}px`;
  panel.style.left = `${place.left}px`;
  panel.style.top = `${place.top}px`;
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
  /** Whether the panel was open when the current press on the trigger began. */
  const openAtPressRef = React.useRef<boolean | null>(null);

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
        // English, like the composer's other buttons: it stays left to right in a right-to-left message.
        dir="ltr"
        popoverTarget={panelId}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-label={`Thinking effort: ${label}`}
        title="Thinking effort for this chat"
        onBlur={closeOnLeave}
        style={{ "--effort-anchor": anchorName } as React.CSSProperties}
        // `openRef` follows the toggle events, which fire after a press-time light dismiss, so it
        // still says open here when the panel was open as the press began.
        onPointerDown={() => {
          openAtPressRef.current = openRef.current;
        }}
        // A press dragged off the trigger ends in no click: forget it, or it would decide a later
        // keyboard click. A tap's own `pointerleave` comes before its click: see `forgetsPressOnLeave`.
        onPointerLeave={(e) => {
          if (forgetsPressOnLeave(e.buttons)) openAtPressRef.current = null;
        }}
        onPointerUp={(e) => {
          if (liftedOff(e.currentTarget.getBoundingClientRect(), e.clientX, e.clientY)) openAtPressRef.current = null;
        }}
        onPointerCancel={() => {
          openAtPressRef.current = null;
        }}
        onClick={(e) => {
          const closes = clickCloses(openAtPressRef.current);
          openAtPressRef.current = null;
          if (!closes) return;
          e.preventDefault();
          close(false);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            openAtPressRef.current = null;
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
        dir="ltr"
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
        className="effort-panel animate-popover-enter open:grid w-[17.5rem] max-w-[calc(100vw-2rem)] gap-2.5 rounded-xl border border-border-strong bg-elevated px-4 pb-3.5 pt-3 text-start text-foreground shadow-dialog"
      >
        {/* The level shows once: on the slider and in its stop's name, not again in the heading. */}
        <label id={titleId} htmlFor={`${panelId}-slider`} className="text-sm font-semibold text-foreground">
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
            style={{ "--slider-fraction": index / last } as React.CSSProperties}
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

        {/* What the level does, under a rule, on one line at every level so the panel keeps its size. */}
        <p id={aboutId} className="effort-about m-0 truncate border-t border-border-strong pt-2.5 text-xs leading-snug text-muted-foreground">
          {EFFORT_ABOUT[effort]}
        </p>
      </div>
    </>
  );
}
