import json

import httpx
import pytest

from function.staymate.flags import FlagReader, HotelInfoReader
from function.staymate.kv import KVError, MemoryKV, TelnyxKV
from function.staymate.ledger_client import LedgerClient, LedgerUnavailable
from function.staymate.security import bridge_signature, sha256_hex


# ---------------------------------------------------------------- TelnyxKV over REST

def kv_with(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TelnyxKV(client, "https://api.telnyx.com/v2/storage/kvs", "ns-1", "secret-api-key"), client


async def test_kv_get_put_contract():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.method == "GET":
            return httpx.Response(200, content=b'{"booking_enabled":true}')
        return httpx.Response(200)

    kv, client = kv_with(handler)
    assert await kv.get_json("config/flags") == {"booking_enabled": True}
    await kv.put_json("guest/abc", {"calls": 1}, ttl_secs=60)
    get, put = seen
    assert get.url.raw_path == b"/v2/storage/kvs/ns-1/keys/config%2Fflags"
    assert get.headers["authorization"] == "Bearer secret-api-key"
    assert put.url.params["ttl_secs"] == "60"
    assert json.loads(put.content) == {"calls": 1}
    await client.aclose()


@pytest.mark.parametrize("response,expect", [
    (httpx.Response(404), None),
    (httpx.Response(500), KVError),
    (httpx.Response(200, content=b"not json"), KVError),
])
async def test_kv_get_errors(response, expect, logs):
    kv, client = kv_with(lambda req: response)
    if expect is None:
        assert await kv.get_json("x/y") is None
    else:
        with pytest.raises(expect):
            await kv.get_json("x/y")
    assert "secret-api-key" not in json.dumps(logs)
    await client.aclose()


async def test_kv_transport_error():
    def boom(req):
        raise httpx.ConnectTimeout("timeout", request=req)

    kv, client = kv_with(boom)
    with pytest.raises(KVError):
        await kv.get_json("config/flags")
    with pytest.raises(KVError):
        await kv.put_json("config/flags", {})
    await client.aclose()


# ---------------------------------------------------------------- C3 booking flag

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.mark.parametrize("data,enabled,source", [
    ({"config/flags": {"booking_enabled": True}}, True, "kv"),
    ({"config/flags": {"booking_enabled": False}}, False, "kv"),
    ({}, False, "missing"),
    ({"config/flags": {"booking_enabled": "true"}}, False, "malformed"),
    ({"config/flags": ["x"]}, False, "malformed"),
])
async def test_flag_values(data, enabled, source):
    flag = await FlagReader(MemoryKV(data)).booking()
    assert (flag.enabled, flag.source) == (enabled, source)


async def test_flag_fails_closed_on_outage_and_uses_last_good_only_briefly():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    clock = Clock()
    reader = FlagReader(kv, cache_s=30, clock=clock)
    assert (await reader.booking()).enabled
    kv.fail = True
    clock.t = 29
    assert (await reader.booking()).source == "cache"
    clock.t = 31
    flag = await reader.booking()
    assert (flag.enabled, flag.source) == (False, "unavailable")


async def test_flag_change_seen_after_cache_window():
    kv = MemoryKV({"config/flags": {"booking_enabled": True}})
    clock = Clock()
    reader = FlagReader(kv, cache_s=30, clock=clock)
    assert (await reader.booking()).enabled
    kv.data["config/flags"] = {"booking_enabled": False}
    clock.t = 31
    assert not (await reader.booking()).enabled


async def test_hotel_info_override_and_fallback():
    kv = MemoryKV({"hotel/info": {"wifi": "Wi-Fi code at reception.", "bogus": "x", "pets": 5}})
    topics, source = await HotelInfoReader(kv).topics()
    assert topics["wifi"] == "Wi-Fi code at reception." and source == "kv"
    assert "bogus" not in topics and isinstance(topics["pets"], str)
    kv2 = MemoryKV()
    kv2.fail = True
    topics, source = await HotelInfoReader(kv2).topics()
    assert source == "bundled" and "parking" in topics


# ---------------------------------------------------------------- ledger client

async def test_ledger_client_signs_requests():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={"status": "ok"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lc = LedgerClient(client, "https://ledger.test/", b"bridge-key")
    assert (await lc.book({"quote_id": "q"}, "t-abc"))["status"] == "ok"
    req = captured["req"]
    ts = int(req.headers["x-staymate-timestamp"])
    assert req.url.path == "/v1/book"
    assert req.headers["x-trace-id"] == "t-abc"
    assert req.headers["x-staymate-signature"] == bridge_signature(b"bridge-key", ts, "POST", "/v1/book", req.content)
    assert sha256_hex(req.content)  # body was sent
    await client.aclose()


@pytest.mark.parametrize("response", [
    httpx.Response(500, json={"status": "error"}),
    httpx.Response(401, json={"status": "unauthorized"}),
    httpx.Response(200, content=b"<html>"),
    httpx.Response(200, json={"no_status": True}),
])
async def test_ledger_client_errors(response, logs):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response))
    with pytest.raises(LedgerUnavailable):
        await LedgerClient(client, "https://ledger.test", b"bridge-key").ping("t-1")
    assert "bridge-key" not in json.dumps(logs)
    await client.aclose()


async def test_ledger_client_transport_error():
    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    with pytest.raises(LedgerUnavailable) as e:
        await LedgerClient(client, "https://ledger.test", b"k").quote({}, "t")
    assert e.value.reason == "ReadTimeout"
    await client.aclose()


@pytest.mark.parametrize(("status", "reason"), [(401, "http_401"), (403, "http_403"), (500, "http_500")])
async def test_telnyx_kv_error_carries_non_secret_reason(status, reason):
    import httpx
    from function.staymate.kv import KVError, TelnyxKV

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    kv = TelnyxKV(client, "https://api.telnyx.com/v2/storage/kvs", "ns", "secret-key-value")
    with pytest.raises(KVError) as e:
        await kv.get_json("config/flags")
    assert e.value.reason == reason and "secret-key-value" not in str(e.value)
    with pytest.raises(KVError) as e:
        await kv.put_json("config/flags", {"a": 1})
    assert e.value.reason == reason
    assert (await TelnyxKV(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
                           "https://x/v2/storage/kvs", "ns", "k").get_json("missing")) is None
    await client.aclose()
