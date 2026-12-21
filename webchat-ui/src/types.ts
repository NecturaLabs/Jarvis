export type ThemeMode = "system" | "dark" | "light";
export type TextSizeMode = "default" | "lg" | "xl";
export type ResponseMode = "streamed" | "blocks";
export type BusySendMode = "steer" | "queue";
export type ComposerSendMode = "interrupt" | "queue";
export type EffortLevel = "none" | "low" | "medium" | "high";

/** Words typed into a running reply: shown in its request until the request takes them. */
export interface SteerNote {
  id?: string;
  text: string;
  taken: boolean;
}

/** A message waiting on the server to be sent once its chat's reply finishes. */
export interface QueueItem {
  kind?: "compact" | "steer";
  id: string;
  text: string;
}

/** A chat's queue as the server keeps it: in order, and held after the chat's last reply failed. */
export interface QueueView {
  items: QueueItem[];
  held: boolean;
}

/** One task of a run's todo list, as `todo_write` keeps it. */
export interface TodoItem {
  content: string;
  status: "pending" | "in_progress" | "completed";
  /** What the task reads as while it is being done ("Running the tests"). */
  activeForm?: string;
}

/** A run going on in one of the profile's chats: what the page needs to say so and follow it. */
export interface RunInfo {
  chat: string;
  title: string;
  /** When it began, in Unix seconds. */
  started_at: number;
}
export type ActiveView = "chat" | "install" | "whitelist" | "usage" | "files" | "artifacts" | "sites" | "memory" | "voices";

/** One hosted workspace site as returned by `/api/sites`. */
export interface SiteItem {
  revision: number;
  updated_at: number;
  rollback: boolean;
  live: boolean;
  expired?: boolean;
  expires_at?: number;
  id: string;
  title: string;
  path: string;
  url: string;
  visibility: SiteVisibility;
  views_today: number;
  created_at: number;
}
export type SiteVisibility = "public" | "private";

/** How chat times are written: "4:54 PM" or "16:54". */
export type TimeFormat = "12h" | "24h";

export interface AccessibilityPrefs {
  theme: ThemeMode;
  textSize: TextSizeMode;
  responseMode: ResponseMode;
  busySendMode: BusySendMode;
  highContrast: boolean;
  reduceMotion: boolean;
  relaxedSpacing: boolean;
  underlineLinks: boolean;
  notifications: boolean;
  timeFormat: TimeFormat;
  /** Listen for the wake word while the page is open. */
  handsFree: boolean;
}

export interface ServiceStatus {
  model?: {
    reachable: boolean;
    state: string;
    name?: string;
    latency_ms?: number;
    context?: number;
    vision?: boolean;
  };
  line?: {
    running: number;
    waiting: number;
    slots: number;
    mine_running?: boolean;
    place?: number;
    last?: TurnTimings;
  };
  version?: string;
  ui_build?: string;
}

export interface TurnTimings {
  waited_s: number;
  model_wait_s: number;
  reply_s: number;
  tps?: number;
}

export interface ContextState {
  used: number;
  window: number;
  turns: number;
  estimated?: boolean;
}

export interface ChatSummary {
  id: string;
  title: string;
  updated?: number;
  title_pending?: boolean;
  /** A chat with no saved turn that only holds queued messages: how many wait. */
  waiting?: number;
  /** A new chat whose first reply still runs: listed so a reload keeps it. */
  running?: boolean;
}

/** The line above the composer: what the last action did, and a way back from it when there is one. */
export interface Notice {
  text: string;
  undo?: () => void;
}

export interface ChatListItem extends ChatSummary {
  unsaved?: true;
}

export interface ReplyImageRef {
  id: string;
  caption: string;
}

export interface LightboxItem {
  src: string;
  caption?: string;
  alt?: string;
  filename?: string;
}

export interface LightboxState {
  items: LightboxItem[];
  index: number;
  revokeOnClose?: boolean;
}

export interface ExpandedVisualPayload {
  title: string;
  svg: SVGSVGElement;
}

export type StepStatus = "running" | "done" | "failed" | "blocked" | "stopped" | "unconfirmed";

export interface StepItem {
  step_id?: number;
  /** The kind of step ("search", "command", …), or "thought" for an answer's thinking. */
  action?: string;
  label: string;
  detail?: string;
  status: StepStatus;
  /** The tool's short name and the argument the call is about, as a coding agent's log shows. */
  name?: string;
  call?: string;
  /** Every argument, one per line, and what the call gave back. */
  input?: string;
  summary?: string;
  output?: string;
  seconds?: number;
  /** A thought's text. */
  text?: string;
}

export interface ChatMessage {
  request?: string;
  deferred_steps?: boolean;
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  turn?: number;
  thumbs?: string[];
  steers?: SteerNote[];
  /** A reply stopped before it finished: what it made is kept and marked. */
  stopped?: boolean;
  /** When the user sent the request or Jarvis completed the reply, in Unix milliseconds. */
  sent?: number;
  site?: SiteReceipt;
  replyImages?: ReplyImageRef[];
  timings?: Partial<TurnTimings> | null;
  streaming?: boolean;
  steps?: StepItem[];
  /** The run's todo list as it stands. */
  todos?: TodoItem[];
  systemTitle?: string;
  systemRows?: [string, string][];
}

export type SiteReceipt = Pick<SiteItem, "url" | "visibility" | "revision">;

export interface ChatDetail {
  steers?: QueueItem[];
  id: string;
  title: string;
  effort?: EffortLevel;
  /** Set while a run goes on in this chat: the page follows it from where it left off. */
  running?: { started_at: number; seq: number; request?: string; message?: string };
  /** The context window use the chat's last request measured, for the meter on opening it. */
  context?: { used: number; window: number; estimated?: boolean; turns?: number };
  /** The messages waiting in this chat's queue. */
  queue?: QueueView;
  messages: {
    request?: string;
    deferred_steps?: boolean;
    role: "user" | "assistant";
    content: string;
    stopped?: boolean;
    sent?: number;
    timings?: Partial<TurnTimings>;
    images?: string[];
    site?: SiteReceipt;
    reply_images?: ReplyImageRef[];
    steps?: StepItem[];
    todos?: TodoItem[];
  }[];
}

export interface Profile {
  subject: string | null;
  name: string | null;
  avatar?: string;
  owner?: boolean;
  local?: boolean;
  login?: {
    discord?: boolean;
    google?: boolean;
  };
  linked_signins?: string[];
  sandbox?: boolean;
  speech?: boolean;
  hands_free?: boolean;
  vision?: boolean;
  spotify?: boolean;
  file_rename?: boolean;
  file_edit?: boolean;
  terms?: string;
  consented?: boolean;
  assistant?: string;
  context_window?: number;
  status?: ServiceStatus;
  usage?: import("./lib/usage").Usage;
  chats?: ChatSummary[];
  active?: ChatDetail | null;
  /** A run going on in one of the profile's chats, if any. */
  run?: RunInfo | null;
}

export interface VoiceInfo {
  id: string;
  name: string;
  engine?: string;
  gender?: string;
  accent?: string;
  languages?: string;
  group?: string;
  about?: string;
  grade?: string;
}

export interface ProfileSettingsData {
  defaults?: { personality: string; voice: string; fallback_voice: string };
  name: string;
  personality: string;
  voice: string;
  fallback_voice?: string;
  voices: VoiceInfo[];
  spotify: boolean;
  spotify_linked: boolean;
}

export interface DiagnosticsData {
  model: {
    reachable: boolean;
    name?: string;
    state: string;
    latency_ms?: number;
    context?: number;
    vision?: boolean;
  };
  line: {
    running: number;
    waiting: number;
    slots: number;
    mine_running?: boolean;
    place?: number;
    last?: TurnTimings;
  };
  speech: {
    transcribe: boolean;
    transcribe_model?: string;
    transcribe_fallback?: string;
    speak: boolean;
  };
  hardware?: {
    cpu?: { name?: string; percent?: number; temp_c?: number; cores?: number; threads?: number };
    ram?: { used?: number; total?: number };
    gpu?: { name?: string; percent?: number; temp_c?: number; vram_used?: number; vram_total?: number };
  };
  workspace?: {
    used: number | null;
    size: number;
  };
  recorded: {
    images?: boolean;
    speech?: boolean;
  };
  terms: string;
  version: string;
}

export interface FolderTotals { files: number; bytes: number }

export interface WorkspaceEntry {
  totals?: FolderTotals;
  name: string;
  path: string;
  kind: "dir" | "file";
  mtime?: number;
  revision?: string;
  size: number;
}

export interface WorkspaceDirData {
  path: string;
  entries: WorkspaceEntry[];
  truncated?: boolean;
  used?: number;
  size?: number;
}

export interface WorkspaceFileData {
  path: string;
  name: string;
  size: number;
  binary: boolean;
  truncated: boolean;
  revision?: string;
  content: string;
}

export type ArtifactCategory = "research" | "plans" | "code" | "html" | "notes";
export type ArtifactKind = "markdown" | "html" | "code";
export type ArtifactShareMode = "private" | "public" | "whitelist";

export interface ArtifactWhitelistEntry {
  provider: "google" | "discord";
  target: string;
}

export interface ArtifactShare {
  id: string;
  path: string;
  title: string;
  mode: ArtifactShareMode;
  share_url: string;
  whitelist: ArtifactWhitelistEntry[];
  updated_at: number;
}

export interface ArtifactItem {
  path: string;
  category: ArtifactCategory;
  name: string;
  kind: ArtifactKind;
  size: number;
  mtime: number;
  share: ArtifactShare;
}

export interface ArtifactDetail extends WorkspaceFileData {
  kind: ArtifactKind;
  share: ArtifactShare;
}

export interface MemoryItem {
  id: string;
  stamp: string;
  text: string;
  topics: string[];
  saved: string;
  changed: string;
  recalled: number;
  outside: boolean;
}

/** A standing instruction for how Jarvis acts, kept by `remember` and numbered as Jarvis sees it. */
export interface NoteItem {
  number: number;
  text: string;
}

export interface PendingImage {
  localId: string;
  name: string;
  file: File;
  url: string;
}

export interface SlashCommand {
  name: string;
  about: string;
  hint?: string;
  choices?: string[];
}

export interface AccessEntry {
  provider: "google" | "discord";
  id: string;
  label: string;
  avatar: string;
  owner: boolean;
  active: boolean;
  invited_at: number | null;
  joined_at: number | null;
  last_seen_at: number | null;
  last_activity_at: number | null;
  last_activity: string;
  /** Every whitelist approval that lets this person in; revoking the person removes them all. */
  approvals?: { provider: "google" | "discord"; id: string }[];
  /** The sign-ins this person has used, one name for every linked account. */
  linked_providers?: ("google" | "discord")[];
}

export interface AccessData {
  entries: AccessEntry[];
  providers: {
    google: boolean;
    discord: boolean;
  };
}

export interface StreamEvent {
  accepted?: boolean;
  phase?: string;
  compacted?: boolean;
  reason?: string;
  recovered?: boolean;
  type:
    | "queued"
    | "waiting"
    | "started"
    | "step"
    | "progress"
    | "draft"
    | "text"
    | "audio"
    | "done"
    | "steers"
    | "steered"
    | "stopped"
    | "error"
    | "ping"
    | "context"
    | "compacted"
    | "todos"
    | "model_wait"
    | "resumed"
    | "queue"
    | "run";
  place?: number;
  count?: number;
  steered?: number;
  id?: string;
  title?: string;
  text?: string;
  turn?: number;
  sent?: number;
  timings?: TurnTimings;
  context?: ContextState;
  site?: SiteReceipt;
  reply_images?: ReplyImageRef[];
  title_pending?: boolean;
  error?: string;
  reattach?: boolean;
  kind?: "compact" | "tool" | "tool_done" | "tool_detail" | "thought" | "progress" | "status";
  step_id?: number;
  action?: string;
  outcome?: StepStatus;
  label?: string;
  detail?: string;
  name?: string;
  call?: string;
  input?: string;
  summary?: string;
  output?: string;
  seconds?: number;
  ok?: boolean;
  tokens?: string;
  rate?: string;
  step?: number;
  seq?: number;
  /** `context`: tokens in the window now (the figure may also arrive as `context`). */
  used?: number;
  window?: number;
  estimated?: boolean;
  /** `compacted`: tokens before and after. */
  conversation?: boolean;
  trimmed?: boolean;
  failed?: boolean;
  elapsed_ms?: number;
  summary_tokens?: number;
  fixed_tokens?: number;
  prompt_tokens?: number;
  before?: number;
  after?: number;
  /** `todos`: the whole list. */
  todos?: TodoItem[];
  /** `model_wait`: whether the run waits for the model, and the requests ahead of it. */
  waiting?: boolean;
  ahead?: number;
  /** `queue`: the chat's waiting messages, and whether they are held. */
  items?: QueueItem[];
  held?: boolean;
  /** `stopped`: the stopped turn was saved with the chat. */
  saved?: boolean;
  /** `resumed`: seconds the run had gone when it was picked up again. */
  after_s?: number;
  /** `run`: the run being followed. */
  chat?: string;
  started_at?: number;
  request?: string;
  message?: string;
  /** `error`: the chat whose run refused this send. */
  busy_chat?: string;
  /** A reply's kept recording, sent whole rather than piece by piece. */
  whole?: boolean;
  mime?: string;
  data?: string;
}
