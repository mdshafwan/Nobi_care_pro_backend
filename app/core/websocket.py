"""
Nobi Care Pro - WebSocket Connection Manager
Handles real-time telemetry, queue token events, and triage matrix broadcasting.
"""

import logging
from typing import Dict, List, Optional, Any, Union
from fastapi import WebSocket

logger = logging.getLogger("nobicare.websocket")


class ConnectionManager:
    def __init__(self):
        self.channels: Dict[str, List[WebSocket]] = {
            "queue": [],
            "triage": [],
            "chat": [],
            "notifications": [],
        }

    async def connect(self, websocket: WebSocket, channel: str = "queue"):
        await websocket.accept()
        if channel not in self.channels:
            self.channels[channel] = []
        self.channels[channel].append(websocket)
        logger.info(f"WebSocket client connected to channel: '{channel}' (Active: {len(self.channels[channel])})")

    def disconnect(self, websocket: WebSocket, channel: str = "queue"):
        if channel in self.channels and websocket in self.channels[channel]:
            self.channels[channel].remove(websocket)
            logger.info(f"WebSocket client disconnected from channel: '{channel}'")

    async def broadcast(
        self,
        channel: str,
        event_or_data: Union[str, Dict[str, Any]],
        data: Optional[Dict[str, Any]] = None
    ):
        """
        Polymorphic broadcast supporting both signatures:
        1. ws_manager.broadcast("queue", "TOKEN_ISSUED", {...data})
        2. ws_manager.broadcast("queue", {"event": "TOKEN_ISSUED", "data": {...}})
        """
        if channel not in self.channels:
            self.channels[channel] = []

        if isinstance(event_or_data, dict):
            payload = event_or_data
        elif isinstance(event_or_data, str):
            payload = {
                "event": event_or_data,
                "data": data or {}
            }
        else:
            payload = {"data": str(event_or_data)}

        dead_connections = []
        for connection in list(self.channels[channel]):
            try:
                await connection.send_json(payload)
            except Exception as exc:
                logger.debug(f"Failed to send WS message to client: {exc}")
                dead_connections.append(connection)

        for dead in dead_connections:
            self.disconnect(dead, channel)


ws_manager = ConnectionManager()