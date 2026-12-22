import * as React from "react";
import { Button } from "@/components/ui/button";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { ArrowDown, ArrowUp, Ellipsis, Pause, Play, RotateCcw } from "lucide-react";
import { RowMenu } from "@/components/RowMenu";
import { PersonAvatar } from "@/components/ui/person-avatar";
import { keepUnits } from "@/lib/utils";
import { ActionsSkeleton, SettingsRowsSkeleton, UsageSkeleton } from "@/components/ui/skeleton";
import { TimeFormatContext } from "@/lib/sentTime";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { useRefreshable, useVisibleClock, useReloadOnReturn } from "@/lib/refreshable";
import { call } from "@/lib/api";
import { keepShape } from "@/lib/shape";
import { seenWords } from "@/lib/devices";
import {
  type AccountRow,
  type Change,
  type Usage,
  type UsageWindow,
  TIERS,
  amountWords,
  byteWords,
  resetWords,
  share,
  tokenWords,
  waitWords,
} from "@/lib/usage";

async function request<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await call(
    path,
    body === undefined
      ? { signal }
      : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  if (!response.ok) {
    const data = (await response.json().catch(() => ({}))) as { error?: string };
    throw new Error(data.error || "Jarvis couldn’t complete the request. Try again.");
  }
  return (await response.json()) as T;
}

function Bar({
  label,
  window,
  unit,
  now,
}: {
  label: string;
  window: UsageWindow;
  unit: "tokens" | "bytes";
  now: number;
}) {
  const full = share(window);
  const clock = React.useContext(TimeFormatContext);
  const reset = window.limit === null ? "" : resetWords(window.resets, now, undefined, clock);
  const spent = window.limit !== null && window.used >= window.limit;
  return (
    <div className="usage-bar">
      <span className="setting-name">{label}</span>
      <span className="tabular-nums">{window.limit === null ? "No limit" : `${Math.floor(full * 100)}% used`}</span>
      <div className="usage-track" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100}
        aria-valuenow={Math.floor(full * 100)}>
        <span style={{ width: `${full * 100}%` }} />
      </div>
      <p className="setting-about">
        {spent ? <strong className="font-semibold text-error-text">Limit reached. </strong> : null}
        {keepUnits([amountWords(window, unit).replace(", no limit", ""), reset].filter(Boolean).join(" · "))}
      </p>
    </div>
  );
}

/** The bars of one account: the five hours, the week, and the hour's transfers when counted. */
export function UsageBars({ usage, now }: { usage: Usage; now: number }) {
  return (
    <div className="usage-bars">
      {usage.paused ? (
        <p role="status" className="text-sm font-medium text-warn">
          Paused by the owner.
        </p>
      ) : null}
      <Bar label="Current 5 hours" window={usage.five_hours} unit="tokens" now={now} />
      <Bar label="This week" window={usage.week} unit="tokens" now={now} />
      {usage.upload ? <Bar label="Uploads this hour" window={usage.upload} unit="bytes" now={now} /> : null}
      {usage.download ? (
        <Bar label="Downloads this hour" window={usage.download} unit="bytes" now={now} />
      ) : null}
    </div>
  );
}

type Limits = Pick<ReturnType<typeof useRefreshable<Usage>>, "data" | "loading" | "updatedAt" | "error" | "reload">;
export const AccountUsage = React.createContext<Limits | null>(null);

/** The owner's page of every account. A tester's own limits are in Settings. */
export function UsageView({ actionHost }: { actionHost?: HTMLElement | null }) {
  return (
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="page-column pb-10">
        <AccountsSection actionHost={actionHost} />
      </div>
    </div>
  );
}

type Slot = { actionHost?: HTMLElement | null };

/** The signed-in account's own limits, kept fresh by the page's status poll. */
export function PersonalUsage() {
  const limits = React.useContext(AccountUsage);
  const now = useVisibleClock();
  if (!limits) return null;
  return (
    <div className="grid gap-4">
      {limits.error && !limits.loading ? <LoadError text={limits.error} retrying={limits.loading} onRetry={() => void limits.reload()} /> : null}
      {limits.data ? <UsageBars usage={limits.data} now={now} />
        : limits.error ? null : <SettingsRowsSkeleton label="Loading your usage" count={2} />}
      <p className="setting-about">The web chat and your computers share these limits.</p>
    </div>
  );
}

/** Said above the message box before a message is refused: the limit reached, when it resets and where to read the rest. */
export function LimitNotice({ onOpen }: { onOpen: () => void }) {
  const usage = React.useContext(AccountUsage)?.data;
  const clock = React.useContext(TimeFormatContext);
  const now = useVisibleClock();
  if (!usage) return null;
  const spent = (window: UsageWindow) => window.limit !== null && window.used >= window.limit;
  const [name, window] = spent(usage.week) ? ["weekly", usage.week] as const : ["5-hour", usage.five_hours] as const;
  if (!usage.paused && !spent(window)) return null;
  const text = usage.paused ? "The owner paused your access."
    : [`You’ve reached your ${name} limit.`, resetWords(window.resets, now, undefined, clock)].filter(Boolean).join(" ") + ".";
  return (
    <div role="status" className="notice-line mb-2 flex min-h-9 flex-wrap items-center gap-x-3 gap-y-1 rounded-xl fill border border-transparent bg-subtle py-1.5 pe-2 ps-3 text-xs text-foreground">
      <p className="min-w-0 flex-1 basis-40">{keepUnits(text)}</p>
      <Button type="button" variant="ghost" size="sm" onClick={onOpen}>See your limits</Button>
    </div>
  );
}

type Accounts = { accounts: AccountRow[]; changes: Change[] };

type AccountAction = (path: string, body: Record<string, unknown>) => Promise<void>;

const WINDOWS = [["all", "Everything"], ["five", "Current 5 hours"], ["week", "This week"], ["upload", "Uploads this hour"], ["download", "Downloads this hour"]] as const;

function ResetDialog({ row, busy, act, onClose }: { row: AccountRow | null; busy: boolean; act: AccountAction; onClose: (done: boolean) => void }) {
  const [window, setWindow] = React.useState("all");
  const [error, setError] = React.useState("");
  const reset = async () => {
    setError("");
    try {
      if (row === null) await act("/api/accounts/reset-all", { window, confirm: true });
      else await act("/api/accounts/reset", { profile: row.profile, window });
      onClose(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t reset usage. Try again.");
    }
  };
  return (
    <WorkspaceActionDialog title={`Reset usage for ${row === null ? "everyone" : row.label}?`} destructive busy={busy} error={error}
      description="Clears what you choose, for the web chat and computers. Tiers and pauses stay."
      confirmLabel={row === null ? "Reset for everyone" : "Reset usage"}
      onCancel={() => onClose(false)} onConfirm={() => void reset()}>
      <label className="grid gap-1.5 pt-1 text-sm font-medium">
        What to reset
        <select value={window} onChange={(event) => setWindow(event.target.value)} disabled={busy} className="setting-select w-full font-normal">
          {WINDOWS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
    </WorkspaceActionDialog>
  );
}

/** One limit in a person's row: how much is used, and when it starts again. No limit has no bar to fill. */
function Reading({ label, area, window, now }: { label: string; area: string; window: UsageWindow; now: number }) {
  const clock = React.useContext(TimeFormatContext);
  const percent = Math.floor(share(window) * 100);
  const limited = window.limit !== null;
  const spent = limited && window.used >= window.limit!;
  const wait = window.resets !== null && window.resets > now ? waitWords(window.resets - now) : "";
  return (
    <div className="usage-reading" data-area={area}>
      <span className="usage-label">{label}</span>
      <p className="usage-amount">
        <span className={spent ? "font-semibold text-error-text" : undefined}>{spent ? "Limit reached" : limited ? `${tokenWords(window.used)} of ${tokenWords(window.limit!)}` : tokenWords(window.used)}</span>
        <span className="text-muted-foreground">{limited ? `${percent}%` : "No limit"}</span>
      </p>
      {limited ? <>
        <div className="usage-track" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent}
          aria-valuetext={amountWords(window, "tokens")}>
          <span style={{ width: `${percent}%` }} />
        </div>
        <p className="usage-meta" title={wait ? resetWords(window.resets, now, undefined, clock) : undefined}>
          {wait && window.used ? `Resets in ${wait}` : "Not used yet"}
        </p>
      </> : null}
    </div>
  );
}

function AccountItem({ row, busy, act, now }: { row: AccountRow; busy: boolean; act: AccountAction; now: number }) {
  const { profile, label, usage } = row;
  const [asking, setAsking] = React.useState<"" | "reset" | "pause">("");
  const [error, setError] = React.useState("");
  const [saved, setSaved] = React.useState(false);
  React.useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(false), 3500);
    return () => clearTimeout(timer);
  }, [saved]);
  const apply = async (path: string, body: Record<string, unknown>) => {
    setError("");
    try {
      await act(path, { profile, ...body });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t change that account.");
    }
  };
  return (
    <li className="usage-row">
      <div className="usage-person">
        <PersonAvatar name={label} src={row.avatar} className="size-8 rounded-full" />
        <div className="min-w-0">
          <h2 dir="auto" title={label} className="truncate text-left text-sm font-medium leading-5">{label}</h2>
          <p className="usage-meta">
            {usage.paused ? <strong className="font-semibold text-warn">Paused</strong>
              : saved ? <span role="status" className="text-ok">Usage reset</span>
                : keepUnits([row.owner ? "You" : "", row.last_active ? `Active ${seenWords(row.last_active, now)}` : "Not active yet"].filter(Boolean).join(" · "))}
          </p>
        </div>
      </div>
      <Reading label="Current 5 hours" area="five" window={usage.five_hours} now={now} />
      <Reading label="This week" area="week" window={usage.week} now={now} />
      <div className="usage-reading" data-area="moved">
        <span className="usage-label">Files this hour</span>
        <p className="usage-moved">
          <span title={usage.upload ? `Uploaded ${amountWords(usage.upload, "bytes")}` : undefined}><ArrowUp aria-hidden="true" /><span className="sr-only">Uploaded </span>{byteWords(usage.upload?.used ?? 0)}</span>
          <span title={usage.download ? `Downloaded ${amountWords(usage.download, "bytes")}` : undefined}><ArrowDown aria-hidden="true" /><span className="sr-only">Downloaded </span>{byteWords(usage.download?.used ?? 0)}</span>
        </p>
      </div>
      <div data-area="tier">
        <select aria-label={`Tier for ${label}`} value={usage.tier} disabled={busy} className="setting-select"
          onChange={(event) => void apply("/api/accounts/tier", { tier: event.target.value })}>
          {TIERS.map((tier) => <option key={tier} value={tier}>{tier}</option>)}
        </select>
      </div>
      <div data-area="menu">
        <RowMenu label={`Actions for ${label}`} icon={<Ellipsis aria-hidden="true" />}>
          {(close) => <>
            <button type="button" className="people-action" disabled={busy} onClick={() => { close(); setAsking("reset"); }}>
              <RotateCcw aria-hidden="true" />Reset usage
            </button>
            {row.owner ? null : usage.paused ? (
              <button type="button" className="people-action" disabled={busy} onClick={() => { close(); void apply("/api/accounts/pause", { paused: false }); }}>
                <Play aria-hidden="true" />Resume access
              </button>
            ) : (
              <button type="button" className="people-action text-error-text" disabled={busy} onClick={() => { close(); setAsking("pause"); }}>
                <Pause aria-hidden="true" />Pause access
              </button>
            )}
          </>}
        </RowMenu>
      </div>
      {error ? <p role="alert" className="col-span-full text-sm text-error-text wrap-anywhere">{error}</p> : null}
      {asking === "reset" ? <ResetDialog row={row} busy={busy} act={act} onClose={(done) => { setAsking(""); setSaved(done); }} /> : null}
      {asking === "pause" ? (
        <WorkspaceActionDialog title={`Pause access for ${label}?`} confirmLabel="Pause access" destructive
          description="They lose access to Jarvis on the web and on all their computers until you resume it."
          onCancel={() => setAsking("")} onConfirm={() => { setAsking(""); void apply("/api/accounts/pause", { paused: true }); }} />
      ) : null}
    </li>
  );
}

function loadAccounts(signal: AbortSignal): Promise<Accounts> {
  return request<Accounts>("/api/accounts", undefined, signal);
}

/** The owner's Accounts page: every account's tier and what it used. Never its files or chats. */
function AccountsSection({ actionHost }: Slot) {
  const personal = React.useContext(AccountUsage);
  const { data, loading, error, reload, replace } = useRefreshable(loadAccounts, "Couldn’t load accounts.", "usage");
  const [busy, setBusy] = React.useState(false);
  const act: AccountAction = async (path, body) => {
    setBusy(true);
    try {
      replace(await request<Accounts>(path, body));
      void personal?.reload();
    } finally {
      setBusy(false);
    }
  };
  const now = useVisibleClock();
  useReloadOnReturn(() => { if (!busy) void reload(); });

  const people = data?.accounts.length;
  React.useEffect(() => { if (people !== undefined) keepShape({ rows: { usage: people } }); }, [people]);
  const [resetting, setResetting] = React.useState(false);

  return (
    <section aria-label="Accounts" className="grid grid-cols-1 gap-4">
      <PageActions host={actionHost}>
        {data?.accounts.length ? (
          <Button size="sm" variant="secondary" disabled={busy} aria-haspopup="dialog" className="min-h-9 px-3" onClick={() => setResetting(true)}>
            Reset everyone
          </Button>
        ) : data || error ? null : <ActionsSkeleton view="usage" />}
      </PageActions>
      {resetting ? <ResetDialog row={null} busy={busy} act={act} onClose={() => setResetting(false)} /> : null}
      {error ? <LoadError text={error} retrying={loading} onRetry={() => void reload()} /> : null}
      {data?.accounts.length ? <>
        <div className="usage-table">
          <div className="usage-row usage-columns" aria-hidden="true">
            <span>Person</span><span>Current 5 hours</span><span>This week</span><span>Files this hour</span><span>Tier</span>
          </div>
          <ul>
            {data.accounts.map((row) => (
              <AccountItem key={row.profile} row={row} busy={busy} act={act} now={now} />
            ))}
          </ul>
        </div>
        <p className="setting-about">T0 has no token limit. T1, T2 and T3 each allow more than the one before, unless you set them otherwise.</p>
      </> : data ? (error ? null : <p className="text-sm text-muted-foreground">No accounts yet.</p>) : error ? null : <UsageSkeleton />}
    </section>
  );
}
