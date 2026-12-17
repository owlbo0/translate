let stream = null;
let context = null;
let node = null;
let video = null;
let frameTimer = null;
let watchdog = null;

let config = null;
let epoch = 0;
let revision = -1;
let sequence = 0;
let lastSubSeq = 0;
let generation = 0;
let currentState = null;
let lastState = 0;
let sending = false;
let stateSending = false;
let packets = [];
let pendingState = null;
let frameSending = false;
let captureId = '';
let latestSettings = null;

// Standalone client-side VAD buffers (used when mode === 'standalone' without Python desktop app)
let speechChunks = [];
let speechDurationMs = 0;
let silenceDurationMs = 0;
let standaloneInFlight = 0;

function encodeWavBase64(pcmBuffers, sampleRate = 16000) {
  let totalBytes = 0;
  for (const buf of pcmBuffers) totalBytes += buf.byteLength;
  const wav = new ArrayBuffer(44 + totalBytes);
  const view = new DataView(wav);
  const writeAscii = (offset, str) => {
    for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
  };
  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + totalBytes, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, 'data');
  view.setUint32(40, totalBytes, true);

  const dst = new Uint8Array(wav, 44);
  let offset = 0;
  for (const buf of pcmBuffers) {
    dst.set(new Uint8Array(buf), offset);
    offset += buf.byteLength;
  }

  const bytes = new Uint8Array(wav);
  const chunkSize = 0x8000;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

function computePcmRms(arrayBuffer) {
  const int16 = new Int16Array(arrayBuffer);
  if (!int16.length) return 0;
  let sumSq = 0;
  for (let i = 0; i < int16.length; i++) {
    const v = int16[i] / 32768;
    sumSq += v * v;
  }
  return Math.sqrt(sumSq / int16.length);
}

async function request(path, body, binary = false, stamp = {}) {
  const response = await fetch(config.base + path, {
    method: 'POST',
    headers: {
      'Content-Type': binary ? 'application/octet-stream' : 'application/json',
      Authorization: 'Bearer ' + config.token,
      'X-Capture-Id': captureId,
      'X-Epoch': String(stamp.epoch ?? epoch),
      'X-Revision': String(stamp.revision ?? revision),
      'X-Sequence': String(stamp.sequence ?? sequence),
    },
    body: binary ? body : JSON.stringify({ captureId, ...body }),
    signal: AbortSignal.timeout(2000),
  });
  if (!response.ok) {
    throw new Error(`Tranlate HTTP ${response.status}: ${await response.text()}`);
  }
  return await response.json();
}

function flushAudio() {
  generation++;
  packets = [];
  speechChunks = [];
  speechDurationMs = 0;
  silenceDurationMs = 0;
  node?.port.postMessage(generation);
}

async function stop() {
  clearInterval(frameTimer);
  clearInterval(watchdog);
  frameTimer = null;
  watchdog = null;
  if (stream) {
    for (const track of stream.getTracks()) track.stop();
  }
  stream = null;
  if (context) {
    try {
      await context.close();
    } catch {
      // Ignore
    }
  }
  context = null;
  node = null;
  if (config?.mode !== 'standalone' && config && captureId) {
    try {
      await request('/disconnect', {});
    } catch {
      // Ignore disconnect errors when receiver already exited
    }
  }
  config = null;
  currentState = null;
  flushAudio();
}

async function submitStandaloneSegment(chunks, durationSec, segGeneration) {
  if (!chunks.length || standaloneInFlight >= 2) return;
  standaloneInFlight++;
  try {
    const wavBase64 = encodeWavBase64(chunks, 16000);
    if (segGeneration !== generation || !config) return;
    await chrome.runtime.sendMessage({
      target: 'background',
      action: 'translate-audio-chunk',
      wavBase64,
      duration: durationSec,
    });
  } catch {
    // Ignore transient API error
  } finally {
    standaloneInFlight = Math.max(0, standaloneInFlight - 1);
  }
}

function handleStandalonePcm(arrayBuffer) {
  if (currentState?.caption) {
    // Native CC active on tab; skip audio quota consumption
    speechChunks = [];
    speechDurationMs = 0;
    silenceDurationMs = 0;
    return;
  }
  const rms = computePcmRms(arrayBuffer);
  const chunkMs = (arrayBuffer.byteLength / 2 / 16000) * 1000;
  const voiced = rms >= 0.009;

  if (voiced) {
    speechChunks.push(arrayBuffer);
    speechDurationMs += chunkMs;
    silenceDurationMs = 0;
  } else if (speechChunks.length > 0) {
    speechChunks.push(arrayBuffer);
    silenceDurationMs += chunkMs;
  }

  const totalMs = speechDurationMs + silenceDurationMs;
  if (
    (speechDurationMs >= 850 && silenceDurationMs >= 360) ||
    speechDurationMs >= 3900
  ) {
    const ready = speechChunks;
    const durSec = totalMs / 1000;
    const segGen = generation;
    speechChunks = ready.slice(-2); // Keep 200ms overlap tail so syllable boundaries stay intact
    speechDurationMs = 0;
    silenceDurationMs = 0;
    submitStandaloneSegment(ready, durSec, segGen);
  } else if (speechChunks.length > 0 && speechDurationMs < 250 && silenceDurationMs >= 600) {
    speechChunks = [];
    speechDurationMs = 0;
    silenceDurationMs = 0;
  }
}

async function start(message) {
  await stop();
  config = { ...message, mode: message.mode || 'bridge' };
  if (message.settings && typeof message.settings === 'object') {
    latestSettings = message.settings;
  }
  captureId = crypto.randomUUID();
  epoch = 0;
  revision = -1;
  sequence = 0;
  lastSubSeq = 0;

  if (config.mode !== 'standalone') {
    const conn = await request('/connect', {});
    lastSubSeq = Number(conn.subSeq || 0);
  }

  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: message.streamId } },
      video: {
        mandatory: {
          chromeMediaSource: 'tab',
          chromeMediaSourceId: message.streamId,
          maxFrameRate: 8,
        },
      },
    });
    if (stream.getAudioTracks().length > 0) {
      try {
        context = new AudioContext({ sampleRate: 16000 });
        if (context.sampleRate !== 16000) {
          throw new Error('Thiết bị không hỗ trợ AudioContext 16 kHz');
        }
        await context.audioWorklet.addModule('pcm-worklet.js');
        const source = context.createMediaStreamSource(stream);
        // Return captured audio to speakers; TTS from desktop app stays outside this stream.
        source.connect(context.destination);
        node = new AudioWorkletNode(context, 'pcm-packets');
        source.connect(node);
        const mute = context.createGain();
        mute.gain.value = 0;
        node.connect(mute).connect(context.destination);

        node.port.onmessage = (event) => {
          if (
            event.data.generation !== generation ||
            !currentState ||
            currentState.paused ||
            stateSending ||
            performance.now() - lastState > 700
          ) {
            return;
          }
          if (config?.mode === 'standalone') {
            handleStandalonePcm(event.data.data);
            return;
          }
          if (packets.length >= 5) {
            flushAudio();
            return;
          }
          packets.push({ data: event.data.data, epoch, revision, sequence: ++sequence });
          drain();
        };
        await context.resume();
      } catch (audioErr) {
        if (config.mode === 'standalone') throw audioErr;
      }
    }

    for (const track of stream.getTracks()) {
      track.onended = () => {
        stop();
      };
    }

    video = document.createElement('video');
    video.srcObject = stream;
    video.muted = true;
    await video.play();

    if (config.mode !== 'standalone') {
      frameTimer = setInterval(sendFrame, 180);
    }
    watchdog = setInterval(() => {
      if (currentState && performance.now() - lastState > 1000) {
        currentState = null;
        flushAudio();
      }
    }, 250);
  } catch (error) {
    await stop();
    throw error;
  }
}

async function drain() {
  if (sending) return;
  sending = true;
  try {
    while (packets.length && config && config.mode !== 'standalone') {
      const packet = packets.shift();
      if (packet.epoch === epoch && packet.revision === revision) {
        await request('/audio', packet.data, true, packet);
      }
    }
  } catch {
    flushAudio();
  } finally {
    sending = false;
  }
}

async function stateUpdate(state) {
  pendingState = state;
  if (stateSending) return;
  stateSending = true;
  try {
    while (pendingState && config) {
      const next = pendingState;
      pendingState = null;

      if (config.mode === 'standalone') {
        if (next.revision !== revision || next.paused !== currentState?.paused) {
          flushAudio();
        }
        revision = next.revision;
        currentState = next;
        lastState = performance.now();
        continue;
      }

      const wasPausedOrEmpty = !currentState || currentState.paused;
      const response = await request('/state', {
        ...next,
        lastSubSeq,
        settings: latestSettings,
      });
      if (
        response.epoch !== epoch ||
        next.revision !== revision ||
        next.paused !== currentState?.paused
      ) {
        flushAudio();
      }
      epoch = response.epoch;
      revision = next.revision;
      currentState = next;
      lastState = performance.now();
      if (wasPausedOrEmpty && !next.paused) {
        setTimeout(sendFrame, 10);
      }
      if (typeof response.subSeq === 'number') {
        lastSubSeq = response.subSeq;
      }
      if (Array.isArray(response.subtitles) && response.subtitles.length > 0) {
        try {
          await chrome.runtime.sendMessage({
            target: 'background',
            action: 'bridge-subtitles',
            subtitles: response.subtitles,
          });
        } catch {
          // Ignore
        }
      }
    }
  } catch {
    await stop();
    try {
      await chrome.runtime.sendMessage({ target: 'background', action: 'ended' });
    } catch {
      // Ignore
    }
  } finally {
    stateSending = false;
  }
}

async function sendFrame() {
  const r = currentState?.rect;
  if (
    !config ||
    config.mode === 'standalone' ||
    !r ||
    currentState.paused ||
    stateSending ||
    frameSending ||
    !video?.videoWidth
  ) {
    return;
  }
  const stamp = { epoch, revision };
  frameSending = true;
  try {
    const sx = video.videoWidth / r.viewportWidth;
    const sy = video.videoHeight / r.viewportHeight;
    const x = Math.max(0, r.x * sx);
    const y = Math.max(0, r.y * sy);
    const w = Math.min(r.width * sx, video.videoWidth - x);
    const h = Math.min(r.height * sy, video.videoHeight - y);
    if (w < 40 || h < 40) return;
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, 960 / w, 960 / h);
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    canvas.getContext('2d').drawImage(video, x, y, w, h, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.8));
    if (stamp.epoch === epoch && stamp.revision === revision) {
      await request('/frame', blob, true, stamp);
    }
  } catch {
    // Next frame retries; audio and player state remain independent.
  } finally {
    frameSending = false;
  }
}

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.target !== 'offscreen') return false;
  (async () => {
    try {
      if (message.action === 'start') {
        await start(message);
      } else if (message.action === 'stop') {
        await stop();
      } else if (message.action === 'state') {
        await stateUpdate(message.state);
      } else if (message.action === 'settings') {
        if (message.settings && typeof message.settings === 'object') {
          latestSettings = message.settings;
        }
      } else {
        currentState = null;
        flushAudio();
      }
      reply({ ok: true });
    } catch (error) {
      reply({ ok: false, error: error?.message || String(error) });
    }
  })();
  return true;
});
