import * as React from "react";
import {
  Check,
  Copy,
  ExternalLink,
  Globe,
  Lock,
  Plus,
  RotateCw,
  Trash2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { API } from "@/lib/api";
import { cn } from "@/lib/utils";
import type { SiteItem, SiteVisibility } from "@/types";

interface SitesViewProps {
  api: (path: string, body?: unknown) => Promise<Response>;
}

const dateFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

function fullUrl(site: SiteItem): string {
  return `${API || window.location.origin}${site.url}`;
}

export function SitesView({ api }: SitesViewProps) {
  const [items, setItems] = React.useState<SiteItem[]>([]);
  const [loadingList, setLoadingList] = React.useState(true);
  const [listError, setListError] = React.useState("");
  const [creating, setCreating] = React.useState(false);
  const [newPath, setNewPath] = React.useState("");
  const [newTitle, setNewTitle] = React.useState("");
  const [newVisibility, setNewVisibility] = React.useState<SiteVisibility>("public");
  const [createError, setCreateError] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [busyId, setBusyId] = React.useState("");
  const [copiedId, setCopiedId] = React.useState("");

  const loadList = React.useCallback(async () => {
    setLoadingList(true);
    setListError("");
    try {
      const res = await api("/api/sites");
      const data = (await res.json()) as { sites?: SiteItem[] };
      setItems(Array.isArray(data.sites) ? data.sites : []);
    } catch (err) {
      setListError(err instanceof Error ? err.message : "Could not load sites.");
    } finally {
      setLoadingList(false);
    }
  }, [api]);

  React.useEffect(() => {
    void loadList();
  }, [loadList]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newPath.trim() || saving) return;
    setSaving(true);
    setCreateError("");
    try {
      const res = await api("/api/sites/create", {
        path: newPath.trim(),
        title: newTitle.trim(),
        visibility: newVisibility,
      });
      const data = (await res.json()) as { site: SiteItem };
      setItems((prev) => [data.site, ...prev.filter((s) => s.id !== data.site.id)]);
      setCreating(false);
      setNewPath("");
      setNewTitle("");
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Could not host the site.");
    } finally {
      setSaving(false);
    }
  };

  const handleVisibility = async (site: SiteItem) => {
    if (busyId) return;
    setBusyId(site.id);
    setListError("");
    try {
      const res = await api("/api/sites/update", {
        id: site.id,
        visibility: site.visibility === "public" ? "private" : "public",
      });
      const data = (await res.json()) as { site: SiteItem };
      setItems((prev) => prev.map((s) => (s.id === site.id ? data.site : s)));
    } catch (err) {
      setListError(err instanceof Error ? err.message : "Could not update the site.");
    } finally {
      setBusyId("");
    }
  };

  const handleDelete = async (site: SiteItem) => {
    if (busyId) return;
    setBusyId(site.id);
    setListError("");
    try {
      await api("/api/sites/delete", { id: site.id });
      setItems((prev) => prev.filter((s) => s.id !== site.id));
    } catch (err) {
      setListError(err instanceof Error ? err.message : "Could not stop hosting the site.");
    } finally {
      setBusyId("");
    }
  };

  const handleCopy = async (site: SiteItem) => {
    try {
      await navigator.clipboard.writeText(fullUrl(site));
      setCopiedId(site.id);
      window.setTimeout(() => setCopiedId(""), 1800);
    } catch {
      // Clipboard may be restricted in non-HTTPS contexts
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-surface">
      <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2.5">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          Hosted sites
        </span>
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={() => void loadList()}
            aria-label="Refresh sites"
            title="Refresh sites"
            className="size-8"
          >
            <RotateCw className={cn("size-3.5", loadingList && "animate-spin")} />
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => {
              setCreating(true);
              setCreateError("");
            }}
            className="h-8 gap-1 px-2.5 text-xs"
          >
            <Plus className="size-3.5" aria-hidden="true" />
            <span>New site</span>
          </Button>
        </div>
      </div>
      {creating ? (
        <form
          onSubmit={(e) => void handleCreate(e)}
          className="space-y-3 border-b border-border bg-subtle px-4 py-3"
        >
          {createError ? (
            <p className="rounded-lg border border-destructive/40 bg-surface px-3 py-2 text-xs text-destructive">
              {createError}
            </p>
          ) : null}
          <div className="grid gap-3 sm:grid-cols-3">
            <label className="grid gap-1 text-xs font-medium">
              <span>Workspace folder</span>
              <input
                type="text"
                required
                value={newPath}
                onChange={(e) => setNewPath(e.target.value)}
                placeholder="projects/my-site"
                className="text-field h-9 rounded-lg border px-3 text-sm"
              />
            </label>
            <label className="grid gap-1 text-xs font-medium">
              <span>Title (optional)</span>
              <input
                type="text"
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                placeholder="My site"
                className="text-field h-9 rounded-lg border px-3 text-sm"
              />
            </label>
            <label className="grid gap-1 text-xs font-medium">
              <span>Visibility</span>
              <select
                value={newVisibility}
                onChange={(e) => setNewVisibility(e.target.value as SiteVisibility)}
                className="text-field h-9 rounded-lg border px-2 text-sm"
              >
                <option value="public">Public — anyone with the link</option>
                <option value="private">Private — only signed-in me</option>
              </select>
            </label>
          </div>
          <p className="text-xs text-muted-foreground">
            Sites are served at an unguessable link on this page’s address. Public sites open for
            anyone with the link; private sites stay behind sign-in.
          </p>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setCreating(false)}
            >
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={saving || !newPath.trim()}>
              {saving ? "Creating…" : "Host site"}
            </Button>
          </div>
        </form>
      ) : null}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {listError && !loadingList ? (
          <div className="flex flex-col items-center gap-2 p-8 text-center">
            <p className="text-sm text-destructive">{listError}</p>
            <Button type="button" variant="secondary" size="sm" onClick={() => void loadList()}>
              Try again
            </Button>
          </div>
        ) : loadingList ? (
          <div className="p-6 text-xs text-muted-foreground">Loading hosted sites…</div>
        ) : items.length === 0 ? (
          <div className="flex flex-1 flex-col items-center justify-center p-8 text-center text-sm text-muted-foreground">
            <p className="font-medium text-foreground">No hosted sites yet</p>
            <p className="mt-1 max-w-sm text-xs">
              Host a workspace folder as a web page. Jarvis will give it an unguessable link you
              can open, share, or stop sharing anytime.
            </p>
          </div>
        ) : (
          <ul className="divide-y divide-border">
            {items.map((item) => {
              const views = `${item.views_today.toLocaleString()} view${
                item.views_today === 1 ? "" : "s"
              } today`;
              return (
                <li key={item.id} className="space-y-2 px-3 py-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-sm font-medium text-foreground">{item.title}</p>
                      <p className="truncate font-mono text-[11px] text-muted-foreground">
                        {item.title}
                      </p>
                    </div>
                    <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                      {item.visibility === "public" ? (
                        <Globe className="size-3.5" aria-hidden="true" />
                      ) : (
                        <Lock className="size-3.5" aria-hidden="true" />
                      )}
                      <span>{item.visibility === "public" ? "Public" : "Private"}</span>
                    </span>
                    <span className="text-xs text-muted-foreground">
                      {views} · hosted {dateFmt.format(new Date(item.created_at * 1000))}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <input
                      type="text"
                      readOnly
                      value={fullUrl(item)}
                      aria-label={`Share link for ${item.title}`}
                      className="text-field h-8 min-w-0 flex-1 rounded-lg border px-2.5 font-mono text-xs"
                    />
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      onClick={() => void handleCopy(item)}
                      className="h-8 gap-1 px-2.5 text-xs"
                    >
                      {copiedId === item.id ? (
                        <Check className="size-3.5" aria-hidden="true" />
                      ) : (
                        <Copy className="size-3.5" aria-hidden="true" />
                      )}
                      <span>{copiedId === item.id ? "Copied" : "Copy link"}</span>
                    </Button>
                    <a
                      href={fullUrl(item)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex h-8 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 text-xs font-medium text-foreground hover:bg-hover"
                    >
                      <ExternalLink className="size-3.5" aria-hidden="true" />
                      <span>Open</span>
                    </a>
                    <button
                      type="button"
                      disabled={busyId === item.id}
                      onClick={() => void handleVisibility(item)}
                      className={cn(
                        "inline-flex h-8 items-center gap-1 rounded-lg border px-2.5 text-xs font-medium transition-colors disabled:opacity-60",
                        item.visibility === "public"
                          ? "border-accent-border bg-accent-tint text-foreground"
                          : "border-border bg-surface text-muted-foreground hover:bg-hover hover:text-foreground",
                      )}
                    >
                      {item.visibility === "public" ? (
                        <Globe className="size-3.5" aria-hidden="true" />
                      ) : (
                        <Lock className="size-3.5" aria-hidden="true" />
                      )}
                      <span>{item.visibility === "public" ? "Make private" : "Make public"}</span>
                    </button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      disabled={busyId === item.id}
                      onClick={() => void handleDelete(item)}
                      aria-label={`Stop hosting ${item.title}`}
                      title={`Stop hosting ${item.title}`}
                      className="size-8 text-muted-foreground hover:text-destructive"
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </div>
  );
}
