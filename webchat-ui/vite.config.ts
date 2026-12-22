import fs from "node:fs";
import path from "node:path";
import { gzipSync } from "node:zlib";
import { defineConfig, type Plugin } from "vite";
import { wordlessName } from "./wordless-names";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { renderArtifact } from "./src/artifacts/render";

const OUT_DIR = path.resolve(__dirname, "../packages/jarvis-host/src/jarvis_host/webchat/ui");
const API_PROXY = process.env.JARVIS_API_PROXY || "http://127.0.0.1:8765";

// Ship static starters in the Python package. Jarvis edits a copy without a JS toolchain.
function artifactTemplates(): Plugin {
  return {
    name: "jarvis-artifact-templates",
    apply: "build",
    writeBundle() {
      const dir = path.resolve(__dirname, "../packages/jarvis/src/jarvis/prompts/templates");
      const read = (file: string) => fs.readFileSync(path.resolve(__dirname, "src/artifacts", file), "utf8");
      fs.mkdirSync(dir, { recursive: true });
      for (const kind of ["report", "plan"] as const) {
        fs.writeFileSync(path.join(dir, `artifact-${kind}.html`), renderArtifact(kind, read));
      }
    },
  };
}

function normalizeOutputPlugin(): Plugin {
  return {
    name: "jarvis-normalize-output",
    closeBundle() {
      const textExts = new Set([".html", ".js", ".css", ".svg", ".json"]);
      for (const entry of fs.readdirSync(OUT_DIR)) {
        const full = path.join(OUT_DIR, entry);
        if (!fs.statSync(full).isFile()) continue;
        if (!textExts.has(path.extname(entry))) continue;
        const raw = fs.readFileSync(full, "utf-8");
        let next = raw.replace(/\r\n/g, "\n");
        if (entry === "index.html") {
          next = next.replace(/<(script|link rel="stylesheet")([^>]*?) crossorigin(?=[ >])/g, "<$1$2");
        }
        if (!next.endsWith("\n")) next += "\n";
        if (next !== raw) fs.writeFileSync(full, next, "utf-8");
      }
    },
  };
}

/** KaTeX's stylesheet lists each font as woff2, woff and ttf; every browser the page supports
    takes woff2, so the other two are left out of the build. */
function katexWoff2OnlyPlugin(): Plugin {
  return {
    name: "jarvis-katex-woff2-only",
    enforce: "pre",
    transform(code, id) {
      if (!/katex(\.min)?\.css$/.test(id.split("?")[0])) return null;
      return code.replace(/,\s*url\([^)]+\.(?:woff|ttf)\)\s*format\("(?:woff|truetype)"\)/g, "");
    },
  };
}

/** The wake word's engine, gzipped: 15 MB as it is, 4 MB this way wherever the page is hosted. */
function wakeEnginePlugin(): Plugin {
  const engine = path.resolve(__dirname, "node_modules/onnxruntime-web/dist/ort-wasm-simd-threaded.wasm");
  return {
    name: "jarvis-wake-engine",
    closeBundle() {
      fs.rmSync(path.join(OUT_DIR, "assets"), { recursive: true, force: true }); // the same, not gzipped
      fs.writeFileSync(path.join(OUT_DIR, "wake-engine.wasm.gz"), gzipSync(fs.readFileSync(engine), { level: 9 }));
    },
  };
}

export default defineConfig({
  plugins: [katexWoff2OnlyPlugin(), react(), tailwindcss(), wakeEnginePlugin(), normalizeOutputPlugin(), artifactTemplates()],
  worker: {
    format: "es",
    // Without `minify: false` Rolldown prints the file anew after terser, a third larger.
    rolldownOptions: { output: { entryFileNames: "chat-wake.js", minify: false } },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
      "@contracts": path.resolve(__dirname, "../contracts"),
    },
  },
  base: "/",
  publicDir: "public",
  build: {
    outDir: OUT_DIR,
    emptyOutDir: true,
    minify: "terser",
    terserOptions: { mangle: { nth_identifier: { get: wordlessName } } },
    cssCodeSplit: false,
    // Fonts stay files: the Content-Security-Policy refuses data: fonts.
    assetsInlineLimit: (file) => (/\.woff2?$/.test(file) ? false : undefined),
    sourcemap: false,
    rolldownOptions: {
      input: path.resolve(__dirname, "index.html"),
      output: {
        format: "es",
        // One script file, except KaTeX: it loads on its own the first time a reply holds math.
        entryFileNames: "chat.js",
        chunkFileNames: "chat-[name].js",
        assetFileNames: (assetInfo) => {
          if (assetInfo.name?.endsWith(".css")) return "chat.css";
          return "[name][extname]";
        },
      },
    },
  },
  server: {
    port: 5173,
    fs: { allow: [".", "../contracts"] },
    proxy: {
      "/api": API_PROXY,
      "/auth": API_PROXY,
      "/spotify": API_PROXY,
    },
  },
});
