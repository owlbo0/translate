// E2E Chromium verification for Universal In-Player Bilingual Subtitles (Tier 1 + Karaoke + Seek + Tier 3 Bridge)
const { createServer } = require('http');
const fs = require('fs');
const path = require('path');
const assert = require('assert/strict');

const root = path.resolve(__dirname, '..');
process.env.PLAYWRIGHT_BROWSERS_PATH = path.join(root, '.browser-test');
const { chromium } = require(
  process.env.TRANLATE_PLAYWRIGHT ||
    'C:/Users/ACER/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'
);

const YT_JSON3_MOCK = JSON.stringify({
  events: [
    {
      tStartMs: 200,
      dDurationMs: 2100,
      segs: [
        { utf8: 'You ' },
        { utf8: "don't ", tOffsetMs: 320 },
        { utf8: 'have ', tOffsetMs: 650 },
        { utf8: 'to ', tOffsetMs: 920 },
        { utf8: 'be ', tOffsetMs: 1180 },
        { utf8: 'a ', tOffsetMs: 1420 },
        { utf8: 'genius', tOffsetMs: 1680 },
      ],
    },
    {
      tStartMs: 2350,
      dDurationMs: 2450,
      segs: [
        { utf8: 'to ' },
        { utf8: 'learn ', tOffsetMs: 350 },
        { utf8: 'as ', tOffsetMs: 780 },
        { utf8: 'fast ', tOffsetMs: 1080 },
        { utf8: 'as ', tOffsetMs: 1480 },
        { utf8: 'Elon ', tOffsetMs: 1760 },
        { utf8: 'Musk.', tOffsetMs: 2100 },
      ],
    },
    {
      tStartMs: 5200,
      dDurationMs: 3200,
      segs: [
        { utf8: 'The ' },
        { utf8: 'secret ', tOffsetMs: 400 },
        { utf8: 'is ', tOffsetMs: 900 },
        { utf8: 'thinking ', tOffsetMs: 1200 },
        { utf8: 'from ', tOffsetMs: 1800 },
        { utf8: 'first ', tOffsetMs: 2150 },
        { utf8: 'principles.', tOffsetMs: 2550 },
      ],
    },
  ],
});

const MOCK_TRANSLATIONS = {
  "You don't have to be a genius to learn as fast as Elon Musk.":
    'Bạn không cần phải là thiên tài để học nhanh như Elon Musk.',
  'The secret is thinking from first principles.':
    'Bí quyết nằm ở cách tư duy từ những nguyên lý đầu tiên.',
};

const PAGE_HTML = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Universal Video Player Fixture</title>
  <style>
    body { margin: 0; background: #0f0f0f; color: #fff; font-family: system-ui, sans-serif; display: grid; place-items: center; min-height: 100vh; }
    .player-shell { position: relative; width: 1040px; height: 585px; background: #141820; border-radius: 12px; overflow: hidden; box-shadow: 0 16px 48px rgba(0,0,0,0.6); }
    video { width: 100%; height: 100%; object-fit: cover; display: block; }
  </style>
</head>
<body>
  <div class="player-shell" id="playerShell">
    <video id="vid" muted playsinline></video>
  </div>
  <script>
    window.setupMockVideo = async (withJson3Fetch) => {
      const canvas = document.createElement('canvas');
      canvas.width = 1280;
      canvas.height = 720;
      const ctx = canvas.getContext('2d');
      function paint() {
        const grad = ctx.createLinearGradient(0, 0, 1280, 720);
        grad.addColorStop(0, '#1e2430');
        grad.addColorStop(0.5, '#2b3242');
        grad.addColorStop(1, '#151922');
        ctx.fillStyle = grad;
        ctx.fillRect(0, 0, 1280, 720);
        // Subtle studio backdrop circles
        ctx.fillStyle = 'rgba(245, 194, 66, 0.14)';
        ctx.beginPath(); ctx.arc(960, 240, 190, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = 'rgba(139, 116, 255, 0.12)';
        ctx.beginPath(); ctx.arc(320, 320, 220, 0, Math.PI * 2); ctx.fill();
        // Progress bar mock at bottom
        ctx.fillStyle = 'rgba(255,255,255,0.22)';
        ctx.fillRect(24, 686, 1232, 4);
        ctx.fillStyle = '#ff0033';
        ctx.fillRect(24, 686, 310, 4);
      }
      paint();
      // Build a real 9-second WAV audio data URL or seekable WebM so native C++ vid.currentTime seeks across isolated worlds
      const sampleRate = 8000;
      const durationSec = 9;
      const numSamples = sampleRate * durationSec;
      const wavBuf = new ArrayBuffer(44 + numSamples * 2);
      const view = new DataView(wavBuf);
      const writeStr = (off, s) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)); };
      writeStr(0, 'RIFF'); view.setUint32(4, 36 + numSamples * 2, true); writeStr(8, 'WAVE');
      writeStr(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
      view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
      writeStr(36, 'data'); view.setUint32(40, numSamples * 2, true);

      const vid = document.getElementById('vid');
      vid.poster = canvas.toDataURL('image/png');
      vid.src = URL.createObjectURL(new Blob([wavBuf], { type: 'audio/wav' }));
      await new Promise((r) => vid.addEventListener('loadedmetadata', r, { once: true }));

      if (withJson3Fetch) {
        await fetch('/api/timedtext?v=elon_test&fmt=json3');
      }
    };
  </script>
</body>
</html>`;

const server = createServer((req, res) => {
  if (req.url === '/article') {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end('<article><p>The security researcher reported the vulnerability.</p></article>');
    return;
  }
  if (req.url.startsWith('/api/timedtext')) {
    res.setHeader('Content-Type', 'application/json; charset=utf-8');
    res.end(YT_JSON3_MOCK);
    return;
  }
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.end(PAGE_HTML);
});

const profileDir = path.join(root, '.browser-profile-universal-test');
fs.rmSync(profileDir, { recursive: true, force: true });

let context;
(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const extension = path.join(root, 'tab-extension');

  context = await chromium.launchPersistentContext(profileDir, {
    channel: 'chromium',
    headless: true,
    args: [
      `--disable-extensions-except=${extension}`,
      `--load-extension=${extension}`,
      '--autoplay-policy=no-user-gesture-required',
    ],
    viewport: { width: 1200, height: 720 },
  });

  const sw = context.serviceWorkers()[0] || (await context.waitForEvent('serviceworker'));

  // Stub batch translator inside SW so E2E test runs deterministically offline with 0 external network calls
  await sw.evaluate((dict) => {
    globalThis.__TranlateTranslator.translateSubtitleBatch = async (items) => ({
      isDraft: false,
      providerLabel: '✨ Gemini AI',
      translations: items.map((it) => ({
        id: it.id,
        translation: dict[it.text] || `[VI] ${it.text}`,
      })),
    });
  }, MOCK_TRANSLATIONS);

  // 1. Verify Tier 1 (Intercepted json3 + Sentence Coalescing + Mid-sentence Karaoke Grey->White!)
  const page = await context.newPage();
  await page.goto(`${base}/watch?v=elon_test`);
  await page.evaluate(() => window.setupMockVideo(true));

  // Seek real media element to 2.15s (roughly halfway through the merged 0.20s..4.80s sentence!)
  await page.evaluate(() => {
    const vid = document.getElementById('vid');
    vid.currentTime = 2.15;
    vid.dispatchEvent(new Event('timeupdate'));
  });

  await page.waitForTimeout(350);

  const snapshot1 = await page.evaluate(() => {
    const host = document.querySelector('[data-tranlate-overlay]');
    if (!host || !host.shadowRoot) return null;
    const pill = host.shadowRoot.querySelector('.pill');
    const source = host.shadowRoot.querySelector('[data-role="source"]')?.textContent || '';
    const spans = [...host.shadowRoot.querySelectorAll('.tw')].map((el) => ({
      word: el.textContent,
      spoken: el.classList.contains('spoken'),
    }));
    return {
      hidden: pill?.hidden ?? true,
      source,
      spans,
      spokenWords: spans.filter((s) => s.spoken).map((s) => s.word).join(' '),
      upcomingWords: spans.filter((s) => !s.spoken).map((s) => s.word).join(' '),
    };
  });

  assert(snapshot1 && !snapshot1.hidden, 'In-player Shadow-DOM subtitle pill must be visible: ' + JSON.stringify(snapshot1));
  assert.equal(
    snapshot1.source,
    "You don't have to be a genius to learn as fast as Elon Musk.",
    'Fragmented json3 events must coalesce into a complete sentence'
  );
  assert(
    snapshot1.spokenWords.includes('Bạn không cần') && snapshot1.upcomingWords.includes('Elon Musk.'),
    `Expected progressive karaoke split (spoken white + upcoming grey), got: ${JSON.stringify(snapshot1)}`
  );

  // Save visual verification screenshot matching the user's reference UI!
  await page.screenshot({ path: path.join(__dirname, 'universal-subtitle-preview.png') });

  // 2. Verify Instant Seek (0ms lag to Cue #2 at 6.2s)
  await page.evaluate(() => {
    const vid = document.getElementById('vid');
    vid.currentTime = 6.2;
    vid.dispatchEvent(new Event('seeked'));
    vid.dispatchEvent(new Event('timeupdate'));
  });
  await page.waitForTimeout(120);

  const snapshotSeek = await page.evaluate(() => {
    const host = document.querySelector('[data-tranlate-overlay]');
    return {
      source: host.shadowRoot.querySelector('[data-role="source"]')?.textContent || '',
      target: host.shadowRoot.querySelector('[data-role="target"]')?.textContent || '',
    };
  });
  assert.equal(snapshotSeek.source, 'The secret is thinking from first principles.');
  assert.equal(snapshotSeek.target, 'Bí quyết nằm ở cách tư duy từ những nguyên lý đầu tiên.');

  // 3. Verify Tier 3 (No-subtitle Douyin-style video receiving Tab-Audio / Bridge subtitles inside player)
  const douyinPage = await context.newPage();
  await douyinPage.goto(`${base}/douyin-nosub`);
  await douyinPage.evaluate(() => window.setupMockVideo(false));
  await douyinPage.bringToFront();

  await sw.evaluate(async () => {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    await chrome.tabs.sendMessage(tab.id, {
      action: 'tranlate-bridge-subtitles',
      subtitles: [
        {
          source: '真相终于浮出水面。',
          translation: 'Sự thật cuối cùng đã được đưa ra ánh sáng.',
          isPartial: false,
          sourceMode: 'Gemini Audio',
          duration: 3.0,
        },
      ],
    });
  });
  await douyinPage.waitForTimeout(150);

  const snapshotTier3 = await douyinPage.evaluate(() => {
    const host = document.querySelector('[data-tranlate-overlay]');
    return {
      hidden: host?.shadowRoot?.querySelector('.pill')?.hidden ?? true,
      source: host?.shadowRoot?.querySelector('[data-role="source"]')?.textContent || '',
      target: host?.shadowRoot?.querySelector('[data-role="target"]')?.textContent || '',
      badge: host?.shadowRoot?.querySelector('[data-role="badge"]')?.textContent || '',
    };
  });
  assert.equal(snapshotTier3.hidden, false);
  assert.equal(snapshotTier3.source, '真相终于浮出水面。');
  assert.equal(snapshotTier3.target, 'Sự thật cuối cùng đã được đưa ra ánh sáng.');

  // 4. Verify In-Page Manga / Image / Canvas Translator (overlays Vietnamese bubbles & scrolls smoothly with page)
  await douyinPage.evaluate(() => {
    document.body.style.minHeight = '2600px';
    const wrap = document.createElement('div');
    wrap.id = 'mangaWrap';
    wrap.style.marginTop = '120px';
    const c = document.createElement('canvas');
    c.id = 'mangaCanvas';
    c.width = 600;
    c.height = 800;
    c.style.width = '600px';
    c.style.height = '800px';
    const ctx = c.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, 600, 800);
    wrap.appendChild(c);
    document.body.appendChild(wrap);
  });

  await sw.evaluate(() => {
    globalThis.__origFetchForImageTest = globalThis.fetch;
    globalThis.fetch = async (url, init) => {
      if (String(url).includes('/health')) {
        return new Response(JSON.stringify({ ok: true, port: 19876 }), { status: 200 });
      }
      if (String(url).includes('/ocr-image')) {
        return new Response(
          JSON.stringify({
            ok: true,
            blocks: [
              {
                id: 'b0',
                text: "You don't have to be a genius to learn as fast as Elon Musk.",
                x: 0.15,
                y: 0.2,
                w: 0.5,
                h: 0.12,
                lineCount: 2,
                isDarkBg: false,
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return globalThis.__origFetchForImageTest(url, init);
    };
  });

  await sw.evaluate(async () => {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    await chrome.tabs.sendMessage(tab.id, {
      action: 'tranlate-translate-page-images',
      enableAutoScroll: true,
    });
  });

  await douyinPage.waitForFunction(() => {
    const anchor = document.querySelector('[data-tranlate-img-anchor="1"]');
    const bubble = anchor?.shadowRoot?.querySelector('.bubble');
    return bubble && bubble.textContent.includes('Elon Musk');
  });

  const scrollCheck = await douyinPage.evaluate(async () => {
    const c = document.getElementById('mangaCanvas');
    const anchor = document.querySelector('[data-tranlate-img-anchor="1"]');
    const bubble = anchor.shadowRoot.querySelector('.bubble');
    const beforeCanvasTop = c.getBoundingClientRect().top;
    const beforeAnchorTop = anchor.getBoundingClientRect().top;
    window.scrollBy(0, 320);
    await new Promise((r) => requestAnimationFrame(r));
    const afterCanvasTop = c.getBoundingClientRect().top;
    const afterAnchorTop = anchor.getBoundingClientRect().top;
    return {
      bubbleText: bubble.textContent,
      deltaBefore: Math.abs(beforeCanvasTop - beforeAnchorTop),
      deltaAfter: Math.abs(afterCanvasTop - afterAnchorTop),
      movedByScroll: Math.round(beforeAnchorTop - afterAnchorTop),
    };
  });
  assert.equal(scrollCheck.bubbleText, 'Bạn không cần phải là thiên tài để học nhanh như Elon Musk.');
  assert.ok(scrollCheck.deltaBefore <= 1, 'Overlay anchor aligns with canvas before scroll');
  assert.ok(scrollCheck.deltaAfter <= 1, 'Overlay anchor moves in lockstep with canvas during scroll');
  assert.equal(scrollCheck.movedByScroll, 320);

  const article = await context.newPage();
  await article.goto(`${base}/article`);
  await sw.evaluate(async url => {
    const tabs = await chrome.tabs.query({});
    const tab = tabs.find(candidate => candidate.url === url);
    await chrome.tabs.sendMessage(tab.id, { action: 'translate-visible-article' }, { frameId: 0 });
  }, article.url());
  assert.equal(await article.locator('[data-tranlate-article]').textContent(),
    '[VI] The security researcher reported the vulnerability.');
  assert.equal(await article.locator('article p').textContent(),
    'The security researcher reported the vulnerability.');
  console.log('UNIVERSAL_SUBTITLES_E2E_PASS', JSON.stringify({ snapshot1, snapshotSeek, snapshotTier3, scrollCheck, article: 'PASS' }));
})()
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  })
  .finally(async () => {
    if (context) await context.close();
    server.closeAllConnections?.();
    server.close();
    fs.rmSync(profileDir, { recursive: true, force: true });
  });
