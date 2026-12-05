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
  json: "JSON", jsonc: "JSON", jsonl: "JSON Lines",
  sql: "SQL", sqlite: "SQL", postgres: "SQL", postgresql: "SQL",
  html: "HTML", htm: "HTML", xml: "XML", svg: "SVG", vue: "Vue", svelte: "Svelte",
  css: "CSS", scss: "SCSS", less: "Less",
  yml: "YAML", yaml: "YAML", toml: "TOML", ini: "INI", conf: "Config", env: "Env",
  rs: "Rust", rust: "Rust",
  go: "Go", golang: "Go",
  c: "C", h: "C", cpp: "C++", cxx: "C++", cc: "C++", hpp: "C++", hh: "C++",
  java: "Java", kt: "Kotlin", kotlin: "Kotlin", cs: "C#", swift: "Swift", zig: "Zig",
  rb: "Ruby", ruby: "Ruby", php: "PHP", lua: "Lua",
  makefile: "Makefile", dockerfile: "Dockerfile",
  md: "Markdown", mdx: "MDX", markdown: "Markdown",
  diff: "Diff", patch: "Diff",
  txt: "Plain text", text: "Plain text", ascii: "Diagram",
};

const LANG_FROM_EXT: Record<string, string> = {
  py: "python", pyi: "python",
  js: "js", mjs: "js", cjs: "js", jsx: "jsx",
  ts: "ts", mts: "ts", cts: "ts", tsx: "tsx",
  sh: "bash", bash: "bash", zsh: "bash", fish: "bash",
  json: "json", jsonc: "json", jsonl: "json",
  sql: "sql",
  html: "html", htm: "html", xml: "xml", svg: "svg", vue: "vue", svelte: "svelte",
  css: "css", scss: "scss", less: "less",
  yml: "yaml", yaml: "yaml", toml: "toml", ini: "ini",
  conf: "conf", cfg: "ini", env: "env", properties: "ini",
  rs: "rust", go: "go",
  c: "c", h: "c", cpp: "cpp", cxx: "cpp", cc: "cpp", hpp: "cpp", hh: "cpp",
  java: "java", kt: "kotlin", kts: "kotlin", cs: "cs", swift: "swift", zig: "zig",
  rb: "ruby", php: "php", lua: "lua",
  md: "markdown", mdx: "mdx", markdown: "markdown",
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
    "raise", "return", "try", "while", "with", "yield", "self",
  ]),
  js: new Set([
    "async", "await", "break", "case", "catch", "class", "const", "continue", "default",
    "delete", "do", "else", "export", "extends", "false", "finally", "for", "from", "function",
    "if", "import", "in", "instanceof", "interface", "let", "new", "null", "of", "return",
    "static", "super", "switch", "this", "throw", "true", "try", "type", "typeof", "undefined",
    "var", "void", "while", "yield",
  ]),
  bash: new Set([
    "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while", "until", "case",
    "esac", "function", "return", "local", "export", "readonly", "set", "unset", "exit",
    "echo", "printf", "cd", "ls", "grep", "awk", "sed", "find", "cat", "curl", "git", "sudo",
    "sqlite3", "python", "python3", "uv", "npm", "node", "true", "false",
  ]),
  sql: new Set([
    "SELECT", "FROM", "WHERE", "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE",
    "CREATE", "TABLE", "INDEX", "VIEW", "DROP", "ALTER", "ADD", "JOIN", "LEFT", "RIGHT",
    "INNER", "OUTER", "ON", "AS", "ORDER", "BY", "GROUP", "HAVING", "LIMIT", "OFFSET",
    "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE", "BETWEEN", "DISTINCT", "PRIMARY", "KEY",
    "FOREIGN", "REFERENCES", "PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "TRANSACTION", "CASE",
    "WHEN", "THEN", "ELSE", "END", "EXISTS", "UNION", "ALL", "ASC", "DESC",
  ]),
  c_like: new Set([
    "auto", "bool", "break", "case", "char", "const", "continue", "default", "do", "double",
    "else", "enum", "extern", "false", "float", "fn", "for", "func", "go", "if", "impl",
    "import", "int", "let", "long", "loop", "match", "mod", "mut", "nil", "null", "nullptr",
    "package", "pub", "range", "return", "self", "Self", "short", "signed", "sizeof", "static",
    "struct", "switch", "template", "this", "trait", "true", "type", "typedef", "typename",
    "unsigned", "use", "var", "void", "volatile", "where", "while",
  ]),
};

function langFamily(lang: string): string {
  const l = String(lang || "").trim().toLowerCase();
  if (l === "py" || l === "python" || l === "pyi") return "python";
  if (["js", "javascript", "mjs", "cjs", "ts", "typescript", "mts", "cts", "tsx", "jsx"].includes(l)) return "js";
  if (["sh", "bash", "zsh", "fish", "shell", "dockerfile", "makefile"].includes(l)) return "bash";
  if (["sql", "sqlite", "postgres", "postgresql"].includes(l)) return "sql";
  if (l === "json" || l === "jsonc" || l === "jsonl") return "json";
  if (["html", "htm", "xml", "svg", "vue", "svelte"].includes(l)) return "html";
  if (["css", "scss", "less"].includes(l)) return "css";
  if (["yml", "yaml", "toml", "ini", "conf", "env"].includes(l)) return "config";
  if (["md", "mdx", "markdown"].includes(l)) return "markdown";
  if (l === "diff" || l === "patch") return "diff";
  if (
    [
      "c", "h", "cpp", "cxx", "cc", "hpp", "hh", "rs", "rust", "go", "golang",
      "java", "kt", "kotlin", "cs", "swift", "zig", "rb", "ruby", "php", "lua",
    ].includes(l)
  ) {
    return "c_like";
  }
  return "";
}

function tokenizeLine(line: string, family: string): HighlightToken[] {
  if (!family || !line) return [{ text: line }];
  if (family === "diff") {
    if (line.startsWith("+") && !line.startsWith("+++")) return [{ cls: "add", text: line }];
    if (line.startsWith("-") && !line.startsWith("---")) return [{ cls: "del", text: line }];
    if (line.startsWith("@@")) return [{ cls: "kw", text: line }];
    return [{ text: line }];
  }
  if (family === "markdown") {
    if (/^\s*#{1,6}\s/.test(line)) return [{ cls: "kw", text: line }];
    if (/^\s*```/.test(line)) return [{ cls: "cmt", text: line }];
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
    rx = /(<!--[\s\S]*?-->)|(<\/?[a-zA-Z][\w:-]*)|(\/?>)|(\s[a-zA-Z_:][\w:.-]*)(?==)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')/g;
  } else if (family === "css") {
    rx = /(\/\*[\s\S]*?\*\/)|(--[a-zA-Z0-9_-]+)|(@[a-zA-Z-]+)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(#[0-9a-fA-F]{3,8}\b)|(\b\d+(?:\.\d+)?(?:px|rem|em|%|vh|vw|dvh|ms|s|deg|ch)?\b)|([a-zA-Z-]+(?=\s*:))/g;
  } else if (family === "config") {
    rx = /(#.*$)|(\[[^\]]+\])|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(^[\s-]*[a-zA-Z0-9_.-]+(?=\s*[:=]))|\b(true|false|null)\b|\b\d+(?:\.\d+)?\b/g;
  } else if (family === "python") {
    rx = /(#.*$)|("""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(@[a-zA-Z_][\w.]*)|\b(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
  } else if (family === "bash") {
    rx = /(#.*$)|("(?:\\.|[^"\\])*"|'[^']*')|(\$\{?[A-Za-z_]\w*\}?)|(--?[A-Za-z0-9_-]+)|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][\w-]*)\b/g;
  } else if (family === "sql") {
    rx = /(--.*$)|('(?:''|[^'])*'|"(?:\\.|[^"\\])*")|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
  } else {
    rx = /(\/\/.*$|\/\*[\s\S]*?\*\/)|(`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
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
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2] || m[3]) out.push({ cls: "kw", text: full });
      else if (m[4]) out.push({ cls: "attr", text: full });
      else if (m[5]) out.push({ cls: "str", text: full });
    } else if (family === "css") {
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2] || m[7]) out.push({ cls: "attr", text: full });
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
      else if (m[2]) out.push({ cls: "str", text: full });
      else if (m[3]) out.push({ cls: "attr", text: full });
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
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2]) out.push({ cls: "str", text: full });
      else if (m[3]) out.push({ cls: "num", text: full });
      else if (m[4]) {
        if (KEYWORDS.sql.has(m[4].toUpperCase())) out.push({ cls: "kw", text: m[4] });
        else out.push({ text: m[4] });
      }
    } else {
      const kwSet = family === "js" ? KEYWORDS.js : KEYWORDS.c_like;
      if (m[1]) out.push({ cls: "cmt", text: full });
      else if (m[2]) out.push({ cls: "str", text: full });
      else if (m[3]) out.push({ cls: "num", text: full });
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

export function highlightLines(code: string, lang: string): HighlightToken[][] {
  const family = langFamily(lang);
  return String(code || "").split("\n").map((line) => tokenizeLine(line, family));
}
