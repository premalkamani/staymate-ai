"""Run the whole stack locally: ledger dev server (Node, simulated actor runtime) + staymate-api (uvicorn,
in-memory KV seeded with booking enabled). For demos, smoke tests and the race script — not platform evidence.

    python scripts/local_stack.py            # api on :8000, ledger on :8787
Prints the generated local secrets' *names* only; the MCP bearer for local use is `local-static-token-not-for-production`.
"""

from __future__ import annotations

import os
import secrets
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "functions" / "api"))


def main() -> int:
    import uvicorn

    from function.staymate.app import App
    from function.staymate.catalog import DEFAULT_HOTEL_INFO
    from function.staymate.config import Settings
    from function.staymate.kv import MemoryKV

    P = "STAYMATE_CC_"
    hmac_key = os.environ.get(P + "LEDGER_HMAC_KEY") or secrets.token_urlsafe(32)
    env = {**os.environ, "PORT": "8787", P + "LEDGER_HMAC_KEY": hmac_key,
           P + "LEDGER_ADMIN_KEY": os.environ.get(P + "LEDGER_ADMIN_KEY") or secrets.token_urlsafe(32),
           P + "VERIFICATION_PEPPER": os.environ.get(P + "VERIFICATION_PEPPER") or secrets.token_urlsafe(32)}
    ledger = subprocess.Popen(["node", "dev/server.ts"], cwd=ROOT / "functions" / "ledger", env=env)
    settings = Settings(ledger_url="http://127.0.0.1:8787", ledger_hmac_key=hmac_key.encode(),
                        code_derivation_key=secrets.token_bytes(32), caller_hash_key=secrets.token_bytes(32),
                        mcp_static_token="local-static-token-not-for-production", dv_signature_mode="off",
                        front_desk_number="+91 80 0000 0000")
    kv = MemoryKV({"config/flags": {"booking_enabled": True, "version": 1}, "hotel/info": DEFAULT_HOTEL_INFO})
    print("local stack: api http://127.0.0.1:8000  ledger http://127.0.0.1:8787 (simulated actor runtime)")
    print("export STAYMATE_CC_LEDGER_HMAC_KEY to use scripts/race.py --ledger-url; "
          "MCP bearer: local-static-token-not-for-production")
    # SIGTERM must also stop the child ledger process (it was left orphaned once — docs/DEBUGLOG.md #6).
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        uvicorn.run(App(settings=settings, kv=kv), host="127.0.0.1", port=8000, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        ledger.terminate()
        try:
            ledger.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ledger.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
