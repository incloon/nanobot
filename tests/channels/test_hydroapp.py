import asyncio
import json
import uuid
import pytest
import websockets
import urllib.request
from typing import Any

from aiohttp import web
from nanobot.channels.hydroapp import HydroAppChannel, HydroAppConfig
from nanobot.bus.queue import MessageBus
from nanobot.bus.events import OutboundMessage

@pytest.fixture
def bus():
    return MessageBus()

@pytest.fixture
def config():
    return HydroAppConfig(enabled=True, host="127.0.0.1", port=8766, streaming=True)

@pytest.mark.asyncio
async def test_hydroapp_all_output_types(bus, config, tmp_path, monkeypatch):
    """
    Test that the HydroAppChannel correctly formats and outputs all required payload types:
    - Delta (message streaming)
    - Stream End
    - Reasoning Delta (thinking streaming)
    - Reasoning End
    - Progress (tool hints)
    - Turn End
    - Control (device JSON command)
    - Full Message (with media/attachments)
        """
    # Mock workspace so file operations in channel don't fail
    monkeypatch.setattr("nanobot.channels.hydroapp.get_media_dir", lambda *a: tmp_path / "media")
    
    # We need a mocked SessionManager to test startup logic
    class MockSessionManager:
        def get_or_create(self, key):
            class MockSession:
                messages = []
            return MockSession()
        def save(self, session):
            pass
    
    channel = HydroAppChannel(config, bus, session_manager=MockSessionManager())
    # mock paths directly
    channel._status_file = tmp_path / "hydro_status.json"
    channel._history_file = tmp_path / "hydro_history.json"
    channel._proactive_file = tmp_path / "proactive_message.txt"

    await channel.start()
    
    import aiohttp
    # and push OutboundMessage to the bus, then assert what the WS client receives.
    async with aiohttp.ClientSession() as session:
        # 1. Test REST Startup
        async with session.get("http://127.0.0.1:8766/api/hydro/startup") as resp:
            assert resp.status == 200
            startup_data = await resp.json()
            assert "session_id" in startup_data
            session_id = startup_data["session_id"]
            
        async with session.ws_connect(f"ws://127.0.0.1:8766/api/hydro/ws?session_id={session_id}") as ws:
            # Yield control so server can register the connection
            await asyncio.sleep(0.1)

            # Define a helper to receive JSON
            async def recv_json():
                msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                assert msg.type == aiohttp.WSMsgType.TEXT
                return json.loads(msg.data)
            
            # --- Test Type: PROGRESS ---
            await channel.send(OutboundMessage(
                channel="hydroapp", chat_id=session_id, content="🔧 read_file", metadata={"_progress": True}
            ))
            payload = await recv_json()
            assert payload["type"] == "progress"
            assert payload["content"] == "🔧 read_file"
            
            # --- Test Type: REASONING DELTA ---
            await channel.send_reasoning_delta(session_id, "I am thinking", metadata={"_stream_id": "r1"})
            payload = await recv_json()
            assert payload["type"] == "reasoning_delta"
            assert payload["content"] == "I am thinking"
            
            # --- Test Type: REASONING END ---
            await channel.send_reasoning_end(session_id)
            payload = await recv_json()
            assert payload["type"] == "reasoning_end"

            # --- Test Type: DELTA ---
            await channel.send_delta(session_id, "Hello user", metadata={"_stream_id": "m1"})
            payload = await recv_json()
            assert payload["type"] == "delta"
            assert payload["content"] == "Hello user"
            
            # --- Test Type: STREAM END ---
            await channel.send_delta(session_id, "", metadata={"_stream_end": True})
            payload = await recv_json()
            assert payload["type"] == "stream_end"
            
            # --- Test Type: CONTROL COMMAND ---
            control_json = json.dumps({"type": "control", "command": "set_lamp", "value": 1})
            await channel.send(OutboundMessage(
                channel="hydroapp", chat_id=session_id, content=control_json
            ))
            payload = await recv_json()
            assert payload["type"] == "control"
            assert payload["command"] == "set_lamp"
            assert payload["value"] == 1
            
            # --- Test Type: FULL MESSAGE W/ MEDIA ---
            # Mock an existing file
            img_path = tmp_path / "test.png"
            img_path.write_bytes(b"mock_image")
            
            await channel.send(OutboundMessage(
                channel="hydroapp", chat_id=session_id, content="Here is an image", media=[str(img_path)]
            ))
            payload = await recv_json()
            assert payload["type"] == "message"
            assert payload["content"] == "Here is an image"
            assert "media" in payload
            assert len(payload["media"]) == 1
            assert payload["media"][0].startswith("/api/hydro/media/")
            
            # --- Test Type: TURN END ---
            await channel.send(OutboundMessage(
                channel="hydroapp", chat_id=session_id, content="", metadata={"_turn_end": True}
            ))
            payload = await recv_json()
            assert payload["type"] == "turn_end"

    await channel.stop()
