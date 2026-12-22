import { AudioLines, Brain, FolderOpen, Gauge, Globe, ShieldCheck } from "lucide-react";
import { ViewLink } from "@/components/ui/view-link";
import type { ActiveView, Profile } from "@/types";

/** The pages beside the chats, one row each, in the sidebar on a desktop and in its drawer elsewhere. */
export function PageNav({ profile, activeView, onChangeView }: {
  profile: Pick<Profile, "owner" | "local" | "sandbox">;
  activeView: ActiveView;
  onChangeView: (view: ActiveView) => void;
}) {
  const pages: [ActiveView, string, typeof Globe][] = [
    ...(profile.sandbox
      ? [["files", "Files", FolderOpen], ["sites", "Sites", Globe]] as [ActiveView, string, typeof Globe][]
      : []),
    ["memory", "Memory", Brain],
    ["voices", "Speech", AudioLines],
    ...(profile.owner && !profile.local
      ? [["whitelist", "Whitelist", ShieldCheck], ["usage", "Usage", Gauge]] as [ActiveView, string, typeof Globe][]
      : []),
  ];
  return (
    <nav aria-label="Pages" className="page-nav">
      {pages.map(([view, label, Icon]) => (
        <ViewLink key={view} view={view} active={activeView === view} onOpen={onChangeView}>
          <Icon aria-hidden="true" />
          {label}
        </ViewLink>
      ))}
    </nav>
  );
}
