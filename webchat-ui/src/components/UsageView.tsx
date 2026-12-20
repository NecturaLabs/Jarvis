import * as React from "react";
import { Button } from "@/components/ui/button";
import { ConfirmAction } from "@/components/ui/confirm-action";
import { RefreshControls } from "@/components/ui/refresh-controls";
import { useRefreshable, useVisibleClock } from "@/lib/refreshable";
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
  usageTone,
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
  const tone = usageTone(window);
  const reset = window.limit === null ? "" : resetWords(window.resets, now);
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
          className={tone === "exhausted" ? "h-full bg-error-text" : tone === "warning" ? "h-full bg-warn" : "h-full bg-foreground/70"}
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

type Limits = Pick<ReturnType<typeof useRefreshable<Usage>>, "data" | "loading" | "updatedAt" | "error" | "reload">;
export const AccountUsage = React.createContext<Limits | null>(null);

export function UsageView({ owner }: { owner: boolean }) {
  return (
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="mx-auto max-w-[43rem] px-4 py-6 sm:px-6 sm:py-10">
        {owner ? <AccountsSection /> : <UsageSection />}
      </div>
    </div>
  );
}

async function loadUsage(signal: AbortSignal): Promise<Usage> {
  const { usage } = await request<{ usage: Usage }>("/api/usage", undefined, signal);
  return usage;
}

function UsageSection() {
  const shared = React.useContext(AccountUsage);
  return shared ? <PersonalUsage resource={shared} /> : <StandaloneUsage />;
}

function StandaloneUsage() {
  const resource = useRefreshable(loadUsage, "Couldn’t load your usage.");
  return <PersonalUsage resource={resource} />;
}

function PersonalUsage({ resource }: { resource: Limits }) {
  const { data: usage, loading, updatedAt, error, reload } = resource;
  const now = useVisibleClock();
  return (
    <section aria-labelledby="usage-title" className="grid gap-5">
      <div className="flex items-baseline justify-between gap-2">
        <h2 id="usage-title" className="font-display text-xl font-semibold tracking-tight">
          Your limits
        </h2>
        {usage ? <span className="text-xs text-muted-foreground">Tier {usage.tier}</span> : null}
      </div>
      <RefreshControls loading={loading} updatedAt={updatedAt} error={error} reload={() => void reload()} />
      {usage ? <UsageBars usage={usage} now={now} /> : null}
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
        className="pointer-coarse:min-h-10"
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
          <p className="text-sm font-medium wrap-anywhere">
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
          onChange={(event) => void apply("/api/accounts/tier", { profile, tier: event.target.value })}
          className="rounded-md border border-border bg-surface px-2 py-1 text-sm pointer-coarse:min-h-10"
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
            className="pointer-coarse:min-h-10" onClick={() => void apply("/api/accounts/pause", { profile, paused: false })}>
            Resume
          </Button>
        ) : (
          <ConfirmAction
            label="Pause access"
            target={`for ${row.label}`}
            title={`Pause access for ${row.label}?`}
            consequence="This account will lose access to Jarvis on the web and on all linked computers until you resume access."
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
                    label="Unlink"
                    target={`${name} from ${row.label}`}
                    title={`Unlink ${name} from ${row.label}?`}
                    consequence="This computer will be signed out of Jarvis. The account’s other linked computers and web access stay active."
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
function AccountsSection() {
  const personal = React.useContext(AccountUsage);
  const { data, loading, updatedAt, error, reload, replace } = useRefreshable(loadAccounts, "Couldn’t load accounts.");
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

  return (
    <section aria-labelledby="accounts-title" className="grid grid-cols-1 gap-4">
      <div className="grid gap-2 border-b border-border pb-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="accounts-title" className="font-display text-xl font-semibold tracking-tight">Account limits</h2>
          {data?.accounts.length ? <ResetUsage row={null} busy={busy || loading} act={act} /> : null}
        </div>
        <p className="text-sm leading-relaxed text-muted-foreground">
          Tiers, usage and linked computers. Every change is recorded.
        </p>
        <RefreshControls loading={loading} updatedAt={updatedAt} error={error}
          disabled={busy} reload={() => void reload()} />
      </div>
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
