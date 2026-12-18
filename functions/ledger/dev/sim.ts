/**
 * LOCAL SIMULATION ONLY — not the Telnyx runtime.
 *
 * Models the documented actor semantics so the ledger can be tested without the platform:
 *  - values are copied on put/get (like the storage codec), so no shared references;
 *  - `transaction()` stages writes and applies them only if the callback resolves;
 *  - `SimActorHost` serializes method calls per actor (one call at a time), and can be
 *    switched off to show what goes wrong without serialization (negative control);
 *  - "recycle" = a new host and new core over the same storage (in-memory state discarded).
 * Results from this module are local-simulation evidence only; platform behavior is validated separately.
 */
import { LedgerCore } from "../src/core.ts";
import type { CoreDeps } from "../src/core.ts";
import type { LedgerApi, Result, Store, Txn } from "../src/types.ts";

const DELETED = Symbol("deleted");

export class SimStorage implements Store {
  readonly data = new Map<string, unknown>();
  /** Fault injection: throw inside the next transaction after this many staged puts. */
  faultAfterPuts: number | null = null;
  commits = 0;

  async get<T>(key: string): Promise<T | undefined> {
    return this.data.has(key) ? (structuredClone(this.data.get(key)) as T) : undefined;
  }

  async put<T>(key: string, value: T): Promise<void> {
    this.data.set(key, structuredClone(value));
  }

  async delete(key: string): Promise<boolean> {
    return this.data.delete(key);
  }

  async list<T>(o: { prefix?: string; startAfter?: string; limit?: number } = {}): Promise<Map<string, T>> {
    return listFrom<T>(this.data, o);
  }

  async deleteAll(): Promise<void> {
    this.data.clear();
  }

  async transaction<T>(fn: (txn: Txn) => Promise<T>): Promise<T> {
    const staged = new Map<string, unknown>();
    let puts = 0;
    const fault = this.faultAfterPuts;
    this.faultAfterPuts = null;
    const view = (): Map<string, unknown> => {
      const merged = new Map(this.data);
      for (const [k, v] of staged) v === DELETED ? merged.delete(k) : merged.set(k, v);
      return merged;
    };
    const txn: Txn = {
      get: async <V>(key: string) => {
        if (staged.has(key)) {
          const v = staged.get(key);
          return v === DELETED ? undefined : (structuredClone(v) as V);
        }
        return this.get<V>(key);
      },
      put: async (key, value) => {
        if (fault !== null && ++puts > fault) throw new Error("simulated crash during transaction");
        staged.set(key, structuredClone(value));
      },
      delete: async (key) => {
        const existed = (await txn.get(key)) !== undefined;
        staged.set(key, DELETED);
        return existed;
      },
      list: async <V>(o?: { prefix?: string; startAfter?: string; limit?: number }) => listFrom<V>(view(), o ?? {}),
    };
    const result = await fn(txn); // throws → staged writes discarded
    for (const [k, v] of staged) v === DELETED ? this.data.delete(k) : this.data.set(k, v);
    this.commits++;
    return result;
  }
}

function listFrom<T>(data: Map<string, unknown>, o: { prefix?: string; startAfter?: string; limit?: number }): Map<string, T> {
  const keys = [...data.keys()]
    .filter((k) => (!o.prefix || k.startsWith(o.prefix)) && (!o.startAfter || k > o.startAfter))
    .sort()
    .slice(0, Math.min(o.limit ?? 128, 1000));
  return new Map(keys.map((k) => [k, structuredClone(data.get(k)) as T]));
}

export class SimActorHost {
  private queue: Promise<unknown> = Promise.resolve();
  readonly storage: SimStorage;
  readonly deps: CoreDeps;
  readonly serialize: boolean;

  constructor(storage: SimStorage, deps: CoreDeps, opts: { serialize?: boolean } = {}) {
    this.storage = storage;
    this.deps = deps;
    this.serialize = opts.serialize ?? true;
  }

  private call(fn: (core: LedgerCore) => Promise<Result>): Promise<Result> {
    const run = () => fn(new LedgerCore(this.storage, this.deps));
    if (!this.serialize) return run();
    const next = this.queue.then(run, run);
    this.queue = next.catch(() => undefined);
    return next;
  }

  /** A fresh host over the same storage: in-memory state is gone, persisted state remains. */
  recycle(): SimActorHost {
    return new SimActorHost(this.storage, this.deps, { serialize: this.serialize });
  }

  api(): LedgerApi {
    return {
      ping: () => this.call((c) => c.ping()),
      quote: (i) => this.call((c) => c.quote(i)),
      previewQuote: (i) => this.call((c) => c.previewQuote(i)),
      book: (i) => this.call((c) => c.book(i)),
      lookup: (i) => this.call((c) => c.lookup(i)),
      cancel: (i) => this.call((c) => c.cancel(i)),
      decline: (i) => this.call((c) => c.decline(i)),
      stats: () => this.call((c) => c.stats()),
      exportAll: () => this.call((c) => c.exportAll()),
      reset: (i) => this.call((c) => c.reset(i)),
    };
  }
}
