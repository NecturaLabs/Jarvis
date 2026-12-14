import { useState } from "react";
import { Check, CodeXml, Copy, SquareTerminal } from "lucide-react";
import { useReplyCopy } from "@/components/ReplyActions";

const SITE = typeof document === "undefined" ? "" :
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-install"]')?.content ?? "";

export function installCommand(origin: string, windows: boolean) {
  if (!/^https:\/\/[a-z0-9.-]+(:[0-9]+)?$/.test(origin)) return "";
  return windows ? "irm " + origin + "/install.ps1 | iex" : "curl -fsSL " + origin + "/install.sh | sh";
}

export const hasInstaller = Boolean(installCommand(SITE, false));

export function InstallClient({ origin = SITE }: { origin?: string }) {
  const [windows, setWindows] = useState(() =>
    typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent)
  );
  const command = installCommand(origin, windows);
  if (!command) return null;
  return (
    <section aria-label="Install CLI & ACP" className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="mx-auto w-full max-w-[43rem] px-6 pb-12 pt-[clamp(2.5rem,13dvh,9rem)]">
        <img src="/mark.svg" width={44} height={44} alt="" className="mb-5" />
        <h2 className="font-display text-[1.75rem] font-semibold leading-tight tracking-[-0.03em]">
          Install CLI &amp; ACP
        </h2>
        <p className="mt-2 text-[0.9375rem] leading-6 text-muted-foreground">
          One installation connects your terminal and editor to this Jarvis account.
        </p>

        <div className="mt-8 flex items-center justify-between gap-4">
          <h3 className="text-sm font-semibold">{windows ? "Run in PowerShell" : "Run in your terminal"}</h3>
          <div role="group" aria-label="Operating system" className="inline-flex gap-0.5 rounded-lg border border-border bg-subtle p-0.5">
            {["macOS / Linux", "Windows"].map((label, index) => (
              <button
                key={label}
                type="button"
                aria-pressed={windows === (index === 1)}
                onClick={() => setWindows(index === 1)}
                className="min-h-8 rounded-md px-3 text-xs font-semibold text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring aria-pressed:bg-elevated aria-pressed:text-foreground aria-pressed:shadow-xs"
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        <CommandLine key={command} label="install" command={command} />
        <p className="mt-3 text-[0.8125rem] leading-5 text-muted-foreground">
          On first sign-in, open the link and approve the code if it matches your terminal.
        </p>
        <dl className="mt-9 divide-y divide-border border-t border-border text-sm">
          <div className="grid grid-cols-[1fr_15rem] items-center gap-4 py-3">
            <dt className="inline-flex items-center gap-2 font-medium">
              <SquareTerminal aria-hidden="true" className="size-4 text-muted-foreground" />
              Terminal
            </dt>
            <dd><CommandLine label="CLI" command="jarvis" /></dd>
          </div>
          <div className="grid grid-cols-[1fr_15rem] items-center gap-4 py-3">
            <dt className="inline-flex items-center gap-2 font-medium">
              <CodeXml aria-hidden="true" className="size-4 text-muted-foreground" />
              Editor (ACP)
            </dt>
            <dd><CommandLine label="ACP" command="jarvis acp" /></dd>
          </div>
        </dl>
      </div>
    </section>
  );
}

function CommandLine({ command, label }: { command: string; label: "install" | "CLI" | "ACP" }) {
  const setup = label === "install";
  const { copied, copy, notice } = useReplyCopy(command, setup ? "Install command" : label + " command");
  return (
    <>
      <button
        type="button"
        aria-label={"Copy " + label + " command"}
        onClick={copy}
        className={
          "group flex w-full items-center justify-between gap-3 border text-left transition-colors hover:border-border-strong hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring active:bg-active " +
          (setup ? "mt-3 min-h-14 rounded-xl border-border bg-code-bg px-4 py-3" : "min-h-10 rounded-lg border-transparent px-3")
        }
      >
        <code className="min-w-0 select-text overflow-x-auto whitespace-nowrap font-mono text-[0.84375rem] leading-5 text-foreground" dir="ltr">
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
