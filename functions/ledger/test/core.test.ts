import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { cancelCutoffMs, LOCK_MS, nightsOf, QUOTE_TTL_MS, todayIst } from "../src/core.ts";
import { bookOk, bookReq, inventory, quoteId, quoteReq, snapshot, T0, world } from "./helpers.ts";

describe("date helpers", () => {
  it("lists nights with checkout exclusive", () => {
    assert.deepEqual(nightsOf("2026-12-30", "2027-01-02"), ["2026-12-30", "2026-12-31", "2027-01-01"]);
  });
  it("computes today in IST", () => {
    assert.equal(todayIst(Date.UTC(2026, 11, 10, 18, 29)), "2026-12-10");
    assert.equal(todayIst(Date.UTC(2026, 11, 10, 18, 30)), "2026-12-11");
  });
  it("cancel cutoff is 14:00 IST minus 24 h", () => {
    assert.equal(cancelCutoffMs("2026-12-18"), Date.UTC(2026, 11, 17, 8, 30));
  });
});

describe("quote", () => {
  it("creates a 128-bit quote bound to the request", async () => {
    const { api, storage } = world();
    const r = await api.quote(quoteReq({}, ["standard", "deluxe", "suite"]));
    assert.equal(r.status, "ok");
    assert.equal(r.nights, 2);
    const opts = r.options as Record<string, unknown>[];
    assert.equal(opts.length, 3);
    for (const o of opts) {
      assert.equal(o.available, true);
      assert.match(o.quote_id as string, /^q_[A-Za-z0-9_-]{22}$/);
      assert.equal(o.expires_at, T0 + QUOTE_TTL_MS);
    }
    assert.equal(opts[2]!.total_paise, 1_300_000);
    // raw quote ids are never stored
    const raw = snapshot(storage);
    for (const o of opts) assert.ok(!raw.includes(o.quote_id as string));
  });

  it("marks rooms too small for the party as unavailable", async () => {
    const { api } = world();
    const r = await api.quote(quoteReq({ guests: 3 }, ["standard", "deluxe"]));
    const [std, dlx] = r.options as Record<string, unknown>[];
    assert.equal(std!.available, false);
    assert.equal(std!.reason, "too_many_guests");
    assert.equal(dlx!.available, true);
  });

  const bad: [string, Record<string, unknown>][] = [
    ["past check-in", { check_in: "2026-12-10" }],
    ["checkout before check-in", { check_out: "2026-12-17" }],
    ["same day", { check_out: "2026-12-18" }],
    ["15 nights", { check_out: "2027-01-02" }],
    ["366 days ahead", { check_in: "2027-12-12", check_out: "2027-12-13" }],
    ["impossible date", { check_in: "2026-02-30" }],
    ["guests 0", { guests: 0 }],
    ["guests 5", { guests: 5 }],
    ["guests fractional", { guests: 1.5 }],
    ["unknown field", { phone: "+15550000000" }],
    ["unknown room", { options: [{ room_type: "penthouse", nightly_rate_paise: 1 }] }],
    ["duplicate room", { options: [{ room_type: "suite", nightly_rate_paise: 1 }, { room_type: "suite", nightly_rate_paise: 1 }] }],
    ["negative rate", { options: [{ room_type: "suite", nightly_rate_paise: -5 }] }],
    ["no options", { options: [] }],
  ];
  for (const [name, over] of bad) {
    it(`rejects ${name}`, async () => {
      const { api, storage } = world();
      const r = await api.quote(quoteReq(over));
      assert.equal(r.status, "invalid_request");
      assert.equal(storage.data.size, 0);
    });
  }

  it("accepts the boundaries (14 nights, 365 days ahead, same-day check-in)", async () => {
    const { api } = world();
    for (const over of [{ check_out: "2027-01-01" }, { check_in: "2027-12-11", check_out: "2027-12-12" },
      { check_in: "2026-12-11", check_out: "2026-12-12" }]) {
      assert.equal((await api.quote(quoteReq(over))).status, "ok");
    }
  });
});

describe("book", () => {
  it("confirms, increments every night and consumes the quote", async () => {
    const { api, storage } = world();
    const r = await bookOk(api);
    const b = r.booking;
    assert.match(b.reference as string, /^\d{6}$/);
    assert.equal(b.total_paise, 1_300_000);
    assert.equal(r.replayed, false);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 1, "inv/suite/2026-12-19": 1 });
    assert.ok(!("code_hash" in b) && !("code_salt" in b));
    assert.ok(!snapshot(storage).includes('"123456"'), "plaintext code must not be stored");
  });

  it("replays the same booking for the same quote and payload", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api);
    const first = await api.book(bookReq(qid));
    const again = await api.book(bookReq(qid, { guest_name: "  priya   SHARMA " }));
    assert.equal(again.status, "confirmed");
    assert.equal(again.replayed, true);
    assert.deepEqual((again.booking as Record<string, unknown>).reference, (first.booking as Record<string, unknown>).reference);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 1, "inv/suite/2026-12-19": 1 });
  });

  it("returns conflict when the payload changes", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    await api.book(bookReq(qid));
    assert.equal((await api.book(bookReq(qid, { guest_name: "Someone Else" }))).status, "conflict");
  });

  it("does not replay a cancelled booking as confirmed", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    const r = await api.book(bookReq(qid));
    const ref = (r.booking as Record<string, unknown>).reference;
    assert.equal((await api.cancel({ reference: ref, verification_code: "123456" })).status, "cancelled");
    const again = await api.book(bookReq(qid));
    assert.equal(again.status, "conflict");
    assert.equal(again.reason, "booking_cancelled");
  });

  it("expires quotes after 10 minutes", async () => {
    const { api, clock, storage } = world();
    const qid = await quoteId(api);
    clock.now = T0 + QUOTE_TTL_MS;
    assert.equal((await api.book(bookReq(qid))).status, "quote_expired");
    assert.deepEqual(inventory(storage), {});
  });

  it("rejects unknown quotes and session mismatch without revealing which", async () => {
    const { api } = world();
    assert.equal((await api.book(bookReq("q_" + "A".repeat(22)))).status, "quote_not_found");
    const qid = await quoteId(api, { session_ref: "call:abc" });
    assert.equal((await api.book(bookReq(qid))).status, "quote_not_found");
    assert.equal((await api.book(bookReq(qid, { session_ref: "call:other" }))).status, "quote_not_found");
    assert.equal((await api.book(bookReq(qid, { session_ref: "call:abc" }))).status, "confirmed");
  });

  it("replay_only never creates a reservation but recovers an existing one", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api);
    assert.equal((await api.book(bookReq(qid, { replay_only: true }))).status, "booking_disabled");
    assert.deepEqual(inventory(storage), {});
    await api.book(bookReq(qid));
    const r = await api.book(bookReq(qid, { replay_only: true }));
    assert.equal(r.status, "confirmed");
    assert.equal(r.replayed, true);
  });

  it("rejects malformed input", async () => {
    const { api } = world();
    const qid = await quoteId(api);
    for (const over of [{ verification_code: "12345" }, { guest_name: "" }, { quote_id: "nope" }, { extra: 1 }, { replay_only: "yes" }]) {
      assert.equal((await api.book(bookReq(qid, over))).status, "invalid_request");
    }
  });

  it("fails closed when the pepper is missing", async () => {
    const w = world();
    const qid = await quoteId(w.api);
    const { SimActorHost } = await import("../dev/sim.ts");
    const host = new SimActorHost(w.storage, { now: () => w.clock.now, pepper: undefined });
    await assert.rejects(host.api().book(bookReq(qid)), /VERIFICATION_PEPPER/);
    assert.deepEqual(inventory(w.storage), {});
  });
});

describe("C4 atomicity", () => {
  it("a multi-night booking with one full night leaves every night unchanged", async () => {
    const { api, storage } = world();
    // Quote three nights (20th–22nd) while all are free, then fill only the last night
    // (both suites) before the booking is confirmed.
    const qid = await quoteId(api, { check_in: "2026-12-20", check_out: "2026-12-23" });
    await bookOk(api, { check_in: "2026-12-22", check_out: "2026-12-23" });
    await bookOk(api, { check_in: "2026-12-22", check_out: "2026-12-23" });
    const before = JSON.stringify(inventory(storage));
    assert.equal((await api.book(bookReq(qid))).status, "sold_out");
    assert.equal(JSON.stringify(inventory(storage)), before);
  });

  it("a crash part-way through a booking transaction leaves no partial state", async () => {
    const { api, storage } = world();
    const qid = await quoteId(api, { check_in: "2026-12-18", check_out: "2026-12-22" });
    const before = snapshot(storage);
    storage.faultAfterPuts = 2; // dies after staging two of the four night increments
    await assert.rejects(api.book(bookReq(qid)), /simulated crash/);
    assert.equal(snapshot(storage), before);
    // and the quote is still usable afterwards
    assert.equal((await api.book(bookReq(qid))).status, "confirmed");
  });

  it("a crash during cancellation leaves the booking and inventory unchanged", async () => {
    const { api, storage } = world();
    const r = await bookOk(api, { check_in: "2026-12-18", check_out: "2026-12-21" });
    const before = snapshot(storage);
    storage.faultAfterPuts = 1;
    await assert.rejects(api.cancel({ reference: r.booking.reference, verification_code: "123456" }));
    assert.equal(snapshot(storage), before);
  });
});

describe("lookup and verification attempts", () => {
  it("finds a booking only with the right code", async () => {
    const { api } = world();
    const ref = (await bookOk(api)).booking.reference;
    const ok = await api.lookup({ reference: ref, verification_code: "123456" });
    assert.equal(ok.status, "found");
    assert.equal((ok.booking as Record<string, unknown>).guest_name, "Priya Sharma");
    assert.equal((await api.lookup({ reference: ref, verification_code: "654321" })).status, "not_found");
    assert.equal((await api.lookup({ reference: "SMAAAAAA", verification_code: "123456" })).status, "not_found");
  });

  it("locks a reference after 5 failures, even for the right code, for 15 minutes", async () => {
    const { api, clock } = world();
    const ref = (await bookOk(api)).booking.reference;
    const statuses: string[] = [];
    for (let i = 0; i < 5; i++) statuses.push((await api.lookup({ reference: ref, verification_code: "000000" })).status);
    assert.deepEqual(statuses, ["not_found", "not_found", "not_found", "not_found", "locked"]);
    assert.equal((await api.lookup({ reference: ref, verification_code: "123456" })).status, "locked");
    clock.now = T0 + LOCK_MS + 1;
    assert.equal((await api.lookup({ reference: ref, verification_code: "123456" })).status, "found");
  });

  it("a success resets the per-reference failure count", async () => {
    const { api } = world();
    const ref = (await bookOk(api)).booking.reference;
    for (let i = 0; i < 4; i++) await api.lookup({ reference: ref, verification_code: "000000" });
    assert.equal((await api.lookup({ reference: ref, verification_code: "123456" })).status, "found");
    assert.equal((await api.lookup({ reference: ref, verification_code: "000000" })).status, "not_found");
  });

  it("locks a trusted caller after 10 failures across references", async () => {
    const { api, storage } = world();
    const ref = (await bookOk(api)).booking.reference;
    const results: string[] = [];
    for (let i = 0; i < 10; i++) {
      results.push((await api.lookup({ reference: `SMAAAAA${"ACDEFHJKMN"[i]}`, verification_code: "123456", caller_ref: "call:x" })).status);
    }
    assert.equal(results.at(-1), "locked");
    assert.equal((await api.lookup({ reference: ref, verification_code: "123456", caller_ref: "call:x" })).status, "locked");
    assert.equal((await api.lookup({ reference: ref, verification_code: "123456", caller_ref: "call:y" })).status, "found");
    assert.ok(![...storage.data.keys()].some((k) => k.includes("call:x")), "caller refs are hashed in keys");
  });
});

describe("cancel", () => {
  it("releases inventory exactly once", async () => {
    const { api, storage } = world();
    const ref = (await bookOk(api)).booking.reference;
    const first = await api.cancel({ reference: ref, verification_code: "123456" });
    assert.equal(first.status, "cancelled");
    assert.equal(first.already_cancelled, false);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 0, "inv/suite/2026-12-19": 0 });
    const second = await api.cancel({ reference: ref, verification_code: "123456" });
    assert.equal(second.status, "cancelled");
    assert.equal(second.already_cancelled, true);
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 0, "inv/suite/2026-12-19": 0 });
    const stats = (await api.stats()).stats as Record<string, number>;
    assert.equal(stats.cancels, 1);
  });

  it("requires the code", async () => {
    const { api, storage } = world();
    const ref = (await bookOk(api)).booking.reference;
    assert.equal((await api.cancel({ reference: ref, verification_code: "000000" })).status, "not_found");
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 1, "inv/suite/2026-12-19": 1 });
  });

  it("refuses after the 24-hour cutoff", async () => {
    const { api, clock, storage } = world();
    const ref = (await bookOk(api)).booking.reference;
    clock.now = cancelCutoffMs("2026-12-18");
    assert.equal((await api.cancel({ reference: ref, verification_code: "123456" })).status, "not_cancellable");
    assert.deepEqual(inventory(storage), { "inv/suite/2026-12-18": 1, "inv/suite/2026-12-19": 1 });
  });

  it("a cancelled room can be booked again", async () => {
    const { api } = world();
    const a = (await bookOk(api)).booking.reference;
    await bookOk(api);
    assert.equal((await api.quote(quoteReq())).options instanceof Array, true);
    const full = await api.quote(quoteReq());
    assert.equal((full.options as Record<string, unknown>[])[0]!.available, false);
    await api.cancel({ reference: a, verification_code: "123456" });
    const reopened = await api.quote(quoteReq());
    assert.equal((reopened.options as Record<string, unknown>[])[0]!.remaining, 1);
  });
});

describe("admin and housekeeping", () => {
  it("export hides secrets and reset wipes state", async () => {
    const { api } = world();
    await bookOk(api);
    const ex = await api.exportAll();
    const text = JSON.stringify(ex);
    assert.equal((ex.bookings as unknown[]).length, 1);
    for (const secret of ["code_hash", "code_salt", "session_ref", "q_"]) assert.ok(!text.includes(secret), secret);
    assert.equal((await api.reset({ confirm: "nope" })).status, "invalid_request");
    assert.equal((await api.reset({ confirm: "RESET" })).status, "ok");
    assert.equal(((await api.exportAll()).bookings as unknown[]).length, 0);
    assert.equal((await api.ping()).initialized, true);
  });

  it("purges expired open quotes but keeps consumed ones for replay", async () => {
    const { api, clock, storage } = world();
    const kept = await quoteId(api);
    await api.book(bookReq(kept));
    for (let i = 0; i < 3; i++) await quoteId(api);
    const quotes = () => [...storage.data.keys()].filter((k) => k.startsWith("quote/")).length;
    assert.equal(quotes(), 4);
    clock.now = T0 + QUOTE_TTL_MS + 1;
    await api.quote(quoteReq());
    assert.equal(quotes(), 2); // 1 consumed + 1 new
    assert.equal((await api.book(bookReq(kept))).replayed, true);
  });
});
