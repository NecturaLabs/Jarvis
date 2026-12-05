// Apply any saved theme choice before first paint so strict CSP avoids a theme flash.
try {
  const saved = localStorage.getItem("jarvis-theme");
  if (saved === "dark" || saved === "light") {
    document.documentElement.dataset.theme = saved;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute("content", saved);
  }
} catch {
  // Storage unavailable; fall back to system prefers-color-scheme.
}
