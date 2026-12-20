import { useWorkspaceTime } from "@/lib/sentTime";
import * as React from "react";
import { Copy, ExternalLink, Globe, Lock, Plus, RotateCw } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { API, call, formatBytes } from "@/lib/api";
import type { SiteItem, SiteReceipt, SiteVisibility, WorkspaceDirData } from "@/types";

interface SitesViewProps {
  api: (path: string, body?: unknown) => Promise<Response>;
  onDirtyChange?: (dirty: boolean) => void;
  selected?: string;
  onEdit?: (path: string) => void;
}


const field = "jarvis-field w-full min-w-0 rounded-lg border px-3 min-h-11 text-base";
const reason = (e: unknown) => e instanceof Error ? e.message : "Could not reach Sites.";
const TTL_OPTIONS = [
  { hours: 1, label: "1 hour" },
  { hours: 6, label: "6 hours" },
  { hours: 12, label: "12 hours (default)" },
  { hours: 24, label: "24 hours (1 day)" },
  { hours: 48, label: "48 hours (2 days)" },
  { hours: 72, label: "72 hours (3 days max)" },
];

export function SiteLink({url, visibility, manage}: {url: string; visibility: SiteVisibility; manage?: () => void}) {
  const [notice, setNotice] = React.useState("");
  const input = React.useRef<HTMLInputElement>(null);
  React.useEffect(() => setNotice(""), [url, visibility]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      if (input.current?.value === url) setNotice("Link copied");
    } catch {
      if (input.current?.value !== url) return;
      input.current.focus();
      input.current?.select();
      setNotice("Copy the selected link manually.");
    }
  }
  return <div className="grid min-w-0 gap-2">
    <div className="flex flex-wrap items-center gap-2">
      <a href={url} target="_blank" rel="noopener noreferrer" className={buttonVariants()}>
        <ExternalLink size={16} aria-hidden="true" />Open {visibility} site
      </a>
      <Button variant="secondary" onClick={() => void copy()}><Copy size={16} aria-hidden="true"/>Copy link</Button>
      {manage && <Button variant="ghost" onClick={manage}>Manage</Button>}
    </div>
    <input ref={input} dir="ltr" aria-label="Site link" readOnly value={url} onFocus={e => e.target.select()} className={field + " font-mono"}/>
    <span role="status" className="text-sm empty:hidden">{notice}</span>
  </div>;
}

export function HostedResult({receipt, read = call}: {receipt: SiteReceipt; read?: typeof call}) {
  const [current, setCurrent] = React.useState<SiteItem | null>();
  const [error, setError] = React.useState("");
  React.useEffect(() => {
    const controller = new AbortController();
    let sequence = 0;
    const refresh = async () => {
      const request = ++sequence;
      try {
        const response = await read("/api/sites", {signal: controller.signal});
        if (!response.ok) throw new Error("Could not check this link.");
        const {sites} = await response.json() as {sites: SiteItem[]};
        if (!controller.signal.aborted && request === sequence) {
          setCurrent(sites.find(item => item.url === receipt.url && item.live) ?? null);
          setError("");
        }
      } catch {
        if (!controller.signal.aborted && request === sequence) setError("Could not check this link. Open Sites to refresh.");
      }
    };
    void refresh();
    window.addEventListener("focus", refresh);
    return () => {
      controller.abort();
      window.removeEventListener("focus", refresh);
    };
  }, [read, receipt.url]);
  if (error) return <p role="alert">{error}</p>;
  if (current === null) return <p role="status">This site has expired or is no longer live. Open Sites to resume serving.</p>;
  if (!current || current.url !== receipt.url) return <p role="status">Checking site…</p>;
  return <div className="space-y-2">
    <p>Live · {current.visibility} · revision {current.revision}</p>
    <SiteLink url={(API || window.location.origin) + receipt.url} visibility={current.visibility}
      manage={() => window.dispatchEvent(new CustomEvent("manage-site", {detail: receipt.url}))}/>
  </div>;
}

function FolderPicker({api, path, change}: {api: SitesViewProps["api"]; path: string; change: (path: string) => void}) {
  const [dir, setDir] = React.useState<WorkspaceDirData | null>(null);
  const [error, setError] = React.useState("");
  React.useEffect(() => {
    let active = true;
    setError("");
    setDir(null);
    const timer = window.setTimeout(async () => {
      try {
        const response = await api("/api/files" + (path ? "?path=" + encodeURIComponent(path) : ""));
        const data = await response.json();
        if (!response.ok || !data.entries) throw new Error(data.error || "Folder unavailable.");
        if (active) setDir(data);
      } catch (e) { if (active) setError(reason(e)); }
    }, 180);
    return () => { active = false; window.clearTimeout(timer); };
  }, [api, path]);
  const folders = dir?.entries.filter(e => e.kind === "dir" && !e.name.startsWith(".") && e.name !== "node_modules") ?? [];
  return <div className="space-y-2 text-sm">
    <label className="grid gap-1">Workspace folder
      <input name="path" required spellCheck={false} autoComplete="off" dir="ltr" value={path} onChange={e => change(e.target.value)} className={field} placeholder="projects/example/dist…"/>
    </label>
    <div className="flex flex-wrap gap-1">
      {path && <Button variant="ghost" onClick={() => change(path.split("/").slice(0,-1).join("/"))}>Up a folder</Button>}
      {!!folders.length && <select aria-label="Browse folders" className={field} value="" onChange={e => change(e.target.value)}>
        <option disabled value="">Choose a folder…</option>
        {folders.map(e => <option key={e.path} value={e.path}>{e.name}{["dist","build","out"].includes(e.name) ? " (build output)" : ""}</option>)}
      </select>}
    </div>
    <p role="status" className="[overflow-wrap:anywhere]">{error || (!dir ? "Checking folder…" : dir.entries.some(e => e.name === "index.html" && e.kind === "file") ?
      "Entry page found · " + path + "/index.html" : "Choose the build folder containing index.html.")}</p>
  </div>;
}

export function SitesView({ api, onDirtyChange, selected, onEdit }: SitesViewProps) {
  const dateFmt = useWorkspaceTime();
  const [transfer, setTransfer] = React.useState<{remaining: number | null; resets: number | null}>();
  const [items, setItems] = React.useState<SiteItem[]>([]);
  const [loading, setLoading] = React.useState(true);
  const [creating, setCreating] = React.useState(false);
  const [path, setPath] = React.useState("");
  const [title, setTitle] = React.useState("");
  const [visibility, setVisibility] = React.useState<SiteVisibility>("private");
  const [ttlHours, setTtlHours] = React.useState(12);
  const [resumeHours, setResumeHours] = React.useState<Record<string, number>>({});
  const [errors, setErrors] = React.useState<Record<string,string>>({});
  const [notice, setNotice] = React.useState("");
  const [review, setReview] = React.useState<{ site: SiteItem; stop: boolean } | null>(null);
  const [busy, setBusy] = React.useState("");
  const dirty = creating && Boolean(path || title || visibility !== "private" || ttlHours !== 12);
  React.useEffect(() => {
    onDirtyChange?.(dirty || Boolean(busy));
  }, [dirty, busy, onDirtyChange]);
  const sequence = React.useRef(0);
  const locked = React.useRef(false);
  const opener = React.useRef<HTMLButtonElement>(null);
  const form = React.useRef<HTMLFormElement>(null);

  const load = React.useCallback(async () => {
    const id = ++sequence.current;
    setLoading(true);
    try {
      const response = await api("/api/sites");
      const data = await response.json();
      if (!response.ok || !Array.isArray(data.sites)) throw new Error(data.error || "Could not load sites.");
      if (sequence.current === id) { setItems(data.sites); setTransfer(data.download); setErrors({}); }
    } catch (e) {
      if (sequence.current === id) setErrors(prev => ({...prev, list: reason(e)}));
    } finally { if (sequence.current === id) setLoading(false); }
  }, [api]);
  React.useEffect(() => { void load(); return () => { sequence.current++; }; }, [load]);
  React.useEffect(() => { if (creating) form.current?.querySelector("input")?.focus(); }, [creating]);

  React.useEffect(() => {
    if (!selected || loading) return;
    const row = document.getElementById("site-" + items.find(item => item.url === selected)?.id);
    if (!row) return;
    row.querySelector("details")?.setAttribute("open", "");
    row.querySelector("summary")?.focus();
  }, [selected, loading]);

  function close() {
    setCreating(false);
    setPath("");
    setTitle("");
    setErrors(prev => ({ ...prev, new: "" }));
    setVisibility("private");
    setTtlHours(12);
    opener.current?.focus();
  }

  async function save(route: "create" | "update" | "delete", body: Record<string, unknown>, site?: SiteItem) {
    if (locked.current) return;
    const key = site?.id ?? "new";
    locked.current = true;
    setBusy(key);
    setNotice("");
    setErrors(prev => ({...prev, [key]: ""}));
    const id = ++sequence.current;
    setLoading(false);
    try {
      const url = { create: "/api/sites/create", update: "/api/sites/update", delete: "/api/sites/delete" }[route];
      const response = await api(url, { ...body, ...(site && { id: site.id, revision: site.revision }) });
      const data = await response.json();
      if (!response.ok || (route === "delete" ? !data.deleted : !data.site)) throw new Error(data.error || "Refresh to check the current release.");
      if (id !== sequence.current) return;
      setItems(prev => route === "create" ? [data.site, ...prev.filter(s => s.id !== data.site.id)] :
        route === "delete" ? prev.filter(s => s.id !== key) : prev.map(s => s.id === key ? data.site : s));
      setNotice(route === "delete" ? "Hosting stopped. Your files are unchanged." : "Saved · " + data.site.visibility + " · revision " + data.site.revision);
      if (route === "create") close();
      if (route !== "update") requestAnimationFrame(() => opener.current?.focus());
    } catch (e) {
      if (id === sequence.current) setErrors(prev => ({...prev, [key]: reason(e)}));
    } finally { locked.current = false; setBusy(""); }
  }

  return <section aria-label="Sites" className="min-h-0 min-w-0 flex-1 overflow-y-auto bg-surface text-foreground">
    <div className="mx-auto max-w-3xl px-3 pb-10 sm:px-6">
      <header className="flex flex-wrap items-center gap-2 border-b border-border py-3">
        <h2 className="me-auto text-lg font-semibold">Hosted sites</h2>
        <Button variant="ghost" size="icon-touch" onClick={() => void load()} disabled={loading || !!busy} aria-label="Refresh sites">
          <RotateCw size={16} aria-hidden="true" />
        </Button>
        <Button ref={opener} aria-expanded={creating} disabled={!!busy} onClick={() => creating ? close() : setCreating(true)}>
          <Plus size={16} aria-hidden="true"/><span>New site</span>
        </Button>
      </header>
      {transfer?.remaining != null && <p role={transfer.remaining ? "status" : "alert"} className="pt-3 text-sm">
        {transfer.remaining ? formatBytes(transfer.remaining) + " of hourly transfer left." : "Transfer limit reached. Site downloads are paused."}
        {transfer.resets && " Resets " + dateFmt.format(transfer.resets * 1000) + "."}
      </p>}
      {creating && <form ref={form} className="grid gap-4 border-b border-border py-5 text-sm"
        onSubmit={e => { e.preventDefault(); void save("create", {path:path.trim(),title:title.trim(),visibility,ttl_hours:ttlHours}); }}
        onKeyDown={e => { if (e.key === "Escape" && !busy) close(); }}>
        <fieldset disabled={!!busy} className="grid min-w-0 gap-4">
          <FolderPicker api={api} path={path} change={setPath}/>
          <label className="grid gap-1">Title (optional)
            <input name="title" dir="auto" maxLength={200} autoComplete="off" value={title} onChange={e => setTitle(e.target.value)} className={field}/>
          </label>
          <label className="grid gap-1">Serve for
            <select aria-label="Serving duration" name="ttl_hours" value={ttlHours} onChange={e => setTtlHours(Number(e.target.value))} className={field}>
              {TTL_OPTIONS.map(opt => <option key={opt.hours} value={opt.hours}>{opt.label}</option>)}
            </select>
          </label>
          <div>
            <label className="flex min-h-11 items-center gap-3"><input type="radio" name="visibility" value="private" checked={visibility==="private"} onChange={() => setVisibility("private")}/>Private · Only you when signed in</label>
            <label className="flex min-h-11 items-center gap-3"><input type="radio" name="visibility" value="public" checked={visibility==="public"} onChange={() => setVisibility("public")}/>Public · Anyone with the link</label>
          </div>
          <p>Hosting saves a copy of the page and its linked assets. Later file edits stay in your workspace until you update the site.</p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit">{busy==="new" ? "Checking build…" : visibility==="private" ? "Create private site" : "Publish publicly"}</Button>
            <Button variant="ghost" onClick={close}>Cancel</Button>
          </div>
        </fieldset>
        {errors.new && <p role="alert" className="text-error-text">{errors.new}</p>}
      </form>}
      <p role="status" className="py-3 text-sm empty:hidden">{loading ? "Loading hosted sites…" : notice}</p>
      {errors.list && <p role="alert">{errors.list} <Button variant="secondary" onClick={() => void load()}>Try again</Button></p>}
      {!items.length && !loading && !errors.list && !creating && <div className="py-12 text-center">
        <h3 className="font-semibold">No hosted sites yet</h3>
        <p className="mx-auto mt-2 max-w-md text-sm">Ask Jarvis to build a website in chat, or choose New site to host a folder from Files. Your link starts private.</p>
      </div>}
      <ul className="divide-y divide-border">
        {items.map(item => {
          const shared = item.visibility === "public";
          const Audience = shared ? Globe : Lock;
          const duration = resumeHours[item.id] ?? 12;
          const statusText = item.live
            ? (item.expires_at ? `Live · expires ${dateFmt.format(item.expires_at * 1000)}` : "Live")
            : item.expired
              ? `Expired · ${item.expires_at ? dateFmt.format(item.expires_at * 1000) : "serving paused"}`
              : "Needs verification";
          return <li id={"site-"+item.id} key={item.id} className="space-y-3 py-5 text-sm [overflow-wrap:anywhere]">
            <h3 dir="auto" className="text-lg font-semibold">{item.title}</h3>
            <p className="flex items-center gap-2"><Audience size={16} aria-hidden="true"/>{shared ? "Public · Anyone with the link" : "Private · Only you"}</p>
            <p dir="ltr" className="font-mono text-sm">{item.path}</p>
            <p>{statusText} · {dateFmt.format((item.updated_at || item.created_at)*1000)} · {item.views_today.toLocaleString()} {item.views_today === 1 ? "page visit" : "page visits"} today (UTC)</p>
            {item.live ? <SiteLink url={(API || window.location.origin)+item.url} visibility={item.visibility}/> :
              item.expired ? <div className="flex flex-wrap items-center gap-2">
                <select aria-label="Resume serving duration" value={duration} onChange={e => setResumeHours(prev => ({ ...prev, [item.id]: Number(e.target.value) }))} className={field + " w-auto"}>
                  {TTL_OPTIONS.map(opt => <option key={opt.hours} value={opt.hours}>{opt.label}</option>)}
                </select>
                <Button disabled={!!busy} onClick={() => void save("update", { action: "resume", ttl_hours: duration }, item)}>Resume serving</Button>
              </div> :
              <p>Check the output folder and choose Update from Files to restore this link.</p>}
            <details>
              <summary className="flex min-h-11 cursor-pointer items-center font-semibold">Manage site ▾</summary>
              <fieldset disabled={!!busy} className="grid min-w-0 gap-3">
                <form className="flex flex-wrap gap-2" onSubmit={e => { e.preventDefault(); void save("update",{title:new FormData(e.currentTarget).get("title")},item); }}>
                  <input key={item.title} aria-label="Site title" dir="auto" maxLength={200} name="title" required defaultValue={item.title} className={field+" flex-1 basis-48"}/>
                  <Button type="submit" variant="secondary">Rename</Button>
                </form>
                <div className="flex flex-wrap items-center gap-2">
                  <select aria-label="Extend serving duration" value={duration} onChange={e => setResumeHours(prev => ({ ...prev, [item.id]: Number(e.target.value) }))} className={field + " w-auto"}>
                    {TTL_OPTIONS.map(opt => <option key={opt.hours} value={opt.hours}>{opt.label}</option>)}
                  </select>
                  <Button variant="secondary" onClick={() => void save("update", { action: "resume", ttl_hours: duration }, item)}>
                    {item.expired ? "Resume serving" : "Extend serving"}
                  </Button>
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button variant="secondary" onClick={() => shared ? void save("update", { visibility: "private" }, item) : setReview({site: item, stop: false})}>{shared ? "Make private" : "Make public"}</Button>
                  <Button variant="secondary" onClick={() => void save("update",{action:"release",ttl_hours:duration},item)}>Update from Files</Button>
                  {item.rollback && <Button variant="secondary" onClick={() => void save("update",{action:"rollback",ttl_hours:duration},item)}>Restore previous version</Button>}
                  {onEdit && <Button variant="secondary" onClick={() => onEdit(item.path)}>Edit with Jarvis</Button>}
                  <Button variant="destructive-outline" onClick={() => setReview({site: item, stop: true})}>Stop hosting</Button>
                </div>
              </fieldset>
            </details>
            {busy===item.id && <p role="status">Updating site…</p>}
            {errors[item.id] && <p role="alert" className="text-error-text">{errors[item.id]} Refresh to check the current release.</p>}
          </li>;
        })}
      </ul>
      {!!items.length && <p className="text-sm">Page visits reset at midnight UTC. All downloads, including assets, count toward your hourly transfer allowance.</p>}
    </div>
    {review && <WorkspaceActionDialog
      title={review.stop ? `Stop hosting “${review.site.title}”?` : `Publish “${review.site.title}”?`}
      description={review.stop
        ? `The link for ${review.site.path} will stop working. Your files will remain in Files.`
        : `Anyone with the link will be able to open the site built from ${review.site.path}.`}
      destructive={review.stop}
      confirmLabel={review.stop ? "Stop hosting" : "Publish publicly"}
      onCancel={() => setReview(null)}
      onConfirm={() => {
        setReview(null);
        if (review.stop) void save("delete", {}, review.site);
        else void save("update", { visibility: "public" }, review.site);
      }}
    />}
  </section>;
}
