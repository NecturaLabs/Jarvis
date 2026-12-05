import * as React from "react";

/* --- Structured, zero-innerHTML LaTeX Math Parser & React Renderer ------------------ */

export type MathNode =
  | { type: "text"; value: string; variant?: "normal" | "italic" | "bold" | "roman" | "op" }
  | { type: "frac"; num: MathNode[]; den: MathNode[] }
  | { type: "sqrt"; body: MathNode[]; index?: MathNode[] }
  | { type: "script"; base: MathNode; sup?: MathNode[]; sub?: MathNode[] }
  | { type: "accent"; kind: "hat" | "bar" | "vec" | "tilde" | "overline" | "underline"; body: MathNode[] }
  | { type: "matrix"; delim: "(" | "[" | "|" | "{" | ""; rows: MathNode[][][] }
  | { type: "group"; children: MathNode[] };

const SYMBOLS: Record<string, string> = {
  // Uppercase Greek
  Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π",
  Sigma: "Σ", Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  // Lowercase Greek
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ε",
  zeta: "ζ", eta: "η", theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ",
  lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", varpi: "ϖ",
  rho: "ρ", varrho: "ϱ", sigma: "σ", varsigma: "ς", tau: "τ", upsilon: "υ",
  phi: "φ", varphi: "ϕ", chi: "χ", psi: "ψ", omega: "ω",
  // Operators & arithmetic
  times: "×", div: "÷", cdot: "·", pm: "±", mp: "∓", ast: "∗", star: "⋆",
  circ: "∘", bullet: "•", oplus: "⊕", otimes: "⊗", odot: "⊙",
  // Relations
  le: "≤", leq: "≤", ge: "≥", geq: "≥", ne: "≠", neq: "≠",
  approx: "≈", equiv: "≡", sim: "∼", simeq: "≃", cong: "≅", propto: "∝",
  ll: "≪", gg: "≫", perp: "⊥", parallel: "∥", mid: "∣",
  // Arrows
  to: "→", rightarrow: "→", leftarrow: "←", leftrightarrow: "↔",
  Rightarrow: "⇒", Leftarrow: "⇐", Leftrightarrow: "⇔",
  implies: "⇒", iff: "⇔", mapsto: "↦", uparrow: "↑", downarrow: "↓",
  // Calculus & big operators
  sum: "∑", prod: "∏", int: "∫", iint: "∬", iiint: "∭", oint: "∮",
  partial: "∂", nabla: "∇", infty: "∞",
  // Sets & logic
  in: "∈", notin: "∉", ni: "∋", subset: "⊂", supset: "⊃",
  subseteq: "⊆", supseteq: "⊇", cup: "∪", cap: "∩", setminus: "∖",
  emptyset: "∅", varnothing: "∅",
  forall: "∀", exists: "∃", nexists: "∄", neg: "¬", lnot: "¬",
  land: "∧", wedge: "∧", lor: "∨", vee: "∨", therefore: "∴", because: "∵",
  // Misc
  degree: "°", angle: "∠", triangle: "△", prime: "′",
  ldots: "…", dots: "…", cdots: "⋯", vdots: "⋮", ddots: "⋱",
  hbar: "ℏ", ell: "ℓ", Re: "ℜ", Im: "ℑ", aleph: "ℵ",
  lfloor: "⌊", rfloor: "⌋", lceil: "⌈", rceil: "⌉", langle: "⟨", rangle: "⟩",
  quad: " ", qquad: "  ", ",": " ", ";": " ", ":": " ", "!": "",
  "{": "{", "}": "}", "%": "%", "&": "&", "#": "#", "_": "_", "$": "$",
};

const OPERATORS = new Set([
  "sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan",
  "sinh", "cosh", "tanh", "log", "ln", "exp", "lim", "limsup", "liminf",
  "min", "max", "sup", "inf", "arg", "det", "dim", "gcd", "ker", "Pr", "mod", "deg",
]);

const BLACKBOARD: Record<string, string> = {
  A: "𝔸", B: "𝔹", C: "ℂ", D: "𝔻", E: "𝔼", F: "𝔽", G: "𝔾", H: "ℍ",
  I: "𝕀", J: "𝕁", K: "𝕂", L: "𝕃", M: "𝕄", N: "ℕ", O: "𝕆", P: "ℙ",
  Q: "ℚ", R: "ℝ", S: "𝕊", T: "𝕋", U: "𝕌", V: "𝕍", W: "𝕎", X: "𝕏",
  Y: "𝕐", Z: "ℤ",
};

const MATRIX_DELIMS: Record<string, "(" | "[" | "|" | "{" | ""> = {
  pmatrix: "(",
  bmatrix: "[",
  vmatrix: "|",
  Bmatrix: "{",
  cases: "{",
  matrix: "",
  aligned: "",
  align: "",
};

const MAX_MATH_DEPTH = 14;

function readBalancedGroup(src: string, start: number, open = "{", close = "}"): { content: string; next: number } | null {
  if (src[start] !== open) return null;
  let depth = 0;
  for (let i = start; i < src.length; i++) {
    if (src[i] === "\\") {
      i++;
      continue;
    }
    if (src[i] === open) depth++;
    else if (src[i] === close) {
      depth--;
      if (depth === 0) {
        return { content: src.slice(start + 1, i), next: i + 1 };
      }
    }
  }
  return { content: src.slice(start + 1), next: src.length };
}

function skipSpaces(src: string, pos: number): number {
  let i = pos;
  while (i < src.length && /\s/.test(src[i])) i++;
  return i;
}

function readSingleArg(src: string, start: number, depth: number): { nodes: MathNode[]; next: number } {
  const pos = skipSpaces(src, start);
  if (pos >= src.length) return { nodes: [], next: pos };
  if (src[pos] === "{") {
    const grp = readBalancedGroup(src, pos);
    if (grp) {
      return { nodes: parseMathAst(grp.content, depth + 1), next: grp.next };
    }
  }
  if (src[pos] === "\\") {
    const single = parseOneToken(src, pos, depth + 1);
    return { nodes: single.node ? [single.node] : [], next: single.next };
  }
  return { nodes: [{ type: "text", value: src[pos] }], next: pos + 1 };
}

function parseOneToken(
  src: string,
  start: number,
  depth: number,
): { node: MathNode | null; next: number } {
  if (depth > MAX_MATH_DEPTH) {
    return { node: { type: "text", value: src.slice(start) }, next: src.length };
  }
  const ch = src[start];
  if (ch === "{") {
    const grp = readBalancedGroup(src, start);
    if (grp) {
      return {
        node: { type: "group", children: parseMathAst(grp.content, depth + 1) },
        next: grp.next,
      };
    }
  }
  if (ch === "\\") {
    const rest = src.slice(start + 1);
    // Line break inside math
    if (rest.startsWith("\\")) {
      return { node: { type: "text", value: " " }, next: start + 2 };
    }
    const cmdMatch = rest.match(/^([a-zA-Z]+|[^a-zA-Z\s])/);
    if (!cmdMatch) return { node: null, next: start + 1 };
    const cmd = cmdMatch[1];
    let pos = start + 1 + cmd.length;

    // \left and \right sizing prefixes: emit the delimiter itself
    if (cmd === "left" || cmd === "right" || cmd === "big" || cmd === "Big" || cmd === "bigg" || cmd === "Bigg") {
      pos = skipSpaces(src, pos);
      if (src[pos] === ".") return { node: null, next: pos + 1 };
      if (src[pos] === "\\") {
        const delim = parseOneToken(src, pos, depth + 1);
        return delim;
      }
      if (pos < src.length) {
        return { node: { type: "text", value: src[pos] }, next: pos + 1 };
      }
      return { node: null, next: pos };
    }

    if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac") {
      const num = readSingleArg(src, pos, depth);
      const den = readSingleArg(src, num.next, depth);
      return { node: { type: "frac", num: num.nodes, den: den.nodes }, next: den.next };
    }

    if (cmd === "sqrt") {
      pos = skipSpaces(src, pos);
      let index: MathNode[] | undefined;
      if (src[pos] === "[") {
        const opt = readBalancedGroup(src, pos, "[", "]");
        if (opt) {
          index = parseMathAst(opt.content, depth + 1);
          pos = opt.next;
        }
      }
      const body = readSingleArg(src, pos, depth);
      return { node: { type: "sqrt", body: body.nodes, index }, next: body.next };
    }

    if (cmd === "text" || cmd === "textrm" || cmd === "mathrm" || cmd === "operatorname") {
      const arg = readBalancedGroup(src, skipSpaces(src, pos));
      if (arg) {
        return { node: { type: "text", value: arg.content, variant: "roman" }, next: arg.next };
      }
    }

    if (cmd === "mathbf" || cmd === "boldsymbol" || cmd === "textbf") {
      const arg = readBalancedGroup(src, skipSpaces(src, pos));
      if (arg) {
        return { node: { type: "text", value: arg.content, variant: "bold" }, next: arg.next };
      }
    }

    if (cmd === "mathbb") {
      const arg = readBalancedGroup(src, skipSpaces(src, pos));
      if (arg) {
        const mapped = Array.from(arg.content)
          .map((c) => BLACKBOARD[c] ?? c)
          .join("");
        return { node: { type: "text", value: mapped, variant: "roman" }, next: arg.next };
      }
    }

    if (cmd === "hat" || cmd === "bar" || cmd === "vec" || cmd === "tilde" || cmd === "overline" || cmd === "underline") {
      const body = readSingleArg(src, pos, depth);
      return { node: { type: "accent", kind: cmd, body: body.nodes }, next: body.next };
    }

    if (cmd === "begin") {
      const env = readBalancedGroup(src, skipSpaces(src, pos));
      if (env) {
        const envName = env.content.trim().replace(/\*$/, "");
        const endTag = `\\end{${env.content}}`;
        const endIdx = src.indexOf(endTag, env.next);
        if (endIdx !== -1 && envName in MATRIX_DELIMS) {
          const body = src.slice(env.next, endIdx).trim();
          const rows = body
            .split(/\\\\/)
            .map((row) => row.trim())
            .filter((row) => row.length > 0)
            .map((row) => row.split("&").map((cell) => parseMathAst(cell.trim(), depth + 1)));
          return {
            node: { type: "matrix", delim: MATRIX_DELIMS[envName], rows },
            next: endIdx + endTag.length,
          };
        }
      }
    }

    if (cmd in SYMBOLS) {
      return { node: { type: "text", value: SYMBOLS[cmd] }, next: pos };
    }
    if (OPERATORS.has(cmd)) {
      return { node: { type: "text", value: cmd, variant: "op" }, next: pos };
    }
    // Unknown command: keep readable name without leading backslash
    return { node: { type: "text", value: cmd, variant: "roman" }, next: pos };
  }

  // Regular character or punctuation
  if (ch === "-") return { node: { type: "text", value: "−" }, next: start + 1 };
  if (ch === "~") return { node: { type: "text", value: "\u00A0" }, next: start + 1 };
  if (/[a-zA-Z]/.test(ch)) {
    return { node: { type: "text", value: ch, variant: "italic" }, next: start + 1 };
  }
  return { node: { type: "text", value: ch }, next: start + 1 };
}

export function parseMathAst(raw: string, depth = 0): MathNode[] {
  const src = String(raw || "").trim();
  if (!src) return [];
  if (depth > MAX_MATH_DEPTH) return [{ type: "text", value: src }];

  const out: MathNode[] = [];
  let i = 0;

  while (i < src.length) {
    if (/\s/.test(src[i])) {
      // Preserve single spacing around operators/words while collapsing runs
      let j = i;
      while (j < src.length && /\s/.test(src[j])) j++;
      if (out.length > 0 && j < src.length) {
        const last = out[out.length - 1];
        if (!(last.type === "text" && last.value.endsWith(" "))) {
          out.push({ type: "text", value: " " });
        }
      }
      i = j;
      continue;
    }

    if (src[i] === "^" || src[i] === "_") {
      // Attach script to previous non-space node
      let prevIdx = out.length - 1;
      const lastOut = prevIdx >= 0 ? out[prevIdx] : undefined;
      if (lastOut && lastOut.type === "text" && lastOut.value === " ") {
        out.pop();
        prevIdx--;
      }
      const base: MathNode =
        prevIdx >= 0 ? out.pop()! : { type: "text", value: "" };
      let sup: MathNode[] | undefined;
      let sub: MathNode[] | undefined;
      if (base.type === "script") {
        sup = base.sup;
        sub = base.sub;
      }
      const actualBase = base.type === "script" ? base.base : base;

      while (i < src.length && (src[i] === "^" || src[i] === "_")) {
        const kind = src[i];
        const arg = readSingleArg(src, i + 1, depth);
        if (kind === "^") sup = arg.nodes;
        else sub = arg.nodes;
        i = skipSpaces(src, arg.next);
      }
      out.push({ type: "script", base: actualBase, sup, sub });
      continue;
    }

    const parsed = parseOneToken(src, i, depth);
    if (parsed.node) out.push(parsed.node);
    i = parsed.next > i ? parsed.next : i + 1;
  }

  return out;
}

const ACCENT_MARKS: Record<"hat" | "bar" | "vec" | "tilde", string> = {
  hat: "̂",
  bar: "̄",
  vec: "⃗",
  tilde: "̃",
};

function renderMathNodes(nodes: MathNode[], keyPrefix = "m"): React.ReactNode {
  return nodes.map((node, idx) => {
    const key = `${keyPrefix}-${idx}`;
    switch (node.type) {
      case "text":
        if (node.variant === "italic") {
          return <span key={key} className="italic">{node.value}</span>;
        }
        if (node.variant === "bold") {
          return <strong key={key} className="font-semibold not-italic">{node.value}</strong>;
        }
        if (node.variant === "op") {
          return <span key={key} className="not-italic px-[0.06em]">{node.value}</span>;
        }
        if (node.variant === "roman") {
          return <span key={key} className="not-italic">{node.value}</span>;
        }
        return <React.Fragment key={key}>{node.value}</React.Fragment>;

      case "group":
        return <React.Fragment key={key}>{renderMathNodes(node.children, key)}</React.Fragment>;

      case "frac":
        return (
          <span
            key={key}
            className="mx-[0.18em] inline-flex flex-col items-center align-middle text-[0.86em] leading-[1.15]"
          >
            <span className="border-b border-current px-[0.22em] pb-[0.08em]">
              {renderMathNodes(node.num, `${key}-n`)}
            </span>
            <span className="px-[0.22em] pt-[0.08em]">
              {renderMathNodes(node.den, `${key}-d`)}
            </span>
          </span>
        );

      case "sqrt":
        return (
          <span key={key} className="inline-flex items-baseline">
            {node.index ? (
              <sup className="mr-[-0.18em] text-[0.65em] leading-none">
                {renderMathNodes(node.index, `${key}-idx`)}
              </sup>
            ) : null}
            <span aria-hidden="true" className="select-none pr-[0.06em]">√</span>
            <span className="border-t border-current px-[0.14em] pt-[0.04em]">
              {renderMathNodes(node.body, `${key}-b`)}
            </span>
          </span>
        );

      case "script":
        return (
          <span key={key} className="inline-flex items-baseline">
            <span>{renderMathNodes([node.base], `${key}-base`)}</span>
            {node.sup && node.sub ? (
              <span className="inline-flex flex-col text-[0.72em] leading-[1.05] align-middle ml-[0.04em]">
                <span>{renderMathNodes(node.sup, `${key}-sup`)}</span>
                <span>{renderMathNodes(node.sub, `${key}-sub`)}</span>
              </span>
            ) : node.sup ? (
              <sup className="text-[0.74em] leading-none ml-[0.03em]">
                {renderMathNodes(node.sup, `${key}-sup`)}
              </sup>
            ) : node.sub ? (
              <sub className="text-[0.74em] leading-none ml-[0.03em]">
                {renderMathNodes(node.sub, `${key}-sub`)}
              </sub>
            ) : null}
          </span>
        );

      case "accent":
        if (node.kind === "overline") {
          return (
            <span key={key} className="border-t border-current px-[0.08em]">
              {renderMathNodes(node.body, `${key}-a`)}
            </span>
          );
        }
        if (node.kind === "underline") {
          return (
            <span key={key} className="border-b border-current px-[0.08em]">
              {renderMathNodes(node.body, `${key}-a`)}
            </span>
          );
        }
        if (node.body.length === 1 && node.body[0].type === "text" && node.body[0].value.length === 1) {
          return (
            <span key={key} className="italic">
              {node.body[0].value}
              {ACCENT_MARKS[node.kind]}
            </span>
          );
        }
        return (
          <span key={key} className="border-t border-current px-[0.08em]">
            {renderMathNodes(node.body, `${key}-a`)}
          </span>
        );

      case "matrix": {
        const left = node.delim;
        const right =
          left === "(" ? ")" : left === "[" ? "]" : left === "|" ? "|" : left === "{" ? "" : "";
        return (
          <span key={key} className="inline-flex items-center gap-1 align-middle">
            {left ? (
              <span aria-hidden="true" className="text-[1.45em] font-light leading-none opacity-80">
                {left}
              </span>
            ) : null}
            <span className="inline-grid gap-y-1">
              {node.rows.map((row, ri) => (
                <span key={ri} className="inline-flex items-baseline gap-x-3">
                  {row.map((cell, ci) => (
                    <span key={ci} className="text-center">
                      {renderMathNodes(cell, `${key}-r${ri}c${ci}`)}
                    </span>
                  ))}
                </span>
              ))}
            </span>
            {right ? (
              <span aria-hidden="true" className="text-[1.45em] font-light leading-none opacity-80">
                {right}
              </span>
            ) : null}
          </span>
        );
      }
    }
  });
}

export const MathExpression = React.memo(function MathExpression({
  latex,
  display = false,
}: {
  latex: string;
  display?: boolean;
}) {
  const ast = React.useMemo(() => parseMathAst(latex), [latex]);
  return (
    <span
      dir="ltr"
      translate="no"
      className={display ? "inline-block font-serif text-[1.06em] tracking-[0.01em]" : "font-serif text-[0.98em]"}
    >
      {renderMathNodes(ast)}
    </span>
  );
});
