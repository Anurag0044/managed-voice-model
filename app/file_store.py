"""Unified local and GCS file store for CSV/XLSX customer sheets, memory.txt, and call_log.jsonl."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol
from zoneinfo import ZoneInfo

import openpyxl

from app.config import Settings
from app.memory_loader import MAX_MEMORY_CHARS, clean_memory_text

REQUIRED_COLUMNS: tuple[str, ...] = (
    "row_id",
    "name",
    "phone_number",
    "customer_notes",
    "call_status",
    "attempt_id",
    "detected_intent",
    "collected_items",
    "confirmed",
    "callback_or_notes",
    "transcript_summary",
    "updated_at_ist",
)

CALL_STATUS_PENDING = "PENDING"
CALL_STATUS_CALLING = "CALLING"
TERMINAL_CALL_STATUSES = frozenset({"COMPLETED", "NO_ANSWER", "BUSY", "FAILED", "OPT_OUT"})
VALID_CALL_STATUSES = frozenset({CALL_STATUS_PENDING, CALL_STATUS_CALLING, *TERMINAL_CALL_STATUSES})

IST_TZ = ZoneInfo("Asia/Kolkata")
E164_IN_REGEX = re.compile(r"^\+91\d{10}$")


def is_valid_e164(phone_number: str) -> bool:
    """Return True if phone_number matches Indian E.164 format (+91XXXXXXXXXX)."""
    return bool(E164_IN_REGEX.fullmatch(phone_number.strip()))


def validate_e164_phone(phone_number: str) -> str:
    """Validate and return a trimmed E.164 (+91XXXXXXXXXX) phone number."""
    cleaned = phone_number.strip()
    if not is_valid_e164(cleaned):
        raise ValueError(f"Invalid E.164 phone number (expected +91XXXXXXXXXX): {phone_number!r}")
    return cleaned


def format_ist_timestamp(dt: datetime | None = None) -> str:
    """Format a datetime in Asia/Kolkata as 'YYYY-MM-DD HH:MM IST'."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M IST")


@dataclass(frozen=True)
class RowUpdateResult:
    """Outcome of attempting to update a single customer row."""

    found: bool
    updated: bool
    skipped_duplicate: bool
    row: dict[str, str] | None


class _StorageBackend(Protocol):
    """Minimal byte-level storage contract shared by local and GCS backends."""

    def read_bytes(self, filename: str) -> bytes: ...

    def write_bytes_atomic(self, filename: str, data: bytes, content_type: str) -> None: ...

    def append_line(self, filename: str, line: str) -> None: ...


class _LocalBackend:
    """Filesystem storage backend using temp-file + os.replace atomic writes."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)

    def _path(self, filename: str) -> Path:
        return self.data_dir / filename

    def read_bytes(self, filename: str) -> bytes:
        target = self._path(filename)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {target}")
        return target.read_bytes()

    def write_bytes_atomic(self, filename: str, data: bytes, content_type: str) -> None:
        del content_type
        target = self._path(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def append_line(self, filename: str, line: str) -> None:
        target = self._path(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


class _GCSBackend:
    """Google Cloud Storage backend reading/writing objects in a bucket."""

    def __init__(self, bucket_name: str, client: Any = None) -> None:
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        self.bucket = client.bucket(bucket_name)

    def read_bytes(self, filename: str) -> bytes:
        blob = self.bucket.blob(filename)
        try:
            return blob.download_as_bytes()
        except Exception as exc:
            if exc.__class__.__name__ == "NotFound":
                raise FileNotFoundError(f"GCS object not found: {filename}") from exc
            raise

    def write_bytes_atomic(self, filename: str, data: bytes, content_type: str) -> None:
        blob = self.bucket.blob(filename)
        blob.upload_from_string(data, content_type=content_type)

    def append_line(self, filename: str, line: str) -> None:
        try:
            existing = self.read_bytes(filename)
        except FileNotFoundError:
            existing = b""
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        updated = existing + line.encode("utf-8")
        self.write_bytes_atomic(filename, updated, content_type="application/x-ndjson")


def _normalize_row(raw: Mapping[str, Any]) -> dict[str, str]:
    return {
        col: "" if raw.get(col) is None else str(raw.get(col))
        for col in REQUIRED_COLUMNS
    }


def _validate_headers(headers: list[str]) -> None:
    expected = list(REQUIRED_COLUMNS)
    if headers != expected:
        raise ValueError(f"Invalid customer sheet columns. Expected {expected}, got {headers}")


def _parse_csv_bytes(data: bytes) -> list[dict[str, str]]:
    text = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("Customer CSV file is empty or missing header row")
    _validate_headers(list(reader.fieldnames))
    return [_normalize_row(row) for row in reader]


def _serialize_csv_bytes(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=list(REQUIRED_COLUMNS),
        extrasaction="ignore",
        lineterminator="\n",
    )
    writer.writeheader()
    for row in rows:
        writer.writerow(_normalize_row(row))
    return buf.getvalue().encode("utf-8")


def _parse_xlsx_bytes(data: bytes) -> list[dict[str, str]]:
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    try:
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_tuple = next(rows_iter)
        except StopIteration as exc:
            raise ValueError("Customer XLSX file is empty or missing header row") from exc

        headers = ["" if cell is None else str(cell).strip() for cell in header_tuple]
        _validate_headers(headers)

        parsed: list[dict[str, str]] = []
        for values in rows_iter:
            if all(v is None or str(v) == "" for v in values):
                continue
            row_map = {
                col: "" if idx >= len(values) or values[idx] is None else str(values[idx])
                for idx, col in enumerate(REQUIRED_COLUMNS)
            }
            parsed.append(row_map)
        return parsed
    finally:
        wb.close()


def _serialize_xlsx_bytes(rows: list[dict[str, str]]) -> bytes:
    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        ws.append(list(REQUIRED_COLUMNS))
        for row in rows:
            normalized = _normalize_row(row)
            ws.append([normalized[col] for col in REQUIRED_COLUMNS])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
    finally:
        wb.close()


class FileStore:
    """Thread-safe customer spreadsheet, memory context, and audit log store."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        storage_mode: str | None = None,
        data_dir: str | Path | None = None,
        customer_file: str | None = None,
        memory_file: str | None = None,
        call_log_file: str | None = None,
        gcs_bucket: str | None = None,
        gcs_client: Any = None,
    ) -> None:
        base = settings or Settings()
        self.storage_mode = (storage_mode or base.storage_mode).strip().lower()
        self.data_dir = Path(data_dir) if data_dir is not None else base.data_dir
        self.customer_file = (customer_file or base.customer_file).strip()
        self.memory_file = (memory_file or base.memory_file).strip()
        self.call_log_file = (call_log_file or base.call_log_file).strip()
        self.gcs_bucket = (gcs_bucket if gcs_bucket is not None else base.gcs_bucket).strip()

        ext = Path(self.customer_file).suffix.lower()
        if ext not in {".csv", ".xlsx"}:
            raise ValueError(f"Unsupported customer sheet extension: {ext!r} (expected .csv or .xlsx)")
        self._sheet_ext = ext

        if self.storage_mode == "local":
            self._backend: _StorageBackend = _LocalBackend(self.data_dir)
        elif self.storage_mode == "gcs":
            if not self.gcs_bucket:
                raise ValueError("GCS_BUCKET must be set when STORAGE_MODE=gcs")
            self._backend = _GCSBackend(self.gcs_bucket, client=gcs_client)
        else:
            raise ValueError(f"Unsupported storage_mode: {self.storage_mode!r}")

        self._lock = threading.RLock()

    def load_memory(self, max_chars: int = MAX_MEMORY_CHARS) -> str:
        """Load, strip, validate, and cap memory.txt from the configured store."""
        raw = self._backend.read_bytes(self.memory_file).decode("utf-8")
        return clean_memory_text(raw, max_chars=max_chars)

    def _read_customers_unlocked(self, *, validate_phones: bool = False) -> list[dict[str, str]]:
        data = self._backend.read_bytes(self.customer_file)
        rows = (
            _parse_csv_bytes(data)
            if self._sheet_ext == ".csv"
            else _parse_xlsx_bytes(data)
        )
        if validate_phones:
            for row in rows:
                validate_e164_phone(row["phone_number"])
        return rows

    def _write_customers_unlocked(
        self,
        rows: list[dict[str, str]],
        *,
        validate_phones: bool = False,
    ) -> None:
        normalized_rows = [_normalize_row(row) for row in rows]
        if validate_phones:
            for row in normalized_rows:
                validate_e164_phone(row["phone_number"])

        if self._sheet_ext == ".csv":
            data = _serialize_csv_bytes(normalized_rows)
            content_type = "text/csv; charset=utf-8"
        else:
            data = _serialize_xlsx_bytes(normalized_rows)
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        self._backend.write_bytes_atomic(self.customer_file, data, content_type=content_type)

    def read_customers(self, *, validate_phones: bool = False) -> list[dict[str, str]]:
        """Read all customer rows in exact REQUIRED_COLUMNS schema."""
        with self._lock:
            return self._read_customers_unlocked(validate_phones=validate_phones)

    def write_customers(
        self,
        rows: list[dict[str, str]],
        *,
        validate_phones: bool = False,
    ) -> None:
        """Atomically overwrite the customer sheet in exact REQUIRED_COLUMNS schema."""
        with self._lock:
            self._write_customers_unlocked(rows, validate_phones=validate_phones)

    def get_customer_by_row_id(self, row_id: str) -> dict[str, str] | None:
        """Return a copy of the matching customer row by row_id, or None."""
        target_id = row_id.strip()
        if not target_id:
            return None
        with self._lock:
            for row in self._read_customers_unlocked():
                if row["row_id"] == target_id:
                    return dict(row)
        return None

    def update_customer_row(
        self,
        *,
        row_id: str | None = None,
        attempt_id: str | None = None,
        updates: Mapping[str, Any],
        set_updated_at: bool = True,
    ) -> RowUpdateResult:
        """Update a single customer row atomically, skipping duplicate terminal attempt_id updates."""
        invalid_cols = set(updates.keys()) - set(REQUIRED_COLUMNS)
        if invalid_cols:
            raise ValueError(f"Unknown customer column(s): {sorted(invalid_cols)}")

        if "call_status" in updates:
            status_val = str(updates["call_status"]).strip()
            if status_val and status_val not in VALID_CALL_STATUSES:
                raise ValueError(f"Invalid call_status: {status_val!r}")

        if "phone_number" in updates:
            validate_e164_phone(str(updates["phone_number"]))

        lookup_row_id = row_id.strip() if row_id else ""
        lookup_attempt_id = attempt_id.strip() if attempt_id else ""
        if not lookup_row_id and not lookup_attempt_id:
            raise ValueError("Either row_id or attempt_id must be provided")

        with self._lock:
            rows = self._read_customers_unlocked()
            match_idx: int | None = None
            for idx, row in enumerate(rows):
                if lookup_row_id and row["row_id"] == lookup_row_id:
                    match_idx = idx
                    break
                if not lookup_row_id and lookup_attempt_id and row["attempt_id"] == lookup_attempt_id:
                    match_idx = idx
                    break

            if match_idx is None:
                return RowUpdateResult(found=False, updated=False, skipped_duplicate=False, row=None)

            target = rows[match_idx]
            effective_attempt_id = lookup_attempt_id or str(updates.get("attempt_id") or "").strip()
            if (
                effective_attempt_id
                and target["attempt_id"] == effective_attempt_id
                and target["call_status"] in TERMINAL_CALL_STATUSES
            ):
                return RowUpdateResult(
                    found=True,
                    updated=False,
                    skipped_duplicate=True,
                    row=dict(target),
                )

            updated_row = dict(target)
            for key, val in updates.items():
                updated_row[key] = "" if val is None else str(val)

            if effective_attempt_id and "attempt_id" not in updates:
                updated_row["attempt_id"] = effective_attempt_id

            if set_updated_at and "updated_at_ist" not in updates:
                updated_row["updated_at_ist"] = format_ist_timestamp()

            rows[match_idx] = updated_row
            self._write_customers_unlocked(rows)
            return RowUpdateResult(
                found=True,
                updated=True,
                skipped_duplicate=False,
                row=dict(updated_row),
            )

    def append_call_log(self, payload: Mapping[str, Any]) -> None:
        """Append a raw webhook payload JSON line to call_log.jsonl."""
        line = json.dumps(dict(payload), ensure_ascii=False) + "\n"
        with self._lock:
            self._backend.append_line(self.call_log_file, line)
