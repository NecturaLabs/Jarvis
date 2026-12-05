export interface HighlightToken {
  cls?: string;
  text: string;
}

const LANG_LABELS: Record<string, string> = {
  py: "Python", python: "Python",
  js: "JavaScript", javascript: "JavaScript", mjs: "JavaScript", cjs: "JavaScript",
  ts: "TypeScript", typescript: "TypeScript", tsx: "TSX", jsx: "JSX",
  sh: "Bash", bash: "Bash", zsh: "Zsh", shell: "Shell",
  json: "JSON", jsonc: "JSON",
  sql: "SQL", sqlite: "SQL", postgres: "SQL", postgresql: "SQL",
  html: "HTML", xml: "XML", svg: "SVG",
  css: "CSS", scss: "SCSS",
  yml: "YAML", yaml: "YAML", toml: "TOML", ini: "INI",
  rs: "Rust", rust: "Rust",
  go: "Go", golang: "Go",
  c: "C", h: "C", cpp: "C++", cxx: "C++", cc: "C++", hpp: "C++",
  md: "Markdown", markdown: "Markdown",
  diff: "Diff", patch: "Diff",
  txt: "Plain text", text: "Plain text", ascii: "Diagram",
};

const LANG_FROM_EXT: Record<string, string> = {
  py: "python", js: "js", mjs: "js", cjs: "js", jsx: "jsx",
  ts: "ts", tsx: "tsx", sh: "bash", bash: "bash", zsh: "bash",
  json: "json", sql: "sql", html: "html", htm: "html", xml: "xml", svg: "xml",
  css: "css", scss: "css", yml: "yaml", yaml: "yaml", toml: "toml",
  rs: "rust", go: "go", c: "c", h: "c", cpp: "cpp", hpp: "cpp",
  diff: "diff", patch: "diff",
};

export function langFromPath(path: string): string {
  const ext = String(path || "").split(".").pop()?.toLowerCase() || "";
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
  if (l === "py" || l === "python") return "python";
  if (["js", "javascript", "mjs", "cjs", "ts", "typescript", "tsx", "jsx"].includes(l)) return "js";
  if (["sh", "bash", "zsh", "shell"].includes(l)) return "bash";
  if (["sql", "sqlite", "postgres", "postgresql"].includes(l)) return "sql";
  if (l === "json" || l === "jsonc") return "json";
  if (["html", "xml", "svg"].includes(l)) return "html";
  if (l === "css" || l === "scss") return "css";
  if (["yml", "yaml", "toml", "ini"].includes(l)) return "config";
  if (l === "diff" || l === "patch") return "diff";
  if (["c", "h", "cpp", "cxx", "cc", "hpp", "rs", "rust", "go", "golang"].includes(l)) return "c_like";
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
