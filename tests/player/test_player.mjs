#!/usr/bin/env node
/* The player inside a page: how it starts, stops, fails, shares the page and leaves it again.
 *
 *   node tests/player/test_player.mjs [part of a test name]
 *
 * Needs Node 22+ and Chrome/Chromium (CHROME_PATH, as for scripts/capture.mjs); no packages, no network, no picture files:
 * a tiny two-layer scene is painted in the page. What frames look like is not tested here (the example capture does that).
 * The tests share one browser and run a few at a time, each on its own page in its own window, so that all count as visible.
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const src = fileURLToPath(new URL('../../runtime/src/', import.meta.url));
const player = fs.readdirSync(src).filter((f) => f.endsWith('.js')).sort().map((f) => fs.readFileSync(path.join(src, f), 'utf8')).join('\n');

// a 240 x 160 picture: a plain ground and a swaying leaf. mount('#id') is what a page would do.
const fixture = `
function paint(w, h, draw) { var c = document.createElement('canvas'); c.width = w; c.height = h; draw(c.getContext('2d')); return c.toDataURL(); }
function ground(x) { x.fillStyle = '#235'; x.fillRect(0, 0, 240, 160); x.fillStyle = '#efc'; x.fillRect(0, 0, 40, 160); }
function leaf(x) { x.fillStyle = '#c42'; x.fillRect(20, 10, 20, 80); }
var assets = { ground: paint(240, 160, ground), leaf: paint(60, 100, leaf) };
var picture = paint(240, 160, function (x) { ground(x); x.translate(100, 40); leaf(x); });
function scene() { return { size: [240, 160], seed: 3, camera: { travel: 0.03, drift: 0.5 }, wind: { breeze: 0.3 }, layers: [
  { id: 'ground', src: 'ground', depth: 0.8, rect: [0, 0, 240, 160] },
  { id: 'leaf', src: 'leaf', depth: 0.3, rect: [100, 40, 60, 100], motion: [{ type: 'sway', preset: 'plant', root: [130, 130] }] }] }; }
document.querySelectorAll('img').forEach(function (i) { i.src = picture; });
var unhandled = 0; addEventListener('unhandledrejection', function () { unhandled++; });
function mount(at, more) { return LivingPicture.mount(at, scene(), Object.assign({ assets: assets, onError: function () {} }, more)); }
function box(e) { var r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round).join(); }
function shows(p) { return p.canvas.style.opacity === '1' ? 'motion' : getComputedStyle(p.fallback).objectPosition === '50% 50%' && getComputedStyle(p.fallback).visibility === 'visible' ? 'image' : 'nothing'; }
function until(f) { return new Promise(function (ok, fail) { var t = performance.now(); (function look() { if (f()) ok(true); else if (performance.now() - t > 12000) fail(new Error('waited in vain for ' + f)); else setTimeout(look, 20); })(); }); }
function wait(ms) { return new Promise(function (ok) { setTimeout(ok, ms); }); }
// n animation frames of the page: long enough to see that a player which should be idle draws in none of them
function frames(n) { return new Promise(function (ok) { (function next() { if (n--) requestAnimationFrame(next); else ok(); })(); }); }
// the browser has told every IntersectionObserver what is in view now, the player's before this one
function reported() { return new Promise(function (ok) { var o = new IntersectionObserver(function () { o.disconnect(); ok(); }); o.observe(document.body); }); }
// Software WebGL compiles the player's shader anew for every canvas, half a second each. Only the tests about drawing need that one.
var ownShader = LivingPicture.lib.FS;
LivingPicture.lib.FS = 'precision mediump float; varying vec2 v_uv; uniform sampler2D u_tex; uniform float u_opacity; void main() { gl_FragColor = texture2D(u_tex, v_uv) * u_opacity; }';
`;
const page = (body, css) => `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><style>body{margin:0}${css || ''}</style>${body}<script src="/player.js"></script><script src="/fixture.js"></script>`;
const art = (id, style) => `<div id="${id}" style="${style || 'width:240px'}"><img alt="A leaf" style="width:100%;height:auto;display:block"></div>`;

const pages = [];      // [html, headers], served as /0, /1, ...
const server = http.createServer((q, r) => {
  if (q.url === '/never') return;      // an image that is still loading
  const js = { '/player.js': player, '/fixture.js': fixture, '/start.js': 'LivingPicture.lib.FS = ownShader; var P = mount("#a");' }[q.url], [html, headers] = pages[q.url.slice(1)] || [];
  r.writeHead(js || html ? 200 : 500, { 'content-type': js ? 'text/javascript' : 'text/html', ...headers }); r.end(js || html);
});
await new Promise((ok) => server.listen(0, '127.0.0.1', ok));

const chrome = [process.env.CHROME_PATH, '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'].find((p) => p && fs.existsSync(p));
if (!chrome) { console.error('No Chrome found. Set CHROME_PATH.'); process.exit(2); }
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'lp-test-'));
const child = spawn(chrome, ['--headless=new', '--remote-debugging-port=0', '--user-data-dir=' + profile, '--no-first-run', '--use-mock-keychain', '--password-store=basic',
  '--disable-features=MacAppCodeSignClone', '--disable-extensions', '--disable-background-networking', '--disable-component-update', '--ignore-gpu-blocklist', '--enable-unsafe-swiftshader',
  '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] });
process.on('exit', () => { child.kill('SIGKILL'); for (let i = 0; i < 20; i++) try { fs.rmSync(profile, { recursive: true, force: true }); break; } catch (e) { /* Chrome is still letting go of it */ } });
const at = await new Promise((ok, fail) => {
  let said = ''; child.on('exit', () => fail(new Error('Chrome exited early: ' + said.slice(-300))));
  child.stderr.on('data', (d) => { said += d; const m = said.match(/listening on (ws:\S+)/); if (m) ok(m[1]); });
});

async function connect(url) {
  const ws = new WebSocket(url); await new Promise((ok) => { ws.onopen = ok; });
  let n = 0; const waiting = new Map();
  ws.onmessage = (e) => { const m = JSON.parse(e.data); const w = waiting.get(m.id); if (w) { waiting.delete(m.id); m.error ? w[1](new Error(m.error.message)) : w[0](m.result); } };
  return (method, params) => new Promise((ok, fail) => { waiting.set(++n, [ok, fail]); ws.send(JSON.stringify({ id: n, method, params: params || {} })); });
}
const browser = await connect(at);
// a fresh page: { run(expression), send(method, params), close() }
async function open(html, setup, headers) {
  const { targetId } = await browser('Target.createTarget', { url: 'about:blank', newWindow: true });
  const send = await connect(at.replace(/browser\/.*/, 'page/' + targetId));
  const run = async (expression) => {
    const r = await send('Runtime.evaluate', { expression: `(async () => { ${expression} })()`, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    return r.result.value;
  };
  await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: 600, height: 500, deviceScaleFactor: 1, mobile: false });
  if (setup) await setup(send);
  await send('Page.navigate', { url: `http://127.0.0.1:${server.address().port}/${pages.push([html, headers]) - 1}` });
  for (let i = 0; i < 200 && !(await run('return typeof mount === "function" && document.readyState === "complete"').catch(() => false)); i++) await new Promise((ok) => setTimeout(ok, 25));
  return { send, run, close: () => browser('Target.closeTarget', { targetId }) };
}
function equal(got, want, what) { if (JSON.stringify(got) !== JSON.stringify(want)) throw new Error(`${what}: got ${JSON.stringify(got)}, wanted ${JSON.stringify(want)}`); }

const tests = {
  'the moving picture covers exactly the image, and its button sits in the corner, whatever the page does with it': async () => {
    const layouts = {
      figure: '<figure id="figure" style="margin:20px;padding:15px;width:300px;border:1px solid"><img style="width:100%;display:block"><figcaption>Two<br>lines</figcaption></figure>',
      cover: '<div id="cover" style="width:200px;height:200px"><img style="width:100%;height:100%;object-fit:cover;object-position:20% 50%"></div>',
      contain: '<div id="contain" style="width:200px;height:200px"><img style="width:100%;height:100%;object-fit:contain"></div>',
      centred: '<div id="centred" style="width:500px;height:100px;text-align:center"><img style="max-height:100%"></div>',
      framed: '<div id="framed" style="width:300px"><img style="width:100%;box-sizing:border-box;border:10px solid;border-radius:30px;display:block"></div>',
      oval: '<div id="oval" style="width:300px"><img style="width:100%;height:200px;box-sizing:border-box;border:10px solid;border-radius:50%;display:block"></div>',
      link: '<p>Text <a id="link" href="#x"><img style="width:240px"></a> goes on</p>',
      cell: '<div id="cell"><table style="border-collapse:collapse"><tr><td style="border:6px solid">x</td><td style="border:6px solid;padding:13px"><img style="width:200px"></td></tr></table></div>' };
    const corner = { framed: '20px', oval: '140px 90px' };      // of the border box less the border; percentages are of each side
    const t = await open(page(Object.values(layouts).join('')), (send) => send('Emulation.setDeviceMetricsOverride', { width: 600, height: 1600, deviceScaleFactor: 1, mobile: false }));
    for (const k in layouts) {
      const [edge, img, canvas, look, round, button, smaller] = await t.run(`var p = mount('#${k}'), i = p.fallback, s = getComputedStyle(i), c = getComputedStyle(p.canvas), fit = s.objectFit + s.objectPosition; await until(() => shows(p) === 'motion');
        function button() { var q = i.getBoundingClientRect(), b = document.querySelector('#${k} button').getBoundingClientRect(); return [q.right - b.right, q.bottom - b.bottom].map(Math.round); }
        var r = [parseFloat(s.borderLeftWidth), box(i), box(p.canvas), fit === c.objectFit + c.objectPosition, c.borderTopLeftRadius, button()], width = i.style.width;
        p.pause(); i.style.width = '150px'; await frames(3); r.push(button()); i.style.width = width; return r`).catch((e) => { throw new Error(k + ': ' + e.message); });
      const [x, y, w, h] = img.split(',').map(Number), inset = [edge + 8, edge + 8];
      equal([canvas, look, round, button, smaller], [[x + edge, y + edge, w - 2 * edge, h - 2 * edge].join(), true, corner[k] || '0px', inset, inset], k);
    }
    await t.close();
  },
  'a link around the image, a title over it and the image\'s own clicks and hover keep working': async () => {
    const t = await open(page('<div id="a" style="width:240px"><a href="#there"><img style="width:100%;display:block"></a><h1 id="h" style="position:absolute;left:0;top:0;margin:0">Hi</h1></div><a id="l" href="#gone"><img style="width:240px"></a>'));
    const click = async (x, y) => { for (const type of ['mousePressed', 'mouseReleased']) await t.send('Input.dispatchMouseEvent', { type, x, y, button: 'left', clickCount: 1 }); };
    await t.run(`window.p = mount('#a'); window.clicks = 0; p.fallback.onclick = () => clicks++; await until(() => shows(p) === 'motion')`); await click(120, 80); await click(5, 5);
    equal(await t.run(`return [clicks, p.world.events.filter((e) => e.type === 'tap').length, location.hash, document.elementFromPoint(5, 5).id, document.elementFromPoint(120, 80).matches('img')]`), [1, 1, '#there', 'h', true], 'one click on image, picture and link, none through the title');
    await t.run(`location.hash = ''`);
    equal(await t.run(`p = mount('#l'); await until(() => shows(p) === 'motion'); document.querySelector('#l button').click(); return [p.playing, location.hash]`), [false, ''], 'the button in a link pauses and does not follow it'); await t.close();
  },
  'page rules that count neighbours, or style every child, notice neither canvas nor button': async () => {
    const rules = { next: 'img + p { padding: 9px; color: red }', over: 'img + p { position: absolute; left: 0; bottom: 0 }', owl: '> * + * { margin-top: 20px } img + p { color: red }',
      later: '> :not([hidden]) ~ :not([hidden]) { margin-top: 20px }', last: '> * { margin: 0 0 20px } > :last-child { margin-bottom: 0 }', notlast: '> :not(:last-child) { margin-bottom: 20px }',
      nth: '> :nth-child(2) { color: red }', each: '> *, canvas, button { margin: 9px; max-width: 80%; min-height: 40px; border: 3px solid }' };
    const css = Object.entries(rules).map(([k, r]) => r.split('}').slice(0, -1).map((x) => `.${k} ${x.trim().replace(/, (\w)/g, `, .${k} $1`)} }`).join('')).join('\n');
    const body = Object.keys(rules).map((k) => `<div class="${k}" style="position:relative;width:200px"><img><p>One</p><p>Two</p></div><div class="${k}" style="width:200px;display:flow-root"><img></div>`).join('');
    const t = await open(page(body, 'p { margin: 0 } img { width: 100%; display: block } ' + css), (send) => send('Emulation.setDeviceMetricsOverride', { width: 600, height: 6000, deviceScaleFactor: 1, mobile: false }));
    const [moved, places] = await t.run(`var all = [...document.querySelectorAll('div')], own = all.concat(...all.map((d) => [...d.children])), seen = () => own.map((e) => box(e) + getComputedStyle(e).color), was = seen(), changed = (when) => { var now = seen(); return own.filter((e, i) => now[i] !== was[i]).map((e) => when + ' ' + e.parentNode.className + ' ' + e.tagName); };
      var ps = all.map((d) => mount(d)), out = changed('mounted');
      var off = ps.map((p) => { var c = box(p.canvas), i = p.fallback, r = i.getBoundingClientRect(), b = parseFloat(getComputedStyle(i).borderLeftWidth), a = i.closest('div').querySelector('button').getBoundingClientRect(); return c === [r.x + b, r.y + b, r.width - 2 * b, r.height - 2 * b].map(Math.round).join() && Math.abs(r.right - b - 8 - a.right) < 1 && a.width === 30 && a.height === 30; });
      all.forEach((d) => LivingPicture.unmount(d)); return [out.concat(changed('unmounted')), off.every(Boolean)]`);
    equal([moved, places], [[], true], 'moved or restyled, canvas on the image and button in its corner'); await t.close();
  },
  'a zoom on hover, a fade, a mask, a layer order, another crop: the moving picture does what the image does': async () => {
    const t = await open(page('<div id="a" style="width:240px;margin:40px"><img style="width:100%;display:block"></div><div id="b" style="width:240px;height:160px;isolation:isolate"><img style="position:absolute;width:100%;height:100%;z-index:-1"><p id="t">Title</p></div>'
      + '<div id="c" style="width:200px"><img style="width:100%;display:block"></div><div id="d" style="height:900px"><img style="position:fixed;left:400px;top:30px;width:120px"></div>',
      '#a img { transition: all .4s } #a img.on { transform: rotate(4deg); scale: 1.2; opacity: .5; mix-blend-mode: multiply; clip-path: circle(30%); filter: sepia(1) } p { margin: 0 } @media (max-width: 500px) { #c img { object-position: 0 0 } }'));
    equal(await t.run(`window.p = mount('#a'); window.q = mount('#c'); var i = p.fallback, c = p.canvas, s = getComputedStyle(i), k = getComputedStyle(c), out = []; await until(() => shows(p) + shows(q) === 'motionmotion');
      function same() { return box(c) === box(i) && ['opacity', 'mixBlendMode', 'clipPath', 'filter', 'transform', 'scale'].every((n) => s[n] === k[n]); }
      p.pause(); out.push(shows(p)); p.play(); await until(() => shows(p) === 'motion'); i.className = 'on'; await frames(1); var eased = i.getAnimations(); out.push(eased.length); eased.forEach((e) => e.finish()); await frames(3); out.push(box(i) !== '40,40,240,160' && same()); i.className = ''; return out`), ['image', 4, true], 'paused at once, properties eased by the page, followed');
    equal(await t.run(`var b = mount('#b'), d = mount('#d'); await until(() => b.renders > 1 && d.renders > 1); document.querySelector('#d canvas').style.pointerEvents = 'auto'; var out = [getComputedStyle(b.canvas).zIndex, document.elementFromPoint(5, document.querySelector('#t').getBoundingClientRect().y + 5).id, box(d.canvas) === box(d.fallback)]; scrollTo(0, 300); await frames(3); out.push(box(d.canvas) === box(d.fallback), box(d.canvas).slice(0, 7)); scrollTo(0, 0); return out`), ['-1', 't', true, true, '400,30,'], 'behind the title, fixed to the window');
    equal(await t.run(`q.fallback.src = paint(100, 100, ground); await until(() => box(q.fallback).endsWith('200,200')); await frames(3); return [box(q.canvas) === box(q.fallback), getComputedStyle(q.canvas).objectFit]`), [true, 'cover'], 'a square crop');
    await t.send('Emulation.setDeviceMetricsOverride', { width: 480, height: 500, deviceScaleFactor: 1, mobile: false });
    equal(await t.run(`return await until(() => getComputedStyle(q.canvas).objectPosition === '0px 0px')`), true, 'its position on a small screen'); await t.close();
  },
  'round wrappers, strips that scroll, closed tabs, slow images, text in the same grid cell': async () => {
    const t = await open(page('<div id="round" style="width:240px"><div style="overflow:hidden;border-radius:50px"><img style="width:100%;display:block"></div></div><div id="strip" style="width:200px"><div style="overflow:auto"><img style="width:300px;display:block"></div></div>'
      + '<div id="tab" style="display:none"><div id="wide"><img style="width:120px;display:block"></div></div><div id="slow" style="width:200px"><img style="width:100%;display:block"><p>Caption</p></div><div id="cell" style="display:grid;width:90px"><img style="grid-area:1/1;width:100%"><p id="t" style="grid-area:1/1;margin:0">Title</p></div>',
      ''), (send) => send('Emulation.setDeviceMetricsOverride', { width: 600, height: 900, deviceScaleFactor: 1, mobile: false }));
    equal(await t.run(`var $ = (s) => document.querySelector(s), out = {}, late = new Image(); late.src = '/never'; $('#slow img').replaceWith(late); var styles = () => [...document.body.querySelectorAll('*')].map((e) => e.tagName + e.style.cssText).join(), was = styles();
      var [a, b, c, d, e] = ['#round', '#strip', '#wide', '#slow', '#cell'].map((s) => mount(s)); await until(() => shows(a) + shows(b) + shows(e) === 'motionmotionmotion');
      [a, b, c, d, e].forEach((p) => { p.canvas.style.pointerEvents = 'auto'; }); out.round = [[5, 5], [120, 80]].map((p) => document.elementFromPoint(...p) === a.canvas);
      $('#strip div').scrollLeft = 70; await frames(3); out.strip = box(b.canvas) === box(b.fallback) && box(b.canvas).startsWith('-70'); await d.ready; await frames(3); out.slow = d.canvas.offsetHeight;
      $('#tab').style.display = ''; await until(() => shows(c) === 'motion'); out.tab = $('#wide').offsetHeight; var r = $('#t').getBoundingClientRect(); out.cell = document.elementFromPoint(r.x + 5, r.y + 5).id;
      [a, b, c, d, e].forEach((p) => p.destroy()); $('#tab').style.display = 'none'; out.clean = styles() === was; return out`),
    { round: [false, true], strip: true, slow: 0, tab: 80, cell: 't', clean: true }, 'cut off, scrolled along, canvas height, container height, on top, styles after unmounting'); await t.close();
  },
  'a badge or a tint before the image stays over the picture, a placeholder and a shadow under it, and a menu reaches out of the card': async () => {
    const img = '<img style="width:100%;display:block;grid-area:1/1">', badge = '<b style="position:absolute;left:0;top:0">New</b>', cards = {
      badge: badge + img, inner: `<div style="grid-area:1/1;align-self:start;position:relative">${badge}</div>${img}`, tint: img, grey: `<i style="grid-area:1/1;background:#999"></i>${img}`, both: `<i style="grid-area:1/1;background:#999"></i>${badge}${img}`,
      space: `<i style="grid-area:1/1"></i>${img}<p style="grid-area:1/1">Title</p>`, slab: badge + img, menu: `${badge}${img}<u style="position:absolute;z-index:9;top:80px;left:60px;height:60px">Menu</u>`, faded: badge + img, odd: badge + img };
    const css = 'p { margin: 0 } .c { position: relative; display: grid; width: 120px } #tint::before { content: ""; position: absolute; inset: 0 } #slab::after { content: ""; position: absolute; inset: 9px -9px -9px 9px; z-index: -1 } #faded img { opacity: .9 } #odd > :first-child { color: red }';
    const t = await open(page('<div style="display:flex;flex-wrap:wrap;gap:30px">' + Object.entries(cards).map(([k, c]) => `<div class="c" id="${k}">${c}</div>`).join('') + '</div>', css));
    equal(await t.run(`var out = {}, ids = ${JSON.stringify(Object.keys(cards))}, ps = ids.map((k) => mount('#' + k)); await until(() => ps.every((p) => p.renders > 1));
      ps.forEach((p, i) => { var r = p.canvas.getBoundingClientRect(), c = p.canvas.parentNode; p.canvas.style.pointerEvents = 'auto'; out[ids[i]] = [[5, 5], [70, 78], [70, 95]].map(([x, y]) => { var e = document.elementFromPoint(r.x + x, r.y + y); return e === c ? 'card' : e.tagName; }).slice(0, ids[i] === 'menu' ? 3 : 1).concat(c.style.isolation).join(' ').trim(); });
      ps.forEach((p) => p.destroy()); return [out, [...document.querySelectorAll('.c')].filter((c) => c.getAttribute('style')).length]`),
    [{ badge: 'B', inner: 'B', tint: 'card isolate', grey: 'CANVAS', both: 'B', space: 'P isolate', slab: 'B', menu: 'B CANVAS U', faded: 'CANVAS', odd: 'B isolate' }, 0], 'what lies on top, and which card had to become a layer; styles left behind'); await t.close();
  },
  'mounted before it is in the page, or while hidden': async () => {
    const t = await open(page('<div id="w" style="display:none">' + art('b') + '</div>'));
    equal(await t.run(`var d = document.createElement('div'); d.style.width = '240px'; d.innerHTML = '<img style="width:100%;display:block">'; d.firstChild.src = picture;
      var p = mount(d); await p.ready; document.body.appendChild(d); await until(() => shows(p) === 'motion'); var q = mount('#b'); await q.ready; await reported(); var before = q.playing;
      document.querySelector('#w').style.display = ''; await until(() => shows(q) === 'motion'); return [box(p.canvas) === box(p.fallback), before, q.playing, box(q.canvas) === box(q.fallback)]`), [true, false, true, true], 'attached, hidden, shown'); await t.close();
  },
  'a screen reader finds the description while it moves; the button follows the state': async () => {
    const t = await open(page(art('a')));
    const names = async () => (await t.send('Accessibility.getFullAXTree')).nodes.filter((n) => !n.ignored && ['image', 'button'].includes(n.role?.value)).map((n) => n.name.value);
    await t.run(`window.p = mount('#a'); await until(() => shows(p) === 'motion')`); equal(await names(), ['A leaf', 'Pause motion'], 'playing');
    equal(await t.run(`document.querySelector('button').click(); return [p.playing, shows(p)]`), [false, 'image'], 'paused'); equal(await names(), ['A leaf', 'Play motion'], 'paused');
    await t.run(`p.play(); await until(() => shows(p) === 'motion')`);
    await t.send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
    equal(await t.run(`await until(() => p.reduced); return [p.playing, shows(p), p.world.layers.length]`), [false, 'image', 0], 'reduced motion'); equal(await names(), ['A leaf'], 'reduced motion');
    await t.send('Emulation.setEmulatedMedia', { features: [] });
    equal(await t.run(`return [await until(() => shows(p) === 'motion'), p.playing]`), [true, true], 'motion allowed again'); await t.close();
  },
  'no WebGL, a broken shader, a missing layer: the image stays, without a useless button or a second error': async () => {
    const t = await open(page(art('a') + art('b') + art('c')));
    equal(await t.run(`var keep = HTMLCanvasElement.prototype.getContext, compile = WebGLRenderingContext.prototype.shaderSource, out = [];
      function state(p) { return [shows(p), p.playing, !!p.error, p.fallback.parentNode.querySelector('button').style.display]; }
      HTMLCanvasElement.prototype.getContext = function (k) { return /webgl/.test(k) ? null : keep.apply(this, arguments); };
      var p = mount('#a'); await until(() => p.error); out.push(state(p)); HTMLCanvasElement.prototype.getContext = keep;
      WebGLRenderingContext.prototype.shaderSource = function (s, text) { compile.call(this, s, text + ' broken'); };
      p = mount('#b'); await until(() => p.error); out.push(state(p)); WebGLRenderingContext.prototype.shaderSource = compile;
      p = mount('#c', { assets: { ground: assets.ground, leaf: '/layer' } }); await until(() => p.error); out.push(state(p)); await wait(50); return out.concat(unhandled)`),
    [...Array(3).fill(['image', false, true, 'none']), 0], 'failures'); await t.close();
  },
  'a lost graphics context gives the image back, a restored one the motion': async () => {
    const t = await open(page(art('a')));
    equal(await t.run(`LivingPicture.lib.FS = ownShader; var p = mount('#a'); await until(() => shows(p) === 'motion'); var x = p.canvas.getContext('webgl').getExtension('WEBGL_lose_context');
      x.loseContext(); await until(() => !p.playing); var lost = shows(p); x.restoreContext(); return [lost, await until(() => shows(p) === 'motion'), p.playing]`), ['image', true, true], 'lost, restored'); await t.close();
  },
  'nothing runs while the tab is hidden or the picture is out of sight, and it goes on where it was': async () => {
    const t = await open(page(art('a') + '<div style="height:4000px"></div>'));
    equal(await t.run(`var p = mount('#a'), out = []; await until(() => p.world.time > 0.2);
      async function away(leave, back) { leave(); await until(() => !p.playing); var n = p.renders, s = p.world.time, first = s; await frames(20); var idle = p.renders === n && p.world.time === s;
        p.world.scene.tick = (w, t) => { if (p.renders === n) first = t; }; back(); await until(() => p.renders > n); out.push(idle, first > s && first - s < 0.15); }
      function hide(h) { Object.defineProperty(document, 'hidden', { configurable: true, get: () => h }); document.dispatchEvent(new Event('visibilitychange')); }
      await away(() => hide(true), () => hide(false)); await away(() => scrollTo(0, 3000), () => scrollTo(0, 0)); return out`), [true, true, true, true], 'idle, no jump'); await t.close();
  },
  'an image the page hides takes canvas and button with it, moving or paused, and both come back with it': async () => {
    const t = await open(page(art('a') + art('b') + '<div id="c" style="width:120px"><img style="display:none"></div>', '.v #a img { visibility: hidden } .d #a img { display: none !important }'));
    equal(await t.run(`LivingPicture.lib.WATCH = 40; var p = mount('#a'), q = mount('#b'), c = mount('#c'), out = [], button = document.querySelector('#a button'), hide = (k) => { document.body.className = k; };
      function there(e) { return e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible'; } function ours() { return [there(p.canvas), there(button)].join(); }
      await until(() => shows(p) + shows(q) === 'motionmotion' && c.playing); out.push(box(c.canvas).slice(-6));
      for (var k of ['v', 'd']) { hide(k); await until(() => ours() === 'false,false'); var n = p.renders; await frames(9); out.push(p.playing, p.renders === n, getComputedStyle(p.fallback).objectPosition); hide(''); await until(() => ours() === 'true,true' && shows(p) === 'motion'); out.push(p.world.time < 0.5); }
      p.pause(); for (k of ['v', 'd']) { hide(k); await until(() => !there(button)); hide(''); await until(() => there(button)); } out.push(shows(p)); p.play();
      LivingPicture.lib.MAX_LIVE = 2; LivingPicture.lib.REGAIN = 100; hide('v'); await until(() => !p.playing); q.canvas.getContext('webgl').getExtension('WEBGL_lose_context').loseContext(); await until(() => !q.playing); await until(() => q.playing); out.push(p.world.G); hide(''); await until(() => shows(p) === 'motion'); return out`),
    ['120,80', ...Array(2).fill([false, true, '50% 50%', true]).flat(), 'image', null], 'an image never shown: the canvas fills the container; hidden twice: plays, idle, image, begins anew; paused; hidden, it gives its context to one that lost its own'); await t.close();
  },
  'many pictures on a page: those in view always play, those scrolled past are not built again': async () => {
    const ids = Array.from({ length: 9 }, (_, i) => 'm' + i), t = await open(page(ids.map((i) => art(i, 'width:240px;margin:0 0 60px')).join('')));
    equal(await t.run(`var ps = ${JSON.stringify(ids)}.map((i) => mount('#' + i)), out = []; await Promise.all(ps.map((p) => p.ready));
      function seen() { return ps.filter((p) => { var r = p.canvas.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight; }); }
      for (var y of [0, 99999, 0]) { scrollTo(0, y); await reported(); out.push(await until(() => seen().length > 1 && seen().every((p) => p.playing && shows(p) === 'motion')), ps.filter((p) => p.world.G).length <= 6); }
      LivingPicture.lib.LINGER = 700; var held = ps.map((p) => p.world.G), same = () => ps.every((p, i) => p.world.G === held[i]);
      for (y of [500, 1000, 99999]) { scrollTo(0, y); await reported(); await frames(2); } out.push(same()); scrollTo(0, 800); await until(() => seen().length > 1 && seen().every((p) => shows(p) === 'motion')); out.push(!same());
      return out.concat(ps.filter((p) => p.error).length)`), [...Array(8).fill(true), 0], 'in view, contexts held; none built on the way, then built'); await t.close();
  },
  'a strip of many pictures: only those near the screen take a context, and one that loses its own in view gets another, if there is room': async () => {
    const ids = Array.from({ length: 18 }, (_, i) => 's' + i), t = await open(page('<div id="strip" style="display:flex;width:600px;overflow:auto">' + ids.map((i) => art(i, 'flex:none;width:200px;margin-right:60px')).join('') + '</div>'));
    equal(await t.run(`var made = 0, get = HTMLCanvasElement.prototype.getContext; HTMLCanvasElement.prototype.getContext = function (k) { if (/webgl/.test(k) && !this.met) { this.met = true; made++; } return get.apply(this, arguments); };
      LivingPicture.lib.MAX_LIVE = 3; LivingPicture.lib.REGAIN = 200; var ps = ${JSON.stringify(ids)}.map((i) => mount('#' + i)), out = [], plays = (p) => p.playing && shows(p) === 'motion'; await Promise.all(ps.map((p) => p.ready));
      out.push(await until(() => ps.slice(0, 3).every(plays)), made); function lose(p) { p.canvas.getContext('webgl').getExtension('WEBGL_lose_context').loseContext(); }
      var old = ps[0].canvas; lose(ps[0]); await until(() => !ps[0].playing); out.push(shows(ps[0]), await until(() => plays(ps[0])), ps[0].canvas !== old && !old.isConnected);
      LivingPicture.lib.MAX_LIVE = 2; made = 0; lose(ps[0]); await until(() => !ps[0].playing); await wait(500); out.push(made, shows(ps[0]), plays(ps[1]));
      ps[1].destroy(); out.push(await until(() => plays(ps[0])), made, ps.filter((p) => p.world.G && !p.disposed).length); return out`),
    [true, 3, 'image', true, true, 0, 'image', true, true, 1, 2], 'in view, contexts made; lost, back, on a new canvas; no room: none made, still, neighbour plays; the neighbour left: back, one made, one held'); await t.close();
  },
  'mounting and unmounting over and over leaves nothing behind': async () => {
    const t = await open(page(art('keep') + '<div id="slot"><img style="width: 240px;"></div>'));
    equal(await t.run(`var held = 0, lost = 0; [window, document].forEach((o) => { var add = o.addEventListener, drop = o.removeEventListener; o.addEventListener = function () { held++; add.apply(o, arguments); }; o.removeEventListener = function () { held--; drop.apply(o, arguments); }; });
      var k = mount('#keep'); await until(() => shows(k) === 'motion'); k.canvas.addEventListener('webglcontextlost', () => lost++); var slot = document.querySelector('#slot'), was = slot.outerHTML, h = held;
      for (var i = 0; i < 5; i++) { var p = mount(slot); await p.ready; var g = p.canvas.getContext('webgl'); LivingPicture.unmount(slot); if (!g.isContextLost()) held += 100; }
      await wait(100); return [lost, k.playing, held - h, LivingPicture.instances.length, slot.outerHTML.replace(' style=""', '') === was]`), [0, true, 0, 1, true], 'neighbour, listeners (and 100 for each context kept), instances, markup'); await t.close();
  },
  'an image the player made itself stays after unmounting, and the next picture there does not show it': async () => {
    const t = await open(page('<div id="a" style="width:240px"></div><div style="width:240px"><canvas id="b" style="width:100%"></canvas><canvas id="c" style="width:100%"></canvas></div>'));
    equal(await t.run(`var a = document.querySelector('#a'), other = paint(120, 120, ground), out = [], imgs = () => [...a.querySelectorAll('img')].map((i) => i.src === picture ? 'first' : i.src === other ? 'other' : 'own');
      var p = mount(a, { original: picture, alt: 'A leaf' }); await until(() => shows(p) === 'motion'); LivingPicture.unmount(a); out.push(imgs(), box(a), a.childNodes.length, getComputedStyle(a.firstChild).objectPosition);
      p = mount(a, { original: other }); out.push(imgs(), a.firstChild.alt); await until(() => shows(p) === 'motion'); LivingPicture.unmount(a); await until(() => box(a) === '0,0,240,240'); out.push(imgs());
      a.insertAdjacentHTML('beforeend', '<img alt="mine">'); p = mount(a); out.push(imgs(), p.fallback.alt); LivingPicture.unmount(a);
      p = mount('#b', { original: picture }); var q = mount('#c', { original: other }); await until(() => shows(p) + shows(q) === 'motionmotion'); return out.concat(p.fallback.src === picture, q.fallback.src === other)`),
    [['first'], '0,0,240,160', 1, '50% 50%', ['other'], '', ['other'], ['own'], 'mine', true, true], 'first, other scene, page brings its own, two canvases'); await t.close();
  },
  'a finger that scrolls the page is not a touch of the picture': async () => {
    const t = await open(page(art('a', 'width:100%') + '<div style="height:3000px"></div>'), async (send) => {
      await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 700, deviceScaleFactor: 2, mobile: true }); await send('Emulation.setTouchEmulationEnabled', { enabled: true }); });
    const touch = (type, y) => t.send('Input.dispatchTouchEvent', { type, touchPoints: type === 'touchEnd' ? [] : [{ x: 200, y }] }), taps = 'return p.world.events.filter((e) => e.type === "tap").length';
    await t.run(`window.p = mount('#a'); await until(() => shows(p) === 'motion')`);
    await touch('touchStart', 200); for (let i = 1; i <= 10; i++) { await touch('touchMove', 200 - i * 10); await new Promise((ok) => setTimeout(ok, 16)); } await touch('touchEnd');
    equal([await t.run('return await until(() => scrollY > 20)'), await t.run(taps)], [true, 0], 'scrolled, taps');
    await t.run('scrollTo(0, 0); await frames(6)'); await touch('touchStart', 100); await touch('touchEnd'); equal(await t.run('await until(() => p.world.events.length); await frames(3); ' + taps), 1, 'a real tap'); await t.close();
  },
  'paper gets the still image': async () => {
    const t = await open(page(art('a')));
    await t.run(`window.p = mount('#a'); await until(() => shows(p) === 'motion'); addEventListener('beforeprint', () => { window.printed = shows(p); })`); await t.send('Page.printToPDF');
    equal(await t.run(`return [window.printed, await until(() => p.playing && shows(p) === 'motion')]`), ['image', true], 'printed, then goes on'); await t.close();
  },
  'a capture larger than the browser can draw is refused, not cropped': async () => {
    const t = await open(page(art('a')));
    equal(await t.run(`LivingPicture.lib.FS = ownShader; var p = mount('#a'), size = (u) => new Promise((ok) => { var i = new Image(); i.onload = () => ok(i.width + 'x' + i.height); i.src = u; }); await p.ready;
      p.fixedSize = [480, 320]; p.seek(1); var out = [await size(p.snapshot())]; p.fixedSize = [40000, 30]; try { out.push(await size(p.snapshot())); } catch (e) { out.push(/cannot draw 40000x30/.test(e.message)); } return out`), ['480x320', true], 'captures'); await t.close();
  },
  'a strict Content-Security-Policy': async () => {
    const t = await open('<!doctype html><div id="a"><img></div><script src="/player.js"></script><script src="/fixture.js"></script><script src="/start.js"></script>', null, { 'content-security-policy': "default-src 'self'; img-src 'self' data:" });
    equal(await t.run(`return [await until(() => shows(P) === 'motion'), box(P.canvas) === box(P.fallback)]`), [true, true], 'plays'); await t.close();
  }
};

let failed = 0; const began = Date.now(), todo = Object.keys(tests).filter((name) => !process.argv[2] || name.includes(process.argv[2]));
await Promise.all(Array.from({ length: 3 }, async () => {
  for (let name; (name = todo.shift());) {
    const t0 = Date.now();
    try { await tests[name](); console.log(`ok    ${name} (${((Date.now() - t0) / 1000).toFixed(1)} s)`); }
    catch (e) { failed++; console.log(`FAIL  ${name}\n      ${e.message}`); }
  }
}));
console.log(failed ? `${failed} failed` : `all passed in ${((Date.now() - began) / 1000).toFixed(1)} s`);
process.exit(failed ? 1 : 0);
