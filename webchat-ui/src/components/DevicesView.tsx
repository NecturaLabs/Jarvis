import * as React from "react";
import { Laptop } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { call } from "@/lib/api";
import {
  type Device,
  type WaitingDevice,
  describeDevice,
  normalizeCode,
  seenWords,
} from "@/lib/devices";

async function post<T>(path: string, body: unknown): Promise<T> {
  const response = await call(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = (await response.json().catch(() => ({}))) as T & { error?: string };
  if (!response.ok) throw new Error(data.error || "Jarvis couldn’t complete the request. Try again.");
  return data;
}

/** The computers signed in with `jarvis login`, each with a button that signs it out. */
export function DevicesSection() {
  const [devices, setDevices] = React.useState<Device[] | null>(null);
  const [error, setError] = React.useState("");
  const [busy, setBusy] = React.useState("");

  React.useEffect(() => {
    let live = true;
    void (async () => {
      try {
        const response = await call("/api/devices");
        const data = (await response.json()) as { devices?: Device[]; error?: string };
        if (!live) return;
        if (!response.ok) throw new Error(data.error || "Couldn’t load your computers.");
        setDevices(data.devices ?? []);
      } catch (err) {
        if (live) setError(err instanceof Error ? err.message : "Couldn’t load your computers.");
      }
    })();
    return () => {
      live = false;
    };
  }, []);

  const signOut = async (id: string) => {
    setBusy(id);
    setError("");
    try {
      const data = await post<{ devices: Device[] }>("/api/devices/revoke", { id });
      setDevices(data.devices);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t sign that computer out.");
    } finally {
      setBusy("");
    }
  };

  const now = Date.now() / 1000;
  return (
    <section aria-labelledby="devices-title" className="mt-3.5 overflow-hidden rounded-xl border border-border bg-subtle">
      <div className="border-b border-border bg-surface/60 px-4 py-3">
        <h3 id="devices-title" className="text-xs font-semibold text-muted-foreground">
          Devices
        </h3>
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
          Computers signed in with <code>jarvis login</code>. They share this account’s usage limits.
        </p>
      </div>
      {devices === null && !error ? (
        <p className="px-4 py-3 text-sm text-muted-foreground">Loading…</p>
      ) : devices && devices.length === 0 ? (
        <p className="px-4 py-3 text-sm text-muted-foreground">No computer is signed in.</p>
      ) : (
        <ul className="divide-y divide-border">
          {(devices ?? []).map((device) => (
            <li key={device.id} className="flex items-center gap-3 px-4 py-3">
              <Laptop aria-hidden="true" className="size-5 shrink-0 text-muted-foreground" />
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium">{describeDevice(device)}</p>
                <p className="text-xs text-muted-foreground">Last used {seenWords(device.seen, now)}</p>
              </div>
              <Button
                variant="destructive-outline"
                size="sm"
                disabled={busy === device.id}
                onClick={() => void signOut(device.id)}
              >
                Sign out
              </Button>
            </li>
          ))}
        </ul>
      )}
      {error ? (
        <p role="alert" className="border-t border-border px-4 py-2 text-xs text-error-text">
          {error}
        </p>
      ) : null}
    </section>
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
  const [waiting, setWaiting] = React.useState<WaitingDevice | null>(null);
  const [error, setError] = React.useState("");
  const [done, setDone] = React.useState<"" | "allowed" | "denied">("");
  const [busy, setBusy] = React.useState(false);
  const code = normalizeCode(typed);

  const check = React.useCallback(async (value: string) => {
    setBusy(true);
    setError("");
    try {
      setWaiting(await post<WaitingDevice>("/api/devices/code", { code: value }));
    } catch (err) {
      setWaiting(null);
      setError(err instanceof Error ? err.message : "Couldn’t check that code.");
    } finally {
      setBusy(false);
    }
  }, []);

  React.useEffect(() => {
    if (open && normalizeCode(initialCode)) void check(normalizeCode(initialCode));
  }, [open, initialCode, check]);

  const decide = async (allow: boolean) => {
    setBusy(true);
    setError("");
    try {
      await post(allow ? "/api/devices/allow" : "/api/devices/deny", { code });
      setDone(allow ? "allowed" : "denied");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn’t finish. Try again.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? undefined : onClose())}>
      <DialogContent closeLabel="Close" className="sm:w-[min(28rem,calc(100%-2rem))]">
        <DialogHeader>
          <DialogTitle>Sign in a computer</DialogTitle>
          <DialogDescription>
            Allow only a computer you are signing in yourself, with <code>jarvis login</code>, right now.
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
              if (code) void check(code);
            }}
          >
            <label className="grid gap-1.5 text-sm font-medium">
              The code your terminal shows
              <input
                value={typed}
                onChange={(event) => {
                  setTyped(event.target.value);
                  setWaiting(null);
                }}
                autoComplete="off"
                spellCheck={false}
                maxLength={12}
                placeholder="KXRT-BPQM"
                className="rounded-lg border border-border bg-surface px-3 py-2 font-mono tracking-widest uppercase"
              />
            </label>
            {waiting ? (
              <div className="rounded-lg border border-border bg-subtle px-3 py-2 text-sm">
                <p className="font-medium">{describeDevice(waiting)}</p>
                <p className="text-xs text-muted-foreground">
                  Check that this is the computer in front of you before you allow it.
                </p>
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
                  Check code
                </Button>
              )}
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
