import * as React from "react";
import type { KatexOptions } from "katex";

/* KaTeX typesets LaTeX by building DOM nodes itself (no HTML string is injected), so the page's
   strict Content-Security-Policy holds. Trust-gated commands such as \href and \includegraphics
   stay off. Half-written math while a reply streams renders in the muted colour instead of failing. */
export const MATH_OPTIONS: KatexOptions = {
  throwOnError: false,
  errorColor: "var(--muted)",
  strict: "ignore",
  trust: false,
  maxSize: 20,
  maxExpand: 500,
  output: "htmlAndMathml",
};

type Katex = (typeof import("katex"))["default"];

/* KaTeX is a third of a megabyte of script that few replies need, so it is its own file, fetched the
   first time a reply holds math. Until it arrives (or if it cannot be fetched) the LaTeX source shows. */
let katexModule: Katex | null = null;
let katexLoad: Promise<Katex> | null = null;

export function loadKatex(): Promise<Katex> {
  katexLoad ??= import("katex").then(
    (mod) => (katexModule = mod.default),
    (error: unknown) => {
      katexLoad = null; // a later reply may try again, for example after a dropped connection
      throw error;
    },
  );
  return katexLoad;
}

export const MathExpression = React.memo(function MathExpression({
  latex,
  display = false,
}: {
  latex: string;
  display?: boolean;
}) {
  const ref = React.useRef<HTMLSpanElement>(null);
  const [katex, setKatex] = React.useState<Katex | null>(() => katexModule);
  React.useEffect(() => {
    if (katex) return;
    let live = true;
    loadKatex().then(
      (mod) => live && setKatex(() => mod),
      () => {},
    );
    return () => {
      live = false;
    };
  }, [katex]);
  React.useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (!katex) {
      el.textContent = latex;
      return;
    }
    try {
      katex.render(latex, el, { ...MATH_OPTIONS, displayMode: display });
    } catch {
      el.textContent = latex;
    }
  }, [katex, latex, display]);
  const classes = [display ? "block" : "", katex ? "" : "font-mono text-[0.92em] text-muted"].filter(Boolean);
  return <span ref={ref} dir="ltr" translate="no" className={classes.join(" ") || undefined} />;
});
