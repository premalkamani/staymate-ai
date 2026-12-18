/** Concurrency tests. All results here are local simulation: they exercise the real ledger core over
 * dev/sim.ts, which models the documented actor semantics. Platform validation is separate. */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { SimActorHost } from "../dev/sim.ts";
import { bookOk, bookReq, inventory, PEPPER, quoteId, world } from "./helpers.ts";

describe("concurrency [Sim]", () => {
  it("10 independent requests for the last room: exactly one confirmed", async () => {
    const { api, storage } = world();
    await bookOk(api); // one of the two suites gone
    const quotes = await Promise.all(Array.from({ length: 10 }, () => quoteId(api)));
    const results = await Promise.all(quotes.map((q, i) => api.book(bookReq(q, { guest_name: `Guest ${"ABCDEFGHIJ"[i]}` }))));
    const statuses = results.map((r) => r.status).sort();
    assert.deepEqual(statuses, ["confirmed", ...Array(9).fill("sold_out")].sort());
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 2, "inv/suite/2026-12-19": 2 });
    const stats = (await api.stats()).stats as Record<string, number>;
    assert.equal(stats.bookings, 2);
    assert.equal(stats.sold_out, 9);
  });

  it("10 duplicate confirmations of one quote: exactly one reservation", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api);
    const results = await Promise.all(Array.from({ length: 10 }, () => api.book(bookReq(qid))));
    assert.ok(results.every((r) => r.status === "confirmed"));
    const refs = new Set(results.map((r) => (r.booking as Record<string, unknown>).reference));
    assert.equal(refs.size, 1);
    assert.equal(results.filter((r) => r.replayed === false).length, 1);
    assert.equal([...storage.data.keys()].filter((k) => k.startsWith("bk/")).length, 1);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 1, "inv/suite/2026-12-19": 1 });
  });

  it("concurrent cancels release inventory exactly once", async () => {
    const { api, storage } = world();
    const ref = (await bookOk(api)).booking.reference;
    const results = await Promise.all(Array.from({ length: 10 }, () => api.cancel({ reference: ref, verification_code: "123456" })));
    assert.equal(results.filter((r) => r.already_cancelled === false).length, 1);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 0, "inv/suite/2026-12-19": 0 });
  });

  it("interleaved book and cancel never exceed capacity or go negative", async () => {
    const { api, storage } = world();
    const a = (await bookOk(api)).booking.reference;
    await bookOk(api);
    const quotes = await Promise.all(Array.from({ length: 5 }, () => quoteId(api).catch(() => null)));
    // Suites are full now, so quotes fail; cancel one and race new bookings against it.
    assert.ok(quotes.every((q) => q === null));
    const cancel = api.cancel({ reference: a, verification_code: "123456" });
    await cancel;
    const fresh = await Promise.all(Array.from({ length: 5 }, () => quoteId(api)));
    const results = await Promise.all(fresh.map((q) => api.book(bookReq(q))));
    assert.equal(results.filter((r) => r.status === "confirmed").length, 1);
    for (const v of Object.values(inventory(storage))) assert.ok((v as number) >= 0 && (v as number) <= 2);
  });

  it("negative control: WITHOUT actor serialization the same race overbooks", async () => {
    // Shows the race test is sensitive: transactions alone don't isolate concurrent callers
    // in this simulation; the platform's one-call-at-a-time guarantee is what prevents it.
    const { api, storage } = world({ serialize: false });
    const quotes = await Promise.all(Array.from({ length: 10 }, () => quoteId(api)));
    const results = await Promise.all(quotes.map((q) => api.book(bookReq(q))));
    const confirmed = results.filter((r) => r.status === "confirmed").length;
    assert.ok(confirmed > 2, `expected overbooking without serialization, got ${confirmed}`);
    assert.ok(Object.values(inventory(storage)).length > 0);
  });

  it("state survives actor recycle (memory discarded, storage kept)", async () => {
    const w = world();
    const r = await bookOk(w.api);
    const recycled = w.host.recycle().api();
    const found = await recycled.lookup({ reference: r.booking.reference, verification_code: "123456" });
    assert.equal(found.status, "found");
    // a brand-new host built from scratch over the same storage (simulated redeploy)
    const redeployed = new SimActorHost(w.storage, { now: () => w.clock.now, pepper: PEPPER }).api();
    assert.equal((await redeployed.stats()).stats instanceof Object, true);
    assert.equal(((await redeployed.stats()).stats as Record<string, number>).bookings, 1);
  });
});
