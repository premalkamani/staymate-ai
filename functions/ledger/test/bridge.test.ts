import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { handleBridge, MAX_BODY_BYTES, signRequest } from "../src/bridge.ts";
import type { BridgeConfig } from "../src/bridge.ts";
import type { LedgerApi } from "../src/types.ts";
import { quoteReq, T0, world } from "./helpers.ts";

const HMAC = "bridge-key";
const ADMIN = "admin-key";

function setup(over: Partial<BridgeConfig> = {}) {
  const w = world();
  const logs: Record<string, unknown>[] = [];
  const cfg: BridgeConfig = { hmacKey: HMAC, adminKey: ADMIN, now: () => T0, log: (r) => logs.push(r), ...over };
  return { ...w, cfg, logs };
}

function signed(method: string, path: string, body: unknown, key = HMAC, ts = Math.floor(T0 / 1000)): Request {
  const text = body === undefined ? "" : JSON.stringify(body);
  return new Request(`http://ledger${path}`, {
    method,
    headers: {
      "x-staymate-timestamp": String(ts),
      "x-staymate-signature": signRequest(key, ts, method, path, text),
      "x-trace-id": "t-test",
    },
    body: method === "GET" ? undefined : text,
  });
}

async function call(api: LedgerApi, cfg: BridgeConfig, req: Request) {
  const res = await handleBridge(req, api, cfg);
  return { http: res.status, body: (await res.json()) as Record<string, unknown> };
}

describe("bridge", () => {
  it("serves /health without auth and without touching the actor", async () => {
    const { cfg, storage } = setup();
    let touched = false;
    const api = new Proxy({}, { get: () => () => { touched = true; } }) as unknown as LedgerApi;
    const r = await call(api, cfg, new Request("http://ledger/health"));
    assert.equal(r.http, 200);
    assert.equal(touched, false);
    assert.equal(storage.data.size, 0);
  });

  it("accepts a correctly signed request and logs the trace id", async () => {
    const { api, cfg, logs } = setup();
    const r = await call(api, cfg, signed("POST", "/v1/quote", quoteReq()));
    assert.equal(r.http, 200);
    assert.equal(r.body.status, "ok");
    assert.equal(logs.at(-1)!.trace_id, "t-test");
    assert.equal(logs.at(-1)!.route, "POST /v1/quote");
    assert.ok(!JSON.stringify(logs).includes("q_"), "logs must not contain quote ids");
  });

  it("rejects missing, wrong, stale and tampered signatures", async () => {
    const { api, cfg, storage } = setup();
    const cases: Request[] = [
      new Request("http://ledger/v1/quote", { method: "POST", body: JSON.stringify(quoteReq()) }),
      signed("POST", "/v1/quote", quoteReq(), "wrong-key"),
      signed("POST", "/v1/quote", quoteReq(), HMAC, Math.floor(T0 / 1000) - 301),
      signed("POST", "/v1/quote", quoteReq(), ADMIN),
    ];
    const tampered = signed("POST", "/v1/quote", quoteReq());
    cases.push(new Request(tampered.url, { method: "POST", headers: tampered.headers, body: JSON.stringify(quoteReq({ guests: 3 })) }));
    const pathSwap = signed("POST", "/v1/quote", quoteReq());
    cases.push(new Request("http://ledger/v1/book", { method: "POST", headers: pathSwap.headers, body: JSON.stringify(quoteReq()) }));
    for (const req of cases) assert.equal((await call(api, cfg, req)).http, 401);
    assert.equal(storage.data.size, 0);
  });

  it("separates admin and service keys", async () => {
    const { api, cfg } = setup();
    assert.equal((await call(api, cfg, signed("GET", "/admin/export", undefined, HMAC))).http, 401);
    assert.equal((await call(api, cfg, signed("GET", "/admin/export", undefined, ADMIN))).http, 200);
    assert.equal((await call(api, cfg, signed("GET", "/v1/stats", undefined, ADMIN))).http, 401);
    const same = setup({ adminKey: HMAC });
    assert.equal((await call(same.api, same.cfg, signed("GET", "/admin/export", undefined, HMAC))).http, 403);
    const none = setup({ adminKey: "" });
    assert.equal((await call(none.api, none.cfg, signed("POST", "/admin/reset", { confirm: "RESET" }, ""))).http, 403);
  });

  it("fails closed without a service key", async () => {
    const { api, cfg } = setup({ hmacKey: "" });
    assert.equal((await call(api, cfg, signed("GET", "/v1/ping", undefined, ""))).http, 503);
  });

  it("handles unknown routes, oversized and malformed bodies", async () => {
    const { api, cfg } = setup();
    assert.equal((await call(api, cfg, signed("GET", "/v1/quote", undefined))).http, 404);
    assert.equal((await call(api, cfg, signed("DELETE", "/v1/book", undefined))).http, 404);
    const big = { pad: "x".repeat(MAX_BODY_BYTES) };
    assert.equal((await call(api, cfg, signed("POST", "/v1/quote", big))).http, 413);
    const ts = Math.floor(T0 / 1000);
    for (const text of ["not json", "[1,2]", "null"]) {
      const req = new Request("http://ledger/v1/quote", {
        method: "POST", body: text,
        headers: { "x-staymate-timestamp": String(ts), "x-staymate-signature": signRequest(HMAC, ts, "POST", "/v1/quote", text) },
      });
      assert.equal((await call(api, cfg, req)).http, 400);
    }
  });

  it("returns 500 without leaking internals when the actor throws", async () => {
    const { cfg, logs } = setup();
    const api = { ping: async () => { throw new Error("boom secret-detail"); } } as unknown as LedgerApi;
    const r = await call(api, cfg, signed("GET", "/v1/ping", undefined));
    assert.equal(r.http, 500);
    assert.deepEqual(r.body, { status: "error" });
    assert.equal(logs.at(-1)!.level, "error");
  });
});
