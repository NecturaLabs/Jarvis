"""Bounded observations from a static preview. Nothing from a page is a command."""

import hashlib
import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from jarvis.operations import OperationError, Result

ACTIONS = ("viewport", "reload", "wheel", "mousemove", "evaluate", "console", "errors")
KEYS = [
    "Tab",
    "Shift+Tab",
    "Enter",
    "Escape",
    "Space",
    "PageDown",
    "PageUp",
    "Home",
    "End",
    "ArrowLeft",
    "ArrowRight",
    "ArrowDown",
    "ArrowUp",
]
EXPECT = [
    "down",
    "up",
    "right",
    "left",
    "stationary",
    "fits",
    "dialog_open",
    "dialog_closed",
    "focus_kept",
    "focus_moved",
    "focus_inside",
    "focus_selected",
    "inner_scroll",
]
# This expression is constant. No selectors, URLs or text supplied by the caller.
OBSERVE = """(async () => {
 const el = document.activeElement, root = document.documentElement;
 const dialog = [...document.querySelectorAll('dialog[open],[role="dialog"]')]
    .find(d=>d.getClientRects().length);
 const r = el?.getBoundingClientRect();
 const ids = window[Symbol.for("jarvis.focus")] ??= new WeakMap();
 if (el && !ids.has(el)) ids.set(el, crypto.randomUUID());
 const scroll = dialog && [dialog,...dialog.querySelectorAll('*')].slice(0,300)
    .find(e=>e.scrollHeight>e.clientHeight && /auto|scroll/.test(getComputedStyle(e).overflowY));
 const selected = e => !!e?.matches(
   ':checked,[aria-selected="true"],[aria-pressed="true"],[aria-checked="true"]');
 const items = [...document.querySelectorAll(
   'button,a[href],input,select,textarea,[role=button],[role=option],'+
   '[role=tab],article,[role=listitem],[aria-selected],[aria-pressed],[aria-checked]')];
 const visible = items.slice(0,300).filter(e=>e.getClientRects().length &&
   e.checkVisibility({opacityProperty:true,visibilityProperty:true}));
 const label = e => (e.id || e.getAttribute('aria-label') || e.innerText || e.tagName).slice(0,48);
 const choices = visible.filter(selected);
 let incomplete = items.length>300;
 const state = visible.map((e,index) => {
   const sensitive = e.matches('input[type=password],input[type=file]');
   const value = sensitive ? '' : String(e.value ?? '');
   const name = [e.tagName,e.id,e.getAttribute('aria-label'),e.innerText?.slice(0,129)];
   if (sensitive || value.length>128 || name.some(x=>x?.length>128)) incomplete = true;
   const options = e.tagName==='SELECT' ? [...e.selectedOptions].map(o=>o.index) : [];
   if (options.length>128) incomplete = true;
   return [index,name,value.slice(0,128),options.slice(0,128),selected(e),e.disabled];
 });
 const bytes = new TextEncoder().encode(incomplete ? '' : JSON.stringify(state));
 const hash = new Uint8Array(await crypto.subtle.digest('SHA-256',bytes));
 const controls = incomplete ? '' : [...hash].map(x=>x.toString(16).padStart(2,'0')).join('');
 return {x:scrollX,y:scrollY,width:innerWidth,height:innerHeight,
 pageWidth:root.scrollWidth,pageHeight:root.scrollHeight,
 dialog:!!dialog,inner:scroll?.scrollTop ?? -1,
 focusId:el ? ids.get(el) : null, bodyFocus:el===document.body,
 focus:[el?.tagName,el?.id,el?.getAttribute('aria-label'),
   el?.innerText?.slice(0,60)].join(' ').slice(0,120),
 box:r && [r.x,r.y,r.width,r.height].map(Math.round),
 inDialog:!!dialog?.contains(el),focusSelected:selected(el),
   status:performance.getEntriesByType("navigation")[0]?.responseStatus ?? 0,
 failed:performance.getEntriesByType("resource").filter(e=>e.responseStatus>=400 &&
   (new URL(e.name).pathname!=="/favicon.ico" || document.querySelector('link[rel~=icon]')))
   .slice(-5).map(e=>[new URL(e.name).pathname.slice(-80),e.responseStatus]),
 focusIndex:items.indexOf(el),controls,selected:choices.slice(0,8).map(label),
 visible:visible.slice(0,12).map(label),
 partial:incomplete || visible.length>12 || choices.length>8};
})()"""


def properties() -> dict[str, object]:
    """Extra arguments available only to the isolated Web preview."""
    offset = {"type": "integer", "minimum": -3000, "maximum": 3000}
    size = {"type": "integer", "minimum": 240, "maximum": 2048}
    return {
        "action": {
            "type": "string",
            "enum": ["element", "key", "wheel", "resize", "reload", "observe"],
        },
        "key": {"type": "string", "enum": KEYS},
        "dx": offset,
        "dy": offset,
        "width": size,
        "height": size,
        "expect": {"type": "string", "enum": EXPECT},
    }


def commands(args: dict[str, Any]) -> list[list[str]]:
    """Translate one validated action with no extra or missing operands.

    Raises:
        OperationError: the operands do not fit the requested action.
    """
    action = args.get("action", "element")
    operands = args.keys() - {"action", "expect"}
    if action == "element" and "element" in args and operands <= {"element", "text", "submit"}:
        return []
    if action == "key" and operands == {"key"} and args["key"] in KEYS:
        return [["press", args["key"]]]
    if action == "wheel" and operands <= {"dx", "dy"} and (args.get("dx") or args.get("dy")):
        return [["mouse", "wheel", str(args.get("dy", 0)), str(args.get("dx", 0))]]
    if action == "resize" and operands == {"width", "height"}:
        return [["set", "viewport", str(args["width"]), str(args["height"])]]
    if action in {"reload", "observe"} and not operands:
        return [["reload"]] if action == "reload" else []
    msg = "Give one preview action and only its required arguments."
    raise OperationError(msg)


@dataclass(frozen=True, slots=True)
class Observation(Result):
    """Only the worker can attach the outcome of a measured check."""

    build: str = ""
    check: str = ""
    measured: str = ""
    initial: str | None = None
    viewport: tuple[int, int] = (0, 0)


def initial_state(before: dict[str, Any]) -> str:
    """Compare repeatable page state without storing page text or a session's random focus id."""
    if not before.get("controls"):
        return ""
    stable = {key: value for key, value in before.items() if key != "focusId"}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def compare(before: dict[str, Any], after: dict[str, Any], expect: str) -> bool:
    """Evaluate one explicit predicate on complete, same-build observations."""
    if not expect or before.get("status") != HTTPStatus.OK or after.get("status") != HTTPStatus.OK:
        return False
    keys = ("x", "y", "width", "height", "pageWidth", "pageHeight", "inner")
    if not all(type(row.get(key)) in {int, float} for row in (before, after) for key in keys):
        return False
    if expect in {"focus_kept", "focus_moved"}:
        old, new = before.get("focusId"), after.get("focusId")
        return bool(
            isinstance(old, str)
            and isinstance(new, str)
            and not after.get("bodyFocus")
            and old
            and new
            and (old == new) == (expect == "focus_kept")
        )
    return {
        "down": after["y"] > before["y"],
        "up": after["y"] < before["y"],
        "right": after["x"] > before["x"],
        "left": after["x"] < before["x"],
        "stationary": all(before[k] == after[k] for k in ("x", "y")),
        "inner_scroll": after["inner"] > before["inner"] >= 0,
        "fits": 0 < after["pageWidth"] <= after["width"],
        "dialog_open": after.get("dialog") is True,
        "dialog_closed": after.get("dialog") is False,
        "focus_inside": after.get("dialog") is True and after.get("inDialog") is True,
        "focus_selected": after.get("focusSelected") is True,
    }.get(expect, False)
