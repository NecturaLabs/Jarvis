import * as React from "react";
import { ArrowLeft, Check, Clock, Copy, Ellipsis, ListFilter, UserMinus, X } from "lucide-react";
import { RowMenu } from "@/components/RowMenu";
import { Button } from "@/components/ui/button";
import { approvalsOf, PROVIDER_NAME, type AccessApproval } from "@/lib/access";
import { seenWords } from "@/lib/devices";
import { useWorkspaceTime } from "@/lib/sentTime";
import type { AccessEntry } from "@/types";

type Close = () => void;
export type PeopleFilter = "all" | "active" | "pending";

export function DirectoryOptions({ filter, onFilter, busy, onEmail }: {
  filter: PeopleFilter; onFilter: (value: PeopleFilter) => void;
  busy: boolean; onEmail?: () => void;
}) {
  return (
    <RowMenu label="List options" icon={<ListFilter aria-hidden="true" />}>
      {close => <>
        {([["all", "Everyone"], ["active", "Members"], ["pending", "Pending invites"]] as const).map(([key, label]) =>
          <button className="people-action" key={key} type="button" aria-pressed={filter === key}
            onClick={() => { onFilter(key); close(); }}>
            {label}{filter === key && <Check aria-hidden="true" className="ms-auto" />}
          </button>)}
        {onEmail && <hr />}
        {onEmail && <button type="button" className="people-action" disabled={busy} onClick={() => { close(); onEmail(); }}>
          <UserMinus aria-hidden="true" />Revoke by email
        </button>}
      </>}
    </RowMenu>
  );
}

function CopyId({ approval }: { approval: AccessApproval }) {
  const [result, setResult] = React.useState<"copied" | "blocked" | null>(null);
  const label = PROVIDER_NAME[approval.provider] + " ID";
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(approval.id);
      setResult("copied");
    } catch {
      setResult("blocked");
    }
  };
  return (
    <>
      <button type="button" className="people-action" aria-label={`Copy ${label}`} onClick={copy}>
        {result === "copied" ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
        <span>{result === "copied" ? label + " copied" : "Copy " + label}</span>
      </button>
      <span className="sr-only" role="status">{result === "copied" ? label + " copied" : ""}</span>
      {result === "blocked" && <label className="grid min-w-0 gap-1 px-2 py-1 text-xs">
        <span role="alert">Clipboard unavailable. Copy the selected ID.</span>
        <input autoFocus readOnly value={approval.id} aria-label={label} onFocus={event => event.target.select()}
          className="jarvis-field min-h-10 w-full min-w-0 rounded-lg border px-2 font-mono text-sm pointer-coarse:min-h-11" />
      </label>}
    </>
  );
}

function Activity({ entry, name, back }: { entry: AccessEntry; name: string; back: Close }) {
  const formatter = useWorkspaceTime();
  const dates: [string, number | null][] = [["Invited", entry.invited_at]];
  if (entry.active) dates.push(["Joined", entry.joined_at], ["Last seen", entry.last_seen_at],
    [entry.last_activity || "Last activity", entry.last_activity_at]);
  return (
    <>
      <button className="people-action" autoFocus type="button" onClick={back} aria-label="Back to actions">
        <ArrowLeft aria-hidden="true" /><strong dir="auto" className="min-w-0 wrap-anywhere">{name}</strong>
      </button>
      <dl className="grid gap-2 px-2.5 py-2 text-sm tabular-nums">
        {dates.map(([label, at], index) => at ? (
          <div key={index} className="flex flex-wrap items-center justify-between gap-x-3">
            <dt className="text-muted-foreground">{label}</dt>
            <dd><time dateTime={new Date(at * 1000).toISOString()}>{formatter.format(at * 1000)}</time></dd>
          </div>
        ) : null)}
        {!dates.some(([, at]) => at) && <div><dt>Activity</dt><dd>No dates recorded.</dd></div>}
      </dl>
    </>
  );
}

interface RowProps {
  entry: AccessEntry;
  busy: boolean;
  onRemove: (entry: AccessEntry, name: string) => Promise<boolean>;
}

function PersonActions({ entry, name, onRemove, busy, close }: RowProps & { name: string; close: Close }) {
  const [mode, setMode] = React.useState<"actions" | "activity" | "review">("actions");
  const activityButton = React.useRef<HTMLButtonElement>(null);
  const approvals = approvalsOf(entry);
  if (mode === "activity") return <Activity entry={entry} name={name} back={() => {
    setMode("actions");
    requestAnimationFrame(() => activityButton.current?.focus());
  }} />;
  if (mode === "review") return (
    <div className="grid gap-3 p-2 text-sm">
      <p className="wrap-anywhere">Revoke access for <strong>{name}</strong>?</p>
      {entry.active && <p className="text-muted-foreground">{approvals.length > 1
        ? "This removes all their sign-ins and signs them out everywhere." : "This signs them out everywhere."}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <Button autoFocus variant="outline" disabled={busy} onClick={close}>Cancel</Button>
        <Button variant="destructive" disabled={busy} onClick={() => {
          close();
          void onRemove(entry, name);
        }}>Revoke access</Button>
      </div>
    </div>
  );
  return (
    <>
      <button type="button" className="people-action" ref={activityButton} onClick={() => setMode("activity")}>
        <Clock aria-hidden="true" />{entry.active ? "View activity" : "Invitation details"}
      </button>
      {approvals.map(a => <CopyId key={a.provider + a.id} approval={a} />)}
      {!entry.owner && <>
        <hr />
        <button type="button" className="people-action text-error-text" disabled={busy}
          onClick={() => setMode("review")}><UserMinus aria-hidden="true" />Revoke access</button>
      </>}
      <button type="button" className="sr-only focus:not-sr-only" onClick={close}>
        <X className="size-4" aria-hidden="true" />Close actions
      </button>
    </>
  );
}

export function AccessRow({ entry, recentLabels, now, busy, onRemove }: RowProps & {
  recentLabels: Record<string, string>; now: number;
}) {
  const [failedAvatar, setFailedAvatar] = React.useState(false);
  const formatter = useWorkspaceTime();
  const approvals = approvalsOf(entry);
  const remembered = approvals.map(a => recentLabels[a.id]).find(Boolean);
  const account = entry.label || remembered;
  const name = account || `${PROVIDER_NAME[entry.provider]} ${entry.active ? "account" : "invite"} · …${entry.id.slice(-4)}`;
  const methods = entry.linked_providers?.length ? entry.linked_providers : approvals.map(a => a.provider);
  const at = entry.active ? entry.last_seen_at : entry.invited_at;
  return (
    <li className="directory-row">
      <span className="person-avatar" aria-hidden="true">
        {entry.avatar && !failedAvatar ? <img src={entry.avatar} width={32} height={32} alt="" loading="lazy"
          referrerPolicy="no-referrer" onError={() => setFailedAvatar(true)} /> : Array.from(name)[0]?.toUpperCase()}
      </span>
      <div className="person-identity">
        <div className="flex min-w-0 items-baseline gap-2">
          <strong dir="auto" title={name} className="truncate font-medium">{name}</strong>
          {entry.owner && <span className="text-xs text-muted-foreground">Owner</span>}
        </div>
        {account && <span className="person-method">{methods.map(m => PROVIDER_NAME[m]).join(" · ")}</span>}
      </div>
      {at ? <time title={formatter.format(at * 1000)} dateTime={new Date(at * 1000).toISOString()}>
        {entry.active ? seenWords(at, now) : new Date(at * 1000).toLocaleDateString(undefined, { month:"short", day:"numeric" })}
      </time> : <span />}
      <RowMenu label={`Actions for ${name}`} icon={<Ellipsis aria-hidden="true" />}>
        {close => <PersonActions entry={entry} name={name} busy={busy} onRemove={onRemove} close={close} />}
      </RowMenu>
    </li>
  );
}
