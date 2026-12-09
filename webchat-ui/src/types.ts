export type ThemeMode = "system" | "dark" | "light";
export type TextSizeMode = "default" | "lg" | "xl";
export type ResponseMode = "streamed" | "blocks";
export type BusySendMode = "steer" | "queue";
export type EffortLevel = "none" | "low" | "medium" | "high";

/** Words typed into a running reply: shown in its request until the request takes them. */
export interface SteerNote {
  text: string;
  taken: boolean;
}

/** A message waiting to be sent once the current reply finishes. */
export interface QueuedMessage {
  id: string;
  text: string;
}
export type ActiveView = "chat" | "files" | "memory" | "voices";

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
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  turn?: number;
  thumbs?: string[];
  steers?: SteerNote[];
  /** When a request was sent, in Unix milliseconds. */
  sent?: number;
  replyImages?: ReplyImageRef[];
  timings?: TurnTimings | null;
  streaming?: boolean;
  steps?: StepItem[];
  systemTitle?: string;
  systemRows?: [string, string][];
}

export type ChatMode = "normal" | "coding";

export interface ChatDetail {
  id: string;
  title: string;
  effort?: EffortLevel;
  /** The mode Jarvis keeps this chat in; it switches by itself. */
  mode?: ChatMode;
  messages: {
    role: "user" | "assistant";
    content: string;
    sent?: number;
    images?: string[];
    reply_images?: ReplyImageRef[];
    steps?: StepItem[];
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
  vision?: boolean;
  spotify?: boolean;
  file_rename?: boolean;
  file_edit?: boolean;
  terms?: string;
  consented?: boolean;
  assistant?: string;
  context_window?: number;
  status?: ServiceStatus;
  chats?: ChatSummary[];
  active?: ChatDetail | null;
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

export interface WorkspaceEntry {
  name: string;
  path: string;
  kind: "dir" | "file";
  size: number;
}

export interface WorkspaceDirData {
  path: string;
  entries: WorkspaceEntry[];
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
  id: string;
  name: string;
  url: string;
  width: number;
  height: number;
  uploading: boolean;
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
  linked_providers?: ("google" | "discord")[];
  also_approved_via?: ("google" | "discord")[];
}

export interface AccessData {
  entries: AccessEntry[];
  providers: {
    google: boolean;
    discord: boolean;
  };
}

export interface StreamEvent {
  type:
    | "queued"
    | "waiting"
    | "started"
    | "step"
    | "draft"
    | "text"
    | "audio"
    | "done"
    | "steered"
    | "mode"
    | "stopped"
    | "error"
    | "ping";
  place?: number;
  count?: number;
  mode?: ChatMode;
  steered?: number;
  id?: string;
  title?: string;
  text?: string;
  turn?: number;
  timings?: TurnTimings;
  context?: ContextState;
  reply_images?: ReplyImageRef[];
  title_pending?: boolean;
  error?: string;
  reattach?: boolean;
  kind?: "tool" | "tool_done" | "tool_detail" | "thought" | "progress" | "status";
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
  /** A reply's kept recording, sent whole rather than piece by piece. */
  whole?: boolean;
  mime?: string;
  data?: string;
}
