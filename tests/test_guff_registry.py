"""GUFF capability registry: identity reconciliation without invention."""

from __future__ import annotations

import json

from modules.guff_registry import (
    CANONICAL_ALIASES,
    CONTRACT,
    ROLE_REQUIREMENTS,
    build_registry,
    role_defaults,
)


def test_canonical_ids_require_a_consulted_identity_source():
    offline = build_registry(fetch_identity=None)
    assert offline["identity_source"] == "static-aliases"
    assert offline["verified"] is False
    # The alias table is a lookup key, not evidence: nothing is named offline.
    assert all(model["canonical_id"] is None for model in offline["models"])

    verified = build_registry(
        fetch_identity=lambda: [{"id": "qwen2.5-0.5b"}]
    )
    by_id = {model["model_id"]: model for model in verified["models"]}
    assert verified["contract"] == CONTRACT
    assert by_id["qwen"]["canonical_id"] == "qwen2.5-0.5b"
    assert by_id["qwen"]["installed"] is True
    assert by_id["qwen"]["verification"] == "verified"
    # Remote/non-LLM roster entries have no local artifact to identify.
    assert CANONICAL_ALIASES["cloud"] is None
    assert by_id["cloud"]["verification"] == "unidentified"
    assert by_id["cloud"]["installed"] is None


def test_models_carry_no_undeclared_capability_claims():
    registry = build_registry()
    for model in registry["models"]:
        assert "capabilities" not in model
        assert "role_affinity" not in model


def test_cloud_identity_marks_installed_models():
    registry = build_registry(
        fetch_identity=lambda: [{"id": "qwen2.5-0.5b"}, {"id": "qwen2.5-coder-3b"}]
    )
    by_id = {model["model_id"]: model for model in registry["models"]}
    assert registry["identity_source"] == "cloud:/v1/runtime/models"
    assert registry["verified"] is True
    assert by_id["qwen"]["installed"] is True
    assert by_id["llama3"]["installed"] is False
    assert by_id["llama3"]["verification"] == "unverified"
    assert by_id["llama3"]["canonical_id"] == "llama3.2-1b"


def test_cloud_unreachable_is_reported_not_guessed():
    def boom():
        raise TimeoutError("cloud identity timeout")

    registry = build_registry(fetch_identity=boom)
    assert registry["identity_source"] == "cloud-unavailable"
    assert registry["verified"] is False
    assert any("identity fetch failed: TimeoutError" in p for p in registry["problems"])
    assert all(model["installed"] is None for model in registry["models"])
    assert all(model["canonical_id"] is None for model in registry["models"])


def test_roles_declare_requirements_and_never_guess_canonical_ids():
    offline = build_registry()
    roles = offline["roles"]
    assert set(roles) == set(ROLE_REQUIREMENTS)
    assert roles["developer"]["preferred"] == "qwen"
    assert roles["developer"]["preferred_canonical_id"] is None
    assert roles["vision"]["requires"] == ["vision"]

    verified = build_registry(fetch_identity=lambda: [{"id": "qwen2.5-0.5b"}])
    assert verified["roles"]["developer"]["preferred_canonical_id"] == "qwen2.5-0.5b"


def test_registry_is_deterministic():
    first = json.dumps(build_registry(), sort_keys=True)
    second = json.dumps(build_registry(), sort_keys=True)
    assert first == second


def test_routing_defaults_preserved_for_every_role():
    defaults = role_defaults()
    assert defaults["developer"]["preferred"] == "qwen"
    assert defaults["analyst"]["preferred"] == "llama3"
    assert defaults["vision"]["preferred"] == "cloud"
    assert defaults["council"]["intent"] == "council"
