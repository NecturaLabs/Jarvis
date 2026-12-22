import * as React from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ConfirmAction } from "@/components/ui/confirm-action";
import { SettingsRowsSkeleton } from "@/components/ui/skeleton";
import { LoadError } from "@/components/ui/load-error";
import { call } from "@/lib/api";
import { useRefreshable, useVisibleClock } from "@/lib/refreshable";
import {
  type Device,
  type WaitingDevice,
  describeDevice,
  deviceClient,
  deviceName,
  normalizeCode,
  seenWords,
} from "@/lib/devices";

async function post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const response = await call(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  const data = (await response.json().catch(() => ({}))) as T & { error?: string };
  if (!response.ok) throw new Error(data.error || "Jarvis couldn’t complete the request. Try again.");
  return data;
}

async function loadDevices(signal: AbortSignal): Promise<Device[]> {
  const response = await call("/api/devices", { signal });
  const data = (await response.json().catch(() => ({}))) as { devices?: Device[]; error?: string };
  if (!response.ok || !data.devices) throw new Error(data.error || "Couldn’t load your devices.");
  return data.devices;
}

/** The browsers and computers signed in to the account, each but this one with a button that signs it out. */
export function DevicesSection() {
  const { data: devices, replace, loading, error, reload } = useRefreshable(loadDevices, "Couldn’t load your devices.", "devices");
  const [actionError, setActionError] = React.useState<{ id: string; text: string } | null>(null);
  const [busy, setBusy] = React.useState("");
  const titleRef = React.useRef<HTMLHeadingElement>(null);
  const now = useVisibleClock();

  const signOut = async (id: string) => {
    setBusy(id);
    setActionError(null);
    try {
      const data = await post<{ devices: Device[] }>("/api/devices/revoke", { id });
      replace(data.devices);
      titleRef.current?.focus({ preventScroll: true });
    } catch (err) {
      setActionError({ id, text: err instanceof Error ? err.message : "Couldn’t sign that device out." });
    } finally {
      setBusy("");
    }
  };

  return (
    <section aria-labelledby="devices-title">
      <h4 ref={titleRef} tabIndex={-1} id="devices-title" className="setting-group">Devices</h4>
      {error ? <LoadError text={error} retrying={loading} onRetry={() => void reload()} /> : null}
      {devices === null ? (error ? null : <SettingsRowsSkeleton label="Loading your devices" />) : devices.length === 0 ? (
        <p className="setting-about py-3">No computers yet. Run <code>jarvis login</code> on one to add it.</p>
      ) : (
        <ul>
          {devices.map((device) => <DeviceRow key={device.id} device={device} now={now} disabled={Boolean(busy)}
            error={actionError?.id === device.id ? actionError.text : ""} onSignOut={() => void signOut(device.id)} />)}
        </ul>
      )}
    </section>
  );
}

function DeviceRow({ device, now, disabled, error, onSignOut }: {
  device: Device;
  now: number;
  disabled: boolean;
  error: string;
  onSignOut: () => void;
}) {
  const name = deviceName(device);
  const client = deviceClient(device);
  const used = device.current ? "Active now" : `${client ? "last" : "Last"} used ${seenWords(device.seen, now)}`;
  return (
    <li className="setting-row">
      <div className="min-w-0">
        <p className="setting-name wrap-anywhere">
          {name}{device.current ? <> <span className="font-normal whitespace-nowrap text-muted-foreground">(Current Device)</span></> : null}
        </p>
        <p className="setting-about">{client ? <><span className="inline-block">{client},</span> </> : null}<span className="inline-block">{used}</span></p>
        {error ? <p role="alert" className="text-sm text-error-text wrap-anywhere">{error}</p> : null}
      </div>
      {device.current ? null : (
        <ConfirmAction
          label="Sign out"
          target={name}
          title={`Sign out ${name}?`}
          consequence={device.kind === "browser" ? "It will have to sign in again to use Jarvis."
            : "This computer will lose access to Jarvis until you sign it in again. You’ll stay signed in on the web."}
          disabled={disabled}
          onConfirm={onSignOut}
        />
      )}
    </li>
  );
}

/** The /device page: the tester checks the code `jarvis login` showed and allows that computer. */
export function DeviceApprovalDialog({
  open,
  initialCode,
  onClose,
}: {
  open: boolean;
  initialCode: string;
  onClose: () => void;
}) {
  const [typed, setTyped] = React.useState(initialCode);
  const [review, setReview] = React.useState<{ code: string; device: WaitingDevice } | null>(null);
  const [error, setError] = React.useState("");
  const [done, setDone] = React.useState<"" | "allowed" | "denied">("");
  const [busy, setBusy] = React.useState(false);
  const code = normalizeCode(typed);
  const waiting = review?.code === code ? review : null;
  const request = React.useRef<AbortController | null>(null);
  const deciding = React.useRef(false);
  const dismiss = React.useCallback((next: boolean) => {
    if (!next && !deciding.current) onClose();
  }, [onClose]);

  const check = React.useCallback(async (value: string) => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    setReview(null);
    try {
      const device = await post<WaitingDevice>("/api/devices/code", { code: value }, controller.signal);
      if (!controller.signal.aborted) setReview({ code: value, device });
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : "Couldn’t check that code.");
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }, []);

  React.useEffect(() => {
    if (!open) return;
    const initial = normalizeCode(initialCode);
    setTyped(initialCode);
    setReview(null);
    setDone("");
    setError("");
    setBusy(false);
    if (initial) void check(initial);
    return () => request.current?.abort();
  }, [open, initialCode, check]);

  const decide = async (allow: boolean) => {
    if (!waiting || busy || deciding.current) return;
    deciding.current = true;
    setBusy(true);
    setError("");
    try {
      await post(allow ? "/api/devices/allow" : "/api/devices/deny", { code: waiting.code });
      setDone(allow ? "allowed" : "denied");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t finish. Try again.");
    } finally {
      deciding.current = false;
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={dismiss}>
      <DialogContent closeLabel="Close" className="sm:w-[min(28rem,calc(100%-2rem))]">
        <DialogHeader>
          <DialogTitle>Sign in a computer</DialogTitle>
          <DialogDescription>
            Select Allow only if you started this sign-in and the code matches your terminal.
          </DialogDescription>
        </DialogHeader>
        {done ? (
          <p role="status" className="text-sm">
            {done === "allowed"
              ? "Done. Go back to your terminal: Jarvis is signed in there."
              : "Denied. That computer is not signed in."}
          </p>
        ) : (
          <form
            className="grid gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (code && !busy && !waiting) void check(code);
            }}
          >
            <label className="grid gap-1.5 text-sm font-medium">
              The code your terminal shows
              <input
                value={typed}
                readOnly={busy}
                onChange={(event) => {
                  setTyped(event.target.value);
                  setReview(null);
                  setError("");
                }}
                autoComplete="off"
                spellCheck={false}
                maxLength={12}
                placeholder="KXRT-BPQM"
                className="rounded-lg border border-border bg-surface px-3 py-2 font-mono tracking-widest uppercase"
              />
            </label>
            {waiting ? (
              <div className="rounded-lg fill border border-transparent bg-subtle px-3 py-2 text-sm">
                <p className="font-medium">{describeDevice(waiting.device)}</p>
              </div>
            ) : null}
            {error ? (
              <p role="alert" className="text-xs text-error-text">
                {error}
              </p>
            ) : null}
            <div className="flex justify-end gap-2">
              {waiting ? (
                <>
                  <Button type="button" variant="outline" disabled={busy} onClick={() => void decide(false)}>
                    Deny
                  </Button>
                  <Button type="button" disabled={busy} onClick={() => void decide(true)}>
                    Allow
                  </Button>
                </>
              ) : (
                <Button type="submit" disabled={busy || !code}>
                  {busy ? "Checking…" : "Check code"}
                </Button>
              )}
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
