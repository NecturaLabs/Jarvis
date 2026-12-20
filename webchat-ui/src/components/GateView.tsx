import * as React from "react";
import { Accessibility, Contrast, Moon, Sun } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { API } from "@/lib/api";
import { failureText } from "@/lib/connection";
import type { ThemeMode } from "@/types";

export type GateMode = "signin" | "terms" | "maintenance" | "error";

interface GateViewProps {
  mode: GateMode;
  title: string;
  copy: string;
  isLocal: boolean;
  loginProviders?: { discord?: boolean; google?: boolean };
  statusState: "up" | "partial" | "down" | "unknown";
  statusDetail: string;
  theme: ThemeMode;
  onCycleTheme: () => void;
  onOpenAccessibility: () => void;
  onAcceptTerms: () => Promise<void>;
  retrying?: boolean;
  onRetry: () => void;
}

const THEME_LABEL: Record<ThemeMode, string> = {
  system: "Theme: System",
  dark: "Theme: Dark",
  light: "Theme: Light",
};

export function GateView({
  mode,
  title,
  copy,
  isLocal,
  loginProviders,
  statusState,
  statusDetail,
  theme,
  onCycleTheme,
  onOpenAccessibility,
  onAcceptTerms,
  retrying,
  onRetry,
}: GateViewProps) {
  const [checked, setChecked] = React.useState(false);
  const [submitting, setSubmitting] = React.useState(false);
  const [termsError, setTermsError] = React.useState("");
  const submittingRef = React.useRef(false);
  const unavailable = mode === "maintenance";
  const offline = unavailable && typeof navigator !== "undefined" && !navigator.onLine;

  const ThemeIcon = theme === "dark" ? Moon : theme === "light" ? Sun : Contrast;
  const dotClass =
    statusState === "up"
      ? "bg-ok"
      : statusState === "partial"
        ? "bg-warn"
        : statusState === "down"
          ? "bg-error-text"
          : "bg-border-strong";

  const handleTermsSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!checked || submittingRef.current) return;
    submittingRef.current = true;
    setSubmitting(true);
    setTermsError("");
    try {
      await onAcceptTerms();
    } catch (err) {
      setTermsError(failureText(err, "Couldn’t record your acceptance.", "Couldn’t reach Jarvis to record your acceptance."));
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <div className="grid h-dvh grid-rows-[auto_minmax(0,1fr)] bg-background text-foreground">
      <header className="flex min-h-12 items-center justify-between gap-3 px-3 pt-[max(0.35rem,env(safe-area-inset-top))] pb-1.5 sm:min-h-14 sm:px-5 sm:py-2">
        <a
          href="/"
          className="inline-flex min-h-9 items-center gap-2 font-display text-[0.98rem] font-semibold tracking-[-0.02em] text-foreground no-underline"
        >
          <img src="/mark.svg" alt="" width={26} height={26} className="block shrink-0" />
          <span translate="no">Jarvis</span>
        </a>
        <div className="flex items-center gap-1">
          {isLocal ? <Badge variant="accent">Local preview</Badge> : null}
          <Button
            variant="ghost"
            size="icon"
            onClick={onOpenAccessibility}
            aria-label="Accessibility options"
            title="Accessibility options"
            className="hit-expand"
          >
            <Accessibility className="size-4" aria-hidden="true" />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            onClick={onCycleTheme}
            aria-label={THEME_LABEL[theme]}
            title={THEME_LABEL[theme]}
            className="hit-expand"
          >
            <ThemeIcon className="size-4" aria-hidden="true" />
          </Button>
        </div>
      </header>

      <main
        id="main"
        tabIndex={-1}
        className="flex min-h-0 flex-col overflow-y-auto overscroll-contain border-border bg-surface pb-[env(safe-area-inset-bottom)] sm:mx-2.5 sm:mb-2.5 sm:rounded-2xl sm:border"
      >
        <section className="gate-stage m-auto flex w-full max-w-[33rem] flex-col items-center gap-3 px-5 py-6 text-center sm:gap-3.5 sm:py-10">
          <img src="/mark.svg" alt="" width={48} height={48} className="gate-mark block shrink-0 sm:size-14" />
          <h1 className="font-display text-[1.75rem] font-semibold tracking-[-0.03em] text-foreground sm:text-4xl">
            {offline ? "You’re offline" : unavailable ? "Couldn’t connect to Jarvis" : title}
          </h1>
          <p className="max-w-[40ch] text-[0.9375rem] leading-relaxed text-muted-foreground sm:text-[0.975rem]">{offline ? "Check your internet connection and try again." : unavailable ? "Check your connection or try again in a moment." : copy}</p>

          {mode === "signin" || mode === "terms" ? (
            <p
              role="status"
              className="inline-flex items-center gap-2 rounded-full border border-border bg-subtle px-3.5 py-1.5 text-xs font-medium text-muted-foreground"
            >
              <span className={`size-2 shrink-0 rounded-full ${dotClass}`} aria-hidden="true" />
              <span>{statusDetail}</span>
            </p>
          ) : null}

          {mode === "signin" ? (
            <>
              <div className="mt-2 flex flex-wrap items-center justify-center gap-3">
                {loginProviders?.discord !== false ? (
                  <a
                    href={`${API}/auth/start`}
                    className="inline-flex h-11 w-[198px] items-center justify-center gap-2 whitespace-nowrap rounded-full bg-primary px-3 text-[0.825rem] font-semibold text-primary-foreground no-underline transition-[color,background-color,transform] duration-150 hover:bg-primary-hover motion-safe:active:scale-[0.985] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                  >
                    <svg aria-hidden="true" width={16} height={16} viewBox="0 0 24 24" className="shrink-0">
                      <path
                        fill="currentColor"
                        d="M20.32 4.37a19.8 19.8 0 0 0-4.89-1.52.07.07 0 0 0-.08.04c-.21.37-.44.86-.61 1.24a18.27 18.27 0 0 0-5.49 0c-.17-.39-.41-.87-.62-1.24a.08.08 0 0 0-.08-.04A19.74 19.74 0 0 0 3.67 4.37a.07.07 0 0 0-.03.03C.53 9.05-.32 13.58.1 18.06a.08.08 0 0 0 .03.06 19.9 19.9 0 0 0 5.99 3.03.08.08 0 0 0 .08-.03c.46-.63.87-1.3 1.22-2a.08.08 0 0 0-.04-.11 13.1 13.1 0 0 1-1.87-.89.08.08 0 0 1-.01-.13c.13-.09.25-.19.37-.29a.07.07 0 0 1 .08-.01c3.93 1.79 8.18 1.79 12.06 0a.07.07 0 0 1 .08.01c.12.1.24.2.37.29a.08.08 0 0 1-.01.13c-.6.35-1.22.65-1.87.89a.08.08 0 0 0-.04.11c.36.7.77 1.37 1.22 2a.08.08 0 0 0 .08.03 19.83 19.83 0 0 0 6-3.03.08.08 0 0 0 .03-.06c.5-5.18-.84-9.68-3.55-13.66a.06.06 0 0 0-.03-.03ZM8.02 15.33c-1.18 0-2.16-1.08-2.16-2.42 0-1.33.96-2.42 2.16-2.42 1.21 0 2.18 1.1 2.16 2.42 0 1.34-.96 2.42-2.16 2.42Zm7.97 0c-1.18 0-2.16-1.08-2.16-2.42 0-1.33.96-2.42 2.16-2.42 1.21 0 2.18 1.1 2.16 2.42 0 1.34-.95 2.42-2.16 2.42Z"
                      />
                    </svg>
                    <span>Continue with Discord</span>
                  </a>
                ) : null}

                {loginProviders?.google ? (
                  <a
                    href={`${API}/auth/google/start`}
                    aria-label="Sign in with Google"
                    className="inline-flex h-11 w-[198px] items-center justify-center rounded-full transition-[opacity,transform] duration-150 hover:opacity-90 motion-safe:active:scale-[0.985] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                  >
                    <img
                      src="/google-signin.png"
                      alt="Sign in with Google"
                      width={198}
                      height={44}
                      className="block h-11 w-[198px] rounded-full"
                    />
                  </a>
                ) : null}
              </div>

              <div className="mt-4 flex w-full max-w-96 flex-col items-center gap-1.5 border-t border-border pt-4 sm:mt-5 sm:gap-2 sm:pt-5">
                <ul
                  aria-label="Pilot overview"
                  className="flex flex-wrap items-center justify-center gap-x-2 gap-y-1.5 text-xs text-muted-foreground"
                >
                  <li className="rounded-full border border-border bg-subtle px-2.5 py-0.5">
                    Local model
                  </li>
                  <li className="rounded-full border border-border bg-subtle px-2.5 py-0.5">
                    Isolated profile
                  </li>
                  <li className="rounded-full border border-border bg-subtle px-2.5 py-0.5">
                    Voice and coding
                  </li>
                </ul>
                <a
                  href="/terms"
                  className="inline-link inline-flex min-h-11 items-center rounded-md px-3 text-xs font-medium text-accent-text hover:underline md:min-h-8"
                >
                  Terms of use
                </a>
              </div>
            </>
          ) : null}

          {mode === "terms" ? (
            <form
              onSubmit={handleTermsSubmit}
              className="mt-2 grid w-full gap-4 rounded-2xl border border-border bg-subtle p-5 text-left"
            >
              <ul className="grid list-disc gap-2 pl-5 text-sm text-muted-foreground">
                <li>
                  Everything you type or say here, Jarvis’s replies and the steps it takes are
                  recorded in your profile.
                </li>
                <li>Your voice recordings and the replies Jarvis speaks to you are kept too.</li>
                <li>
                  The person who runs this pilot can read them to fix and improve Jarvis. They are
                  not sold or published.
                </li>
              </ul>
              <p className="text-sm">
                <a
                  href="/terms"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-link inline-flex min-h-11 items-center font-medium text-accent-text hover:underline sm:min-h-8"
                >
                  Read the full terms of use
                </a>
              </p>
              <label
                htmlFor="terms-agree"
                className="flex min-h-11 cursor-pointer items-start gap-3 py-1 text-sm text-foreground"
              >
                <Checkbox
                  id="terms-agree"
                  checked={checked}
                  onCheckedChange={(v) => setChecked(v === true)}
                  required
                  disabled={submitting}
                  className="mt-0.5"
                />
                <span>I have read the terms of use and agree to them.</span>
              </label>
              {termsError ? <p role="alert" className="text-sm text-error-text">{termsError}</p> : null}
              <div>
                <Button type="submit" disabled={!checked || submitting} className="min-h-11 w-full sm:min-h-10 sm:w-auto">
                  {submitting ? "Continuing…" : termsError ? "Try again" : "Agree and continue"}
                </Button>
              </div>
            </form>
          ) : null}

          {mode === "error" || unavailable ? (
            <Button onClick={onRetry} disabled={retrying} className="mt-2">
              {retrying ? "Connecting…" : "Try again"}
            </Button>
          ) : null}
        </section>
      </main>
    </div>
  );
}
