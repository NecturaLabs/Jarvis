// Apply saved theme and accessibility preferences before first paint so strict CSP avoids a flash.
try {
  const root = document.documentElement;
  const saved = localStorage.getItem("jarvis-theme");
  if (saved === "dark" || saved === "light") {
    root.dataset.theme = saved;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute("content", saved);
    const tcColor = saved === "dark" ? "#0f1012" : "#f5f5f6";
    document.querySelectorAll('meta[name="theme-color"]').forEach((m) => {
      m.setAttribute("content", tcColor);
    });
  }
  const textSize = localStorage.getItem("jarvis-text-size");
  if (textSize === "lg" || textSize === "xl") root.dataset.textSize = textSize;
  if (localStorage.getItem("jarvis-response-mode") === "blocks") root.dataset.responseMode = "blocks";
  const contrast = localStorage.getItem("jarvis-contrast");
  // The system's own request for more contrast counts until the viewer chooses here.
  if (contrast === "high" || (contrast === null && matchMedia("(prefers-contrast: more)").matches)) root.dataset.contrast = "high";
  if (localStorage.getItem("jarvis-motion") === "reduce") root.dataset.motion = "reduce";
  if (localStorage.getItem("jarvis-spacing") === "relaxed") root.dataset.spacing = "relaxed";
  if (localStorage.getItem("jarvis-underline-links") === "always") root.dataset.underlineLinks = "always";
} catch {
  // Storage unavailable; fall back to system preferences.
}
