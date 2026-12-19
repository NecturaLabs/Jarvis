import { describe, expect, test } from "bun:test";
import katex from "katex";
import { MATH_OPTIONS } from "../src/markdown/math";
import {
  type BlockNode,
  type InlineNode,
  type ListNode,
  inlinePlainText,
  parseReply,
} from "../src/markdown/parse";

/* One test per formatting defect found in the 2026-12-09 audit of real replies (P = parser,
   M = math). Each reply below is shaped like what the model actually writes. */

const fence = "```";

function only(content: string): BlockNode {
  const { blocks } = parseReply(content);
  expect(blocks).toHaveLength(1);
  return blocks[0];
}

function asList(block: BlockNode | undefined): ListNode {
  expect(block?.type).toBe("list");
  return block as ListNode;
}

function inlinesOf(block: BlockNode | undefined): InlineNode[] {
  if (block?.type === "paragraph" || block?.type === "heading") return block.inlines;
  throw new Error(`expected a paragraph or heading, got ${block?.type}`);
}

function textOf(block: BlockNode | undefined): string {
  return inlinePlainText(inlinesOf(block));
}

function mathIn(nodes: InlineNode[]): string[] {
  return nodes.filter((n) => n.type === "math").map((n) => (n.type === "math" ? n.value : ""));
}

describe("lists keep their code, paragraphs and numbering (P1, P2, P3, P12, P13, P16, P17)", () => {
  const steps = [
    "1. Install it:",
    "",
    `   ${fence}bash`,
    "   pip install foo",
    `   ${fence}`,
    "",
    "2. Run it:",
    "",
    `   ${fence}python`,
    "   def f():",
    "       return 1",
    `   ${fence}`,
    "",
    "   Then check the output.",
    "3. Done",
  ].join("\n");

  test("a code block inside a numbered step stays in that step (P1)", () => {
    const list = asList(only(steps));
    expect(list.ordered).toBe(true);
    expect(list.items).toHaveLength(3);
    expect(inlinePlainText(list.items[0].inlines)).toBe("Install it:");
    expect(list.items[0].blocks.map((b) => b.type)).toEqual(["code"]);
    expect(list.items[1].blocks.map((b) => b.type)).toEqual(["code", "paragraph"]);
    expect(textOf(list.items[1].blocks[1])).toBe("Then check the output.");
    expect(inlinePlainText(list.items[2].inlines)).toBe("Done");
  });

  test("code inside a list loses the list's indent, so Copy gives runnable code (P2)", () => {
    const code = asList(only(steps)).items[1].blocks[0];
    expect(code).toEqual({ type: "code", lang: "python", value: "def f():\n    return 1" });
  });

  test("a loose item's indented second paragraph stays in the item (P3)", () => {
    const list = asList(only("- First item\n\n  More about first.\n\n- Second item"));
    expect(list.items).toHaveLength(2);
    expect(inlinePlainText(list.items[0].inlines)).toBe("First item");
    expect(textOf(list.items[0].blocks[0])).toBe("More about first.");
    expect(list.items[1].blocks).toEqual([]);
  });

  test("`1)` markers make a numbered list and keep their start (P12)", () => {
    const list = asList(only("3) three\n4) four"));
    expect(list.ordered).toBe(true);
    expect(list.start).toBe(3);
    expect(list.items.map((i) => inlinePlainText(i.inlines))).toEqual(["three", "four"]);
  });

  test("a new bullet character starts a new list, so a checklist keeps its boxes (P13)", () => {
    const { blocks } = parseReply("- [ ] pack\n- [x] book\n\n* plain\n* items");
    expect(blocks).toHaveLength(2);
    expect(asList(blocks[0]).items.map((i) => i.task)).toEqual([false, true]);
    expect(asList(blocks[0]).items.map((i) => inlinePlainText(i.inlines))).toEqual(["pack", "book"]);
    expect(asList(blocks[1]).items.map((i) => i.task)).toEqual([null, null]);
  });

  test("a lazy continuation line stays in its list item and its quote (P16)", () => {
    const list = asList(only("- item one\ncontinued here\n- item two"));
    expect(list.items).toHaveLength(2);
    expect(list.items[0].inlines.map((n) => n.type)).toEqual(["text", "br", "text"]);
    expect(inlinePlainText(list.items[0].inlines)).toBe("item one continued here");

    const quote = only("> first line\nsecond line");
    expect(quote.type).toBe("blockquote");
    if (quote.type !== "blockquote") return;
    expect(quote.blocks).toHaveLength(1);
    expect(inlinesOf(quote.blocks[0]).map((n) => n.type)).toEqual(["text", "br", "text"]);
  });

  test("• and ◦ bullets become a list (P17)", () => {
    const list = asList(only("• apples\n• pears"));
    expect(list.ordered).toBe(false);
    expect(list.items.map((i) => inlinePlainText(i.inlines))).toEqual(["apples", "pears"]);
    expect(asList(only("◦ one\n◦ two")).items).toHaveLength(2);
  });

  test("bullets inside a code block are left alone", () => {
    const code = only(`${fence}\n• not a list\n${fence}`);
    expect(code).toEqual({ type: "code", lang: "", value: "• not a list" });
  });

  test("a four-space indent is an accident in chat, not a code block", () => {
    expect(only("    just an indented line").type).toBe("paragraph");
  });
});

describe("headings, escapes and entities (P4, P5, P9)", () => {
  test("a trailing # that is part of a word stays in the heading (P4)", () => {
    const heading = only("## Learning C#");
    expect(heading.type).toBe("heading");
    expect(textOf(heading)).toBe("Learning C#");
    expect(textOf(only("## Title ##"))).toBe("Title");
  });

  test("every Markdown escape drops its backslash (P5)", () => {
    const para = only("Costs \\$90, 50\\% off, \\<tag\\>, \\@user, \\*not italic\\*, \\&amp;");
    expect(textOf(para)).toBe("Costs $90, 50% off, <tag>, @user, *not italic*, &amp;");
    expect(mathIn(inlinesOf(para))).toEqual([]);
  });

  test("HTML entities become their characters (P9)", () => {
    expect(inlinesOf(only("a&nbsp;b &amp; &lt;tag&gt; &copy; &mdash; &#8364;"))).toEqual([
      { type: "text", value: "a\u00a0b & <tag> \u00a9 \u2014 \u20ac" },
    ]);
  });
});

describe("dollar amounts and inline math (P6, P7)", () => {
  test.each([
    "Salaries run $50k-$80k per year.",
    "Pick the $5 plan or the $10 one.",
    "It costs $1,000 to $2,000 to fix.",
    "Coffee is $3.50, tea $4.",
    "Budget: $5 - $10 a day",
    "From $2.5M to $3M in a year",
  ])("money is never math: %s (P6)", (reply) => {
    const para = only(reply);
    expect(mathIn(inlinesOf(para))).toEqual([]);
    expect(textOf(para)).toBe(reply);
  });

  test("a single-letter or short term between dollars is math (P7)", () => {
    const para = only("Let $n$ be the count, $x'$ the next one, $2n$ twice, and $x^2$ its square.");
    expect(mathIn(inlinesOf(para))).toEqual(["n", "x'", "2n", "x^2"]);
  });

  test("\\( \\), $$ $$ inline and escaped dollars", () => {
    expect(mathIn(inlinesOf(only("Both \\(a+b\\) and $$c = d$$ inline.")))).toEqual(["a+b", "c = d"]);
    expect(textOf(only("Prices \\$5 and \\$x\\$"))).toBe("Prices $5 and $x$");
  });

  test("display math in $$ and \\[ blocks, one line or many", () => {
    expect(only("$$\nE = mc^2\n$$")).toEqual({ type: "math", value: "E = mc^2" });
    expect(only("\\[ a^2 + b^2 = c^2 \\]")).toEqual({ type: "math", value: "a^2 + b^2 = c^2" });
    expect(only("$$x = 1$$")).toEqual({ type: "math", value: "x = 1" });
  });

  test("a half-streamed math block or code fence marks the tail incomplete", () => {
    expect(parseReply("Here:\n\n$$\n\\frac{a}{").completeTail).toBe(false);
    expect(parseReply(`Here:\n\n${fence}python\nprint(1)`).completeTail).toBe(false);
    expect(parseReply(`Here:\n\n${fence}python\nprint(1)\n${fence}`).completeTail).toBe(true);
  });
});

describe("emphasis and the safe HTML tags (P8, P10)", () => {
  test("bold nested inside italics (P8)", () => {
    const [em] = inlinesOf(only("*italic **bold** inside*"));
    expect(em).toEqual({
      type: "em",
      children: [
        { type: "text", value: "italic " },
        { type: "strong", children: [{ type: "text", value: "bold" }] },
        { type: "text", value: " inside" },
      ],
    });
  });

  test("2*3*4 stays multiplication", () => {
    expect(inlinesOf(only("2*3*4 = 24"))).toEqual([{ type: "text", value: "2*3*4 = 24" }]);
  });

  test("sub, sup, u, mark, kbd and br become formatting (P10)", () => {
    const nodes = inlinesOf(only("H<sub>2</sub>O, E=mc<sup>2</sup>, <u>under</u>, <mark>hi</mark>, <kbd>Ctrl</kbd><br>next"));
    expect(nodes.map((n) => n.type)).toEqual([
      "text", "sub", "text", "sup", "text", "ins", "text", "mark", "text", "kbd", "br", "text",
    ]);
    expect(inlinePlainText(nodes)).toBe("H2O, E=mc2, under, hi, Ctrl next");
  });

  test("any other HTML stays visible text and never becomes markup", () => {
    const reply = '<script>alert(1)</script> <img src=x onerror="alert(1)"> <a href="#top">x</a> <iframe src=about:blank>';
    const para = only(reply);
    expect(textOf(para)).toBe(reply);
    expect(inlinesOf(para).every((n) => n.type === "text")).toBe(true);
  });

  test("only http and https links become links", () => {
    const { blocks, sources } = parseReply("[click](javascript:alert(1)) and [file](file:///etc/passwd)");
    expect(inlinesOf(blocks[0]).some((n) => n.type === "link")).toBe(false);
    expect(sources).toEqual([]);
  });

  test("bare http links are linked, bare domains and emails are not", () => {
    const { sources } = parseReply("See https://example.com/a. Or example.org, or me@example.net.");
    expect(sources.map((s) => s.href)).toEqual(["https://example.com/a"]);
  });
});

describe("footnotes (P11)", () => {
  test("references become numbered links and the notes move to the end", () => {
    const { blocks } = parseReply("Claim one[^a] and two[^b].\n\n[^b]: Second source.\n[^a]: First source.\n\nAfter.");
    expect(blocks.map((b) => b.type)).toEqual(["paragraph", "paragraph", "footnotes"]);
    const refs = inlinesOf(blocks[0]).filter((n) => n.type === "footnoteRef");
    expect(refs).toEqual([
      { type: "footnoteRef", n: 1 },
      { type: "footnoteRef", n: 2 },
    ]);
    const notes = blocks[2];
    if (notes.type !== "footnotes") throw new Error("no footnotes block");
    expect(notes.items.map((i) => [i.n, textOf(i.blocks[0])])).toEqual([
      [1, "First source."],
      [2, "Second source."],
    ]);
  });

  test("a reference without a note stays as written", () => {
    expect(textOf(only("No note[^x] here."))).toBe("No note[^x] here.");
  });
});

describe("tables (P14, P15)", () => {
  test("a one-column table is a table (P14)", () => {
    const table = only("| Name |\n| --- |\n| Ada |\n| Linus |");
    expect(table.type).toBe("table");
    if (table.type !== "table") return;
    expect(table.rawHeaders).toEqual(["Name"]);
    expect(table.rawRows).toEqual([["Ada"], ["Linus"]]);
  });

  test("a pipe inside inline code in a cell stays in the code, escaped or not (P15)", () => {
    const table = only("| Cmd | Use |\n|---|---|\n| `a \\| b` | escaped |\n| `c | d` | bare |");
    if (table.type !== "table") throw new Error("not a table");
    expect(table.rows).toHaveLength(2);
    expect(table.rows[0][0]).toEqual([{ type: "code", value: "a | b" }]);
    expect(table.rows[1][0]).toEqual([{ type: "code", value: "c | d" }]);
    expect(table.rows[1][1]).toEqual([{ type: "text", value: "bare" }]);
  });

  test("column alignment comes from the delimiter row", () => {
    const table = only("| a | b | c |\n|:--|:-:|--:|\n| 1 | 2 | 3 |");
    if (table.type !== "table") throw new Error("not a table");
    expect(table.aligns).toEqual(["left", "center", "right"]);
  });
});

describe("callouts and details", () => {
  test("GitHub alerts and bold-label quotes become callouts", () => {
    const note = only("> [!WARNING]\n> Back up first.");
    expect(note.type).toBe("callout");
    if (note.type === "callout") expect(note.tone).toBe("warn");
    const tip = only("> **Tip:** use a venv.");
    expect(tip.type).toBe("callout");
    if (tip.type === "callout") expect(tip.tone).toBe("tip");
  });

  test.each([
    "<details><summary>Show the **steps**</summary>\n\n1. one\n2. two\n\n</details>",
    "<details open>\n<summary>Show the **steps**</summary>\n\n1. one\n2. two\n</details>",
  ])("<details> with a summary folds its Markdown body: %#", (reply) => {
    const details = only(reply);
    expect(details.type).toBe("details");
    if (details.type !== "details") return;
    expect(inlinePlainText(details.summary)).toBe("Show the steps");
    expect(details.blocks).toHaveLength(1);
    expect(asList(details.blocks[0]).items).toHaveLength(2);
  });
});

describe("math typesetting (M1, M2)", () => {
  const strict = { ...MATH_OPTIONS, throwOnError: true, output: "mathml" as const };
  const mathml = (latex: string) => katex.renderToString(latex, strict);

  test("binomials, vectors, norms, aligned equations, cases and stretchy brackets (M1)", () => {
    expect(mathml("\\binom{n}{k}")).toContain('<mfrac linethickness="0px"><mi>n</mi><mi>k</mi></mfrac>');
    expect(mathml("\\vec{v}")).toContain('<mover accent="true"><mi>v</mi><mo>⃗</mo></mover>');
    expect(mathml("\\|x\\|")).toContain('<mi mathvariant="normal">∥</mi><mi>x</mi><mi mathvariant="normal">∥</mi>');
    const aligned = mathml("\\begin{aligned} a &= b \\\\ c &= d \\end{aligned}");
    expect(aligned).toContain('columnalign="right left"');
    expect(aligned.match(/<mtr>/g)).toHaveLength(2);
    const cases = mathml("\\begin{cases} 1 & x>0 \\\\ 0 & \\text{else} \\end{cases}");
    expect(cases).toContain('<mo fence="true">{</mo><mtable');
    expect(cases).toContain("<mtext>else</mtext>");
    expect(mathml("\\left( \\frac{a}{b} \\right)")).toContain('<mo fence="true">(</mo><mfrac>');
  });

  test("a binary operator after a superscript keeps its spacing (M2)", () => {
    const html = katex.renderToString("ax^2 + bx", { ...MATH_OPTIONS, throwOnError: true, output: "html" });
    expect(html).toContain('<span class="mbin">+</span>');
    expect(html.match(/class="mspace"/g)?.length).toBeGreaterThanOrEqual(2);
  });

  test("half-written math never throws while a reply streams", () => {
    expect(() => katex.renderToString("\\frac{a}{", MATH_OPTIONS)).not.toThrow();
  });
});
