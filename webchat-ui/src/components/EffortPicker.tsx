import * as React from "react";
import { Check, ChevronDown } from "lucide-react";
import { DEFAULT_EFFORT, EFFORT_ABOUT, EFFORT_LABELS, EFFORT_LEVELS } from "@/lib/effort";
import { cn } from "@/lib/utils";
import type { EffortLevel } from "@/types";

/** Where a key moves the focus in the vertical menu of `count` items, wrapping at either end. */
export function stepChoice(index: number, key: string, count: number): number | null {
  if (key === "ArrowUp") return (index + count - 1) % count;
  if (key === "ArrowDown") return (index + 1) % count;
  if (key === "Home") return 0;
  if (key === "End") return count - 1;
  return null;
}

/** The level a choice changes the chat to, or null when it is the level already set. */
export function changedLevel(current: EffortLevel, picked: EffortLevel): EffortLevel | null {
  return picked === current ? null : picked;
}

/**
 * Whether focus leaving the trigger or a row (for `next`, or nowhere) closes the menu: it stays
 * open while focus moves between the trigger and the rows, and a click outside closes it anyway.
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

/** Focus a row and, in a menu short enough to scroll, bring it into view inside the menu only. */
function focusRow(row: HTMLElement | null | undefined) {
  if (!row) return;
  row.focus({ preventScroll: true });
  row.scrollIntoView({ block: "nearest", inline: "nearest" });
}

/** Anchor positioning, where the browser has it; elsewhere the menu is placed from script. */
const anchoredInCss = typeof CSS !== "undefined" && CSS.supports?.("position-area", "block-start");

/** Above the trigger, its end edge on the trigger's (left to right or right to left), inside the window. */
function placeByScript(menu: HTMLElement, trigger: HTMLElement) {
  const gap = 8;
  const edge = 16;
  const t = trigger.getBoundingClientRect();
  // Measure the menu at its full height, not the cap left by the last placement.
  menu.style.maxHeight = "";
  // Layout size, not the box mid-way through the opening animation's scale.
  const width = menu.offsetWidth;
  const height = menu.offsetHeight;
  const rtl = getComputedStyle(trigger).direction === "rtl";
  const start = rtl ? t.left : t.right - width;
  const left = Math.min(Math.max(edge, start), window.innerWidth - width - edge);
  // A short window: the menu takes the room above the trigger and scrolls within it.
  const room = Math.max(0, t.top - gap - edge);
  menu.style.maxHeight = `${Math.round(room)}px`;
  const top = t.top - gap - Math.min(height, room);
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
}

interface EffortPickerProps {
  effort: EffortLevel;
  onChange: (level: EffortLevel) => void;
  /** Show only the bars, for a crowded composer on a phone. */
  iconOnly?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/**
 * The composer's thinking-effort selector: a button that shows the level the next message
 * starts at, and a menu of the four levels anchored above it, one choice each.
 */
export function EffortPicker({ effort, onChange, iconOnly = false, onOpenChange }: EffortPickerProps) {
  const menuId = React.useId();
  const titleId = React.useId();
  const noteId = React.useId();
  const anchorName = `--effort-${menuId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const triggerRef = React.useRef<HTMLButtonElement | null>(null);
  const menuRef = React.useRef<HTMLDivElement | null>(null);
  const itemRefs = React.useRef<(HTMLButtonElement | null)[]>([]);
  /** Set when the keyboard opens the menu, so the chosen level takes the focus once it shows. */
  const enterRef = React.useRef(false);
  const [open, setOpen] = React.useState(false);
  const chosen = Math.max(0, EFFORT_LEVELS.indexOf(effort));
  const currentEffort = React.useRef(effort);
  currentEffort.current = effort;
  const openChangeRef = React.useRef(onOpenChange);
  openChangeRef.current = onOpenChange;
  const openRef = React.useRef(false);

  React.useEffect(() => {
    const menu = menuRef.current;
    if (!menu) return;
    const place = () => {
      if (triggerRef.current) placeByScript(menu, triggerRef.current);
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
        enterRef.current = false;
        return;
      }
      if (!anchoredInCss) place();
      if (enterRef.current) {
        enterRef.current = false;
        const index = Math.max(0, EFFORT_LEVELS.indexOf(currentEffort.current));
        focusRow(itemRefs.current[index]);
      }
    };
    menu.addEventListener("toggle", onToggle);
    return () => {
      menu.removeEventListener("toggle", onToggle);
      window.removeEventListener("resize", place);
      // Unmounted while open: the composer must not go on treating Escape as closing it.
      if (openRef.current) openChangeRef.current?.(false);
    };
  }, []);

  const close = (refocus: boolean) => {
    const menu = menuRef.current;
    if (menu?.matches(":popover-open")) menu.hidePopover();
    if (refocus) triggerRef.current?.focus({ preventScroll: true });
  };

  const choose = (level: EffortLevel) => {
    const next = changedLevel(effort, level);
    if (next) onChange(next);
    close(true);
  };

  /** Tab away from the trigger or a row closes the menu, so Escape in the composer stops a reply again. */
  const closeOnLeave = (e: React.FocusEvent) => {
    const parts: HTMLElement[] = [];
    if (menuRef.current) parts.push(menuRef.current);
    if (triggerRef.current) parts.push(triggerRef.current);
    if (openRef.current && blurCloses(e.relatedTarget as Node | null, parts)) close(false);
  };

  const label = EFFORT_LABELS[effort];

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        popoverTarget={menuId}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={menuId}
        aria-label={`Thinking effort: ${label}`}
        title="Thinking effort for this chat"
        onBlur={closeOnLeave}
        style={{ "--effort-anchor": anchorName } as React.CSSProperties}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            enterRef.current = !open;
            return;
          }
          if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
          e.preventDefault();
          const menu = menuRef.current;
          if (!menu) return;
          if (menu.matches(":popover-open")) {
            focusRow(itemRefs.current[chosen]);
          } else {
            enterRef.current = true;
            menu.showPopover();
          }
        }}
        className={cn(
          "effort-trigger composer-control hit-expand inline-flex h-9 shrink-0 items-center justify-center rounded-full border text-xs font-semibold motion-safe:active:scale-[0.96] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-9.5 sm:rounded-xl",
          iconOnly ? "w-9 sm:w-9.5" : "gap-1.5 ps-2.5 pe-2",
          open && "effort-trigger-open",
        )}
      >
        <EffortGlyph level={effort} />
        {/* Every name in one cell, only the current one shown: the button is as wide as the longest,
            so changing the level never resizes it. The button's own label names the level. */}
        <span aria-hidden="true" className={cn("grid text-start", iconOnly && "sr-only")}>
          {EFFORT_LEVELS.map((level) => (
            <span key={level} className={cn("[grid-area:1/1]", level !== effort && "invisible")}>
              {EFFORT_LABELS[level]}
            </span>
          ))}
        </span>
        {iconOnly ? null : (
          <ChevronDown
            aria-hidden="true"
            className={cn("size-3.5 shrink-0 opacity-60 motion-safe:transition-transform motion-safe:duration-150", open && "rotate-180")}
          />
        )}
      </button>

      <div
        ref={menuRef}
        id={menuId}
        popover="auto"
        style={{ "--effort-anchor": anchorName } as React.CSSProperties}
        onBlur={closeOnLeave}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            close(true);
            return;
          }
          if (e.key === "Tab") return;
          const at = itemRefs.current.findIndex((item) => item === document.activeElement);
          const next = stepChoice(at < 0 ? chosen : at, e.key, EFFORT_LEVELS.length);
          if (next === null) return;
          e.preventDefault();
          focusRow(itemRefs.current[next]);
        }}
        className="effort-menu animate-popover-enter w-[19rem] max-w-[calc(100vw-2rem)] rounded-xl border border-border-strong bg-elevated p-1.5 text-start text-foreground shadow-dialog"
      >
        <p id={titleId} className="m-0 px-2.5 pb-1 pt-1 text-xs font-semibold text-muted-foreground">
          Thinking effort
        </p>
        <div role="menu" aria-labelledby={titleId} aria-describedby={noteId} className="grid gap-0.5">
          {EFFORT_LEVELS.map((level, i) => {
            const checked = level === effort;
            return (
              <button
                key={level}
                ref={(el) => { itemRefs.current[i] = el; }}
                type="button"
                role="menuitemradio"
                aria-checked={checked}
                aria-labelledby={`${menuId}-${level}`}
                aria-describedby={`${menuId}-${level}-about`}
                tabIndex={-1}
                onClick={() => choose(level)}
                onPointerMove={(e) => {
                  // Pointing focuses the row, so the keyboard carries on from it; a pointer never draws the ring.
                  if (e.pointerType === "mouse" && document.activeElement !== e.currentTarget) {
                    e.currentTarget.focus({ preventScroll: true, focusVisible: false });
                  }
                }}
                className="effort-item grid w-full grid-cols-[1rem_minmax(0,1fr)_1rem] items-start gap-x-2.5 rounded-lg px-2.5 py-1.5 text-start"
              >
                <EffortGlyph level={level} className={cn("mt-px", checked ? "text-accent-text" : "text-muted-foreground")} />
                <span className="grid gap-0.5">
                  <span id={`${menuId}-${level}`} className={cn("text-sm leading-tight text-foreground", checked ? "font-semibold" : "font-medium")}>
                    {EFFORT_LABELS[level]}
                  </span>
                  <span id={`${menuId}-${level}-about`} className="effort-about text-xs leading-snug text-muted-foreground">
                    {EFFORT_ABOUT[level]}
                  </span>
                </span>
                {checked ? <Check aria-hidden="true" className="mt-px size-4 text-accent-text" /> : <span aria-hidden="true" />}
              </button>
            );
          })}
        </div>
        <p id={noteId} className="m-0 mt-1.5 border-t border-border px-2.5 pb-1 pt-2 text-xs text-muted-foreground">
          Kept with this chat. New chats start at {EFFORT_LABELS[DEFAULT_EFFORT]}.
        </p>
      </div>
    </>
  );
}
