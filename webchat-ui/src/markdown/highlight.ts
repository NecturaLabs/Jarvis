export interface HighlightToken {
  cls?: string;
  text: string;
}

const LANG_LABELS: Record<string, string> = {
  py: "Python", python: "Python", pyi: "Python",
  js: "JavaScript", javascript: "JavaScript", mjs: "JavaScript", cjs: "JavaScript",
  ts: "TypeScript", typescript: "TypeScript", mts: "TypeScript", cts: "TypeScript",
  tsx: "TSX", jsx: "JSX",
  sh: "Bash", bash: "Bash", zsh: "Zsh", fish: "Fish", shell: "Shell",
  ps1: "PowerShell", powershell: "PowerShell", pwsh: "PowerShell",
  json: "JSON", jsonc: "JSON", jsonl: "JSON Lines",
  sql: "SQL", sqlite: "SQL", postgres: "SQL", postgresql: "SQL",
  graphql: "GraphQL", gql: "GraphQL",
  html: "HTML", htm: "HTML", xml: "XML", svg: "SVG", vue: "Vue", svelte: "Svelte",
  css: "CSS", scss: "SCSS", less: "Less",
  yml: "YAML", yaml: "YAML", toml: "TOML", ini: "INI", conf: "Config", env: "Env",
  nix: "Nix", nginx: "Nginx", http: "HTTP",
  rs: "Rust", rust: "Rust",
  go: "Go", golang: "Go",
  c: "C", h: "C", cpp: "C++", cxx: "C++", cc: "C++", hpp: "C++", hh: "C++",
  java: "Java", kt: "Kotlin", kotlin: "Kotlin", cs: "C#", swift: "Swift", zig: "Zig",
  rb: "Ruby", ruby: "Ruby", php: "PHP", lua: "Lua",
  makefile: "Makefile", dockerfile: "Dockerfile", docker: "Dockerfile",
  md: "Markdown", mdx: "MDX", markdown: "Markdown",
  tex: "LaTeX", latex: "LaTeX",
  csv: "CSV", tsv: "TSV",
  diff: "Diff", patch: "Diff",
  txt: "Plain text", text: "Plain text", plain: "Plain text", log: "Log",
  ascii: "Diagram", diagram: "Diagram", tree: "Tree",
  mermaid: "Mermaid", chart: "Chart",
};

const LANG_FROM_EXT: Record<string, string> = {
  py: "python", pyi: "python",
  js: "js", mjs: "js", cjs: "js", jsx: "jsx",
  ts: "ts", mts: "ts", cts: "ts", tsx: "tsx",
  sh: "bash", bash: "bash", zsh: "bash", fish: "bash",
  ps1: "powershell",
  json: "json", jsonc: "json", jsonl: "json",
  sql: "sql",
  graphql: "graphql", gql: "graphql",
  html: "html", htm: "html", xml: "xml", svg: "svg", vue: "vue", svelte: "svelte",
  css: "css", scss: "scss", less: "less",
  yml: "yaml", yaml: "yaml", toml: "toml", ini: "ini",
  conf: "conf", cfg: "ini", env: "env", properties: "ini",
  nix: "nix",
  rs: "rust", go: "go",
  c: "c", h: "c", cpp: "cpp", cxx: "cpp", cc: "cpp", hpp: "cpp", hh: "cpp",
  java: "java", kt: "kotlin", kts: "kotlin", cs: "cs", swift: "swift", zig: "zig",
  rb: "ruby", php: "php", lua: "lua",
  md: "markdown", mdx: "mdx", markdown: "markdown",
  tex: "latex",
  csv: "csv", tsv: "tsv",
  diff: "diff", patch: "diff",
  dockerfile: "dockerfile", mk: "makefile",
};

const LANG_FROM_NAME: Record<string, string> = {
  dockerfile: "dockerfile",
  makefile: "makefile",
  gnumakefile: "makefile",
  justfile: "makefile",
  ".gitignore": "conf",
  ".dockerignore": "conf",
  ".editorconfig": "ini",
  ".env": "env",
  ".bashrc": "bash",
  ".zshrc": "bash",
  ".profile": "bash",
};

const NO_LINE_NUMBER_LANGS = new Set([
  "ascii",
  "diagram",
  "tree",
  "diff",
  "patch",
  "txt",
  "text",
  "plain",
  "log",
  "csv",
  "tsv",
]);

const BOX_DRAWING_RE = /[┌┐└┘├┤┬┴┼─│═║╔╗╚╝╠╣╦╩╬╭╮╯╰▲▼◀▶→←↑↓█▇▆▅▄▃▂▁▉▊▋▌▍▎▏░▒▓]/;

const SHELL_LANGS = new Set([
  "sh", "bash", "zsh", "fish", "shell", "console", "shell-session", "ps1", "powershell", "pwsh",
]);
/** Shell snippets up to this long are commands to copy, not code to point into. */
const SHORT_SHELL_LINES = 8;

const ASCII_BOX_EDGE_RE = /\+[-=]{2,}\+/;
/** A bare connector (`|`, `v`, `^`), or a line framed by bars. A shell pipe continuation is neither. */
const ASCII_BARS_RE = /^\s*(?:\|(?:.*\|)?|[|v^](?:\s+[|v^])*)\s*$/;
const ASCII_TREE_RE = /^\s*(?:\|\s*)*(?:\|--|`--|\+--)\s/;
/** An arrow with something before it (`==> Building` in a log has nothing), or a long leading one. */
const ASCII_ARROW_RE = /\S.*(?:-{2,}>|<-{2,}|={2,}>|<={2,})|^\s*(?:<-{2,}|<={2,}|-{3,}>)/;

function isAsciiArtLine(line: string): boolean {
  return (
    ASCII_BOX_EDGE_RE.test(line) ||
    ASCII_BARS_RE.test(line) ||
    ASCII_TREE_RE.test(line) ||
    (!line.includes("<!--") && ASCII_ARROW_RE.test(line))
  );
}

export function isDiagramCodeBlock(lang: string, code: string): boolean {
  const key = String(lang || "").trim().toLowerCase();
  if (key === "ascii" || key === "diagram" || key === "tree") return true;
  if (!key || key === "txt" || key === "text" || key === "plain") {
    const lines = String(code || "").split("\n").filter((line) => line.trim());
    if (lines.filter((line) => BOX_DRAWING_RE.test(line)).length >= 2) return true;
    // ASCII punctuation is common in ordinary output, so art has to make up half the block.
    const artLines = lines.filter(isAsciiArtLine).length;
    return artLines >= 2 && artLines * 2 >= lines.length;
  }
  return false;
}

export function shouldShowLineNumbers(
  lang: string,
  lineCount: number,
  isDiagram: boolean,
): boolean {
  if (isDiagram || lineCount < 3) return false;
  const key = String(lang || "").trim().toLowerCase();
  if (SHELL_LANGS.has(key) && lineCount <= SHORT_SHELL_LINES) return false;
  return !NO_LINE_NUMBER_LANGS.has(key);
}

export function langFromPath(path: string): string {
  const base = String(path || "").split("/").pop()?.toLowerCase() || "";
  if (!base) return "";
  if (LANG_FROM_NAME[base]) return LANG_FROM_NAME[base];
  if (base.startsWith(".env.")) return "env";
  if (base.startsWith("dockerfile.")) return "dockerfile";
  const dot = base.lastIndexOf(".");
  if (dot <= 0) return "";
  const ext = base.slice(dot + 1);
  return LANG_FROM_EXT[ext] || "";
}

export function prettyLang(lang: string): string {
  const key = String(lang || "").trim().toLowerCase();
  if (!key) return "Code";
  return LANG_LABELS[key] || key;
}

const KEYWORDS: Record<string, Set<string>> = {
  python: new Set([
    "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class",
    "continue", "def", "del", "elif", "else", "except", "finally", "for", "from", "global",
    "if", "import", "in", "is", "lambda", "match", "case", "nonlocal", "not", "or", "pass",
    "raise", "return", "try", "while", "with", "yield", "self", "cls", "type", "super",
  ]),
  js: new Set([
    "as", "async", "await", "break", "case", "catch", "class", "const", "continue", "declare",
    "default", "delete", "do", "else", "enum", "export", "extends", "false", "finally", "for",
    "from", "function", "if", "implements", "import", "in", "infer", "instanceof", "interface",
    "keyof", "let", "namespace", "new", "null", "of", "private", "protected", "public",
    "readonly", "return", "satisfies", "static", "super", "switch", "this", "throw", "true",
    "try", "type", "typeof", "undefined", "var", "void", "while", "yield",
  ]),
  bash: new Set([
    "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while", "until", "case",
    "esac", "function", "return", "local", "export", "readonly", "set", "unset", "exit",
    "echo", "printf", "cd", "ls", "grep", "awk", "sed", "find", "cat", "curl", "git", "sudo",
    "sqlite3", "python", "python3", "uv", "npm", "bun", "node", "true", "false",
  ]),
  sql: new Set([
    "SELECT", "FROM", "WHERE", "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE",
    "CREATE", "TABLE", "INDEX", "VIEW", "DROP", "ALTER", "ADD", "JOIN", "LEFT", "RIGHT",
    "INNER", "OUTER", "ON", "AS", "ORDER", "BY", "GROUP", "HAVING", "LIMIT", "OFFSET",
    "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE", "BETWEEN", "DISTINCT", "PRIMARY", "KEY",
    "FOREIGN", "REFERENCES", "PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "TRANSACTION", "CASE",
    "WHEN", "THEN", "ELSE", "END", "EXISTS", "UNION", "ALL", "ASC", "DESC", "WITH",
  ]),
  c_like: new Set([
    "async", "auto", "await", "bool", "break", "case", "chan", "char", "const", "continue",
    "crate", "default", "defer", "do", "double", "dyn", "else", "enum", "extern", "fallthrough",
    "false", "float", "fn", "for", "func", "go", "if", "impl", "import", "int", "interface",
    "let", "long", "loop", "map", "match", "mod", "move", "mut", "nil", "null", "nullptr",
    "package", "pub", "range", "ref", "return", "select", "self", "Self", "short", "signed",
    "sizeof", "static", "struct", "switch", "template", "this", "trait", "true", "type",
    "typedef", "typename", "unsafe", "unsigned", "use", "var", "void", "volatile", "where",
    "while",
  ]),
};

function langFamily(lang: string): string {
  const l = String(lang || "").trim().toLowerCase();
  if (l === "py" || l === "python" || l === "pyi") return "python";
  if (["js", "javascript", "mjs", "cjs", "ts", "typescript", "mts", "cts", "tsx", "jsx"].includes(l)) return "js";
  if (["sh", "bash", "zsh", "fish", "shell", "makefile", "ps1", "powershell", "pwsh"].includes(l)) return "bash";
  if (["sql", "sqlite", "postgres", "postgresql"].includes(l)) return "sql";
  if (l === "json" || l === "jsonc" || l === "jsonl" || l === "chart") return "json";
  if (["html", "htm", "xml", "svg", "vue", "svelte"].includes(l)) return "html";
  if (["css", "scss", "less"].includes(l)) return "css";
  if (["yml", "yaml", "toml", "ini", "conf", "env", "nix", "nginx"].includes(l)) return "config";
  if (["md", "mdx", "markdown"].includes(l)) return "markdown";
  if (l === "diff" || l === "patch") return "diff";
  if (
    [
      "c", "h", "cpp", "cxx", "cc", "hpp", "hh", "rs", "rust", "go", "golang",
      "java", "kt", "kotlin", "cs", "swift", "zig", "rb", "ruby", "php", "lua",
      "graphql", "gql",
    ].includes(l)
  ) {
    return "c_like";
  }
  return "";
}

type MultilineState = null | "block_comment" | "html_comment" | "py_dq" | "py_sq" | "template";

function tokenizeLine(
  line: string,
  family: string,
  state: { current: MultilineState },
): HighlightToken[] {
  if (!family || !line) return [{ text: line }];

  // Handle continuing multi-line comments and strings before regular tokenization.
  if (state.current !== null) {
    let endToken = "";
    let cls = "cmt";
    if (state.current === "block_comment") {
      endToken = "*/";
      cls = "cmt";
    } else if (state.current === "html_comment") {
      endToken = "-->";
      cls = "cmt";
    } else if (state.current === "py_dq") {
      endToken = '"""';
      cls = "str";
    } else if (state.current === "py_sq") {
      endToken = "'''";
      cls = "str";
    } else if (state.current === "template") {
      endToken = "`";
      cls = "str";
    }
    let idx = -1;
    if (state.current === "template") {
      for (let k = 0; k < line.length; k++) {
        if (line[k] === "\\") {
          k++;
          continue;
        }
        if (line[k] === "`") {
          idx = k;
          break;
        }
      }
    } else {
      idx = line.indexOf(endToken);
    }
    if (idx === -1) {
      return [{ cls, text: line }];
    }
    const splitAt = idx + endToken.length;
    state.current = null;
    const head: HighlightToken = { cls, text: line.slice(0, splitAt) };
    const tail = line.slice(splitAt);
    return tail ? [head, ...tokenizeLine(tail, family, state)] : [head];
  }

  if (family === "diff") {
    if (line.startsWith("+") && !line.startsWith("+++")) return [{ cls: "add", text: line }];
    if (line.startsWith("-") && !line.startsWith("---")) return [{ cls: "del", text: line }];
    if (line.startsWith("@@")) return [{ cls: "kw", text: line }];
    return [{ text: line }];
  }
  if (family === "markdown") {
    if (/^\s*#{1,6}\s/.test(line)) return [{ cls: "kw", text: line }];
    if (/^\s*(?:```|~~~)/.test(line)) return [{ cls: "cmt", text: line }];
    if (/^\s*>\s?/.test(line)) return [{ cls: "cmt", text: line }];
    if (/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(line)) return [{ cls: "cmt", text: line }];
    const mdRx = /(`[^`]+`)|(\[[^\]]+\])(\([^)]+\))|(\*\*[^*]+\*\*|__[^_]+__)|(^[\s]*(?:[-*+]|\d+\.)\s)/g;
    const out: HighlightToken[] = [];
    let last = 0;
    let m: RegExpExecArray | null;
    while ((m = mdRx.exec(line)) !== null) {
      if (m.index > last) out.push({ text: line.slice(last, m.index) });
      if (m[1]) out.push({ cls: "str", text: m[1] });
      else if (m[2] && m[3]) out.push({ cls: "fn", text: m[2] }, { cls: "str", text: m[3] });
      else if (m[4]) out.push({ cls: "type", text: m[4] });
      else if (m[5]) out.push({ cls: "attr", text: m[5] });
      last = mdRx.lastIndex;
    }
    if (last < line.length) out.push({ text: line.slice(last) });
    return out;
  }

  let rx: RegExp;
  if (family === "json") {
    rx = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/g;
  } else if (family === "html") {
    rx = /(<!--[\s\S]*?-->|<!--[\s\S]*$)|(<\/?[a-zA-Z][\w:-]*)|(\/?>)|(\s[a-zA-Z_:][\w:.-]*)(?==)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')/g;
  } else if (family === "css") {
    rx = /(\/\*[\s\S]*?\*\/|\/\*[\s\S]*$)|(--[a-zA-Z0-9_-]+)|(@[a-zA-Z-]+)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(#[0-9a-fA-F]{3,8}\b)|(\b\d+(?:\.\d+)?(?:px|rem|em|%|vh|vw|dvh|ms|s|deg|ch)?\b)|([a-zA-Z-]+(?=\s*:))/g;
  } else if (family === "config") {
    rx = /(#.*$)|(\[[^\]]+\])|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(^[\s-]*[a-zA-Z0-9_.-]+(?=\s*[:=]))|\b(true|false|null)\b|\b\d+(?:\.\d+)?\b/g;
  } else if (family === "python") {
    rx = /(#.*$)|("""[\s\S]*?"""|'''[\s\S]*?'''|"""[\s\S]*$|'''[\s\S]*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(@[a-zA-Z_][\w.]*)|\b(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
  } else if (family === "bash") {
    rx = /(#.*$)|("(?:\\.|[^"\\])*"|'[^']*')|(\$\{?[A-Za-z_]\w*\}?)|(--?[A-Za-z0-9_-]+)|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][\w-]*)\b/g;
  } else if (family === "sql") {
    rx = /(--.*$|\/\*[\s\S]*?\*\/|\/\*[\s\S]*$)|('(?:''|[^'])*'|"(?:\\.|[^"\\])*")|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
  } else {
    rx = /(\/\/.*$|\/\*[\s\S]*?\*\/|\/\*[\s\S]*$)|(`(?:\\.|[^`\\])*`|`(?:\\.|[^`\\])*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
  }

  const out: HighlightToken[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = rx.exec(line)) !== null) {
    if (m.index > last) out.push({ text: line.slice(last, m.index) });
    const full = m[0];
    if (family === "json") {
      if (m[1] && m[2]) {
        out.push({ cls: "attr", text: m[1] }, { text: m[2] });
      } else if (m[1]) {
        out.push({ cls: "str", text: m[1] });
      } else if (m[3]) {
        out.push({ cls: "kw", text: m[3] });
      } else {
        out.push({ cls: "num", text: full });
      }
    } else if (family === "html") {
      if (m[1]) {
        if (full.startsWith("<!--") && !full.endsWith("-->")) state.current = "html_comment";
        out.push({ cls: "cmt", text: full });
      } else if (m[2] || m[3]) out.push({ cls: "kw", text: full });
      else if (m[4]) out.push({ cls: "attr", text: full });
      else if (m[5]) out.push({ cls: "str", text: full });
    } else if (family === "css") {
      if (m[1]) {
        if (full.startsWith("/*") && !full.endsWith("*/")) state.current = "block_comment";
        out.push({ cls: "cmt", text: full });
      } else if (m[2] || m[7]) out.push({ cls: "attr", text: full });
      else if (m[3]) out.push({ cls: "kw", text: full });
      else if (m[4]) out.push({ cls: "str", text: full });
      else if (m[5] || m[6]) out.push({ cls: "num", text: full });
    } else if (family === "config") {
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2]) out.push({ cls: "kw", text: full });
      else if (m[3]) out.push({ cls: "str", text: full });
      else if (m[4]) out.push({ cls: "attr", text: full });
      else if (m[5]) out.push({ cls: "kw", text: full });
      else out.push({ cls: "num", text: full });
    } else if (family === "python") {
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2]) {
        if (full.startsWith('"""') && (full.length < 6 || !full.endsWith('"""'))) {
          state.current = "py_dq";
        } else if (full.startsWith("'''") && (full.length < 6 || !full.endsWith("'''"))) {
          state.current = "py_sq";
        }
        out.push({ cls: "str", text: full });
      } else if (m[3]) out.push({ cls: "attr", text: full });
      else if (m[4]) out.push({ cls: "num", text: full });
      else if (m[5]) {
        if (KEYWORDS.python.has(m[5])) out.push({ cls: "kw", text: m[5] });
        else if (/^[A-Z][A-Za-z0-9_]*$/.test(m[5])) out.push({ cls: "type", text: m[5] });
        else if (line[rx.lastIndex] === "(") out.push({ cls: "fn", text: m[5] });
        else out.push({ text: m[5] });
      }
    } else if (family === "bash") {
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2]) out.push({ cls: "str", text: full });
      else if (m[3]) out.push({ cls: "attr", text: full });
      else if (m[4]) out.push({ cls: "fn", text: full });
      else if (m[5]) out.push({ cls: "num", text: full });
      else if (m[6]) {
        if (KEYWORDS.bash.has(m[6])) out.push({ cls: "kw", text: m[6] });
        else out.push({ text: m[6] });
      }
    } else if (family === "sql") {
      if (m[1]) {
        if (full.startsWith("/*") && !full.endsWith("*/")) state.current = "block_comment";
        out.push({ cls: "cmt", text: full });
      } else if (m[2]) out.push({ cls: "str", text: full });
      else if (m[3]) out.push({ cls: "num", text: full });
      else if (m[4]) {
        if (KEYWORDS.sql.has(m[4].toUpperCase())) out.push({ cls: "kw", text: m[4] });
        else out.push({ text: m[4] });
      }
    } else {
      const kwSet = family === "js" ? KEYWORDS.js : KEYWORDS.c_like;
      if (m[1]) {
        if (full.startsWith("/*") && !full.endsWith("*/")) state.current = "block_comment";
        out.push({ cls: "cmt", text: full });
      } else if (m[2]) {
        if (family === "js" && full.startsWith("`") && (full.length === 1 || !full.endsWith("`"))) {
          state.current = "template";
        }
        out.push({ cls: "str", text: full });
      } else if (m[3]) out.push({ cls: "num", text: full });
      else if (m[4]) {
        if (kwSet.has(m[4])) out.push({ cls: "kw", text: m[4] });
        else if (/^[A-Z][A-Za-z0-9_]*$/.test(m[4])) out.push({ cls: "type", text: m[4] });
        else if (line[rx.lastIndex] === "(") out.push({ cls: "fn", text: m[4] });
        else out.push({ text: m[4] });
      }
    }
    last = rx.lastIndex;
  }
  if (last < line.length) out.push({ text: line.slice(last) });
  return out;
}

const DOCKER_INSTRUCTION =
  /^(\s*)(FROM|RUN|CMD|COPY|ENV|WORKDIR|EXPOSE|ENTRYPOINT|ARG|ADD|LABEL|USER|VOLUME|HEALTHCHECK|ONBUILD|SHELL|STOPSIGNAL|MAINTAINER)(?=\s|$)/i;
/** The instructions whose arguments are shell commands. */
const DOCKER_SHELL = new Set(["RUN", "CMD", "ENTRYPOINT"]);

/** Instructions open a Dockerfile line; the rest of it, and continued lines, read as shell. */
function highlightDockerfile(code: string): HighlightToken[][] {
  const state: { current: MultilineState } = { current: null };
  let continued = false;
  return code.split("\n").map((line) => {
    const match = continued ? null : line.match(DOCKER_INSTRUCTION);
    continued = /\\\s*$/.test(line) || (continued && /^\s*#/.test(line));
    if (!match) return tokenizeLine(line, "bash", state);
    const [opening, indent, instruction] = match;
    const rest = line.slice(opening.length);
    let args = rest ? tokenizeLine(rest, "bash", state) : [];
    if (!DOCKER_SHELL.has(instruction.toUpperCase())) {
      // An image name or a path is not a command: keep strings, variables, flags and comments.
      args = args.map((t) => {
        if (t.text === "AS" || t.text === "CMD") return { cls: "kw", text: t.text };
        return t.cls === "kw" || (t.cls === "fn" && !t.text.startsWith("--")) ? { text: t.text } : t;
      });
    }
    return [...(indent ? [{ text: indent }] : []), { cls: "kw", text: instruction }, ...args];
  });
}

export function highlightLines(code: string, lang: string): HighlightToken[][] {
  const key = String(lang || "").trim().toLowerCase();
  if (key === "dockerfile" || key === "docker") return highlightDockerfile(String(code || ""));
  const family = langFamily(lang);
  const state: { current: MultilineState } = { current: null };
  return String(code || "").split("\n").map((line) => tokenizeLine(line, family, state));
}

/**
 * `highlightLines` for text that is being edited: a line whose words and starting state have not
 * changed keeps the very same tokens, so only the edited lines, and those after a comment or string
 * they open or close, are read again. A Dockerfile is always read whole.
 */
export function lineHighlighter(lang: string): (code: string) => HighlightToken[][] {
  const key = String(lang || "").trim().toLowerCase();
  if (key === "dockerfile" || key === "docker") return (code) => highlightLines(code, lang);
  const family = langFamily(lang);
  let known = new Map<string, { tokens: HighlightToken[]; after: MultilineState }>();
  return (code) => {
    const state: { current: MultilineState } = { current: null };
    const next: typeof known = new Map();
    const lines = code.split("\n").map((line) => {
      const id = `${JSON.stringify(state.current)}\n${line}`;
      let entry = next.get(id) ?? known.get(id);
      if (!entry) {
        const tokens = tokenizeLine(line, family, state);
        entry = { tokens, after: state.current };
      }
      state.current = entry.after;
      next.set(id, entry);
      return entry.tokens;
    });
    known = next;
    return lines;
  };
}
