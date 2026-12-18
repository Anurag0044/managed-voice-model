"""Application configuration loaded from environment and .env via python-dotenv."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw)


class Settings(BaseModel):
    """Runtime settings for the Sarvam Managed Voice Agents bridge."""

    storage_mode: Literal["local", "gcs"] = "local"
    data_dir: Path = Path("data")
    customer_file: str = "customers.csv"
    memory_file: str = "memory.txt"
    call_log_file: str = "call_log.jsonl"
    gcs_bucket: str = ""

    sarvam_api_key: str = ""
    sarvam_org_id: str = ""
    sarvam_workspace_id: str = ""
    sarvam_app_id: str = ""
    sarvam_app_version: int = 1
    sarvam_connection_id: str = ""
    agent_phone_number: str = ""
    sarvam_webhook_id: str = ""
    sarvam_webhook_secret: str = ""

    webhook_bearer_token: str = ""

    public_base_url: str = ""
    max_concurrent_calls: int = Field(default=4, ge=1, le=4)
    run_calls_api_key: str = ""

    @field_validator("storage_mode", mode="before")
    @classmethod
    def _normalize_storage_mode(cls, value: object) -> str:
        if isinstance(value, str):
            return value.strip().lower() or "local"
        return str(value)

    @field_validator("customer_file", "memory_file", "call_log_file")
    @classmethod
    def _non_empty_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Configured filename must not be empty")
        return cleaned

    @model_validator(mode="after")
    def _validate_gcs_requirements(self) -> Settings:
        if self.storage_mode == "gcs" and not self.gcs_bucket.strip():
            raise ValueError("GCS_BUCKET must be set when STORAGE_MODE=gcs")
        return self

    @classmethod
    def from_env(
        cls,
        env_file: str | Path | None = None,
        *,
        override: bool = False,
    ) -> Settings:
        """Load .env (if present) and construct validated Settings."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=override)
        else:
            load_dotenv(override=override)

        return cls(
            storage_mode=os.getenv("STORAGE_MODE", "local"),
            data_dir=Path(os.getenv("DATA_DIR", "data").strip() or "data"),
            customer_file=os.getenv("CUSTOMER_FILE", "customers.csv"),
            memory_file=os.getenv("MEMORY_FILE", "memory.txt"),
            call_log_file=os.getenv("CALL_LOG_FILE", "call_log.jsonl"),
            gcs_bucket=os.getenv("GCS_BUCKET", "").strip(),
            sarvam_api_key=os.getenv("SARVAM_API_KEY", "").strip(),
            sarvam_org_id=os.getenv("SARVAM_ORG_ID", "").strip(),
            sarvam_workspace_id=os.getenv("SARVAM_WORKSPACE_ID", "").strip(),
            sarvam_app_id=os.getenv("SARVAM_APP_ID", "").strip(),
            sarvam_app_version=_env_int("SARVAM_APP_VERSION", 1),
            sarvam_connection_id=os.getenv("SARVAM_CONNECTION_ID", "").strip(),
            agent_phone_number=os.getenv("AGENT_PHONE_NUMBER", "").strip(),
            sarvam_webhook_id=os.getenv("SARVAM_WEBHOOK_ID", "").strip(),
            sarvam_webhook_secret=os.getenv("SARVAM_WEBHOOK_SECRET", "").strip(),
            webhook_bearer_token=os.getenv("WEBHOOK_BEARER_TOKEN", "").strip(),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip(),
            max_concurrent_calls=_env_int("MAX_CONCURRENT_CALLS", 4),
            run_calls_api_key=os.getenv("RUN_CALLS_API_KEY", "").strip(),
        )


def get_settings() -> Settings:
    """Return Settings loaded from the current environment and .env."""
    return Settings.from_env()
