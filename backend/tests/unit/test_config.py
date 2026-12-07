import pytest
from pydantic import ValidationError

from app.core.config import Settings

REQUIRED = {
    "database_url": "postgresql+asyncpg://u:p@h/db",
    "redis_url": "redis://h:6379/0",
    "storage_url_signing_key": "k" * 32,
}


def make(**overrides: object) -> Settings:
    return Settings.model_validate({**REQUIRED, **overrides})


def test_defaults_match_spec_section_7() -> None:
    s = make()
    assert (s.vector_top_k, s.keyword_top_k) == (30, 30)
    assert s.rrf_k == 60
    assert s.fused_top_k == 40
    assert s.rerank_candidates == 20
    assert s.rerank_top_k == 8
    assert s.gate_threshold == pytest.approx(0.30)
    assert s.max_drop_ratio == pytest.approx(0.34)
    assert s.entailment_min == pytest.approx(0.70)
    assert s.llm_temperature == 0
    assert s.max_answer_sentences == 6
    assert s.question_max_chars == 1000
    assert s.ocr_confidence_min == pytest.approx(0.90)
    assert s.stt_confirm_below == pytest.approx(0.85)
    assert s.aws_region == "eu-west-2"
    assert s.embed_model == "BAAI/bge-m3"
    assert s.rerank_model == "BAAI/bge-reranker-v2-m3"
    assert s.max_json_body_bytes == 16 * 1024


def test_rp_id_is_empty_until_domain_is_chosen() -> None:
    assert make().webauthn_rp_id == ""


def test_secrets_do_not_appear_in_repr() -> None:
    s = make(database_url="postgresql+asyncpg://u:supersecret@h/db")
    assert "supersecret" not in repr(s)


def test_prod_refuses_local_storage() -> None:
    with pytest.raises(ValidationError, match="prod requires STORAGE_BACKEND=s3"):
        make(app_env="prod")


def test_s3_requires_bucket() -> None:
    with pytest.raises(ValidationError, match="S3_BUCKET"):
        make(storage_backend="s3")


def test_rerank_bounds_are_consistent() -> None:
    with pytest.raises(ValidationError):
        make(rerank_candidates=50, fused_top_k=40)


def test_threshold_out_of_range_rejected() -> None:
    with pytest.raises(ValidationError):
        make(gate_threshold=1.5)
