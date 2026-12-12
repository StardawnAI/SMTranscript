// import_videos and import_status: what they send to the worker, for whom.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { importTools } from '../src/imports.mjs';
import { libraryFromEnv } from '../src/library.mjs';
import { tools } from '../src/mcp-server.mjs';

const env = { SMTRANSCRIPT_WORKER_URL: 'https://worker.example', SMTRANSCRIPT_LIBRARY_URL: 'https://lib.example',
  SMTRANSCRIPT_LIBRARY_OPERATOR_TOKEN: 'op', SMTRANSCRIPT_LIBRARY_MEMBERS: '{"jim":"a1b2c3d4e5f60718"}' };
const library = libraryFromEnv(env, async () => { throw new Error('no library calls here'); });

function fakeApi() {
  const sent = [];
  return { sent, request: async (method, path, body) => { sent.push({ method, path, body }); return { ok: true, path }; } };
}

const [start, status] = importTools(library);

test('import_videos sends the order with the caller\'s library and member', async () => {
  const api = fakeApi();
  await start.run({ sources: ['https://www.youtube.com/@kanal'], folder: 'n8n', frames_every_s: 2, confirmed: true },
    { caller: { id: 'jim' } }, { api });
  assert.equal(api.sent.length, 1);
  const { method, path, body } = api.sent[0];
  assert.equal(method, 'POST');
  assert.equal(path, '/v1/collections');
  assert.deepEqual(body.library, { id: 'a1b2c3d4e5f60718', name: 'AWG hub user jim' });
  assert.equal(body.member, 'user:jim');
  assert.equal(body.frames_every_s, 2);
  assert.equal(body.confirmed, undefined, 'a confirmation never comes with the order');
});

test('a call that names nobody is refused before the worker is asked', async () => {
  const api = fakeApi();
  await assert.rejects(start.run({ sources: ['x'], folder: 'f' }, { caller: null }, { api }), /per AWG user/);
  await assert.rejects(status.run({}, { caller: null }, { api }), /per AWG user/);
  assert.equal(api.sent.length, 0);
});

test('import_status lists, shows, confirms and cancels for the caller only', async () => {
  const api = fakeApi();
  const id = 'col_' + 'ab'.repeat(12);
  const ctx = { caller: { id: 'someone else' } };
  await status.run({}, ctx, { api });
  await status.run({ import_id: id }, ctx, { api });
  await status.run({ import_id: id, confirm: true, max_eur: 5 }, ctx, { api });
  await status.run({ import_id: id, cancel: true }, ctx, { api });
  assert.deepEqual(api.sent.map((s) => `${s.method} ${s.path.split('?')[0]}`), [
    'GET /v1/collections', `GET /v1/collections/${id}`, `POST /v1/collections/${id}/confirm`, `POST /v1/collections/${id}/cancel`]);
  for (const s of api.sent) assert.match(s.path, /\?member=user%3A[0-9a-f]{32}$/);
  assert.deepEqual(api.sent[2].body, { max_eur: 5 });
  await assert.rejects(status.run({ import_id: '../../admin' }, ctx, { api }), /col_/);
  await assert.rejects(status.run({ confirm: true }, ctx, { api }), /import_id is needed/);
  await assert.rejects(status.run({ import_id: id, confirm: true, cancel: true }, ctx, { api }), /not both/);
});

test('the import tools are offered only with a worker and a library per caller', () => {
  const names = (e) => tools(e).map((t) => t.tool.name);
  assert.ok(names(env).includes('import_videos'));
  assert.ok(names(env).includes('import_status'));
  assert.ok(!names({ ...env, SMTRANSCRIPT_WORKER_URL: '' }).includes('import_videos'));
  const ownKey = { SMTRANSCRIPT_WORKER_URL: 'https://w', SMTRANSCRIPT_LIBRARY_URL: 'https://l', SMTRANSCRIPT_LIBRARY_KEY: 'sml_x' };
  assert.ok(!names(ownKey).includes('import_videos'));
});
