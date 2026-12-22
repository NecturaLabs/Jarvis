import * as React from "react";
import { Button } from "@/components/ui/button";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { ConfirmAction } from "@/components/ui/confirm-action";
import { TimeFormatContext } from "@/lib/sentTime";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { useRefreshable, useVisibleClock, useReloadOnReturn } from "@/lib/refreshable";
import { call } from "@/lib/api";
import { describeDevice, seenWords } from "@/lib/devices";
import {
  type AccountRow,
  type Change,
  type Usage,
  type UsageWindow,
  TIERS,
  amountWords,
  resetWords,
  share,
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
        {[amountWords(window, unit).replace(", no limit", ""), reset].filter(Boolean).join(" · ")}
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
      {limits.data ? <UsageBars usage={limits.data} now={now} /> : null}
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
    <div role="status" className="notice-line mb-2 flex min-h-9 flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-border bg-subtle py-1.5 pe-2 ps-3 text-xs text-foreground">
      <p className="min-w-0 flex-1 basis-40">{text}</p>
      <Button type="button" variant="ghost" size="sm" onClick={onOpen}>See your limits</Button>
    </div>
  );
}

type Accounts = { accounts: AccountRow[]; changes: Change[] };

type AccountAction = (path: string, body: Record<string, unknown>) => Promise<void>;

function ResetUsage({ row, busy, act }: { row: AccountRow | null; busy: boolean; act: AccountAction }) {
  const [asking, setAsking] = React.useState(false);
  const [window, setWindow] = React.useState("all");
  const [error, setError] = React.useState("");
  const [saved, setSaved] = React.useState(false);
  React.useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(false), 3500);
    return () => clearTimeout(timer);
  }, [saved]);
  const scope = row === null ? "everyone" : row.label;
  const reset = async () => {
    setError("");
    try {
      if (row === null) await act("/api/accounts/reset-all", { window, confirm: true });
      else await act("/api/accounts/reset", { profile: row.profile, window });
      setSaved(true);
      setAsking(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t reset usage. Try again.");
    }
  };
  return (
    <>
      <Button type="button" size="sm" variant="outline" disabled={busy && !asking} aria-haspopup="dialog"
        className="pointer-coarse:min-h-11" aria-label={`Reset usage for ${scope}`}
        onClick={() => { setError(""); setSaved(false); setWindow("all"); setAsking(true); }}>
        {row === null ? "Reset everyone" : "Reset usage"}
      </Button>
      {asking ? (
        <WorkspaceActionDialog title={`Reset usage for ${scope}?`} destructive busy={busy} error={error}
          description="Clears what you choose for the web chat and computers. Tiers, pauses and history stay."
          confirmLabel={row === null ? "Reset for everyone" : "Reset usage"}
          onCancel={() => setAsking(false)} onConfirm={() => void reset()}>
          <label className="grid gap-1.5 pt-1 text-sm font-medium">
            What to reset
            <select value={window} onChange={(event) => setWindow(event.target.value)} disabled={busy} className="setting-select w-full font-normal">
              <option value="all">Everything</option>
              <option value="five">Current 5 hours</option>
              <option value="week">This week</option>
              <option value="upload">Uploads this hour</option>
              <option value="download">Downloads this hour</option>
            </select>
          </label>
        </WorkspaceActionDialog>
      ) : null}
      <span role="status" className="self-center text-xs text-muted-foreground empty:hidden">{saved ? "Usage reset." : ""}</span>
    </>
  );
}

function AccountItem({
  row,
  busy,
  act,
  now,
}: {
  row: AccountRow;
  busy: boolean;
  act: AccountAction;
  now: number;
}) {
  const profile = row.profile;
  const [actionError, setActionError] = React.useState<{ target: string; text: string } | null>(null);
  const apply = async (path: string, body: Record<string, unknown>, target = "") => {
    setActionError(null);
    try {
      await act(path, body);
    } catch (err) {
      setActionError({ target, text: err instanceof Error ? err.message : "Couldn’t change that account." });
    }
  };
  return (
    <li className="grid min-w-0 grid-cols-1 gap-3 py-5 first:pt-0">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 className="site-title">
            {row.label}
            {row.owner ? <span className="ml-1 text-xs text-muted-foreground">(you)</span> : null}
          </h2>
          <p className="text-xs text-muted-foreground">
            {row.last_active ? `Last active ${seenWords(row.last_active, now)}` : "Not active yet"}
          </p>
        </div>
        <select
          aria-label={`Tier for ${row.label}`}
          value={row.usage.tier}
          disabled={busy}
          onChange={(event) => void apply("/api/accounts/tier", { profile, tier: event.target.value })}
          className="setting-select"
        >
          {TIERS.map((tier) => (
            <option key={tier} value={tier}>
              {tier}
            </option>
          ))}
        </select>
      </div>
      <UsageBars usage={row.usage} now={now} />
      <div className="flex flex-wrap gap-2">
        <ResetUsage row={row} busy={busy} act={act} />
        {row.owner ? null : row.usage.paused ? (
          <Button variant="outline" size="sm" disabled={busy} aria-label={`Resume access for ${row.label}`}
            className="pointer-coarse:min-h-11" onClick={() => void apply("/api/accounts/pause", { profile, paused: false })}>
            Resume
          </Button>
        ) : (
          <ConfirmAction
            label="Pause access"
            target={`for ${row.label}`}
            title={`Pause access for ${row.label}?`}
            consequence="This account will lose access to Jarvis on the web and on all its computers until you resume access."
            disabled={busy}
            onConfirm={() => void apply("/api/accounts/pause", { profile, paused: true })}
          />
        )}
      </div>
      {actionError?.target === "" ? (
        <p role="alert" className="text-sm text-error-text wrap-anywhere">{actionError.text}</p>
      ) : null}
      {row.computers.length ? (
        <ul className="grid gap-1">
          {row.computers.map((computer) => {
            const name = describeDevice(computer);
            return (
              <li key={computer.id} className="grid gap-1 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0 flex-1 basis-36">
                    <p className="wrap-anywhere">{name}</p>
                    <p className="text-muted-foreground">Last used {seenWords(computer.seen, now)}</p>
                  </div>
                  <ConfirmAction
                    label="Sign out"
                    target={`${name} for ${row.label}`}
                    title={`Sign out ${name} for ${row.label}?`}
                    consequence="The account’s other computers and its web access stay signed in."
                    disabled={busy}
                    onConfirm={() => void apply("/api/accounts/unlink", { profile, computer: computer.id }, computer.id)}
                  />
                </div>
                {actionError?.target === computer.id ? (
                  <p role="alert" className="text-sm text-error-text wrap-anywhere">{actionError.text}</p>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </li>
  );
}

function loadAccounts(signal: AbortSignal): Promise<Accounts> {
  return request<Accounts>("/api/accounts", undefined, signal);
}

/** The owner's Accounts page: every account's tier, bars and computers. Never its files or chats. */
function AccountsSection({ actionHost }: Slot) {
  const personal = React.useContext(AccountUsage);
  const { data, loading, error, reload, replace } = useRefreshable(loadAccounts, "Couldn’t load accounts.");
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

  return (
    <section aria-label="Accounts" className="grid grid-cols-1 gap-2">
      <PageActions host={actionHost}>
        {data?.accounts.length ? <ResetUsage row={null} busy={busy || loading} act={act} /> : null}
      </PageActions>
      <p className="setting-about">T0 has no token limit. By default T1, T2 and T3 each allow more than the one before.</p>
      {error ? <LoadError text={error} retrying={loading} onRetry={() => void reload()} /> : null}
      {data?.accounts.length === 0 ? (
        error ? null : <p className="text-sm text-muted-foreground">No accounts yet.</p>
      ) : data ? (
        <ul className="divide-y divide-border">
          {data.accounts.map((row) => (
            <AccountItem key={row.profile} row={row} busy={busy || loading} act={act} now={now} />
          ))}
        </ul>
      ) : null}
    </section>
  );
}
