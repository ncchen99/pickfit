import assert from 'node:assert/strict';
import { test } from 'node:test';
import { checkTicket, costUsd, handle, MAX_TOKENS, MODEL, shapeBody, usageFromSse, type D1Like, type Env } from '../src/index.ts';

// The same vector as tests/test_verify_llm_proxy.py: HMAC-SHA256("test-secret", "run-42-x-replay.1800003600").
const TICKET = 'pfk_run-42-x-replay_1800003600_14d82181ef8cb7f4041a7d27402a8fb7';
const NOW_S = 1_800_000_000;

test('a ticket minted in Python is accepted until it expires, and a changed one never', async () => {
  assert.equal(await checkTicket('test-secret', TICKET, NOW_S), 'run-42-x-replay');
  assert.equal(await checkTicket('test-secret', TICKET, 1_800_003_601), null);
  assert.equal(await checkTicket('other', TICKET, NOW_S), null);
  assert.equal(await checkTicket('test-secret', TICKET.replace('run-42', 'run-43'), NOW_S), null);
  assert.equal(await checkTicket('test-secret', 'sk-ant-real-key', NOW_S), null);
});

test('every request goes to the cheap model, small and without what costs more', () => {
  const out = shapeBody({
    model: 'claude-fable-5-2', max_tokens: 64000, temperature: 0.2, thinking: { type: 'adaptive' }, speed: 'fast',
    mcp_servers: [{}], tools: [{ type: 'web_search_20260318', name: 'web_search' }, { name: 'calc', input_schema: {} }],
    messages: [{ role: 'user', content: 'hi' }],
  });
  assert.equal(out.model, MODEL);
  assert.equal(out.max_tokens, MAX_TOKENS);
  for (const key of ['temperature', 'thinking', 'speed', 'mcp_servers']) assert.ok(!(key in out), key);
  assert.deepEqual(out.tools, [{ name: 'calc', input_schema: {} }]);
  assert.deepEqual(out.output_config, { effort: 'low' });
  assert.equal(shapeBody({ max_tokens: 50, messages: [] }).max_tokens, 50);
});

test('cost follows the price bands and a stream reports its usage', () => {
  assert.ok(Math.abs(costUsd({ input_tokens: 50_000, output_tokens: 0 }) - 0.005) < 1e-12);
  assert.ok(Math.abs(costUsd({ input_tokens: 200_000, output_tokens: 1000 }) - (0.1 + 0.0025)) < 1e-9);
  const sse = 'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":12,"output_tokens":1}}}\n\n' +
    'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":40}}\n\n';
  assert.deepEqual(usageFromSse(sse), { input_tokens: 12, output_tokens: 40 });
});

class FakeDB implements D1Like {
  tickets = new Map<string, number>(); days = new Map<string, number>(); minutes = new Map<string, number>();
  prepare(sql: string) {
    const db = this;
    return {
      bind(...v: unknown[]) {
        return {
          async first<T>(): Promise<T | null> {
            if (sql.startsWith('SELECT usd FROM ticket_spend')) return db.tickets.has(v[0] as string) ? { usd: db.tickets.get(v[0] as string) } as T : null;
            if (sql.startsWith('SELECT usd FROM day_spend')) return db.days.has(v[0] as string) ? { usd: db.days.get(v[0] as string) } as T : null;
            const key = `${v[0]}@${v[1]}`; db.minutes.set(key, (db.minutes.get(key) ?? 0) + 1);
            return { n: db.minutes.get(key) } as T;
          },
          async run() {
            if (sql.includes('ticket_spend')) db.tickets.set(v[0] as string, (db.tickets.get(v[0] as string) ?? 0) + (v[1] as number));
            if (sql.includes('day_spend')) db.days.set(v[0] as string, (db.days.get(v[0] as string) ?? 0) + (v[1] as number));
          },
        };
      },
    };
  }
}

function setup() {
  const db = new FakeDB();
  const env: Env = { DB: db, ANTHROPIC_API_KEY: 'sk-real', TICKET_SECRET: 'test-secret', DAILY_CAP_USD: '5' };
  const sent: { url: string; init: RequestInit }[] = [];
  const upstream = (async (url: string, init: RequestInit) => {
    sent.push({ url, init });
    return new Response(JSON.stringify({ content: [], usage: { input_tokens: 100, output_tokens: 200 } }),
      { headers: { 'content-type': 'application/json' } });
  }) as unknown as typeof fetch;
  const call = (key: string, body: unknown = { max_tokens: 9999, messages: [] }, path = '/v1/messages') =>
    handle(new Request(`https://p.example${path}`, { method: 'POST', headers: { 'x-api-key': key }, body: JSON.stringify(body) }),
      env, { waitUntil() {} }, NOW_S * 1000, upstream);
  return { db, env, sent, call };
}

test('the real key is used upstream only, and spend is recorded per ticket and per day', async () => {
  const { db, sent, call } = setup();
  const res = await call(TICKET);
  assert.equal(res.status, 200);
  assert.equal(sent.length, 1);
  assert.equal((sent[0].init.headers as Record<string, string>)['x-api-key'], 'sk-real');
  assert.equal(JSON.parse(sent[0].init.body as string).max_tokens, MAX_TOKENS);
  assert.ok(Math.abs(db.tickets.get(TICKET)! - (100 * 0.1 + 200 * 0.5) / 1e6) < 1e-12);
  assert.equal((await call('sk-ant-anything')).status, 401);
  assert.equal((await call(TICKET, {}, '/v1/chat/completions')).status, 404);
});

test('a ticket stops at its allowance, everyone stops at the daily cap, and a burst is slowed', async () => {
  const { db, call } = setup();
  db.tickets.set(TICKET, 0.2);
  assert.equal((await call(TICKET)).status, 402);
  db.tickets.clear(); db.days.set('2027-01-15', 5);
  assert.equal((await call(TICKET)).status, 429);
  db.days.clear();
  const statuses = [];
  for (let i = 0; i < 21; i++) statuses.push((await call(TICKET)).status);
  assert.equal(statuses.filter((s) => s === 200).length, 20);
  assert.equal(statuses.at(-1), 429);
});
