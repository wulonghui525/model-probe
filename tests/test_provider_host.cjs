'use strict';

// Verify actual desktop encryption routing and internal-method isolation without a real Key.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
let encryptionAvailable = true;
const encrypt = value => Buffer.from('encrypted:' + Buffer.from(value).toString('base64'));
const electron = {
  app: {setName() {}, setPath() {}, getPath: () => os.tmpdir(), requestSingleInstanceLock: () => false, quit() {}},
  protocol: {registerSchemesAsPrivileged() {}},
  safeStorage: {
    isAsyncEncryptionAvailable: async () => encryptionAvailable,
    encryptStringAsync: async value => encrypt(value),
    decryptStringAsync: async value => {
      const encoded = value.toString();
      if (!encoded.startsWith('encrypted:')) throw new Error('Synthetic damaged cipher');
      return {result: Buffer.from(encoded.slice(10), 'base64').toString(), shouldReEncrypt: false};
    }
  }
};
const context = vm.createContext({require: id => id === 'electron' ? electron : require(id), __dirname: path.resolve(__dirname, '..'), process: {env: {}}, Buffer, setTimeout, clearTimeout});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../main.cjs'), 'utf8'), context);
const calls = [];
let credentials = [];
context.stubCall = async (method, params) => {
  calls.push({method, params});
  return method === 'local_credentials' ? credentials : {id: 'local:offline'};
};
vm.runInContext('callBackend = stubCall', context);

(async () => {
  const fixture = {name: 'Mock', base_url: 'https://mock.invalid/v1', api: 'responses', model: 'mock-model', api_key: 'offline-host-secret', encrypted_key: 'renderer-forged', runtime_key: 'renderer-forged'};
  context.fixture = fixture;
  await vm.runInContext('saveLocalProvider(fixture)', context);
  const stored = calls.at(-1).params;
  assert.equal(calls.at(-1).method, 'save_provider');
  assert.equal(stored.runtime_key, fixture.api_key);
  assert.equal(stored.encrypted_key, encrypt(fixture.api_key).toString('base64'));
  assert.equal(stored.api_key, undefined);
  assert.equal(stored.runtime_key === fixture.runtime_key, false, 'renderer cannot inject internal credential fields');
  encryptionAvailable = false;
  const before = calls.length;
  await assert.rejects(vm.runInContext('saveLocalProvider(fixture)', context), /系统密钥保护不可用/);
  assert.equal(calls.length, before, 'failed encryption must never save plaintext');
  fixture.api_key = '';
  await vm.runInContext('saveLocalProvider(fixture)', context);
  assert.equal(Object.hasOwn(calls.at(-1).params, 'runtime_key'), false, 'blank edit must preserve existing credentials');
  encryptionAvailable = true;
  credentials = [{id: 'good', encrypted_key: encrypt('offline-unlock-key').toString('base64')}, {id: 'damaged', encrypted_key: Buffer.from('broken').toString('base64')}];
  await vm.runInContext('loadLocalCredentials()', context);
  assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))), {method: 'load_local_credentials', params: {keys: {good: 'offline-unlock-key'}, errors: {damaged: true}}});
  for (const internal of ['save_provider', 'local_credentials', 'load_local_credentials']) {
    assert.equal(vm.runInContext(`methods.has('${internal}')`, context), false, 'internal credential method exposed in renderer allowlist');
  }
  assert.throws(() => vm.runInContext('requireMainFrame({sender:{},senderFrame:{}})', context), /不能调用/);
  console.log('Provider host regression passed: encryption, blank edits, failed decryption and internal IPC isolation.');
})().catch(error => { console.error(error); process.exitCode = 1; });
