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

/** Settings > Usage: the account's tier and bars, the same numbers `jarvis usage` shows. */
export function UsageSection() {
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
    <section aria-labelledby="usage-title" className="mt-4 rounded-xl border border-border bg-subtle px-4 py-3">
      <div className="mb-3 flex items-baseline justify-between gap-2">
        <h3 id="usage-title" className="text-xs font-semibold text-muted-foreground">
          Usage
        </h3>
        {usage ? <span className="text-xs text-muted-foreground">Tier {usage.tier}</span> : null}
      </div>
      {usage ? (
        <UsageBars usage={usage} now={Date.now() / 1000} />
      ) : error ? (
        <p role="alert" className="text-xs text-error-text">
          {error}
        </p>
      ) : (
        <p className="text-sm text-muted-foreground">Loading…</p>
      )}
      <p className="mt-3 text-xs leading-relaxed text-muted-foreground">
        The web chat and computers signed in with <code>jarvis login</code> share these limits.
      </p>
    </section>
  );
}

type Accounts = { accounts: AccountRow[]; changes: Change[] };

function AccountItem({
  row,
  busy,
  act,
  now,
}: {
  row: AccountRow;
  busy: boolean;
  act: (path: string, body: Record<string, unknown>) => void;
  now: number;
}) {
  const profile = row.profile;
  return (
    <li className="grid gap-3 px-4 py-3">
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
        <Button size="sm" variant="outline" disabled={busy} onClick={() => act("/api/accounts/reset", { profile, window: "five" })}>
          Reset 5 hours
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => act("/api/accounts/reset", { profile, window: "week" })}>
          Reset week
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => act("/api/accounts/reset", { profile, window: "upload" })}>
          Reset uploads
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => act("/api/accounts/reset", { profile, window: "download" })}>
          Reset downloads
        </Button>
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
            <li key={computer.id} className="flex items-center justify-between gap-2 text-xs">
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
export function AccountsSection() {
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
  const act = (path: string, body: Record<string, unknown>) => {
    setBusy(true);
    setError("");
    request<Accounts>(path, body)
      .then(setData)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : "Couldn’t change that account."))
      .finally(() => setBusy(false));
  };
  const now = Date.now() / 1000;
  return (
    <section aria-labelledby="accounts-title" className="mt-3.5 overflow-hidden rounded-xl border border-border bg-subtle">
      <div className="border-b border-border bg-surface/60 px-4 py-3">
        <h3 id="accounts-title" className="text-xs font-semibold text-muted-foreground">
          Accounts
        </h3>
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
          Tiers, usage and linked computers. Every change is recorded.
        </p>
      </div>
      {data === null && !error ? (
        <p className="px-4 py-3 text-sm text-muted-foreground">Loading…</p>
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
