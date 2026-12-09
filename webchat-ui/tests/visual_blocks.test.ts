import { describe, expect, test } from "bun:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ChartCard, ChartPlot, chartWidth, parseChartSpec } from "../src/components/ChartCard";
import {
  type FlowchartModel,
  layoutFlowchart,
  MermaidDiagramCard,
  MermaidSourceCard,
  mermaidSourceType,
  parseMermaid,
  scrollCue,
} from "../src/components/MermaidDiagram";
import {
  highlightLines,
  isDiagramCodeBlock,
  shouldShowLineNumbers,
} from "../src/markdown/highlight";

function flow(source: string): FlowchartModel {
  const model = parseMermaid(source);
  if (model?.kind !== "flowchart") throw new Error(`not a flowchart: ${model?.kind ?? "null"}`);
  return model;
}

const links = (model: FlowchartModel) =>
  model.edges.map((e) => [e.from, e.to, e.label ?? ""].join(" "));

const labelOf = (model: FlowchartModel, id: string) => model.nodes.find((n) => n.id === id)?.label;

function render(source: string): string {
  const model = parseMermaid(source);
  if (!model) throw new Error("not parsed");
  return renderToStaticMarkup(createElement(MermaidDiagramCard, { model, rawSource: source }));
}

function chartHtml(spec: object): string {
  const parsed = parseChartSpec(JSON.stringify(spec));
  if (!parsed) throw new Error("not parsed");
  return renderToStaticMarkup(createElement(ChartCard, { spec: parsed, rawSource: "{}" }));
}

const svgTexts = (html: string) =>
  [...html.matchAll(/<text\b[^>]*>(.*?)<\/text>/g)].map((m) => m[1].replace(/<[^>]+>/g, ""));

const WIDE_FLOW = `flowchart LR
    A[Browser] -->|HTTPS| B(Cloudflare tunnel)
    B --> C{Signed in?}
    C -->|yes| D[Chat service]
    C -->|no| E[Sign-in page]
    D --> F[(SQLite)]
    D --> G[[Strata model]]`;

const WIDE_SEQUENCE = `sequenceDiagram
    participant U as User
    participant P as Page
    participant A as API
    participant D as Database
    U->>P: Click "Sign in"
    P->>A: GET /auth
    A->>D: Look up`;

const STATES = `stateDiagram-v2
    [*] --> Idle
    Idle --> Listening: wake word
    Listening --> Thinking: speech ends
    Thinking --> Speaking
    Speaking --> Idle
    Speaking --> Listening: follow-up`;

describe("D1 diagram text is never shrunk much", () => {
  for (const [name, source] of [
    ["flowchart", WIDE_FLOW],
    ["sequence diagram", WIDE_SEQUENCE],
  ]) {
    test(`a wide ${name} keeps at least 90% of its design width`, () => {
      const svg = render(source).match(/<svg[^>]*role="img"[^>]*>/)?.[0] ?? "";
      const width = Number(svg.match(/viewBox="0 0 (\d+) /)?.[1]);
      const minWidth = Number(svg.match(/min-width:(\d+)px/)?.[1]);
      expect(width).toBeGreaterThan(600);
      expect(minWidth).toBeGreaterThanOrEqual(Math.floor(width * 0.9));
      expect(svg).not.toContain("max-height");
    });
  }

  test("says which side still has something to scroll to", () => {
    expect(scrollCue(0, 300, 300)).toEqual({ left: false, right: false });
    expect(scrollCue(0, 300, 800)).toEqual({ left: false, right: true });
    expect(scrollCue(200, 300, 800)).toEqual({ left: true, right: true });
    expect(scrollCue(500, 300, 800)).toEqual({ left: true, right: false });
  });
});

describe("D2 flowchart edge forms", () => {
  test("keeps both branches of inline labels with quoted targets", () => {
    const model = flow(`graph TD
      start((Start)) --> check{"Is it > 10?"}
      check -- Yes --> big["Big & bold"]
      check -- No --> small[Small]`);
    expect(links(model)).toEqual(["start check ", "check big Yes", "check small No"]);
    expect(labelOf(model, "big")).toBe("Big & bold");
    expect(labelOf(model, "check")).toBe("Is it > 10?");
  });

  test("reads every common connector", () => {
    const model = flow(`flowchart LR
      a --> b
      b --- c
      c -.-> d
      d ==> e
      e --o f
      f --x g
      g <--> h
      h -->|pipe| i
      i -- spaced text --> j
      j -. dotted text .-> k
      k == thick text ==> l
      l--tight-->m
      m ---> n
      n -- open --- o
      o o--o p
      p x--x q`);
    expect(links(model)).toEqual([
      "a b ",
      "b c ",
      "c d ",
      "d e ",
      "e f ",
      "f g ",
      "g h ",
      "h i pipe",
      "i j spaced text",
      "j k dotted text",
      "k l thick text",
      "l m tight",
      "m n ",
      "n o open",
      "o p ",
      "p q ",
    ]);
    const [solid, open, dotted, thick, circle, cross, both] = model.edges;
    expect([solid.style, solid.arrow]).toEqual(["solid", true]);
    expect([open.style, open.arrow]).toEqual(["solid", false]);
    expect(dotted.style).toBe("dashed");
    expect(thick.style).toBe("thick");
    expect(circle.head).toBe("circle");
    expect(cross.head).toBe("cross");
    expect(both.bidirectional).toBe(true);
    expect(model.nodes).toHaveLength(17);
  });

  test("reads chains, groups, and ids with dashes and underscores", () => {
    const model = flow(`flowchart TD
      api-gateway --> auth_service --> user-db
      A & B --> C & D;`);
    expect(links(model)).toEqual([
      "api-gateway auth_service ",
      "auth_service user-db ",
      "A C ",
      "A D ",
      "B C ",
      "B D ",
    ]);
  });

  test("keeps punctuation inside labels", () => {
    const model = flow(`flowchart TD
      A["x < y; (z) & w"] -->|"a | b"| B[Call run(now)]
      B --> C("50%% [off]")
      C --> D[/etc/hosts]
      D --> E[(optional) step]
      E --> F["Say #quot;hi#quot;"]`);
    expect(labelOf(model, "A")).toBe("x < y; (z) & w");
    expect(model.edges[0].label).toBe("a | b");
    expect(labelOf(model, "B")).toBe("Call run(now)");
    expect(labelOf(model, "C")).toBe("50%% [off]");
    expect(labelOf(model, "D")).toBe("/etc/hosts");
    expect(labelOf(model, "E")).toBe("(optional) step");
    expect(labelOf(model, "F")).toBe('Say "hi"');
    expect(model.edges).toHaveLength(5);
  });

  test("ignores styling without losing edges", () => {
    const model = flow(`flowchart LR
      %% a comment
      classDef hot fill:#f00,stroke:#333;
      A:::hot --> B[Two]:::hot %% trailing comment
      class A,B hot
      style A fill:#fff
      linkStyle 0 stroke:#000
      click A "https://example.com" "tip"
      accTitle: A title
      classDef cold fill:#00f; B --> C`);
    expect(links(model)).toEqual(["A B ", "B C "]);
    expect(model.nodes.map((n) => n.id)).toEqual(["A", "B", "C"]);
  });

  test("reads subgraph titles with spaces and statements on the header line", () => {
    const model = flow(`graph TD; A-->B;
      subgraph "Back end"
        B-->C
      end
      subgraph store [Data store]
        D
      end`);
    expect(links(model)).toEqual(["A B ", "B C "]);
    expect(model.subgraphs.map((s) => s.title)).toEqual(["Back end", "Data store"]);
  });

  test("shows the source rather than a diagram with a line missing", () => {
    expect(parseMermaid("flowchart TD\nA --> B\nB ??? C\nC --> D")).toBeNull();
  });

  test("keeps drawing while the last line is still arriving", () => {
    for (const tail of ["B -", "B -->", "B -- Ye", 'B --> C["Half', "B -->|ha", "B --> C{x", "B &"]) {
      expect(links(flow(`flowchart TD\nA --> B\n${tail}`))).toEqual(["A B "]);
    }
  });

  test("skips front matter above the diagram", () => {
    expect(links(flow("---\ntitle: Demo\n---\nflowchart TD\nA --> B"))).toEqual(["A B "]);
  });
});

describe("D3 sequence messages keep their words", () => {
  test("keeps quotes that are part of a message", () => {
    const model = parseMermaid(WIDE_SEQUENCE);
    if (model?.kind !== "sequence") throw new Error("not a sequence");
    expect(model.steps[0]).toMatchObject({ label: 'Click "Sign in"' });
  });

  test("keeps messages between participants with dashes or keyword-like names", () => {
    const model = parseMermaid(`sequenceDiagram
      api-gateway->>user-db: query
      andy-->>par-xy: "a" and "b"
      loop retry
      end`);
    if (model?.kind !== "sequence") throw new Error("not a sequence");
    expect(model.participants.map((p) => p.id)).toEqual(["api-gateway", "user-db", "andy", "par-xy"]);
    expect(model.steps.map((s) => s.kind)).toEqual(["message", "message", "divider"]);
    expect(model.steps[1]).toMatchObject({ label: '"a" and "b"', dashed: true });
  });
});

describe("D4 state diagrams", () => {
  test("is titled as a state diagram", () => {
    const html = render(STATES);
    expect(html).toContain("State diagram");
    expect(html).not.toContain("Flowchart");
  });

  test("routes each back edge beside the states, with its label clear of them", () => {
    const model = flow(STATES);
    const layout = layoutFlowchart(model);
    const nodes = [...layout.placed.values()];
    const right = Math.max(...nodes.map((n) => n.x + n.w));
    const back = layout.routes.filter((r) => r.edge.from === "Speaking");
    expect(back).toHaveLength(2);
    const lanes = back.map((r) => Math.max(...r.points.map((p) => p.x)));
    for (const lane of lanes) expect(lane).toBeGreaterThan(right);
    expect(new Set(lanes).size).toBe(2);
    expect(new Set(back.map((r) => r.points[0].y)).size).toBe(2);

    const labelled = layout.routes.filter((r) => r.label);
    expect(labelled.map((r) => r.label?.text)).toEqual(["wake word", "speech ends", "follow-up"]);
    for (const { label } of labelled) {
      if (!label) continue;
      expect(label.x + label.w).toBeLessThanOrEqual(layout.width);
      for (const n of nodes) {
        const apart =
          label.x + label.w <= n.x ||
          n.x + n.w <= label.x ||
          label.y + label.h <= n.y ||
          n.y + n.h <= label.y;
        expect(apart).toBe(true);
      }
    }
  });

  test("routes back edges under a left-to-right diagram", () => {
    const layout = layoutFlowchart(flow("flowchart LR\nA --> B --> C\nC -->|again| A"));
    const bottom = Math.max(...[...layout.placed.values()].map((n) => n.y + n.h));
    const back = layout.routes.find((r) => r.edge.from === "C");
    expect(Math.max(...(back?.points.map((p) => p.y) ?? []))).toBeGreaterThan(bottom);
    expect((back?.label?.y ?? 0) + (back?.label?.h ?? 0)).toBeLessThanOrEqual(layout.height);
  });

  test("takes an edge that would cross a state around it", () => {
    const layout = layoutFlowchart(flow("flowchart TD\nA --> B --> C\nA --> C"));
    const right = Math.max(...[...layout.placed.values()].map((n) => n.x + n.w));
    const skip = layout.routes.find((r) => r.edge.from === "A" && r.edge.to === "C");
    expect(Math.max(...(skip?.points.map((p) => p.x) ?? []))).toBeGreaterThan(right);
  });

  test("gives a loop and its label room beside the node", () => {
    for (const direction of ["TD", "LR"]) {
      const layout = layoutFlowchart(
        flow(`flowchart ${direction}\nA --> B & C\nB -->|try again| B\nB --> D\nC --> D`),
      );
      const label = layout.routes.find((r) => r.edge.from === r.edge.to)?.label;
      if (!label) throw new Error("no loop label");
      for (const n of layout.placed.values()) {
        const apart =
          label.x + label.w <= n.x ||
          n.x + n.w <= label.x ||
          label.y + label.h <= n.y ||
          n.y + n.h <= label.y;
        expect(apart).toBe(true);
      }
    }
  });

  test("has one end state however many states lead to it", () => {
    const model = flow(`stateDiagram-v2
      [*] --> Idle
      Idle --> Busy:::hot
      Idle --> [*]
      Busy --> [*]
      note right of Busy
        Detail: not a state
      end note`);
    expect(model.nodes.filter((n) => n.shape === "start")).toHaveLength(1);
    expect(model.nodes.filter((n) => n.shape === "end")).toHaveLength(1);
    expect(model.nodes.map((n) => n.id).filter((id) => !id.startsWith("__"))).toEqual(["Idle", "Busy"]);
    expect(model.edges).toHaveLength(4);
  });
});

describe("D5 diagram types shown as source", () => {
  test("names the types that have no drawing", () => {
    expect(mermaidSourceType("classDiagram\n  class A")).toBe("Class diagram");
    expect(mermaidSourceType("gantt\n title Plan")).toBe("Gantt chart");
    expect(mermaidSourceType("%% c\nerDiagram\n A ||--o{ B : has")).toBe("Entity relationship diagram");
    expect(mermaidSourceType("mindmap\n  root((x))")).toBe("Mind map");
    expect(mermaidSourceType("flowchart TD\nA-->B")).toBeNull();
    expect(mermaidSourceType("print('x')")).toBeNull();
  });

  test("shows the source with a line saying why", () => {
    const html = renderToStaticMarkup(
      createElement(MermaidSourceCard, { type: "Class diagram", rawSource: "classDiagram\n  class A" }),
    );
    expect(html).toContain("Class diagram");
    expect(html).toContain("This diagram type is shown as its source.");
    expect(html).toContain("class A");
  });
});

describe("C1 tolerant chart JSON", () => {
  test("accepts trailing commas, comments, and single quotes", () => {
    const spec = parseChartSpec(`{
      // a day
      'type': 'line', /* kind */
      "title": "A \\"day\\" // not a comment, }",
      "unit": '°C',
      "labels": ["00", '03',],
      "series": [{"name": 'It said "hi"', "values": [14, 13,]}],
    }`);
    expect(spec?.title).toBe('A "day" // not a comment, }');
    expect(spec?.labels).toEqual(["00", "03"]);
    expect(spec?.series).toEqual([{ name: 'It said "hi"', values: [14, 13] }]);
  });

  test("refuses what it would have to guess", () => {
    expect(parseChartSpec("{'type': 'bar', 'title': 'Ann's', 'values': [1]}")).toBeNull();
    expect(parseChartSpec('{"type": "bar", "values": [1,')).toBeNull();
    expect(parseChartSpec('{"type": "bar", "values": [1], "x": alert(1)}')).toBeNull();
  });
});

describe("C2 currency units lead the number", () => {
  const bar = (unit: string, values: number[]) =>
    svgTexts(chartHtml({ type: "hbar", unit, labels: values.map(String), series: [{ values }] }));

  test("puts the symbol first and the magnitude last", () => {
    expect(bar("$k", [30])).toContain("$30k");
    expect(bar("€M", [30])).toContain("€30M");
    expect(bar("₪", [30])).toContain("₪30");
    expect(bar("$", [-30])).toContain("-$30");
    expect(bar("$k", [2_000_000])).toContain("$2,000,000k");
    expect(bar("$/mo", [30])).toContain("$30/mo");
  });

  test("keeps percent and degrees after the number", () => {
    expect(bar("%", [30])).toContain("30%");
    expect(bar("°C", [30])).toContain("30°C");
    expect(bar("ms", [30])).toContain("30 ms");
  });
});

describe("C3 percentage donuts", () => {
  const donut = (unit: string | undefined, values: number[]) =>
    svgTexts(chartHtml({ type: "donut", unit, labels: values.map((_, i) => `s${i}`), series: [{ values }] }));

  test("does not repeat the share or total up to 100%", () => {
    const texts = donut("%", [65, 18, 17]);
    expect(texts).toContain("65%");
    expect(texts.join(" ")).not.toContain("(");
    expect(texts).not.toContain("100%");
    expect(texts).not.toContain("Total");
  });

  test("keeps a total that says something, and shares of plain amounts", () => {
    expect(donut("%", [40, 20])).toEqual(expect.arrayContaining(["60%", "Total", "40%"]));
    expect(donut(undefined, [45, 55])).toEqual(expect.arrayContaining(["100", "Total", "45 (45.0%)"]));
  });
});

describe("charts on a narrow screen", () => {
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun"];
  const specs = [
    { type: "bar", unit: "$k", labels: months, series: [{ values: [12, 14, 15, 19, 22, 24] }] },
    { type: "line", labels: months, series: [{ values: [1, 2, 3, 4, 5, 6] }] },
    { type: "hbar", labels: ["A very long repository name number one", "Short"], series: [{ values: [120000, 3400] }] },
    { type: "scatter", series: [{ points: [{ x: 600, y: 3.8 }, { x: 2100, y: 4.6 }] }] },
  ];

  test("draws at the card's width and not a shrunk desktop drawing", () => {
    expect(chartWidth(0)).toBe(640);
    expect(chartWidth(342)).toBe(318);
    expect(chartWidth(900)).toBe(640);
    for (const raw of specs) {
      const spec = parseChartSpec(JSON.stringify(raw));
      if (!spec) throw new Error("not parsed");
      const html = renderToStaticMarkup(
        createElement(ChartPlot, { spec, width: 318, svgRef: { current: null }, onHover: () => {} }),
      );
      expect(html).toContain('viewBox="0 0 318 ');
      expect(html).not.toContain("min-w-");
      // Every upright piece of text ends inside the drawing.
      for (const [, x, anchor, text] of html.matchAll(/<text x="([\d.]+)"[^>]*?text-anchor="(start|middle)"[^>]*>([^<]*)<\/text>/g)) {
        const room = anchor === "start" ? text.length * 6.6 : (text.length * 6.6) / 2;
        expect(Number(x) + room).toBeLessThanOrEqual(318);
      }
    }
  });
});

describe("K1 ASCII art and short snippets", () => {
  const box = "+---------+      +---------+\n| Browser | ---> |   API   |\n+---------+      +---------+";
  const handshake = [
    "Client                                   Server",
    "  |                                        |",
    "  |  -------- ClientHello -------------->  |",
    "  |           key_share (X25519 ...),      |",
    "  |                                        |",
    "  |  <------- ServerHello ---------------  |",
    "  |                                        |",
  ].join("\n");

  test("treats box and arrow sketches as diagrams", () => {
    for (const art of [box, handshake, "Browser --> API\nAPI <-- Database", ".\n|-- src\n|   `-- main.py\n`-- README"]) {
      expect(isDiagramCodeBlock("", art)).toBe(true);
      expect(isDiagramCodeBlock("text", art)).toBe(true);
    }
    expect(isDiagramCodeBlock("python", box)).toBe(false);
  });

  test("treats a bar chart drawn in blocks as a diagram", () => {
    expect(isDiagramCodeBlock("", "Alpha  ████████████  120\nBeta   █████          50")).toBe(true);
  });

  test("leaves ordinary output and code alone", () => {
    for (const code of [
      "cat log\n  | grep error\n  | sort",
      "==> Downloading sources\n==> Building package",
      "<!-- one -->\n<!-- two -->",
      "x = a | b\ny = c || d",
      "--- a/file\n+++ b/file\n-old\n+new",
      "plain block with no language\n  keeps its indentation",
    ]) {
      expect(isDiagramCodeBlock("", code)).toBe(false);
    }
  });

  test("does not number a handful of shell lines", () => {
    for (const lang of ["bash", "sh", "zsh", "shell", "console", "powershell"]) {
      expect(shouldShowLineNumbers(lang, 5, false)).toBe(false);
    }
    // Install steps with a blank line and a comment between the commands.
    expect(shouldShowLineNumbers("bash", 8, false)).toBe(false);
    expect(shouldShowLineNumbers("bash", 12, false)).toBe(true);
    expect(shouldShowLineNumbers("python", 3, false)).toBe(true);
  });
});

describe("K2 Dockerfile highlighting", () => {
  test("marks every instruction, and not words on a continued line", () => {
    const instructions = ["FROM", "RUN", "CMD", "COPY", "ENV", "WORKDIR", "EXPOSE", "ENTRYPOINT", "ARG"];
    const lines = highlightLines(instructions.map((i) => `${i} value`).join("\n"), "Dockerfile");
    expect(lines.map((tokens) => tokens[0])).toEqual(instructions.map((text) => ({ cls: "kw", text })));

    const staged = highlightLines("FROM python:3.14-slim AS build\nRUN a && \\\n    run b # c", "dockerfile");
    expect(staged[0]).toContainEqual({ cls: "kw", text: "AS" });
    expect(staged[2].filter((t) => t.cls === "kw")).toEqual([]);
    expect(staged[2]).toContainEqual({ cls: "cmt", text: "# c" });
  });
});
