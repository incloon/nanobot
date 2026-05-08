"""Tools for controlling the Hydro-ESP32 hydroponic system."""

import json
import asyncio
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.schema import NumberSchema, StringSchema, tool_parameters_schema
from nanobot.agent.tools.context import ToolContext
from nanobot.bus.events import OutboundMessage, InboundMessage


@tool_parameters(
    tool_parameters_schema(
        command=StringSchema("The device command to send. Must be one of: 'set_master', 'set_lamp', 'set_target_ec'"),
        value=NumberSchema("The value for the command. (1/0 for switch, integer for EC)"),
        required=["command", "value"]
    )
)
class HydroDeviceCtrlTool(Tool):
    """Tool to uniformly control the hydroponic device."""

    def __init__(self, bus: Any):
        self.bus = bus

    @classmethod
    def create(cls, ctx: ToolContext) -> "HydroDeviceCtrlTool":
        return cls(bus=ctx.bus)

    @property
    def name(self) -> str:
        return "hydro_device_ctrl"

    @property
    def description(self) -> str:
        return "Control the hydroponic device. Commands: 'set_master' (1=ON, 0=OFF), 'set_lamp' (1=ON, 0=OFF), 'set_target_ec' (uS/cm)."

    async def execute(self, command: str, value: int, **kwargs: Any) -> str:
        if command not in ("set_master", "set_lamp", "set_target_ec"):
            return f"Error: Invalid command '{command}'. Must be 'set_master', 'set_lamp', or 'set_target_ec'."

        from nanobot.channels.hydroapp import HydroAppChannel
        
        ack_future = asyncio.Future()
        HydroAppChannel.pending_acks[command] = ack_future
        
        try:
            out_msg = OutboundMessage(
                channel="hydroapp",
                chat_id="broadcast",
                content=json.dumps({"type": "control", "command": command, "value": value}, ensure_ascii=False)
            )
            await self.bus.publish_outbound(out_msg)

            # Wait for 5 seconds for an ack from the app
            status = await asyncio.wait_for(ack_future, timeout=5.0)
            if status == "success":
                return f"Success: Command {command} executed on device."
            else:
                return f"Failure: Command {command} reported status '{status}'."
        except asyncio.TimeoutError:
            return f"Failure: Command {command} timed out after 5 seconds waiting for device ack."
        finally:
            HydroAppChannel.pending_acks.pop(command, None)


@tool_parameters(tool_parameters_schema())
class ReadHydroHistoryTool(Tool):
    """Tool to read the historical data of the hydroponic device."""

    def __init__(self, workspace: str):
        self.history_file = Path(workspace) / "hydro_history.json"

    @classmethod
    def create(cls, ctx: ToolContext) -> "ReadHydroHistoryTool":
        return cls(workspace=ctx.workspace)

    @property
    def name(self) -> str:
        return "read_hydro_history"

    @property
    def description(self) -> str:
        return "Read the hourly historical data of the hydroponic environment (temperature, humidity, EC, etc.)."

    async def execute(self, **kwargs: Any) -> str:
        if not self.history_file.exists():
            return "No historical data available yet."
        try:
            content = self.history_file.read_text(encoding="utf-8")
            if not content.strip():
                return "Historical data file is empty."
            return content
        except Exception as e:
            return f"Error reading history file: {e}"