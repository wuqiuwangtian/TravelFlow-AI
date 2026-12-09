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

test('management UI selects target trip/branch, previews target before auth, and never auto-transfers old grants', async () => {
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
  const availableTrips = [
    {
      travel_id: '92ba6a148a17',
      title: '北京三日游',
      branches: [
        { branch_id: 'f4f921d01f4e', title: '主方案', is_primary: true, head_revision_id: 'rev-bj-1', expense_count: 1, paid_cents: 8635, day_count: 3, pending_outbound_count: 0, confirmed_outbound_count: 0 },
        { branch_id: '80a581ac74f9', title: '虚构备选', is_primary: false, head_revision_id: 'rev-bj-2', expense_count: 0, paid_cents: 0, day_count: 1, pending_outbound_count: 0, confirmed_outbound_count: 0 },
      ],
    },
    {
      travel_id: '7e4a9c2b10f5',
      title: '杭州两日游',
      branches: [
        { branch_id: 'c2d8e1a4b709', title: '西湖主方案', is_primary: true, head_revision_id: 'rev-hz-1', expense_count: 1, paid_cents: 15000, day_count: 2, pending_outbound_count: 0, confirmed_outbound_count: 0 },
        { branch_id: 'd9f1b3c5e812', title: '西溪备选', is_primary: false, head_revision_id: 'rev-hz-2', expense_count: 1, paid_cents: 4200, day_count: 1, pending_outbound_count: 0, confirmed_outbound_count: 0 },
      ],
    },
  ];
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
      cert_sha256: 'c'.repeat(64),
      exchange_enabled: true,
      available_trips: availableTrips,
      pairing: {
        lan_host: '127.0.0.1',
        lan_port: 18443,
        cert_sha256: 'c'.repeat(64),
        pairing_session_id: 'sess-bj',
        pairing_code: '123456',
        expires_at: '2026-12-03T12:00:00Z',
        trip: {
          title: '北京三日游',
          dataset_id: 'p3-d1-handoff-dataset',
          travel_id: '92ba6a148a17',
          branch_id: 'f4f921d01f4e',
          current_revision_id: 'rev-bj-1',
        },
      },
      pairing_json: JSON.stringify({
        lan_host: '127.0.0.1',
        lan_port: 18443,
        cert_sha256: 'c'.repeat(64),
        pairing_session_id: 'sess-bj',
        pairing_code: '123456',
        expires_at: '2026-12-03T12:00:00Z',
        trip: {
          title: '北京三日游',
          dataset_id: 'p3-d1-handoff-dataset',
          travel_id: '92ba6a148a17',
          branch_id: 'f4f921d01f4e',
          current_revision_id: 'rev-bj-1',
        },
      }),
      pending_requests: [],
      devices: [
        { device_id: 'dev-a', device_name: 'Phone A', status: 'active', paired_at: '2026-12-03T00:00:00Z', revoked_at: null },
      ],
      exchange_grants: [
        {
          paired_device_id: 'dev-a',
          dataset_id: 'p3-d1-handoff-dataset',
          source_device_id: 'biz-a',
          travel_id: '92ba6a148a17',
          branch_id: 'f4f921d01f4e',
          travel_title: '北京三日游',
          branch_title: '主方案',
          can_write: 1,
          can_lookup_receipt: 1,
          can_read_expense_snapshot: 1,
          can_read_itinerary_snapshot: 1,
          granted_at: '2026-12-03T00:01:00Z',
        },
      ],
      observed_source_devices: {},
      trip: {
        title: '北京三日游',
        branch_title: '主方案',
        dataset_id: 'p3-d1-handoff-dataset',
        travel_id: '92ba6a148a17',
        branch_id: 'f4f921d01f4e',
        head_revision_id: 'rev-bj-1',
        expense_count: 1,
        paid_cents: 8635,
        day_count: 3,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
        default_source_devices: [],
        receipt_source_devices: [],
      },
    },
  };
  const copied = [];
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
    navigator: { clipboard: { writeText: async (txt) => { copied.push(txt); } } },
    location: { hash: '#fixture' },
    history: { replaceState() {} },
    sessionStorage: { setItem() {} },
    fetch: (path, options) => Promise.resolve().then(() => {
      if (options?.method === 'POST') {
        const body = JSON.parse(options.body);
        posts.push({ path, body });
        if (path === '/api/sync-select-target') {
          const tripObj = availableTrips.find((t) => t.travel_id === body.travel_id);
          const brObj = tripObj.branches.find((b) => b.branch_id === body.branch_id);
          fixture.sync.trip = {
            ...fixture.sync.trip,
            title: tripObj.title,
            branch_title: brObj.title,
            travel_id: tripObj.travel_id,
            branch_id: brObj.branch_id,
            head_revision_id: brObj.head_revision_id,
            expense_count: brObj.expense_count,
            paid_cents: brObj.paid_cents,
            day_count: brObj.day_count,
          };
          fixture.sync.pairing = null;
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

  // 1. Target selector shows 2 trips & 2 branches for 北京三日游, pairing copy preserves exact
  //    5-field trip payload readable by 1cb57ff, while desktop UI still displays branch_title.
  assert.equal(node('sync-target-box').hidden, false);
  assert.equal(node('sync-trip-select').children.length, 2);
  assert.equal(node('sync-branch-select').children.length, 2);
  assert.match(node('sync-pair-target').textContent, /北京三日游 \/ 主方案/);
  node('sync-copy-pairing').click();
  await tick();
  assert.equal(copied.length, 1);
  assert.deepEqual(
    Object.keys(JSON.parse(copied[0]).trip).sort(),
    ['branch_id', 'current_revision_id', 'dataset_id', 'title', 'travel_id'],
  );
  const list = node('sync-devices-list');
  const preview1 = findAll(list, (n) => Boolean(n.dataset?.authorizeTarget))[0];
  assert.ok(preview1, 'pre-auth target preview must render');
  assert.match(preview1.textContent, /授权前核对目标：北京三日游 \/ 主方案/);
  assert.equal(findAll(list, (n) => n.dataset?.targetMismatchWarn === 'true').length, 0);

  // 2. Switch trip selector to 杭州两日游 and branch to 西溪备选, then apply target.
  node('sync-trip-select').value = '7e4a9c2b10f5';
  node('sync-trip-select').trigger('change');
  assert.equal(node('sync-branch-select').children.length, 2);
  assert.equal(node('sync-branch-select').value, 'c2d8e1a4b709');
  node('sync-branch-select').value = 'd9f1b3c5e812';
  node('sync-branch-select').trigger('change');
  assert.equal(node('sync-apply-target').disabled, false);
  node('sync-apply-target').click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[0], {
    path: '/api/sync-select-target',
    body: { travel_id: '7e4a9c2b10f5', branch_id: 'd9f1b3c5e812' },
  });

  // 3. After switching target: preview updates to 杭州两日游 / 西溪备选, existing grant warns
  //    that old grant did NOT auto-transfer, checkboxes reset to OFF, and button says 改绑至当前目标.
  const preview2 = findAll(list, (n) => Boolean(n.dataset?.authorizeTarget))[0];
  assert.match(preview2.textContent, /授权前核对目标：杭州两日游 \/ 西溪备选/);
  const warn = findAll(list, (n) => n.dataset?.targetMismatchWarn === 'true')[0];
  assert.ok(warn, 'mismatch warning must render when target differs from existing grant');
  assert.match(warn.textContent, /切换目标不会自动转移旧授权/);
  const snapChk = findAll(list, (n) => n.dataset?.snapshotCheckbox === 'dev-a')[0];
  const itinChk = findAll(list, (n) => n.dataset?.itineraryCheckbox === 'dev-a')[0];
  assert.equal(snapChk.checked, false, 'snapshot permission must NOT silently carry over to new target');
  assert.equal(itinChk.checked, false, 'itinerary permission must NOT silently carry over to new target');
  const authBtn = findAll(list, (n) => n.dataset?.action === 'sync-authorize')[0];
  assert.equal(authBtn.textContent, '改绑至当前目标');

  // 4. Clicking re-bind sends explicit travel_id + branch_id + unchecked permissions.
  authBtn.click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[1], {
    path: '/api/sync-authorize',
    body: {
      device_id: 'dev-a',
      source_device_id: 'biz-a',
      travel_id: '7e4a9c2b10f5',
      branch_id: 'd9f1b3c5e812',
      can_read_expense_snapshot: false,
      can_read_itinerary_snapshot: false,
    },
  });

  // 5. When the explicitly selected trip is archived or its branch becomes unavailable:
  //    UI prompts re-selection, disables pairing generation & authorization, hides pairing box,
  //    keeps existing grants visible, and keeps apply-target enabled for re-selection.
  fixture.sync.trip = null;
  fixture.sync.pairing = null;
  fixture.sync.pairing_json = null;
  fixture.sync.target_unavailable = true;
  fixture.sync.target_error = '已选中的旅行「杭州两日游」（7e4a9c2b10f5）已归档，请重新选择可用旅行与分支。';
  fixture.sync.available_trips = [availableTrips[0]];
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-target-error').hidden, false);
  assert.match(node('sync-target-error').textContent, /已归档/);
  assert.equal(node('sync-open-pairing').disabled, true);
  assert.equal(node('sync-pairing-box').hidden, true);
  assert.equal(node('sync-copy-pairing').disabled, true);
  assert.equal(node('sync-apply-target').disabled, false);
  const unavailWarn = findAll(list, (n) => n.dataset?.targetUnavailableWarn === 'true')[0];
  assert.ok(unavailWarn, 'unavailable target warning must render in active device card');
  const authBtnDisabled = findAll(list, (n) => n.dataset?.action === 'sync-authorize')[0];
  assert.equal(authBtnDisabled.disabled, true);
});

test('management UI opens isolated sync trip/branch via application-qa and preserves other running databases', async () => {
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
      href: '#',
      checked: false,
      disabled: false,
      hidden: false,
      type: '',
      dataset: {},
      children: [],
      appendChild(child) { this.children.push(child); return child; },
      addEventListener(name, cb) { listeners.set(name, cb); },
      dispatchEvent(ev) { listeners.get(ev.type)?.(ev); },
      focus() {},
      click() { listeners.get('click')?.(); },
    };
  };
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };
  node('backend-port').value = '8000';
  node('frontend-port').value = '3100';
  const syncDbPath = '/tmp/console/lan-sync/trip/travel.sqlite';
  const otherDbPath = '/tmp/console/qa/qa.sqlite';
  const fixture = {
    mode: 'wsl',
    preferences: {},
    runtime: null,
    runtime_unverified: false,
    state_error: null,
    sync: {
      running: true,
      windows_native: false,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: { bind_host: '127.0.0.1', port: 18443, san_ips: [] },
      lan_host: '127.0.0.1',
      lan_port: 18443,
      cert_sha256: 'd'.repeat(64),
      exchange_enabled: true,
      pairing: null,
      pairing_json: null,
      pending_requests: [],
      devices: [],
      exchange_grants: [],
      observed_source_devices: {},
      available_trips: [],
      target_unavailable: false,
      target_error: null,
      trip_db: syncDbPath,
      trip_db_exists: true,
      trip: {
        title: '北京三日游',
        branch_title: '主方案',
        dataset_id: 'p3-d1-handoff-dataset',
        travel_id: '92ba6a148a17',
        branch_id: 'f4f921d01f4e',
        database: syncDbPath,
        head_revision_id: '9639db1eb3b8',
        expense_count: 2,
        paid_cents: 10358,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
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
        posts.push({ path, body: JSON.parse(options.body) });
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

  // 1. Idle state: shows isolated sync DB, hides direct trip link, enables fill-and-preview button.
  assert.equal(node('sync-db').textContent, syncDbPath);
  assert.equal(node('sync-open-trip').hidden, true);
  assert.equal(node('sync-use-trip-db').hidden, false);
  assert.equal(node('sync-use-trip-db').disabled, false);

  // Clicking fill-and-preview populates application-qa + syncDbPath and posts /api/inspect.
  node('sync-use-trip-db').click();
  await tick();
  await tick();
  await tick();
  assert.equal(node('profile').value, 'application-qa');
  assert.equal(node('env-file').value, '');
  assert.equal(node('database').value, syncDbPath);
  assert.deepEqual(posts[0], {
    path: '/api/inspect',
    body: {
      profile: 'application-qa',
      env_file: '',
      database: syncDbPath,
      ports: [8000, 3100],
    },
  });

  // 2. When another database is already open: preserves instance, hides trip link, disables button,
  //    and shows explicit warning naming both databases.
  fixture.runtime = {
    ready: true,
    checked_at: 100,
    selection: { profile: 'application-qa', database: otherDbPath, env_file: '/tmp/console/qa/qa.env' },
    services: [
      { role: 'backend', port: 8000, database: otherDbPath, healthy: true },
      { role: 'frontend', port: 3100, healthy: true },
    ],
  };
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-open-trip').hidden, true);
  assert.equal(node('sync-use-trip-db').disabled, true);
  assert.equal(node('sync-app-notice').hidden, false);
  assert.equal(node('sync-app-notice').className, 'sync-warn');
  assert.match(node('sync-app-notice').textContent, /qa\.sqlite/);
  assert.match(node('sync-app-notice').textContent, /travel\.sqlite/);
  assert.match(node('sync-app-notice').textContent, /已保留原实例/);

  // 3. When TravelFlow is running on the SAME isolated sync DB & ready:
  //    hides fill button and links directly to /chat/<travel_id>?branch=<branch_id>.
  fixture.runtime = {
    ready: true,
    checked_at: 200,
    selection: { profile: 'application-qa', database: syncDbPath, env_file: '/tmp/console/qa/qa.env' },
    services: [
      { role: 'backend', port: 8000, database: syncDbPath, healthy: true },
      { role: 'frontend', port: 3100, healthy: true },
    ],
  };
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-use-trip-db').hidden, true);
  assert.equal(node('sync-open-trip').hidden, false);
  assert.equal(
    node('sync-open-trip').href,
    'http://127.0.0.1:3100/chat/92ba6a148a17?branch=f4f921d01f4e',
  );
  assert.match(node('sync-open-trip').textContent, /北京三日游 \/ 主方案/);

  delete fixture.runtime.services[0].database;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-open-trip').hidden, true);
  fixture.runtime.services[0].database = syncDbPath;
  fixture.runtime_unverified = true;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-open-trip').hidden, true);
  fixture.runtime_unverified = false;

  // Switching selected trip/branch immediately updates the travel-page deep link.
  fixture.sync.trip = {
    ...fixture.sync.trip,
    title: '杭州两日游',
    branch_title: '西溪备选',
    travel_id: '7e4a9c2b10f5',
    branch_id: 'd9f1b3c5e812',
  };
  await vm.runInContext('refresh()', context);
  assert.equal(
    node('sync-open-trip').href,
    'http://127.0.0.1:3100/chat/7e4a9c2b10f5?branch=d9f1b3c5e812',
  );
  assert.match(node('sync-open-trip').textContent, /杭州两日游 \/ 西溪备选/);

  // Unavailable target hides the direct trip link.
  fixture.sync.target_unavailable = true;
  fixture.sync.trip = null;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-open-trip').hidden, true);
  assert.equal(node('sync-app-notice').className, 'sync-warn');
});

test('management UI distinguishes offline-deliverable vs revoked-undeliverable vs unknown-origin corrections and blocks source reuse', async () => {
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
  const textTree = (root) => [root.textContent, ...(root.children || []).map(textTree)].join(' ');

  const fixture = {
    mode: 'wsl',
    preferences: {},
    runtime: null,
    sync: {
      running: true,
      windows_native: false,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: { bind_host: '127.0.0.1', port: 18443, san_ips: [] },
      lan_host: '127.0.0.1',
      lan_port: 18443,
      cert_sha256: 'd'.repeat(64),
      exchange_enabled: true,
      pairing: null,
      pairing_json: null,
      pending_requests: [],
      devices: [
        { device_id: 'dev-revoked-a', device_name: '旧手机 A', status: 'revoked', paired_at: '2026-12-06T01:00:00+00:00', revoked_at: '2026-12-06T02:00:00+00:00' },
        { device_id: 'dev-offline-b', device_name: '离线手机 B', status: 'active', paired_at: '2026-12-06T01:10:00+00:00', revoked_at: null },
        { device_id: 'dev-new-c', device_name: '新配对手机 C', status: 'active', paired_at: '2026-12-06T03:00:00+00:00', revoked_at: null },
      ],
      exchange_grants: [
        {
          paired_device_id: 'dev-offline-b',
          dataset_id: 'ds-item12',
          source_device_id: 'biz-b',
          travel_id: 'trip-1',
          branch_id: 'br-1',
          travel_title: '虚构苏州两日游',
          branch_title: '主方案',
          can_write: 1,
          can_lookup_receipt: 1,
          can_read_expense_snapshot: 0,
          can_read_itinerary_snapshot: 0,
          granted_at: '2026-12-06T01:11:00+00:00',
        },
      ],
      exchange_grant_history: [
        {
          id: 1,
          paired_device_id: 'dev-revoked-a',
          device_name: '旧手机 A',
          dataset_id: 'ds-item12',
          source_device_id: 'biz-a',
          travel_id: 'trip-1',
          branch_id: 'br-1',
          travel_title: '虚构苏州两日游',
          branch_title: '主方案',
          granted_at: '2026-12-06T01:01:00+00:00',
          ended_at: '2026-12-06T02:00:00+00:00',
          end_reason: 'revoked',
        },
      ],
      observed_source_devices: {},
      outbound_corrections: {
        summary: {
          total: 6,
          pending_total: 5,
          deliverable: 1,
          deliverable_unsent: 1,
          deliverable_verification_pending: 0,
          undeliverable_revoked: 2,
          undeliverable_revoked_before: 1,
          undeliverable_revoked_after: 1,
          undeliverable_ungranted: 1,
          unknown_origin: 1,
          confirmed: 1,
        },
        items_total: 250,
        items_truncated: true,
        items: [
          {
            operation_id: 'op-confirmed-a',
            entity_id: 'exp-a',
            expense_title: '茶馆',
            amount_cents: 1900,
            expected_revision_id: 'v1',
            source_revision_id: 'v2',
            delivery_state: 'confirmed',
            classification: 'confirmed',
            deliverable: false,
            reason: 'confirmed',
            queued_timing: null,
            owner_source_device_id: 'biz-a',
            target_device_id: 'dev-revoked-a',
            target_device_name: '旧手机 A',
            target_device_status: 'revoked',
            confirmed_mobile_revision_id: 'm-rev-1',
            confirmed_at: '2026-12-06T01:20:00+00:00',
          },
          {
            operation_id: 'op-rev-before',
            entity_id: 'exp-a',
            expense_title: '茶馆',
            amount_cents: 2150,
            expected_revision_id: 'v2',
            source_revision_id: 'v3',
            delivery_state: 'unsent',
            classification: 'undeliverable_revoked',
            deliverable: false,
            reason: 'device_revoked',
            queued_timing: 'before_revoke',
            owner_source_device_id: 'biz-a',
            target_device_id: 'dev-revoked-a',
            target_device_name: '旧手机 A',
            target_device_status: 'revoked',
            revoked_at: '2026-12-06T02:00:00+00:00',
          },
          {
            operation_id: 'op-offline-b',
            entity_id: 'exp-b',
            expense_title: '园林门票',
            amount_cents: 3350,
            expected_revision_id: 'v4',
            source_revision_id: 'v5',
            delivery_state: 'unsent',
            classification: 'deliverable',
            deliverable: true,
            reason: 'device_authorized_offline_or_pending',
            queued_timing: null,
            owner_source_device_id: 'biz-b',
            target_device_id: 'dev-offline-b',
            target_device_name: '离线手机 B',
            target_device_status: 'active',
          },
          {
            operation_id: 'op-rev-after',
            entity_id: 'exp-a',
            expense_title: '茶馆',
            amount_cents: 2580,
            expected_revision_id: 'v5',
            source_revision_id: 'v6',
            delivery_state: 'unsent',
            classification: 'undeliverable_revoked',
            deliverable: false,
            reason: 'device_revoked',
            queued_timing: 'after_revoke',
            owner_source_device_id: 'biz-a',
            target_device_id: 'dev-revoked-a',
            target_device_name: '旧手机 A',
            target_device_status: 'revoked',
            revoked_at: '2026-12-06T02:00:00+00:00',
          },
          {
            operation_id: 'op-legacy-unknown',
            entity_id: 'exp-legacy',
            expense_title: '旧消费',
            amount_cents: 999,
            expected_revision_id: 'v0',
            source_revision_id: 'v1',
            delivery_state: 'unsent',
            classification: 'unknown_origin',
            deliverable: false,
            reason: 'origin_unverifiable',
            queued_timing: null,
            owner_source_device_id: null,
          },
          {
            operation_id: 'op-readonly-ungranted',
            entity_id: 'exp-ro',
            expense_title: '只读设备消费',
            amount_cents: 1200,
            expected_revision_id: 'v1',
            source_revision_id: 'v2',
            delivery_state: 'unsent',
            classification: 'undeliverable_ungranted',
            deliverable: false,
            reason: 'write_permission_disabled',
            queued_timing: null,
            owner_source_device_id: 'biz-ro',
            target_device_id: 'dev-ro',
            target_device_name: '只读手机',
            target_device_status: 'active',
          },
        ],
      },
      trip: {
        title: '虚构苏州两日游',
        branch_title: '主方案',
        dataset_id: 'ds-item12',
        travel_id: 'trip-1',
        branch_id: 'br-1',
        head_revision_id: 'v6',
        expense_count: 3,
        paid_cents: 10930,
        pending_outbound_count: 5,
        confirmed_outbound_count: 1,
        deliverable_outbound_count: 1,
        revoked_outbound_count: 2,
        ungranted_outbound_count: 1,
        unknown_origin_outbound_count: 1,
        default_source_devices: ['biz-c-fresh'],
        receipt_source_devices: ['biz-a', 'biz-b', 'biz-legacy-unmapped'],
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
    fetch: () => Promise.resolve(response(fixture)),
    AbortController,
    setInterval() {},
    setTimeout: () => Symbol(),
    clearTimeout() {},
  });
  vm.runInContext(source, context);
  await tick();
  await vm.runInContext('refresh()', context);

  // 1. sync-ledger & sync-outbox-summary explicitly separate offline-deliverable vs revoked vs unknown.
  assert.match(node('sync-ledger').textContent, /授权有效可发 1 \/ 已撤权无法投递 2 \/ 未授权暂不可发 1 \/ 归属不明 1 \/ 已确认 1/);
  assert.match(node('sync-outbox-summary').textContent, /授权有效（手机连接后可领取或确认） 1 条/);
  assert.match(node('sync-outbox-summary').textContent, /设备已撤权无法投递 2 条/);
  assert.match(node('sync-outbox-summary').textContent, /投递权限不足 1 条/);
  assert.match(node('sync-outbox-summary').textContent, /旧记录归属不明（已保留） 1 条/);
  assert.match(node('sync-outbox-summary').textContent, /已确认历史 1 条/);
  assert.match(node('sync-outbox-summary').textContent, /已优先展示 6\/250 条明细/);

  // 2. Outbox cards distinguish each classification cleanly.
  const outboxCards = findAll(node('sync-outbox-list'), (n) => Boolean(n.dataset?.operationId));
  assert.equal(outboxCards.length, 6);
  const byOp = new Map(outboxCards.map((c) => [c.dataset.operationId, c]));
  assert.equal(byOp.get('op-offline-b').dataset.classification, 'deliverable');
  assert.match(textTree(byOp.get('op-offline-b')), /待领取 · 手机连接后可接收/);
  assert.equal(byOp.get('op-rev-before').dataset.classification, 'undeliverable_revoked');
  assert.match(textTree(byOp.get('op-rev-before')), /设备已撤权 · 无法投递（撤权前已排队更正）/);
  assert.equal(byOp.get('op-rev-after').dataset.classification, 'undeliverable_revoked');
  assert.match(textTree(byOp.get('op-rev-after')), /设备已撤权 · 无法投递（撤权后桌面新增更正）/);
  assert.equal(byOp.get('op-legacy-unknown').dataset.classification, 'unknown_origin');
  assert.match(textTree(byOp.get('op-legacy-unknown')), /旧记录归属不明 · 暂无法投递/);
  assert.equal(byOp.get('op-readonly-ungranted').dataset.classification, 'undeliverable_ungranted');
  assert.match(textTree(byOp.get('op-readonly-ungranted')), /写入权限已关闭 · 暂无法投递/);
  assert.equal(byOp.get('op-confirmed-a').dataset.classification, 'confirmed');
  assert.match(textTree(byOp.get('op-confirmed-a')), /已确认送达（历史保留）/);

  // 3. Revoked device card shows prior mapping and undeliverable count.
  const devCards = findAll(node('sync-devices-list'), (n) => Boolean(n.dataset?.deviceId));
  const revCard = devCards.find((c) => c.dataset.deviceId === 'dev-revoked-a');
  assert.match(textTree(revCard), /撤销前授权映射.*biz-a/);
  assert.match(textTree(revCard), /2 条关联桌面更正无法投递/);

  // 4. Newly paired Device C NEVER gets clickable fill buttons for revoked biz-a, active biz-b,
  //    or unmapped legacy receipt biz-legacy-unmapped, while still allowing fresh default biz-c-fresh.
  const newCard = devCards.find((c) => c.dataset.deviceId === 'dev-new-c');
  const fillBtns = findAll(newCard, (n) => Boolean(n.dataset?.fillSource));
  assert.deepEqual(fillBtns.map((b) => b.dataset.fillSource), ['biz-c-fresh']);
  assert.match(textTree(newCard), /不可复用于新设备/);
  assert.match(textTree(newCard), /未匹配当前配对映射/);
});

test('management UI previews running normal-app DB target and backup, confirms enable, and warns on other-dataset grants', async () => {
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
  const textTree = (root) => [root.textContent, ...(root.children || []).map(textTree)].join(' ');

  const sourceDb = '/tmp/normal-app/travel.sqlite';
  const backupPath = '/tmp/normal-app/pre-sync-backup-1';
  const fixture = {
    mode: 'wsl',
    preferences: {},
    runtime: {
      ready: true,
      checked_at: 500,
      selection: { profile: 'application', database: sourceDb, env_file: '/tmp/dummy.env' },
      services: [
        { role: 'backend', port: 8000, database: sourceDb, healthy: true },
        { role: 'frontend', port: 3100, healthy: true },
      ],
    },
    sync: {
      running: false,
      windows_native: false,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: { bind_host: '127.0.0.1', port: 0, san_ips: [], source_mode: 'isolated' },
      source_mode: 'isolated',
      source_database: '/tmp/console/lan-sync/trip/travel.sqlite',
      source_db_status: 'handoff',
      source_db_error: null,
      pre_enable_backup: null,
      runtime_source: {
        available: true,
        reason: null,
        database: sourceDb,
        status: 'unenabled',
        kind: 'unenabled',
        enabled: false,
        can_enable: true,
        dataset_id: null,
        pre_enable_backup: null,
        default_backup_root: '/tmp/normal-app/travel.sqlite.travelflow-pre-sync-backups',
        matches_active_sync_source: false,
        trips: [
          {
            travel_id: 'trip-suzhou',
            title: '虚构苏州三日游',
            branches: [
              { branch_id: 'br-main', title: '主方案', is_primary: true, head_revision_id: 'v1', expense_count: 1, paid_cents: 8635, day_count: 2 },
              { branch_id: 'br-fork', title: '虚构园林备选', is_primary: false, head_revision_id: 'v2', expense_count: 0, paid_cents: 0, day_count: 2 },
            ],
          },
        ],
      },
      source_preview: null,
      pending_requests: [],
      devices: [
        { device_id: 'dev-old-iso', device_name: '隔离旧手机', status: 'active', paired_at: '2026-12-06T00:00:00Z', revoked_at: null },
      ],
      exchange_grants: [
        {
          paired_device_id: 'dev-old-iso',
          dataset_id: 'p3-d1-handoff-dataset',
          source_device_id: 'biz-iso-1',
          travel_id: '92ba6a148a17',
          branch_id: 'f4f921d01f4e',
          travel_title: '北京三日游',
          branch_title: '主方案',
          other_dataset: false,
          can_write: 1,
          can_lookup_receipt: 1,
          can_read_expense_snapshot: 0,
          can_read_itinerary_snapshot: 0,
        },
      ],
      exchange_grant_history: [],
      observed_source_devices: {},
      outbound_corrections: { summary: { total: 0, pending_total: 0, deliverable: 0, undeliverable_revoked: 0, undeliverable_ungranted: 0, unknown_origin: 0, confirmed: 0 }, items: [] },
      trip: {
        title: '北京三日游',
        branch_title: '主方案',
        dataset_id: 'p3-d1-handoff-dataset',
        travel_id: '92ba6a148a17',
        branch_id: 'f4f921d01f4e',
        database: '/tmp/console/lan-sync/trip/travel.sqlite',
        head_revision_id: 'rev-bj-1',
        expense_count: 1,
        paid_cents: 8635,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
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
        if (path === '/api/sync-preview-source') {
          fixture.sync.source_preview = {
            confirmation: 'conf-src-1',
            database: sourceDb,
            db_status: 'unenabled',
            travel_id: body.travel_id,
            travel_title: '虚构苏州三日游',
            branch_id: body.branch_id,
            branch_title: '虚构园林备选',
            expense_count: 0,
            paid_cents: 0,
            backup_mode: 'explicit',
            backup_location: body.backup_dir || backupPath,
            needs_restored_copy_confirm: false,
            will_switch_source: true,
            other_source_grant_count: 1,
          };
        }
        if (path === '/api/sync-enable-source') {
          fixture.sync.source_preview = null;
          fixture.sync.source_mode = 'runtime_source';
          fixture.sync.source_database = sourceDb;
          fixture.sync.source_db_status = 'enabled';
          fixture.sync.pre_enable_backup = { path: backupPath, sha256: 'a'.repeat(64) };
          fixture.sync.runtime_source.status = 'enabled';
          fixture.sync.runtime_source.matches_active_sync_source = true;
          fixture.sync.exchange_grants[0].other_dataset = true;
          fixture.sync.trip = {
            title: '虚构苏州三日游',
            branch_title: '虚构园林备选',
            dataset_id: 'ds-source-suzhou',
            travel_id: 'trip-suzhou',
            branch_id: 'br-fork',
            database: sourceDb,
            head_revision_id: 'v2',
            expense_count: 0,
            paid_cents: 0,
            pending_outbound_count: 0,
            confirmed_outbound_count: 0,
          };
        }
        if (path === '/api/sync-switch-source') {
          fixture.sync.source_mode = 'isolated';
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

  // 1. Runtime normal-app DB form is visible and populates trip/branch dropdowns.
  assert.equal(node('sync-runtime-source-form').hidden, false);
  assert.equal(node('sync-runtime-db').textContent, sourceDb);
  node('sync-enable-branch-select').value = 'br-fork';
  node('sync-enable-backup-dir').value = backupPath;
  node('sync-preview-source').click();
  await tick();
  await tick();
  await tick();

  assert.deepEqual(posts[0], {
    path: '/api/sync-preview-source',
    body: { travel_id: 'trip-suzhou', branch_id: 'br-fork', backup_dir: backupPath },
  });
  assert.equal(node('sync-source-preview-box').hidden, false);
  assert.match(node('sync-prev-backup').textContent, new RegExp(backupPath.replace(/\//g, '\\/')));
  assert.match(node('sync-prev-switch-warn').textContent, /不会自动转移/);
  assert.equal(node('sync-enable-submit').disabled, true);

  // 2. Checking confirmation unlocks submit; enabling updates backup path, target, and warns old grant!
  node('sync-enable-confirm').checked = true;
  node('sync-enable-confirm').trigger('change');
  assert.equal(node('sync-enable-submit').disabled, false);
  node('sync-enable-submit').click();
  await tick();
  await tick();
  await tick();

  assert.deepEqual(posts[1], {
    path: '/api/sync-enable-source',
    body: { confirmation: 'conf-src-1', allow_restored_copy: false },
  });
  assert.match(node('sync-source-mode').textContent, /旅行助手原库/);
  assert.match(node('sync-backup-path').textContent, new RegExp(backupPath.replace(/\//g, '\\/')));
  assert.equal(node('sync-open-trip').hidden, false);
  assert.equal(node('sync-open-trip').href, 'http://127.0.0.1:3100/chat/trip-suzhou?branch=br-fork');
  assert.equal(node('sync-use-trip-db').hidden, true);

  // Old isolated grant MUST clearly warn it belongs to another dataset (NOT auto-transferred).
  const devCards = findAll(node('sync-devices-list'), (n) => Boolean(n.dataset?.deviceId));
  const oldCard = devCards.find((c) => c.dataset.deviceId === 'dev-old-iso');
  assert.match(textTree(oldCard), /授权于其他数据源/);
  assert.match(textTree(oldCard), /切换数据源不会自动转移旧授权/);

  // 3. Switching back to isolated entry posts /api/sync-switch-source cleanly.
  assert.equal(node('sync-switch-isolated').hidden, false);
  node('sync-switch-isolated').click();
  await tick();
  await tick();
  await tick();
  assert.deepEqual(posts[2], {
    path: '/api/sync-switch-source',
    body: { source_mode: 'isolated' },
  });
});

test('management UI routes kind=handoff directly to isolated entry and disables source switches when stop is unverified', async () => {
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
      href: '',
      dataset: {},
      children: [],
      appendChild(child) { this.children.push(child); return child; },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      trigger(type) { for (const fn of listeners.get(type) || []) fn({ target: this }); },
      click() { if (!this.disabled) this.trigger('click'); },
      focus() {},
      scrollIntoView() {},
    };
  };
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };

  let modeState = 'isolated';
  let lockHeld = false;
  let rtKind = 'handoff';
  let rtStatus = 'enabled'; // Raw status=enabled with kind=handoff must still route to isolated entry!
  const previewObj = {
    confirmation: 'conf-lock-1',
    database: '/tmp/app-db/travel.sqlite',
    db_status: 'unenabled',
    travel_id: 'trip-1',
    travel_title: '虚构旅行',
    branch_id: 'br-1',
    branch_title: '备选分支',
    expense_count: 1,
    paid_cents: 1000,
    backup_mode: 'default_root',
    backup_location: '/tmp/app-db/backups',
    needs_restored_copy_confirm: false,
    will_switch_source: true,
    other_source_grant_count: 0,
  };

  const makeFixture = () => ({
    mode: 'wsl',
    project: '/repo',
    state_dir: '/state',
    preferences: { profile: 'application', env_file: '', database: '/tmp/handoff/travel.sqlite', ports: [8000, 3100] },
    defaults: { database: '/default.db', env_file: '/default.env', qa_database: '/qa.db', ports: [8000, 3100], qa_ports: [18000, 13100] },
    doctor: { ready: true, errors: [] },
    runtime: {
      ready: true,
      selection: { profile: 'application', database: '/tmp/handoff/travel.sqlite' },
      services: [{ role: 'backend', port: 8000, database: '/tmp/handoff/travel.sqlite', healthy: true }],
    },
    runtime_unverified: false,
    state_error: null,
    busy: null,
    error: null,
    preview: null,
    sync: {
      running: false,
      service_lock_held: lockHeld,
      service_stop_unverified: lockHeld,
      windows_native: false,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: {
        bind_host: '127.0.0.1',
        port: 18443,
        san_ips: [],
        source_mode: modeState,
        source_database: modeState === 'runtime_source' ? '/tmp/src/travel.sqlite' : null,
      },
      source_mode: modeState,
      source_database: modeState === 'runtime_source' ? '/tmp/src/travel.sqlite' : null,
      source_db_status: modeState === 'runtime_source' ? 'enabled' : 'handoff',
      source_db_error: null,
      pre_enable_backup: null,
      trip_db: '/state/lan-sync/trip/travel.sqlite',
      trip_db_exists: true,
      trip: {
        title: '北京三日游',
        dataset_id: 'ds-iso',
        travel_id: 't-iso',
        branch_id: 'b-iso',
        branch_title: '主方案',
        head_revision_id: 'v1',
        expense_count: 0,
        paid_cents: 0,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
      },
      available_trips: [],
      devices: [],
      exchange_grants: [],
      exchange_grant_history: [],
      pending_requests: [],
      outbound_corrections: {
        summary: { total: 0, deliverable: 0, undeliverable_revoked: 0, undeliverable_ungranted: 0, unknown_origin: 0, confirmed: 0 },
        items: [],
      },
      runtime_source: {
        available: true,
        database: '/tmp/handoff/travel.sqlite',
        kind: rtKind,
        status: rtStatus,
        is_handoff: rtKind === 'handoff',
        can_enable: rtKind !== 'handoff',
        reason: rtKind === 'handoff' ? '当前旅行助手打开的是隔离测试旅行库（handoff），请直接使用隔离测试旅行同步入口。' : null,
        trips: [{ travel_id: 'trip-1', title: '虚构旅行', branches: [{ branch_id: 'br-1', title: '备选分支', is_primary: false, expense_count: 1 }] }],
        matches_active_sync_source: false,
      },
      source_preview: rtKind === 'handoff' ? null : previewObj,
    },
  });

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
    fetch: () => Promise.resolve(response(makeFixture())),
    AbortController,
    setInterval() {},
    setTimeout: () => Symbol(),
    clearTimeout() {},
  });
  vm.runInContext(source, context);
  await tick();
  await vm.runInContext('refresh()', context);

  // 1. kind=handoff in isolated mode: form & preview stay hidden; direct jump button visible!
  assert.equal(node('sync-runtime-source-form').hidden, true);
  assert.equal(node('sync-source-preview-box').hidden, true);
  assert.match(node('sync-runtime-source-hint').textContent, /隔离测试旅行库/);
  assert.equal(node('sync-source-fallback-actions').hidden, false);
  assert.equal(node('sync-goto-isolated-entry').hidden, false);
  assert.equal(node('sync-switch-isolated-alt').hidden, true);

  // 2. runtime_source + server.lock still held (stop unverified): switch disabled, stop enabled!
  modeState = 'runtime_source';
  lockHeld = true;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-switch-isolated-alt').hidden, false);
  assert.equal(node('sync-switch-isolated-alt').disabled, true);
  assert.equal(node('sync-stop').disabled, false);
  assert.equal(node('sync-start').disabled, true);
  assert.match(node('sync-state').textContent, /无法确认旧同步服务已完全停止/);

  // 3. Normal source preview while lock is held: enable submit remains disabled even when checked!
  rtKind = 'source';
  rtStatus = 'unenabled';
  await vm.runInContext('refresh()', context);
  node('sync-enable-confirm').checked = true;
  node('sync-enable-confirm').trigger('change');
  assert.equal(node('sync-enable-submit').disabled, true);
  assert.match(node('sync-prev-switch-warn').textContent, /无法确认旧同步服务已完全停止/);

  // 4. Once lock is released, both enable and switch re-enable cleanly.
  lockHeld = false;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-enable-submit').disabled, false);
  assert.equal(node('sync-switch-isolated').disabled, false);
});

test('v0.2.0-candidate.2 toggle reflects live server status, old-config default off, and source-switch reset', async () => {
  const nodes = new Map();
  const makeEl = (tag) => {
    const obj = {
      tagName: tag.toUpperCase(),
      value: '',
      checked: false,
      hidden: false,
      disabled: false,
      textContent: '',
      className: '',
      dataset: {},
      children: [],
      listeners: new Map(),
      appendChild(child) { this.children.push(child); return child; },
      addEventListener(name, fn) { this.listeners.set(name, fn); },
      trigger(name) { this.listeners.get(name)?.(); },
    };
    return obj;
  };
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };

  let running = false;
  let lockHeld = false;
  let sourceMode = 'isolated';
  let configured = false;
  let liveEnabled = false;
  let previewReset = false;
  const posts = [];

  const makeFixture = () => ({
    mode: 'windows-native',
    preferences: {},
    runtime: null,
    sync: {
      running,
      service_lock_held: lockHeld,
      service_stop_unverified: !running && lockHeld,
      windows_native: true,
      backend_python_ready: true,
      bind_candidates: ['127.0.0.1'],
      config: {
        bind_host: '127.0.0.1',
        port: 18443,
        san_ips: [],
        source_mode: sourceMode,
        source_database: sourceMode === 'runtime_source' ? '/tmp/src-a/travel.sqlite' : null,
        enable_expense_create_v020: configured,
      },
      source_mode: sourceMode,
      source_database: sourceMode === 'runtime_source' ? '/tmp/src-a/travel.sqlite' : null,
      source_db_status: sourceMode === 'runtime_source' ? 'enabled' : 'handoff',
      source_db_error: null,
      pre_enable_backup: null,
      trip_db: sourceMode === 'runtime_source' ? '/tmp/src-a/travel.sqlite' : '/state/lan-sync/trip/travel.sqlite',
      trip_db_exists: true,
      trip: {
        title: '虚构原库旅行',
        dataset_id: sourceMode === 'runtime_source' ? 'ds-src-a' : 'ds-iso',
        travel_id: 't-1',
        branch_id: 'b-1',
        branch_title: '备选分支',
        head_revision_id: 'v1',
        expense_count: 1,
        paid_cents: 1723,
        pending_outbound_count: 0,
        confirmed_outbound_count: 0,
      },
      source_dataset_id: sourceMode === 'runtime_source' ? 'ds-src-a' : null,
      expense_create_v020_supported: sourceMode === 'runtime_source',
      expense_create_v020_configured: configured,
      expense_create_v020_enabled: running && liveEnabled,
      expense_create_v020_version: '0.2.0-candidate.2',
      available_trips: [],
      devices: [],
      exchange_grants: [],
      exchange_grant_history: [],
      pending_requests: [],
      outbound_corrections: {
        summary: { total: 0, deliverable: 0, undeliverable_revoked: 0, undeliverable_ungranted: 0, unknown_origin: 0, confirmed: 0 },
        items: [],
      },
      runtime_source: {
        available: true,
        database: '/tmp/src-b/travel.sqlite',
        kind: 'source',
        status: 'unenabled',
        is_handoff: false,
        can_enable: true,
        reason: null,
        trips: [{ travel_id: 't-b', title: '第二原库旅行', branches: [{ branch_id: 'b-b', title: '主分支', is_primary: true, expense_count: 1 }] }],
        matches_active_sync_source: false,
      },
      source_preview: previewReset
        ? {
            confirmation: 'tok-reset-1',
            database: '/tmp/src-b/travel.sqlite',
            db_status: 'unenabled',
            travel_id: 't-b',
            travel_title: '第二原库旅行',
            branch_id: 'b-b',
            branch_title: '主分支',
            expense_count: 1,
            paid_cents: 4200,
            backup_mode: 'default_root',
            backup_location: '/tmp/src-b-backups',
            needs_restored_copy_confirm: false,
            will_switch_source: true,
            will_reset_v020_candidate: true,
            other_source_grant_count: 1,
          }
        : null,
    },
  });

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
    fetch: (path, options) => {
      if (options?.method === 'POST') {
        posts.push({ path, body: JSON.parse(options.body || '{}') });
        return Promise.resolve(response({ accepted: true }));
      }
      return Promise.resolve(response(makeFixture()));
    },
    AbortController,
    setInterval() {},
    setTimeout: () => Symbol(),
    clearTimeout() {},
  });
  vm.runInContext(source, context);
  await tick();
  await vm.runInContext('refresh()', context);

  // 1. Isolated mode: candidate cannot be enabled, status clarifies fixed 0.1.0.
  assert.equal(node('sync-v020-enable').hidden, false);
  assert.equal(node('sync-v020-enable').disabled, true);
  assert.equal(node('sync-v020-disable').hidden, true);
  assert.match(node('sync-v020-status').textContent, /隔离测试旅行固定使用 0\.1\.0/);

  // 2. Runtime source stopped & default OFF: enable button becomes clickable and posts enabled:true.
  sourceMode = 'runtime_source';
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-v020-enable').hidden, false);
  assert.equal(node('sync-v020-enable').disabled, false);
  assert.match(node('sync-v020-configured').textContent, /已关闭/);
  node('sync-v020-enable').trigger('click');
  await tick();
  await tick();
  assert.deepEqual(posts[0], { path: '/api/sync-v020-candidate', body: { enabled: true, source_dataset_id: 'ds-src-a' } });

  // 3. Running with live server reporting enabled=true: shows live status and locks toggle while running.
  configured = true;
  running = true;
  liveEnabled = true;
  await vm.runInContext('refresh()', context);
  assert.match(node('sync-v020-status').textContent, /运行中已生效（0\.2\.0-candidate\.2）/);
  assert.match(node('sync-v020-live').textContent, /服务实报：已生效（0\.2\.0-candidate\.2）/);
  assert.equal(node('sync-v020-enable').hidden, true);
  assert.equal(node('sync-v020-disable').hidden, false);
  assert.equal(node('sync-v020-disable').disabled, true);

  // 4. Previewing a switch to another source warns that v0.2.0 candidate toggle resets to OFF.
  previewReset = true;
  await vm.runInContext('refresh()', context);
  assert.match(node('sync-prev-switch-warn').textContent, /自动重置为关闭/);

  // 5. Running server live state differs from saved config: explicit mismatch warning shown.
  liveEnabled = false;
  await vm.runInContext('refresh()', context);
  assert.match(node('sync-v020-status').textContent, /与已保存配置不同/);
  assert.match(node('sync-v020-live').textContent, /服务实报：未生效/);

  // 6. Stop unverified (lock held): disable button stays locked.
  running = false;
  lockHeld = true;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-v020-disable').disabled, true);
  assert.match(node('sync-v020-live').textContent, /无法确认旧同步服务已完全停止/);

  // 7. Cleanly stopped while configured ON: disable button is clickable and posts enabled:false.
  lockHeld = false;
  await vm.runInContext('refresh()', context);
  assert.equal(node('sync-v020-disable').disabled, false);
  node('sync-v020-disable').trigger('click');
  await tick();
  await tick();
  assert.deepEqual(posts[1], { path: '/api/sync-v020-candidate', body: { enabled: false, source_dataset_id: 'ds-src-a' } });
});
