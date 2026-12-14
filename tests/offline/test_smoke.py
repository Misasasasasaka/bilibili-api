from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import smoke


@pytest.mark.parametrize("status, body", [
    (412, {}), (200, {"code": -352}), (200, {"code": -509}),
    (200, {"code": 0, "data": {"v_voucher": "fixture"}}),
    (200, {"code": 0, "data": [{"geetest": {"gt": "fixture"}}]}),
])
async def test_risk_stops_before_another_wire_request(status, body):
    transport = AsyncMock(side_effect=lambda request: httpx.Response(status, json=body))
    gate = smoke.RequestGate(3)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport),
        event_hooks={"request": [gate.before], "response": [gate.after]},
    ) as client:
        with pytest.raises(smoke.StopSmoke):
            await client.get("https://api.bilibili.com/example")
        with pytest.raises(smoke.StopSmoke):
            await client.get("https://api.bilibili.com/example")
    assert transport.await_count == 1


async def test_write_accepts_only_id_from_current_create_response(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(smoke.asyncio, "sleep", sleep)
    gate = smoke.RequestGate(8, (smoke.DYNAMIC,))
    transport = AsyncMock(side_effect=[
        httpx.Response(200, json={"code": 0, "data": {"dyn_id": 101, "dyn_id_str": "101"}}),
        httpx.Response(200, json={"code": 0, "data": {}}),
    ])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport),
        event_hooks={"request": [gate.before], "response": [gate.after]},
    ) as client:
        await client.post("https://api.bilibili.com" + smoke.DYNAMIC.create[1])
        cleanup = "https://api.vc.bilibili.com" + smoke.DYNAMIC.delete[1]
        await client.post(cleanup, data={"dynamic_id": "101"})
        with pytest.raises(smoke.StopSmoke):
            await client.post(cleanup, data={"dynamic_id": "102"})
    assert transport.await_count == 2
    assert 4 <= sleep.await_args.args[0] <= 8


async def test_private_favorite_gate_rejects_public_create():
    gate = smoke.RequestGate(8, (smoke.FAVORITE,))
    request = httpx.Request("POST", "https://api.bilibili.com" + smoke.FAVORITE.create[1], data={"privacy": "0"})
    with pytest.raises(smoke.StopSmoke):
        await gate.before(request)
    assert gate.sent == 0


def test_credentials_are_read_without_mutation(tmp_path):
    path = tmp_path / "cookies.json"
    content = b'{"SESSDATA":"fixture","bili_jct":"csrf-fixture","ac_time_value":"fixture"}'
    path.write_bytes(content)
    credential = smoke.read_credential(str(path))
    assert credential.sessdata == "fixture"
    assert credential.bili_jct == "csrf-fixture"
    assert credential.ac_time_value is None
    assert path.read_bytes() == content


async def test_cleanup_runs_if_create_result_processing_fails_after_the_ack(monkeypatch):
    gate = smoke.RequestGate(8, (smoke.DYNAMIC,))

    async def send(_, credential):
        gate.created[smoke.DYNAMIC] = "501"
        raise RuntimeError("fixture failure after acknowledgement")

    async def delete():
        gate.removed.add(smoke.DYNAMIC)

    remove = AsyncMock(side_effect=delete)

    def item(dynamic_id, credential):
        assert dynamic_id == 501
        return SimpleNamespace(delete=remove)

    class Detail:
        def update_params(self, **params):
            assert params["id"] == "501"

        async def request(self, raw):
            assert raw is True
            return {"code": 4101152}

    monkeypatch.setattr(smoke.dynamic, "send_dynamic", send)
    monkeypatch.setattr(smoke.dynamic, "Dynamic", item)
    monkeypatch.setattr(smoke.network, "Api", lambda **kwargs: Detail())
    assert await smoke.smoke_dynamic_write(smoke.bili.Credential(), gate) == 1
    remove.assert_awaited_once()
