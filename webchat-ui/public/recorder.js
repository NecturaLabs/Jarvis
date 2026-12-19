// Hands the microphone's samples to the page in pieces of about 40 ms.
class JarvisRecorder extends AudioWorkletProcessor {
  piece = new Float32Array(2048);
  filled = 0;
  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    this.piece.set(channel, this.filled);
    this.filled += channel.length;
    if (this.filled === this.piece.length) {
      this.port.postMessage(this.piece);
      this.filled = 0;
    }
    return true;
  }
}
registerProcessor("jarvis-recorder", JarvisRecorder);
