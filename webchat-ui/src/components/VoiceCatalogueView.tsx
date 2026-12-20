import * as React from "react";
import { Check, Loader2, Play, RotateCcw, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ProfileLoadNotice, ProfileLoading } from "@/components/ui/profile-load";
import { failureText } from "@/lib/connection";
import { cn } from "@/lib/utils";
import type { ProfileSettingsData, VoiceInfo } from "@/types";

type EngineFilter = "all" | "kokoro" | "bluetts" | "pockettts";
type GenderFilter = "all" | "female" | "male";
type AssignSlot = "primary" | "fallback";

interface VoiceSection {
  key: string;
  title: string;
  subtitle: string;
  engine: "kokoro" | "bluetts" | "pockettts" | "other";
  voices: VoiceInfo[];
}

const CURATED_ORDER = [
  "kokoro:af_heart",
  "kokoro:af_bella",
  "kokoro:af_nicole",
  "kokoro:am_michael",
  "kokoro:am_fenrir",
  "kokoro:am_puck",
  "kokoro:bf_emma",
  "kokoro:bf_isabella",
  "kokoro:bm_george",
  "kokoro:bm_fable",
  "bluetts:noa",
  "bluetts:maya",
  "bluetts:tamar",
  "bluetts:shira",
  "bluetts:adam",
  "bluetts:daniel",
  "bluetts:david",
  "bluetts:jonathan",
] as const;

const CURATED_INDEX = new Map<string, number>(CURATED_ORDER.map((id, i) => [id, i]));

export function voiceEngineOf(v: VoiceInfo): "kokoro" | "bluetts" | "pockettts" | "other" {
  if (v.engine === "pockettts" || v.id.startsWith("pockettts:")) return "pockettts";
  if (v.engine === "bluetts" || v.id.startsWith("bluetts:")) return "bluetts";
  if (v.engine === "kokoro" || v.id.startsWith("kokoro:")) return "kokoro";
  return "other";
}

export function voiceGenderOf(v: VoiceInfo): "female" | "male" | "other" {
  const g = (v.gender || "").toLowerCase();
  if (g === "female" || /\bfemale\b/i.test(v.group || "") || /^kokoro:[ab]f_/i.test(v.id)) {
    return "female";
  }
  if (g === "male" || /\bmale\b/i.test(v.group || "") || /^kokoro:[ab]m_/i.test(v.id)) {
    return "male";
  }
  return "other";
}

export function voiceOriginOf(v: VoiceInfo): string {
  const engine = voiceEngineOf(v);
  const accent = (v.accent || (v.group || "").replace(/\s*(female|male)$/i, "")).trim();
  if (engine === "pockettts") {
    return accent && accent.toLowerCase() !== "pocket tts"
      ? `Pocket TTS · ${accent}`
      : "Pocket TTS · English";
  }
  if (engine === "bluetts") {
    return accent && accent.toLowerCase() !== "bluetts"
      ? `BlueTTS v3 · ${accent}`
      : "BlueTTS v3 · Hebrew & English";
  }
  if (engine === "kokoro") return accent ? `Kokoro · ${accent}` : "Kokoro · English";
  return v.group || "Custom voice";
}

function cleanAbout(raw?: string): string {
  if (!raw) return "";
  return raw
    .replace(/;\s*the default\.?$/i, ".")
    .replace(/,?\s*Hebrew and English\.?$/i, ".")
    .replace(/\s+/g, " ")
    .replace(/\.+$/, ".")
    .trim();
}

function buildSections(all: VoiceInfo[], keepIds: string[]): VoiceSection[] {
  const byId = new Map(all.map((v) => [v.id, v]));
  const picked: VoiceInfo[] = [];
  const seen = new Set<string>();
  for (const v of all) {
    if ((v.grade === "custom" || voiceEngineOf(v) === "other") && !seen.has(v.id)) {
      picked.push(v);
      seen.add(v.id);
    }
  }
  for (const id of CURATED_ORDER) {
    const found = byId.get(id);
    if (found && !seen.has(id)) {
      picked.push(found);
      seen.add(id);
    }
  }
  for (const id of keepIds) {
    if (id && !seen.has(id) && !CURATED_INDEX.has(id)) {
      const found = byId.get(id);
      if (found) {
        picked.unshift(found);
        seen.add(id);
      }
    }
  }
  const source = picked.length > 0 ? picked : all;

  const sections: VoiceSection[] = [
    {
      key: "kokoro-us",
      title: "Kokoro · American",
      subtitle: "English · 24 kHz",
      engine: "kokoro",
      voices: [],
    },
    {
      key: "kokoro-uk",
      title: "Kokoro · British",
      subtitle: "English · 24 kHz",
      engine: "kokoro",
      voices: [],
    },
    {
      key: "pockettts",
      title: "Pocket TTS · Custom voices",
      subtitle: "24 kHz · English",
      engine: "pockettts",
      voices: [],
    },
    {
      key: "bluetts",
      title: "BlueTTS v3 · Hebrew & English",
      subtitle: "44.1 kHz · Bilingual",
      engine: "bluetts",
      voices: [],
    },
    {
      key: "custom",
      title: "Other voices",
      subtitle: "Installed",
      engine: "other",
      voices: [],
    },
  ];

  for (const v of source) {
    const engine = voiceEngineOf(v);
    if (engine === "pockettts") {
      sections[2].voices.push(v);
    } else if (engine === "bluetts") {
      sections[3].voices.push(v);
    } else if (engine === "kokoro") {
      const isBritish = /british/i.test(v.accent || v.group || "") || v.id.startsWith("kokoro:b");
      sections[isBritish ? 1 : 0].voices.push(v);
    } else {
      sections[4].voices.push(v);
    }
  }
  return sections.filter((s) => s.voices.length > 0);
}

interface VoiceCatalogueViewProps {
  data: ProfileSettingsData | null;
  loading: boolean;
  profileError: string;
  onRetry: () => void;
  previewVoiceId: string | null;
  previewLoadingVoiceId: string | null;
  onTogglePreview: (voiceId: string) => void;
  onSaveVoices: (payload: { voice: string; fallback_voice: string }) => Promise<void>;
}

export function VoiceCatalogueView({
  data,
  loading,
  profileError,
  onRetry,
  previewVoiceId,
  previewLoadingVoiceId,
  onTogglePreview,
  onSaveVoices,
}: VoiceCatalogueViewProps) {
  const [draft, setDraft] = React.useState<{ primary: string; fallback: string } | null>(null);
  const [slot, setSlot] = React.useState<AssignSlot>("primary");
  const [engineFilter, setEngineFilter] = React.useState<EngineFilter>("all");
  const [genderFilter, setGenderFilter] = React.useState<GenderFilter>("all");
  const [saving, setSaving] = React.useState(false);
  const [savedFlash, setSavedFlash] = React.useState(false);
  const [errorText, setErrorText] = React.useState("");
  const flashTimerRef = React.useRef<number | null>(null);

  React.useEffect(() => {
    return () => {
      if (flashTimerRef.current !== null) {
        window.clearTimeout(flashTimerRef.current);
      }
    };
  }, []);

  const savedPrimary = data?.voice || "kokoro:af_heart";
  const savedFallback = data?.fallback_voice || "";
  const { primary, fallback } = draft ?? { primary: savedPrimary, fallback: savedFallback };
  const dirty = data !== null && (primary !== savedPrimary || fallback !== savedFallback);

  const allVoices = data?.voices || [];
  const primaryObj = React.useMemo(
    () => allVoices.find((v) => v.id === primary) || null,
    [allVoices, primary],
  );
  const fallbackObj = React.useMemo(
    () => (fallback ? allVoices.find((v) => v.id === fallback) || null : null),
    [allVoices, fallback],
  );

  const allSections = React.useMemo(
    () => buildSections(allVoices, [savedPrimary, savedFallback]),
    [allVoices, savedPrimary, savedFallback],
  );
  const hasBlueTTS = React.useMemo(
    () => allSections.some((s) => s.engine === "bluetts"),
    [allSections],
  );
  const hasPocketTTS = React.useMemo(
    () => allSections.some((s) => s.engine === "pockettts"),
    [allSections],
  );

  const filteredSections = React.useMemo(
    () =>
      allSections
        .filter((s) => engineFilter === "all" || s.engine === engineFilter)
        .map((s) => ({
          ...s,
          voices: s.voices.filter((v) => genderFilter === "all" || voiceGenderOf(v) === genderFilter),
        }))
        .filter((s) => s.voices.length > 0),
    [allSections, engineFilter, genderFilter],
  );

  const visibleCount = React.useMemo(
    () => filteredSections.reduce((sum, s) => sum + s.voices.length, 0),
    [filteredSections],
  );

  const assignVoice = (voiceId: string) => {
    setErrorText("");
    setSavedFlash(false);
    if (slot === "primary") {
      setDraft({ primary: voiceId, fallback: fallback === voiceId ? "" : fallback });
    } else if (voiceId !== primary) {
      setDraft({ primary, fallback: voiceId });
    }
  };

  const handleDiscard = () => {
    setDraft(null);
    setErrorText("");
  };

  const handleSave = async () => {
    setSaving(true);
    setErrorText("");
    try {
      await onSaveVoices({ voice: primary, fallback_voice: fallback });
      setDraft((current) => current === draft ? null : current);
      setSavedFlash(true);
      if (flashTimerRef.current !== null) {
        window.clearTimeout(flashTimerRef.current);
      }
      flashTimerRef.current = window.setTimeout(() => {
        setSavedFlash(false);
        flashTimerRef.current = null;
      }, 2400);
    } catch (err) {
      setErrorText(failureText(err, "Could not save voice settings."));
    } finally {
      setSaving(false);
    }
  };

  const renderPreviewButton = (v: VoiceInfo) => {
    const engine = voiceEngineOf(v);
    if (engine !== "kokoro" && engine !== "bluetts" && engine !== "pockettts") return null;
    const isPlaying = previewVoiceId === v.id;
    const isLoading = previewLoadingVoiceId === v.id;
    return (
      <button
        type="button"
        disabled={isLoading}
        aria-pressed={isPlaying}
        aria-label={isPlaying ? `Stop ${v.name} preview` : `Preview ${v.name} voice`}
        title={isPlaying ? "Stop preview" : `Preview ${v.name}`}
        onClick={() => onTogglePreview(v.id)}
        className={cn(
          "inline-grid size-9 shrink-0 cursor-pointer place-items-center rounded-full border pointer-coarse:size-10 transition-[color,background-color,border-color,transform] duration-150 motion-safe:active:scale-95 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-60",
          isPlaying
            ? "border-accent-border bg-primary text-primary-foreground shadow-xs"
            : "border-border bg-surface text-muted-foreground hover:border-border-strong hover:bg-hover hover:text-foreground",
        )}
      >
        {isLoading ? (
          <Loader2 className="size-3.5 motion-safe:animate-spin" aria-hidden="true" />
        ) : isPlaying ? (
          <Square className="size-3 fill-current" aria-hidden="true" />
        ) : (
          <Play className="size-3 translate-x-[0.5px] fill-current" aria-hidden="true" />
        )}
      </button>
    );
  };

  const showFloatingBar = dirty || saving || Boolean(errorText);

  if (!data) {
    return (
      <section aria-label="Voices" className="min-h-0 flex-1 overflow-y-auto bg-surface">
        <div className="mx-auto w-full max-w-5xl px-3.5 py-4 sm:px-6 sm:py-6 lg:px-8">
          {profileError ? (
            <ProfileLoadNotice error={profileError} stale={false} onRetry={onRetry} />
          ) : loading ? (
            <ProfileLoading label="Loading voices">
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                {Array.from({ length: 6 }).map((_, i) => (
                  <div key={i} className="h-20 rounded-xl border border-border bg-subtle motion-safe:animate-[pulse_900ms_ease-in-out_2]" />
                ))}
              </div>
            </ProfileLoading>
          ) : null}
        </div>
      </section>
    );
  }

  return (
    <section
      aria-label="Voices"
      className="relative flex min-h-0 flex-1 flex-col overflow-hidden bg-surface"
    >
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div
          className={cn(
            "mx-auto flex w-full max-w-5xl flex-col gap-4 px-3.5 py-4 sm:gap-5 sm:px-6 sm:py-6 lg:px-8",
            showFloatingBar ? "pb-24 sm:pb-24" : "pb-10",
          )}
        >
          {profileError ? <ProfileLoadNotice error={profileError} stale onRetry={onRetry} /> : null}
          {loading && !profileError ? <p role="status" className="text-sm text-muted-foreground">Refreshing voices…</p> : null}
          <div className="flex flex-wrap items-end justify-between gap-3 sm:gap-4">
            <div className="min-w-0">
              <p className="m-0 text-xs leading-relaxed text-muted-foreground sm:mt-1 sm:text-sm">
                Audition local voices and assign your primary and language-fallback voices.
              </p>
            </div>

            <div className="hidden items-center gap-3 sm:flex">
              {dirty ? (
                <span className="text-xs font-medium text-warn">Unsaved changes</span>
              ) : savedFlash ? (
                <span role="status" className="text-xs font-medium text-ok">
                  Saved for next reply
                </span>
              ) : null}
              <Button
                type="button"
                disabled={!data || !dirty || saving}
                onClick={() => void handleSave()}
              >
                {savedFlash ? (
                  <>
                    <Check className="size-4" aria-hidden="true" />
                    <span>Saved</span>
                  </>
                ) : saving ? (
                  "Saving…"
                ) : (
                  "Save voices"
                )}
              </Button>
            </div>
          </div>

          {savedFlash ? (
            <div
              role="status"
              className="flex items-center gap-2 rounded-xl border border-ok/30 bg-subtle px-3 py-2 text-xs font-medium text-ok sm:hidden"
            >
              <Check className="size-3.5 shrink-0" aria-hidden="true" />
              <span>Voice settings saved for your next reply.</span>
            </div>
          ) : null}

          {/* Active Primary + Fallback Slot Bar (sibling interactive buttons — zero nested buttons) */}
          <div
            role="group"
            aria-label="Active voice slots"
            className="grid divide-y divide-border overflow-hidden rounded-2xl border border-border bg-subtle sm:grid-cols-2 sm:divide-x sm:divide-y-0 sm:rounded-xl"
          >
            {/* Primary Slot */}
            <div
              className={cn(
                "flex min-w-0 items-center gap-2 pr-2 transition-colors sm:pr-3.5",
                slot === "primary" ? "bg-elevated" : "hover:bg-hover/60",
              )}
            >
              <button
                type="button"
                aria-pressed={slot === "primary"}
                onClick={() => setSlot("primary")}
                className="flex min-h-14 min-w-0 flex-1 cursor-pointer flex-col justify-center gap-0.5 px-3 py-2 text-left focus-visible:outline-2 focus-visible:outline-inset focus-visible:outline-ring sm:min-h-16 sm:px-4 sm:py-3"
              >
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-semibold text-muted-foreground">Primary voice</span>
                  {slot === "primary" ? (
                    <span className="rounded-full border border-accent-border bg-accent-tint px-1.5 py-0.5 text-[11px] font-semibold leading-none text-foreground">
                      Selecting
                    </span>
                  ) : null}
                </div>
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <strong className="truncate text-sm font-semibold text-foreground">
                    {primaryObj ? primaryObj.name : "Unavailable"}
                  </strong>
                  <span className="truncate text-xs text-muted-foreground">
                    {primaryObj ? voiceOriginOf(primaryObj) : ""}
                  </span>
                </div>
              </button>
              {primaryObj ? renderPreviewButton(primaryObj) : null}
            </div>

            {/* Fallback Slot */}
            <div
              className={cn(
                "flex min-w-0 items-center gap-2 pr-2 transition-colors sm:pr-3.5",
                slot === "fallback" ? "bg-elevated" : "hover:bg-hover/60",
              )}
            >
              <button
                type="button"
                aria-pressed={slot === "fallback"}
                onClick={() => setSlot("fallback")}
                className="flex min-h-14 min-w-0 flex-1 cursor-pointer flex-col justify-center gap-0.5 px-3 py-2 text-left focus-visible:outline-2 focus-visible:outline-inset focus-visible:outline-ring sm:min-h-16 sm:px-4 sm:py-3"
              >
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-semibold text-muted-foreground">Fallback voice</span>
                  {slot === "fallback" ? (
                    <span className="rounded-full border border-info-border bg-info-tint px-1.5 py-0.5 text-[11px] font-semibold leading-none text-info">
                      Selecting
                    </span>
                  ) : null}
                </div>
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <strong className="truncate text-sm font-semibold text-foreground">
                    {fallbackObj ? fallbackObj.name : "Automatic"}
                  </strong>
                  <span className="truncate text-xs text-muted-foreground">
                    {fallbackObj
                      ? voiceOriginOf(fallbackObj)
                      : "Matches gender on language switch"}
                  </span>
                </div>
              </button>
              {fallbackObj ? (
                <div className="flex shrink-0 items-center gap-1.5">
                  <button
                    type="button"
                    title="Reset fallback to automatic"
                    aria-label="Reset fallback voice to automatic"
                    onClick={() => {
                      setDraft({ primary, fallback: "" });
                      setErrorText("");
                    }}
                    className="hit-expand inline-grid size-9 cursor-pointer place-items-center rounded-full border border-border bg-surface text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
                  >
                    <RotateCcw className="size-3.5" aria-hidden="true" />
                  </button>
                  {renderPreviewButton(fallbackObj)}
                </div>
              ) : null}
            </div>
          </div>

          {/* Filter Toolbar (mobile: compact iOS-proportioned segmented rows; desktop: single clean bar) */}
          <div className="flex flex-col gap-2 border-b border-border pb-2.5 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between sm:pb-3">
            <div className="flex flex-col gap-1.5 sm:flex-row sm:flex-wrap sm:items-center sm:gap-2">
              <div className="no-scrollbar -mx-3.5 overflow-x-auto px-3.5 sm:mx-0 sm:overflow-visible sm:px-0">
                <div
                  role="group"
                  aria-label="Filter voices by model"
                  className="inline-flex w-max rounded-lg border border-border bg-field p-0.5 text-xs"
                >
                  {(
                    [
                      ["all", "All", "All models"],
                      ["kokoro", "Kokoro · EN", "Kokoro · EN"],
                      ...(hasPocketTTS
                        ? [["pockettts", "Pocket TTS", "Pocket TTS · EN"] as const]
                        : []),
                      ...(hasBlueTTS
                        ? [["bluetts", "BlueTTS · עברית", "BlueTTS · עברית + EN"] as const]
                        : []),
                    ] as const
                  ).map(([key, shortLabel, fullLabel]) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={engineFilter === key}
                      onClick={() => setEngineFilter(key)}
                      className={cn(
                        "hit-expand-sm min-h-8 min-w-9 cursor-pointer whitespace-nowrap rounded-md px-2.5 py-1 font-medium transition-colors md:min-w-0",
                        engineFilter === key
                          ? "bg-elevated text-foreground shadow-xs"
                          : "text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <span className="sm:hidden">{shortLabel}</span>
                      <span className="hidden sm:inline">{fullLabel}</span>
                    </button>
                  ))}
                </div>
              </div>

              <div className="flex items-center justify-between gap-2">
                <div
                  role="group"
                  aria-label="Filter voices by gender"
                  className="inline-flex rounded-lg border border-border bg-field p-0.5 text-xs"
                >
                  {(
                    [
                      ["all", "All"],
                      ["female", "Female"],
                      ["male", "Male"],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={genderFilter === key}
                      onClick={() => setGenderFilter(key)}
                      className={cn(
                        "hit-expand-sm min-h-8 min-w-9 cursor-pointer whitespace-nowrap rounded-md px-2.5 py-1 font-medium transition-colors md:min-w-0",
                        genderFilter === key
                          ? "bg-elevated text-foreground shadow-xs"
                          : "text-muted-foreground hover:text-foreground",
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <span className="text-xs tabular-nums text-muted-foreground sm:hidden">
                  {visibleCount} {visibleCount === 1 ? "voice" : "voices"}
                </span>
              </div>
            </div>

            <span className="hidden text-xs tabular-nums text-muted-foreground sm:inline">
              {visibleCount} curated {visibleCount === 1 ? "voice" : "voices"}
            </span>
          </div>

          {/* Automatic Fallback Option when editing fallback */}
          {slot === "fallback" ? (
            <button
              type="button"
              aria-pressed={fallback === ""}
              onClick={() => {
                setDraft({ primary, fallback: "" });
                setErrorText("");
              }}
              className={cn(
                "flex min-h-14 w-full cursor-pointer items-center justify-between gap-3 rounded-2xl border px-3.5 py-3 text-left transition-colors focus-visible:outline-2 focus-visible:outline-ring sm:rounded-xl",
                fallback === ""
                  ? "border-info-border bg-elevated shadow-xs"
                  : "border-border bg-subtle hover:border-border-strong hover:bg-hover",
              )}
            >
              <div className="flex items-start gap-2.5 sm:items-center">
                <span
                  aria-hidden="true"
                  className={cn(
                    "mt-0.5 inline-grid size-5 shrink-0 place-items-center rounded-full border sm:mt-0 sm:size-4",
                    fallback === ""
                      ? "border-info bg-info text-primary-foreground"
                      : "border-border-strong bg-surface",
                  )}
                >
                  {fallback === "" ? <Check className="size-3 stroke-[3] sm:size-2.5" /> : null}
                </span>
                <div className="min-w-0">
                  <strong className="block text-sm font-semibold text-foreground">
                    Automatic fallback (Recommended)
                  </strong>
                  <p className="m-0 mt-0.5 text-xs leading-relaxed text-muted-foreground">
                    Picks the best installed voice for the reply’s language while matching your primary voice’s gender.
                  </p>
                </div>
              </div>
            </button>
          ) : null}

          {/* Voice Catalogue Sections */}
          {visibleCount === 0 ? (
            <p className="text-sm text-muted-foreground">
              {allVoices.length ? "No voices match these filters." : "No voices are installed."}
            </p>
          ) : (
            <div className="grid gap-6">
              {filteredSections.map((section) => (
                <div key={section.key} className="grid gap-2.5">
                  <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 px-1 sm:px-0.5">
                    <h2 className="m-0 font-display text-[0.875rem] font-semibold tracking-[-0.01em] text-foreground">{section.title}</h2>
                    <span className="text-xs tabular-nums text-muted-foreground">
                      {section.subtitle} · {section.voices.length}
                    </span>
                  </div>

                  {/* Mobile (<640px): Native audio-app inset grouped list (Play left · Info center · Check right) */}
                  <ul
                    aria-label={section.title}
                    className="m-0 divide-y divide-border overflow-hidden rounded-2xl border border-border bg-subtle p-0 list-none sm:hidden"
                  >
                    {section.voices.map((v) => {
                      const isPrimary = primary === v.id;
                      const isFallback = fallback === v.id;
                      const isSelectedForSlot = slot === "primary" ? isPrimary : isFallback;
                      const lockedAsPrimary = slot === "fallback" && isPrimary;
                      const engine = voiceEngineOf(v);
                      const gender = voiceGenderOf(v);
                      const genderLabel = gender === "female" ? "Female" : gender === "male" ? "Male" : "";
                      const description = cleanAbout(v.about);
                      const subtitleParts = [genderLabel, description].filter(Boolean).join(" · ");

                      return (
                        <li
                          key={v.id}
                          className={cn(
                            "flex items-center gap-2.5 pl-3 pr-1 transition-colors",
                            isPrimary || isFallback ? "bg-elevated" : "bg-subtle",
                          )}
                        >
                          {renderPreviewButton(v)}

                          <button
                            type="button"
                            disabled={lockedAsPrimary}
                            aria-pressed={isSelectedForSlot}
                            aria-label={
                              lockedAsPrimary
                                ? `${v.name}, currently set as primary voice`
                                : `Set ${v.name} as ${slot} voice`
                            }
                            onClick={() => assignVoice(v.id)}
                            className="flex min-h-14 min-w-0 flex-1 cursor-pointer items-center justify-between gap-2.5 py-2.5 pr-2.5 text-left transition-colors focus-visible:outline-2 focus-visible:outline-inset focus-visible:outline-ring disabled:cursor-default disabled:opacity-75"
                          >
                            <div className="min-w-0 flex-1">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <strong className="text-[0.9rem] font-semibold text-foreground">
                                  {v.name}
                                </strong>
                                {isPrimary ? (
                                  <span className="shrink-0 rounded-full border border-accent-border bg-accent-tint px-1.5 py-0.5 text-[10.5px] font-semibold leading-none text-foreground">
                                    Primary
                                  </span>
                                ) : isFallback ? (
                                  <span className="shrink-0 rounded-full border border-info-border bg-info-tint px-1.5 py-0.5 text-[10.5px] font-semibold leading-none text-info">
                                    Fallback
                                  </span>
                                ) : engine === "bluetts" ? (
                                  <span className="shrink-0 rounded-full border border-info-border bg-info-tint px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-info">
                                    עברית + EN
                                  </span>
                                ) : null}
                              </div>
                              {subtitleParts ? (
                                <p className="m-0 mt-0.5 line-clamp-2 text-xs leading-snug text-muted-foreground">
                                  {subtitleParts}
                                </p>
                              ) : null}
                              {lockedAsPrimary ? (
                                <span className="mt-0.5 block text-[11px] font-medium text-muted-foreground">
                                  Already your primary voice
                                </span>
                              ) : null}
                            </div>

                            <span
                              aria-hidden="true"
                              className={cn(
                                "inline-grid size-5 shrink-0 place-items-center rounded-full border transition-colors",
                                isPrimary
                                  ? "border-primary bg-primary text-primary-foreground"
                                  : isFallback
                                    ? "border-info bg-info text-primary-foreground"
                                    : "border-border-strong bg-surface",
                              )}
                            >
                              {isPrimary || isFallback ? (
                                <Check className="size-3 stroke-[3]" />
                              ) : null}
                            </span>
                          </button>
                        </li>
                      );
                    })}
                  </ul>

                  {/* Tablet & Desktop (>=640px): Spacious 2/3-col studio card grid */}
                  <div className="hidden gap-2.5 sm:grid sm:grid-cols-2 lg:grid-cols-3">
                    {section.voices.map((v) => {
                      const isPrimary = primary === v.id;
                      const isFallback = fallback === v.id;
                      const isSelectedForSlot = slot === "primary" ? isPrimary : isFallback;
                      const lockedAsPrimary = slot === "fallback" && isPrimary;
                      const engine = voiceEngineOf(v);
                      const gender = voiceGenderOf(v);
                      const genderLabel = gender === "female" ? "Female" : gender === "male" ? "Male" : "";
                      const description = cleanAbout(v.about);
                      const subtitleParts = [genderLabel, description].filter(Boolean).join(" · ");

                      return (
                        <div
                          key={v.id}
                          className={cn(
                            "flex items-center gap-2 rounded-xl border pr-2.5 transition-[color,background-color,border-color,box-shadow] duration-150",
                            isPrimary
                              ? "border-foreground/50 bg-elevated shadow-xs"
                              : isFallback
                                ? "border-info-border bg-elevated shadow-xs"
                                : "border-border bg-subtle hover:border-border-strong hover:bg-hover",
                          )}
                        >
                          <button
                            type="button"
                            disabled={lockedAsPrimary}
                            aria-pressed={isSelectedForSlot}
                            aria-label={
                              lockedAsPrimary
                                ? `${v.name}, currently set as primary voice`
                                : `Set ${v.name} as ${slot} voice`
                            }
                            onClick={() => assignVoice(v.id)}
                            className="flex h-full min-w-0 flex-1 cursor-pointer flex-col justify-center gap-1 rounded-l-xl px-3.5 py-3 text-left focus-visible:outline-2 focus-visible:outline-inset focus-visible:outline-ring disabled:cursor-default disabled:opacity-75"
                          >
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <span
                                aria-hidden="true"
                                className={cn(
                                  "inline-grid size-4 shrink-0 place-items-center rounded-full border transition-colors",
                                  isPrimary
                                    ? "border-primary bg-primary text-primary-foreground"
                                    : isFallback
                                      ? "border-info bg-info text-primary-foreground"
                                      : "border-border-strong bg-surface",
                                )}
                              >
                                {isPrimary || isFallback ? (
                                  <Check className="size-2.5 stroke-[3]" />
                                ) : null}
                              </span>
                              <strong className="truncate text-sm font-semibold text-foreground">
                                {v.name}
                              </strong>
                              {isPrimary ? (
                                <span className="shrink-0 rounded-full border border-accent-border bg-surface px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-foreground">
                                  Primary
                                </span>
                              ) : isFallback ? (
                                <span className="shrink-0 rounded-full border border-info-border bg-info-tint px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-info">
                                  Fallback
                                </span>
                              ) : engine === "bluetts" ? (
                                <span className="shrink-0 rounded-full border border-info-border bg-info-tint px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-info">
                                  עברית + EN
                                </span>
                              ) : null}
                            </div>

                            {subtitleParts ? (
                              <p className="m-0 line-clamp-2 pl-5.5 text-xs leading-snug text-muted-foreground">
                                {subtitleParts}
                              </p>
                            ) : null}
                          </button>

                          {renderPreviewButton(v)}
                        </div>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Sticky floating unsaved-changes action bar (reachable from anywhere in the list on mobile & desktop) */}
      {showFloatingBar ? (
        <div className="border-t border-border bg-elevated/95 px-3.5 py-2.5 backdrop-blur-md sm:px-6">
          <div className="mx-auto flex w-full max-w-5xl flex-wrap items-center justify-between gap-2.5">
            <div className="min-w-0 flex-1">
              {errorText ? (
                <span role="alert" className="block wrap-anywhere text-xs font-medium text-error-text">
                  {errorText}
                </span>
              ) : (
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-xs">
                  <span className="font-semibold text-foreground">Unsaved changes</span>
                  <span className="truncate text-muted-foreground">
                    {primaryObj ? primaryObj.name : "Unavailable"} ·{" "}
                    {fallbackObj ? fallbackObj.name : "Auto fallback"}
                  </span>
                </div>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <Button
                type="button"
                variant="ghost"
                disabled={saving}
                onClick={handleDiscard}
                className="min-h-9"
              >
                Discard
              </Button>
              <Button
                type="button"
                disabled={!data || !dirty || saving}
                onClick={() => void handleSave()}
                className="min-h-9"
              >
                {saving ? "Saving…" : "Save voices"}
              </Button>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
}
