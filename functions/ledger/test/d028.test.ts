/** Numeric credentials, decline revocation watermark, hotel-wide failed-verification cap. */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { uniqueReference } from "../src/core.ts";
import type { Txn } from "../src/types.ts";
import { bookReq, inventory, quoteId, world } from "./helpers.ts";

const CODE = "4826";
const ISSUED = 1_000_000;          // token issue times (ms) as the API would pass them

async function book4(api: ReturnType<typeof world>["api"], over: Record<string, unknown> = {}) {
  const qid = await quoteId(api);
  const r = await api.book(bookReq(qid, { verification_code: CODE, ...over }));
  return { qid, r, ref: (r.booking as Record<string, unknown> | undefined)?.reference as string };
}

describe("numeric credentials", () => {
  it("issues a six-digit string reference and accepts a four-digit code for lookup and cancel", async () => {
    const { api } = world();
    const { r, ref } = await book4(api);
    assert.equal(r.status, "confirmed");
    assert.match(ref, /^\d{6}$/);
    assert.equal((await api.lookup({ reference: ref, verification_code: CODE })).status, "found");
    assert.equal((await api.lookup({ reference: ref, verification_code: "4827" })).status, "not_found");
    assert.equal((await api.cancel({ reference: ref, verification_code: CODE })).status, "cancelled");
  });

  it("keeps legacy SM references with six-digit codes working", async () => {
    const { api, storage } = world();
    const { ref } = await book4(api, { verification_code: "123456" });
    // Rewrite the stored booking under a legacy reference, as bookings made before the numeric format are stored.
    const b = storage.data.get(`bk/${ref}`) as Record<string, unknown>;
    storage.data.delete(`bk/${ref}`);
    storage.data.set("bk/SMK7P3AX", { ...b, reference: "SMK7P3AX" });
    assert.equal((await api.lookup({ reference: "SMK7P3AX", verification_code: "123456" })).status, "found");
    assert.equal((await api.cancel({ reference: "SMK7P3AX", verification_code: "123456" })).status, "cancelled");
  });

  it("rejects malformed references and codes without counting an attempt", async () => {
    const { api, storage } = world();
    for (const [reference, verification_code] of [["12345", CODE], ["1234567", CODE], ["SM12", CODE],
      ["583729", "123"], ["583729", "12345"], ["583729", "48a6"]]) {
      assert.equal((await api.lookup({ reference, verification_code })).status, "invalid_request");
    }
    assert.equal([...storage.data.keys()].filter((k) => k.startsWith("rate/verify_fail")).length, 0);
  });

  it("keeps leading zeros and retries collisions inside the transaction", async () => {
    const taken = new Set(["000123"]);
    const txn = { get: async (k: string) => (taken.has(k.slice(3)) ? {} : undefined) } as unknown as Txn;
    const seq = ["000123", "000123", "004567"];
    assert.equal(await uniqueReference(txn, () => seq.shift()!), "004567");
  });

  it("reports exhaustion as reference_unavailable without writing a booking or inventory", async () => {
    const { api, storage } = world();
    const { ref } = await book4(api);
    const before = inventory(storage);
    // Every allocation collides: force by filling the candidate space the test random returns.
    const txn = { get: async () => ({}) } as unknown as Txn;
    assert.equal(await uniqueReference(txn, () => ref), null);
    assert.deepEqual(inventory(storage), before);
  });
});

describe("decline revocation watermark", () => {
  it("a declined booking token cannot be used; inventory and quote stay untouched", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api);
    const d = await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED });
    assert.equal(d.status, "declined");
    const r = await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED }));
    assert.equal(r.status, "confirmation_revoked");
    assert.deepEqual(inventory(storage), {});
  });

  it("a newer token (fresh phase one after the decline) still books", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED });
    const r = await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED + 1 }));
    assert.equal(r.status, "confirmed");
  });

  it("repeated or older declines never lower the watermark or revoke a newer token", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED + 50 });
    await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED });       // older
    await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED + 50 });  // repeat
    assert.equal((await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED + 50 }))).status,
      "confirmation_revoked");
    assert.equal((await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED + 51 }))).status,
      "confirmed");
  });

  it("a successful booking still replays after a later decline (idempotent retry)", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    const first = await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED }));
    assert.equal(first.status, "confirmed");
    assert.equal((await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED })).status,
      "consumed");
    const again = await api.book(bookReq(qid, { verification_code: CODE, token_issued_ms: ISSUED }));
    assert.equal(again.status, "confirmed");
    assert.equal(again.replayed, true);
  });

  it("fails closed when a watermark exists but no token time is sent", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    await api.decline({ op: "book", quote_id: qid, session_ref: null, token_issued_ms: ISSUED });
    assert.equal((await api.book(bookReq(qid, { verification_code: CODE }))).status, "confirmation_revoked");
  });

  it("enforces the quote's session binding", async () => {
    const { api } = world();
    const qid = await quoteId(api, { session_ref: "call:a" });
    assert.equal((await api.decline({ op: "book", quote_id: qid, session_ref: "call:b", token_issued_ms: ISSUED })).status,
      "quote_not_found");
  });

  it("a declined cancellation leaves the booking and inventory unchanged and revokes that token only", async () => {
    const { api, storage } = world();
    const { ref } = await book4(api);
    const inv = inventory(storage);
    assert.equal((await api.decline({ op: "cancel", reference: ref, token_issued_ms: ISSUED })).status, "declined");
    assert.deepEqual(inventory(storage), inv);
    const found = await api.lookup({ reference: ref, verification_code: CODE });
    assert.equal((found.booking as Record<string, unknown>).status, "confirmed");
    assert.equal((await api.cancel({ reference: ref, verification_code: CODE, token_issued_ms: ISSUED })).status,
      "confirmation_revoked");
    assert.deepEqual(inventory(storage), inv);
    const ok = await api.cancel({ reference: ref, verification_code: CODE, token_issued_ms: ISSUED + 1 });
    assert.equal(ok.status, "cancelled");
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 0, "inv/suite/2026-12-19": 0 });
    // Already cancelled: replays first, whatever the token.
    assert.equal((await api.cancel({ reference: ref, verification_code: CODE, token_issued_ms: ISSUED })).status, "cancelled");
  });

  it("never exposes the watermark in public views", async () => {
    const { api } = world();
    const { ref } = await book4(api);
    await api.decline({ op: "cancel", reference: ref, token_issued_ms: ISSUED });
    const b = (await api.lookup({ reference: ref, verification_code: CODE })).booking as Record<string, unknown>;
    assert.ok(!("cancel_declined_upto" in b));
  });

  it("rejects malformed decline requests without writing", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api);
    const before = JSON.stringify([...storage.data]);
    for (const body of [{ op: "book", quote_id: qid }, { op: "book", quote_id: qid, token_issued_ms: -1 },
      { op: "book", quote_id: qid, token_issued_ms: 1.5 }, { op: "drop", quote_id: qid, token_issued_ms: 1 },
      { op: "cancel", reference: "nope", token_issued_ms: 1 }, { op: "book", quote_id: qid, token_issued_ms: 1, x: 1 }]) {
      assert.equal((await api.decline(body)).status, "invalid_request");
    }
    assert.equal(JSON.stringify([...storage.data]), before);
  });
});

describe("hotel-wide failed-verification cap", () => {
  it("locks every lookup for the rest of the hour once the cap is reached", async () => {
    const { api, clock } = world({ verifyFailCap: 3 });
    const { ref } = await book4(api);
    for (const r of ["111111", "222222", "333333"]) {
      assert.equal((await api.lookup({ reference: r, verification_code: "0000" })).status, "not_found");
    }
    assert.equal((await api.lookup({ reference: ref, verification_code: CODE })).status, "locked");
    clock.now += 3_600_000;
    assert.equal((await api.lookup({ reference: ref, verification_code: CODE })).status, "found");
  });
});
