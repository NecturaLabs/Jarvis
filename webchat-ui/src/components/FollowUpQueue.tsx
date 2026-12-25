import * as React from "react";
import { Check, ListPlus, CornerDownRight, Pause, PencilLine, X } from "@/lib/icons";
import {
  editOutcome, focusAfter, leftAlone, leftLine, queueAnnouncement, startedLine, type EditTrigger, type QueueIntent,
} from "@/lib/queueEdit";
import { MAX_MESSAGE_LEN } from "@/lib/api";
import { plainWords } from "@/lib/attachments";
import { pausedLine, queueHeading, queueLine } from "@/lib/runWords";
import { cn } from "@/lib/utils";
import type { QueueItem, QueueView } from "@/types";


interface FollowUpQueueProps {
  /** The open chat's queue as the server keeps it. */
  queue: QueueView;
  compact?: boolean;
  /** The open chat: a change of chat is not a change of the queue, so it is not announced. */
  chatId?: string;
  pendingSteers: string[];
  busy: boolean;
  /** How long the run has worked, in seconds: a long run says so. */
  workedSeconds?: number;
  /** The title of the chat Jarvis works in when it is not this one: the queue waits for it there. */
  elsewhere?: string;
  /** The words of the reply that runs in this chat: a message that leaves the queue and starts it is "sending". */
  runningWords?: string;
  /** The message being edited in its row, if any. */
  editing?: string | null;
  onSend: (id: string) => void;
  /** Turn a row into a text field. */
  onEdit: (id: string) => void;
  /** Save a row's new words where it is; false when they could not be saved. */
  onSave?: (id: string, text: string) => Promise<boolean>;
  /** The row's edit is over. */
  onEditEnd?: () => void;
  onRemove: (id: string) => void;
  /** Where focus goes when no row is left to take it. */
  onFocusComposer?: () => void;
}

/** How long a message that left the queue is given to show up as the reply that runs. */
const STARTS_WITHIN_MS = 1500;

const ROW = "group/row grid grid-cols-[1.25rem_minmax(0,1fr)] items-start gap-x-1.5 gap-y-0.5 border-t border-border py-1.5 pe-1.5 ps-3 first:border-t-0 @[30rem]:grid-cols-[1.25rem_minmax(0,1fr)_auto] @[30rem]:items-center @[30rem]:py-1";
const ACTIONS = "col-start-2 flex min-w-0 flex-wrap items-center justify-end gap-1 @[30rem]:col-start-auto";
const ICON_BUTTON = "queue-action hit-expand inline-grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground";

/**
 * What waits on the running reply: steers Jarvis reads at its next step, then the user's next
 * messages, which the server sends in order once it finishes (in this chat, or when the run in
 * another chat ends), each still changeable in its row. After a reply that failed the queue is
 * paused: each message can be sent now. Its words are its own: the working line says what the run
 * waits for. A hidden status line says what changed, for a screen reader.
 */
export function FollowUpQueue({
  queue, compact, chatId, pendingSteers, busy, workedSeconds, elsewhere, runningWords, editing = null,
  onSend, onEdit, onSave, onEditEnd, onRemove, onFocusComposer,
}: FollowUpQueueProps) {
  const items = queue.items;
  const [expanded, setExpanded] = React.useState(false);
  const total = items.length + pendingSteers.length;
  React.useEffect(() => { setExpanded(false); }, [chatId]);
  React.useEffect(() => { if (!total) setExpanded(false); }, [total]);
  React.useEffect(() => { if (editing) setExpanded(true); }, [editing]);
  const root = React.useRef<HTMLElement | null>(null);
  const intent = React.useRef<QueueIntent>("");
  const pending = React.useRef<{ kind: "remove" | "send"; id: string; ids: string[]; at: number } | null>(null);
  const seen = React.useRef<{ chat?: string; items: QueueItem[] }>({ chat: chatId, items });
  const [said, setSaid] = React.useState("");
  const [left, setLeft] = React.useState<{ text: string; waiting: number } | null>(null);

  // Say what changed, unless the page only opened another chat.
  React.useEffect(() => {
    const before = seen.current;
    seen.current = { chat: chatId, items };
    if (before.chat !== chatId) {
      setSaid("");
      setLeft(null);
      return;
    }
    const gone = leftAlone(before.items, items, intent.current);
    // A message that left by itself was most likely started by the server; the run that shows it
    // follows a moment later, so the words wait for it.
    if (gone) setLeft({ text: gone.text, waiting: items.length });
    else {
      const line = queueAnnouncement(before.items, items, intent.current);
      if (line) setSaid(line);
    }
    intent.current = "";
  }, [items, chatId]);

  // The message that left is the reply that runs now: it is being sent. Otherwise say it left.
  React.useEffect(() => {
    if (!left) return;
    if (runningWords === left.text) {
      setSaid(startedLine(left.text, left.waiting));
      setLeft(null);
      return;
    }
    const timer = window.setTimeout(() => {
      setSaid(leftLine(left.waiting));
      setLeft(null);
    }, STARTS_WITHIN_MS);
    return () => window.clearTimeout(timer);
  }, [left, runningWords]);

  // A row that left the queue (removed, sent now) hands its focus to a neighbour, never to the page.
  React.useEffect(() => {
    const gone = pending.current;
    if (!gone) return;
    if (items.some((item) => item.id === gone.id)) {
      if (Date.now() - gone.at > 5000) pending.current = null;
      return;
    }
    pending.current = null;
    const target = focusAfter(gone.ids, gone.id);
    if (target !== "composer") {
      const row = root.current?.querySelector(`[data-queue-row="${CSS.escape(target.id)}"]`);
      const button = row?.querySelector<HTMLElement>(`[data-queue-action="${gone.kind}"]`)
        ?? row?.querySelector<HTMLElement>("[data-queue-action]");
      if (button) {
        button.focus();
        return;
      }
    }
    onFocusComposer?.();
  }, [items, onFocusComposer]);

  // The message being edited was sent or removed meanwhile: nothing is left to edit.
  React.useEffect(() => {
    if (editing && !items.some((item) => item.id === editing)) onEditEnd?.();
  }, [editing, items, onEditEnd]);

  const leave = (kind: "remove" | "send", id: string) => {
    intent.current = kind;
    pending.current = { kind, id, ids: items.map((item) => item.id), at: Date.now() };
    if (kind === "remove") onRemove(id);
    else onSend(id);
  };

  const closeEdit = (id: string, refocus: boolean) => {
    onEditEnd?.();
    if (refocus) {
      window.requestAnimationFrame(() => {
        root.current?.querySelector<HTMLElement>(`[data-queue-row="${CSS.escape(id)}"] [data-queue-action="edit"]`)?.focus();
      });
    }
  };

  const status = (
    <p role="status" className="sr-only">
      {said}
    </p>
  );
  // The status line is the first child of a fragment either way, so it is the same element when rows come.
  if (!items.length && !pendingSteers.length) return <>{status}</>;
  const paused = queue.held && !busy;
  // Another chat's run cannot take it as a steer: it waits for that run to end.
  const canSend = elsewhere === undefined;
  const line = queueLine({ workedSeconds, elsewhere });
  return (
    <>
      {status}
      {compact && (
        <button type="button" disabled={Boolean(editing)} aria-expanded={expanded || Boolean(editing)}
          onClick={() => { setExpanded(!expanded); }}
          className={cn("ms-auto inline-flex min-h-11 shrink-0 items-center gap-1.5 rounded-lg px-2 text-xs font-semibold hover:bg-hover",
            paused ? "text-warn" : "text-muted-foreground hover:text-foreground")}>
          <ListPlus className="size-4" aria-hidden="true" />
          {expanded ? "Hide queue" : `${total} ${paused ? "paused" : "waiting"}`}
        </button>
      )}
      {(!compact || expanded || editing) && <section
        ref={root}
        aria-label="Waiting messages"
        className="@container mb-2 w-full max-h-[32dvh] overflow-y-auto overscroll-contain rounded-xl fill border border-transparent bg-subtle text-xs"
      >
        {pendingSteers.length ? (
          <>
            <h2 className="m-0 px-3 pb-1 pt-2 text-xs font-semibold text-muted-foreground">
              Joins at the next step
            </h2>
            <ul className="m-0 list-none p-0">
              {pendingSteers.map((text, i) => (
                <li
                  key={`${i}-${text}`}
                  className="flex min-h-8 items-start gap-1.5 border-t border-border px-3 py-1.5 first:border-t-0"
                >
                  <CornerDownRight className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span dir="auto" title={plainWords(text)} className="line-clamp-2 min-w-0 flex-1 break-words text-start text-foreground">
                    {plainWords(text)}
                  </span>
                </li>
              ))}
            </ul>
          </>
        ) : null}
        {items.length ? (
          <>
            <h2
              aria-label={`${queueHeading()}, ${items.length} waiting`}
              className={cn(
                "m-0 px-3 pt-2 text-xs font-semibold text-muted-foreground",
                pendingSteers.length > 0 && "border-t border-border",
              )}
            >
              {queueHeading()}
              <span className="ms-1.5 font-normal tabular-nums">{items.length}</span>
            </h2>
            {paused ? (
              <p className="m-0 flex items-center gap-1.5 px-3 pb-1 text-xs font-medium text-warn">
                <Pause className="size-3 shrink-0 fill-current" aria-hidden="true" />
                <span>{pausedLine()}</span>
              </p>
            ) : (busy || elsewhere !== undefined) && items.some(item => item.kind !== "steer") ? (
              <p
                title={elsewhere !== undefined ? line : undefined}
                className="m-0 line-clamp-2 break-words px-3 pb-1 text-xs text-muted-foreground"
              >
                {line}
              </p>
            ) : (
              <div className="pb-1" />
            )}
            <ol className="m-0 list-none p-0">
              {items.map((item, i) => (
                <li key={item.id} data-queue-row={item.id} className={ROW}>
                  <span aria-hidden="true" className="w-5 shrink-0 pt-px tabular-nums text-muted-foreground @[30rem]:pt-0">
                    {i + 1}
                  </span>
                  {editing === item.id ? (
                    <EditField
                      index={i + 1}
                      original={item.text}
                      onSave={(text) => onSave?.(item.id, text) ?? Promise.resolve(false)}
                      onClose={(refocus) => closeEdit(item.id, refocus)}
                    />
                  ) : (
                    <>
                      <span dir="auto" title={plainWords(item.text)} className="line-clamp-2 min-w-0 break-words text-start text-foreground">
                        {item.kind === "steer" ? <strong>Joins at the next step · </strong> : null}
                        {item.kind === "compact" ? <strong>Compact · </strong> : null}{plainWords(item.text)}
                      </span>
                      <div className={ACTIONS}>
                        {canSend ? (
                          <button
                            type="button"
                            data-queue-action="send"
                            onClick={() => leave("send", item.id)}
                            aria-label={`Send now: ${plainWords(item.text)}${busy ? " (interrupt current reply)" : ""}`}
                            title={busy ? "Interrupt the current reply and send this item first" : undefined}
                            className="queue-action hit-expand-sm inline-flex min-h-7 shrink-0 items-center gap-1 rounded-md px-2 font-semibold text-accent-text transition-colors hover:bg-hover"
                          >
                            <CornerDownRight className="size-3.5" aria-hidden="true" />
                            <span>Send now</span>
                          </button>
                        ) : null}
                        {item.kind === "woken" ? null : <><button
                          type="button"
                          data-queue-action="edit"
                          onClick={() => onEdit(item.id)}
                          aria-label={`Edit queued message: ${plainWords(item.text)}`}
                          title="Edit"
                          className={ICON_BUTTON}
                        >
                          <PencilLine className="size-3.5" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          data-queue-action="remove"
                          onClick={() => leave("remove", item.id)}
                          aria-label={`Remove queued message: ${plainWords(item.text)}`}
                          title="Remove"
                          className={ICON_BUTTON}
                        >
                          <X className="size-3.5" aria-hidden="true" />
                        </button></>}
                      </div>
                    </>
                  )}
                </li>
              ))}
            </ol>
          </>
        ) : null}
      </section>}
    </>
  );
}

/**
 * A queued message's words as a text field in its row. Enter saves it where it is (the position
 * never changes), Esc cancels, Shift+Enter makes a line, and leaving the field saves what was
 * typed. The field stays open while the save is on its way, and when it fails.
 */
function EditField({ index, original, onSave, onClose }: {
  index: number;
  original: string;
  onSave: (text: string) => Promise<boolean>;
  onClose: (refocus: boolean) => void;
}) {
  const field = React.useRef<HTMLTextAreaElement | null>(null);
  const [draft, setDraft] = React.useState(original);
  const [saving, setSaving] = React.useState(false);
  const finished = React.useRef(false);

  React.useEffect(() => {
    const el = field.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(el.value.length, el.value.length);
  }, []);

  const finish = async (trigger: EditTrigger | "button") => {
    if (finished.current) return;
    const outcome = editOutcome(trigger === "button" ? "enter" : trigger, draft, original);
    if (outcome === "stay") return;
    finished.current = true;
    const refocus = trigger !== "blur";
    if (outcome === "cancel") {
      onClose(refocus);
      return;
    }
    setSaving(true);
    const saved = await onSave(draft.trim());
    if (saved) {
      onClose(refocus);
      return;
    }
    finished.current = false;
    setSaving(false);
    field.current?.focus();
  };

  return (
    <>
      <textarea
        ref={field}
        rows={1}
        dir="auto"
        value={draft}
        maxLength={MAX_MESSAGE_LEN}
        readOnly={saving}
        aria-busy={saving || undefined}
        aria-label={`Edit queued message ${index}`}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            void finish("enter");
          } else if (event.key === "Escape") {
            event.preventDefault();
            void finish("escape");
          }
        }}
        onBlur={() => void finish("blur")}
        className="field-sizing-content max-h-40 min-h-7 w-full min-w-0 resize-none rounded-md border border-border-strong bg-surface px-2 py-1 text-xs leading-snug text-foreground"
      />
      <div className={ACTIONS}>
        <button
          type="button"
          // Keep the field focused: pressing a button must not first leave it (which saves or reverts).
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => void finish("button")}
          disabled={saving || !draft.trim()}
          aria-label={`Save queued message ${index}`}
          title="Save (Enter)"
          className={cn(ICON_BUTTON, "text-accent-text disabled:opacity-50")}
        >
          <Check className="size-3.5" aria-hidden="true" />
        </button>
        <button
          type="button"
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => void finish("escape")}
          aria-label={`Cancel editing queued message ${index}`}
          title="Cancel (Esc)"
          className={ICON_BUTTON}
        >
          <X className="size-3.5" aria-hidden="true" />
        </button>
      </div>
    </>
  );
}
