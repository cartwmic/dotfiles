import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const profile = process.argv[process.argv.indexOf('--profile') + 1];
assert.ok(['personal', 'axon-work-computer'].includes(profile), 'explicit supported profile required');
const piRoot = process.env.PI_ROOT ?? '/Users/user/.local/share/mise/installs/node/24.18.1/lib/node_modules/@earendil-works/pi-coding-agent';
const load = p => import(pathToFileURL(join(piRoot, p)).href);
const sandbox = mkdtempSync(join(tmpdir(), 'gate-proof-'));
const oldHome = process.env.HOME;
const oldKey = process.env.OPENROUTER_API_KEY;
const oldFetch = globalThis.fetch;
const traffic = [];
const unexpected = [];
try {
  process.env.HOME = sandbox;
  delete process.env.OPENROUTER_API_KEY;
  const { ModelRuntime } = await load('dist/core/model-runtime.js');
  const { ModelRegistry } = await load('dist/core/model-registry.js');
  const { getBuiltinClassifierModels } = await load('node_modules/@earendil-works/pi-ai/dist/providers/all.js');
  const nativeId = getBuiltinClassifierModels('openrouter')[0]?.id;
  assert.ok(nativeId, 'real builtin native classifier must exist');
  const chatId = 'z-ai/glm-5.3-flash';
  globalThis.fetch = async (input, init = {}) => {
    const url = String(input instanceof Request ? input.url : input);
    const body = init.body ? JSON.parse(init.body) : undefined;
    traffic.push({ url, body, headers: Object.fromEntries(new Headers(init.headers)) });
    if (/^https:\/\/openrouter\.ai\/api\/v1\/models(\?|$)/.test(url)) return Response.json({ data: [chatId, nativeId].map(id => ({ id, name: id, context_length: 8192, architecture: { input_modalities: ['text'] }, pricing: { prompt: '0.000001', completion: '0.000002' }, top_provider: { max_completion_tokens: 512 } })) });
    if (['https://openrouter.ai/api/v1/systemone', 'https://openrouter.ai/api/v1/chat/completions'].includes(url) && new Headers(init.headers).get('authorization') !== 'Bearer fixture-only') return Response.json({ error: { message: 'Invalid API key', code: 401 } }, { status: 401 });
    if (url === 'https://openrouter.ai/api/v1/systemone') return Response.json({ answers: { ready: { type: 'noul', noul: 0.95 } }, usage: { input_tokens: 2, output_tokens: 1 } });
    if (url === 'https://openrouter.ai/api/v1/chat/completions') {
      const chunk = { id: 'scripted', object: 'chat.completion.chunk', created: 1, model: chatId, choices: [{ index: 0, delta: { role: 'assistant', content: 'completed scripted chat' }, finish_reason: null }] };
      const done = { ...chunk, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] };
      return new Response(`data: ${JSON.stringify(chunk)}\n\ndata: ${JSON.stringify(done)}\n\ndata: [DONE]\n\n`, { headers: { 'content-type': 'text/event-stream' } });
    }
    unexpected.push(url);
    throw new Error(`Unexpected network denied: ${url}`);
  };
  mkdirSync(join(sandbox, '.pi/agent'), { recursive: true });
  const authPath = join(sandbox, '.pi/agent/auth.json');
  writeFileSync(authPath, JSON.stringify({}));
  const runtime = await ModelRuntime.create({ authPath, modelsPath: null, modelsStorePath: join(sandbox, 'models-cache.json'), refreshOnCreate: false });
  const registry = new ModelRegistry(runtime);
  await runtime.setRuntimeApiKey('openrouter', 'fixture-only', { allowNetwork: false });
  const native = registry.getModelOfType('classifier', 'openrouter', nativeId);
  assert.equal(native?.type, 'classifier');
  assert.ok((await registry.getAvailableOfType('classifier', 'openrouter')).some(m => m.id === nativeId));
  const result = await registry.classify(native, { state: { ready: true }, questions: { ready: { type: 'bool', instructions: 'Is the explicit ready flag true?', criteria: { true: 'ready is true', false: 'ready is false' } } } }, { maxRetries: 0 });
  assert.equal(result.stopReason, 'stop', JSON.stringify(result));
  assert.equal(result.answers.ready.probability, 0.95);
  const chat = registry.find('openrouter', chatId);
  const completed = await registry.streamSimple(chat, { messages: [{ role: 'user', content: 'fixture chat', timestamp: 1 }] }, { maxRetries: 0 }).result();
  assert.equal(completed.stopReason, 'stop', JSON.stringify(completed));
  assert.equal(completed.content[0].text, 'completed scripted chat');
  for (const request of traffic.filter(t => /\/(systemone|chat\/completions)$/.test(t.url))) assert.equal(request.headers.authorization, 'Bearer fixture-only');
  assert.equal(Object.hasOwn(native, 'apiKey'), false);
  assert.deepEqual(unexpected, []);
  assert.equal(traffic.filter(t => t.url.endsWith('/systemone')).length, 1);
  console.log(JSON.stringify({ profile, nativeId, nativeCalls: 1, completedChat: completed.content[0].text, traffic: traffic.map(t => ({ url: t.url, authorization: t.headers.authorization ?? null })), unexpected }));
} finally {
  globalThis.fetch = oldFetch;
  if (oldHome === undefined) delete process.env.HOME; else process.env.HOME = oldHome;
  if (oldKey === undefined) delete process.env.OPENROUTER_API_KEY; else process.env.OPENROUTER_API_KEY = oldKey;
  rmSync(sandbox, { recursive: true, force: true });
}
