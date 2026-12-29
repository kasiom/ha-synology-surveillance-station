"""Exercise Synology's WebSocket fallback through an actual local HTTP source."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from .helpers import load_module

api_module = load_module("api")
web_stream_module = load_module("web_stream")

INIT = b"\x00\x00\x00\x08ftyp\x00\x00\x00\x08moov"
MEDIA = b"\x00\x00\x00\x08moof\x00\x00\x00\x08mdat"


def _packet(payload: bytes, fields: bytes = b"mediaType=1") -> bytes:
    return (4 + len(fields)).to_bytes(4, "big") + fields + payload


@pytest.fixture(params=["third_party", "legacy"])
async def nas(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[int, list[str], list[str], list[str | None], list[str]]]:
    """Simulate the API login, camera list and stream endpoints."""
    if request.config.pluginmanager.hasplugin("socket"):
        request.getfixturevalue("socket_enabled")
    logins: list[str] = []
    logouts: list[str] = []
    profiles: list[str | None] = []
    keepalives: list[str] = []
    login_mode = request.param

    async def third_party_login(request: web.Request) -> web.Response:
        data = await request.post()
        assert not request.query
        assert data == {"account": "viewer", "passwd": "example"}
        if login_mode == "legacy":
            return web.json_response({"success": False, "error": {"code": 101}})
        sid = f"session-{len(logins) + 1}"
        logins.append(sid)
        return web.json_response({"success": True, "data": {"sid": sid}})

    async def login(request: web.Request) -> web.Response:
        assert login_mode == "legacy"
        assert "X-SYNO-TOKEN" not in request.headers
        data = await request.post()
        assert not request.query
        assert data["api"] == "SYNO.API.Auth"
        assert data["method"] == "login"
        assert data["account"] == "viewer"
        assert data["passwd"] == "example"
        sid = f"session-{len(logins) + 1}"
        logins.append(sid)
        return web.json_response({"success": True, "data": {"sid": sid, "synotoken": "video"}})

    async def camera_list(request: web.Request) -> web.Response:
        assert request.query["_sid"] in logins
        return web.json_response({"success": True, "data": {"cameras": [{"camId": "8"}]}})

    async def logout(request: web.Request) -> web.Response:
        logouts.append(request.query["_sid"])
        return web.json_response({"success": True})

    async def keepalive(request: web.Request) -> web.Response:
        keepalives.append(request.query["_sid"])
        return web.json_response({"success": True})

    async def video(request: web.Request) -> web.WebSocketResponse:
        assert request.query["_sid"] in logins
        assert request.query["camId"] == "8"
        profiles.append(request.query.get("profile"))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_bytes(_packet(MEDIA))
        await ws.send_bytes(_packet(INIT))
        await ws.send_bytes(_packet(MEDIA, b"mediaType=2"))
        await ws.send_bytes(_packet(MEDIA))
        await ws.send_bytes(_packet(b"", b"close=1"))
        await ws.close()
        return ws

    app = web.Application()
    path = "/webapi/SurveillanceStation/ThirdParty"
    app.router.add_post(f"{path}/Auth/Login/v1", third_party_login)
    app.router.add_post("/webapi/auth.cgi", login)
    app.router.add_get(f"{path}/Camera/List/v1", camera_list)
    app.router.add_get(f"{path}/Auth/Logout/v1", logout)
    app.router.add_get("/webapi/SurveillanceStation/Recording/Keepalive/v5", keepalive)
    app.router.add_get("/ss_webstream_task/", video)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield runner.addresses[0][1], logins, logouts, profiles, keepalives
    finally:
        await runner.cleanup()


async def test_loopback_stream_reopens_with_new_session_and_mp4_header(nas) -> None:
    port, logins, logouts, profiles, _ = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        api.apis["SYNO.API.Auth"] = api_module.ApiDescriptor("SYNO.API.Auth", "auth.cgi", 1, 6)
        api.sid = "main-session"
        bridge = web_stream_module.SurveillanceWebStream(api)
        try:
            for profile in (0, 0, 2):
                source = await bridge.async_source(8, profile)
                assert source.startswith("http://127.0.0.1:")
                assert source.endswith(f"/8/{profile}/live.ts")
                async with http.get(source.removesuffix("live.ts") + "source.mp4") as response:
                    assert response.status == 200
                    assert response.content_type == "video/mp4"
                    assert await response.read() == INIT + MEDIA
            async with http.get(source.removesuffix("/8/2/live.ts") + "/9/2/live.ts") as response:
                assert response.status == 404
            assert logins == logouts == ["session-1", "session-2", "session-3"]
            assert api.sid == "main-session"
            assert profiles == [None, None, "2"]
        finally:
            await bridge.async_close()
        assert await bridge.async_source(8, 0) is None


async def test_overlapping_profiles_share_only_the_stream_session(nas) -> None:
    """Closing one profile must leave the other profile and polling logged in."""
    port, logins, logouts, _, _ = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        api.apis["SYNO.API.Auth"] = api_module.ApiDescriptor("SYNO.API.Auth", "auth.cgi", 1, 6)
        api.sid, api.synotoken = "main", "polling"
        async with api.async_open_web_stream(8, 0) as primary:
            async with api.async_open_web_stream(8, 2) as secondary:
                assert logins == ["session-1"]
                assert await secondary.receive_bytes() == _packet(MEDIA)
            assert not logouts
            assert await primary.receive_bytes() == _packet(MEDIA)
        assert logouts == logins
        assert (api.sid, api.synotoken) == ("main", "polling")


async def test_live_source_remuxes_video_for_go2rtc(nas, monkeypatch) -> None:
    """The public source must return MPEG-TS and copy the original video track."""
    port, _, _, _, _ = nas
    packet = b"\x47" + bytes(187)
    process = AsyncMock()
    process.stdout.readexactly.return_value = packet
    process.stdout.read.return_value = b""
    process.returncode = None
    process.kill = lambda: None
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(web_stream_module.asyncio, "create_subprocess_exec", launch)
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        api.apis["SYNO.API.Auth"] = api_module.ApiDescriptor("SYNO.API.Auth", "auth.cgi", 1, 6)
        bridge = web_stream_module.SurveillanceWebStream(api, "configured-ffmpeg")
        try:
            source = await bridge.async_source(8, 2)
            async with http.get(source) as response:
                assert response.status == 200
                assert response.content_type == "video/mp2t"
                assert await response.read() == packet
            args = launch.call_args.args
            assert args[0] == "configured-ffmpeg"
            assert args[args.index("-i") + 1] == source.removesuffix("live.ts") + "source.mp4"
            assert args[args.index("-c:v") + 1] == "copy"
            assert args[args.index("-f", args.index("-c:v")) + 1] == "mpegts"
            process.communicate.assert_awaited_once()
        finally:
            await bridge.async_close()


async def test_web_stream_keepalive_uses_documented_path(nas, monkeypatch) -> None:
    port, _, _, _, keepalives = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        stream = AsyncMock()
        stream.closed = False

        async def send(_message: str) -> None:
            if stream.send_str.await_count == 6:
                stream.closed = True

        stream.send_str.side_effect = send
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        await api._async_web_stream_keepalive(
            stream, api_module._WebStreamSession({"_sid": "stream-session"}, {8})
        )
        assert stream.send_str.await_count == 6
        assert keepalives == ["stream-session"]
        stream.close.assert_not_awaited()


async def test_failed_web_login_does_not_retry_with_credentials_in_url(nas, monkeypatch) -> None:
    port, _, _, _, _ = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        login = AsyncMock(side_effect=api_module.SynologyApiError("failed", 400))
        web_request = AsyncMock(side_effect=api_module.SynologyApiError("failed", 101))
        monkeypatch.setattr(api, "_async_login_session", login)
        monkeypatch.setattr(api, "_async_web_request", web_request)
        with pytest.raises(api_module.SynologyApiError):
            await api._async_start_web_session()
        web_request.assert_awaited_once_with(
            "ThirdParty/Auth/Login/v1", {"account": "viewer", "passwd": "example"}, method="POST"
        )
        login.assert_awaited_once()


async def test_web_login_does_not_retry_other_api_errors(nas, monkeypatch) -> None:
    port, _, _, _, _ = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        web_request = AsyncMock(side_effect=api_module.SynologyApiError("failed", 400))
        login = AsyncMock()
        monkeypatch.setattr(api, "_async_web_request", web_request)
        monkeypatch.setattr(api, "_async_login_session", login)
        with pytest.raises(api_module.SynologyApiError) as error:
            await api._async_start_web_session()
        assert error.value.code == 400
        login.assert_not_awaited()


async def test_keepalive_failure_closes_stream_without_logging_session(nas, monkeypatch, caplog):
    port, _, _, _, _ = nas
    async with aiohttp.ClientSession() as http:
        api = api_module.SynologySurveillanceApi(
            http, "127.0.0.1", port, "viewer", "example", use_ssl=False, verify_ssl=True
        )
        stream = AsyncMock()
        stream.closed = False
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(
            api,
            "_async_web_request",
            AsyncMock(side_effect=api_module.SynologyApiError("private-session", 105)),
        )
        with caplog.at_level("DEBUG", logger=api_module.__name__):
            await api._async_web_stream_keepalive(
                stream, api_module._WebStreamSession({"_sid": "private-session"}, {8})
            )
        stream.close.assert_awaited_once()
        assert "105" in caplog.text
        assert "private-session" not in caplog.text
