import { afterEach, beforeEach, expect, test } from "bun:test";
import { ListenSocket } from "../src/lib/listenSocket";

class FakeSocket {
  static last: FakeSocket;
  sent: unknown[] = [];
  closed = false;
  bufferedAmount = 0;
  onmessage: (event: { data: string }) => void = () => {};
  onclose: () => void = () => {};
  constructor(readonly url: URL) {
    FakeSocket.last = this;
  }
  send(data: unknown): void {
    this.sent.push(data);
  }
  close(): void {
    this.closed = true;
  }
  says(event: object): void {
    this.onmessage({ data: JSON.stringify(event) });
  }
}

const real = globalThis.WebSocket;
beforeEach(() => {
  globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket;
});
afterEach(() => {
  globalThis.WebSocket = real;
});

const piece = Int16Array.of(1, 2);
const open = (onWords: (text: string) => void = () => {}) => {
  const socket = new ListenSocket("https://api.example.com", onWords);
  return { socket, server: FakeSocket.last };
};

test("it connects to the API over TLS", () => {
  expect(open().server.url.href).toBe("wss://api.example.com/api/listen");
});

test("what is said before the connection is ready is sent once it is", () => {
  const { socket, server } = open();
  socket.send(piece);
  expect(server.sent).toEqual([]);
  server.says({ type: "ready" });
  socket.send(piece);
  expect(server.sent).toEqual([piece, piece]);
});

test("words are shown as they come and the last ones end it", async () => {
  const shown: string[] = [];
  const { socket, server } = open((text) => shown.push(text));
  server.says({ type: "ready" });
  server.says({ type: "words", text: "play" });
  const heard = socket.finish();
  expect(server.sent).toEqual(['{"type":"stop"}']);
  server.says({ type: "final", text: "play jazz", clip: "c1" });
  expect(await heard).toEqual({ text: "play jazz", clip: "c1" });
  expect(shown).toEqual(["play"]);
  expect(server.closed).toBe(true);
});

test("words the server ended by itself are there when the person is done", async () => {
  const { socket, server } = open();
  server.says({ type: "ready" });
  server.says({ type: "final", text: "a long speech", clip: "c2" });
  expect(await socket.finish()).toEqual({ text: "a long speech", clip: "c2" });
});

test("a connection that never opened, broke or failed gives nothing", async () => {
  const never = open();
  expect(await never.socket.finish()).toBeNull();
  const broke = open();
  broke.server.says({ type: "ready" });
  const heard = broke.socket.finish();
  broke.server.onclose();
  expect(await heard).toBeNull();
  const failed = open();
  failed.server.says({ type: "ready" });
  const words = failed.socket.finish();
  failed.server.says({ type: "error", error: "no" });
  expect(await words).toBeNull();
});

test("a connection that takes no more sound is given up", async () => {
  const { socket, server } = open();
  server.says({ type: "ready" });
  server.bufferedAmount = 16_000 * 2 * 11; // eleven seconds behind
  socket.send(piece);
  expect(await socket.done).toBeNull();
  expect(server.closed).toBe(true);
});

test("a request whose connection does not open in time is given up", async () => {
  const socket = new ListenSocket("https://api.example.com", () => {}, true);
  for (let second = 0; second < 11; second++) socket.send(new Int16Array(16_000));
  expect(await socket.done).toBeNull();
});

test("a dictation waits for a slow connection: its recording is kept anyway", () => {
  const { socket, server } = open();
  for (let second = 0; second < 11; second++) socket.send(new Int16Array(16_000));
  expect(server.closed).toBe(false);
});
