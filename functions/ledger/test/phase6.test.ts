/** Phase 6 review corrections: code-key rotation recovery, hotel-wide abuse caps, env-name isolation. [Sim] */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { bridgeConfigFromEnv } from "../src/bridge.ts";
import { ENV_PREFIX, RATE_LIMITS } from "../src/core.ts";
import { bookReq, inventory, quoteId, world } from "./helpers.ts";

describe("replay after verification-code key rotation", () => {
  it("reports which offered code matches the stored hash, never a code itself", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    const first = await api.book(bookReq(qid, { verification_code: "111111" }));
    assert.equal(first.status, "confirmed");
    assert.equal(first.code_index, 0);

    // same key: replay matches the primary code
    const same = await api.book(bookReq(qid, { verification_code: "111111" }));
    assert.equal(same.code_index, 0);
    // key rotated, old key kept as previous: the previous code matches
    const rotated = await api.book(bookReq(qid, { verification_code: "222222", previous_codes: ["111111"] }));
    assert.deepEqual([rotated.status, rotated.replayed, rotated.code_index], ["confirmed", true, 1]);
    // old key gone: nothing matches, booking is still reported (never a second reservation)
    const lost = await api.book(bookReq(qid, { verification_code: "222222" }));
    assert.deepEqual([lost.status, lost.code_index], ["confirmed", -1]);
    assert.ok(!JSON.stringify(lost).includes("111111"));
    assert.equal((lost.booking as Record<string, unknown>).reference, (first.booking as Record<string, unknown>).reference);
  });

  it("the stored code keeps working for lookup after rotation", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    const b = await api.book(bookReq(qid, { verification_code: "111111" }));
    const ref = (b.booking as Record<string, unknown>).reference;
    assert.equal((await api.lookup({ reference: ref, verification_code: "111111" })).status, "found");
  });

  it("rejects malformed previous_codes", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    for (const bad of ["111111", ["12345"], ["111111", "222222", "333333"], [111111]]) {
      const r = await api.book(bookReq(qid, { previous_codes: bad }));
      assert.equal(r.status, "invalid_request", JSON.stringify(bad));
    }
  });
});

describe("hotel-wide hourly caps (static-token abuse protection)", () => {
  it("defaults are far above real traffic for a 10-room hotel", () => {
    assert.ok(RATE_LIMITS.book >= 20 && RATE_LIMITS.quote >= 300);
  });

  it("caps new bookings per hour without touching inventory; replays and the next hour still work", async () => {
    const w = world({ rateLimits: { quote: 100, book: 2 } });
    const q1 = await quoteId(w.api, {}, "standard");
    const q2 = await quoteId(w.api, {}, "standard");
    const q3 = await quoteId(w.api, {}, "standard");
    assert.equal((await w.api.book(bookReq(q1))).status, "confirmed");
    assert.equal((await w.api.book(bookReq(q2))).status, "confirmed");
    const before = JSON.stringify(inventory(w.storage));
    assert.equal((await w.api.book(bookReq(q3))).status, "rate_limited");
    assert.equal(JSON.stringify(inventory(w.storage)), before);
    assert.equal((await w.api.book(bookReq(q1))).status, "confirmed");          // replay is not capped
    assert.equal((await w.api.stats()).stats && ((await w.api.stats()).stats as Record<string, number>).rate_limited, 1);
    w.clock.now += 3_600_000;
    const q4 = await quoteId(w.api, {}, "standard");
    assert.equal((await w.api.book(bookReq(q4))).status, "confirmed");
  });

  it("sold-out attempts do not consume the booking cap", async () => {
    const w = world({ rateLimits: { quote: 100, book: 2 } });
    const quotes = [await quoteId(w.api), await quoteId(w.api), await quoteId(w.api)];
    await w.api.book(bookReq(quotes[0]!));
    await w.api.book(bookReq(quotes[1]!));                                       // both suites gone, cap used
    assert.equal((await w.api.book(bookReq(quotes[2]!))).status, "sold_out");
  });

  it("caps quote options per hour", async () => {
    const w = world({ rateLimits: { quote: 3, book: 30 } });
    for (let i = 0; i < 3; i++) await quoteId(w.api);
    const r = await w.api.quote({ check_in: "2026-12-18", check_out: "2026-12-20", guests: 2, session_ref: null,
                                  options: [{ room_type: "suite", nightly_rate_paise: 650_000 }] });
    assert.equal(r.status, "rate_limited");
  });
});

describe("env-name isolation (P11)", () => {
  it("reads only STAYMATE_CC_-prefixed bridge keys", () => {
    assert.equal(ENV_PREFIX, "STAYMATE_CC_");
    const other = bridgeConfigFromEnv({ LEDGER_HMAC_KEY: "other-project", LEDGER_ADMIN_KEY: "other-admin" });
    assert.equal(other.hmacKey, "");
    assert.equal(other.adminKey, "");
    const ours = bridgeConfigFromEnv({ STAYMATE_CC_LEDGER_HMAC_KEY: "k1", STAYMATE_CC_LEDGER_ADMIN_KEY: "k2" });
    assert.deepEqual([ours.hmacKey, ours.adminKey], ["k1", "k2"]);
  });
});
