"""JSON logs that hold approved fields only.

Messages are fixed text written by us, and values go in named fields from the
list below. Anything else is left out, because a DM, an email address or a token
that reaches the logs cannot be taken back.
"""

import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from types import TracebackType

from opentelemetry import trace

ALLOWED_FIELDS = frozenset(
    {
        "attempt",
        "consumer",
        "count",
        "duration_ms",
        "event_id",
        "failed",
        "grpc_method",
        "grpc_status",
        "http_method",
        "http_status",
        "kafka_error",
        "offset",
        "partition",
        "reason",
        "retry_in_s",
        "route",
        "topic",
        "user_id",
    }
)

type Field = str | int | float | bool | None


class Log:
    def __init__(self, name: str) -> None:
        self._logger = logging.getLogger(name)

    def info(self, message: str, **fields: Field) -> None:
        self._write(logging.INFO, message, None, fields)

    def warning(self, message: str, error: BaseException | None = None, **fields: Field) -> None:
        self._write(logging.WARNING, message, error, fields)

    def error(self, message: str, error: BaseException | None = None, **fields: Field) -> None:
        self._write(logging.ERROR, message, error, fields)

    def _write(
        self, level: int, message: str, error: BaseException | None, fields: dict[str, Field]
    ) -> None:
        self._logger.log(level, message, extra={"ours": True, "fields": fields, "error": error})


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "service": self._service,
            "logger": record.name,
        }
        error: BaseException | None = getattr(record, "error", None)
        if getattr(record, "ours", False):
            line["message"] = record.msg
            fields: dict[str, Field] = getattr(record, "fields", {})
            line |= {name: value for name, value in fields.items() if name in ALLOWED_FIELDS}
            if left_out := sorted(fields.keys() - ALLOWED_FIELDS):
                line["left_out"] = left_out
        else:
            # Another package wrote this. Its template is fixed text, but its values,
            # or a message built without a template, could hold anything.
            line["message"] = str(record.msg) if record.args else "(text left out)"
            line["at"] = f"{record.filename}:{record.lineno}"
            error = record.exc_info[1] if record.exc_info else None
        if error is not None:
            line["error"] = describe(error)
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            line["trace_id"] = trace.format_trace_id(context.trace_id)
        return json.dumps(line)


def describe(error: BaseException) -> dict[str, object]:
    """What failed and where, without its text: a database error quotes the row."""
    kind = type(error)
    found: dict[str, object] = {
        "type": f"{kind.__module__}.{kind.__qualname__}",
        "at": [
            f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno} {frame.name}"
            for frame in traceback.extract_tb(error.__traceback__)[-8:]
        ],
    }
    if sqlstate := getattr(error, "sqlstate", None):
        found["sqlstate"] = sqlstate
        found["constraint"] = getattr(getattr(error, "diag", None), "constraint_name", None)
    if error.__cause__ is not None:
        found["cause"] = describe(error.__cause__)
    return found


def configure(service: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    logging.basicConfig(handlers=[handler], level=logging.WARNING, force=True)
    logging.getLogger("frikkinwave_service").setLevel(logging.INFO)
    logging.getLogger(service.replace("-", "_")).setLevel(logging.INFO)

    def uncaught(
        _kind: type[BaseException], error: BaseException, _trace: TracebackType | None
    ) -> None:
        Log(__name__).error("Stopped by an error", error)

    sys.excepthook = uncaught
