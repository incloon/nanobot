"""HydroApp channel: Handles REST APIs for Hydro-ESP32 and WebSocket for chat & control."""

from __future__ import annotations

import asyncio
import json
import uuid
import shutil
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger
from pydantic import Field
from aiohttp import web
import aiohttp

from nanobot.utils.media_decode import save_base64_data_url
from nanobot.config.paths import get_media_dir
from nanobot.bus.events import OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.config.schema import Base

if TYPE_CHECKING:
    from nanobot.session.manager import SessionManager


class HydroAppConfig(Base):
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 8766
    streaming: bool = True
    allow_from: list[str] = Field(default_factory=lambda: ["*"])


class HydroAppChannel(BaseChannel):
    name = "hydroapp"
    display_name = "HydroApp Channel"
    
    # Global dict to route ACKs to waiting tools: command -> Future
    pending_acks: dict[str, asyncio.Future] = {}

    def __init__(
        self,
        config: Any,
        bus: MessageBus,
        *,
        session_manager: SessionManager | None = None,
    ):
        if isinstance(config, dict):
            config = HydroAppConfig.model_validate(config)
        super().__init__(config, bus)
        self.config: HydroAppConfig = config
        self._session_manager = session_manager
        
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._running = False
        
        # chat_id -> set(WebSocketResponse)
        self._subs: dict[str, set[web.WebSocketResponse]] = {}
        # ws -> set(chat_ids)
        self._conn_chats: dict[web.WebSocketResponse, set[str]] = {}
        
        from nanobot.config.paths import get_workspace_path
        workspace = get_workspace_path()
        self._status_file = workspace / "hydro_status.json"
        self._history_file = workspace / "hydro_history.json"
        self._proactive_file = workspace / "proactive_message.txt"

        self._last_history_hour: str | None = None

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return HydroAppConfig().model_dump(by_alias=True)

    def _attach(self, ws: web.WebSocketResponse, chat_id: str) -> None:
        self._subs.setdefault(chat_id, set()).add(ws)
        self._conn_chats.setdefault(ws, set()).add(chat_id)

    def _cleanup_connection(self, ws: web.WebSocketResponse) -> None:
        chat_ids = self._conn_chats.pop(ws, set())
        for cid in chat_ids:
            subs = self._subs.get(cid)
            if subs is None:
                continue
            subs.discard(ws)
            if not subs:
                self._subs.pop(cid, None)

    async def _send_to_chat(self, chat_id: str, data: dict[str, Any]) -> None:
        if chat_id == "broadcast":
            # Broadcast to all connected clients
            for ws_set in self._subs.values():
                for ws in list(ws_set):
                    try:
                        await ws.send_str(json.dumps(data, ensure_ascii=False))
                    except Exception as e:
                        self.logger.debug(f"Failed to broadcast to ws: {e}")
                        self._cleanup_connection(ws)
            return

        subs = self._subs.get(chat_id)
        if not subs:
            return
        raw = json.dumps(data, ensure_ascii=False)
        for ws in list(subs):
            try:
                await ws.send_str(raw)
            except Exception as e:
                self.logger.debug(f"Failed to send to ws in chat {chat_id}: {e}")
                self._cleanup_connection(ws)

    async def start(self) -> None:
        self._running = True

        media_dir = get_media_dir("hydroapp")
        media_dir.mkdir(parents=True, exist_ok=True)

        app = web.Application()
        app.router.add_static("/api/hydro/media/", media_dir)
        app.router.add_get("/api/hydro/startup", self._handle_startup)
        app.router.add_post("/api/hydro/session/bind", self._handle_session_bind)
        app.router.add_get("/api/hydro/session/history", self._handle_session_history)
        app.router.add_post("/api/hydro/report", self._handle_report)
        app.router.add_get("/api/hydro/history", self._handle_history)
        app.router.add_get("/api/hydro/ws", self._handle_ws)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.config.host, self.config.port)
        await self._site.start()

        self.logger.info(f"HydroApp server listening on http://{self.config.host}:{self.config.port}")

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False

        if self._runner:
            await self._runner.cleanup()

        for ws_set in self._subs.values():
            for ws in list(ws_set):
                await ws.close()

        self._subs.clear()
        self._conn_chats.clear()

    async def send(self, msg: OutboundMessage) -> None:
        """Send complete messages (used by MessageTool for control instructions)."""
        content = msg.content
        metadata = msg.metadata or {}

        # Handle turn_end signal
        if metadata.get("_turn_end"):
            await self._send_to_chat(msg.chat_id, {
                "type": "turn_end",
                "chat_id": msg.chat_id
            })
            return

        # Handle transient progress updates (e.g. "🔧 read_file(...)")
        if metadata.get("_progress"):
            await self._send_to_chat(msg.chat_id, {
                "type": "progress",
                "content": content,
                "chat_id": msg.chat_id
            })
            return

        try:
            if content.startswith('{') and '"type":' in content:
                data = json.loads(content)
                if data.get("type") == "control":
                    data["chat_id"] = msg.chat_id
                    await self._send_to_chat(msg.chat_id, data)
                    return
        except json.JSONDecodeError:
            pass

        media_urls = []
        if msg.media:
            media_dir = get_media_dir("hydroapp")
            for path_str in msg.media:
                src_path = Path(path_str)
                if src_path.is_file():
                    safe_name = f"{uuid.uuid4().hex[:8]}_{src_path.name}"
                    dst_path = media_dir / safe_name
                    shutil.copyfile(src_path, dst_path)
                    media_urls.append(f"/api/hydro/media/{safe_name}")

        out_payload: dict[str, Any] = {
            "type": "message",
            "chat_id": msg.chat_id,
            "content": content
        }
        if media_urls:
            out_payload["media"] = media_urls

        # Send full message if not control
        await self._send_to_chat(msg.chat_id, out_payload)

    async def send_delta(
        self, chat_id: str, delta: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Deliver a streaming text chunk for the typewriter effect."""
        meta = metadata or {}
        if meta.get("_stream_end"):
            body: dict[str, Any] = {"type": "stream_end", "chat_id": chat_id}
        else:
            body = {
                "type": "delta",
                "chat_id": chat_id,
                "content": delta,
            }
        if meta.get("_stream_id"):
            body["stream_id"] = meta["_stream_id"]
        
        await self._send_to_chat(chat_id, body)

    async def send_reasoning_delta(
        self, chat_id: str, delta: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Deliver a streaming chunk of model reasoning/thinking content."""
        meta = metadata or {}
        body = {
            "type": "reasoning_delta",
            "chat_id": chat_id,
            "content": delta,
        }
        if meta.get("_stream_id"):
            body["stream_id"] = meta["_stream_id"]
        
        await self._send_to_chat(chat_id, body)

    async def send_reasoning_end(
        self, chat_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Mark the end of a reasoning stream segment."""
        meta = metadata or {}
        body: dict[str, Any] = {"type": "reasoning_end", "chat_id": chat_id}
        if meta.get("_stream_id"):
            body["stream_id"] = meta["_stream_id"]
        await self._send_to_chat(chat_id, body)

    async def _handle_startup(self, request: web.Request) -> web.Response:
        session_id = f"hydro-{uuid.uuid4().hex[:8]}"
        proactive_msg = None
        if self._proactive_file.exists():
            try:
                proactive_msg = self._proactive_file.read_text(encoding="utf-8").strip()
                self._proactive_file.unlink() # Delete after reading
            except Exception as e:
                self.logger.warning(f"Failed to read proactive message: {e}")
        
        if not proactive_msg:
            proactive_msg = "Welcome to your smart hydroponic garden! I'm here to help you grow your plants from seed to harvest. If you're just getting started, I can guide you through the planting process. What would you like to grow today?\n\n[Suggested Replies: \"Help me plant some seeds\", \"What is the current system status?\"]"
        
        if proactive_msg and self._session_manager:
            session_key = f"{self.name}:{session_id}"
            session = self._session_manager.get_or_create(session_key)
            session.messages.append({
                "role": "assistant",
                "content": proactive_msg,
                "timestamp": datetime.now().isoformat()
            })
            self._session_manager.save(session)

        return web.json_response({
            "status": "ok",
            "session_id": session_id,
            "proactive_message": proactive_msg
        })

    async def _handle_session_bind(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        
        session_id = data.get("session_id")
        if not session_id:
            return web.json_response({"error": "Missing session_id"}, status=400)
        
        is_new = True
        if self._session_manager:
            session_key = f"{self.name}:{session_id}"
            session = self._session_manager.get_or_create(session_key)
            is_new = len(session.messages) == 0
            # If we wanted to ensure it's saved, we could call save() here
            # self._session_manager.save(session)
            
        return web.json_response({
            "status": "ok",
            "session_id": session_id,
            "is_new": is_new
        })

    async def _handle_session_history(self, request: web.Request) -> web.Response:
        session_id = request.query.get("session_id")
        if not session_id:
            return web.json_response({"error": "Missing session_id"}, status=400)
        
        messages = []
        if self._session_manager:
            session_key = f"{self.name}:{session_id}"
            session = self._session_manager.get_or_create(session_key)
            for msg in session.messages:
                if msg.get("role") in ("user", "assistant"):
                    app_msg = {
                        "role": msg.get("role"),
                        "content": msg.get("content", ""),
                        "timestamp": msg.get("timestamp", "")
                    }
                    if msg.get("media"):
                        # Resolve media paths back to HTTP URLs
                        media_urls = []
                        for m in msg["media"]:
                            if isinstance(m, str):
                                file_name = Path(m).name
                                media_urls.append(f"/api/hydro/media/{file_name}")
                        if media_urls:
                            app_msg["media"] = media_urls
                    messages.append(app_msg)
        
        return web.json_response({
            "status": "ok",
            "data": messages
        })

    async def _handle_report(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        
        recorded = False
        try:
            now = datetime.now()
            current_hour_str = now.strftime("%Y-%m-%d %H:00:00")
            
            # Load existing status array
            status_list = []
            if self._status_file.exists():
                try:
                    content = self._status_file.read_text(encoding="utf-8")
                    status_list = json.loads(content)
                    if isinstance(status_list, dict):
                        status_list = [status_list]  # Migrate old format
                except json.JSONDecodeError:
                    pass
            
            data["_ts"] = now.timestamp()
            status_list.append(data)
            
            if self._last_history_hour is None:
                self._last_history_hour = current_hour_str
            
            if current_hour_str != self._last_history_hour:
                latest = status_list[-1]
                to_average = status_list[:-1]
                
                if to_average:
                    def _avg(k1, k2):
                        vals = [r.get(k1, {}).get(k2) for r in to_average]
                        vals = [v for v in vals if v is not None]
                        return sum(vals) / len(vals) if vals else 0
                    
                    def _max(k1, k2):
                        vals = [r.get(k1, {}).get(k2) for r in to_average]
                        vals = [v for v in vals if v is not None]
                        return max(vals) if vals else 0
                    
                    record = {
                        "timestamp": self._last_history_hour,
                        "air_temp": round(_avg("air_data", "air_temp"), 1),
                        "air_humidity": round(_avg("air_data", "air_humidity"), 1),
                        "water_temp": round(_avg("water_data", "water_temp"), 1),
                        "water_ec": int(_avg("water_data", "water_ec")),
                        "nutrient_active": _max("sys_state", "nutrient")
                    }
                    
                    history_lines = []
                    if self._history_file.exists():
                        history_lines = self._history_file.read_text(encoding="utf-8").strip().split('\n')
                    if len(history_lines) == 1 and history_lines[0] == '':
                        history_lines = []
                        
                    history_lines.append(json.dumps(record, ensure_ascii=False))
                    self._history_file.write_text("\n".join(history_lines), encoding="utf-8")
                    recorded = True
                
                status_list = [latest]
                self._last_history_hour = current_hour_str
            
            self._status_file.write_text(json.dumps(status_list, ensure_ascii=False), encoding="utf-8")
                
        except Exception as e:
            self.logger.error(f"Failed to save hydro report: {e}")
            return web.json_response({"error": "Internal Error"}, status=500)

        return web.json_response({
            "status": "ok",
            "recorded_history": recorded
        })

    async def _handle_history(self, request: web.Request) -> web.Response:
        limit_str = request.query.get("limit", "24")
        try:
            limit = int(limit_str)
        except ValueError:
            limit = 24
            
        data = []
        if self._history_file.exists():
            try:
                lines = self._history_file.read_text(encoding="utf-8").strip().split('\n')
                lines = [l for l in lines if l]
                for line in lines[-limit:]:
                    data.append(json.loads(line))
            except Exception as e:
                self.logger.error(f"Failed to read hydro history: {e}")
        
        return web.json_response({
            "status": "ok",
            "data": data
        })

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        session_id = request.query.get("session_id")
        if not session_id:
            raise web.HTTPBadRequest(reason="Missing session_id")

        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self._attach(ws, session_id)
        
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                        if payload.get("type") == "message":
                            content = payload.get("content", "")
                            raw_media = payload.get("media", [])
                            media_paths = []
                            if isinstance(raw_media, list):
                                media_dir = get_media_dir("hydroapp")
                                for item in raw_media:
                                    if isinstance(item, str) and item.startswith("data:"):
                                        try:
                                            saved = save_base64_data_url(item, media_dir)
                                            if saved:
                                                media_paths.append(saved)
                                        except Exception as e:
                                            self.logger.error(f"Media decode error: {e}")
                            
                            if content or media_paths:
                                # Prepend latest status to user's message
                                status_text = ""
                                if self._status_file.exists():
                                    try:
                                        status_list = json.loads(self._status_file.read_text(encoding="utf-8"))
                                        if isinstance(status_list, list) and status_list:
                                            latest = status_list[-1]
                                            latest_clean = {k: v for k, v in latest.items() if k != "_ts"}
                                            status_text = f"[Current System Status]\n{json.dumps(latest_clean, ensure_ascii=False)}\n\n"
                                    except Exception:
                                        pass
                                
                                await self._handle_message(
                                    sender_id="app",
                                    chat_id=session_id,
                                    content=status_text + content,
                                    media=media_paths if media_paths else None
                                )
                        elif payload.get("type") == "ack":
                            command = payload.get("command")
                            status = payload.get("status", "unknown")
                            if command:
                                future = self.pending_acks.get(command)
                                if future and not future.done():
                                    future.set_result(status)
                    except json.JSONDecodeError:
                        self.logger.warning("Received non-JSON message")
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    self.logger.error(f"WebSocket connection closed with exception {ws.exception()}")
        finally:
            self._cleanup_connection(ws)

        return ws
