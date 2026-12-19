/**
 * The composer's texts as typed, so a render can tell what was typed from what was set.
 *
 * The composer's box is uncontrolled: a controlled one lost letters typed fast, as React wrote
 * back the draft of a keystroke whose render had not landed yet. The draft still lives in the
 * page's state; when a render brings a draft the person did not type (cleared on send, a slash
 * command, dictated words, a queued message to edit), the box is set to it.
 */
export class TypedTexts {
  private pending: string[] = [];

  /** Note a text the box holds after a keystroke, before its render lands. */
  typed(text: string): void {
    this.pending.push(text);
  }

  /**
   * Say whether a draft now rendered is one typed in the box; it and the ones typed before it
   * are forgotten. A draft that was not typed was set from outside: every typed one is forgotten.
   */
  rendered(text: string): boolean {
    const at = this.pending.indexOf(text);
    this.pending = at < 0 ? [] : this.pending.slice(at + 1);
    return at >= 0;
  }
}
