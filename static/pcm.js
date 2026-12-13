class PCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Float32Array(2400);
    this.write = 0;
    this.read = 0;
    this.ready = false;
    this.port.onmessage = ({ data }) => {
      for (const v of new Int16Array(data))
        this.buf[this.write++ % 2400] = v / 32768;
      if (this.write - this.read > 2000) this.read = this.write - 640;
      if (this.write - this.read >= 320) this.ready = true;
    };
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.out = new Int16Array(160);
    this.index = 0;
  }
  process(inputs, outputs) {
    const mic = inputs[0][0],
      out = outputs[0][0];
    for (let j = 0; j < out.length; j++) {
      let n = Math.floor(this.read);
      if (this.ready && n + 1 < this.write) {
        const x = this.buf[n % 2400],
          y = this.buf[(n + 1) % 2400];
        out[j] = x + (y - x) * (this.read - n);
        this.read += 8000 / sampleRate;
      } else this.ready = false;
      this.sum += mic?.[j] || 0;
      this.count++;
      this.phase += 8000;
      if (this.phase >= sampleRate) {
        this.phase -= sampleRate;
        this.out[this.index++] = Math.max(
          -32768,
          Math.min(32767, Math.round((32768 * this.sum) / this.count)),
        );
        this.sum = 0;
        this.count = 0;
        if (this.index === 160) {
          this.port.postMessage(this.out.buffer);
          this.index = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor("voice-pcm", PCM);
