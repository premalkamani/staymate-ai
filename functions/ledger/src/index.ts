/**
 * staymate-ledger entry point: exports the actor class and the HTTP handler.
 * Entry shape follows the CLI actor scaffold (docs/VALIDATION.md V3); confirm with
 * `telnyx-edge dev` before the first ship (SPEC §13 P3).
 */
import type { ActorNamespace } from "@telnyx/edge-runtime";
import { bridgeConfigFromEnv, handleBridge } from "./bridge.ts";
import { LEDGER_NAME } from "./core.ts";
import { HotelLedger } from "./hotel-ledger.ts";
import type { LedgerApi } from "./types.ts";

export { HotelLedger };

export interface LedgerEnv {
  HOTEL_LEDGER: ActorNamespace<HotelLedger>;
}

export default {
  async fetch(req: Request, env: LedgerEnv): Promise<Response> {
    const stub: LedgerApi = env.HOTEL_LEDGER.idFromName(LEDGER_NAME);
    return handleBridge(req, stub, bridgeConfigFromEnv(process.env));
  },
};
