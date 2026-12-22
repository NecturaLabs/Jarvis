import * as React from "react";
import { ChevronUp } from "lucide-react";
import { numberFormat } from "@/lib/api";
import { isOffline, MAINTENANCE, OFFLINE } from "@/lib/connection";
import { contextShare } from "@/lib/runWords";
import type { ContextState, ServiceStatus } from "@/types";
import { Button } from "./ui/button";

export function serviceLabel(status: ServiceStatus | null) {
  if (!status) return "Offline";
  const { model, line } = status;
  if (!model || !line) return "Checking";
  if (model.state === "loading") return "Starting";
  if (!model.reachable || model.state === "failed" || model.state === "unloaded") return "Unavailable";
  if (line.waiting > 0) return "Queueing";
  if (line.running >= line.slots) return "At capacity";
  return "Available";
}

/** The service's state for someone about to sign in, and for `/status`. */
export function deriveStatus(s: ServiceStatus | null): {
  state: "up" | "partial" | "down" | "unknown";
  label: string;
  detail: string;
} {
  if (!s && isOffline()) return { state: "down", label: "Offline", detail: OFFLINE };
  if (!s || s.maintenance) return { state: s ? "partial" : "down", label: "Under maintenance", detail: MAINTENANCE };
  if (s.model && s.line) {
    const label = serviceLabel(s);
    if (label === "Starting") return { state: "partial", label, detail: "Jarvis is loading its model." };
    if (label === "Unavailable") {
      return { state: "partial", label, detail: "Jarvis can’t answer right now." };
    }
    const { running, slots, waiting } = s.line;
    return {
      state: "up", label,
      detail: `Answering ${running} of ${slots} requests at once. ${waiting} waiting.`,
    };
  }
  return { state: "unknown", label: "Checking…", detail: "Checking Jarvis…" };
}

function Details({ label, heading, title, trigger, children }: {
  label: string;
  heading: string;
  title: string;
  trigger: React.ReactNode;
  children: React.ReactNode;
}) {
  const id = React.useId();
  const panel = React.useRef<HTMLDivElement>(null);
  const anchor = React.useRef<HTMLButtonElement>(null);
  const [open, setOpen] = React.useState(false);
  const close = () => {
    panel.current?.hidePopover();
    anchor.current?.focus({ preventScroll: true });
  };
  const place = React.useCallback(() => {
    const button = anchor.current;
    const el = panel.current;
    if (!button || !el || !el.matches(":popover-open")) return;
    const box = button.getBoundingClientRect();
    if (!box.width) { el.hidePopover(); return; }
    const gap = 8;
    el.style.left = Math.max(gap, Math.min(box.right, innerWidth - gap) - el.offsetWidth) + "px";
    const available = box.top;
    el.style.maxHeight = Math.max(80, available - gap * 2) + "px";
    el.style.top = Math.max(gap, box.top - el.offsetHeight - gap) + "px";
    el.dataset.placed = "";
  }, []);
  React.useLayoutEffect(() => {
    if (!open) return;
    place();
    const observer = new ResizeObserver(place);
    if (panel.current) observer.observe(panel.current);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open, place]);
  return (
    <>
      <button type="button" ref={anchor} popoverTarget={id} aria-controls={id} aria-expanded={open}
        aria-haspopup="dialog" aria-label={label} title={title} className="detail-trigger">
        {trigger}
        <ChevronUp aria-hidden="true" />
      </button>
      <div ref={panel} id={id} role="dialog" aria-label={heading} popover="auto" tabIndex={-1}
        className="detail-popover" onToggle={event => {
          const shown = event.currentTarget.matches(":popover-open");
          setOpen(shown);
          if (shown) { place(); event.currentTarget.focus({ preventScroll: true }); }
          else delete event.currentTarget.dataset.placed;
        }}
        onKeyDown={event => {
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); }
        }}
        onBlur={event => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)
            && event.relatedTarget !== anchor.current) event.currentTarget.hidePopover();
        }}>
        {children}
      </div>
    </>
  );
}

export function ContextDisclosure({ state, busy, onNewChat, onCompact, compacting }: {
  state: ContextState; busy: boolean; onNewChat: () => void;
  onCompact: () => void; compacting?: boolean;
}) {
  const pct = contextShare(state);
  const remaining = Math.max(0, state.window - state.used);
  return (
    <Details label={`Context usage, ${state.estimated ? "estimated " : ""}${pct}%`}
      title="Context window" heading="Context window"
      trigger={<>
        <span className="context-ring" style={{ "--share": pct + "%" } as React.CSSProperties} />
        <span>Context {state.estimated ? "~" : ""}{pct}%</span>
      </>}>
      <div className="grid gap-2.5 px-4 pt-3.5 pb-4">
        <div className="flex items-baseline justify-between gap-3 text-sm">
          <strong className="font-semibold">Context window</strong>
          <span className="tabular-nums text-muted-foreground">{state.estimated ? "Estimated " : ""}{pct}% full</span>
        </div>
        <div className="usage-track" aria-hidden="true"><span style={{ width: pct + "%" }} /></div>
        <dl className="grid gap-1 text-[0.8125rem] leading-5 tabular-nums">
          {([["Used", state.used], ["Remaining", remaining]] as const).map(([key, value]) => (
            <div className="flex justify-between gap-4" key={key}>
              <dt className="text-muted-foreground">{key}</dt><dd>{numberFormat.format(value)} tokens</dd>
            </div>
          ))}
        </dl>
        <p className="setting-about">When it is nearly full, Jarvis sums up the older messages.</p>
      </div>
      <div className="border-t border-border p-2">
        <div className="context-actions grid grid-cols-2 gap-2">
          <Button variant="secondary" size="sm" className="min-h-9 font-medium" disabled={compacting}
            onClick={(event) => {
              event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover();
              onCompact();
            }}>
            {compacting ? "Compacting…" : busy ? "Interrupt and compact" : "Compact"}
          </Button>
          <Button variant="secondary" size="sm" className="min-h-9 font-medium" disabled={busy || compacting} onClick={onNewChat}>New chat</Button>
        </div>
      </div>
    </Details>
  );
}
