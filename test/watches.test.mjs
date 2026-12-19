// watch_account and watch_status: what they send to the worker, for whom.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { watchTools } from '../src/watches.mjs';
import { libraryFromEnv } from '../src/library.mjs';
import { tools } from '../src/mcp-server.mjs';

const env = { SMTRANSCRIPT_WORKER_URL: 'https://worker.example', SMTRANSCRIPT_LIBRARY_URL: 'https://lib.example',
  SMTRANSCRIPT_LIBRARY_OPERATOR_TOKEN: 'op', SMTRANSCRIPT_LIBRARY_MEMBERS: '{"jim":"a1b2c3d4e5f60718"}' };
const library = libraryFromEnv(env, async () => { throw new Error('no library calls here'); });

function fakeApi() {
  const sent = [];
  return { sent, request: async (method, path, body) => { sent.push({ method, path, body }); return { ok: true, path }; } };
}

const [watch, status] = watchTools(library);

test('watch_account sends the account with the caller\'s library and member', async () => {
  const api = fakeApi();
  await watch.run({ url: 'https://www.instagram.com/immo.dommi/', folder: 'Immobilien-Tipps', every_hours: 12,
    since: '2026-10-30' }, { caller: { id: 'jim' } }, { api });
  assert.deepEqual(api.sent, [{ method: 'POST', path: '/v1/watches', body: {
    url: 'https://www.instagram.com/immo.dommi/', folder: 'Immobilien-Tipps', every_hours: 12, since: '2026-10-30',
    library: { id: 'a1b2c3d4e5f60718', name: 'AWG hub user jim' }, member: 'user:jim' } }]);
});

test('a call that names nobody is refused before the worker is asked', async () => {
  const api = fakeApi();
  await assert.rejects(watch.run({ url: 'x', folder: 'f' }, { caller: null }, { api }), /per AWG user/);
  await assert.rejects(status.run({}, { caller: null }, { api }), /per AWG user/);
  assert.equal(api.sent.length, 0);
});

test('watch_status lists, shows, runs and removes for the caller only', async () => {
  const api = fakeApi();
  const who = { caller: { id: 'jim' } };
  const id = 'wat_' + 'a'.repeat(24);
  await status.run({}, who, { api });
  await status.run({ watch_id: id }, who, { api });
  await status.run({ watch_id: id, run_now: true }, who, { api });
  await status.run({ watch_id: id, remove: true }, who, { api });
  assert.deepEqual(api.sent.map(s => `${s.method} ${s.path}`), [
    'GET /v1/watches?member=user%3Ajim', `GET /v1/watches/${id}?member=user%3Ajim`,
    `POST /v1/watches/${id}/run?member=user%3Ajim`, `POST /v1/watches/${id}/remove?member=user%3Ajim`]);
  await assert.rejects(status.run({ watch_id: 'col_1' }, who, { api }), /wat_/);
  await assert.rejects(status.run({ run_now: true }, who, { api }), /watch_id is needed/);
});

test('the tools are offered where imports are', () => {
  const names = tools(env).map(e => e.tool.name);
  assert.ok(names.includes('watch_account') && names.includes('watch_status'), names.join(','));
});
