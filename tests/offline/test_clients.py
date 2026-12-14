import asyncio

import aiohttp
from aiohttp import web
import pytest

from bilibili_api import BiliAPIFile, BiliWsMsgType, NetworkException
from bilibili_api.clients.AioHTTPClient import AioHTTPClient
from bilibili_api.clients.CurlCFFIClient import CurlCFFIClient
from bilibili_api.clients.HTTPXClient import HTTPXClient


CLIENTS = (HTTPXClient, AioHTTPClient, CurlCFFIClient)


@pytest.fixture
async def origin():
    async def echo(request):
        return web.json_response({
            "body": await request.text(),
            "content_type": request.content_type,
            "cookies": dict(request.cookies),
            "origin": request.headers.get("Origin"),
            "referer": request.headers.get("Referer"),
        })

    async def upload(request):
        parts = await request.multipart()
        captured = []
        async for field in parts:
            captured.append([field.name, field.filename, (await field.read()).decode()])
        return web.json_response(captured)

    async def redirect(request):
        response = web.Response(status=302, headers={"Location": "/echo"})
        response.set_cookie("session_fixture", "stored")
        return response

    async def wait(request):
        await asyncio.sleep(0.3)
        return web.Response(text="ready")

    async def websocket(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            if message.type is aiohttp.WSMsgType.BINARY:
                await socket.send_bytes(message.data)
        return socket

    app = web.Application()
    app.add_routes([
        web.route("*", "/echo", echo), web.post("/upload", upload),
        web.get("/redirect", redirect), web.get("/wait", wait), web.get("/ws", websocket),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        yield f"http://localhost:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("backend", CLIENTS)
async def test_form_raw_json_and_multipart(backend, origin, tmp_path):
    client = backend(timeout=2, trust_env=False)
    try:
        res = await client.request("POST", origin + "/echo", data={"a": "one two"})
        assert res.json()["body"] == "a=one+two"
        assert res.json()["content_type"] == "application/x-www-form-urlencoded"
        res = await client.request(
            "POST", origin + "/echo", data='{"a":1}', headers={
                "Content-Type": "application/json", "Origin": "https://example.test",
                "Referer": "https://example.test/page",
            },
        )
        assert res.json()["body"] == '{"a":1}'
        assert res.json()["content_type"] == "application/json"
        assert res.json()["origin"] == "https://example.test"
        assert res.json()["referer"] == "https://example.test/page"
        upload = tmp_path / "fixture.with.dots.txt"
        upload.write_bytes(b"fixture data")
        res = await client.request(
            "POST", origin + "/upload", data={"csrf": "fixture", "repeat": ["a", "b"]},
            files={"file": BiliAPIFile(str(upload), "text/plain")},
        )
        assert sorted(res.json()) == [
            ["csrf", None, "fixture"], ["file", upload.name, "fixture data"],
            ["repeat", None, "a"], ["repeat", None, "b"],
        ]
    finally:
        await client.close()


@pytest.mark.parametrize("backend", CLIENTS)
async def test_response_cookies_redirect_persistence_and_isolation(backend, origin):
    client = backend(timeout=2, trust_env=False)
    try:
        res = await client.request("GET", origin + "/redirect")
        assert res.code == 200
        assert res.url == origin + "/echo"
        assert res.cookies == {"session_fixture": "stored"}
        assert res.json()["cookies"] == {"session_fixture": "stored"}
        client.set_trust_env(False)
        res = await client.request("GET", origin + "/echo", cookies={"temporary": "one"})
        assert res.json()["cookies"] == {"session_fixture": "stored", "temporary": "one"}
        assert res.cookies == {}
        res = await client.request("GET", origin + "/echo")
        assert res.json()["cookies"] == {"session_fixture": "stored"}
        res = await client.request("GET", origin + "/redirect", allow_redirects=False)
        assert res.code == 302
    finally:
        await client.close()


@pytest.mark.parametrize("backend", CLIENTS)
async def test_timeout_maps_to_network_exception(backend, origin):
    client = backend(timeout=0.05, trust_env=False)
    try:
        with pytest.raises(NetworkException) as exc:
            await client.request("GET", origin + "/wait")
        assert exc.value.status == -1
    finally:
        await client.close()


@pytest.mark.parametrize("backend", (AioHTTPClient, CurlCFFIClient))
async def test_websocket_echo_and_close(backend, origin):
    client = backend(timeout=2, trust_env=False)
    try:
        socket = await client.ws_create(origin.replace("http:", "ws:") + "/ws")
        await client.ws_send(socket, b"fixture")
        assert await asyncio.wait_for(client.ws_recv(socket), 2) == (b"fixture", BiliWsMsgType.BINARY)
        await client.ws_close(socket)
    finally:
        await client.close()
