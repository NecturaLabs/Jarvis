import * as React from "react";
import { API } from "@/lib/api";
import { HandsFree, type HandsFreeState } from "@/lib/handsFree";
import { ListenSocket, type Heard } from "@/lib/listenSocket";
import { openMic } from "@/lib/micStream";
import { openDetector } from "@/lib/wakeDetector";
import { wakeWords } from "@/lib/wakeFiles";

/** What the page shows of hands-free listening, over what `HandsFree` is doing. */
export type HandsFreeView =
  | HandsFreeState
  | { kind: "untouched" } // the browser opens a microphone only after the person touched the page
  | { kind: "elsewhere" }; // another tab listens

const LOCK = "jarvis-hands-free";

/** Two short rising tones: the wake word was heard. */
function chime(): void {
  const context = new AudioContext();
  const gain = context.createGain();
  gain.connect(context.destination);
  [660, 880].forEach((pitch, i) => {
    const start = context.currentTime + i * 0.09;
    const tone = context.createOscillator();
    tone.frequency.value = pitch;
    tone.connect(gain);
    gain.gain.setValueAtTime(0, start);
    gain.gain.linearRampToValueAtTime(0.12, start + 0.015);
    gain.gain.linearRampToValueAtTime(0, start + 0.085);
    tone.start(start);
    tone.stop(start + 0.09);
    if (i === 1) tone.onended = () => void context.close();
  });
}

/** Call `then` at the first press of a pointer or a key, once: a second would take listening over from this very page. */
export function onFirstTouch(page: EventTarget, then: () => void, signal: AbortSignal): void {
  const touches = ["pointerdown", "keydown"];
  const first = () => {
    for (const touch of touches) page.removeEventListener(touch, first);
    then();
  };
  for (const touch of touches) page.addEventListener(touch, first, { signal });
}

/** Keep a phone's screen on while it listens: a locked one mutes the microphone. */
function keepAwake(): () => void {
  let lock: WakeLockSentinel | null = null;
  let over = false;
  const hold = async () => {
    if (document.visibilityState !== "visible") return;
    lock = (await navigator.wakeLock?.request("screen").catch(() => null)) ?? null;
    if (over) void lock?.release();
  };
  void hold();
  document.addEventListener("visibilitychange", hold);
  return () => {
    over = true;
    document.removeEventListener("visibilitychange", hold);
    void lock?.release();
  };
}

/**
 * Listen for the wake word while `on`, in one tab of the browser: the one last turned to.
 * `onWoken` is told when it is heard, `onAsked` what was said after it and `onLost` that it could
 * not be heard.
 */
export function useHandsFree({ on, held, onWoken, onAsked, onLost }: {
  on: boolean;
  held: boolean;
  onWoken: () => void;
  onAsked: (heard: Heard) => void;
  onLost: () => void;
}) {
  const [view, setView] = React.useState<HandsFreeView>({ kind: "off" });
  const [phrases, setPhrases] = React.useState<string[]>([]);
  const [tries, setTries] = React.useState(0);
  const running = React.useRef<HandsFree | null>(null);
  const told = React.useRef({ onWoken, onAsked, onLost });
  told.current = { onWoken, onAsked, onLost };
  const heldRef = React.useRef(held);
  heldRef.current = held;

  React.useEffect(() => {
    if (!on) {
      setView({ kind: "off" });
      return;
    }
    const ending = new AbortController();
    const { signal } = ending;
    const begin = () => {
      if (signal.aborted) return;
      const listening = new HandsFree(
        {
          microphone: openMic,
          detector: async (onWake, onFail, onShare) => {
            const words = await wakeWords();
            setPhrases(words.map((word) => word.phrase));
            return openDetector(words, onWake, onFail, onShare);
          },
          request: (onWords) => new ListenSocket(API, onWords, true),
        },
        {
          state: setView,
          woken: () => {
            chime();
            told.current.onWoken();
          },
          asked: (heard) => told.current.onAsked(heard),
          lost: () => told.current.onLost(),
        },
      );
      running.current = listening;
      listening.hold(heldRef.current);
      void listening.start();
      const sleep = keepAwake();
      signal.addEventListener("abort", () => {
        sleep();
        running.current = null;
        listening.stop();
      });
    };
    /** Take listening over from any other tab, and give it up to the next that does. */
    const take = () => {
      if (signal.aborted) return;
      if (!navigator.locks) return begin();
      navigator.locks
        .request(LOCK, { steal: true }, () => {
          begin();
          return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve()));
        })
        .catch(() => {
          if (signal.aborted) return;
          ending.abort();
          setView({ kind: "elsewhere" });
          const back = new AbortController();
          window.addEventListener("focus", () => setTries((n) => n + 1), { once: true, signal: back.signal });
          stopWaiting = () => back.abort();
        });
    };
    let stopWaiting = () => {};
    if (navigator.userActivation && !navigator.userActivation.hasBeenActive) {
      setView({ kind: "untouched" });
      onFirstTouch(window, take, signal);
    } else take();
    return () => {
      stopWaiting();
      ending.abort();
    };
  }, [on, tries]);

  React.useEffect(() => running.current?.hold(held), [held]);
  const cancel = React.useCallback(() => running.current?.cancel(), []);
  return { view, phrases, cancel };
}
