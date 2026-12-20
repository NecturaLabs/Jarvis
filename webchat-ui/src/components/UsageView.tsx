import * as React from "react";
import { Button } from "@/components/ui/button";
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

async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await call(
    path,
    body === undefined
      ? {}
      : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  const data = (await response.json().catch(() => ({}))) as T & { error?: string };
  if (!response.ok) throw new Error(data.error || "Jarvis couldn’t complete the request. Try again.");
  return data;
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
  const reset = resetWords(window.resets, now);
  return (
    <div className="grid gap-1">
      <div className="flex items-baseline justify-between gap-2 text-xs">
        <span className="font-semibold text-muted-foreground">{label}</span>
        <span className="tabular-nums text-muted-foreground">{amountWords(window, unit)}</span>
      </div>
      <div
        role="meter"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(full * 100)}
        className="h-2 overflow-hidden rounded-full bg-hover"
      >
        <div
          className={full >= 1 ? "h-full bg-error-text" : full >= 0.8 ? "h-full bg-warn" : "h-full bg-foreground/70"}
          style={{ width: `${full * 100}%` }}
        />
      </div>
      {reset ? <p className="text-xs text-muted-foreground">{reset}</p> : null}
    </div>
  );
}

/** The bars of one account: the five hours, the week, and the hour's transfers when counted. */
export function UsageBars({ usage, now }: { usage: Usage; now: number }) {
  return (
    <div className="grid gap-3">
      {usage.paused ? (
        <p role="status" className="text-xs font-semibold text-warn">
          The owner paused this account for now.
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

export function UsageView({ owner }: { owner: boolean }) {
  return (
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="mx-auto max-w-[43rem] px-4 py-6 sm:px-6 sm:py-10">
        {owner ? <AccountsSection /> : <UsageSection />}
      </div>
    </div>
  );
}

function UsageSection() {
  const [usage, setUsage] = React.useState<Usage | null>(null);
  const [error, setError] = React.useState("");
  React.useEffect(() => {
    let live = true;
    request<{ usage: Usage }>("/api/usage")
      .then((data) => live && setUsage(data.usage))
      .catch((err: unknown) => live && setError(err instanceof Error ? err.message : "Couldn’t load your usage."));
    return () => {
      live = false;
    };
  }, []);
  return (
    <section aria-labelledby="usage-title" className="grid gap-5">
      <div className="flex items-baseline justify-between gap-2">
        <h2 id="usage-title" className="font-display text-xl font-semibold tracking-tight">
          Your limits
        </h2>
        {usage ? <span className="text-xs text-muted-foreground">Tier {usage.tier}</span> : null}
      </div>
      {usage ? (
        <UsageBars usage={usage} now={Date.now() / 1000} />
      ) : error ? (
        <p role="alert" className="text-xs text-error-text">
          {error}
        </p>
      ) : (
        <p role="status" className="text-sm text-muted-foreground">Loading usage…</p>
      )}
      <p className="text-sm leading-relaxed text-muted-foreground">
        Web chat and your linked computers share these limits.
      </p>
    </section>
  );
}

type Accounts = { accounts: AccountRow[]; changes: Change[] };

type AccountAction = (path: string, body: Record<string, unknown>) => Promise<void>;

function ResetUsage({ row, busy, act }: { row: AccountRow | null; busy: boolean; act: AccountAction }) {
  const dialog = React.useRef<HTMLDialogElement>(null);
  const title = React.useId();
  const [window, setWindow] = React.useState("all");
  const [error, setError] = React.useState("");
  const [saved, setSaved] = React.useState(false);
  React.useEffect(() => {
    if (!saved) return;
    // The trigger must be enabled again before close() returns focus to it.
    dialog.current?.close();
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
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t reset usage. Try again.");
    }
  };
  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={busy}
        aria-haspopup="dialog"
        aria-label={`Reset usage for ${scope}`}
        onClick={() => {
          setError("");
          setSaved(false);
          setWindow("all");
          dialog.current?.showModal();
        }}
      >
        {row === null ? "Reset usage for everyone" : "Reset usage"}
      </Button>
      <dialog
        ref={dialog}
        aria-labelledby={title}
        className="m-auto max-h-[90dvh] w-[min(24rem,calc(100%-2rem))] overscroll-contain rounded-xl border border-border bg-surface p-5 text-foreground shadow-dialog backdrop:bg-[var(--scrim)]"
        onKeyDown={(event) => event.stopPropagation()}
      >
        <h3 id={title} className="text-base font-semibold wrap-anywhere">Reset usage for {scope}?</h3>
        <p className="mt-2 text-sm text-muted-foreground">
          This clears the selected counters across web chat and linked computers. Tiers, pauses and usage history stay the same.
        </p>
        <label className="mt-4 grid gap-1.5 text-sm font-medium">
          Usage to reset
          <select
            value={window}
            onChange={(event) => setWindow(event.target.value)}
            disabled={busy}
            className="min-h-10 w-full rounded-lg border border-border-strong bg-surface px-2 font-normal"
          >
            <option value="all">All token and transfer counters</option>
            <option value="five">Current 5 hours</option>
            <option value="week">This week</option>
            <option value="upload">Uploads this hour</option>
            <option value="download">Downloads this hour</option>
          </select>
        </label>
        {error ? <p role="alert" className="mt-3 text-sm text-error-text">{error}</p> : null}
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button type="button" variant="outline" disabled={busy} onClick={() => dialog.current?.close()}>Cancel</Button>
          <Button type="button" disabled={busy} onClick={reset}>
            {busy ? "Resetting…" : row === null ? "Reset for everyone" : "Reset usage"}
          </Button>
        </div>
      </dialog>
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
  return (
    <li className="grid min-w-0 grid-cols-1 gap-3 py-5 first:pt-0">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="truncate text-sm font-medium">
            {row.label}
            {row.owner ? <span className="ml-1 text-xs text-muted-foreground">(you)</span> : null}
          </p>
          <p className="text-xs text-muted-foreground">
            {row.last_active ? `Last active ${seenWords(row.last_active, now)}` : "Not active yet"}
          </p>
        </div>
        <select
          aria-label={`Tier for ${row.label}`}
          value={row.usage.tier}
          disabled={busy}
          onChange={(event) => act("/api/accounts/tier", { profile, tier: event.target.value })}
          className="rounded-md border border-border bg-surface px-2 py-1 text-sm"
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
        {row.owner ? null : (
          <Button
            size="sm"
            variant="destructive-outline"
            disabled={busy}
            onClick={() => act("/api/accounts/pause", { profile, paused: !row.usage.paused })}
          >
            {row.usage.paused ? "Resume" : "Pause"}
          </Button>
        )}
      </div>
      {row.computers.length ? (
        <ul className="grid gap-1">
          {row.computers.map((computer) => (
            <li key={computer.id} className="flex min-w-0 items-center justify-between gap-2 text-xs">
              <span className="truncate">{describeDevice(computer)}</span>
              <Button
                size="sm"
                variant="ghost"
                disabled={busy}
                onClick={() => act("/api/accounts/unlink", { profile, computer: computer.id })}
              >
                Unlink
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
    </li>
  );
}

/** The owner's Accounts page: every account's tier, bars and computers. Never its files or chats. */
function AccountsSection() {
  const [data, setData] = React.useState<Accounts | null>(null);
  const [error, setError] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  React.useEffect(() => {
    let live = true;
    request<Accounts>("/api/accounts")
      .then((loaded) => live && setData(loaded))
      .catch((err: unknown) => live && setError(err instanceof Error ? err.message : "Couldn’t load accounts."));
    return () => {
      live = false;
    };
  }, []);
  const act: AccountAction = async (path, body) => {
    setBusy(true);
    setError("");
    try {
      setData(await request<Accounts>(path, body));
    } catch (err) {
      if (path === "/api/accounts/reset" || path === "/api/accounts/reset-all") throw err;
      setError(err instanceof Error ? err.message : "Couldn’t change that account.");
    } finally {
      setBusy(false);
    }
  };
  const now = Date.now() / 1000;
  return (
    <section aria-labelledby="accounts-title" className="grid grid-cols-1 gap-4">
      <div className="border-b border-border pb-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="accounts-title" className="font-display text-xl font-semibold tracking-tight">Account limits</h2>
          {data?.accounts.length ? <ResetUsage row={null} busy={busy} act={act} /> : null}
        </div>
        <p className="mt-1 text-sm leading-relaxed text-muted-foreground">
          Tiers, usage and linked computers. Every change is recorded.
        </p>
      </div>
      {data === null && !error ? (
        <p role="status" className="text-sm text-muted-foreground">Loading accounts…</p>
      ) : data?.accounts.length === 0 ? (
        <p className="text-sm text-muted-foreground">No accounts yet.</p>
      ) : (
        <ul className="divide-y divide-border">
          {(data?.accounts ?? []).map((row) => (
            <AccountItem key={row.profile} row={row} busy={busy} act={act} now={now} />
          ))}
        </ul>
      )}
      {error ? (
        <p role="alert" className="border-t border-border px-4 py-2 text-xs text-error-text">
          {error}
        </p>
      ) : null}
    </section>
  );
}
