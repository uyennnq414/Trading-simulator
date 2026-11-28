import logging
import logging.config
from pathlib import Path


def configure_logging(level: str = "INFO", log_file: Path | None = None) -> None:
    handlers: dict[str, dict[str, object]] = {
        "console": {
            "class": "logging.StreamHandler",
            "level": level.upper(),
            "formatter": "standard",
        }
    }
    root_handlers = ["console"]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "level": level.upper(),
            "formatter": "standard",
            "filename": str(log_file),
            "maxBytes": 10_000_000,
            "backupCount": 5,
            "encoding": "utf-8",
        }
        root_handlers.append("file")

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "standard": {
                    "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
                }
            },
            "handlers": handlers,
            "root": {"level": level.upper(), "handlers": root_handlers},
        }
    )
