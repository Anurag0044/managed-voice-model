"""Phase 1 tests for config, memory_loader, and unified FileStore (CSV, XLSX, local, GCS)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.config import Settings
from app.file_store import (
    REQUIRED_COLUMNS,
    FileStore,
    format_ist_timestamp,
    is_valid_e164,
    validate_e164_phone,
)
from app.memory_loader import MAX_MEMORY_CHARS, clean_memory_text, load_memory_text


def _sample_rows() -> list[dict[str, str]]:
    return [
        {
            "row_id": "CUST-001",
            "name": "Test User One",
            "phone_number": "+919000000001",
            "customer_notes": "Prefers evening call",
            "call_status": "PENDING",
            "attempt_id": "",
            "detected_intent": "",
            "collected_items": "",
            "confirmed": "",
            "callback_or_notes": "",
            "transcript_summary": "",
            "updated_at_ist": "",
        },
        {
            "row_id": "CUST-002",
            "name": "Test User Two",
            "phone_number": "+919000000002",
            "customer_notes": "Usually orders milk crates",
            "call_status": "PENDING",
            "attempt_id": "",
            "detected_intent": "",
            "collected_items": "",
            "confirmed": "",
            "callback_or_notes": "",
            "transcript_summary": "",
            "updated_at_ist": "",
        },
        {
            "row_id": "CUST-003",
            "name": "Test User Three",
            "phone_number": "+919000000003",
            "customer_notes": "New contact",
            "call_status": "PENDING",
            "attempt_id": "",
            "detected_intent": "",
            "collected_items": "",
            "confirmed": "",
            "callback_or_notes": "",
            "transcript_summary": "",
            "updated_at_ist": "",
        },
    ]


class _FakeNotFoundError(Exception):
    pass


_FakeNotFoundError.__name__ = "NotFound"


class _FakeBlob:
    def __init__(self, store: dict[str, bytes], name: str) -> None:
        self._store = store
        self._name = name

    def download_as_bytes(self) -> bytes:
        if self._name not in self._store:
            raise _FakeNotFoundError(self._name)
        return self._store[self._name]

    def upload_from_string(self, data: bytes | str, content_type: str | None = None) -> None:
        del content_type
        self._store[self._name] = data.encode("utf-8") if isinstance(data, str) else bytes(data)


class _FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self.objects, name)


class _FakeGCSClient:
    def __init__(self) -> None:
        self.buckets: dict[str, _FakeBucket] = {}

    def bucket(self, name: str) -> _FakeBucket:
        return self.buckets.setdefault(name, _FakeBucket())


def test_csv_round_trip(tmp_path: Path) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file="customers.csv")
    rows = _sample_rows()
    store.write_customers(rows, validate_phones=True)

    loaded = store.read_customers(validate_phones=True)
    assert loaded == rows
    assert tuple(loaded[0].keys()) == REQUIRED_COLUMNS


def test_xlsx_round_trip(tmp_path: Path) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file="customers.xlsx")
    rows = _sample_rows()
    store.write_customers(rows, validate_phones=True)

    loaded = store.read_customers(validate_phones=True)
    assert loaded == rows
    assert tuple(loaded[0].keys()) == REQUIRED_COLUMNS


@pytest.mark.parametrize("filename", ["customers.csv", "customers.xlsx"])
def test_single_row_update_does_not_alter_other_rows(tmp_path: Path, filename: str) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file=filename)
    original = _sample_rows()
    store.write_customers(original)

    result = store.update_customer_row(
        row_id="CUST-002",
        attempt_id="att-100",
        updates={
            "call_status": "COMPLETED",
            "detected_intent": "place_order",
            "collected_items": "Full Cream Milk 1L: 12 crate",
            "confirmed": "Haan",
            "transcript_summary": "Customer ordered 12 crates.",
        },
    )

    assert result.found is True
    assert result.updated is True
    assert result.skipped_duplicate is False
    assert result.row is not None
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} IST", result.row["updated_at_ist"])

    all_rows = store.read_customers()
    assert all_rows[0] == original[0]
    assert all_rows[2] == original[2]
    assert all_rows[1]["call_status"] == "COMPLETED"
    assert all_rows[1]["attempt_id"] == "att-100"
    assert all_rows[1]["collected_items"] == "Full Cream Milk 1L: 12 crate"
    assert not list(tmp_path.glob("*.tmp"))


def test_duplicate_attempt_id_skip_and_new_attempt_allowed(tmp_path: Path) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file="customers.csv")
    store.write_customers(_sample_rows())

    # First transition: PENDING -> CALLING with att-1
    r1 = store.update_customer_row(
        row_id="CUST-001",
        attempt_id="att-1",
        updates={"call_status": "CALLING"},
    )
    assert r1.updated is True

    # Same attempt_id transitions CALLING -> COMPLETED
    r2 = store.update_customer_row(
        row_id="CUST-001",
        attempt_id="att-1",
        updates={"call_status": "COMPLETED", "collected_items": "Paneer 1kg: 2 kg"},
    )
    assert r2.updated is True
    assert r2.skipped_duplicate is False

    # Repeat webhook delivery for same attempt_id while already terminal must be skipped
    r3 = store.update_customer_row(
        row_id="CUST-001",
        attempt_id="att-1",
        updates={"call_status": "FAILED", "collected_items": "OVERWRITE_ATTEMPT"},
    )
    assert r3.found is True
    assert r3.updated is False
    assert r3.skipped_duplicate is True

    persisted = store.get_customer_by_row_id("CUST-001")
    assert persisted is not None
    assert persisted["call_status"] == "COMPLETED"
    assert persisted["collected_items"] == "Paneer 1kg: 2 kg"

    # A new attempt_id on the same row_id is allowed
    r4 = store.update_customer_row(
        row_id="CUST-001",
        attempt_id="att-2",
        updates={"call_status": "NO_ANSWER", "callback_or_notes": "Ring timeout"},
    )
    assert r4.updated is True
    assert r4.skipped_duplicate is False
    assert store.get_customer_by_row_id("CUST-001")["attempt_id"] == "att-2"


def test_lookup_missing_row_and_invalid_schema(tmp_path: Path) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file="customers.csv")
    store.write_customers(_sample_rows())

    assert store.get_customer_by_row_id("CUST-999") is None
    res = store.update_customer_row(
        row_id="CUST-999",
        attempt_id="att-x",
        updates={"call_status": "FAILED"},
    )
    assert res.found is False
    assert res.updated is False

    (tmp_path / "bad.csv").write_text("row_id,name\nCUST-1,A\n", encoding="utf-8")
    bad_store = FileStore(storage_mode="local", data_dir=tmp_path, customer_file="bad.csv")
    with pytest.raises(ValueError, match="Invalid customer sheet columns"):
        bad_store.read_customers()


def test_e164_phone_validation() -> None:
    assert is_valid_e164("+919000000001") is True
    assert validate_e164_phone("  +918012345678 ") == "+918012345678"

    for bad in ("9000000001", "+91900000001", "+9190000000012", "+14155552671", ""):
        assert is_valid_e164(bad) is False
        with pytest.raises(ValueError):
            validate_e164_phone(bad)


def test_memory_loader_validation_whitespace_and_cap(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("   \n\t\n  ", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_memory_text(empty_file)

    messy_file = tmp_path / "messy.txt"
    messy_file.write_text("  LINE   ONE  \r\n\r\n\r\n\r\n  LINE\t\tTWO   ", encoding="utf-8")
    assert load_memory_text(messy_file) == "LINE ONE\n\nLINE TWO"

    long_words = ("word " * 1500).strip()
    assert len(long_words) > MAX_MEMORY_CHARS
    capped = clean_memory_text(long_words)
    assert len(capped) <= MAX_MEMORY_CHARS
    assert not capped.endswith("wor")

    unbroken = "A" * 6500
    assert len(clean_memory_text(unbroken)) == MAX_MEMORY_CHARS


def test_append_call_log(tmp_path: Path) -> None:
    store = FileStore(storage_mode="local", data_dir=tmp_path)
    store.append_call_log({"event": "first", "attempt_id": "a1"})
    store.append_call_log({"event": "second", "attempt_id": "a2"})

    lines = (tmp_path / "call_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["attempt_id"] == "a1"
    assert json.loads(lines[1])["attempt_id"] == "a2"


def test_config_from_env_and_repo_data_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "STORAGE_MODE=local\n"
        "DATA_DIR=custom_data\n"
        "CUSTOMER_FILE=customers.xlsx\n"
        "MAX_CONCURRENT_CALLS=3\n"
        "RUN_CALLS_API_KEY=secret123\n",
        encoding="utf-8",
    )
    settings = Settings.from_env(env_file=env_file, override=True)
    assert settings.storage_mode == "local"
    assert settings.data_dir == Path("custom_data")
    assert settings.customer_file == "customers.xlsx"
    assert settings.max_concurrent_calls == 3
    assert settings.run_calls_api_key == "secret123"

    monkeypatch.setenv("STORAGE_MODE", "gcs")
    monkeypatch.setenv("GCS_BUCKET", "")
    with pytest.raises(ValueError, match="GCS_BUCKET"):
        Settings.from_env(override=False)

    # Verify checked-in sample data files parse cleanly
    repo_root = Path(__file__).resolve().parent.parent
    repo_store = FileStore(storage_mode="local", data_dir=repo_root / "data")
    assert len(repo_store.read_customers(validate_phones=True)) == 3
    loaded_memory = repo_store.load_memory()
    assert len(loaded_memory) > 0
    assert "GOAL:" in loaded_memory


def test_gcs_mode_round_trip_with_fake_client() -> None:
    fake_client = _FakeGCSClient()
    store = FileStore(
        storage_mode="gcs",
        gcs_bucket="test-bucket",
        customer_file="customers.xlsx",
        gcs_client=fake_client,
    )
    bucket = fake_client.bucket("test-bucket")
    bucket.blob("memory.txt").upload_from_string("  Hello   GCS  ")

    assert store.load_memory() == "Hello GCS"

    store.write_customers(_sample_rows(), validate_phones=True)
    result = store.update_customer_row(
        row_id="CUST-003",
        attempt_id="att-gcs-1",
        updates={"call_status": "BUSY", "callback_or_notes": "Line busy"},
    )
    assert result.updated is True
    assert store.get_customer_by_row_id("CUST-003")["call_status"] == "BUSY"

    store.append_call_log({"attempt_id": "att-gcs-1", "status": "BUSY"})
    assert b"att-gcs-1" in bucket.blob("call_log.jsonl").download_as_bytes()
    assert "IST" in format_ist_timestamp()
