import { SimActorHost, SimStorage } from "../dev/sim.ts";
import type { LedgerApi, Result } from "../src/types.ts";

export const PEPPER = "test-pepper";
/** 2026-12-11 11:30 IST */
export const T0 = Date.UTC(2026, 11, 11, 6, 0, 0);

export interface World {
  storage: SimStorage;
  host: SimActorHost;
  api: LedgerApi;
  clock: { now: number };
}

export function world(opts: { serialize?: boolean; rateLimits?: { quote: number; book: number };
  verifyFailCap?: number } = {}): World {
  const storage = new SimStorage();
  const clock = { now: T0 };
  const host = new SimActorHost(storage, { now: () => clock.now, pepper: PEPPER, rateLimits: opts.rateLimits,
    verifyFailCap: opts.verifyFailCap }, opts);
  return { storage, host, api: host.api(), clock };
}

export const RATES = { standard: 250_000, deluxe: 400_000, suite: 650_000 } as const;

export function quoteReq(over: Record<string, unknown> = {}, rooms: (keyof typeof RATES)[] = ["suite"]) {
  return {
    check_in: "2026-12-18",
    check_out: "2026-12-20",
    guests: 2,
    session_ref: null,
    options: rooms.map((r) => ({ room_type: r, nightly_rate_paise: RATES[r] })),
    ...over,
  };
}

export async function quoteId(api: LedgerApi, over: Record<string, unknown> = {}, room: keyof typeof RATES = "suite"): Promise<string> {
  const r = await api.quote(quoteReq(over, [room]));
  const opt = (r.options as Record<string, unknown>[])[0]!;
  if (!opt.available) throw new Error(`no availability: ${JSON.stringify(r)}`);
  return opt.quote_id as string;
}

export function bookReq(qid: string, over: Record<string, unknown> = {}) {
  return { quote_id: qid, guest_name: "Priya Sharma", verification_code: "123456", session_ref: null, ...over };
}

export async function bookOk(api: LedgerApi, over: Record<string, unknown> = {}, room: keyof typeof RATES = "suite"): Promise<Result & { booking: Record<string, unknown> }> {
  const qid = await quoteId(api, over, room);
  const r = await api.book(bookReq(qid));
  if (r.status !== "confirmed") throw new Error(`expected confirmed: ${JSON.stringify(r)}`);
  return r as Result & { booking: Record<string, unknown> };
}

export function inventory(storage: SimStorage): Record<string, unknown> {
  return Object.fromEntries([...storage.data].filter(([k]) => k.startsWith("inv/")));
}

export function snapshot(storage: SimStorage): string {
  return JSON.stringify([...storage.data].sort(([a], [b]) => a.localeCompare(b)));
}
