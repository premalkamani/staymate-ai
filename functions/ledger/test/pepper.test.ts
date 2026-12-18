// Pepper source: process.env first (local dev server and tests), then the [[secrets]] binding
// (deployed actor runtime).
import assert from "node:assert/strict";
import { test } from "node:test";
import { PEPPER_SECRET_HANDLE, readPepper } from "../src/hotel-ledger.ts";

function fakeSecrets(values: Record<string, string>) {
  const calls: string[] = [];
  return {
    calls,
    secrets: {
      async get(handle: string): Promise<string> {
        calls.push(handle);
        const v = values[handle];
        if (v === undefined) throw new Error(`env.SECRETS.get("${handle}") failed: HTTP 404`);
        return v;
      },
    },
  };
}

test("process.env pepper wins (local dev server and tests); secrets are not read", async () => {
  const f = fakeSecrets({ [PEPPER_SECRET_HANDLE]: "from-secrets" });
  assert.equal(await readPepper({ STAYMATE_CC_VERIFICATION_PEPPER: "from-env" }, f.secrets), "from-env");
  assert.deepEqual(f.calls, []);
});

test("deployed actor: no process.env pepper, read from the [[secrets]] binding", async () => {
  const f = fakeSecrets({ [PEPPER_SECRET_HANDLE]: "from-secrets" });
  assert.equal(await readPepper({}, f.secrets), "from-secrets");
  assert.deepEqual(f.calls, ["VERIFICATION_PEPPER"]);
});

test("no source: undefined, so the core reports 'not configured' (never a silent empty pepper)", async () => {
  assert.equal(await readPepper({}, undefined), undefined);
});

test("a failing secrets read surfaces its error (bridge answers 500, caller treats it as ambiguous)", async () => {
  const f = fakeSecrets({});
  await assert.rejects(readPepper({}, f.secrets), /SECRETS\.get\("VERIFICATION_PEPPER"\) failed/);
});

test("manifest declares the [[secrets]] handle the actor reads", async () => {
  const { readFile } = await import("node:fs/promises");
  const toml = await readFile(new URL("../telnyx.toml", import.meta.url), "utf8");
  assert.match(toml, /\[\[secrets\]\]\s*\nbinding\s*=\s*"VERIFICATION_PEPPER"\s*\nname\s*=\s*"STAYMATE_CC_VERIFICATION_PEPPER"/);
});
