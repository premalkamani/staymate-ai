"""Operator scripts resolve the API URL explicitly; empty/malformed is a usage error (no false alerts)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from api_url import ApiUrlError, resolve_api_url  # noqa: E402


def test_explicit_then_env_then_state(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"api_url": "https://from-state.example/"}))
    assert resolve_api_url("https://arg.example/", {}, state) == "https://arg.example"
    assert resolve_api_url("", {"STAYMATE_CC_API_URL": "https://env.example"}, state) == "https://env.example"
    assert resolve_api_url(None, {}, state) == "https://from-state.example"


@pytest.mark.parametrize("bad", ["notaurl", "ftp://x", "https://", "staymate-cc-api.telnyxcompute.com"])
def test_malformed_url_is_a_usage_error(bad, tmp_path):
    with pytest.raises(ApiUrlError, match="invalid API URL"):
        resolve_api_url(bad, {}, tmp_path / "missing.json")


def test_empty_everywhere_is_a_usage_error(tmp_path):
    with pytest.raises(ApiUrlError, match="no API URL"):
        resolve_api_url("  ", {"STAYMATE_CC_API_URL": ""}, tmp_path / "missing.json")
