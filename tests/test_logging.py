import importlib
import io
import json
import logging
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import structlog

from zcore.config import LoggingSettings, settings


@pytest.mark.parametrize(
    "is_atty, expected_renderer_cls",
    [
        (True, structlog.dev.ConsoleRenderer),
        (False, structlog.processors.JSONRenderer),
    ],
)
def test_logging_format_by_environment(
    monkeypatch: pytest.MonkeyPatch, is_atty: bool, expected_renderer_cls: type[Any]
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: is_atty)
    monkeypatch.setattr(settings, "DEBUG", is_atty)

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure") as mock_configure:
        logging_config.setup_logging()
        mock_configure.assert_called_once()
        root_logger = logging.getLogger()
        assert len(root_logger.handlers) > 0
        formatter = root_logger.handlers[0].formatter
        assert isinstance(formatter.processors[-1], expected_renderer_cls)


@pytest.mark.parametrize(
    "debug_flag, json_format, expected_renderer_cls",
    [
        (True, True, structlog.processors.JSONRenderer),
        (False, False, structlog.dev.ConsoleRenderer),
    ],
)
def test_json_format_overrides_debug_flag(
    monkeypatch: pytest.MonkeyPatch,
    debug_flag: bool,
    json_format: bool,
    expected_renderer_cls: type[Any],
) -> None:
    monkeypatch.setattr(settings, "DEBUG", debug_flag)

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging(config=LoggingSettings(json_format=json_format))
        root_logger = logging.getLogger()
        formatter = root_logger.handlers[0].formatter
        assert isinstance(formatter.processors[-1], expected_renderer_cls)


def test_suppress_third_party_duplicate_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", False)

    intercept_loggers = ["uvicorn", "uvicorn.access", "uvicorn.error"]
    for name in intercept_loggers:
        logger = logging.getLogger(name)
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False

    muted_logger = logging.getLogger("sqlalchemy.engine")
    muted_logger.handlers = [logging.NullHandler()]
    muted_logger.propagate = True

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging()

    for name in intercept_loggers:
        logger = logging.getLogger(name)
        assert len(logger.handlers) == 0
        assert logger.propagate is True

    assert len(muted_logger.handlers) == 0
    assert muted_logger.propagate is False


def test_passthrough_loggers_in_development_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", True)

    passthrough_loggers = ["uvicorn", "uvicorn.access"]
    dummy_handler = logging.NullHandler()
    for name in passthrough_loggers:
        logger = logging.getLogger(name)
        logger.handlers = [dummy_handler]
        logger.propagate = True

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging()

    for name in passthrough_loggers:
        logger = logging.getLogger(name)
        assert dummy_handler in logger.handlers
        assert logger.propagate is False


@pytest.mark.parametrize("rich_installed", [True, False])
def test_rich_integration_debug_mode(monkeypatch: pytest.MonkeyPatch, rich_installed: bool) -> None:
    monkeypatch.setattr(settings, "DEBUG", True)

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    mock_install = MagicMock()

    def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "rich.traceback":
            if rich_installed:
                mock_module = MagicMock()
                mock_module.install = mock_install
                return mock_module
            raise ImportError()
        return original_import(name, *args, **kwargs)

    import builtins

    original_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", mock_import)

    with patch("structlog.configure"):
        logging_config.setup_logging()

    if rich_installed:
        mock_install.assert_called_once_with(show_locals=False)
    else:
        mock_install.assert_not_called()


def test_shared_processors_chain_integrity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", False)

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure") as mock_configure:
        logging_config.setup_logging()
        configured_processors = mock_configure.call_args[1].get("processors", [])

        assert structlog.contextvars.merge_contextvars in configured_processors
        assert structlog.stdlib.add_log_level in configured_processors
        assert structlog.processors.format_exc_info in configured_processors

        assert any(
            isinstance(p, structlog.stdlib.PositionalArgumentsFormatter)
            for p in configured_processors
        )
        assert any(isinstance(p, structlog.processors.TimeStamper) for p in configured_processors)


@pytest.mark.parametrize(
    "log_level_setting, expected_level",
    [
        ("DEBUG", logging.DEBUG),
        ("INFO", logging.INFO),
        ("WARNING", logging.WARNING),
        (logging.ERROR, logging.ERROR),
        ("NONEXISTENT_LEVEL", logging.INFO),
    ],
)
def test_dynamic_log_level_configuration(
    monkeypatch: pytest.MonkeyPatch, log_level_setting: Any, expected_level: int
) -> None:
    if isinstance(log_level_setting, str):
        monkeypatch.setattr(settings, "LOG_LEVEL", log_level_setting)

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging(log_level=log_level_setting)
        assert logging.getLogger().level == expected_level


def test_json_exception_logging_and_multilingual_utf8_output() -> None:
    import zcore.logging.config as logging_config

    importlib.reload(logging_config)
    stream = io.StringIO()
    stream_handler = logging.StreamHandler(stream)

    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="req-json-123")

    try:
        logging_config.setup_logging(
            config=LoggingSettings(level="INFO", json_format=True),
            extra_handlers=[stream_handler],
        )
        test_logger = structlog.get_logger("test.json.exception")
        try:
            raise ValueError("Boom 🚀 café")
        except ValueError:
            test_logger.exception("Operation failed")

        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["request_id"] == "req-json-123"
        assert parsed["level"] == "error"
        assert parsed["event"] == "Operation failed"
        assert "ValueError" in parsed["exception"]
        assert "café" in parsed["exception"]
    finally:
        structlog.contextvars.clear_contextvars()
        logging.getLogger().handlers.clear()


def test_log_filtering_enforcement_in_action() -> None:
    class DummyHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    logger = logging.getLogger("test_filter_logger")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = DummyHandler()
    logger.handlers = [handler]

    logger.info("info_msg")
    assert len(handler.records) == 1
    assert handler.records[0].getMessage() == "info_msg"

    logger.debug("debug_msg")
    assert len(handler.records) == 1


def test_contextvars_binding_verification() -> None:
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="test_req_xyz")

    event_dict = structlog.contextvars.merge_contextvars(None, None, {"event": "hello"})
    assert event_dict.get("request_id") == "test_req_xyz"

    structlog.contextvars.clear_contextvars()


def test_factory_and_caching_configurations(monkeypatch: pytest.MonkeyPatch) -> None:
    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure") as mock_configure:
        logging_config.setup_logging()

        kwargs = mock_configure.call_args[1]
        assert isinstance(kwargs.get("logger_factory"), structlog.stdlib.LoggerFactory)
        assert kwargs.get("cache_logger_on_first_use") is True


def test_setup_logging_with_logging_settings_object() -> None:
    custom_cfg = LoggingSettings(level="DEBUG", json_format=True)
    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging(config=custom_cfg)
        root_logger = logging.getLogger()
        assert root_logger.level == logging.DEBUG
        formatter = root_logger.handlers[0].formatter
        assert isinstance(formatter.processors[-1], structlog.processors.JSONRenderer)

    dict_cfg = {"level": "WARNING", "json_format": False}
    with patch("structlog.configure"):
        logging_config.setup_logging(config=dict_cfg)
        root_logger = logging.getLogger()
        assert root_logger.level == logging.WARNING


def test_setup_logging_rotating_file_handler(tmp_path: Any) -> None:
    from logging.handlers import RotatingFileHandler

    log_file = tmp_path / "test_app.log"
    cfg = LoggingSettings(file_path=str(log_file))

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure"):
        logging_config.setup_logging(config=cfg)
        root_logger = logging.getLogger()
        file_handlers = [h for h in root_logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(file_handlers) == 1
        fh = file_handlers[0]
        assert fh.maxBytes == 10 * 1024 * 1024
        assert fh.backupCount == 5
        assert fh.baseFilename == str(log_file)


def test_setup_logging_dict_config_override() -> None:
    dict_cfg = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "level": "INFO",
            }
        },
        "root": {
            "handlers": ["console"],
            "level": "INFO",
        },
    }
    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("logging.config.dictConfig") as mock_dict_config:
        logging_config.setup_logging(dict_config=dict_cfg)
        mock_dict_config.assert_called_once_with(dict_cfg)


def test_setup_logging_extra_handlers_and_custom_processors() -> None:
    dummy_handler = logging.NullHandler()

    def dummy_proc(logger, method, event_dict):
        return event_dict

    import zcore.logging.config as logging_config

    importlib.reload(logging_config)

    with patch("structlog.configure") as mock_configure:
        logging_config.setup_logging(
            custom_processors=[dummy_proc],
            extra_handlers=[dummy_handler],
        )
        root_logger = logging.getLogger()
        assert dummy_handler in root_logger.handlers
        assert dummy_handler.formatter is not None

        mock_configure.assert_called_once()
        configured_procs = mock_configure.call_args[1].get("processors", [])
        assert dummy_proc in configured_procs
