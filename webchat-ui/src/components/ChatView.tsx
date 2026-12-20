import * as React from "react";
import {
  ArrowDown,
  ArrowUp,
  CornerDownRight,
  Ear,
  ImagePlus,
  Lightbulb,
  ListChecks,
  ListPlus,
  Mic,
  PencilLine,
  Plus,
  Square,
  X,
} from "lucide-react";
import { EffortPicker } from "@/components/EffortPicker";
import { FollowUpQueue } from "@/components/FollowUpQueue";
import { NoticeLine } from "@/components/NoticeLine";
import { composerSend } from "@/lib/noticeWords";
import { TodoList } from "@/components/TodoList";
import { replyTodos, runTodos } from "@/lib/todos";
import { OtherRunNotice } from "@/components/OtherRunNotice";
import { ReplyActions, useReplyCopy } from "@/components/ReplyActions";
import { HostedResult } from "@/components/SitesView";
import { ReplyContent } from "@/components/ReplyContent";
import { ReplyImages } from "@/components/ReplyImages";
import type { LiveRun } from "@/components/StepLog";
import { Button } from "@/components/ui/button";
import { ChatThreadSkeleton } from "@/components/ui/skeleton";
import {
  ALLOWED_IMAGE_TYPES,
  MAX_MESSAGE_LEN,
  formatTokens,
  numberFormat,
} from "@/lib/api";
import { detectReplyLanguage, languageDir } from "@/lib/replyLanguage";
import { composerLayout, keepsComposerFocus } from "@/lib/composerFocus";
import { contextFigure } from "@/lib/runWords";
import { formatReplyTiming } from "@/lib/replyTiming";
import { sentTime, TimeFormatContext } from "@/lib/sentTime";
import { TypedTexts } from "@/lib/typedTexts";
import { cn, detectTextDir } from "@/lib/utils";
import { escStopsReply, modalOpen } from "@/lib/escStop";
import { VoiceLine, type Voice } from "@/components/VoiceLine";
import { useNow } from "@/lib/useNow";
import type {
  BusySendMode,
  ChatMessage,
  ContextState,
  EffortLevel,
  ExpandedVisualPayload,
  LightboxState,
  PendingImage,
  Profile,
  Notice,
  QueueView,
  ResponseMode,
  SlashCommand,
} from "@/types";

interface SlashSuggestion {
  value: string;
  name: string;
  hint: string;
  about: string;
  execute: boolean;
}

interface ChatViewProps {
  profile: Profile;
  assistantName: string;
  messages: ChatMessage[];
  chatLoading: boolean;
  chatViewKey: number;
  busy: boolean;
  inputValue: string;
  errorText: string;
  /** A short line that is not an error ("Nothing was running."), with a way back when there is one. */
  notice: Notice | null;
  /** The pointer or focus is on the notice (true) or left it: it stays while held. */
  onNoticeHold: (held: boolean) => void;
  /** The open chat, for the queue's own announcements. */
  chatId?: string;
  statusText: string;
  contextState: ContextState | null;
  /** What the reply on screen waits for and how long its run has gone on; none when nothing runs. */
  liveRun: LiveRun | null;
  /** Jarvis works in another chat of the profile: what a message typed here waits for. */
  otherRun: { chat: string; title: string; startedAt: number } | null;
  onOpenOtherRun: () => void;
  onStopOtherRun: () => void;
  pendingImages: PendingImage[];
  recording: boolean;
  micDisabled: boolean;
  playingTurn: number | null;
  loadingTurn: number | null;
  slashCommands: SlashCommand[];
  responseMode: ResponseMode;
  busySendMode: BusySendMode;
  /** The open chat's queue, as the server keeps it. */
  queue: QueueView;
  effort: EffortLevel;
  onEffortChange: (level: EffortLevel) => void;
  reduceMotion: boolean;
  onInputChange: (val: string) => void;
  /** Send; while a reply runs, `action` says whether the words steer it or wait in the queue. */
  onSubmit: (action?: BusySendMode) => void;
  onStop: () => void;
  onSendQueued: (id: string) => void;
  /** Save a queued message's new words in place; false when they could not be saved. */
  onSaveQueued: (id: string, text: string) => Promise<boolean>;
  onRemoveQueued: (id: string) => void;
  onNewChat: () => void;
  onAttachFiles: (files: File[]) => void;
  onRemoveImage: (localId: string) => void;
  onToggleMic: () => void;
  voice: Voice;
  wakePhrases: string[];
  handsFree: boolean;
  onToggleHandsFree: () => void;
  onCancelRequest: () => void;
  onTogglePlayTurn: (turn: number) => void;
  onDismissSystemNote: (id: string) => void;
  onRunSlashCommand: (raw: string) => void;
  onOpenLightbox: (state: LightboxState) => void;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
  inputRef: React.RefObject<HTMLTextAreaElement | null>;
}

function inOrder(letters: string, target: string): boolean {
  let at = 0;
  for (const ch of letters) {
    at = target.indexOf(ch, at);
    if (at === -1) return false;
    at += 1;
  }
  return true;
}

const SLASH_ALIASES: Record<string, string> = {
  "/?": "/help",
  "/clear": "/new",
  "/reset": "/new",
  "/config": "/settings",
  "/a11y": "/accessibility",
  "/spotify": "/connections",
  "/stream": "/display",
  "/access": "/whitelist",
  "/allowlist": "/whitelist",
};

const STARTER_PROMPTS = [
  { label: "Make a plan", prompt: "Help me turn a rough idea into a plan.", Icon: ListChecks },
  {
    label: "Explain something",
    prompt: "Explain how this works in plain terms: ",
    Icon: Lightbulb,
  },
  {
    label: "Draft a message",
    prompt: "Help me draft a clear, concise message about ",
    Icon: PencilLine,
  },
] as const;

/** Seconds a run has worked since `startedAt` (ms), redrawn as often as its clock needs. */
function useWorkedSeconds(startedAt: number | undefined): number | undefined {
  const now = useNow(startedAt);
  return startedAt === undefined ? undefined : Math.max(0, (now - startedAt) / 1000);
}

/** The composer's status, announced to screen readers only: the step log shows what Jarvis is doing. */
export function ComposerStatus({ text }: { text: string }) {
  return (
    <span role="status" className="sr-only">
      {text}
    </span>
  );
}

/** The button that brings a scrolled-up conversation back to its end, over a fade. */
export function JumpToBottom({ streaming, onJump }: { streaming: boolean; onJump: () => void }) {
  return (
    <>
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-x-0 bottom-0 z-10 h-12 bg-gradient-to-b from-transparent to-surface"
      />
      <div className="pointer-events-none absolute inset-x-0 bottom-2.5 z-20 flex justify-center px-4">
        <button
          type="button"
          onClick={onJump}
          className="hit-expand-sm animate-popover-enter pointer-events-auto inline-flex min-h-8.5 items-center gap-1.5 rounded-full border border-border-strong bg-elevated/95 px-3.5 text-xs font-semibold text-foreground shadow-float backdrop-blur-md transition-[color,background-color,border-color,transform] duration-150 hover:bg-hover motion-safe:active:scale-[0.98]"
        >
          <ArrowDown className="size-3.5 text-muted-foreground" aria-hidden="true" />
          <span>{streaming ? "Resume scrolling" : "Jump to bottom"}</span>
        </button>
      </div>
    </>
  );
}

/** When a message was sent: the time today, "Yesterday" and the time, else the date too. */
function SentTime({ at }: { at: number }) {
  const clock = React.useContext(TimeFormatContext);
  const { short, full, iso } = sentTime(at, new Date(), undefined, clock);
  return (
    <time dateTime={iso} title={full} className="px-1 text-xs tabular-nums text-muted-foreground">
      {short}
    </time>
  );
}

export const MessageRow = React.memo(function MessageRow({
  msg,
  assistantName,
  speechEnabled,
  responseMode,
  reduceMotion,
  isPlaying,
  isLoadingAudio,
  onTogglePlay,
  onDismissNote,
  onOpenLightbox,
  onExpandVisual,
  asked = "",
  live,
}: {
  msg: ChatMessage;
  assistantName: string;
  speechEnabled: boolean;
  responseMode: ResponseMode;
  reduceMotion: boolean;
  isPlaying: boolean;
  isLoadingAudio: boolean;
  onTogglePlay: (turn: number) => void;
  onDismissNote: (id: string) => void;
  onOpenLightbox: (state: LightboxState) => void;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
  /** The request a reply answers: its language stands in until the reply has words of its own. */
  asked?: string;
  /** What this reply's run waits for, while it runs. */
  live?: LiveRun;
}) {
  const copyText = msg.role === "user"
    ? [msg.content, ...(msg.steers ?? []).filter((steer) => steer.taken).map((steer) => steer.text)]
      .filter((part) => part.trim()).join("\n\n")
    : msg.content;
  const { notice, copied, copy } = useReplyCopy(copyText, msg.role === "user" ? "Message" : "Reply");
  const langSource = msg.role === "assistant" && msg.content.trim().length < 40 && asked ? asked : msg.content;
  const lang = React.useMemo(() => detectReplyLanguage(langSource), [langSource]);
  if (msg.role === "system") {
    return (
      <li
        role="status"
        className="rounded-xl border border-border bg-subtle p-4 text-sm leading-relaxed"
      >
        <div className="mb-2 flex items-center justify-between gap-2">
          <strong className="text-xs font-semibold text-foreground">
            {msg.systemTitle || "Notice"}
          </strong>
          <button
            type="button"
            onClick={() => onDismissNote(msg.id)}
            aria-label={`Dismiss ${msg.systemTitle || "notice"}`}
            className="hit-expand inline-grid size-7 place-items-center rounded-md text-muted-foreground hover:bg-hover hover:text-foreground"
          >
            <X className="size-3.5" aria-hidden="true" />
          </button>
        </div>
        {msg.systemRows ? (
          <ul className="grid list-none gap-1.5 p-0">
            {msg.systemRows.map(([cmd, desc]) => (
              <li key={cmd} className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
                <span className="font-mono text-xs font-semibold text-accent-text">{cmd}</span>
                <span className="text-muted-foreground">{desc}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="whitespace-pre-line tabular-nums text-muted-foreground">{msg.content}</p>
        )}
      </li>
    );
  }

  if (msg.role === "user") {
    return (
      <li className="flex min-w-0 flex-col justify-self-end max-w-[min(88%,34rem)] sm:max-w-[min(82%,34rem)]">
        <div className="min-w-0 rounded-2xl border border-user-bubble-border bg-user-bubble px-4 py-3 text-[0.96rem] leading-relaxed text-foreground">
          <span className="sr-only">You: </span>
          {msg.thumbs?.length ? (
            <div className="mb-2 flex flex-wrap gap-2">
              {msg.thumbs.map((src, i) => (
                <button
                  key={i}
                  type="button"
                  onClick={() =>
                    onOpenLightbox({
                      items: (msg.thumbs ?? []).map((thumb, idx) => ({
                        src: thumb,
                        caption: `Attached image ${idx + 1}`,
                        alt: "Attached image",
                        filename: `attached-${idx + 1}.png`,
                      })),
                      index: i,
                    })
                  }
                  aria-label="View attached image full size"
                  className="overflow-hidden rounded-lg border border-border bg-subtle transition-colors hover:border-primary"
                >
                  <img
                    src={src}
                    alt="Attached image"
                    className="block max-h-36 max-w-44 object-cover"
                  />
                </button>
              ))}
            </div>
          ) : null}
          {msg.content ? (
            <p dir="auto" className="m-0 whitespace-pre-wrap break-words">
              {msg.content}
            </p>
          ) : null}
          {msg.steers?.filter((steer) => steer.taken).map((steer, i) => (
            <p key={i} dir="auto" className="m-0 mt-2 whitespace-pre-wrap break-words">
              {steer.text}
            </p>
          ))}
        </div>
        {copyText || msg.sent ? (
          <div className="mt-1 -me-2.5 flex items-center justify-end gap-1 [@media(pointer:coarse)]:-me-3.5">
            {msg.sent ? <SentTime at={msg.sent} /> : null}
            {copyText ? (
              <ReplyActions label="Message actions" copyLabel="Copy message" copied={copied} onCopy={copy} />
            ) : null}
          </div>
        ) : null}
        {copyText ? <span className="sr-only" role="status">{notice}</span> : null}
      </li>
    );
  }

  const turn = msg.turn;
  const site = !msg.streaming && !msg.stopped && msg.site && /^\/sites\/[A-Za-z0-9_-]{16,48}\/$/.test(msg.site.url)
    ? msg.site : null;
  const finished = !msg.streaming && turn !== undefined;
  const timing = finished ? formatReplyTiming(msg.timings?.reply_s, msg.timings?.tps, lang) : "";
  const stopped = finished && msg.stopped === true;
  const actions = finished && msg.content.trim() ? {
    copied,
    onCopy: copy,
    playing: isPlaying,
    loading: isLoadingAudio,
    onPlay: speechEnabled ? () => onTogglePlay(turn) : undefined,
  } : null;

  return (
    <li className="min-w-0">
      <span className="sr-only" translate="no">{assistantName}: </span>
      <ReplyContent
        content={site ? msg.content.replace(/\n\n\[Open site\]\([^\n]*\) · (private|public) · revision \d+$/, "") : msg.content}
        streaming={msg.streaming}
        responseMode={responseMode}
        reduceMotion={reduceMotion}
        steps={msg.steps}
        todos={replyTodos(msg)}
        run={live}
        lang={lang}
        onExpandVisual={onExpandVisual}
      />

      {site && <HostedResult receipt={site} />}
      {msg.replyImages?.length ? (
        <ReplyImages images={msg.replyImages} onOpen={onOpenLightbox} />
      ) : null}

      {/* The buttons start the line, under the reply's first letter; the timing follows them. */}
      {actions || timing || stopped ? (
        <div className="mt-2 -ms-2.5 flex min-h-9 flex-wrap items-center gap-x-2 [@media(pointer:coarse)]:-ms-3.5">
          {actions ? <ReplyActions label="Reply actions" {...actions} /> : null}
          {timing ? (
            <p lang={lang} dir={languageDir(lang)} className={cn("m-0 text-xs tabular-nums text-muted-foreground", !actions && "ms-2.5")}>
              {timing}
            </p>
          ) : null}
          {stopped ? <StoppedMark className={cn(!actions && !timing && "ms-2.5")} /> : null}
        </div>
      ) : null}
      {actions ? <span className="sr-only" role="status">{notice}</span> : null}
    </li>
  );
});

/** Marks a reply that was stopped before it finished: what it made is kept, nothing more is coming. */
export function StoppedMark({ className }: { className?: string }) {
  return (
    <p className={cn("m-0 inline-flex items-center gap-1.5 text-xs text-muted-foreground", className)}>
      <Square className="size-2.5 fill-current" aria-hidden="true" />
      <span>Stopped</span>
    </p>
  );
}

function Kbd({ children }: { children: React.ReactNode }) {
  return (
    <kbd className="rounded border border-border bg-subtle px-1.5 py-0.5 font-mono text-[0.7rem]">{children}</kbd>
  );
}

export function ChatView({
  profile,
  assistantName,
  messages,
  chatLoading,
  chatViewKey,
  busy,
  inputValue,
  errorText,
  notice,
  onNoticeHold,
  chatId,
  statusText,
  contextState,
  liveRun,
  otherRun,
  onOpenOtherRun,
  onStopOtherRun,
  pendingImages,
  recording,
  micDisabled,
  playingTurn,
  loadingTurn,
  slashCommands,
  responseMode,
  busySendMode,
  queue,
  effort,
  onEffortChange,
  reduceMotion,
  onInputChange,
  onSubmit,
  onStop,
  onSendQueued,
  onSaveQueued,
  onRemoveQueued,
  onNewChat,
  onAttachFiles,
  onRemoveImage,
  onToggleMic,
  voice,
  wakePhrases,
  handsFree,
  onToggleHandsFree,
  onCancelRequest,
  onTogglePlayTurn,
  onDismissSystemNote,
  onRunSlashCommand,
  onOpenLightbox,
  onExpandVisual,
  inputRef,
}: ChatViewProps) {
  const scrollRef = React.useRef<HTMLDivElement | null>(null);
  const messageListRef = React.useRef<HTMLOListElement | null>(null);
  const followRef = React.useRef(true);
  const lastViewRef = React.useRef(chatViewKey);
  const lastStreamRef = React.useRef<string | undefined>(undefined);
  const fileInputRef = React.useRef<HTMLInputElement | null>(null);
  const ctxWrapRef = React.useRef<HTMLDivElement | null>(null);
  const ctxTriggerRef = React.useRef<HTMLButtonElement | null>(null);
  const ctxDialogRef = React.useRef<HTMLDivElement | null>(null);
  const [showJump, setShowJump] = React.useState(false);
  const [dragOver, setDragOver] = React.useState(false);
  const [slashIndex, setSlashIndex] = React.useState(0);
  const [slashDismissed, setSlashDismissed] = React.useState(false);
  const [ctxOpen, setCtxOpen] = React.useState(false);
  const [effortOpen, setEffortOpen] = React.useState(false);
  // The queued message being edited in its row.
  const [editingId, setEditingId] = React.useState<string | null>(null);
  const send = composerSend(otherRun ? otherRun.title : undefined);
  const otherSend: BusySendMode = busySendMode === "queue" ? "steer" : "queue";
  const modKey = React.useMemo(
    () => (/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent) ? "⌘" : "Ctrl"),
    [],
  );
  const [isNarrow, setIsNarrow] = React.useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 639px)").matches,
  );
  const [isMobileLayout, setIsMobileLayout] = React.useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches,
  );

  React.useEffect(() => {
    const mqNarrow = window.matchMedia("(max-width: 639px)");
    const mqMobile = window.matchMedia("(max-width: 767px)");
    const onNarrow = (e: MediaQueryListEvent) => setIsNarrow(e.matches);
    const onMobile = (e: MediaQueryListEvent) => setIsMobileLayout(e.matches);
    mqNarrow.addEventListener("change", onNarrow);
    mqMobile.addEventListener("change", onMobile);
    return () => {
      mqNarrow.removeEventListener("change", onNarrow);
      mqMobile.removeEventListener("change", onMobile);
    };
  }, []);

  const closeCtxPopover = React.useCallback((restoreFocus = false) => {
    setCtxOpen(false);
    if (restoreFocus) {
      window.setTimeout(() => ctxTriggerRef.current?.focus({ preventScroll: true }), 0);
    }
  }, []);

  // Focus popover on open and dismiss on outside click or Escape
  React.useEffect(() => {
    if (!ctxOpen) return;
    ctxDialogRef.current?.focus({ preventScroll: true });
    const onDocClick = (e: MouseEvent) => {
      if (ctxWrapRef.current && !ctxWrapRef.current.contains(e.target as Node)) {
        closeCtxPopover(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        closeCtxPopover(true);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      window.removeEventListener("keydown", onKey);
    };
  }, [ctxOpen, closeCtxPopover]);

  // While a request is being said, Esc drops it, whatever has the focus; a reply goes on.
  const hearing = voice.kind === "hearing";
  React.useEffect(() => {
    if (!hearing) return;
    const onEsc = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || modalOpen(document)) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      onCancelRequest();
    };
    window.addEventListener("keydown", onEsc, { capture: true });
    return () => window.removeEventListener("keydown", onEsc, { capture: true });
  }, [hearing, onCancelRequest]);

  // Esc stops a running reply from anywhere on the page; text fields, dialogs and menus keep their own.
  const stopRef = React.useRef(onStop);
  stopRef.current = onStop;
  React.useEffect(() => {
    if (!busy) return;
    const onEsc = (e: KeyboardEvent) => {
      const stops = escStopsReply({
        key: e.key,
        defaultPrevented: e.defaultPrevented,
        isComposing: e.isComposing,
        alt: e.altKey,
        ctrl: e.ctrlKey,
        meta: e.metaKey,
        shift: e.shiftKey,
        busy,
        modalOpen: modalOpen(document),
        target: e.target instanceof HTMLElement ? e.target : null,
      });
      if (!stops) return;
      e.preventDefault();
      stopRef.current();
    };
    window.addEventListener("keydown", onEsc);
    return () => window.removeEventListener("keydown", onEsc);
  }, [busy]);

  const isEmpty = !chatLoading && messages.length === 0;
  const isStreaming = messages.some((m) => m.streaming);
  const canMic = Boolean(
    profile.speech && typeof navigator.mediaDevices?.getUserMedia === "function" && "AudioWorkletNode" in window,
  );
  const uploadingImages = pendingImages.some((i) => i.uploading);
  const hasReadyImages = pendingImages.some((i) => Boolean(i.id));
  const sendLooksEmpty = (!inputValue.trim() && !hasReadyImages) || uploadingImages;
  // Steers the running reply has not read yet wait above the box, as queued words do.
  const liveRequest = busy ? [...messages].reverse().find((m) => m.role === "user") : undefined;
  const pendingSteers = (liveRequest?.steers ?? []).filter((s) => !s.taken).map((s) => s.text);
  const inputDir = React.useMemo(() => detectTextDir(inputValue), [inputValue]);
  // For each row, the last request sent before it: a reply's language until it has its own words.
  const askedBefore = React.useMemo(() => {
    let last = "";
    return messages.map((msg) => {
      const before = last;
      if (msg.role === "user") last = msg.content;
      return before;
    });
  }, [messages]);

  const slashItems = React.useMemo<SlashSuggestion[]>(() => {
    if (slashDismissed || !inputValue.startsWith("/") || inputValue.includes("\n")) {
      return [];
    }
    const space = inputValue.indexOf(" ");
    if (space !== -1) {
      const head = inputValue.slice(0, space).toLowerCase();
      const canonical = SLASH_ALIASES[head] || head;
      const cmd = slashCommands.find((c) => c.name === canonical);
      const rest = inputValue.slice(space + 1).trimStart().toLowerCase();
      if (!cmd?.choices || rest.includes(" ")) return [];
      return cmd.choices
        .filter((choice) => !rest || choice.startsWith(rest) || inOrder(rest, choice))
        .map((choice) => ({
          value: `${cmd.name} ${choice}`,
          name: `${cmd.name} ${choice}`,
          hint: "",
          about: cmd.about,
          execute: true,
        }));
    }
    const typed = inputValue.toLowerCase();
    const prefix = slashCommands.filter((c) => c.name.startsWith(typed));
    const fuzzy = slashCommands.filter((c) => !c.name.startsWith(typed) && inOrder(typed, c.name));
    return [...prefix, ...fuzzy].map((c) => ({
      value: c.choices ? `${c.name} ` : c.name,
      name: c.name,
      hint: c.hint || "",
      about: c.about,
      execute: !c.choices,
    }));
  }, [slashDismissed, inputValue, slashCommands]);

  React.useEffect(() => {
    setSlashIndex(0);
    setSlashDismissed(false);
  }, [inputValue]);

  // The box is uncontrolled (`TypedTexts`): set it only to a draft that was not typed in it.
  const typedRef = React.useRef(new TypedTexts());
  React.useLayoutEffect(() => {
    const box = inputRef.current;
    if (!box || typedRef.current.rendered(inputValue)) return;
    if (box.value === inputValue) return;
    const { selectionStart, selectionEnd, value } = box;
    box.value = inputValue;
    // Dictated words are added at the end: a caret inside the text stays where it was.
    if (document.activeElement === box && selectionEnd < value.length && inputValue.startsWith(value.slice(0, selectionEnd))) {
      box.setSelectionRange(selectionStart, selectionEnd);
    } else {
      box.scrollTop = box.scrollHeight;
    }
  }, [inputValue, inputRef]);

  React.useEffect(() => {
    if (!slashItems.length) return;
    document.getElementById(`slash-opt-${slashIndex}`)?.scrollIntoView({ block: "nearest" });
  }, [slashIndex, slashItems.length]);

  const hasMessages = !chatLoading && messages.length > 0;
  const latest = messages.at(-1);
  const streamId = latest?.streaming ? latest.id : undefined;
  const syncScroll = React.useCallback(() => {
    const el = scrollRef.current;
    if (!el || !hasMessages) {
      setShowJump(false);
      return;
    }
    if (followRef.current) el.scrollTop = el.scrollHeight;
    setShowJump(!followRef.current && el.scrollHeight - el.scrollTop - el.clientHeight > 64);
  }, [hasMessages]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el || !hasMessages) return;
    followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 64;
    setShowJump(!followRef.current);
  };

  React.useLayoutEffect(() => {
    // Read the user's last scroll decision, not the distance after new content expanded.
    if (lastViewRef.current !== chatViewKey || (streamId && lastStreamRef.current !== streamId)) {
      followRef.current = true;
    }
    lastViewRef.current = chatViewKey;
    lastStreamRef.current = streamId;
    syncScroll();
  }, [chatViewKey, messages, streamId, syncScroll]);

  React.useLayoutEffect(() => {
    const viewport = scrollRef.current;
    const list = messageListRef.current;
    if (!viewport || !list) return;
    // Images and composer/viewport resizing can change the distance without a message update.
    const observer = new ResizeObserver(syncScroll);
    observer.observe(viewport);
    observer.observe(list);
    return () => observer.disconnect();
  }, [syncScroll]);

  const scrollToBottom = () => {
    followRef.current = true;
    syncScroll();
  };

  const applySlash = (item: SlashSuggestion, execute: boolean) => {
    if (execute) {
      onInputChange("");
      onRunSlashCommand(item.value.trim());
    } else {
      onInputChange(item.value);
      inputRef.current?.focus();
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (slashItems.length && !e.nativeEvent.isComposing) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSlashIndex((i) => (i + 1) % slashItems.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSlashIndex((i) => (i - 1 + slashItems.length) % slashItems.length);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setSlashDismissed(true);
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        applySlash(slashItems[slashIndex] ?? slashItems[0], false);
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const chosen = slashItems[slashIndex] ?? slashItems[0];
        if (inputValue.trim().includes(" ")) {
          onSubmit();
        } else {
          applySlash(chosen, chosen.execute);
        }
        return;
      }
    }
    if (e.nativeEvent.isComposing) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      // While a reply runs, Enter does the chosen action and Ctrl/⌘+Enter the other one.
      onSubmit(busy ? (e.ctrlKey || e.metaKey ? otherSend : busySendMode) : undefined);
      return;
    }
    if (e.key === "Escape" && busy && !effortOpen) {
      e.preventDefault();
      onStop();
      return;
    }
    if (e.key === "ArrowUp" && !inputValue && queue.items.length) {
      e.preventDefault();
      setEditingId(queue.items[queue.items.length - 1]!.id);
    }
  };

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    if (!profile.vision || busy) return;
    const files = Array.from(e.clipboardData?.items || [])
      .filter((item) => item.kind === "file" && ALLOWED_IMAGE_TYPES.has(item.type))
      .map((item) => item.getAsFile())
      .filter((f): f is File => Boolean(f));
    if (files.length) {
      e.preventDefault();
      onAttachFiles(files);
    }
  };

  const { pct: ctxPct, level: ctxLevel } = contextState?.window ? contextFigure(contextState) : { pct: 0, level: "" };
  const ctxRemaining = contextState?.window
    ? Math.max(0, contextState.window - contextState.used)
    : 0;
  // The run's own working time, for the queue's line, moving as the run goes on.
  const workedSeconds = useWorkedSeconds(liveRun?.startedAt);

  const isCenteredEmpty = isEmpty && !isMobileLayout;
  // The composer is a new element in each tree (`composerLayout`): focus in it goes to the new box.
  const layout = composerLayout({ isEmpty, isMobileLayout });
  const layoutRef = React.useRef(layout);
  const focusInComposerRef = React.useRef(false);
  React.useLayoutEffect(() => {
    const before = layoutRef.current;
    layoutRef.current = layout;
    const active = document.activeElement;
    const lost = !active || active === document.body;
    if (keepsComposerFocus({ before, after: layout, hadFocus: focusInComposerRef.current, lost })) {
      inputRef.current?.focus({ preventScroll: true });
    }
  }, [layout, inputRef]);
  // The running reply's todo list sits above the message box until its run ends.
  const docked = runTodos(messages);
  const composerSection = (
    <div
      onFocus={() => {
        focusInComposerRef.current = true;
      }}
      onBlur={(event) => {
        // A removed element can blur as it goes: that is the move this tracks, not focus leaving.
        if (event.currentTarget.isConnected && !event.currentTarget.contains(event.relatedTarget)) {
          focusInComposerRef.current = false;
        }
      }}
      className={cn(
        "mx-auto w-full max-w-[48rem]",
        isCenteredEmpty ? "pt-1" : "px-3 pt-1.5 pb-2 md:px-6 md:pb-3.5",
      )}
    >
      {errorText ? (
        <p role="alert" className="mb-2 px-1 text-sm text-error-text break-words">
          {errorText}
        </p>
      ) : null}

      {/* Always on the page, so a screen reader hears the line when it appears. */}
      <NoticeLine notice={notice} hidden={Boolean(errorText)} onHold={onNoticeHold} />
      <VoiceLine voice={voice} phrases={wakePhrases} onCancel={onCancelRequest} />

      <div className="relative">
        {slashItems.length > 0 ? (
          <div
            id="slash-menu"
            role="listbox"
            aria-label="Slash commands"
            className={cn(
              "animate-popover-enter absolute inset-x-0 z-20 grid gap-0.5 overflow-y-auto overscroll-contain rounded-xl border border-border bg-surface p-1.5 shadow-float",
              isCenteredEmpty
                ? "top-[calc(100%+0.45rem)] max-h-[min(15rem,38dvh)]"
                : "bottom-[calc(100%+0.45rem)] max-h-[min(17rem,42dvh)]",
            )}
          >
            {slashItems.map((item, idx) => (
              <div
                key={item.value}
                id={`slash-opt-${idx}`}
                role="option"
                aria-selected={idx === slashIndex}
                onMouseDown={(e) => {
                  e.preventDefault();
                  applySlash(item, item.execute);
                }}
                className={cn(
                  "flex min-h-9.5 cursor-pointer flex-col items-start justify-center gap-0.5 rounded-lg border px-2.5 py-1.5 text-sm sm:min-h-9 sm:flex-row sm:items-baseline sm:justify-between sm:gap-3 sm:px-3",
                  idx === slashIndex
                    ? "border-accent-border bg-accent-tint"
                    : "border-transparent hover:bg-hover",
                )}
              >
                <span className="whitespace-nowrap font-mono text-xs font-medium text-accent-text">
                  {item.name}
                  {item.hint ? (
                    <span className="ml-1.5 font-normal text-muted-foreground">{item.hint}</span>
                  ) : null}
                </span>
                <span className="max-w-full truncate text-xs text-muted-foreground sm:text-right">
                  {item.about}
                </span>
              </div>
            ))}
          </div>
        ) : null}

        {otherRun ? (
          <OtherRunNotice
            chat={otherRun.chat}
            title={otherRun.title}
            startedAt={otherRun.startedAt}
            onOpen={onOpenOtherRun}
            onStop={onStopOtherRun}
          />
        ) : null}

        {docked ? <TodoList todos={docked} live docked /> : null}

        <FollowUpQueue
          queue={queue}
          chatId={chatId}
          runningWords={liveRequest?.content}
          editing={editingId}
          onEdit={setEditingId}
          onEditEnd={() => setEditingId(null)}
          onSave={onSaveQueued}
          onFocusComposer={() => inputRef.current?.focus()}
          pendingSteers={pendingSteers}
          busy={busy}
          workedSeconds={workedSeconds}
          elsewhere={otherRun ? otherRun.title : undefined}
          onSend={onSendQueued}
          onRemove={onRemoveQueued}
        />

        <form
          onSubmit={(e) => {
            e.preventDefault();
            onSubmit(busy ? busySendMode : undefined);
          }}
        >
          <div
            onDragOver={(e) => {
              if (!profile.vision || busy) return;
              if (Array.from(e.dataTransfer?.types || []).includes("Files")) {
                e.preventDefault();
                setDragOver(true);
              }
            }}
            onDragLeave={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragOver(false);
            }}
            onDrop={(e) => {
              setDragOver(false);
              if (!profile.vision || busy) return;
              const files = Array.from(e.dataTransfer?.files || []);
              if (files.length) {
                e.preventDefault();
                onAttachFiles(files);
              }
            }}
            data-dragging={dragOver || undefined}
            dir={inputDir}
            className={cn(
              "composer-field grid gap-1.5 rounded-2xl border px-3 py-2 shadow-field transition-[border-color,box-shadow,background-color] duration-150 sm:ps-3.5 sm:pe-2",
              isCenteredEmpty ? "sm:py-2.5 md:ps-4 md:pe-2.5" : "sm:py-2",
            )}
          >
            {pendingImages.length > 0 ? (
              <div className="flex flex-wrap gap-2 pb-0.5">
                {pendingImages.map((img) => (
                  <div
                    key={img.localId}
                    className={cn(
                      "inline-flex max-w-full items-center gap-2 rounded-lg border border-border bg-surface p-1 pr-1.5 text-xs sm:max-w-52",
                      img.uploading && "opacity-70",
                    )}
                  >
                    <img
                      src={img.url}
                      alt=""
                      className="size-8 shrink-0 rounded-md bg-subtle object-cover"
                    />
                    <div className="grid min-w-0 leading-tight">
                      <span className="truncate font-medium text-foreground">{img.name}</span>
                      <span className="text-xs tabular-nums text-muted-foreground">
                        {img.uploading ? "Uploading…" : `${img.width}×${img.height}`}
                      </span>
                    </div>
                    <button
                      type="button"
                      aria-label={`Remove ${img.name}`}
                      onClick={() => onRemoveImage(img.localId)}
                      className="hit-expand inline-grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-hover hover:text-foreground"
                    >
                      <X className="size-3.5" aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>
            ) : null}

            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end sm:gap-2">
              <label htmlFor="message" className="sr-only">
                Message {assistantName}
              </label>
              <textarea
                ref={inputRef}
                id="message"
                name="message"
                dir="auto"
                rows={1}
                maxLength={MAX_MESSAGE_LEN}
                autoComplete="off"
                // A text box with its command list: a textarea may not take the combobox role.
                aria-autocomplete="list"
                aria-controls={slashItems.length > 0 ? "slash-menu" : undefined}
                aria-activedescendant={slashItems.length > 0 ? `slash-opt-${slashIndex}` : undefined}
                placeholder={
                  isNarrow
                    ? `Message ${assistantName}…`
                    : `Message ${assistantName}… (type / for commands)`
                }
                defaultValue={inputValue}
                onChange={(e) => {
                  typedRef.current.typed(e.target.value);
                  onInputChange(e.target.value);
                }}
                onKeyDown={handleKeyDown}
                onPaste={handlePaste}
                onBlur={() => window.setTimeout(() => setSlashDismissed(true), 120)}
                className="composer-textarea max-h-[24dvh] w-full resize-none overflow-y-auto border-0 bg-transparent text-base leading-snug text-foreground placeholder:text-muted-foreground focus:outline-none md:text-[0.95rem] md:leading-normal"
              />

              <input
                ref={fileInputRef}
                id="image-input"
                type="file"
                accept="image/png,image/jpeg,image/webp,image/gif,image/bmp"
                multiple
                hidden
                onChange={(e) => {
                  const files = e.target.files ? Array.from(e.target.files) : [];
                  e.target.value = "";
                  if (files.length) onAttachFiles(files);
                }}
              />

              <div className={cn("flex items-center justify-between gap-1.5 sm:justify-end", isCenteredEmpty ? "sm:gap-2" : "sm:gap-1.5")}>
                <div className={cn("flex items-center", isCenteredEmpty ? "gap-2" : "gap-1.5")}>
                    {profile.vision ? (
                      <button
                        type="button"
                        disabled={busy}
                        title="Attach image"
                        aria-label="Attach image"
                        onClick={() => fileInputRef.current?.click()}
                        className={cn(
                          "hit-expand composer-control inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96] sm:size-9.5 sm:rounded-xl",
                          // Unusable during a reply: on a phone, its room goes to Steer, Queue and Stop.
                          busy && "max-sm:hidden",
                        )}
                      >
                        <ImagePlus className="size-4" aria-hidden="true" />
                      </button>
                    ) : null}

                    {canMic ? (
                      <button
                        type="button"
                        disabled={(busy && !recording) || micDisabled}
                        title={recording ? "Finish speaking" : "Speak your message"}
                        aria-label={recording ? "Finish speaking" : "Speak your message"}
                        onClick={onToggleMic}
                        className={cn(
                          "hit-expand inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96] sm:size-9.5 sm:rounded-xl",
                          busy && !recording && "max-sm:hidden",
                          recording
                            ? "border-destructive bg-destructive text-destructive-foreground hover:brightness-95"
                            : "composer-control",
                        )}
                      >
                        <Mic className="size-4" aria-hidden="true" />
                      </button>
                    ) : null}

                    {canMic && profile.hands_free ? (
                      <button
                        type="button"
                        aria-pressed={handsFree}
                        title={handsFree ? "Stop listening for the wake word" : "Listen for the wake word"}
                        aria-label="Hands-free listening"
                        onClick={onToggleHandsFree}
                        className={cn(
                          "hit-expand inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96] sm:size-9.5 sm:rounded-xl",
                          busy && "max-sm:hidden",
                          handsFree
                            ? "border-accent-border bg-primary text-primary-foreground hover:bg-primary-hover"
                            : "composer-control",
                        )}
                      >
                        <Ear className="size-4" aria-hidden="true" />
                      </button>
                    ) : null}

                    <EffortPicker
                      effort={effort}
                      onChange={onEffortChange}
                      iconOnly={isNarrow && busy}
                      onOpenChange={setEffortOpen}
                    />
                  </div>

                <div className={cn("ms-auto flex flex-wrap items-center justify-end sm:ms-0", isCenteredEmpty ? "gap-2" : "gap-1.5")}>
                  {busy ? (
                    <>
                      {!sendLooksEmpty ? (
                        <>
                          <button
                            type="button"
                            dir="ltr"
                            onClick={() => onSubmit(otherSend)}
                            aria-label={otherSend === "queue" ? "Queue message for after this reply" : "Steer this reply"}
                            title={otherSend === "queue" ? `Send after this reply (${modKey}+Enter)` : `Add to this reply now (${modKey}+Enter)`}
                            className="hit-expand composer-control inline-flex min-h-9 shrink-0 items-center justify-center gap-1.5 rounded-full border px-3 max-[359px]:px-2.5 text-xs font-semibold motion-safe:active:scale-[0.96] sm:min-h-9.5 sm:rounded-xl sm:text-sm"
                          >
                            {otherSend === "queue" ? (
                              <ListPlus className="size-4" aria-hidden="true" />
                            ) : (
                              <CornerDownRight className="size-4" aria-hidden="true" />
                            )}
                            <span>{otherSend === "queue" ? "Queue" : "Steer"}</span>
                          </button>
                          <button
                            type="submit"
                            dir="ltr"
                            aria-label={busySendMode === "queue" ? "Queue message for after this reply" : "Steer this reply"}
                            title={busySendMode === "queue" ? "Send after this reply (Enter)" : "Add to this reply now (Enter)"}
                            className="hit-expand inline-flex min-h-9 items-center justify-center gap-1 rounded-full bg-primary px-3 max-[359px]:px-2.5 text-xs font-semibold text-primary-foreground transition-[color,background-color,opacity,transform] duration-150 hover:bg-primary-hover active:opacity-90 motion-safe:active:scale-[0.98] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:min-h-9.5 sm:rounded-xl sm:px-3.5 sm:text-sm"
                          >
                            <span>{busySendMode === "queue" ? "Queue" : "Steer"}</span>
                            <ArrowUp className="size-3.5 max-[359px]:hidden sm:size-4" aria-hidden="true" />
                          </button>
                        </>
                      ) : null}
                      <Button
                        variant="destructive"
                        dir="ltr"
                        onClick={onStop}
                        aria-label="Stop reply"
                        title="Stop reply (Esc)"
                        className="hit-expand min-h-9 rounded-full px-3 max-[359px]:px-2.5 text-xs sm:min-h-9.5 sm:rounded-xl sm:px-3.5 sm:text-sm"
                      >
                        <Square className="size-3 fill-current sm:size-3.5" aria-hidden="true" />
                        <span>Stop</span>
                      </Button>
                    </>
                  ) : (
                    <button
                      type="submit"
                      dir="ltr"
                      disabled={sendLooksEmpty}
                      aria-label={send.aria}
                      className={cn(
                        "hit-expand inline-flex items-center justify-center gap-1.5 rounded-full text-sm font-semibold transition-[color,background-color,border-color,opacity,transform] duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-9.5 sm:w-auto sm:rounded-xl sm:px-3.5",
                        send.queues ? "h-9 px-3" : "size-9",
                        sendLooksEmpty
                          ? "composer-control border"
                          : "bg-primary text-primary-foreground hover:bg-primary-hover active:opacity-90 motion-safe:active:scale-[0.97]",
                      )}
                    >
                      <span className={send.queues ? undefined : "hidden sm:inline"}>{send.label}</span>
                      {send.queues ? (
                        <ListPlus className="size-4" aria-hidden="true" />
                      ) : (
                        <ArrowUp className="size-4" aria-hidden="true" />
                      )}
                    </button>
                  )}
                </div>
              </div>
            </div>
          </div>
        </form>
      </div>

      <div
        className={cn(
          "flex flex-wrap items-center justify-between gap-x-3 gap-y-1 px-1 text-xs text-muted-foreground",
          isCenteredEmpty ? "pt-2.5" : "pt-0.5 md:pt-1.5",
        )}
      >
        {busy ? (
          <span className="hidden lg:inline">
            <Kbd>Enter</Kbd> {busySendMode === "queue" ? "queue" : "steer"} · <Kbd>{modKey}</Kbd> + <Kbd>Enter</Kbd>{" "}
            {otherSend === "queue" ? "queue" : "steer"} · <Kbd>Esc</Kbd> stop
          </span>
        ) : (
          <span className="hidden lg:inline">
            <Kbd>Enter</Kbd> {send.hint} · <Kbd>Shift</Kbd> + <Kbd>Enter</Kbd> line · <Kbd>/</Kbd> commands
          </span>
        )}

        <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2.5 gap-y-1">
          {inputValue.length >= 8000 ? (
            <span
              className={cn(
                "tabular-nums",
                inputValue.length >= 9500 && "font-semibold text-warn",
              )}
            >
              {numberFormat.format(inputValue.length)} / {numberFormat.format(MAX_MESSAGE_LEN)}
            </span>
          ) : null}

          <ComposerStatus text={statusText} />

          {hasMessages && contextState?.window ? (
            <div ref={ctxWrapRef} className="relative hidden shrink-0 md:block">
              <button
                ref={ctxTriggerRef}
                type="button"
                aria-expanded={ctxOpen}
                aria-haspopup="dialog"
                onClick={() => setCtxOpen((o) => !o)}
                title="Inspect context window usage"
                className={cn(
                  "inline-flex min-h-7 items-center gap-1.5 rounded-full border px-2.5 text-xs tabular-nums transition-colors",
                  ctxLevel === "high"
                    ? "border-error-border bg-error-tint text-error-text"
                    : ctxLevel === "warn"
                      ? "border-warn-border bg-warn-tint text-warn"
                      : ctxOpen
                        ? "border-accent-border bg-accent-tint text-accent-text"
                        : "border-border bg-subtle text-muted-foreground hover:border-border-strong hover:bg-hover hover:text-foreground",
                )}
              >
                <span className="h-1.5 w-8 overflow-hidden rounded-full bg-track" aria-hidden="true">
                  <span
                    className={cn(
                      "block h-full rounded-full transition-[width]",
                      ctxLevel === "high"
                        ? "bg-error-text"
                        : ctxLevel === "warn"
                          ? "bg-warn"
                          : "bg-primary",
                    )}
                    style={{ width: `${ctxPct}%` }}
                  />
                </span>
                <span>
                  Context {contextState.estimated && contextState.used > 0 ? "~" : ""}
                  {formatTokens(contextState.used)} / {formatTokens(contextState.window)}
                  {contextState.used > 0 ? ` (${ctxPct}%)` : ""}
                </span>
              </button>

              {ctxOpen ? (
                <div
                  ref={ctxDialogRef}
                  role="dialog"
                  tabIndex={-1}
                  aria-label="Context window usage"
                  className="animate-popover-enter absolute bottom-[calc(100%+0.5rem)] end-0 z-30 grid w-72 max-w-[calc(100vw-2rem)] gap-3 rounded-xl border border-border-strong bg-elevated p-3.5 text-left text-foreground shadow-dialog focus:outline-none"
                >
                  <div className="flex items-center justify-between gap-2">
                    <strong className="text-xs font-semibold text-foreground">
                      Context window
                    </strong>
                    <span
                      className={cn(
                        "text-xs font-semibold tabular-nums",
                        ctxLevel === "high"
                          ? "text-error-text"
                          : ctxLevel === "warn"
                            ? "text-warn"
                            : "text-accent-text",
                      )}
                    >
                      {ctxPct}% used
                    </span>
                  </div>

                  <div className="h-2 w-full overflow-hidden rounded-full bg-track" aria-hidden="true">
                    <div
                      className={cn(
                        "h-full rounded-full transition-[width]",
                        ctxLevel === "high"
                          ? "bg-error-text"
                          : ctxLevel === "warn"
                            ? "bg-warn"
                            : "bg-primary",
                      )}
                      style={{ width: `${ctxPct}%` }}
                    />
                  </div>

                  <dl className="m-0 grid gap-1.5 text-xs tabular-nums">
                    <div className="flex justify-between gap-2">
                      <dt className="text-muted-foreground">Used</dt>
                      <dd className="m-0 font-medium text-foreground">
                        {contextState.estimated && contextState.used > 0 ? "~" : ""}
                        {numberFormat.format(contextState.used)} tokens
                      </dd>
                    </div>
                    <div className="flex justify-between gap-2">
                      <dt className="text-muted-foreground">Remaining</dt>
                      <dd className="m-0 font-medium text-foreground">
                        {contextState.estimated && contextState.used > 0 ? "~" : ""}
                        {numberFormat.format(ctxRemaining)} tokens
                      </dd>
                    </div>
                    <div className="flex justify-between gap-2">
                      <dt className="text-muted-foreground">Capacity</dt>
                      <dd className="m-0 font-medium text-foreground">
                        {numberFormat.format(contextState.window)} tokens
                      </dd>
                    </div>
                    {contextState.turns > 0 ? (
                      <div className="flex justify-between gap-2">
                        <dt className="text-muted-foreground">Exchanges</dt>
                        <dd className="m-0 font-medium text-foreground">
                          {contextState.turns} {contextState.turns === 1 ? "turn" : "turns"}
                        </dd>
                      </div>
                    ) : null}
                  </dl>

                  <p className="m-0 text-xs leading-relaxed text-muted-foreground">
                    Jarvis compacts a long run by itself. Start a new chat to reset the window.
                  </p>

                  <div className="flex items-center justify-between gap-2 border-t border-border pt-2.5">
                    <Button
                      variant="secondary"
                      size="xs"
                      disabled={busy}
                      onClick={() => {
                        setCtxOpen(false);
                        onNewChat();
                      }}
                    >
                      <Plus className="size-3.5" aria-hidden="true" />
                      <span>New chat</span>
                    </Button>
                    <button
                      type="button"
                      onClick={() => closeCtxPopover(true)}
                      className="rounded-md px-2 py-1 text-xs font-medium text-muted-foreground hover:bg-hover hover:text-foreground"
                    >
                      Close
                    </button>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );

  if (isEmpty && isMobileLayout) {
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
          <div className="empty-chat-stage mx-auto flex min-h-full w-full max-w-[36rem] flex-col justify-between gap-5 px-3.5 pt-6 pb-2.5">
            {/* Anchored from the top like the desktop one: a notice or queue under it never moves it. */}
            <div className="mt-[clamp(0rem,6dvh,3rem)] flex flex-col items-center gap-1.5 text-center">
              <img
                src="/mark.svg"
                alt=""
                width={36}
                height={36}
                className="empty-chat-mark block shrink-0 rounded-xl"
              />
              <h2 className="font-display text-[1.4rem] font-semibold tracking-[-0.025em] text-foreground">
                How can I help?
              </h2>
              <p className="max-w-[32ch] text-[0.8125rem] leading-relaxed text-muted-foreground">
                Ask anything, attach an image, or tap the mic to speak.
              </p>
            </div>

            <div
              role="group"
              aria-label="Starter prompts"
              className="empty-chat-starters grid grid-cols-1 gap-2 min-[360px]:grid-cols-2"
            >
              {STARTER_PROMPTS.map(({ label, prompt, Icon }) => (
                <button
                  key={label}
                  type="button"
                  onClick={() => {
                    onInputChange(prompt);
                    inputRef.current?.focus();
                  }}
                  className="empty-chat-starter-card group flex min-h-12 flex-col items-start justify-between gap-1 rounded-xl border border-border bg-subtle px-3 py-2 text-left transition-[color,background-color,border-color,transform] duration-150 hover:border-border-strong hover:bg-hover active:bg-active motion-safe:active:scale-[0.985] min-[360px]:last:odd:col-span-2"
                >
                  <span className="inline-flex items-center gap-1.5 text-[0.8rem] font-semibold text-foreground">
                    <Icon
                      className="size-3.5 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground"
                      aria-hidden="true"
                    />
                    <span>{label}</span>
                  </span>
                  <span className="empty-chat-starter-desc line-clamp-2 text-[0.72rem] leading-snug text-muted-foreground">
                    {prompt}
                  </span>
                </button>
              ))}
            </div>
          </div>
        </div>

        <footer className="border-t border-border/60 bg-surface pt-1">{composerSection}</footer>
      </div>
    );
  }

  if (isEmpty) {
    return (
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
        {/* The heading is anchored from the top, not centred with what is under it: the notice and the
            queue that appear above the box grow downwards and never move it. */}
        <div className="empty-chat-stage mx-auto flex min-h-full w-full max-w-[48rem] flex-col items-center justify-start gap-4 px-3 pb-6 pt-[clamp(1.5rem,22dvh,16rem)] md:px-6 md:pb-[10dvh]">
          <div className="flex max-w-xl flex-col items-center gap-2.5 text-center sm:gap-3.5">
            <img
              src="/mark.svg"
              alt=""
              width={48}
              height={48}
              className="empty-chat-mark block shrink-0 max-[480px]:hidden"
            />
            <h2 className="font-display text-2xl font-semibold tracking-[-0.03em] text-foreground sm:text-3xl">
              How can I help?
            </h2>
            <p className="max-w-[42ch] text-sm text-muted-foreground sm:text-[0.95rem]">
              Ask a question, plan a project, or speak with the microphone.
            </p>
          </div>

          {composerSection}

          <div
            role="group"
            aria-label="Starter prompts"
            className="empty-chat-starters mt-2 flex flex-wrap justify-center gap-2.5 sm:gap-3 md:mt-4"
          >
            {STARTER_PROMPTS.map(({ label, prompt, Icon }) => (
              <button
                key={label}
                type="button"
                onClick={() => {
                  onInputChange(prompt);
                  inputRef.current?.focus();
                }}
                className="group inline-flex min-h-11 items-center gap-1.5 rounded-full border border-border bg-subtle px-3.5 text-xs font-medium text-muted-foreground transition-[color,background-color,border-color,transform] duration-150 hover:border-border-strong hover:bg-hover hover:text-foreground active:bg-active motion-safe:active:scale-[0.985] md:min-h-9"
              >
                <Icon className="size-3.5 text-muted-foreground transition-colors group-hover:text-foreground" aria-hidden="true" />
                <span>{label}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="relative flex min-h-0 flex-1 flex-col">
        <div
          ref={scrollRef}
          tabIndex={0}
          role="region"
          aria-label="Conversation"
          onScroll={handleScroll}
          className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain px-3.5 py-4 md:px-7 md:py-5 focus-visible:-outline-offset-2"
        >
          {chatLoading ? (
            <ChatThreadSkeleton />
          ) : (
            <ol
              ref={messageListRef}
              aria-label="Messages"
              className="mx-auto grid w-full max-w-[46rem] list-none grid-cols-[minmax(0,1fr)] gap-7 p-0 pt-2 pb-16"
            >
              {messages.map((msg, i) => (
                <MessageRow
                  key={msg.id}
                  msg={msg}
                  asked={msg.role === "assistant" ? askedBefore[i] : undefined}
                  live={msg.streaming ? (liveRun ?? undefined) : undefined}
                  assistantName={assistantName}
                  speechEnabled={Boolean(profile.speech)}
                  responseMode={responseMode}
                  reduceMotion={reduceMotion}
                  isPlaying={msg.turn !== undefined && playingTurn === msg.turn}
                  isLoadingAudio={msg.turn !== undefined && loadingTurn === msg.turn}
                  onTogglePlay={onTogglePlayTurn}
                  onDismissNote={onDismissSystemNote}
                  onOpenLightbox={onOpenLightbox}
                  onExpandVisual={onExpandVisual}
                />
              ))}
            </ol>
          )}
        </div>

        {showJump ? <JumpToBottom streaming={isStreaming} onJump={scrollToBottom} /> : null}
      </div>

      <footer>{composerSection}</footer>
    </div>
  );
}
