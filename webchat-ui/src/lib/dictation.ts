import type { Heard } from "@/lib/listenSocket";
import { joined } from "@/lib/sound";

/**
 * The message box while a person dictates into it.
 *
 * Dictated words go after what was in the box and may still change as more is heard. An edit made
 * meanwhile is kept as it is: only words said after it are added, after it.
 */
export interface Dictated {
  before: string; // what the box held before the words still shown as heard
  skip: number; // how many of the heard words that already includes
}

const wordsOf = (text: string): string[] => text.split(/\s+/).filter(Boolean);

/** The box's text once `heard` was heard. */
export function dictatedText({ before, skip }: Dictated, heard: string): string {
  const rest = wordsOf(heard).slice(skip).join(" ");
  if (!rest) return before;
  return before.trim() ? `${before.trimEnd()} ${rest}` : rest;
}

/** The dictation after the person changed the box to `text` while it showed `heard`. */
export function editedText(text: string, heard: string): Dictated {
  return { before: text, skip: wordsOf(heard).length };
}

type Piece = Int16Array<ArrayBuffer>;

/** What a dictation is made of, so its rules can be tested without a browser. */
export interface DictationParts {
  microphone(onSound: (piece: Piece) => void, onLost: () => void): Promise<{ stop(): Promise<void> }>;
  live(onWords: (words: string) => void): { send(piece: Piece): void; finish(): Promise<Heard | null>; close(): void };
  /** Have the whole recording transcribed at once; null when the person is signed out. */
  whole(samples: Int16Array): Promise<Heard | null>;
  /** The message box's text. */
  box(): string;
}

export interface DictationEnd<Send> {
  clip?: string; // the recording kept for the message
  error?: unknown;
  send?: Send; // set when the message is to be sent now, and how
}

export interface DictationTold<Send> {
  state(state: "opening" | "recording" | "finishing"): void;
  /** The message box's new text. */
  text(text: string): void;
  over(end: DictationEnd<Send>): void;
}

/** One dictation into the message box, from opening the microphone to its last words. */
export class Dictation<Send> {
  private readonly live: ReturnType<DictationParts["live"]>;
  private readonly pieces: Piece[] = []; // the whole recording, for when the connection fails
  private mic: { stop(): Promise<void> } | null = null;
  private dictated: Dictated = { before: "", skip: 0 };
  private heard = "";
  private sends: Send | undefined;
  private ending = false;

  constructor(private readonly parts: DictationParts, private readonly told: DictationTold<Send>) {
    this.live = parts.live((words) => this.show(words));
  }

  /** Open the microphone; what it throws is why that can't be done. */
  async open(): Promise<void> {
    this.told.state("opening");
    try {
      this.mic = await this.parts.microphone((piece) => {
        this.pieces.push(piece);
        this.live.send(piece);
      }, () => void this.finish());
    } catch (error) {
      this.live.close();
      throw error;
    }
    this.dictated = { before: this.parts.box(), skip: 0 };
    this.told.state("recording");
  }

  /** The person changed the box to `text`. */
  edit(text: string): void {
    this.dictated = editedText(text, this.heard);
  }

  /** Send the message once its last words are in the box. */
  send(how: Send): void {
    this.sends = how;
    void this.finish();
  }

  /** Stop listening and wait for the last words. */
  async finish(): Promise<void> {
    if (this.ending) return;
    this.ending = true;
    this.told.state("finishing");
    let end: DictationEnd<Send> = {};
    try {
      await this.mic?.stop();
      const heard = (await this.live.finish()) ?? (await this.parts.whole(joined(this.pieces)));
      if (heard) {
        this.show(heard.text);
        if (!heard.text && !(this.sends !== undefined && this.dictated.before.trim())) {
          throw new Error("Jarvis didn’t hear any words. Try again a little closer to the microphone.");
        }
        end = { clip: heard.clip, ...(this.sends !== undefined && { send: this.sends }) };
      }
    } catch (error) {
      end = { error };
    }
    this.told.over(end);
  }

  private show(words: string): void {
    this.heard = words;
    this.told.text(dictatedText(this.dictated, words));
  }
}
