import * as React from "react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Clock,
  Copy,
  Disc3,
  Download,
  ExternalLink,
  ListMusic,
  Lock,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  Unlink2,
  UserMinus,
  UserRound,
  X,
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
  WhitelistSkeleton,
} from "@/components/ui/skeleton";
import { ProfileLoadNotice, ProfileLoading } from "@/components/ui/profile-load";
import { Switch } from "@/components/ui/switch";
import { DevicesSection } from "@/components/DevicesView";
import { approvalsOf, PROVIDER_NAME } from "@/lib/access";
import { failureText } from "@/lib/connection";
import {
  API,
  MAX_PERSONALITY_LEN,
  NBSP,
  describeTimings,
  formatDiskSize,
  formatDiskQuota,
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
    <Badge variant={variant} role={tone === "error" ? "alert" : "status"} className="py-1">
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

        <div className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5">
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
                          <div className="flex flex-wrap items-center gap-2">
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
                            className="hit-expand-sm min-h-9"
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
                <div className="flex flex-wrap items-center justify-between gap-2.5 border-b border-border bg-surface/60 px-4 py-3.5">
                  <div className="flex min-w-0 items-center gap-3">
                    <div
                      aria-hidden="true"
                      className="grid size-10 shrink-0 place-items-center rounded-xl border border-ok-border bg-ok-tint text-ok sm:size-11"
                    >
                      <SpotifyMark className="size-5.5 sm:size-6" />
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
                      className="hit-expand-sm min-h-9 border-error-border text-error-text hover:border-error-text hover:bg-error-tint hover:text-error-text"
                    >
                      <Unlink2 className="size-3.5" aria-hidden="true" />
                      <span>{disconnecting ? "Disconnecting…" : "Disconnect"}</span>
                    </Button>
                  ) : (
                    <a
                      href={`${API}/spotify/start`}
                      className="inline-flex min-h-9.5 items-center justify-center gap-1.5 rounded-lg bg-primary px-4 text-xs font-semibold text-primary-foreground no-underline transition-colors hover:bg-primary-hover"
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

        {loading ? null : <DevicesSection />}

        {statusText ? (
          <div className="mt-3">
            <StatusMessage text={statusText} tone={statusTone} />
          </div>
        ) : null}
        </div>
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
/** The exact date and time, on the clock chosen in Accessibility (applyPrefs keeps it on the root). */
function exactDate(date: Date): string {
  const hourCycle = document.documentElement.dataset.timeFormat === "24h" ? "h23" : "h12";
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short", hourCycle }).format(date);
}

function formatRelativeEpoch(epochSec: number | null, fallback: string): { text: string; title: string } {
  if (!epochSec) return { text: fallback, title: fallback };
  const date = new Date(epochSec * 1000);
  const title = exactDate(date);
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
  return { text: shortDateFmt.format(date), title: exactDate(date) };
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
            compact ? "min-h-8.5 rounded-md md:min-h-8" : "min-h-9 rounded-lg",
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

export function WhitelistDialog({
  open,
  onOpenChange,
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
  open: boolean;
  onOpenChange: (open: boolean) => void;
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
  const [confirmKey, setConfirmKey] = React.useState<string | null>(null);
  const [revokingKey, setRevokingKey] = React.useState<string | null>(null);
  const [revokeEmail, setRevokeEmail] = React.useState("");
  const [revokeHint, setRevokeHint] = React.useState("");
  const [revokingEmail, setRevokingEmail] = React.useState(false);
  const [statusFilter, setStatusFilter] = React.useState<"all" | "active" | "pending">("all");
  const [searchQuery, setSearchQuery] = React.useState("");
  const [copiedId, setCopiedId] = React.useState<string | null>(null);
  const [failedAvatars, setFailedAvatars] = React.useState<Record<string, boolean>>({});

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
      setFormHint("");
      setRevokeEmail("");
      setRevokeHint("");
      setStatusFilter("all");
      setSearchQuery("");
      setCopiedId(null);
    }
  }, [open]);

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
    setSubmitting(true);
    try {
      const ok = await onAllow(provider, cleaned);
      if (ok) {
        setAccount("");
        setFormHint("");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleRevoke = async (
    entryProvider: "google" | "discord",
    target: string,
    key: string,
    displayLabel: string,
  ) => {
    setRevokingKey(key);
    try {
      const ok = await onRevoke(entryProvider, target, displayLabel);
      if (ok) setConfirmKey(null);
    } finally {
      setRevokingKey(null);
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
    setRevokingEmail(true);
    try {
      const ok = await onRevoke("google", cleaned, cleaned.toLowerCase());
      if (ok) {
        setRevokeEmail("");
        setRevokeHint("");
      }
    } finally {
      setRevokingEmail(false);
    }
  };

  const handleCopyId = async (id: string) => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(id);
      setCopiedId(id);
      window.setTimeout(() => {
        setCopiedId((cur) => (cur === id ? null : cur));
      }, 1800);
    } catch {
      // Clipboard blocked
    }
  };

  const entries = data?.entries ?? [];
  const bothProviders = Boolean(data?.providers.google && data?.providers.discord);
  const activeCount = entries.filter((e) => e.active).length;
  const pendingCount = entries.length - activeCount;
  const showFilterTabs = activeCount > 0 && pendingCount > 0;
  const showSearch = entries.length > 3;

  const filteredEntries = React.useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return entries.filter((entry) => {
      if (statusFilter === "active" && !entry.active) return false;
      if (statusFilter === "pending" && entry.active) return false;
      if (!q) return true;
      return (
        entry.label.toLowerCase().includes(q) ||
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
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        closeLabel="Close whitelist"
        className="flex max-h-[88dvh] flex-col overflow-hidden sm:max-h-[min(48rem,86dvh)] sm:w-[min(42rem,calc(100%-2rem))]"
      >
        <DialogHeader className="shrink-0">
          <DialogTitle className="flex items-center gap-2">
            <ShieldCheck className="size-4.5 text-muted-foreground sm:size-5" aria-hidden="true" />
            <span>Whitelist & users</span>
          </DialogTitle>
          <DialogDescription>
            Approve Google emails or Discord IDs, monitor tester activity, and revoke access instantly.
          </DialogDescription>
        </DialogHeader>

        {statusText ? (
          <div className="mb-3 flex shrink-0 items-center justify-between gap-2 rounded-xl border border-border bg-subtle px-3 py-2">
            <div className="min-w-0 flex-1">
              <StatusMessage text={statusText} tone={statusTone} />
            </div>
            <button
              type="button"
              onClick={onDismissStatus}
              aria-label="Dismiss status message"
              className="hit-expand inline-grid size-6.5 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-hover hover:text-foreground"
            >
              <X className="size-3.5" aria-hidden="true" />
            </button>
          </div>
        ) : null}

        <div className="min-h-0 flex-1 space-y-3.5 overflow-x-hidden overflow-y-auto overscroll-contain pb-1 pr-0.5">
          {loading ? (
            <WhitelistSkeleton />
          ) : data ? (
            <>
              {/* Add person form */}
              <form
                noValidate
                onSubmit={handleAdd}
                className="grid gap-2.5 rounded-xl border border-border bg-subtle p-3"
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
                      setFormHint("");
                    }}
                  />
                ) : (
                  <span className="text-xs font-semibold text-muted-foreground">
                    {provider === "google" ? "Approve Google email" : "Approve Discord user ID"}
                  </span>
                )}

                <div className="flex flex-col gap-2 sm:flex-row">
                  <label htmlFor="whitelist-account" className="sr-only">
                    {provider === "google" ? "Google email address" : "Discord user ID"}
                  </label>
                  <input
                    id="whitelist-account"
                    name="account"
                    type={provider === "google" ? "email" : "text"}
                    inputMode={provider === "google" ? "email" : "numeric"}
                    autoComplete="off"
                    spellCheck={false}
                    value={account}
                    onChange={(e) => {
                      setAccount(e.target.value);
                      if (formHint) setFormHint("");
                    }}
                    placeholder={
                      provider === "google"
                        ? "tester@example.com"
                        : "Discord user ID (e.g. 123456789012345678)"
                    }
                    className="jarvis-field min-h-10 flex-1 rounded-lg border px-3 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none sm:text-sm"
                  />
                  <Button type="submit" disabled={submitting || !account.trim()} className="min-h-10 shrink-0">
                    <Plus className="size-4" aria-hidden="true" />
                    <span>{submitting ? "Adding…" : "Approve"}</span>
                  </Button>
                </div>

                {formHint ? (
                  <p role="alert" className="text-xs text-error-text">
                    {formHint}
                  </p>
                ) : null}
              </form>

              {/* Approved list */}
              <section
                aria-labelledby="whitelist-count-label"
                className="overflow-hidden rounded-xl border border-border bg-subtle"
              >
                <div className="flex flex-col gap-2 border-b border-border bg-surface/60 px-3.5 py-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <div className="min-w-0">
                      <h3
                        id="whitelist-count-label"
                        className="text-xs font-semibold text-foreground"
                      >
                        People with access ·{" "}
                        <span className="tabular-nums">{entries.length}</span>
                      </h3>
                      <p className="mt-0.5 text-xs tabular-nums text-muted-foreground">
                        {activeCount} active
                        {pendingCount > 0 ? ` · ${pendingCount} pending` : ""}
                        {data.providers.google ? " · Google emails hashed on disk" : ""}
                      </p>
                    </div>
                    <Button
                      variant="ghost"
                      size="icon"
                      disabled={refreshing}
                      onClick={onRefresh}
                      aria-label="Refresh whitelist"
                      title="Refresh whitelist"
                      className="hit-expand size-8 shrink-0"
                    >
                      <RefreshCw
                        className={cn("size-3.5", refreshing && "animate-spin")}
                        aria-hidden="true"
                      />
                    </Button>
                  </div>

                  {showFilterTabs || showSearch ? (
                    <div className="flex flex-wrap items-center gap-2">
                      {showFilterTabs ? (
                        <div
                          role="group"
                          aria-label="Filter accounts by status"
                          className="inline-flex items-center gap-0.5 rounded-lg border border-border bg-background/60 p-0.5"
                        >
                          {(
                            [
                              { value: "all", label: `All (${entries.length})` },
                              { value: "active", label: `Active (${activeCount})` },
                              { value: "pending", label: `Pending (${pendingCount})` },
                            ] as const
                          ).map((tab) => {
                            const active = statusFilter === tab.value;
                            return (
                              <button
                                key={tab.value}
                                type="button"
                                aria-pressed={active}
                                onClick={() => setStatusFilter(tab.value)}
                                className={cn(
                                  "hit-expand-sm min-h-7 rounded-md px-2 text-xs font-medium tabular-nums transition-colors",
                                  active
                                    ? "bg-elevated font-semibold text-foreground shadow-xs"
                                    : "text-muted-foreground hover:text-foreground",
                                )}
                              >
                                {tab.label}
                              </button>
                            );
                          })}
                        </div>
                      ) : null}

                      {showSearch ? (
                        <label className="composer-field flex min-w-0 flex-1 basis-40 items-center gap-1.5 rounded-lg border px-2.5 sm:max-w-56">
                          <Search
                            className="pointer-events-none size-3.5 shrink-0 text-muted-foreground"
                            aria-hidden="true"
                          />
                          <input
                            type="search"
                            name="filter"
                            value={searchQuery}
                            onChange={(e) => setSearchQuery(e.target.value)}
                            placeholder="Filter name or ID…"
                            aria-label="Filter people with access"
                            className="search-input min-h-8 w-full min-w-0 border-0 bg-transparent text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none sm:text-xs"
                          />
                        </label>
                      ) : null}
                    </div>
                  ) : null}
                </div>

                <p className="sr-only" aria-live="polite">
                  {copiedId ? "ID copied." : ""}
                </p>
                {entries.length === 0 ? (
                  <p className="px-4 py-6 text-center text-sm text-muted-foreground">
                    Nobody has access yet. Approve a Google email or Discord ID above to invite someone.
                  </p>
                ) : filteredEntries.length === 0 ? (
                  <p className="px-4 py-5 text-center text-xs text-muted-foreground">
                    No accounts match your filter.
                  </p>
                ) : (
                  <ul className="m-0 divide-y divide-border list-none p-0">
                    {filteredEntries.map((entry) => {
                      const rowKey = `${entry.provider}:${entry.id}`;
                      const approvals = approvalsOf(entry);
                      const remembered = approvals.map((a) => recentLabels[a.id]).find(Boolean);
                      const displayName =
                        entry.label ||
                        remembered ||
                        (entry.active ? "Unnamed account" : `${PROVIDER_NAME[entry.provider]} invite`);
                      // Google first, the same order as the approval IDs under the name.
                      const signIns = (["google", "discord"] as const).filter((name) =>
                        entry.active
                          ? (entry.linked_providers ?? []).includes(name)
                          : approvals.some((a) => a.provider === name),
                      );
                      const invited = formatCalendarEpoch(entry.invited_at, "Earlier");
                      const joined = formatCalendarEpoch(
                        entry.joined_at,
                        entry.active ? "Earlier" : "Not yet",
                      );
                      const lastSeen = formatRelativeEpoch(entry.last_seen_at, "Never");
                      const lastActTime = formatRelativeEpoch(entry.last_activity_at, "None yet");
                      const isConfirming = confirmKey === rowKey;
                      const isRevoking = revokingKey === rowKey;
                      const showAvatar = Boolean(entry.avatar && !failedAvatars[rowKey]);
                      const named = Boolean(entry.label || remembered);
                      const approvalWords = approvals
                        .map((a) => (a.provider === "google" ? "Google email" : "Discord ID"))
                        .join(" and ");

                      return (
                        <li key={rowKey} className="flex min-w-0 flex-col gap-2.5 px-3.5 py-3">
                          <div className="flex min-w-0 items-start justify-between gap-2">
                            <div className="flex min-w-0 flex-1 items-start gap-2.5">
                              <span
                                aria-hidden="true"
                                className="grid size-8 shrink-0 place-items-center overflow-hidden rounded-lg border border-border-strong bg-elevated text-xs font-semibold text-foreground sm:size-8.5"
                              >
                                {showAvatar ? (
                                  <img
                                    src={entry.avatar}
                                    alt=""
                                    width={34}
                                    height={34}
                                    onError={() =>
                                      setFailedAvatars((prev) => ({ ...prev, [rowKey]: true }))
                                    }
                                    className="size-full object-cover"
                                  />
                                ) : named ? (
                                  (Array.from(displayName)[0] || "?").toUpperCase()
                                ) : (
                                  <UserRound className="size-4 text-muted-foreground" aria-hidden="true" />
                                )}
                              </span>
                              <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <strong className="min-w-0 truncate text-[0.875rem] font-semibold text-foreground">
                                    {displayName}
                                  </strong>
                                  {signIns.map((name) => (
                                    <Badge key={name} variant="default" className="py-0 text-xs">
                                      {PROVIDER_NAME[name]}
                                    </Badge>
                                  ))}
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
                                <ul
                                  aria-label={`Approvals for ${displayName}`}
                                  className="m-0 mt-0.5 flex list-none flex-wrap items-center gap-x-3 gap-y-0.5 p-0"
                                >
                                  {approvals.map((approval) => {
                                    const shortId =
                                      approval.provider === "google"
                                        ? `sha256:${approval.id.slice(0, 8)}…${approval.id.slice(-4)}`
                                        : approval.id;
                                    return (
                                      <li key={approval.provider} className="flex min-w-0 items-center gap-1">
                                        {approvals.length > 1 ? (
                                          <span className="shrink-0 text-xs text-muted-foreground">
                                            {PROVIDER_NAME[approval.provider]}
                                          </span>
                                        ) : null}
                                        <span
                                          translate="no"
                                          className="min-w-0 truncate font-mono text-xs tabular-nums text-muted-foreground"
                                        >
                                          {shortId}
                                        </span>
                                        <button
                                          type="button"
                                          onClick={() => void handleCopyId(approval.id)}
                                          aria-label={`Copy ${PROVIDER_NAME[approval.provider]} ID for ${displayName}`}
                                          title="Copy ID"
                                          className="hit-expand inline-grid size-6 shrink-0 place-items-center rounded text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                                        >
                                          {copiedId === approval.id ? (
                                            <Check className="size-3.5 text-ok" aria-hidden="true" />
                                          ) : (
                                            <Copy className="size-3.5" aria-hidden="true" />
                                          )}
                                        </button>
                                      </li>
                                    );
                                  })}
                                </ul>
                              </div>
                            </div>

                            {!entry.owner && !isConfirming ? (
                              <Button
                                variant="outline"
                                size="xs"
                                onClick={() => setConfirmKey(rowKey)}
                                className="hit-expand-sm min-h-8 shrink-0 px-2.5 hover:border-error-border hover:bg-error-tint hover:text-error-text sm:min-h-7 sm:px-2"
                              >
                                <UserMinus className="size-3.5" aria-hidden="true" />
                                <span>Revoke</span>
                              </Button>
                            ) : null}
                          </div>

                          {isConfirming ? (
                            <div
                              role="group"
                              aria-label={`Revoke access for ${displayName}`}
                              className="flex flex-col gap-2 rounded-lg border border-error-border bg-error-tint px-3 py-2.5"
                            >
                              <p className="text-xs leading-snug text-foreground">
                                Revoke access for <strong>{displayName}</strong>?{" "}
                                {approvals.length > 1
                                  ? `This removes their ${approvalWords} and ends every session now.`
                                  : "Their sessions end now."}
                              </p>
                              <div className="flex items-center justify-end gap-2">
                                <Button
                                  variant="ghost"
                                  size="xs"
                                  autoFocus
                                  disabled={isRevoking}
                                  onClick={() => setConfirmKey(null)}
                                  className="min-h-8 px-3 sm:min-h-7"
                                >
                                  Cancel
                                </Button>
                                <Button
                                  variant="destructive"
                                  size="xs"
                                  disabled={isRevoking}
                                  onClick={() =>
                                    void handleRevoke(entry.provider, entry.id, rowKey, displayName)
                                  }
                                  className="min-h-8 px-3 sm:min-h-7"
                                >
                                  {isRevoking ? "Revoking…" : "Revoke access"}
                                </Button>
                              </div>
                            </div>
                          ) : null}

                          {entry.active ? (
                            <div className="grid gap-1.5 text-xs tabular-nums sm:pl-11">
                              <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5">
                                <span className="font-medium text-foreground">
                                  {entry.last_activity || "Signed in"}
                                </span>
                                <span title={lastActTime.title} className="text-muted-foreground">
                                  {lastActTime.text}
                                </span>
                              </div>
                              <dl className="m-0 grid grid-cols-3 gap-x-2">
                                <div className="min-w-0">
                                  <dt className="flex items-center gap-1 text-muted-foreground">
                                    <Clock className="size-3 shrink-0" aria-hidden="true" />
                                    <span className="truncate">Seen</span>
                                  </dt>
                                  <dd
                                    title={lastSeen.title}
                                    className="m-0 mt-0.5 truncate font-medium text-foreground"
                                  >
                                    {lastSeen.text}
                                  </dd>
                                </div>
                                <div className="min-w-0">
                                  <dt className="truncate text-muted-foreground">Joined</dt>
                                  <dd
                                    title={joined.title}
                                    className="m-0 mt-0.5 truncate font-medium text-foreground"
                                  >
                                    {joined.text}
                                  </dd>
                                </div>
                                <div className="min-w-0">
                                  <dt className="truncate text-muted-foreground">Invited</dt>
                                  <dd
                                    title={invited.title}
                                    className="m-0 mt-0.5 truncate font-medium text-foreground"
                                  >
                                    {invited.text}
                                  </dd>
                                </div>
                              </dl>
                            </div>
                          ) : (
                            <p
                              title={invited.title}
                              className="text-xs tabular-nums text-muted-foreground sm:pl-11"
                            >
                              Invited {invited.text} · Waiting for first sign-in
                            </p>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>

              {data.providers.google ? (
                <details className="rounded-xl border border-border bg-subtle px-3.5 py-2.5 text-xs">
                  <summary className="flex min-h-9 cursor-pointer items-center font-medium text-muted-foreground hover:text-foreground sm:min-h-7">
                    Revoke a pending Google invite by email address
                  </summary>
                  <form noValidate onSubmit={handleRevokeByEmail} className="mt-2.5 grid gap-2">
                    <div className="flex flex-col gap-2 sm:flex-row">
                      <label htmlFor="revoke-google-email" className="sr-only">
                        Google email to revoke
                      </label>
                      <input
                        id="revoke-google-email"
                        name="revoke-email"
                        type="email"
                        autoComplete="off"
                        value={revokeEmail}
                        onChange={(e) => {
                          setRevokeEmail(e.target.value);
                          if (revokeHint) setRevokeHint("");
                        }}
                        placeholder="name@example.com"
                        className="jarvis-field min-h-10 flex-1 rounded-lg border px-3 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none sm:min-h-9 sm:text-xs"
                      />
                      <Button
                        type="submit"
                        variant="destructive-outline"
                        size="sm"
                        disabled={revokingEmail || !revokeEmail.trim()}
                        className="min-h-9.5 sm:min-h-9"
                      >
                        {revokingEmail ? "Revoking…" : "Revoke email"}
                      </Button>
                    </div>
                    {revokeHint ? (
                      <p role="alert" className="text-xs text-error-text">
                        {revokeHint}
                      </p>
                    ) : null}
                  </form>
                </details>
              ) : null}
            </>
          ) : (
            <div className="flex flex-col items-start gap-3 rounded-xl border border-border bg-subtle p-4">
              <p role="alert" className="text-sm text-error-text">
                {statusText || "Could not load the whitelist."}
              </p>
              <Button variant="outline" size="sm" disabled={refreshing} onClick={onRefresh}>
                <RefreshCw className={cn("size-3.5", refreshing && "animate-spin")} aria-hidden="true" />
                <span>Try again</span>
              </Button>
            </div>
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
  const responseChoices: { value: ResponseMode; label: string; shortLabel: string }[] = [
    { value: "streamed", label: "Streamed (word by word)", shortLabel: "Streamed" },
    { value: "blocks", label: "Blocks (section by section)", shortLabel: "Blocks" },
  ];
  const timeFormatChoices: { value: AccessibilityPrefs["timeFormat"]; label: string; shortLabel: string }[] = [
    { value: "12h", label: "12-hour (4:54 PM)", shortLabel: "12-hour" },
    { value: "24h", label: "24-hour (16:54)", shortLabel: "24-hour" },
  ];
  const busySendChoices: { value: AccessibilityPrefs["busySendMode"]; label: string; shortLabel: string }[] = [
    { value: "steer", label: "Steer (join this reply)", shortLabel: "Steer" },
    { value: "queue", label: "Queue (send after it)", shortLabel: "Queue" },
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

        <div className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5">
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
              Enter while replying
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-busy-send-label"
              value={prefs.busySendMode}
              options={busySendChoices}
              onSelect={(busySendMode) => onChange({ ...prefs, busySendMode })}
            />
            <p className="text-xs text-muted-foreground">
              {prefs.busySendMode === "queue"
                ? "Enter queues your message to send once the reply finishes. Ctrl+Enter adds it to the reply instead."
                : "Enter adds your message to the reply; Jarvis reads it before its next step. Ctrl+Enter queues it for after the reply."}
            </p>
          </div>

          <div className="grid gap-1.5">
            <span id="a11y-time-format-label" className="text-xs font-semibold text-muted-foreground">
              Time format
            </span>
            <SlidingSegmentGroup
              ariaLabelledBy="a11y-time-format-label"
              value={prefs.timeFormat}
              options={timeFormatChoices}
              onSelect={(timeFormat) => onChange({ ...prefs, timeFormat })}
            />
            <p className="text-xs text-muted-foreground">
              Choose how timestamps appear in chat and your workspace.
            </p>
          </div>

          <div className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-subtle">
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
                  "flex min-h-12 items-center justify-between gap-3 px-3.5 py-2.5 transition-colors",
                  row.disabled
                    ? "cursor-not-allowed opacity-60"
                    : "cursor-pointer hover:bg-hover/60",
                )}
              >
                <span className="grid gap-0.5">
                  <strong className="text-[0.875rem] font-semibold text-foreground">{row.title}</strong>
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
            <Button variant="ghost" size="sm" onClick={() => onChange({ ...DEFAULT_PREFS })} className="hit-expand-sm min-h-8.5">
              <RotateCcw className="size-3.5" aria-hidden="true" />
              <span>Reset to defaults</span>
            </Button>
          </div>
        </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/* --- Profile Settings Dialog (Persona + Link to Dedicated Voice Catalogue) ----------- */

export function ProfileSettingsDialog({
  open,
  onOpenChange,
  data,
  profileError,
  onRetry,
  onSave,
  onOpenVoices,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  data: ProfileSettingsData | null;
  profileError: string;
  onRetry: () => void;
  onSave: (payload: { personality: string }) => Promise<void>;
  onOpenVoices: () => void;
}) {
  const [draft, setDraft] = React.useState<string | null>(null);
  const [confirmClose, setConfirmClose] = React.useState(false);
  const [saving, setSaving] = React.useState(false);
  const [savedFlash, setSavedFlash] = React.useState(false);
  const [status, setStatus] = React.useState<{ text: string; tone: "" | "ok" | "warn" | "error" }>({
    text: "",
    tone: "",
  });
  const flashTimerRef = React.useRef<number | null>(null);

  React.useEffect(() => {
    return () => {
      if (flashTimerRef.current !== null) {
        window.clearTimeout(flashTimerRef.current);
      }
    };
  }, []);

  const savedVoice = data ? data.voice || "kokoro:af_heart" : "";
  const personality = draft ?? data?.personality ?? "";
  const dirty = draft !== null && personality !== data?.personality;
  const closeState = React.useRef({ dirty, saving, confirmClose });
  React.useLayoutEffect(() => {
    closeState.current = { dirty, saving, confirmClose };
  }, [dirty, saving, confirmClose]);

  const dismiss = React.useCallback((next: boolean) => {
    const state = closeState.current;
    if (next || state.saving) return;
    if (state.confirmClose) {
      setConfirmClose(false);
    } else if (state.dirty) {
      setConfirmClose(true);
    } else {
      setDraft(null);
      onOpenChange(false);
    }
  }, [onOpenChange]);
  const activeVoice = (data?.voices || []).find((v) => v.id === savedVoice) || null;
  const fallbackVoice = data?.fallback_voice
    ? (data.voices || []).find((v) => v.id === data.fallback_voice) || null
    : null;

  const save = async (closeAfter: boolean) => {
    if (!dirty || saving) return;
    setSaving(true);
    setStatus({ text: "Saving settings…", tone: "" });
    try {
      await onSave({ personality: personality.trim() });
      setDraft(null);
      if (closeAfter) {
        setConfirmClose(false);
        setStatus({ text: "", tone: "" });
        onOpenChange(false);
        return;
      }
      setStatus({ text: "Saved for your next reply", tone: "ok" });
      setSavedFlash(true);
      if (flashTimerRef.current !== null) {
        window.clearTimeout(flashTimerRef.current);
      }
      flashTimerRef.current = window.setTimeout(() => {
        setSavedFlash(false);
        flashTimerRef.current = null;
      }, 2000);
    } catch (err) {
      setStatus({ text: failureText(err, "Could not save settings."), tone: "error" });
    } finally {
      setSaving(false);
    }
  };

  const shownStatus = status.text
    ? status
    : dirty
      ? { text: "Unsaved changes", tone: "warn" as const }
      : { text: "", tone: "" as const };

  return (
    <Dialog open={open} onOpenChange={dismiss}>
      <DialogContent
        closeLabel="Close profile settings"
        showClose={!confirmClose}
        className="sm:w-[min(34rem,calc(100%-2rem))]"
      >
        <DialogHeader>
          <DialogTitle>{confirmClose ? "Save personality changes?" : "Profile settings"}</DialogTitle>
          <DialogDescription>
            {confirmClose ? "Your changes apply to future replies after you save." : "Customize Jarvis’s personality and manage your spoken voice."}
          </DialogDescription>
        </DialogHeader>

        <div className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5">
          {profileError ? <ProfileLoadNotice error={profileError} stale={Boolean(data)} onRetry={onRetry} /> : null}
          {confirmClose ? (
            <div className="grid gap-3">
              <StatusMessage text={status.text} tone={status.tone} />
              <div className="flex flex-wrap justify-end gap-2">
                <Button autoFocus variant="outline" disabled={saving} onClick={() => setConfirmClose(false)}>Keep editing</Button>
                <Button variant="destructive-outline" disabled={saving} onClick={() => {
                  setDraft(null);
                  setConfirmClose(false);
                  setStatus({ text: "", tone: "" });
                  onOpenChange(false);
                }}>Discard</Button>
                <Button disabled={saving} onClick={() => void save(true)}>{saving ? "Saving…" : "Save and close"}</Button>
              </div>
            </div>
          ) : !data ? (
            profileError ? null : (
              <ProfileLoading label="Loading profile settings">
                <div className="h-32 rounded-lg bg-subtle motion-safe:animate-[pulse_900ms_ease-in-out_2]" />
              </ProfileLoading>
            )
          ) : (
            <form onSubmit={(event) => { event.preventDefault(); void save(false); }} className="grid gap-4">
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
                  rows={4}
                  maxLength={MAX_PERSONALITY_LEN}
                  autoComplete="off"
                  value={personality}
                  disabled={saving}
                  onChange={(e) => {
                    const value = e.target.value;
                    setDraft(value === data.personality ? null : value);
                    setStatus({ text: "", tone: "" });
                    setSavedFlash(false);
                  }}
                  dir="auto"
                  className="jarvis-field min-h-24 w-full resize-y rounded-lg border px-3 py-2 text-base text-foreground focus:outline-none focus-visible:outline-none sm:text-sm"
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-3">
                <div className="min-w-0">
                  <span className="block text-xs font-semibold text-muted-foreground">
                    Spoken voice
                  </span>
                  <div className="mt-0.5 flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-sm">
                    <strong className="font-semibold text-foreground">
                      {activeVoice ? activeVoice.name : "Heart"}
                    </strong>
                    <span className="text-xs text-muted-foreground">
                      · Fallback: {fallbackVoice ? fallbackVoice.name : "Automatic"}
                    </span>
                  </div>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={saving}
                  onClick={onOpenVoices}
                  className="min-h-9 pointer-coarse:min-h-10"
                >
                  Open Voices
                </Button>
              </div>

              <div className="mt-1 flex flex-wrap items-center gap-3 border-t border-border pt-3">
                <Button type="submit" disabled={!dirty || saving} className="min-h-10">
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
        </div>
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
            className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-1 focus-visible:-outline-offset-2"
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
                value={
                  data.speech.transcribe
                    ? data.speech.transcribe_model || "Available"
                    : "Unavailable"
                }
                tone={data.speech.transcribe ? "good" : "bad"}
                sub={
                  data.speech.transcribe && data.speech.transcribe_fallback
                    ? `Fallback: ${data.speech.transcribe_fallback}`
                    : undefined
                }
              />
              <FactRow
                label="Speech"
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
                      : `${formatDiskQuota(data.workspace.used, data.workspace.size, " of ")} used`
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
  contextState,
  responseMode,
  onToggleSpeak,
  onChangeResponseMode,
  onOpenAccessibility,
  onOpenDiagnostics,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  profile: Profile;
  speakReplies: boolean;
  contextState: ContextState | null;
  responseMode: ResponseMode;
  onToggleSpeak: () => void;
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

        <div className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5">
        <div className="grid gap-3">
          {profile.speech ? (
            <div className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-subtle">
              {profile.speech ? (
                <label
                  htmlFor="sheet-sw-speak"
                  className="flex min-h-13 cursor-pointer items-center justify-between gap-3 px-3.5 py-2.5 transition-colors hover:bg-hover/60"
                >
                  <span className="grid gap-0.5">
                    <strong className="text-[0.875rem] font-semibold text-foreground">Speak replies</strong>
                    <small className="text-xs text-muted-foreground">
                      Read new Jarvis replies aloud automatically
                    </small>
                  </span>
                  <Switch id="sheet-sw-speak" checked={speakReplies} onCheckedChange={onToggleSpeak} />
                </label>
              ) : null}

            </div>
          ) : null}

          <div className="grid gap-1.5">
            <span id="sheet-resp-label" className="text-xs font-semibold text-muted-foreground">
              Response delivery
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

          {contextState?.window ? (
            <div className="flex min-h-12 items-center justify-between gap-3 rounded-xl border border-border bg-subtle px-3.5 py-2.5">
              <div className="grid gap-0.5">
                <strong className="text-[0.875rem] font-semibold text-foreground">Context window</strong>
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

          <div className="grid grid-cols-2 gap-2">
            <Button
              variant="secondary"
              onClick={() => {
                onOpenChange(false);
                onOpenAccessibility();
              }}
              className="min-h-9.5 text-xs"
            >
              Accessibility
            </Button>
            <Button
              variant="secondary"
              onClick={() => {
                onOpenChange(false);
                onOpenDiagnostics();
              }}
              className="min-h-9.5 text-xs"
            >
              Diagnostics
            </Button>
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
          <p role="alert" className="mb-3 text-sm text-error-text break-words">
            {errorText}
          </p>
        ) : null}
        <div className="mt-2 grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:justify-end">
          <Button variant="secondary" disabled={busy} onClick={() => onOpenChange(false)} className="min-h-10">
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
              className="jarvis-field min-h-10 w-full rounded-lg border px-3 font-mono text-base text-foreground focus:outline-none focus-visible:outline-none sm:text-sm"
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
