(() => {
  if (globalThis.__tranlateStop) globalThis.__tranlateStop();
  let video;
  let revision = Date.now();
  let previous = '';
  let previousTime = null;
  let previousWall = null;
  let inFlight = false;

  function bump() {
    revision++;
  }

  function bind(next) {
    if (video) {
      for (const event of ['seeking', 'emptied', 'loadstart']) {
        video.removeEventListener(event, bump);
      }
    }
    video = next;
    bump();
    if (video) {
      for (const event of ['seeking', 'emptied', 'loadstart']) {
        video.addEventListener(event, bump);
      }
    }
  }

  function computeOverlayRect(videoRect) {
    if (!videoRect || videoRect.width <= 40 || videoRect.height <= 40) return null;
    const host = document.querySelector('[data-tranlate-overlay]');
    const pill = host?.shadowRoot?.querySelector('.pill:not([hidden])');
    if (!pill) return null;
    const pr = pill.getBoundingClientRect();
    if (pr.width <= 4 || pr.height <= 4) return null;
    return {
      x: Math.max(0, Math.min(1, (pr.left - videoRect.left) / videoRect.width)),
      y: Math.max(0, Math.min(1, (pr.top - videoRect.top) / videoRect.height)),
      width: Math.max(0, Math.min(1, pr.width / videoRect.width)),
      height: Math.max(0, Math.min(1, pr.height / videoRect.height)),
    };
  }

  async function tick() {
    if (inFlight) return;
    const videos = [...document.querySelectorAll('video')].filter((v) => {
      const r = v.getBoundingClientRect();
      return (
        r.width > 40 &&
        r.height > 40 &&
        r.bottom > 20 &&
        r.right > 20 &&
        r.top < innerHeight - 20 &&
        r.left < innerWidth - 20
      );
    });
    videos.sort(
      (a, b) =>
        Number(a.paused) - Number(b.paused) ||
        b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight
    );
    if (videos[0] !== video) bind(videos[0]);

    const src = `${location.href}|${video?.currentSrc || ''}`;
    const now = performance.now() / 1000;
    const time = video?.currentTime || 0;
    if (src !== previous) {
      previous = src;
      bump();
    }
    if (
      previousTime !== null &&
      video &&
      !video.paused &&
      Math.abs(time - previousTime - (now - previousWall) * video.playbackRate) > 1.45
    ) {
      bump();
    }
    previousTime = time;
    previousWall = now;

    let caption = '';
    if (video) {
      const tracks = [...video.textTracks].filter(
        (t) => ['captions', 'subtitles'].includes(t.kind) && ['showing', 'hidden'].includes(t.mode)
      );
      caption = tracks
        .flatMap((t) => [...(t.activeCues || [])].map((c) => c.text || ''))
        .join(' ')
        .trim();
    }
    if (!caption) {
      for (const selector of [
        '.ytp-caption-segment',
        '.bpx-player-subtitle-panel-text',
        '.bilibili-player-video-subtitle-panel-text',
      ]) {
        const text = [...document.querySelectorAll(selector)]
          .filter((el) => el.getClientRects().length)
          .map((el) => el.textContent.trim())
          .join(' ');
        if (text) {
          caption = text;
          break;
        }
      }
    }

    const r = video?.getBoundingClientRect();
    const state = {
      revision,
      src,
      currentTime: time,
      paused: !video || video.paused || video.seeking,
      playbackRate: video?.playbackRate || 1,
      caption,
      overlayRect: computeOverlayRect(r),
      rect: r
        ? {
            x: r.x,
            y: r.y,
            width: r.width,
            height: r.height,
            viewportWidth: innerWidth,
            viewportHeight: innerHeight,
          }
        : null,
    };

    inFlight = true;
    try {
      await chrome.runtime.sendMessage({ target: 'background', action: 'state', state });
    } catch {
      stop();
    } finally {
      inFlight = false;
    }
  }

  const timer = setInterval(tick, 120);

  function stop() {
    clearInterval(timer);
    bind(null);
    chrome.runtime.onMessage.removeListener(listener);
    delete globalThis.__tranlateStop;
  }

  function listener(m) {
    if (m.action === 'tranlate-stop') stop();
  }

  chrome.runtime.onMessage.addListener(listener);
  globalThis.__tranlateStop = stop;
  tick();
})();
