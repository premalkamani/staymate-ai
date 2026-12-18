import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { QUOTE_TTL_MS } from "../src/core.ts";
import { bookReq, quoteId, snapshot, world } from "./helpers.ts";

// Two-phase confirmation (D-026): the API reads a quote back to the caller before booking. The preview must be
// read-only and apply the same session binding as book().
describe("previewQuote", () => {
  it("returns the quoted stay without writing anything", async () => {
    const w = world();
    const qid = await quoteId(w.api, {}, "suite");
    const before = snapshot(w.storage);
    const r = await w.api.previewQuote({ quote_id: qid, session_ref: null });
    assert.equal(r.status, "ok");
    assert.deepEqual(r.quote, {
      room_type: "suite", check_in: "2026-12-18", check_out: "2026-12-20", guests: 2,
      total_paise: 1_300_000, expires_at: (r.quote as { expires_at: number }).expires_at,
    });
    assert.equal(snapshot(w.storage), before);                       // no stats, no inventory, no quote change
  });

  it("enforces the session binding like book()", async () => {
    const w = world();
    const qid = await quoteId(w.api, { session_ref: "sess-a" });
    assert.equal((await w.api.previewQuote({ quote_id: qid, session_ref: "sess-b" })).status, "quote_not_found");
    assert.equal((await w.api.previewQuote({ quote_id: qid, session_ref: "sess-a" })).status, "ok");
  });

  it("reports expired, consumed and unknown quotes", async () => {
    const w = world();
    const qid = await quoteId(w.api);
    assert.equal((await w.api.book(bookReq(qid))).status, "confirmed");
    const consumed = await w.api.previewQuote({ quote_id: qid, session_ref: null });
    assert.equal(consumed.status, "consumed");                      // details kept: a committed booking can replay
    assert.equal((consumed.quote as { room_type: string }).room_type, "suite");
    const q2 = await quoteId(w.api);
    w.clock.now += QUOTE_TTL_MS;
    assert.equal((await w.api.previewQuote({ quote_id: q2, session_ref: null })).status, "quote_expired");
    assert.equal((await w.api.previewQuote({ quote_id: "q_" + "A".repeat(22), session_ref: null })).status, "quote_not_found");
  });

  it("rejects malformed input", async () => {
    const w = world();
    for (const bad of [{}, { quote_id: "nope" }, { quote_id: "q_" + "A".repeat(22), extra: 1 }]) {
      assert.equal((await w.api.previewQuote(bad)).status, "invalid_request");
    }
  });
});
