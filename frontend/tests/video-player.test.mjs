import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import ts from 'typescript';
const require = createRequire(import.meta.url);
function load(path, imports = {}) {
  const code = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
  const mod = { exports: {} }; new Function('require', 'module', 'exports', code)(name => imports[name] ?? require(name), mod, mod.exports); return mod.exports;
}
const types = load('../src/videoTypes.ts'), clock = load('../src/videoClock.ts');
const flush = async () => { for (let n = 0; n < 20; n++) await Promise.resolve(); };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { resolve, reject, promise }; };
const source = { source_id: 'source-1', filename: 'synthetic.mp4', duration_ms: 70000, size: 10, sha256: 'a'.repeat(64) };
const initial = () => ({ ...types.normalizeVideoState(null), session_id: 'session-1', source_id: source.source_id, status: 'paused' });

// Production TSX event handlers with controlled React hook storage and media/transport.
// DOM layout and actual codec support remain the integration browser gate.
function harness(overrides = {}) {
  const previous = { window: globalThis.window, document: globalThis.document, WebSocket: globalThis.WebSocket, performance: globalThis.performance };
  let now = 0, nextTimer = 0;
  const timers = new Map(), documentListeners = new Map();
  globalThis.performance = { now: () => now };
  globalThis.window = { setTimeout: () => 1, clearTimeout() {},
    setInterval(callback) { const id = ++nextTimer; timers.set(id, callback); return id; }, clearInterval(id) { timers.delete(id); } };
  globalThis.document = { hidden: false, addEventListener(name, callback) { documentListeners.set(name, callback); }, removeEventListener(name) { documentListeners.delete(name); } };
  globalThis.WebSocket = { OPEN: 1 };
  const calls = [], listeners = new Map(); let pauseCount = 0;
  const video = { paused: true, seeking: false, readyState: 4, currentTime: 0, duration: 70, playbackRate: 1,
    pause() { if (!this.paused) { this.paused = true; pauseCount++; listeners.get('pause')?.(); } },
    addEventListener(name, callback) { listeners.set(name, callback); }, removeEventListener(name) { listeners.delete(name); },
    requestVideoFrameCallback() { return 1; }, cancelVideoFrameCallback() {} };
  const socket = { readyState: 0, sent: [], send(value) { this.sent.push(JSON.parse(value)); }, close() { this.readyState = 3; this.onclose?.(); } };
  const api = { async registerLocal(...args) { calls.push(['register', ...args]); return source; },
    async bindCsv(...args) { calls.push(['csv', ...args]); return { csv_sha256: 'b'.repeat(64), row_count: 1 }; },
    async createSession(...args) { calls.push(['create', ...args]); return initial(); },
    async stop(id) { calls.push(['stop', id]); }, socket() { return socket; }, ...overrides };
  let slots = [], cursor = 0, effects = [], tree, active = true, late = 0;
  const hooks = {
    useState(value) { const index = cursor++; if (!(index in slots)) slots[index] = typeof value === 'function' ? value() : value;
      return [slots[index], value => { if (!active) late++; slots[index] = typeof value === 'function' ? value(slots[index]) : value; }]; },
    useRef(value) { const index = cursor++; if (!(index in slots)) slots[index] = { current: value }; return slots[index]; },
    useEffect(effect, deps) { const index = cursor++, old = slots[index]; if (!old || deps.some((value, n) => !Object.is(value, old.deps[n]))) effects.push(() => { old?.cleanup?.(); slots[index] = { deps, cleanup: effect() }; }); },
  };
  const multiplier = load('../src/components/OutputMultiplier.tsx', { react: hooks }).default;
  const component = load('../src/components/VideoPlayer.tsx', {
    react: hooks, '../videoApi': { videoApi: api }, '../videoClock': clock, '../videoTypes': types,
    './OutputMultiplier': { default: multiplier },
  }).default;
  const nodes = node => node == null ? [] : Array.isArray(node) ? node.flatMap(nodes) : typeof node === 'object' ? [node, ...nodes(node.props?.children)] : [];
  const text = node => node == null ? '' : Array.isArray(node) ? node.map(text).join('') : typeof node === 'object' ? text(node.props?.children) : String(node);
  const render = () => { cursor = 0; tree = component(); nodes(tree).find(node => node.type === 'video').props.ref.current = video; const pending = effects; effects = []; pending.forEach(effect => effect()); };
  render();
  const input = (label, file) => { render(); const node = nodes(tree).find(node => node.props?.['aria-label'] === label); assert.ok(node); assert.ok(!node.props.disabled); node.props.onChange({ target: { files: [file], value: file.name } }); };
  const h = { calls, socket, video, late: () => late, pauseCount: () => pauseCount,
    sample(time, position) { now = time; video.currentTime = position; for (const callback of timers.values()) callback(); },
    hidden(value) { document.hidden = value; documentListeners.get('visibilitychange')?.(); },
    timerCount: () => timers.size, listenerCount: () => listeners.size + documentListeners.size,
    async select() { input('选择本地视频', new File(['synthetic'], 'synthetic.mp4')); await flush(); render(); },
    async metadata() { render(); await nodes(tree).find(node => node.type === 'video').props.onLoadedMetadata(); await flush(); render(); },
    async csv() { input('导入强度 CSV', new File(['synthetic csv'], 'intensity.csv')); await flush(); render(); },
    async click(label) { render(); const node = nodes(tree).find(node => node.type === 'button' && text(node) === label); assert.ok(node); assert.ok(!node.props.disabled, `${label} enabled`); node.props.onClick(); await flush(); render(); },
    event(name) { listeners.get(name)?.(); },
    open() { socket.readyState = 1; socket.onopen(); render(); },
    receive(state) { socket.onmessage({ data: JSON.stringify(state) }); render(); },
    text() { render(); return text(tree); },
    multiplier(channel) { render(); return nodes(tree).find(node => node.type === multiplier && node.props.channel === channel)?.props; },
    unmount() { active = false; slots.forEach(slot => slot?.cleanup?.()); },
    restore() { if (active) h.unmount(); Object.assign(globalThis, previous); },
  };
  return h;
}
async function prepared(h) { await h.select(); await h.metadata(); await h.csv(); await h.click('3. 准备播放'); h.open(); }

test('import never plays; user playback sends clock and backend epoch pauses without resume', async () => {
  const h = harness(); try {
    await prepared(h); assert.equal(h.video.paused, true); assert.equal(h.socket.sent.length, 0);
    h.video.paused = false; h.event('playing'); assert.equal(h.socket.sent.at(-1).state, 'playing');
    h.receive({ ...initial(), epoch: 2 }); assert.equal(h.video.paused, true);
    assert.equal(h.socket.sent.at(-1).state, 'paused'); assert.equal(h.socket.sent.at(-1).epoch, 2);
    h.receive({ ...initial(), status: 'playing', epoch: 2 }); assert.equal(h.video.paused, true);
    h.video.paused = false; h.event('playing'); assert.equal(h.socket.sent.at(-1).epoch, 2);
  } finally { h.restore(); }
});
test('paused seek stays paused; fullscreen does not send; non-1 rate is reset', async () => {
  const h = harness(); try {
    await prepared(h); h.video.seeking = true; h.video.currentTime = 25; h.event('seeking');
    h.video.seeking = false; h.event('seeked');
    assert.deepEqual(h.socket.sent.map(m => [m.state, m.epoch]), [['seeking', 2], ['paused', 2]]);
    h.event('fullscreenchange'); assert.equal(h.socket.sent.length, 2);
    h.video.playbackRate = 2; h.event('ratechange'); assert.equal(h.video.playbackRate, 1);
  } finally { h.restore(); }
});
test('socket loss pauses media and requires preparing a new connection', async () => {
  const h = harness(); try {
    await prepared(h); h.video.paused = false; h.event('playing'); h.socket.close(); await flush();
    assert.equal(h.video.paused, true); assert.match(h.text(), /连接已断开/);
    assert.ok(h.calls.some(call => call[0] === 'stop'));
  } finally { h.restore(); }
});
test('late local registration after unmount cannot bind source or update UI', async () => {
  const registration = deferred(); const h = harness({ registerLocal: () => registration.promise });
  try {
    await h.select(); const loading = h.metadata(); await flush(); h.unmount();
    registration.resolve(source); await loading;
    assert.equal(h.late(), 0); assert.equal(h.calls.length, 0);
  } finally { h.restore(); }
});
test('selecting the same local video again clears old CSV and registers afresh', async () => {
  const h = harness(); try {
    await prepared(h); assert.match(h.text(), /1 个区间/);
    await h.select(); assert.doesNotMatch(h.text(), /1 个区间/);
    await h.metadata();
    assert.equal(h.calls.filter(call => call[0] === 'register').length, 2);
    assert.ok(h.calls.some(call => call[0] === 'stop'));
    assert.match(h.text(), /视频不上传/); assert.match(h.text(), /刷新页面后.*重新选择/);
  } finally { h.restore(); }
});
test('replacing local video aborts registration and ignores its late response', async () => {
  const first = deferred(); let count = 0, oldSignal;
  const h = harness({ registerLocal(file, duration, signal) {
    if (++count === 1) { oldSignal = signal; return first.promise; }
    return Promise.resolve({ ...source, source_id: 'source-2', filename: 'new-local.mp4' });
  } });
  try {
    await h.select(); await h.metadata(); await h.select();
    assert.equal(oldSignal.aborted, true);
    await h.metadata(); first.resolve({ ...source, filename: 'stale-local.mp4' }); await flush();
    assert.match(h.text(), /new-local\.mp4/); assert.doesNotMatch(h.text(), /stale-local\.mp4/);
  } finally { h.restore(); }
});
test('failed CSV keeps prior validated CSV and exposes error without playback', async () => {
  let count = 0; const h = harness({ async bindCsv() { if (++count > 1) throw new Error('区间重叠'); return { csv_sha256: 'b', row_count: 1 }; } });
  try { await h.select(); await h.metadata(); await h.csv(); await h.csv(); assert.match(h.text(), /区间重叠/); assert.match(h.text(), /1 个区间/); assert.equal(h.video.paused, true); }
  finally { h.restore(); }
});
test('failed stop remains retryable before replacing the local source', async () => {
  let stops = 0; const h = harness({ async stop() { if (++stops === 1) throw new Error('清零待确认'); } });
  try {
    await prepared(h); await h.select(); assert.match(h.text(), /清零待确认/);
    await h.select(); assert.equal(stops, 2);
  } finally { h.restore(); }
});
test('playing seek emits seeking waiting seeked playing without pausing native media', async () => {
  const h = harness(); try {
    await prepared(h); h.video.paused = false; h.event('playing');
    h.video.currentTime = 6; h.video.seeking = true; h.event('seeking');
    h.receive({ ...initial(), status: 'seeking', epoch: 2, sequence: 2 });
    h.video.readyState = 2; h.event('waiting');
    h.receive({ ...initial(), status: 'waiting', epoch: 2, sequence: 3 });
    assert.equal(h.video.paused, false, 'buffering echo must preserve native playback intent');
    h.video.seeking = false; h.video.readyState = 4; h.event('seeked'); h.event('playing');
    assert.equal(h.socket.sent.at(-1).state, 'playing');
    assert.equal(h.socket.sent.at(-1).epoch, 2); assert.equal(h.pauseCount(), 0);
  } finally { h.restore(); }
});
test('older pause echo cannot undo a newer user play in the same epoch', async () => {
  const h = harness(); try {
    await prepared(h); h.event('pause');
    h.video.paused = false; h.event('playing');
    h.receive({ ...initial(), status: 'paused', epoch: 1, sequence: 1 });
    assert.equal(h.video.paused, false);
    h.receive({ ...initial(), status: 'paused', epoch: 2, sequence: 1 });
    assert.equal(h.video.paused, true, 'new safety epoch overrides even with old processed sequence');
  } finally { h.restore(); }
});
test('current sequence safety pause is authoritative while waiting recovery is native', async () => {
  const h = harness(); try {
    await prepared(h); h.video.paused = false; h.event('playing'); h.video.readyState = 2; h.event('waiting');
    h.receive({ ...initial(), status: 'waiting', sequence: 2 });
    h.video.readyState = 4; h.event('playing');
    h.receive({ ...initial(), status: 'waiting', sequence: 2 });
    assert.equal(h.video.paused, false);
    h.receive({ ...initial(), status: 'paused', sequence: 3 });
    assert.equal(h.video.paused, true);
  } finally { h.restore(); }
});
test('video displays direct capped targets without obsolete ramp indicators', async () => {
  const h = harness(); try {
    await prepared(h);
    h.receive({ ...initial(), channels: { A: { target: 60, capped_target: 40, strength: 40,
      pattern: 'synthetic', ramping: true, reason: null }, B: initial().channels.B } });
    assert.match(h.text(), /直接到达限幅目标/);
    assert.match(h.text(), /CSV 目标60限幅目标40已确认强度40/);
    assert.doesNotMatch(h.text(), /缓升|每 2 秒/);
  } finally { h.restore(); }
});

test('video multiplier updates the active session without emitting a media clock event', async () => {
  const calls = [];
  const h = harness({ async setOutputMultiplier(id, channel, percent) {
    calls.push([id, channel, percent]);
    return { ...initial(), output_percent: { ...initial().output_percent, [channel]: percent } };
  } });
  try {
    await prepared(h);
    assert.equal(h.multiplier('A').percent, 100);
    assert.equal(h.multiplier('B').percent, 100);
    await h.multiplier('A').apply(110);
    await h.multiplier('B').apply(95);
    assert.deepEqual(calls, [['session-1', 'A', 110], ['session-1', 'B', 95]]);
    assert.equal(h.multiplier('A').percent, 110);
    assert.equal(h.multiplier('B').percent, 95);
    assert.equal(h.socket.sent.length, 0);
  } finally { h.restore(); }
});

test('foreground media progress is observed without rendered frame callbacks and stops on frozen time', async () => {
  const h = harness(); try {
    await prepared(h); h.video.paused = false; h.event('playing');
    h.sample(200, .2); h.sample(400, .4);
    assert.deepEqual(h.socket.sent.map(m => m.position_ms), [0, 200, 400]);
    h.sample(600, .4); h.sample(1800, .4);
    assert.equal(h.socket.sent.length, 3, 'frozen media must expire rather than renew its lease');
    h.unmount(); assert.equal(h.timerCount(), 0); assert.equal(h.listenerCount(), 0);
  } finally { h.restore(); }
});

test('fallback cannot renew waiting, seeking, paused, hidden or disconnected playback', async () => {
  const h = harness(); try {
    await prepared(h); h.video.paused = false; h.event('playing');
    let time = 0;
    for (const state of ['waiting', 'seeking', 'pause']) {
      h.event(state); const count = h.socket.sent.length;
      h.sample(time += 200, time / 1000);
      assert.equal(h.socket.sent.length, count, state);
      h.video.paused = false; h.event('playing');
    }
    h.hidden(true); const count = h.socket.sent.length;
    h.video.paused = false; h.sample(time += 200, time / 1000);
    assert.equal(h.socket.sent.length, count);
    h.hidden(false); h.sample(time += 200, time / 1000);
    assert.equal(h.socket.sent.length, count, 'visibility alone cannot resume authorization');
    h.event('playing'); h.sample(time += 200, time / 1000);
    assert.equal(h.socket.sent.at(-1).position_ms, time);
    h.socket.close(); const closedCount = h.socket.sent.length;
    h.sample(time += 200, time / 1000); assert.equal(h.socket.sent.length, closedCount);
  } finally { h.restore(); }
});
