import * as React from "react";
import {
  ArrowLeft,
  Check,
  Code2,
  Copy,
  ExternalLink,
  Eye,
  FileCode2,
  FileText,
  Globe,
  Lock,
  Pencil,
  Plus,
  RotateCw,
  Save,
  Share2,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { ReplyContent } from "@/components/ReplyContent";
import { Button } from "@/components/ui/button";
import { API, formatBytes } from "@/lib/api";
import { cn } from "@/lib/utils";
import { highlightLines, langFromPath } from "@/markdown/highlight";
import type {
  ArtifactCategory,
  ArtifactDetail,
  ArtifactItem,
  ArtifactKind,
  ArtifactShareMode,
  ArtifactWhitelistEntry,
  ExpandedVisualPayload,
} from "@/types";

const CATEGORIES: { id: ArtifactCategory; label: string }[] = [
  { id: "research", label: "Research" },
  { id: "plans", label: "Plans" },
  { id: "code", label: "Code" },
  { id: "html", label: "HTML" },
  { id: "notes", label: "Notes" },
];

const SHARE_MODES: { id: ArtifactShareMode; label: string; hint: string }[] = [
  { id: "private", label: "Private", hint: "Only you can view or edit this artifact." },
  {
    id: "public",
    label: "Public link",
    hint: "Anyone with the link can view it read-only without signing in.",
  },
  {
    id: "whitelist",
    label: "Specific people",
    hint: "Only the Google emails or Discord IDs below can view it read-only.",
  },
];

interface ArtifactsViewProps {
  api: (path: string, body?: unknown) => Promise<Response>;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
}

export function ArtifactsView({ api, onExpandVisual }: ArtifactsViewProps) {
  const [items, setItems] = React.useState<ArtifactItem[]>([]);
  const [loadingList, setLoadingList] = React.useState(true);
  const [listError, setListError] = React.useState("");
  const [selected, setSelected] = React.useState<ArtifactDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = React.useState(false);
  const [detailError, setDetailError] = React.useState("");
  const [mobileDetail, setMobileDetail] = React.useState(false);

  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [saveError, setSaveError] = React.useState("");

  const [creating, setCreating] = React.useState(false);
  const [newTitle, setNewTitle] = React.useState("");
  const [newCategory, setNewCategory] = React.useState<ArtifactCategory>("research");
  const [newKind, setNewKind] = React.useState<ArtifactKind>("markdown");
  const [newLang, setNewLang] = React.useState("");
  const [newContent, setNewContent] = React.useState("");
  const [createError, setCreateError] = React.useState("");

  const [shareOpen, setShareOpen] = React.useState(false);
  const [shareBusy, setShareBusy] = React.useState(false);
  const [shareError, setShareError] = React.useState("");
  const [copiedUrl, setCopiedUrl] = React.useState(false);
  const [entryProvider, setEntryProvider] = React.useState<"google" | "discord">("google");
  const [entryTarget, setEntryTarget] = React.useState("");
  const [deleting, setDeleting] = React.useState(false);

  const loadList = React.useCallback(async () => {
    setLoadingList(true);
    setListError("");
    try {
      const res = await api("/api/artifacts");
      const data = (await res.json()) as { artifacts?: ArtifactItem[] };
      setItems(Array.isArray(data.artifacts) ? data.artifacts : []);
    } catch (err) {
      setListError(err instanceof Error ? err.message : "Could not load artifacts.");
    } finally {
      setLoadingList(false);
    }
  }, [api]);

  React.useEffect(() => {
    void loadList();
  }, [loadList]);

  const openArtifact = React.useCallback(
    async (path: string) => {
      setCreating(false);
      setEditing(false);
      setSaveError("");
      setShareError("");
      setDetailError("");
      setLoadingDetail(true);
      setMobileDetail(true);
      try {
        const res = await api(`/api/artifact?path=${encodeURIComponent(path)}`);
        const data = (await res.json()) as ArtifactDetail;
        setSelected(data);
        setDraft(data.content);
      } catch (err) {
        setDetailError(err instanceof Error ? err.message : "Could not open artifact.");
      } finally {
        setLoadingDetail(false);
      }
    },
    [api],
  );

  const handleSave = async () => {
    if (!selected || saving) return;
    setSaving(true);
    setSaveError("");
    try {
      const res = await api("/api/artifacts/save", {
        path: selected.path,
        content: draft,
        revision: selected.revision,
      });
      const updated = (await res.json()) as ArtifactDetail;
      setSelected(updated);
      setDraft(updated.content);
      setEditing(false);
      void loadList();
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Could not save artifact.");
    } finally {
      setSaving(false);
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newTitle.trim() || saving) return;
    setSaving(true);
    setCreateError("");
    try {
      const res = await api("/api/artifacts/create", {
        title: newTitle.trim(),
        category: newCategory,
        kind: newKind,
        language: newKind === "code" ? newLang.trim() : "",
        content: newContent,
      });
      const created = (await res.json()) as ArtifactDetail;
      setCreating(false);
      setNewTitle("");
      setNewContent("");
      setNewLang("");
      setSelected(created);
      setDraft(created.content);
      setMobileDetail(true);
      void loadList();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Could not create artifact.");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!selected || deleting) return;
    setDeleting(true);
    setSaveError("");
    try {
      await api("/api/artifacts/delete", { path: selected.path });
      setSelected(null);
      setEditing(false);
      setShareOpen(false);
      setMobileDetail(false);
      void loadList();
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Could not delete artifact.");
    } finally {
      setDeleting(false);
    }
  };

  const saveShare = async (
    mode: ArtifactShareMode,
    whitelist?: ArtifactWhitelistEntry[],
  ) => {
    if (!selected || shareBusy) return;
    setShareBusy(true);
    setShareError("");
    try {
      const payload: Record<string, unknown> = {
        path: selected.path,
        mode,
        title: selected.share.title || selected.name,
      };
      if (whitelist !== undefined) payload.whitelist = whitelist;
      const res = await api("/api/artifacts/share", payload);
      const data = (await res.json()) as { share: ArtifactDetail["share"] };
      setSelected((prev) => (prev ? { ...prev, share: data.share } : prev));
      setItems((prev) =>
        prev.map((item) =>
          item.path === selected.path ? { ...item, share: data.share } : item,
        ),
      );
    } catch (err) {
      setShareError(err instanceof Error ? err.message : "Could not update sharing.");
    } finally {
      setShareBusy(false);
    }
  };

  const handleAddWhitelist = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selected || !entryTarget.trim()) return;
    const next: ArtifactWhitelistEntry[] = [
      ...selected.share.whitelist,
      { provider: entryProvider, target: entryTarget.trim() },
    ];
    await saveShare("whitelist", next);
    setEntryTarget("");
  };

  const handleRemoveWhitelist = async (target: ArtifactWhitelistEntry) => {
    if (!selected) return;
    const next = selected.share.whitelist.filter(
      (item) => !(item.provider === target.provider && item.target === target.target),
    );
    await saveShare(selected.share.mode, next);
  };

  const shareFullUrl = selected?.share.share_url
    ? `${API || window.location.origin}${selected.share.share_url}`
    : "";

  const handleCopyShareUrl = async () => {
    if (!shareFullUrl) return;
    try {
      await navigator.clipboard.writeText(shareFullUrl);
      setCopiedUrl(true);
      window.setTimeout(() => setCopiedUrl(false), 1800);
    } catch {
      // Clipboard may be restricted in non-HTTPS contexts
    }
  };

  const grouped = CATEGORIES.map((cat) => ({
    ...cat,
    items: items.filter((item) => item.category === cat.id),
  })).filter((group) => group.items.length > 0);

  const codeLang = selected ? langFromPath(selected.path) : "";
  const codeLines = React.useMemo(
    () => (selected && selected.kind === "code" ? highlightLines(selected.content, codeLang) : []),
    [selected, codeLang],
  );

  return (
    <div className="flex min-h-0 flex-1 overflow-hidden bg-surface">
      {/* Left column: artifact list grouped by category */}
      <aside
        className={cn(
          "flex w-full shrink-0 flex-col border-e border-border bg-rail md:w-72 lg:w-80",
          mobileDetail ? "hidden md:flex" : "flex",
        )}
      >
        <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2.5">
          <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Saved artifacts
          </span>
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={() => void loadList()}
              aria-label="Refresh artifacts"
              title="Refresh artifacts"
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
                setMobileDetail(true);
              }}
              className="h-8 gap-1 px-2.5 text-xs"
            >
              <Plus className="size-3.5" aria-hidden="true" />
              <span>New</span>
            </Button>
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {listError ? (
            <p className="rounded-lg border border-border bg-subtle p-3 text-xs text-destructive">
              {listError}
            </p>
          ) : loadingList && items.length === 0 ? (
            <p className="px-2 py-4 text-xs text-muted-foreground">Loading artifacts…</p>
          ) : grouped.length === 0 ? (
            <div className="rounded-xl border border-dashed border-border p-4 text-center text-xs text-muted-foreground">
              <p className="font-medium text-foreground">No artifacts yet</p>
              <p className="mt-1">
                Ask Jarvis for research or a plan, or create one here. Artifacts live under{" "}
                <code>artifacts/</code> in your workspace.
              </p>
            </div>
          ) : (
            <div className="space-y-4">
              {grouped.map((group) => (
                <section key={group.id} aria-label={group.label}>
                  <h2 className="px-2 pb-1 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                    {group.label}
                  </h2>
                  <ul className="space-y-0.5">
                    {group.items.map((item) => {
                      const active = selected?.path === item.path && !creating;
                      const ShareIcon =
                        item.share.mode === "public"
                          ? Globe
                          : item.share.mode === "whitelist"
                            ? Users
                            : Lock;
                      return (
                        <li key={item.path}>
                          <button
                            type="button"
                            onClick={() => void openArtifact(item.path)}
                            className={cn(
                              "flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-start text-xs transition-colors",
                              active
                                ? "bg-active font-semibold text-foreground"
                                : "text-foreground hover:bg-hover",
                            )}
                          >
                            {item.kind === "code" ? (
                              <FileCode2 className="size-3.5 shrink-0 text-muted-foreground" />
                            ) : (
                              <FileText className="size-3.5 shrink-0 text-muted-foreground" />
                            )}
                            <span className="min-w-0 flex-1 truncate">
                              {item.share.title || item.name}
                            </span>
                            <ShareIcon
                              className="size-3 shrink-0 text-muted-foreground"
                              aria-label={`Sharing: ${item.share.mode}`}
                            />
                            <span className="shrink-0 text-[11px] text-muted-foreground">
                              {formatBytes(item.size)}
                            </span>
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ))}
            </div>
          )}
        </div>
      </aside>

      {/* Right column: create form or artifact viewer/editor/share panel */}
      <section
        className={cn(
          "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden",
          mobileDetail ? "flex" : "hidden md:flex",
        )}
      >
        {creating ? (
          <form onSubmit={(e) => void handleCreate(e)} className="flex min-h-0 flex-1 flex-col">
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2.5">
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  onClick={() => {
                    setCreating(false);
                    setMobileDetail(false);
                  }}
                  aria-label="Back to artifacts"
                  className="size-8 md:hidden"
                >
                  <ArrowLeft className="size-4" />
                </Button>
                <h2 className="text-sm font-semibold">New artifact</h2>
              </div>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() =>  { setCreating(false); setMobileDetail(false); }}
                >
                  Cancel
                </Button>
                <Button type="submit" size="sm" disabled={saving || !newTitle.trim()}>
                  {saving ? "Creating…" : "Create"}
                </Button>
              </div>
            </div>
            <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
              {createError ? (
                <p className="rounded-lg border border-destructive/40 bg-subtle px-3 py-2 text-xs text-destructive">
                  {createError}
                </p>
              ) : null}
              <div className="grid gap-3 sm:grid-cols-3">
                <label className="grid gap-1 text-xs font-medium sm:col-span-3">
                  <span>Title</span>
                  <input
                    type="text"
                    required
                    value={newTitle}
                    onChange={(e) => setNewTitle(e.target.value)}
                    placeholder="Release checklist"
                    className="jarvis-field min-w-0 h-11 rounded-lg border px-3 text-sm"
                  />
                </label>
                <label className="grid gap-1 text-xs font-medium">
                  <span>Category</span>
                  <select
                    value={newCategory}
                    onChange={(e) => setNewCategory(e.target.value as ArtifactCategory)}
                    className="jarvis-field min-w-0 h-11 rounded-lg border px-2.5 text-xs"
                  >
                    {CATEGORIES.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.label}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="grid gap-1 text-xs font-medium">
                  <span>Format</span>
                  <select
                    value={newKind}
                    onChange={(e) => setNewKind(e.target.value as ArtifactKind)}
                    className="jarvis-field min-w-0 h-11 rounded-lg border px-2.5 text-xs"
                  >
                    <option value="markdown">Markdown</option>
                    <option value="html">HTML (sandboxed)</option>
                    <option value="code">Code</option>
                  </select>
                </label>
                {newKind === "code" ? (
                  <label className="grid gap-1 text-xs font-medium">
                    <span>Language</span>
                    <input
                      type="text"
                      value={newLang}
                      onChange={(e) => setNewLang(e.target.value)}
                      placeholder="python, ts, sh…"
                      className="jarvis-field min-w-0 h-11 rounded-lg border px-2.5 text-xs"
                    />
                  </label>
                ) : null}
              </div>
              <label className="grid gap-1 text-xs font-medium">
                <span>Content</span>
                <textarea
                  value={newContent}
                  onChange={(e) => setNewContent(e.target.value)}
                  rows={16}
                  className="jarvis-field rounded-lg border p-3 font-mono text-xs leading-relaxed"
                  placeholder="Write markdown, HTML, or code…"
                />
              </label>
            </div>
          </form>
        ) : loadingDetail ? (
          <div className="p-6 text-xs text-muted-foreground">Opening artifact…</div>
        ) : detailError ? (
          <div className="p-6 text-xs text-destructive">{detailError}</div>
        ) : !selected ? (
          <div className="flex flex-1 flex-col items-center justify-center p-8 text-center text-sm text-muted-foreground">
            <p className="font-medium text-foreground">Select an artifact</p>
            <p className="mt-1 max-w-sm text-xs">
              Preview markdown, sandboxed HTML, and code artifacts, edit them inline, or share a
              read-only link with specific people.
            </p>
          </div>
        ) : (
          <>
            {/* Artifact toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2 md:px-4">
              <div className="flex min-w-0 items-center gap-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  onClick={() => setMobileDetail(false)}
                  aria-label="Back to artifacts"
                  className="size-8 md:hidden"
                >
                  <ArrowLeft className="size-4" />
                </Button>
                <div className="min-w-0">
                  <h2 className="truncate text-sm font-semibold">
                    {selected.share.title || selected.name}
                  </h2>
                  <p className="truncate font-mono text-[11px] text-muted-foreground">
                    {selected.path} · {selected.kind} · {formatBytes(selected.size)}
                  </p>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {editing ? (
                  <>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => {
                        setEditing(false);
                        setDraft(selected.content);
                        setSaveError("");
                      }}
                    >
                      <X className="size-3.5" aria-hidden="true" />
                      <span>Cancel</span>
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      disabled={saving}
                      onClick={() => void handleSave()}
                    >
                      <Save className="size-3.5" aria-hidden="true" />
                      <span>{saving ? "Saving…" : "Save"}</span>
                    </Button>
                  </>
                ) : (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      setDraft(selected.content);
                      setEditing(true);
                    }}
                  >
                    <Pencil className="size-3.5" aria-hidden="true" />
                    <span>Edit</span>
                  </Button>
                )}
                <Button
                  type="button"
                  variant={shareOpen ? "default" : "secondary"}
                  size="sm"
                  onClick={() => setShareOpen((prev) => !prev)}
                >
                  <Share2 className="size-3.5" aria-hidden="true" />
                  <span>Share</span>
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  disabled={deleting}
                  onClick={() => void handleDelete()}
                  aria-label="Delete artifact"
                  title="Delete artifact"
                  className="size-8 text-muted-foreground hover:text-destructive"
                >
                  <Trash2 className="size-4" />
                </Button>
              </div>
            </div>

            {saveError ? (
              <p className="border-b border-border bg-subtle px-4 py-2 text-xs text-destructive">
                {saveError}
              </p>
            ) : null}

            {/* Share panel */}
            {shareOpen ? (
              <div className="space-y-3 border-b border-border bg-subtle px-4 py-3 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  {SHARE_MODES.map((m) => (
                    <button
                      key={m.id}
                      type="button"
                      disabled={shareBusy}
                      onClick={() => void saveShare(m.id)}
                      className={cn(
                        "rounded-lg border px-2.5 py-1.5 font-medium transition-colors",
                        selected.share.mode === m.id
                          ? "border-accent-border bg-accent-tint text-foreground"
                          : "border-border bg-surface text-muted-foreground hover:bg-hover hover:text-foreground",
                      )}
                    >
                      {m.label}
                    </button>
                  ))}
                </div>
                <p className="text-muted-foreground">
                  {SHARE_MODES.find((m) => m.id === selected.share.mode)?.hint}
                </p>

                {shareFullUrl ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      type="text"
                      readOnly
                      value={shareFullUrl}
                      aria-label="Read-only share link"
                      className="jarvis-field h-8 min-w-0 flex-1 rounded-lg border px-2.5 font-mono text-xs"
                    />
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      onClick={() => void handleCopyShareUrl()}
                    >
                      {copiedUrl ? (
                        <Check className="size-3.5" aria-hidden="true" />
                      ) : (
                        <Copy className="size-3.5" aria-hidden="true" />
                      )}
                      <span>{copiedUrl ? "Copied" : "Copy link"}</span>
                    </Button>
                    <a
                      href={shareFullUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex h-8 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 font-medium text-foreground hover:bg-hover"
                    >
                      <ExternalLink className="size-3.5" aria-hidden="true" />
                      <span>Open</span>
                    </a>
                  </div>
                ) : null}

                {selected.share.mode === "whitelist" ? (
                  <div className="space-y-2 pt-1">
                    <form
                      onSubmit={(e) => void handleAddWhitelist(e)}
                      className="flex flex-wrap items-center gap-2"
                    >
                      <select
                        value={entryProvider}
                        onChange={(e) =>
                          setEntryProvider(e.target.value as "google" | "discord")
                        }
                        aria-label="Account provider"
                        className="jarvis-field h-8 rounded-lg border px-2 text-xs"
                      >
                        <option value="google">Google email</option>
                        <option value="discord">Discord ID</option>
                      </select>
                      <input
                        type="text"
                        value={entryTarget}
                        onChange={(e) => setEntryTarget(e.target.value)}
                        placeholder={
                          entryProvider === "google" ? "person@example.com" : "123456789012345678"
                        }
                        className="jarvis-field h-8 min-w-0 flex-1 rounded-lg border px-2.5 text-xs"
                      />
                      <Button
                        type="submit"
                        size="sm"
                        disabled={shareBusy || !entryTarget.trim()}
                      >
                        Add
                      </Button>
                    </form>
                    {selected.share.whitelist.length === 0 ? (
                      <p className="text-muted-foreground">
                        No accounts added yet. Add a Google email or Discord user ID to let them
                        view this artifact without giving them Jarvis chat access.
                      </p>
                    ) : (
                      <ul className="flex flex-wrap gap-1.5">
                        {selected.share.whitelist.map((entry) => (
                          <li
                            key={`${entry.provider}:${entry.target}`}
                            className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface px-2.5 py-1"
                          >
                            <span className="font-medium capitalize">{entry.provider}:</span>
                            <span className="font-mono">{entry.target}</span>
                            <button
                              type="button"
                              onClick={() => void handleRemoveWhitelist(entry)}
                              aria-label={`Remove ${entry.target}`}
                              className="text-muted-foreground hover:text-destructive"
                            >
                              <X className="size-3" />
                            </button>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                ) : null}

                {shareError ? <p className="text-destructive">{shareError}</p> : null}
              </div>
            ) : null}

            {/* Body: inline editor or read-only preview */}
            <div className="min-h-0 flex-1 overflow-y-auto p-4 md:p-6">
              {editing ? (
                <textarea
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  rows={24}
                  aria-label="Artifact content"
                  className="jarvis-field min-h-[24rem] w-full rounded-lg border p-3 font-mono text-xs leading-relaxed"
                />
              ) : selected.kind === "markdown" ? (
                <div className="mx-auto max-w-3xl">
                  <ReplyContent content={selected.content} onExpandVisual={onExpandVisual} />
                </div>
              ) : selected.kind === "html" ? (
                <div className="space-y-2">
                  <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Eye className="size-3.5" aria-hidden="true" />
                    <span>Sandboxed HTML preview (scripts and cookies disabled)</span>
                  </div>
                  <iframe
                    title={selected.share.title || selected.name}
                    sandbox=""
                    srcDoc={selected.content}
                    className="artifact-frame"
                  />
                </div>
              ) : (
                <div className="space-y-2">
                  <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Code2 className="size-3.5" aria-hidden="true" />
                    <span>{codeLang || "Code"}</span>
                  </div>
                  <pre className="artifact-code has-line-nums">
                    <code>
                      {codeLines.map((tokens, idx) => (
                        <span key={idx} className="code-line">
                          <span className="code-ln">{idx + 1}</span>
                          <span className="min-w-0">
                            {tokens.length === 0
                              ? " "
                              : tokens.map((t, ti) =>
                                  t.cls ? (
                                    <span key={ti} className={`tok-${t.cls}`}>
                                      {t.text}
                                    </span>
                                  ) : (
                                    <React.Fragment key={ti}>{t.text}</React.Fragment>
                                  ),
                                )}
                          </span>
                        </span>
                      ))}
                    </code>
                  </pre>
                </div>
              )}
            </div>
          </>
        )}
      </section>
    </div>
  );
}
