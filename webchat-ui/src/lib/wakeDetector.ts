import { wake_listen } from "@contracts/limits.json";
import type { WakeListenSession } from "@/lib/handsFree";
import type { Heard } from "@/lib/listenSocket";
import { vadSetup, wakeInfo } from "@/lib/wakeFiles";
import { wakeExpected } from "@/lib/wakeModel";
import type { FromWake, ToWake } from "@/wakeWorker";

const PING_MS = wake_listen.ping_s * 1000;

export interface WakeCallbacks {
  onWake: () => void;
  onWords: (words: string) => void;
  onFinal: (heard: Heard) => void;
  onCancelled: () => void;
  onLost: (why?: string) => void;
  onFail: () => void;
  onShare: (share: number) => void;
  onPhrases: (phrases: string[]) => void;
}

/**
 * Open local Silero VAD worker + unified `/api/wake-listen` WebSocket.
 * Only speech bursts cross the network during wake-wait; on wake match, raw mic audio flows
 * directly into STT on the same socket until `final`.
 */
export async function openWakeListen(api: string, cb: WakeCallbacks): Promise<WakeListenSession> {
  const info = await wakeInfo();
  if (!info.available) throw new Error("wake unavailable");
  cb.onPhrases(info.phrases);
  const setup = await vadSetup(info.vad, cb.onShare);

  const worker = new Worker(new URL("../wakeWorker.ts", import.meta.url), { type: "module" });
  const tell = (message: ToWake, moved: Transferable[] = []) => worker.postMessage(message, moved);

  await new Promise<void>((resolve, reject) => {
    const broken = () => {
      worker.terminate();
      reject(new Error("vad worker"));
    };
    worker.onerror = broken;
    worker.onmessage = ({ data }: MessageEvent<FromWake>) => {
      if (data.type === "ready") resolve();
      else if (data.type === "failed") broken();
    };
    tell(setup, [setup.engine, setup.vadModel]);
  });

  const url = new URL("/api/wake-listen", api || window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);

  let closed = false;
  let dictating = false;
  let burstAt: number | null = null; // when speech was last sent for the wake word
  let pingTimer: ReturnType<typeof setInterval> | null = null;

  const cleanup = () => {
    if (closed) return;
    closed = true;
    if (pingTimer !== null) clearInterval(pingTimer);
    worker.terminate();
    if (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING) {
      socket.close();
    }
  };

  await new Promise<void>((resolve, reject) => {
    const failEarly = () => {
      cleanup();
      reject(new Error("wake socket"));
    };
    socket.onerror = failEarly;
    socket.onclose = failEarly;
    socket.onmessage = ({ data }) => {
      const event = JSON.parse(String(data)) as { type?: string };
      if (event.type === "ready") resolve();
    };
  });

  pingTimer = setInterval(() => {
    if (!closed && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "ping" }));
    }
  }, PING_MS);

  worker.onerror = () => {
    cleanup();
    cb.onFail();
  };
  worker.onmessage = ({ data }: MessageEvent<FromWake>) => {
    if (closed || dictating || socket.readyState !== WebSocket.OPEN) return;
    if (data.type === "burst_start") socket.send(JSON.stringify({ type: "burst_start" }));
    else if (data.type === "burst_end") socket.send(JSON.stringify({ type: "burst_end" }));
    else if (data.type === "burst_audio") {
      socket.send(data.samples);
      burstAt = Date.now();
    }
    else if (data.type === "failed") {
      cleanup();
      cb.onFail();
    }
  };

  socket.onerror = () => {
    const wasDictating = dictating;
    cleanup();
    if (wasDictating) cb.onLost();
    cb.onFail();
  };
  socket.onclose = () => {
    if (closed) return;
    const wasDictating = dictating;
    cleanup();
    if (wasDictating) cb.onLost();
    cb.onFail();
  };
  socket.onmessage = ({ data }) => {
    if (closed) return;
    const event = JSON.parse(String(data)) as { type?: string; text?: string; clip?: string; error?: string };
    if (event.type === "wake") {
      // Never send sound past the local filter for a wake word that this page sent no speech for.
      if (dictating || !wakeExpected(burstAt, Date.now())) {
        cleanup();
        cb.onFail();
        return;
      }
      burstAt = null;
      dictating = true;
      cb.onWake();
    } else if (event.type === "words") {
      cb.onWords(event.text ?? "");
    } else if (event.type === "final") {
      dictating = false;
      tell(null);
      cb.onFinal({ text: event.text ?? "", clip: event.clip ?? "" });
    } else if (event.type === "cancelled") {
      dictating = false;
      tell(null);
      cb.onCancelled();
    } else if (event.type === "error") {
      const wasDictating = dictating;
      dictating = false;
      tell(null);
      if (wasDictating) cb.onLost(event.error);
    }
  };

  return {
    feed: (piece) => {
      if (closed) return;
      if (dictating) {
        if (socket.readyState === WebSocket.OPEN) socket.send(piece);
      } else {
        tell(piece);
      }
    },
    cancel: () => {
      if (!closed && dictating && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "cancel" }));
      }
    },
    reset: () => {
      if (!closed) tell(null);
    },
    close: () => {
      if (!closed && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "stop" }));
      }
      cleanup();
    },
  };
}
