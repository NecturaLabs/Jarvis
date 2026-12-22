import { site_hours, site_visibility } from "@contracts/choices.json";
import { site } from "@contracts/limits.json";
import { useWorkspaceTime } from "@/lib/sentTime";
import * as React from "react";
import { ChevronDown, Copy, ExternalLink, Plus } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { EmptyState, SiteArt } from "@/components/ui/empty-state";
import { ActionsSkeleton, SitesSkeleton } from "@/components/ui/skeleton";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { copyLabel, useCopy } from "@/lib/useCopy";
import { useLastShown, useReloadOnReturn } from "@/lib/refreshable";
import { cn, keepUnits } from "@/lib/utils";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { API, call } from "@/lib/api";
import { optionsOf } from "@/lib/choices";
import { keepShape } from "@/lib/shape";
import type { SiteItem, SiteReceipt, SiteVisibility, WorkspaceDirData } from "@/types";

interface Transfer { remaining: number | null; resets: number | null }

interface SitesViewProps {
  actionHost?: HTMLElement | null;
  api: (path: string, body?: unknown) => Promise<Response>;
  onDirtyChange?: (dirty: boolean) => void;
  selected?: string;
  onEdit?: (path: string) => void;
}


const field = "jarvis-field w-full min-w-0 rounded-lg border px-3 min-h-11 text-base";
const reason = (e: unknown) => e instanceof Error ? e.message : "Could not reach Sites.";
const TTL_OPTIONS = optionsOf(site_hours);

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
      <a href={url} target="_blank" rel="noopener noreferrer" className={buttonVariants({ variant: "secondary" })}>
        <ExternalLink size={16} aria-hidden="true" />Open {visibility} site
      </a>
      <Button variant="secondary" onClick={() => void copy()}><Copy size={16} aria-hidden="true"/>Copy link</Button>
      {manage && <Button variant="secondary" onClick={manage}>Manage</Button>}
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
  if (current === null) return <p role="status">This site is offline. Open Sites to see if it can go online again.</p>;
  if (!current || current.url !== receipt.url) return <p role="status">Checking site…</p>;
  return <div className="space-y-2">
    <p>Online · {current.visibility === "public" ? "Public" : "Private"}</p>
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
  const ready = dir?.entries.some(e => e.name === "index.html" && e.kind === "file");
  return <div className="setting-row">
    <div className="min-w-0"><p className="setting-name">Folder</p>
      <p role="status" className="setting-about wrap-anywhere">{error || (!dir ? "Checking folder…" : ready ? `Entry page found: ${path}/index.html` : "Choose the folder that has index.html.")}</p></div>
    <div className="site-control">
      <select aria-label="Choose a folder" className="setting-select grow" value="" onChange={e => change(e.target.value)}>
        <option disabled value="">{dir && !folders.length ? "No folders inside" : "Choose a folder…"}</option>
        {folders.map(e => <option key={e.path} value={e.path}>{e.name}{["dist","build","out"].includes(e.name) ? " (build output)" : ""}</option>)}
      </select>
      {path && <Button variant="ghost" size="sm" onClick={() => change(path.split("/").slice(0,-1).join("/"))}>Up a folder</Button>}
      <input aria-label="Folder path" name="path" required spellCheck={false} autoComplete="off" dir="ltr" value={path} onChange={e => change(e.target.value)} className="setting-select site-path font-mono" placeholder="projects/example/dist"/>
    </div>
  </div>;
}

const origin = () => API || (globalThis.location?.origin ?? "");

/** A site's address with the scheme left out, as people read it. */
const shortUrl = (url: string) => url.replace(/^https?:\/\//, "").replace(/\/$/, "");

/** What a saved change did, said in the site's own row. */
const savedText = (body: Record<string, unknown>) => body.action === "release" ? "Updated from Files."
  : body.action === "rollback" ? "Previous version restored."
  : body.action === "resume" ? "Time set."
  : body.visibility === "public" ? "Anyone with the link can open it now."
  : body.visibility === "private" ? "Only you can open it now." : "Renamed.";

/** One site: its name and state, what is done with it every day, and the rest under Manage. */
export function SiteRow({ item, open, busy, error, notice, onToggle, onSave, onReview, onEdit }: {
  item: SiteItem;
  open: boolean;
  busy: boolean;
  error?: string;
  notice?: string;
  onToggle: () => void;
  onSave: (body: Record<string, unknown>) => void;
  onReview: (stop: boolean) => void;
  onEdit?: (path: string) => void;
}) {
  const dateFmt = useWorkspaceTime();
  const { state: copied, copy } = useCopy();
  const link = React.useRef<HTMLInputElement>(null);
  const [hours, setHours] = React.useState(site.hours_default);
  const id = "manage-" + item.id;
  const shared = item.visibility === "public";
  const url = origin() + item.url;
  React.useEffect(() => { if (copied === "failed") link.current?.select(); }, [copied]);
  // The day word sits mid-sentence here ("until yesterday 6:45 AM").
  const when = item.expires_at ? dateFmt.format(item.expires_at * 1000).replace(/^Yesterday\b/, "yesterday") : "";
  const status = item.live ? (when ? `Online until ${when}` : "Online") : item.expired ? (when ? `Offline since ${when}` : "Offline") : "Needs an update from Files";
  const duration = (
    <select aria-label="Time online" value={hours} onChange={e => setHours(Number(e.target.value))} className="setting-select">
      {TTL_OPTIONS.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
    </select>
  );
  const resume = () => onSave({ action: "resume", ttl_hours: hours });
  return <li id={"site-" + item.id} className="site-row">
    <div className="site-head">
      <div className="min-w-0">
        <h2 dir="auto" className="site-title">{item.title}</h2>
        <p className="setting-about">
          <span className="site-state" data-live={item.live || undefined}>{keepUnits(status)}</span>
          {/* On the narrowest screens the rest takes its own line, so none ends in a separator. */}
          <span className="max-[22.5rem]:hidden">{"\u00a0· "}</span>
          <span className="whitespace-nowrap max-[22.5rem]:block">{`${shared ? "Public" : "Private"}\u00a0· ${item.views_today.toLocaleString()} ${item.views_today === 1 ? "visit" : "visits"} today`}</span>
        </p>
        {item.live ? <a href={url} target="_blank" rel="noopener noreferrer" dir="ltr" className="site-link">{shortUrl(url)}</a> : null}
      </div>
      <div className="site-actions">
        {item.live ? <>
          <a href={url} target="_blank" rel="noopener noreferrer" aria-label={`Open ${item.title}`} className={buttonVariants({ variant: "secondary", size: "sm" })}>
            <ExternalLink className="size-4" aria-hidden="true"/>Open
          </a>
          <Button variant="secondary" size="sm" onClick={() => void copy(url)}><Copy className="size-4" aria-hidden="true"/>{copyLabel(copied, "Copy link")}</Button>
        </> : item.expired ? <Button variant="secondary" size="sm" onClick={resume}>Put online</Button> : null}
        <Button variant="secondary" size="sm" aria-expanded={open} aria-controls={id} onClick={onToggle}>
          Manage<ChevronDown className={cn("size-4 transition-transform", open && "rotate-180")} aria-hidden="true"/>
        </Button>
      </div>
    </div>
    {copied === "failed" ? <label className="grid gap-1 text-sm">Copy the selected link manually.
      <input ref={link} dir="ltr" readOnly value={url} className={field + " font-mono"}/>
    </label> : null}
    {error ? <p role="alert" className="text-sm text-error-text">{error}</p> : null}
    <p role="status" className="setting-about empty:hidden">{busy ? "Updating…" : notice}</p>
    {open ? <div role="group" id={id} aria-busy={busy} aria-label={`Manage ${item.title}`} className="site-manage">
      <form className="setting-row" onSubmit={e => { e.preventDefault(); onSave({ title: new FormData(e.currentTarget).get("title") }); }}>
        <label htmlFor={id + "-title"} className="setting-name">Title</label>
        <div className="site-control">
          <input key={item.title} id={id + "-title"} dir="auto" maxLength={site.title_characters} name="title" required defaultValue={item.title} className="setting-select grow"/>
          <Button type="submit" variant="secondary" size="sm">Rename</Button>
        </div>
      </form>
      <div className="setting-row">
        <div><p className="setting-name">Who can open it</p>
          <p className="setting-about">{shared ? "Anyone with the link." : "Only you, while signed in."}</p></div>
        <Button variant="secondary" size="sm" onClick={() => shared ? onSave({ visibility: "private" }) : onReview(false)}>{shared ? "Make private" : "Make public"}</Button>
      </div>
      <div className="setting-row">
        <div><p className="setting-name">{item.expired ? "Put it online for" : "Keep it online for"}</p><p className="setting-about">{item.expired ? `${status}.` : `Counted from now. ${status}.`}</p></div>
        <div className="site-control">{duration}
          <Button variant="secondary" size="sm" onClick={resume}>{item.expired ? "Put online" : "Set time"}</Button></div>
      </div>
      <div className="setting-row">
        <div className="min-w-0"><p className="setting-name">Content</p>
          <p className="setting-about wrap-anywhere">From <span dir="ltr" className="font-mono">{item.path}</span>, updated {dateFmt.format((item.updated_at || item.created_at) * 1000)}.</p></div>
        <div className="site-control">
          <Button variant="secondary" size="sm" onClick={() => onSave({ action: "release" })}>Update from Files</Button>
          {item.rollback && <Button variant="secondary" size="sm" onClick={() => onSave({ action: "rollback" })}>Restore previous version</Button>}
          {onEdit && <Button variant="secondary" size="sm" onClick={() => onEdit(item.path)}>Edit with Jarvis</Button>}
        </div>
      </div>
      <div className="setting-row">
        <div><p className="setting-name">Stop hosting</p><p className="setting-about">The link stops working. Your files stay.</p></div>
        <Button variant="destructive-outline" size="sm" onClick={() => onReview(true)}>Stop hosting</Button>
      </div>
    </div> : null}
  </li>;
}

export function SitesView({ actionHost, api, onDirtyChange, selected, onEdit }: SitesViewProps) {
  const dateFmt = useWorkspaceTime();
  const { last, keep } = useLastShown<{ items: SiteItem[]; transfer?: Transfer }>("sites");
  const [transfer, setTransfer] = React.useState(last?.transfer);
  const [items, setItems] = React.useState(last?.items ?? []);
  const [loaded, setLoaded] = React.useState(Boolean(last));
  const [loading, setLoading] = React.useState(true);
  const [creating, setCreating] = React.useState(false);
  const [path, setPath] = React.useState("");
  const [title, setTitle] = React.useState("");
  const [visibility, setVisibility] = React.useState<SiteVisibility>("private");
  const [ttlHours, setTtlHours] = React.useState(site.hours_default);
  const [managing, setManaging] = React.useState("");
  const [errors, setErrors] = React.useState<Record<string,string>>({});
  const [notice, setNotice] = React.useState<{ id: string; text: string } | null>(null);
  const [review, setReview] = React.useState<{ site: SiteItem; stop: boolean } | null>(null);
  const [busy, setBusy] = React.useState("");
  const dirty = creating && Boolean(path || title || visibility !== "private" || ttlHours !== site.hours_default);
  React.useEffect(() => {
    onDirtyChange?.(dirty || Boolean(busy));
  }, [dirty, busy, onDirtyChange]);
  const sequence = React.useRef(0);
  const locked = React.useRef(false);
  const opener = React.useRef<HTMLButtonElement>(null);
  const form = React.useRef<HTMLFormElement>(null);

  const inFlight = React.useRef(false);
  const load = React.useCallback(async (keepErrors = false) => {
    const id = ++sequence.current;
    inFlight.current = true;
    setLoading(true);
    try {
      const response = await api("/api/sites");
      const data = await response.json();
      if (!response.ok || !Array.isArray(data.sites)) throw new Error(data.error || "Could not load sites.");
      if (sequence.current === id) { setItems(data.sites); setTransfer(data.download); setLoaded(true); setErrors(prev => keepErrors ? {...prev, list: ""} : {}); }
    } catch (e) {
      if (sequence.current === id) setErrors(prev => ({...prev, list: reason(e)}));
    } finally { if (sequence.current === id) { inFlight.current = false; setLoading(false); } }
  }, [api]);
  useReloadOnReturn(() => { if (!busy && !creating) void load(); });
  React.useEffect(() => { void load(); return () => { sequence.current++; }; }, [load]);
  React.useEffect(() => { if (loaded) { keep({ items, transfer }); keepShape({ rows: { sites: items.length } }); } }, [loaded, items, transfer, keep]);
  React.useEffect(() => { if (creating) form.current?.querySelector("select")?.focus(); }, [creating]);

  React.useEffect(() => {
    if (!selected || loading) return;
    const site = items.find(item => item.url === selected);
    if (!site) return;
    setManaging(site.id);
    requestAnimationFrame(() => document.getElementById("site-" + site.id)?.querySelector<HTMLElement>("button[aria-expanded]")?.focus());
  }, [selected, loading]);

  function close() {
    setCreating(false);
    setPath("");
    setTitle("");
    setErrors(prev => ({ ...prev, new: "" }));
    setVisibility("private");
    setTtlHours(site.hours_default);
    requestAnimationFrame(() => opener.current?.focus());
  }

  async function save(route: "create" | "update" | "delete", body: Record<string, unknown>, site?: SiteItem) {
    if (locked.current) return;
    const key = site?.id ?? "new";
    locked.current = true;
    setBusy(key);
    setNotice(null);
    setErrors(prev => ({...prev, [key]: ""}));
    // A list still on its way began before this change. It is dropped, and asked for again after it.
    const dropped = inFlight.current;
    inFlight.current = false;
    const id = ++sequence.current;
    setLoading(false);
    try {
      const url = { create: "/api/sites/create", update: "/api/sites/update", delete: "/api/sites/delete" }[route];
      const response = await api(url, { ...body, ...(site && { id: site.id, revision: site.revision }) });
      const data = await response.json();
      if (!response.ok || (route === "delete" ? !data.deleted : !data.site)) throw new Error(data.error || "This site changed meanwhile. Reload the page and try again.");
      if (id !== sequence.current) return;
      setItems(prev => route === "create" ? [data.site, ...prev.filter(s => s.id !== data.site.id)] :
        route === "delete" ? prev.filter(s => s.id !== key) : prev.map(s => s.id === key ? data.site : s));
      setNotice(route === "delete" ? { id: "", text: "Hosting stopped. Your files are unchanged." }
        : { id: data.site.id, text: route === "create" ? "Your site is online." : savedText(body) });
      if (route === "create") close();
      if (route === "delete") requestAnimationFrame(() => opener.current?.focus());
      // The button that was pressed can be gone once the site changed; its row keeps the focus.
      if (route === "update") requestAnimationFrame(() => {
        if (document.activeElement === document.body) document.getElementById("site-" + key)?.querySelector<HTMLElement>("button[aria-expanded]")?.focus();
      });
    } catch (e) {
      if (id === sequence.current) setErrors(prev => ({...prev, [key]: reason(e)}));
    } finally {
      locked.current = false;
      setBusy("");
      if (dropped && id === sequence.current) void load(true);
    }
  }

  const none = loaded && !items.length && !errors.list && !creating;
  const newSite = <Button ref={opener} size="sm" className="main-action min-h-9 px-3" aria-label="New site"
    onClick={() => { setNotice(null); setCreating(true); }}>
    <Plus className="size-4" aria-hidden="true"/><span>New site</span>
  </Button>;

  return <section aria-label="Sites" className="min-h-0 min-w-0 flex-1 overflow-y-auto bg-surface text-foreground">
    <PageActions host={actionHost}>
      {creating || none ? null : loaded || errors.list ? newSite : <ActionsSkeleton view="sites" />}
    </PageActions>
    <div className="page-column pb-10">
      {transfer?.remaining === 0 && <p role="alert" className="mb-3 text-sm text-error-text">
        Transfer limit reached. Your sites cannot be opened until {transfer.resets ? dateFmt.format(transfer.resets * 1000) : "it resets"}.
      </p>}
      {creating && <form ref={form} aria-labelledby="new-site" className="site-new"
        onSubmit={e => { e.preventDefault(); void save("create", {path:path.trim(),title:title.trim(),visibility,ttl_hours:ttlHours}); }}
        onKeyDown={e => { if (e.key === "Escape" && !busy) close(); }}>
        <h2 id="new-site" className="site-title">New site</h2>
        <p className="setting-about">A copy of the folder goes online. Later edits show once the site is updated.</p>
        <fieldset disabled={!!busy} className="site-manage">
          <FolderPicker api={api} path={path} change={setPath}/>
          <div className="setting-row">
            <label htmlFor="new-site-title" className="setting-name">Title (optional)</label>
            <div className="site-control"><input id="new-site-title" name="title" dir="auto" maxLength={site.title_characters} autoComplete="off" value={title} onChange={e => setTitle(e.target.value)} className="setting-select grow"/></div>
          </div>
          <div className="setting-row">
            <label htmlFor="new-site-audience" className="setting-name">Who can open it</label>
            <div className="site-control"><select id="new-site-audience" name="visibility" value={visibility} onChange={e => setVisibility(e.target.value as SiteVisibility)} className="setting-select">
              {optionsOf(site_visibility).map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
            </select></div>
          </div>
          <div className="setting-row">
            <label htmlFor="new-site-time" className="setting-name">Keep it online for</label>
            <div className="site-control"><select id="new-site-time" name="ttl_hours" value={ttlHours} onChange={e => setTtlHours(Number(e.target.value))} className="setting-select">
              {TTL_OPTIONS.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
            </select></div>
          </div>
        </fieldset>
        {errors.new && <p role="alert" className="text-sm text-error-text">{errors.new}</p>}
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={!!busy}>{busy==="new" ? "Checking build…" : visibility==="private" ? "Create private site" : "Create public site"}</Button>
          <Button variant="ghost" disabled={!!busy} onClick={close}>Cancel</Button>
        </div>
      </form>}
      <p role="status" className="pb-2 text-sm text-muted-foreground empty:hidden">{notice?.id ? "" : notice?.text}</p>
      {loading && !loaded && !creating ? <SitesSkeleton /> : null}
      {errors.list && <LoadError text={errors.list} retrying={loading} onRetry={() => void load()} />}
      {none && <EmptyState art={<SiteArt/>} title="No sites yet" actions={newSite}>
        Put a page or a small app online from a folder in Files. Keep it to yourself, or share it with a link.
      </EmptyState>}
      <ul className="site-list">
        {items.map(item => <SiteRow key={item.id} item={item} open={managing === item.id} busy={busy === item.id}
          error={errors[item.id]} notice={notice?.id === item.id ? notice.text : ""} onToggle={() => setManaging(prev => prev === item.id ? "" : item.id)}
          onSave={body => void save("update", body, item)} onReview={stop => setReview({ site: item, stop })} onEdit={onEdit}/>)}
      </ul>
    </div>
    {review && <WorkspaceActionDialog
      title={review.stop ? <>Stop hosting “<bdi>{review.site.title}</bdi>”?</> : <>Make “<bdi>{review.site.title}</bdi>” public?</>}
      description={review.stop
        ? <>The link for <bdi>{review.site.path}</bdi> will stop working. Your files will remain in Files.</>
        : <>Anyone with the link will be able to open the site built from <bdi>{review.site.path}</bdi>.</>}
      destructive={review.stop}
      confirmLabel={review.stop ? "Stop hosting" : "Make public"}
      onCancel={() => setReview(null)}
      onConfirm={() => {
        setReview(null);
        if (review.stop) void save("delete", {}, review.site);
        else void save("update", { visibility: "public" }, review.site);
      }}
    />}
  </section>;
}
