import { useState } from "react";
import { ChevronRight, SquareTerminal } from "lucide-react";
import { ReplyActions, useReplyCopy } from "@/components/ReplyActions";
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger,
} from "@/components/ui/dialog";
import { API } from "@/lib/api";

export const INSTALL = 'uv tool install --python 3.14 "jarvis @ https://github.com/NecturaLabs/Jarvis/archive/refs/heads/dev.zip#subdirectory=packages/jarvis"';

// The gateway can be on a different origin. Only put a shell-safe origin on the clipboard.
export function loginCommand(gateway: string) {
  const login = "jarvis login";
  try {
    const url = new URL(gateway);
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    if (url.protocol !== "https:" && !(local && url.protocol === "http:")) return login;
    if (!/^[a-z0-9.-]+$/.test(url.hostname) && url.hostname !== "[::1]") return login;
    return login + " --server " + url.origin;
  } catch {
    return login;
  }
}

function Command({ label, text }: { label: string; text: string }) {
  const { copied, copy, notice } = useReplyCopy(text, label);
  return (
    <div>
      <div className="flex items-start gap-2 rounded-lg border border-border bg-subtle p-1">
        <code dir="ltr" className="min-w-0 flex-1 select-all py-2 pl-2 text-xs leading-5 text-foreground [overflow-wrap:anywhere]">
          {text}
        </code>
        <ReplyActions label={label} copied={copied} onCopy={copy} copyLabel={"Copy " + label} />
      </div>
      <span role="status" className={copied ? "sr-only" : "text-xs text-error-text"}>{notice}</span>
    </div>
  );
}

export function InstallSteps({ gateway }: { gateway: string }) {
  return (
    <ol className="grid list-decimal gap-5 pl-5 text-sm text-muted-foreground marker:font-semibold marker:text-foreground">
      <li className="space-y-2 pl-1">
        <h3 className="font-semibold text-foreground">Install the client</h3>
        <p>
          Install <a className="text-foreground underline underline-offset-2" href="https://docs.astral.sh/uv/getting-started/installation/" target="_blank" rel="noreferrer">uv</a>,
          then run this in your terminal for the development build.
        </p>
        <Command label="install command" text={INSTALL} />
      </li>
      <li className="space-y-2 pl-1">
        <h3 className="font-semibold text-foreground">Sign in on this computer</h3>
        <Command label="login command" text={loginCommand(gateway)} />
        <p>Open the link and select Allow if the browser code matches your terminal.</p>
      </li>
      <li className="space-y-2 pl-1">
        <h3 className="font-semibold text-foreground">Start a terminal chat</h3>
        <p>Run this in your project folder. Trust the folder to enable local tools.</p>
        <Command label="CLI command" text="jarvis" />
      </li>
      <li className="space-y-2 pl-1">
        <h3 className="font-semibold text-foreground">Connect an editor with ACP</h3>
        <p>Add a local stdio agent with command <code>jarvis</code> and one argument, <code>acp</code>.</p>
        <Command label="ACP command" text="jarvis acp" />
      </li>
    </ol>
  );
}

export function InstallClient() {
  const [open, setOpen] = useState(false);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger
        aria-haspopup="dialog"
        className="mx-auto mt-auto inline-flex min-h-11 shrink-0 items-center gap-2 rounded-lg px-3 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
      >
        <SquareTerminal className="size-4" aria-hidden="true" />
        Install CLI &amp; ACP
        <ChevronRight className="size-3.5" aria-hidden="true" />
      </DialogTrigger>
      <DialogContent className="sm:w-[min(36rem,calc(100%-2rem))]">
        <DialogHeader>
          <DialogTitle>Install Jarvis</DialogTitle>
          <DialogDescription>The terminal and your editor share one installation and sign-in.</DialogDescription>
        </DialogHeader>
        <div className="min-h-0 overflow-y-auto overscroll-contain pr-1">
          {open && <InstallSteps gateway={API || window.location.origin} />}
        </div>
      </DialogContent>
    </Dialog>
  );
}
