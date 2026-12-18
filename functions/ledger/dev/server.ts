/**
 * LOCAL DEV SERVER — runs the real bridge + ledger core over the simulated actor runtime
 * (dev/sim.ts). Used by Python integration tests and scripts/race.py against localhost.
 *
 *   STAYMATE_CC_LEDGER_HMAC_KEY=… STAYMATE_CC_LEDGER_ADMIN_KEY=… STAYMATE_CC_VERIFICATION_PEPPER=… PORT=8787 node dev/server.ts
 *
 * SIM_CLOCK_OFFSET_MS shifts the ledger clock (tests of expiry/cut-offs).
 */
import { createServer } from "node:http";
import { bridgeConfigFromEnv, handleBridge } from "../src/bridge.ts";
import { ENV_PREFIX } from "../src/core.ts";
import { SimActorHost, SimStorage } from "./sim.ts";

const env = process.env;
for (const name of ["LEDGER_HMAC_KEY", "LEDGER_ADMIN_KEY", "VERIFICATION_PEPPER"].map((n) => ENV_PREFIX + n)) {
  if (!env[name]) {
    console.error(`${name} must be set`);
    process.exit(2);
  }
}
const offset = Number(env.SIM_CLOCK_OFFSET_MS ?? 0);
const now = () => Date.now() + offset;
const host = new SimActorHost(new SimStorage(), { now, pepper: env[`${ENV_PREFIX}VERIFICATION_PEPPER`] });
const cfg = { ...bridgeConfigFromEnv(env), now, log: env.QUIET ? () => {} : bridgeConfigFromEnv(env).log };
const api = host.api();

const server = createServer(async (req, res) => {
  const chunks: Buffer[] = [];
  for await (const c of req) chunks.push(c as Buffer);
  const body = Buffer.concat(chunks);
  const request = new Request(`http://127.0.0.1${req.url ?? "/"}`, {
    method: req.method,
    headers: req.headers as Record<string, string>,
    body: req.method === "GET" || req.method === "HEAD" ? undefined : body,
  });
  const response = await handleBridge(request, api, cfg);
  res.writeHead(response.status, Object.fromEntries(response.headers));
  res.end(Buffer.from(await response.arrayBuffer()));
});

const port = Number(env.PORT ?? 8787);
server.listen(port, "127.0.0.1", () => {
  console.log(JSON.stringify({ event: "sim_ledger_listening", port, simulated: true }));
});
