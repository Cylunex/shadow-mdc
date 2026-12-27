import test from 'node:test';
import { publishedPlayer, xhParseWatch, xhWatchPage, xhamster } from '../src/plugins/core_rest.js';
import fs from 'node:fs';
import { capturePage } from '../src/util/browser-fetch.js';
import assert from 'node:assert/strict';
import { e18j, rb91 } from '../src/plugins/newwave2.js';
import { mainVideo, navigationCategories, okxxx, porntop, variantPlayer } from '../src/plugins/extras.js';
import { listingSearchPath, playerManifest } from '../src/plugins/extras_batch2.js';
import { extractCategoryLinks } from '../src/plugins/category-discovery.js';
import express from 'express';
import { once } from 'node:events';
import { browseFirstPage } from '../src/util/list-cache.js';
import { createMediaRouter, rewritePlaylist } from '../src/routes/media.js';
import { hsexWatchPage } from '../src/plugins/aggregators.js';
import { xvideos, xvParseWatch } from '../src/plugins/xvideos.js';

test('watch metadata only accepts the published public video on the source CDN', () => {
  const url = 'https://fixture.xvideos-cdn.com/test/movie.mp4?key=fixture';
  const markup = (contentUrl, overrides = {}) => '<script type="application/ld+json">' +
    JSON.stringify({ '@type': 'VideoObject', contentUrl, ...overrides }) + '</script>';
  const prefix = '{"is_premium":false}';
  assert.equal(xvParseWatch(prefix + markup(url)).url, url);
  assert.equal(xvParseWatch(prefix + '<script type="application/ld+json">[</script>' + markup(url)).url, url);
  assert.equal(xvParseWatch(markup(url)), null);
  assert.equal(xvParseWatch(prefix + markup(url, { '@type': 'ImageObject' })), null);
  assert.equal(xvParseWatch(prefix + markup(url, { isAccessibleForFree: false })), null);
  assert.equal(xvParseWatch(prefix + '{"is_private":true}' + markup(url)), null);
  for (const value of ['invalid', url.replace('https:', 'http:'), url.replace('movie', 'preview'),
    url.replace('fixture.', 'user@fixture.'), url.replace('.com/', '.com.example.org/'), url.replace('mp4', 'js')]) {
    assert.equal(xvParseWatch(prefix + markup(value)), null);
  }
  const primary = 'https://example.com/main.m3u8';
  assert.equal(xvParseWatch(prefix + markup(url) + 'html5player.setVideoHLS("' + primary + '")').url, primary);
});

test('a watch fallback is bound to its original source and item', async () => {
  const pageUrl = hsexWatchPage({ id: '123' });
  assert.equal(hsexWatchPage({ id: '123', pageUrl }), pageUrl);
  assert.throws(() => hsexWatchPage({ id: '124', pageUrl }));
  assert.throws(() => hsexWatchPage({ id: '123', pageUrl: pageUrl + '?next=1' }));
  assert.throws(() => hsexWatchPage({ id: '../bad' }));
  await assert.rejects(xvideos.resolve({ id: 'abc', pageUrl: 'https://example.com/video.abc/test' }));
});

test('listing paths keep the original link and deduplicate repeated cards', () => {
  for (const [source, path, id] of [
    [e18j, '/v/Ab_9-42/', 'Ab_9-42'],
    [rb91, '/videos/41/film/', '41'],
    [okxxx, '/video/42/', '42'],
    [porntop, '/video/43/film/', '43'],
    [porntop, '/videos/44/film/', '44'],
  ]) {
    const html = `<a class="card" href="${path}" title="A"></a>`;
    const cards = source.parseListing(html + html);
    assert.equal(cards.length, 1);
    assert.equal(cards[0].id, id);
    assert.equal(new URL(cards[0].pageUrl).pathname, path);
    assert.deepEqual(source.parseListing('<a href="/category/45/">changed</a>'), []);
    assert.deepEqual(source.parseListing(`<a href="https://other.example.com${path}">offsite</a>`), []);
  }
});

test('public player metadata accepts an extensionless HLS master and rejects non-web values', () => {
  const url = 'https://example.com/watch?id=1&lang=en';
  const player = playerManifest('<div data-player="{&quot;hls&quot;:[0,&quot;https://example.com/watch?id=1&amp;lang=en&quot;]}">');
  assert.equal(player.type, 'hls');
  assert.equal(player.url, url);
  assert.equal(playerManifest('{"hls":"file:///example.m3u8"}'), null);
  assert.equal(playerManifest('{"poster":"https://example.com/a.jpg"}'), null);
});

test('fallback video selection excludes trailers, previews and unrelated resources', () => {
  const previews = ['preview.m3u8', 'sample_tr.mp4', 'ads/main.m3u8', 'thumb_720p.mp4', 'banner.mp4']
    .map(path => 'https://example.com/' + path);
  assert.equal(mainVideo(previews), undefined);
  const main = 'https://example.com/main.m3u8?x=1';
  assert.equal(mainVideo([...previews, 'https://example.com/film_720p.mp4', main]), main);
});

test('resolve relative playlist resources against the final CDN URL', () => {
  const result = rewritePlaylist('#EXTM3U\n#EXT-X-MAP:URI="init"\n../segment.ts',
    'https://cdn.example.com/a/master/index', '/api', 'https://example.com/');
  assert.match(result, /URI="\/api\/hls\?/);
  const url = new URL(result.split('\n')[2], 'https://example.com');
  assert.equal(url.searchParams.get('u'), 'https://cdn.example.com/a/segment.ts');
  assert.equal(url.searchParams.get('r'), 'https://example.com/');
});

test('keep category links scoped to the same site and preserve mixed path styles', () => {
  const links = extractCategoryLinks(
    '<a href="/tags/news/"></a><a href="/channels/sports/"></a>' +
    '<a href="https://other.example.com/tags/elsewhere/"></a>' +
    '<a href="//bad@example.com/tags/unsafe/"></a>', 'https://example.com');
  assert.deepEqual(links.map(x => new URL(x.url).pathname), ['/tags/news/', '/channels/sports/']);
});

test('distinguish the manifest route from a progressive MP4', () => {
  const item = path => variantPlayer(`<source src="https://example.com/${path}" type="video/mp4">`);
  assert.equal(item('film.mp4/').type, 'hls');
  assert.equal(item('film.mp4').type, 'mp4');
  assert.equal(mainVideo(['https://example.com/52/film.mp4'], '52'), 'https://example.com/52/film.mp4');
  assert.equal(mainVideo(['https://example.com/52/film.mp4'], '5'), undefined);
});

test('navigation categories use the slug before the fixed suffix and skip foreign links', () => {
  const html = '<a href="/category/news/l/"></a><a href="/category/music/l/"></a>' +
    '<a href="/category/news/l/"></a><a href="https://other.example.com/category/no/l/"></a>' +
    '<a href="/category/wrong/"></a><a href="/categories/home-video"></a>';
  const base = 'https://example.com';
  const result = navigationCategories(html, base, /^\/category\/([\w-]+)\/l\/?$/);
  assert.deepEqual(result.map(x => x.id), ['news', 'music']);
  assert.equal(porntop.categoryPattern, '/category/{slug}/l/');
  assert.deepEqual(navigationCategories(html, base, /^\/categories\/([\w-]+)\/?$/),
    [{ id: 'home-video', displayName: 'home video' }]);
});

test('slug search keeps user input in a single path segment', () => {
  assert.equal(listingSearchPath(' two words ', 1), '/s/two-words/');
  assert.equal(listingSearchPath('a/b?c', 2), '/s/a%2Fb%3Fc/2/');
  assert.throws(() => listingSearchPath('..', 1));
});

test('a sandboxed browser can start under a root service with private TMPDIR', {
  skip: process.platform !== 'linux' || process.getuid() !== 0 ||
    !fs.existsSync('/usr/bin/chromium') || !fs.existsSync('/usr/bin/setpriv') ||
    ['0', 'false'].includes(process.env.SWIPEFEED_BROWSER_FETCH),
  timeout: 15000,
}, async () => {
  const saved = process.env.TMPDIR;
  const folder = fs.mkdtempSync('/tmp/swipefeed-private-');
  try {
    process.env.TMPDIR = folder;
    const page = await capturePage('data:text/html,' + '<div>sample</div>'.repeat(8),
      { selector: 'div', waitMs: 8000, timeoutMs: 10000 });
    assert.ok(page?.html.includes('<div>sample</div>'));
  } finally {
    if (saved === undefined) delete process.env.TMPDIR;
    else process.env.TMPDIR = saved;
    fs.rmSync(folder, { recursive: true, force: true });
  }
});


test('watch adapter selects main public sources and preserves their formats', () => {
  const page = sources => 'window.initials = ' + JSON.stringify({ xplayerSettings: { sources } }) + ';';
  const media = xhParseWatch(page({
    standard: { h264: [
      { url: 'https://example.com/preview.mp4' },
      { quality: '720p', url: '//example.com/main.mp4' },
      { url: 'https://example.com/main.mp4' },
    ] },
    hls: { h264: { url: 'https://example.com/index.m3u8' } },
  }));
  assert.equal(media.url, 'https://example.com/main.mp4');
  assert.deepEqual(media.qualities.map(q => q.type), ['mp4', 'hls']);
  assert.equal(xhParseWatch(page({ hls: { h264: 'opaque' } }) + 'https://example.com/ad.mp4'), null);
  assert.equal(xhParseWatch('<video src="https://example.com/preview.mp4">'), null);
  assert.equal(xhParseWatch(page({ standard: { h264: [{ url: 'javascript:void(0)' }] } })), null);
});

test('watch page must match the original secure site and requested item', () => {
  const pageUrl = xhamster.base + '/videos/one';
  assert.equal(xhWatchPage({ id: 'one', pageUrl }), pageUrl);
  const card = { id: 'one', pageUrl };
  const embed = xhamster.base + '/embed/one';
  assert.equal(publishedPlayer('<a href="' + embed + '">', card), true);
  const id = 'fixture-title-xhAb123';
  const titled = { id, pageUrl: xhamster.base + '/videos/' + id };
  const short = xhamster.base + '/embed/xhAb123';
  assert.equal(publishedPlayer('<a href="' + short + '">', titled), true);
  for (const href of [short + '4', short + '?q=1', short.replace('Ab', 'ab'),
    'https://example.com/embed/xhAb123', xhamster.base + '/embed/' + id, '']) {
    assert.equal(publishedPlayer('<a href="' + href + '">', titled), false);
  }
  for (const href of [embed + '-other', embed + '?user=1', 'https://example.com/embed/one', '']) {
    assert.equal(publishedPlayer('<a href="' + href + '">', card), false);
  }
  for (const url of ['https://example.com/videos/one', pageUrl + '?next=1',
    pageUrl.replace('://', '://user@'), pageUrl + '/two']) {
    assert.throws(() => xhWatchPage({ id: 'one', pageUrl: url }));
  }
});


async function mediaFixture(t, open) {
  const app = express();
  app.use('/api', createMediaRouter(open));
  const server = app.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => {
    server.close();
    server.closeAllConnections();
  });
  return (path, init) => fetch('http://127.0.0.1:' + server.address().port +
    '/api/' + path + '?u=https://example.org/clip', init);
}

test('HLS bytes arrive before upstream EOF, including Range and the sniffed prefix', { timeout: 5000 }, async (t) => {
  let pending;
  const get = await mediaFixture(t, async (_, headers) => {
    assert.equal(headers.Range, 'bytes=20-31');
    const body = new ReadableStream({
      start(controller) {
        pending = controller;
        controller.enqueue(Buffer.from('abc'));
        controller.enqueue(Buffer.from('defgh'));
      },
    });
    return new Response(body, { status: 206, headers: {
      'content-type': 'video/mp2t', 'content-range': 'bytes 20-31/90', 'content-length': '12',
    } });
  });
  const response = await get('hls', { headers: { Range: 'bytes=20-31' } });
  assert.equal(response.status, 206);
  assert.equal(response.headers.get('content-range'), 'bytes 20-31/90');
  const reader = response.body.getReader();
  const first = await reader.read();
  assert.ok(first.value.length > 0);
  pending.enqueue(Buffer.from('ijkl'));
  pending.close();
  const chunks = [first.value];
  for (;;) {
    const result = await reader.read();
    if (result.done) break;
    chunks.push(result.value);
  }
  assert.equal(Buffer.concat(chunks).toString(), 'abcdefghijkl');
});

test('HLS sniffs split playlists and bounds response size without buffering MP4', async (t) => {
  const replies = [
    new Response(new ReadableStream({
      start(controller) {
        for (const part of ['\uFEFF  #', 'EXT', 'M3U\n', 'https://example.org/seg.ts\n']) {
          controller.enqueue(Buffer.from(part));
        }
        controller.close();
      },
    })),
    new Response(Buffer.alloc(2 ** 21 + 1), { headers: { 'content-type': 'application/vnd.apple.mpegurl' } }),
    new Response(Buffer.from('abcde')),
    new Response('error', { status: 416 }),
    new Response('partial', { status: 206, headers: { 'content-type': 'application/vnd.apple.mpegurl' } }),
  ];
  const get = await mediaFixture(t, () => {
    const { status, body, headers } = replies.shift();
    return { status, body, headers, url: 'https://example.org/list' };
  });
  const playlist = await get('hls');
  assert.match(await playlist.text(), /^#EXTM3U\n.*\/hls\?u=https%3A/);
  assert.equal((await get('hls')).status, 502);
  assert.equal(await (await get('stream')).text(), 'abcde');
  assert.equal((await get('hls')).status, 416);
  assert.equal((await get('hls')).status, 502);
});

test('leaving a swipe cancels the active upstream transfer', { timeout: 5000 }, async (t) => {
  let notify;
  const cancelled = new Promise(resolve => { notify = resolve; });
  const get = await mediaFixture(t, async (_, __, ctrl) => {
    const body = new ReadableStream({
      start(controller) {
        controller.enqueue(Buffer.from('playing...'));
        ctrl.signal.addEventListener('abort', () => {
          controller.error(new Error('closed'));
          notify();
        });
      },
    });
    return new Response(body);
  });
  const response = await get('hls');
  await response.body.cancel();
  await cancelled;
});


test('browse coalesces first-page requests, skips empty/large results and separates sites', async () => {
  let calls = 0;
  const produce = async () => {
    calls += 1;
    if (calls === 1) return { items: [] };
    if (calls === 2) return { items: ['x'.repeat(262144)] };
    return { items: [calls] };
  };
  await browseFirstPage('fixture', produce);
  await browseFirstPage('fixture', produce);
  const results = await Promise.all([1, 2, 3].map(() => browseFirstPage('fixture', produce)));
  assert.deepEqual(results.map(r => r.items[0]), [3, 3, 3]);
  assert.deepEqual(await browseFirstPage('fixture', produce), { items: [3] });
  assert.deepEqual(await browseFirstPage('other', produce), { items: [4] });
});
