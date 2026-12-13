"""End-to-end proof: workspace skills -> capability registry -> capabilities API.

The three packs under ``.agents/skills`` must survive the real sync path,
expose their manifest metadata through the same snapshot that
``GET /api/capabilities/registry`` serves, and stay idempotent when the operator
runs the sync again.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules import agent_skill_registry, capability_registry  # noqa: E402
from modules.capability_registry import CapabilityRegistry  # noqa: E402

#: ``.../<workspace>/repositories/Niblit/tests/this_file.py`` -> ``<workspace>``.
WORKSPACE = Path(__file__).resolve().parents[3]
SKILLS_ROOT = WORKSPACE / ".agents" / "skills"

EXPECTED = {
    "niblit-skill-builder": "niblit.skill.niblit_skill_builder",
    "niblit-codebase-navigator": "niblit.skill.niblit_codebase_navigator",
    "niblit-platform-evolution": "niblit.skill.niblit_platform_evolution",
}


@pytest.fixture()
def registry(tmp_path):
    assert SKILLS_ROOT.is_dir(), f"workspace skills are missing: {SKILLS_ROOT}"
    return CapabilityRegistry(manifest_dir=tmp_path / "manifests",
                              db_path=tmp_path / "registry.db")


@pytest.fixture()
def sync(monkeypatch, registry):
    """Point the real discovery registry at the workspace and run the real sync."""

    def run() -> list[dict]:
        monkeypatch.setattr(
            agent_skill_registry,
            "_registry",
            agent_skill_registry.SkillRegistry(roots=[SKILLS_ROOT]),
        )
        return registry.sync_skills()

    return run


def test_workspace_skills_appear_through_the_capabilities_api(
    monkeypatch, registry, sync
):
    records = sync()
    assert set(EXPECTED) <= {record["name"] for record in records}

    stored = {record["name"]: record for record in registry.skills()}
    for name, skill_id in EXPECTED.items():
        record = stored[name]
        assert record["skill_id"] == skill_id
        assert record["version"] == "1.0.0"
        assert record["trust_state"] == "first_party"
        assert record["enabled"] is True
        assert record["description"]
        assert record["constraints"]
        assert record["success_criteria"]
        assert "chat" in record["allowed_workspaces"]
        assert record["path"].endswith(f"{name}{chr(92)}SKILL.md") or record["path"].endswith(f"{name}/SKILL.md")

    # Serve the same snapshot through the real handler behind
    # GET /api/capabilities/registry, with the isolated registry injected.
    import server

    monkeypatch.setattr(capability_registry, "_registry", registry)
    app = FastAPI()
    app.add_api_route("/api/capabilities/registry", server.capabilities_registry,
                      methods=["GET"])
    payload = TestClient(app).get("/api/capabilities/registry").json()

    served = {record["name"]: record for record in payload["skills"]}
    assert set(EXPECTED) <= set(served)
    assert served["niblit-skill-builder"]["skill_id"] == EXPECTED["niblit-skill-builder"]
    assert served["niblit-codebase-navigator"]["trust_state"] == "first_party"
    assert payload["counts"]["skills"] == len(payload["skills"]) >= 3


def test_re_sync_is_idempotent(registry, sync):
    first_records = sync()
    first = {record["skill_id"]: record for record in registry.skills()}

    second_records = sync()
    second = {record["skill_id"]: record for record in registry.skills()}

    assert len(first_records) == len(second_records)
    assert set(first) == set(second)
    assert len(second) == len({record["name"] for record in registry.skills()})
    for skill_id in EXPECTED.values():
        assert skill_id in second
        assert second[skill_id]["version"] == first[skill_id]["version"]
        assert second[skill_id]["path"] == first[skill_id]["path"]
        assert second[skill_id]["description"] == first[skill_id]["description"]

    
def test_explicit_sync_refreshes_newly_installed_skill(tmp_path, monkeypatch):
    # Prime the process-level discovery cache before installing a skill.
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setattr(
        agent_skill_registry, "_registry",
        agent_skill_registry.SkillRegistry(roots=[root]),
    )
    assert agent_skill_registry.get_skill_registry().discover() == []

    skill_dir = root / "late-installed-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        """---
name: late-installed-skill
description: A skill installed after the registry cache was populated.
---
# Late-installed skill
This must be discoverable after an explicit capability sync.
""",
        encoding="utf-8",
    )
    (skill_dir / "manifest.json").write_text(
        """{
  "skill_id": "niblit.skill.late_installed",
  "version": "1.0.0",
  "trust_state": "first_party",
  "enabled": true,
  "allowed_workspaces": ["code"],
  "constraints": ["No permission is implied by skill discovery."],
  "success_criteria": ["The skill is present in the capability registry."]
}
""",
        encoding="utf-8",
    )

    registry = CapabilityRegistry(
        manifest_dir=tmp_path / "manifests",
        db_path=tmp_path / "late-registry.db",
    )
    records = registry.sync_skills()
    found = next(item for item in records if item["name"] == "late-installed-skill")
    assert found["skill_id"] == "niblit.skill.late_installed"
    assert found["trust_state"] == "first_party"
    assert found["allowed_workspaces"] == ["code"]
    assert registry.skills()[0]["skill_id"] == "niblit.skill.late_installed"
