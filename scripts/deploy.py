"""Deploy the two Edge Functions (staymate-cc-ledger, staymate-cc-api) — DRY RUN by default.

    set -a; . ./.env; set +a                 # your filled-in copy of .env.example (never committed)
    python scripts/deploy.py                 # validate everything and print the plan; changes nothing
    python scripts/deploy.py --live          # owner-approved only: creates/updates billable resources

Order (each later step needs a value resolved by an earlier one):
  0 preflight   CLI present + authenticated, every input validated, actor-type / function-name collisions
  1 kv          reuse or create KV namespace `staymate-cc-kv`, wait until provisioned → KV_NAMESPACE_ID
  2 secrets     ledger secrets (STAYMATE_CC_ prefix)
  3 ledger      create the function once (`new-func`, gives func_id) → ship functions/ledger → URL → /health
  4 secrets     api secrets, including the resolved LEDGER_URL and KV_NAMESPACE_ID
  5 api         create the function once → ship functions/api → resolve its URL → /health, then /ready green
  6 seed        KV `hotel/info` and `config/flags` with booking DISABLED (enable after the live checks)

Resumable: resolved ids/URLs and completed steps are kept in .deploy/state.json (git-ignored). A plain re-run
skips finished steps (resume after a failure). It does NOT apply changed code or secrets to a finished deployment.
For that use `--from-step <step>`, which runs that step and every later one (always ending with `seed`, which
resets booking to disabled) and skips preflight. A secrets step uploads a value only when it differs from what
this script last uploaded (SHA-256 fingerprint; the value is never stored or printed). See docs/DEPLOYMENT.md
"Re-running after a change".
Function identity (CLI v0.8.0): `ship` needs `[edge_compute] func_id/func_name` in the manifest and cannot
create a function. The first run creates each function with `telnyx-edge new-func` inside .deploy/newfunc/
(scaffold discarded), stores the id in state as `func_ids`, and writes the [edge_compute] block into
functions/ledger/telnyx.toml and functions/api/func.toml. Override: STAYMATE_CC_LEDGER_FUNC_ID / _API_FUNC_ID.
Python dependencies are resolved locally by the CLI with `uv`, so `uv` must be installed (preflight checks).
Limitation: `telnyx-edge secrets add <key> <value>` (CLI v0.8.0) takes the value as a process argument,
visible to other local users via the process table while it runs — deploy from a single-user machine.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = ROOT / ".deploy" / "state.json"
P = "STAYMATE_CC_"
KV_NAME = "staymate-cc-kv"
LEDGER_FUNC = "staymate-cc-ledger"
API_FUNC = "staymate-cc-api"
ACTOR_TYPE = "HotelLedger"
STEPS = ["preflight", "kv", "ledger_secrets", "ledger", "api_secrets", "api", "seed"]

LEDGER_SECRETS = ["LEDGER_HMAC_KEY", "LEDGER_ADMIN_KEY", "VERIFICATION_PEPPER"]
API_SECRETS = ["LEDGER_HMAC_KEY", "CODE_DERIVATION_KEY", "CALLER_HASH_KEY", "MCP_STATIC_TOKEN", "MCP_AUTH_MODE",
               "DV_SIGNATURE_MODE", "TELNYX_PUBLIC_KEY", "FRONT_DESK_NUMBER", "DV_DEADLINE_MS"]
# Optional tuning: uploaded only when set; the API defaults are 6 s minimum age, 180 s token lifetime.
OPTIONAL_API_SECRETS = ["CODE_DERIVATION_KEY_PREVIOUS", "MCP_TOKEN_KEY", "MCP_ENC_KEY", "CONFIRM_MIN_AGE_S",
                        "CONFIRM_BOOK_TTL_S", "CONFIRM_CANCEL_TTL_S"]
RESOLVED_API_SECRETS = ["LEDGER_URL", "KV_NAMESPACE_ID"]
HIGH_ENTROPY = {"LEDGER_HMAC_KEY", "LEDGER_ADMIN_KEY", "VERIFICATION_PEPPER", "CODE_DERIVATION_KEY",
                "CODE_DERIVATION_KEY_PREVIOUS", "CALLER_HASH_KEY", "MCP_STATIC_TOKEN", "MCP_TOKEN_KEY"}
# The webhook's whole-request deadline must leave network margin inside the assistant's
# dynamic_variables_webhook_timeout_ms (scripts/assistant_config.py).
DV_WEBHOOK_TIMEOUT_MS = 4000
DV_DEADLINE_MIN_MS = 500
DV_DEADLINE_MARGIN_MS = 300
PLACEHOLDER = re.compile(r"^$|^<.*>$|\$\{|x{4,}|changeme|change-me|todo|placeholder|example|your[-_ ]", re.I)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
URL = re.compile(r"https://[A-Za-z0-9.-]+(?:\.[A-Za-z]{2,})(?::\d+)?")
# Function directories, their manifests and the `new-func` command that creates each function (CLI v0.8.0).
FUNCTION_DIRS = {LEDGER_FUNC: ROOT / "functions" / "ledger", API_FUNC: ROOT / "functions" / "api"}
MANIFEST = {LEDGER_FUNC: "telnyx.toml", API_FUNC: "func.toml"}
NEW_FUNC = {LEDGER_FUNC: ["new-func", "--actor", "--name", LEDGER_FUNC],
            API_FUNC: ["new-func", "--language", "python", "--name", API_FUNC]}
FUNC_ID_ENV = {LEDGER_FUNC: "LEDGER_FUNC_ID", API_FUNC: "API_FUNC_ID"}
NEWFUNC_DIR = ROOT / ".deploy" / "newfunc"
SHIP_TIMEOUT = "20m"                     # below run_cli's 30-minute subprocess timeout
EDGE_BLOCK = re.compile(r"(?m)^\[edge_compute\][ \t]*\n((?:[ \t]*[A-Za-z_]+[ \t]*=.*(?:\n|$))*)")
TOML_STR = r'^[ \t]*{}[ \t]*=[ \t]*"([^"]*)"'

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def run_cli(args: list[str], cwd: Path | None = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(args, capture_output=True, text=True, timeout=1800, cwd=cwd, stdin=subprocess.DEVNULL)


@dataclass
class Plan:
    live: bool
    env: Mapping[str, str]
    runner: Runner
    state: dict = field(default_factory=dict)
    out: Callable[[str], None] = print

    # ------------------------------------------------------------------ helpers
    def cli(self, *args: str, secret: bool = False, check: bool = True, cwd: Path | None = None) -> str:
        shown = " ".join(args[:3] + ("****",)) if secret else " ".join(args)
        where = f"   (in {rel(cwd)})" if cwd else ""
        if not self.live:
            self.out(f"[dry-run] telnyx-edge {shown}{where}")
            return ""
        self.out(f"+ telnyx-edge {shown}{where}")
        r = self.runner(["telnyx-edge", *args], cwd=cwd) if cwd else self.runner(["telnyx-edge", *args])
        if check and r.returncode != 0:
            raise DeployError(f"telnyx-edge {args[0]} failed (exit {r.returncode}): {r.stderr.strip()[:400]}")
        return r.stdout

    def save(self) -> None:
        if self.live:
            STATE_FILE.parent.mkdir(exist_ok=True)
            STATE_FILE.write_text(json.dumps(self.state, indent=2) + "\n")

    def done(self, step: str) -> None:
        self.state.setdefault("done", [])
        if step not in self.state["done"]:
            self.state["done"].append(step)
        self.save()


class DeployError(RuntimeError):
    pass


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------- validation (no side effects)

def validate(env: Mapping[str, str]) -> list[str]:
    """All problems with the inputs, by name only (values are never echoed)."""
    problems: list[str] = []
    mode = env.get(P + "MCP_AUTH_MODE", "")
    sig = env.get(P + "DV_SIGNATURE_MODE", "")
    required = set(LEDGER_SECRETS + API_SECRETS)
    if sig == "off":
        required.discard("TELNYX_PUBLIC_KEY")
    if mode in ("per_call", "both"):
        required |= {"MCP_TOKEN_KEY", "MCP_ENC_KEY"}
    for name in sorted(required):
        if PLACEHOLDER.search(env.get(P + name, "") or ""):
            problems.append(f"{P}{name}: unset or placeholder")
    if mode and mode not in ("static", "per_call", "both"):
        problems.append(f"{P}MCP_AUTH_MODE: must be static (initial deployment), per_call or both")
    if sig and sig not in ("enforce", "off"):
        problems.append(f"{P}DV_SIGNATURE_MODE: must be enforce or off")
    if sig == "off":
        problems.append(f"{P}DV_SIGNATURE_MODE=off: webhook signatures would not be verified (allowed only "
                        "temporarily, until the signature header names are confirmed live; pass "
                        "--allow-unsigned-dv to accept)")
    for name in sorted(HIGH_ENTROPY):
        v = env.get(P + name, "")
        if v and not PLACEHOLDER.search(v) and len(v) < 32:
            problems.append(f"{P}{name}: shorter than 32 characters (use scripts/gen_secrets.py)")
    keys = [env.get(P + n, "") for n in sorted(HIGH_ENTROPY) if env.get(P + n)]
    if len(keys) != len(set(keys)):
        problems.append("secret values must all be different (each key has a single purpose)")
    fd = env.get(P + "FRONT_DESK_NUMBER", "")
    if fd and not PLACEHOLDER.search(fd) and not re.fullmatch(r"\+\d{8,15}", fd):
        problems.append(f"{P}FRONT_DESK_NUMBER: must be E.164, e.g. +918012345678")
    dl = env.get(P + "DV_DEADLINE_MS", "")
    if dl and not PLACEHOLDER.search(dl):
        hi = DV_WEBHOOK_TIMEOUT_MS - DV_DEADLINE_MARGIN_MS
        if not (dl.isdigit() and DV_DEADLINE_MIN_MS <= int(dl) <= hi):
            problems.append(f"{P}DV_DEADLINE_MS: must be an integer from {DV_DEADLINE_MIN_MS} to {hi} (ms; the "
                            f"assistant's webhook timeout is {DV_WEBHOOK_TIMEOUT_MS} ms)")
    pk = env.get(P + "TELNYX_PUBLIC_KEY", "")
    if pk and not PLACEHOLDER.search(pk):
        try:
            if len(base64.b64decode(pk, validate=True)) != 32:
                raise ValueError
        except ValueError:
            problems.append(f"{P}TELNYX_PUBLIC_KEY: must be the base64 Ed25519 public key (32 bytes)")
    enc = env.get(P + "MCP_ENC_KEY", "")
    if enc and not PLACEHOLDER.search(enc):
        try:
            if len(base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))) != 32:
                raise ValueError
        except ValueError:
            problems.append(f"{P}MCP_ENC_KEY: must be 32 bytes, base64url")
    for name in RESOLVED_API_SECRETS:     # optional overrides; if given they must be real
        v = env.get(P + name)
        if v is not None and PLACEHOLDER.search(v):
            problems.append(f"{P}{name}: placeholder value (leave it unset to resolve it automatically)")
    return problems


# ---------------------------------------------------------------------- manifests (CLI v0.8.0)

def rel(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def toml_str(text: str, key: str) -> str | None:
    m = re.search(TOML_STR.format(re.escape(key)), text, re.M)
    return m.group(1) if m else None


def manifest_func_id(text: str) -> str | None:
    block = EDGE_BLOCK.search(text)
    return toml_str(block.group(1), "func_id") if block else None


def with_edge_block(text: str, func: str, func_id: str) -> str:
    """Set [edge_compute] func_id/func_name, keeping every other line (comments, other tables) unchanged."""
    block = f'[edge_compute]\nfunc_id = "{func_id}"\nfunc_name = "{func}"\n'
    m = EDGE_BLOCK.search(text)
    if m:
        return text[:m.start()] + block + text[m.end():]
    return text.rstrip("\n") + "\n\n" + block


def manifest_problems() -> list[str]:
    """Static checks of both manifests against what `ship` (CLI v0.8.0) enforces."""
    problems = []
    ledger = (FUNCTION_DIRS[LEDGER_FUNC] / MANIFEST[LEDGER_FUNC]).read_text()
    if toml_str(ledger, "name") != LEDGER_FUNC or toml_str(ledger, "main") != "src/index.ts":
        problems.append(f"functions/ledger/telnyx.toml: name must be {LEDGER_FUNC} and main src/index.ts")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", toml_str(ledger, "compatibility_date") or ""):
        problems.append('functions/ledger/telnyx.toml: compatibility_date = "YYYY-MM-DD" is required by ship')
    if not re.search(rf'(?m)^\[\[actors\]\][^\[]*type\s*=\s*"{ACTOR_TYPE}"', ledger):
        problems.append(f"functions/ledger/telnyx.toml: [[actors]] type {ACTOR_TYPE} missing")
    api = (FUNCTION_DIRS[API_FUNC] / MANIFEST[API_FUNC]).read_text()
    if not EDGE_BLOCK.search(api) or toml_str(EDGE_BLOCK.search(api).group(1), "func_name") != API_FUNC:
        problems.append(f"functions/api/func.toml: [edge_compute] func_name must be {API_FUNC}")
    for func in (LEDGER_FUNC, API_FUNC):
        block = EDGE_BLOCK.search((FUNCTION_DIRS[func] / MANIFEST[func]).read_text())
        if block and toml_str(block.group(1), "func_name") not in (None, func):
            problems.append(f"{MANIFEST[func]} of {func}: [edge_compute] func_name differs from {func}")
    return problems


def ensure_function(p: Plan, func: str) -> None:
    """Make sure the function exists and its manifest carries [edge_compute] func_id (ship requires it)."""
    path = FUNCTION_DIRS[func] / MANIFEST[func]
    text = path.read_text()
    ids = p.state.setdefault("func_ids", {})
    fid = p.env.get(P + FUNC_ID_ENV[func]) or ids.get(func) or manifest_func_id(text)
    scaffold = NEWFUNC_DIR / func / MANIFEST[func]
    if not fid and scaffold.exists():                     # created by an interrupted earlier run
        fid = manifest_func_id(scaffold.read_text())
    if not fid:
        listing = p.cli("list", "--page-size", "100", check=False)
        if p.live and re.search(rf"(?<![\w-]){re.escape(func)}(?![\w-])", listing):
            raise DeployError(f"function {func} already exists but its func_id is unknown. Get it from "
                              f"`telnyx-edge inspect {func}`, set {P}{FUNC_ID_ENV[func]} and re-run "
                              "(creating it again would duplicate it)")
        if p.live:
            NEWFUNC_DIR.mkdir(parents=True, exist_ok=True)
        p.cli(*NEW_FUNC[func], cwd=NEWFUNC_DIR)
        if not p.live:
            p.out(f"[dry-run] write [edge_compute] func_id (from the new-func scaffold) into {rel(path)}")
            return
        fid = manifest_func_id(scaffold.read_text()) if scaffold.exists() else None
        if not fid:
            raise DeployError(f"new-func did not produce {rel(scaffold)} with a func_id; check "
                              f"`telnyx-edge list` and set {P}{FUNC_ID_ENV[func]}")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", fid):
        raise DeployError(f"{P}{FUNC_ID_ENV[func]}: not a plausible function id")
    ids[func] = fid
    p.save()
    if manifest_func_id(text) != fid:
        if p.live:
            path.write_text(with_edge_block(text, func, fid))
        p.out(f"{'' if p.live else '[dry-run] '}set [edge_compute] func_id in {rel(path)}")


# ---------------------------------------------------------------------- steps

def step_preflight(p: Plan) -> None:
    if p.live:
        if not shutil.which("telnyx-edge"):
            raise DeployError("telnyx-edge CLI not found in PATH")
        auth = p.cli("auth", "status", check=False)
        if "expire" not in auth.lower() and "valid" not in auth.lower():
            raise DeployError("telnyx-edge is not authenticated: run `telnyx-edge auth login`")
        actors = p.cli("actors", "list", check=False)
        if re.search(rf"\b{ACTOR_TYPE}\b", actors) and not p.state.get("ledger_shipped"):
            raise DeployError(f"an actor type named {ACTOR_TYPE} already exists in this account and was not "
                              "created by this deployment (actor types are account-scoped). Stop: deploying "
                              "would attach to or replace another project's ledger. Give this project its own "
                              "actor type, or deploy in a separate organization.")
        funcs = p.cli("list", "--page-size", "100", check=False)
        for name in (LEDGER_FUNC, API_FUNC):
            if re.search(rf"\b{name}\b", funcs) and f"{name}_shipped" not in p.state:
                p.out(f"note: function {name} already exists; it will be updated in place")
    else:
        p.cli("auth", "status")
        p.cli("actors", "list")
        p.cli("list")
    for d in ("functions/ledger/node_modules",):
        if not (ROOT / d).exists():
            raise DeployError(f"{d} missing: run `npm ci` in functions/ledger first")
    problems = manifest_problems()
    if problems:
        raise DeployError("manifest problems: " + "; ".join(problems))
    if not shutil.which("uv"):                # the CLI resolves Python dependencies locally with uv
        msg = "`uv` not found: `ship` resolves the Python function's dependencies with uv (https://docs.astral.sh/uv/)"
        if p.live:
            raise DeployError(msg)
        p.out("warning: " + msg)


def step_kv(p: Plan) -> None:
    ns = p.env.get(P + "KV_NAMESPACE_ID") or p.state.get("kv_namespace_id")
    if not ns:
        listing = p.cli("storage", "kv", "list", "--page-size", "100")
        for line in listing.splitlines():
            if KV_NAME in line and UUID.search(line):
                ns = UUID.search(line).group(0)  # type: ignore[union-attr]
                p.out(f"reusing KV namespace {KV_NAME}")
                break
    if not ns:
        created = p.cli("storage", "kv", "create", "--name", KV_NAME)
        m = UUID.search(created)
        if p.live and not m:
            raise DeployError("could not read the new namespace id; set STAYMATE_CC_KV_NAMESPACE_ID and re-run")
        ns = m.group(0) if m else "<kv-namespace-id>"
    if p.live:
        for _ in range(24):                                   # new namespaces are `pending` until provision_ok
            if "provision_ok" in p.cli("storage", "kv", "get", ns).lower():
                break
            time.sleep(5)
        else:
            raise DeployError("KV namespace not provisioned after 2 minutes; re-run later (state is saved)")
    p.state["kv_namespace_id"] = ns
    p.done("kv")


def upload_secrets(p: Plan, names: list[str], extra: Mapping[str, str], step: str) -> None:
    prints = p.state.setdefault("secret_fingerprints", {})
    for name in names:
        value = extra.get(name, p.env.get(P + name, ""))
        if not value:
            continue
        if PLACEHOLDER.search(value) and p.live:
            raise DeployError(f"refusing to upload placeholder value for {P}{name}")
        fp = fingerprint(value)
        if prints.get(name) == fp:
            p.out(f"secret {P}{name}: unchanged, skipped")
            continue
        p.cli("secrets", "add", P + name, value, secret=True)
        if p.live:
            prints[name] = fp
            p.save()
    p.done(step)


def resolve_url(p: Plan, func: str, override: str) -> str:
    if p.env.get(override):
        return p.env[override].rstrip("/")
    info = p.cli("inspect", func)
    urls = URL.findall(info)
    if p.live and not urls:
        raise DeployError(f"no URL in `telnyx-edge inspect {func}` output; set {override} and re-run")
    preferred = [u for u in urls if func in u] or urls
    return preferred[0] if preferred else f"https://{func}.example.invalid"


def http_ok(p: Plan, url: str, expect: str) -> None:
    if not p.live:
        p.out(f"[dry-run] GET {url} → expect {expect}")
        return
    import httpx
    for _ in range(12):
        try:
            r = httpx.get(url, timeout=10)
            if r.status_code == 200:
                p.out(f"GET {url} → 200")
                return
            last = f"HTTP {r.status_code}: {r.text[:1000]}"  # /ready diagnostics run past 200 chars
        except httpx.HTTPError as e:
            last = type(e).__name__
        time.sleep(5)
    raise DeployError(f"GET {url} did not return 200 ({last})")


def step_ledger(p: Plan) -> None:
    ensure_function(p, LEDGER_FUNC)
    p.cli("ship", "--from-dir", str(FUNCTION_DIRS[LEDGER_FUNC]), "--yes", "--timeout", SHIP_TIMEOUT)
    p.state["ledger_shipped"] = True
    url = resolve_url(p, LEDGER_FUNC, P + "LEDGER_URL")
    http_ok(p, f"{url}/health", '{"status":"ok","service":"staymate-ledger"}')
    p.state["ledger_url"] = url
    p.state[f"{LEDGER_FUNC}_shipped"] = True
    p.done("ledger")


def step_api_secrets(p: Plan) -> None:
    resolved = {"LEDGER_URL": p.state.get("ledger_url", ""), "KV_NAMESPACE_ID": p.state.get("kv_namespace_id", "")}
    if p.live and not all(resolved.values()):
        raise DeployError("ledger URL / KV namespace id not resolved yet: run the kv and ledger steps first")
    upload_secrets(p, API_SECRETS + OPTIONAL_API_SECRETS + RESOLVED_API_SECRETS, resolved, "api_secrets")


def step_api(p: Plan) -> None:
    if p.live and not shutil.which("uv"):
        raise DeployError("`uv` not found: install it (https://docs.astral.sh/uv/) — the CLI needs it to ship Python")
    ensure_function(p, API_FUNC)
    p.cli("ship", "--from-dir", str(FUNCTION_DIRS[API_FUNC]), "--yes", "--timeout", SHIP_TIMEOUT)
    url = resolve_url(p, API_FUNC, P + "API_URL")
    http_ok(p, f"{url}/health", "200")
    http_ok(p, f"{url}/ready", '200 with checks.config/kv/ledger ok')
    p.state["api_url"] = url
    p.state[f"{API_FUNC}_shipped"] = True
    p.done("api")


def step_seed(p: Plan) -> None:
    sys.path.insert(0, str(ROOT / "functions" / "api"))
    from function.staymate.catalog import DEFAULT_HOTEL_INFO
    ns = p.state.get("kv_namespace_id", "<kv-namespace-id>")
    docs = {"hotel/info": DEFAULT_HOTEL_INFO,
            "config/flags": {"booking_enabled": False, "version": 1, "note": "enable after live checks"}}
    tmp = ROOT / ".deploy" / "seed"
    for key, value in docs.items():
        path = tmp / (key.replace("/", "_") + ".json")
        if p.live:
            tmp.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        p.cli("storage", "kv", "key", "put", ns, key, "--path", str(path))
    p.done("seed")


STEP_FUNCS = {
    "preflight": step_preflight, "kv": step_kv,
    "ledger_secrets": lambda p: upload_secrets(p, LEDGER_SECRETS, {}, "ledger_secrets"),
    "ledger": step_ledger, "api_secrets": step_api_secrets, "api": step_api, "seed": step_seed,
}


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, runner: Runner = run_cli,
         out: Callable[[str], None] = print) -> int:
    import os
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="execute (owner approval required)")
    ap.add_argument("--from-step", choices=STEPS, help="run this step and every later step (ending with seed: booking disabled) even if recorded as done; skips preflight")
    ap.add_argument("--allow-unsigned-dv", action="store_true", help="accept DV_SIGNATURE_MODE=off")
    a = ap.parse_args(argv)
    env = dict(os.environ if env is None else env)

    problems = validate(env)
    if a.allow_unsigned_dv:
        problems = [x for x in problems if "DV_SIGNATURE_MODE=off" not in x]
    out(f"mode: {'LIVE' if a.live else 'dry run (nothing is created or changed)'}")
    if problems:
        out("configuration problems (values not shown):")
        for x in problems:
            out(f"  - {x}")
        return 2

    state = json.loads(STATE_FILE.read_text()) if a.live and STATE_FILE.exists() else {}
    plan = Plan(live=a.live, env=env, runner=runner, state=state, out=out)
    start = STEPS.index(a.from_step) if a.from_step else 0
    for i, step in enumerate(STEPS):
        if i < start or (not a.from_step and step in state.get("done", []) and step != "preflight"):
            out(f"== {step}: already done, skipped")
            continue
        out(f"== {step}")
        try:
            STEP_FUNCS[step](plan)
        except DeployError as e:
            out(f"STOPPED at {step}: {e}")
            out("state saved; fix the cause and re-run (finished steps are skipped)")
            return 1
    out("done." if a.live else "dry run complete: run with --live only after owner approval")
    if a.live:
        out(f"API URL: {plan.state.get('api_url')}  — next: docs/DEPLOYMENT.md step 10 (MCP checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
