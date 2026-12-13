// pickfit's billing proxy: a box gets a ticket (pfk_<run>_<expiry>_<sig>, minted by pickfit/verify/llm_proxy.py),
// never the real key. This Worker checks the ticket, sends the request to one cheap model with a small max_tokens,
// and stops a ticket at TICKET_USD and every ticket at DAILY_CAP_USD for the rest of the UTC day.
// It forwards Anthropic's Messages API only (POST /v1/messages); a tool that wants OpenAI's API uses Ollama in the box.
// A forwarding proxy passes the caller's body through, so it calls the API with fetch, not an SDK.

export const MODEL = 'claude-haiku-5-5';
export const ANTHROPIC_URL = 'https://api.anthropic.com/v1/messages';
export const ANTHROPIC_VERSION = '2026-10-21';
export const MAX_TOKENS = 1024;
export const TICKET_USD = 0.2;
export const REQUESTS_PER_MINUTE = 20;
export const MAX_BODY_BYTES = 400_000; // about 100K tokens: the cheaper price band ends there
// Claude Haiku 5.5, US$ per million tokens, prompts up to 100K tokens; beyond, the higher band.
const PRICE = { input: 0.1, output: 0.5, longInput: 0.5, longOutput: 2.5, longFrom: 100_000 };

export interface D1Like {
  prepare(sql: string): { bind(...values: unknown[]): { first<T = Record<string, unknown>>(): Promise<T | null>; run(): Promise<unknown> } };
}
export interface Env {
  DB: D1Like;
  ANTHROPIC_API_KEY: string;
  TICKET_SECRET: string;
  DAILY_CAP_USD?: string;
}
interface Ctx { waitUntil(p: Promise<unknown>): void }
export interface Usage {
  input_tokens?: number; output_tokens?: number;
  cache_creation_input_tokens?: number; cache_read_input_tokens?: number;
}

const TICKET = /^pfk_([A-Za-z0-9-]{1,64})_([0-9]{10})_([0-9a-f]{32})$/;

async function hmacHex(secret: string, message: string): Promise<string> {
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(secret), { name: 'HMAC', hash: 'SHA-256' },
    false, ['sign']);
  const sig = new Uint8Array(await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(message)));
  return [...sig].map((b) => b.toString(16).padStart(2, '0')).join('');
}

/** The ticket's run when its signature holds and it has not expired; null otherwise. */
export async function checkTicket(secret: string, ticket: string, nowS: number): Promise<string | null> {
  const m = TICKET.exec(ticket);
  if (!m || !secret) return null;
  const [, run, expiry, sig] = m;
  if (Number(expiry) < nowS) return null;
  const want = (await hmacHex(secret, `${run}.${expiry}`)).slice(0, 32);
  let diff = 0; // constant time over the 32 characters
  for (let i = 0; i < 32; i++) diff |= want.charCodeAt(i) ^ sig.charCodeAt(i);
  return diff === 0 ? run : null;
}

/** The request as it goes out: our model, a small max_tokens, low effort, no sampling settings (the API version
 * refuses them), no server tools, MCP servers, containers or speed settings, which would cost more. */
export function shapeBody(body: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...body, model: MODEL };
  const asked = typeof body.max_tokens === 'number' && body.max_tokens > 0 ? body.max_tokens : MAX_TOKENS;
  out.max_tokens = Math.min(asked, MAX_TOKENS);
  for (const key of ['thinking', 'temperature', 'top_p', 'top_k', 'mcp_servers', 'container', 'speed',
    'service_tier', 'inference_geo', 'context_management', 'output_config', 'fallbacks']) delete out[key];
  out.output_config = { effort: 'low' };
  if (Array.isArray(body.tools)) {
    out.tools = body.tools.filter((t) => !t || typeof t !== 'object' || !('type' in t) || (t as { type: unknown }).type === 'custom');
    if ((out.tools as unknown[]).length === 0) { delete out.tools; delete out.tool_choice; }
  }
  return out;
}

export function costUsd(u: Usage): number {
  const input = (u.input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0);
  const long = input > PRICE.longFrom;
  const inRate = long ? PRICE.longInput : PRICE.input;
  const outRate = long ? PRICE.longOutput : PRICE.output;
  const billedIn = (u.input_tokens ?? 0) + 1.25 * (u.cache_creation_input_tokens ?? 0) + 0.1 * (u.cache_read_input_tokens ?? 0);
  return (billedIn * inRate + (u.output_tokens ?? 0) * outRate) / 1_000_000;
}

/** The usage a streamed answer reports: input in message_start, output in the last message_delta. */
export function usageFromSse(text: string): Usage {
  const usage: Usage = {};
  for (const line of text.split('\n')) {
    if (!line.startsWith('data:')) continue;
    try {
      const event = JSON.parse(line.slice(5));
      const u = event?.message?.usage ?? event?.usage;
      if (u) Object.assign(usage, Object.fromEntries(Object.entries(u).filter(([, v]) => typeof v === 'number')));
    } catch { /* not JSON: skip */ }
  }
  return usage;
}

const error = (status: number, message: string) =>
  new Response(JSON.stringify({ type: 'error', error: { type: 'pickfit_proxy', message } }),
    { status, headers: { 'content-type': 'application/json' } });

async function record(env: Env, ticket: string, day: string, usd: number): Promise<void> {
  await env.DB.prepare('INSERT INTO ticket_spend (ticket, usd, requests) VALUES (?, ?, 1) ON CONFLICT(ticket) DO UPDATE SET usd = usd + excluded.usd, requests = requests + 1')
    .bind(ticket, usd).run();
  await env.DB.prepare('INSERT INTO day_spend (day, usd) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd')
    .bind(day, usd).run();
}

export async function handle(request: Request, env: Env, ctx: Ctx, nowMs = Date.now(),
  upstream: typeof fetch = fetch): Promise<Response> {
  const url = new URL(request.url);
  if (request.method !== 'POST' || url.pathname !== '/v1/messages') return error(404, 'only POST /v1/messages');
  const ticket = request.headers.get('x-api-key') ?? request.headers.get('authorization')?.replace(/^Bearer\s+/i, '') ?? '';
  if (!(await checkTicket(env.TICKET_SECRET, ticket, Math.floor(nowMs / 1000)))) return error(401, 'not a valid pickfit ticket');

  const day = new Date(nowMs).toISOString().slice(0, 10);
  const cap = Number(env.DAILY_CAP_USD ?? '5');
  const spent = await env.DB.prepare('SELECT usd FROM ticket_spend WHERE ticket = ?').bind(ticket).first<{ usd: number }>();
  if ((spent?.usd ?? 0) >= TICKET_USD) return error(402, `this ticket has used its US$${TICKET_USD.toFixed(2)}`);
  const today = await env.DB.prepare('SELECT usd FROM day_spend WHERE day = ?').bind(day).first<{ usd: number }>();
  if ((today?.usd ?? 0) >= cap) return error(429, 'pickfit\'s model key has reached its daily cap');
  const minute = Math.floor(nowMs / 60_000);
  const rate = await env.DB.prepare('INSERT INTO ticket_minute (ticket, minute, n) VALUES (?, ?, 1) ON CONFLICT(ticket, minute) DO UPDATE SET n = n + 1 RETURNING n')
    .bind(ticket, minute).first<{ n: number }>();
  if ((rate?.n ?? 1) > REQUESTS_PER_MINUTE) return error(429, `at most ${REQUESTS_PER_MINUTE} requests a minute`);

  const raw = await request.text();
  if (raw.length > MAX_BODY_BYTES) return error(413, 'the request is too large for pickfit\'s model key');
  let body: Record<string, unknown>;
  try { body = JSON.parse(raw); } catch { return error(400, 'the body is not JSON'); }
  const shaped = shapeBody(body);
  const answer = await upstream(ANTHROPIC_URL, {
    method: 'POST',
    headers: { 'x-api-key': env.ANTHROPIC_API_KEY, 'anthropic-version': ANTHROPIC_VERSION, 'content-type': 'application/json' },
    body: JSON.stringify(shaped),
  });
  const headers = { 'content-type': answer.headers.get('content-type') ?? 'application/json' };
  if (shaped.stream === true && answer.body) {
    const [toCaller, toMeter] = answer.body.tee();
    ctx.waitUntil(new Response(toMeter).text().then((t) => record(env, ticket, day, costUsd(usageFromSse(t)))));
    return new Response(toCaller, { status: answer.status, headers });
  }
  const text = await answer.text();
  let usage: Usage = {};
  try { usage = JSON.parse(text)?.usage ?? {}; } catch { /* an error page: nothing billed */ }
  await record(env, ticket, day, costUsd(usage));
  return new Response(text, { status: answer.status, headers });
}

export default { fetch: (request: Request, env: Env, ctx: Ctx) => handle(request, env, ctx) };
