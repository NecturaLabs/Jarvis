import { Check, CodeXml, Copy, SquareTerminal } from "lucide-react";
import { useReplyCopy } from "@/components/ReplyActions";
import { API } from "@/lib/api";

const RUST_INSTALL = "cargo install --locked --git https://github.com/NecturaLabs/Jarvis.git --rev 02bf994285df5b38657a43e5b6b8417e960f643f jarvis-rs";

const SITE = typeof document === "undefined" ? "" :
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-install"]')?.content ?? "";

function isHttpsOrigin(value: string) {
  return /^https:\/\/[a-z0-9.-]+(:[0-9]+)?$/.test(value);
}

export function loginCommand(gateway: string) {
  return isHttpsOrigin(gateway) ? `jarvis-rs login --server ${gateway}` : "";
}

export const hasInstaller = isHttpsOrigin(SITE) && isHttpsOrigin(API);

export function InstallClient({ origin = SITE, gateway = API }: { origin?: string; gateway?: string }) {
  const login = loginCommand(gateway);
  if (!isHttpsOrigin(origin) || !login) return null;
  return (
    <section aria-label="Install CLI & ACP" className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="mx-auto w-full max-w-[43rem] px-6 pb-12 pt-[clamp(2.5rem,13dvh,9rem)]">
        <img src="/mark.svg" width={44} height={44} alt="" className="mb-5" />
        <h2 className="font-display text-[1.75rem] font-semibold leading-tight tracking-[-0.03em]">
          Install CLI &amp; ACP
        </h2>
        <p className="mt-2 text-[0.9375rem] leading-6 text-muted-foreground">
          Build and install <code>jarvis-rs</code> for your terminal and editor with Rust 1.95 or newer,
          Cargo and a native compiler.
        </p>

        <h3 className="mt-8 text-sm font-semibold">Run in your terminal</h3>
        <InstallLine command={RUST_INSTALL} label="install command" />

        <h3 className="mt-6 text-sm font-semibold">Sign in</h3>
        <InstallLine command={login} label="sign-in command" />
        <p className="mt-3 text-[0.8125rem] leading-5 text-muted-foreground">
          Open the sign-in link and approve the code if it matches your terminal.
          Restart your editor after installation.
        </p>

        <dl className="mt-9 divide-y divide-border border-t border-border text-sm">
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <SquareTerminal aria-hidden="true" className="size-4 text-muted-foreground" />
              Terminal
            </dt>
            <dd className="text-muted-foreground">
              Run <span className="font-mono text-[0.8125rem] text-foreground">jarvis-rs</span> in your project folder.
            </dd>
          </div>
          <div className="grid grid-cols-[9rem_1fr] items-center gap-4 py-4">
            <dt className="inline-flex items-center gap-2 font-medium">
              <CodeXml aria-hidden="true" className="size-4 text-muted-foreground" />
              Editor (ACP)
            </dt>
            <dd><span className="font-mono text-[0.8125rem]">jarvis-rs acp</span></dd>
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
