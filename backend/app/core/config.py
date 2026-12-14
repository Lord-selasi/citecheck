"""Application settings (SPEC §15). Every value comes from the environment; defaults are
the spec defaults. Secrets are SecretStr so they never appear in reprs or logs."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    # --- environment -----------------------------------------------------------
    app_env: Literal["local", "test", "prod"] = "local"
    app_name: str = "CiteCheck"
    tenant_code: str = Field(default="GPS", pattern=r"^[A-Z][A-Z0-9_]{1,31}$")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- connections -----------------------------------------------------------
    database_url: SecretStr
    migration_database_url: SecretStr | None = None
    redis_url: SecretStr
    models_url: str = "http://models:8001"
    keycloak_health_url: str = "http://keycloak:9000/auth/health/ready"
    readiness_timeout_s: float = Field(default=2.0, gt=0, le=10)

    # --- storage ---------------------------------------------------------------
    storage_backend: Literal["local", "s3"] = "local"
    local_storage_dir: str = "/data/storage"
    storage_url_signing_key: SecretStr | None = None
    s3_bucket: str = ""
    aws_region: str = "eu-west-2"

    # --- LLM and models --------------------------------------------------------
    llm_model_id: str = ""
    llm_region: str = "eu-west-2"
    judge_model_id: str = ""
    embed_model: str = "BAAI/bge-m3"
    rerank_model: str = "BAAI/bge-reranker-v2-m3"

    # --- voice -----------------------------------------------------------------
    stt_provider: Literal["transcribe", "local"] = "transcribe"
    stt_confirm_below: float = Field(default=0.85, ge=0, le=1)
    tts_voice: str = ""

    # --- identity --------------------------------------------------------------
    keycloak_realm: str = "citecheck"
    keycloak_client_id: str = "citecheck-pwa"
    # Empty until the owner's final domain exists (owner decision L, SPEC §9.1.6).
    webauthn_rp_id: str = ""

    # --- Secrets Manager ids ---------------------------------------------------
    field_key_secret_id: str = ""
    audit_signing_secret_id: str = ""

    # --- retrieval and answering tunables (SPEC §7) ----------------------------
    vector_top_k: int = Field(default=30, ge=1, le=200)
    keyword_top_k: int = Field(default=30, ge=1, le=200)
    rrf_k: int = Field(default=60, ge=1)
    fused_top_k: int = Field(default=40, ge=1, le=200)
    rerank_candidates: int = Field(default=20, ge=1, le=200)
    rerank_top_k: int = Field(default=8, ge=1, le=50)
    gate_threshold: float = Field(default=0.30, ge=0, le=1)
    max_drop_ratio: float = Field(default=0.34, ge=0, le=1)
    entailment_min: float = Field(default=0.70, ge=0, le=1)
    llm_temperature: float = Field(default=0.0, ge=0, le=1)
    max_answer_sentences: int = Field(default=6, ge=1, le=20)
    question_max_chars: int = Field(default=1000, ge=1, le=10_000)

    # --- ingestion -------------------------------------------------------------
    ocr_confidence_min: float = Field(default=0.90, ge=0, le=1)
    # Docling model weights baked into the worker image (backend/Dockerfile, stage ingest).
    docling_artifacts_path: str = "/opt/docling-models"

    # --- request limits (SPEC §9.4) --------------------------------------------
    max_json_body_bytes: int = Field(default=16_384, ge=1024)

    # --- retention (SPEC §10) --------------------------------------------------
    retention_query_log_years: int = Field(default=7, ge=1)
    retention_audit_years: int = Field(default=7, ge=1)
    retention_app_log_months: int = Field(default=12, ge=1)

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        if self.rerank_candidates > self.fused_top_k:
            raise ValueError("RERANK_CANDIDATES must not exceed FUSED_TOP_K")
        if self.rerank_top_k > self.rerank_candidates:
            raise ValueError("RERANK_TOP_K must not exceed RERANK_CANDIDATES")
        if self.storage_backend == "s3" and not self.s3_bucket:
            raise ValueError("S3_BUCKET is required when STORAGE_BACKEND=s3")
        if self.storage_backend == "local" and self.storage_url_signing_key is None:
            raise ValueError("STORAGE_URL_SIGNING_KEY is required when STORAGE_BACKEND=local")
        if self.app_env == "prod" and self.storage_backend != "s3":
            # Production data never goes to a local filesystem adapter (SPEC §15).
            raise ValueError("prod requires STORAGE_BACKEND=s3")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # Required fields (DATABASE_URL, REDIS_URL) come from the environment.
    return Settings()
