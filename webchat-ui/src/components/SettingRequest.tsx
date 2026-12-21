import * as React from "react";
import { DEFAULT_PREFS } from "@/lib/preferences";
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

export function readSetting(text: string) {
  const match = /^Setting: (\w+) = ([\s\S]+)$/.exec(text.trim());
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

export function SettingRequest({ request, controls }: {
  request: NonNullable<ReturnType<typeof readSetting>>;
  controls: SettingControls;
}) {
  const { name, raw, profile } = request;
  const { prefs, profile: data, load } = controls;
  const [status, setStatus] = React.useState("");
  React.useEffect(() => { if (profile) void load(); }, [profile, load]);
  const current = name === "effort" ? controls.effort :
    profile ? data?.[name as ProfileKey] : prefs[name as keyof AccessibilityPrefs];
  if (profile && !data) return <p>Profile settings unavailable. <button type="button" onClick={() => void load()}>Reload</button></p>;
  const value = raw === "reset" ? (name === "effort" ? DEFAULT_EFFORT :
    profile ? data?.defaults?.[name as ProfileKey] : DEFAULT_PREFS[name as keyof AccessibilityPrefs]) :
    typeof current === "boolean" ? raw === "true" : raw;
  const voice = name === "voice" || name === "fallback_voice";
  const chosen = voice ? data?.voices.find(v => v.id === value || v.name.toLowerCase() === String(value).toLowerCase()) : undefined;
  const proposed = chosen?.id ?? value;
  const valid = proposed !== undefined && (!voice || chosen || (name === "fallback_voice" && proposed === ""));
  const commit = async () => {
    if (!valid || status === "Saving…") return;
    setStatus("Saving…");
    try {
      if (profile) await controls.save({ [name]: proposed });
      else if (name === "effort") controls.changeEffort(proposed as EffortLevel);
      else {
        if (name === "notifications" && proposed &&
          (!("Notification" in window) || await Notification.requestPermission() !== "granted")) {
          setStatus("Browser notifications are blocked.");
          return;
        }
        controls.apply({ ...prefs, [name]: proposed });
      }
      setStatus("Applied");
    } catch { setStatus("Could not apply this setting. Check the value and try again."); }
  };
  return (
    <div className="grid gap-2 whitespace-pre-wrap break-words">
      <p>{name.replace(/_/g, " ").replace(/[A-Z]/g, c => " " + c.toLowerCase())} · {String(current ?? "") || "None"}</p>
      {raw !== "show" && <>
        <p>{valid ? `Change to ${String(proposed) || "None"}` : "That value is unavailable."}</p>
        <Button type="button" className="justify-self-start" onClick={commit}
          disabled={!valid || status === "Saving…" || current === proposed}>Apply change</Button>
      </>}
      <span role="status">{status}</span>
    </div>
  );
}
