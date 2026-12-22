import * as React from "react";
import { DEFAULT_PREFS, notifyPermission } from "@/lib/preferences";
import { DEFAULT_EFFORT, EFFORT_LEVELS } from "@/lib/effort";
import type { AccessibilityPrefs, EffortLevel, ProfileSettingsData } from "@/types";
import { Button } from "@/components/ui/button";

const values = {
  theme: ["system", "dark", "light"], textSize: ["default", "lg", "xl"],
  timeFormat: ["12h", "24h"], responseMode: ["streamed", "blocks"],
  busySendMode: ["steer", "queue"], effort: EFFORT_LEVELS,
};
const profileKeys = ["personality", "voice", "fallback_voice"] as const;
type ProfileKey = typeof profileKeys[number];
type Setting = keyof AccessibilityPrefs | ProfileKey | "effort";
export interface SettingControls {
  prefs: AccessibilityPrefs;
  effort: EffortLevel;
  profile: ProfileSettingsData | null;
  load: () => Promise<void>;
  apply: (prefs: AccessibilityPrefs) => void;
  changeEffort: (effort: EffortLevel) => void;
  save: (payload: Partial<Record<ProfileKey, string>>) => Promise<void>;
}

export interface SettingProposal {
  name: Setting;
  profile: boolean;
  raw: string;
}

function parseEntry(line: string): SettingProposal | null {
  const match = /^Setting: (\w+) = ([\s\S]+)$/.exec(line.trim());
  if (!match) return null;
  const [, key, raw] = match;
  if (!Object.hasOwn(DEFAULT_PREFS, key) && key !== "effort" &&
      !profileKeys.some(k => k === key)) return null;
  const name = key as Setting;
  const profile = profileKeys.some(k => k === key);
  if (raw === "show" || raw === "reset") return { name, profile, raw };
  if (profile) {
    if (raw.length > 4000) return null;
  } else if (Object.hasOwn(values, key)) {
    if (!(values[key as keyof typeof values] as readonly string[]).includes(raw)) return null;
  } else if (!["true", "false"].includes(raw)) return null;
  return { name, profile, raw };
}

export function readSetting(text: string): SettingProposal | null {
  const list = readSettings(text);
  return list.length === 1 ? list[0] : null;
}

export function readSettings(text: string): SettingProposal[] {
  const trimmed = text.trim();
  if (!trimmed) return [];
  const lines = trimmed.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (lines.length === 1 || (lines.length > 1 && lines.slice(1).every(line => !line.startsWith("Setting: ")))) {
    const single = parseEntry(trimmed);
    return single ? [single] : [];
  }
  if (lines.length > 12) return [];
  const items: SettingProposal[] = [];
  const seen = new Set<Setting>();
  for (const line of lines) {
    const entry = parseEntry(line);
    if (!entry || seen.has(entry.name)) return [];
    seen.add(entry.name);
    items.push(entry);
  }
  return items;
}

function resolveItem(item: SettingProposal, controls: SettingControls) {
  const { name, raw, profile } = item;
  const { prefs, profile: data } = controls;
  const current = name === "effort" ? controls.effort :
    profile ? data?.[name as ProfileKey] :
      name === "notifications" ? prefs.notifications && notifyPermission() === "granted" :
        prefs[name as keyof AccessibilityPrefs];
  const value = raw === "reset" ? (name === "effort" ? DEFAULT_EFFORT :
    profile ? data?.defaults?.[name as ProfileKey] : DEFAULT_PREFS[name as keyof AccessibilityPrefs]) :
    name === "fallback_voice" && raw.toLowerCase() === "none" ? "" :
    typeof current === "boolean" ? raw === "true" : raw;
  const voice = name === "voice" || name === "fallback_voice";
  const chosen = voice ? data?.voices.find(v => v.id === value || v.name.toLowerCase() === String(value).toLowerCase()) : undefined;
  const proposed = chosen?.id ?? value;
  const valid = proposed !== undefined && (!voice || Boolean(chosen) || (name === "fallback_voice" && proposed === ""));
  return { ...item, current, proposed, valid };
}

const settingName = (name: Setting) => name.replace(/_/g, " ").replace(/[A-Z]/g, c => " " + c.toLowerCase());

/** A proposal the chat has moved on from: what was shown or proposed then, with nothing to press. */
export function SettledSettings({ requests }: { requests: SettingProposal[] }) {
  return (
    <div className="grid gap-1 whitespace-pre-wrap break-words text-muted-foreground">
      {requests.map(({ name, raw }) => (
        <p key={name}>{settingName(name)}{raw === "show" ? "" : raw === "reset" ? " · reset proposed" : ` · ${raw} proposed`}</p>
      ))}
    </div>
  );
}

export function SettingRequest({ request, requests, controls, busy = false }: {
  request?: SettingProposal;
  requests?: SettingProposal[];
  controls: SettingControls;
  busy?: boolean;
}) {
  const items = React.useMemo(() => requests ?? (request ? [request] : []), [request, requests]);
  const needsProfile = items.some(item => item.profile);
  const { prefs, profile: data, load } = controls;
  const [status, setStatus] = React.useState("");
  React.useEffect(() => { if (needsProfile) void load(); }, [needsProfile, load]);
  if (needsProfile && !data) return <p>Profile settings unavailable. <button type="button" onClick={() => void load()}>Reload</button></p>;
  const resolved = items.map(item => resolveItem(item, controls));
  const actionable = resolved.filter(item => item.raw !== "show");
  const allValid = actionable.every(item => item.valid);
  const hasChange = actionable.some(item => item.current !== item.proposed);
  const commit = async () => {
    if (!allValid || !hasChange || status === "Saving…") return;
    setStatus("Saving…");
    try {
      const profileUpdate: Partial<Record<ProfileKey, string>> = {};
      let nextPrefs: AccessibilityPrefs | null = null;
      let nextEffort: EffortLevel | null = null;
      for (const item of actionable) {
        if (item.current === item.proposed) continue;
        if (item.profile) {
          profileUpdate[item.name as ProfileKey] = String(item.proposed);
        } else if (item.name === "effort") {
          nextEffort = item.proposed as EffortLevel;
        } else {
          if (item.name === "notifications" && item.proposed &&
            (!("Notification" in window) || await Notification.requestPermission() !== "granted")) {
            setStatus("Browser notifications are blocked.");
            return;
          }
          nextPrefs = { ...(nextPrefs ?? prefs), [item.name]: item.proposed };
        }
      }
      if (Object.keys(profileUpdate).length > 0) await controls.save(profileUpdate);
      if (nextEffort !== null) controls.changeEffort(nextEffort);
      if (nextPrefs !== null) controls.apply(nextPrefs);
      setStatus("Applied");
    } catch { setStatus("Could not apply this setting. Check the value and try again."); }
  };
  return (
    <div className="grid gap-2 whitespace-pre-wrap break-words">
      {resolved.map(item => (
        <div key={item.name} className="grid gap-1">
          <p>{settingName(item.name)} · {String(item.current ?? "") || "None"}</p>
          {item.raw !== "show" && (
            <p>{item.valid ? `Change to ${String(item.proposed) || "None"}` : "That value is unavailable."}</p>
          )}
        </div>
      ))}
      {actionable.length > 0 && (
        <Button type="button" className="justify-self-start" onClick={commit}
          disabled={busy || !allValid || status === "Saving…" || !hasChange}>
          {actionable.length > 1 ? "Apply changes" : "Apply change"}
        </Button>
      )}
      <span role="status">{status}</span>
    </div>
  );
}
