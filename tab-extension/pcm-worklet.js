class PCMProcessor extends AudioWorkletProcessor {
  constructor() {
    super(); this.samples = []; this.generation = 0;
    this.port.onmessage = event => { this.generation = event.data; this.samples = []; };
  }
  process(inputs) {
    const channels = inputs[0];
    if (!channels?.length) return true;
    for (let i = 0; i < channels[0].length; i++) {
      let value = 0;
      for (const channel of channels) value += channel[i] / channels.length;
      this.samples.push(Math.round(Math.max(-1, Math.min(1, value)) * 32767));
    }
    const size = Math.round(sampleRate / 10);
    while (this.samples.length >= size) {
      const data = new ArrayBuffer(size * 2), view = new DataView(data);
      this.samples.splice(0, size).forEach((s, i) => view.setInt16(i * 2, s, true));
      this.port.postMessage({data, generation: this.generation}, [data]);
    }
    return true;
  }
}
registerProcessor('pcm-packets', PCMProcessor);
