import { MicrophoneError } from "@/lib/handsFree";
import { Resampler } from "@/lib/sound";

/** An open microphone. */
export interface Mic {
  stop(): Promise<void>;
}

/** Names of inputs that carry what the computer plays, not what the person says. */
export const PLAYBACK = /^monitor of|stereo mix|what u hear|loopback|blackhole|virtual (audio )?cable|vb-audio/i;

/**
 * Open the microphone and hand each piece of sound to `onSound`, at 16 kHz.
 * `onLost` is told when the microphone goes away by itself (unplugged, permission withdrawn).
 */
export async function openMic(
  onSound: (piece: Int16Array<ArrayBuffer>) => void,
  onLost: () => void,
): Promise<Mic> {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      channelCount: 1,
      // "all" takes out everything the computer plays; a browser without it reads the word as `true`.
      echoCancellation: "all" as unknown as boolean,
      // The browser's takes soft speech with the noise: the wake word and Whisper both hear more
      // without it, and Jarvis turns noise down itself (docs/models.md, Turning noise down first).
      noiseSuppression: false,
    },
  });
  const [track] = stream.getAudioTracks();
  if (PLAYBACK.test(track.label)) {
    track.stop();
    throw new MicrophoneError(`“${track.label}” is the sound your computer plays. Choose a microphone in your browser’s settings.`);
  }
  const context = new AudioContext();
  // A phone suspends sound while the page is hidden.
  const resume = () => {
    if (document.visibilityState === "visible" && context.state !== "closed") void context.resume();
  };
  const stop = async () => {
    document.removeEventListener("visibilitychange", resume);
    track.stop();
    if (context.state !== "closed") await context.close();
  };
  try {
    await context.audioWorklet.addModule("/recorder.js");
    const node = new AudioWorkletNode(context, "jarvis-recorder");
    const resampler = new Resampler(context.sampleRate);
    node.port.onmessage = (event) => onSound(resampler.feed(event.data as Float32Array));
    context.createMediaStreamSource(stream).connect(node);
    track.addEventListener("ended", onLost);
    document.addEventListener("visibilitychange", resume);
    return {
      stop: () => {
        node.port.onmessage = null;
        return stop();
      },
    };
  } catch (error) {
    await stop();
    throw error;
  }
}
