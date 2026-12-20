import { useEffect, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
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
      <div className="mx-auto w-full max-w-[48rem] px-6 py-8 sm:py-12">
        <h2 className="font-display text-2xl font-semibold tracking-tight">Install CLI &amp; ACP</h2>
        <p className="mt-2 text-sm leading-6 text-muted-foreground">
          One installation connects your terminal and editor to your Jarvis account.
        </p>
        <ol aria-label="Installation steps" className="mt-7 grid gap-7">
          <Step number={1} heading="Choose your system">
            <div role="group" aria-label="Operating system" className="inline-flex rounded-xl border border-border bg-subtle p-1">
              {["macOS / Linux", "Windows"].map((label, index) => (
                <button
                  key={label}
                  type="button"
                  aria-pressed={windows === (index === 1)}
                  onClick={() => setWindows(index === 1)}
                  className="min-h-9 rounded-lg px-4 text-sm font-medium text-muted-foreground hover:text-foreground aria-pressed:bg-surface aria-pressed:text-foreground aria-pressed:shadow-sm"
                >
                  {label}
                </button>
              ))}
            </div>
          </Step>
          <Step number={2} heading={windows ? "Run in PowerShell" : "Run in your terminal"}>
            <InstallLine key={command} command={command} label="install command" />
            {!windows && <p className="mt-2">Follow any PATH instructions the installer prints.</p>}
          </Step>
          <Step number={3} heading="Connect your account">
            <p>Open a new terminal in your project folder and run the command below.
              The first time you sign in, follow the link and approve the matching code.</p>
            <InstallLine command="jarvis" label="terminal command" />
            <p className="mt-5">In an ACP editor, use this as the agent command.</p>
            <InstallLine command="jarvis acp" label="editor command" />
          </Step>
        </ol>
      </div>
    </section>
  );
}

function Step({ number, heading, children }: { number: number; heading: string; children: React.ReactNode }) {
  return (
    <li className="grid grid-cols-[auto_minmax(0,1fr)] gap-3 text-sm leading-6 text-muted-foreground">
      <span aria-hidden="true" className="grid size-7 place-items-center rounded-full bg-hover font-medium text-foreground">{number}</span>
      <div>
        <h3 className="mb-2 text-base font-semibold leading-7 text-foreground">{heading}</h3>
        {children}
      </div>
    </li>
  );
}

function InstallLine({ command, label }: { command: string; label: string }) {
  const { copied, copy, notice } = useReplyCopy(command, label);
  const code = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!notice || copied || !code.current) return;
    const range = document.createRange();
    range.selectNodeContents(code.current);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
  }, [notice, copied]);
  return (
    <>
      <div className="mt-2 flex items-start justify-between gap-3 rounded-xl border border-border bg-code-bg px-4 py-2">
        <code ref={code} className="min-w-0 select-all py-2 font-mono text-sm leading-5 whitespace-pre-wrap wrap-anywhere text-foreground" dir="ltr">{command}</code>
        <button type="button" aria-label={`Copy ${label}`} onClick={copy}
          className="inline-flex min-h-9 min-w-20 shrink-0 items-center justify-center gap-1.5 rounded-lg text-sm font-medium hover:bg-hover hover:text-foreground">
          {copied ? <><Check aria-hidden="true" className="size-4 text-ok" />Copied</> : <><Copy aria-hidden="true" className="size-4" />Copy</>}
        </button>
      </div>
      <span role="status" className={copied ? "sr-only" : "text-sm text-error-text"}>
        {notice && !copied ? "Clipboard unavailable. Copy the selected command manually." : notice}
      </span>
    </>
  );
}
