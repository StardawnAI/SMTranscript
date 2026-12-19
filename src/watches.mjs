// The creator watchlist: Instagram and TikTok accounts whose new posts the
// worker transcribes into a library folder by itself, every few hours. The
// work runs on the worker: watch_account sets a watch up (or changes it),
// watch_status lists them, shows one, lists one now or removes it.

import { memberOf } from './caller.mjs';
import { client, ensureWorker } from './social.mjs';

const NOBODY = 'Watched accounts are kept per AWG user, and this call names none.';
const workerApi = async (deps, notify) => deps.api || client(await ensureWorker({ notify }));
const q = (member) => (member ? `?member=${encodeURIComponent(member)}` : '');

export function watchTools(library) {
  return [
    {
      tool: {
        name: 'watch_account',
        description: `Watch an Instagram or TikTok account: from now on our server looks at it every every_hours hours (default 24, at least 1), and every new post (by its post id, so nothing twice) is transcribed and saved with its caption into the library folder. A transcription that fails is tried again on the next runs, up to 5 times; then the post is kept with its caption and the reason. The first run starts at once and goes back to since (default: 14 days).

Calling it again for the same account and folder changes the interval, nothing is listed twice. Progress and problems: watch_status.`,
        inputSchema: {
          type: 'object',
          properties: {
            url: { type: 'string', description: 'The account: https://www.instagram.com/name/ or https://www.tiktok.com/@name.' },
            folder: { type: 'string', description: 'The library folder for its texts, e.g. "Immobilien-Tipps" (see library_folders).' },
            every_hours: { type: 'number', minimum: 1, maximum: 720, description: 'How often the account is looked at. Default 24.' },
            since: { type: 'string', description: 'First run: posts from this date on, e.g. "2026-10-30". Default: the last 14 days.' },
            language: { type: 'string', description: 'Spoken language when known, e.g. "de".' },
          },
          required: ['url', 'folder'],
        },
        annotations: { title: 'Watch an account', readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: true },
      },
      async run(args, { notify = () => {}, caller = null } = {}, deps = {}) {
        const who = library.identity?.(caller);
        if (!who) throw new Error(NOBODY);
        const api = await workerApi(deps, notify);
        const body = { url: args.url, folder: args.folder, library: who, member: memberOf(caller) };
        for (const key of ['every_hours', 'since', 'language']) if (args[key] !== undefined) body[key] = args[key];
        return api.request('POST', '/v1/watches', body);
      },
    },
    {
      tool: {
        name: 'watch_status',
        description: 'The user\'s watched accounts (watch_account): without watch_id all of them, each with its folder, interval, next run, newest post and how many posts are saved, still working, waiting to be tried again or given up. With watch_id that one; run_now: true looks at it at once, remove: true stops watching it (what is in the library stays).',
        inputSchema: {
          type: 'object',
          properties: {
            watch_id: { type: 'string', description: 'wat_… from watch_account or the list. Omit for the list.' },
            run_now: { type: 'boolean', description: 'Look at this account now instead of at its next run.' },
            remove: { type: 'boolean', description: 'Stop watching this account.' },
          },
        },
        annotations: { title: 'Watched accounts', readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      },
      async run(args, { notify = () => {}, caller = null } = {}, deps = {}) {
        if (!library.identity?.(caller)) throw new Error(NOBODY);
        const member = memberOf(caller);
        const id = args.watch_id ? String(args.watch_id).trim() : '';
        if (!id && (args.run_now || args.remove)) throw new Error('watch_id is needed to run or remove a watch');
        if (id && !/^wat_[0-9a-f]{24}$/.test(id)) throw new Error('watch_id looks like wat_ and 24 hex digits');
        if (args.run_now && args.remove) throw new Error('run_now or remove, not both');
        const api = await workerApi(deps, notify);
        if (!id) return api.request('GET', `/v1/watches${q(member)}`);
        if (args.remove) return api.request('POST', `/v1/watches/${id}/remove${q(member)}`, {});
        if (args.run_now) return api.request('POST', `/v1/watches/${id}/run${q(member)}`, {});
        return api.request('GET', `/v1/watches/${id}${q(member)}`);
      },
    },
  ];
}
