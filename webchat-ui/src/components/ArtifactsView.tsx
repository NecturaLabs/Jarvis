import { useWorkspaceTime } from "@/lib/sentTime";
import { failureText } from "@/lib/connection";
import { useListReturn } from "@/lib/useListReturn";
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
  FolderOpen,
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
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { useCopyLink } from "@/lib/useCopyLink";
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
  onRoot?: () => void;
  onBrowse?: () => void;
  hasSourceFolder?: boolean;
  api: (path: string, body?: unknown) => Promise<Response>;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
  requestedPath?: string;
  onPathChange?: (path: string) => void;
  onDirtyChange?: (dirty: boolean) => void;
}

export function ArtifactsView({
  onRoot,
  onBrowse,
  hasSourceFolder,
  api,
  onExpandVisual,
  requestedPath,
  onPathChange,
  onDirtyChange,
}: ArtifactsViewProps) {
  const modified = useWorkspaceTime();
  const [items, setItems] = React.useState<ArtifactItem[]>([]);
  const [loadingList, setLoadingList] = React.useState(true);
  const [listError, setListError] = React.useState("");
  const [selected, setSelected] = React.useState<ArtifactDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = React.useState(false);
  const [detailPath, setDetailPath] = React.useState("");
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
  const [shareMode, setShareMode] = React.useState<ArtifactShareMode>("private");
  const [shareStatus, setShareStatus] = React.useState("");
  const shareHintId = React.useId();
  const shareUrlInput = React.useRef<HTMLInputElement>(null);
  const { feedback, reset: resetCopy, copy } = useCopyLink();
  const [entryProvider, setEntryProvider] = React.useState<"google" | "discord">("google");
  const [entryTarget, setEntryTarget] = React.useState("");
  const [deleting, setDeleting] = React.useState(false);
  const [deleteTarget, setDeleteTarget] = React.useState<ArtifactDetail | null>(null);
  const [deleteError, setDeleteError] = React.useState("");
  const [discardAction, setDiscardAction] = React.useState<{
    run: () => void;
    cancel?: () => void;
  } | null>(null);
  const listRequest = React.useRef(0);
  const detailRequest = React.useRef(0);
  const mutation = React.useRef(false);
  const rowTrigger = React.useRef<HTMLButtonElement>(null);
  const newButton = React.useRef<HTMLButtonElement>(null);
  const newTitleInput = React.useRef<HTMLInputElement>(null);
  const editor = React.useRef<HTMLTextAreaElement>(null);
  const editButton = React.useRef<HTMLButtonElement>(null);

  const { list, remember } = useListReturn(!loadingList, "artifacts", mobileDetail);
  const createDirty = creating && Boolean(newTitle || newContent || newLang || newKind !== "markdown" || newCategory !== "research");
  const editDirty = editing && selected !== null && selected.content !== draft;
  const busy = saving || shareBusy || deleting;
  React.useEffect(() => {
    onDirtyChange?.(createDirty || editDirty || busy);
  }, [createDirty, editDirty, busy, onDirtyChange]);

  const loadList = React.useCallback(async () => {
    const request = ++listRequest.current;
    setLoadingList(true);
    setListError("");
    try {
      const res = await api("/api/artifacts");
      const data = (await res.json()) as { artifacts?: ArtifactItem[] };
      if (request === listRequest.current) setItems(Array.isArray(data.artifacts) ? data.artifacts : []);
    } catch (err) {
      if (request === listRequest.current) {
        setListError(failureText(err, "Could not load artifacts.", "Couldn’t connect to Jarvis. Try again."));
      }
    } finally {
      if (request === listRequest.current) setLoadingList(false);
    }
  }, [api]);

  React.useEffect(() => {
    void loadList();
  }, [loadList]);

  const resetCreate = () => {
    setCreating(false);
    setNewTitle("");
    setNewContent("");
    setNewLang("");
    setNewKind("markdown");
    setNewCategory("research");
    setCreateError("");
  };

  const resetDetail = () => {
    detailRequest.current += 1;
    setDetailPath("");
    setSelected(null);
    setEditing(false);
    setSaveError("");
    setShareOpen(false);
    setShareError("");
    setShareStatus("");
    setEntryTarget("");
    setDetailError("");
    setLoadingDetail(false);
    resetCopy();
  };

  const openArtifact = async (path: string) => {
    resetCreate();
    resetDetail();
    const request = detailRequest.current;
    setDetailPath(path);
    setLoadingDetail(true);
    setMobileDetail(true);
    try {
      const res = await api(`/api/artifact?path=${encodeURIComponent(path)}`);
      const data = (await res.json()) as ArtifactDetail;
      if (request !== detailRequest.current) return;
      setSelected(data);
      setDraft(data.content);
      setShareMode(data.share.mode);
    } catch (err) {
      if (request === detailRequest.current) {
        setDetailError(failureText(err, "Could not open artifact.", "Couldn’t connect to Jarvis. Try again."));
      }
    } finally {
      if (request === detailRequest.current) setLoadingDetail(false);
    }
  };

  const guardUnsaved = (run: () => void, cancel?: () => void) => {
    if (mutation.current) return;
    if (editDirty || createDirty) setDiscardAction({ run, cancel });
    else run();
  };

  const closeDetail = (trigger = rowTrigger.current) => {
    resetCreate();
    resetDetail();
    setMobileDetail(false);
    requestAnimationFrame(() => {
      if (trigger?.isConnected) trigger.focus({ preventScroll: true });
      else newButton.current?.focus({ preventScroll: true });
    });
  };

  const closeFromView = () => guardUnsaved(() => {
    closeDetail(creating ? newButton.current : rowTrigger.current);
    onPathChange?.("");
  });

  const syncRequestedPath = React.useEffectEvent(() => {
    if (requestedPath === undefined || requestedPath === detailPath || busy) return;
    guardUnsaved(() => {
      if (requestedPath) void openArtifact(requestedPath);
      else closeDetail();
    }, () => onPathChange?.(detailPath));
  });

  React.useEffect(() => {
    syncRequestedPath();
  }, [requestedPath, busy]);

  const handleSave = async () => {
    if (!selected || mutation.current || !editDirty) return;
    mutation.current = true;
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
      requestAnimationFrame(() => editButton.current?.focus({ preventScroll: true }));
      setShareMode(updated.share.mode);
      resetCopy();
      setShareStatus(selected.share.mode !== "private" && updated.share.mode === "private"
        ? "Saved. The artifact is now private."
        : "Saved.");
      void loadList();
    } catch (err) {
      setSaveError(failureText(err, "Could not save artifact.", "Couldn’t connect to Jarvis. Try again."));
    } finally {
      mutation.current = false;
      setSaving(false);
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newTitle.trim() || mutation.current) return;
    mutation.current = true;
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
      // Creation returns metadata only. Read the saved revision before showing or sharing it.
      const created = (await res.json()) as { path: string };
      onPathChange?.(created.path);
      void openArtifact(created.path);
      void loadList();
    } catch (err) {
      setCreateError(failureText(err, "Could not create artifact.", "Couldn’t connect to Jarvis. Try again."));
    } finally {
      mutation.current = false;
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget || mutation.current) return;
    mutation.current = true;
    setDeleting(true);
    setDeleteError("");
    try {
      await api("/api/artifacts/delete", { path: deleteTarget.path, revision: deleteTarget.revision });
      setItems((prev) => prev.filter((item) => item.path !== deleteTarget.path));
      setDeleteTarget(null);
      closeDetail(null);
      onPathChange?.("");
      void loadList();
    } catch (err) {
      setDeleteError(failureText(err, "Could not delete artifact.", "Couldn’t connect to Jarvis. Try again."));
    } finally {
      mutation.current = false;
      setDeleting(false);
    }
  };

  const saveShare = async (
    mode: ArtifactShareMode,
    whitelist?: ArtifactWhitelistEntry[],
  ) => {
    if (!selected || mutation.current) return false;
    mutation.current = true;
    setShareBusy(true);
    setShareError("");
    setShareStatus("");
    try {
      const payload: Record<string, unknown> = {
        path: selected.path,
        revision: selected.revision,
        mode,
        title: selected.share.title || selected.name,
      };
      if (whitelist !== undefined) payload.whitelist = whitelist;
      const res = await api("/api/artifacts/share", payload);
      const data = (await res.json()) as { share: ArtifactDetail["share"] };
      listRequest.current += 1;
      setLoadingList(false);
      setSelected((prev) => (prev?.path === selected.path ? { ...prev, share: data.share } : prev));
      setShareMode(data.share.mode);
      resetCopy();
      setItems((prev) =>
        prev.map((item) =>
          item.path === selected.path ? { ...item, share: data.share } : item,
        ),
      );
      setShareStatus("Sharing updated.");
      return true;
    } catch (err) {
      setShareError(failureText(err, "Could not update sharing.", "Couldn’t connect to Jarvis. Try again."));
      return false;
    } finally {
      mutation.current = false;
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
    if (await saveShare("whitelist", next)) setEntryTarget("");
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
    <>
      <nav aria-label="Workspace path" className={cn(
        "flex shrink-0 items-center gap-1 border-b border-border px-2 py-2 text-sm md:px-4 md:py-2.5",
        mobileDetail && "max-md:hidden",
      )}>
        {onRoot && (
          <Button type="button" variant="ghost" size="icon" aria-label="My files" title="Back to My files"
            className="size-9 shrink-0 pointer-coarse:size-11" onClick={onRoot}>
            <ArrowLeft className="size-4" aria-hidden="true" />
          </Button>
        )}
        <span className="me-auto truncate px-1 text-sm font-semibold sm:text-base" aria-current="location">Artifacts</span>
        {onBrowse && (hasSourceFolder || items.length > 0) && (
          <Button variant="ghost" size="sm" className="shrink-0 gap-1.5 px-2 pointer-coarse:min-h-11 pointer-coarse:min-w-11"
            aria-label="Browse source files" title="Browse source files" onClick={onBrowse}>
            <FolderOpen aria-hidden="true" className="size-4" />
            <span className="hidden sm:inline">Browse files</span>
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onClick={() => void loadList()}
          aria-label="Refresh artifacts"
          title="Refresh artifacts"
          className="size-9 shrink-0 pointer-coarse:size-11"
        >
          <RotateCw className={cn("size-3.5", loadingList && "motion-safe:animate-spin")} />
        </Button>
        <Button
          type="button"
          variant="default"
          size="sm"
          ref={newButton}
          aria-disabled={busy || creating}
          onClick={() => {
            if (creating) return;
            guardUnsaved(() => {
              resetCreate();
              resetDetail();
              setCreating(true);
              setMobileDetail(true);
              onPathChange?.("");
              requestAnimationFrame(() => newTitleInput.current?.focus());
            });
          }}
          title="New artifact"
          className="min-h-9 shrink-0 gap-1 px-2.5 max-[399px]:size-11 max-[399px]:p-0 pointer-coarse:min-h-11"
        >
          <Plus className="size-3.5" aria-hidden="true" />
          <span className="max-[399px]:sr-only">New</span>
        </Button>
      </nav>
    <div className="flex min-h-0 flex-1 overflow-hidden bg-surface">
      {/* Left column: artifact list grouped by category */}
      <aside
        className={cn(
          "flex w-full shrink-0 flex-col border-border",
          mobileDetail ? "hidden border-e bg-rail md:flex md:w-[34%] md:min-w-60" : "flex",
        )}
      >
        <div ref={list} className="min-h-0 flex-1 overflow-y-auto p-2">
          {listError ? (
            <div className="space-y-2 rounded-lg border border-error-border bg-error-tint p-3">
              <p role="alert" className="text-sm text-error-text">
                {listError}{items.length > 0 ? " Showing the last loaded list." : ""}
              </p>
              <Button type="button" variant="secondary" size="sm" onClick={() => void loadList()}>
                Try again
              </Button>
            </div>
          ) : null}
          {loadingList && items.length === 0 ? (
            <p className="px-2 py-4 text-xs text-muted-foreground">Loading artifacts…</p>
          ) : grouped.length === 0 ? !listError && (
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
                  <h2 className="px-2 pb-1 text-xs font-medium text-muted-foreground">
                    {group.label}
                  </h2>
                  <ul className="space-y-0.5">
                    {group.items.map((item) => {
                      const active = detailPath === item.path && !creating;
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
                            data-entry={item.path}
                            aria-current={active ? "true" : undefined}
                            onClick={(event) => {
                              if (active) return;
                              const trigger = event.currentTarget;
                              guardUnsaved(() => {
                                remember(trigger);
                                rowTrigger.current = trigger;
                                void openArtifact(item.path);
                                onPathChange?.(item.path);
                              });
                            }}
                            className={cn(
                              "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2.5 text-start text-sm transition-colors",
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
                            <span className="grid min-w-0 flex-1 gap-0.5">
                              <span className="line-clamp-2 wrap-anywhere">{item.share.title || item.name}</span>
                              {item.mtime > 0 && <time className="text-xs font-normal tabular-nums text-muted-foreground"
                                dateTime={new Date(item.mtime * 1000).toISOString()}>{modified.format(item.mtime * 1000)}</time>}
                            </span>
                            <ShareIcon
                              className="size-3 shrink-0 text-muted-foreground"
                              aria-label={`Sharing: ${item.share.mode}`}
                            />
                            <span className="shrink-0 text-xs text-muted-foreground">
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
          mobileDetail ? "flex" : "hidden",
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
                  onClick={closeFromView}
                  aria-label="Back to artifacts"
                  className="size-8 [@media(pointer:coarse)]:size-10"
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
                  aria-disabled={saving}
                  onClick={closeFromView}
                >
                  Cancel
                </Button>
                <Button type="submit" size="sm" disabled={saving || !newTitle.trim()} className="[@media(pointer:coarse)]:min-h-10">
                  {saving ? "Creating…" : "Create"}
                </Button>
              </div>
            </div>
            <fieldset disabled={saving} className="min-h-0 min-w-0 flex-1 space-y-3 overflow-y-auto p-4">
              {createError ? (
                <p role="alert" className="rounded-lg border border-error-border bg-error-tint px-3 py-2 text-sm text-error-text">
                  {createError}
                </p>
              ) : null}
              <div className="grid gap-3 sm:grid-cols-3">
                <label className="grid gap-1 text-xs font-medium sm:col-span-3">
                  <span>Title</span>
                  <input
                    type="text"
                    required
                    ref={newTitleInput}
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
            </fieldset>
          </form>
        ) : loadingDetail || detailError ? (
          <div className="space-y-3 overflow-y-auto p-3 sm:p-6">
            <Button variant="ghost" onClick={closeFromView} className="gap-1.5 text-accent-text">
              <ArrowLeft className="size-4" aria-hidden="true" />
              Back to artifacts
            </Button>
            {loadingDetail ? (
              <p role="status" className="text-sm text-muted-foreground">Opening artifact…</p>
            ) : (
              <>
                <p role="alert" className="text-sm text-error-text">{detailError}</p>
                <Button type="button" variant="secondary" size="sm" onClick={() => void openArtifact(detailPath)}>
                  Try again
                </Button>
              </>
            )}
          </div>
        ) : !selected ? !listError && !loadingList && items.length > 0 && (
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
                  onClick={closeFromView}
                  aria-label="Back to artifacts"
                  className="size-8 [@media(pointer:coarse)]:size-10"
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
                      aria-disabled={busy}
                      onClick={() => guardUnsaved(() => {
                        setEditing(false);
                        setDraft(selected.content);
                        setSaveError("");
                        requestAnimationFrame(() => editButton.current?.focus({ preventScroll: true }));
                      })}
                    >
                      <X className="size-3.5" aria-hidden="true" />
                      <span>Cancel</span>
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      disabled={!editDirty}
                      aria-disabled={busy}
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
                    ref={editButton}
                    disabled={busy || selected.truncated || selected.binary}
                    onClick={() => {
                      setDraft(selected.content);
                      setShareOpen(false);
                      setEditing(true);
                      requestAnimationFrame(() => editor.current?.focus());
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
                  aria-expanded={shareOpen}
                  disabled={busy || editing || selected.truncated || selected.binary}
                  title={editing ? "Save or cancel edits before sharing" : "Share saved artifact"}
                  onClick={() => {
                    setShareOpen((prev) => !prev);
                    setShareMode(selected.share.mode);
                    setShareError("");
                    setShareStatus("");
                    resetCopy();
                  }}
                >
                  <Share2 className="size-3.5" aria-hidden="true" />
                  <span>Share</span>
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  disabled={busy}
                  onClick={() => {
                    setDeleteError("");
                    setDeleteTarget(selected);
                  }}
                  aria-label="Delete artifact"
                  title="Delete artifact"
                  className="size-8 [@media(pointer:coarse)]:size-10 text-muted-foreground hover:text-destructive"
                >
                  <Trash2 className="size-4" />
                </Button>
              </div>
            </div>

            {saveError ? (
              <p role="alert" className="border-b border-error-border bg-error-tint px-4 py-2 text-sm text-error-text">
                {saveError}
              </p>
            ) : null}

            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
              {/* Share panel */}
              {shareOpen ? (
                <div className="space-y-3 border-b border-border bg-subtle px-4 py-3 text-xs">
                  <div className="space-y-2">
                    <p>Current audience: <strong>{SHARE_MODES.find((mode) => mode.id === selected.share.mode)?.label}</strong></p>
                    <label className="flex max-w-sm flex-col gap-1">
                      <span>Sharing audience</span>
                      <select
                        aria-label="Sharing audience"
                        aria-describedby={shareHintId}
                        value={shareMode}
                        disabled={busy}
                        onChange={(event) => {
                          setShareMode(event.target.value as ArtifactShareMode);
                          setShareError("");
                          setShareStatus("");
                        }}
                        className="jarvis-field min-h-9 rounded-lg border px-2.5 text-sm [@media(pointer:coarse)]:min-h-10"
                      >
                        {SHARE_MODES.map((mode) => <option key={mode.id} value={mode.id}>{mode.label}</option>)}
                      </select>
                    </label>
                    <p id={shareHintId} className="text-sm text-muted-foreground [overflow-wrap:anywhere]">
                      <strong>{selected.share.title || selected.name}</strong> · {SHARE_MODES.find((mode) => mode.id === shareMode)?.hint}
                    </p>
                    {shareMode === "whitelist" && selected.share.mode !== "whitelist" ? (
                      <div className="text-sm wrap-anywhere">
                        {selected.share.whitelist.length ? (
                          <>
                            <p>These accounts will regain access</p>
                            <ul>{selected.share.whitelist.map(({ provider, target }) => (
                              <li key={`${provider}:${target}`}>{provider} · {target}</li>
                            ))}</ul>
                          </>
                        ) : <p>No accounts yet. Apply sharing, then add people below.</p>}
                      </div>
                    ) : null}
                    {shareMode !== selected.share.mode ? (
                      <Button type="button" size="sm" aria-disabled={busy} onClick={() => void saveShare(shareMode, shareMode === "whitelist" ? selected.share.whitelist : undefined)} className="[@media(pointer:coarse)]:min-h-10">
                        {shareBusy ? "Updating…" : shareMode === "public" ? "Publish artifact" : "Apply sharing"}
                      </Button>
                    ) : null}
                  </div>

                  {shareFullUrl ? (
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        type="text"
                        readOnly
                        ref={shareUrlInput}
                        value={shareFullUrl}
                        aria-label="Read-only share link"
                        className="jarvis-field min-h-8 min-w-0 basis-full rounded-lg border px-2.5 font-mono text-xs [@media(pointer:coarse)]:min-h-10 sm:basis-auto sm:flex-1"
                      />
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => {
                          if (shareUrlInput.current && selected) void copy(shareFullUrl, shareUrlInput.current);
                        }}
                      >
                        {feedback?.key === shareFullUrl && feedback.copied ? (
                          <Check className="size-3.5" aria-hidden="true" />
                        ) : (
                          <Copy className="size-3.5" aria-hidden="true" />
                        )}
                        <span>{feedback?.key === shareFullUrl && feedback.copied ? "Copied" : "Copy link"}</span>
                      </Button>
                      <a
                        href={shareFullUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex h-8 [@media(pointer:coarse)]:min-h-10 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 font-medium text-foreground hover:bg-hover"
                      >
                        <ExternalLink className="size-3.5" aria-hidden="true" />
                        <span>Open</span>
                      </a>
                      {feedback?.key === shareFullUrl ? (
                        <p role="status" className={cn("basis-full text-muted-foreground", feedback.copied && "sr-only")}>
                          {feedback.copied ? "Link copied." : "Copy unavailable. The link is selected for manual copying."}
                        </p>
                      ) : null}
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
                          disabled={busy}
                          className="jarvis-field h-8 rounded-lg border px-2 text-xs"
                        >
                          <option value="google">Google email</option>
                          <option value="discord">Discord ID</option>
                        </select>
                        <input
                          type="text"
                          aria-label={entryProvider === "google" ? "Google email" : "Discord ID"}
                          disabled={busy}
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
                          disabled={busy || !entryTarget.trim()}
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
                                disabled={busy}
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

                  {shareError ? <p role="alert" className="text-sm text-error-text">{shareError}</p> : null}
                </div>
              ) : null}

              {/* Body: inline editor or read-only preview */}
              <p role="status" className={cn("px-4 pt-2 text-sm text-muted-foreground", !shareStatus && "sr-only")}>{shareStatus}</p>
              <div className="p-4 md:p-6">
                {editing ? (
                  <textarea
                    ref={editor}
                    value={draft}
                    readOnly={saving}
                    onChange={(e) => setDraft(e.target.value)}
                    rows={24}
                    aria-label="Artifact content"
                    className="jarvis-field min-h-[24rem] w-full rounded-lg border p-3 font-mono text-xs leading-relaxed"
                  />
                ) : selected.truncated || selected.binary ? (
                  <div className="space-y-3">
                    <p role="alert" className="text-sm text-error-text">
                      Editing and sharing require a complete text file up to 256 KB. Download the original in Files.
                    </p>
                    {selected.share.mode !== "private" && (
                      <Button disabled={busy} variant="secondary" onClick={() => void saveShare("private")}>Make private</Button>
                    )}
                    {shareError && <p role="alert" className="text-sm text-error-text">{shareError}</p>}
                  </div>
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
            </div>
          </>
        )}
      </section>
      {deleteTarget ? (
        <WorkspaceActionDialog
          title={`Delete “${deleteTarget.share.title || deleteTarget.name}”?`}
          description={`The workspace file ${deleteTarget.path} will be permanently deleted and its share link will stop working.${editDirty ? " Unsaved edits will be lost." : ""}`}
          confirmLabel="Delete artifact"
          destructive
          busy={deleting}
          error={deleteError}
          onCancel={() => setDeleteTarget(null)}
          onConfirm={() => void handleDelete()}
        />
      ) : null}
      {discardAction ? (
        <WorkspaceActionDialog
          title={creating ? "Discard new artifact?" : "Discard artifact edits?"}
          description={creating
            ? "Your unsaved draft will be lost."
            : `Your unsaved changes to ${selected?.path ?? "this artifact"} will be lost.`}
          confirmLabel="Discard edits"
          cancelLabel="Keep editing"
          destructive
          onCancel={() => {
            setDiscardAction(null);
            discardAction.cancel?.();
          }}
          onConfirm={() => {
            setDiscardAction(null);
            discardAction.run();
          }}
        />
      ) : null}
    </div>
    </>
  );
}
