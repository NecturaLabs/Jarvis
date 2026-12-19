import { useState } from "react";
import { Check, CodeXml, Copy, SquareTerminal } from "lucide-react";
import { useReplyCopy } from "@/components/ReplyActions";
import { API } from "@/lib/api";

const RUST_INSTALL = "cargo install --locked --git https://github.com/NecturaLabs/Jarvis.git --rev 02bf994285df5b38657a43e5b6b8417e960f643f jarvis-rs";

const SITE = typeof document === "undefined" ? "" :
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-install"]')?.content ?? "";

export function installCommand(origin: string, windows: boolean) {
  if (!/^https:\/\/[a-z0-9.-]+(:[0-9]+)?$/.test(origin)) return "";
  return windows
    ? `& ([scriptblock]::Create((Invoke-RestMethod -ErrorAction Stop -TimeoutSec 120 ${origin}/install.ps1)))`
    : `sh -c 'script=$(curl -fsSL --retry 2 --connect-timeout 15 --max-time 120 ${origin}/install.sh) && sh -c "$script"'`;
}

export const hasInstaller = Boolean(installCommand(SITE, false));

export function InstallClient({ origin = SITE, gateway = API }: { origin?: string; gateway?: string }) {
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
          This installs Jarvis for your terminal and editor, plus uv and Python 3.14 if needed.
          On Linux x64, allow about 20 MB to download and 65 MB on disk, excluding uv, Python and their caches.
          Voice packages download on first use. Linux voice needs PortAudio.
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
        <InstallLine key={command} command={command} />
        <p className="mt-3 text-[0.8125rem] leading-5 text-muted-foreground">
          Open the sign-in link and approve the code if it matches your terminal.
          If sign-in fails, use the <code>jarvis login</code> command the installer prints. Restart your editor after installation.
          If you only use ACP, run <code>jarvis update</code> to get updates.
        </p>
        <dl className="mt-9 divide-y divide-border border-t border-border text-sm">
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <SquareTerminal aria-hidden="true" className="size-4 text-muted-foreground" />
              Terminal
            </dt>
            <dd className="text-muted-foreground">
              Run <span className="font-mono text-[0.8125rem] text-foreground">jarvis</span> in your project folder.
            </dd>
          </div>
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <CodeXml aria-hidden="true" className="size-4 text-muted-foreground" />
              Editor (ACP)
            </dt>
            <dd><span className="font-mono text-[0.8125rem]">jarvis acp</span></dd>
          </div>
        </dl>
        {installCommand(gateway, false) && (
          <div className="mt-4 border-t border-border pt-6">
            <h3 className="text-sm font-semibold">Experimental Rust CLI</h3>
            <p className="mt-2 text-[0.8125rem] leading-5 text-muted-foreground">
              Build <code>jarvis-rs</code> alongside <code>jarvis</code> with Rust 1.95 or newer,
              Cargo and a native compiler. Both clients share settings and sign-in.
            </p>
            <InstallLine command={RUST_INSTALL} label="Rust install command" />
            <p className="mt-3 text-[0.8125rem] leading-5 text-muted-foreground [overflow-wrap:anywhere]">
              If you’re signed out, run <code>jarvis-rs login --server {gateway}</code>.
              Start with <code>jarvis-rs</code> or <code>jarvis-rs acp</code>.
            </p>
          </div>
        )}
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
