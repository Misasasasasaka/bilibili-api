import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest

from bilibili_api.exceptions import NetworkException, ResponseCodeException
from bilibili_api.utils import network


def response(payload=None, status=200, raw=None):
    return network.BiliAPIResponse(
        status, {}, {}, json.dumps(payload).encode() if raw is None else raw,
        "https://api.bilibili.com/fixture",
    )


@pytest.fixture(autouse=True)
def disable_auxiliary_requests(monkeypatch):
    monkeypatch.setattr(network.request_settings, "get_enable_auto_buvid", lambda: False)
    monkeypatch.setattr(network.request_settings, "get_enable_bili_ticket", lambda: False)


async def test_signed_write_preserves_original_payload_and_cookies(monkeypatch):
    key = "a" * 32
    monkeypatch.setattr(network, "get_wbi_mixin_key", AsyncMock(return_value=key))
    monkeypatch.setattr(network.time, "time", lambda: 1234)
    monkeypatch.setattr(network.request_settings, "get_enable_auto_buvid", lambda: True)
    monkeypatch.setattr(network, "get_buvid", AsyncMock(return_value=("other3", "fixture4")))
    credential = network.Credential(sessdata="fixture", bili_jct="csrf-fixture", buvid3="fixture3")
    headers = {"referer": "https://example.test/", "content-type": "custom"}
    api = network.Api(
        "https://api.bilibili.com/fixture", "POST", wbi=True, dm=True, verify=True,
        json_body=True, credential=credential, headers=headers,
    ).update_params(cursor="sort!", flag=True).update_data(enabled=False, empty=None)
    config = await api._prepare_request()
    params = dict(config["params"])
    signature = params.pop("w_rid")
    assert params["wts"] == 1234
    assert params["flag"] == 1
    assert params["cursor"] == "sort"
    assert params["dm_img_list"] == "[]"
    assert "enabled" not in params
    assert signature == hashlib.md5((urlencode(sorted(params.items())) + key).encode()).hexdigest()
    assert json.loads(config["data"]) == {
        "enabled": 0, "csrf": "csrf-fixture", "csrf_token": "csrf-fixture",
    }
    assert api.data == {"enabled": False, "empty": None}
    assert config["cookies"]["buvid3"] == "fixture3"
    assert config["cookies"]["buvid4"] == "fixture4"
    assert config["cookies"]["SESSDATA"] == "fixture"
    assert "sessdata" not in config["cookies"]
    assert config["headers"]["Content-Type"] == "application/json"
    assert config["headers"]["Origin"] == "https://www.bilibili.com"
    assert config["headers"]["referer"] == "https://example.test/"
    assert "Referer" not in config["headers"]
    assert headers["content-type"] == "custom"


@pytest.mark.parametrize("payload, code", [
    ({"code": -352}, -352), ({"code": -412}, -412), ({"code": -509}, -509),
    ({"code": 0, "data": {"v_voucher": "fixture"}}, -1),
    ({"code": -403, "data": {"need_captcha": True}}, -403),
])
async def test_risk_responses_keep_code_and_skip_retries(monkeypatch, payload, code):
    client = SimpleNamespace(request=AsyncMock(return_value=response(payload)))
    monkeypatch.setattr(network, "get_client", lambda: client)
    monkeypatch.setattr(network, "get_wbi_mixin_key", AsyncMock(return_value="key"))
    api = network.Api("https://api.bilibili.com/fixture", "GET", wbi=True, ignore_code=True)
    with pytest.raises(ResponseCodeException) as exc:
        await api.request(raw=True)
    assert exc.value.code == code
    client.request.assert_awaited_once()


async def test_unsigned_write_and_http_byte_error(monkeypatch):
    client = SimpleNamespace(request=AsyncMock(side_effect=[
        response({"code": 0, "data": None, "result": {"rpid": 123}}),
        response(status=412, raw=b"blocked"),
    ]))
    monkeypatch.setattr(network, "get_client", lambda: client)
    credential = network.Credential(sessdata="fixture", bili_jct="csrf-fixture")
    api = network.Api("https://api.bilibili.com/fixture", "POST", verify=True, credential=credential)
    assert await api.update_data(enabled=False).request() == {"rpid": 123}
    assert client.request.call_args.kwargs["data"] == {
        "enabled": 0, "csrf": "csrf-fixture", "csrf_token": "csrf-fixture",
    }
    with pytest.raises(NetworkException) as exc:
        await network.Api(api.url, "GET").request(byte=True)
    assert exc.value.status == 412


async def test_credential_proxy_is_request_local_and_closed_on_failure(monkeypatch):
    proxy_started = asyncio.Event()
    normal_started = asyncio.Event()

    async def proxy_request(**kwargs):
        assert network.get_client() is proxied
        proxy_started.set()
        await normal_started.wait()
        raise NetworkException(503, "test")

    async def normal_request(**kwargs):
        await proxy_started.wait()
        assert network.get_client() is direct
        normal_started.set()
        return response({"code": 0, "data": {}})

    proxied = SimpleNamespace(request=proxy_request, close=AsyncMock())
    direct = SimpleNamespace(request=normal_request)
    monkeypatch.setattr(network, "_new_client", lambda name, **kw: proxied)
    monkeypatch.setattr(network, "selected_client", "test")
    monkeypatch.setitem(network.session_pool, "test", {asyncio.get_running_loop(): direct})
    monkeypatch.setitem(network.lazy_settings, "test", {asyncio.get_running_loop(): {}})
    url = "https://api.bilibili.com/fixture"
    outcomes = await asyncio.gather(
        network.Api(url, "GET", credential=network.Credential(proxy="http://example.test")).request(),
        network.Api(url, "GET").request(),
        return_exceptions=True,
    )
    assert isinstance(outcomes[0], NetworkException)
    assert outcomes[1] == {}
    assert network.get_client() is direct
    proxied.close.assert_awaited_once()
