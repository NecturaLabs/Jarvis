import fs from "node:fs";
import path from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const OUT_DIR = path.resolve(__dirname, "../src/jarvis/webchat/ui");
const API_PROXY = process.env.JARVIS_API_PROXY || "http://127.0.0.1:8765";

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

export default defineConfig({
  plugins: [react(), tailwindcss(), normalizeOutputPlugin()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  base: "/",
  publicDir: "public",
  esbuild: {
    minifyIdentifiers: false,
  },
  build: {
    outDir: OUT_DIR,
    emptyOutDir: true,
    cssCodeSplit: false,
    sourcemap: false,
    rollupOptions: {
      input: path.resolve(__dirname, "index.html"),
      output: {
        format: "es",
        inlineDynamicImports: true,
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
    proxy: {
      "/api": API_PROXY,
      "/auth": API_PROXY,
      "/spotify": API_PROXY,
    },
  },
});
