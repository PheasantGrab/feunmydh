"""Redact transport/SDK log records before any handler can format request content."""
import logging
import re


_LIBRARIES = frozenset({"httpx", "httpcore", "mcp", "client", "uvicorn", "starlette",
                        "sse_starlette", "websockets", "anyio", "asyncio"})
_RECORD_FIELDS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


def install_private_logging():
    # Logger.makeRecord adds `extra` AFTER calling the record factory. The MCP
    # SDK puts resource URIs there; scrub custom fields before any handler sees
    # them, while preserving logging's ordinary metadata and non-SDK records.
    previous_make_record = logging.Logger.makeRecord
    if not getattr(previous_make_record, "_pcbridge_private", False):
        def make_record(self, *args, **kwargs):
            record = previous_make_record(self, *args, **kwargs)
            if str(record.name or "").split(".", 1)[0] in _LIBRARIES:
                for key in set(record.__dict__) - _RECORD_FIELDS:
                    record.__dict__[key] = "<details hidden>"
            return record
        make_record._pcbridge_private = True
        logging.Logger.makeRecord = make_record

    # Logger/root filters do not protect records propagated by child loggers, and
    # uvicorn replaces handlers during startup. A scoped record factory covers
    # both cases, including loggers that are created after this call.
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_pcbridge_private", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        library = str(record.name or "").split(".", 1)[0]
        if library in _LIBRARIES:
            error_type = ""
            if record.exc_info and record.exc_info[0]:
                error_type = getattr(record.exc_info[0], "__name__", "Exception")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", error_type):
                error_type = "Exception" if error_type else ""
            record.msg = library + " event (details hidden)" + (" error_type=" + error_type if error_type else "")
            record.args = ()
            record.exc_info = record.exc_text = record.stack_info = None
        return record

    factory._pcbridge_private = True
    logging.setLogRecordFactory(factory)
