import { useState } from "react";
import { Check, CodeXml, Copy, SquareTerminal } from "lucide-react";
import { useReplyCopy } from "@/components/ReplyActions";
import { API } from "@/lib/api";

const SITE = typeof document === "undefined" ? "" :
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-install"]')?.content ?? "";

function isHttpsOrigin(value: string) {
  return /^https:\/\/[a-z0-9.-]+(:[0-9]+)?$/.test(value);
}

export function installCommand(origin: string, windows: boolean) {
  if (!isHttpsOrigin(origin)) return "";
  return windows
    ? `& ([scriptblock]::Create((Invoke-RestMethod -MaximumRedirection 0 -ErrorAction Stop ${origin}/install.ps1)))`
    : `sh -c 'script=$(curl --disable -fsSL --proto "=https" ${origin}/install.sh) && sh -c "$script"'`;
}

export const hasInstaller = isHttpsOrigin(SITE) && isHttpsOrigin(API);

export function InstallClient({ origin = SITE, gateway = API }: { origin?: string; gateway?: string }) {
  const [windows, setWindows] = useState(() =>
    typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent),
  );
  const command = installCommand(origin, windows);
  if (!command || !isHttpsOrigin(gateway)) return null;
  return (
    <section aria-label="Install CLI & ACP" className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="mx-auto w-full max-w-[43rem] px-6 pb-12 pt-[clamp(2.5rem,13dvh,9rem)]">
        <img src="/mark.svg" width={44} height={44} alt="" className="mb-5" />
        <h2 className="font-display text-[1.75rem] font-semibold leading-tight tracking-[-0.03em]">
          Install CLI &amp; ACP
        </h2>
        <p className="mt-2 text-[0.9375rem] leading-6 text-muted-foreground">
          Install Jarvis for your terminal and editor. Choose your system and run the command in {windows ? "PowerShell" : "your terminal"}.
        </p>

        <div role="group" aria-label="Operating system" className="mt-7 inline-flex rounded-lg bg-hover p-1">
          {["macOS / Linux", "Windows"].map((label, index) => (
            <button
              key={label}
              type="button"
              aria-pressed={windows === (index === 1)}
              onClick={() => setWindows(index === 1)}
              className="min-h-9 rounded-md px-3 text-sm font-medium text-muted-foreground hover:text-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-sm"
            >
              {label}
            </button>
          ))}
        </div>
        <InstallLine key={command} command={command} />
        <p className="mt-3 text-sm leading-6 text-muted-foreground">
          {!windows && "Follow any PATH instructions the installer prints. "}
          Open a new terminal and run <code className="text-foreground">jarvis</code> in your project folder.
          The first time you run it, follow the link and approve the matching code.
        </p>

        <dl className="mt-9 divide-y divide-border border-t border-border text-sm">
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <SquareTerminal aria-hidden="true" className="size-4 text-muted-foreground" />
              Terminal
            </dt>
            <dd className="text-muted-foreground">
              <code className="text-foreground">jarvis</code>
            </dd>
          </div>
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <CodeXml aria-hidden="true" className="size-4 text-muted-foreground" />
              Editor (ACP)
            </dt>
            <dd><code>jarvis acp</code></dd>
          </div>
        </dl>
      </div>
    </section>
  );
}

function InstallLine({ command, label = "install command" }: { command: string; label?: string }) {
  const { copied, copy, notice } = useReplyCopy(command, label);
  return (
    <>
      <button
        type="button"
        aria-label={`Copy ${label}`}
        onClick={copy}
        className="group mt-3 flex min-h-14 w-full items-center justify-between gap-3 rounded-xl border border-border bg-code-bg px-4 py-3 text-left transition-colors hover:border-border-strong hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring active:bg-active"
      >
        <code className="min-w-0 whitespace-pre-wrap wrap-anywhere text-left font-mono text-[0.84375rem] leading-5 text-foreground" dir="ltr">
          {command}
        </code>
        <span aria-hidden="true" className="inline-flex min-w-18 shrink-0 items-center justify-center gap-1.5 text-xs font-medium text-muted-foreground group-hover:text-foreground">
          {copied ? <><Check className="size-4 text-ok" />Copied</> : <><Copy className="size-4" />Copy</>}
        </span>
      </button>
      <span role="status" className={copied ? "sr-only" : "text-xs text-error-text"}>
        {notice && !copied ? "Clipboard unavailable. Select the command to copy it." : notice}
      </span>
    </>
  );
}
