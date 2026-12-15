"""Static preview helper. Runs under bubblewrap with a private loopback and no home."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import resource
import sys
import threading
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override
from urllib.parse import unquote, urlsplit

_MAX_CAPTURE = 3 * 1024 * 1024
CSP = (
    "sandbox allow-same-origin allow-scripts; "
    "default-src 'self'; img-src 'self' data:; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-src 'none'; "
    "worker-src 'none'; form-action 'none'; frame-ancestors 'none'; connect-src 'self'; "
    "report-uri /_preview/blocked"
)
_MEASURE = """(async()=>{
await document.fonts.ready;
await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
let focus=document.activeElement;
const broken=[...document.querySelectorAll('a[href^="#"]')].filter(a=>{
  let id;
  try { id=decodeURIComponent(a.getAttribute("href").slice(1)); }
  catch { return true; }
  return !id || (id.toLowerCase()!=="top" && !document.getElementById(id)
    && ![...document.getElementsByName(id)].some(n=>n.tagName==="A"));
});
const examples=[...document.links].filter(a=>
  ["http:","https:"].includes(a.protocol) &&
  /(^|\\.)example\\.(com|net|org)\\.?$/i.test(a.hostname)
);
const downloadMismatchCount=[...document.querySelectorAll("a[download]")].filter(a=>{
  const label=(a.getAttribute("aria-label")||a.textContent).toLowerCase();
  const ext=a.download.split(".").pop().toLowerCase();
  return /\\bpdf\\b/.test(label) && ((a.download.includes(".") && ext!=="pdf") ||
    (a.protocol==="data:" && !a.href.toLowerCase().startsWith("data:application/pdf")));
}).length;
const doc=document.documentElement;
const pinned=[...document.querySelectorAll("header,nav,[role=banner]")].filter(e=>{
  const box=e.getBoundingClientRect();
  return ["fixed","sticky"].includes(getComputedStyle(e).position)
    && box.top<=1 && box.bottom>0 && box.width>innerWidth/2;
});
const headerBottom=Math.max(0,...pinned.map(e=>e.getBoundingClientRect().bottom));
const atRiskAnchors=[];
if(headerBottom){
  const padding=parseFloat(getComputedStyle(doc).scrollPaddingTop)||0;
  for(const a of document.querySelectorAll('nav a[href^="#"]')){
    let target;
    try { target=document.getElementById(decodeURIComponent(a.hash.slice(1))); }
    catch { continue; }
    if(!target||!target.getClientRects().length) continue;
    const title=target.querySelector("h1,h2,h3")||target;
    const y=target.getBoundingClientRect().top+scrollY;
    const margin=parseFloat(getComputedStyle(target).scrollMarginTop)||0;
    const jump=Math.max(0,Math.min(y-padding-margin,doc.scrollHeight-innerHeight));
    if(title.getBoundingClientRect().top+scrollY-jump<headerBottom-1)
      atRiskAnchors.push(a.hash.slice(0,100));
    if(atRiskAnchors.length===8) break;
  }
}
const hiddenMainCount=[...document.querySelectorAll('main,[role="main"]')].filter(e=>
  !e.checkVisibility({opacityProperty:true,visibilityProperty:true}) || !e.offsetHeight
).length;
const overflowing=[];
if(document.documentElement.scrollWidth>innerWidth+1){
  for(const e of document.querySelectorAll("body *")){
    const b=e.getBoundingClientRect();
    if(b.right+scrollX<=innerWidth+1 && b.left+scrollX>=-1) continue;
    const name=e.localName+(e.id?"#"+e.id:e.classList[0]?"."+e.classList[0]:"");
    overflowing.push([name.slice(0,80),Math.round(b.left+scrollX),Math.round(b.right+scrollX)]);
    if(overflowing.length===12) break;
  }
}
return {width:innerWidth,height:innerHeight,x:scrollX,y:scrollY,hiddenMainCount,overflowing,
scrollWidth:document.documentElement.scrollWidth,scrollHeight:document.documentElement.scrollHeight,
brokenAnchorCount:broken.length,exampleLinkCount:examples.length,downloadMismatchCount,atRiskAnchors,
brokenAnchors:broken.slice(0,8).map(a=>a.getAttribute("href").slice(0,100)),
focus:[focus?.tagName,focus?.getAttribute('aria-label'),focus?.textContent?.slice(0,100)],
clipped:[...document.querySelectorAll('button,h1,h2,h3,dd,dt,p,svg text')].filter(e=>{
let b=e.getBoundingClientRect(),s=e.closest('svg')?.getBoundingClientRect();
return e.scrollWidth>e.clientWidth+1&&e.clientWidth ||
(s&&(b.left<s.left-1||b.right>s.right+1||b.top<s.top-1||b.bottom>s.bottom+1))
}).slice(0,15).map(e=>e.textContent.slice(0,100))}})()"""


class PreviewHandler(BaseHTTPRequestHandler):
    """Serve one immutable build and count missing resources."""

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        """Count blocked resources even when the browser never issues a GET."""
        if urlsplit(self.path).path == "/_preview/blocked":
            blocked.append(None)
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        """Serve bytes from the in-memory manifest, including requests through the proxy."""
        address = f"127.0.0.1:{cast('ThreadingHTTPServer', self.server).server_port}"
        parts = urlsplit(self.path)
        key = unquote(parts.path)
        if key == "/":
            key = "/index.html"
        if (
            self.headers.get("Host") != address
            or parts.netloc != address
            or parts.scheme != "http"
            or self.headers.get("Upgrade")
            or key not in files
        ):
            if parts.netloc == address and key != "/favicon.ico":
                missing.add(key)
            self.send_error(404)
            return
        data = files[key]
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Type", mimetypes.guess_file_type(key)[0] or "application/octet-stream"
        )
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        served.add(key)


type Batch = Callable[[list[list[str]]], list[dict[str, Any]]]


def _observe(action: list[str], batch: Batch, address: str) -> dict[str, Any]:
    rows = batch(
        [
            *([action] if action else []),
            ["get", "url"],
            ["eval", _MEASURE],
            ["snapshot", "-i"],
            ["errors"],
            ["console"],
        ]
    )
    if not rows[-5]["url"].startswith("http://" + address + "/") or "/index.html" not in served:
        raise ValueError("Preview origin changed.")
    measured = rows[-4]["result"]
    measured.update(
        clippedCount=len(measured["clipped"]), networkErrors=len(missing) + len(blocked)
    )
    return {
        "origin": "http://" + address,
        "assets": len(served),
        "measurements": measured,
        "controls": rows[-3]["snapshot"][:12000],
        "errors": str(rows[-2].get("errors", []))[:1024],
        "console": str(rows[-1].get("messages", []))[:1024],
    }


files: dict[str, bytes] = {}
served: set[str] = set()
missing: set[str] = set()
blocked: deque[None] = deque(maxlen=1024)


def _capture(batch: Batch, address: str) -> str:
    # Fixed destination on the private tmpfs. Only return pixels for the local page.
    path = Path("/profile/viewport.png")
    try:
        path.unlink(missing_ok=True)
        rows = batch([["screenshot", str(path)], ["get", "url"]])
        if not rows[-1]["url"].startswith("http://" + address + "/"):
            return ""
        if path.stat().st_size <= _MAX_CAPTURE:
            return base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError, ValueError, KeyError:
        return ""
    finally:
        path.unlink(missing_ok=True)
    return ""


def serve(batch: Batch) -> None:
    """Check the mounted snapshot, then accept actions from the private parent pipe.

    Raises:
        SystemExit: the mounted bytes differ from the expected build.
    """
    resource.setrlimit(resource.RLIMIT_FSIZE, (64000000, 64000000))
    root = Path("/build")
    files.update(
        {"/" + str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    )
    manifest = {name[1:]: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest() != sys.argv[1]:
        raise SystemExit(1)
    with ThreadingHTTPServer(("127.0.0.1", 0), PreviewHandler) as server:
        address = f"127.0.0.1:{server.server_port}"
        os.environ["AGENT_BROWSER_PROXY"] = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True, name="jarvis-preview").start()
        for line in sys.stdin:
            command = json.loads(line)
            capture = command[:1] == ["capture"]
            if capture:
                command = command[1:]
            if command == ["open"]:
                command = ["open", "http://" + address + "/"]
            observed = _observe(command, batch, address)
            prefix = _capture(batch, address) + "\t" if capture else ""
            print(prefix + json.dumps(observed), flush=True)
