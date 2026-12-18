import { StatefulActor } from "@telnyx/edge-runtime";
import type { ActorStorage, Secrets } from "@telnyx/edge-runtime";
import { ENV_PREFIX, LedgerCore } from "./core.ts";
import type { Result, Store } from "./types.ts";

/**
 * `[[secrets]]` handle for the verification-code pepper (functions/ledger/telnyx.toml). Actors run in their own
 * runtime: project secrets reach the function's fetch handler as process.env, but not the actor (live
 * 2026-12-15: book failed with "STAYMATE_CC_VERIFICATION_PEPPER is not configured"). The documented way for an
 * actor is `this.env.SECRETS.get(handle)` (docs/DEBUGLOG.md #23).
 */
export const PEPPER_SECRET_HANDLE = "VERIFICATION_PEPPER";

/** Adapter from the platform's ActorStorage to the core's Store interface. */
export function storeFrom(storage: ActorStorage): Store {
  return {
    get: (k) => storage.get(k),
    put: (k, v) => storage.put(k, v),
    delete: (k) => storage.delete(k),
    list: (o) => storage.list(o),
    deleteAll: () => storage.deleteAll(),
    transaction: (fn) => storage.transaction((txn) => fn(txn)),
  };
}

/**
 * Pepper source: process.env first (local dev server and tests), then the `[[secrets]]` binding (deployed actor
 * runtime). The value is cached in memory only for the life of the actor instance; it is never stored or logged.
 */
export async function readPepper(processEnv: Record<string, string | undefined>,
                                 secrets: Secrets | undefined): Promise<string | undefined> {
  const local = processEnv[`${ENV_PREFIX}VERIFICATION_PEPPER`];
  if (local) return local;
  if (!secrets) return undefined;
  return await secrets.get(PEPPER_SECRET_HANDLE);
}

/**
 * One instance per hotel (`idFromName("staymate-grand")`). Public async methods are the RPC
 * surface; each builds a fresh core over persistent storage, so nothing depends on in-memory
 * state surviving eviction. Only book/lookup/cancel need the pepper, so only they read the secret.
 */
export class HotelLedger extends StatefulActor {
  private _pepper: string | undefined;

  private _core(pepper?: string): LedgerCore {
    return new LedgerCore(storeFrom(this.ctx.storage), { now: () => Date.now(), pepper });
  }

  private async _peppered(): Promise<LedgerCore> {
    if (!this._pepper) {
      this._pepper = await readPepper(process.env, (this.env as { SECRETS?: Secrets }).SECRETS);
    }
    return this._core(this._pepper);
  }

  async ping(): Promise<Result> { return this._core().ping(); }
  async quote(input: unknown): Promise<Result> { return this._core().quote(input); }
  async previewQuote(input: unknown): Promise<Result> { return this._core().previewQuote(input); }
  async book(input: unknown): Promise<Result> { return (await this._peppered()).book(input); }
  async lookup(input: unknown): Promise<Result> { return (await this._peppered()).lookup(input); }
  async cancel(input: unknown): Promise<Result> { return (await this._peppered()).cancel(input); }
  async decline(input: unknown): Promise<Result> { return this._core().decline(input); }
  async stats(): Promise<Result> { return this._core().stats(); }
  async exportAll(): Promise<Result> { return this._core().exportAll(); }
  async reset(input: unknown): Promise<Result> { return this._core().reset(input); }
}
