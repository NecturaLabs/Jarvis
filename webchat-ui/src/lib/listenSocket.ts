/** What Jarvis made of a recording: its words and the id it is kept under. */
export interface Heard {
  text: string;
  clip: string;
}

const FINISH_MS = 30_000;
const BEHIND = 16_000 * 10; // samples, ten seconds: a connection this far behind won't catch up

/**
 * The connection that turns speech into words while it is said (`/api/listen`).
 *
 * It may fail at any moment and says so only by `finish` giving null: the page still has the
 * recording and sends it whole instead.
 */
export class ListenSocket {
  private readonly socket: WebSocket;
  private waiting: Int16Array<ArrayBuffer>[] = []; // said before the connection was ready
  private waited = 0; // how many samples that is
  private ready = false;
  private gone = false;
  private heard: Heard | null = null;
  private settle: (heard: Heard | null) => void = () => {};
  /** The words of the whole recording once it is over, or null when they can't be had. */
  readonly done = new Promise<Heard | null>((resolve) => {
    this.settle = resolve;
  });

  /**
   * With `request` the server ends it when the person stops talking, and it gives up on a
   * connection that does not open: nobody is there to press a button.
   */
  constructor(api: string, onWords: (text: string) => void, private readonly request = false) {
    const url = new URL(`/api/listen${request ? "?request=1" : ""}`, api || window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    this.socket = new WebSocket(url);
    this.socket.onmessage = ({ data }) => {
      const event = JSON.parse(String(data)) as { type: string; text?: string; clip?: string };
      if (event.type === "ready") {
        this.ready = true;
        for (const piece of this.waiting) this.socket.send(piece);
        this.waiting = [];
      } else if (event.type === "words") {
        onWords(event.text ?? "");
      } else if (event.type === "final") {
        this.heard = { text: event.text ?? "", clip: event.clip ?? "" };
        this.end();
      } else if (event.type === "error") {
        this.end();
      }
    };
    this.socket.onclose = () => this.end();
  }

  send(piece: Int16Array<ArrayBuffer>): void {
    if (this.gone) return;
    if (this.ready) {
      this.socket.send(piece);
      if (this.socket.bufferedAmount > BEHIND * piece.BYTES_PER_ELEMENT) this.end();
      return;
    }
    this.waiting.push(piece);
    this.waited += piece.length;
    if (this.request && this.waited > BEHIND) this.end();
  }

  /** Say that the person is done; the same as `done`. */
  finish(): Promise<Heard | null> {
    if (!this.ready) this.close();
    else if (!this.gone) {
      this.socket.send(JSON.stringify({ type: "stop" }));
      const late = setTimeout(() => this.end(), FINISH_MS);
      void this.done.then(() => clearTimeout(late));
    }
    return this.done;
  }

  /** Drop the connection and what was said on it. */
  close(): void {
    this.end();
  }

  private end(): void {
    if (this.gone) return;
    this.gone = true;
    this.waiting = [];
    this.socket.close();
    this.settle(this.heard);
  }
}
