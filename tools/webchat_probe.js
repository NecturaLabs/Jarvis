// SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
// SPDX-License-Identifier: GPL-3.0-or-later

// Logs the page's send/steer/stop/follow calls and the run events they stream into window.__jlog.
(() => {
  const log = (window.__jlog = []);
  const t0 = Date.now();
  const stamp = () => Date.now() - t0;
  const orig = window.fetch.bind(window);
  const short = (v) => (typeof v === "string" ? v.slice(0, 70) : v);
  window.fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input.url;
    let path = "";
    try { path = new URL(url, location.href).pathname; } catch { path = String(url); }
    const watch = /\/api\/(send|steer|stop|run\/follow|queue\/[a-z]+|chats\/delete|chat)$/.test(path);
    let body;
    if (watch && init && typeof init.body === "string") {
      try { body = JSON.parse(init.body); } catch { body = init.body.slice(0, 80); }
    }
    if (watch) {
      const b = body && typeof body === "object" ? { ...body } : body;
      if (b && typeof b === "object" && b.message) b.message = short(b.message);
      log.push({ t: stamp(), dir: "req", path, body: b });
    }
    let res;
    try {
      res = await orig(input, init);
    } catch (e) {
      if (watch) log.push({ t: stamp(), dir: "fetcherr", path, e: String(e) });
      throw e;
    }
    if (watch && path !== "/api/chat") {
      log.push({ t: stamp(), dir: "res", path, status: res.status });
      const clone = res.clone();
      (async () => {
        const reader = clone.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let i;
          while ((i = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, i);
            buf = buf.slice(i + 1);
            if (!line.trim()) continue;
            try {
              const ev = JSON.parse(line);
              if (ev.type === "audio" || ev.type === "ping") continue;
              const s = { t: stamp(), dir: "ev", path, type: ev.type, seq: ev.seq };
              for (const k of ["items", "held", "saved", "count", "kind", "label", "error", "place", "waiting", "ahead", "id", "busy_chat", "request", "steered", "outcome"]) {
                if (ev[k] !== undefined) s[k] = short(ev[k]);
              }
              if (ev.type === "done" || ev.type === "draft") s.text = short(ev.text || "");
              if (ev.type === "text") s.text = short(ev.text || "");
              log.push(s);
            } catch {
              log.push({ t: stamp(), dir: "raw", path, line: line.slice(0, 200) });
            }
          }
        }
        if (buf.trim()) log.push({ t: stamp(), dir: "body", path, line: buf.slice(0, 300) });
        log.push({ t: stamp(), dir: "end", path });
      })().catch((e) => log.push({ t: stamp(), dir: "readerr", path, e: String(e) }));
    }
    return res;
  };
})();
