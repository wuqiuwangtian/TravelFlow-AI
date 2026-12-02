import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../desktop/ui/console.js', import.meta.url), 'utf8');
function page(fetch) {
  const nodes = new Map();
  const listeners = new Map();
  const timers = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { value: '', checked: false, hidden: false, disabled: false, textContent: '', addEventListener() {} });
    return nodes.get(id);
  };
  const snapshot = {
    mode: 'wsl', preferences: {}, runtime: { ready: true, services: [], selection: {}, checked_at: 1 },
    preview: { confirmation: 'fixture', database_exists: true, selection: {}, preparation: { ready: true }, ports: [8000, 3100] },
  };
  const context = vm.createContext({
    document: { getElementById: node, querySelectorAll: () => [], documentElement: { dataset: {} }, visibilityState: 'visible', addEventListener: (name, callback) => listeners.set(name, callback) },
    window: { confirm: () => true, addEventListener: (name, callback) => listeners.set(name, callback) },
    location: { hash: '#fixture' }, history: { replaceState() {} }, sessionStorage: { setItem() {} },
    fetch: (...args) => Promise.resolve().then(() => fetch(...args)), AbortController,
    setInterval() {}, setTimeout: (callback) => { const id = Symbol(); timers.set(id, callback); return id; }, clearTimeout: (id) => timers.delete(id),
  });
  vm.runInContext(source, context);
  return { node, listeners, timers, run: (code) => vm.runInContext(code, context), snapshot };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
const response = (state) => ({ ok: true, json: async () => state });

test('a hung status request times out and a later refresh recovers without changing the draft', async () => {
  let calls = 0;
  let fixture;
  const ui = page((_path, options) => {
    calls += 1;
    if (calls === 1) return new Promise((_resolve, reject) => options.signal?.addEventListener('abort', () => reject(Object.assign(new Error(), { name: 'AbortError' }))));
    return Promise.resolve(response(fixture));
  });
  fixture = ui.snapshot;
  ui.node('env-file').value = '/draft/private.env';
  ui.run('dirty = true; loaded = true');
  await tick();
  assert.equal(ui.timers.size, 1, 'requests must have a deadline');
  [...ui.timers.values()][0]();
  await tick();
  assert.match(ui.node('connection').textContent, /无法连接/);
  await ui.run('refresh()');
  assert.match(ui.node('connection').textContent, /已连接/);
  assert.equal(ui.node('env-file').value, '/draft/private.env');
  assert.equal(ui.timers.size, 0);
});

test('lost connection hides stale health and disables actions even when an input renders again', async () => {
  let failing = false;
  let fixture;
  const ui = page(() => failing ? Promise.reject(new Error('offline')) : Promise.resolve(response(fixture)));
  fixture = ui.snapshot;
  await tick();
  await ui.run('refresh()');
  assert.equal(ui.node('open-app').hidden, false);
  failing = true;
  ui.node('confirm').checked = true;
  await ui.run('refresh()');
  ui.run('render()');
  assert.equal(ui.node('open-app').hidden, true);
  assert.equal(ui.node('start').disabled, true);
  assert.equal(ui.node('inspect').disabled, true);
  assert.equal(ui.node('confirm').checked, false);
  assert.match(ui.node('runtime-state').textContent, /未确认/);
});

test('returning to a visible page rechecks status but never repeats a control operation', async () => {
  const paths = [];
  let fixture;
  const ui = page((path) => { paths.push(path); return Promise.resolve(response(fixture)); });
  fixture = ui.snapshot;
  await tick();
  ui.node('database').value = '/draft/keep.sqlite';
  ui.run('loaded = true; dirty = true');
  assert.equal(typeof ui.listeners.get('visibilitychange'), 'function');
  ui.listeners.get('visibilitychange')();
  await tick();
  assert.ok(paths.length >= 2);
  assert.ok(paths.every((path) => path === '/api/state'));
  assert.equal(ui.node('database').value, '/draft/keep.sqlite');
});

test('a control request timeout does not replay the operation and the deadline covers its body', async () => {
  let fixture;
  let posts = 0;
  let signal;
  const ui = page((path, options) => {
    if (options.method !== 'POST') return Promise.resolve(response(fixture));
    posts += 1;
    signal = options.signal;
    return Promise.resolve({ ok: true, json: () => new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(Object.assign(new Error(), { name: 'AbortError' })))) });
  });
  fixture = ui.snapshot;
  await tick();
  const request = ui.run('api("/api/stop", {})');
  await tick();
  assert.equal(ui.timers.size, 1);
  [...ui.timers.values()][0]();
  await assert.rejects(request, /操作可能已被接收/);
  await ui.run('refresh()');
  assert.equal(posts, 1);
  assert.equal(signal.aborted, true);
  assert.equal(ui.timers.size, 0);
});

test('sync controls display pairing info when connected and lock down on disconnect', async () => {
  let failing = false;
  const fixture = {
    mode: 'windows-native',
    preferences: {},
    runtime: null,
    sync: {
      running: true,
      windows_native: true,
      backend_python_ready: true,
      bind_candidates: ['10.226.92.198', '127.0.0.1'],
      config: { bind_host: '10.226.92.198', port: 0, san_ips: [] },
      lan_host: '10.226.92.198',
      lan_port: 18443,
      cert_sha256: 'a'.repeat(64),
      exchange_enabled: true,
      pairing: {
        lan_host: '10.226.92.198',
        lan_port: 18443,
        cert_sha256: 'a'.repeat(64),
        pairing_session_id: 'sess-1',
        pairing_code: '654321',
        expires_at: '2026-11-27T17:00:00+00:00',
      },
      pairing_json: '{"pairing_code":"654321"}',
      pending_requests: [],
      devices: [],
      exchange_grants: [],
      trip: {
        title: '北京三日游',
        dataset_id: 'p3-d1-handoff-dataset',
        travel_id: '92ba6a148a17',
        branch_id: 'f4f921d01f4e',
        head_revision_id: '9639db1eb3b8',
        expense_count: 1,
        paid_cents: 8635,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
      },
    },
  };
  const ui = page(() => (failing ? Promise.reject(new Error('offline')) : Promise.resolve(response(fixture))));
  await tick();
  await ui.run('refresh()');
  assert.equal(ui.node('sync-pairing-box').hidden, false);
  assert.equal(ui.node('sync-pair-code').textContent, '654321');
  assert.equal(ui.node('sync-port').value, '0');
  assert.equal(ui.node('sync-start').disabled, true);
  assert.equal(ui.node('sync-stop').disabled, false);
  assert.equal(ui.node('sync-open-pairing').disabled, false);

  // When server persists an auto-allocated port into sync.config.port, UI updates sync-port.
  fixture.sync.config = { bind_host: '10.226.92.198', port: 18443, san_ips: [] };
  await ui.run('refresh()');
  assert.equal(ui.node('sync-port').value, '18443');

  failing = true;
  await ui.run('refresh()');
  assert.equal(ui.node('sync-pairing-box').hidden, true);
  assert.equal(ui.node('sync-stop').disabled, true);
  assert.equal(ui.node('sync-open-pairing').disabled, true);
  assert.match(ui.node('sync-state').textContent, /未确认/);
});

test('management UI defaults snapshot read OFF and supports explicit grant and revoke', async () => {
  const posts = [];
  const makeEl = (tag) => {
    const listeners = new Map();
    return {
      tagName: tag.toUpperCase(),
      className: '',
      _text: '',
      get textContent() { return this._text; },
      set textContent(v) { this._text = String(v); if (this._text === '') this.children = []; },
      value: '',
      checked: false,
      disabled: false,
      hidden: false,
      type: '',
      dataset: {},
      children: [],
      appendChild(child) { this.children.push(child); return child; },
      addEventListener(name, cb) { listeners.set(name, cb); },
      focus() {},
      click() { listeners.get('click')?.(); },
      trigger(name) { listeners.get(name)?.(); },
    };
  };
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };
  const findAll = (root, pred, acc = []) => {
    if (pred(root)) acc.push(root);
    for (const c of root.children || []) findAll(c, pred, acc);
    return acc;
  };
  const fixture = {
    mode: 'windows-native',
    preferences: {},
    runtime: null,
    sync: {
      running: true,
      windows_native: true,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: { bind_host: '127.0.0.1', port: 18443, san_ips: [] },
      lan_host: '127.0.0.1',
      lan_port: 18443,
      cert_sha256: 'b'.repeat(64),
      exchange_enabled: true,
      pairing: null,
      pairing_json: null,
      pending_requests: [],
      devices: [
        { device_id: 'dev-paired-1', device_name: 'Test Phone', status: 'active', paired_at: '2026-11-29T00:00:00Z', revoked_at: null },
      ],
      exchange_grants: [
        {
          paired_device_id: 'dev-paired-1',
          dataset_id: 'p3-d1-handoff-dataset',
          source_device_id: 'biz-phone-1',
          travel_id: '92ba6a148a17',
          branch_id: 'f4f921d01f4e',
          can_write: 1,
          can_lookup_receipt: 1,
          can_read_expense_snapshot: 0,
          can_read_itinerary_snapshot: 0,
          granted_at: '2026-11-29T00:01:00Z',
        },
      ],
      observed_source_devices: {},
      trip: {
        title: '北京三日游',
        dataset_id: 'p3-d1-handoff-dataset',
        travel_id: '92ba6a148a17',
        branch_id: 'f4f921d01f4e',
        head_revision_id: '9639db1eb3b8',
        expense_count: 1,
        paid_cents: 8635,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
        default_source_devices: [],
        receipt_source_devices: [],
      },
    },
  };
  const context = vm.createContext({
    document: {
      getElementById: node,
      querySelectorAll: () => [],
      createElement: makeEl,
      createTextNode: (text) => ({ nodeType: 3, textContent: text, children: [] }),
      documentElement: { dataset: {} },
      visibilityState: 'visible',
      addEventListener() {},
    },
    window: { confirm: () => true, addEventListener() {} },
    location: { hash: '#fixture' },
    history: { replaceState() {} },
    sessionStorage: { setItem() {} },
    fetch: (path, options) => Promise.resolve().then(() => {
      if (options?.method === 'POST') {
        const body = JSON.parse(options.body);
        posts.push({ path, body });
        if (path === '/api/sync-snapshot-permission') {
          fixture.sync.exchange_grants[0].can_read_expense_snapshot = body.can_read_expense_snapshot ? 1 : 0;
        }
        if (path === '/api/sync-itinerary-snapshot-permission') {
          fixture.sync.exchange_grants[0].can_read_itinerary_snapshot = body.can_read_itinerary_snapshot ? 1 : 0;
        }
        return response({ accepted: true });
      }
      return response(fixture);
    }),
    AbortController,
    setInterval() {},
    setTimeout: () => Symbol(),
    clearTimeout() {},
  });
  vm.runInContext(source, context);
  await tick();
  await vm.runInContext('refresh()', context);

  // 1. Default legacy/existing grant renders snapshot checkbox UNCHECKED and "授予快照读取" button.
  const list = node('sync-devices-list');
  const chk1 = findAll(list, (n) => n.dataset?.snapshotCheckbox === 'dev-paired-1')[0];
  assert.ok(chk1, 'snapshot checkbox must render');
  assert.equal(chk1.checked, false);
  const grantBtn = findAll(list, (n) => n.dataset?.action === 'sync-snapshot-grant')[0];
  assert.ok(grantBtn, 'explicit snapshot grant button must render');
  assert.equal(grantBtn.textContent, '授予快照读取');

  // 2. Clicking "授予快照读取" posts can_read_expense_snapshot: true and updates button to revoke.
  grantBtn.click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[0], {
    path: '/api/sync-snapshot-permission',
    body: { device_id: 'dev-paired-1', can_read_expense_snapshot: true },
  });
  const chk2 = findAll(list, (n) => n.dataset?.snapshotCheckbox === 'dev-paired-1')[0];
  assert.equal(chk2.checked, true);
  const revokeSnapBtn = findAll(list, (n) => n.dataset?.action === 'sync-snapshot-revoke')[0];
  assert.ok(revokeSnapBtn, 'explicit snapshot revoke button must render');
  assert.equal(revokeSnapBtn.textContent, '撤销快照读取');

  // 3. Clicking "撤销快照读取" posts can_read_expense_snapshot: false.
  revokeSnapBtn.click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[1], {
    path: '/api/sync-snapshot-permission',
    body: { device_id: 'dev-paired-1', can_read_expense_snapshot: false },
  });
  const chk3 = findAll(list, (n) => n.dataset?.snapshotCheckbox === 'dev-paired-1')[0];
  assert.equal(chk3.checked, false);

  // 4. Independent itinerary snapshot permission defaults OFF and supports explicit grant & revoke.
  const itinChk1 = findAll(list, (n) => n.dataset?.itineraryCheckbox === 'dev-paired-1')[0];
  assert.ok(itinChk1, 'itinerary checkbox must render');
  assert.equal(itinChk1.checked, false);
  const itinGrantBtn = findAll(list, (n) => n.dataset?.action === 'sync-itinerary-grant')[0];
  assert.ok(itinGrantBtn, 'explicit itinerary grant button must render');
  assert.equal(itinGrantBtn.textContent, '授予行程读取');
  itinGrantBtn.click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[2], {
    path: '/api/sync-itinerary-snapshot-permission',
    body: { device_id: 'dev-paired-1', can_read_itinerary_snapshot: true },
  });
  const itinChk2 = findAll(list, (n) => n.dataset?.itineraryCheckbox === 'dev-paired-1')[0];
  assert.equal(itinChk2.checked, true);
  const itinRevokeBtn = findAll(list, (n) => n.dataset?.action === 'sync-itinerary-revoke')[0];
  assert.ok(itinRevokeBtn, 'explicit itinerary revoke button must render');
  assert.equal(itinRevokeBtn.textContent, '撤销行程读取');
  itinRevokeBtn.click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[3], {
    path: '/api/sync-itinerary-snapshot-permission',
    body: { device_id: 'dev-paired-1', can_read_itinerary_snapshot: false },
  });
  const itinChk3 = findAll(list, (n) => n.dataset?.itineraryCheckbox === 'dev-paired-1')[0];
  assert.equal(itinChk3.checked, false);
});
