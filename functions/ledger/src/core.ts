/**
 * HotelLedger core: the only place that reads or writes reservation state.
 *
 * Invariants
 *  - inv/<room>/<night> never exceeds the room type's capacity and never drops below 0.
 *  - Every operation that writes more than one key does so inside ONE storage transaction,
 *    so a failure part-way leaves no partial state (we do not rely on per-actor serialization
 *    alone for atomic persistence).
 *  - Per-actor serialization (platform guarantee) prevents interleaving between operations.
 *
 * Storage keys
 *  inv/<room>/<YYYY-MM-DD> -> number      quote/<sha256(quote_id)> -> Quote
 *  bk/<REFERENCE>          -> Booking     att/<sha256(caller_ref)> -> CallerAttempts
 *  stats -> Stats          meta -> {...}  purge/cursor -> string
 *  rate/<kind>/<hour>      -> number      (integration-level abuse caps, see RATE_LIMITS)
 *
 * Credentials (D-028): new bookings get a six-digit numeric reference (crypto-random, unique, checked inside
 * the booking transaction) and a four-digit verification code (derived by the API, stored only as a peppered
 * HMAC). Legacy SMxxxxxx references with six-digit codes stay valid for lookup and cancellation.
 *
 * Confirmation revocation (D-028): a declined confirmation token is revoked by a per-target watermark: the
 * token's own issue time (ms, signed inside the token) is stored on the quote (booking) or the booking
 * (cancellation) as `declined_upto = max(old, issued_ms)`. book/cancel reject a token issued at or before the
 * watermark in the same transaction as the write. Newer tokens (a fresh phase one) stay valid.
 */
import { ctEqual, hmacHex, randomB64url, randomFromAlphabet, randomHex, sha256Hex } from "./crypto.ts";
import type {
  Booking, CallerAttempts, PublicBooking, Quote, Result, RoomCode, Stats, Store, Txn,
} from "./types.ts";

export const LEDGER_NAME = "staymate-grand";
/** Project prefix for every secret/env name: Edge secrets are org-scoped (SPEC §13 P11, D-017). */
export const ENV_PREFIX = "STAYMATE_CC_";
export const ROOMS: Record<RoomCode, { capacity: number; max_guests: number }> = {
  standard: { capacity: 5, max_guests: 2 },
  deluxe: { capacity: 3, max_guests: 3 },
  suite: { capacity: 2, max_guests: 4 },
};
/** Legacy (pre-D-028) reference alphabet: SM + 6 of these. New references are 6 decimal digits. */
export const REF_ALPHABET = "ACDEFHJKMNPRTUVWXY3479";
export const REF_DIGITS = 6;
/** Allocation attempts before giving up (1,000,000 numeric references; collisions are checked in-transaction). */
export const REF_ALLOC_ATTEMPTS = 20;
export const QUOTE_TTL_MS = 10 * 60_000;
export const MAX_NIGHTS = 14;
export const MAX_ADVANCE_DAYS = 365;
export const REF_LOCK_AFTER = 5;
export const CALLER_LOCK_AFTER = 10;
export const CALLER_WINDOW_MS = 60 * 60_000;
export const LOCK_MS = 15 * 60_000;
export const CONSUMED_QUOTE_RETENTION_MS = 24 * 60 * 60_000;
export const PURGE_BATCH = 50;
/** Hotel-wide hourly caps. With a static MCP bearer the ledger cannot tell callers apart, so these bound
 * what a leaked integration token (or a looping assistant) can do: quotes write storage, bookings hold
 * inventory. Real traffic for a 10-room hotel is far below both. */
export const RATE_LIMITS = { quote: 600, book: 30 } as const;
/** Hotel-wide cap on failed verifications per hour (D-028). Four-digit codes are a demo-usability choice; per
 * reference (5 → 15 min lock) and per caller (10/h) limits still apply, and this bounds guessing spread across
 * many references or callers. When reached, every lookup/cancel returns `locked` until the next hour. */
export const VERIFY_FAIL_HOURLY_CAP = 60;
const HOUR_MS = 3_600_000;
const DAY_MS = 86_400_000;
const IST_OFFSET_MS = 330 * 60_000;

const QUOTE_ID_RE = /^q_[A-Za-z0-9_-]{22}$/;
const REF_RE = new RegExp(`^(?:SM[${REF_ALPHABET}]{6}|\\d{${REF_DIGITS}})$`);
/** New codes are 4 digits; legacy bookings (and replays of legacy quotes) use 6. */
const CODE_RE = /^(?:\d{4}|\d{6})$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

export interface CoreDeps {
  now(): number;
  pepper: string | undefined;
  rateLimits?: { quote: number; book: number };
  verifyFailCap?: number;
}

class InputError extends Error {}

// ------------------------------------------------------------------ input helpers

function asObject(input: unknown, allowed: readonly string[]): Record<string, unknown> {
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    throw new InputError("body must be a JSON object");
  }
  const o = input as Record<string, unknown>;
  for (const k of Object.keys(o)) {
    if (!allowed.includes(k)) throw new InputError(`unknown field: ${k}`);
  }
  return o;
}

function reqString(o: Record<string, unknown>, k: string, re: RegExp | null, maxLen: number): string {
  const v = o[k];
  if (typeof v !== "string" || v.length === 0 || v.length > maxLen || (re && !re.test(v))) {
    throw new InputError(`invalid ${k}`);
  }
  return v;
}

function optRef(o: Record<string, unknown>, k: string): string | null {
  const v = o[k];
  if (v === undefined || v === null) return null;
  if (typeof v !== "string" || v.length === 0 || v.length > 100) throw new InputError(`invalid ${k}`);
  return v;
}

function reqInt(o: Record<string, unknown>, k: string, min: number, max: number): number {
  const v = o[k];
  if (typeof v !== "number" || !Number.isInteger(v) || v < min || v > max) throw new InputError(`invalid ${k}`);
  return v;
}

/** Optional token issue time (ms since epoch) for the revocation watermark. Absent → no token presented
 * (legacy API during a rolling deploy). */
function optIssued(o: Record<string, unknown>): number | null {
  const v = o.token_issued_ms;
  if (v === undefined || v === null) return null;
  if (typeof v !== "number" || !Number.isSafeInteger(v) || v < 0) throw new InputError("invalid token_issued_ms");
  return v;
}

/** True if a token issued at `issued` is revoked by `watermark`. No watermark → never revoked. A watermark with
 * no token time (an API that does not send it) is treated as revoked: fail closed. */
function isRevoked(watermark: number | undefined, issued: number | null): boolean {
  if (watermark === undefined) return false;
  return issued === null || issued <= watermark;
}

function isRoom(v: unknown): v is RoomCode {
  return typeof v === "string" && Object.hasOwn(ROOMS, v);
}

// ------------------------------------------------------------------ date helpers (UTC day arithmetic)

function dayIndex(iso: string): number {
  if (!DATE_RE.test(iso)) throw new InputError("invalid date");
  const [y, m, d] = iso.split("-").map(Number) as [number, number, number];
  const t = Date.UTC(y, m - 1, d);
  if (new Date(t).toISOString().slice(0, 10) !== iso) throw new InputError("invalid date");
  return t / DAY_MS;
}

function isoFromIndex(i: number): string {
  return new Date(i * DAY_MS).toISOString().slice(0, 10);
}

export function nightsOf(checkIn: string, checkOut: string): string[] {
  const a = dayIndex(checkIn);
  const b = dayIndex(checkOut);
  const out: string[] = [];
  for (let i = a; i < b; i++) out.push(isoFromIndex(i));
  return out;
}

export function todayIst(nowMs: number): string {
  return new Date(nowMs + IST_OFFSET_MS).toISOString().slice(0, 10);
}

/** 24 h before 14:00 IST on the check-in date. */
export function cancelCutoffMs(checkIn: string): number {
  const checkInAt = dayIndex(checkIn) * DAY_MS + 14 * 3_600_000 - IST_OFFSET_MS;
  return checkInAt - DAY_MS;
}

function validateStay(checkIn: string, checkOut: string, nowMs: number): void {
  const ci = dayIndex(checkIn);
  const co = dayIndex(checkOut);
  const today = dayIndex(todayIst(nowMs));
  if (ci < today) throw new InputError("check_in in the past");
  if (ci > today + MAX_ADVANCE_DAYS) throw new InputError("check_in too far ahead");
  if (co <= ci) throw new InputError("check_out must be after check_in");
  if (co - ci > MAX_NIGHTS) throw new InputError("stay too long");
}

// ------------------------------------------------------------------ keys and views

const invKey = (room: RoomCode, night: string) => `inv/${room}/${night}`;
const quoteKey = (quoteId: string) => `quote/${sha256Hex(quoteId)}`;
const bkKey = (ref: string) => `bk/${ref}`;
const attKey = (callerRef: string) => `att/${sha256Hex(callerRef).slice(0, 32)}`;

const nameFingerprint = (name: string) => sha256Hex(name.trim().replace(/\s+/g, " ").toLowerCase());

export function publicView(b: Booking): PublicBooking {
  const { code_salt: _s, code_hash: _h, failed_attempts: _f, locked_until: _l, session_ref: _r,
    cancel_declined_upto: _d, ...rest } = b;
  return rest;
}

const EMPTY_STATS: Stats = {
  quotes: 0, bookings: 0, replays: 0, conflicts: 0, sold_out: 0, expired_quotes: 0,
  cancels: 0, failed_verifications: 0, lockouts: 0, rate_limited: 0,
};

/** Fixed-window hourly counter inside the caller's transaction. Returns false when the cap is reached. */
async function takeRate(txn: Txn, kind: "quote" | "book", limit: number, now: number, units = 1): Promise<boolean> {
  const hour = Math.floor(now / HOUR_MS);
  const key = `rate/${kind}/${hour}`;
  const used = (await txn.get<number>(key)) ?? 0;
  if (used + units > limit) return false;
  await txn.put(key, used + units);
  if (used === 0) await txn.delete(`rate/${kind}/${hour - 2}`);
  return true;
}

async function loadStats(txn: Txn): Promise<Stats> {
  return { ...EMPTY_STATS, ...((await txn.get<Stats>("stats")) ?? {}) };
}

function invalid(e: unknown): Result {
  if (e instanceof InputError) return { status: "invalid_request", error: e.message };
  throw e;
}

// ------------------------------------------------------------------ the ledger

export class LedgerCore {
  readonly store: Store;
  readonly deps: CoreDeps;

  constructor(store: Store, deps: CoreDeps) {
    this.store = store;
    this.deps = deps;
  }

  private limits(): { quote: number; book: number } {
    return this.deps.rateLimits ?? RATE_LIMITS;
  }

  private verifyFailCap(): number {
    return this.deps.verifyFailCap ?? VERIFY_FAIL_HOURLY_CAP;
  }

  private pepper(): string {
    const p = this.deps.pepper;
    if (!p) throw new Error(`${ENV_PREFIX}VERIFICATION_PEPPER is not configured`);
    return p;
  }

  async ping(): Promise<Result> {
    const meta = await this.store.get<Record<string, unknown>>("meta");
    return { status: "ok", ledger: LEDGER_NAME, now: this.deps.now(), initialized: meta !== undefined };
  }

  /**
   * Read-only view of a quote for the booking read-back (two-phase confirmation, D-026). Writes nothing and
   * counts nothing; same session check as book(). A consumed quote keeps its details (status "consumed") so a
   * retry of a booking that already committed can still be confirmed and replayed: book() alone decides
   * replay (same name) vs conflict.
   */
  async previewQuote(input: unknown): Promise<Result> {
    const now = this.deps.now();
    let quoteId: string, sessionRef: string | null;
    try {
      const o = asObject(input, ["quote_id", "session_ref"]);
      quoteId = reqString(o, "quote_id", QUOTE_ID_RE, 24);
      sessionRef = optRef(o, "session_ref");
    } catch (e) {
      return invalid(e);
    }
    const quote = await this.store.get<Quote>(quoteKey(quoteId));
    if (!quote || (quote.session_ref !== null && quote.session_ref !== sessionRef)) return { status: "quote_not_found" };
    if (quote.status !== "consumed" && now >= quote.expires_at) return { status: "quote_expired" };
    return {
      status: quote.status === "consumed" ? "consumed" : "ok",
      quote: {
        room_type: quote.room_type, check_in: quote.check_in, check_out: quote.check_out, guests: quote.guests,
        total_paise: quote.total_paise, expires_at: quote.expires_at,
      },
    };
  }

  async quote(input: unknown): Promise<Result> {
    const now = this.deps.now();
    let checkIn: string, checkOut: string, guests: number, sessionRef: string | null;
    let options: { room_type: RoomCode; nightly_rate_paise: number }[];
    try {
      const o = asObject(input, ["check_in", "check_out", "guests", "session_ref", "options"]);
      checkIn = reqString(o, "check_in", DATE_RE, 10);
      checkOut = reqString(o, "check_out", DATE_RE, 10);
      validateStay(checkIn, checkOut, now);
      guests = reqInt(o, "guests", 1, 4);
      sessionRef = optRef(o, "session_ref");
      const raw = o.options;
      if (!Array.isArray(raw) || raw.length < 1 || raw.length > 3) throw new InputError("invalid options");
      options = raw.map((r) => {
        const opt = asObject(r, ["room_type", "nightly_rate_paise"]);
        if (!isRoom(opt.room_type)) throw new InputError("invalid room_type");
        return { room_type: opt.room_type, nightly_rate_paise: reqInt(opt, "nightly_rate_paise", 1, 1_000_000_000) };
      });
      if (new Set(options.map((x) => x.room_type)).size !== options.length) throw new InputError("duplicate room_type");
    } catch (e) {
      return invalid(e);
    }

    const nights = nightsOf(checkIn, checkOut);
    return this.store.transaction(async (txn) => {
      await this.purge(txn, now);
      const stats = await loadStats(txn);
      if (!(await takeRate(txn, "quote", this.limits().quote, now, options.length))) {
        stats.rate_limited++;
        await txn.put("stats", stats);
        return { status: "rate_limited" };
      }
      const out: Record<string, unknown>[] = [];
      for (const opt of options) {
        const room = ROOMS[opt.room_type];
        const total = opt.nightly_rate_paise * nights.length;
        if (guests > room.max_guests) {
          out.push({ room_type: opt.room_type, available: false, remaining: 0, reason: "too_many_guests", total_paise: total });
          continue;
        }
        let maxBooked = 0;
        for (const n of nights) maxBooked = Math.max(maxBooked, (await txn.get<number>(invKey(opt.room_type, n))) ?? 0);
        const remaining = room.capacity - maxBooked;
        if (remaining <= 0) {
          out.push({ room_type: opt.room_type, available: false, remaining: 0, reason: "sold_out", total_paise: total });
          continue;
        }
        const quoteId = "q_" + randomB64url(16);
        const quote: Quote = {
          room_type: opt.room_type, check_in: checkIn, check_out: checkOut, guests,
          nightly_rate_paise: opt.nightly_rate_paise, total_paise: total, session_ref: sessionRef,
          created_at: now, expires_at: now + QUOTE_TTL_MS, status: "open",
        };
        await txn.put(quoteKey(quoteId), quote);
        stats.quotes++;
        out.push({
          room_type: opt.room_type, available: true, remaining, quote_id: quoteId,
          expires_at: quote.expires_at, total_paise: total, nightly_rate_paise: opt.nightly_rate_paise,
        });
      }
      await txn.put("stats", stats);
      return { status: "ok", nights: nights.length, options: out };
    });
  }

  async book(input: unknown): Promise<Result> {
    const now = this.deps.now();
    let quoteId: string, guestName: string, code: string, sessionRef: string | null, replayOnly: boolean;
    let previousCodes: string[], issued: number | null;
    try {
      const o = asObject(input, ["quote_id", "guest_name", "verification_code", "previous_codes", "session_ref",
        "replay_only", "token_issued_ms"]);
      quoteId = reqString(o, "quote_id", QUOTE_ID_RE, 24);
      guestName = reqString(o, "guest_name", null, 60).trim();
      if (guestName.length < 2) throw new InputError("invalid guest_name");
      code = reqString(o, "verification_code", CODE_RE, 6);
      sessionRef = optRef(o, "session_ref");
      if (o.replay_only !== undefined && typeof o.replay_only !== "boolean") throw new InputError("invalid replay_only");
      replayOnly = o.replay_only === true;
      const prev = o.previous_codes ?? [];
      if (!Array.isArray(prev) || prev.length > 2 || !prev.every((c) => typeof c === "string" && CODE_RE.test(c))) {
        throw new InputError("invalid previous_codes");
      }
      previousCodes = prev as string[];
      issued = optIssued(o);
    } catch (e) {
      return invalid(e);
    }
    const pepper = this.pepper();

    return this.store.transaction(async (txn) => {
      const qKey = quoteKey(quoteId);
      const quote = await txn.get<Quote>(qKey);
      if (!quote || (quote.session_ref !== null && quote.session_ref !== sessionRef)) {
        return { status: "quote_not_found" };
      }
      const stats = await loadStats(txn);
      const fp = nameFingerprint(guestName);

      if (quote.status === "consumed") {
        const existing = quote.booking_ref ? await txn.get<Booking>(bkKey(quote.booking_ref)) : undefined;
        if (existing && quote.payload_fp === fp && existing.status === "confirmed") {
          stats.replays++;
          await txn.put("stats", stats);
          // Which offered code matches the stored hash: 0 = verification_code, i+1 = previous_codes[i],
          // -1 = none (the code key rotated and the old key is gone). Never returns or derives a code itself.
          const candidates = [code, ...previousCodes];
          const codeIndex = candidates.findIndex((c) => ctEqual(hmacHex(pepper, `${existing.code_salt}:${c}`), existing.code_hash));
          return { status: "confirmed", replayed: true, code_index: codeIndex, booking: publicView(existing) };
        }
        stats.conflicts++;
        await txn.put("stats", stats);
        return { status: "conflict", reason: existing?.status === "cancelled" ? "booking_cancelled" : "payload_mismatch" };
      }
      // A retry of a booking that already committed was answered above (idempotent replay). Anything else with a
      // token the caller declined is refused here, inside the transaction that would commit it.
      if (isRevoked(quote.declined_upto, issued)) return { status: "confirmation_revoked" };
      if (replayOnly) return { status: "booking_disabled" };
      if (now >= quote.expires_at) {
        stats.expired_quotes++;
        await txn.put("stats", stats);
        return { status: "quote_expired" };
      }

      const room = ROOMS[quote.room_type];
      const nights = nightsOf(quote.check_in, quote.check_out);
      const counts: number[] = [];
      for (const n of nights) {
        const c = (await txn.get<number>(invKey(quote.room_type, n))) ?? 0;
        if (c >= room.capacity) {
          stats.sold_out++;
          await txn.put("stats", stats);
          return { status: "sold_out" };
        }
        counts.push(c);
      }

      if (!(await takeRate(txn, "book", this.limits().book, now))) {
        stats.rate_limited++;
        await txn.put("stats", stats);
        return { status: "rate_limited" };
      }
      const reference = await uniqueReference(txn);
      if (reference === null) {
        // Not reachable in practice (1,000,000 references), but never a 500: nothing has been written except
        // the rate counter, so the booking simply did not happen.
        await txn.put("stats", stats);
        return { status: "reference_unavailable" };
      }
      const salt = randomHex(16);
      const booking: Booking = {
        reference, room_type: quote.room_type, check_in: quote.check_in, check_out: quote.check_out,
        nights: nights.length, guests: quote.guests, guest_name: guestName, total_paise: quote.total_paise,
        status: "confirmed", created_at: now, code_salt: salt, code_hash: hmacHex(pepper, `${salt}:${code}`),
        failed_attempts: 0, locked_until: 0, session_ref: sessionRef,
      };
      for (let i = 0; i < nights.length; i++) {
        await txn.put(invKey(quote.room_type, nights[i]!), counts[i]! + 1);
      }
      await txn.put(bkKey(reference), booking);
      await txn.put(qKey, { ...quote, status: "consumed", booking_ref: reference, payload_fp: fp, consumed_at: now });
      stats.bookings++;
      await txn.put("stats", stats);
      return { status: "confirmed", replayed: false, code_index: 0, booking: publicView(booking) };
    });
  }

  async lookup(input: unknown): Promise<Result> {
    return this.withVerifiedBooking(input, async (_txn, booking) => ({ status: "found", booking: publicView(booking) }));
  }

  async cancel(input: unknown): Promise<Result> {
    return this.withVerifiedBooking(input, async (txn, booking, now, stats, issued) => {
      if (booking.status === "cancelled") {
        return { status: "cancelled", already_cancelled: true, booking: publicView(booking) };
      }
      if (isRevoked(booking.cancel_declined_upto, issued)) return { status: "confirmation_revoked" };
      if (now >= cancelCutoffMs(booking.check_in)) {
        return { status: "not_cancellable", booking: publicView(booking) };
      }
      for (const n of nightsOf(booking.check_in, booking.check_out)) {
        const key = invKey(booking.room_type, n);
        const c = (await txn.get<number>(key)) ?? 0;
        if (c < 1) throw new Error(`inventory invariant violated at ${key}`); // aborts the transaction
        await txn.put(key, c - 1);
      }
      const cancelled: Booking = { ...booking, status: "cancelled", cancelled_at: now };
      await txn.put(bkKey(booking.reference), cancelled);
      stats.cancels++;
      await txn.put("stats", stats);
      return { status: "cancelled", already_cancelled: false, booking: publicView(cancelled) };
    }, true);
  }

  /**
   * Revoke a declined confirmation token (D-028). The API calls this only after verifying the token's MAC (so
   * the target and issue time are authentic and bound to this operation). Raises the target's watermark to the
   * token's issue time; never lowers it, so a repeated or older decline cannot affect a newer token. Idempotent.
   * A booking that already committed is left alone (`consumed`): a decline after success changes nothing.
   */
  async decline(input: unknown): Promise<Result> {
    let op: string, target: string, issued: number, sessionRef: string | null;
    try {
      const o = asObject(input, ["op", "quote_id", "reference", "session_ref", "token_issued_ms"]);
      op = reqString(o, "op", /^(book|cancel)$/, 6);
      target = op === "book" ? reqString(o, "quote_id", QUOTE_ID_RE, 24) : reqString(o, "reference", REF_RE, 8);
      sessionRef = optRef(o, "session_ref");
      const t = optIssued(o);
      if (t === null) throw new InputError("invalid token_issued_ms");
      issued = t;
    } catch (e) {
      return invalid(e);
    }
    return this.store.transaction(async (txn) => {
      if (op === "book") {
        const key = quoteKey(target);
        const quote = await txn.get<Quote>(key);
        if (!quote || (quote.session_ref !== null && quote.session_ref !== sessionRef)) return { status: "quote_not_found" };
        if (quote.status === "consumed") return { status: "consumed" };
        if (quote.declined_upto === undefined || issued > quote.declined_upto) {
          await txn.put(key, { ...quote, declined_upto: issued });
        }
        return { status: "declined" };
      }
      const key = bkKey(target);
      const booking = await txn.get<Booking>(key);
      if (!booking) return { status: "not_found" };
      if (booking.status === "cancelled") return { status: "cancelled" };
      if (booking.cancel_declined_upto === undefined || issued > booking.cancel_declined_upto) {
        await txn.put(key, { ...booking, cancel_declined_upto: issued });
      }
      return { status: "declined" };
    });
  }

  /** Verify reference + code with per-reference and per-caller attempt limits, then run `fn`
   * inside the same transaction. Unknown reference and wrong code both yield `not_found`. */
  private async withVerifiedBooking(
    input: unknown,
    fn: (txn: Txn, booking: Booking, now: number, stats: Stats, issued: number | null) => Promise<Result>,
    allowIssued = false,
  ): Promise<Result> {
    const now = this.deps.now();
    let reference: string, code: string, callerRef: string | null, issued: number | null = null;
    try {
      const o = asObject(input, allowIssued ? ["reference", "verification_code", "caller_ref", "token_issued_ms"]
        : ["reference", "verification_code", "caller_ref"]);
      reference = reqString(o, "reference", REF_RE, 8);
      code = reqString(o, "verification_code", CODE_RE, 6);
      callerRef = optRef(o, "caller_ref");
      if (allowIssued) issued = optIssued(o);
    } catch (e) {
      return invalid(e);
    }
    const pepper = this.pepper();

    return this.store.transaction(async (txn) => {
      const stats = await loadStats(txn);
      const aKey = callerRef ? attKey(callerRef) : null;
      const attempts = aKey ? await txn.get<CallerAttempts>(aKey) : undefined;
      if (attempts && attempts.locked_until > now) return { status: "locked" };
      const failKey = `rate/verify_fail/${Math.floor(now / HOUR_MS)}`;
      const failedThisHour = (await txn.get<number>(failKey)) ?? 0;
      if (failedThisHour >= this.verifyFailCap()) return { status: "locked" };

      const booking = await txn.get<Booking>(bkKey(reference));
      if (booking && booking.locked_until > now) return { status: "locked" };

      const good = booking !== undefined && ctEqual(hmacHex(pepper, `${booking.code_salt}:${code}`), booking.code_hash);
      if (good) {
        const fresh: Booking = booking.failed_attempts === 0 ? booking : { ...booking, failed_attempts: 0 };
        if (fresh !== booking) await txn.put(bkKey(reference), fresh);
        return fn(txn, fresh, now, stats, issued);
      }

      stats.failed_verifications++;
      await txn.put(failKey, failedThisHour + 1);
      if (failedThisHour === 0) await txn.delete(`rate/verify_fail/${Math.floor(now / HOUR_MS) - 2}`);
      let locked = false;
      if (booking) {
        const failures = booking.failed_attempts + 1;
        const lockNow = failures >= REF_LOCK_AFTER;
        await txn.put(bkKey(reference), {
          ...booking,
          failed_attempts: lockNow ? 0 : failures,
          locked_until: lockNow ? now + LOCK_MS : booking.locked_until,
        });
        if (lockNow) { locked = true; stats.lockouts++; }
      }
      if (aKey) {
        const base: CallerAttempts = attempts && now - attempts.window_start < CALLER_WINDOW_MS
          ? attempts : { failures: 0, window_start: now, locked_until: 0 };
        const failures = base.failures + 1;
        const lockNow = failures >= CALLER_LOCK_AFTER;
        await txn.put(aKey, lockNow
          ? { failures: 0, window_start: now, locked_until: now + LOCK_MS }
          : { ...base, failures });
        if (lockNow) { locked = true; stats.lockouts++; }
      }
      await txn.put("stats", stats);
      return { status: locked ? "locked" : "not_found" };
    });
  }

  async stats(): Promise<Result> {
    const stats = { ...EMPTY_STATS, ...((await this.store.get<Stats>("stats")) ?? {}) };
    return { status: "ok", ledger: LEDGER_NAME, stats };
  }

  async exportAll(): Promise<Result> {
    const bookings: PublicBooking[] = [];
    for await (const [, b] of iterate<Booking>(this.store, "bk/")) bookings.push(publicView(b));
    const inventory: Record<string, number> = {};
    for await (const [k, v] of iterate<number>(this.store, "inv/")) if (v > 0) inventory[k.slice(4)] = v;
    const stats = { ...EMPTY_STATS, ...((await this.store.get<Stats>("stats")) ?? {}) };
    return { status: "ok", ledger: LEDGER_NAME, bookings, inventory, stats };
  }

  async reset(input: unknown): Promise<Result> {
    try {
      const o = asObject(input, ["confirm"]);
      if (o.confirm !== "RESET") throw new InputError("confirm must be RESET");
    } catch (e) {
      return invalid(e);
    }
    await this.store.deleteAll();
    await this.store.put("meta", { reset_at: this.deps.now(), version: 1 });
    return { status: "ok", reset: true };
  }

  /** Remove expired open quotes and old consumed quotes, PURGE_BATCH at a time, resuming from a cursor. */
  private async purge(txn: Txn, now: number): Promise<void> {
    const cursor = await txn.get<string>("purge/cursor");
    const page = await txn.list<Quote>({ prefix: "quote/", startAfter: cursor, limit: PURGE_BATCH });
    let last: string | undefined;
    for (const [key, q] of page) {
      last = key;
      const expiredOpen = q.status === "open" && now >= q.expires_at;
      const oldConsumed = q.status === "consumed" && now - (q.consumed_at ?? q.created_at) > CONSUMED_QUOTE_RETENTION_MS;
      if (expiredOpen || oldConsumed) await txn.delete(key);
    }
    if (page.size < PURGE_BATCH) await txn.delete("purge/cursor");
    else if (last) await txn.put("purge/cursor", last);
  }
}

/** A new six-digit numeric reference (leading zeros kept: it is a string), unique among stored bookings. Runs
 * inside the booking transaction, so the existence check and the write cannot interleave with another booking.
 * Returns null if every attempt collided (reference space effectively exhausted). */
export async function uniqueReference(txn: Txn, random: () => string = () => randomFromAlphabet("0123456789", REF_DIGITS)): Promise<string | null> {
  for (let i = 0; i < REF_ALLOC_ATTEMPTS; i++) {
    const ref = random();
    if ((await txn.get(bkKey(ref))) === undefined) return ref;
  }
  return null;
}

async function* iterate<T>(store: Store, prefix: string): AsyncGenerator<[string, T]> {
  let startAfter: string | undefined;
  for (;;) {
    const page = await store.list<T>({ prefix, startAfter, limit: 1000 });
    for (const entry of page) yield entry;
    if (page.size < 1000) return;
    startAfter = [...page.keys()].at(-1);
  }
}
