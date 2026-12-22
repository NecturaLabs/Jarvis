import * as React from "react";
import { flushSync } from "react-dom";
import * as Tabs from "@radix-ui/react-tabs";
import { Activity, Check, ChevronLeft, ChevronRight, CircleUserRound, Gauge, LogOut, MessageSquare, Palette, Sparkles } from "lucide-react";
import { DevicesSection } from "@/components/DevicesView";
import { SlidingSegmentGroup, StatusMessage } from "@/components/Dialogs";
import { DiagnosticsSettings, type DiagnosticsProps } from "@/components/DiagnosticsSettings";
import { PersonalUsage } from "@/components/UsageView";
import { Button, buttonVariants } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { PersonAvatar, roleOf } from "@/components/ui/person-avatar";
import { ProfileLoadNotice, ProfileLoading } from "@/components/ui/profile-load";
import { Switch } from "@/components/ui/switch";
import { API, MAX_PERSONALITY_LEN, numberFormat } from "@/lib/api";
import { failureText } from "@/lib/connection";
import { DEFAULT_PREFS, notifyPermission } from "@/lib/preferences";
import type { AccessibilityPrefs, Profile, ProfileSettingsData } from "@/types";

export type SettingsTab = "account" | "personality" | "appearance" | "chat" | "usage" | "diagnostics";

/** The sections one person has: only a profile with a workspace has a personality, and only a tester
    limits of their own to read (the owner sees everyone's on the Usage page). */
export function settingsTabsFor({ owner, local, sandbox }: Pick<Profile, "owner" | "local" | "sandbox">): SettingsTab[] {
  return [
    "account",
    ...(sandbox ? ["personality"] as const : []),
    "appearance",
    "chat",
    ...(!owner && !local ? ["usage"] as const : []),
    "diagnostics",
  ];
}

const TABS: Record<SettingsTab, { name: string; Icon: typeof Gauge }> = {
  account: { name: "Account", Icon: CircleUserRound },
  personality: { name: "Personality", Icon: Sparkles },
  appearance: { name: "Appearance", Icon: Palette },
  chat: { name: "Chat", Icon: MessageSquare },
  usage: { name: "Usage", Icon: Gauge },
  diagnostics: { name: "Diagnostics", Icon: Activity },
};

type Prefs = { prefs: AccessibilityPrefs; onChange: (next: AccessibilityPrefs) => void };

/** Rows that belong together, under their name. */
function SettingGroup({ title, children }: { title?: string; children: React.ReactNode }) {
  return (
    <section>
      {title ? <h4 className="setting-group">{title}</h4> : null}
      <div>{children}</div>
    </section>
  );
}

/** One setting: its name and what it does on one side, its control on the other. */
function SettingRow({ id, name, about, children }: {
  id: string;
  name: string;
  about?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="setting-row">
      <div className="min-w-0">
        <label id={`${id}-name`} htmlFor={id} className="setting-name">{name}</label>
        {about ? <p id={`${id}-about`} className="setting-about">{about}</p> : null}
      </div>
      {children}
    </div>
  );
}

function SwitchRow({ id, name, about, checked, disabled, onToggle }: {
  id: string;
  name: string;
  about?: string;
  checked: boolean;
  disabled?: boolean;
  onToggle: (next: boolean) => void;
}) {
  return (
    <SettingRow id={id} name={name} about={about}>
      <Switch id={id} checked={checked} disabled={disabled} onCheckedChange={onToggle}
        aria-describedby={about ? `${id}-about` : undefined} />
    </SettingRow>
  );
}

function ChoiceRow<T extends string>({ id, name, about, value, options, onSelect }: {
  id: string;
  name: string;
  about?: string;
  value: T;
  options: readonly { value: T; label: string }[];
  onSelect: (next: T) => void;
}) {
  return (
    <SettingRow id={id} name={name} about={about}>
      <div className="setting-choice">
        <SlidingSegmentGroup compact ariaLabelledBy={`${id}-name`} value={value} options={options} onSelect={onSelect} />
      </div>
    </SettingRow>
  );
}

const APPEARANCE = ["theme", "textSize", "highContrast", "reduceMotion", "relaxedSpacing", "underlineLinks"] as const;

function AppearanceSettings({ prefs, onChange }: Prefs) {
  const changed = APPEARANCE.some((key) => prefs[key] !== DEFAULT_PREFS[key]);
  const reset = () => onChange({
    ...prefs,
    ...Object.fromEntries(APPEARANCE.map((key) => [key, DEFAULT_PREFS[key]])),
  });
  return (
    <div className="settings-groups">
      <SettingGroup title="Display">
      <ChoiceRow id="set-theme" name="Theme" value={prefs.theme} onSelect={(theme) => onChange({ ...prefs, theme })}
        options={[{ value: "system", label: "System" }, { value: "light", label: "Light" }, { value: "dark", label: "Dark" }]} />
      <ChoiceRow id="set-size" name="Text size" value={prefs.textSize} onSelect={(textSize) => onChange({ ...prefs, textSize })}
        options={[{ value: "default", label: "Default" }, { value: "lg", label: "Large" }, { value: "xl", label: "Larger" }]} />
      </SettingGroup>
      <SettingGroup title="Reading and motion">
      <SwitchRow id="set-contrast" name="Higher contrast" checked={prefs.highContrast}
        onToggle={(highContrast) => onChange({ ...prefs, highContrast })} />
      <SwitchRow id="set-motion" name="Reduce motion" checked={prefs.reduceMotion}
        onToggle={(reduceMotion) => onChange({ ...prefs, reduceMotion })} />
      <SwitchRow id="set-spacing" name="Wider line spacing in replies" checked={prefs.relaxedSpacing}
        onToggle={(relaxedSpacing) => onChange({ ...prefs, relaxedSpacing })} />
      <SwitchRow id="set-links" name="Underline links" checked={prefs.underlineLinks}
        onToggle={(underlineLinks) => onChange({ ...prefs, underlineLinks })} />
      </SettingGroup>
      {changed ? <Button variant="ghost" size="sm" className="justify-self-end" onClick={reset}>Reset appearance</Button> : null}
    </div>
  );
}

function ChatSettings({ prefs, onChange }: Prefs) {
  const [permission, setPermission] = React.useState(notifyPermission);
  const notify = async (on: boolean) => {
    let allowed = notifyPermission();
    if (on && allowed === "default") allowed = await Notification.requestPermission().catch(() => "default" as const);
    setPermission(allowed);
    // A browser that refuses them says nothing about the account's other browsers.
    if (!on || allowed === "granted") onChange({ ...prefs, notifications: on });
  };
  return (
    <div className="settings-groups">
      <SettingGroup title="Replies">
      <ChoiceRow id="set-replies" name="Show replies" value={prefs.responseMode}
        about={prefs.responseMode === "blocks" ? "A section at a time, once it is complete." : "Word by word, as Jarvis writes."}
        onSelect={(responseMode) => onChange({ ...prefs, responseMode })}
        options={[{ value: "streamed", label: "Streamed" }, { value: "blocks", label: "Blocks" }]} />
      <ChoiceRow id="set-follow" name="Speaking during a reply" value={prefs.busySendMode}
        about={prefs.busySendMode === "queue" ? "A hands-free request waits for the reply to finish." : "A hands-free request joins the reply at its next step."}
        onSelect={(busySendMode) => onChange({ ...prefs, busySendMode })}
        options={[{ value: "steer", label: "Steer" }, { value: "queue", label: "Queue" }]} />
      </SettingGroup>
      <SettingGroup title="Time and notifications">
      <ChoiceRow id="set-clock" name="Time Format" value={prefs.timeFormat} onSelect={(timeFormat) => onChange({ ...prefs, timeFormat })}
        options={[{ value: "12h", label: "4:54 PM" }, { value: "24h", label: "16:54" }]} />
      <SwitchRow id="set-notify" name="Notify me when a reply is ready"
        about={permission === "unsupported" ? "This browser has no notifications."
          : permission === "denied" ? "Your browser blocks notifications from this site. Allow them in its settings first."
            : "Only while this tab is in the background."}
        checked={prefs.notifications && permission === "granted"}
        disabled={permission === "unsupported" || permission === "denied"} onToggle={(on) => void notify(on)} />
      </SettingGroup>
    </div>
  );
}

export interface ConnectionsProps {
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
}

export interface AccountProps extends ConnectionsProps {
  profile: Pick<Profile, "name" | "avatar" | "owner" | "local" | "sandbox">;
  /** Absent in the local preview, where nobody signs in. */
  onSignOut?: () => void;
}

/** One account Jarvis can use: what it is for, whether it is connected, and the button that changes that. */
function ConnectionRow({ name, about, connected, children }: {
  name: string;
  about: string;
  connected: boolean;
  children: React.ReactNode;
}) {
  return (
    <div className="setting-row">
      <div className="min-w-0">
        <p className="setting-name">
          {name}{connected ? <> <span className="state" data-state="available"><Check aria-hidden="true" />Connected</span></> : null}
        </p>
        <p className="setting-about">{about}</p>
      </div>
      {children}
    </div>
  );
}

/** Who is signed in, how, and on which devices. */
function AccountSettings({ profile, onSignOut, ...props }: AccountProps) {
  const providers = (["discord", "google"] as const).filter((name) => props.loginProviders?.[name]);
  const linked = props.linkedSignins ?? [];
  return (
    <div className="settings-groups">
      <div>
        <div className="setting-row">
          <div className="flex min-w-0 items-center gap-3">
            <PersonAvatar name={profile.name} src={profile.avatar} className="size-10 rounded-xl text-sm" />
            <div className="min-w-0">
              <p dir="auto" className="setting-name wrap-anywhere">{profile.name}</p>
              <p className="setting-about">{roleOf(profile)}</p>
            </div>
          </div>
          {onSignOut ? (
            <Button variant="secondary" size="sm" onClick={onSignOut}><LogOut className="size-3.5" aria-hidden="true" />Sign out</Button>
          ) : null}
        </div>
      </div>
      {props.statusText ? <StatusMessage text={props.statusText} tone={props.statusTone} /> : null}
      {profile.sandbox && (providers.length || props.spotifyEnabled) ? <SettingGroup title="Connections">
      {providers.map((provider) => {
        const label = provider === "discord" ? "Discord" : "Google";
        const isLinked = linked.includes(provider);
        return (
          <ConnectionRow key={provider} name={label} about={`Sign in with ${label}.`} connected={isLinked}>
            {isLinked || linked.length !== 1 ? null : (
              <Button variant="secondary" size="sm" aria-label={`Connect ${label}`} disabled={props.linkingProvider !== null} onClick={() => props.onLinkProvider(provider)}>
                {props.linkingProvider === provider ? "Opening…" : "Connect"}
              </Button>
            )}
          </ConnectionRow>
        );
      })}
      {props.spotifyEnabled ? (
        <ConnectionRow name="Spotify" about="Play music and find your playlists." connected={!props.loading && props.spotifyLinked}>
          {props.loading ? null : props.spotifyLinked ? (
            <Button variant="secondary" size="sm" aria-label="Disconnect Spotify" disabled={props.disconnecting} onClick={props.onDisconnectSpotify}>
              {props.disconnecting ? "Disconnecting…" : "Disconnect"}
            </Button>
          ) : (
            <a href={`${API}/spotify/start`} aria-label="Connect Spotify" className={buttonVariants({ variant: "secondary", size: "sm" })}>Connect</a>
          )}
        </ConnectionRow>
      ) : null}
      </SettingGroup> : null}
      {profile.sandbox ? <DevicesSection /> : null}
    </div>
  );
}

export interface PersonalityProps {
  data: ProfileSettingsData | null;
  error: string;
  onRetry: () => void;
  onSave: (payload: { personality: string }) => Promise<void>;
}

/** The personality being written. The window holds it, so another section or a refused close keeps it. */
function usePersonality({ data, onSave }: PersonalityProps) {
  const [draft, setDraft] = React.useState<string | null>(null);
  const [saving, setSaving] = React.useState(false);
  const [note, setNote] = React.useState<{ text: string; tone: "ok" | "error" } | null>(null);
  const saved = data?.personality ?? "";
  const text = draft ?? saved;
  const dirty = draft !== null && draft !== saved;
  const save = async () => {
    setSaving(true);
    setNote(null);
    try {
      await onSave({ personality: text.trim() });
      setDraft(null);
      setNote({ text: "Saved. It applies from your next message.", tone: "ok" });
      return true;
    } catch (err) {
      setNote({ text: failureText(err, "Could not save the personality."), tone: "error" });
      return false;
    } finally {
      setSaving(false);
    }
  };
  const write = (value: string) => { setDraft(value); setNote(null); };
  return { text, dirty, saving, note, save, write, discard: () => { setDraft(null); setNote(null); } };
}

function PersonalitySettings({ data, error, onRetry, personality }: PersonalityProps & {
  personality: ReturnType<typeof usePersonality>;
}) {
  const { text, dirty, saving, note, save, write } = personality;
  if (!data && !error) {
    return <ProfileLoading label="Loading your personality settings"><div className="h-32 rounded-lg bg-subtle" /></ProfileLoading>;
  }
  return (
    <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); if (dirty && !saving) void save(); }}>
      {error ? <ProfileLoadNotice error={error} stale={Boolean(data)} onRetry={onRetry} /> : null}
      {data ? (
        <>
          <div>
            <label htmlFor="personality" className="setting-name">How should Jarvis talk to you?</label>
            <p id="personality-about" className="setting-about">Used in every chat and spoken reply.</p>
          </div>
          <textarea id="personality" aria-describedby="personality-about" rows={8} maxLength={MAX_PERSONALITY_LEN}
            autoComplete="off" value={text} disabled={saving} onChange={(event) => write(event.target.value)} dir="auto"
            className="jarvis-field min-h-32 w-full resize-y rounded-lg border px-3 py-2 text-sm" />
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" disabled={!dirty || saving}>{saving ? "Saving…" : "Save"}</Button>
            {note ? <p role={note.tone === "error" ? "alert" : "status"} className={note.tone === "error" ? "text-sm text-error-text" : "setting-about"}>{note.text}</p> : null}
            {text.length >= MAX_PERSONALITY_LEN * 0.9 ? (
              <p className="setting-about ms-auto tabular-nums">{numberFormat.format(text.length)} of {numberFormat.format(MAX_PERSONALITY_LEN)} characters</p>
            ) : null}
          </div>
        </>
      ) : null}
    </form>
  );
}

export function SettingsDialog({ tab, tabs, onTab, onClose, onDirtyChange, prefs, onPrefs, personality, account, diagnostics, fromMenu = false }: {
  /** The section on screen; null while the window is closed. */
  tab: SettingsTab | null;
  tabs: readonly SettingsTab[];
  onTab: (tab: SettingsTab) => void;
  onClose: () => void;
  onDirtyChange: (dirty: boolean) => void;
  prefs: AccessibilityPrefs;
  onPrefs: (next: AccessibilityPrefs) => void;
  personality: PersonalityProps;
  account: AccountProps;
  diagnostics: DiagnosticsProps;
  /** Opened as a whole, not at one section: a phone then starts with the list of sections. */
  fromMenu?: boolean;
}) {
  const [listing, setListing] = React.useState(fromMenu);
  const panel = React.useRef<HTMLDivElement>(null);
  const open = tab !== null;
  const [wasOpen, setWasOpen] = React.useState(open);
  if (open !== wasOpen) {
    setWasOpen(open);
    setListing(open && fromMenu);
  }
  /** On a phone the list and the section take each other's place, and the reader's focus goes along. */
  const showList = (next: boolean) => {
    flushSync(() => setListing(next));
    if (next) list.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus();
    else if (!list.current?.offsetParent) panel.current?.focus({ preventScroll: true });
  };
  const draft = usePersonality(personality);
  React.useEffect(() => {
    onDirtyChange(draft.dirty);
    return () => onDirtyChange(false);
  }, [draft.dirty, onDirtyChange]);
  const [asking, setAsking] = React.useState(false);
  const list = React.useRef<HTMLDivElement>(null);
  const shown = tab && tabs.includes(tab) ? tab : tabs[0];
  React.useEffect(() => {
    if (tab) list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [tab]);
  const leave = () => { setAsking(false); draft.discard(); onClose(); };
  const close = () => {
    if (draft.saving) return;
    if (asking) setAsking(false);
    else if (draft.dirty) setAsking(true);
    else leave();
  };
  return (
    <Dialog open={tab !== null} onOpenChange={(open) => { if (!open) close(); }}>
      <DialogContent closeLabel="Close settings" className={asking ? "sm:max-w-md" : "settings-window"} showClose={!asking}>
        {asking ? <DialogHeader className="pr-0"><DialogTitle>Save your personality changes?</DialogTitle></DialogHeader> : null}
        {asking ? (
          <div className="grid gap-4">
            {draft.note?.tone === "error" ? <p role="alert" className="text-sm text-error-text">{draft.note.text}</p> : null}
            <div className="flex flex-row-reverse flex-wrap gap-2">
              <Button data-initial-focus autoFocus disabled={draft.saving} onClick={() => void draft.save().then((ok) => { if (ok) leave(); })}>
                {draft.saving ? "Saving…" : "Save"}
              </Button>
              <Button variant="secondary" disabled={draft.saving} onClick={leave}>Don’t save</Button>
              <Button variant="ghost" disabled={draft.saving} onClick={() => setAsking(false)}>Keep editing</Button>
            </div>
          </div>
        ) : (
          <Tabs.Root value={shown} onValueChange={(next) => onTab(next as SettingsTab)} orientation="vertical" data-list={listing || undefined} className="settings-body">
            <div className="settings-rail">
              {listing ? null : <button type="button" className="settings-back" onClick={() => showList(true)}><ChevronLeft aria-hidden="true" />Settings</button>}
              <DialogTitle className="settings-title">Settings</DialogTitle>
              <Tabs.List ref={list} aria-label="Settings" className="settings-tabs">
                {tabs.map((name) => {
                  const { name: label, Icon } = TABS[name];
                  return <Tabs.Trigger key={name} value={name} onClick={() => showList(false)}>
                    <Icon aria-hidden="true" />{label}<ChevronRight className="settings-go" aria-hidden="true" />
                  </Tabs.Trigger>;
                })}
              </Tabs.List>
            </div>
            <Tabs.Content ref={panel} value={shown} className="settings-panel">
              <h3 className="settings-heading">{TABS[shown].name}</h3>
              {shown === "account" ? <AccountSettings {...account} />
                : shown === "personality" ? <PersonalitySettings {...personality} personality={draft} />
                : shown === "appearance" ? <AppearanceSettings prefs={prefs} onChange={onPrefs} />
                  : shown === "chat" ? <ChatSettings prefs={prefs} onChange={onPrefs} />
                      : shown === "usage" ? <PersonalUsage />
                        : <DiagnosticsSettings {...diagnostics} />}
            </Tabs.Content>
          </Tabs.Root>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** Appearance alone, for the sign-in and terms pages. */
export function AppearanceDialog({ open, onOpenChange, prefs, onChange }: Prefs & {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent closeLabel="Close appearance">
        <DialogHeader><DialogTitle>Appearance</DialogTitle></DialogHeader>
        <div className="min-h-0 overflow-y-auto overscroll-contain"><AppearanceSettings prefs={prefs} onChange={onChange} /></div>
      </DialogContent>
    </Dialog>
  );
}
