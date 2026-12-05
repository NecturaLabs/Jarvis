import * as React from "react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Clock,
  Disc3,
  Download,
  ExternalLink,
  ListMusic,
  Lock,
  Play,
  Plus,
  RotateCcw,
  ShieldCheck,
  Square,
  Unlink2,
  UserMinus,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ConnectionsSkeleton,
  DiagnosticsSkeleton,
  ProfileFormSkeleton,
  WhitelistSkeleton,
} from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  API,
  MAX_PERSONALITY_LEN,
  NBSP,
  describeTimings,
  formatDiskSize,
  formatGiB,
  numberFormat,
} from "@/lib/api";
import { DEFAULT_PREFS } from "@/lib/preferences";
import { cn } from "@/lib/utils";
import type {
  AccessData,
  AccessibilityPrefs,
  ContextState,
  DiagnosticsData,
  LightboxState,
  Profile,
  ProfileSettingsData,
  ResponseMode,
  TextSizeMode,
  ThemeMode,
} from "@/types";

/* --- Minimal Spotify emblem (clean geometric waves) ---------------------------------- */

function SpotifyMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" className={className}>
      <path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm4.58 14.42a.62.62 0 0 1-.86.21c-2.35-1.43-5.31-1.76-8.8-.96a.62.62 0 0 1-.28-1.22c3.82-.87 7.09-.5 9.73 1.11.3.18.39.57.21.86Zm1.22-2.72a.78.78 0 0 1-1.07.26c-2.69-1.65-6.79-2.13-9.97-1.17a.78.78 0 1 1-.45-1.49c3.63-1.1 8.15-.57 11.23 1.33.37.22.48.7.26 1.07Zm.11-2.83C14.68 8.95 9.36 8.78 6.28 9.71a.94.94 0 0 1-.55-1.79c3.53-1.07 9.41-.86 13.12 1.34a.94.94 0 0 1-.94 1.61Z" />
    </svg>
  );
}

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

function StatusMessage({ text, tone }: { text: string; tone: "" | "ok" | "warn" | "error" }) {
  if (!text) return null;
  const variant =
    tone === "ok" ? "ok" : tone === "warn" ? "warn" : tone === "error" ? "danger" : "default";
  return (
    <Badge variant={variant} role="status" className="py-1">
      <span
        aria-hidden="true"
        className={cn(
          "size-1.5 rounded-full",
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

/* --- Connections Dialog (Sign-in Linking + Spotify Integration Card) ----------------- */

export function ConnectionsDialog({
  open,
  onOpenChange,
  loading,
  loginProviders,
  linkedSignins,
  linkingProvider,
  spotifyEnabled,
  spotifyLinked,
  statusText,
  statusTone,
  disconnecting,
  onLinkProvider,
  onDisconnectSpotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  loading: boolean;
  loginProviders?: { discord?: boolean; google?: boolean };
  linkedSignins?: string[];
  linkingProvider: "discord" | "google" | null;
  spotifyEnabled: boolean;
  spotifyLinked: boolean;
  statusText: string;
  statusTone: "" | "ok" | "warn" | "error";
  disconnecting: boolean;
  onLinkProvider: (provider: "discord" | "google") => void;
  onDisconnectSpotify: () => void;
}) {
  const availableProviders = (["discord", "google"] as const).filter(
    (p) => Boolean(loginProviders?.[p]),
  );
  const linked = linkedSignins ?? [];
  const hasAny = availableProviders.length > 0 || spotifyEnabled;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent closeLabel="Close connections" className="sm:w-[min(35rem,calc(100%-2rem))]">
        <DialogHeader>
          <DialogTitle>Connections</DialogTitle>
          <DialogDescription>
            Link sign-in methods and external services to your isolated profile.
          </DialogDescription>
        </DialogHeader>

        {loading ? (
          <ConnectionsSkeleton />
        ) : hasAny ? (
          <div className="grid gap-3.5">
            {availableProviders.length > 0 ? (
              <section
                aria-labelledby="signins-title"
                className="overflow-hidden rounded-xl border border-border bg-subtle"
              >
                <div className="border-b border-border bg-surface/60 px-4 py-3">
                  <h3 id="signins-title" className="text-xs font-semibold text-muted-foreground">
                    Sign-in methods
                  </h3>
                  {availableProviders.length === 2 && linked.length === 1 ? (
                    <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                      Linking another provider lets both sign-ins open this profile. Any other profile stays separate.
                    </p>
                  ) : null}
                </div>
                <div className="divide-y divide-border">
                  {availableProviders.map((provider) => {
                    const isLinked = linked.includes(provider);
                    const canLink = !isLinked && linked.length === 1;
                    const label = provider === "discord" ? "Discord" : "Google";
                    return (
                      <div
                        key={provider}
                        className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <strong className="text-sm font-semibold text-foreground">{label}</strong>
                            <Badge variant={isLinked ? "ok" : "default"}>
                              <span
                                aria-hidden="true"
                                className={cn(
                                  "size-1.5 rounded-full",
                                  isLinked ? "bg-ok" : "bg-border-strong",
                                )}
                              />
                              <span>{isLinked ? "Connected" : "Available"}</span>
                            </Badge>
                          </div>
                          <p className="mt-0.5 text-xs text-muted-foreground">
                            {isLinked
                              ? `You can sign in to this profile with ${label}.`
                              : `Link your ${label} account to share this profile.`}
                          </p>
                        </div>

                        {canLink ? (
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={linkingProvider !== null}
                            onClick={() => onLinkProvider(provider)}
                          >
                            <span>
                              {linkingProvider === provider ? "Redirecting…" : `Link ${label}`}
                            </span>
                            <ExternalLink className="size-3.5" aria-hidden="true" />
                          </Button>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              </section>
            ) : null}

            {spotifyEnabled ? (
              <section
                aria-labelledby="spotify-title"
                className="overflow-hidden rounded-xl border border-border bg-subtle"
              >
                {/* Card header */}
                <div className="flex items-start justify-between gap-3 border-b border-border bg-surface/60 px-4 py-3.5">
                  <div className="flex min-w-0 items-center gap-3">
                    <div
                      aria-hidden="true"
                      className="grid size-11 shrink-0 place-items-center rounded-xl border border-ok-border bg-ok-tint text-ok"
                    >
                      <SpotifyMark className="size-6" />
                    </div>
                    <div className="min-w-0">
                      <h3 id="spotify-title" className="text-sm font-semibold tracking-tight text-foreground">
                        Spotify
                      </h3>
                      <p className="text-xs text-muted-foreground">Music playback & catalog search</p>
                    </div>
                  </div>

                  <Badge variant={spotifyLinked ? "ok" : "default"} className="shrink-0">
                    <span
                      aria-hidden="true"
                      className={cn("size-1.5 rounded-full", spotifyLinked ? "bg-ok" : "bg-border-strong")}
                    />
                    <span>{spotifyLinked ? "Connected" : "Not connected"}</span>
                  </Badge>
                </div>

                {/* Capabilities */}
                <div className="grid gap-2.5 px-4 py-3.5">
                  <p className="text-xs font-semibold text-muted-foreground">
                    {spotifyLinked ? "Active capabilities" : "What connecting enables"}
                  </p>
                  <ul className="m-0 grid list-none gap-2.5 p-0 text-xs text-foreground">
                    <li className="flex items-start gap-2.5">
                      <span className="mt-0.5 grid size-5 shrink-0 place-items-center rounded-md border border-border bg-surface text-muted-foreground">
                        <Disc3 className="size-3" aria-hidden="true" />
                      </span>
                      <span>
                        <strong className="font-semibold">Playback control</strong>{" "}
                        <span className="text-muted-foreground">
                          — play, pause, skip, queue, and switch active Spotify devices
                        </span>
                      </span>
                    </li>
                    <li className="flex items-start gap-2.5">
                      <span className="mt-0.5 grid size-5 shrink-0 place-items-center rounded-md border border-border bg-surface text-muted-foreground">
                        <ListMusic className="size-3" aria-hidden="true" />
                      </span>
                      <span>
                        <strong className="font-semibold">Library & search</strong>{" "}
                        <span className="text-muted-foreground">
                          — find tracks, albums, artists, and your own playlists
                        </span>
                      </span>
                    </li>
                    <li className="flex items-start gap-2.5">
                      <span className="mt-0.5 grid size-5 shrink-0 place-items-center rounded-md border border-border bg-surface text-muted-foreground">
                        <Lock className="size-3" aria-hidden="true" />
                      </span>
                      <span>
                        <strong className="font-semibold">Per-profile token</strong>{" "}
                        <span className="text-muted-foreground">
                          — scoped only to your profile and revocable in one click
                        </span>
                      </span>
                    </li>
                  </ul>
                </div>

                {/* Action footer */}
                <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border bg-surface/40 px-4 py-3">
                  <span className="text-xs text-muted-foreground">
                    {spotifyLinked
                      ? "Disconnecting immediately removes your stored token."
                      : "Redirects to Spotify to authorize access."}
                  </span>

                  {spotifyLinked ? (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={disconnecting}
                      onClick={onDisconnectSpotify}
                      className="border-error-border text-error-text hover:border-error-text hover:bg-error-tint hover:text-error-text"
                    >
                      <Unlink2 className="size-3.5" aria-hidden="true" />
                      <span>{disconnecting ? "Disconnecting…" : "Disconnect"}</span>
                    </Button>
                  ) : (
                    <a
                      href={`${API}/spotify/start`}
                      className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-lg bg-primary px-4 text-xs font-semibold text-primary-foreground no-underline transition-colors hover:bg-primary-hover"
                    >
                      <span>Connect Spotify</span>
                      <ExternalLink className="size-3.5" aria-hidden="true" />
                    </a>
                  )}
                </div>
              </section>
            ) : null}
          </div>
        ) : (
          <div className="rounded-xl border border-dashed border-border bg-subtle px-4 py-6 text-center text-sm text-muted-foreground">
            No external connections are enabled on this server.
          </div>
        )}

        {statusText ? (
          <div className="mt-3">
            <StatusMessage text={statusText} tone={statusTone} />
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}

/* --- Owner-only Whitelist & User Management Dialog ----------------------------------- */

const shortDateFmt = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
});
const exactDateFmt = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});

function formatRelativeEpoch(epochSec: number | null, fallback: string): { text: string; title: string } {
  if (!epochSec) return { text: fallback, title: fallback };
  const date = new Date(epochSec * 1000);
  const title = exactDateFmt.format(date);
  const diffSec = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (diffSec < 60) return { text: "Just now", title };
  if (diffSec < 3600) return { text: `${Math.floor(diffSec / 60)}m ago`, title };
  if (diffSec < 86400) return { text: `${Math.floor(diffSec / 3600)}h ago`, title };
  if (diffSec < 86400 * 7) return { text: `${Math.floor(diffSec / 86400)}d ago`, title };
  return { text: shortDateFmt.format(date), title };
}

function formatCalendarEpoch(epochSec: number | null, fallback: string): { text: string; title: string } {
  if (!epochSec) return { text: fallback, title: fallback };
  const date = new Date(epochSec * 1000);
  return { text: shortDateFmt.format(date), title: exactDateFmt.format(date) };
}

function SlidingSegmentGroup<T extends string>({
  value,
  options,
  onSelect,
  ariaLabel,
  ariaLabelledBy,
  compact = false,
}: {
  value: T;
  options: readonly { value: T; label: string }[];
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
            "relative z-10 px-2.5 text-xs font-semibold transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-ring",
            compact ? "min-h-9 rounded-md md:min-h-8" : "min-h-10 rounded-lg md:min-h-9",
            value === opt.value
              ? "text-foreground"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {opt.label}
        </button>
      ))}
    </div>
  );
}

export function WhitelistDialog({
  open,
  onOpenChange,
  data,
  loading,
  recentLabels,
  statusText,
  statusTone,
  onAllow,
  onRevoke,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  data: AccessData | null;
  loading: boolean;
  recentLabels: Record<string, string>;
  statusText: string;
  statusTone: "" | "ok" | "warn" | "error";
  onAllow: (provider: "google" | "discord", account: string) => Promise<boolean>;
  onRevoke: (provider: "google" | "discord", target: string) => Promise<boolean>;
}) {
  const [provider, setProvider] = React.useState<"google" | "discord">("google");
  const [account, setAccount] = React.useState("");
  const [submitting, setSubmitting] = React.useState(false);
  const [confirmKey, setConfirmKey] = React.useState<string | null>(null);
  const [revokingKey, setRevokingKey] = React.useState<string | null>(null);
  const [revokeEmail, setRevokeEmail] = React.useState("");
  const [revokingEmail, setRevokingEmail] = React.useState(false);

  React.useEffect(() => {
    if (!data) return;
    if (provider === "google" && !data.providers.google && data.providers.discord) {
      setProvider("discord");
    } else if (provider === "discord" && !data.providers.discord && data.providers.google) {
      setProvider("google");
    }
  }, [data, provider]);

  React.useEffect(() => {
    if (!open) {
      setConfirmKey(null);
      setAccount("");
      setRevokeEmail("");
    }
  }, [open]);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = account.trim();
    if (!cleaned || submitting) return;
    setSubmitting(true);
    try {
      const ok = await onAllow(provider, cleaned);
      if (ok) setAccount("");
    } finally {
      setSubmitting(false);
    }
  };

  const handleRevoke = async (entryProvider: "google" | "discord", target: string, key: string) => {
    setRevokingKey(key);
    try {
      const ok = await onRevoke(entryProvider, target);
      if (ok) setConfirmKey(null);
    } finally {
      setRevokingKey(null);
    }
  };

  const handleRevokeByEmail = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = revokeEmail.trim();
    if (!cleaned || revokingEmail) return;
    setRevokingEmail(true);
    try {
      const ok = await onRevoke("google", cleaned);
      if (ok) setRevokeEmail("");
    } finally {
      setRevokingEmail(false);
    }
  };

  const entries = data?.entries ?? [];
  const bothProviders = Boolean(data?.providers.google && data?.providers.discord);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        closeLabel="Close whitelist"
        className="flex max-h-[86dvh] flex-col overflow-hidden sm:max-h-[min(46rem,86dvh)] sm:w-[min(42rem,calc(100%-2rem))]"
      >
        <DialogHeader className="shrink-0">
          <DialogTitle className="flex items-center gap-2">
            <ShieldCheck className="size-5 text-muted-foreground" aria-hidden="true" />
            <span>Whitelist & users</span>
          </DialogTitle>
          <DialogDescription>
            Approve Google emails or Discord IDs, monitor tester activity, and revoke access instantly.
          </DialogDescription>
        </DialogHeader>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain pb-1 pr-1">
          {loading ? (
            <WhitelistSkeleton />
          ) : data ? (
            <>
              {/* Add person form */}
              <form
                onSubmit={handleAdd}
                className="grid gap-3 rounded-xl border border-border bg-subtle p-3.5"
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
                      setProvider(next);
                      setAccount("");
                    }}
                  />
                ) : null}

                <div className="flex flex-col gap-2 sm:flex-row">
                  <label htmlFor="whitelist-account" className="sr-only">
                    {provider === "google" ? "Google email address" : "Discord user ID"}
                  </label>
                  <input
                    id="whitelist-account"
                    type={provider === "google" ? "email" : "text"}
                    inputMode={provider === "google" ? "email" : "numeric"}
                    autoComplete="off"
                    spellCheck={false}
                    required
                    value={account}
                    onChange={(e) => setAccount(e.target.value)}
                    placeholder={
                      provider === "google"
                        ? "tester@example.com"
                        : "Numeric Discord user ID (e.g. 123456789012345678)"
                    }
                    className="text-field min-h-10 flex-1 rounded-lg border px-3 text-sm text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none"
                  />
                  <Button type="submit" disabled={submitting || !account.trim()} className="shrink-0">
                    <Plus className="size-4" aria-hidden="true" />
                    <span>{submitting ? "Adding…" : "Approve"}</span>
                  </Button>
                </div>

                {statusText ? (
                  <div>
                    <StatusMessage text={statusText} tone={statusTone} />
                  </div>
                ) : null}
              </form>

              {/* Approved list */}
              <section
                aria-labelledby="whitelist-count-label"
                className="overflow-hidden rounded-xl border border-border bg-subtle"
              >
                <div className="flex items-center justify-between gap-2 border-b border-border bg-surface/60 px-4 py-2.5">
                  <h3
                    id="whitelist-count-label"
                    className="text-xs font-semibold text-muted-foreground"
                  >
                    Approved accounts · <span className="tabular-nums text-foreground">{entries.length}</span>
                  </h3>
                  <span className="text-xs text-muted-foreground">
                    Google emails are stored hashed on disk
                  </span>
                </div>

                {entries.length === 0 ? (
                  <p className="px-4 py-6 text-center text-sm text-muted-foreground">
                    No approved accounts found.
                  </p>
                ) : (
                  <ul className="m-0 divide-y divide-border list-none p-0">
                    {entries.map((entry) => {
                      const rowKey = `${entry.provider}:${entry.id}`;
                      const remembered = recentLabels[entry.id];
                      const displayName =
                        entry.label || remembered || (entry.provider === "google" ? "Pending Google invite" : `Discord ${entry.id}`);
                      const shortId =
                        entry.provider === "google"
                          ? `sha256:${entry.id.slice(0, 8)}…${entry.id.slice(-4)}`
                          : entry.id;
                      const initial = (Array.from(displayName)[0] || "?").toUpperCase();
                      const invited = formatCalendarEpoch(entry.invited_at, "Earlier");
                      const joined = formatCalendarEpoch(
                        entry.joined_at,
                        entry.active ? "Earlier" : "Not yet",
                      );
                      const lastSeen = formatRelativeEpoch(entry.last_seen_at, "Never");
                      const lastActTime = formatRelativeEpoch(entry.last_activity_at, "None yet");
                      const lastActText = entry.last_activity
                        ? `${entry.last_activity} · ${lastActTime.text}`
                        : lastActTime.text;
                      const isConfirming = confirmKey === rowKey;
                      const isRevoking = revokingKey === rowKey;

                      return (
                        <li key={rowKey} className="grid gap-2.5 px-4 py-3.5">
                          <div className="flex flex-wrap items-start justify-between gap-2.5">
                            <div className="flex min-w-0 items-center gap-2.5">
                              <span
                                aria-hidden="true"
                                className="grid size-8.5 shrink-0 place-items-center overflow-hidden rounded-lg border border-border-strong bg-elevated text-xs font-semibold text-foreground"
                              >
                                {entry.avatar ? (
                                  <img
                                    src={entry.avatar}
                                    alt=""
                                    width={34}
                                    height={34}
                                    className="size-full object-cover"
                                  />
                                ) : (
                                  initial
                                )}
                              </span>
                              <div className="min-w-0">
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <strong className="truncate text-sm font-semibold text-foreground">
                                    {displayName}
                                  </strong>
                                  <Badge variant="default" className="py-0 text-xs">
                                    {entry.provider === "google" ? "Google" : "Discord"}
                                  </Badge>
                                  {entry.owner ? (
                                    <Badge variant="ok" className="py-0 text-xs">
                                      Owner
                                    </Badge>
                                  ) : !entry.active ? (
                                    <Badge variant="warn" className="py-0 text-xs">
                                      Pending
                                    </Badge>
                                  ) : null}
                                </div>
                                <span className="block truncate font-mono text-xs tabular-nums text-muted-foreground">
                                  {shortId}
                                </span>
                              </div>
                            </div>

                            {!entry.owner ? (
                              <div className="flex shrink-0 items-center gap-1.5">
                                {isConfirming ? (
                                  <>
                                    <Button
                                      variant="ghost"
                                      size="xs"
                                      disabled={isRevoking}
                                      onClick={() => setConfirmKey(null)}
                                    >
                                      Cancel
                                    </Button>
                                    <Button
                                      variant="destructive"
                                      size="xs"
                                      disabled={isRevoking}
                                      onClick={() => handleRevoke(entry.provider, entry.id, rowKey)}
                                    >
                                      {isRevoking ? "Revoking…" : "Confirm revoke"}
                                    </Button>
                                  </>
                                ) : (
                                  <Button
                                    variant="outline"
                                    size="xs"
                                    onClick={() => setConfirmKey(rowKey)}
                                    className="hover:border-error-border hover:bg-error-tint hover:text-error-text"
                                  >
                                    <UserMinus className="size-3.5" aria-hidden="true" />
                                    <span>Revoke</span>
                                  </Button>
                                )}
                              </div>
                            ) : null}
                          </div>

                          {/* 4-metric activity grid */}
                          <dl className="m-0 grid grid-cols-2 gap-x-4 gap-y-2 rounded-lg border border-border/80 bg-surface/65 px-3 py-2 text-xs tabular-nums sm:grid-cols-[1.45fr_0.85fr_0.9fr_0.9fr]">
                            <div className="min-w-0">
                              <dt className="text-xs font-medium text-muted-foreground">
                                Last activity
                              </dt>
                              <dd
                                title={lastActTime.title}
                                className="m-0 mt-0.5 truncate font-medium text-foreground"
                              >
                                {lastActText}
                              </dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="flex items-center gap-1 text-xs font-medium text-muted-foreground">
                                <Clock className="size-3 shrink-0" aria-hidden="true" />
                                <span>Last seen</span>
                              </dt>
                              <dd
                                title={lastSeen.title}
                                className="m-0 mt-0.5 truncate font-medium text-foreground"
                              >
                                {lastSeen.text}
                              </dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="text-xs font-medium text-muted-foreground">
                                Joined
                              </dt>
                              <dd
                                title={joined.title}
                                className="m-0 mt-0.5 truncate font-medium text-foreground"
                              >
                                {joined.text}
                              </dd>
                            </div>
                            <div className="min-w-0">
                              <dt className="text-xs font-medium text-muted-foreground">
                                Invited
                              </dt>
                              <dd
                                title={invited.title}
                                className="m-0 mt-0.5 truncate font-medium text-foreground"
                              >
                                {invited.text}
                              </dd>
                            </div>
                          </dl>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>

              {data.providers.google ? (
                <details className="rounded-xl border border-border bg-subtle px-3.5 py-2.5 text-xs">
                  <summary className="cursor-pointer font-medium text-muted-foreground hover:text-foreground">
                    Revoke a pending Google invite by email address
                  </summary>
                  <form onSubmit={handleRevokeByEmail} className="mt-2.5 flex flex-col gap-2 sm:flex-row">
                    <label htmlFor="revoke-google-email" className="sr-only">
                      Google email to revoke
                    </label>
                    <input
                      id="revoke-google-email"
                      type="email"
                      autoComplete="off"
                      required
                      value={revokeEmail}
                      onChange={(e) => setRevokeEmail(e.target.value)}
                      placeholder="name@example.com"
                      className="text-field min-h-9 flex-1 rounded-lg border px-3 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none"
                    />
                    <Button
                      type="submit"
                      variant="destructive-outline"
                      size="sm"
                      disabled={revokingEmail || !revokeEmail.trim()}
                    >
                      {revokingEmail ? "Revoking…" : "Revoke email"}
                    </Button>
                  </form>
                </details>
              ) : null}
            </>
          ) : (
            <p role="alert" className="text-sm text-error-text">
              {statusText || "Could not load the whitelist."}
            </p>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Accessibility & Display Dialog -------------------------------------------------- */

export function AccessibilityDialog({
  open,
  onOpenChange,
  prefs,
  onChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  prefs: AccessibilityPrefs;
  onChange: (next: AccessibilityPrefs) => void;
}) {
  const themeChoices: { value: ThemeMode; label: string }[] = [
    { value: "system", label: "System" },
    { value: "dark", label: "Dark" },
    { value: "light", label: "Light" },
  ];
  const sizeChoices: { value: TextSizeMode; label: string }[] = [
    { value: "default", label: "Default" },
    { value: "lg", label: "Large" },
    { value: "xl", label: "Extra large" },
  ];
  const responseChoices: { value: ResponseMode; label: string }[] = [
    { value: "streamed", label: "Streamed (word by word)" },
    { value: "blocks", label: "Blocks (section by section)" },
  ];
  const busySendChoices: { value: AccessibilityPrefs["busySendMode"]; label: string }[] = [
    { value: "steer", label: "Steer (interrupt)" },
    { value: "queue", label: "Queue (send next)" },
  ];
  const [notifPerm, setNotifPerm] = React.useState<NotificationPermission | "unsupported">(() =>
    typeof Notification === "undefined" ? "unsupported" : Notification.permission,
  );

  React.useEffect(() => {
    if (open && typeof Notification !== "undefined") {
      setNotifPerm(Notification.permission);
    }
  }, [open]);

  const handleToggleNotifications = async (enabled: boolean) => {
    if (!enabled) {
      onChange({ ...prefs, notifications: false });
      return;
    }
    if (typeof Notification === "undefined") {
      setNotifPerm("unsupported");
      return;
    }
    if (Notification.permission === "granted") {
      setNotifPerm("granted");
      onChange({ ...prefs, notifications: true });
      return;
    }
    if (Notification.permission === "denied") {
      setNotifPerm("denied");
      onChange({ ...prefs, notifications: false });
      return;
    }
    try {
      const result = await Notification.requestPermission();
      setNotifPerm(result);
      onChange({ ...prefs, notifications: result === "granted" });
    } catch {
      onChange({ ...prefs, notifications: false });
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent closeLabel="Close accessibility options">
        <DialogHeader>
          <DialogTitle>Accessibility & display</DialogTitle>
          <DialogDescription>
            Saved on this browser and applied immediately across every screen.
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-4">
          <div className="grid gap-1.5">
            <span id="a11y-theme-label" className="text-xs font-semibold text-muted-foreground">
              Theme
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-theme-label"
              value={prefs.theme}
              options={themeChoices}
              onSelect={(theme) => onChange({ ...prefs, theme })}
            />
          </div>

          <div className="grid gap-1.5">
            <span id="a11y-size-label" className="text-xs font-semibold text-muted-foreground">
              Text size
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-size-label"
              value={prefs.textSize}
              options={sizeChoices}
              onSelect={(textSize) => onChange({ ...prefs, textSize })}
            />
          </div>

          <div className="grid gap-1.5">
            <span id="a11y-response-label" className="text-xs font-semibold text-muted-foreground">
              Response delivery
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-response-label"
              value={prefs.responseMode}
              options={responseChoices}
              onSelect={(responseMode) => onChange({ ...prefs, responseMode })}
            />
            <p className="text-xs text-muted-foreground">
              {prefs.responseMode === "blocks"
                ? "Sections appear smoothly one block at a time once complete."
                : "Words animate in live as the model generates them."}
            </p>
          </div>

          <div className="grid gap-1.5">
            <span id="a11y-busy-send-label" className="text-xs font-semibold text-muted-foreground">
              Sending while replying
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-busy-send-label"
              value={prefs.busySendMode}
              options={busySendChoices}
              onSelect={(busySendMode) => onChange({ ...prefs, busySendMode })}
            />
            <p className="text-xs text-muted-foreground">
              {prefs.busySendMode === "queue"
                ? "New messages wait in a queue and send automatically once the current reply finishes."
                : "New messages stop the current reply and redirect Jarvis immediately."}
            </p>
          </div>

          <div className="grid gap-2">
            {[
              {
                id: "sw-contrast",
                title: "Higher contrast",
                desc: "Sharper borders, stronger focus outlines, and AAA-level text contrast",
                checked: prefs.highContrast,
                disabled: false,
                onToggle: (v: boolean) => onChange({ ...prefs, highContrast: v }),
              },
              {
                id: "sw-motion",
                title: "Reduce motion",
                desc: "Turn off animations, pulses, and smooth scrolling",
                checked: prefs.reduceMotion,
                disabled: false,
                onToggle: (v: boolean) => onChange({ ...prefs, reduceMotion: v }),
              },
              {
                id: "sw-spacing",
                title: "Relaxed reading spacing",
                desc: "Wider line height and letter spacing in replies",
                checked: prefs.relaxedSpacing,
                disabled: false,
                onToggle: (v: boolean) => onChange({ ...prefs, relaxedSpacing: v }),
              },
              {
                id: "sw-links",
                title: "Always underline links",
                desc: "Keep underlines visible on content links without hovering",
                checked: prefs.underlineLinks,
                disabled: false,
                onToggle: (v: boolean) => onChange({ ...prefs, underlineLinks: v }),
              },
              {
                id: "sw-notifications",
                title: "Browser notifications",
                desc:
                  notifPerm === "unsupported"
                    ? "Not supported in this browser"
                    : notifPerm === "denied"
                      ? "Blocked in browser settings — allow notifications for this site to enable"
                      : "Notify when Jarvis finishes a reply while this tab is in the background",
                checked: prefs.notifications && notifPerm === "granted",
                disabled: notifPerm === "unsupported" || notifPerm === "denied",
                onToggle: (v: boolean) => {
                  void handleToggleNotifications(v);
                },
              },
            ].map((row) => (
              <label
                key={row.id}
                htmlFor={row.id}
                className={cn(
                  "flex min-h-13 items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-2.5 transition-colors",
                  row.disabled
                    ? "cursor-not-allowed opacity-60"
                    : "cursor-pointer hover:border-border-strong hover:bg-hover",
                )}
              >
                <span className="grid gap-0.5">
                  <strong className="text-sm font-semibold text-foreground">{row.title}</strong>
                  <small className="text-xs leading-snug text-muted-foreground">{row.desc}</small>
                </span>
                <Switch
                  id={row.id}
                  checked={row.checked}
                  disabled={row.disabled}
                  onCheckedChange={row.onToggle}
                />
              </label>
            ))}
          </div>

          <div className="flex justify-end border-t border-border pt-2">
            <Button variant="ghost" size="sm" onClick={() => onChange({ ...DEFAULT_PREFS })}>
              <RotateCcw className="size-3.5" aria-hidden="true" />
              <span>Reset to defaults</span>
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Profile Settings Dialog (Focused on Persona & Curated Top 2F / 2M Voices) ------- */

const GRADE_ORDER = ["A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D+", "D", "D-", "F+", "F"];

function gradeRank(grade?: string): number {
  const idx = GRADE_ORDER.indexOf((grade || "").toUpperCase());
  return idx === -1 ? 99 : idx;
}

function cleanVoiceAbout(raw?: string): string {
  if (!raw) return "";
  return raw
    .replace(/;\s*the default\.?$/i, ".")
    .replace(/\s+/g, " ")
    .trim();
}

function curateVoices(
  all: ProfileSettingsData["voices"],
  currentVoice: string,
): { voice: ProfileSettingsData["voices"][number]; genderLabel: string }[] {
  const isFemale = (v: ProfileSettingsData["voices"][number]) =>
    /\bfemale\b/i.test(v.group || "") || /^kokoro:[ab]f_/i.test(v.id);
  const isMale = (v: ProfileSettingsData["voices"][number]) =>
    /\bmale\b/i.test(v.group || "") && !isFemale(v);

  const pickTopTwo = (list: ProfileSettingsData["voices"]) => {
    const sorted = list.slice().sort((a, b) => gradeRank(a.grade) - gradeRank(b.grade));
    const top = sorted.slice(0, 2);
    const active = list.find((v) => v.id === currentVoice);
    if (active && !top.some((v) => v.id === active.id)) {
      return [active, ...top.slice(0, 1)];
    }
    return top;
  };

  const curated = [
    ...pickTopTwo(all.filter(isFemale)).map((voice) => ({ voice, genderLabel: "Female" })),
    ...pickTopTwo(all.filter(isMale)).map((voice) => ({ voice, genderLabel: "Male" })),
  ];

  // Fallback: always preserve an active voice outside female/male groups (e.g. Piper)
  const active = all.find((v) => v.id === currentVoice);
  if (active && !curated.some((c) => c.voice.id === active.id)) {
    curated.unshift({ voice: active, genderLabel: active.group || "Voice" });
    if (curated.length > 4) curated.pop();
  }
  if (curated.length === 0 && all.length > 0) {
    return all.slice(0, 4).map((voice) => ({ voice, genderLabel: voice.group || "Voice" }));
  }
  return curated;
}

export function ProfileSettingsDialog({
  open,
  onOpenChange,
  data,
  previewVoiceId,
  previewLoadingVoiceId,
  onSave,
  onTogglePreview,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  data: ProfileSettingsData | null;
  previewVoiceId: string | null;
  previewLoadingVoiceId: string | null;
  onSave: (payload: { personality: string; voice: string }) => Promise<void>;
  onTogglePreview: (voiceId: string) => void;
}) {
  const [personality, setPersonality] = React.useState("");
  const [voice, setVoice] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [savedFlash, setSavedFlash] = React.useState(false);
  const [status, setStatus] = React.useState<{ text: string; tone: "" | "ok" | "warn" | "error" }>({
    text: "",
    tone: "",
  });

  React.useEffect(() => {
    if (data) {
      setPersonality(data.personality);
      setVoice(data.voice || "kokoro:af_heart");
      setStatus({ text: "", tone: "" });
      setSavedFlash(false);
    }
  }, [data]);

  const savedVoice = data ? data.voice || "kokoro:af_heart" : "";
  const dirty =
    data !== null &&
    (personality !== data.personality || voice !== savedVoice);

  const curated = React.useMemo(
    () => curateVoices(data?.voices || [], data?.voice || "kokoro:af_heart"),
    [data?.voices, data?.voice],
  );
  const voiceIds = React.useMemo(() => curated.map((c) => c.voice.id), [curated]);
  const selectedVoiceIdx = voiceIds.indexOf(voice);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setStatus({ text: "Saving settings…", tone: "" });
    try {
      await onSave({ personality, voice });
      setStatus({ text: "Saved for your next reply", tone: "ok" });
      setSavedFlash(true);
      window.setTimeout(() => setSavedFlash(false), 2000);
    } catch (err) {
      setStatus({ text: err instanceof Error ? err.message : "Could not save settings.", tone: "error" });
    } finally {
      setSaving(false);
    }
  };

  const shownStatus = status.text
    ? status
    : dirty
      ? { text: "Unsaved changes", tone: "warn" as const }
      : { text: "", tone: "" as const };

  const renderVoiceCard = (
    v: ProfileSettingsData["voices"][number],
    genderLabel: string,
    idx: number,
  ) => {
    const selected = voice === v.id;
    const tabStop = selected || (selectedVoiceIdx === -1 && idx === 0);
    const isDefault = v.id === "kokoro:af_heart" || /the default/i.test(v.about || "");
    const isPlaying = previewVoiceId === v.id;
    const isLoading = previewLoadingVoiceId === v.id;
    const canPreview = v.id.startsWith("kokoro:");
    const accent = (v.group || "").replace(/\s*(female|male)$/i, "").trim();
    const description = cleanVoiceAbout(v.about);

    const selectVoice = (nextId: string) => {
      setVoice(nextId);
      if (status.tone === "ok") setStatus({ text: "", tone: "" });
    };

    return (
      <div key={v.id} className="relative flex">
        <button
          type="button"
          role="radio"
          tabIndex={tabStop ? 0 : -1}
          aria-checked={selected}
          onClick={() => selectVoice(v.id)}
          onKeyDown={(e) => handleRadioKeyDown(e, voiceIds, idx, selectVoice)}
          className={cn(
            "group flex h-full w-full cursor-pointer flex-col gap-2 rounded-xl border p-3 text-left transition-[color,background-color,border-color,box-shadow,transform] duration-150 motion-safe:active:scale-[0.99] focus-visible:outline-2 focus-visible:outline-ring",
            canPreview && "pr-12",
            selected
              ? "border-foreground/45 bg-elevated shadow-xs"
              : "border-border bg-subtle hover:border-border-strong hover:bg-hover",
          )}
        >
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                aria-hidden="true"
                className={cn(
                  "inline-grid size-4 shrink-0 place-items-center rounded-full border transition-colors",
                  selected
                    ? "border-primary bg-primary text-primary-foreground"
                    : "border-border-strong bg-surface",
                )}
              >
                {selected ? <Check className="size-2.5 stroke-[3]" /> : null}
              </span>
              <strong className="text-sm font-semibold text-foreground">{v.name}</strong>
              {isDefault ? (
                <span className="rounded-full border border-border-strong bg-surface px-1.5 py-0.5 text-xs font-medium leading-none text-muted-foreground">
                  Default
                </span>
              ) : null}
            </div>
            <span className="mt-0.5 block pl-5.5 text-xs text-muted-foreground">
              {accent ? `${accent} · ${genderLabel}` : genderLabel}
            </span>
          </div>

          {description ? (
            <p className="m-0 text-xs leading-snug text-muted-foreground">{description}</p>
          ) : null}
        </button>

        {canPreview ? (
          <button
            type="button"
            disabled={isLoading}
            aria-label={isPlaying ? `Stop ${v.name} preview` : `Preview ${v.name} voice`}
            title={isPlaying ? "Stop preview" : `Preview ${v.name}`}
            onClick={() => onTogglePreview(v.id)}
            className={cn(
              "absolute right-2.5 top-2.5 inline-grid size-9 shrink-0 place-items-center rounded-lg border transition-colors md:size-8",
              isPlaying
                ? "border-accent-border bg-primary text-primary-foreground"
                : "border-border bg-surface text-muted-foreground hover:border-border-strong hover:text-foreground",
            )}
          >
            {isPlaying ? (
              <Square className="size-3 fill-current" aria-hidden="true" />
            ) : (
              <Play className="size-3 fill-current translate-x-[0.5px]" aria-hidden="true" />
            )}
          </button>
        ) : null}
      </div>
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        closeLabel="Close profile settings"
        className="sm:w-[min(35rem,calc(100%-2rem))]"
      >
        <DialogHeader>
          <DialogTitle>Profile settings</DialogTitle>
          <DialogDescription>
            Customize Jarvis’s personality and spoken voice.
          </DialogDescription>
        </DialogHeader>

        {!data ? (
          <ProfileFormSkeleton />
        ) : (
          <form onSubmit={handleSubmit} className="grid gap-3.5">
            <div className="grid gap-1.5">
              <div className="flex items-baseline justify-between gap-2">
                <label htmlFor="personality" className="text-xs font-semibold text-muted-foreground">
                  Personality
                </label>
                <span
                  className={cn(
                    "text-xs tabular-nums text-muted-foreground",
                    personality.length >= 3600 && "font-semibold text-warn",
                  )}
                >
                  {numberFormat.format(personality.length)} / {numberFormat.format(MAX_PERSONALITY_LEN)}
                </span>
              </div>
              <textarea
                id="personality"
                rows={3}
                maxLength={MAX_PERSONALITY_LEN}
                autoComplete="off"
                value={personality}
                onChange={(e) => {
                  setPersonality(e.target.value);
                  if (status.tone === "ok") setStatus({ text: "", tone: "" });
                }}
                dir="auto"
                className="text-field min-h-20 w-full resize-y rounded-lg border px-3 py-2 text-sm text-foreground focus:outline-none focus-visible:outline-none"
              />
            </div>

            <div className="grid gap-2">
              <div className="flex items-baseline justify-between gap-2">
                <span id="voice-picker-label" className="text-xs font-semibold text-muted-foreground">
                  Spoken voice
                </span>
                {curated.some((item) => item.voice.id.startsWith("kokoro:")) ? (
                  <span className="text-xs text-muted-foreground">
                    Click play to sample a voice
                  </span>
                ) : null}
              </div>

              <div
                role="radiogroup"
                aria-labelledby="voice-picker-label"
                className="grid gap-2 sm:grid-cols-2"
              >
                {curated.map((item, idx) => renderVoiceCard(item.voice, item.genderLabel, idx))}
              </div>
            </div>

            <div className="mt-1 flex flex-wrap items-center gap-3 border-t border-border pt-3">
              <Button type="submit" disabled={!data || saving}>
                {savedFlash ? (
                  <>
                    <Check className="size-4" aria-hidden="true" />
                    <span>Saved</span>
                  </>
                ) : saving ? (
                  "Saving…"
                ) : (
                  "Save settings"
                )}
              </Button>
              <StatusMessage text={shownStatus.text} tone={shownStatus.tone} />
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

/* --- Diagnostics Dialog -------------------------------------------------------------- */

function FactRow({
  label,
  value,
  tone,
  numeric,
  sub,
  meter,
}: {
  label: string;
  value: string;
  tone?: "good" | "bad";
  numeric?: boolean;
  sub?: string;
  meter?: { value: number; max: number } | null;
}) {
  const pct = meter && meter.max > 0 ? Math.min(100, Math.round((meter.value / meter.max) * 100)) : null;
  return (
    <div className="grid gap-1 border-b border-border py-2.5 last:border-b-0 sm:grid-cols-[10rem_minmax(0,1fr)] sm:items-start sm:gap-4">
      <dt className="text-xs font-medium text-muted-foreground sm:pt-0.5 sm:text-sm">{label}</dt>
      <dd className="m-0 grid gap-1 break-words text-sm text-foreground">
        <span
          className={cn(
            "inline-flex items-center gap-2",
            numeric && "tabular-nums",
            tone === "good" && "font-medium text-ok",
            tone === "bad" && "font-medium text-error-text",
          )}
        >
          {tone ? (
            <span
              aria-hidden="true"
              className={cn("size-2 shrink-0 rounded-full", tone === "good" ? "bg-ok" : "bg-error-text")}
            />
          ) : null}
          <span>{value}</span>
        </span>
        {sub ? <span className="text-xs text-muted-foreground">{sub}</span> : null}
        {pct !== null ? (
          <div className="h-1.5 w-full overflow-hidden rounded-full bg-track" aria-hidden="true">
            <div
              className={cn("h-full rounded-full", tone === "bad" ? "bg-error-text" : "bg-primary")}
              style={{ width: `${pct}%` }}
            />
          </div>
        ) : null}
      </dd>
    </div>
  );
}

export function DiagnosticsDialog({
  open,
  onOpenChange,
  data,
  errorText,
  contextState,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  data: DiagnosticsData | null;
  errorText: string;
  contextState: ContextState | null;
}) {
  const capitalize = (w: string) => (w ? w[0].toUpperCase() + w.slice(1) : "Unknown");
  const recordedList = (items: (string | false | undefined)[]) => {
    const kept = items.filter((x): x is string => Boolean(x));
    const phrase = kept.length > 1 ? `${kept.slice(0, -1).join(", ")} and ${kept.at(-1)}` : kept.join("");
    return phrase.charAt(0).toUpperCase() + phrase.slice(1);
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        closeLabel="Close diagnostics"
        className="flex max-h-[84dvh] flex-col overflow-hidden sm:max-h-[min(44rem,84dvh)]"
      >
        <DialogHeader className="shrink-0">
          <DialogTitle>Diagnostics</DialogTitle>
          <DialogDescription>Live service, model, and host telemetry.</DialogDescription>
        </DialogHeader>

        <div className="relative flex min-h-0 flex-1 flex-col">
          <div
            tabIndex={0}
            aria-label="Diagnostic details"
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain pr-1 focus-visible:-outline-offset-2"
          >
            {data ? (
              <dl className="m-0 border-t border-border pb-6">
              <FactRow
                label="Model"
                value={data.model.reachable ? data.model.name || "Unknown" : "Unreachable"}
                tone={data.model.reachable ? undefined : "bad"}
              />
              <FactRow
                label="Model state"
                value={
                  data.model.reachable
                    ? `${capitalize(data.model.state)}, answered in ${data.model.latency_ms ?? 0}${NBSP}ms`
                    : "The model server isn’t answering."
                }
                tone={
                  !data.model.reachable || data.model.state === "failed"
                    ? "bad"
                    : data.model.state === "loaded"
                      ? "good"
                      : undefined
                }
                numeric={data.model.reachable}
              />
              {data.model.context ? (
                <FactRow
                  label="Context window"
                  value={`${contextState?.window ? `${contextState.estimated && contextState.used > 0 ? "~" : ""}${numberFormat.format(contextState.used)} / ` : ""}${numberFormat.format(data.model.context)} tokens`}
                  numeric
                />
              ) : null}
              <FactRow
                label="Vision"
                value={data.model.vision ? "Available" : "Unavailable"}
                tone={data.model.vision ? "good" : undefined}
              />
              <FactRow
                label="Requests"
                value={`${data.line.running} of ${data.line.slots} running, ${data.line.waiting} waiting`}
                numeric
              />
              <FactRow
                label="Your request"
                value={
                  data.line.mine_running
                    ? "Running now"
                    : data.line.place
                      ? `Number ${data.line.place} in line`
                      : "None"
                }
                numeric={Boolean(data.line.place)}
              />
              {data.line.last?.reply_s !== undefined ? (
                <FactRow label="Your last reply" value={describeTimings(data.line.last)} numeric />
              ) : null}
              <FactRow
                label="Speech to text"
                value={data.speech.transcribe ? "Available" : "Unavailable"}
                tone={data.speech.transcribe ? "good" : "bad"}
              />
              <FactRow
                label="Spoken replies"
                value={data.speech.speak ? "Available" : "Unavailable"}
                tone={data.speech.speak ? "good" : "bad"}
              />

              {data.hardware?.cpu ? (
                <FactRow
                  label="CPU"
                  value={
                    typeof data.hardware.cpu.percent === "number"
                      ? `${data.hardware.cpu.percent.toFixed(1)}%${typeof data.hardware.cpu.temp_c === "number" ? ` · ${Math.round(data.hardware.cpu.temp_c)}${NBSP}°C` : ""}`
                      : data.hardware.cpu.name || "Available"
                  }
                  numeric={typeof data.hardware.cpu.percent === "number"}
                  tone={
                    typeof data.hardware.cpu.percent === "number" && data.hardware.cpu.percent >= 90
                      ? "bad"
                      : undefined
                  }
                  sub={[
                    typeof data.hardware.cpu.percent === "number" ? data.hardware.cpu.name : "",
                    [
                      data.hardware.cpu.cores ? `${data.hardware.cpu.cores}${NBSP}cores` : "",
                      data.hardware.cpu.threads ? `${data.hardware.cpu.threads}${NBSP}threads` : "",
                    ]
                      .filter(Boolean)
                      .join(", "),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                  meter={
                    typeof data.hardware.cpu.percent === "number"
                      ? { value: data.hardware.cpu.percent, max: 100 }
                      : null
                  }
                />
              ) : null}

              {data.hardware?.ram?.total ? (
                <FactRow
                  label="RAM"
                  value={
                    typeof data.hardware.ram.used === "number"
                      ? `${formatGiB(data.hardware.ram.used)} of ${formatGiB(data.hardware.ram.total)} (${Math.round((data.hardware.ram.used / data.hardware.ram.total) * 100)}%)`
                      : formatGiB(data.hardware.ram.total)
                  }
                  numeric
                  tone={
                    typeof data.hardware.ram.used === "number" &&
                    (data.hardware.ram.used / data.hardware.ram.total) * 100 >= 90
                      ? "bad"
                      : undefined
                  }
                  meter={
                    typeof data.hardware.ram.used === "number"
                      ? { value: data.hardware.ram.used, max: data.hardware.ram.total }
                      : null
                  }
                />
              ) : null}

              {data.hardware?.gpu ? (
                <>
                  <FactRow
                    label="GPU"
                    value={
                      typeof data.hardware.gpu.percent === "number"
                        ? `${data.hardware.gpu.percent}%${typeof data.hardware.gpu.temp_c === "number" ? ` · ${Math.round(data.hardware.gpu.temp_c)}${NBSP}°C` : ""}`
                        : data.hardware.gpu.name || "Available"
                    }
                    numeric={typeof data.hardware.gpu.percent === "number"}
                    tone={
                      typeof data.hardware.gpu.percent === "number" && data.hardware.gpu.percent >= 90
                        ? "bad"
                        : undefined
                    }
                    sub={typeof data.hardware.gpu.percent === "number" ? data.hardware.gpu.name || "" : ""}
                    meter={
                      typeof data.hardware.gpu.percent === "number"
                        ? { value: data.hardware.gpu.percent, max: 100 }
                        : null
                    }
                  />
                  {data.hardware.gpu.vram_total ? (
                    <FactRow
                      label="VRAM"
                      value={
                        typeof data.hardware.gpu.vram_used === "number"
                          ? `${formatGiB(data.hardware.gpu.vram_used)} of ${formatGiB(data.hardware.gpu.vram_total)} (${Math.round((data.hardware.gpu.vram_used / data.hardware.gpu.vram_total) * 100)}%)`
                          : formatGiB(data.hardware.gpu.vram_total)
                      }
                      numeric
                      meter={
                        typeof data.hardware.gpu.vram_used === "number"
                          ? { value: data.hardware.gpu.vram_used, max: data.hardware.gpu.vram_total }
                          : null
                      }
                    />
                  ) : null}
                </>
              ) : null}

              {data.workspace ? (
                <FactRow
                  label="Workspace"
                  value={
                    data.workspace.used === null
                      ? `${formatDiskSize(data.workspace.size)}, mounted when needed`
                      : `${formatDiskSize(data.workspace.used)} of ${formatDiskSize(data.workspace.size)} used`
                  }
                  numeric
                  meter={
                    data.workspace.used === null
                      ? null
                      : { value: data.workspace.used, max: data.workspace.size }
                  }
                />
              ) : null}

              <FactRow
                label="Recorded"
                value={recordedList([
                  "messages",
                  data.recorded.images && "attached images",
                  "replies",
                  "steps",
                  data.recorded.speech && "voice recordings",
                  data.recorded.speech && "spoken replies",
                ])}
              />
              <FactRow label="Terms of use" value={`Accepted, version ${data.terms}`} />
              <FactRow label="Jarvis version" value={data.version} />
            </dl>
          ) : errorText ? (
            <p role="alert" className="text-sm text-error-text">
              {errorText}
            </p>
            ) : (
              <DiagnosticsSkeleton />
            )}
          </div>
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 bottom-0 h-6 bg-gradient-to-t from-surface to-transparent"
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Mobile Chat Options Bottom Sheet ------------------------------------------------ */

export function MobileOptionsDialog({
  open,
  onOpenChange,
  profile,
  speakReplies,
  coding,
  busy,
  contextState,
  responseMode,
  onToggleSpeak,
  onToggleCoding,
  onChangeResponseMode,
  onOpenAccessibility,
  onOpenDiagnostics,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  profile: Profile;
  speakReplies: boolean;
  coding: boolean;
  busy: boolean;
  contextState: ContextState | null;
  responseMode: ResponseMode;
  onToggleSpeak: () => void;
  onToggleCoding: () => void;
  onChangeResponseMode: (mode: ResponseMode) => void;
  onOpenAccessibility: () => void;
  onOpenDiagnostics: () => void;
}) {
  const ctxPct =
    contextState?.window
      ? Math.min(100, Math.round((contextState.used / contextState.window) * 100))
      : 0;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent closeLabel="Close chat options">
        <DialogHeader>
          <DialogTitle>Chat options</DialogTitle>
          <DialogDescription>Configure reply modes, delivery style, and context usage.</DialogDescription>
        </DialogHeader>

        <div className="grid gap-2.5">
          {profile.speech ? (
            <label
              htmlFor="sheet-sw-speak"
              className="flex min-h-14 cursor-pointer items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-2.5"
            >
              <span className="grid gap-0.5">
                <strong className="text-sm font-semibold text-foreground">Speak replies</strong>
                <small className="text-xs text-muted-foreground">
                  Read new Jarvis replies aloud automatically
                </small>
              </span>
              <Switch id="sheet-sw-speak" checked={speakReplies} onCheckedChange={onToggleSpeak} />
            </label>
          ) : null}

          {profile.sandbox ? (
            <label
              htmlFor="sheet-sw-coding"
              className="flex min-h-14 cursor-pointer items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-2.5"
            >
              <span className="grid gap-0.5">
                <strong className="text-sm font-semibold text-foreground">Coding mode</strong>
                <small className="text-xs text-muted-foreground">
                  Sandboxed shell and workspace editing tools
                </small>
              </span>
              <Switch
                id="sheet-sw-coding"
                checked={coding}
                disabled={busy}
                onCheckedChange={onToggleCoding}
              />
            </label>
          ) : null}

          <div className="grid gap-1.5 rounded-xl border border-border bg-subtle px-3.5 py-2.5">
            <span id="sheet-resp-label" className="text-xs font-semibold text-muted-foreground">
              Response delivery
            </span>
            <div
              role="radiogroup"
              aria-labelledby="sheet-resp-label"
              className="grid grid-cols-2 gap-1 rounded-lg border border-border bg-background/40 p-1"
            >
              {(
                [
                  { value: "streamed", label: "Streamed" },
                  { value: "blocks", label: "Blocks" },
                ] as const
              ).map((c, idx, arr) => (
                <button
                  key={c.value}
                  type="button"
                  role="radio"
                  tabIndex={responseMode === c.value ? 0 : -1}
                  aria-checked={responseMode === c.value}
                  onClick={() => onChangeResponseMode(c.value)}
                  onKeyDown={(e) =>
                    handleRadioKeyDown(
                      e,
                      arr.map((o) => o.value),
                      idx,
                      onChangeResponseMode,
                    )
                  }
                  className={cn(
                    "min-h-10 rounded-md border px-2 text-xs font-semibold transition-colors md:min-h-8.5",
                    responseMode === c.value
                      ? "border-border bg-elevated text-foreground shadow-xs"
                      : "border-transparent text-muted-foreground hover:text-foreground",
                  )}
                >
                  {c.label}
                </button>
              ))}
            </div>
          </div>

          {contextState?.window ? (
            <div className="flex min-h-14 items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-2.5">
              <div className="grid gap-0.5">
                <strong className="text-sm font-semibold text-foreground">Context window</strong>
                <small className="text-xs tabular-nums text-muted-foreground">
                  {contextState.estimated && contextState.used > 0 ? "~" : ""}
                  {numberFormat.format(contextState.used)} / {numberFormat.format(contextState.window)}{" "}
                  tokens{contextState.used > 0 ? ` (${ctxPct}%)` : ""}
                </small>
              </div>
              <span className="h-1.5 w-16 overflow-hidden rounded-full bg-track" aria-hidden="true">
                <span
                  className={cn(
                    "block h-full rounded-full",
                    ctxPct >= 90 ? "bg-error-text" : ctxPct >= 75 ? "bg-warn" : "bg-primary",
                  )}
                  style={{ width: `${ctxPct}%` }}
                />
              </span>
            </div>
          ) : null}

          <div className="mt-1 grid grid-cols-2 gap-2">
            <Button
              variant="secondary"
              onClick={() => {
                onOpenChange(false);
                onOpenAccessibility();
              }}
            >
              Accessibility
            </Button>
            <Button
              variant="secondary"
              onClick={() => {
                onOpenChange(false);
                onOpenDiagnostics();
              }}
            >
              Diagnostics
            </Button>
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
  title: string;
  body: string;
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
          <p role="status" className="mb-3 text-sm text-error-text break-words">
            {errorText}
          </p>
        ) : null}
        <div className="mt-2 flex flex-wrap justify-end gap-2">
          <Button variant="secondary" disabled={busy} onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button variant="destructive" disabled={busy} onClick={onConfirm}>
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
              className="text-field min-h-11 w-full rounded-lg border px-3 font-mono text-sm text-foreground focus:outline-none focus-visible:outline-none"
            />
          </div>
          {errorText ? (
            <p role="status" className="text-sm text-error-text break-words">
              {errorText}
            </p>
          ) : null}
          <div className="flex flex-wrap justify-end gap-2">
            <Button variant="secondary" disabled={busy} onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={busy}>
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
        closeLabel="Close image preview"
        className="w-fit max-w-[min(94vw,72rem)] bg-background p-3 sm:max-w-[min(94vw,72rem)] sm:p-4"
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
          <div className="grid gap-3">
            <div className="flex flex-wrap items-center justify-between gap-2 pe-10">
              <div className="flex min-w-0 items-center gap-2">
                {hasMultiple ? (
                  <span className="shrink-0 rounded-full border border-border bg-subtle px-2 py-0.5 text-xs font-semibold tabular-nums text-muted-foreground">
                    {index + 1} / {items.length}
                  </span>
                ) : null}
                <span
                  dir="auto"
                  className="truncate text-start text-sm font-medium text-foreground"
                >
                  {active.caption || active.alt || "Preview"}
                </span>
              </div>

              <div className="flex items-center gap-1">
                {hasMultiple ? (
                  <>
                    <button
                      type="button"
                      aria-label="Previous image"
                      title="Previous image (Left arrow)"
                      onClick={() => onChangeIndex((index - 1 + items.length) % items.length)}
                      className="inline-grid size-8 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
                    >
                      <ChevronLeft className="size-4" aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label="Next image"
                      title="Next image (Right arrow)"
                      onClick={() => onChangeIndex((index + 1) % items.length)}
                      className="inline-grid size-8 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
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
                  className="inline-grid size-8 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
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
                  className="inline-grid size-8 place-items-center rounded-lg border border-border bg-subtle text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
                >
                  <Download className="size-4" aria-hidden="true" />
                </button>
              </div>
            </div>

            <div
              className={cn(
                "overflow-auto rounded-lg bg-surface",
                zoomed ? "max-h-[78dvh] max-w-[88vw]" : "flex max-h-[78dvh] items-center justify-center",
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
                    : "max-h-[76dvh] max-w-full cursor-zoom-in object-contain",
                )}
              />
            </div>
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
