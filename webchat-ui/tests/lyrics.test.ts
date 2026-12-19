import { describe, expect, test } from "bun:test";
import { isBackingLine, parseLyrics } from "../src/markdown/lyrics";
import { type BlockNode, parseReply } from "../src/markdown/parse";

const fence = "```";

function lyricsBlocks(blocks: BlockNode[]) {
  return blocks.filter((b) => b.type === "code" && b.lang === "lyrics");
}

describe("lyrics stanzas", () => {
  test("section names start stanzas; a chorus is marked; blank lines split stanzas", () => {
    const stanzas = parseLyrics(
      ["[Verse 1]", "Grey light on the window", "Kettle humming low", "", "Second half of the verse", "", "[Chorus: all]", "Oh, Monday rain"].join("\n"),
    );
    expect(stanzas).toEqual([
      { label: "Verse 1", chorus: false, lines: ["Grey light on the window", "Kettle humming low"] },
      { label: "", chorus: false, lines: ["Second half of the verse"] },
      { label: "Chorus: all", chorus: true, lines: ["Oh, Monday rain"] },
    ]);
  });

  test("every way a model names a section", () => {
    const labels = parseLyrics(
      ["**[Intro]**", "a", "**Verse 2 (quieter):**", "b", "### Bridge", "c", "Refrain:", "d", "[Instrumental break]", "", "**Final Chorus**", "e"].join("\n"),
    ).map((s) => [s.label, s.chorus]);
    expect(labels).toEqual([
      ["Intro", false],
      ["Verse 2 (quieter)", false],
      ["Bridge", false],
      ["Refrain", true],
      ["Instrumental break", false],
      ["Final Chorus", true],
    ]);
  });

  test("Hebrew section names", () => {
    expect(parseLyrics("[בית 1]\nשורה\n\n[פזמון]\nשורה").map((s) => [s.label, s.chorus])).toEqual([
      ["בית 1", false],
      ["פזמון", true],
    ]);
  });

  test("quote marks are dropped and sung asides are recognised", () => {
    expect(parseLyrics("> line one\n> (oh-oh)")).toEqual([{ label: "", chorus: false, lines: ["line one", "(oh-oh)"] }]);
    expect(isBackingLine("(oh-oh)")).toBe(true);
    expect(isBackingLine("*(echo)*")).toBe(true);
    expect(isBackingLine("I said (oh) no")).toBe(false);
  });
});

describe("lyrics written as Markdown get the lyrics card", () => {
  test("bracketed section names, with a list-like line and a closing remark", () => {
    const reply = [
      "Here's a short song.",
      "",
      "**[Verse 1]**",
      "Grey light on the window",
      "",
      "**[Bridge]**",
      "- one drop, two drops",
      "1. it's only weather",
      "",
      "Want it slower?",
    ].join("\n");
    const { blocks } = parseReply(reply);
    expect(blocks.map((b) => b.type)).toEqual(["paragraph", "code", "paragraph"]);
    expect(blocks[1]).toEqual({
      type: "code",
      lang: "lyrics",
      value: "**[Verse 1]**\nGrey light on the window\n\n**[Bridge]**\n- one drop, two drops\n1. it's only weather",
    });
  });

  test("bold section names over quoted stanzas", () => {
    const reply = "Here you go:\n\n**Verse 1:**\n> The fire's low\n> the stars are out\n\n**Chorus (everyone):**\n> So pass the mug";
    const found = lyricsBlocks(parseReply(reply).blocks);
    expect(found).toHaveLength(1);
    if (found[0].type !== "code") return;
    expect(parseLyrics(found[0].value).map((s) => [s.label, s.lines])).toEqual([
      ["Verse 1", ["The fire's low", "the stars are out"]],
      ["Chorus (everyone)", ["So pass the mug"]],
    ]);
  });

  test("one bracketed section name is enough while a reply streams in", () => {
    expect(lyricsBlocks(parseReply("[Verse 1]\nFirst line").blocks)).toHaveLength(1);
  });

  test("prose about song structure is left alone", () => {
    for (const reply of [
      "**Verse:** tells the story.\n**Chorus:** repeats the hook.",
      "**Chorus:**\nThe part everyone sings, usually after each verse.",
      "In the [chorus] the key changes.",
      `${fence}\n[Verse 1]\n[Chorus]\n${fence}`,
    ]) {
      expect(lyricsBlocks(parseReply(reply).blocks)).toEqual([]);
    }
  });

  test("a fenced lyrics block keeps its title", () => {
    const { blocks } = parseReply(`${fence}lyrics Rainy Monday\n[Chorus]\nOh, Monday rain\n${fence}`);
    expect(blocks).toEqual([{ type: "code", lang: "lyrics", meta: "Rainy Monday", value: "[Chorus]\nOh, Monday rain" }]);
  });
});

test("Hebrew lyrics written as Markdown get the lyrics card too", () => {
  const { blocks } = parseReply("**[בית 1]**\nשורה ראשונה\n\n**[פזמון]**\nשורה שנייה");
  expect(lyricsBlocks(blocks)).toHaveLength(1);
});

test("section names in parentheses, and a bold title line above them, as one model writes them", () => {
  const reply = [
    "**Monday's Got the Wrong Cat**",
    "",
    "*(Verse)*",
    "Woke at six to an empty bowl",
    "",
    "*(Chorus)*",
    "Monday's got the wrong cat",
    "(oh no)",
  ].join("\n");
  const { blocks } = parseReply(reply);
  expect(blocks).toEqual([
    {
      type: "code",
      lang: "lyrics",
      meta: "Monday's Got the Wrong Cat",
      value: "*(Verse)*\nWoke at six to an empty bowl\n\n*(Chorus)*\nMonday's got the wrong cat\n(oh no)",
    },
  ]);
  const found = blocks[0];
  if (found.type !== "code") return;
  expect(parseLyrics(found.value).map((s) => [s.label, s.chorus, s.lines])).toEqual([
    ["Verse", false, ["Woke at six to an empty bowl"]],
    ["Chorus", true, ["Monday's got the wrong cat", "(oh no)"]],
  ]);
});

test("a bold line that is not right above the lyrics stays where it is", () => {
  const { blocks } = parseReply("**Note:** short song.\n\nIntro words.\n\n[Verse 1]\nLine");
  expect(blocks.map((b) => b.type)).toEqual(["paragraph", "paragraph", "code"]);
});
