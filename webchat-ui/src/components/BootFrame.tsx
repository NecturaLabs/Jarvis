import * as React from "react";
import { ArrowLeft, AudioLines, Mic, Plus, Search } from "lucide-react";
import { InstallClient, hasInstaller, onDesktop } from "@/components/InstallClient";
import { HomeGreeting, HomePanels } from "@/components/ChatHome";
import { Header } from "@/components/Header";
import { Sidebar } from "@/components/Sidebar";
import {
  ActionsSkeleton, Bar, ChatThreadSkeleton, DocumentSkeleton, FilesListSkeleton, MemoryListSkeleton, SitesSkeleton, UsageSkeleton,
  VoicesSkeleton, WhitelistSkeleton, useBooting,
} from "@/components/ui/skeleton";
import { buttonVariants } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { type Shape, readShape } from "@/lib/shape";
import { cn } from "@/lib/utils";
import { VIEW_NAMES, allowedView, readDestination } from "@/lib/workspaceState";

const noop = () => {};

function Content({ view, item, folder, speech }: ReturnType<typeof readDestination> & { speech?: boolean }) {
  if (view === "install") return <InstallClient />;
  if (view === "files" || view === "artifacts") {
    const artifacts = view === "artifacts";
    const parts = artifacts ? ["Artifacts"] : folder.split("/").filter(Boolean);
    return (
      <section data-split={item ? true : undefined} className="files-page flex min-h-0 flex-1 flex-col overflow-hidden">
        {parts.length ? (
          <div className={cn("file-path flex min-w-0 shrink-0 items-center gap-0.5 text-sm", item && "max-md:hidden")}>
            {["My files", ...parts].map((part, index) => (
              <React.Fragment key={index}>
                {index ? <span className="shrink-0 text-muted-foreground">/</span> : null}
                <span className={cn("flex min-h-8 items-center px-2 py-1 pointer-coarse:min-h-11", index === parts.length ? "font-semibold" : "text-muted-foreground")}>{part}</span>
              </React.Fragment>
            ))}
          </div>
        ) : null}
        <div className={cn("flex min-h-0 flex-1", item && "md:grid md:grid-cols-[minmax(17rem,34%)_minmax(0,1fr)]")}>
          <div className={cn("folder-pane min-h-0 min-w-0 flex-1 overflow-hidden", item && "hidden border-e border-border md:block")}>
            <FilesListSkeleton artifacts={artifacts} inFolder={!artifacts && parts.length > 0} />
          </div>
          {item ? (
            <div className="file-detail flex min-h-0 min-w-0 flex-1 flex-col bg-surface">
              <div className="file-heading flex min-w-0 shrink-0 items-center gap-1.5 px-2 py-1.5">
                <span className={cn(buttonVariants({ variant: "ghost", size: "icon" }), "text-accent-text")}><ArrowLeft className="size-4" /></span>
                <div className="min-w-0 flex-1 pe-2">
                  {artifacts ? <p className="text-sm font-medium"><Bar className="w-48 max-w-full" /></p>
                    : <strong className="block truncate font-mono text-[0.84rem] font-medium">{item}</strong>}
                  <small className="block text-xs"><Bar className="w-14" /></small>
                </div>
              </div>
              <DocumentSkeleton label="Opening file" />
            </div>
          ) : null}
        </div>
      </section>
    );
  }
  if (view === "sites") return <div className="page-column pb-10"><SitesSkeleton /></div>;
  if (view === "usage") return <div className="page-column pb-10"><UsageSkeleton /></div>;
  if (view === "voices") return <div className="page-column grid gap-4">
    {speech ? <div className="flex min-h-12 items-center justify-between gap-4">
      <span className="grid gap-0.5">
        <strong className="text-base font-semibold">Speak replies</strong>
        <span className="text-sm text-muted-foreground">Read new replies aloud on this device.</span>
      </span>
      <Switch tabIndex={-1} />
    </div> : null}
    <VoicesSkeleton />
  </div>;
  if (view === "memory") {
    return <>
      <div className="page-column shrink-0 pb-0"><SearchBox className="min-h-9.5 flex-1 rounded-lg ps-3 md:pointer-fine:min-h-9" words="Search memories…" /></div>
      <div className="page-column grid gap-6 pt-4 pb-8"><MemoryListSkeleton /></div>
    </>;
  }
  if (view === "whitelist") {
    return <section className="people-view flex min-h-0 flex-1 flex-col">
      <div className="people-content page-column grid grid-cols-1 gap-6">
        <div className="people-toolbar"><label className="flex flex-1"><SearchBox className="min-h-10 flex-1 rounded-lg px-3" words="Search" /></label></div>
        <WhitelistSkeleton />
      </div>
    </section>;
  }
  return null;
}

function SearchBox({ className, words }: { className: string; words: string }) {
  return (
    <div className={cn("composer-field flex min-w-0 items-center gap-2 border text-base text-muted-foreground sm:text-sm pointer-coarse:min-h-11", className)}>
      <Search className="size-4 shrink-0" />{words}
    </div>
  );
}

/** The message box, with nothing written in it yet. */
function MessageBox({ shape, home }: { shape: Shape; home: boolean }) {
  const control = "composer-control inline-grid size-9 shrink-0 place-items-center rounded-full border";
  return (
    <div className={cn("chat-dock mx-auto w-full max-w-[49.5rem]", home ? "pt-1" : "px-3.5 pt-1.5 pb-2 md:px-7 md:pb-3.5")}>
      <div className="composer-field chat-composer border shadow-field">
        <div className="composer-row flex min-w-0 items-end gap-1.5">
          {shape.vision ? <button type="button" className={control}><Plus className="size-5" /></button> : null}
          <span className="composer-textarea min-w-0 flex-1 text-[1.0625rem] leading-snug"><Bar className="w-32" /></span>
          {shape.speech ? <div className="composer-tools flex shrink-0 items-center gap-1">
            <button type="button" className={control}><Mic className="size-5" /></button>
            {shape.hands_free ? <button type="button" className={control}><AudioLines className="size-5" /></button> : null}
          </div> : null}
        </div>
      </div>
      <div className={cn("flex items-center justify-between px-1 text-xs max-md:hidden md:min-h-9.5", home ? "mt-2.5" : "mt-1.5")}>
        <span className="max-lg:hidden"><Bar className="w-64" /></span><span className="ml-auto"><Bar className="w-14" /></span>
      </div>
    </div>
  );
}

function ChatContent({ shape, thread }: { shape: Shape; thread: boolean }) {
  const [phone] = React.useState(() => window.matchMedia("(max-width: 767px)").matches);
  if (thread) {
    return <>
      <div className="min-h-0 flex-1 overflow-hidden px-3.5 py-4 md:px-7 md:py-5"><ChatThreadSkeleton /></div>
      <MessageBox shape={shape} home={false} />
    </>;
  }
  const panels = <HomePanels recent={[]} placeholder={shape.chats} onChat={noop} onShortcut={noop} sandbox={Boolean(shape.sandbox)} local={Boolean(shape.local)} compact={phone} />;
  return phone ? <>
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div className="empty-chat-stage mx-auto flex min-h-full w-full max-w-[36rem] shrink-0 flex-col px-3.5 pt-4 pb-1">
        <div className="my-auto grid justify-items-center"><HomeGreeting name={null} placeholder /></div>
        {panels}
      </div>
    </div>
    <div className="bg-surface pt-1"><MessageBox shape={shape} home={false} /></div>
  </> : (
    <div className="empty-chat-stage mx-auto flex min-h-0 w-full max-w-[48rem] flex-1 flex-col items-center justify-start gap-6 overflow-hidden px-3 pb-6 pt-[clamp(1.5rem,24dvh,18rem)] md:px-6 md:pb-[10dvh]">
      <HomeGreeting name={null} placeholder />
      <MessageBox shape={shape} home />
      {panels}
    </div>
  );
}

/** A refresh, before the server says whose page it is: the sidebar, the heading and the page's own bars as they will
    be, and placeholders for what has to be loaded. A browser that has not been here before gets the plain frame. */
export function BootFrame({ sidebarHidden = false }: { sidebarHidden?: boolean }) {
  useBooting();
  const [shape] = React.useState(readShape);
  const url = new URL(location.href);
  const asked = readDestination(url);
  const installer = hasInstaller && onDesktop().matches;
  const view = allowedView(asked.view, shape ?? {}, installer);
  const to = view === asked.view ? asked : { view, item: "", folder: "" };
  const chat = to.view === "chat";
  const thread = url.searchParams.get("chat");
  return <>
    <p role="status" className="sr-only">Loading Jarvis Chat</p>
    <div aria-busy="true" inert data-alone={sidebarHidden || undefined}
      className="grid h-dvh grid-cols-[minmax(0,1fr)] bg-background text-foreground lg:grid-cols-[15.75rem_minmax(0,1fr)] lg:data-alone:grid-cols-[minmax(0,1fr)]">
      {shape ? (
        <Sidebar profile={{ owner: shape.owner, local: shape.local, sandbox: shape.sandbox, subject: null, name: null }} placeholder={shape.chats ?? 0} activeView={to.view === "artifacts" ? "files" : to.view} installer={installer}
          chats={[]} busy drawerOpen={false} hidden={sidebarHidden} onChangeView={noop} onHide={noop} onCloseDrawer={noop} onNewChat={noop}
          onOpenChat={noop} onRequestRenameChat={noop} onRequestDeleteChats={noop} onOpenSettings={noop} />
      ) : <aside className={cn("hidden lg:block", sidebarHidden && "lg:hidden")} />}
      <main id="main" className="flex min-h-0 min-w-0 flex-col overflow-clip bg-surface lg:not-in-data-alone:border-s lg:not-in-data-alone:border-border">
        {shape ? <>
          <Header heading={thread && chat ? "" : VIEW_NAMES[to.view]} pageActionsRef={null} actions={<ActionsSkeleton view={to.view} className={to.view === "files" && to.item ? "max-md:hidden" : undefined} />} inChat={chat}
            wide={Boolean(to.item)} drawerOpen={false} sidebarHidden={sidebarHidden} onToggleDrawer={noop} onOpenOptions={noop}
            onNewChat={thread ? noop : undefined} />
          {chat ? <ChatContent shape={shape} thread={Boolean(thread)} /> : <Content {...to} speech={shape.speech} />}
        </> : null}
      </main>
    </div>
  </>;
}
