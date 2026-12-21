import asyncio
import json
from urllib.parse import quote_plus

from fakes import FakeWebSocket, FakeWebSocketContext
import nonebot
from nonebot.adapters.minecraft import (
    Adapter,  # type: ignore
    Bot,
)
from nonebot.drivers import URL
from nonebot.exception import WebSocketClosed
from nonebug import App
import pytest

ORIGINAL_ASYNCIO_SLEEP = asyncio.sleep


@pytest.mark.asyncio
async def test_ws_server(app: App):
    adapter = nonebot.get_adapter(Adapter)

    async with app.test_server() as ctx:
        client = ctx.get_client()
        headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
        client.headers.update(headers)
        async with client.websocket_connect("/minecraft/ws", headers=headers) as ws:
            await asyncio.sleep(1)
            assert "Server" in nonebot.get_bots()
            assert "Server" in adapter.bots
            await ws.close()

        await asyncio.sleep(1)
        assert "Server" not in nonebot.get_bots()
        assert "Server" not in adapter.bots


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, "Missing X-Self-Name Header"),
        (
            {"x-self-name": quote_plus("Server"), "x-client-origin": "nonebot"},
            "X-Client-Origin Header cannot be nonebot",
        ),
        ({"x-self-name": quote_plus("Server")}, "Missing Authorization Header"),
        ({"x-self-name": quote_plus("Server"), "Authorization": "Bearer wrong"}, "Invalid Authorization Header"),
    ],
)
async def test_ws_server_rejects_invalid_handshake(app: App, headers: dict[str, str], reason: str):
    adapter = nonebot.get_adapter(Adapter)
    websocket = FakeWebSocket(headers)

    await adapter._handle_ws(websocket)  # type: ignore[arg-type]

    assert websocket.close_code == 1008
    assert websocket.close_reason == reason


@pytest.mark.asyncio
async def test_ws_server_rejects_duplicate_self_name(app: App):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(headers)
    bot = Bot(adapter, "Server")
    adapter.bot_connect(bot)

    try:
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]
    finally:
        adapter.bot_disconnect(bot)

    assert websocket.accepted is False
    assert websocket.close_code == 1008
    assert websocket.close_reason == "Duplicate X-Self-Name"


@pytest.mark.asyncio
async def test_ws_server_rejects_concurrent_duplicate_self_name(app: App):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    accept_release = asyncio.Event()

    class PausedAcceptWebSocket(FakeWebSocket):
        async def accept(self):
            await accept_release.wait()
            await super().accept()

    first_websocket = PausedAcceptWebSocket(headers)
    second_websocket = FakeWebSocket(headers)
    first_task = asyncio.create_task(adapter._handle_ws(first_websocket))  # type: ignore[arg-type]
    await asyncio.sleep(0)

    try:
        await adapter._handle_ws(second_websocket)  # type: ignore[arg-type]
    finally:
        accept_release.set()
        await first_task

    assert first_websocket.accepted is True
    assert second_websocket.accepted is False
    assert second_websocket.close_reason == "Duplicate X-Self-Name"
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_ws_server_cleans_up_when_bot_registration_fails(app: App, monkeypatch):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(headers)

    def fail_connect(bot):
        adapter.bots[bot.self_id] = bot
        raise RuntimeError("registration failed")

    monkeypatch.setattr(adapter, "bot_connect", fail_connect)

    with pytest.raises(RuntimeError, match="registration failed"):
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]

    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots
    assert "Server" not in adapter._connecting
    assert websocket.close_reason == "Bot connection setup failed"


@pytest.mark.asyncio
async def test_ws_server_skips_invalid_json_frame(app: App):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(headers, ["invalid json"])
    adapter._result_store.register("Server", 1)
    future = adapter._result_store._futures[("Server", 1)]
    websocket.messages.append(json.dumps({"post_type": "response", "echo": "1", "status": "OK", "data": "result"}))

    try:
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]
    finally:
        adapter._result_store.discard("Server", 1)

    assert future.result()["data"] == "result"
    assert websocket.accepted is True
    assert websocket.close_code == 1000
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots
    assert "Server" not in nonebot.get_bots()


@pytest.mark.asyncio
async def test_ws_server_skips_invalid_utf8_frame(app: App):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(headers, [b"\xff"])
    adapter._result_store.register("Server", 1)
    future = adapter._result_store._futures[("Server", 1)]
    websocket.messages.append(json.dumps({"post_type": "response", "echo": "1", "status": "OK", "data": "result"}))

    try:
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]
    finally:
        adapter._result_store.discard("Server", 1)

    assert future.result()["data"] == "result"
    assert websocket.accepted is True
    assert websocket.close_code == 1000
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_ws_server_releases_reservation_when_bot_creation_fails(app: App, monkeypatch):
    import nonebot.adapters.minecraft.adapter as adapter_module

    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(headers)

    def fail_bot(*args, **kwargs):
        raise RuntimeError("bot init failed")

    monkeypatch.setattr(adapter_module, "Bot", fail_bot)

    with pytest.raises(RuntimeError, match="bot init failed"):
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]

    assert "Server" not in adapter._connecting
    assert "Server" not in adapter.bots
    assert "Server" not in adapter.connections
    assert websocket.close_reason == "Bot connection setup failed"


@pytest.mark.asyncio
async def test_ws_server_stores_response_payload_without_event_task(app: App):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    websocket = FakeWebSocket(
        headers,
        [json.dumps({"post_type": "response", "echo": "1", "status": "OK", "data": "result"})],
    )
    adapter._result_store.register("Server", 1)
    future = adapter._result_store._futures[("Server", 1)]

    try:
        await adapter._handle_ws(websocket)  # type: ignore[arg-type]
    finally:
        adapter._result_store.discard("Server", 1)

    assert future.result() == {"post_type": "response", "echo": "1", "status": "OK", "data": "result"}
    assert websocket.accepted is True
    assert websocket.close_code == 1000
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_forward_ws_tracks_event_task(app: App, monkeypatch):
    adapter = nonebot.get_adapter(Adapter)
    headers = {"x-self-name": quote_plus("Server"), "Authorization": "Bearer test_access_token"}
    started = asyncio.Event()
    handled = asyncio.Event()
    release = asyncio.Event()
    websocket = FakeWebSocket(
        headers,
        [
            b"\xff",
            "invalid json",
            json.dumps(
                {
                    "timestamp": 0,
                    "post_type": "notice",
                    "event_name": "ServerStartedEvent",
                    "server_name": "Server",
                    "sub_type": "server_started",
                    "server_version": "1.20.1",
                    "server_type": "spigot",
                }
            ),
        ],
    )

    def fake_websocket(request):
        return FakeWebSocketContext(websocket)

    async def fake_handle_event(self, event):
        started.set()
        await release.wait()
        handled.set()

    async def fake_receive():
        if websocket.messages:
            return websocket.messages.pop(0)
        await release.wait()
        raise WebSocketClosed(1000, "closed")

    async def stop_after_reconnect(interval):
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "websocket", fake_websocket)
    monkeypatch.setattr(Bot, "handle_event", fake_handle_event)
    monkeypatch.setattr(websocket, "receive", fake_receive)
    monkeypatch.setattr(asyncio, "sleep", stop_after_reconnect)

    task = asyncio.create_task(adapter._forward_ws("Server", URL("ws://minecraft/ws")))

    await asyncio.wait_for(started.wait(), timeout=1)
    assert adapter.tasks
    release.set()
    await asyncio.wait_for(handled.wait(), timeout=1)

    with pytest.raises(asyncio.CancelledError):
        await task

    await ORIGINAL_ASYNCIO_SLEEP(0)

    assert adapter.tasks == set()
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_forward_ws_cleans_up_when_bot_registration_fails(app: App, monkeypatch):
    adapter = nonebot.get_adapter(Adapter)
    websocket = FakeWebSocket()

    def fake_websocket(request):
        return FakeWebSocketContext(websocket)

    def fail_connect(bot):
        adapter.bots[bot.self_id] = bot
        adapter.connections[bot.self_id] = websocket
        raise RuntimeError("registration failed")

    async def stop_after_reconnect(interval):
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "websocket", fake_websocket)
    monkeypatch.setattr(adapter, "bot_connect", fail_connect)
    monkeypatch.setattr(asyncio, "sleep", stop_after_reconnect)

    with pytest.raises(asyncio.CancelledError):
        await adapter._forward_ws("Server", URL("ws://minecraft/ws"))

    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["connected", "connecting"])
async def test_forward_ws_skips_when_server_name_in_use(app: App, monkeypatch, state: str):
    adapter = nonebot.get_adapter(Adapter)
    websocket_called = False
    connected_bot: Bot | None = None

    if state == "connected":
        connected_bot = Bot(adapter, "Server")
        adapter.bot_connect(connected_bot)
    else:
        adapter._connecting.add("Server")

    def fake_websocket(request):
        nonlocal websocket_called
        websocket_called = True
        return FakeWebSocketContext(FakeWebSocket())

    async def stop_after_reconnect(interval):
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "websocket", fake_websocket)
    monkeypatch.setattr(asyncio, "sleep", stop_after_reconnect)

    try:
        with pytest.raises(asyncio.CancelledError):
            await adapter._forward_ws("Server", URL("ws://minecraft/ws"))
    finally:
        adapter._connecting.discard("Server")
        if connected_bot is not None:
            adapter.bot_disconnect(connected_bot)

    assert websocket_called is False
    assert "Server" not in adapter.connections
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_start_forward_rejects_url_without_host(app: App):
    adapter = nonebot.get_adapter(Adapter)
    old_urls = adapter.minecraft_config.minecraft_ws_urls
    adapter.minecraft_config.minecraft_ws_urls = {"Server": ["not-a-url"]}

    try:
        await adapter._start_forward()
    finally:
        adapter.minecraft_config.minecraft_ws_urls = old_urls

    assert not adapter.tasks
    assert "Server" not in adapter.bots


@pytest.mark.asyncio
async def test_stop_forward_cancels_tracked_tasks(app: App):
    adapter = nonebot.get_adapter(Adapter)
    started = asyncio.Event()

    async def wait_forever():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(wait_forever())
    task.add_done_callback(adapter.tasks.discard)
    adapter.tasks.add(task)

    await asyncio.wait_for(started.wait(), timeout=1)

    await adapter._stop_forward()
    await ORIGINAL_ASYNCIO_SLEEP(0)

    assert task.cancelled()
    assert adapter.tasks == set()
