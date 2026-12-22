import * as React from "react";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  Plus,
  Search,
  X,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { WhitelistSkeleton } from "@/components/ui/skeleton";
import { useVisibleClock } from "@/lib/refreshable";
import { AccessRow, DirectoryOptions, type PeopleFilter } from "@/components/AccessRow";
import { approvalsOf } from "@/lib/access";
import { numberFormat } from "@/lib/api";
import { EFFORT_LABELS, EFFORT_LEVELS } from "@/lib/effort";
import { contextShare } from "@/lib/runWords";
import { cn } from "@/lib/utils";
import type {
  AccessData,
  AccessibilityPrefs,
  EffortLevel,
  ContextState,
  LightboxState,
  ResponseMode,
} from "@/types";

/* --- WAI-ARIA RadioGroup keyboard helper (arrow keys + Home/End + roving focus) ------ */

function handleRadioKeyDown<T extends string>(
  e: React.KeyboardEvent<HTMLElement>,
  values: readonly T[],
  currentIndex: number,
  onSelect: (next: T) => void,
) {
  let nextIdx = -1;
  if (e.key === "ArrowRight" || e.key === "ArrowDown") {
    nextIdx = (currentIndex + 1) % values.length;
  } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
    nextIdx = (currentIndex - 1 + values.length) % values.length;
  } else if (e.key === "Home") {
    nextIdx = 0;
  } else if (e.key === "End") {
    nextIdx = values.length - 1;
  }
  if (nextIdx === -1) return;
  e.preventDefault();
  onSelect(values[nextIdx]);
  const group = e.currentTarget.closest('[role="radiogroup"]');
  const radios = group ? Array.from(group.querySelectorAll<HTMLElement>('[role="radio"]')) : [];
  radios[nextIdx]?.focus();
}

/* --- Status Pill helper for dialogs -------------------------------------------------- */

export function StatusMessage({ text, tone }: { text: string; tone: "" | "ok" | "warn" | "error" }) {
  if (!text) return null;
  const variant =
    tone === "ok" ? "ok" : tone === "warn" ? "warn" : tone === "error" ? "danger" : "default";
  return (
    <Badge variant={variant} role={tone === "error" ? "alert" : "status"}
      className="w-full items-start gap-2 whitespace-normal rounded-lg px-3 py-2 text-[0.8125rem] font-medium wrap-anywhere">
      <span
        aria-hidden="true"
        className={cn(
          "mt-[0.4375rem] size-1.5 shrink-0 rounded-full",
          tone === "ok"
            ? "bg-ok"
            : tone === "warn"
              ? "bg-warn"
              : tone === "error"
                ? "bg-error-text"
                : "bg-border-strong",
        )}
      />
      <span>{text}</span>
    </Badge>
  );
}

export function SlidingSegmentGroup<T extends string>({
  value,
  options,
  onSelect,
  ariaLabel,
  ariaLabelledBy,
  compact = false,
}: {
  value: T;
  options: readonly { value: T; label: string; shortLabel?: string }[];
  onSelect: (next: T) => void;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  compact?: boolean;
}) {
  const activeIdx = Math.max(
    0,
    options.findIndex((opt) => opt.value === value),
  );
  const count = options.length;
  return (
    <div
      role="radiogroup"
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      style={{ gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))` }}
      className={cn(
        "relative grid border border-border",
        compact ? "rounded-lg bg-surface p-0.5" : "rounded-xl bg-subtle p-1",
      )}
    >
      <span
        aria-hidden="true"
        style={{
          width: `calc((100% - ${compact ? "4px" : "8px"}) / ${count})`,
          transform: `translate3d(${activeIdx * 100}%, 0, 0)`,
        }}
        className={cn(
          "pointer-events-none absolute left-0 z-0 bg-elevated ring-1 ring-inset ring-border shadow-xs transition-transform duration-200 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
          compact ? "inset-y-0.5 ml-0.5 rounded-md" : "inset-y-1 ml-1 rounded-lg",
        )}
      />
      {options.map((opt, idx) => (
        <button
          key={opt.value}
          type="button"
          role="radio"
          tabIndex={value === opt.value ? 0 : -1}
          aria-checked={value === opt.value}
          onClick={() => onSelect(opt.value)}
          onKeyDown={(e) =>
            handleRadioKeyDown(
              e,
              options.map((o) => o.value),
              idx,
              onSelect,
            )
          }
          className={cn(
            "hit-expand-sm relative z-10 px-2 text-xs font-semibold transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-ring sm:px-2.5",
            compact ? "min-h-9.5 rounded-md pointer-coarse:min-h-11" : "min-h-9 rounded-lg",
            value === opt.value
              ? "text-foreground"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {opt.shortLabel ? (
            <>
              <span className="sm:hidden">{opt.shortLabel}</span>
              <span className="hidden sm:inline">{opt.label}</span>
            </>
          ) : (
            opt.label
          )}
        </button>
      ))}
    </div>
  );
}

export function WhitelistView({
  actionHost,
  data,
  loading,
  refreshing,
  recentLabels,
  statusText,
  statusTone,
  onRefresh,
  onDismissStatus,
  onAllow,
  onRevoke,
}: {
  actionHost?: HTMLElement | null;
  data: AccessData | null;
  loading: boolean;
  refreshing: boolean;
  recentLabels: Record<string, string>;
  statusText: string;
  statusTone: "" | "ok" | "warn" | "error";
  onRefresh: () => void;
  onDismissStatus: () => void;
  onAllow: (provider: "google" | "discord", account: string) => Promise<boolean>;
  onRevoke: (provider: "google" | "discord", target: string, displayLabel?: string) => Promise<boolean>;
}) {
  const [provider, setProvider] = React.useState<"google" | "discord">("google");
  const [account, setAccount] = React.useState("");
  const [formHint, setFormHint] = React.useState("");
  const [submitting, setSubmitting] = React.useState(false);
  const [adding, setAdding] = React.useState(false);
  const opener = React.useRef<HTMLButtonElement>(null);
  const [revoking, setRevoking] = React.useState(false);
  const accountField = React.useRef<HTMLInputElement>(null);
  React.useLayoutEffect(() => {
    if (adding && statusTone === "error") accountField.current?.scrollIntoView({ block: "nearest" });
  }, [adding, statusTone, statusText]);
  const closeAdd = () => {
    setAdding(false);
    setFormHint("");
    requestAnimationFrame(() => opener.current?.focus({ preventScroll: true }));
  };
  const [revokeEmail, setRevokeEmail] = React.useState("");
  const [revokeHint, setRevokeHint] = React.useState("");
  const [reviewEmail, setReviewEmail] = React.useState("");
  const [revokingEmail, setRevokingEmail] = React.useState(false);
  const [statusFilter, setStatusFilter] = React.useState<PeopleFilter>("all");
  const [byEmail, setByEmail] = React.useState(false);
  const [searchQuery, setSearchQuery] = React.useState("");

  React.useEffect(() => {
    if (!data) return;
    if (provider === "google" && !data.providers.google && data.providers.discord) {
      setProvider("discord");
    } else if (provider === "discord" && !data.providers.discord && data.providers.google) {
      setProvider("google");
    }
  }, [data, provider]);

  const now = useVisibleClock();
  const busy = submitting || revokingEmail || revoking;
  const cleanDiscordInput = (raw: string) => {
    const trimmed = raw.trim();
    const mention = trimmed.match(/^<@!?([0-9]{1,32})>$/);
    return mention ? mention[1] : trimmed;
  };

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitting) return;
    setFormHint("");
    const cleaned = provider === "discord" ? cleanDiscordInput(account) : account.trim();
    if (!cleaned) {
      setFormHint(
        provider === "google" ? "Enter a Google email address." : "Enter a numeric Discord user ID.",
      );
      return;
    }
    if (provider === "google") {
      if (/^[0-9]{6,32}$/.test(cleaned) && data?.providers.discord) {
        setFormHint("That looks like a Discord user ID — switch to Discord ID above.");
        return;
      }
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleaned)) {
        setFormHint("Enter a valid Google email address (e.g. tester@example.com).");
        return;
      }
    } else {
      if (cleaned.includes("@") && data?.providers.google) {
        setFormHint("That looks like an email — switch to Google email above.");
        return;
      }
      if (!/^[0-9]{1,32}$/.test(cleaned)) {
        setFormHint("Enter a numeric Discord user ID (digits only, or paste a <@id> mention).");
        return;
      }
    }
    onDismissStatus();
    setSubmitting(true);
    try {
      const ok = await onAllow(provider, cleaned);
      if (ok) {
        setAccount("");
        setSearchQuery("");
        setStatusFilter("all");
        closeAdd();
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleRevokeByEmail = async (e: React.FormEvent) => {
    e.preventDefault();
    if (revokingEmail) return;
    setRevokeHint("");
    const cleaned = revokeEmail.trim();
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleaned)) {
      setRevokeHint("Enter the full Google email address to revoke.");
      return;
    }
    if (reviewEmail !== cleaned) {
      setReviewEmail(cleaned);
      return;
    }
    onDismissStatus();
    setRevokingEmail(true);
    try {
      const ok = await onRevoke("google", cleaned, cleaned.toLowerCase());
      if (ok) {
        setReviewEmail("");
        setByEmail(false);
        setRevokeEmail("");
        setRevokeHint("");
      }
    } finally {
      setRevokingEmail(false);
    }
  };

  const entries = data?.entries ?? [];
  const bothProviders = Boolean(data?.providers.google && data?.providers.discord);
  const canAdd = data?.providers.google || data?.providers.discord;

  const filteredEntries = React.useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return entries.filter((entry) => {
      if (statusFilter === "active" && !entry.active) return false;
      if (statusFilter === "pending" && entry.active) return false;
      if (!q) return true;
      return (
        entry.label.toLowerCase().includes(q) ||
        (entry.owner && "owner".includes(q)) || entry.linked_providers?.some(name => name.includes(q)) ||
        approvalsOf(entry).some(
          (a) =>
            a.id.toLowerCase().includes(q) ||
            a.provider.includes(q) ||
            (recentLabels[a.id] || "").toLowerCase().includes(q),
        )
      );
    });
  }, [entries, statusFilter, searchQuery, recentLabels]);

  return (
    <section aria-label="Whitelist" className="people-view flex min-h-0 flex-1 flex-col">
      <div className="relative min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div className="people-content page-column grid grid-cols-1 gap-6">
          <div className="people-toolbar">
            <label className="composer-field flex min-w-0 flex-1 items-center gap-2 rounded-lg border px-3">
              <Search aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
              <input type="search" name="filter" autoComplete="off" value={searchQuery}
                onChange={e => setSearchQuery(e.target.value)}
                placeholder="Search" aria-label="Search people by name or ID"
                className="search-input min-h-10 min-w-0 flex-1 border-0 bg-transparent text-base placeholder:text-muted-foreground focus:outline-none sm:text-sm pointer-coarse:min-h-11" />
            </label>
            {data && <DirectoryOptions filter={statusFilter} onFilter={setStatusFilter}
              busy={busy || loading || refreshing}
              onEmail={data.providers.google ? () => { setAdding(false); setByEmail(true); } : undefined} />}
          </div>
          <PageActions host={actionHost}>
            {canAdd && <Button ref={opener} size="sm" aria-label={adding ? "Cancel" : "Add person"} title={adding ? "Cancel" : "Add person"} aria-expanded={adding} aria-controls={adding ? "approve-person" : undefined}
              disabled={busy || loading} onClick={() => {
                if (adding) closeAdd();
                else { setByEmail(false); setReviewEmail(""); setAdding(true); }
              }}
              variant={adding ? "outline" : "default"} className="main-action min-h-9 px-3">
              {adding ? <X className="size-4" aria-hidden="true" /> : <Plus className="size-4" aria-hidden="true" />}
              <span>{adding ? "Cancel" : "Add person"}</span>
            </Button>}
          </PageActions>

          <div className="grid min-w-0 grid-cols-1 gap-6">
            {loading ? (
              <WhitelistSkeleton />
            ) : data ? (
              <>
                {adding && canAdd && <form
                  id="approve-person"
                  aria-label="Approve access"
                  onKeyDown={event => { if (event.key === "Escape" && !busy) closeAdd(); }}
                  noValidate
                  onSubmit={handleAdd}
                  className="approve-person grid min-w-0 grid-cols-1 items-center gap-3 rounded-xl border border-border bg-subtle p-3 sm:p-4"
                >
                  {bothProviders ? (
                    <SlidingSegmentGroup
                      compact
                      ariaLabel="Account provider"
                      value={provider}
                      options={
                        [
                          { value: "google", label: "Google email" },
                          { value: "discord", label: "Discord ID" },
                        ] as const
                      }
                      onSelect={(next) => {
                        if (submitting) return;
                        setProvider(next);
                        setAccount("");
                        setFormHint("");
                      }}
                    />
                  ) : (
                    <span className="text-xs font-semibold text-muted-foreground">
                      {provider === "google" ? "Approve Google email" : "Approve Discord user ID"}
                    </span>
                  )}

                  <div className="flex min-w-0 flex-col gap-2 sm:flex-row">
                    <label htmlFor="whitelist-account" className="sr-only">
                      {provider === "google" ? "Google email address" : "Discord user ID"}
                    </label>
                    <input
                      autoFocus
                      ref={accountField}
                      id="whitelist-account"
                      name="account"
                      type={provider === "google" ? "email" : "text"}
                      inputMode={provider === "google" ? "email" : "numeric"}
                      autoComplete="off"
                      spellCheck={false}
                      value={account}
                      disabled={submitting}
                      onChange={(e) => {
                        setAccount(e.target.value);
                        if (formHint) setFormHint("");
                      }}
                      placeholder={
                        provider === "google"
                          ? "tester@example.com"
                          : "Discord user ID"
                      }
                      className="jarvis-field min-h-11 min-w-0 flex-1 rounded-lg border px-3 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none sm:text-sm"
                    />
                    <Button type="submit" disabled={busy || !account.trim()} className="min-h-11 shrink-0">
                      <Plus className="size-4" aria-hidden="true" />
                      <span>{submitting ? "Adding…" : "Approve"}</span>
                    </Button>
                  </div>

                  {formHint ? (
                    <p role="alert" className="col-span-full text-sm text-error-text">
                      {formHint}
                    </p>
                  ) : null}
                </form>}

                {byEmail && data.providers.google && (
                    <form noValidate onSubmit={handleRevokeByEmail} className="grid gap-2 rounded-xl border border-border bg-subtle p-3 text-sm"
                      onKeyDown={e => { if (e.key === "Escape") { setByEmail(false); setReviewEmail(""); } }}>
                      <div className="flex items-center justify-between gap-2">
                        <strong>Revoke by Google email</strong>
                        <Button type="button" variant="ghost" size="icon" aria-label="Close email form"
                          onClick={() => { setByEmail(false); setReviewEmail(""); }}><X className="size-4" /></Button>
                      </div>
                      <div className="flex min-w-0 flex-col gap-2 sm:flex-row">
                        <label htmlFor="revoke-google-email" className="sr-only">
                          Google email to revoke
                        </label>
                        <input
                          autoFocus
                          id="revoke-google-email"
                          name="revoke-email"
                          type="email"
                          autoComplete="off"
                          value={revokeEmail}
                          disabled={revokingEmail}
                          onChange={(e) => {
                            setReviewEmail("");
                            setRevokeEmail(e.target.value);
                            if (revokeHint) setRevokeHint("");
                          }}
                          placeholder="name@example.com"
                          className="jarvis-field min-h-11 min-w-0 flex-1 rounded-lg border px-3 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none sm:min-h-9 sm:text-xs pointer-coarse:min-h-11"
                        />
                        <Button
                          type="submit"
                          variant="destructive-outline"
                          size="sm"
                          disabled={busy || !revokeEmail.trim()}
                          className="min-h-11"
                        >
                          {revokingEmail ? "Revoking…" : reviewEmail ? "Revoke access" : "Review"}
                        </Button>
                      </div>
                      {reviewEmail && <div role="alert" className="flex flex-wrap items-center justify-between gap-2">
                        <p className="min-w-0 wrap-anywhere">Revoke access for {reviewEmail}? They will be signed out.</p>
                        <Button type="button" variant="outline" autoFocus onClick={() => setReviewEmail("")}>Cancel</Button>
                      </div>}
                      {revokeHint ? (
                        <p role="alert" className="col-span-full text-sm text-error-text">
                          {revokeHint}
                        </p>
                      ) : null}
                    </form>
                )}

                <p role="status" className="sr-only">{filteredEntries.length} of {entries.length} accounts shown</p>
                {statusFilter !== "all" && (
                  <button type="button" onClick={() => setStatusFilter("all")}
                    className="inline-flex min-h-10 items-center gap-2 justify-self-start rounded-lg bg-subtle px-3 text-sm"
                    aria-label="Show everyone">
                    {statusFilter === "active" ? "Members only" : "Pending invites only"} <X className="size-4" />
                  </button>
                )}
                {[true, false].map(active => {
                  const rows = filteredEntries.filter(person => person.active === active);
                  if (!rows.length) return null;
                  const title = active ? "Members" : "Pending invites";
                  return (
                    <section key={title} aria-label={title} className="directory-group">
                      <div className="directory-heading">
                        <h2 className="setting-group mb-0">{title}<span className="ms-2 font-normal text-muted-foreground">{rows.length}</span></h2>
                        <span className="text-xs text-muted-foreground">{active ? "Last seen" : "Invited"}</span>
                      </div>
                      <ul>
                        {rows.map(entry => (
                          <AccessRow key={JSON.stringify(approvalsOf(entry))} entry={entry}
                            recentLabels={recentLabels} now={now} busy={busy || refreshing}
                            onRemove={async (person, name) => {
                              onDismissStatus();
                              setRevoking(true);
                              try {
                                return await onRevoke(person.provider, person.id, name);
                              } finally {
                                setRevoking(false);
                              }
                            }} />
                        ))}
                      </ul>
                    </section>
                  );
                })}
                {!filteredEntries.length && <div className="grid justify-items-center gap-3 py-9 text-sm text-muted-foreground">
                  {entries.length ? "No people match these filters." : "No accounts yet."}
                  {entries.length > 0 && <Button variant="outline" onClick={() => {
                    setSearchQuery(""); setStatusFilter("all");
                  }}>Clear filters</Button>}
                </div>}
              </>
            ) : (
              <LoadError text={statusText || "Could not load the whitelist."} retrying={refreshing || busy} onRetry={onRefresh} />
            )}
          </div>
        </div>
      </div>
      {statusText && data ? (
        <div className="mx-auto flex max-h-[40%] w-full max-w-[63rem] shrink-0 items-center justify-between gap-2 overflow-y-auto border-t border-border bg-surface px-3 sm:px-6">
          <div className="min-w-0 flex-1">
            <p role={statusTone === "error" ? "alert" : "status"} className={cn("text-sm wrap-anywhere",
              statusTone === "error" && "text-error-text", statusTone === "warn" && "text-warn")}>{statusText}</p>
          </div>
          <button
            type="button"
            onClick={onDismissStatus}
            aria-label="Dismiss status message"
            className="inline-grid size-11 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-hover hover:text-foreground"
          >
            <X className="size-3.5" aria-hidden="true" />
          </button>
        </div>
      ) : null}
    </section>
  );
}

/* --- Mobile Chat Options Bottom Sheet ------------------------------------------------ */

export function MobileOptionsDialog({
  open,
  onOpenChange,
  contextState,
  effort, onEffortChange, busyMode, onBusyModeChange, busy, compacting, onCompact,
  responseMode,
  onChangeResponseMode,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  contextState: ContextState | null;
  effort: EffortLevel;
  onEffortChange: (effort: EffortLevel) => void;
  busyMode: AccessibilityPrefs["busySendMode"];
  onBusyModeChange: (mode: AccessibilityPrefs["busySendMode"]) => void;
  busy: boolean;
  compacting: boolean;
  onCompact: () => void;
  responseMode: ResponseMode;
  onChangeResponseMode: (mode: ResponseMode) => void;
}) {
  const ctxPct = contextState ? contextShare(contextState) : 0;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent closeLabel="Close chat options">
        <DialogHeader>
          <DialogTitle>Chat options</DialogTitle>
        </DialogHeader>

        <div className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5">
        <div className="grid gap-3">
          <div className="grid gap-1.5">
            <span id="sheet-effort" className="setting-name">Thinking effort</span>
            <SlidingSegmentGroup compact ariaLabelledBy="sheet-effort" value={effort} onSelect={onEffortChange}
              options={EFFORT_LEVELS.map(value => ({ value, label: EFFORT_LABELS[value], shortLabel: value === "medium" ? "Med" : undefined }))} />
          </div>
          {contextState?.window ? (
            <div className="grid gap-2 border-y border-border py-3">
              <div className="grid gap-0.5">
                <strong className="text-[0.875rem] font-semibold text-foreground">Context window</strong>
                <small className="text-xs tabular-nums text-muted-foreground">
                  {contextState.estimated && contextState.used > 0 ? "~" : ""}
                  {numberFormat.format(contextState.used)} / {numberFormat.format(contextState.window)}{" "}
                  tokens{contextState.used > 0 ? ` (${ctxPct}%)` : ""}
                </small>
              </div>
              <span className="usage-track" aria-hidden="true"><span style={{ width: `${ctxPct}%` }} /></span>
              <Button variant="outline" className="min-h-11 font-medium text-foreground" disabled={compacting} onClick={() => {
                onOpenChange(false);
                onCompact();
              }}>{compacting ? "Compacting…" : busy ? "Interrupt and compact" : "Compact"}</Button>
            </div>
          ) : null}
          <div className="grid gap-1.5">
            <span id="sheet-resp-label" className="setting-name">
              Show replies
            </span>
            <SlidingSegmentGroup
              compact
              ariaLabelledBy="sheet-resp-label"
              value={responseMode}
              options={
                [
                  { value: "streamed", label: "Streamed" },
                  { value: "blocks", label: "Blocks" },
                ] as const
              }
              onSelect={onChangeResponseMode}
            />
          </div>

          <div className="grid gap-1.5">
            <span id="sheet-follow" className="setting-name">Speaking during a reply</span>
            <SlidingSegmentGroup compact ariaLabelledBy="sheet-follow" value={busyMode} onSelect={onBusyModeChange}
              options={[{ value: "steer", label: "Steer" }, { value: "queue", label: "Queue" }]} />
          </div>

        </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Confirm Dialog (Delete Chat / Forget Memory) ------------------------------------ */

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  body,
  confirmLabel,
  busy,
  errorText,
  onConfirm,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: React.ReactNode;
  body: React.ReactNode;
  confirmLabel: string;
  busy: boolean;
  errorText: string;
  onConfirm: () => void;
}) {
  return (
    <Dialog open={open} onOpenChange={(v) => { if (!busy) onOpenChange(v); }}>
      <DialogContent showClose={false} className="sm:max-w-md">
        <DialogHeader className="pr-0">
          <DialogTitle className="break-words">{title}</DialogTitle>
          <DialogDescription className="break-words">{body}</DialogDescription>
        </DialogHeader>
        {errorText ? (
          <p role="alert" className="mb-3 text-sm text-error-text break-words">
            {errorText}
          </p>
        ) : null}
        <div className="mt-2 grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:justify-end">
          <Button variant="secondary" data-initial-focus disabled={busy} onClick={() => onOpenChange(false)} className="min-h-10">
            Cancel
          </Button>
          <Button variant="destructive" disabled={busy} onClick={onConfirm} className="min-h-10">
            {busy ? "Working…" : confirmLabel}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Rename File Dialog -------------------------------------------------------------- */

export function RenameFileDialog({
  open,
  onOpenChange,
  initialName,
  busy,
  errorText,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialName: string;
  busy: boolean;
  errorText: string;
  onSubmit: (newName: string) => void;
}) {
  const [value, setValue] = React.useState(initialName);
  const inputRef = React.useRef<HTMLInputElement | null>(null);

  React.useEffect(() => {
    if (open) {
      setValue(initialName);
      window.setTimeout(() => inputRef.current?.select(), 20);
    }
  }, [open, initialName]);

  return (
    <Dialog open={open} onOpenChange={(v) => { if (!busy) onOpenChange(v); }}>
      <DialogContent showClose={false} focusContainerOnOpen={false} className="sm:max-w-md">
        <DialogHeader className="pr-0">
          <DialogTitle>Rename file</DialogTitle>
          <DialogDescription>The renamed file stays in the same workspace folder.</DialogDescription>
        </DialogHeader>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            onSubmit(value);
          }}
          className="grid gap-3"
        >
          <div className="grid gap-1.5">
            <label htmlFor="rename-file-name" className="text-xs font-semibold text-muted-foreground">
              New filename
            </label>
            <input
              ref={inputRef}
              id="rename-file-name"
              type="text"
              dir="auto"
              required
              maxLength={255}
              autoComplete="off"
              spellCheck={false}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              className="jarvis-field min-h-10 w-full rounded-lg border px-3 font-mono text-base text-foreground focus:outline-none focus-visible:outline-none sm:text-sm pointer-coarse:min-h-11"
            />
          </div>
          {errorText ? (
            <p role="status" className="text-sm text-error-text break-words">
              {errorText}
            </p>
          ) : null}
          <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:justify-end">
            <Button variant="secondary" disabled={busy} onClick={() => onOpenChange(false)} className="min-h-10">
              Cancel
            </Button>
            <Button type="submit" disabled={busy} className="min-h-10">
              {busy ? "Renaming…" : "Rename"}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/* --- Image & Visual Lightbox Dialog -------------------------------------------------- */

export function ImageLightboxDialog({
  state,
  onChangeIndex,
  onClose,
}: {
  state: LightboxState | null;
  onChangeIndex: (index: number) => void;
  onClose: () => void;
}) {
  const [zoomed, setZoomed] = React.useState(false);
  const items = state?.items ?? [];
  const index = state ? Math.max(0, Math.min(state.index, items.length - 1)) : 0;
  const active = items[index] ?? null;
  const hasMultiple = items.length > 1;

  React.useEffect(() => {
    setZoomed(false);
  }, [index, state]);

  React.useEffect(() => {
    if (!state || !hasMultiple) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        onChangeIndex((index - 1 + items.length) % items.length);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        onChangeIndex((index + 1) % items.length);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [state, hasMultiple, index, items.length, onChangeIndex]);

  const handleDownload = () => {
    if (!active) return;
    const link = document.createElement("a");
    link.href = active.src;
    link.download = active.filename || "jarvis-visual.png";
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    link.remove();
  };

  return (
    <Dialog open={Boolean(active)} onOpenChange={(v) => { if (!v) onClose(); }}>
      <DialogContent
        showHandle={false}
        closeLabel="Close image preview"
        className="inset-auto left-1/2 top-1/2 max-h-[calc(100dvh-1.5rem)] w-[calc(100vw-1.5rem)] max-w-[min(96vw,72rem)] -translate-x-1/2 -translate-y-1/2 rounded-2xl border bg-background p-3 pb-3 sm:w-fit sm:max-w-[min(94vw,72rem)] sm:p-4"
      >
        <DialogTitle className="sr-only">
          {active?.caption || active?.alt || "Visual preview"}
        </DialogTitle>
        <DialogDescription className="sr-only">
          {hasMultiple
            ? `Image ${index + 1} of ${items.length}. Use left and right arrow keys to browse.`
            : "Full size visual preview"}
        </DialogDescription>

        {active ? (
          <div className="flex min-h-0 flex-1 flex-col gap-2.5 sm:gap-3">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:pe-11">
              <div className="flex min-w-0 flex-1 items-center gap-2 pe-11 sm:pe-0">
                {hasMultiple ? (
                  <span className="shrink-0 rounded-full border border-border bg-subtle px-2 py-0.5 text-xs font-semibold tabular-nums text-muted-foreground">
                    {index + 1} / {items.length}
                  </span>
                ) : null}
                <span
                  dir="auto"
                  className="min-w-0 truncate text-start text-sm font-medium text-foreground"
                >
                  {active.caption || active.alt || "Preview"}
                </span>
              </div>

              <div className="flex shrink-0 items-center gap-1.5 sm:gap-1">
                {hasMultiple ? (
                  <>
                    <button
                      type="button"
                      aria-label="Previous image"
                      title="Previous image (Left arrow)"
                      onClick={() => onChangeIndex((index - 1 + items.length) % items.length)}
                      className="hit-expand inline-grid size-8.5 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground sm:size-8"
                    >
                      <ChevronLeft className="size-4" aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label="Next image"
                      title="Next image (Right arrow)"
                      onClick={() => onChangeIndex((index + 1) % items.length)}
                      className="hit-expand inline-grid size-8.5 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground sm:size-8"
                    >
                      <ChevronRight className="size-4" aria-hidden="true" />
                    </button>
                  </>
                ) : null}
                <button
                  type="button"
                  aria-pressed={zoomed}
                  aria-label={zoomed ? "Fit to screen" : "Zoom in"}
                  title={zoomed ? "Fit to screen" : "Zoom in"}
                  onClick={() => setZoomed((z) => !z)}
                  className="hit-expand inline-grid size-8.5 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground sm:size-8"
                >
                  {zoomed ? (
                    <ZoomOut className="size-4" aria-hidden="true" />
                  ) : (
                    <ZoomIn className="size-4" aria-hidden="true" />
                  )}
                </button>
                <button
                  type="button"
                  aria-label="Download image"
                  title="Download"
                  onClick={handleDownload}
                  className="hit-expand inline-grid size-8.5 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground sm:size-8"
                >
                  <Download className="size-4" aria-hidden="true" />
                </button>
              </div>
            </div>

            <div
              className={cn(
                "min-h-0 flex-1 overflow-auto overscroll-contain rounded-lg bg-surface",
                zoomed ? "max-h-[74dvh] max-w-[88vw]" : "flex max-h-[74dvh] items-center justify-center",
              )}
            >
              <img
                src={active.src}
                alt={active.alt || active.caption || "Preview"}
                onClick={() => setZoomed((z) => !z)}
                className={cn(
                  "block rounded-lg",
                  zoomed
                    ? "max-w-none cursor-zoom-out"
                    : "max-h-[72dvh] max-w-full cursor-zoom-in object-contain",
                )}
              />
            </div>
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
