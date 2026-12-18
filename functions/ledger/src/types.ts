/** Storage surface the ledger core needs. Implemented by the actor's `ctx.storage`
 * on the platform and by `dev/sim.ts` locally. */
export interface Txn {
  get<T = unknown>(key: string): Promise<T | undefined>;
  put<T = unknown>(key: string, value: T): Promise<void>;
  delete(key: string): Promise<boolean>;
  list<T = unknown>(options?: { prefix?: string; startAfter?: string; limit?: number }): Promise<Map<string, T>>;
}

export interface Store extends Txn {
  transaction<T>(fn: (txn: Txn) => Promise<T>): Promise<T>;
  deleteAll(): Promise<void>;
}

export type RoomCode = "standard" | "deluxe" | "suite";

export interface Quote {
  room_type: RoomCode;
  check_in: string;
  check_out: string;
  guests: number;
  nightly_rate_paise: number;
  total_paise: number;
  session_ref: string | null;
  created_at: number;
  expires_at: number;
  status: "open" | "consumed";
  booking_ref?: string;
  payload_fp?: string;
  consumed_at?: number;
  /** D-028: confirmation tokens issued at or before this time (ms) were declined and are revoked. */
  declined_upto?: number;
}

export interface Booking {
  reference: string;
  room_type: RoomCode;
  check_in: string;
  check_out: string;
  nights: number;
  guests: number;
  guest_name: string;
  total_paise: number;
  status: "confirmed" | "cancelled";
  created_at: number;
  cancelled_at?: number;
  code_salt: string;
  code_hash: string;
  failed_attempts: number;
  locked_until: number;
  session_ref: string | null;
  /** D-028: cancellation tokens issued at or before this time (ms) were declined and are revoked. */
  cancel_declined_upto?: number;
}

export type PublicBooking = Omit<Booking, "code_salt" | "code_hash" | "failed_attempts" | "locked_until" | "session_ref"
  | "cancel_declined_upto">;

export interface CallerAttempts {
  failures: number;
  window_start: number;
  locked_until: number;
}

export interface Stats {
  quotes: number;
  bookings: number;
  replays: number;
  conflicts: number;
  sold_out: number;
  expired_quotes: number;
  cancels: number;
  failed_verifications: number;
  lockouts: number;
  rate_limited: number;
}

export type Result = { status: string; [k: string]: unknown };

/** Methods reachable through the bridge (actor RPC surface). */
export interface LedgerApi {
  ping(): Promise<Result>;
  quote(input: unknown): Promise<Result>;
  previewQuote(input: unknown): Promise<Result>;
  book(input: unknown): Promise<Result>;
  lookup(input: unknown): Promise<Result>;
  cancel(input: unknown): Promise<Result>;
  decline(input: unknown): Promise<Result>;
  stats(): Promise<Result>;
  exportAll(): Promise<Result>;
  reset(input: unknown): Promise<Result>;
}
