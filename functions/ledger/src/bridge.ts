/**
 * Authenticated HTTP bridge from staymate-api (Python) to the HotelLedger actor.
 *
 * /v1/* requests are signed with STAYMATE_CC_LEDGER_HMAC_KEY, /admin/* with STAYMATE_CC_LEDGER_ADMIN_KEY:
 *   X-StayMate-Signature = hex HMAC-SHA256(key, `${ts}\n${METHOD}\n${path}\n${sha256hex(body)}`)
 * The bridge does auth, size limits and JSON parsing only; validation and state live in the actor.
 */
import { ctEqual, hmacHex, sha256Hex } from "./crypto.ts";
import { ENV_PREFIX } from "./core.ts";
import type { LedgerApi, Result } from "./types.ts";

export const MAX_BODY_BYTES = 16 * 1024;
export const MAX_SKEW_S = 300;

export interface BridgeConfig {
  hmacKey: string;
  adminKey: string;
  now(): number;
  log(record: Record<string, unknown>): void;
}

type Scope = "public" | "v1" | "admin";
interface Route {
  scope: Scope;
  call: (api: LedgerApi, body: unknown) => Promise<Result>;
}

const ROUTES: Record<string, Route> = {
  "GET /health": { scope: "public", call: async () => ({ status: "ok", service: "staymate-ledger" }) },
  "GET /v1/ping": { scope: "v1", call: (api) => api.ping() },
  "POST /v1/quote": { scope: "v1", call: (api, b) => api.quote(b) },
  "POST /v1/quote/preview": { scope: "v1", call: (api, b) => api.previewQuote(b) },
  "POST /v1/book": { scope: "v1", call: (api, b) => api.book(b) },
  "POST /v1/lookup": { scope: "v1", call: (api, b) => api.lookup(b) },
  "POST /v1/cancel": { scope: "v1", call: (api, b) => api.cancel(b) },
  "POST /v1/decline": { scope: "v1", call: (api, b) => api.decline(b) },
  "GET /v1/stats": { scope: "v1", call: (api) => api.stats() },
  "POST /admin/reset": { scope: "admin", call: (api, b) => api.reset(b) },
  "GET /admin/export": { scope: "admin", call: (api) => api.exportAll() },
};

export function bridgeConfigFromEnv(env: Record<string, string | undefined>): BridgeConfig {
  return {
    hmacKey: env[`${ENV_PREFIX}LEDGER_HMAC_KEY`] ?? "",
    adminKey: env[`${ENV_PREFIX}LEDGER_ADMIN_KEY`] ?? "",
    now: () => Date.now(),
    log: (r) => console.log(JSON.stringify(r)),
  };
}

export function signRequest(key: string, ts: number, method: string, path: string, body: Uint8Array | string): string {
  return hmacHex(key, `${ts}\n${method.toUpperCase()}\n${path}\n${sha256Hex(body)}`);
}

function json(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function authFailure(req: Request, key: string, path: string, body: Uint8Array, nowMs: number): string | null {
  const ts = req.headers.get("x-staymate-timestamp") ?? "";
  const sig = (req.headers.get("x-staymate-signature") ?? "").toLowerCase();
  if (!/^\d{1,12}$/.test(ts) || !/^[0-9a-f]{64}$/.test(sig)) return "missing_or_malformed";
  if (Math.abs(nowMs / 1000 - Number(ts)) > MAX_SKEW_S) return "stale";
  return ctEqual(signRequest(key, Number(ts), req.method, path, body), sig) ? null : "bad_signature";
}

export async function handleBridge(req: Request, api: LedgerApi, cfg: BridgeConfig): Promise<Response> {
  const started = cfg.now();
  const path = new URL(req.url).pathname;
  const routeName = `${req.method} ${path}`;
  const traceId = (req.headers.get("x-trace-id") ?? "").slice(0, 64);
  const finish = (http: number, body: Record<string, unknown>, extra: Record<string, unknown> = {}) => {
    cfg.log({
      ts: new Date(cfg.now()).toISOString(), level: http >= 500 ? "error" : http >= 400 ? "warn" : "info",
      svc: "staymate-ledger", event: "bridge_request", route: routeName, http,
      status: body.status, latency_ms: cfg.now() - started, trace_id: traceId, ...extra,
    });
    return json(http, body);
  };

  const route = ROUTES[routeName];
  if (!route) return finish(404, { status: "not_found" });

  const raw = new Uint8Array(await req.arrayBuffer());
  if (raw.byteLength > MAX_BODY_BYTES) return finish(413, { status: "payload_too_large" });

  if (route.scope !== "public") {
    const key = route.scope === "admin" ? cfg.adminKey : cfg.hmacKey;
    if (!cfg.hmacKey) return finish(503, { status: "misconfigured" });
    if (route.scope === "admin" && (!cfg.adminKey || cfg.adminKey === cfg.hmacKey)) {
      return finish(403, { status: "admin_disabled" });
    }
    const failure = authFailure(req, key, path, raw, cfg.now());
    if (failure) return finish(401, { status: "unauthorized" }, { auth_error: failure });
  }

  let body: unknown = undefined;
  if (req.method === "POST") {
    try {
      body = JSON.parse(new TextDecoder().decode(raw));
    } catch {
      return finish(400, { status: "bad_json" });
    }
    if (typeof body !== "object" || body === null || Array.isArray(body)) return finish(400, { status: "bad_json" });
  }

  try {
    const result = await route.call(api, body);
    return finish(200, result);
  } catch (e) {
    const name = e instanceof Error ? e.name : "Error";
    const message = e instanceof Error ? e.message.slice(0, 200) : "";
    return finish(500, { status: "error" }, { error_name: name, error_message: message });
  }
}
