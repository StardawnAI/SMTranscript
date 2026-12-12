// Whole YouTube channels and playlists into a library folder. The work runs on
// the worker (it outlives any chat request): import_videos starts it and
// answers at once, import_status shows how far it is, confirms a costly one or
// stops it. The worker writes every finished video into the caller's library
// itself, so the texts arrive whether or not the chat is still open.

import { memberOf } from './caller.mjs';
import { client, ensureWorker } from './social.mjs';

const NOBODY = 'Imports are kept per AWG user, and this call names none.';

// Estimated from Google's published prices (ai.google.dev pricing, read 2026-12-12)
// and token counts (media-resolution page), with an answer of 1,500 to 3,000 tokens.
const ESTIMATE = 'Pictures are described by Gemini (gemini-3.5-flash-lite) from the public YouTube video itself; '
  + 'nothing is downloaded. Estimated cost per 10-minute video: one picture every 10 s about EUR 0.01, every 5 s '
  + 'about 0.011, every second about 0.025 (about 0.06 with detail "high"). Without pictures an import costs nothing.';

const workerApi = async (deps, notify) => deps.api || client(await ensureWorker({ notify }));
const q = (member) => (member ? `?member=${encodeURIComponent(member)}` : '');

export function importTools(library) {
  return [
    {
      tool: {
        name: 'import_videos',
        description: `Import whole YouTube channels or playlists into a library folder: every video's transcript and description, and on request what the pictures show and the text of the public pages linked in the descriptions (Google Docs, guides). Runs in the background on our server and answers at once with an import_id; the texts arrive in the folder one by one (library_list, library_search). Check progress with import_status.

Ask the user, when they did not say:
- the folder (an existing one from library_folders, or a new name);
- whether the screen matters. Talk, interviews, podcasts: no pictures (frames_every_s 0, the default). Talk with slides: one picture every 10 s. A tutorial that clicks through software: every 1-2 s, with detail "high" when small text on screen must be read.

${ESTIMATE} An import whose pictures may cost more than max_eur (default EUR 2) waits in status "needs_confirmation": tell the user the estimate, and confirm with import_status only after they agree.`,
        inputSchema: {
          type: 'object',
          properties: {
            sources: { type: 'array', items: { type: 'string' }, minItems: 1, maxItems: 10, description: 'Channel or playlist links: https://www.youtube.com/@name, /channel/UC…, /@name/shorts, or a link with list=.' },
            folder: { type: 'string', description: 'The library folder for every text of this import, e.g. "n8n Tutorials".' },
            instructions: { type: 'string', description: 'What the user wants noted from the pictures, in their words, e.g. "every click and every setting". Given to the model that looks at the pictures.' },
            frames_every_s: { type: 'integer', minimum: 0, maximum: 120, description: 'One picture every N seconds is looked at. 0 (default): no pictures, transcripts only.' },
            detail: { type: 'string', enum: ['low', 'high'], description: '"high" reads small text on screen (code, menus) and costs four times as much per picture. Default "low".' },
            links: { type: 'boolean', description: 'Read the public pages linked in the descriptions into the folder, each once. Default true. Pages behind a login are listed as skipped.' },
            max_videos: { type: 'integer', minimum: 1, maximum: 1000, description: 'Newest videos first, this many at most over all sources. Default 50.' },
            include_shorts: { type: 'boolean', description: "Also the channel's Shorts. Default false." },
            language: { type: 'string', description: 'Preferred caption language, e.g. "de". Default: the video\'s own language.' },
            max_eur: { type: 'number', minimum: 0, maximum: 100, description: 'Start without asking when the pictures may cost at most this much. Default 2.' },
          },
          required: ['sources', 'folder'],
        },
        annotations: { title: 'Import YouTube channels', readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: true },
      },
      async run(args, { notify = () => {}, caller = null } = {}, deps = {}) {
        const who = library.identity?.(caller);
        if (!who) throw new Error(NOBODY);
        const { confirmed, ...rest } = args;
        const api = await workerApi(deps, notify);
        return api.request('POST', '/v1/collections', { ...rest, library: who, member: memberOf(caller) });
      },
    },
    {
      tool: {
        name: 'import_status',
        description: `How far the user's YouTube imports (import_videos) are: without import_id the latest ones and today's budget for picture descriptions; with import_id that one, its recent problems and the cost so far. confirm: true starts an import waiting in "needs_confirmation" - only after the user agreed to its estimate - and goes on with one "paused" because the model provider refused the account, once that is fixed. cancel: true stops an import; what is in the library stays.`,
        inputSchema: {
          type: 'object',
          properties: {
            import_id: { type: 'string', description: 'col_… from import_videos. Omit for the list.' },
            confirm: { type: 'boolean', description: 'Start an import waiting in "needs_confirmation". Only after the user said yes to the estimate.' },
            max_eur: { type: 'number', minimum: 0, maximum: 100, description: 'With confirm: the new limit for this import.' },
            cancel: { type: 'boolean', description: 'Stop this import.' },
          },
        },
        annotations: { title: 'YouTube imports: progress', readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      },
      async run(args, { notify = () => {}, caller = null } = {}, deps = {}) {
        if (!library.identity?.(caller)) throw new Error(NOBODY);
        const member = memberOf(caller);
        const id = args.import_id ? String(args.import_id).trim() : '';
        if (!id && (args.confirm || args.cancel)) throw new Error('import_id is needed to confirm or cancel an import');
        if (id && !/^col_[0-9a-f]{24}$/.test(id)) throw new Error('import_id looks like col_ and 24 hex digits');
        if (args.confirm && args.cancel) throw new Error('confirm or cancel, not both');
        const api = await workerApi(deps, notify);
        if (!id) return api.request('GET', `/v1/collections${q(member)}`);
        if (args.cancel) return api.request('POST', `/v1/collections/${id}/cancel${q(member)}`, {});
        if (args.confirm) {
          return api.request('POST', `/v1/collections/${id}/confirm${q(member)}`,
            args.max_eur !== undefined ? { max_eur: Number(args.max_eur) } : {});
        }
        return api.request('GET', `/v1/collections/${id}${q(member)}`);
      },
    },
  ];
}
