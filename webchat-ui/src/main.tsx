import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "katex/dist/katex.min.css";
import "./index.css";
import { App } from "./App";
import { pendingDeviceCode } from "./lib/devices";

// Keep a /device code before sign-in can send the page back to "/".
pendingDeviceCode();

const rootEl = document.getElementById("root");
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
