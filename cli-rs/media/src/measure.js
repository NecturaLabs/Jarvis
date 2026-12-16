(async()=>{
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
  /(^|\.)example\.(com|net|org)\.?$/i.test(a.hostname)
);
const downloadMismatchCount=[...document.querySelectorAll("a[download]")].filter(a=>{
  const label=(a.getAttribute("aria-label")||a.textContent).toLowerCase();
  const ext=a.download.split(".").pop().toLowerCase();
  return /\bpdf\b/.test(label) && ((a.download.includes(".") && ext!=="pdf") ||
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
}).slice(0,15).map(e=>e.textContent.slice(0,100))}})()
