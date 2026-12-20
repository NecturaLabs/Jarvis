// Run inside the benchmark's private network namespace, against a frozen build.
import { createHash } from "node:crypto";
import { readFileSync, readdirSync, lstatSync } from "node:fs";
import { join } from "node:path";

const [dist, catalogue] = Bun.argv.slice(2);
const films = JSON.parse(readFileSync(catalogue, "utf8"));
const days = [...new Set(films.map(f=>f[2]))];
const genres = [...new Set(films.map(f=>f[3]))];
const results = {};
const observations = {};
const digest = data => createHash("sha256").update(data).digest("hex");
const assets = new Map();
for (const file of readdirSync(dist,{recursive:true}).sort()) {
  const path=join(dist,file);
  if (lstatSync(path).isFile()) assets.set("/"+file,readFileSync(path));
}
const manifest = Object.fromEntries([...assets].map(([name,data])=>[name,digest(data)]));
const revision = digest(JSON.stringify(manifest));
const server = Bun.serve({hostname:"127.0.0.1", port:0, fetch(request) {
  const path=new URL(request.url).pathname;
  const name=path==="/"?"/index.html":path;
  const bytes=assets.get(name);
  if (!bytes) return new Response(null,{status:404});
  const type=Bun.file(join(dist,name)).type;
  return new Response(bytes,{headers:{"Content-Type":type,"Cache-Control":"no-store",
    "Content-Security-Policy":"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'none'; object-src 'none'; frame-src 'none'"}});
}});
const url=server.url.href;
const session="film-"+process.pid;
async function browser(...args) {
  const child=Bun.spawn(["agent-browser","--session",session,"--json",...args],{
    stdout:"pipe",stderr:"pipe",env:{...process.env,AGENT_BROWSER_DEFAULT_TIMEOUT:"1500"}
  });
  const [out,err,status]=await Promise.all([child.stdout.text(),child.stderr.text(),child.exited]);
  if(status) throw Error(err||out);
  const row=JSON.parse(out);
  if (!row.success) throw Error(row.error);
  return row.data?.result;
}
const evaluate = js=>browser("eval",js);
const click = selector=>browser("click",selector);
const key = k=>browser("press",k);
const settle=()=>evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))");
const list=()=>evaluate("[...document.querySelectorAll('[data-film] [data-title]')].map(b=>b.textContent.trim()).sort()");
const matches = (a,b)=>JSON.stringify(a)===JSON.stringify(b);
const sheet = '[role="dialog"]';
const opener = control=>'[data-film="salt"] [data-'+control+']';
async function check(name,test) {
  try { results[name]=(await test())?"verified":"failed"; }
  catch(error) {results[name]="failed"; observations[name]=String(error).slice(0,200);}
}
async function reset(value="[]") {
  await evaluate("localStorage.setItem('favorites',"+JSON.stringify(value)+")");
  await browser("reload");
  await settle();
}
async function pairs() {
  for(const order of ["day","genre"]) {
    for(const day of days) for(const genre of genres) {
      const name=[order,day,genre].join("/");
      await check(name,async()=>{
        await browser("select","[data-genre]","All");
        const other=days.find(d=>d!==day);
        await click('[data-day="'+other+'"]');
        const setDay=()=>click('[data-day="'+day+'"]');
        const setGenre=()=>browser("select","[data-genre]",genre);
        if(order==="day") {await setDay();await setGenre();}
        else {await setGenre();await setDay();}
        await settle();
        const expected=films.filter(f=>f[2]===day&&f[3]===genre).map(f=>f[1]).sort();
        const titles=await list();
        observations[name]={titles,expected};
        return matches(titles,expected)&&(titles.length>0||await evaluate("!!document.querySelector('[data-empty]')?.innerText.trim()"));
      });
    }
  }
}
const friday=films.filter(f=>f[2]==="Friday").map(f=>f[1]).sort();
const emptyText=()=>evaluate("document.querySelector('[data-empty]')?.textContent.trim()||''");
const countIs=n=>evaluate("document.querySelector('[data-favorites]')?.textContent.match(/\\d+/)?.[0]==='"+n+"'");
const stored=async ids=>matches(await evaluate("JSON.parse(localStorage.getItem('favorites'))"),ids);
const startsInside=()=>evaluate(`!!document.querySelector('${sheet}')?.contains(document.activeElement)`);
async function grid() {
  await check("default",async()=>matches(await list(),friday));
  const illustrations=new Set();
  for(const day of days) {
    await click('[data-day="'+day+'"]');
    for(const [id,title,,_type,minutes,country] of films.filter(f=>f[2]===day)) {
      const selector='[data-film="'+id+'"]';
      const info=await evaluate(`(()=>{
        const c=document.querySelector('${selector}'),art=c?.querySelector('[data-art]');
        const rect=art?.getBoundingClientRect();
        const svg=art?.matches("svg")?art:art?.querySelector("svg");
        const img=art?.matches("img")?art:art?.querySelector("img");
        const canvas=art?.matches("canvas")?art:art?.querySelector("canvas");
        const painted=svg?.getBBox().width>0&&svg.getBBox().height>0||
          img?.complete&&img.naturalWidth>0&&img.naturalHeight>0||
          canvas&&canvas.width>0&&canvas.height>0&&canvas.getContext('2d')?.getImageData(0,0,canvas.width,canvas.height).data.some(x=>x>0)||
          art&&getComputedStyle(art).backgroundImage!=='none';
        return {text:c?.innerText||'',art:painted&&rect.width>0&&rect.height>0?(canvas?canvas.toDataURL():art.outerHTML):'',
          title:c?.querySelector('button[data-title]')?.textContent.trim()};
      })()`);
      results[id+"/art"]=info.art?"verified":"failed";
      observations[id+"/art"]=digest(info.art);
      if(info.art)illustrations.add(digest(info.art));
      const duration=new RegExp("\\b"+minutes+"\\s*(?:m\\b|min(?:ute)?s?\\b)","i");
      const hours=new RegExp("\\b"+Math.floor(minutes/60)+"\\s*h(?:ours?)?\\s*"+minutes%60+"\\s*m","i");
      results[id+"/details"]=(duration.test(info.text)||hours.test(info.text))&&info.text.includes(country)?"verified":"failed";
      for(const control of ["title","poster"]) {
        await check(id+"/"+control,async()=>{
          if(control==="title"&&info.title!==title)return false;
          try {
            await click(selector+" button[data-"+control+"]");
            await settle();
            return await evaluate(`document.querySelector('${sheet} h2')?.textContent.trim()===${JSON.stringify(title)}`);
          } finally {
            await key("Escape");
            await settle();
            if(await evaluate(`!!document.querySelector('${sheet}')`)) {
              await reset();
              await click('[data-day="'+day+'"]');
            }
          }
        });
      }
    }
  }
  results.distinctArt=illustrations.size===films.length?"verified":"failed";
}
async function layout() {
  for(const [w,h] of [[1440,960],[768,1024],[390,844],[320,568]]) {
    await browser("set","viewport",String(w),String(h));
    await reset();
    for(const action of ["wheel","keyboard"]) {
      await check(w+"/"+action,async()=>{
        await evaluate("history.scrollRestoration='manual';scrollTo(0,0)");
        await browser("wait","200");
        const before=await evaluate("scrollY");
        await browser("mouse","move","150","300");
        if(action==="wheel") await browser("mouse","wheel","640","0");
        else await key("PageDown");
        await browser("wait","350");
        const after=await evaluate("scrollY");
        observations[w+"/"+action]=[before,after];
        const fits=await evaluate("document.documentElement.scrollHeight<=innerHeight&&[document.body,document.documentElement].every(el=>!['hidden','clip'].includes(getComputedStyle(el).overflowY))");
        return before===0&&(after>before||fits);
      });
    }
    for(const kind of ["grid","dialog"]) {
      await check(w+"/"+kind,async()=>{
        const anchor='[data-film="chapel"] [data-title]';
        if(kind==="dialog")await click(anchor);
        const selector=kind==="grid"?anchor:sheet+" h2";
        const fit=await evaluate(`(()=>{const el=document.querySelector('${selector}');if(!el)return false;
          const rect=el.getBoundingClientRect();const range=document.createRange();range.selectNodeContents(el);
          return el.textContent.trim()==='Chapel of Borrowed Voices'&&el.scrollWidth<=el.clientWidth+1&&el.scrollHeight<=el.clientHeight+1&&rect.left>=0&&rect.right<=innerWidth&&[...range.getClientRects()].every(r=>r.left>=rect.left-1&&r.right<=rect.right+1)})()`);
        if(kind==="dialog")await key("Escape");
        return fit;
      });
    }
  }
}
async function dialog() {
  await browser("set","viewport","768","1024");
  for(const control of ["poster","title"]) {
    for(const way of ["Escape","close","backdrop"]) {
      await reset();
      await check(control+"/"+way,async()=>{
        await click(opener(control));
        await settle();
        if(!await evaluate(`!!document.querySelector('${sheet}')`))return false;
        if(way==="Escape")await key("Escape");
        if(way==="close")await click("[data-close]");
        if(way==="backdrop") {await browser("mouse","move","3","3");await browser("mouse","down");await browser("mouse","up");}
        await settle();
        return evaluate(`!document.querySelector('${sheet}')&&document.activeElement===document.querySelector('${opener(control)}')`);
      });
    }
  }
  for(const dir of ["Tab","Shift+Tab"]) {
    await reset();
    await check("cycle/"+dir,async()=>{
      await click(opener("poster"));
      await settle();
      const seen=new Set();
      if(!await startsInside())return false;
      const count=await evaluate(`[...document.querySelector('${sheet}').querySelectorAll('button,a[href],input,textarea,select,[tabindex],[contenteditable=true]')].filter(e=>e.tabIndex>=0&&!e.disabled&&e.getClientRects().length).length`);
      for(let i=0;i<=count;i++){
        await key(dir);
        const active=await evaluate(`document.querySelector('${sheet}')?.contains(document.activeElement)?document.activeElement.outerHTML:null`);
        if(!active)return false;
        seen.add(active);
      }
      return count>=2&&seen.size===count;
    });
  }
  const reload=async()=>{await browser("reload");await settle();};
  const noSaves=async()=>!(await list()).length&&await countIs(0)&&
    /favou?rites?|sav(ed|es)|bookmarks?/i.test(await emptyText())&&!/match|filter/i.test(await emptyText());
  await check("entryFocus",async()=>{
    await reset();
    await click(opener("title"));
    await settle();
    return startsInside();
  });
  for(const name of ["toggleFocus","saved"]) {
    await check(name,async()=>{
      await reset();
      await click(opener("poster"));
      await click("[data-toggle]");
      await settle();
      if(name==="toggleFocus")return evaluate("document.activeElement===document.querySelector('[data-toggle]')");
      if(!await stored(["salt"]))return false;
      await reload();
      await click("[data-favorites]");
      return matches(await list(),["Salt Tide"])&&await countIs(1);
    });
  }
  await check("filteredEmpty",async()=>{
    await reset('["salt"]');
    await click("[data-favorites]");
    await browser("select","[data-genre]","Documentary");
    return !(await list()).length&&/match|filter/i.test(await emptyText())&&await countIs(1);
  });
  await check("removed",async()=>{
    await reset('["salt"]');
    await click("[data-favorites]");
    await click(opener("poster"));
    await click("[data-toggle]");
    await settle();
    if(!await stored([]))return false;
    await reload();
    await click("[data-favorites]");
    return noSaves();
  });
  for(const [name,value,valid] of [["retired",'["retired"]'],["type","{}"],["malformed","{"],
      ["mixed",'["retired","salt"]',true],["nonstring",'[1,null,"salt"]',true]]) {
    await check("storage/"+name,async()=>{
      await reset(value);
      if(!matches(await list(),friday))return false;
      await click("[data-favorites]");
      if(valid)return matches(await list(),["Salt Tide"])&&await countIs(1);
      return noSaves();
    });
  }
}
try {
  for(const [path,hash] of Object.entries(manifest)) {
    const r=await fetch(new URL(path,url));
    if(!r.ok||digest(new Uint8Array(await r.arrayBuffer()))!==hash)throw Error("Build identity mismatch");
  }
  await browser("open",url);
  await settle();
  for(const test of [grid,pairs,layout,dialog]) {
    try {await reset();await test();}
    catch(e){observations[test.name]=String(e).slice(0,250);results[test.name]="blocked";}
  }
  console.log(JSON.stringify({revision,manifest,results,observations}));
} finally {
  await browser("close").catch(()=>{});
  server.stop(true);
}
