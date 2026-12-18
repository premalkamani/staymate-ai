"""Print fresh random values for the generated secrets in .env.example (local only; nothing is sent anywhere).

    python scripts/gen_secrets.py >> .env      # .env is git-ignored; review it, never commit it

Each value has a single purpose and is 256 bits of entropy (32 random bytes). MCP_ENC_KEY is 32 bytes,
base64url, as required for encrypted dynamic variables (only used if per-call auth is enabled later).
"""

import base64
import secrets

P = "STAYMATE_CC_"
for name in ("LEDGER_HMAC_KEY", "LEDGER_ADMIN_KEY", "VERIFICATION_PEPPER", "CODE_DERIVATION_KEY",
             "CALLER_HASH_KEY", "MCP_STATIC_TOKEN"):
    print(f"{P}{name}={secrets.token_urlsafe(32)}")
print(f"# per-call auth (future enhancement, MCP_AUTH_MODE=per_call|both only):")
print(f"# {P}MCP_TOKEN_KEY={secrets.token_urlsafe(32)}")
print(f"# {P}MCP_ENC_KEY=" + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode())
