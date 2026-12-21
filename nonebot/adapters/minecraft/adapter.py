import asyncio
from collections.abc import Generator
import contextlib
import inspect
import json
from typing import Any, cast
from urllib.parse import quote_plus, unquote_plus

from nonebot import get_plugin_config
from nonebot.adapters import Adapter as BaseAdapter
from nonebot.compat import type_validate_python
from nonebot.drivers import (
    URL,
    ASGIMixin,
    Driver,
    Request,
    WebSocket,
    WebSocketClientMixin,
    WebSocketServerSetup,
)
from nonebot.exception import WebSocketClosed
from nonebot.typing import overrides
from nonebot.utils import escape_tag

from . import event
from .bot import Bot
from .collator import Collator
from .config import Config
from .event import Event
from .exception import (
    ApiNotAvailable,
    NetworkError,
)
from .store import ResultStore
from .utils import API, DataclassEncoder, handle_api_result, log

RECONNECT_INTERVAL = 3.0
DEFAULT_MODELS: list[type[Event]] = []
for model_name in dir(event):
    model = getattr(event, model_name)
    if not inspect.isclass(model) or not issubclass(model, Event):
        continue
    DEFAULT_MODELS.append(model)


class Adapter(BaseAdapter):
    event_models = Collator(
        "Minecraft",
        DEFAULT_MODELS,
        (
            "post_type",
            "event_name",
            "sub_type",
        ),
    )

    _result_store = ResultStore()

    @overrides(BaseAdapter)
    def __init__(self, driver: Driver, **kwargs: Any):
        super().__init__(driver, **kwargs)
        self.minecraft_config: Config = get_plugin_config(Config)
        self.connections: dict[str, WebSocket] = {}
        self.tasks: set[asyncio.Task] = set()
        self._connecting: set[str] = set()
        self._setup()

    @classmethod
    @overrides(BaseAdapter)
    def get_name(cls) -> str:
        return "Minecraft"

    def _setup(self) -> None:
        if isinstance(self.driver, ASGIMixin):
            ws_setup = WebSocketServerSetup(URL("/minecraft/"), f"{self.get_name()} WS", self._handle_ws)
            self.setup_websocket_server(ws_setup)
            ws_setup = WebSocketServerSetup(URL("/minecraft/ws"), f"{self.get_name()} WS", self._handle_ws)
            self.setup_websocket_server(ws_setup)
            ws_setup = WebSocketServerSetup(URL("/minecraft/ws/"), f"{self.get_name()} WS", self._handle_ws)
            self.setup_websocket_server(ws_setup)

        if self.minecraft_config.minecraft_ws_urls:
            if not isinstance(self.driver, WebSocketClientMixin):
                log(
                    "WARNING",
                    (f"Current driver {self.config.driver} does not support websocket client connections! Ignored"),
                )
            else:
                self.on_ready(self._start_forward)
                self.driver.on_shutdown(self._stop_forward)

    async def _start_forward(self) -> None:
        for server_name in self.minecraft_config.minecraft_ws_urls.keys():
            for url in self.minecraft_config.minecraft_ws_urls[server_name]:
                try:
                    ws_url = URL(url)
                    if ws_url.host is None:
                        raise ValueError("WebSocket URL must include a host")
                    task = asyncio.create_task(self._forward_ws(server_name, ws_url))
                    task.add_done_callback(self.tasks.discard)
                    self.tasks.add(task)
                except Exception as e:
                    log(
                        "ERROR",
                        f"<r><bg #f8bbd0>Bad url {escape_tag(url)} "
                        "in minecraft forward websocket config</bg #f8bbd0></r>",
                        e,
                    )

    async def _stop_forward(self) -> None:
        for task in self.tasks:
            if not task.done():
                task.cancel()

        await asyncio.gather(
            *(asyncio.wait_for(task, timeout=10) for task in self.tasks),
            return_exceptions=True,
        )

    def _cleanup_bot(self, bot: Bot) -> None:
        self.connections.pop(bot.self_id, None)
        if self.bots.get(bot.self_id) is bot:
            with contextlib.suppress(Exception):
                self.bot_disconnect(bot)

    async def _forward_ws(self, server_name: str, url: URL) -> None:
        headers = {
            "x-self-name": quote_plus(server_name),
            "x-client-origin": "nonebot",
        }
        if self.minecraft_config.minecraft_access_token:
            headers["Authorization"] = f"Bearer {self.minecraft_config.minecraft_access_token}"

        while True:
            if server_name in self.bots or server_name in self._connecting:
                log(
                    "WARNING",
                    f"There's already a bot {escape_tag(server_name)}, "
                    f"forward connection to {escape_tag(str(url))} will retry",
                )
                await asyncio.sleep(RECONNECT_INTERVAL)
                continue

            # 与入站握手共用预留集合，避免并发连接覆盖同一 Bot。
            self._connecting.add(server_name)
            bot: Bot | None = None
            try:
                request = Request("GET", url, headers=headers, timeout=30.0)
                async with self.websocket(request) as ws:
                    log(
                        "DEBUG",
                        f"WebSocket Connection to {escape_tag(str(url))} established",
                    )
                    try:
                        bot = Bot(self, server_name)
                        self.bot_connect(bot)
                        self.connections[server_name] = ws
                    except Exception:
                        if bot is not None:
                            self._cleanup_bot(bot)
                        raise
                    finally:
                        self._connecting.discard(server_name)
                    log(
                        "INFO",
                        f"<y>Bot {escape_tag(server_name)}</y> connected",
                    )
                    try:
                        while True:
                            data = await ws.receive()
                            try:
                                json_data = json.loads(data)
                            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                                log(
                                    "WARNING",
                                    f"Ignoring invalid JSON from {escape_tag(server_name)}: {e}",
                                )
                                continue
                            event = self.json_to_event(json_data, server_name)
                            if not event:
                                continue
                            task = asyncio.create_task(bot.handle_event(event))
                            task.add_done_callback(self.tasks.discard)
                            self.tasks.add(task)
                    except WebSocketClosed as e:
                        log(
                            "ERROR",
                            "<r><bg #f8bbd0>WebSocket Closed</bg #f8bbd0></r>",
                            e,
                        )
                    except Exception as e:
                        log(
                            "ERROR",
                            (
                                "<r><bg #f8bbd0>"
                                "Error while process data from websocket"
                                f"{escape_tag(str(url))}. Trying to reconnect..."
                                "</bg #f8bbd0></r>"
                            ),
                            e,
                        )
                    finally:
                        if bot is not None:
                            self._cleanup_bot(bot)
                            bot = None

            except Exception as e:
                log(
                    "ERROR",
                    "<r><bg #f8bbd0>Error while setup websocket to "
                    f"{escape_tag(str(url))}. Trying to reconnect...</bg #f8bbd0></r>",
                    e,
                )
            finally:
                self._connecting.discard(server_name)

            await asyncio.sleep(RECONNECT_INTERVAL)

    async def send_websocket_message(self, bot_id: str, api: str, data: Any) -> Any:
        if not (websocket := self.connections.get(bot_id, None)):
            raise NetworkError(f"Bot {bot_id} is not connected.")
        seq = self._result_store.get_seq()
        timeout = cast(float, self.config.api_timeout)
        if isinstance(data, dict) and data.get("_timeout") is not None:
            timeout = cast(float, data["_timeout"])
        json_data = json.dumps({"api": api, "data": data, "echo": str(seq)}, cls=DataclassEncoder)
        self._result_store.register(bot_id, seq)
        try:
            try:
                await websocket.send(json_data)
            except Exception as e:
                raise NetworkError(f"WebSocket call api {api} failed") from e
            return handle_api_result(await self._result_store.fetch(bot_id, seq, timeout))
        except asyncio.TimeoutError:
            raise NetworkError(f"WebSocket call api {api} timeout") from None
        finally:
            self._result_store.discard(bot_id, seq)

    @overrides(BaseAdapter)
    async def _call_api(self, bot: Bot, api: str, **data: Any) -> Any:
        log("DEBUG", f"Bot {bot.self_id} calling API <y>{api}</y>")
        api_handler: API | None = getattr(bot.__class__, api, None)
        if api_handler is None:
            raise ApiNotAvailable(f"API {api} is not available.")
        return await api_handler(bot, **data)

    async def _handle_ws(self, websocket: WebSocket) -> None:
        if not (ori_self_id := websocket.request.headers.get("x-self-name")):
            log("WARNING", "Missing X-Self-Name Header")
            await websocket.close(1008, "Missing X-Self-Name Header")
            return

        if websocket.request.headers.get("x-client-origin") == "nonebot":
            log("WARNING", "X-Client-Origin Header cannot be nonebot")
            await websocket.close(1008, "X-Client-Origin Header cannot be nonebot")
            return

        self_id = unquote_plus(ori_self_id)

        if self_id in self.bots or self_id in self._connecting:
            log("WARNING", f"There's already a bot {self_id}, ignored")
            await websocket.close(1008, "Duplicate X-Self-Name")
            return

        if token_config := self.minecraft_config.minecraft_access_token:
            auth_header = websocket.request.headers.get("Authorization")
            if not auth_header:
                log("WARNING", "Missing Authorization Header")
                await websocket.close(1008, "Missing Authorization Header")
                return
            if auth_header != f"Bearer {token_config}":
                log("WARNING", "Invalid Authorization Header")
                await websocket.close(1008, "Invalid Authorization Header")
                return

        # 在任何 await 之前预留 ID，避免并发握手同时通过重复检查。
        self._connecting.add(self_id)
        bot: Bot | None = None
        try:
            bot = Bot(self, self_id)
            await websocket.accept()
            self.connections[self_id] = websocket
            self.bot_connect(bot)
        except Exception as e:
            self.connections.pop(self_id, None)
            if bot is not None:
                self._cleanup_bot(bot)
            with contextlib.suppress(Exception):
                await websocket.close(1008, "Bot connection setup failed")
            log("ERROR", f"Failed to set up WebSocket for bot {escape_tag(self_id)}", e)
            raise
        finally:
            self._connecting.discard(self_id)

        assert bot is not None
        log("INFO", f"<y>Bot {escape_tag(self_id)}</y> connected")

        try:
            while True:
                data = await websocket.receive()
                try:
                    json_data = json.loads(data)
                except (json.JSONDecodeError, UnicodeDecodeError) as e:
                    log("WARNING", f"Ignoring invalid JSON from {escape_tag(self_id)}: {e}")
                    continue
                if event := self.json_to_event(json_data, self_id):
                    task = asyncio.create_task(bot.handle_event(event))
                    task.add_done_callback(self.tasks.discard)
                    self.tasks.add(task)
        except WebSocketClosed:
            log("WARNING", f"WebSocket for Bot {escape_tag(self_id)} closed by peer")
        except Exception as e:
            log(
                "ERROR",
                "<r><bg #f8bbd0>Error while process data from websocket "
                f"for bot {escape_tag(self_id)}.</bg #f8bbd0></r>",
                e,
            )
        finally:
            with contextlib.suppress(Exception):
                await websocket.close()
            self.connections.pop(self_id, None)
            self.bot_disconnect(bot)

    @classmethod
    def add_custom_model(cls, *model: type[Event]) -> None:
        """插入或覆盖一个自定义的 Event 类型。

        参数:
            model: 自定义的 Event 类型
        """
        cls.event_models.add_model(*model)

    @classmethod
    def get_event_model(cls, data: dict[str, Any]) -> Generator[type[Event], None, None]:
        """根据事件获取对应 `Event Model` 及 `FallBack Event Model` 列表。"""
        yield from cls.event_models.get_model(data)

    @classmethod
    def json_to_event(cls, json_data: Any, self_id: str | None = None) -> Event | None:
        """将 json 数据转换为 Event 对象。

        如果为 API 调用返回数据且提供了 Event 对应 Bot，则将数据存入 ResultStore。

        参数:
            json_data: json 数据
            self_id: 当前 Event 对应的 Bot

        返回:
            Event 对象，如果解析失败或为 API 调用返回数据，则返回 None
        """
        if not isinstance(json_data, dict):
            return None

        if json_data.get("post_type") == "response":
            if self_id is None:
                log("WARNING", "Ignoring API response without a bot id")
                return
            cls._result_store.add_result(json_data, self_id)
            return

        try:
            for model in cls.get_event_model(json_data):
                try:
                    event = type_validate_python(model, json_data)
                    break
                except Exception as e:
                    log("DEBUG", "Event Parser Error", e)
                    if cls.event_models.is_model_for_event(model, json_data):
                        log("WARNING", f"Discarding malformed event from {escape_tag(self_id or 'unknown')}")
                        return None
            else:
                event = type_validate_python(Event, json_data)

            if self_id is not None and event.server_name != self_id:
                log(
                    "WARNING",
                    f"Discarding event from {escape_tag(self_id)} "
                    f"with mismatched server_name {escape_tag(event.server_name)}",
                )
                return None
            return event
        except Exception as e:
            log(
                "ERROR",
                f"<r><bg #f8bbd0>Failed to parse event. Raw: {escape_tag(str(json_data))}</bg #f8bbd0></r>",
                e,
            )
