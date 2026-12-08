const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const manager = fs.readFileSync('app/static/js/vm_manager.js', 'utf8');
const plans = fs.readFileSync('app/static/js/server_vm_actions.js', 'utf8');

function functionSource(name, next) {
  return manager.slice(manager.indexOf(`function ${name}(`), manager.indexOf(next, manager.indexOf(`function ${name}(`)));
}

function pushDialog(owner, permissions, selectionType = 'file', options = {}) {
  const elements = new Map();
  for (const [id, value] of Object.entries({
    'lxc-push-destination': options.destination ?? '/opt/scenario', 'lxc-push-owner': owner,
    'lxc-push-permissions': permissions, 'lxc-push-error': '', 'lxc-push-confirm': '',
    'lxc-push-files': '', 'lxc-push-folder': '', 'lxc-push-folder-drop': '',
    'lxc-push-folder-count': '', 'lxc-push-flat-confirm-group': '', 'lxc-push-flat-confirm': '',
    'lxc-push-csv-mode': '', 'lxc-push-csv': '',
    'lxc-push-csv-group': '', 'lxc-push-upload-controls': '',
    'lxc-push-csv-source-location': options.sourceLocation || 'server',
  })) elements.set(id, { value, classList: { remove() {}, toggle(name, hidden) { this.hidden = hidden; } }, addEventListener(event, fn) { this[event] = fn; } });
  const document = { getElementById: id => elements.get(id), querySelector: () => ({ value: selectionType }), querySelectorAll: () => [] };
  if (options.preview) {
    class Element {
      constructor() { this.children = []; this.style = {}; this.ownerDocument = document; this.classList = { toggle(name, hidden) { this.hidden = hidden; } }; }
      addEventListener(event, fn) { this[event] = fn; }
      append(child) { this.children.push(child); }
      replaceChildren(fragment) { this.children = fragment?.children || []; }
    }
    document.createElement = () => new Element();
    document.createDocumentFragment = () => new Element();
    for (const id of ['lxc-push-csv-preview', 'lxc-push-csv-preview-summary', 'lxc-push-csv-preview-body', 'lxc-push-csv-preview-refresh']) elements.set(id, new Element());
  }
  elements.get('lxc-push-csv-mode').checked = options.csv !== undefined;
  if (options.csv !== undefined) elements.get('lxc-push-csv').files = [new Blob([options.csv])];
  const file = new Blob(['hello']);
  file.name = 'hello.txt';
  file.webkitRelativePath = selectionType === 'folder' ? 'bundle/nested/hello.txt' : '';
  elements.get(`lxc-push-${selectionType === 'folder' ? 'folder' : 'files'}`).files = options.files || [file];
  let saved, queued;
  const sandbox = {
    document,
    window: {
      ServerQueue: options.serverQueue,
      PersistentQueuePayloads: options.noStorage ? undefined : {
        async put(id, data) {
          if (options.storageError) throw options.storageError;
          saved = data;
        },
      },
    },
    serializeGuestTransferGroups: () => options.groups || [{ pid: 'p', targets: [{ index: 1, name: 'vm' }] }],
    guestTransferProject: () => options.project || {},
    _findVmDetailForTarget: (project, target) => ({ vmid: target.vmid || 101, node: 'node1' }),
    groupSelectedGuestEntriesByProject() {}, hideLxcSetupModal: async () => {},
    GUEST_TRANSFER_QUEUE_PERSIST_KEY: 'vm-manager-guest-transfer-v1',
    runQueued: async (label, fn, opts) => {
      queued = opts;
      return options.runQueued?.(label, fn, opts);
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync('app/static/js/guest_push_csv.js', 'utf8'), sandbox);
  vm.runInContext(functionSource('wireLxcTransferModals', "document.addEventListener('DOMContentLoaded', wireLxcTransferModals)"), sandbox);
  sandbox.wireLxcTransferModals();
  return {
    elements,
    async preview(file) {
      if (file !== undefined) elements.get('lxc-push-csv').files = file ? [file] : [];
      await elements.get('lxc-push-csv').change();
    },
    async submit() { await elements.get('lxc-push-confirm').click(); return { saved, queued, error: elements.get('lxc-push-error').textContent }; },
    async drop(entry) {
      elements.get('lxc-push-folder').files = [];
      await elements.get('lxc-push-folder-drop').drop({
        preventDefault() {}, dataTransfer: { items: [{ kind: 'file', webkitGetAsEntry: () => entry }] },
      });
    },
  };
}

test('push dialog persists advanced options for files and folders', async () => {
  for (const type of ['file', 'folder']) {
    const { saved, queued, error } = await pushDialog(' www-data ', ' 0755 ', type).submit();
    assert.equal(error, '');
    assert.equal(saved.ownerOnRemote, 'www-data');
    assert.equal(saved.filePermissions, '0755');
    assert.equal(queued.persist.data.ownerOnRemote, 'www-data');
    assert.equal(queued.persist.data.filePermissions, '0755');
    assert.equal(queued.persist.data.relativePaths[0], type === 'folder' ? 'bundle/nested/hello.txt' : 'hello.txt');
    assert.equal(queued.runtimePayload, saved);
  }
});

test('Safari folder drop scans every directory batch and preserves deeply nested paths', async () => {
  const fileEntry = (name) => ({
    name, isFile: true,
    file(resolve) { const file = new Blob([name]); file.name = name; resolve(file); },
  });
  const directoryEntry = (name, batches) => ({
    name, isDirectory: true,
    createReader() {
      let index = 0;
      return { readEntries(resolve) { resolve(batches[index++] || []); } };
    },
  });
  const deep = directoryEntry('deeper', [[fileEntry('deep.txt')]]);
  const nested = directoryEntry('nested', [[fileEntry('middle.txt')], [deep]]);
  const root = directoryEntry('bundle', [[fileEntry('top.txt')], [nested]]);
  const dialog = pushDialog('', '', 'folder');
  await dialog.drop(root);
  assert.match(dialog.elements.get('lxc-push-folder-count').textContent, /3 file\(s\) selected, 2 in subfolders/);
  const { queued, error } = await dialog.submit();
  assert.equal(error, '');
  assert.deepEqual(Array.from(queued.persist.data.relativePaths), [
    'bundle/top.txt', 'bundle/nested/middle.txt', 'bundle/nested/deeper/deep.txt',
  ]);
  assert.equal(queued.runtimePayload.files.length, 3);
});

test('folder picker cannot silently submit a shallow result', async () => {
  const file = new Blob(['top']);
  file.name = 'top.txt';
  file.webkitRelativePath = 'bundle/top.txt';
  const dialog = pushDialog('', '', 'folder', { files: [file] });
  dialog.elements.get('lxc-push-folder').change();
  assert.match(dialog.elements.get('lxc-push-folder-count').textContent, /0 in subfolders/);
  const { queued, error } = await dialog.submit();
  assert.equal(queued, undefined);
  assert.match(error, /drag it into the drop area/);
  dialog.elements.get('lxc-push-flat-confirm').checked = true;
  const confirmed = await dialog.submit();
  assert.ok(confirmed.queued);
});

test('folder scan failure does not queue a partial upload', async () => {
  const dialog = pushDialog('', '', 'folder');
  await dialog.drop({
    name: 'bundle', isDirectory: true,
    createReader() {
      return { readEntries(resolve, reject) { reject(new Error('subfolder unavailable')); } };
    },
  });
  assert.match(dialog.elements.get('lxc-push-folder-count').textContent, /subfolder unavailable/);
  const { queued, error } = await dialog.submit();
  assert.equal(queued, undefined);
  assert.match(error, /Select a folder/);
});

test('push dialog rejects invalid options before storing or queueing files', async () => {
  for (const [owner, permissions] of [['-R', '644'], ['root;id', '644'], ['root', '888'], ['root', 'u+rwx']]) {
    const result = await pushDialog(owner, permissions).submit();
    assert.ok(result.error);
    assert.equal(result.saved, undefined);
    assert.equal(result.queued, undefined);
  }
  const blank = await pushDialog('', '').submit();
  assert.ok(blank.queued);
});

test('server uploads bypass failing or unavailable browser storage and send bytes with advanced options', async () => {
  for (const type of ['file', 'folder']) {
    for (const noStorage of [false, true]) {
      let submission;
      const window = {
        location: { href: 'http://localhost/static/vm_manager.html', origin: 'http://localhost' },
        async fetch(url, options) {
          if (url === '/api/queue' && options?.method === 'POST') {
            submission = options.body;
            return new Response(JSON.stringify({ id: 1, status: 'queued' }));
          }
          return new Response(JSON.stringify({ items: [] }));
        },
      };
      const sandbox = {
        window, FormData, Headers, Blob, URL, CustomEvent: class {},
        document: { dispatchEvent() {} }, setInterval() {},
        guestTransferAuthPayload: async () => ({}),
      };
      vm.createContext(sandbox);
      vm.runInContext(fs.readFileSync('app/static/js/server_queue.js', 'utf8'), sandbox);
      sandbox.ServerQueue = window.ServerQueue;
      vm.runInContext(plans, sandbox);
      window.submitServerGuestTransfer = sandbox.submitServerGuestTransfer;
      sandbox.finishServerVmAction = async () => ({ status: 'completed' });
      const result = await pushDialog('www-data', '0755', type, {
        serverQueue: window.ServerQueue,
        runQueued: window.ServerQueue.run,
        storageError: new Error('Failed to write blobs (InvalidBlob)'),
        noStorage,
      }).submit();
      assert.equal(result.error, '');
      assert.equal(result.saved, undefined);
      assert.equal(result.queued.persist.data.payloadId, null);
      const plan = JSON.parse(submission.get('plan'));
      assert.equal(plan.steps.length, 1);
      const step = plan.steps[0];
      const body = JSON.parse(step.form.find(([key]) => key === 'payload')[1]);
      assert.equal(body.ownerOnRemote, 'www-data');
      assert.equal(body.filePermissions, '0755');
      assert.equal(body.destination, '/opt/scenario');
      assert.equal(body.relativePaths[0], type === 'folder' ? 'bundle/nested/hello.txt' : 'hello.txt');
      const uploaded = submission.get(step.files[0][1]);
      assert.equal(uploaded.name, 'hello.txt');
      assert.equal(await uploaded.text(), 'hello');
    }
  }
});

test('legacy browser queue still requires durable storage before enqueueing', async () => {
  for (const options of [
    { noStorage: true },
    { storageError: new Error('Failed to write blobs (InvalidBlob)') },
  ]) {
    const result = await pushDialog('www-data', '0755', 'file', options).submit();
    assert.ok(result.error);
    assert.equal(result.queued, undefined);
  }
});

test('server and browser queue paths preserve advanced options when restored', async () => {
  for (const queue of ['server', 'browser']) {
    for (const source of ['payload', 'descriptor', 'old']) {
      const options = source === 'old' ? {} : { ownerOnRemote: '1000', filePermissions: '000' };
      const payload = { destination: '/opt/scenario', files: [{ blob: new Blob(['hello']), name: 'hello.txt' }], ...(source === 'payload' ? options : {}) };
      const descriptor = { kind: 'push', payloadId: 'saved', groups: [{ pid: 'p', targets: [] }], relativePaths: ['hello.txt'], selectionType: 'file', ...(source === 'descriptor' ? options : {}) };
      let sent;
      const storage = { get: async () => payload, remove: async () => {} };
      const sandbox = {
        FormData, encodeURIComponent, PersistentQueuePayloads: storage, window: { PersistentQueuePayloads: storage },
        guestTransferAuthPayload: async () => ({}), ensureGuestTransferProjects: async () => {},
        deserializeGuestTransferGroups: groups => groups, runGuestTransfer: async (label, fn) => fn('p', [], {}),
        fetch: async (url, opts) => { sent = JSON.parse(opts.body.get('payload')); return { ok: true, text: async () => '{}' }; },
        ServerQueue: {
          requestStep: (url, opts) => { sent = JSON.parse(opts.body.get('payload')); return {}; },
          submit: async () => ({}),
        },
      };
      vm.createContext(sandbox);
      if (queue === 'server') {
        vm.runInContext(plans, sandbox);
        sandbox.finishServerVmAction = async () => {};
        await sandbox.submitServerGuestTransfer('Push', descriptor, {});
      } else {
        const start = manager.indexOf('async function executePersistedGuestTransfer(');
        vm.runInContext(manager.slice(start, manager.indexOf("if (typeof window.registerRemoteActionHandler", start)), sandbox);
        await sandbox.executePersistedGuestTransfer(descriptor);
      }
      assert.equal(sent.ownerOnRemote, options.ownerOnRemote || '');
      assert.equal(sent.filePermissions, options.filePermissions || '');
      assert.equal(sent.destination, '/opt/scenario');
    }
  }
});


test('push displays submission errors and enables retry', async () => {
  const dialog = pushDialog('', '', 'file', {
    serverQueue: {}, runQueued: async () => { throw new Error('Upload rejected: too large'); },
  });
  const result = await dialog.submit();
  assert.equal(result.error, 'Upload rejected: too large');
  assert.equal(dialog.elements.get('lxc-push-confirm').disabled, false);
});

test('push immediately shows preparation and prevents duplicate submissions', async () => {
  let release, calls = 0;
  const dialog = pushDialog('', '', 'file', {
    serverQueue: {}, runQueued: async (label, fn, options) => {
      calls++;
      options.onUploadProgress({ loaded: 50, total: 100 });
      await new Promise(resolve => { release = resolve; });
    },
  });
  const pending = dialog.submit();
  const button = dialog.elements.get('lxc-push-confirm');
  assert.equal(button.disabled, true);
  assert.match(button.textContent, /50%/);
  await dialog.submit();
  assert.equal(calls, 1);
  release();
  await pending;
  assert.equal(button.disabled, false);
});

test('multi-project push sends file bytes once and references them in every step', async () => {
  let submitted;
  const sandbox = {
    FormData,
    guestTransferAuthPayload: async pid => ({ username: pid }),
    ServerQueue: {
      requestStep(url, options, files) {
        const step = { url, form: [], files: [] };
        for (const [key, value] of options.body) {
          if (typeof value === 'string') step.form.push([key, value]);
          else { const id = `file-${files.length}`; files.push([id, value]); step.files.push([key, id]); }
        }
        return step;
      },
      async submit(label, steps, options, files) { submitted = { steps, files }; return { id: 1 }; },
    },
  };
  vm.createContext(sandbox); vm.runInContext(plans, sandbox);
  sandbox.finishServerVmAction = async () => {};
  await sandbox.submitServerGuestTransfer('Push', {
    kind: 'push', groups: ['a', 'b', 'c'].map(pid => ({ pid, targets: [{ name: pid }] })),
    relativePaths: ['model.gguf'],
  }, { runtimePayload: { destination: '/models', files: [{ blob: new Blob(['GGUF']), name: 'model.gguf' }] } });
  assert.equal(submitted.files.length, 1);
  assert.equal(submitted.steps.length, 3);
  for (const [i, step] of submitted.steps.entries()) {
    assert.equal(step.files[0][1], 'file-0');
    assert.equal(JSON.parse(step.form[0][1]).username, ['a', 'b', 'c'][i]);
  }
});

test('CSV dialog queues host paths and guest destinations without browser files or storage', async () => {
  const result = await pushDialog('www-data', '0600', 'file', {
    csv: 'vmid,source,dest,notes\n101,/srv/hello.txt,/opt/renamed.txt,ignored', files: [], noStorage: true, destination: '',
  }).submit();
  assert.equal(result.error, '');
  assert.equal(result.queued.persist.data.source, 'host');
  assert.equal(result.queued.persist.data.sourceLocation, 'server');
  assert.equal(result.queued.persist.data.hostTransfers[0].vmid, 101);
  assert.equal(result.queued.persist.data.hostTransfers[0].sourcePath, '/srv/hello.txt');
  assert.equal(result.queued.persist.data.hostTransfers[0].destinationPath, '/opt/renamed.txt');
  assert.equal(result.queued.persist.data.ownerOnRemote, 'www-data');
  assert.equal(result.queued.persist.data.filePermissions, '0600');
  assert.equal(result.saved, undefined);
});

test('CSV directory mapping queues the resolved filename and the selected source host', async () => {
  for (const sourceLocation of ['server', 'proxmox']) {
    const dialog = pushDialog('', '', 'file', { csv: '101,/srv/feedback.zip,/memory-hw-graded/,alice', sourceLocation });
    const result = await dialog.submit();
    assert.equal(result.error, '');
    assert.equal(result.queued.persist.data.sourceLocation, sourceLocation);
    assert.equal(result.queued.persist.data.hostTransfers[0].destinationPath, '/memory-hw-graded/feedback.zip');
  }
});

test('CSV toggle swaps mapping and upload controls and restores ordinary upload mode', () => {
  const { elements } = pushDialog('', '', 'file', { csv: '101,/src,/dest' });
  assert.equal(elements.get('lxc-push-csv-group').classList.hidden, false);
  assert.equal(elements.get('lxc-push-upload-controls').classList.hidden, true);
  elements.get('lxc-push-csv-mode').checked = false;
  elements.get('lxc-push-csv-mode').change();
  assert.equal(elements.get('lxc-push-csv-group').classList.hidden, true);
  assert.equal(elements.get('lxc-push-upload-controls').classList.hidden, false);
});

test('selecting CSV previews current assigned username beside optional CSV username without queueing', async () => {
  const dialog = pushDialog('', '', 'file', {
    preview: true, csv: 'vmid,source,dest,username\n101,/src,/dest,bob',
    project: { name: 'Exam', credentials: [{ username: 'alice', password: 'secret-never-display' }] },
  });
  await dialog.preview();
  const body = dialog.elements.get('lxc-push-csv-preview-body');
  assert.equal(body.children.length, 1);
  assert.equal(body.children[0].children[2].textContent, 'alice');
  assert.equal(body.children[0].children[3].textContent, 'bob');
  assert.equal(body.children[0].children[4].textContent, '/src');
  assert.match(dialog.elements.get('lxc-push-csv-preview-summary').textContent, /1 username difference/);
  const result = await dialog.submit();
  assert.ok(result.queued, 'a comparison-only username difference does not block the push');
  assert.deepEqual(Object.keys(result.queued.persist.data.groups[0].targets[0]).sort(), ['index', 'name', 'type', 'vmid']);
  assert.equal(result.queued.persist.data.hostTransfers[0].username, undefined);
});

test('preview refresh uses current assignments and clearing the CSV removes stale rows', async () => {
  const project = { name: 'Exam', credentials: [{ username: 'alice' }] };
  const dialog = pushDialog('', '', 'file', { preview: true, csv: '101,/src,/dest,bob', project });
  await dialog.preview();
  project.credentials[0].username = 'bob';
  await dialog.elements.get('lxc-push-csv-preview-refresh').click();
  const body = dialog.elements.get('lxc-push-csv-preview-body');
  assert.equal(body.children[0].children[2].textContent, 'bob');
  assert.equal(body.children[0].children[6].textContent, 'Ready');
  await dialog.preview(null);
  assert.equal(body.children.length, 0);
  assert.equal(dialog.elements.get('lxc-push-csv-preview').classList.hidden, true);
});

test('preview resolves username by the matched guests instance index', async () => {
  const dialog = pushDialog('', '', 'file', {
    preview: true, csv: '202,/src,/dest,bob',
    groups: [{ pid: 'p', targets: [{ index: 2, name: 'guest-two', vmid: 202, type: 'qemu' }] }],
    project: { credentials: [{ username: 'alice' }, { username: 'bob' }], vm_user: 'root' },
  });
  await dialog.preview();
  const cells = dialog.elements.get('lxc-push-csv-preview-body').children[0].children;
  assert.equal(cells[1].textContent, '202');
  assert.equal(cells[2].textContent, 'bob');
  assert.equal(cells[3].textContent, 'bob');
  assert.equal(cells[6].textContent, 'Ready');
});

test('late CSV reads cannot replace the latest preview and parse errors clear previous rows', async () => {
  const dialog = pushDialog('', '', 'file', { preview: true, csv: '101,/initial,/dest' });
  let resolve;
  const slow = { text: () => new Promise(done => { resolve = done; }) };
  const pending = dialog.preview(slow);
  await dialog.preview(new Blob(['101,/latest,/dest']));
  resolve('101,/stale,/dest');
  await pending;
  const body = dialog.elements.get('lxc-push-csv-preview-body');
  assert.equal(body.children[0].children[4].textContent, '/latest');
  await dialog.preview(new Blob(['101,"unclosed']));
  assert.equal(body.children.length, 0);
  assert.match(dialog.elements.get('lxc-push-csv-preview-summary').textContent, /not closed/);
});

test('invalid CSV mappings show errors without saving or queueing and allow retry', async () => {
  for (const csv of ['101,/src', '999,/src,/dest', 'vmid,source,dest', '101,"unclosed']) {
    const dialog = pushDialog('', '', 'file', { csv });
    const result = await dialog.submit();
    assert.ok(result.error);
    assert.equal(result.saved, undefined);
    assert.equal(result.queued, undefined);
    assert.equal(dialog.elements.get('lxc-push-confirm').disabled, false);
  }
});

test('server and restored browser CSV queues send only each project mappings as JSON', async () => {
  const descriptor = {
    kind: 'push', source: 'host', sourceLocation: 'server', ownerOnRemote: '1000', filePermissions: '0755',
    groups: ['p', 'q'].map((pid, index) => ({ pid, targets: [{ name: pid, vmid: 101 + index }] })),
    hostTransfers: [
      { pid: 'p', vmid: 101, sourcePath: '/srv/a', destinationPath: '/opt/one' },
      { pid: 'q', vmid: 102, sourcePath: '/srv/b', destinationPath: '/etc/two' },
    ],
  };
  for (const queue of ['server', 'browser']) {
    const requests = [];
    const sandbox = {
      window: {}, guestTransferAuthPayload: async () => ({ password: 'ssh-password' }),
      ensureGuestTransferProjects: async () => {}, deserializeGuestTransferGroups: groups => groups,
      http: async (method, url, body) => { requests.push({ method, url, body }); return {}; },
      runGuestTransfer: async (label, fn) => {
        for (const group of descriptor.groups) await fn(group.pid, group.targets, { password: 'ssh-password' });
      },
      ServerQueue: { async submit(label, steps, options, files) { requests.push(...steps); assert.equal(files.length, 0); return {}; } },
    };
    vm.createContext(sandbox);
    if (queue === 'server') {
      vm.runInContext(plans, sandbox);
      sandbox.finishServerVmAction = async () => {};
      await sandbox.submitServerGuestTransfer('CSV Push', descriptor, {});
    } else {
      const start = manager.indexOf('async function executePersistedGuestTransfer(');
      vm.runInContext(manager.slice(start, manager.indexOf("if (typeof window.registerRemoteActionHandler", start)), sandbox);
      await sandbox.executePersistedGuestTransfer(descriptor);
    }
    assert.equal(requests.length, 2);
    for (const [index, request] of requests.entries()) {
      assert.equal(request.method, 'POST');
      assert.match(request.url, new RegExp(`/projects/${index ? 'q' : 'p'}/`));
      assert.equal(request.body.source, 'host');
      assert.equal(request.body.sourceLocation, 'server');
      assert.equal(request.body.targets.length, 1);
      assert.equal(request.body.transfers.length, 1);
      assert.equal(request.body.transfers[0].vmid, 101 + index);
      assert.equal(request.body.transfers[0].destinationPath, index ? '/etc/two' : '/opt/one');
      assert.equal(request.body.ownerOnRemote, '1000');
      assert.equal(request.body.filePermissions, '0755');
    }
  }
});
