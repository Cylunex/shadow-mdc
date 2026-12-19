// Only consume media explicitly published by the page. Never create accounts.
import { collectHrefCards, fetchText, unescape } from '../util/http.js';
import { capturePage } from '../util/browser-fetch.js';
import { kvsFlashvarsParser } from './factory.js';

async function readPage(url, base) {
  const { status, body } = await fetchText(url, { referer: base + '/', headers: UA_REF });
  if (status >= 400) throw Object.assign(new Error(`HTTP ${status}`), { status });
  return body;
}

function pageResult(items, page) {
  return { items, hasMore: !!items.length, nextCursor: items.length ? { page: page + 1 } : null };
}

function categoryLinks(base, folder, parse) {
  return {
    base,
    categoryTemplate: `/${folder}/{slug}/`,
    async categories() {
      const html = await readPage(base + '/', base);
      const result = new Map();
      const links = /<a\b[^>]*\bhref=["']\/([\w-]+)\/([\w-]+)\/?["'][^>]*>([\s\S]{1,300}?)<\/a>/gi;
      for (const [, kind, id, body] of html.matchAll(links)) {
        const displayName = decode(body);
        if (kind === folder && displayName && displayName.length <= 100) result.set(id, { id, displayName });
      }
      return [...result.values()].slice(0, 100);
    },
    async categoryPage(id, cursor) {
      if (!/^[\w-]{1,100}$/.test(id)) throw new Error('无效分类');
      const page = Math.max(1, cursor?.page ?? 1);
      const url = `${base}/${folder}/${id}/` + (page > 1 ? `${page}/` : '');
      return pageResult(parse(await readPage(url, base)), page);
    },
  };
}

function detailUrl(card, base, path) {
  const page = new URL(card.pageUrl || path, base);
  if (page.origin !== base || page.username || page.password) throw new Error('无效详情页');
  return page.href;
}

const UA = { 'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36' };
const UA_REF = { ...UA, 'accept-language': 'zh-CN,zh;q=0.9' };

function decode(s) {
  return String(s || '')
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&nbsp;/g, ' ')
    .replace(/<[^>]+>/g, '').replace(/\s+/g, ' ').trim();
}
function dur(text) {
  const m = /(\d{1,2}):(\d{2})(?::(\d{2}))?/.exec(String(text || ''));
  return m ? (m[3] ? `${m[1]}:${m[2]}:${m[3]}` : `${m[1]}:${m[2]}`) : null;
}

/* ───────────────────────────── 18J ───────────────────────────── */

const J18 = 'https://18j.tv';

function cards18j(html) {
  const current = collectHrefCards(html, {
    site: '18j', base: J18,
    hrefRe: /href=["'](\/v\/([\w-]+)\/?)["']/gi,
  });
  if (current.length) return current;
  const out = [];
  const seen = new Set();
  const chunks = String(html).split(/<a href="\/artdetail-/).slice(1);
  for (const raw of chunks) {
    const id = (/^(\d+)\/"/.exec(raw) || [])[1];
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const seg = raw.slice(0, 1800);
    const title = decode(
      (/<div class="[^"]*post-item-title[^"]*">\s*<p>([\s\S]{0,220}?)<\/p>/.exec(seg) || [])[1]
      || (/\balt="([^"]{4,200})"/.exec(seg) || [])[1]
      || (/\btitle="([^"]{4,200})"/.exec(seg) || [])[1]
      || '',
    );
    const bg = (/background-image:\s*url\((?:&quot;|"|')?([^"'&]+)(?:&quot;|"|')?\)/.exec(seg) || [])[1] || '';
    const cover = bg && /^https?:/i.test(bg) ? bg : null;
    const date = decode((/<div class="[^"]*post-item-desc[^"]*">([\s\S]{0,160}?)<\/div>/.exec(seg) || [])[1] || '');
    out.push({
      site: '18j',
      id,
      title: title || `18J ${id}`,
      cover,
      duration: dur(date),
      pageUrl: `${J18}/artdetail-${id}/`,
      aspect: 'horizontal',
      extra: { date: date.slice(0, 30) },
    });
  }
  return out;
}

export const e18j = {
  id: '18j', name: '18J', displayName: '18J.TV',
  ...categoryLinks(J18, 't', cards18j),
  parseListing: cards18j,
  async nextPage(cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const url = page === 1 ? J18 + '/' : `${J18}/new/${page}/`;
    return pageResult(cards18j(await readPage(url, J18)), page);
  },
  async search(q, cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const url = `${J18}/s/?wd=${encodeURIComponent(q.trim())}&page=${page}`;
    return pageResult(cards18j(await readPage(url, J18)), page);
  },
  async resolve(card) {
    const pageUrl = detailUrl(card, J18, `/artdetail-${card.id}/`);
    const body = await readPage(pageUrl, J18);
    const raw = body.match(/"contentUrl"\s*:\s*"([^"]+)"/i)?.[1] ||
      body.match(/https?:\/\/[^"'\s<>\\]+\.m3u8[^"'\s<>\\]*/i)?.[0];
    const url = unescape(raw);
    if (!/^https?:\/\/\S+\.m3u8(?:[?#]|$)/i.test(url)) throw new Error('页面未提供 HLS 地址');
    return { url, type: 'hls', qualities: [{ label: '自动', url }], referer: pageUrl };
  },
};

/* ───────────────────────────── AVJB ───────────────────────────── */

const AVJB = 'https://avjb.com';

function cardsAvjb(html) {
  const out = [];
  const seen = new Set();
  const re = /<a href="(https:\/\/avjb\.com\/video\/(\d+)\/[^"]+\/)"\s+title="([^"]*)"[\s\S]{0,600}?<img[^>]+src="([^"]+)"/g;
  for (const m of String(html).matchAll(re)) {
    const id = m[2];
    if (seen.has(id)) continue;
    seen.add(id);
    out.push({
      site: 'avjb',
      id,
      title: decode(m[3]) || `AVJB ${id}`,
      cover: m[4] && /^https?:/i.test(m[4]) ? m[4] : null,
      duration: null,
      pageUrl: m[1],
      aspect: 'horizontal',
      extra: {},
    });
  }
  return out;
}

export const avjb = {
  id: 'avjb',
  name: 'AVJB',
  displayName: 'AVJB',
  async nextPage(cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const urls = page <= 1 ? [`${AVJB}/`] : [`${AVJB}/latest-updates/${page}/`, `${AVJB}/?page=${page}`];
    for (const url of urls) {
      try {
        const { status, body } = await fetchText(url, { referer: AVJB + '/', headers: UA_REF });
        if (status >= 400) continue;
        const items = cardsAvjb(body);
        if (items.length) return { items, nextCursor: { page: page + 1 }, hasMore: true };
      } catch { /* next */ }
    }
    return { items: [], nextCursor: null, hasMore: false };
  },
  async search(q, cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const url = `${AVJB}/search/?q=${encodeURIComponent(String(q || ''))}` + (page > 1 ? `&page=${page}` : '');
    try {
      const { status, body } = await fetchText(url, { referer: AVJB + '/', headers: UA_REF });
      if (status >= 400) return { items: [], nextCursor: null, hasMore: false };
      const items = cardsAvjb(body);
      return { items, nextCursor: items.length ? { page: page + 1 } : null, hasMore: items.length > 0 };
    } catch { return { items: [], nextCursor: null, hasMore: false }; }
  },
  async resolve(card) {
    const pageUrl = card.pageUrl || `${AVJB}/video/${card.id}/`;
    const { status, body } = await fetchText(pageUrl, { referer: AVJB + '/', headers: UA_REF });
    if (status >= 400) throw new Error(`avjb 详情页 HTTP ${status}`);
    // 1) 外链 m3u8（免费片走这条）
    const hls = (body.match(/https?:\/\/[^"'\s<>\\]+\.m3u8[^"'\s<>\\]*/i) || [])[0];
    if (hls) return { url: hls, type: 'hls', qualities: [{ label: '自动', url: hls }], referer: pageUrl };
    // 2) KVS 的 currentVideoURL（可能带 function/0/ 前缀）
    const raw = (body.match(/currentVideoURL\s*=\s*"([^"]+)"/) || [])[1] || '';
    const mp4 = raw.replace(/^function\/0\//, '');
    if (mp4 && /^https?:/i.test(mp4)) {
      // 探一下能不能取：免费片 206，VIP 片 404
      try {
        // 只要状态码：取 1KB 就断开
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 15000);
        const r = await fetch(mp4, { headers: { ...UA, Referer: pageUrl, Range: 'bytes=0-1023' }, signal: ctrl.signal, redirect: 'follow' });
        clearTimeout(timer);
        const ok = r.status === 200 || r.status === 206;
        await r.body?.cancel?.();
        if (ok) return { url: mp4, type: 'mp4', qualities: [{ label: '原画', url: mp4 }], referer: pageUrl };
      } catch { /* 落到下面报错 */ }
    }
    // 3) VIP 片：退到页面上的预览片段（能播，但只是预览）
    const preview = (body.match(/https?:\/\/[^"'\s<>\\]+_preview\.mp4\/?/i) || [])[0];
    if (preview) {
      return {
        url: preview,
        type: 'mp4',
        qualities: [{ label: '预览', url: preview }],
        referer: pageUrl,
        preview: true,
      };
    }
    throw new Error('avjb 该片需要 VIP（页面只有门禁地址，连预览都没有）');
  },
};

/* ───────────────────────────── 91rb ───────────────────────────── */

const RB = 'https://www.91rb.net';

function cards91rb(html) {
  const links = html.split(RB + '/videos/').join('/videos/');
  return collectHrefCards(links, {
    site: '91rb', base: RB,
    hrefRe: /href=["'](\/videos\/(\d+)\/[^"']*)["']/gi,
  });
}

export const rb91 = {
  id: '91rb', name: '91rb', displayName: '91rb',
  ...categoryLinks(RB, 'categories', cards91rb),
  parseListing: cards91rb,
  async nextPage(cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const url = page === 1 ? RB + '/' : `${RB}/latest-updates/${page}/`;
    return pageResult(cards91rb(await readPage(url, RB)), page);
  },
  async search(q, cursor) {
    const page = Math.max(1, cursor?.page ?? 1);
    const url = `${RB}/search?wd=${encodeURIComponent(q.trim())}&page=${page}`;
    return pageResult(cards91rb(await readPage(url, RB)), page);
  },
  async resolve(card) {
    const pageUrl = detailUrl(card, RB, `/videos/${card.id}/`);
    const body = await readPage(pageUrl, RB);
    const stream = kvsFlashvarsParser(body);
    if (stream) return { ...stream, referer: pageUrl };
    const shot = await capturePage(pageUrl, { timeoutMs: 20000, waitMs: 10000 });
    const url = shot?.media.find(u => /\.m3u8(?:[?#]|$)/i.test(u) && !/preview|trailer/i.test(u));
    if (!url) throw Object.assign(new Error('详情页未提供公开播放源'), { status: 422 });
    return { url, type: 'hls', qualities: [{ label: '自动', url }], referer: pageUrl };
  },
};
