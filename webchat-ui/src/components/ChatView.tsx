import * as React from "react";
import { readSettings, SettingRequest, SettledSettings, type SettingControls } from "./SettingRequest";
import { Clarification, splitQuestions } from "./Clarification";
import { HomeGreeting, HomePanels, type HomeProps } from "@/components/ChatHome";
import {
  ArrowDown,
  ArrowUp,
  AudioLines,
  Mic,
  Plus,
  Square,
  X,
  SquareTerminal,
} from "@/lib/icons";
import { EffortPicker, DraftEffort } from "@/components/EffortPicker";
import { BackgroundTasks } from "@/components/BackgroundTasks";
import { FollowUpQueue } from "@/components/FollowUpQueue";
import type { TasksView } from "@/lib/tasks";
import { PendingFiles, SentFiles } from "@/components/Attachments";
import { dropped, splitFiles } from "@/lib/attachments";
import { NoticeLine } from "@/components/NoticeLine";
import { LimitNotice } from "@/components/UsageView";
import { LoadError } from "@/components/ui/load-error";
import { compaction } from "@contracts/texts.json";
import { composerSend } from "@/lib/noticeWords";
import { TodoList } from "@/components/TodoList";
import { pinnedTodos, todoListKey } from "@/lib/todos";
import { OtherRunNotice } from "@/components/OtherRunNotice";
import { ReplyActions, useReplyCopy } from "@/components/ReplyActions";
import { HostedResult } from "@/components/SitesView";
import { ReplyContent } from "@/components/ReplyContent";
import { ReplyImages } from "@/components/ReplyImages";
import { RunStatus, type LiveRun } from "@/components/StepLog";
import { Button } from "@/components/ui/button";
import { ChatThreadSkeleton } from "@/components/ui/skeleton";
import {
  ALLOWED_IMAGE_TYPES,
  MAX_MESSAGE_LEN,
  numberFormat,
} from "@/lib/api";
import { detectReplyLanguage, languageDir, replyLabels } from "@/lib/replyLanguage";
import { BidiText } from "@/components/BidiText";
import { composerLayout, keepsComposerFocus, wrapsInline } from "@/lib/composerFocus";
import { ContextDisclosure } from "./StatusDetails";
import { formatReplyTiming, replyRate, thoughtTiming } from "@/lib/replyTiming";
import { useVisibleClock } from "@/lib/refreshable";
import { sentTime, TimeFormatContext } from "@/lib/sentTime";
import { TypedTexts } from "@/lib/typedTexts";
import { cn, detectTextDir } from "@/lib/utils";
import { escStopsReply, modalOpen } from "@/lib/escStop";
import { VoiceLine, type Voice } from "@/components/VoiceLine";
import { useNow } from "@/lib/useNow";
import type {
  ComposerSendMode,
  ChatMessage,
  ContextState,
  EffortLevel,
  ExpandedVisualPayload,
  LightboxState,
  PendingFile,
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
  home: HomeProps;
  profile: Profile;
  assistantName: string;
  messages: ChatMessage[];
  onLoadSteps?: (request: string) => Promise<void>;
  chatLoading: boolean;
  refreshingChat: boolean;
  /** Why the open chat could not be loaded. What was shown of it before stays, and nothing can be sent. */
  loadError?: string;
  onRetryLoad: () => void;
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
  manualCompactAt?: number;
  /** Jarvis works in another chat of the profile: what a message typed here waits for. */
  otherRun: { chat: string; title: string; startedAt: number } | null;
  onOpenOtherRun: () => void;
  onStopOtherRun: () => void;
  pendingImages: PendingImage[];
  pendingFiles: PendingFile[];
  recording: boolean;
  playingTurn: number | null;
  loadingTurn: number | null;
  slashCommands: SlashCommand[];
  responseMode: ResponseMode;
  /** The open chat's queue, as the server keeps it. */
  queue: QueueView;
  effort: EffortLevel;
  onOpenMobileOptions: () => void;
  onOpenLimits: () => void;
  onEffortChange: (level: EffortLevel) => void;
  reduceMotion: boolean;
  onInputChange: (val: string) => void;
  /** Send; while a reply runs, `action` says whether to interrupt or queue the message. */
  onSubmit: (action?: ComposerSendMode) => void;
  onAnswer?: (text: string) => void;
  settings?: SettingControls;
  onStop: () => void;
  onSendQueued: (id: string) => void;
  /** Save a queued message's new words in place; false when they could not be saved. */
  onSaveQueued: (id: string, text: string) => Promise<boolean>;
  onRemoveQueued: (id: string) => void;
  /** The commands that go on beside this chat. */
  tasks: TasksView;
  stoppingTasks: ReadonlySet<string>;
  onStopTask: (id: string) => void;
  onNewChat: () => void;
  onAttachFiles: (files: File[], hasFolder?: boolean) => void;
  onRemoveImage: (localId: string) => void;
  onRemoveFile: (localId: string) => void;
  onRetryFile: (localId: string) => void;
  onOpenFile?: (path: string) => void;
  onToggleMic: () => void;
  voice: Voice;
  wakePhrases: string[];
  handsFree: boolean;
  onToggleHandsFree: () => void;
  onCancelRequest: () => void;
  onTogglePlayTurn: (turn: number) => void;
  onDismissSystemNote: (id: string) => void;
  onRunSlashCommand: (raw: string, interrupt?: boolean) => void;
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

/** The same target sends the draft, or stops an active reply when there is no draft. */
export function ComposerAction({ busy, empty, uploading = false, label, onStop, onSend }: {
  busy: boolean;
  empty: boolean;
  /** The message waits for its files. */
  uploading?: boolean;
  label: string;
  onStop: () => void;
  onSend: () => void;
}) {
  if (!busy && empty) return null;
  const stop = busy && empty;
  const held = uploading && !stop;
  return (
    <Button size="icon-touch" aria-disabled={held || undefined}
      aria-label={stop ? "Stop reply" : label} title={stop ? "Stop reply (Esc)" : held ? "Files are still uploading" : label}
      className="rounded-full aria-disabled:opacity-50" onClick={stop ? onStop : onSend}>
      {stop ? <Square className="size-4 fill-current" aria-hidden="true" />
        : <ArrowUp className="size-5" aria-hidden="true" />}
    </Button>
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
function SentTime({ at, duration }: { at: number; duration?: string }) {
  const clock = React.useContext(TimeFormatContext);
  const { short, full, iso } = sentTime(at, new Date(), undefined, clock);
  return (
    <time dateTime={iso} title={duration ? `${full} · ${duration}` : full} className="px-1 text-xs tabular-nums text-muted-foreground">
      {short}
    </time>
  );
}

export const MessageRow = React.memo(function MessageRow({
  msg,
  today = new Date().toDateString(),
  assistantName,
  speechEnabled,
  responseMode,
  reduceMotion,
  isPlaying,
  isLoadingAudio,
  onTogglePlay,
  onLoadSteps,
  onDismissNote,
  onOpenLightbox,
  onExpandVisual,
  onAnswer,
  settings,
  answer,
  blocked,
  pinned = false,
  asked = "",
  live,
  onOpenFile,
}: {
  msg: ChatMessage;
  today?: string;
  assistantName: string;
  speechEnabled: boolean;
  responseMode: ResponseMode;
  reduceMotion: boolean;
  isPlaying: boolean;
  isLoadingAudio: boolean;
  onTogglePlay: (turn: number) => void;
  onLoadSteps?: (request: string) => Promise<void>;
  onDismissNote: (id: string) => void;
  onOpenLightbox: (state: LightboxState) => void;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
  /** The request a reply answers: its language stands in until the reply has words of its own. */
  asked?: string;
  /** Its todo list is pinned above the message box, so the reply does not repeat it. */
  pinned?: boolean;
  onAnswer?: (text: string) => void;
  settings?: SettingControls;
  /** The message sent after this reply: its picker or setting card is settled by then. */
  answer?: string;
  /** The newest reply's card waits: Jarvis works, or the chat did not load again. */
  blocked?: boolean;
  /** What this reply's run waits for, while it runs. */
  live?: LiveRun;
  /** Opens a file that the message names. */
  onOpenFile?: (path: string) => void;
}) {
  const [loadingSteps, setLoadingSteps] = React.useState(false);
  const copyText = msg.role === "user"
    ? [msg.content, ...(msg.steers ?? []).filter((steer) => steer.taken).map((steer) => steer.text)]
      .filter((part) => part.trim()).join("\n\n")
    : msg.content;
  const { notice, copied, copy } = useReplyCopy(copyText, msg.role === "user" ? "Message" : "Reply");
  const own = splitFiles(msg.content).words;
  const langSource = msg.role === "assistant" && own.trim().length < 40 && asked ? asked : own;
  const lang = React.useMemo(() => detectReplyLanguage(langSource), [langSource]);
  if (msg.role === "system") {
    return (
      <li
        role="status"
        className="rounded-xl fill border border-transparent bg-subtle p-4 text-sm leading-relaxed"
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

  if (msg.role === "user" && msg.woken) {
    return (
      <li className="flex min-w-0 items-start gap-2 text-xs text-muted-foreground">
        <SquareTerminal className="mt-px size-3.5 shrink-0" aria-hidden="true" />
        <p dir="auto" className="m-0 min-w-0 whitespace-pre-line break-words">{msg.content || "A background command has news"}</p>
      </li>
    );
  }

  if (msg.role === "user") {
    const sent = splitFiles(msg.content);
    return (
      <li className="flex min-w-0 flex-col justify-self-end max-w-[min(88%,34rem)] sm:max-w-[min(82%,34rem)]">
        <span className="sr-only">You</span>
        <div className="min-w-0 user-bubble text-[0.96rem] leading-relaxed">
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
                  className="overflow-hidden rounded-lg fill border border-transparent bg-subtle transition-colors hover:bg-active"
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
          <SentFiles paths={sent.paths} onOpen={onOpenFile} className={sent.words ? "mb-2" : undefined} />
          {sent.words ? (
            <p dir="auto" className="m-0 whitespace-pre-wrap break-words">
              <BidiText text={sent.words} />
            </p>
          ) : null}
          {msg.steers?.filter((steer) => steer.taken).map((steer, i) => (
            <p key={i} dir="auto" className="m-0 mt-2 whitespace-pre-wrap break-words">
              <BidiText text={steer.text} />
            </p>
          ))}
        </div>
        {copyText || msg.sent ? (
          <div className="message-footer flex items-center justify-end gap-2">
            {msg.sent ? <SentTime at={msg.sent} /> : null}
            {copyText ? (
              <ReplyActions label="Message actions" copyLabel="Copy message" copied={copied} onCopy={copy} />
            ) : null}
          </div>
        ) : null}
        {copyText ? <span className={notice && !copied ? "copy-failed" : "sr-only"} role="status">{notice}</span> : null}
      </li>
    );
  }

  const turn = msg.turn;
  const site = !msg.streaming && !msg.stopped && msg.site && /^\/sites\/[A-Za-z0-9_-]{16,48}\/$/.test(msg.site.url)
    ? msg.site : null;
  const finished = !msg.streaming && turn !== undefined;
  const completed = finished ? msg.sent : undefined;
  const rate = replyRate(msg.timings?.tps);
  const timing = finished ? formatReplyTiming(msg.timings?.reply_s, msg.timings?.tps, lang) : "";
  const thought = completed && new Date(completed).toDateString() === today ? thoughtTiming(msg.steps, lang) : "";
  const stopped = finished && msg.stopped === true;
  // What it made is kept, and nothing more is coming. Before the figures, which a narrow phone may cut.
  const stoppedMark = stopped ? <span lang={lang} dir={languageDir(lang)}>{replyLabels(lang).stopped}</span> : null;
  const settingItems = finished && !stopped ? readSettings(msg.content) : [];
  const { before, questions } = finished && !stopped ? splitQuestions(msg.content) : { before: "", questions: [] };
  const actions = finished && msg.content.trim() ? {
    copied,
    onCopy: copy,
    playing: isPlaying,
    loading: isLoadingAudio,
    onPlay: speechEnabled ? () => onTogglePlay(turn) : undefined,
  } : null;

  return (
    <li className="min-w-0">
      {msg.deferred_steps && msg.request && onLoadSteps && (
        <button type="button" className="mb-2 text-sm text-muted-foreground hover:text-foreground" disabled={loadingSteps}
          onClick={() => {
            setLoadingSteps(true);
            void onLoadSteps(msg.request!).finally(() => setLoadingSteps(false));
          }}>
          {loadingSteps ? "Loading steps…" : "Show earlier steps"}
        </button>
      )}
      <ReplyContent
        speaker={assistantName}
        content={settingItems.length ? "" : questions.length ? before : site ? msg.content.replace(/\n\n\[Open site\]\([^\n]*\) · (private|public) · revision \d+$/, "") : msg.content}
        streaming={msg.streaming}
        responseMode={responseMode}
        reduceMotion={reduceMotion}
        steps={msg.steps}
        todos={pinned ? undefined : msg.todos}
        activityDocked={Boolean(live)}
        lang={lang}
        onExpandVisual={onExpandVisual}
      />

      {settingItems.length > 0 && (settings && answer === undefined
        ? <SettingRequest requests={settingItems} controls={settings} busy={blocked} />
        : <SettledSettings requests={settingItems} />)}
      {questions.length > 0 && <Clarification questions={questions} send={onAnswer} reply={answer} blocked={blocked} />}
      {site && <HostedResult receipt={site} />}
      {msg.replyImages?.length ? (
        <ReplyImages images={msg.replyImages} onOpen={onOpenLightbox} />
      ) : null}

      {/* The buttons start the line, under the reply's first letter; the timing follows them. */}
      {actions || completed || timing || thought || stopped ? (
        <div className="reply-footer flex min-h-8 items-center gap-2 whitespace-nowrap">
          {actions ? <ReplyActions label="Reply actions" {...actions} /> : null}
          {completed || timing || thought || stopped ? (
            <span className="reply-metrics inline-flex min-w-0 items-center overflow-x-auto text-xs tabular-nums text-muted-foreground">
              {completed ? (
                <>
                  <SentTime at={completed} duration={formatReplyTiming(msg.timings?.reply_s, undefined, lang)} />
                  {stoppedMark}
                  {rate && <span dir="ltr">{rate}</span>}
                </>
              ) : <>{stoppedMark}{timing && <span lang={lang} dir={languageDir(lang)}>{timing}</span>}</>}
              {thought && <span lang={lang} dir={languageDir(lang)}>{thought}</span>}
            </span>
          ) : null}
        </div>
      ) : null}
      {actions ? <span className={notice && !copied ? "copy-failed" : "sr-only"} role="status">{notice}</span> : null}
    </li>
  );
});

function Kbd({ children }: { children: React.ReactNode }) {
  return (
    <kbd className="rounded fill border border-transparent bg-subtle px-1.5 py-0.5 font-mono text-xs">{children}</kbd>
  );
}

const TIGHT = "(max-width: 767px), (max-height: 500px) and (max-width: 1023px)";

/** Where each chat was left when it was not at its end, so opening it again goes back there. */
const readingPlaces = new Map<string, { fromEnd: number; count: number }>();

export function ChatView({
  home,
  profile,
  assistantName,
  messages,
  chatLoading,
  refreshingChat,
  loadError,
  onRetryLoad,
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
  manualCompactAt,
  otherRun,
  onOpenOtherRun,
  onStopOtherRun,
  pendingImages,
  pendingFiles,
  recording,
  playingTurn,
  loadingTurn,
  slashCommands,
  responseMode,
  queue,
  effort,
  onEffortChange,
  onOpenMobileOptions,
  onOpenLimits,
  reduceMotion,
  onInputChange,
  onSubmit,
  onAnswer,
  settings,
  onStop,
  onSendQueued,
  onSaveQueued,
  onRemoveQueued,
  tasks,
  stoppingTasks,
  onStopTask,
  onNewChat,
  onAttachFiles,
  onRemoveImage,
  onRemoveFile,
  onRetryFile,
  onOpenFile,
  onToggleMic,
  voice,
  wakePhrases,
  handsFree,
  onToggleHandsFree,
  onCancelRequest,
  onTogglePlayTurn,
  onLoadSteps,
  onDismissSystemNote,
  onRunSlashCommand,
  onOpenLightbox,
  onExpandVisual,
  inputRef,
}: ChatViewProps) {
  // One clock for the chat. Memoized rows only need a new date when the local day changes.
  const today = new Date(useVisibleClock() * 1000).toDateString();
  const scrollRef = React.useRef<HTMLDivElement | null>(null);
  const messageListRef = React.useRef<HTMLOListElement | null>(null);
  const followRef = React.useRef(true);
  const lastTopRef = React.useRef(0);
  const lastViewRef = React.useRef(chatViewKey);
  const lastStreamRef = React.useRef<string | undefined>(undefined);
  const fileInputRef = React.useRef<HTMLInputElement | null>(null);
  const [showJump, setShowJump] = React.useState(false);
  const [dragOver, setDragOver] = React.useState(false);
  const [slashIndex, setSlashIndex] = React.useState(0);
  const [slashDismissed, setSlashDismissed] = React.useState(false);
  const [effortOpen, setEffortOpen] = React.useState(false);
  // The queued message being edited in its row.
  const [editingId, setEditingId] = React.useState<string | null>(null);
  const send = composerSend(otherRun ? otherRun.title : undefined);
  const modKey = React.useMemo(
    () => (/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent) ? "Cmd" : "Ctrl"),
    [],
  );
  // Where the row under the box would cost messages their room, Chat options in the bar holds it.
  const [tight, setTight] = React.useState(() => typeof window !== "undefined" && window.matchMedia(TIGHT).matches);
  React.useEffect(() => {
    const query = window.matchMedia(TIGHT);
    const onChange = (e: MediaQueryListEvent) => setTight(e.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  const [isMobileLayout, setIsMobileLayout] = React.useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches,
  );

  React.useEffect(() => {
    const mqMobile = window.matchMedia("(max-width: 767px)");
    const onMobile = (e: MediaQueryListEvent) => setIsMobileLayout(e.matches);
    mqMobile.addEventListener("change", onMobile);
    return () => {
      mqMobile.removeEventListener("change", onMobile);
    };
  }, []);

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

  const isEmpty = !chatLoading && !loadError && messages.length === 0;
  const isStreaming = messages.some((m) => m.streaming);
  const canMic = Boolean(
    profile.speech && typeof navigator.mediaDevices?.getUserMedia === "function" && "AudioWorkletNode" in window,
  );
  const attachments = pendingImages.length + pendingFiles.length;
  const draftEmpty = !inputValue.trim() && !attachments;
  const attachLabel = profile.sandbox ? "Attach files" : "Attach image";
  const canAttach = Boolean(profile.vision || profile.sandbox);
  // Steers the running reply has not read yet wait above the box, as queued words do.
  const liveRequest = busy ? [...messages].reverse().find((m) => m.role === "user") : undefined;
  const pendingSteers = (liveRequest?.steers ?? []).filter((s) => !s.taken && !s.id).map((s) => s.text);
  const waiting = React.useMemo<QueueView>(() => {
    const steers = (liveRequest?.steers ?? []).flatMap(s => s.id && !s.taken && !queue.items.some(q => q.id === s.id)
      ? [{ id: s.id, text: s.text, kind: "steer" as const }] : []);
    return steers.length ? { ...queue, items: [...steers, ...queue.items] } : queue;
  }, [queue, liveRequest?.steers]);
  const inputDir = React.useMemo(() => detectTextDir(inputValue), [inputValue]);
  // For each row, the last request sent before it: a reply's language until it has its own words.
  const askedBefore = React.useMemo(() => {
    let last = "";
    return messages.map((msg) => {
      const before = last;
      if (msg.role === "user" && !msg.woken) last = splitFiles(msg.content).words;
      return before;
    });
  }, [messages]);

  // For each row, the next message sent after it, which settles a picker or a setting card.
  const answeredBy = React.useMemo(() => {
    let next: string | undefined;
    return messages.map((_, i) => messages[messages.length - 1 - i]).map((msg) => {
      const after = next;
      if (msg.role === "user" && !msg.woken) next = msg.content;
      return after;
    }).reverse();
  }, [messages]);
  const newestReply = messages.findLastIndex((msg) => msg.role === "assistant");

  const slashItems = React.useMemo<SlashSuggestion[]>(() => {
    if (attachments || slashDismissed || !inputValue.startsWith("/") || inputValue.includes("\n")) {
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
  }, [slashDismissed, inputValue, slashCommands, attachments]);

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

  // Mount recent turns first. Fill in older turns in idle slices so browser find,
  // text selection and assistive technology still have the entire conversation.
  const [historyWindow, setHistoryWindow] = React.useState({ key: chatViewKey, count: 24 });
  const visibleCount = historyWindow.key === chatViewKey ? historyWindow.count : 24;
  const start = Math.max(0, messages.length - visibleCount);
  React.useEffect(() => {
    if (!start) return;
    const reveal = () => setHistoryWindow({ key: chatViewKey, count: visibleCount + 24 });
    const find = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
        setHistoryWindow({ key: chatViewKey, count: messages.length });
      }
    };
    window.addEventListener("keydown", find);
    const idle = typeof requestIdleCallback === "function";
    const id = idle ? requestIdleCallback(reveal, { timeout: 500 }) : window.setTimeout(reveal, 100);
    return () => {
      window.removeEventListener("keydown", find);
      if (idle) cancelIdleCallback(id);
      else window.clearTimeout(id);
    };
  }, [start, chatViewKey, visibleCount, messages.length]);
  // The button that asked again goes with the error it was in: writing is what comes next.
  const failedRef = React.useRef(false);
  React.useEffect(() => {
    if (failedRef.current && !loadError && !isMobileLayout && document.activeElement === document.body) inputRef.current?.focus();
    failedRef.current = Boolean(loadError);
  }, [loadError, isMobileLayout, inputRef]);
  const placedRef = React.useRef<number | null>(null);
  const placedCountRef = React.useRef<number | null>(null);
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
    const away = el.scrollHeight - el.scrollTop - el.clientHeight;
    // One small step up is enough to stop: a reply that is still written would pull the reader back.
    const isGoingUp = el.scrollTop < lastTopRef.current && away > 2;
    lastTopRef.current = el.scrollTop;
    followRef.current = !isGoingUp && away <= 64;
    // A reply still being written grows below the place, so the place would not be there afterwards.
    if (chatId && (followRef.current || streamId)) readingPlaces.delete(chatId);
    else if (chatId) readingPlaces.set(chatId, { fromEnd: el.scrollHeight - el.scrollTop, count: messages.length });
    setShowJump(away > 64);
  };

  React.useLayoutEffect(() => {
    // Read the user's last scroll decision, not the distance after new content expanded.
    if (lastViewRef.current !== chatViewKey || (streamId && lastStreamRef.current !== streamId)) {
      followRef.current = true;
    }
    lastViewRef.current = chatViewKey;
    lastStreamRef.current = streamId;
    const el = scrollRef.current;
    if (el && hasMessages && placedRef.current !== chatViewKey) {
      placedCountRef.current = null;
      const place = chatId && !streamId ? readingPlaces.get(chatId) : undefined;
      if (place?.count === messages.length) {
        // The place can be among turns not drawn yet: draw them all, then come back here.
        if (start && el.scrollHeight < place.fromEnd) {
          setHistoryWindow({ key: chatViewKey, count: messages.length });
          return;
        }
        followRef.current = false;
        el.scrollTop = el.scrollHeight - place.fromEnd;
        placedCountRef.current = place.count;
      }
      placedRef.current = chatViewKey;
    }
    // The place came from the copy kept in this page. A newer copy with more messages opens at its end.
    if (placedCountRef.current !== null && !refreshingChat) {
      if (messages.length > placedCountRef.current) followRef.current = true;
      placedCountRef.current = null;
    }
    syncScroll();
  }, [chatViewKey, chatId, hasMessages, start, messages, streamId, refreshingChat, syncScroll]);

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

  const compact = busy && !inputValue.includes("\n") && !attachments && /^\/compact(?:\s|$)/i.test(inputValue.trim());
  const sendMode = compact ? "queue" : "interrupt and send";
  const submitCompact = (interrupt: boolean) => {
    onInputChange("");
    onRunSlashCommand(inputValue.trim(), interrupt);
  };
  const submitEnter = (alternate: boolean) => {
    if (compact) return submitCompact(alternate);
    if (slashItems.length && !inputValue.trim().includes(" ")) {
      const chosen = slashItems[slashIndex] ?? slashItems[0];
      applySlash(chosen, chosen.execute);
      return;
    }
    onSubmit(busy ? (alternate ? "queue" : "interrupt") : undefined);
  };

  // Some virtual keyboards emit a line break without an Enter keydown.
  const lineBreak = React.useRef(false);
  const onBeforeInput = React.useEffectEvent((event: InputEvent) => {
    if (event.inputType !== "insertLineBreak" && event.inputType !== "insertParagraph") return;
    if (event.isComposing || !event.cancelable || event.defaultPrevented || lineBreak.current) return;
    event.preventDefault();
    submitEnter(false);
  });
  React.useLayoutEffect(() => {
    const box = inputRef.current;
    if (!box) return;
    const before = (event: InputEvent) => onBeforeInput(event);
    box.addEventListener("beforeinput", before);
    return () => box.removeEventListener("beforeinput", before);
  }, [inputRef, isEmpty, isMobileLayout]);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    lineBreak.current = e.key === "Enter" && e.shiftKey;
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (slashItems.length) {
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
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitEnter(e.ctrlKey || e.metaKey);
      return;
    }
    if (e.key === "Escape" && busy && !effortOpen) {
      e.preventDefault();
      onStop();
      return;
    }
    if (e.key === "ArrowUp" && !inputValue && waiting.items.length) {
      e.preventDefault();
      setEditingId(waiting.items[waiting.items.length - 1]!.id);
    }
  };

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    if (!canAttach || !e.clipboardData) return;
    const { files, hasFolder } = dropped(e.clipboardData);
    // Beside words only a picture counts, and only for a model that sees it: else the words are meant.
    const hasWords = !profile.sandbox || e.clipboardData.types.includes("text/plain");
    const taken = hasWords ? files.filter((file) => profile.vision && ALLOWED_IMAGE_TYPES.has(file.type)) : files;
    if (taken.length || hasFolder) {
      e.preventDefault();
      onAttachFiles(taken, hasFolder);
    }
  };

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
  // Measure the inline layout before paint. Measuring the wider layout instead would
  // alternate between one and two rows for a draft that just barely wraps.
  React.useLayoutEffect(() => {
    const box = inputRef.current;
    const row = box?.parentElement;
    if (!box || !row) return;
    const fit = () => {
      row.removeAttribute("data-expanded");
      if (!box.value) return;
      if (wrapsInline(box.scrollHeight, getComputedStyle(box))) row.setAttribute("data-expanded", "");
    };
    fit();
    let width = row.clientWidth;
    const observer = new ResizeObserver(() => {
      if (width === row.clientWidth) return;
      width = row.clientWidth;
      fit();
    });
    observer.observe(row);
    return () => {
      observer.disconnect();
      row.removeAttribute("data-expanded");
    };
  }, [inputRef, inputValue, layout, isMobileLayout, busy, canAttach, recording, handsFree, canMic, profile.hands_free, draftEmpty]);

  // The running reply's todo list sits above the message box until its run ends.
  const pinned = pinnedTodos(messages);
  const reply = messages.find((msg) => msg.streaming);
  const calls = reply?.steps?.filter((row) => row.action !== "thought" && row.action !== "note") ?? [];
  const running = calls.findLast((row) => row.status === "running");
  const activity = liveRun ?? (manualCompactAt ? {
    startedAt: manualCompactAt, queuedPlace: null, modelBusySince: null, compacting: compaction.running,
  } : null);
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
        "chat-dock mx-auto w-full max-w-[49.5rem]",
        isCenteredEmpty ? "pt-1" : "px-3.5 pt-1.5 pb-2 md:px-7 md:pb-3.5",
      )}
    >
      {loadError && hasMessages ? (
        <LoadError text={loadError} retrying={refreshingChat} onRetry={onRetryLoad} className="mb-2" />
      ) : errorText ? (
        <p role="alert" className="mb-2 px-1 text-sm text-error-text break-words">
          {errorText}
        </p>
      ) : null}

      {/* Always on the page, so a screen reader hears the line when it appears. */}
      <NoticeLine notice={notice} hidden={Boolean(errorText || loadError)} onHold={onNoticeHold} />
      <LimitNotice onOpen={onOpenLimits} />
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

        <div inert={Boolean(loadError) || undefined} className={cn("max-md:flex max-md:flex-wrap max-md:items-center max-md:justify-between", loadError && "opacity-50")}>
          {activity && (
            <RunStatus live={activity} calls={calls.length}
              stepRunning={Boolean(running)}
              phase={running?.label || (reply?.content ? "Replying…" : undefined)}
              lang={detectReplyLanguage(splitFiles(liveRequest?.content ?? "").words)} reduceMotion={reduceMotion} />
          )}

          <BackgroundTasks view={tasks} stopping={stoppingTasks} onStop={onStopTask} />

          <FollowUpQueue
            compact={isMobileLayout}
            queue={waiting}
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
        </div>

        {pinned?.todos ? <TodoList key={todoListKey(pinned, chatId)} id={todoListKey(pinned, chatId)} todos={pinned.todos} live={pinned.streaming} docked /> : null}

        <form
          inert={refreshingChat || Boolean(loadError) || undefined}
          className={loadError ? "opacity-50" : undefined}
          onSubmit={(e) => {
            e.preventDefault();
            submitEnter(false);
          }}
        >
          <div
            onDragOver={(e) => {
              if (!canAttach) return;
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
              if (!canAttach || !e.dataTransfer) return;
              const { files, hasFolder } = dropped(e.dataTransfer);
              if (files.length || hasFolder) {
                e.preventDefault();
                onAttachFiles(files, hasFolder);
              }
            }}
            data-dragging={dragOver || undefined}
            dir={inputDir}
            className="composer-field chat-composer grid grid-cols-[minmax(0,1fr)] gap-1.5 border shadow-field"
          >
            {pendingImages.length > 0 ? (
              <div dir="ltr" className="flex flex-wrap gap-2 px-2 pt-2">
                {pendingImages.map((img) => (
                  <div key={img.localId} className="relative size-18" title={img.name}>
                    <img src={img.url} alt={img.name} className="size-full rounded-2xl bg-subtle object-cover" />
                    <button
                      type="button"
                      aria-label={`Remove ${img.name}`}
                      onClick={() => onRemoveImage(img.localId)}
                      className="absolute right-0 top-0 grid size-11 place-items-start justify-items-end p-1 text-white"
                    >
                      <span className="grid size-6 place-items-center rounded-full bg-black/70 hover:bg-black/90">
                        <X className="size-4" aria-hidden="true" />
                      </span>
                    </button>
                  </div>
                ))}
              </div>
            ) : null}

            <PendingFiles files={pendingFiles} label="Files of this message" onRemove={onRemoveFile} onRetry={onRetryFile}
              className="max-h-[30dvh] overflow-y-auto px-2 pt-2" />

            <div dir="ltr" className="composer-row flex min-w-0 flex-wrap items-end gap-1.5">
              {canAttach ? (
                <button
                  type="button"
                  title={attachLabel}
                  aria-label={attachLabel}
                  onClick={() => fileInputRef.current?.click()}
                  className="hit-expand composer-control inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96]"
                >
                  <Plus className="size-5" aria-hidden="true" />
                </button>
              ) : null}
              <label htmlFor="message" className="sr-only">
                Message {assistantName}
              </label>
              <textarea
                ref={inputRef}
                id="message"
                name="message"
                dir="auto"
                rows={1}
                enterKeyHint="send"
                aria-description={`Enter to ${busy ? sendMode : send.hint}. Shift+Enter for a new line.`}
                maxLength={MAX_MESSAGE_LEN}
                autoComplete="off"
                // A text box with its command list: a textarea may not take the combobox role.
                aria-autocomplete="list"
                aria-controls={slashItems.length > 0 ? "slash-menu" : undefined}
                aria-activedescendant={slashItems.length > 0 ? `slash-opt-${slashIndex}` : undefined}
                placeholder={`Message ${assistantName}…`}
                defaultValue={inputValue}
                onChange={(e) => {
                  typedRef.current.typed(e.target.value);
                  onInputChange(e.target.value);
                }}
                onKeyDown={handleKeyDown}
                onKeyUp={() => { lineBreak.current = false; }}
                onPaste={handlePaste}
                onBlur={() => {
                  lineBreak.current = false;
                  window.setTimeout(() => setSlashDismissed(true), 120);
                }}
                className="composer-textarea min-w-0 flex-[1_1_10rem] max-h-[24dvh] resize-none overflow-y-auto border-0 bg-transparent text-base leading-snug text-foreground placeholder:text-muted-foreground focus:outline-none"
              />

              <input
                ref={fileInputRef}
                id="image-input"
                type="file"
                accept={profile.sandbox ? undefined : [...ALLOWED_IMAGE_TYPES].join()}
                multiple
                hidden
                onChange={(e) => {
                  const files = e.target.files ? Array.from(e.target.files) : [];
                  e.target.value = "";
                  if (files.length) onAttachFiles(files);
                }}
              />

              <DraftEffort name={assistantName} level={effort} onOpen={onOpenMobileOptions} />
              <div className="composer-tools ms-auto flex shrink-0 items-center gap-1 empty:hidden">
                {canMic ? (
                  <button
                    type="button"
                    title={recording ? "Finish dictation" : "Dictate"}
                    aria-label={recording ? "Finish dictation" : "Dictate"}
                    onClick={onToggleMic}
                    className={cn(
                      "hit-expand inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96]",
                      recording
                        ? "border-destructive bg-destructive text-destructive-foreground hover:brightness-95"
                        : "composer-control",
                    )}
                  >
                    <Mic className="size-5" aria-hidden="true" />
                  </button>
                ) : null}
                {canMic && profile.hands_free ? (
                  <button
                    type="button"
                    aria-pressed={handsFree}
                    title={handsFree ? "Stop hands-free listening" : "Start hands-free listening"}
                    aria-label={handsFree ? "Stop hands-free listening" : "Start hands-free listening"}
                    onClick={onToggleHandsFree}
                    className={cn(
                      "hit-expand inline-grid size-9 shrink-0 place-items-center rounded-full border motion-safe:active:scale-[0.96]",
                      handsFree
                        ? "border-accent-border bg-primary text-primary-foreground hover:bg-primary-hover"
                        : "composer-control",
                    )}
                  >
                    <AudioLines className="size-5" aria-hidden="true" />
                  </button>
                ) : null}
                <ComposerAction busy={busy} empty={draftEmpty} uploading={pendingFiles.some((file) => !file.id && !file.error)}
                  label={busy ? (compact ? "Queue message" : "Interrupt and send") : send.aria}
                  onStop={onStop} onSend={() => submitEnter(false)} />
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
        <div className="hidden flex-wrap items-center gap-x-4 gap-y-1 lg:flex">
          <span className="whitespace-nowrap"><Kbd>Enter</Kbd> {busy ? sendMode : send.hint}</span>
          {busy ? (
            <>
              <span className="whitespace-nowrap"><Kbd>{modKey}+Enter</Kbd> {compact ? "interrupt and compact" : "queue"}</span>
              <span className="whitespace-nowrap"><Kbd>Esc</Kbd> stop</span>
            </>
          ) : (
            <>
              <span className="whitespace-nowrap"><Kbd>Shift+Enter</Kbd> new line</span>
              <span className="whitespace-nowrap"><Kbd>/</Kbd> commands</span>
            </>
          )}
        </div>

        <div className={cn("ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2.5 gap-y-1", !tight && "md:min-h-9.5")}>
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

          {!tight && (
            <EffortPicker effort={effort} onChange={onEffortChange} onOpenChange={setEffortOpen} />
          )}
          {!tight && !loadError && hasMessages && contextState?.window ? (
            <div className="shrink-0">
              <ContextDisclosure state={contextState} busy={busy} onNewChat={onNewChat}
                compacting={Boolean(manualCompactAt || liveRun?.compacting)}
                onCompact={() => onRunSlashCommand("/compact", busy)} />
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );

  const homePanels = isEmpty ? (
    <HomePanels {...home} sandbox={Boolean(profile.sandbox)} local={Boolean(profile.local)} compact={isMobileLayout} />
  ) : null;
  if (isEmpty && isMobileLayout) {
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
          <div className="empty-chat-stage mx-auto flex min-h-full w-full max-w-[36rem] shrink-0 flex-col px-3.5 pt-4 pb-1">
            <div className="my-auto grid justify-items-center"><HomeGreeting name={profile.name} /></div>
            {homePanels}
          </div>
        </div>

        <footer className="bg-surface pt-1">{composerSection}</footer>
      </div>
    );
  }

  if (isEmpty) {
    return (
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
        {/* The heading is anchored from the top, not centred with what is under it: the notice and the
            queue that appear above the box grow downwards and never move it. */}
        <div className="empty-chat-stage mx-auto flex min-h-full w-full max-w-[48rem] flex-col items-center justify-start gap-6 px-3 pb-6 pt-[clamp(1.5rem,24dvh,18rem)] md:px-6 md:pb-[10dvh]">
          <HomeGreeting name={profile.name} />
          {composerSection}
          {homePanels}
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
          ) : loadError && !hasMessages ? (
            <LoadError text={loadError} retrying={refreshingChat} onRetry={onRetryLoad} className="mx-auto w-full max-w-[46rem]" />
          ) : (
            <ol
              ref={messageListRef}
              aria-label="Messages"
              className="mx-auto grid w-full max-w-[46rem] list-none grid-cols-[minmax(0,1fr)] gap-5 p-0 pb-3 md:pt-2"
            >
              {messages.slice(start).map((msg, i) => (
                <MessageRow
                  key={msg.id}
                  msg={msg}
                  pinned={msg === pinned}
                  today={today}
                  // Only the newest reply gets the live controls, so the other rows stay memoized.
                  settings={start + i === newestReply ? settings : undefined}
                  onAnswer={start + i === newestReply ? onAnswer : undefined}
                  answer={msg.role === "assistant" ? answeredBy[start + i] : undefined}
                  blocked={start + i === newestReply && (busy || Boolean(loadError))}
                  asked={msg.role === "assistant" ? askedBefore[start + i] : undefined}
                  live={msg.streaming ? (liveRun ?? undefined) : undefined}
                  assistantName={assistantName}
                  speechEnabled={Boolean(profile.speech)}
                  responseMode={responseMode}
                  reduceMotion={reduceMotion}
                  isPlaying={msg.turn !== undefined && playingTurn === msg.turn}
                  isLoadingAudio={msg.turn !== undefined && loadingTurn === msg.turn}
                  onTogglePlay={onTogglePlayTurn}
                  onLoadSteps={onLoadSteps}
                  onDismissNote={onDismissSystemNote}
                  onOpenLightbox={onOpenLightbox}
                  onExpandVisual={onExpandVisual}
                  onOpenFile={onOpenFile}
                />
              ))}
            </ol>
          )}
        </div>

        {showJump ? <JumpToBottom streaming={isStreaming} onJump={scrollToBottom} /> : null}
      </div>

      <footer className="max-md:pb-[env(safe-area-inset-bottom)]">{composerSection}</footer>
    </div>
  );
}
