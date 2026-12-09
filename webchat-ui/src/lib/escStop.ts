/** What Esc was pressed on: enough of an element to tell a text field or an overlay from the page. */
export interface EscTarget {
  tagName: string;
  type?: string;
  isContentEditable?: boolean;
  closest(selector: string): unknown;
}

export interface EscPress {
  key: string;
  defaultPrevented: boolean;
  isComposing: boolean;
  alt: boolean;
  ctrl: boolean;
  meta: boolean;
  shift: boolean;
  busy: boolean;
  /** A modal dialog or the open drawer is on the page. */
  modalOpen: boolean;
  target: EscTarget | null;
}

/** Things that keep their own Esc: dialogs, menus, lists and popovers. */
export const OVERLAY =
  '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], dialog, [popover]';
/**
 * What is open on the page that Esc would close first. A popover is in the page even when it is
 * shut, so only an open one counts.
 */
export const MODAL_OPEN =
  'dialog[open], [aria-modal="true"], [role="dialog"]:not([popover]), [role="alertdialog"]:not([popover]), [popover]:popover-open';

/** Whether something is open that keeps Esc for itself; `root` is the page's document. */
export function modalOpen(root: { querySelector(selector: string): unknown }): boolean {
  return root.querySelector(MODAL_OPEN) !== null;
}

const TYPED = new Set(["", "text", "search", "email", "url", "tel", "password", "number", "date", "datetime-local", "month", "time", "week"]);

function inTextField(target: EscTarget): boolean {
  if (target.isContentEditable) return true;
  if (target.tagName === "TEXTAREA" || target.tagName === "SELECT") return true;
  return target.tagName === "INPUT" && TYPED.has((target.type ?? "").toLowerCase());
}

/** Whether Esc stops the running reply: anywhere on the page but where something else owns the key. */
export function escStopsReply(press: EscPress): boolean {
  if (press.key !== "Escape" || !press.busy) return false;
  if (press.defaultPrevented || press.isComposing || press.modalOpen) return false;
  if (press.alt || press.ctrl || press.meta || press.shift) return false;
  const { target } = press;
  if (!target) return true;
  return !inTextField(target) && !target.closest(OVERLAY);
}
