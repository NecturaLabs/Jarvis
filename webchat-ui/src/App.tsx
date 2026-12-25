import { about } from "@contracts/commands.json";
import { compaction } from "@contracts/texts.json";
import { PreviewCache, type FileLayout } from "@/lib/fileBrowser";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { useFolderUploads } from "@/lib/useFolderUploads";
import { MAX_FILES, TOO_MANY, NO_FOLDERS, RefusedFileError, isPicture, pendingFile, plainWords, tooLarge, upload, withFiles } from "@/lib/attachments";
import { allowedView, type Draft, ChatDrafts, ImageSend, VIEW_NAMES, previewImage, readDestination, workspaceUrl } from "@/lib/workspaceState";
import * as React from "react";
import { deriveStatus } from "@/components/StatusDetails";
import { AccountUsage, UsageView } from "@/components/UsageView";
import { AppearanceDialog, SettingsDialog, settingsTabsFor, type SettingsTab } from "@/components/SettingsDialog";
import { InstallClient, hasInstaller, onDesktop } from "@/components/InstallClient";
import { ChatView } from "@/components/ChatView";
import { DeviceApprovalDialog } from "@/components/DevicesView";
import { forgetDeviceCode, pendingDeviceCode } from "@/lib/devices";
import {
  ConfirmDialog,
  ImageLightboxDialog,
  MobileOptionsDialog,
  RenameFileDialog,
  WhitelistView,
} from "@/components/Dialogs";
import { ArtifactsView } from "@/components/ArtifactsView";
import { SitesView } from "@/components/SitesView";
import { FilesView } from "@/components/FilesView";
import { GateView } from "@/components/GateView";
import { Header } from "@/components/Header";
import { MemoryView } from "@/components/MemoryView";
import { RenameChatDialog } from "@/components/RenameChatDialog";
import { UpdateNotice } from "@/components/UpdateNotice";
import { Sidebar } from "@/components/Sidebar";
import type { LiveRun } from "@/components/StepLog";
import { VoiceCatalogueView } from "@/components/VoiceCatalogueView";
import { BootFrame } from "@/components/BootFrame";
import { gateScreen, type GateMode } from "@/lib/gate";
import { keepShape } from "@/lib/shape";
import { StreamAudioPlayer, maySpeak, playThroughPage, playsOpus, takeFloor } from "@/lib/streamAudio";
import {
  ALLOWED_IMAGE_TYPES,
  API,
  MAX_IMAGES,
  MAX_IMAGE_BYTES,
  MAX_RECORDING_S,
  NotFoundError,
  PAGE_BUILD,
  SessionEndedError,
  apiFetch,
  call,
  describeTimings,
  numberFormat,
} from "@/lib/api";
import { canRenameChat, chatRows, mergeChatList, provisionalTitle, settleChatRow, waitForChatTitle } from "@/lib/chatTitles";
import {
  CONNECTION_LOST,
  NOTICE_MS,
  STEER_BACK,
  STEER_QUEUED,
  STOP_FAILED,
  handoffNext,
  removedNotice,
  stopTakesLine,
  stoppedNotice,
} from "@/lib/noticeWords";
import { applyOperationEvent, settleOperations } from "@/lib/operationActivity";
import { BusyChatError, failureText, loadInitialProfile, runFailure, ServiceUnavailableError, unreachableWords } from "@/lib/connection";
import { useCloseRequest } from "@/lib/closeRequest";
import { normalizeTodos } from "@/lib/todos";
import { createThrottle, openedContext } from "@/lib/contextMeter";
import { streamRun } from "@/lib/runFollow";
import { acceptedText, initialRun, meterNow, reduceRun } from "@/lib/runState";
import { tabTitle, waitingLine, type Unread } from "@/lib/runWords";
import { addNote, compactionNote, resumedNote } from "@/lib/operationActivity";
import {
  SpeechPieces,
  keptAudioKey,
  rememberKeptAudio,
  resolveSpeakTarget,
  streamReplyAudio,
  type SpeakTarget,
} from "@/lib/replyAudio";
import { serializeThemedSvg, slugFilename } from "@/lib/exportVisual";
import {
  applyPrefs,
  nextTheme,
  readPrefs,
  readFlag,
  writeFlag,
} from "@/lib/preferences";
import { accountPrefs, changedPrefs, noteChange, readNote, sendUnsaved, writeNote } from "@/lib/preferenceSync";
import { TimeFormatContext, messageSentAt } from "@/lib/sentTime";
import { timeZone } from "@/lib/timeZone";
import { DEFAULT_EFFORT, chatEffort, latestEffortSaver } from "@/lib/effort";
import { draftRestorable, keepDraft, takeDraft, withDeadline } from "@/lib/updateDraft";
import { Dictation } from "@/lib/dictation";
import { ListenSocket, type Heard } from "@/lib/listenSocket";
import { MicrophoneError } from "@/lib/handsFree";
import { openMic } from "@/lib/micStream";
import { writeWav } from "@/lib/sound";
import { useHandsFree } from "@/lib/useHandsFree";
import { useTasks } from "@/lib/useTasks";
import { forgetPages, useReloadOnReturn } from "@/lib/refreshable";
import type { Voice } from "@/components/VoiceLine";
import { markSteersTaken, pendingSteers, settleSteers } from "@/lib/followUps";
import {
  EMPTY_QUEUE,
  addAnswer,
  busyRoute,
  followNext,
  heldAfterError,
  queueFromEvent,
  queueTarget,
  readQueue,
  refusedSteer,
  restoresAfterFailedFollow,
  sameQueue,
  sendNowAnswer,
  steerAnswer,
  stopNote,
  waitsForRun,
  type AddAnswer,
  type RunEnd,
  type SteerAnswer,
} from "@/lib/queueView";
import { endingOf, stoppedText } from "@/lib/stoppedTurn";
import type {
  AccessData,
  AccessibilityPrefs,
  ActiveView,
  ComposerSendMode,
  ChatDetail,
  ChatListItem,
  ChatMessage,
  ChatSummary,
  ContextState,
  DiagnosticsData,
  EffortLevel,
  ExpandedVisualPayload,
  LightboxState,
  MemoryItem,
  NoteItem,
  Notice,
  PendingFile,
  PendingImage,
  Profile,
  ProfileSettingsData,
  QueueView,
  RunInfo,
  ServiceStatus,
  SlashCommand,
  SteerNote,
  StreamEvent,
  TurnTimings,
  FolderTotals,
  WorkspaceDirData,
  WorkspaceFileData,
  SignInProvider,
} from "@/types";

const MAX_CACHE_CHATS = 5;

/** The server's answer to following a chat that has no run going on. */
const NO_RUN = /^No run is going on/u;

/** A run going on that this page did not start: followed from its start to show it as it goes. */
interface AttachedRun {
  steers?: ChatDetail["steers"];
  chat: string;
  title: string;
  /** When the run began, in Unix seconds. */
  startedAt: number;
  /** The words of the request, when the page knows them. */
  words?: string;
  sent?: number;
  request?: string;
  /** Nobody sent it: a command beside the chat began it. */
  woken?: boolean;
  /** The server started it from the chat's queue: if it never starts, that is nothing to report. */
  queued?: boolean;
}

/** The reply this page is reading the stream of, so it can be stopped, cut or taken over. */
interface Driver {
  chat: string | undefined;
  words: string;
  sent: number;
  attached: boolean;
  superseded: boolean;
  /** Its reply is spoken even with Speak replies off: it answers what was said hands-free. */
  aloud?: boolean;
  /** More was said hands-free while it ran, which may have stopped its speech. */
  saidMore?: boolean;
  abort: AbortController;
  cut?: () => void;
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

function replaceChatId(chat: string) {
  const url = new URL(location.href);
  url.searchParams.set("chat", chat);
  history.replaceState(history.state, "", url);
}

function currentUrlChatId(): string | null {
  return new URLSearchParams(window.location.search).get("chat");
}

/** A chat that was not kept has no address: a reload would only find that it is gone. */
function dropChatId(chat: string) {
  if (currentUrlChatId() !== chat) return;
  const url = new URL(location.href);
  url.searchParams.delete("chat");
  history.replaceState(history.state, "", url);
}

function messageTime(at: unknown): number | undefined {
  return typeof at === "number" && Number.isSafeInteger(at) && at > 0 && at <= 8.64e15 ? at : undefined;
}

function toChatMessages(
  raw: ChatDetail["messages"],
): ChatMessage[] {
  let turn = 0;
  return raw.map((m, idx) => ({
    id: `m-${idx}-${m.role}`,
    role: m.role,
    content: m.content,
    woken: m.woken,
    thumbs: m.images?.length ? m.images : undefined,
    site: m.role === "assistant" && !m.stopped ? m.site : undefined,
    replyImages: m.role === "assistant" && Array.isArray(m.reply_images) ? m.reply_images : undefined,
    steps: m.role === "assistant" && Array.isArray(m.steps) ? m.steps : undefined,
    todos: m.role === "assistant" && Array.isArray(m.todos) ? normalizeTodos(m.todos) : undefined,
    sent: messageTime(m.sent),
    timings: m.role === "assistant" ? m.timings : undefined,
    turn: m.role === "assistant" ? turn++ : undefined,
    request: m.request,
    deferred_steps: m.deferred_steps,
    stopped: m.role === "assistant" && m.stopped === true ? true : undefined,
  }));
}

/** Drop the old Coding switch's saved choices: all Web chats share one workspace experience. */
function forgetCodingSwitch() {
  for (let i = localStorage.length - 1; i >= 0; i--) {
    const key = localStorage.key(i);
    if (key === "jarvis-coding" || key?.startsWith("jarvis-coding:")) localStorage.removeItem(key);
  }
}

export function App() {
  const [prefs, setPrefs] = React.useState<AccessibilityPrefs>(() => readPrefs());
  const prefsRef = React.useRef(prefs);
  prefsRef.current = prefs;
  /** The signed-in account whose settings these are; null before sign-in, when they stay in this browser. */
  const prefsSubjectRef = React.useRef<string | null>(null);
  /** Counts changes, so an answer asked for before one never undoes it. */
  const prefsVersionRef = React.useRef(0);
  const sendPrefsRef = React.useRef<() => Promise<void>>(async () => {});
  const [loading, setLoading] = React.useState(true);
  const [profile, setProfile] = React.useState<Profile | null>(null);
  const [gateState, setGateState] = React.useState<GateMode | null>(null);

  const [statusData, setStatusData] = React.useState<ServiceStatus | null>(null);
  const [updateAvailable, setUpdateAvailable] = React.useState(false);
  const [updateDismissed, setUpdateDismissed] = React.useState(false);

  const [activeView, setActiveView] = React.useState<ActiveView>(() => readDestination(new URL(location.href)).view);
  const [showInstaller, setShowInstaller] = React.useState(false);
  React.useEffect(() => {
    if (!hasInstaller) return;
    const desktop = onDesktop();
    const sync = () => {
      setShowInstaller(desktop.matches);
      if (!desktop.matches) setActiveView((view) => view === "install" ? "chat" : view);
    };
    sync();
    desktop.addEventListener("change", sync);
    return () => desktop.removeEventListener("change", sync);
  }, []);

  const [drawerOpen, setDrawerOpen] = React.useState(false);
  const [sidebarHidden, setSidebarHidden] = React.useState(() => readFlag("jarvis-sidebar-hidden"));
  const showSidebar = (shown: boolean) => { setSidebarHidden(!shown); writeFlag("jarvis-sidebar-hidden", !shown); };
  const [chats, setChats] = React.useState<ChatListItem[]>([]);
  const [activeChatId, setActiveChatId] = React.useState<string | undefined>(undefined);
  const [loadedChatTitle, setLoadedChatTitle] = React.useState("");
  const chatsRef = React.useRef(chats);
  chatsRef.current = chats;
  const activeChatTitle = chats.find((chat) => chat.id === activeChatId)?.title ?? loadedChatTitle;
  const [messages, setMessages] = React.useState<ChatMessage[]>([]);
  const [cachedView, setCachedView] = React.useState(false);
  const [chatLoading, setChatLoading] = React.useState(false);
  /** The open chat could not be loaded: it stays open, and nothing is sent until it is. */
  const [chatFailure, setChatFailure] = React.useState<{ id: string; text: string } | null>(null);
  const chatFailureRef = React.useRef(chatFailure);
  chatFailureRef.current = chatFailure;
  const [assistantName, setAssistantName] = React.useState("Jarvis");

  const [drafts] = React.useState(() => new ChatDrafts());
  const activeDraft = React.useRef(drafts.open());
  const [inputValue, renderInput] = React.useState("");
  const setInputValue = React.useCallback((text: string) => {
    activeDraft.current.text = text;
    renderInput(text);
  }, []);
  // Messages typed while a reply runs: the server keeps the queued ones, per chat, and sends them in
  // order as replies end; steers join the running reply.
  const [queueState, setQueueState] = React.useState<{ chat: string | undefined; view: QueueView }>({
    chat: undefined,
    view: EMPTY_QUEUE,
  });
  const queueRef = React.useRef(queueState);
  const [notice, setNotice] = React.useState<Notice | null>(null);
  const noticeRef = React.useRef<Notice | null>(null);
  const noticeHeldRef = React.useRef(false);
  const noticeTimerRef = React.useRef(0);
  const followScheduledRef = React.useRef(false);
  const liveUserMsgRef = React.useRef<string | null>(null);
  const liveSteersRef = React.useRef<SteerNote[]>([]);
  // Each chat keeps the thinking effort it was last set to; a new chat starts at the default.
  const [effort, setEffort] = React.useState<EffortLevel>(DEFAULT_EFFORT);
  const effortRef = React.useRef<EffortLevel>(DEFAULT_EFFORT);
  // Steers go to the server one at a time, so it takes them in the order they were typed.
  const steerChainRef = React.useRef<Promise<void>>(Promise.resolve());
  // Counts sends: a reply's ending checks that no later message has started since.
  const sendSeqRef = React.useRef(0);
  const submitOverrideRef = React.useRef<
    ((overrideText?: string, action?: ComposerSendMode, followUp?: boolean, attach?: AttachedRun) => Promise<void>) | null
  >(null);
  const [errorText, setErrorText] = React.useState("");
  const [statusText, setStatusText] = React.useState("");
  const [contextState, setContextState] = React.useState<ContextState | null>(null);
  const [lastTimings, setLastTimings] = React.useState<TurnTimings | null>(null);
  const [speakReplies, setSpeakReplies] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  // A run going on in one of the profile's chats (this page's own, or one found on the server).
  const [runInfo, setRunInfoState] = React.useState<RunInfo | null>(null);
  const runInfoRef = React.useRef<RunInfo | null>(null);
  const setRunInfo = React.useCallback((next: RunInfo | null) => {
    runInfoRef.current = next;
    setRunInfoState(next);
  }, []);
  // What the reply on screen waits for, and the link to the server.
  const [manualCompact, setManualCompact] = React.useState<{ chat: string; startedAt: number } | null>(null);
  const [liveRun, setLiveRun] = React.useState<LiveRun | null>(null);
  const driverRef = React.useRef<Driver | null>(null);
  const attachRunRef = React.useRef<(chat: ChatDetail) => Promise<void>>(async () => {});
  const refreshRunRef = React.useRef<() => Promise<void>>(async () => {});
  const hiddenAtRef = React.useRef(0);
  const [liveChatId, setLiveChatId] = React.useState<string | undefined>(undefined);

  // Images & Lightbox
  const [imageSend, setImageSend] = React.useState<{
    request: ImageSend; epoch: number; action?: ComposerSendMode; interruptRequest: string | null;
    uploading?: boolean; ids?: string[];
  } | null>(null);
  const [pendingImages, renderImages] = React.useState<PendingImage[]>([]);
  const setPendingImages = React.useCallback((
    next: React.SetStateAction<PendingImage[]>, target = activeDraft.current,
  ) => {
    target.images = typeof next === "function" ? next(target.images) : next;
    if (target === activeDraft.current) renderImages(target.images);
  }, []);
  const [pendingFiles, renderFiles] = React.useState<PendingFile[]>([]);
  const setPendingFiles = React.useCallback((next: PendingFile[], target = activeDraft.current) => {
    target.files = next;
    if (target === activeDraft.current) renderFiles(next);
  }, []);
  const switchDraft = React.useCallback((chat?: string) => {
    const draft = drafts.open(chat);
    if (activeDraft.current === draft) return;
    setImageSend(null);
    activeDraft.current = draft;
    renderInput(draft.text);
    renderImages(draft.images);
    renderFiles(draft.files);
  }, [drafts]);
  const [lightbox, setLightbox] = React.useState<LightboxState | null>(null);

  const closeLightbox = React.useCallback(() => {
    setLightbox((prev) => {
      if (prev?.revokeOnClose) {
        for (const item of prev.items) URL.revokeObjectURL(item.src);
      }
      return null;
    });
  }, []);

  const openLightbox = React.useCallback((next: LightboxState) => {
    setLightbox((prev) => {
      if (prev?.revokeOnClose) {
        for (const item of prev.items) URL.revokeObjectURL(item.src);
      }
      return next;
    });
  }, []);

  const expandVisual = React.useCallback(
    ({ title, svg }: ExpandedVisualPayload) => {
      const { markup } = serializeThemedSvg(svg);
      const blob = new Blob([markup], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      openLightbox({
        items: [
          {
            src: url,
            caption: title,
            alt: title,
            filename: slugFilename(title, "visual", "svg"),
          },
        ],
        index: 0,
        revokeOnClose: true,
      });
    },
    [openLightbox],
  );

  // Audio playback & recording
  const [playingTurn, setPlayingTurn] = React.useState<number | null>(null);
  const [loadingTurn, setLoadingTurn] = React.useState<number | null>(null);
  const [voiceDirty, setVoiceDirty] = React.useState(false);
  const [personalityDirty, setPersonalityDirty] = React.useState(false);
  const [previewError, setPreviewError] = React.useState("");
  const [previewVoiceId, setPreviewVoiceId] = React.useState<string | null>(null);
  const [previewLoadingVoiceId, setPreviewLoadingVoiceId] = React.useState<string | null>(null);
  const [dictating, setDictating] = React.useState<"opening" | "recording" | "finishing" | null>(null);
  const recording = dictating === "recording";
  const [recordedS, setRecordedS] = React.useState(0);
  // A dictated message to send now that its last words are in the box.
  const [dictatedSend, setDictatedSend] = React.useState<{ action?: ComposerSendMode; draft: Draft } | null>(null);

  // Files tab state
  const [siteDirty, setSiteDirty] = React.useState(false);
  const [pageActions, setPageActions] = React.useState<HTMLDivElement | null>(null);
  const lastFilesView = React.useRef<"files" | "artifacts">("files");
  const [manageSite, setManageSite] = React.useState("");
  const [pendingFolder, setPendingFolder] = React.useState<ReturnType<typeof readDestination> | null>(null);
  const [fileLayout, setFileLayout] = React.useState<FileLayout>({ grid: false, order: "name" });
  const [fileEditorVersion, setFileEditorVersion] = React.useState(0);
  const [fileDirty, setFileDirty] = React.useState(false);
  const [artifactDirty, setArtifactDirty] = React.useState(false);
  const [artifactPath, setArtifactPath] = React.useState("");
  const [filesPath, setFilesPath] = React.useState("");
  const [dirData, setDirData] = React.useState<WorkspaceDirData | null>(null);
  // The folders opened in this tab, so going back to one shows it at once while it loads afresh.
  const folders = React.useRef(new Map<string, WorkspaceDirData>());
  /** The listing on screen came from the server, not from what this tab kept: its revisions can be trusted. */
  const folderFresh = React.useRef(false);
  /** The storage used, as the last folder to load said: it stays on screen while the next one opens. */
  const [disk, setDisk] = React.useState<Pick<WorkspaceDirData, "used" | "size"> | null>(null);
  React.useEffect(() => {
    if (!dirData) return;
    folders.current.delete(dirData.path);
    if (folders.current.size >= 24) folders.current.delete(folders.current.keys().next().value!);
    folders.current.set(dirData.path, dirData);
    setDisk(dirData);
    // Artifacts heads the first folder even when it holds nothing.
    if (!dirData.path) keepShape({ rows: { files: dirData.entries.length + (dirData.entries.some(entry => entry.path === "artifacts") ? 0 : 1) } });
  }, [dirData]);
  const [loadingDir, setLoadingDir] = React.useState(false);
  const [selectedFile, setSelectedFile] = React.useState<WorkspaceFileData | null>(null);
  const [openingFilePath, setOpeningFilePath] = React.useState<string>("");
  const [loadingFile, setLoadingFile] = React.useState(false);
  const [fileError, setFileError] = React.useState("");
  const [filesError, setFilesError] = React.useState("");
  const [downloadNote, setDownloadNote] = React.useState("");
  const [mobileFileDetail, setMobileFileDetail] = React.useState(false);
  const [renamingFile, setRenamingFile] = React.useState<WorkspaceFileData | null>(null);
  const [renameBusy, setRenameBusy] = React.useState(false);
  const [renameError, setRenameError] = React.useState("");

  // Memory tab state
  const [memories, setMemories] = React.useState<MemoryItem[]>([]);
  const [notes, setNotes] = React.useState<NoteItem[]>([]);
  const [memoryCount, setMemoryCount] = React.useState(0);
  const [memoryMore, setMemoryMore] = React.useState(false);
  const memoryRequest = React.useRef(0);
  const [loadedQuery, setLoadedQuery] = React.useState<string | null>(null);
  const [memoryQuery, setMemoryQuery] = React.useState("");
  const [memoryLoading, setMemoryLoading] = React.useState(false);
  const [memoryError, setMemoryError] = React.useState("");
  const [selectedMemories, setSelectedMemories] = React.useState<Set<string>>(() => new Set());

  // Dialog states
  const [a11yOpen, setA11yOpen] = React.useState(false);
  const [mobileOptionsOpen, setMobileOptionsOpen] = React.useState(false);
  const [settingsTab, setSettingsTab] = React.useState<SettingsTab | null>(null);
  const [settingsFromMenu, setSettingsFromMenu] = React.useState(false);
  const profileRequest = React.useRef(0);
  const [profileError, setProfileError] = React.useState("");
  const [profileLoading, setProfileLoading] = React.useState(false);
  const [settingsData, setSettingsData] = React.useState<ProfileSettingsData | null>(null);
  // The /device page that `jarvis login` links to: the code waits here through sign-in and the terms.
  const [deviceCode, setDeviceCode] = React.useState<string | null>(null);
  const [connectionsLoading, setConnectionsLoading] = React.useState(false);
  const [spotifyEnabled, setSpotifyEnabled] = React.useState(false);
  const [spotifyLinked, setSpotifyLinked] = React.useState(false);
  const [connectionsStatus, setConnectionsStatus] = React.useState<{
    text: string;
    tone: "" | "ok" | "warn" | "error";
  }>({ text: "", tone: "" });
  const [disconnectingSpotify, setDisconnectingSpotify] = React.useState(false);
  const [linkingProvider, setLinkingProvider] = React.useState<SignInProvider | null>(null);
  const whitelistRequest = React.useRef(0);
  const whitelistWrite = React.useRef(false);
  const [whitelistLoading, setWhitelistLoading] = React.useState(false);
  const [whitelistRefreshing, setWhitelistRefreshing] = React.useState(false);
  const [whitelistData, setWhitelistData] = React.useState<AccessData | null>(null);
  const [whitelistStatus, setWhitelistStatus] = React.useState<{
    text: string;
    tone: "" | "ok" | "warn" | "error";
  }>({ text: "", tone: "" });
  const [whitelistRecentLabels, setWhitelistRecentLabels] = React.useState<Record<string, string>>({});
  const [diagnosticsData, setDiagnosticsData] = React.useState<DiagnosticsData | null>(null);
  const [diagnosticsError, setDiagnosticsError] = React.useState("");

  const [renameDialog, setRenameDialog] = React.useState<ChatSummary | null>(null);
  const closeRenameDialog = React.useCallback(() => {
    setRenameDialog((current) => current === renameDialog ? null : current);
  }, [renameDialog]);
  const closeDrawer = React.useCallback(() => setDrawerOpen(false), []);

  const [deleteDialog, setDeleteDialog] = React.useState<{ ids: string[]; title?: string } | null>(
    null,
  );
  const [deleteBusy, setDeleteBusy] = React.useState(false);
  const [deleteError, setDeleteError] = React.useState("");

  const [forgetDialog, setForgetDialog] = React.useState<MemoryItem[] | null>(null);
  const [forgetNote, setForgetNote] = React.useState<NoteItem | null>(null);
  const [forgetBusy, setForgetBusy] = React.useState(false);
  const [forgetError, setForgetError] = React.useState("");

  // Refs for stable async callbacks & audio/caching
  const inputRef = React.useRef<HTMLTextAreaElement | null>(null);
  const sessionEpochRef = React.useRef(0);
  const activeSubjectRef = React.useRef<string | null>(null);
  const titlePollsRef = React.useRef(new Map<string, symbol>());
  const requestIdRef = React.useRef<string | null>(null);
  const activeChatIdRef = React.useRef<string | undefined>(undefined);
  const chatViewTokenRef = React.useRef(0);
  const messagesRef = React.useRef<ChatMessage[]>(messages);
  const chatCacheRef = React.useRef<Map<string, ChatDetail>>(new Map());
  const audioRef = React.useRef<HTMLAudioElement | null>(null);
  // Ends the request for a reply's speech when its playing stops, so the server stops speaking.
  const playAbortRef = React.useRef<AbortController | null>(null);
  const streamAudioRef = React.useRef<StreamAudioPlayer | null>(null);
  // Kept replies' speech already fetched, by chat and turn, so playing one again starts at once.
  const keptAudioRef = React.useRef(new Map<string, Blob>());
  React.useEffect(() => {
    void playsOpus(); // asked before the first reply is spoken
  }, []);
  const audioReqIdRef = React.useRef(0);
  const sentBlobUrlsRef = React.useRef<Set<string>>(new Set());
  const countingFolders = React.useRef<AbortController | null>(null);
  const filesDirReqRef = React.useRef(0);
  const [previews] = React.useState(() => new PreviewCache());
  const readingFile = React.useRef<AbortController | null>(null);
  const fileReadReqRef = React.useRef(0);
  const dictationDraft = React.useRef<Draft | null>(null);
  // Requests said hands-free whose replies are still to come: those are spoken.
  const askedAloudRef = React.useRef(new Set<string>());
  const dictationRef = React.useRef<Dictation<{ action?: ComposerSendMode }> | null>(null);
  const listeningRef = React.useRef(false); // hands-free, in this tab
  const askedRef = React.useRef(false); // words were heard since the person began to talk to the page
  const initialBuildRef = React.useRef<string | null>(null);
  const lastVersionCheckRef = React.useRef(0);
  const memoryOffsetRef = React.useRef(0);
  const memorySearchTimerRef = React.useRef(0);
  const openingMic = React.useRef<Promise<void> | null>(null);

  const [systemReducedMotion, setSystemReducedMotion] = React.useState(
    () => typeof window !== "undefined" && window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  );

  React.useEffect(() => {
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const onChange = (e: MediaQueryListEvent) => setSystemReducedMotion(e.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const effectiveReduceMotion = prefs.reduceMotion || systemReducedMotion;

  React.useEffect(() => {
    activeChatIdRef.current = activeChatId;
  }, [activeChatId]);

  /** Show `view` as the queue of `chat`, which is the open chat. */
  const showQueue = React.useCallback((chat: string | undefined, view: QueueView) => {
    const now = queueRef.current;
    if (now.chat === chat && sameQueue(now.view, view)) return;
    queueRef.current = { chat, view };
    setQueueState(queueRef.current);
  }, []);

  /** The server's word on `chat`'s queue: shown when that chat is the open one. */
  const applyQueue = React.useCallback((chat: string | undefined, view: QueueView) => {
    if (chat === activeChatIdRef.current) showQueue(chat, view);
  }, [showQueue]);

  /** The open chat's queue ("none" for a chat the queue does not belong to). */
  const openQueue = React.useCallback((): QueueView => {
    const { chat, view } = queueRef.current;
    return chat === activeChatIdRef.current ? view : EMPTY_QUEUE;
  }, []);

  /** Say something short that is neither an error nor part of the chat; it fades after a few seconds. */
  const showNotice = React.useCallback((text: string, undo?: () => void) => {
    window.clearTimeout(noticeTimerRef.current);
    const next = text ? { text, ...(undo ? { undo } : {}) } : null;
    noticeRef.current = next;
    setNotice(next);
    if (!next) noticeHeldRef.current = false;
    else if (!noticeHeldRef.current) {
      noticeTimerRef.current = window.setTimeout(() => showNotice(""), NOTICE_MS);
    }
  }, []);
  /** The pointer or focus is on the notice's button: it stays until they leave. */
  const holdNotice = React.useCallback((held: boolean) => {
    noticeHeldRef.current = held;
    window.clearTimeout(noticeTimerRef.current);
    if (!held && noticeRef.current) {
      noticeTimerRef.current = window.setTimeout(() => showNotice(""), NOTICE_MS);
    }
  }, [showNotice]);
  React.useEffect(() => () => window.clearTimeout(noticeTimerRef.current), []);

  /** Give words back to the box, ahead of anything typed meanwhile. */
  const restoreWords = React.useCallback((draft: Draft, text: string) => {
    drafts.restore(draft, text);
    if (draft === activeDraft.current) renderInput(draft.text);
    askedAloudRef.current.delete(text);
  }, [drafts]);

  React.useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  const revokeSentBlobs = React.useCallback(() => {
    for (const url of sentBlobUrlsRef.current) {
      URL.revokeObjectURL(url);
    }
    sentBlobUrlsRef.current.clear();
  }, []);

  React.useEffect(() => () => revokeSentBlobs(), [revokeSentBlobs]);

  const updatePrefs = React.useCallback((next: AccessibilityPrefs) => {
    const changed = changedPrefs(prefsRef.current, next);
    applyPrefs(next);
    setPrefs(next);
    prefsRef.current = next;
    const subject = prefsSubjectRef.current;
    if (!subject || Object.keys(changed).length === 0) return;
    prefsVersionRef.current++;
    noteChange(subject, changed);
    void sendPrefsRef.current();
  }, []);

  React.useEffect(() => {
    applyPrefs(prefs);
  }, [prefs]);

  // Dynamic page title, favicon & background-tab notifications
  const [unread, setUnread] = React.useState<Unread>("");
  const activeNotifRef = React.useRef<Notification | null>(null);

  const dismissNotification = React.useCallback(() => {
    setUnread("");
    if (activeNotifRef.current) {
      activeNotifRef.current.close();
      activeNotifRef.current = null;
    }
  }, []);

  React.useEffect(() => {
    const onVisible = () => {
      if (!document.hidden) dismissNotification();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", dismissNotification);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", dismissNotification);
      if (activeNotifRef.current) {
        activeNotifRef.current.close();
        activeNotifRef.current = null;
      }
    };
  }, [dismissNotification]);

  const notifyBackground = React.useCallback((title: string, body: string, kind: Unread = "replied") => {
    if (!document.hidden) return;
    setUnread(kind);
    if (
      kind === "stopped" ||
      !prefsRef.current.notifications ||
      typeof Notification === "undefined" ||
      Notification.permission !== "granted"
    ) {
      return;
    }
    try {
      activeNotifRef.current?.close();
      const snippet = body.replace(/\s+/g, " ").trim().slice(0, 140);
      const n = new Notification(title, {
        body: snippet || "Reply ready.",
        icon: "/mark.svg",
        tag: "jarvis-reply",
      });
      n.onclick = () => {
        window.focus();
        n.close();
        setUnread("");
      };
      activeNotifRef.current = n;
    } catch {
      // Notifications unavailable in this context
    }
  }, []);

  const gate = gateState && gateScreen(gateState, statusData, profile?.owner);
  const gateTab = gate?.tabTitle;
  const gateFocus = React.useRef(false);
  const shownGate = gate?.mode;
  // The screen changes by itself. Someone whose button went with the old one goes on in the new one, not at the top of the page.
  React.useLayoutEffect(() => {
    if (!gateFocus.current) return;
    if (document.activeElement === document.body) document.getElementById("main")?.focus({ preventScroll: true });
    if (!shownGate) gateFocus.current = false;
  }, [shownGate]);

  const headerHeading = activeView === "chat" ? activeChatTitle || "New chat" : VIEW_NAMES[activeView];

  React.useEffect(() => {
    const setFavicon = (href: string) => {
      let link = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
      if (!link) {
        link = document.createElement("link");
        link.rel = "icon";
        link.type = "image/svg+xml";
        document.head.appendChild(link);
      }
      if (link.getAttribute("href") !== href) {
        link.setAttribute("href", href);
      }
    };

    if (gateTab) {
      setFavicon("/mark.svg");
      document.title = gateTab;
      return;
    }

    const name = activeView === "chat" ? activeChatTitle
      : activeView === "artifacts" ? "Artifacts"
        : activeView === "files" && selectedFile?.name ? `${selectedFile.name} · Files`
          : VIEW_NAMES[activeView];
    const baseTitle = name ? `${name} · Jarvis Chat` : "Jarvis Chat";

    const stage = liveRun?.queuedPlace != null
      ? "Waiting…"
      : /waiting for the model to start/i.test(statusText)
        ? "Loading model…"
        : /replying/i.test(statusText)
          ? "Replying…"
          : "Working…";
    document.title = tabTitle({ base: baseTitle, stage, busy, unread });
    setFavicon(busy ? "/mark-busy.svg" : unread ? "/mark-ready.svg" : "/mark.svg");
  }, [gateTab, activeView, activeChatTitle, selectedFile?.name, busy, statusText, unread, liveRun?.queuedPlace]);

  const stopAudio = React.useCallback(() => {
    audioReqIdRef.current += 1;
    playAbortRef.current?.abort();
    playAbortRef.current = null;
    if (streamAudioRef.current) {
      streamAudioRef.current.stop();
      streamAudioRef.current = null;
    }
    if (audioRef.current) {
      audioRef.current.pause();
      if (audioRef.current.src.startsWith("blob:")) URL.revokeObjectURL(audioRef.current.src);
      audioRef.current = null;
    }
    setPlayingTurn(null);
    setLoadingTurn(null);
    setPreviewVoiceId(null);
    setPreviewLoadingVoiceId(null);
  }, []);

  const cacheChat = React.useCallback((chat: ChatDetail) => {
    if (!chat?.id) return;
    const map = chatCacheRef.current;
    map.delete(chat.id);
    // Avoid retaining entire tool logs from long chats after navigation.
    let size = 0;
    for (const message of chat.messages) {
      size += message.content.length + (message.steps ? JSON.stringify(message.steps).length : 0);
      if (size > 500_000) return;
    }
    map.set(chat.id, {
      ...chat,
      title: chat.title || "",
      messages: Array.isArray(chat.messages) ? chat.messages.slice() : [],
    });
    if (map.size > MAX_CACHE_CHATS) {
      const oldest = map.keys().next().value;
      if (oldest) map.delete(oldest);
    }
  }, []);

  const checkFrontendUpdate = React.useCallback(async (force = false) => {
    if (!PAGE_BUILD || updateAvailable) return;
    const now = Date.now();
    if (!force && now - lastVersionCheckRef.current < 60000) return;
    lastVersionCheckRef.current = now;
    try {
      const res = await fetch("/version.json", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) return;
      const data = (await res.json()) as { build?: string };
      if (typeof data?.build === "string" && data.build && data.build !== PAGE_BUILD) {
        setUpdateAvailable(true);
      }
    } catch {
      // Ignore transient network errors
    }
  }, [updateAvailable]);

  const statusRequest = React.useRef(0);
  const [accountLimits, setAccountLimits] = React.useState<{
    subject: string | null;
    data: NonNullable<Profile["usage"]>;
    updatedAt: number;
  } | null>(null);
  const [limitsLoading, setLimitsLoading] = React.useState(false);
  const applyServiceStatus = React.useCallback(
    (s: ServiceStatus | null, account?: Pick<Profile, "subject" | "usage">) => {
      statusRequest.current++;
      setLimitsLoading(false);
      if (account?.usage) {
        setAccountLimits({ subject: account.subject, data: account.usage, updatedAt: Date.now() });
      } else if (account) {
        setAccountLimits(null);
      }
      setStatusData(s);
      if (typeof s?.ui_build === "string" && s.ui_build) {
        if (initialBuildRef.current === null) {
          initialBuildRef.current = s.ui_build;
        } else if (s.ui_build !== initialBuildRef.current) {
          if (PAGE_BUILD) void checkFrontendUpdate(true);
          else setUpdateAvailable(true);
        }
      }
    },
    [checkFrontendUpdate],
  );

  // The header and Usage share this request, including manual refresh and wake from sleep.
  const adoptPrefsRef = React.useRef<(next: Pick<Profile, "subject" | "preferences">, asked: number) => void>(() => {});
  const pollStatus = React.useCallback(async (): Promise<ServiceStatus | null> => {
    const request = ++statusRequest.current;
    const personal = profile?.consented && profile.subject;
    try {
      if (personal) {
        setLimitsLoading(!profile.local);
        const askedPrefs = prefsVersionRef.current;
        const response = await call("/api/usage?status=1");
        if (!response.ok) throw new Error();
        const data = await response.json() as Pick<Profile, "subject" | "status" | "usage" | "preferences">;
        if (request !== statusRequest.current) return null;
        if (data.subject !== activeSubjectRef.current) {
          setAccountLimits(null);
          void connectRef.current();
          return null;
        }
        if (!data.status || !data.usage) throw new Error();
        applyServiceStatus(data.status, profile.local ? undefined : data);
        adoptPrefsRef.current(data, askedPrefs);
        return data.status;
      }
      const res = await call("/api/status");
      if (!res.ok) throw new Error();
      const data = (await res.json()) as ServiceStatus;
      if (request === statusRequest.current) applyServiceStatus(data);
      return data;
    } catch {
      if (request === statusRequest.current) applyServiceStatus(null);
      return null;
    } finally {
      if (request === statusRequest.current) setLimitsLoading(false);
    }
  }, [applyServiceStatus, profile]);

  const connectRef = React.useRef<() => Promise<void>>(async () => {});

  const api = React.useCallback(
    (path: string, body?: unknown, signal?: AbortSignal) =>
      apiFetch(path, body, () => connectRef.current(), signal),
    [],
  );

  const loadSteps = React.useCallback(async (request: string) => {
    const chat = activeChatIdRef.current;
    const view = chatViewTokenRef.current;
    const epoch = sessionEpochRef.current;
    if (!chat) return;
    const current = () => view === chatViewTokenRef.current && epoch === sessionEpochRef.current && activeChatIdRef.current === chat;
    try {
      const data = await (await api(`/api/chat?chat=${encodeURIComponent(chat)}&activity=${encodeURIComponent(request)}`)).json();
      if (current() && Array.isArray(data.steps)) {
        setMessages(prev => prev.map(m => m.request === request ? { ...m, steps: data.steps, deferred_steps: false } : m));
      }
    } catch (error) {
      if (current() && !(error instanceof SessionEndedError)) setErrorText("Could not load earlier steps.");
    }
  }, [api]);

  const updateChatTitle = React.useCallback((id: string, title: string) => {
    const cached = chatCacheRef.current.get(id);
    if (cached) chatCacheRef.current.set(id, { ...cached, title });
    setChats((prev) => prev.map((chat) =>
      chat.id === id ? { ...chat, title, title_pending: undefined } : chat,
    ));
  }, []);

  const pollChatTitle = React.useCallback(async (id: string) => {
    const polls = titlePollsRef.current;
    if (polls.has(id)) return;
    const token = Symbol();
    const epoch = sessionEpochRef.current;
    const subject = activeSubjectRef.current;
    polls.set(id, token);
    const isCurrent = () =>
      polls.get(id) === token && epoch === sessionEpochRef.current &&
      subject === activeSubjectRef.current;
    try {
      const title = await waitForChatTitle(id, async () => {
        const response = await api("/api/chats");
        return await response.json() as ChatSummary[];
      }, isCurrent);
      if (title !== undefined && isCurrent()) updateChatTitle(id, title);
    } finally {
      if (polls.get(id) === token) polls.delete(id);
    }
  }, [api, updateChatTitle]);

  const renameChat = React.useCallback(async (id: string, title: string) => {
    if (!canRenameChat(chats.find((chat) => chat.id === id))) {
      throw new Error("This chat isn’t saved yet.");
    }
    const epoch = sessionEpochRef.current;
    const subject = activeSubjectRef.current;
    const response = await api("/api/chats/rename", { chat: id, title });
    const renamed = await response.json() as { chat?: string; title?: string };
    if (renamed.chat !== id || typeof renamed.title !== "string" || !renamed.title) {
      throw new Error("Could not confirm the new chat title.");
    }
    if (epoch === sessionEpochRef.current && subject === activeSubjectRef.current) {
      titlePollsRef.current.delete(id);
      updateChatTitle(id, renamed.title);
    }
  }, [api, chats, updateChatTitle]);

  const speakStorageKey = (subj: string | null) =>
    subj ? `jarvis-speak-replies:${subj}` : "jarvis-speak-replies";

  const openConnections = React.useCallback(
    async (status = "", tone: "" | "ok" | "warn" | "error" = "") => {
      const epoch = sessionEpochRef.current;
      setDrawerOpen(false);
      setSettingsTab("account");
      setConnectionsLoading(true);
      setConnectionsStatus({ text: status, tone });
      try {
        const data = (await (await api("/api/profile")).json()) as ProfileSettingsData;
        if (epoch !== sessionEpochRef.current) return;
        setSpotifyEnabled(Boolean(data.spotify));
        setSpotifyLinked(Boolean(data.spotify_linked));
        setConnectionsStatus({ text: status, tone });
      } catch (err) {
        if (err instanceof SessionEndedError || epoch !== sessionEpochRef.current) return;
        setConnectionsStatus({
          text: failureText(err, "Could not load your connections."),
          tone: "error",
        });
      } finally {
        if (epoch === sessionEpochRef.current) setConnectionsLoading(false);
      }
    },
    [api],
  );

  const loadProfileSettings = React.useCallback(async () => {
    const epoch = sessionEpochRef.current;
    const request = ++profileRequest.current;
    const current = () => epoch === sessionEpochRef.current && request === profileRequest.current;
    setProfileLoading(true);
    setProfileError("");
    try {
      const data = (await (await api("/api/profile")).json()) as ProfileSettingsData;
      if (!current()) return;
      setSettingsData(data);
      setSpotifyEnabled(Boolean(data.spotify));
      setSpotifyLinked(Boolean(data.spotify_linked));
      if (data.name?.trim()) setAssistantName(data.name.trim());
    } catch (err) {
      if (current() && !(err instanceof SessionEndedError)) {
        setProfileError(failureText(err, "Could not load profile settings."));
      }
    } finally {
      if (current()) setProfileLoading(false);
    }
  }, [api]);

  const saveProfile = React.useCallback(async (
    payload: Partial<Pick<ProfileSettingsData, "personality" | "voice" | "fallback_voice">>,
  ) => {
    const epoch = sessionEpochRef.current;
    await api("/api/profile", payload);
    if (epoch !== sessionEpochRef.current) return;
    profileRequest.current++;
    setProfileError("");
    setProfileLoading(false);
    if ("voice" in payload || "fallback_voice" in payload) keptAudioRef.current.clear();
    setSettingsData((prev) => prev ? { ...prev, ...payload } : prev);
  }, [api]);


  const sendingPrefs = React.useRef(false);
  /** Send what the account has not got yet. What fails stays noted and goes with the next change or status check. */
  sendPrefsRef.current = async () => {
    if (sendingPrefs.current) return;
    sendingPrefs.current = true;
    try {
      await sendUnsaved(() => prefsSubjectRef.current, async (body) => {
        await api("/api/preferences", body);
        prefsVersionRef.current++;
      });
    } catch { /* Kept in the note. */ } finally {
      sendingPrefs.current = false;
    }
  };
  /** Take on the account's settings as the server sent them, unless one changed here since it was asked. */
  const adoptPrefs = React.useCallback((next: Pick<Profile, "subject" | "preferences">, asked: number) => {
    if (!next.subject || !next.preferences) return;
    prefsSubjectRef.current = next.subject;
    if (asked === prefsVersionRef.current) {
      const { prefs: mine, unsaved } = accountPrefs(prefsRef.current, next.preferences, next.subject, readNote());
      writeNote({ subject: next.subject, unsaved });
      if (Object.keys(changedPrefs(prefsRef.current, mine)).length || mine.handsFree !== prefsRef.current.handsFree) {
        applyPrefs(mine);
        setPrefs(mine);
        prefsRef.current = mine;
      }
    }
    void sendPrefsRef.current();
  }, []);
  adoptPrefsRef.current = adoptPrefs;

  const loadDiagnostics = React.useCallback(async () => {
    const epoch = sessionEpochRef.current;
    try {
      const data = (await (await api("/api/diagnostics")).json()) as DiagnosticsData;
      if (epoch !== sessionEpochRef.current) return;
      setDiagnosticsData(data);
      setDiagnosticsError("");
    } catch (err) {
      if (err instanceof SessionEndedError || epoch !== sessionEpochRef.current) return;
      setDiagnosticsError(failureText(err, "Could not load diagnostics."));
    }
  }, [api]);

  const loadWhitelist = React.useCallback(async (refresh = false) => {
    if (whitelistWrite.current) return;
    const epoch = sessionEpochRef.current;
    const request = ++whitelistRequest.current;
    const current = () => epoch === sessionEpochRef.current && request === whitelistRequest.current;
    setWhitelistLoading(!refresh);
    setWhitelistRefreshing(refresh);
    setWhitelistStatus({ text: "", tone: "" });
    try {
      const data = (await (await api("/api/access")).json()) as AccessData;
      if (current()) setWhitelistData(data);
    } catch (err) {
      if (err instanceof SessionEndedError || !current()) return;
      setWhitelistStatus({
        text: failureText(err, "Could not load the whitelist."),
        tone: "error",
      });
    } finally {
      if (current()) {
        setWhitelistLoading(false);
        setWhitelistRefreshing(false);
      }
    }
  }, [api]);

  useReloadOnReturn(() => {
    if (activeView === "whitelist") void loadWhitelist(true);
    // The list only: a file open beside it, edited or not, stays as it is.
    if (activeView === "files" && dirData && !loadingDir) void loadWorkspaceDir(filesPath);
  });

  const allowWhitelistEntry = React.useCallback(
    async (provider: SignInProvider, account: string): Promise<boolean> => {
      if (whitelistWrite.current) return false;
      whitelistWrite.current = true;
      const epoch = sessionEpochRef.current;
      whitelistRequest.current++;
      setWhitelistRefreshing(false);
      try {
        const res = (await (
          await api("/api/access/allow", { provider, account })
        ).json()) as AccessData & { id?: string; already_approved?: boolean };
        if (epoch !== sessionEpochRef.current) return false;
        setWhitelistData({ entries: res.entries, providers: res.providers });
        if (res.id && provider === "google") {
          setWhitelistRecentLabels((prev) => ({ ...prev, [res.id!]: account.trim().toLowerCase() }));
        }
        setWhitelistStatus(
          res.already_approved
            ? { text: `${account.trim()} is already on the whitelist.`, tone: "warn" }
            : { text: `Approved ${account.trim()}.`, tone: "ok" },
        );
        return true;
      } catch (err) {
        if (epoch === sessionEpochRef.current && !(err instanceof SessionEndedError)) {
          setWhitelistStatus({
            text: failureText(err, "Could not approve account."),
            tone: "error",
          });
        }
        return false;
      } finally {
        if (epoch === sessionEpochRef.current) whitelistWrite.current = false;
      }
    },
    [api],
  );

  const revokeWhitelistEntry = React.useCallback(
    async (
      provider: SignInProvider,
      target: string,
      displayLabel?: string,
    ): Promise<boolean> => {
      if (whitelistWrite.current) return false;
      whitelistWrite.current = true;
      const epoch = sessionEpochRef.current;
      whitelistRequest.current++;
      setWhitelistRefreshing(false);
      try {
        const res = (await (
          await api("/api/access/revoke", { provider, id: target })
        ).json()) as AccessData;
        if (epoch !== sessionEpochRef.current) return false;
        setWhitelistData({ entries: res.entries, providers: res.providers });
        setWhitelistStatus({
          text: displayLabel ? `Revoked access for ${displayLabel}.` : "Access revoked.",
          tone: "ok",
        });
        return true;
      } catch (err) {
        if (epoch === sessionEpochRef.current && !(err instanceof SessionEndedError)) {
          setWhitelistStatus({
            text: failureText(err, "Could not revoke account."),
            tone: "error",
          });
        }
        return false;
      } finally {
        if (epoch === sessionEpochRef.current) whitelistWrite.current = false;
      }
    },
    [api],
  );

  const openDiagnostics = React.useCallback(() => {
    setDrawerOpen(false);
    setSettingsTab("diagnostics");
    void loadDiagnostics();
  }, [loadDiagnostics]);

  /** Open the settings at one section, loading what that section shows. */
  const openSettings = React.useCallback((tab: SettingsTab) => {
    if (tab === "account") return void openConnections();
    if (tab === "diagnostics") return openDiagnostics();
    setDrawerOpen(false);
    setSettingsTab(tab);
    if (tab === "personality") void loadProfileSettings();
  }, [loadProfileSettings, openConnections, openDiagnostics]);

  React.useEffect(() => {
    if (settingsTab !== "diagnostics") return;
    const id = window.setInterval(() => {
      if (!document.hidden) void loadDiagnostics();
    }, 5000);
    return () => window.clearInterval(id);
  }, [settingsTab, loadDiagnostics]);

  const renderLoadedChat = React.useCallback(
    (chat: ChatDetail | null, winSize?: number) => {
      revokeSentBlobs();
      switchDraft(chat?.id);
      activeChatIdRef.current = chat?.id;
      setActiveChatId(chat?.id);
      setLoadedChatTitle(chat?.title || "");
      effortRef.current = chatEffort(chat?.effort);
      setEffort(effortRef.current);
      showQueue(chat?.id, readQueue(chat?.queue));
      const list = chat?.messages ? toChatMessages(chat.messages) : [];
      messagesRef.current = list;
      setMessages(list);
      setContextState(openedContext(chat, winSize ?? profile?.context_window));
    },
    [profile?.context_window, revokeSentBlobs, showQueue, switchDraft],
  );

  const openChat = React.useCallback(
    async (id: string | null, navigate = true, keepError = false, stay = false) => {
      const epoch = sessionEpochRef.current;
      const viewToken = ++chatViewTokenRef.current;
      // An Undo belongs to the chat it was offered in.
      if (noticeRef.current?.undo) showNotice("");
      // A chat the page loads again by itself does not take the reader from the page they are on.
      if (!stay) {
        setDrawerOpen(false);
        setActiveView("chat");
      }
      switchDraft(id ?? undefined);
      if (navigate) {
        window.history.pushState(null, "", id ? `/?chat=${encodeURIComponent(id)}` : "/");
      }
      // Showing the saved chat after a followed reply failed keeps the failure on screen.
      if (!keepError) setErrorText("");
      stopAudio();
      setChatFailure((prev) => (prev && prev.id === id ? prev : null));
      if (!id) {
        setChatLoading(false);
        renderLoadedChat(null);
        return;
      }
      const cached = chatCacheRef.current.get(id);
      // Keep cached history on screen, but wait for the authoritative queue and effort
      // before accepting a send that the outstanding snapshot would otherwise overwrite.
      setCachedView(Boolean(cached));
      setChatLoading(true);
      if (cached) renderLoadedChat(cached);
      try {
        const chat = (await (
          await api(`/api/chat?paged=1&chat=${encodeURIComponent(id)}`)
        ).json()) as ChatDetail;
        if (epoch !== sessionEpochRef.current || viewToken !== chatViewTokenRef.current) return;
        cacheChat(chat);
        renderLoadedChat(chat);
        setChatFailure(null);
        void attachRunRef.current(chat);
      } catch (err) {
        if (
          err instanceof SessionEndedError ||
          epoch !== sessionEpochRef.current ||
          viewToken !== chatViewTokenRef.current
        ) {
          return;
        }
        if (err instanceof NotFoundError) {
          chatCacheRef.current.delete(id);
          setChats((prev) => prev.filter((chat) => chat.id !== id));
          setChatFailure(null);
          renderLoadedChat(null);
          window.history.replaceState(null, "", "/");
          setErrorText(""); // the home page says enough
          return;
        }
        if (!cached && activeChatIdRef.current !== id) {
          renderLoadedChat({ id, title: chatsRef.current.find((chat) => chat.id === id)?.title ?? "", messages: [] });
        }
        setChatFailure({ id, text: failureText(err, "Couldn’t open this chat.") });
      } finally {
        if (epoch === sessionEpochRef.current && viewToken === chatViewTokenRef.current) {
          setChatLoading(false);
        }
      }
    },
    [api, cacheChat, renderLoadedChat, showNotice, stopAudio],
  );

  /** The question of who is here that has no answer yet. A newer one takes its place. */
  const asking = React.useRef<object | null>(null);
  const folderUploads = useFolderUploads({
    onKept: (folder) => {
      folders.current.delete(folder);
      if (folder === filesPath) void loadWorkspaceDir(folder);
    },
    onSignedOut: () => void connect(),
  });
  const clearUploads = folderUploads.clear;

  const connect = React.useCallback(async () => {
    const question = asking.current = {};
    try {
      const requestedChat = currentUrlChatId();
      const initPath = requestedChat
        ? `/api/me?init=1&paged=1&chat=${encodeURIComponent(requestedChat)}`
        : "/api/me?init=1";
      const askedPrefs = prefsVersionRef.current;
      const next = await loadInitialProfile((signal) => call(initPath, { signal }));
      if (asking.current !== question) return;
      prefsSubjectRef.current = null;
      adoptPrefs(next, askedPrefs);
      if (next.status) applyServiceStatus(next.status, next);

      const nextSubj = next.subject ?? null;
      if (activeSubjectRef.current !== null && nextSubj !== activeSubjectRef.current) {
        sessionEpochRef.current += 1;
        setManualCompact(null);
        setChatLoading(false);
        whitelistWrite.current = false;
        setWhitelistData(null);
        setWhitelistRecentLabels({});
        setWhitelistStatus({ text: "", tone: "" });
        setSiteDirty(false);
        setVoiceDirty(false);
        setPreviewError("");
        lastFilesView.current = "files";
        setManageSite("");
        drafts.clear();
        clearUploads();
        previews.clear();
        folders.current.clear();
        forgetPages();
        keepShape(null);
        countingFolders.current?.abort();
        readingFile.current?.abort();
        switchDraft();
        setSettingsData(null);
        setSettingsTab(null);
        setProfileError("");
        setSelectedFile(null);
        setDirData(null);
        setDisk(null);
        setFilesPath("");
        setOpeningFilePath("");
        setLoadingFile(false);
        setLoadingDir(false);
        setFileError("");
        setFilesError("");
        setDownloadNote("");
        setRenamingFile(null);
        setMobileFileDetail(false);
        setActiveView("chat");
        closeLightbox();
        setPendingFolder(null);
        setForgetNote(null);
        setForgetDialog(null);
        setDeleteDialog(null);
        setFileDirty(false);
        setArtifactDirty(false);
        setArtifactPath("");
        setMemoryQuery("");
        setLoadedQuery(null);
        setSelectedMemories(new Set());
        setNotes([]);
        setMemories([]);
        window.clearTimeout(memorySearchTimerRef.current);
        titlePollsRef.current.clear();
        setRenameDialog(null);
        chatCacheRef.current.clear();
        stopAudio();
      }
      // The chat is loaded afresh below: an earlier failure says nothing about it.
      setChatFailure(null);
      setProfile(next);
      setAssistantName(next.assistant?.trim() || "Jarvis");
      if (!driverRef.current) setRunInfo(next.run ?? null);

      if (!next.name) {
        activeSubjectRef.current = null;
        keepShape(null);
        const access = new URLSearchParams(window.location.search).get("access");
        setGateState(access === "denied" ? "denied" : "signin");
        setLoading(false);
        return;
      }

      if (!next.consented) {
        activeSubjectRef.current = nextSubj;
        setGateState("terms");
        setLoading(false);
        return;
      }

      activeSubjectRef.current = nextSubj;
      setGateState(null);
      {
        const waiting = pendingDeviceCode();
        if (waiting !== null) setDeviceCode(waiting);
      }

      try {
        setSpeakReplies(localStorage.getItem(speakStorageKey(nextSubj)) === "1");
        forgetCodingSwitch();
      } catch {
        setSpeakReplies(false);
      }

      const recent = Array.isArray(next.chats)
        ? next.chats
        : (await (await api("/api/chats")).json()) as ChatSummary[];
      setChats(chatRows(recent));
      for (const chat of recent) {
        if (chat.title_pending === true) void pollChatTitle(chat.id);
      }

      if (requestedChat) {
        if (next.active) {
          cacheChat(next.active);
          renderLoadedChat(next.active, next.context_window);
          void attachRunRef.current(next.active);
        } else if ("active" in next) {
          // A link to a chat that is gone just opens the home page, with nothing to say
          renderLoadedChat(null, next.context_window);
          window.history.replaceState(null, "", "/");
        } else {
          await openChat(requestedChat, false);
        }
      } else {
        renderLoadedChat(null, next.context_window);
      }

      const linkParam = new URLSearchParams(window.location.search).get("link");
      const spotifyParam = new URLSearchParams(window.location.search).get("spotify");
      if (linkParam && next.sandbox) {
        const url = new URL(window.location.href);
        url.searchParams.delete("link");
        window.history.replaceState(null, "", url.pathname + url.search);
        void openConnections(
          linkParam === "connected"
            ? "Account connected."
            : "Couldn’t connect that account. It may already belong to another Jarvis profile.",
          linkParam === "connected" ? "ok" : "error",
        );
      } else if (spotifyParam && next.sandbox) {
        const url = new URL(window.location.href);
        url.searchParams.delete("spotify");
        window.history.replaceState(null, "", url.pathname + url.search);
        void openConnections(
          spotifyParam === "connected"
            ? "Spotify connected."
            : "Spotify couldn’t connect. Check that the account is approved for Jarvis.",
          spotifyParam === "connected" ? "ok" : "error",
        );
      }

      setLoading(false);
    } catch (err) {
      if (asking.current !== question) return;
      applyServiceStatus(null);
      setGateState(err instanceof ServiceUnavailableError ? "maintenance" : "error");
      setLoading(false);
    } finally {
      if (asking.current === question) asking.current = null;
    }
  }, [adoptPrefs, api, applyServiceStatus, cacheChat, openChat, openConnections, pollChatTitle, renderLoadedChat, setRunInfo, stopAudio]);

  connectRef.current = connect;

  React.useEffect(() => {
    void connectRef.current();
  }, []);

  // Closed or failing, the server may have opened to this very person: the public status cannot tell.
  const turnedAway = shownGate === "maintenance" || shownGate === "error";
  const look = React.useCallback(() => turnedAway ? connect() : pollStatus(), [turnedAway, connect, pollStatus]);
  const gated = gateState !== null;
  React.useEffect(() => {
    if (!gated) { setA11yOpen(false); return; } // the dialog belongs to these screens
    const back = () => void look();
    window.addEventListener("online", back);
    return () => window.removeEventListener("online", back);
  }, [gated, look]);

  const restoreDestination = React.useRef(() => {});
  // Status polling, popstate, visibility & storage sync
  React.useEffect(() => {
    const id = window.setInterval(() => {
      if (!document.hidden) {
        if (!asking.current) void look(); // else a slow answer is still on its way
        void checkFrontendUpdate(false);
      }
    }, 15000);

    const onPopState = () => {
      if (!profile?.consented || !profile.name) return;
      setPendingFolder(null);
      const chat = currentUrlChatId();
      if (chat !== (activeChatIdRef.current ?? null) || chatLoading) void openChat(chat, false);
      restoreDestination.current();
    };
    const onVisibility = () => {
      if (document.hidden) {
        hiddenAtRef.current = Date.now();
        return;
      }
      void checkFrontendUpdate(true);
      // A phone that slept leaves a connection that looks open: read the run again from where it was.
      if (Date.now() - hiddenAtRef.current > 3000) driverRef.current?.cut?.();
      if (profile?.consented && !turnedAway) void refreshRunRef.current();
      else void look();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === "jarvis-auth-event") void connect();
      else if (e.key === speakStorageKey(activeSubjectRef.current)) {
        setSpeakReplies(e.newValue === "1");
      }
    };

    window.addEventListener("popstate", onPopState);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("storage", onStorage);
    return () => {
      window.clearInterval(id);
      window.removeEventListener("popstate", onPopState);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("storage", onStorage);
    };
  }, [look, turnedAway, checkFrontendUpdate, openChat, connect, chatLoading, profile]);

  // A chat that did not load is asked for again when the connection comes back.
  const serverAnswers = statusData !== null;
  const retryChat = React.useRef(() => {});
  retryChat.current = () => {
    if (chatFailure && !chatLoading && activeView === "chat") void openChat(chatFailure.id, false, false, true);
  };
  React.useEffect(() => {
    if (serverAnswers) retryChat.current();
    const retry = () => retryChat.current();
    window.addEventListener("online", retry);
    return () => window.removeEventListener("online", retry);
  }, [serverAnswers, activeView]);

  useCloseRequest(drawerOpen, () => setDrawerOpen(false));
  // Escape closes mobile drawer
  React.useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented && !document.getElementById("root")?.inert) {
        e.preventDefault();
        setDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawerOpen]);

  /* --- Files API --------------------------------------------------------------------- */

  const loadWorkspaceDir = React.useCallback(
    async (path: string) => {
      const epoch = sessionEpochRef.current;
      const req = ++filesDirReqRef.current;
      countingFolders.current?.abort();
      if (path !== filesPath) {
        readingFile.current?.abort();
        fileReadReqRef.current++;
        setOpeningFilePath("");
        setLoadingFile(false);
        setDirData(folders.current.get(path) ?? null);
        setSelectedFile(null);
        setMobileFileDetail(false);
        setFileError("");
      }
      setFilesError("");
      setFilesPath(path);
      folderFresh.current = false;
      setLoadingDir(true);
      try {
        const query = path ? `?path=${encodeURIComponent(path)}` : "";
        const data = (await (await api(`/api/files${query}`)).json()) as WorkspaceDirData;
        if (epoch !== sessionEpochRef.current || req !== filesDirReqRef.current) return;
        setFilesPath(data.path || "");
        folderFresh.current = true;
        // A list loaded again keeps the folder sizes it showed until they are counted afresh.
        setDirData(current => {
          const known = new Map(current?.entries.map(entry => [entry.path, entry.totals]));
          return { ...data, entries: data.entries.map(entry => ({ ...entry, totals: known.get(entry.path) })) };
        });
        // Browsing and previewing never wait for a recursive metadata scan.
        if (data.entries.some(entry => entry.kind === "dir")) {
          const controller = new AbortController();
          countingFolders.current = controller;
          const params = new URLSearchParams({ path, totals: "1" });
          void api(`/api/files?${params}`, undefined, controller.signal)
            .then(response => response.json())
            .then(({ folders }: { folders?: Record<string, FolderTotals> }) => {
              if (!folders || controller.signal.aborted || req !== filesDirReqRef.current ||
                  epoch !== sessionEpochRef.current) return;
              setDirData(current => current && {
                ...current,
                entries: current.entries.map(entry => entry.kind === "dir"
                  ? { ...entry, totals: folders[entry.path] } : entry),
              });
            })
            .catch(() => { /* Keep the listing usable when a total is unavailable. */ });
        }
      } catch (err) {
        if (
          err instanceof SessionEndedError ||
          epoch !== sessionEpochRef.current ||
          req !== filesDirReqRef.current
        ) {
          return;
        }
        // The folder is gone: what it held before must not look like it is still there.
        if (err instanceof NotFoundError) {
          folders.current.delete(path);
          setDirData(null);
        }
        setFilesError(failureText(err, "Could not load files.") + (folders.current.has(path) ? " Showing the last loaded list." : ""));
      } finally {
        if (epoch === sessionEpochRef.current && req === filesDirReqRef.current) {
          setLoadingDir(false);
        }
      }
    },
    [api, filesPath],
  );

  const openWorkspaceFile = React.useCallback(
    async (path: string, revision?: string) => {
      const epoch = sessionEpochRef.current;
      const req = ++fileReadReqRef.current;
      readingFile.current?.abort();
      const controller = new AbortController();
      readingFile.current = controller;
      setFilesError("");
      setFileError("");
      const cached = previews.get(path, revision);
      if (cached) {
        setSelectedFile(cached);
        setMobileFileDetail(true);
        setLoadingFile(false);
        setOpeningFilePath("");
        return;
      }
      setSelectedFile(null);
      setOpeningFilePath(path);
      setLoadingFile(true);
      setMobileFileDetail(true);
      try {
        const data = (await (
          await api(`/api/file?path=${encodeURIComponent(path)}`, undefined, controller.signal)
        ).json()) as WorkspaceFileData;
        if (epoch !== sessionEpochRef.current || req !== fileReadReqRef.current) return;
        setOpeningFilePath("");
        previews.put(data);
        setSelectedFile(data);
      } catch (err) {
        if (
          err instanceof SessionEndedError ||
          epoch !== sessionEpochRef.current ||
          req !== fileReadReqRef.current
        ) {
          return;
        }
        setSelectedFile(null);
        setFileError(failureText(err, "Could not read file."));
      } finally {
        if (epoch === sessionEpochRef.current && req === fileReadReqRef.current) {
          setLoadingFile(false);
        }
      }
    },
    [api, previews],
  );

  const savingRef = React.useRef(false);
  const [warnedDownload, setWarnedDownload] = React.useState<{ path: string; filename: string; warning: string } | null>(null);
  /** Saves a file, or a folder as a zip. Of one that holds a program it asks first, unless `isWarned`. */
  const downloadWorkspaceItem = React.useCallback(
    async (path: string, format: "raw" | "zip", filename: string, isWarned = false) => {
      setFilesError("");
      try {
        const params = new URLSearchParams({ format });
        if (path) params.set("path", path);
        setDownloadNote(`Preparing ${filename}…`);
        // Asked first, so a refusal is said here; then the browser saves it itself, whatever its size.
        const query = params.toString();
        params.set("check", "1");
        const { warning } = await (await api(`/api/download?${params.toString()}`)).json() as { warning?: string };
        if (warning && !isWarned) {
          setWarnedDownload({ path, filename, warning });
          return;
        }
        const link = document.createElement("a");
        link.href = `${API}/api/download?${query}`;
        link.download = filename;
        link.hidden = true;
        document.body.append(link); // some browsers start no download from a detached link
        savingRef.current = true; // the page stays: unsaved edits are not at risk
        link.click();
        link.remove();
        window.setTimeout(() => { savingRef.current = false; }, 1000);
        setDownloadNote(`Downloading ${filename}. Your browser shows its progress.`);
        await new Promise((resolve) => window.setTimeout(resolve, 6000));
      } catch (err) {
        if (!(err instanceof SessionEndedError)) {
          setFilesError(failureText(err, "Download failed."));
        }
      } finally {
        setDownloadNote("");
      }
    },
    [api],
  );

  /* --- Memories API ------------------------------------------------------------------ */

  const loadMemories = React.useCallback(
    async ({ reset = false, qOverride, keepError = false }: { reset?: boolean; qOverride?: string; keepError?: boolean } = {}) => {
      const epoch = sessionEpochRef.current;
      const request = ++memoryRequest.current;
      const current = () => epoch === sessionEpochRef.current && request === memoryRequest.current;
      const q = (qOverride ?? memoryQuery).trim();
      const offset = reset ? 0 : memoryOffsetRef.current;
      if (!keepError) setMemoryError("");
      setMemoryLoading(true);
      try {
        const params = new URLSearchParams({ offset: String(offset) });
        if (q) params.set("q", q);
        const data = (await (await api(`/api/memories?${params.toString()}`)).json()) as {
          memories: MemoryItem[];
          notes?: NoteItem[];
          count: number;
          more: boolean;
        };
        if (!current()) return;
        if (reset) {
          setLoadedQuery(q);
          setMemories(data.memories);
          setNotes(data.notes ?? []);
          setSelectedMemories(new Set());
          memoryOffsetRef.current = data.memories.length;
        } else {
          setMemories((prev) => {
            const known = new Set(prev.map((m) => m.id));
            return [...prev, ...data.memories.filter((m) => !known.has(m.id))];
          });
          memoryOffsetRef.current = offset + data.memories.length;
        }
        setMemoryCount(data.count);
        setMemoryMore(data.more);
      } catch (err) {
        if (err instanceof SessionEndedError || !current()) return;
        setMemoryError(failureText(err, "Could not load memories."));
      } finally {
        if (current()) {
          setMemoryLoading(false);
        }
      }
    },
    [api, memoryQuery],
  );

  const visit = React.useCallback((view: ActiveView, item = "", folder = "") => {
    const url = workspaceUrl(view, currentUrlChatId() ?? undefined, item, folder);
    if (url !== location.pathname + location.search + location.hash) history.pushState(null, "", url);
  }, []);

  React.useEffect(() => {
    const manage = (event: Event) => {
      if (!profile?.sandbox || !(event instanceof CustomEvent)) return;
      setManageSite(event.detail);
      visit("sites");
      setActiveView("sites");
    };
    window.addEventListener("manage-site", manage);
    if (activeView !== "sites") setManageSite("");
    return () => window.removeEventListener("manage-site", manage);
  }, [profile?.sandbox, activeView, visit]);

  const changeView = React.useCallback(
    (next: ActiveView, destination?: ReturnType<typeof readDestination>) => {
      if (next === "usage" && profile && !profile.owner && !profile.local) {
        openSettings("usage");
      }
      const allowed = allowedView(next, profile ?? {}, showInstaller);
      if (activeView === "voices" && allowed !== "voices") { stopAudio(); setPreviewError(""); }
      setDrawerOpen(false);
      setActiveView(allowed);
      if (allowed === "files" || allowed === "artifacts") lastFilesView.current = allowed;
      if (allowed === "files") {
        const folder = destination?.folder ?? filesPath;
        const item = destination?.item ?? (mobileFileDetail ? openingFilePath || selectedFile?.path || "" : "");
        if (!destination) visit(allowed, item, folder);
        if (fileDirty && destination && (folder !== filesPath || item !== selectedFile?.path)) {
          setPendingFolder(destination);
        } else if (!fileDirty) {
          if (destination && (item !== selectedFile?.path || folder !== filesPath)) {
            setFileEditorVersion((version) => version + 1);
          }
          if (activeView !== "files") previews.clear();
          void loadWorkspaceDir(folder);
          if (item) void openWorkspaceFile(item);
          else {
            readingFile.current?.abort();
            fileReadReqRef.current++;
            setSelectedFile(null);
            setOpeningFilePath("");
            setFileError("");
            setLoadingFile(false);
            setMobileFileDetail(false);
          }
        }
      } else if (allowed === "artifacts") {
        if (destination) setArtifactPath(destination.item);
        else visit(allowed, artifactPath);
      } else {
        if (!destination) visit(allowed);
        if (allowed === "whitelist") void loadWhitelist();
        if (allowed === "memory") void loadMemories({ reset: true });
        if (allowed === "voices" && (!settingsData || profileError)) void loadProfileSettings();
      }
    },
    [activeView, profile, showInstaller, stopAudio, filesPath, mobileFileDetail, openingFilePath,
      selectedFile, fileDirty, previews, visit, loadWorkspaceDir, openWorkspaceFile, artifactPath, loadMemories,
      settingsData, profileError, loadProfileSettings, loadWhitelist],
  );

  /** Go to the chat with `words` started in the message box, after what is already written there. */
  const askInChat = (words: string) => {
    changeView("chat");
    const written = activeDraft.current.text;
    setInputValue(`${written}${written ? "\n\n" : ""}${words}`);
    window.setTimeout(() => inputRef.current?.focus(), 0);
  };

  const showFile = (path: string) => {
    visit("files", path);
    changeView("files", { view: "files", item: path, folder: path.split("/").slice(0, -1).join("/") });
  };
  const showFileRef = React.useRef(showFile);
  showFileRef.current = showFile;
  /** The same for as long as the page is open: each message has it. */
  const openSentFile = React.useCallback((path: string) => showFileRef.current(path), []);

  // What the next refresh draws before the server answers.
  const known = !loading && !gateState && profile;
  React.useEffect(() => {
    if (known) keepShape({ owner: known.owner, local: known.local, sandbox: known.sandbox, speech: known.speech, hands_free: known.hands_free,
      vision: known.vision, chats: chats.length });
  }, [known, chats.length]);
  React.useEffect(() => { if (loadedQuery === "") keepShape({ rows: { memory: memories.length } }); }, [loadedQuery, memories.length]);
  React.useEffect(() => { if (whitelistData) keepShape({ rows: { whitelist: whitelistData.entries.length } }); }, [whitelistData]);

  const workspaceTab = activeView === "artifacts" ? "files" : activeView;
  const chooseTab = (view: ActiveView) => changeView(view === "files" ? lastFilesView.current : view);
  const browseFolder = (folder: string) => {
    visit("files", "", folder);
    changeView("files", { view: "files", item: "", folder });
  };

  restoreDestination.current = () => {
    const route = readDestination(new URL(location.href));
    changeView(route.view, route);
  };
  // Before the paint, so a refresh never shows the page without the file its address names.
  React.useLayoutEffect(() => {
    if (profile?.consented && profile.name) restoreDestination.current();
  }, [profile]);

  React.useEffect(() => {
    if (!fileDirty && !artifactDirty && !siteDirty && !voiceDirty && !personalityDirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      if (savingRef.current) return;
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [fileDirty, artifactDirty, siteDirty, voiceDirty, personalityDirty]);

  /* --- Modes & Slash Commands -------------------------------------------------------- */

  const setSpeakPersisted = React.useCallback(
    (next: boolean) => {
      setSpeakReplies(next);
      if (!next) stopAudio();
      try {
        localStorage.setItem(speakStorageKey(activeSubjectRef.current), next ? "1" : "0");
      } catch {
        /* ignore */
      }
    },
    [stopAudio],
  );

  const toggleSpeak = React.useCallback(() => {
    setSpeakPersisted(!speakReplies);
  }, [speakReplies, setSpeakPersisted]);

  const slashCommands = React.useMemo<SlashCommand[]>(() => {
    const list: SlashCommand[] = [
      { name: "/help", about: about["/help"] },
      { name: "/new", about: about["/new"] },
      { name: "/compact", about: about["/compact"], hint: "[focus]" },
      { name: "/context", about: about["/context"] },
      { name: "/status", about: about["/status"] },
      { name: "/memory", about: about["/memory"] },
      { name: "/copy", about: about["/copy"] },
      { name: "/export", about: about["/export"] },
      { name: "/display", about: about["/display"], hint: "[streamed|blocks]", choices: ["streamed", "blocks"] },
      { name: "/theme", about: about["/theme"], hint: "[system|dark|light]", choices: ["system", "dark", "light"] },
      { name: "/accessibility", about: about["/accessibility"] },
      { name: "/diagnostics", about: about["/diagnostics"] },
    ];
    if (profile?.sandbox) {
      list.splice(4, 0, { name: "/files", about: about["/files"] });
      list.splice(list.length - 2, 0, { name: "/settings", about: about["/settings"] });
      if (profile.spotify !== false || profile.login?.discord || profile.login?.google) {
        list.splice(list.length - 2, 0, { name: "/connections", about: about["/connections"] });
      }
    }
    if (profile?.owner && !profile.local) {
      list.splice(list.length - 2, 0, { name: "/whitelist", about: about["/whitelist"] });
    }
    if (profile?.speech) {
      list.splice(4, 0, { name: "/speak", about: about["/speak"], hint: "[on|off]", choices: ["on", "off"] });
    }
    if (profile?.vision) {
      list.splice(4, 0, { name: "/image", about: about["/image"] });
    }
    if (profile && !profile.local) {
      list.push({ name: "/logout", about: about["/logout"] });
    }
    return list;
  }, [profile]);

  const startNewChat = React.useCallback(() => {
    setDrawerOpen(false);
    setActiveView("chat");
    void openChat(null, true);
    window.setTimeout(() => inputRef.current?.focus(), 0);
  }, [openChat]);

  const addSystemNote = React.useCallback(
    (title: string, content: string, rows?: [string, string][]) => {
      setMessages((prev) => [
        ...prev,
        {
          id: `sys-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          role: "system",
          content,
          systemTitle: title,
          systemRows: rows,
        },
      ]);
    },
    [],
  );

  const handleLogout = React.useCallback(async () => {
    try {
      await api("/auth/logout", {});
      keepShape(null);
      try { localStorage.setItem("jarvis-auth-event", String(Date.now())); } catch { /* ignore */ }
      window.location.assign("/");
    } catch (err) {
      if (!(err instanceof SessionEndedError)) {
        const text = failureText(err, "Could not sign out.");
        setConnectionsStatus({ text, tone: "error" });
        setErrorText(text); // for /logout, typed in a chat
      }
    }
  }, [api]);

  /* --- Attachments ------------------------------------------------------------------- */

  /** Sends a file ahead of its message, so that Send does not wait for it. */
  const sendAhead = React.useCallback((file: PendingFile) => {
    const { signal } = file.stop;
    const change = (next: Partial<PendingFile>) => {
      if (signal.aborted) return;
      drafts.change(file.localId, next);
      renderFiles(activeDraft.current.files);
    };
    change({ sent: 0, error: undefined });
    upload(`/api/attachment?name=${encodeURIComponent(file.name)}`, file.file, { signal, onProgress: (sent) => change({ sent }) })
      .then((kept) => change({ id: kept.file, name: kept.name ?? file.name, size: kept.size ?? file.size, note: kept.note }))
      .catch((err) => {
        if (signal.aborted) return;
        if (err instanceof SessionEndedError) void connect();
        change({ error: failureText(err, "The file couldn’t be uploaded."), refused: err instanceof RefusedFileError });
      });
  }, [connect, drafts]);

  const attachFiles = React.useCallback((files: File[], target = activeDraft.current) => {
    if (!profile?.vision && !profile?.sandbox) return;
    setErrorText("");
    for (const file of files) {
      if (profile.sandbox && !(profile.vision && isPicture(file, target.images.length))) {
        const refusal = tooLarge(file);
        if (refusal) setErrorText(`${file.name}: ${refusal}`);
        else if (target.files.length >= MAX_FILES) {
          setErrorText(TOO_MANY);
          break;
        } else {
          const pending = pendingFile(file);
          setPendingFiles([...target.files, pending], target);
          sendAhead(pending);
        }
      } else if (!file.size || !ALLOWED_IMAGE_TYPES.has(file.type)) {
        setErrorText("Attach a PNG, JPEG, WebP, GIF or BMP image.");
      } else if (file.size > MAX_IMAGE_BYTES) {
        setErrorText("Images must be 10 MB or smaller.");
      } else if (target.images.length >= MAX_IMAGES) {
        setErrorText(`You can attach up to ${MAX_IMAGES} images per message.`);
        break;
      } else {
        setPendingImages([...target.images, previewImage(file)], target);
      }
    }
  }, [profile?.vision, profile?.sandbox, sendAhead, setPendingFiles, setPendingImages]);

  /** Take a file off the message, wherever it has got to. */
  const removeFile = React.useCallback((localId: string) => {
    const { files } = activeDraft.current;
    const file = files.find((one) => one.localId === localId);
    file?.stop.abort();
    setPendingFiles(files.filter((one) => one !== file));
    if (file?.id) void api("/api/attachment/remove", { file: file.id }).catch(() => {}); // it goes after a day
  }, [api, setPendingFiles]);

  const uploadImage = React.useCallback(async (file: File, signal: AbortSignal) => {
    const res = await call("/api/image", {
      method: "POST", headers: { "Content-Type": file.type }, body: file, signal,
    });
    const data: { image?: unknown; error?: string; terms?: boolean } = await res.json().catch(() => ({}));
    signal.throwIfAborted();
    if (res.status === 401 || (res.status === 403 && data?.terms)) {
      await connect();
      throw new SessionEndedError();
    }
    if (!res.ok || typeof data?.image !== "string" || !data.image) {
      throw new Error(data?.error || "Jarvis couldn’t read that image.");
    }
    return data.image;
  }, [connect]);

  /** Reload for an update, keeping the message being written: its text and attached images. */
  const reloadForUpdate = React.useCallback(async () => {
    if (fileDirty || artifactDirty || siteDirty || voiceDirty) {
      changeView(fileDirty ? "files" : artifactDirty ? "artifacts" : siteDirty ? "sites" : "voices");
      return;
    }
    const scope = JSON.stringify([activeSubjectRef.current, activeChatIdRef.current]);
    const files = [...pendingImages, ...pendingFiles].map(({ file }) => file);
    await withDeadline(keepDraft(inputRef.current?.value ?? inputValue, files, scope), 1500);
    window.location.reload();
  }, [inputValue, pendingImages, pendingFiles, fileDirty, artifactDirty, siteDirty, voiceDirty, changeView]);

  // After such a reload, once the user is signed in, has agreed to the terms and no reply runs
  // (files attach only then), the kept draft returns to the message box, its files uploaded again.
  // Until then it stays kept: a sign-in page or the terms come first.
  const attachFilesRef = React.useRef(attachFiles);
  attachFilesRef.current = attachFiles;
  const draftTakenRef = React.useRef(false);
  React.useEffect(() => {
    if (!draftRestorable(profile, busy) || draftTakenRef.current) return;
    draftTakenRef.current = true;
    const attaches = Boolean(profile?.vision || profile?.sandbox);
    const scope = JSON.stringify([activeSubjectRef.current, activeChatIdRef.current]);
    const target = activeDraft.current;
    const epoch = sessionEpochRef.current;
    void takeDraft(scope).then(({ text, files }) => {
      if (epoch !== sessionEpochRef.current) return;
      if (text) {
        target.text = target.text ? `${text}\n${target.text}` : text;
        if (target === activeDraft.current) renderInput(target.text);
      }
      if (!files.length) return;
      if (attaches) attachFilesRef.current(files, target);
      else setErrorText("The files attached before the reload could not be attached again.");
    });
  }, [profile, busy]);

  const removeImage = React.useCallback((localId: string) => {
    setPendingImages((prev) => {
      const target = prev.find((i) => i.localId === localId);
      if (target) URL.revokeObjectURL(target.url);
      return prev.filter((i) => i.localId !== localId);
    });
  }, []);

  /* --- Voice Playback & Recording ---------------------------------------------------- */

  /** Whether playback `req` may start now: it waits while the person talks to the page. */
  const mayStart = React.useCallback(async (req: number) => {
    const speak = await maySpeak();
    if (req !== audioReqIdRef.current) return false; // stopped, or something else plays
    if (!speak) stopAudio();
    return speak;
  }, [stopAudio]);

  const togglePlayTurn = React.useCallback(
    async (turn: number, target?: SpeakTarget) => {
      const targetChat = activeChatIdRef.current;
      if (playingTurn === turn) {
        stopAudio();
        return;
      }
      stopAudio();
      if (!targetChat) return;
      const req = ++audioReqIdRef.current;
      setLoadingTurn(turn);
      // Each piece plays as it arrives: a reply still being spoken starts at its first piece.
      const player = new StreamAudioPlayer((playing) => {
        if (req !== audioReqIdRef.current) return;
        if (playing) {
          setLoadingTurn(null);
          setPlayingTurn(turn);
        } else {
          stopAudio();
        }
      });
      player.prime(); // in the click itself, so the browser lets it play
      streamAudioRef.current = player;
      const abort = new AbortController();
      playAbortRef.current = abort;
      try {
        const { request, reply } = resolveSpeakTarget(messagesRef.current, turn, target);
        const cacheKey = keptAudioKey(targetChat, turn, reply);
        let kept: Blob | null = (cacheKey && keptAudioRef.current.get(cacheKey)) || null;
        if (!kept) {
          const audio = (await playsOpus()) ? { audio: "opus" } : {};
          await streamReplyAudio(
            () => api("/api/speak", { chat: targetChat, turn, request, stream: true, ...audio }, abort.signal),
            (data, whole, mime) => {
              if (whole) kept = new Blob([Uint8Array.from(window.atob(data), (c) => c.charCodeAt(0))], { type: mime });
              else player.enqueueBase64(data);
            },
          );
          if (kept && cacheKey) rememberKeptAudio(keptAudioRef.current, cacheKey, kept);
        }
        if (req !== audioReqIdRef.current) return;
        if (kept) {
          // A kept reply plays in a media element, which a phone keeps playing when it locks.
          player.stop();
          streamAudioRef.current = null;
          if (!(await mayStart(req))) return;
          const audio = new Audio(URL.createObjectURL(kept));
          if (listeningRef.current) playThroughPage(audio);
          audioRef.current = audio;
          setPlayingTurn(turn);
          audio.addEventListener("ended", stopAudio);
          await audio.play();
        } else {
          player.markStreamDone();
        }
      } catch (err) {
        if (req !== audioReqIdRef.current) return; // stopped, or another reply is playing
        stopAudio();
        const quiet = err instanceof Error && (err.name === "AbortError" || err.name === "NotAllowedError");
        if (err instanceof Error && !quiet && !(err instanceof SessionEndedError)) {
          setErrorText(failureText(err, "Couldn’t play the reply. Try again."));
        }
      } finally {
        if (req === audioReqIdRef.current) setLoadingTurn(null);
      }
    },
    [playingTurn, stopAudio, mayStart, api],
  );

  const toggleVoicePreview = React.useCallback(
    async (voiceId: string) => {
      setPreviewError("");
      if (previewVoiceId === voiceId) {
        stopAudio();
        return;
      }
      stopAudio();
      const entry = settingsData?.voices.find((v) => v.id === voiceId);
      const isCustom = entry?.grade === "custom";
      const demoFile = voiceId.startsWith("bluetts:")
        ? `bluetts_${voiceId.slice("bluetts:".length)}`
        : voiceId.replace(/^kokoro:/, "");
      if (!isCustom && !/^[a-z0-9_]+$/.test(demoFile)) return;
      const req = ++audioReqIdRef.current;
      setPreviewLoadingVoiceId(voiceId);
      const failed = () => {
        if (req !== audioReqIdRef.current) return;
        stopAudio();
        setPreviewError(`Couldn’t play the ${entry?.name || "voice"} preview. Try again.`);
      };
      let objectUrl: string | null = null;
      try {
        if (!(await mayStart(req))) return;
        let url = `/voice-demos/${demoFile}.mp3`;
        if (isCustom) {
          const res = await call(`/api/voice-preview?voice=${encodeURIComponent(voiceId)}`);
          if (!res.ok) throw new Error("Voice preview failed.");
          objectUrl = URL.createObjectURL(await res.blob());
          if (req !== audioReqIdRef.current) {
            URL.revokeObjectURL(objectUrl);
            return;
          }
          url = objectUrl;
        }
        const audio = new Audio(url);
        if (listeningRef.current) playThroughPage(audio);
        audioRef.current = audio;
        setPreviewVoiceId(voiceId);
        const cleanup = () => {
          if (objectUrl) {
            URL.revokeObjectURL(objectUrl);
            objectUrl = null;
          }
        };
        audio.addEventListener("ended", () => {
          cleanup();
          if (req === audioReqIdRef.current) stopAudio();
        });
        audio.addEventListener("error", () => {
          cleanup();
          failed();
        });
        await audio.play();
      } catch {
        if (objectUrl) URL.revokeObjectURL(objectUrl);
        failed();
      } finally {
        if (req === audioReqIdRef.current) setPreviewLoadingVoiceId(null);
      }
    },
    [previewVoiceId, stopAudio, mayStart, settingsData, call],
  );

  const transcribeWhole = React.useCallback(async (samples: Int16Array): Promise<Heard | null> => {
    const res = await call("/api/transcribe", {
      method: "POST",
      headers: { "Content-Type": "audio/wav" },
      body: writeWav(samples),
    });
    const result = (await res.json().catch(() => ({}))) as Partial<Heard> & { error?: string; terms?: boolean };
    if (res.status === 401 || (res.status === 403 && result.terms)) {
      await connect();
      return null;
    }
    if (!res.ok) throw new Error(result.error || "Jarvis couldn’t make out that recording.");
    return { text: result.text ?? "", clip: result.clip ?? "" };
  }, [connect]);

  const toggleMic = React.useCallback(async () => {
    if (openingMic.current) {
      await openingMic.current.catch(() => {});
      await dictationRef.current?.finish();
      return;
    }
    if (dictationRef.current) {
      await dictationRef.current.finish();
      return;
    }
    setErrorText("");
    const draft = activeDraft.current;
    dictationDraft.current = draft;
    const dictation = new Dictation<{ action?: ComposerSendMode }>(
      {
        microphone: openMic,
        live: (onWords) => new ListenSocket(API, onWords),
        whole: transcribeWhole,
        box: () => draft.text,
      },
      {
        state: setDictating,
        text: (words) => {
          draft.text = words;
          if (draft === activeDraft.current) renderInput(words);
        },
        over: ({ clip, error, send }) => {
          dictationRef.current = null;
          setDictating(null);
          dictationDraft.current = null;
          if (draft !== activeDraft.current) return;
          if (error) setErrorText(failureText(error, "Could not transcribe audio."));
          else if (clip !== undefined) {
            askedRef.current = true;
            draft.clip = clip || undefined;
            if (send) setDictatedSend({ ...send, draft });
            else showNotice("Check the text, then send it.");
            inputRef.current?.focus();
          }
        },
      },
    );
    try {
      openingMic.current = dictation.open();
      await openingMic.current;
      dictationRef.current = dictation;
    } catch (err) {
      setDictating(null);
      setErrorText(
        err instanceof Error && err.name === "NotAllowedError"
          ? "Allow microphone access in your browser to speak to Jarvis."
          : err instanceof MicrophoneError ? err.message : "Jarvis couldn’t open your microphone.",
      );
    } finally {
      openingMic.current = null;
    }
  }, [transcribeWhole]);

  React.useEffect(() => {
    if (!recording) return;
    const began = Date.now();
    setRecordedS(0);
    const timer = window.setInterval(() => {
      const elapsed = (Date.now() - began) / 1000;
      setRecordedS(Math.floor(elapsed));
      if (elapsed >= MAX_RECORDING_S) void dictationRef.current?.finish();
    }, 250);
    return () => window.clearInterval(timer);
  }, [recording]);

  const handleInputChange = React.useCallback((text: string) => {
    if (dictationDraft.current === activeDraft.current) dictationRef.current?.edit(text);
    setInputValue(text);
  }, []);

  /* --- Send & Stream Message --------------------------------------------------------- */

  /** Keep `level` as a saved chat's thinking effort: one save in flight per chat, the latest kept last. */
  const apiRef = React.useRef(api);
  apiRef.current = api;
  const [keepEffort] = React.useState(() =>
    latestEffortSaver(
      async (id, level) => {
        await apiRef.current("/api/chats/effort", { chat: id, effort: level });
      },
      (err: unknown) => {
        if (!(err instanceof SessionEndedError)) {
          setErrorText(failureText(err, "Could not keep this chat's thinking effort."));
        }
      },
    ),
  );

  /**
   * Set the effort for this chat's next messages, kept with the chat once it is saved. A chat
   * saved by the reply running now is given it when that reply ends.
   */
  const changeEffort = React.useCallback((level: EffortLevel) => {
    effortRef.current = level;
    setEffort(level);
    const id = activeChatIdRef.current;
    const saved = id ? chatCacheRef.current.get(id) : undefined;
    if (saved) chatCacheRef.current.set(saved.id, { ...saved, effort: level });
    if (!id || chats.find((chat) => chat.id === id)?.unsaved) return;
    keepEffort(id, level);
  }, [chats, keepEffort]);

  /** Ask the server to stop a run; say so when it was not running any more. */
  /** Stop a run by its request or chat; say whether the server stopped one. */
  const stopRun = React.useCallback(async (body: { request?: string; chat?: string }, ownSend: boolean): Promise<boolean> => {
    try {
      const res = await api("/api/stop", body);
      const stopped = ((await res.json().catch(() => ({}))) as { stopped?: unknown }).stopped === true;
      const note = stopNote(stopped, ownSend);
      if (note) showNotice(note);
      // Nothing was running: the page's idea of a run is stale, so ask the server for the real one.
      if (!stopped) void refreshRunRef.current();
      return stopped;
    } catch (err) {
      if (!(err instanceof SessionEndedError)) {
        setErrorText(failureText(err, "Could not stop the reply.", STOP_FAILED));
      }
      return false;
    }
  }, [api, showNotice]);

  const handleStop = React.useCallback(async () => {
    const reqId = requestIdRef.current;
    if (!reqId) return;
    // A page that took over a run it did not start knows the run by its chat; one that sent it, by its request.
    const driver = driverRef.current;
    await stopRun(
      { request: reqId, ...(driver?.attached ? { chat: driver.chat } : {}) },
      Boolean(driver) && !driver?.attached,
    );
  }, [stopRun]);

  /** Show the live request's steers in its message, as `liveSteersRef` holds them. */
  const showSteers = React.useCallback((steers: SteerNote[]) => {
    const userMsgId = liveUserMsgRef.current;
    if (!userMsgId) return;
    setMessages((prev) =>
      prev.map((m) => (m.id === userMsgId ? { ...m, steers: steers.length ? steers : undefined } : m)),
    );
  }, []);

  /** Follow the run the server started from `chat`'s queue, as a reply that waited for the one before it. */
  const followQueuedRun = React.useCallback((chat: string, request: string, words: string) => {
    if (driverRef.current || followScheduledRef.current) return;
    followScheduledRef.current = true;
    window.setTimeout(() => {
      followScheduledRef.current = false;
      if (driverRef.current || activeChatIdRef.current !== chat) return;
      void submitOverrideRef.current?.(undefined, undefined, true, {
        chat,
        title: chats.find((item) => item.id === chat)?.title ?? "",
        startedAt: Date.now() / 1000,
        words,
        request,
        queued: true,
      });
    }, 0);
  }, [chats]);

  const applySteers = React.useCallback((driver: Driver | null, items: unknown) => {
    if (!driver || driverRef.current !== driver || !Array.isArray(items)) return;
    liveSteersRef.current = pendingSteers(liveSteersRef.current, readQueue({ items }).items);
    if (driver.chat === activeChatIdRef.current) showSteers(liveSteersRef.current);
  }, [showSteers]);

  /** Read the open chat's queue (and the run it may have started) from the server again. */
  const syncQueue = React.useCallback(async (chat: string) => {
    const driver = driverRef.current;
    const epoch = sessionEpochRef.current;
    try {
      const detail = (await (await api(`/api/chat?paged=1&chat=${encodeURIComponent(chat)}`)).json()) as ChatDetail;
      if (epoch !== sessionEpochRef.current) return;
      if (driver?.chat === chat) applySteers(driver, detail.steers);
      applyQueue(chat, readQueue(detail.queue));
      if (detail.running && !driverRef.current && activeChatIdRef.current === chat) void attachRunRef.current(detail);
    } catch (err) {
      if (err instanceof NotFoundError) applyQueue(chat, EMPTY_QUEUE);
    }
  }, [api, applyQueue, applySteers]);

  /** A chat the server made for a message that waits for a run elsewhere is the open chat from now on. */
  const adoptChat = React.useCallback((chat: string, words: string) => {
    if (activeChatIdRef.current) return;
    drafts.adopt(chat);
    replaceChatId(chat);
    activeChatIdRef.current = chat;
    setActiveChatId(chat);
    setLoadedChatTitle("");
    setChats((prev) => (prev.some((item) => item.id === chat) ? prev : [{ id: chat, title: provisionalTitle(plainWords(words)), unsaved: true }, ...prev]));
  }, []);

  /** Take what the server answered to a queued message: its chat, its queue, and the run it started. */
  const takeAdded = React.useCallback((added: AddAnswer, words: string) => {
    adoptChat(added.chat, words);
    applyQueue(added.chat, added.queue);
    if (added.run) followQueuedRun(added.run.chat, added.run.request, words);
  }, [adoptChat, applyQueue, followQueuedRun]);

  /**
   * After a stop that started no message in this chat, look for the one the server started in another
   * chat (the oldest waiting one: ADR 0055) and say so, once the server has begun it.
   */
  const announceHandoff = React.useCallback(async (chat: string, restored: boolean) => {
    const epoch = sessionEpochRef.current;
    for (const wait of [0, 1500]) {
      if (wait) await new Promise<void>((resolve) => window.setTimeout(resolve, wait));
      if (epoch !== sessionEpochRef.current || driverRef.current) return;
      await refreshRunRef.current();
      const run = runInfoRef.current;
      const title = run ? run.title || chatsRef.current.find((item) => item.id === run.chat)?.title || "" : "";
      const next = handoffNext({ run: run?.chat, ended: chat, open: activeChatIdRef.current, title });
      if (next) {
        showNotice(stoppedNotice({ restored, next }));
        return;
      }
    }
  }, [showNotice]);

  /**
   * Queue words to send after the reply that runs, in `target`'s chat (a new chat when none is known),
   * last or at index `at` (an Undo puts a removed message back where it was).
   */
  const queueWords = React.useCallback(async (text: string, target: { chat?: string; request?: string | null }, at?: number, options: {
    compact?: boolean; interrupt?: boolean; images?: string[]; previews?: PendingImage[]; files?: PendingFile[];
  } = {}) => {
    const { compact, interrupt, images, previews, files = [] } = options;
    const draft = activeDraft.current;
    const epoch = sessionEpochRef.current;
    const speak = !compact && Boolean(profile?.speech && (speakReplies || askedAloudRef.current.has(text)));
    const opus = speak && (await playsOpus());
    if (epoch !== sessionEpochRef.current) return;
    try {
      const res = await api("/api/queue/add", {
        ...queueTarget(target),
        ...(compact ? { kind: "compact" } : {}),
        ...(interrupt ? { interrupt: true, request: target.request } : {}),
        ...(images?.length ? { images } : {}),
        ...(files.length ? { files: files.map(({ id }) => id) } : {}),
        message: text,
        ...(at !== undefined ? { at } : {}),
        effort,
        timezone: timeZone(),
        ...(speak ? { speak: true, ...(opus ? { audio: "opus" } : {}) } : {}),
      });
      const added = addAnswer(await res.json());
      if (!added) throw new Error("Could not queue that message. Try again.");
      if (epoch !== sessionEpochRef.current) return;
      for (const image of previews ?? []) URL.revokeObjectURL(image.url);
      if (draft === activeDraft.current) takeAdded(added, compact ? "" : withFiles(text, files) || "[Image]");
      else {
        applyQueue(added.chat, added.queue);
        void refreshRunRef.current();
      }
    } catch (err) {
      if (err instanceof SessionEndedError || epoch !== sessionEpochRef.current) return;
      if (compact) {
        if (!draft.text) restoreWords(draft, text);
        if (draft === activeDraft.current) setErrorText(failureText(err, "Could not queue compaction.", unreachableWords("Your message is still in the box.")));
        return;
      }
      if (previews?.length) setPendingImages([...previews, ...draft.images], draft);
      if (files.length) setPendingFiles([...files, ...draft.files], draft);
      if (draft !== activeDraft.current) return restoreWords(draft, text);
      // The run it was to wait for is over: send it as a message of its own.
      if (!interrupt && !images?.length && !files.length && target.request && err instanceof Error && NO_RUN.test(err.message)) {
        void submitOverrideRef.current?.(text);
        return;
      }
      setErrorText(failureText(err, "Could not queue that message.", unreachableWords("Your message is still in the box.")));
      restoreWords(draft, text);
    }
  }, [api, effort, profile?.speech, speakReplies, takeAdded, restoreWords, setPendingFiles, setPendingImages]);

  /**
   * Add words to the running request, read before Jarvis's next step. Words it cannot take wait first
   * in its chat's queue (the server puts them there); with no request running, they are sent as the next one.
   */
  const steerReply = React.useCallback(async (text: string) => {
    const draft = activeDraft.current;
    const epoch = sessionEpochRef.current;
    const reqId = requestIdRef.current;
    if (!reqId || !liveUserMsgRef.current) {
      void submitOverrideRef.current?.(text);
      return;
    }
    const driver = driverRef.current;
    const note: SteerNote = { text, taken: false };
    liveSteersRef.current = [...liveSteersRef.current, note];
    showSteers(liveSteersRef.current);
    const chat = driver?.chat;
    const sent = steerChainRef.current.then(() => {
      if (epoch !== sessionEpochRef.current) throw new SessionEndedError();
      return api("/api/steer", {
        request: reqId, message: text, identified: true, ...(chat ? { chat } : {}),
      });
    });
    steerChainRef.current = sent.then(() => undefined, () => undefined);
    let answer: SteerAnswer;
    try {
      answer = steerAnswer(await (await sent).json());
      if (epoch !== sessionEpochRef.current) return;
    } catch (err) {
      if (err instanceof SessionEndedError || epoch !== sessionEpochRef.current) return;
      liveSteersRef.current = liveSteersRef.current.filter((s) => s !== note);
      showSteers(liveSteersRef.current);
      if (draft === activeDraft.current) setErrorText(failureText(err, "Could not add that message.", unreachableWords("Your message is still in the box.")));
      restoreWords(draft, text);
      return;
    }
    if (answer.kind === "joined") {
      if (answer.id && driver === driverRef.current && liveSteersRef.current.includes(note)) {
        liveSteersRef.current = liveSteersRef.current.map(item => item === note ? { ...item, id: answer.id } : item);
        showSteers(liveSteersRef.current);
      }
      if (askedAloudRef.current.delete(text) && driver) driver.aloud = true;
      return;
    }
    // The request may have ended meanwhile and settled this note already (`settleSteers`).
    if (liveSteersRef.current.includes(note)) {
      liveSteersRef.current = liveSteersRef.current.filter((s) => s !== note);
      showSteers(liveSteersRef.current);
    }
    if (answer.kind === "send") {
      if (draft !== activeDraft.current) return restoreWords(draft, text);
      if (refusedSteer({ stillRunning: requestIdRef.current === reqId }) === "restore") {
        restoreWords(draft, text);
        showNotice(STEER_BACK);
      } else void submitOverrideRef.current?.(text);
      return;
    }
    applyQueue(answer.chat, answer.queue);
    // Its run ended before the words arrived: the server sends them as the next request.
    if (!driverRef.current && !runInfoRef.current && waitsForRun(answer.queue)) {
      followQueuedRun(answer.chat, "", answer.queue.items[0]?.text ?? text);
    } else {
      // The reply had begun its answer, which can take no more: the words wait first in the queue.
      showNotice(STEER_QUEUED);
    }
  }, [api, applyQueue, followQueuedRun, restoreWords, showNotice, showSteers]);

  const runSlashCommand = React.useCallback(
    async (raw: string, interrupt = false) => {
      setErrorText("");
      const parts = raw.trim().split(/\s+/);
      const head = parts[0].toLowerCase();
      const arg = (parts[1] || "").toLowerCase();
      const canonical = SLASH_ALIASES[head] || head;
      const cmd = slashCommands.find((c) => c.name === canonical);
      if (!cmd) {
        setErrorText(`Unknown command ${parts[0]}. Type /help to see available commands.`);
        return;
      }
      if (cmd.name === "/help") {
        addSystemNote(
          "Slash commands",
          "",
          slashCommands.map((c) => [c.hint ? `${c.name} ${c.hint}` : c.name, c.about]),
        );
        return;
      }
      if (cmd.name === "/new") { startNewChat(); return; }
      if (cmd.name === "/files") { changeView("files"); return; }
      if (cmd.name === "/memory") { changeView("memory"); return; }
      if (cmd.name === "/settings") { void openSettings("personality"); return; }
      if (cmd.name === "/connections") { void openConnections(); return; }
      if (cmd.name === "/whitelist") { changeView("whitelist"); return; }
      if (cmd.name === "/accessibility") { openSettings("appearance"); return; }
      if (cmd.name === "/diagnostics") { openDiagnostics(); return; }
      if (cmd.name === "/image") { document.getElementById("image-input")?.click(); return; }
      if (cmd.name === "/logout") { void handleLogout(); return; }
      if (cmd.name === "/speak") {
        const next = arg === "on" ? true : arg === "off" ? false : !speakReplies;
        setSpeakPersisted(next);
        showNotice(`Spoken replies ${next ? "on" : "off"}.`);
        return;
      }
      if (cmd.name === "/display") {
        const next =
          arg === "streamed" || arg === "blocks"
            ? arg
            : prefs.responseMode === "streamed"
              ? "blocks"
              : "streamed";
        updatePrefs({ ...prefs, responseMode: next });
        showNotice(
          next === "blocks"
            ? "Replies now appear a section at a time."
            : "Replies now appear word by word.",
        );
        return;
      }
      if (cmd.name === "/theme") {
        const next = arg === "dark" || arg === "light" || arg === "system" ? arg : nextTheme(prefs.theme);
        updatePrefs({ ...prefs, theme: next });
        showNotice(`Theme: ${next[0].toUpperCase()}${next.slice(1)}.`);
        return;
      }
      if (cmd.name === "/compact") {
        if (chatFailureRef.current) return;
        const targetChat = activeChatIdRef.current;
        const epoch = sessionEpochRef.current;
        const request = requestIdRef.current;
        if ((request && (!driverRef.current?.chat || driverRef.current.chat === targetChat)) || (targetChat && runInfoRef.current?.chat === targetChat)) {
          const command = "/compact" + raw.trim().slice(parts[0].length);
          await queueWords(command, { chat: targetChat, request }, undefined, { compact: true, interrupt });
          return;
        }
        if (!targetChat) {
          showNotice("Nothing to compact yet.");
          return;
        }
        const focus = raw.trim().slice(parts[0].length).trim();
        setStatusText("Summarizing earlier turns…");
        setManualCompact({ chat: targetChat, startedAt: Date.now() });
        try {
          const res = await api("/api/chats/compact", {
            chat: targetChat,
            ...(focus ? { focus } : {}),
          });
          const data = (await res.json()) as {
            compacted?: boolean;
            folded?: number;
            before?: number;
            after?: number;
            reason?: string;
            context?: ContextState;
          };
          if (sessionEpochRef.current !== epoch) return;
          if (data.compacted) {
            chatCacheRef.current.delete(targetChat);
          }
          if (activeChatIdRef.current !== targetChat) return;
          if (data.compacted) {
            if (data.context?.window) {
              const nextContext = data.context;
              setContextState((prev) => ({
                ...nextContext,
                estimated: true,
                ...(prev?.turns !== undefined ? { turns: prev.turns } : {}),
              }));
            }
            const beforeText = typeof data.before === "number" ? numberFormat.format(data.before) : "";
            const afterText = typeof data.after === "number" ? numberFormat.format(data.after) : "";
            const detail =
              beforeText && afterText
                ? `Summarized ${data.folded ?? 0} earlier turn${data.folded === 1 ? "" : "s"} (from about ${beforeText} to ${afterText} tokens).`
                : "Earlier turns summarized.";
            showNotice(detail);
            setStatusText("Earlier turns summarized.");
          } else {
            showNotice(data.reason || "There is too little older context to compact.");
            setStatusText("");
          }
        } catch (err) {
          if (sessionEpochRef.current !== epoch || activeChatIdRef.current !== targetChat) return;
          setStatusText("");
          if (!(err instanceof SessionEndedError)) {
            setErrorText(failureText(err, "Could not compact this chat. History is unchanged."));
          }
        } finally {
          if (sessionEpochRef.current === epoch) setManualCompact(null);
        }
        return;
      }
      if (cmd.name === "/context") {
        if (!contextState?.window) {
          addSystemNote("Context window", "Context window size is not reported by the model server right now.");
          return;
        }
        const pct = Math.min(100, Math.round((contextState.used / contextState.window) * 100));
        addSystemNote(
          "Context window",
          [
            `Used: ${contextState.estimated && contextState.used > 0 ? "~" : ""}${numberFormat.format(contextState.used)} / ${numberFormat.format(contextState.window)} tokens (${pct}%)`,
            `Remaining: ${numberFormat.format(Math.max(0, contextState.window - contextState.used))} tokens`,
            `Your messages in this chat: ${numberFormat.format(contextState.turns || 0)}`,
          ].join("\n"),
        );
        return;
      }
      if (cmd.name === "/status") {
        const fresh = await pollStatus();
        const derived = deriveStatus(fresh);
        const lines = [`Service: ${derived.label} (${derived.detail})`];
        if (fresh?.maintenance) lines.push("Maintenance: on, only owners can use Jarvis");
        if (fresh?.version) lines.push(`Jarvis version: ${fresh.version}`);
        if (lastTimings) lines.push(`Last reply: ${describeTimings(lastTimings)}`);
        addSystemNote("Status", lines.join("\n"));
        return;
      }
      if (cmd.name === "/copy") {
        const lastAssistant = [...messages].reverse().find((m) => m.role === "assistant");
        if (!lastAssistant) { showNotice("No reply to copy yet."); return; }
        try {
          await navigator.clipboard.writeText(lastAssistant.content);
          showNotice("Copied the last reply.");
        } catch {
          setErrorText("Couldn’t copy to the clipboard.");
        }
        return;
      }
      if (cmd.name === "/export") {
        const realMsgs = messages.filter((m) => m.role === "user" || m.role === "assistant");
        if (!realMsgs.length) { showNotice("Nothing to export in this chat yet."); return; }
        const title = activeChatTitle || "Jarvis Chat";
        const md = [`# ${title}\n`, ...realMsgs.map((m) => `## ${m.woken ? "Background command" : m.role === "user" ? "You" : assistantName}\n\n${m.content}\n`)];
        const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) || "chat";
        const blob = new Blob([md.join("\n")], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `jarvis-${slug}.md`;
        a.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        showNotice(`Exported ${a.download}.`);
      }
    },
    [
      slashCommands,
      showNotice,
      queueWords,
      api,
      addSystemNote,
      startNewChat,
      changeView,
      openSettings,
      openConnections,
      openDiagnostics,
      handleLogout,
      profile?.sandbox,
      speakReplies,
      setSpeakPersisted,
      prefs,
      updatePrefs,
      contextState,
      pollStatus,
      lastTimings,
      messages,
      activeChatTitle,
      assistantName,
    ],
  );

  /**
   * Send the composer's words, or `overrideText`. While a reply runs, `action` says whether they
   * interrupt it, steer it hands-free, or wait in the queue. A `followUp` was queued for after the reply before
   * it: its speech waits for that reply to be heard instead of cutting it off.
   */
  const handleSubmit = React.useCallback(async (
    overrideText?: string,
    action?: ComposerSendMode,
    followUp = false,
    attach?: AttachedRun,
    imageIds: string[] = [],
  ) => {
    const draft = activeDraft.current;
    const trimmed = attach ? "" : (overrideText !== undefined ? overrideText : inputValue).trim();
    if (!attach && (chatLoading || chatFailure)) return;
    const attached = attach || overrideText !== undefined ? [] : pendingImages;
    const files = attach || overrideText !== undefined ? [] : pendingFiles;
    const unsent = files.find(({ id }) => !id);
    if (unsent) {
      if (files.some(({ error }) => error)) setErrorText("A file isn’t uploaded. Remove it or try again.");
      else showNotice("Your files are still uploading. Send again when they’re there.");
      return;
    }
    if (attached.length && !imageIds.length) {
      const request = new ImageSend(draft);
      const epoch = sessionEpochRef.current;
      setErrorText("");
      const interruptRequest = requestIdRef.current;
      setImageSend(current => current ?? { request, epoch, action, interruptRequest });
      return;
    }
    if (!attach && !trimmed && !attached.length && !files.length) return;
    // The next action replaces what the notice line said about the last one.
    if (!attach) showNotice("");
    const isSlashCommand =
      Boolean(trimmed) && !attached.length && !files.length && /^\/[a-z?]+(?:\s.*)?$/i.test(trimmed) && !trimmed.includes("\n");

    // A request runs from its send until its reply's text is done (`requestIdRef`), which can be
    // before this render's `busy` says so. Jarvis may also work in another chat of the profile:
    // what is typed here then waits in this chat's queue, and the server sends it when that run ends.
    const here = activeChatIdRef.current;
    const runChat = runInfoRef.current?.chat;
    const elsewhere = Boolean(runChat) && runChat !== here;
    if (attach) {
      if (requestIdRef.current) return;
    } else if (requestIdRef.current || elsewhere) {
      const route = busyRoute({
        isCommand: isSlashCommand, elsewhere, mode: action ?? (overrideText === undefined ? "interrupt" : prefs.busySendMode),
        canSteer: Boolean(liveUserMsgRef.current),
      });
      if (overrideText === undefined) setInputValue("");
      // A command runs at once: it is for the page, never words for the reply.
      if (route === "command") await runSlashCommand(trimmed);
      else if (route === "queue" || route === "interrupt") {
        if (attached.length) setPendingImages([]);
        if (files.length) setPendingFiles([]);
        void queueWords(trimmed, { chat: here, request: elsewhere ? undefined : requestIdRef.current }, undefined, {
          interrupt: route === "interrupt", images: imageIds, previews: attached, files,
        });
      }
      else void steerReply(trimmed);
      return;
    }

    if (isSlashCommand) {
      if (overrideText === undefined) setInputValue("");
      await runSlashCommand(trimmed);
      return;
    }

    const sendSeq = ++sendSeqRef.current;
    const reqId = attach ? attach.request || attach.chat : crypto.randomUUID().replaceAll("-", "");
    requestIdRef.current = reqId;
    const driver: Driver = {
      chat: attach?.chat ?? activeChatIdRef.current,
      words: attach?.words ?? withFiles(trimmed, files),
      sent: messageSentAt(attach),
      attached: Boolean(attach),
      superseded: false,
      abort: new AbortController(),
    };
    driverRef.current = driver;
    let startedAtMs = attach ? attach.startedAt * 1000 : Date.now();
    setBusy(true);
    setErrorText("");
    setStatusText(attach ? `Following ${assistantName}’s work…` : `Waiting for ${assistantName}…`);
    // Words said hands-free, or sent by the page itself, leave what is being written alone.
    if (!attach && overrideText === undefined) {
      setInputValue("");
      setPendingImages([]);
      setPendingFiles([]);
    }
    if (attach) setRunInfo({ chat: attach.chat, title: attach.title, started_at: attach.startedAt });
    else if (activeChatIdRef.current) {
      setRunInfo({ chat: activeChatIdRef.current, title: activeChatTitle, started_at: startedAtMs / 1000 });
    }

    // Consecutive queued turns can share a chat ID before their request IDs arrive.
    const rowId = attach && !attach.request ? crypto.randomUUID() : reqId;
    const userMsgId = `u-${rowId}`;
    const asstMsgId = `a-${rowId}`;
    const showsRequest = !attach || Boolean(attach.words);
    liveUserMsgRef.current = showsRequest ? userMsgId : null;
    liveSteersRef.current = pendingSteers([], readQueue({ items: attach?.steers }).items);
    const sentUrls = attached.map((i) => i.url);
    for (const u of sentUrls) {
      if (u.startsWith("blob:")) sentBlobUrlsRef.current.add(u);
    }
    const priorChat = attach?.chat ?? activeChatIdRef.current;
    const viewToken = chatViewTokenRef.current;
    const sessionEpoch = sessionEpochRef.current;
    const subject = activeSubjectRef.current;
    const priorAssistantCount = messagesRef.current.filter((m) => m.role === "assistant").length;
    const sameSession = () =>
      !driver.superseded && sessionEpoch === sessionEpochRef.current && subject === activeSubjectRef.current;
    const isSameView = () => sameSession() && chatViewTokenRef.current === viewToken;

    const initialSteers = liveSteersRef.current;
    setMessages((prev) => [
      ...prev,
      ...(showsRequest
        ? [{ id: userMsgId, role: "user" as const, content: driver.words, woken: attach?.woken, thumbs: sentUrls, sent: driver.sent, steers: initialSteers }]
        : []),
      { id: asstMsgId, role: "assistant", content: "", streaming: true },
    ]);

    let busyChat: string | undefined;
    let run = initialRun();
    let shownLive = "";
    const syncLive = () => {
      const key = `${run.queuedPlace}|${run.modelBusySince}|${startedAtMs}|${run.compacting}|${run.starting}`;
      if (key === shownLive || !isSameView()) return;
      shownLive = key;
      setLiveRun({
        startedAt: startedAtMs, queuedPlace: run.queuedPlace, modelBusySince: run.modelBusySince, compacting: run.compacting, starting: run.starting,
      });
    };
    // The meter moves with the figure the run reports, and while a call writes, at most once a second.
    const showMeter = () => {
      const meter = meterNow(run);
      if (!meter || !isSameView()) return;
      setContextState((prev) => ({ ...meter, turns: run.turns ?? prev?.turns ?? 0 }));
    };
    const moveMeter = createThrottle(showMeter, 1000);
    syncLive();

    let startedChat = priorChat;
    let followedRequest = attach ? attach.request || undefined : reqId;
    let reached = Boolean(attach); // the server has the message: what fails now is its reply
    let recovered = false;
    let firstTurnPersisted = false;
    let sawOperations = false;
    let startedTitle = activeChatTitle;
    let outcome = "";
    let end = "" as RunEnd;
    let stoppedSaved = false;
    let compactRun = false;
    let streamBuf = "";
    let shownLen = 0;
    let rafId = 0;
    let caughtUp: (() => void) | undefined;
    let completion: Promise<void> | undefined;
    let doneTurn: number | undefined;
    let doneRequest: string | undefined;
    let doneText = "";
    let imagesTaken = false;
    let filesTaken = false;
    let streamedAudioChunks = 0;
    const pieces = new SpeechPieces();
    const smoothWords = prefs.responseMode === "streamed" && !effectiveReduceMotion;
    // What was said while the page listens is answered aloud, also with Speak replies off.
    driver.aloud = askedAloudRef.current.delete(driver.words) || (!attach && listeningRef.current && Boolean(draft.clip));
    const wantStreamSpeak = Boolean(profile?.speech && (speakReplies || driver.aloud));
    let streamPlayer: StreamAudioPlayer | null = null;
    const openPlayer = (before: StreamAudioPlayer | null) => {
      if (!before) stopAudio();
      audioReqIdRef.current += 1;
      const player: StreamAudioPlayer = new StreamAudioPlayer((playing) => {
        const turn = doneTurn ?? priorAssistantCount;
        if (playing) {
          setPlayingTurn(turn);
        } else {
          setPlayingTurn((current) => (current === turn ? null : current));
          if (streamAudioRef.current === player) streamAudioRef.current = null;
        }
      }, before);
      streamAudioRef.current = player;
      player.prime();
      return player;
    };
    if (wantStreamSpeak) {
      // A queued message's reply is heard after the reply before it; any other send cuts that off.
      const heard = streamAudioRef.current;
      streamPlayer = openPlayer(followUp && heard && !heard.isStopped ? heard : null);
    }

    const stopPacer = () => {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
    };

    const scheduleReveal = () => {
      if (!isSameView()) return;
      if (!smoothWords) {
        shownLen = streamBuf.length;
        const snap = streamBuf;
        setMessages((prev) =>
          prev.map((m) => (m.id === asstMsgId ? { ...m, content: snap } : m)),
        );
        return;
      }
      if (rafId) return;
      const step = () => {
        rafId = 0;
        if (!isSameView()) return;
        const remaining = streamBuf.length - shownLen;
        if (remaining <= 0) return;
        // Advance at least 1 word boundary per frame, accelerating gently when the buffer is ahead
        const minStep = remaining > 160 ? Math.ceil(remaining / 5) : remaining > 40 ? 12 : 4;
        let next = Math.min(streamBuf.length, shownLen + minStep);
        const nextSpace = streamBuf.indexOf(" ", next);
        if (nextSpace !== -1 && nextSpace - next <= 10) {
          next = nextSpace + 1;
        }
        shownLen = next;
        const snap = streamBuf.slice(0, shownLen);
        setMessages((prev) =>
          prev.map((m) => (m.id === asstMsgId ? { ...m, content: snap } : m)),
        );
        if (shownLen < streamBuf.length) {
          rafId = window.requestAnimationFrame(step);
        } else {
          caughtUp?.();
        }
      };
      rafId = window.requestAnimationFrame(step);
    };

    const catchUpToFinal = async (finalText: string) => {
      // A proxy or a fast model can deliver previews and done in the same chunk.
      // Don't cancel the word pacer before it has shown anything in that case.
      if (!smoothWords || !isSameView() || document.hidden ||
          shownLen >= finalText.length || !finalText.startsWith(streamBuf.slice(0, shownLen))) {
        stopPacer();
        return;
      }
      streamBuf = finalText;
      await new Promise<void>((resolve) => {
        const timer = window.setTimeout(resolve, 360);
        caughtUp = () => {
          window.clearTimeout(timer);
          resolve();
        };
        scheduleReveal();
      });
      caughtUp = undefined;
      stopPacer();
    };

    // The reply is over at "done"; what is left of its stream is speech, which plays on behind it.
    let replyOver = () => {};
    const replyDone = new Promise<void>((resolve) => {
      replyOver = resolve;
    });
    const endSpeech = () => {
      streamPlayer?.markStreamDone();
      // Nothing was spoken as it streamed, or a part was missed: play the kept reply, unless another message followed.
      const incomplete = streamedAudioChunks === 0 || (pieces.missed && !streamPlayer?.isStopped);
      if (
        isSameView() &&
        (speakReplies || driver.aloud) &&
        doneTurn !== undefined &&
        incomplete &&
        sendSeqRef.current === sendSeq &&
        !waitsForRun(openQueue())
      ) {
        void togglePlayTurn(doneTurn, { request: doneRequest, reply: doneText });
      }
    };

    try {
      const sentClip = draft.clip;
      draft.clip = undefined;
      const opus = wantStreamSpeak && (await playsOpus());
      const res = attach
        ? null
        : await api("/api/send", {
            chat: priorChat ?? null,
            message: trimmed,
            request: reqId,
            announce: true,
            clip: sentClip,
            effort,
            timezone: timeZone(),
            ...(wantStreamSpeak ? { speak: true, ...(opus ? { audio: "opus" } : {}) } : {}),
            ...(imageIds.length ? { images: imageIds } : {}),
            ...(files.length ? { files: files.map(({ id }) => id) } : {}),
          }, driver.abort.signal);
      reached = true;

      const handleEvent = (event: StreamEvent) => {
        if (!sameSession()) return;
        if (event.recovered) recovered = true;
        run = reduceRun(run, event, Date.now());
        if (event.type === "started" && event.kind === "compact") {
          run = { ...run, compacting: compaction.running };
          compactRun = true;
          liveUserMsgRef.current = null;
          if (isSameView()) setMessages((prev) => prev.filter((m) => m.id !== userMsgId && m.id !== asstMsgId));
        }
        if (event.type === "run" && typeof event.started_at === "number") {
          if (event.chat) {
            startedChat = event.chat;
            // A reload during a new chat's first reply comes back to it.
            if (!priorChat && isSameView()) replaceChatId(event.chat);
          }
          if (event.title) startedTitle = event.title;
          // Only the server knows under which names it kept the files.
          filesTaken = files.length > 0;
          if (showsRequest && event.message && event.message !== driver.words) {
            const content = driver.words = event.message;
            if (isSameView()) setMessages((prev) => prev.map((m) => (m.id === userMsgId ? { ...m, content } : m)));
          }
          startedAtMs = event.started_at * 1000;
          if (event.request) requestIdRef.current = followedRequest = event.request;
          // The page made up an id for a run it joined unnamed: the reply takes its real name, which a reload gives it too.
          if (event.request && event.request !== reqId && isSameView()) {
            const { request } = event;
            setMessages((prev) => prev.map((m) => (m.id === asstMsgId ? { ...m, request } : m)));
          }
          if (event.woken && isSameView()) {
            const words = event.message ?? "";
            setMessages((prev) => prev.map((m) => (m.id === userMsgId ? { ...m, woken: true, content: words } : m)));
          }
          if (event.chat) setRunInfo({ chat: event.chat, title: event.title ?? "", started_at: event.started_at });
        }
        syncLive();
        if (event.type === "context" || event.type === "compacted") {
          moveMeter();
          moveMeter.flush();
        } else if (event.type === "step" && event.kind === "progress") {
          moveMeter();
        }
        if (event.type === "queue") {
          applyQueue(startedChat ?? driver.chat, queueFromEvent(event));
        } else if (event.type === "queued") {
          setStatusText(waitingLine(run.queuedPlace ?? 1));
        } else if (event.type === "compacted" && !compactRun && event.compacted !== false && typeof event.before === "number" && typeof event.after === "number") {
          const note = compactionNote(event.before, event.after, event);
          if (isSameView()) {
            setMessages((prev) => prev.map((m) => m.id === asstMsgId ? { ...m, steps: addNote(m.steps ?? [], note) } : m));
          }
        } else if (event.type === "resumed") {
          if (isSameView()) {
            setMessages((prev) => prev.map((m) => m.id === asstMsgId ? { ...m, steps: addNote((m.steps ?? []).map(step => step.status === "running" ? { ...step, status: "unconfirmed" as const } : step), resumedNote()) } : m));
          }
        } else if (event.type === "todos") {
          const todos = run.todos;
          if (isSameView()) setMessages((prev) => prev.map((m) => m.id === asstMsgId ? { ...m, todos } : m));
        } else if (event.type === "steers") {
          liveSteersRef.current = pendingSteers(liveSteersRef.current, queueFromEvent(event).items);
          if (isSameView()) showSteers(liveSteersRef.current);
        } else if (event.type === "steered" && typeof event.count === "number") {
          liveSteersRef.current = markSteersTaken(liveSteersRef.current, event.count);
          if (isSameView()) showSteers(liveSteersRef.current);
          // Words said over this reply's speech stopped it: the answer to them is spoken again.
          if (driver.saidMore && streamPlayer?.isStopped && isSameView() && sendSeqRef.current === sendSeq) {
            streamPlayer = openPlayer(null);
            streamedAudioChunks = 0;
            pieces.restart();
          }
          driver.saidMore = false;
        } else if (event.type === "waiting") {
          setStatusText("Waiting for the model to start…");
        } else if (event.type === "started" && event.id) {
          imagesTaken = true;
          startedChat = event.id;
          driver.chat = event.id;
          startedTitle = event.title || startedTitle || "New chat";
          setLiveChatId(event.id);
          setRunInfo({ chat: event.id, title: startedTitle, started_at: startedAtMs / 1000 });
          if (isSameView()) {
            if (!activeChatIdRef.current) drafts.adopt(event.id);
            setActiveChatId(event.id);
            activeChatIdRef.current = event.id;
            setLoadedChatTitle(startedTitle);
          }
          const id = event.id;
          const title = startedTitle;
          setChats((prev) => [
            prev.find((chat) => chat.id === id) ??
              (priorChat ? { id, title } : { id, title, unsaved: true }),
            ...prev.filter((chat) => chat.id !== id),
          ].slice(0, 100));
        } else if (event.type === "step" && (event.label || event.kind === "tool_done" || event.kind === "tool_detail" || event.kind === "thought")) {
          if (event.kind === "tool") {
            sawOperations = true;
            if (event.outcome !== "blocked") setStatusText(`${event.label}…`);
          }
          if (isSameView() && event.kind !== "progress" && event.kind !== "status") {
            setMessages((prev) =>
              prev.map((m) => m.id === asstMsgId ? { ...m, steps: applyOperationEvent(m.steps ?? [], event) } : m),
            );
          }
        } else if (event.type === "audio" && typeof event.data === "string") {
          const follows = pieces.take(event.seq ?? 0);
          if (follows && streamPlayer && !streamPlayer.isStopped) {
            streamedAudioChunks += 1;
            streamPlayer.enqueueBase64(event.data);
          }
        } else if (acceptedText(event)) {
          setStatusText(`${assistantName} is replying…`);
          streamBuf += acceptedText(event);
          scheduleReveal();
        } else if (event.type === "done" && (compactRun || event.kind === "compact")) {
          compactRun = true;
          const success = event.compacted === true;
          outcome = success ? "Earlier turns summarized." : event.reason || "No changes to the conversation.";
          end = "done";
          if (startedChat) chatCacheRef.current.delete(startedChat);
          if (isSameView()) {
            setMessages((prev) => prev.filter((m) => m.id !== userMsgId && m.id !== asstMsgId));
            showNotice(outcome);
            if (event.context?.window) setContextState(event.context);
          }
          replyOver();
        } else if (event.type === "done" && typeof event.text === "string") {
          const finalText = event.text;
          doneText = finalText;
          const resolvedTurn = priorAssistantCount;
          doneTurn = resolvedTurn;
          doneRequest = event.request ?? followedRequest;
          if (streamPlayer?.isPlaying) setPlayingTurn(resolvedTurn);
          setLastTimings(event.timings || null);
          if (startedChat && sameSession()) {
            const id = startedChat;
            firstTurnPersisted = true;
            setChats((prev) => settleChatRow(prev, id, true, recovered ? startedTitle || "New chat" : undefined));
            // An effort chosen while the reply ran is this chat's now, saved or not before it.
            if (isSameView() && effortRef.current !== effort) keepEffort(id, effortRef.current);
            // Invalidate or refresh cache for this chat so returning never flashes stale turns
            chatCacheRef.current.delete(id);
            if (event.title_pending === true) void pollChatTitle(id);
          }
          completion = catchUpToFinal(finalText).then(() => {
            if (isSameView()) {
              if (startedChat) {
                replaceChatId(startedChat);
              }
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === asstMsgId
                    ? {
                        ...m,
                        content: finalText,
                        streaming: false,
                        steps: m.steps && settleOperations(m.steps),
                        turn: resolvedTurn,
                        request: event.request ?? followedRequest,
                        sent: messageTime(event.sent),
                        timings: event.timings,
                        site: event.site,
                        replyImages: Array.isArray(event.reply_images) ? event.reply_images : undefined,
                      }
                    : m,
                ),
              );
              moveMeter.cancel();
              if (event.context?.window) {
                setContextState({ ...event.context, estimated: event.context.estimated === true });
              }
            }
          });
          outcome = "Reply ready.";
          end = "done";
          replyOver();
        } else if (event.type === "stopped") {
          stopPacer();
          streamPlayer?.stop(false);
          outcome = "Reply stopped.";
          end = "stopped";
          stoppedSaved = event.saved === true;
          streamBuf = stoppedText(streamBuf, event);
          // A stopped turn the server saved is part of the chat now, as a finished one would be.
          if (stoppedSaved && startedChat && sameSession()) {
            const id = startedChat;
            firstTurnPersisted = true;
            setChats((prev) => settleChatRow(prev, id, true, recovered ? startedTitle || "New chat" : undefined));
            chatCacheRef.current.delete(id);
            if (!priorChat) void pollChatTitle(id);
            // As after `done`: a reload opens the chat the stopped turn was saved in.
            if (isSameView()) replaceChatId(id);
          }
        } else if (event.type === "error") {
          end = "error";
          stopPacer();
          streamPlayer?.stop(false);
          if (event.reattach) imagesTaken = true;
          if (event.busy_chat) throw new BusyChatError(event.error || "Jarvis is working in another chat.", event.busy_chat);
          throw new Error(runFailure(event));
        }
      };

      const stream = streamRun(res, {
        request: followedRequest,
        follow: (after) => {
          const chat = startedChat;
          if (!chat) throw new Error("The connection ended before Jarvis finished. Try again.");
          return api("/api/run/follow", { chat, after, request: followedRequest }, driver.abort.signal);
        },
        onEvent: handleEvent,
        onLink: (link) => {
          if (link === "lost") pieces.lost();
          setStatusText(link === "lost" ? "Reconnecting to Jarvis…" : `${assistantName} is working…`);
        },
        onReader: (cut) => {
          driver.cut = cut;
        },
      });

      await Promise.race([stream, replyDone]);
      if (outcome === "Reply ready.") void stream.then(endSpeech, endSpeech);
      else streamPlayer?.markStreamDone();
      await completion;
      if (!outcome) throw new Error("The connection ended before Jarvis finished. Try again.");
    } catch (err) {
      stopPacer();
      streamPlayer?.stop(false);
      if (err instanceof BusyChatError) {
        busyChat = err.chat;
      } else if (attach?.queued && err instanceof Error && NO_RUN.test(err.message)) {
        // The server did not start the chat's next message (a restart, or something else got in first):
        // the chat as saved says what is left, so there is nothing to report.
        end = "";
      } else if (sameSession() && !(err instanceof SessionEndedError)) {
        const errMsg = failureText(err, "Could not send the message.", reached ? CONNECTION_LOST : undefined);
        setErrorText(errMsg);
        notifyBackground(`${assistantName} couldn’t finish`, errMsg, "failed");
      }
    } finally {
      stopPacer();
      moveMeter.cancel();
      // Another reader took the run over: it owns the page's state from here.
      if (driver.superseded) return;
      driverRef.current = null;
      requestIdRef.current = null;
      setBusy(false);
      setLiveChatId(undefined);
      setLiveRun(null);
      setStatusText(outcome);
      if (busyChat) {
        setRunInfo({ chat: busyChat, title: "", started_at: Date.now() / 1000 });
        void refreshRunRef.current();
      } else if (runInfoRef.current?.chat === (startedChat ?? driver.chat)) {
        setRunInfo(null);
        if (startedChat) chatCacheRef.current.delete(startedChat);
      }
      if (outcome === "Reply stopped." && sameSession()) notifyBackground(`${assistantName} stopped`, "", "stopped");

      let restoredByStop = false;
      // Words the request never read are not part of it: the server puts them first in the chat's queue.
      const { taken: takenSteers, left: unreadSteers } = settleSteers(liveSteersRef.current);
      if (isSameView()) showSteers(takenSteers);
      liveSteersRef.current = [];
      liveUserMsgRef.current = null;
      const endedChat = startedChat ?? driver.chat;
      const waiting = queueRef.current.chat === endedChat ? queueRef.current.view : EMPTY_QUEUE;
      const followsOn = sameSession() && followNext({ end, queue: waiting, unreadSteers: unreadSteers.length });

      if (compactRun) {
        if (isSameView() && end === "stopped") showNotice("Compaction stopped.");
      } else if (outcome === "Reply ready.") {
        if (sameSession() && !followsOn) {
          notifyBackground(`${assistantName} replied`, doneText || streamBuf || "Reply ready.");
        }
      } else {
        const ending = endingOf({ stopped: end === "stopped", saved: stoppedSaved, acted: sawOperations });
        if (ending === "keep-saved" || ending === "keep") {
          // Keep the activity even when the turn ends before producing reply text.
          if (isSameView()) {
            const kept = ending === "keep-saved";
            setMessages((prev) =>
              prev.map((m) =>
                m.id === asstMsgId
                  ? {
                      ...m,
                      content: kept ? streamBuf : streamBuf || "Reply couldn’t finish.",
                      streaming: false,
                      steps: m.steps && settleOperations(m.steps, kept),
                      ...(kept ? { stopped: true, turn: priorAssistantCount, request: followedRequest } : {}),
                    }
                  : m,
              ),
            );
          }
        } else if (isSameView()) {
          setMessages((prev) => prev.filter((m) => m.id !== userMsgId && m.id !== asstMsgId));
          if (attach) {
            // A run that is gone by the time it is followed: the chat as saved is what there is to show.
            // Reloading saved history during a handoff would overwrite the next live turn.
            if (!followsOn) void openChat(attach.chat, false, end === "error");
            // The reply failed before it made anything to keep: its words are not lost. A message the
            // queue started is first in the paused queue again instead, also when a reload follows it.
            if (attach.words && end === "error" && !attach.queued) {
              const { chat, words } = attach;
              void api(`/api/chat?paged=1&chat=${encodeURIComponent(chat)}`)
                .then(async (res) => readQueue(((await res.json()) as ChatDetail).queue))
                .catch(() => EMPTY_QUEUE)
                .then((queue) => {
                  if (sameSession() && restoresAfterFailedFollow(words, queue)) restoreWords(draft, words);
                });
            }
          } else if (busyChat && !attached.length) {
            // Jarvis works in another chat: the message waits in the server's queue and sends when that run ends.
            void queueWords(trimmed, { chat: priorChat }, undefined, { files });
          } else {
            const words = filesTaken ? driver.words : trimmed;
            if (!filesTaken && files.length) setPendingFiles([...files, ...draft.files], draft);
            // The request is gone, and with it the steers it took: all of the words go back to the box.
            if (!draft.text && !followsOn) {
              restoreWords(draft, [words, ...takenSteers.map((note) => note.text)].join("\n\n"));
              restoredByStop = end === "stopped";
            } else if (words) {
              addSystemNote(end === "stopped" ? "Stopped request" : "Unsent request", words);
            }
          }
          if (attached.length && !imagesTaken) {
            for (const i of attached) sentBlobUrlsRef.current.delete(i.url);
            setPendingImages([...attached, ...draft.images]);
          }
        }
      }

      // A new chat whose first reply made nothing to keep goes, unless messages wait in its queue.
      if (startedChat && !priorChat && !firstTurnPersisted && sameSession() && !waiting.items.length && !unreadSteers.length) {
        const id = startedChat;
        // A stopped partial reply remains visible, but has no saved chat to reopen or rename.
        setChats((prev) => settleChatRow(prev, id, false));
        if (isSameView()) {
          drafts.release(id);
          dropChatId(id);
          switchDraft();
          setActiveChatId(undefined);
          activeChatIdRef.current = undefined;
          setLoadedChatTitle("");
        }
      }

      // A stop says what it did: that its words are back in the box, and what starts next.
      if (end === "stopped" && sameSession()) {
        if (followsOn) {
          showNotice(stoppedNotice({ restored: restoredByStop, next: "same" }));
        } else {
          // Words of an earlier stop ("Sending your next message") are not true of this one: it replaces them.
          const words = stoppedNotice({ restored: restoredByStop, next: "none" });
          if (stopTakesLine(noticeRef.current?.text, words)) showNotice(words);
          void announceHandoff(endedChat ?? "", restoredByStop);
        }
      }

      if (recovered && !followsOn && endedChat && isSameView()) {
        await openChat(endedChat, false);
      } else if (endedChat && sameSession()) {
        if (followsOn) {
          // The server starts the chat's next message by itself: read that run as one that waited for this reply.
          const next = waiting.items[0]?.kind === "compact" ? "" : waiting.items[0]?.text ?? unreadSteers[0] ?? "";
          if (waiting.items.length && !waiting.held) applyQueue(endedChat, { items: waiting.items.slice(1), held: false });
          followQueuedRun(endedChat, "", next);
        } else if (end === "error") {
          applyQueue(endedChat, heldAfterError(waiting));
          void syncQueue(endedChat);
        } else if (!end) {
          void syncQueue(endedChat);
        }
      }
    }
  }, [
    inputValue,
    chatLoading,
    chatFailure,
    pendingImages,
    pendingFiles,
    runSlashCommand,
    addSystemNote,
    assistantName,
    activeChatTitle,
    api,
    pollChatTitle,
    prefs.responseMode,
    prefs.busySendMode,
    effectiveReduceMotion,
    speakReplies,
    togglePlayTurn,
    steerReply,
    showSteers,
    queueWords,
    restoreWords,
    applyQueue,
    openQueue,
    syncQueue,
    followQueuedRun,
    effort,
    keepEffort,
    openChat,
    setRunInfo,
    showNotice,
    announceHandoff,
  ]);

  submitOverrideRef.current = handleSubmit;

  // Upload only the draft selected by Send. A later run must not inherit an interruption.
  const cancelImageSend = React.useCallback(() => {
    imageSend?.request.cancel();
    setImageSend(null);
  }, [imageSend]);
  const imageRequest = imageSend?.request;
  React.useLayoutEffect(() => () => imageRequest?.cancel(), [imageRequest]);
  React.useEffect(() => {
    if (!imageSend) return;
    const { request, epoch, ids, uploading } = imageSend;
    const current = () => epoch === sessionEpochRef.current && request.matches(activeDraft.current);
    if (!current() || gateState || activeView !== "chat" || !profile?.vision || dictating) {
      cancelImageSend();
      return;
    }
    if (chatLoading || chatFailure || manualCompact || uploading) return;
    if (ids) {
      setImageSend(null);
      const mode = imageSend.interruptRequest === requestIdRef.current ? imageSend.action : "queue";
      void handleSubmit(undefined, mode, false, undefined, ids);
      return;
    }
    setImageSend({ ...imageSend, uploading: true });
    void request.upload(uploadImage).then(uploaded => {
      if (uploaded && current()) setImageSend({ ...imageSend, uploading: false, ids: uploaded });
    }).catch(err => {
      if (!current()) return;
      setImageSend(null);
      if (!(err instanceof SessionEndedError)) setErrorText(failureText(err, "Could not upload image."));
    });
  }, [imageSend, inputValue, pendingImages, activeChatId, gateState, activeView, profile?.vision,
    dictating, chatLoading, chatFailure, manualCompact, handleSubmit, uploadImage, cancelImageSend]);

  /** Send what the box holds; while it is being dictated, once the last words are in it. */
  const submitComposer = (action?: ComposerSendMode) => {
    if (dictationRef.current && dictationDraft.current === activeDraft.current) dictationRef.current.send({ action });
    else void handleSubmit(undefined, action);
  };
  React.useEffect(() => {
    if (!dictatedSend) return;
    setDictatedSend(null);
    if (dictatedSend.draft === activeDraft.current) void handleSubmit(undefined, dictatedSend.action);
  }, [dictatedSend, handleSubmit]);

  /** Send what was said after the wake word. The draft and its pictures stay in the box. */
  const submitAsked = React.useCallback((heard: Heard) => {
    setErrorText("");
    // The open chat did not load and takes no message: the words wait in the box.
    if (chatFailureRef.current) return restoreWords(activeDraft.current, heard.text);
    const waits = requestIdRef.current || (runInfoRef.current && runInfoRef.current.chat !== activeChatIdRef.current);
    activeDraft.current.clip = waits ? undefined : heard.clip; // a recording goes with the request it starts
    askedAloudRef.current.add(heard.text);
    askedRef.current = true;
    if (driverRef.current) driverRef.current.saidMore = true;
    void submitOverrideRef.current?.(heard.text);
  }, [restoreWords]);
  const handsFree = useHandsFree({
    on: prefs.handsFree && !gateState && Boolean(profile?.hands_free),
    held: recording || dictating === "finishing",
    onWoken: () => {
      setErrorText("");
      changeView("chat");
    },
    onAsked: submitAsked,
    onLost: (why) => setErrorText(why ?? "Jarvis couldn’t hear your request: the connection failed. Say it again."),
  });
  const listening = ["loading", "listening", "held", "hearing"].includes(handsFree.view.kind);
  listeningRef.current = listening;
  React.useEffect(() => {
    if (listening && audioRef.current) playThroughPage(audioRef.current);
  }, [listening]);
  // While the person talks to the page, Jarvis is silent: the microphone would hear it speak.
  const talking = dictating !== null || handsFree.view.kind === "hearing";
  React.useEffect(() => {
    if (!talking) return;
    askedRef.current = false;
    const giveBack = takeFloor();
    if (audioRef.current) stopAudio();
    else streamAudioRef.current?.hush();
    return () => giveBack(askedRef.current);
  }, [talking, stopAudio]);
  const toggleHandsFree = () => {
    setErrorText("");
    updatePrefs({ ...prefs, handsFree: !prefs.handsFree });
  };
  const handsFreeError = handsFree.view.kind === "failed" ? handsFree.view.error : "";
  React.useEffect(() => {
    if (!handsFreeError) return;
    setErrorText(handsFreeError);
    updatePrefs({ ...prefs, handsFree: false });
  }, [handsFreeError]);
  const voice: Voice = recording ? { kind: "dictating", seconds: recordedS } : dictating === "finishing" ? { kind: "finishing" } : handsFree.view;

  /* --- A run that goes on while the page looks away ---------------------------------- */

  /** Ask the server which chat of the profile has a run going, and what is left to show of it. */
  const refreshRun = React.useCallback(async () => {
    const request = ++statusRequest.current;
    try {
      const askedPrefs = prefsVersionRef.current;
      const next = (await (await api("/api/me?init=1")).json()) as Profile;
      if (next.subject !== activeSubjectRef.current) {
        if (request === statusRequest.current) void connectRef.current();
        return;
      }
      if (request === statusRequest.current) adoptPrefs(next, askedPrefs);
      if (request === statusRequest.current && next.status) applyServiceStatus(next.status, next);
      // This page reads its own run as it goes.
      if (driverRef.current) return;
      const before = runInfoRef.current;
      setRunInfo(next.run ?? null);
      if (before && !next.run) chatCacheRef.current.delete(before.chat);
      if (Array.isArray(next.chats) && (before?.chat !== next.run?.chat || !next.run)) {
        const fresh = chatRows(next.chats);
        setChats((prev) => mergeChatList(prev, fresh));
      }
      // A run begun elsewhere in the chat that is open: load it and follow it.
      if (next.run && next.run.chat === activeChatIdRef.current && !chatFailureRef.current) void openChat(next.run.chat, false, false, true);
    } catch {
      if (request === statusRequest.current) applyServiceStatus(null);
    }
  }, [adoptPrefs, api, applyServiceStatus, openChat, setRunInfo]);
  refreshRunRef.current = refreshRun;

  /**
   * Follow a run the chat says is going on: after a reload, or on coming back to the chat while this
   * page was reading it from afar. The page reads it from its start, so the log, the todo list and
   * the meter are as they would have been had it watched all along.
   */
  const attachRun = React.useCallback(async (chat: ChatDetail) => {
    const running = chat.running;
    if (!running || activeChatIdRef.current !== chat.id) return;
    let words = running.message;
    let sent: number | undefined;
    let request = running.request;
    const own = driverRef.current;
    if (own) {
      if (own.chat !== chat.id) return;
      // The reply this page was reading cannot show the chat it left: read the run afresh.
      words = own.words || words;
      sent = own.sent;
      if (!own.attached) request = requestIdRef.current ?? request;
      own.superseded = true;
      own.abort.abort();
      liveSteersRef.current = [];
      liveUserMsgRef.current = null;
      requestIdRef.current = null;
      driverRef.current = null;
    }
    await submitOverrideRef.current?.(undefined, undefined, false, {
      chat: chat.id, title: chat.title, startedAt: running.started_at, words, sent, request, steers: chat.steers,
      woken: running.woken,
    });
  }, []);
  attachRunRef.current = attachRun;

  // While a run goes on that this page does not read, ask now and then whether it is over.
  React.useEffect(() => {
    if (!runInfo || busy) return;
    const id = window.setInterval(() => {
      if (!document.hidden) void refreshRun();
    }, 8000);
    return () => window.clearInterval(id);
  }, [runInfo, busy, refreshRun]);

  const tasks = useTasks({
    api, chat: activeChatId, busy,
    onRun: (chat) => { if (!driverRef.current && !followScheduledRef.current) void syncQueue(chat); },
  });

  // Messages wait in the server's queue and go out as soon as nothing runs: ask now and then whether that
  // began (another tab or the server's own start), so the run is read from its start.
  const waitsToRun = !busy && !runInfo && waitsForRun(queueState.view) && queueState.chat === activeChatId;
  React.useEffect(() => {
    if (!waitsToRun || !activeChatId) return;
    const chat = activeChatId;
    const id = window.setInterval(() => {
      if (!document.hidden && !driverRef.current) void syncQueue(chat);
    }, 2000);
    return () => window.clearInterval(id);
  }, [waitsToRun, activeChatId, syncQueue]);

  const stopOtherRun = React.useCallback(async () => {
    if (driverRef.current) {
      await handleStop();
      return;
    }
    const run = runInfoRef.current;
    if (!run) return;
    // The run's own page says what starts next; this one says it too, as for a stop of its own.
    if (await stopRun({ chat: run.chat }, false)) void announceHandoff(run.chat, false);
  }, [announceHandoff, handleStop, stopRun]);

  /** A chat made only to hold a queue is dropped once the queue is empty and nothing runs in it. */
  const dropEmptyChat = React.useCallback((chat: string) => {
    if (driverRef.current || runInfoRef.current?.chat === chat || activeChatIdRef.current !== chat) return;
    if (messagesRef.current.length || !chats.find((item) => item.id === chat)?.unsaved) return;
    setChats((prev) => settleChatRow(prev, chat, false));
    drafts.release(chat);
    dropChatId(chat);
    switchDraft();
    setActiveChatId(undefined);
    activeChatIdRef.current = undefined;
    showQueue(undefined, EMPTY_QUEUE);
  }, [chats, showQueue]);

  /** Take a waiting message out of the server's queue; the notice line offers to put it back. */
  const removeQueued = React.useCallback(async (id: string) => {
    const chat = activeChatIdRef.current;
    const epoch = sessionEpochRef.current;
    const driver = driverRef.current;
    if (!chat) return;
    const at = openQueue().items.findIndex((item) => item.id === id);
    const compact = openQueue().items[at]?.kind === "compact";
    try {
      const res = (await (await api("/api/queue/remove", { chat, id })).json()) as { item?: { text?: unknown; images?: string[] }; queue?: unknown; steers?: unknown };
      const view = readQueue(res.queue);
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return;
      applySteers(driver, res.steers);
      applyQueue(chat, view);
      if (at < 0) {
        showNotice("Removed.");
        return;
      }
      if (!view.items.length) dropEmptyChat(chat);
      const text = typeof res.item?.text === "string" ? res.item.text : "";
      const images = res.item?.images;
      if (!text && !images?.length) return;
      showNotice(removedNotice(plainWords(text) || "[Image]"), () => {
        if (epoch !== sessionEpochRef.current) return;
        showNotice("");
        void queueWords(text, { chat }, Math.max(at, 0), { compact, images }).then(() => inputRef.current?.focus());
      });
    } catch (err) {
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return;
      if (err instanceof SessionEndedError) return;
      // Another page sent or removed it first: the queue as it is now says what is left.
      if (!(err instanceof NotFoundError)) setErrorText(failureText(err, "Could not change the queue.", unreachableWords("Your waiting messages are unchanged.")));
      void syncQueue(chat);
    }
  }, [api, applyQueue, applySteers, dropEmptyChat, openQueue, queueWords, showNotice, syncQueue]);

  /** Save a waiting message's new words where it is: its place in the queue does not change. */
  const saveQueued = React.useCallback(async (id: string, text: string): Promise<boolean> => {
    const chat = activeChatIdRef.current;
    const epoch = sessionEpochRef.current;
    const driver = driverRef.current;
    if (!chat) return false;
    try {
      const res = (await (await api("/api/queue/edit", { chat, id, message: text })).json()) as { queue?: unknown; steers?: unknown };
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return false;
      applySteers(driver, res.steers);
      applyQueue(chat, readQueue(res.queue));
      return true;
    } catch (err) {
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return false;
      if (err instanceof SessionEndedError) return false;
      // Sent or removed meanwhile: the queue as it is now says what is left.
      if (err instanceof NotFoundError) void syncQueue(chat);
      else setErrorText(failureText(err, "Could not change the queue.", unreachableWords("Your waiting messages are unchanged.")));
      return false;
    }
  }, [api, applyQueue, applySteers, syncQueue]);

  /** Prioritize just this item. Older servers may accept a steer instead. */
  const sendQueued = React.useCallback(async (id: string) => {
    const chat = activeChatIdRef.current;
    const epoch = sessionEpochRef.current;
    const driver = driverRef.current;
    const item = openQueue().items.find((other) => other.id === id)
      ?? liveSteersRef.current.find(note => !note.taken && note.id === id);
    if (!chat || !item) return;
    try {
      const res = (await (await api("/api/queue/send", { chat, id })).json()) as { steers?: unknown };
      const answer = sendNowAnswer(res);
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return;
      applySteers(driver, res?.steers);
      applyQueue(chat, answer.queue);
      if (answer.kind === "steered" && liveUserMsgRef.current) {
        liveSteersRef.current = [...liveSteersRef.current, { text: item.text, taken: false }];
        showSteers(liveSteersRef.current);
      } else if (answer.kind === "run") {
        followQueuedRun(answer.run.chat, answer.run.request, "kind" in item && item.kind === "compact" ? "" : item.text);
      } else if (answer.kind === "interrupted") {
        showNotice("Stopping the current reply. Your selection is next.");
      } else if (answer.kind === "waits") {
        // The reply had begun its answer, which can take no more: the words went back first in the queue.
        showNotice(STEER_QUEUED);
      }
    } catch (err) {
      if (epoch !== sessionEpochRef.current || chat !== activeChatIdRef.current) return;
      if (err instanceof SessionEndedError) return;
      if (err instanceof BusyChatError) void refreshRunRef.current();
      else if (!(err instanceof NotFoundError)) setErrorText(failureText(err, "Could not send that message.", unreachableWords("Your waiting messages are unchanged.")));
      void syncQueue(chat);
    }
  }, [api, applyQueue, applySteers, followQueuedRun, openQueue, showNotice, showSteers, syncQueue]);

  /* --- Render ------------------------------------------------------------------------ */

  // A chat that only holds a queue says how many messages wait, as the open chat's queue has it now.
  const shownChats = chats.map((chat) =>
    chat.unsaved && queueState.chat === chat.id && queueState.view.items.length
      ? { ...chat, waiting: queueState.view.items.length }
      : chat,
  );
  // Jarvis works in another chat of the profile: this one says so before anything is sent.
  const otherRun = runInfo && runInfo.chat !== activeChatId
    ? {
        chat: runInfo.chat,
        title: runInfo.title || chats.find((chat) => chat.id === runInfo.chat)?.title || "",
        startedAt: runInfo.started_at * 1000,
      }
    : null;

  const handleDismissSystemNote = React.useCallback((id: string) => {
    setMessages((prev) => prev.filter((m) => m.id !== id));
  }, []);

  const handleTogglePlayTurn = React.useCallback(
    (t: number) => {
      void togglePlayTurn(t);
    },
    [togglePlayTurn],
  );

  if (loading) {
    return <BootFrame sidebarHidden={sidebarHidden} />;
  }

  if (gate) {
    return (
      <>
        <GateView
          mode={gate.mode}
          title={gate.title}
          copy={gate.copy}
          isLocal={Boolean(profile?.local)}
          loginProviders={profile?.login}
          onOpenAppearance={() => setA11yOpen(true)}
          onAcceptTerms={async () => {
            await api("/api/consent", { version: profile?.terms });
            await connect();
          }}
          onOtherAccount={() => {
            window.history.replaceState(null, "", "/");
            setGateState("signin");
          }}
          onFocusHeld={(held) => { gateFocus.current = held; }}
        />
        <AppearanceDialog
          open={a11yOpen}
          onOpenChange={setA11yOpen}
          prefs={prefs}
          onChange={updatePrefs}
        />
      </>
    );
  }

  if (!profile) return null;

  const inConversation = activeView === "chat" && Boolean(activeChatId || messages.length);
  const settingsTabs = settingsTabsFor(profile);
  const workspace = (
    <TimeFormatContext.Provider value={prefs.timeFormat}>
    <div className="grid h-dvh grid-cols-[minmax(0,1fr)] bg-background text-foreground lg:grid-cols-[15.75rem_minmax(0,1fr)] lg:data-alone:grid-cols-[minmax(0,1fr)]" data-alone={sidebarHidden || undefined}>
      <Sidebar
        activeView={workspaceTab}
        onChangeView={chooseTab}
        profile={profile}
        chats={shownChats}
        activeChatId={activeView === "chat" ? activeChatId : undefined}
        liveChatId={liveChatId ?? runInfo?.chat}
        busy={busy || Boolean(runInfo)}
        drawerOpen={drawerOpen}
        onCloseDrawer={closeDrawer}
        onNewChat={startNewChat}
        onOpenChat={(id) => void openChat(id, true)}
        onRequestRenameChat={(chat) => {
          if (canRenameChat(chat)) setRenameDialog(chat);
        }}
        onRequestDeleteChats={(ids, title) => {
          setDeleteError("");
          setDeleteDialog({ ids, title });
        }}
        installer={showInstaller}
        onOpenSettings={() => { setSettingsFromMenu(true); openSettings(settingsTabs[0]); }}
        hidden={sidebarHidden}
        onHide={() => showSidebar(false)}
      />

      <main
        id="main"
        tabIndex={-1}
        inert={drawerOpen || undefined}
        className="flex min-h-0 min-w-0 flex-col overflow-clip bg-surface lg:not-in-data-alone:border-s lg:not-in-data-alone:border-border"
      >

        <Header
          heading={headerHeading}
          pageActionsRef={setPageActions}
          inChat={activeView === "chat"}
          wide={activeView === "artifacts" ? Boolean(artifactPath) : activeView === "files" && (mobileFileDetail || fileDirty)}
          drawerOpen={drawerOpen}
          sidebarHidden={sidebarHidden}
          onToggleDrawer={() => {
            if (window.matchMedia("(min-width: 1024px)").matches) showSidebar(true);
            else setDrawerOpen((o) => !o);
          }}
          onOpenOptions={() => setMobileOptionsOpen(true)}
          onNewChat={inConversation ? startNewChat : undefined}
        />

        <UpdateNotice
          shown={updateAvailable && !updateDismissed}
          editing={fileDirty || artifactDirty || siteDirty || voiceDirty}
          onReload={() => void reloadForUpdate()}
          onDismiss={() => setUpdateDismissed(true)}
        />

        {activeView === "chat" ? (
            <ChatView
              home={{
                recent: shownChats,
                onChat: id => void openChat(id),
                onShortcut: to => {
                  if (to === "files" || (to === "usage" && profile.owner)) changeView(to);
                  else openSettings(to);
                },
              }}
              profile={profile}
              assistantName={assistantName}
              messages={messages}
              onLoadSteps={loadSteps}
              chatLoading={chatLoading && !cachedView && !chatFailure}
              refreshingChat={chatLoading}
              loadError={chatFailure?.text}
              onRetryLoad={() => { if (chatFailure) void openChat(chatFailure.id, false); }}
              chatViewKey={chatViewTokenRef.current}
              busy={busy && !otherRun}
              inputValue={inputValue}
              errorText={errorText}
              notice={imageSend?.uploading ? { text: "Uploading images…", undo: cancelImageSend } : notice}
              onNoticeHold={holdNotice}
              chatId={activeChatId}
              statusText={statusText}
              contextState={contextState}
              liveRun={otherRun ? null : liveRun}
              manualCompactAt={manualCompact && manualCompact.chat === activeChatId ? manualCompact.startedAt : undefined}
              otherRun={otherRun}
              onOpenOtherRun={() => otherRun && void openChat(otherRun.chat, true)}
              onStopOtherRun={() => void stopOtherRun()}
              pendingImages={pendingImages}
              pendingFiles={pendingFiles}
              recording={recording}
              playingTurn={playingTurn}
              loadingTurn={loadingTurn}
              slashCommands={slashCommands}
              responseMode={prefs.responseMode}
              queue={queueState.chat === activeChatId ? queueState.view : EMPTY_QUEUE}
              effort={effort}
              onOpenMobileOptions={() => setMobileOptionsOpen(true)}
              onOpenLimits={() => changeView("usage")}
              onEffortChange={changeEffort}
              reduceMotion={effectiveReduceMotion}
              onInputChange={handleInputChange}
              onSubmit={submitComposer}
              onAnswer={text => {
                // What is being written stays in the box, and so does a recording of it.
                const draft = activeDraft.current, { clip } = draft;
                draft.clip = undefined;
                void handleSubmit(text);
                draft.clip = clip;
              }}
              settings={{ prefs, effort, profile: settingsData, load: loadProfileSettings,
                apply: updatePrefs, changeEffort, save: saveProfile }}
              onStop={() => void handleStop()}
              onRemoveQueued={(id) => void removeQueued(id)}
              tasks={tasks.view}
              stoppingTasks={tasks.stopping}
              onStopTask={(id) => void tasks.stop(id)}
              onSaveQueued={saveQueued}
              onSendQueued={(id) => void sendQueued(id)}
              onNewChat={startNewChat}
              onAttachFiles={(files, hasFolder) => {
                attachFiles(files);
                if (hasFolder) setErrorText(NO_FOLDERS);
              }}
              onRemoveFile={removeFile}
              onRetryFile={(localId) => {
                const file = activeDraft.current.files.find((one) => one.localId === localId);
                if (file) sendAhead(file);
              }}
              onOpenFile={profile.sandbox ? openSentFile : undefined}
              onRemoveImage={removeImage}
              onToggleMic={() => void toggleMic()}
              voice={voice}
              wakePhrases={handsFree.phrases}
              handsFree={prefs.handsFree}
              onToggleHandsFree={toggleHandsFree}
              onCancelRequest={handsFree.cancel}
              onTogglePlayTurn={handleTogglePlayTurn}
              onDismissSystemNote={handleDismissSystemNote}
              onRunSlashCommand={(raw, interrupt) => void runSlashCommand(raw, interrupt)}
              onOpenLightbox={openLightbox}
              onExpandVisual={expandVisual}
              inputRef={inputRef}
            />
        ) : null}

        {activeView === "whitelist" && profile.owner && !profile.local ? (
          <WhitelistView
            actionHost={pageActions}
            data={whitelistData}
            loading={!whitelistData && (whitelistLoading || !whitelistStatus.text)}
            refreshing={whitelistRefreshing}
            recentLabels={whitelistRecentLabels}
            statusText={whitelistStatus.text}
            statusTone={whitelistStatus.tone}
            onRefresh={() => void loadWhitelist(true)}
            onDismissStatus={() => setWhitelistStatus({ text: "", tone: "" })}
            onAllow={allowWhitelistEntry}
            onRevoke={revokeWhitelistEntry}
          />
        ) : null}

        {activeView === "usage" && profile.owner && !profile.local ? (
          <UsageView key={profile.subject} actionHost={pageActions} />
        ) : null}

        {activeView === "install" && showInstaller ? <InstallClient /> : null}

        {profile.sandbox && (activeView === "files" || fileDirty) ? (
          <div key={`files-${profile.subject}-${fileEditorVersion}`} className={activeView === "files" ? "contents" : "hidden"}>
          <FilesView
            actionHost={activeView === "files" ? pageActions : null}
            layout={fileLayout}
            onLayoutChange={setFileLayout}
            onDirtyChange={setFileDirty}
            dirData={dirData}
            disk={disk}
            loadingDir={loadingDir}
            currentPath={filesPath}
            selectedFile={selectedFile}
            openingFilePath={openingFilePath}
            loadingFile={loadingFile}
            fileError={fileError}
            errorText={filesError}
            downloadNote={downloadNote}
            canRename={Boolean(profile.file_rename)}
            canEdit={Boolean(profile.file_edit ?? profile.file_rename)}
            onLoadDir={(p) => {
              if (p !== filesPath) visit("files", "", p);
              else previews.clear();
              void loadWorkspaceDir(p);
            }}
            onOpenFile={(p) => {
              const url = workspaceUrl("files", currentUrlChatId() ?? undefined, p);
              if (mobileFileDetail) history.replaceState(history.state, "", url);
              else history.pushState({ fromListing: true }, "", url);
              const revision = folderFresh.current ? dirData?.entries.find(entry => entry.path === p)?.revision : undefined;
              void openWorkspaceFile(p, revision);
            }}
            onClearMobileFile={() => {
              readingFile.current?.abort();
              fileReadReqRef.current++;
              setLoadingFile(false);
              setOpeningFilePath("");
              setMobileFileDetail(false);
              setSelectedFile(null);
              if (history.state?.fromListing) history.back();
              else history.replaceState(null, "", workspaceUrl("files", currentUrlChatId() ?? undefined, "", filesPath));
            }}
            mobileDetailOpen={mobileFileDetail}
            onDownload={(p, fmt, name) => void downloadWorkspaceItem(p, fmt, name)}
            onRequestRename={(file) => {
              setRenameError("");
              setRenamingFile(file);
            }}
            uploads={folderUploads.files}
            uploaded={folderUploads.said}
            onUpload={(files) => folderUploads.add(files, filesPath)}
            onRemoveUpload={folderUploads.remove}
            onRetryUpload={folderUploads.retry}
            onSaveFile={async (file, content) => {
              const epoch = sessionEpochRef.current;
              const request = fileReadReqRef.current;
              const updated = (await (
                await api("/api/files/save", {
                  path: file.path,
                  content,
                  revision: file.revision,
                })
              ).json()) as WorkspaceFileData;
              if (epoch !== sessionEpochRef.current || request !== fileReadReqRef.current) return;
              previews.put(updated);
              setSelectedFile(updated);
              const dir = file.path.includes("/")
                ? file.path.slice(0, file.path.lastIndexOf("/"))
                : "";
              if (filesPath === dir) void loadWorkspaceDir(dir);
            }}
            onArtifacts={() => {
              const item = artifactDirty ? artifactPath : "";
              visit("artifacts", item);
              changeView("artifacts", { view: "artifacts", item, folder: "" });
            }}
            onAskJarvis={(path) => {
              askInChat(`Look at ${path} in my workspace: `);
            }}
            onOpenLightbox={openLightbox}
            onExpandVisual={expandVisual}
          />
          </div>
        ) : null}

        {profile.sandbox && (activeView === "artifacts" || artifactDirty) ? (
          <div key={profile.subject} className={activeView === "artifacts" ? "contents" : "hidden"}>
            <ArtifactsView actionHost={activeView === "artifacts" ? pageActions : null} api={api} onExpandVisual={expandVisual}
              onRoot={() => browseFolder("")}
              onBrowse={() => browseFolder("artifacts")}
              hasSourceFolder={dirData?.entries.some(entry => entry.kind === "dir" && entry.path === "artifacts")}
              onDirtyChange={setArtifactDirty}
              requestedPath={artifactPath}
              onPathChange={(path) => {
                setArtifactPath(path);
                if (readDestination(new URL(location.href)).view === "artifacts") visit("artifacts", path);
              }}
            />
          </div>
        ) : null}

        {profile.sandbox && (activeView === "sites" || siteDirty) ? (
          <div key={`sites-${profile.subject}`} className={activeView === "sites" ? "contents" : "hidden"}>
          <SitesView actionHost={activeView === "sites" ? pageActions : null} onDirtyChange={setSiteDirty} api={api} selected={manageSite} onEdit={path => {
          askInChat(`Update the site built from ${JSON.stringify(path)}. `);
        }} />
          </div>
        ) : null}

        {activeView === "memory" ? (
          <MemoryView
            actionHost={pageActions}
            items={loadedQuery === memoryQuery.trim() || !memoryError ? memories : []}
            stale={loadedQuery === memoryQuery.trim() && Boolean(memoryError)}
            loaded={loadedQuery !== null}
            notes={notes}
            count={memoryCount}
            more={loadedQuery === memoryQuery.trim() && memoryMore}
            query={memoryQuery}
            loading={memoryLoading || (loadedQuery === null && !memoryError)}
            searching={loadedQuery !== null && loadedQuery !== memoryQuery.trim() && !memoryError}
            errorText={memoryError}
            selectedIds={selectedMemories}
            onSearchChange={(raw) => {
              window.clearTimeout(memorySearchTimerRef.current);
              const q = raw.trim();
              memoryRequest.current++;
              setMemoryQuery(raw);
              setMemoryLoading(true);
              setMemoryError("");
              setSelectedMemories(new Set());
              memorySearchTimerRef.current = window.setTimeout(() => {
                void loadMemories({ reset: true, qOverride: q });
              }, 250);
            }}
            onSearchImmediate={(q) => {
              window.clearTimeout(memorySearchTimerRef.current);
              setMemoryQuery(q);
              setSelectedMemories(new Set());
              void loadMemories({ reset: true, qOverride: q });
            }}
            onReload={() => void loadMemories({ reset: true })}
            onLoadMore={() => void loadMemories()}
            onToggleSelect={(id) =>
              setSelectedMemories((prev) => {
                const next = new Set(prev);
                if (next.has(id)) next.delete(id);
                else next.add(id);
                return next;
              })
            }
            onToggleSelectAll={(checked) =>
              setSelectedMemories(checked ? new Set(memories.map((m) => m.id)) : new Set())
            }
            onRequestForget={(items) => {
              setForgetError("");
              setForgetDialog(items);
            }}
            onRequestForgetNote={(note) => {
              setForgetError("");
              setForgetNote(note);
            }}
          />
        ) : null}

        {activeView === "voices" || voiceDirty ? (
          <div className={activeView === "voices" ? "contents" : "hidden"}>
          <VoiceCatalogueView
            onDirtyChange={setVoiceDirty}
            previewError={previewError}
            speakReplies={speakReplies}
            onToggleSpeak={profile.speech ? toggleSpeak : undefined}
            key={profile.subject}
            data={settingsData}
            loading={profileLoading || (!settingsData && !profileError)}
            profileError={profileError}
            onRetry={loadProfileSettings}
            previewVoiceId={previewVoiceId}
            previewLoadingVoiceId={previewLoadingVoiceId}
            onTogglePreview={(voiceId) => void toggleVoicePreview(voiceId)}
            onSaveVoices={saveProfile}
          />
          </div>
        ) : null}

      </main>

      {/* Dialogs & Mobile Sheets */}
      <DeviceApprovalDialog
        open={deviceCode !== null}
        initialCode={deviceCode ?? ""}
        onClose={() => {
          setDeviceCode(null);
          forgetDeviceCode();
        }}
      />
      {warnedDownload ? (
        <WorkspaceActionDialog
          title="Download a program?"
          description={warnedDownload.warning}
          confirmLabel="Download"
          onCancel={() => setWarnedDownload(null)}
          onConfirm={() => {
            const { path, filename } = warnedDownload;
            setWarnedDownload(null);
            void downloadWorkspaceItem(path, "raw", filename, true);
          }}
        />
      ) : null}
      {pendingFolder ? (
        <WorkspaceActionDialog
          title="Discard file edits?"
          description={`Your changes to ${selectedFile?.path} haven’t been saved.`}
          cancelLabel="Keep editing"
          confirmLabel="Discard edits"
          destructive
          onCancel={() => {
            setPendingFolder(null);
            visit("files", selectedFile?.path, filesPath);
          }}
          onConfirm={() => {
            setPendingFolder(null);
            setFileDirty(false);
            setFileEditorVersion((version) => version + 1);
            readingFile.current?.abort();
            fileReadReqRef.current++;
            setSelectedFile(null);
            setFileError("");
            setOpeningFilePath("");
            setLoadingFile(false);
            setMobileFileDetail(false);
            void loadWorkspaceDir(pendingFolder.folder);
            if (pendingFolder.item) void openWorkspaceFile(pendingFolder.item);
          }}
        />
      ) : null}

      <SettingsDialog
        key={profile.subject}
        tab={settingsTab}
        tabs={settingsTabs}
        onTab={openSettings}
        fromMenu={settingsFromMenu}
        onClose={() => { setSettingsTab(null); setSettingsFromMenu(false); }}
        onDirtyChange={setPersonalityDirty}
        prefs={prefs}
        onPrefs={updatePrefs}
        personality={{ data: settingsData, error: profileError, onRetry: () => void loadProfileSettings(), onSave: saveProfile }}
        diagnostics={{ data: diagnosticsData, errorText: diagnosticsError }}
        account={{
          profile,
          onSignOut: profile.local ? undefined : () => void handleLogout(),
          loading: connectionsLoading,
          loginProviders: profile.login,
          linkedSignins: profile.linked_signins,
          linkingProvider,
          spotifyEnabled,
          spotifyLinked,
          statusText: connectionsStatus.text,
          statusTone: connectionsStatus.tone,
          disconnecting: disconnectingSpotify,
          onLinkProvider: async (provider) => {
          setLinkingProvider(provider);
          try {
            const res = (await (await api("/auth/link", { provider })).json()) as { url: string };
            window.location.assign(res.url);
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setConnectionsStatus({
                text: failureText(err, "Could not start account linking."),
                tone: "error",
              });
            }
          } finally {
            setLinkingProvider(null);
          }
          },
          onDisconnectSpotify: async () => {
          setDisconnectingSpotify(true);
          try {
            await api("/spotify/disconnect", {});
            await openConnections("Spotify disconnected.", "ok");
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setConnectionsStatus({
                text: failureText(err, "Could not disconnect Spotify."),
                tone: "error",
              });
            }
          } finally {
            setDisconnectingSpotify(false);
          }
        },
        }}
      />

      <MobileOptionsDialog
        open={mobileOptionsOpen}
        onOpenChange={setMobileOptionsOpen}
        effort={effort}
        onEffortChange={changeEffort}
        busyMode={prefs.busySendMode}
        onBusyModeChange={(busySendMode) => updatePrefs({ ...prefs, busySendMode })}
        busy={busy && !otherRun}
        compacting={Boolean(manualCompact?.chat && manualCompact.chat === activeChatId || liveRun?.compacting && !otherRun)}
        onCompact={() => void runSlashCommand("/compact", busy && !otherRun)}
        contextState={chatFailure ? null : contextState}
        responseMode={prefs.responseMode}
        onChangeResponseMode={(responseMode) => updatePrefs({ ...prefs, responseMode })}
      />

      {renameDialog ? (
        <RenameChatDialog
          key={renameDialog.id}
          title={renameDialog.title}
          onClose={closeRenameDialog}
          onSave={(title) => renameChat(renameDialog.id, title)}
        />
      ) : null}

      <ConfirmDialog
        open={Boolean(deleteDialog)}
        onOpenChange={(v) => { if (!v) setDeleteDialog(null); }}
        title={
          deleteDialog?.ids.length === 1
            ? deleteDialog.title
              ? <>Delete “<bdi>{deleteDialog.title}</bdi>”?</>
              : "Delete this chat?"
            : `Delete ${deleteDialog?.ids.length ?? 0} chats?`
        }
        body={
          deleteDialog?.ids.length === 1
            ? "It leaves your list and can't be opened again. Its transcript is still kept, as the terms of use say."
            : "They leave your list and can't be opened again. Their transcripts are still kept, as the terms of use say."
        }
        confirmLabel="Delete"
        busy={deleteBusy}
        errorText={deleteError}
        onConfirm={async () => {
          if (!deleteDialog) return;
          setDeleteBusy(true);
          setDeleteError("");
          try {
            const { ids } = deleteDialog;
            if (ids.length === 1) await api("/api/chats/delete", { chat: ids[0] });
            else await api("/api/chats/delete-many", { chats: ids });
            const removed = new Set(ids);
            for (const id of removed) {
              titlePollsRef.current.delete(id);
              chatCacheRef.current.delete(id);
            }
            setChats((prev) => prev.filter((c) => !removed.has(c.id)));
            setDeleteDialog(null);
            for (const id of removed) drafts.remove(id);
            if (activeChatId && removed.has(activeChatId)) void openChat(null, true);
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setDeleteError(failureText(err, "Could not delete chat."));
            }
          } finally {
            setDeleteBusy(false);
          }
        }}
      />

      <ConfirmDialog
        open={Boolean(forgetDialog)}
        onOpenChange={(v) => { if (!v) setForgetDialog(null); }}
        title={
          forgetDialog?.length === 1
            ? "Forget this memory?"
            : `Forget ${forgetDialog?.length ?? 0} memories?`
        }
        body={
          forgetDialog?.length === 1
            ? <>Jarvis won't bring up “<bdi>{forgetDialog[0].text}</bdi>” again, and its words are wiped from your profile. This can't be undone.</>
            : "Jarvis won't bring them up again, and their words are wiped from your profile. This can't be undone."
        }
        confirmLabel="Forget"
        busy={forgetBusy}
        errorText={forgetError}
        onConfirm={async () => {
          if (!forgetDialog) return;
          setForgetBusy(true);
          setForgetError("");
          try {
            const items = forgetDialog.map((m) => ({ id: m.id, stamp: m.stamp }));
            const data = (await (
              await api("/api/memories/forget", { memories: items })
            ).json()) as { changed: string[]; count: number };
            const gone = new Set(items.map((i) => i.id).filter((id) => !data.changed.includes(id)));
            setMemories((prev) => prev.filter((m) => !gone.has(m.id)));
            setSelectedMemories((prev) => {
              const next = new Set(prev);
              for (const id of gone) next.delete(id);
              return next;
            });
            setMemoryCount(data.count);
            setForgetDialog(null);
            if (data.changed.length) {
              setMemoryError(
                `${data.changed.length === 1 ? "One memory" : `${data.changed.length} memories`} changed since this list loaded, so ${data.changed.length === 1 ? "it was" : "they were"} kept. Look again before forgetting.`,
              );
              void loadMemories({ reset: true, keepError: true });
            }
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setForgetError(failureText(err, "Could not forget memory."));
            }
          } finally {
            setForgetBusy(false);
          }
        }}
      />

      <ConfirmDialog
        open={Boolean(forgetNote)}
        onOpenChange={(v) => { if (!v) setForgetNote(null); }}
        title="Forget this instruction?"
        body={forgetNote
          ? <>Jarvis stops following “<bdi>{forgetNote.text}</bdi>” in every chat. This can't be undone.</>
          : ""}
        confirmLabel="Forget"
        busy={forgetBusy}
        errorText={forgetError}
        onConfirm={async () => {
          if (!forgetNote) return;
          setForgetBusy(true);
          setForgetError("");
          try {
            const data = (await (
              await api("/api/notes/forget", { notes: [{ number: forgetNote.number, text: forgetNote.text }] })
            ).json()) as { changed: number[] };
            setForgetNote(null);
            if (data.changed.length) {
              setMemoryError("That instruction changed since this list loaded, so it was kept. Look again before forgetting.");
            }
            // The numbers of the instructions after it move up: list them again.
            void loadMemories({ reset: true, keepError: data.changed.length > 0 });
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setForgetError(failureText(err, "Could not forget the instruction."));
            }
          } finally {
            setForgetBusy(false);
          }
        }}
      />

      <RenameFileDialog
        open={Boolean(renamingFile)}
        onOpenChange={(v) => { if (!v) setRenamingFile(null); }}
        initialName={renamingFile?.name || ""}
        busy={renameBusy}
        errorText={renameError}
        onSubmit={async (newName) => {
          if (!renamingFile) return;
          setRenameBusy(true);
          setRenameError("");
          try {
            const request = fileReadReqRef.current;
            const dir = renamingFile.path.includes("/")
              ? renamingFile.path.slice(0, renamingFile.path.lastIndexOf("/"))
              : "";
            const data = (await (
              await api("/api/files/rename", {
                path: renamingFile.path,
                name: newName,
                revision: renamingFile.revision,
              })
            ).json()) as { path: string };
            setRenamingFile(null);
            if (request !== fileReadReqRef.current) return;
            if (filesPath === dir) await loadWorkspaceDir(dir);
            if (request === fileReadReqRef.current && selectedFile?.path === renamingFile.path) {
              if (readDestination(new URL(location.href)).view === "files") {
                history.replaceState(history.state, "", workspaceUrl("files", currentUrlChatId() ?? undefined, data.path));
              }
              await openWorkspaceFile(data.path);
            }
          } catch (err) {
            if (!(err instanceof SessionEndedError)) {
              setRenameError(failureText(err, "Could not rename file."));
            }
          } finally {
            setRenameBusy(false);
          }
        }}
      />

      <ImageLightboxDialog
        state={lightbox}
        onChangeIndex={(index) =>
          setLightbox((prev) => (prev ? { ...prev, index } : null))
        }
        onClose={closeLightbox}
      />
    </div>
    </TimeFormatContext.Provider>
  );
  return profile.local ? workspace : (
    <AccountUsage.Provider key={profile.subject} value={{
      data: accountLimits?.subject === profile.subject ? accountLimits.data : null,
      updatedAt: accountLimits?.subject === profile.subject ? accountLimits.updatedAt : null,
      error: statusData && accountLimits?.subject === profile.subject ? "" : "Couldn’t refresh your usage.",
      loading: limitsLoading,
      reload: async () => { await pollStatus(); },
    }}>{workspace}</AccountUsage.Provider>
  );
}
