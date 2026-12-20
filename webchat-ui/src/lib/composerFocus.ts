/** Which of the page's three trees holds the composer: it is a new element in each. */
export type ComposerLayout = "empty-wide" | "empty-narrow" | "conversation";

export function composerLayout({ isEmpty, isMobileLayout }: { isEmpty: boolean; isMobileLayout: boolean }): ComposerLayout {
  if (!isEmpty) return "conversation";
  return isMobileLayout ? "empty-narrow" : "empty-wide";
}

/**
 * Whether the message box takes focus after the composer moved to another tree (the first message of
 * a new chat, the last waiting message of a queue-only chat sent): when focus was in the composer
 * and the move dropped it on the page. Focus elsewhere, or none at load, is left alone.
 */
export function keepsComposerFocus({ before, after, hadFocus, lost }: {
  before: ComposerLayout; after: ComposerLayout; hadFocus: boolean; lost: boolean;
}): boolean {
  return before !== after && hadFocus && lost;
}

/** scrollHeight is an integer, while a line and its padding can occupy fractional pixels. */
export function wrapsInline(
  scrollHeight: number,
  style: Pick<CSSStyleDeclaration, "lineHeight" | "paddingTop" | "paddingBottom">,
): boolean {
  const line = parseFloat(style.lineHeight) + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
  return scrollHeight > Math.ceil(line);
}
