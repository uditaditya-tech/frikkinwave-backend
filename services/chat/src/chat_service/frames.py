"""Handles what a browser sends through its socket."""

import json
from time import perf_counter
from typing import Any

from frikkinwave_service import tracing
from frikkinwave_service.errors import is_outage
from frikkinwave_service.http import Problem
from frikkinwave_service.logs import Log
from opentelemetry.trace import SpanKind
from prometheus_client import Histogram
from pydantic import ValidationError

from chat_service.models import FRAME, SendFrame
from chat_service.sockets import Socket
from chat_service.talking import Talking

log = Log(__name__)
DURATION = Histogram("socket_frame_seconds", "Frames handled", ["type", "result"])


class Frames:
    def __init__(self, talking: Talking) -> None:
        self._talking = talking

    async def handle(self, socket: Socket, text: str) -> None:
        started = perf_counter()
        kind, result, client_id = "unknown", "ok", None
        try:
            frame = FRAME.validate_json(text)
            kind = frame.type
            with tracing.span(f"socket {kind}", kind=SpanKind.SERVER):
                if isinstance(frame, SendFrame):
                    client_id = str(frame.client_message_id)
                    await self._send(socket, frame)
                else:
                    await self._talking.read(
                        socket.user, frame.acting_profile_id, frame.conversation_id, frame.seq
                    )
        except ValidationError:
            result, client_id = "invalid", _client_id(text)
        except Problem as problem:
            result = problem.code
        except Exception as error:
            result = "try_again"
            if is_outage(error):
                log.warning("Something this frame needs is down", error)
            else:
                log.error("A frame failed", error)
        DURATION.labels(kind, result).observe(perf_counter() - started)
        if result != "ok":
            socket.put(
                json.dumps({"type": "error", "client_message_id": client_id, "code": result})
            )

    async def _send(self, socket: Socket, frame: SendFrame) -> None:
        message, deliver = await self._talking.reply(
            socket.user,
            frame.acting_profile_id,
            frame.conversation_id,
            frame.client_message_id,
            frame.body,
            socket=socket.id,
        )
        ack: dict[str, Any] = {
            "type": "ack",
            "client_message_id": str(frame.client_message_id),
            "message": message,
        }
        socket.put(json.dumps(ack))
        await deliver()


def _client_id(text: str) -> str | None:
    """So that the browser knows which of its messages was refused."""
    try:
        found = json.loads(text)["client_message_id"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return found if isinstance(found, str) and len(found) <= 36 else None
