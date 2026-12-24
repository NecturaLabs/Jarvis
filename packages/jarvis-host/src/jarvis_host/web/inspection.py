"""What is looked at in a static preview (`Browser.observe`). Nothing from a page is a command."""

ACTIONS = ("viewport", "reload", "wheel", "mousemove", "evaluate", "console", "errors")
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
