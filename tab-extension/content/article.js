(() => {
  let busy = false;
  let generation = 0;
  const translated = new WeakMap();

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local' || !changes.tranlateSettings) return;
    generation++;
    document.querySelectorAll('[data-tranlate-article]').forEach(node => node.remove());
  });

  async function translateVisibleArticle() {
    if (busy) throw new Error('Đang dịch bài viết');
    const root = document.querySelector('.articlebody, .post-body, article, [role="main"], main')
      || document.body;
    const paragraphs = [...root.querySelectorAll('p, h1, h2, h3, li')].filter(node =>
      !node.closest('[data-tranlate-article], nav, aside, footer, form') &&
      !node.querySelector('p, li') && node.innerText.trim().length >= 12
    );
    const visible = paragraphs.filter(node => {
      const rect = node.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0 && rect.bottom > 0 &&
        rect.top < innerHeight + 400 && translated.get(node)?.isConnected !== true;
    }).slice(0, 18);
    if (!visible.length) return 0;
    busy = true;
    const currentGeneration = generation;
    const url = location.href;
    try {
      let count = 0;
      for (let offset = 0; offset < visible.length; offset += 6) {
        const nodes = visible.slice(offset, offset + 6);
        const items = nodes.map((node, i) => ({ id: String(i), text: node.innerText.trim() }));
        const start = paragraphs.indexOf(nodes[0]);
        const contextBefore = [document.title, ...paragraphs.slice(Math.max(0, start - 2), start)
          .map(node => node.innerText.trim())].join('\n');
        const result = await chrome.runtime.sendMessage({
          target: 'background', action: 'translate-batch', items, contextBefore,
        });
        if (currentGeneration !== generation || url !== location.href) return count;
        if (!result?.ok) throw new Error(result?.error || 'API dịch không phản hồi');
        for (const entry of result.translations || []) {
          const i = Number(entry.id);
          const source = nodes[i];
          if (!source?.isConnected || source.innerText.trim() !== items[i].text || !entry.translation) continue;
          const translation = document.createElement('div');
          translation.dataset.tranlateArticle = '';
          translation.textContent = entry.translation;
          Object.assign(translation.style, {
            borderInlineStart: '3px solid #8b5cf6', paddingInlineStart: '0.75em',
            marginBlock: '0.25em 1em', whiteSpace: 'pre-wrap',
          });
          source.after(translation);
          translated.set(source, translation);
          count++;
        }
      }
      return count;
    } finally {
      busy = false;
    }
  }

  chrome.runtime.onMessage.addListener((message, _sender, reply) => {
    if (message.action !== 'translate-visible-article') return false;
    translateVisibleArticle().then(
      count => reply({ ok: true, count }),
      error => reply({ ok: false, error: error.message }),
    );
    return true;
  });
})();
