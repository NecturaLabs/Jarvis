/** The page's own tooltips, in place of the browser's: one label for every `title`, shown at a pointer or a keyboard focus. */

const WAIT_MS = 450;
/** Moving from one control to the next keeps the label coming without the wait. */
const WARM_MS = 400;
const GAP = 8;
const KEYS = /^(.+) \(((?:(?:Ctrl|Shift|Alt|⌘)\+)*(?:Esc|Enter|Tab|Left arrow|Right arrow|[A-Z/]))\)$/;

/** "Stop reply (Esc)" is a label and the key that does the same. */
export function tooltipParts(title: string): { label: string; key?: string } {
  const match = KEYS.exec(title);
  return match ? { label: match[1], key: match[2] } : { label: title };
}

/** A title that only repeats words already in full view says nothing. */
function repeatsItself(target: HTMLElement, title: string): boolean {
  if (target.textContent?.trim() !== title.trim()) return false;
  const cut = (el: Element) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
  return ![target, ...target.querySelectorAll("*")].some((el) => el.clientWidth > 0 && cut(el));
}

/** Show each `title` in one styled label. The attribute is empty while its element is pointed at. */
export function installTooltips(doc: Document = document): void {
  const tip = doc.createElement("div");
  tip.className = "tooltip";
  tip.popover = "manual";
  tip.setAttribute("aria-hidden", "true"); // the control's own name says it already

  let target: HTMLElement | null = null;
  let title = "";
  let timer = 0;
  let hiddenAt = -Infinity;
  let named = false;

  const leave = () => {
    clearTimeout(timer);
    if (tip.matches(":popover-open")) {
      tip.hidePopover();
      hiddenAt = performance.now();
    }
    // React may have written a newer title or taken it away meanwhile: that stays.
    if (target?.getAttribute("title") === "") target.setAttribute("title", title);
    if (named) target?.removeAttribute("aria-label");
    named = false;
    target = null;
  };

  const show = () => {
    if (!target?.isConnected || repeatsItself(target, title)) return;
    const { label, key } = tooltipParts(title);
    tip.replaceChildren(label);
    if (key) {
      const badge = doc.createElement("kbd");
      badge.textContent = key;
      tip.append(badge);
    }
    if (!tip.isConnected) doc.body.append(tip);
    tip.showPopover();
    const box = target.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = tip;
    const above = box.top - height - GAP;
    tip.style.top = `${above >= GAP ? above : Math.min(box.bottom + GAP, innerHeight - height - GAP)}px`;
    tip.style.left = `${Math.max(GAP, Math.min(box.left + box.width / 2 - width / 2, innerWidth - width - GAP))}px`;
  };

  const enter = (from: EventTarget | null) => {
    const next = from instanceof Element ? from.closest<HTMLElement>("[title]") : null;
    if (target && from instanceof Node && target.contains(from) && (!next || next === target || !target.contains(next))) return;
    leave();
    if (!next || next instanceof HTMLIFrameElement || !next.title.trim()) return;
    target = next;
    title = next.title;
    // An icon that only its title names keeps that name while the title is aside.
    named = !next.textContent?.trim() && !next.matches("[aria-label], [aria-labelledby], [alt]");
    if (named) next.setAttribute("aria-label", title);
    next.setAttribute("title", ""); // empty, the browser shows none of its own
    timer = window.setTimeout(show, performance.now() - hiddenAt < WARM_MS ? 0 : WAIT_MS);
  };

  doc.addEventListener("pointerover", (event) => { if (event.pointerType !== "touch") enter(event.target); });
  doc.documentElement.addEventListener("pointerleave", leave);
  doc.addEventListener("focusin", (event) => {
    if (event.target instanceof Element && event.target.matches(":focus-visible")) enter(event.target);
    else leave();
  });
  doc.addEventListener("focusout", leave);
  doc.addEventListener("pointerdown", leave, true);
  doc.addEventListener("keydown", leave, true);
  doc.addEventListener("scroll", leave, true);
}
