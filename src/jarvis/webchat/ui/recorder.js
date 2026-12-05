// Copies the microphone's samples to the page, which keeps them until the recording ends.
class JarvisRecorder extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0]?.[0];
    if (channel) this.port.postMessage(channel.slice(0));
    return true;
  }
}
registerProcessor("jarvis-recorder", JarvisRecorder);
