from pathlib import Path
from tempfile import TemporaryDirectory

from modules.agent_skill_registry import SkillRegistry


def test_builtin_skill_packs_are_discovered_and_loadable():
    root = Path(__file__).resolve().parents[1] / "skills"
    registry = SkillRegistry(roots=[root])
    catalog = registry.list_skills()
    names = {item["name"] for item in catalog["skills"]}
    expected = len([path for path in root.iterdir() if (path / "SKILL.md").is_file()])
    assert catalog["count"] == expected
    assert expected >= 8
    assert "software-engineering" in names
    loaded = registry.load_skill("software-engineering")
    assert "Preserve all existing user changes" in loaded["content"]
    assert loaded["source"] == "built-in"


def test_user_skill_search_and_loading_are_markdown_only():
    with TemporaryDirectory(prefix=".skill-registry-test-", dir=str(Path(__file__).resolve().parents[1])) as folder:
        root = Path(folder)
        skill_dir = root / "docker-workflows"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: docker-workflows\ndescription: Manage Docker Compose and containers safely.\n---\n# Docker workflows\nAsk for approval before mutations.\n",
            encoding="utf-8",
        )
        (skill_dir / "run.ps1").write_text("Write-Host 'not loaded'", encoding="utf-8")
        registry = SkillRegistry(roots=[root])
        matches = registry.search_skills("docker compose")
        assert matches["skills"][0]["name"] == "docker-workflows"
        loaded = registry.load_skill("docker-workflows")
        assert "Ask for approval" in loaded["content"]
        assert "run.ps1" not in loaded["content"]


def test_skill_registry_does_not_resolve_paths_from_model_input():
    registry = SkillRegistry(roots=[])
    assert registry.load_skill("..").get("error") == "skill_not_found"

# ── workspace skill roots (shared with Freebuff / Claude / Codex) ───────────


def test_workspace_skill_roots_are_discovered_when_present(tmp_path):
    (tmp_path / ".agents" / "skills" / "alpha").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "beta").mkdir(parents=True)
    roots = SkillRegistry._workspace_roots(tmp_path)
    assert roots == [tmp_path / ".agents" / "skills", tmp_path / ".claude" / "skills"]


def test_workspace_skill_roots_skip_missing_directories(tmp_path, monkeypatch):
    monkeypatch.delenv("NIBLIT_SKILL_ROOTS", raising=False)
    assert SkillRegistry._workspace_roots(tmp_path) == []


def test_configured_skill_roots_extend_the_default_catalog(tmp_path, monkeypatch):
    skill = tmp_path / "workspace-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        """---
name: workspace-skill
description: Workspace-installed guidance.
---
# Workspace skill
Read-only guidance; it grants no permission.
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("NIBLIT_SKILL_ROOTS", str(tmp_path))
    names = {item["name"] for item in SkillRegistry().discover(refresh=True)}
    assert "workspace-skill" in names
    loaded = SkillRegistry().load_skill("workspace-skill")
    assert loaded["description"] == "Workspace-installed guidance."


def test_skill_context_is_bounded_and_never_reads_scripts(tmp_path):
    skill = tmp_path / "docker-workflows"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: docker-workflows\ndescription: Manage Docker Compose and containers safely.\n---\n# Docker\nPrefer read-only inspection.\n",
        encoding="utf-8",
    )
    (skill / "run.ps1").write_text("Write-Host 'must not be loaded'", encoding="utf-8")

    context = SkillRegistry(roots=[tmp_path]).context_for("docker compose", max_chars=600)
    assert context["contract"] == "niblit.skill-context/1"
    assert context["untrusted"] is True
    assert context["permissions"] == "none"
    assert context["execution_authority"] == "none"
    assert [item["name"] for item in context["skills"]] == ["docker-workflows"]
    assert "Manage Docker Compose" in context["text"]
    assert len(context["text"]) <= 600
    assert "run.ps1" not in context["text"]


def test_skill_context_requires_a_query(tmp_path):
    context = SkillRegistry(roots=[tmp_path]).context_for("  ")
    assert context["error"] == "query_required"
    assert context["text"] == ""
    assert context["skills"] == []


def test_skill_discovery_is_capped(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    sep = chr(10)
    body = sep.join(["---", "name: {name}", "description: bounded discovery probe", "---", "Body", ""])
    for index in range(105):
        folder = root / f"skill-{index:03d}"
        folder.mkdir()
        (folder / "SKILL.md").write_text(body.format(name=f"skill-{index:03d}"), encoding="utf-8")
    found = SkillRegistry(roots=[root]).discover(refresh=True)
    assert len(found) == 100
    assert {item["name"] for item in found} == {f"skill-{index:03d}" for index in range(100)}
