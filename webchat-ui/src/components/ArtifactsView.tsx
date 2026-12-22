import { artifact_kind, artifact_share, share_provider } from "@contracts/choices.json";
import { useWorkspaceTime } from "@/lib/sentTime";
import { failureText } from "@/lib/connection";
import { useListReturn } from "@/lib/useListReturn";
import { useLastShown, useReloadOnReturn } from "@/lib/refreshable";
import * as React from "react";
import {
  ArrowLeft, ArrowUpDown, Check, Copy, ExternalLink, FileCode2, FileText, FolderOpen, Globe,
  ListFilter, PanelsTopLeft, Plus, Save, Search, Share2, SquarePen, Trash2, Users, X,
} from "lucide-react";
import { BidiText } from "@/components/BidiText";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { useCopyLink } from "@/lib/useCopyLink";
import { ReplyContent } from "@/components/ReplyContent";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { ActionsSkeleton, Bar, DocumentSkeleton, FilesListSkeleton } from "@/components/ui/skeleton";
import { ArtifactArt, EmptyState } from "@/components/ui/empty-state";
import { Button, buttonVariants } from "@/components/ui/button";
import { API, formatBytes } from "@/lib/api";
import { optionsOf } from "@/lib/choices";
import { keepShape } from "@/lib/shape";
import { ARTIFACT_KINDS, artifactRows, artifactTitle, type ArtifactOrder } from "@/lib/artifactRows";
import { cn, keepUnits } from "@/lib/utils";
import { highlightLines, langFromPath, prettyLang } from "@/markdown/highlight";
import type {
  ArtifactCategory,
  ArtifactDetail,
  ArtifactItem,
  ArtifactKind,
  ArtifactShareMode,
  ArtifactWhitelistEntry,
  ExpandedVisualPayload,
  SignInProvider,
} from "@/types";

const SHARE_MODES: { id: ArtifactShareMode; label: string; hint: string }[] = [
  { id: "private", label: artifact_share.private, hint: "Nobody else can open it." },
  { id: "public", label: artifact_share.public, hint: "Read only, with no sign-in." },
  { id: "whitelist", label: artifact_share.whitelist, hint: "Read only, after they sign in." },
];

const SHARED = { private: "", public: "Public", whitelist: "Shared" } as const satisfies Record<ArtifactShareMode, string>;

/** Said beside an artifact other people can open. One that only its owner sees says nothing. */
function Shared({ mode }: { mode: ArtifactShareMode }) {
  if (mode === "private") return null;
  const Icon = mode === "public" ? Globe : Users;
  return <span className="artifact-shared"><Icon aria-hidden="true" />{SHARED[mode]}</span>;
}

/** The format, in words: "Markdown", "Python". */
function kindName({ kind, path }: Pick<ArtifactItem, "kind" | "path">) {
  const lang = kind === "code" ? langFromPath(path) : "";
  return kind === "markdown" ? "Markdown" : kind === "html" ? "HTML" : lang ? prettyLang(lang) : "Code";
}

const kindIcon = (kind: ArtifactKind) => kind === "code" ? FileCode2 : kind === "html" ? PanelsTopLeft : FileText;

interface ArtifactsViewProps {
  actionHost?: HTMLElement | null;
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
  actionHost,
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
  const { last, keep } = useLastShown<ArtifactItem[]>("artifacts");
  const [items, setItems] = React.useState(last ?? []);
  const [loaded, setLoaded] = React.useState(Boolean(last));
  const [query, setQuery] = React.useState<string>(() => {
    const saved = typeof history !== "undefined" && history.state?.listReturn;
    return saved?.folder === "artifacts" && typeof saved.query === "string" ? saved.query : "";
  });
  const [category, setCategory] = React.useState<ArtifactCategory | "">("");
  const [order, setOrder] = React.useState<ArtifactOrder>("recent");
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
  const sharePanelId = React.useId();
  const shareUrlInput = React.useRef<HTMLInputElement>(null);
  const { feedback, reset: resetCopy, copy } = useCopyLink();
  const [entryProvider, setEntryProvider] = React.useState<SignInProvider>("google");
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
  const search = React.useRef<HTMLInputElement>(null);
  const newTitleInput = React.useRef<HTMLInputElement>(null);
  const editor = React.useRef<HTMLTextAreaElement>(null);
  const editButton = React.useRef<HTMLButtonElement>(null);

  const { list, remember } = useListReturn(loaded, "artifacts", mobileDetail);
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
      if (request === listRequest.current) {
        setItems(Array.isArray(data.artifacts) ? data.artifacts : []);
        setLoaded(true);
      }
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
    return () => { listRequest.current += 1; };
  }, [loadList]);
  React.useEffect(() => { if (loaded) { keep(items); keepShape({ rows: { artifacts: items.length } }); } }, [loaded, items, keep]);
  useReloadOnReturn(() => { if (!busy) void loadList(); });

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

  React.useLayoutEffect(() => {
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
      setSelected((prev) => (prev?.path === selected.path ? { ...prev, share: data.share } : prev));
      setShareMode(data.share.mode);
      resetCopy();
      setItems((prev) =>
        prev.map((item) =>
          item.path === selected.path ? { ...item, share: data.share } : item,
        ),
      );
      setShareStatus(data.share.mode === "private" ? "Only you can open it now."
        : data.share.mode === "public" ? "Anyone with the link can open it now." : "The people you chose can open it now.");
      void loadList();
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

  const copiedLink = feedback?.key === shareFullUrl ? feedback : null;
  const rows = React.useMemo(() => artifactRows(items, query, category, order), [items, query, category, order]);
  // The kinds there are, and the chosen one even once its last artifact is gone.
  const kinds = ARTIFACT_KINDS.filter(({ value }) => value === category || items.some((item) => item.category === value));
  const none = loaded && !items.length && !listError && !creating && !detailPath;
  const opened = items.find((item) => item.path === detailPath);

  const codeLang = selected ? langFromPath(selected.path) : "";
  const codeLines = React.useMemo(
    () => (selected && selected.kind === "code" ? highlightLines(selected.content, codeLang) : []),
    [selected, codeLang],
  );

  const newArtifact = (
    <Button
      type="button"
      size="sm"
      ref={newButton}
      aria-disabled={busy}
      onClick={() => guardUnsaved(() => {
        resetCreate();
        resetDetail();
        setCreating(true);
        setMobileDetail(false);
        onPathChange?.("");
        requestAnimationFrame(() => newTitleInput.current?.focus());
      })}
      aria-label="New artifact"
      className="main-action min-h-9 shrink-0 px-3"
    >
      <Plus className="size-4" aria-hidden="true" />
      <span>New artifact</span>
    </Button>
  );

  // Without a list there is no bar to hold it, and the folder can still hold files the list leaves out.
  const browse = onBrowse && hasSourceFolder ? (
    <Button variant="secondary" size="sm" className="min-h-9 px-3" onClick={onBrowse}>
      <FolderOpen className="size-4" aria-hidden="true" />
      Open as folder
    </Button>
  ) : null;

  return (
    <section aria-label="Artifacts" data-split={mobileDetail || undefined} className="files-page flex min-h-0 flex-1 flex-col overflow-hidden">
      <PageActions host={actionHost}>{creating || none ? null : loaded || listError ? newArtifact : <ActionsSkeleton view="artifacts" />}</PageActions>
      {onRoot && (
        <nav aria-label="Workspace path" className={cn(
          "file-path flex min-w-0 shrink-0 items-center gap-0.5 text-sm",
          mobileDetail && "max-md:hidden",
        )}>
          <button type="button" onClick={onRoot}
            className="min-h-8 shrink-0 rounded-md px-2 py-1 text-muted-foreground transition-colors hover:bg-hover hover:text-foreground pointer-coarse:min-h-11">
            My files
          </button>
          <span aria-hidden="true" className="shrink-0 select-none text-muted-foreground">/</span>
          <span className="truncate px-2 py-1 font-semibold" aria-current="location">Artifacts</span>
        </nav>
      )}

      {creating ? (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <form onSubmit={(e) => void handleCreate(e)} aria-labelledby="new-artifact" className="page-column site-new"
            onKeyDown={(e) => { if (e.key === "Escape" && !saving) closeFromView(); }}>
            <h2 id="new-artifact" className="site-title">New artifact</h2>
            <p className="setting-about">Only you can open it until you share it.</p>
            <fieldset disabled={saving} className="site-manage">
              <div className="setting-row">
                <label htmlFor="new-artifact-title" className="setting-name">Title</label>
                <div className="site-control">
                  <input id="new-artifact-title" type="text" required dir="auto" autoComplete="off" ref={newTitleInput}
                    value={newTitle} onChange={(e) => setNewTitle(e.target.value)} className="setting-select grow" />
                </div>
              </div>
              <div className="setting-row">
                <label htmlFor="new-artifact-type" className="setting-name">Type</label>
                <div className="site-control">
                  <select id="new-artifact-type" value={newCategory} className="setting-select"
                    onChange={(e) => setNewCategory(e.target.value as ArtifactCategory)}>
                    {ARTIFACT_KINDS.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
                  </select>
                </div>
              </div>
              <div className="setting-row">
                <label htmlFor="new-artifact-format" className="setting-name">Format</label>
                <div className="site-control">
                  <select id="new-artifact-format" value={newKind} className="setting-select"
                    onChange={(e) => setNewKind(e.target.value as ArtifactKind)}>
                    {optionsOf(artifact_kind).map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
                  </select>
                </div>
              </div>
              {newKind === "code" ? (
                <div className="setting-row">
                  <label htmlFor="new-artifact-language" className="setting-name">Language</label>
                  <div className="site-control">
                    <input id="new-artifact-language" type="text" dir="ltr" autoComplete="off" spellCheck={false} value={newLang}
                      onChange={(e) => setNewLang(e.target.value)} placeholder="python, ts, sh…" className="setting-select grow" />
                  </div>
                </div>
              ) : null}
              <div className="artifact-content">
                <label htmlFor="new-artifact-content" className="setting-name">Content</label>
                <textarea id="new-artifact-content" value={newContent} dir="auto" rows={14}
                  onChange={(e) => setNewContent(e.target.value)} className="jarvis-field artifact-editor" />
              </div>
            </fieldset>
            {createError ? <p role="alert" className="text-sm text-error-text">{createError}</p> : null}
            <div className="flex flex-wrap gap-2">
              <Button type="submit" disabled={saving || !newTitle.trim()}>{saving ? "Creating…" : "Create"}</Button>
              <Button variant="ghost" aria-disabled={saving} onClick={closeFromView}>Cancel</Button>
            </div>
          </form>
        </div>
      ) : null}
      {/* Kept while an artifact is written, so closing the form finds the list where it was left. */}
      <div className={cn("flex min-h-0 flex-1", creating && "hidden", mobileDetail && "md:grid md:grid-cols-[minmax(17rem,34%)_minmax(0,1fr)]")}>
        <div ref={list} className={cn(
          "folder-pane min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain",
          mobileDetail && "hidden border-e border-border md:block",
        )}>
          {listError ? (
            <LoadError className="file-error" text={listError + (loaded ? " Showing the last loaded list." : "")}
              retrying={loadingList} onRetry={() => void loadList()} />
          ) : null}
          {none ? (
            <EmptyState art={<ArtifactArt />} title="No artifacts yet" actions={<>{newArtifact}{browse}</>}>
              Reports, plans and code that Jarvis writes for you are kept here. You can also write one yourself.
            </EmptyState>
          ) : !loaded ? (listError ? browse && <div className="flex justify-center p-6">{browse}</div> : <FilesListSkeleton artifacts />) : (
            <div className="file-browser artifact-browser">
              <div className="file-filter">
                <label className="relative flex min-w-0 flex-1 items-center">
                  <Search aria-hidden="true" className="pointer-events-none absolute start-2.5 text-muted-foreground" />
                  <input ref={search} type="search" value={query} onChange={(e) => setQuery(e.target.value)}
                    aria-label="Search artifacts" placeholder="Search" autoComplete="off" spellCheck={false}
                    className="jarvis-field min-h-9 w-full rounded-lg border pe-2 ps-8 text-base sm:text-sm pointer-coarse:min-h-11" />
                </label>
                {kinds.length > 1 || category ? (
                  <label className="file-order relative flex items-center" data-set={category || undefined}>
                    <ListFilter aria-hidden="true" className="pointer-events-none absolute start-2.5" />
                    <select value={category} aria-label="Filter by type" title="Filter by type" onChange={(e) => setCategory(e.currentTarget.value as ArtifactCategory | "")}>
                      <option value="">All types</option>
                      {kinds.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
                    </select>
                  </label>
                ) : null}
                <label className="file-order relative flex items-center">
                  <ArrowUpDown aria-hidden="true" className="pointer-events-none absolute start-2.5" />
                  <select value={order} aria-label="Sort artifacts" title="Sort artifacts" onChange={(e) => setOrder(e.currentTarget.value as ArtifactOrder)}>
                    <option value="recent">Newest</option>
                    <option value="name">Name</option>
                    <option value="size">Largest</option>
                  </select>
                </label>
                {onBrowse && (hasSourceFolder || items.length > 0) && (
                  <button type="button" aria-label="Open as folder" title="Show the files themselves, in their folders" onClick={onBrowse}>
                    <FolderOpen aria-hidden="true" />
                  </button>
                )}
              </div>
              {rows.length > 0 && (
                <div className="file-columns text-xs font-medium text-muted-foreground" aria-hidden="true">
                  <span>Name</span><span>Type</span><span>Modified</span><span>Size</span>
                </div>
              )}
              <ul aria-label="Artifacts" className="file-rows">
                {rows.map((item) => {
                  const active = detailPath === item.path;
                  const Icon = kindIcon(item.kind);
                  const type = ARTIFACT_KINDS.find(({ value }) => value === item.category)?.label;
                  return (
                    <li key={item.path} className="file-entry">
                      <button type="button" data-entry={item.path} aria-current={active || undefined} className="file-open"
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
                        onKeyDown={(event) => {
                          if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
                          event.preventDefault();
                          const all = Array.from(event.currentTarget.closest("ul")!.querySelectorAll<HTMLButtonElement>("[data-entry]"));
                          const at = all.indexOf(event.currentTarget);
                          all[event.key === "Home" ? 0 : event.key === "End" ? all.length - 1 : at + (event.key === "ArrowUp" ? -1 : 1)]?.focus();
                        }}>
                        <span className="file-name">
                          <Icon aria-hidden="true" className="shrink-0 text-muted-foreground" />
                          <span dir="auto" className="line-clamp-2 min-w-0 wrap-anywhere"><BidiText text={artifactTitle(item)} /></span>
                          <Shared mode={item.share.mode} />
                        </span>
                        <span className="file-type">{type}</span>
                        <span className="file-date">{item.mtime > 0 ? (
                          <time dateTime={new Date(item.mtime * 1000).toISOString()}>{keepUnits(modified.format(item.mtime * 1000))}</time>
                        ) : "—"}</span>
                        <span className="file-size tabular-nums">
                          <span className="compact-count"><Shared mode={item.share.mode} />{type}</span>
                          <span>{formatBytes(item.size)}</span>
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
              {rows.length === 0 && (
                <div className="grid justify-items-center gap-2 px-4 py-10 text-center text-sm text-muted-foreground">
                  <p role="status">No matching artifacts.</p>
                  <button type="button" className="min-h-10 text-accent-text underline" onClick={() => {
                    setQuery("");
                    setCategory("");
                    search.current?.focus();
                  }}>Show all</button>
                </div>
              )}
            </div>
          )}
        </div>

        <div className={cn("file-detail min-h-0 min-w-0 flex-1 flex-col bg-surface", mobileDetail ? "flex" : "hidden")}>
          {mobileDetail && (
            <div className="file-heading flex min-w-0 shrink-0 items-center gap-1.5 px-2 py-1.5">
              <Button variant="ghost" size="icon" onClick={closeFromView} aria-label="Back to artifacts" title="Back to artifacts"
                className="hit-expand shrink-0 text-accent-text">
                <ArrowLeft className="size-4" aria-hidden="true" />
              </Button>
              <div className="min-w-0 flex-1 pe-2">
                <h2 dir="auto" title={detailPath} className="truncate text-left text-sm font-medium">
                  <BidiText text={selected ? artifactTitle(selected) : opened ? artifactTitle(opened) : detailPath.split("/").at(-1) ?? ""} />
                </h2>
                {selected || opened ? (
                  <p className="truncate text-xs tabular-nums text-muted-foreground" title={editDirty ? undefined : (selected ?? opened)!.path}>
                    {editDirty ? `Unsaved changes · ${formatBytes(new TextEncoder().encode(draft).length)}`
                      : [editing ? "Editing" : "", kindName((selected ?? opened)!), formatBytes((selected ?? opened)!.size), SHARED[(selected ?? opened)!.share.mode]].filter(Boolean).join(" · ")}
                  </p>
                ) : loadingDetail ? <p className="text-xs"><Bar className="w-24" /></p> : null}
              </div>
            </div>
          )}
          {loadingDetail ? <DocumentSkeleton label="Opening artifact" /> : detailError ? (
            <div className="m-auto grid max-h-full justify-items-center gap-3 overflow-y-auto p-4">
              <p role="alert" className="max-w-[34ch] wrap-anywhere text-center text-sm text-error-text">{detailError}</p>
              <Button variant="secondary" onClick={() => void openArtifact(detailPath)}>Try again</Button>
            </div>
          ) : selected ? (
          <>
            <div className="file-toolbar flex min-w-0 shrink-0 flex-wrap items-center gap-1.5 border-b border-border px-2.5 pb-1.5">
              {editing ? (
                <>
                  <Button variant="ghost" size="sm" aria-disabled={busy} className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                    onClick={() => guardUnsaved(() => {
                      setEditing(false);
                      setDraft(selected.content);
                      setSaveError("");
                      requestAnimationFrame(() => editButton.current?.focus({ preventScroll: true }));
                    })}>
                    <X className="size-3.5" aria-hidden="true" />
                    <span>Cancel</span>
                  </Button>
                  <Button size="sm" disabled={!editDirty} aria-disabled={busy} className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                    onClick={() => void handleSave()}>
                    <Save className="size-3.5" aria-hidden="true" />
                    <span>{saving ? "Saving…" : "Save"}</span>
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="ghost" size="sm" ref={editButton} disabled={busy || selected.truncated || selected.binary}
                    className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                    onClick={() => {
                      setDraft(selected.content);
                      setShareOpen(false);
                      setShareStatus("");
                      setEditing(true);
                      requestAnimationFrame(() => editor.current?.focus());
                    }}>
                    <SquarePen className="size-3.5" aria-hidden="true" />
                    <span>Edit</span>
                  </Button>
                  <Button variant="ghost" size="sm" aria-expanded={shareOpen} aria-controls={shareOpen ? sharePanelId : undefined}
                    disabled={busy || selected.truncated || selected.binary}
                    className={cn("min-h-8 shrink-0 pointer-coarse:min-h-11", shareOpen && "bg-active")}
                    onClick={() => {
                      setShareOpen((prev) => !prev);
                      setShareMode(selected.share.mode);
                      setShareError("");
                      setShareStatus("");
                      resetCopy();
                    }}>
                    <Share2 className="size-3.5" aria-hidden="true" />
                    <span>Share</span>
                  </Button>
                  <Button variant="ghost" size="sm" disabled={busy} className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                    onClick={() => {
                      setDeleteError("");
                      setDeleteTarget(selected);
                    }}>
                    <Trash2 className="size-3.5" aria-hidden="true" />
                    <span>Delete</span>
                  </Button>
                </>
              )}
            </div>

            {saveError ? (
              <p role="alert" className="border-b border-error-border bg-error-tint px-4 py-2 text-sm text-error-text">{saveError}</p>
            ) : null}

            <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
              {shareOpen ? (
                <div role="group" id={sharePanelId} aria-label="Sharing" className="artifact-share">
                  <div className="setting-row">
                    <div className="min-w-0">
                      <label htmlFor={shareHintId + "-who"} className="setting-name">Who can open it</label>
                      <p id={shareHintId} className="setting-about">{SHARE_MODES.find((mode) => mode.id === shareMode)?.hint}</p>
                    </div>
                    <div className="site-control">
                      <select id={shareHintId + "-who"} aria-describedby={shareHintId} value={shareMode} disabled={busy}
                        onChange={(event) => {
                          setShareMode(event.target.value as ArtifactShareMode);
                          setShareError("");
                          setShareStatus("");
                        }}
                        className="setting-select">
                        {SHARE_MODES.map((mode) => <option key={mode.id} value={mode.id}>{mode.label}</option>)}
                      </select>
                      {shareMode !== selected.share.mode ? (
                        <Button size="sm" aria-disabled={busy} className="min-h-9 pointer-coarse:min-h-11"
                          onClick={() => void saveShare(shareMode, shareMode === "whitelist" ? selected.share.whitelist : undefined)}>
                          {shareBusy ? "Updating…" : shareMode === "private" ? "Stop sharing" : "Share"}
                        </Button>
                      ) : null}
                    </div>
                  </div>

                  {shareMode === "whitelist" && selected.share.mode !== "whitelist" ? (
                    <div className="setting-row">
                      <p className="setting-about wrap-anywhere">
                        {selected.share.whitelist.length
                          ? <>Can open it again: {selected.share.whitelist.map(({ target }) => target).join(", ")}</>
                          : "Press Share, then add people."}
                      </p>
                    </div>
                  ) : null}

                  {selected.share.mode === "whitelist" ? (
                    <div className="setting-row">
                      <div>
                        <p className="setting-name">People</p>
                        {selected.share.whitelist.length === 0 ? <p className="setting-about">Nobody yet.</p> : null}
                      </div>
                      <div className="site-control grow">
                        <form onSubmit={(e) => void handleAddWhitelist(e)} className="site-control grow">
                          <select value={entryProvider} onChange={(e) => setEntryProvider(e.target.value as SignInProvider)}
                            aria-label="Account provider" disabled={busy} className="setting-select">
                            {optionsOf(share_provider).map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
                          </select>
                          <input type="text" aria-label={entryProvider === "google" ? "Google email" : "Discord ID"} disabled={busy}
                            value={entryTarget} onChange={(e) => setEntryTarget(e.target.value)} autoComplete="off" spellCheck={false} dir="ltr"
                            inputMode={entryProvider === "google" ? "email" : "numeric"}
                            placeholder={entryProvider === "google" ? "person@example.com" : "123456789012345678"}
                            className="setting-select grow" />
                          <Button type="submit" variant="secondary" size="sm" className="min-h-9 pointer-coarse:min-h-11" disabled={busy || !entryTarget.trim()}>Add</Button>
                        </form>
                        {selected.share.whitelist.length ? (
                          <ul className="artifact-people">
                            {selected.share.whitelist.map((entry) => (
                              <li key={`${entry.provider}:${entry.target}`}>
                                <span className="min-w-0 wrap-anywhere">{entry.target}</span>
                                <span className="setting-about">{entry.provider === "google" ? "Google" : "Discord"}</span>
                                <Button variant="ghost" size="icon" disabled={busy} onClick={() => void handleRemoveWhitelist(entry)}
                                  aria-label={`Remove ${entry.target}`} title="Remove" className="size-8 pointer-coarse:size-11">
                                  <X className="size-3.5" aria-hidden="true" />
                                </Button>
                              </li>
                            ))}
                          </ul>
                        ) : null}
                      </div>
                    </div>
                  ) : null}

                  {shareFullUrl ? (
                    <div className="setting-row">
                      <label htmlFor={shareHintId + "-link"} className="setting-name">Link</label>
                      <div className="site-control">
                        <input id={shareHintId + "-link"} type="text" readOnly dir="ltr" ref={shareUrlInput} value={shareFullUrl}
                          onFocus={(e) => e.target.select()} className="setting-select grow font-mono" />
                        <Button variant="secondary" size="sm" className="min-h-9 pointer-coarse:min-h-11"
                          onClick={() => { if (shareUrlInput.current) void copy(shareFullUrl, shareUrlInput.current); }}>
                          {copiedLink?.copied ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
                          <span>{copiedLink?.copied ? "Copied" : "Copy link"}</span>
                        </Button>
                        <a href={shareFullUrl} target="_blank" rel="noopener noreferrer"
                          className={cn(buttonVariants({ variant: "ghost", size: "sm" }), "min-h-9 pointer-coarse:min-h-11")}>
                          <ExternalLink className="size-3.5" aria-hidden="true" />
                          <span>Open</span>
                        </a>
                        {copiedLink ? (
                          <p role="status" className={cn("setting-about basis-full", copiedLink.copied && "sr-only")}>
                            {copiedLink.copied ? "Link copied." : "Copy the selected link manually."}
                          </p>
                        ) : null}
                      </div>
                    </div>
                  ) : null}

                  {shareError ? <p role="alert" className="pb-3 text-sm text-error-text">{shareError}</p> : null}
                </div>
              ) : null}

              {/* Body: inline editor or read-only preview */}
              <p role="status" className={cn("px-4 pt-3 text-sm text-muted-foreground", !shareStatus && "sr-only")}>{shareStatus}</p>
              <div className={cn("grow px-5 py-6 md:px-8", (editing || selected.kind !== "markdown") && "flex flex-col p-4 md:px-4 md:py-4")}>
                {editing ? (
                  <textarea
                    ref={editor}
                    value={draft}
                    readOnly={saving}
                    onChange={(e) => setDraft(e.target.value)}
                    dir="auto"
                    spellCheck={selected.kind === "markdown"}
                    aria-label="Artifact content"
                    className="jarvis-field artifact-editor min-h-[24rem] grow"
                  />
                ) : selected.truncated || selected.binary ? (
                  <div className="space-y-3">
                    <p role="alert" className="text-sm text-error-text">
                      This file is too large, or isn’t text, so it can’t be shown, edited or shared here. Download it from Files.
                    </p>
                    {selected.share.mode !== "private" && (
                      <Button disabled={busy} variant="secondary" onClick={() => void saveShare("private")}>Make private</Button>
                    )}
                    {shareError && <p role="alert" className="text-sm text-error-text">{shareError}</p>}
                  </div>
                ) : selected.kind === "markdown" ? (
                  <div className="mx-auto max-w-[46rem]">
                    <ReplyContent content={selected.content} onExpandVisual={onExpandVisual} />
                  </div>
                ) : selected.kind === "html" ? (
                  <div className="flex grow flex-col gap-2">
                    <p className="setting-about">Preview. Scripts are off.</p>
                    <iframe
                      title={selected.share.title || selected.name}
                      sandbox=""
                      srcDoc={selected.content}
                      className="artifact-frame"
                    />
                  </div>
                ) : (
                  <div>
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
          ) : null}
        </div>
      </div>
      {deleteTarget ? (
        <WorkspaceActionDialog
          title={<>Delete “<bdi>{deleteTarget.share.title || deleteTarget.name}</bdi>”?</>}
          description={<>The workspace file <bdi>{deleteTarget.path}</bdi> will be permanently deleted and its share link will stop working.{editDirty ? " Unsaved edits will be lost." : ""}</>}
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
    </section>
  );
}
