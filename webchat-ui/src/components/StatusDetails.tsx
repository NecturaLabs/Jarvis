import * as React from "react";
import { ChevronDown, ChevronUp, CircleAlert, X } from "lucide-react";
import { numberFormat } from "@/lib/api";
import { contextFigure } from "@/lib/runWords";
import { amountWords, share, usageTone, type UsageWindow } from "@/lib/usage";
import { cn } from "@/lib/utils";
import type { ContextState, ServiceStatus } from "@/types";
import { Button } from "./ui/button";
import { AccountUsage } from "./UsageView";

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

function Details({ label, heading, title, trigger, children, above = false }: {
  label: string;
  heading: string;
  title: string;
  trigger: React.ReactNode;
  children: React.ReactNode;
  above?: boolean;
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
    const available = above ? box.top : innerHeight - box.bottom;
    el.style.maxHeight = Math.max(80, available - gap * 2) + "px";
    el.style.top = (above ? Math.max(gap, box.top - el.offsetHeight - gap) : box.bottom + gap) + "px";
  }, [above]);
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
        {above ? <ChevronUp aria-hidden="true" /> : <ChevronDown aria-hidden="true" />}
      </button>
      <div ref={panel} id={id} role="dialog" aria-label={heading} popover="auto" tabIndex={-1}
        className="detail-popover" onToggle={event => {
          const shown = event.currentTarget.matches(":popover-open");
          setOpen(shown);
          if (shown) { place(); event.currentTarget.focus({ preventScroll: true }); }
        }}
        onKeyDown={event => {
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); }
        }}
        onBlur={event => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)
            && event.relatedTarget !== anchor.current) event.currentTarget.hidePopover();
        }}>
        <div className="flex items-center justify-between gap-2">
          <strong className="text-sm font-semibold">{heading}</strong>
          <button type="button" aria-label={`Close ${heading}`} onClick={close}
            className="inline-grid size-8 place-items-center rounded-lg hover:bg-hover pointer-coarse:size-11">
            <X aria-hidden="true" className="size-4" />
          </button>
        </div>
        {children}
      </div>
    </>
  );
}

function Limit({ label, reading, bytes }: { label: string; reading: UsageWindow; bytes: boolean }) {
  const pct = Math.floor(share(reading) * 100);
  const tone = usageTone(reading);
  return (
    <div className="grid gap-1">
      <div className="flex flex-wrap items-baseline justify-between gap-x-2">
        <span>{label}</span>
        <span className={cn("tabular-nums", tone === "warning" && "text-warn", tone === "exhausted" && "text-error-text")}>
          {reading.limit !== null && <strong>{pct}% · </strong>}{amountWords(reading, bytes ? "bytes" : "tokens")}
        </span>
      </div>
      <div className="detail-track" aria-hidden="true">
        <div data-tone={tone} style={{width: pct + "%"}} />
      </div>
    </div>
  );
}

export function StatusDetails({ status }: { status: ServiceStatus | null }) {
  const account = React.useContext(AccountUsage);
  const usage = account?.data;
  const label = serviceLabel(status);
  const line = status?.line;
  const limits = usage ? [
    ["5 hours", usage.five_hours, false], ["Week", usage.week, false],
    ["Uploads · 1h", usage.upload, true], ["Downloads · 1h", usage.download, true],
  ] as const : [];
  const tones = limits.flatMap(([, reading]) => reading ? [usageTone(reading)] : []);
  const warning = usage?.paused ? "Account paused" : tones.includes("exhausted") ? "Limit reached"
    : tones.includes("warning") ? "Near limit" : "";
  const level = label === "Available" ? "ok" : label === "Offline" || label === "Unavailable" ? "error" : "warn";
  return (
    <Details heading="Jarvis status" title={warning || "Jarvis status"}
      label={["Jarvis status", label, warning].filter(Boolean).join(", ")}
      trigger={<>
        <span className="status-dot" data-level={level} />
        <span className="availability-label">{label}</span>
        {warning && <CircleAlert aria-hidden="true" className={warning === "Near limit" ? "text-warn" : "text-error-text"} />}
      </>}>
      <div className="flex items-center gap-2 text-sm" role="status">
        <span className="status-dot" data-level={level} />{label}
      </div>
      {line && <dl className="flex flex-wrap justify-between gap-3 border-t border-border pt-3 text-sm tabular-nums">
        <div className="flex items-baseline gap-2"><dt>Running</dt><dd>{line.running} of {line.slots}</dd></div>
        <div className="flex items-baseline gap-2"><dt>Waiting</dt><dd>{line.waiting}</dd></div>
      </dl>}
      {account && <div className="grid gap-3 border-t border-border pt-3 text-xs">
        <div className="flex flex-wrap justify-between gap-x-2">
          <strong className="text-sm">Your limits</strong>
          {warning && <span className={warning === "Near limit" ? "text-warn" : "text-error-text"}>{warning}</span>}
        </div>
        {account.error ? <p role="alert">{usage ? "Last known usage. Refresh failed." : "Usage unavailable."}</p>
          : !usage && <p role="status">Loading usage…</p>}
        {limits.map(([key, reading, bytes]) => reading && <Limit key={key} label={key} reading={reading} bytes={bytes} />)}
      </div>}
    </Details>
  );
}

export function ContextDisclosure({ state, busy, onNewChat, onCompact, compacting }: {
  state: ContextState; busy: boolean; onNewChat: () => void;
  onCompact: () => void; compacting?: boolean;
}) {
  const { pct, level } = contextFigure(state);
  const remaining = Math.max(0, state.window - state.used);
  return (
    <Details above label={`Context usage, ${state.estimated ? "estimated " : ""}${pct}%`}
      title="Inspect context window usage" heading="Context window"
      trigger={<>
        <span className={cn("context-ring", level === "high" && "text-error-text", level === "warn" && "text-warn")}
          style={{ "--usage": pct + "%" } as React.CSSProperties} />
        <span>Context {state.estimated ? "~" : ""}{pct}%</span>
      </>}>
      <div className="grid gap-2">
        <span className="text-sm">{state.estimated ? "Estimated " : ""}{pct}% full</span>
        <div className="detail-track" aria-hidden="true">
          <div data-tone={level === "high" ? "exhausted" : level === "warn" ? "warning" : "normal"} style={{width: pct + "%"}} />
        </div>
      </div>
      <dl className="grid gap-2 text-sm tabular-nums">
        {([["Used", state.used], ["Remaining", remaining], ["Capacity", state.window]] as const).map(([key, value]) => (
          <div className="flex flex-wrap justify-between gap-x-2" key={key}>
            <dt className="text-muted-foreground">{key}</dt><dd>{numberFormat.format(value)} tokens</dd>
          </div>
        ))}
        {state.turns > 0 && <div className="flex justify-between"><dt className="text-muted-foreground">Exchanges</dt><dd>{state.turns}</dd></div>}
      </dl>
      <div className="grid gap-3 border-t border-border pt-3">
        <p className="text-xs text-muted-foreground">Jarvis summarizes older messages as the chat fills up.</p>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" className="grow font-medium text-foreground" disabled={compacting}
            onClick={(event) => {
              event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover();
              onCompact();
            }}>
            {compacting ? "Compacting…" : busy ? "Interrupt and compact" : "Compact"}
          </Button>
          <Button variant="outline" className="grow font-medium text-foreground" disabled={busy || compacting} onClick={onNewChat}>New chat</Button>
        </div>
      </div>
    </Details>
  );
}
