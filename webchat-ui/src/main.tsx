import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "katex/dist/katex.min.css";
import "./index.css";
import { App } from "./App";
import { pendingDeviceCode } from "./lib/devices";
import { installTooltips } from "./lib/tooltips";

// Keep a /device code before sign-in can send the page back to "/".
pendingDeviceCode();

installTooltips();

// Text fields match :focus-visible even on a mouse click. Keep keyboard focus distinct.
document.addEventListener("pointerdown", () => {
  document.documentElement.dataset.pointerFocus = "true";
}, true);
document.addEventListener("keydown", event => {
  if (event.key === "Tab" || event.key.startsWith("Arrow") || event.key === "Escape") {
    delete document.documentElement.dataset.pointerFocus;
  }
}, true);

const rootEl = document.getElementById("root");
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
