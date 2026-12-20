import * as React from "react";
import { Check, ChevronDown, Copy, ShieldCheck, UserRound } from "lucide-react";
import { Button } from "@/components/ui/button";
import { approvalsOf, PROVIDER_NAME, type AccessApproval } from "@/lib/access";
import { seenWords } from "@/lib/devices";
import { useWorkspaceTime } from "@/lib/sentTime";
import type { AccessEntry } from "@/types";

const dateOnly = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });

function ApprovalId({ approval, name }: { approval: AccessApproval; name: string }) {
  const [result, setResult] = React.useState<"copied" | "blocked" | null>(null);
  const value = React.useRef<HTMLInputElement>(null);
  const provider = PROVIDER_NAME[approval.provider];
  const label = approval.provider === "google" ? "Google email hash" : "Discord ID";
  React.useEffect(() => {
    if (result === "blocked") {
      value.current?.focus();
      value.current?.select();
      return;
    }
    if (result !== "copied") return;
    const timer = window.setTimeout(() => setResult(null), 1800);
    return () => window.clearTimeout(timer);
  }, [result]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(approval.id);
      setResult("copied");
    } catch {
      setResult("blocked");
    }
  };
  return (
    <div className="approval-id min-w-0">
      <span className="text-xs text-muted-foreground">{label}</span>
      <div className="flex min-w-0 items-center gap-1">
        <code title={approval.id} className="min-w-0 select-all text-xs tabular-nums wrap-anywhere">
          {approval.provider === "google" && approval.id.length > 22
            ? `${approval.id.slice(0, 10)}…${approval.id.slice(-6)}` : approval.id}
        </code>
        <button type="button" aria-label={`Copy ${provider} ID for ${name}`} title="Copy full ID" onClick={copy}
          className="grid size-9 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-active hover:text-foreground pointer-coarse:size-11">
          {result === "copied" ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
        </button>
      </div>
      <div className={result === "blocked" ? "col-span-full grid min-w-0 gap-1" : "sr-only"}>
        {result === "blocked" && <input ref={value} readOnly value={approval.id} aria-label={label}
          className="jarvis-field min-h-10 w-full min-w-0 rounded-lg border px-2.5 font-mono text-sm text-foreground"
          onFocus={event => event.target.select()} />}
        <span role="status" className="text-xs text-muted-foreground">
          {result === "copied" ? "Copied" : result === "blocked" ? "Clipboard unavailable. Copy the selected ID." : ""}
        </span>
      </div>
    </div>
  );
}

function Stamp({ at, now, short, empty = "—" }: {
  at: number | null; now?: number; short?: boolean; empty?: string;
}) {
  const formatter = useWorkspaceTime();
  if (!at) return <>{empty}</>;
  const date = new Date(at * 1000);
  const exact = formatter.format(date);
  return <time dateTime={date.toISOString()} title={exact}>{now !== undefined ? seenWords(at, now)
    : short ? dateOnly.format(date) : exact}</time>;
}

export function AccessRow({ entry, recentLabels, now, busy, onRemove }: {
  entry: AccessEntry;
  recentLabels: Record<string, string>;
  now: number;
  busy: boolean;
  onRemove: (entry: AccessEntry, name: string) => Promise<boolean>;
}) {
  const id = React.useId();
  const toggle = React.useRef<HTMLButtonElement>(null);
  const remove = React.useRef<HTMLButtonElement>(null);
  const [expanded, setExpanded] = React.useState(false);
  const [confirming, setConfirming] = React.useState(false);
  const [failedAvatar, setFailedAvatar] = React.useState(false);
  const approvals = approvalsOf(entry);
  const remembered = approvals.map(a => recentLabels[a.id]).find(Boolean);
  const account = entry.label || remembered;
  const name = account || `${PROVIDER_NAME[entry.provider]} ${entry.active ? "account" : "invite"} · …${entry.id.slice(-4)}`;
  const methods = entry.linked_providers?.length ? entry.linked_providers : approvals.map(a => a.provider);
  const dates: [string, number | null][] = [["Invited", entry.invited_at]];
  if (entry.active) {
    dates.push(["Joined", entry.joined_at], ["Last seen", entry.last_seen_at]);
    if (entry.last_activity_at) dates.push([entry.last_activity || "Last activity", entry.last_activity_at]);
  }
  const access = entry.owner ? "Owner" : entry.active ? "Active" : "Pending";
  const collapse = () => {
    setConfirming(false);
    setExpanded(false);
    toggle.current?.focus({ preventScroll: true });
  };
  const cancel = () => {
    setConfirming(false);
    remove.current?.focus({ preventScroll: true });
  };
  return (
    <li className="min-w-0 border-b border-border" onKeyDown={event => {
      if (event.key !== "Escape" || !expanded) return;
      event.stopPropagation();
      if (confirming) cancel();
      else collapse();
    }}>
      <button type="button" className="person-grid person-summary w-full text-start"
        ref={toggle} aria-expanded={expanded} aria-controls={expanded ? id : undefined}
        onClick={() => expanded ? collapse() : setExpanded(true)}>
        <span className="flex min-w-0 items-center gap-3">
          <span aria-hidden="true" className="grid size-9 shrink-0 place-items-center overflow-hidden rounded-full bg-active text-sm font-medium">
            {entry.avatar && !failedAvatar
              ? <img src={entry.avatar} width={36} height={36} alt="" loading="lazy" referrerPolicy="no-referrer"
                  className="size-full object-cover" onError={() => setFailedAvatar(true)} />
              : account ? Array.from(account)[0]?.toUpperCase() : <UserRound className="size-4" />}
          </span>
          <span className="grid min-w-0 gap-0.5">
            <span dir="auto" title={name} className={expanded ? "font-semibold wrap-anywhere" : "truncate font-semibold"}>{name}</span>
            <span className="text-xs text-muted-foreground">
              {methods.map(method => PROVIDER_NAME[method]).join(" · ")}
            </span>
          </span>
        </span>
        <span className="person-access flex items-center gap-1.5 text-sm">
          {entry.owner ? <ShieldCheck className="size-4" aria-hidden="true" />
            : <span className={entry.active ? "size-2 rounded-full bg-ok" : "size-2 rounded-full bg-warn"} aria-hidden="true" />}
          {access}
        </span>
        <span className="person-activity min-w-0">
          {entry.active ? <>
            <span className="block truncate">{entry.last_activity || "Signed in"}</span>
            <span className="block text-xs text-muted-foreground">
              <Stamp at={entry.last_activity_at ?? entry.last_seen_at} now={now} empty="Time unavailable" />
            </span>
          </> : <span className="text-muted-foreground">Awaiting sign-in</span>}
        </span>
        <span className="person-invited text-muted-foreground"><Stamp at={entry.invited_at} short /></span>
        <ChevronDown className="size-4 justify-self-end text-muted-foreground" aria-hidden="true" />
      </button>
      {expanded && (
        <div id={id} className="person-details" data-pending={!entry.active || undefined}>
          <dl className="person-dates text-sm tabular-nums">
            {dates.map(([label, date], index) => (
              <div key={index} className="min-w-0">
                <dt className="text-xs text-muted-foreground wrap-anywhere">{label}</dt>
                <dd><Stamp at={date} empty="Unknown" /></dd>
              </div>
            ))}
          </dl>
          <div className="person-ids">
            {approvals.map(a => <ApprovalId key={a.provider + a.id} approval={a} name={name} />)}
          </div>
          {!entry.owner && <div className="person-review flex flex-wrap items-center justify-end gap-2" data-confirming={confirming || undefined}>
            {confirming && <p role="alert" className="min-w-0 flex-1 basis-72 text-sm wrap-anywhere">
              Revoke access for <strong>{name}</strong>? This removes {approvals.length > 1 ? "all linked approvals" : "the approval"}
              {entry.active ? " and ends all sessions." : "."}
            </p>}
            <Button type="button" ref={remove} variant={confirming ? "destructive" : "ghost"}
              className="min-h-9 px-2.5 pointer-coarse:min-h-11" disabled={busy}
              onClick={() => {
                if (confirming) void onRemove(entry, name).then(ok => { if (ok) setConfirming(false); });
                else setConfirming(true);
              }}>
              {confirming ? "Confirm revoke" : "Revoke access"}
            </Button>
            {confirming && <Button type="button" autoFocus variant="outline" onClick={cancel} disabled={busy}
              className="min-h-10 pointer-coarse:min-h-11">Cancel</Button>}
          </div>}
        </div>
      )}
    </li>
  );
}
