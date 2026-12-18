"""Edge CLI v0.8.0 manifest requirements and function identity in scripts/deploy.py (no live calls)."""

from __future__ import annotations

import base64
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy  # noqa: E402

P = "STAYMATE_CC_"
FID = "0b7e1c52-9a3d-4c1e-8f20-6d5a4b3c2e10"


def env() -> dict[str, str]:
    secrets = {"LEDGER_HMAC_KEY": "h", "LEDGER_ADMIN_KEY": "a", "VERIFICATION_PEPPER": "p",
               "CODE_DERIVATION_KEY": "c", "CALLER_HASH_KEY": "k", "MCP_STATIC_TOKEN": "t"}
    e = {P + k: v * 40 for k, v in secrets.items()}
    e.update({P + "MCP_AUTH_MODE": "static", P + "DV_SIGNATURE_MODE": "enforce",
              P + "TELNYX_PUBLIC_KEY": base64.b64encode(b"\x01" * 32).decode(), P + "FRONT_DESK_NUMBER": "+918012345678",
                P + "DV_DEADLINE_MS": "2500"})
    return e


def without_id(text: str) -> str:
    """Repo manifests carry the live func_id after a deployment; tests start from the id-less shape."""
    return re.sub(r'(?m)^func_id = "[^"]*"\n', "", text)


def repo_manifest(func: str) -> str:
    return without_id((deploy.FUNCTION_DIRS[func] / deploy.MANIFEST[func]).read_text())


class R:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout, self.returncode, self.stderr = stdout, returncode, ""


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Copies of both manifests + state file + new-func dir under tmp_path (the repo files are never written)."""
    dirs = {}
    for func, sub in ((deploy.LEDGER_FUNC, "ledger"), (deploy.API_FUNC, "api")):
        d = tmp_path / sub
        d.mkdir()
        (d / deploy.MANIFEST[func]).write_text(repo_manifest(func))
        dirs[func] = d
    monkeypatch.setattr(deploy, "FUNCTION_DIRS", dirs)
    monkeypatch.setattr(deploy, "NEWFUNC_DIR", tmp_path / "newfunc")
    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    return tmp_path


def fake_cli(calls, listing="", scaffold_id=FID):
    """Runner that records calls; `new-func` writes the scaffold manifest the way the CLI template does."""
    def runner(args, cwd=None):
        calls.append((args, cwd))
        if args[1] == "list":
            return R(listing)
        if args[1] == "new-func":
            name = args[args.index("--name") + 1]
            manifest = "telnyx.toml" if "--actor" in args else "func.toml"
            (cwd / name).mkdir(parents=True)
            (cwd / name / manifest).write_text(f'[edge_compute]\nfunc_id = "{scaffold_id}"\nfunc_name = "{name}"\n')
        return R()
    return runner


# ------------------------------------------------------------------ repository manifests

def test_repo_manifests_meet_cli_requirements():
    assert deploy.manifest_problems() == []
    ledger = (ROOT / "functions/ledger/telnyx.toml").read_text()
    assert re.search(r'(?m)^compatibility_date = "\d{4}-\d{2}-\d{2}"', ledger)       # ship refused without it
    assert 'main = "src/index.ts"' in ledger and 'type    = "HotelLedger"' in ledger
    api = (ROOT / "functions/api/func.toml").read_text()
    assert "compatibility_date" not in api.split("#")[0] and "[telnyx]" in api      # classic Python manifest
    assert not (ROOT / "functions/api/telnyx.toml").exists()                       # Python uses func.toml
    assert (ROOT / "functions/api/pyproject.toml").exists()                          # dependencies (uv)
    assert "def new()" in (ROOT / "functions/api/function/func.py").read_text()


def test_manifest_problems_detect_missing_compatibility_date(sandbox):
    path = sandbox / "ledger" / "telnyx.toml"
    path.write_text(re.sub(r"(?m)^compatibility_date.*\n", "", path.read_text()))
    assert any("compatibility_date" in x for x in deploy.manifest_problems())


def test_edge_block_insert_and_replace_keep_other_lines():
    api = repo_manifest(deploy.API_FUNC)
    out = deploy.with_edge_block(api, deploy.API_FUNC, FID)
    assert deploy.manifest_func_id(out) == FID and "[telnyx]" in out and 'binding = "TELNYX"' in out
    assert [ln for ln in out.splitlines() if ln.startswith("#")] == [ln for ln in api.splitlines() if ln.startswith("#")]
    assert deploy.with_edge_block(out, deploy.API_FUNC, FID) == out                    # idempotent
    again = deploy.with_edge_block(out, deploy.API_FUNC, "new-id")
    assert deploy.manifest_func_id(again) == "new-id" and len(re.findall(r"(?m)^\[edge_compute\]", again)) == 1
    ledger = repo_manifest(deploy.LEDGER_FUNC)
    if "[edge_compute]" not in ledger:                  # before the first deployment: block appended
        out = deploy.with_edge_block(ledger, deploy.LEDGER_FUNC, FID)
        assert out.startswith(ledger.rstrip("\n"))
    out = deploy.with_edge_block(ledger, deploy.LEDGER_FUNC, FID)
    assert "[[actors]]" in out and out.endswith(f'func_name = "{deploy.LEDGER_FUNC}"\n')


# ------------------------------------------------------------------ function identity

@pytest.mark.parametrize("func", [deploy.LEDGER_FUNC, deploy.API_FUNC])
def test_live_creates_function_once_and_writes_func_id(sandbox, func):
    calls: list = []
    plan = deploy.Plan(live=True, env=env(), runner=fake_cli(calls), out=lambda s: None)
    deploy.ensure_function(plan, func)
    new = [c for c in calls if c[0][1] == "new-func"]
    assert len(new) == 1 and new[0][1] == sandbox / "newfunc"                       # scaffold kept out of the repo
    assert ("--actor" in new[0][0]) == (func == deploy.LEDGER_FUNC)
    manifest = (deploy.FUNCTION_DIRS[func] / deploy.MANIFEST[func]).read_text()
    assert deploy.manifest_func_id(manifest) == FID and plan.state["func_ids"][func] == FID
    calls.clear()
    deploy.ensure_function(plan, func)                                               # re-run: nothing created
    assert calls == []


def test_existing_function_without_id_stops_instead_of_duplicating(sandbox):
    calls: list = []
    plan = deploy.Plan(live=True, env=env(), runner=fake_cli(calls, listing=f"NAME\n{deploy.LEDGER_FUNC}  deployed"),
                       out=lambda s: None)
    with pytest.raises(deploy.DeployError, match="LEDGER_FUNC_ID"):
        deploy.ensure_function(plan, deploy.LEDGER_FUNC)
    assert all(c[0][1] != "new-func" for c in calls)


def test_similar_function_name_is_not_mistaken_for_ours(sandbox):
    calls: list = []
    plan = deploy.Plan(live=True, env=env(), runner=fake_cli(calls, listing=f"{deploy.LEDGER_FUNC}-old  x"),
                       out=lambda s: None)
    deploy.ensure_function(plan, deploy.LEDGER_FUNC)
    assert any(c[0][1] == "new-func" for c in calls)


def test_env_override_and_interrupted_scaffold_are_reused(sandbox):
    calls: list = []
    plan = deploy.Plan(live=True, env={**env(), P + "API_FUNC_ID": FID}, runner=fake_cli(calls), out=lambda s: None)
    deploy.ensure_function(plan, deploy.API_FUNC)
    assert calls == [] and plan.state["func_ids"][deploy.API_FUNC] == FID
    scaffold = sandbox / "newfunc" / deploy.LEDGER_FUNC
    scaffold.mkdir(parents=True)
    (scaffold / "telnyx.toml").write_text('[edge_compute]\nfunc_id = "from-earlier-run"\nfunc_name = "x"\n')
    deploy.ensure_function(plan, deploy.LEDGER_FUNC)
    assert calls == [] and plan.state["func_ids"][deploy.LEDGER_FUNC] == "from-earlier-run"


def test_dry_run_plans_new_func_and_writes_nothing(sandbox):
    lines: list[str] = []
    before = {f: (d / deploy.MANIFEST[f]).read_text() for f, d in deploy.FUNCTION_DIRS.items()}

    def no_runner(args, cwd=None):
        raise AssertionError(f"dry run executed {args}")

    code = deploy.main([], env=env(), runner=no_runner, out=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert f"telnyx-edge new-func --actor --name {deploy.LEDGER_FUNC}" in text
    assert f"telnyx-edge new-func --language python --name {deploy.API_FUNC}" in text
    assert "--yes --timeout 20m" in text
    assert text.index("new-func --actor") < text.index("ship --from-dir")
    assert {f: (d / deploy.MANIFEST[f]).read_text() for f, d in deploy.FUNCTION_DIRS.items()} == before
    assert not (sandbox / "newfunc").exists() and not (sandbox / "state.json").exists()


# ------------------------------------------------------------------ preflight: uv for Python shipping

def test_live_preflight_requires_uv(sandbox, monkeypatch):
    monkeypatch.setattr(deploy.shutil, "which", lambda name: None if name == "uv" else f"/usr/bin/{name}")

    def runner(args, cwd=None):
        return R({"auth": "OAuth valid", "actors": "", "list": ""}[args[1]])

    plan = deploy.Plan(live=True, env=env(), runner=runner, out=lambda s: None)
    with pytest.raises(deploy.DeployError, match="uv"):
        deploy.step_preflight(plan)


def test_live_preflight_stops_on_bad_manifest(sandbox, monkeypatch):
    monkeypatch.setattr(deploy.shutil, "which", lambda name: f"/usr/bin/{name}")
    path = sandbox / "ledger" / "telnyx.toml"
    path.write_text(re.sub(r"(?m)^compatibility_date.*\n", "", path.read_text()))

    def runner(args, cwd=None):
        return R({"auth": "OAuth valid", "actors": "", "list": ""}[args[1]])

    plan = deploy.Plan(live=True, env=env(), runner=runner, out=lambda s: None)
    with pytest.raises(deploy.DeployError, match="compatibility_date"):
        deploy.step_preflight(plan)


# ------------------------------------------------------------------ Python runtime entry point

def test_python_package_exports_new_like_the_edge_loader_expects():
    """The Edge runtime does `from function import new as handler` (live startup log, 2026-12-15); the CLI
    scaffold's function/__init__.py is `from .func import new`. Replay it in a clean interpreter."""
    import subprocess
    code = ("from function import new as handler; import inspect; f = handler(); "
            "assert inspect.iscoroutinefunction(f.handle); print('ok')")
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, '.'); {code}"],
                       cwd=ROOT / "functions" / "api", capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-800:]
