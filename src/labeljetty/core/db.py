from typing import Optional, Literal, Dict, Generator, Any
from datetime import datetime
from sqlmodel import SQLModel, Field, Column, Session, create_engine, select
from sqlalchemy import String
from contextlib import contextmanager
from labeljetty.core.sqltypes import SqlJsonText
from labeljetty.config import Config, get_config
import uuid
from pathlib import Path
from pydantic import field_serializer, field_validator
from labeljetty.printer import JobType, PrinterStatus

config = get_config()
# Database URL - configure as needed
DATABASE_URL = f"sqlite:///{config.SQLITE_PATH}"

# Create engine
engine = create_engine(DATABASE_URL, echo=False)


class PrintJob(SQLModel, table=True):
    id: Optional[uuid.UUID] = Field(default_factory=uuid.uuid4, primary_key=True)

    job_type: JobType = Field(
        sa_column=Column(String), description="Which renderer the worker should use"
    )
    # Type-specific parameters (text content, barcode_type, ecc_level, font_size, ...)
    params: Dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(SqlJsonText),
    )
    # Stored upload for file-based jobs (png/pdf); None for parameter-only jobs.
    input_file_name: Optional[str] = None

    # Per-job label geometry override; None → fall back to config defaults.
    label_width_mm: Optional[int] = None
    label_height_mm: Optional[int] = None
    dpi: Optional[int] = None
    copies: int = 1

    error: Optional[str] = None
    # Stored as JSON. Rows written before ZPL support carry only the TSPL-era
    # fields; PrinterStatus keeps those and makes every newer field optional.
    printer_status_on_finished: Optional[PrinterStatus] = Field(
        default=None,
        sa_column=Column(SqlJsonText),
    )
    created_at: datetime = Field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None

    def get_status(self) -> Literal["queued", "processing", "done", "failed"]:
        if self.started_at is None:
            return "queued"
        elif self.finished_at is None:
            return "processing"
        elif self.error is not None:
            return "failed"
        else:
            return "done"

    def get_input_file_path(self) -> Optional[Path]:
        if self.input_file_name is None:
            return None
        return Path(f"{config.IMAGE_STORAGE_DIRECTORY}/{self.input_file_name}")

    @field_serializer("printer_status_on_finished")
    def serialize_printer_status(
        self, value: Optional[PrinterStatus]
    ) -> Optional[Dict[str, Any]]:
        """Convert PrinterStatus to dict for storage and API responses.

        Rows loaded from SQLite bypass the validator and hold a plain dict
        (possibly from before ZPL support); normalize it through the model so
        the API always returns the same shape instead of failing."""
        if value is None:
            return None
        if isinstance(value, dict):
            try:
                return PrinterStatus(**value).model_dump()
            except Exception:
                return dict(value)  # unknown shape: pass through, never 500
        return value.model_dump()

    @field_validator("printer_status_on_finished", mode="before")
    @classmethod
    def validate_printer_status(cls, value: Dict[str, Any] | None):
        """Convert dict to PrinterStatus when loading from database"""
        if value is None or isinstance(value, PrinterStatus):
            return value
        if isinstance(value, dict):
            return PrinterStatus(**value)
        return value


class SettingOverride(SQLModel, table=True):
    """One admin-edited config override (key → JSON value), applied on top of env.

    Written by the settings UI and read back by ``config.build_config()`` (which
    uses stdlib sqlite3 to avoid importing this module). The table name SQLModel
    derives — ``settingoverride`` — is referenced there as ``_OVERLAY_TABLE``."""

    key: str = Field(primary_key=True, description="Config field name, e.g. DEFAULT_DPI")
    json_value: str = Field(description="json.dumps() of the override value")
    updated_at: datetime = Field(default_factory=datetime.now)


class WorkerStatus(SQLModel, table=True):
    id: Optional[int] = Field(
        default=1, primary_key=True, description="dummy pk field. Will always be one"
    )
    worker_error: Optional[str] = Field(
        default=None, description="If set the worker is dead"
    )
    process_id: Optional[int] = Field(default=None)


class PrinterStatusCache(SQLModel, table=True):
    """The last printer status read by anyone (single row, id=1).

    Written by the worker after every job and by live status probes; read by
    the web status probe while the worker holds the device, so the UI can show
    something without opening the busy USB device. A table of its own because
    the schema is only ever created with ``create_all`` (no migrations): new
    tables appear in existing databases, new columns would not."""

    id: Optional[int] = Field(default=1, primary_key=True)
    status: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(SqlJsonText))
    language: Optional[str] = None
    updated_at: datetime = Field(default_factory=datetime.now)


def save_printer_status(status: Optional[PrinterStatus], language: str) -> None:
    """Remember ``status`` (``None`` = printer did not answer) as the latest."""
    with get_session() as session:
        session.merge(
            PrinterStatusCache(
                id=1,
                status=status.model_dump() if status is not None else None,
                language=language,
                updated_at=datetime.now(),
            )
        )


def load_printer_status() -> Optional[PrinterStatusCache]:
    """The latest cached status row, or ``None`` if nothing was cached yet."""
    with get_session() as session:
        row = session.get(PrinterStatusCache, 1)
        if row is not None:
            session.expunge(row)
        return row


# Database initialization
def init_db():
    """Initialize database tables"""
    SQLModel.metadata.create_all(engine)


# Session management
@contextmanager
def get_session() -> Generator[Session, None, None]:
    """Context manager for database sessions.

    ``expire_on_commit=False`` keeps attributes populated after commit so jobs can
    be safely returned/serialized once the session has closed (FastAPI responses,
    the worker handing a fetched job to the printer).
    """
    session = Session(engine, expire_on_commit=False)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db_url() -> str:
    """Get database URL"""
    return DATABASE_URL


# --------------------------------------------------------------------------- #
#  Settings overrides (admin config edited via the web UI)
# --------------------------------------------------------------------------- #
def get_setting_overrides() -> Dict[str, str]:
    """All stored overrides as ``{key: json_value}`` (raw JSON strings)."""
    with get_session() as session:
        rows = session.exec(select(SettingOverride)).all()
        return {row.key: row.json_value for row in rows}


def set_setting_overrides(values: Dict[str, str]) -> None:
    """Replace the override set with ``values`` (``{key: json_value}``). Keys not
    present are deleted, so this mirrors exactly what the settings form submitted."""
    with get_session() as session:
        existing = {row.key: row for row in session.exec(select(SettingOverride)).all()}
        for key, json_value in values.items():
            row = existing.pop(key, None)
            if row is None:
                session.add(SettingOverride(key=key, json_value=json_value))
            else:
                row.json_value = json_value
                row.updated_at = datetime.now()
                session.add(row)
        for stale in existing.values():  # keys no longer submitted → clear override
            session.delete(stale)


def clear_setting_overrides() -> None:
    """Remove every override (revert to env/defaults)."""
    with get_session() as session:
        for row in session.exec(select(SettingOverride)).all():
            session.delete(row)
