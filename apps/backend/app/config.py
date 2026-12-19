from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.schemas.analysis import (
    MAX_AGGREGATIONS_CEILING,
    MAX_CORRELATION_COLUMNS_CEILING,
    MAX_FILTER_CONDITIONS_CEILING,
    MAX_GROUP_BY_COLUMNS_CEILING,
    MAX_SORT_COLUMNS_CEILING,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    environment: str = Field(default="development")
    log_level: str = Field(default="INFO")

    # Server
    backend_host: str = Field(default="0.0.0.0")
    backend_port: int = Field(default=8000)
    backend_reload: bool = Field(default=False)

    # CORS
    cors_origins: str = Field(default="http://localhost:5173,http://localhost:3000")

    # Database
    postgres_host: str = Field(default="localhost")
    postgres_port: int = Field(default=5432)
    postgres_db: str = Field(default="open_analyst")
    postgres_user: str = Field(default="open_analyst")
    postgres_password: str = Field(default="changeme")
    database_url: str = Field(default="")
    # Connection pool, per process.  Requests wait up to the timeout for a
    # connection, then get 503.
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: float = Field(default=5.0, gt=0)

    @computed_field
    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # Upload limits
    max_upload_size_mb: int = Field(default=25)
    max_dataset_rows: int = Field(default=100_000)
    max_dataset_columns: int = Field(default=200)
    upload_dir: str = Field(default="uploads")

    # Preview limits
    preview_limit_default: int = Field(default=100)
    preview_limit_max: int = Field(default=500)

    # Analysis engine limits.  Per-request limits can only tighten the
    # structural ceilings in the request schemas, hence the ``le`` bounds.
    max_filter_conditions: int = Field(default=20, ge=1, le=MAX_FILTER_CONDITIONS_CEILING)
    max_group_by_columns: int = Field(default=5, ge=0, le=MAX_GROUP_BY_COLUMNS_CEILING)
    max_aggregations_per_request: int = Field(default=20, ge=1, le=MAX_AGGREGATIONS_CEILING)
    max_correlation_columns: int = Field(default=50, ge=2, le=MAX_CORRELATION_COLUMNS_CEILING)
    max_analysis_result_rows: int = Field(default=10_000, ge=1)
    max_sort_columns: int = Field(default=10, ge=1, le=MAX_SORT_COLUMNS_CEILING)
    # The whole serialized AnalysisResult is kept under this many bytes.
    max_analysis_result_bytes: int = Field(default=5_000_000, ge=1)
    analysis_query_timeout_seconds: float = Field(default=30.0, gt=0)
    analysis_duckdb_memory_limit: str = Field(default="1GB")
    analysis_duckdb_threads: int = Field(default=2, ge=1)
    # Analyses executing at once in this process; further requests get 503.
    max_concurrent_analyses: int = Field(default=2, ge=1)

    # LLM provider (Phase 3, M2).  ``disabled`` by default: the rest of the
    # app is unaffected.  No model identifier is defaulted in code (Q18).
    llm_provider: str = Field(default="disabled")
    groq_api_key: SecretStr | None = Field(default=None)
    groq_model: str = Field(default="")
    groq_base_url: str = Field(default="https://api.groq.com/openai/v1")
    llm_structured_output_mode: Literal["auto", "json_schema", "json_object"] = Field(
        default="auto"
    )
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_max_output_tokens: int = Field(default=2000, ge=1)
    llm_request_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    # Shared daily token budget across all callers; 0 = unlimited.
    llm_daily_token_budget: int = Field(default=0, ge=0)

    # Conversations (Phase 3, M3.3).  Sizes can only be tightened: the upper
    # bounds are the design's maximums (M3.1 design §4.5).
    conversation_max_message_chars: int = Field(default=4_000, ge=1, le=10_000)
    conversation_max_assistant_message_chars: int = Field(default=12_000, ge=500, le=20_000)
    # Message payload and conversation state, as compact UTF-8 JSON.
    conversation_max_payload_bytes: int = Field(default=131_072, ge=1_024, le=131_072)
    # A turn's lease is its deadline plus the grace period.
    conversation_turn_timeout_seconds: int = Field(default=120, ge=10)
    conversation_turn_lease_grace_seconds: int = Field(default=30, ge=1)

    @computed_field
    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @computed_field
    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @computed_field
    @property
    def is_development(self) -> bool:
        return self.environment.lower() == "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
