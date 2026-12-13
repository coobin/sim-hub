import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

for (const sampleRate of [44100, 48000]) {
  let Worklet;
  const frames = [];
  const source = fs.readFileSync(
    new URL("./static/pcm.js", import.meta.url),
    "utf8",
  );
  vm.runInNewContext(source, {
    sampleRate,
    AudioWorkletProcessor: class {
      port = {
        postMessage: (data) => frames.push(new Int16Array(data.slice(0))),
      };
    },
    registerProcessor: (name, ctor) => {
      assert.equal(name, "voice-pcm");
      Worklet = ctor;
    },
  });
  const device = new Worklet();
  const samples = new Float32Array(sampleRate);
  for (let i = 0; i < samples.length; i++)
    samples[i] = 0.5 * Math.sin((2 * Math.PI * 440 * i) / sampleRate);
  for (let i = 0; i < samples.length; i += 128) {
    const input = samples.subarray(i, i + 128);
    device.process([[input]], [[new Float32Array(input.length)]]);
  }
  assert.equal(frames.length, 50);
  assert.ok(frames.every((f) => f.length === 160));
  frames.slice(0, 4).forEach((f) => device.port.onmessage({ data: f.buffer }));
  const playback = new Float32Array(Math.floor(sampleRate * 0.04));
  device.process([[]], [[playback]]);
  assert.ok(Math.max(...playback) > 0.45);
  assert.ok(Math.min(...playback) < -0.45);
  console.log(sampleRate, "Hz: bidirectional PCM OK");
}
