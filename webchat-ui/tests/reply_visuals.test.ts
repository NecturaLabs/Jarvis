import { describe, expect, test } from "bun:test";
import { parseChartSpec } from "../src/components/ChartCard";
import { parseMermaid } from "../src/components/MermaidDiagram";
import {
  highlightLines,
  isDiagramCodeBlock,
  shouldShowLineNumbers,
} from "../src/markdown/highlight";
import katex from "katex";
import { MATH_OPTIONS } from "../src/markdown/math";
import { inlinePlainText, parseInlines, parseReply } from "../src/markdown/parse";

describe("markdown parser fixes", () => {
  test("renders Markdown images without stray ! and never emits raw image fetches", () => {
    const parsed = parseReply("Look at ![Mars rover](https://example.com/mars.jpg \"Rover\") and ![local](./pic.png).");
    expect(parsed.blocks).toHaveLength(1);
    const para = parsed.blocks[0];
    expect(para.type).toBe("paragraph");
    if (para.type !== "paragraph") return;
    expect(inlinePlainText(para.inlines)).toBe("Look at Mars rover and local.");
    const link = para.inlines.find((n) => n.type === "link");
    expect(link).toBeDefined();
    if (link?.type === "link") {
      expect(link.isImageRef).toBe(true);
      expect(link.href).toBe("https://example.com/mars.jpg");
      expect(link.title).toBe("Rover");
    }
    expect(parsed.sources.map((s) => s.href)).toEqual(["https://example.com/mars.jpg"]);
  });

  test("preserves titled links, autolinks, and case-insensitive bare URLs", () => {
    const parsed = parseReply(
      'Read [Docs](https://docs.example.com/guide "Guide"), <https://auto.example.com>, or HTTPS://UPPER.example.com/page.',
    );
    expect(parsed.sources.map((s) => s.href)).toEqual([
      "https://docs.example.com/guide",
      "https://auto.example.com/",
      "https://upper.example.com/page",
    ]);
  });

  test("parses fenced code info strings and fences inside blockquotes/callouts", () => {
    const md = [
      '```python title="app.py"',
      "print('hi')",
      "```",
      "",
      "> [!TIP]",
      "> ```bash",
      "> echo ok",
      "> ```",
    ].join("\n");
    const parsed = parseReply(md);
    expect(parsed.blocks[0]).toEqual({
      type: "code",
      lang: "python",
      meta: 'title="app.py"',
      value: "print('hi')",
    });
    expect(parsed.blocks[1].type).toBe("callout");
    if (parsed.blocks[1].type === "callout") {
      expect(parsed.blocks[1].blocks[0]).toEqual({
        type: "code",
        lang: "bash",
        value: "echo ok",
      });
    }
  });

  test("keeps indented continuation lines inside list items", () => {
    const md = [
      "1. First step starts here",
      "   and continues on line two.",
      "2. Second step.",
    ].join("\n");
    const parsed = parseReply(md);
    expect(parsed.blocks).toHaveLength(1);
    const list = parsed.blocks[0];
    expect(list.type).toBe("list");
    if (list.type === "list") {
      expect(list.ordered).toBe(true);
      expect(list.items).toHaveLength(2);
      expect(inlinePlainText(list.items[0].inlines)).toBe("First step starts here and continues on line two.");
    }
  });

  test("parses single-line and bracket math while preserving currency and ranges", () => {
    const currency = parseInlines("Tickets cost $5-$10 or between $10 and $20 (total $1,200.50).");
    expect(currency.some((n) => n.type === "math")).toBe(false);

    const inlineMath = parseInlines("Euler: $e^{i\\pi} + 1 = 0$ and \\(f(x) = x^2\\).");
    const mathNodes = inlineMath.filter((n) => n.type === "math");
    expect(mathNodes).toEqual([
      { type: "math", value: "e^{i\\pi} + 1 = 0" },
      { type: "math", value: "f(x) = x^2" },
    ]);

    const display = parseReply("$$E = mc^2$$\n\n\\[a^2 + b^2 = c^2\\]");
    expect(display.blocks).toEqual([
      { type: "math", value: "E = mc^2" },
      { type: "math", value: "a^2 + b^2 = c^2" },
    ]);
  });

  test("handles code pipes, <br>, single-dash separators, and source extraction in tables", () => {
    const md = [
      "| Expr | Link |",
      "| - | -: |",
      "| `a | b`<br>bit OR | [Spec](https://spec.example.com) |",
    ].join("\n");
    const parsed = parseReply(md);
    expect(parsed.blocks).toHaveLength(1);
    const table = parsed.blocks[0];
    expect(table.type).toBe("table");
    if (table.type === "table") {
      expect(table.aligns).toEqual(["left", "right"]);
      expect(table.rows).toHaveLength(1);
      expect(inlinePlainText(table.rows[0][0])).toBe("a | b bit OR");
      expect(inlinePlainText(table.rows[0][1])).toBe("Spec");
      expect(table.rows[0][0].some((n) => n.type === "br")).toBe(true);
    }
    expect(parsed.sources.map((s) => s.href)).toEqual(["https://spec.example.com/"]);
  });

  test("avoids italicizing multiplication and supports color swatches, kbd, and details", () => {
    const mult = parseInlines("2*3*4 = 24");
    expect(mult.some((n) => n.type === "em")).toBe(false);

    const rich = parseInlines("Press <kbd>Ctrl</kbd> and use `#4cc38a`.");
    expect(rich.find((n) => n.type === "kbd")).toEqual({ type: "kbd", value: "Ctrl" });
    expect(rich.find((n) => n.type === "code")).toEqual({
      type: "code",
      value: "#4cc38a",
      color: "#4cc38a",
    });

    const details = parseReply("<details>\n<summary>More info</summary>\n\nHidden body.\n</details>");
    expect(details.blocks).toHaveLength(1);
    expect(details.blocks[0].type).toBe("details");
  });
});

describe("syntax highlighter & diagram detection", () => {
  test("tracks multi-line block comments and Python docstrings across lines", () => {
    const js = highlightLines("/* start\nstill comment\nend */ const x = 1;", "ts");
    expect(js[1]).toEqual([{ cls: "cmt", text: "still comment" }]);
    expect(js[2][0]).toEqual({ cls: "cmt", text: "end */" });

    const py = highlightLines('"""doc\nline two\n"""\nx = 1', "python");
    expect(py[1]).toEqual([{ cls: "str", text: "line two" }]);
  });

  test("detects box-drawing diagrams and omits misleading line numbers", () => {
    expect(isDiagramCodeBlock("ascii", "A -> B")).toBe(true);
    expect(isDiagramCodeBlock("", "┌──┐\n│hi│\n└──┘")).toBe(true);
    expect(shouldShowLineNumbers("diff", 10, false)).toBe(false);
    expect(shouldShowLineNumbers("ascii", 10, true)).toBe(false);
    expect(shouldShowLineNumbers("python", 5, false)).toBe(true);
  });
});

describe("math typesetting", () => {
  // KaTeX replaced the hand-written math renderer; these are the same formulas the old test parsed.
  test("typesets nested fractions, radicals, scripts, blackboard bold, and matrices", () => {
    const strict = { ...MATH_OPTIONS, throwOnError: true };
    const frac = katex.renderToString("\\frac{1}{\\sqrt{x_i^2 + 1}} \\in \\mathbb{R}", strict);
    expect(frac).toContain("<mfrac>");
    expect(frac).toContain("<msqrt>");
    expect(frac).toContain("<msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup>");
    expect(frac).toContain('<mi mathvariant="double-struck">R</mi>');
    const mat = katex.renderToString("\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}", strict);
    expect(mat).toContain("<mtable");
    expect(mat.match(/<mtr>/g)).toHaveLength(2);
  });
});

describe("chart spec parser", () => {
  test("accepts bar, hbar, line, donut, scatter, and data shorthand", () => {
    const bar = parseChartSpec(
      JSON.stringify({
        type: "bar",
        title: "Revenue",
        unit: "$",
        labels: ["Q1", "Q2"],
        series: [{ name: "2026", values: [100, 150] }],
      }),
    );
    expect(bar?.type).toBe("bar");
    expect(bar?.unitPosition).toBe("prefix");

    const shorthand = parseChartSpec(
      JSON.stringify({
        type: "horizontal-bar",
        data: [
          { label: "Alpha", value: 42 },
          { label: "Beta", value: 84 },
        ],
      }),
    );
    expect(shorthand?.type).toBe("hbar");
    expect(shorthand?.labels).toEqual(["Alpha", "Beta"]);

    const scatter = parseChartSpec(
      JSON.stringify({
        type: "scatter",
        series: [{ name: "Runs", points: [{ x: 1, y: 2 }, { x: 3, y: 4 }] }],
      }),
    );
    expect(scatter?.scatterSeries?.[0].points).toHaveLength(2);
  });

  test("rejects malformed or empty chart specs safely", () => {
    expect(parseChartSpec("not json")).toBeNull();
    expect(parseChartSpec(JSON.stringify({ type: "unknown", labels: ["A"], values: [1] }))).toBeNull();
    expect(parseChartSpec(JSON.stringify({ type: "donut", labels: ["A"], values: [0] }))).toBeNull();
  });
});

describe("mermaid parser", () => {
  test("parses flowcharts with shapes, subgraphs, chained edges, and cycles", () => {
    const model = parseMermaid(`
      flowchart LR
      subgraph API
        A([Client]) --> B{Auth?}
      end
      B -->|Yes| C[(DB)]
      B -.->|No| A
    `);
    expect(model?.kind).toBe("flowchart");
    if (model?.kind === "flowchart") {
      expect(model.direction).toBe("LR");
      expect(model.nodes.map((n) => n.shape)).toEqual(["stadium", "diamond", "cylinder"]);
      expect(model.edges).toHaveLength(3);
      expect(model.subgraphs).toHaveLength(1);
    }
  });

  test("parses sequence, state, pie, and timeline diagrams", () => {
    const seq = parseMermaid(`
      sequenceDiagram
      actor U as User
      participant S as Server
      U->>S: Request
      Note right of S: Process
      S-->>U: Response
    `);
    expect(seq?.kind).toBe("sequence");
    if (seq?.kind === "sequence") {
      expect(seq.participants).toHaveLength(2);
      expect(seq.steps).toHaveLength(3);
    }

    const state = parseMermaid(`
      stateDiagram-v2
      [*] --> Idle
      Idle --> Running : start
      Running --> [*]
    `);
    expect(state?.kind).toBe("flowchart");

    const pie = parseMermaid(`
      pie title Market Share
      "A" : 60
      "B" : 40
    `);
    expect(pie?.kind).toBe("pie");

    const timeline = parseMermaid(`
      timeline
      title Release Plan
      section Phase 1
      Week 1 : Audit : Fix parser
      Week 2 : Ship visuals
    `);
    expect(timeline?.kind).toBe("timeline");

    expect(parseMermaid("classDiagram\nClassA <|-- ClassB")).toBeNull();
  });
});
