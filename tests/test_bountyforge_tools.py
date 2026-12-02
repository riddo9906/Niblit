"""Tests for the governed BountyForge surface (jail, approvals, invariants)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from modules import bountyforge_tools as bft

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="the BountyForge tools invoke the real node binary")

# A stand-in for the real `bfg` CLI. It records its argv so a test can prove which
# flags the governed surface does (and does not) pass, and emits the same JSON
# contracts the real CLI emits.
FAKE_BFG = r"""
const fs = require('fs');
const args = process.argv.slice(2);
if (process.env.BFG_FAKE_RECORD) {
  fs.appendFileSync(process.env.BFG_FAKE_RECORD, JSON.stringify(args) + '\n');
}
const mode = process.env.BFG_FAKE_MODE || '';
const action = args[0];
if (action === 'doctor') {
  const fail = mode === 'fail';
  process.stdout.write(JSON.stringify({
    contract: 'bountyforge.doctor/1',
    version: '0.2.0',
    ok: !fail,
    status: fail ? 'fail' : 'pass',
    checkedAt: '2026-12-01T00:00:00.000Z',
    summary: { pass: fail ? 1 : 2, warn: 0, fail: fail ? 1 : 0, total: 2 },
    checks: [
      { name: 'node', status: 'PASS', detail: 'v24.16.0', fail: false },
      { name: 'ledger', status: fail ? 'FAIL' : 'PASS', detail: 'x', fail: fail }
    ],
    config: { model: { provider: 'ollama' } }
  }));
  process.exit(fail ? 1 : 0);
}
if (action === 'ledger') {
  process.stdout.write(JSON.stringify({ ledger: {
    total: 3, open: 3,
    bySource: [{ source: 'opire', count: 3 }],
    byStatus: [{ status: 'open', count: 3 }]
  }}));
  process.exit(0);
}
if (action === 'workspace') {
  process.stdout.write('cleaned workspace cli-1\n');
  process.exit(0);
}
if (action === 'package' || action === 'submit') {
  process.stdout.write(JSON.stringify({
    status: 'ok',
    submission: {
      patchPath: 'runs/x/submission.patch',
      prPath: 'runs/x/PR_DESCRIPTION.md',
      manifestPath: 'workspaces/x/submission/manifest.json',
      manifest: {
        gateVerdict: 'passed',
        approvedForPush: mode === 'publish',
        notes: 'not approved for push',
        generatedAt: '2026-12-01T00:00:00.000Z'
      }
    },
    verdict: 'passed'
  }));
  process.exit(0);
}
process.exit(2);
"""


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    root = tmp_path / "bountyforge"
    (root / "bin").mkdir(parents=True)
    (root / "repo").mkdir()
    (root / "repo" / "package.json").write_text("{}", encoding="utf-8")
    (root / ".bountyforge").mkdir()
    (root / "bin" / "bfg.js").write_text(FAKE_BFG, encoding="utf-8")
    monkeypatch.setenv(bft.ROOT_ENV, str(root))
    monkeypatch.setenv(bft.APPROVALS_ENV, str(tmp_path / "approvals.json"))
    monkeypatch.setattr(bft, "_test_approval_mode", lambda: True)
    monkeypatch.setenv(bft.REQUIRE_APPROVAL_ENV, "1")
    monkeypatch.delenv("BFG_FAKE_MODE", raising=False)
    monkeypatch.delenv("BFG_FAKE_RECORD", raising=False)
    return root


def test_doctor_is_read_only_and_reports_every_check(tree):
    result = bft.bountyforge_doctor()
    assert result["ok"] is True
    assert result["ready"] is True and result["status"] == "pass"
    assert result["read_only"] is True
    assert result["approval_required"] is False
    assert result["side_effect_level"] == "NONE"
    assert result["audit_recorded"] is True
    assert result["doctor_contract"] == "bountyforge.doctor/1"
    assert result["bfg_version"] == "0.2.0"
    assert result["summary"] == {"pass": 2, "warn": 0, "fail": 0, "total": 2}
    assert {check["name"] for check in result["checks"]} == {"node", "ledger"}
    assert result["blocking"] == []
    assert "config" not in result, "the resolved config is only returned on request"


def test_doctor_can_include_the_redacted_config_on_request(tree):
    assert bft.bountyforge_doctor(include_config=True)["config"] == {"model": {"provider": "ollama"}}


def test_doctor_reports_failures_as_not_ready_without_failing_the_call(tree, monkeypatch):
    monkeypatch.setenv("BFG_FAKE_MODE", "fail")
    result = bft.bountyforge_doctor()
    assert result["ok"] is True, "the diagnostic ran; ok describes execution, not readiness"
    assert result["ready"] is False and result["status"] == "fail"
    assert result["summary"]["fail"] == 1
    assert result["blocking"] == ["ledger"]
    assert result["exit_code"] == 1


def test_missing_tree_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(bft.ROOT_ENV, str(tmp_path / "absent"))
    result = bft.bountyforge_doctor()
    assert result["ok"] is False and result["status"] == "refused"
    assert result["reason_code"] == "root_unavailable"
    assert result["read_only"] is True and result["audit_recorded"] is True


def test_ledger_status_is_read_only(tree):
    result = bft.bountyforge_ledger_status()
    assert result["ok"] is True
    assert result["ledger"]["total"] == 3 and result["ledger"]["open"] == 3
    assert result["ledger"]["bySource"] == [{"source": "opire", "count": 3}]
    assert result["read_only"] is True and result["approval_required"] is False


def test_workflow_tools_require_a_one_time_approval_id(tree):
    repo = str(tree / "repo")
    denied = bft.bountyforge_package("opire:abc123", repo)
    assert denied["ok"] is False and denied["reason_code"] == "approval_required"
    assert denied["read_only"] is False
    assert denied["approval_required"] is True
    assert denied["side_effect_level"] == "WORKSPACE_MUTATION"

    forged = bft.bountyforge_package("opire:abc123", repo, approval_id="bfgappr-forged")
    assert forged["ok"] is False and forged["reason_code"] == "approval_required"

    wrong = bft.mint_approval("bountyforge_submit")
    mismatched = bft.bountyforge_package("opire:abc123", repo, approval_id=wrong["id"])
    assert mismatched["ok"] is False and mismatched["reason_code"] == "approval_wrong_tool"

    approval = bft.mint_approval("bountyforge_package")
    allowed = bft.bountyforge_package("opire:abc123", repo, approval_id=approval["id"])
    assert allowed["ok"] is True and allowed["gate_verdict"] == "passed"
    assert allowed["approved_for_push"] is False
    assert allowed["audit_recorded"] is True


def test_an_approval_id_is_single_use(tree):
    approval = bft.mint_approval("bountyforge_workspace_clean")
    first = bft.bountyforge_workspace_clean("cli-1", approval_id=approval["id"])
    assert first["ok"] is True and "cleaned workspace" in first["stdout"]
    replay = bft.bountyforge_workspace_clean("cli-1", approval_id=approval["id"])
    assert replay["ok"] is False and replay["reason_code"] == "approval_required"


def test_repository_paths_must_stay_inside_the_bountyforge_tree(tree, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    approval = bft.mint_approval("bountyforge_package")
    # A refused path must not consume the approval, so one id covers all three.
    escaped = bft.bountyforge_package("opire:abc123", str(outside), approval_id=approval["id"])
    assert escaped["ok"] is False and escaped["reason_code"] == "outside_jail"

    home = bft.bountyforge_package("opire:abc123", str(tree / ".bountyforge"),
                                   approval_id=approval["id"])
    assert home["ok"] is False and home["reason_code"] == "sensitive_path"

    relative = bft.bountyforge_package("opire:abc123", "repo", approval_id=approval["id"])
    assert relative["ok"] is False and relative["reason_code"] == "path_not_absolute"


def test_identifiers_cannot_name_paths(tree):
    for value in ("../escape", "..\\escape", "a/b", ""):
        result = bft.bountyforge_workspace_clean(value)
        assert result["ok"] is False
        assert result["reason_code"] in {"identifier_invalid", "approval_required"}


def test_submit_never_passes_publish_or_check(tree, monkeypatch, tmp_path):
    record = tmp_path / "argv.jsonl"
    monkeypatch.setenv("BFG_FAKE_RECORD", str(record))
    approval = bft.mint_approval("bountyforge_submit")
    result = bft.bountyforge_submit("opire:abc123", str(tree / "repo"),
                                    approval_id=approval["id"])
    assert result["ok"] is True and result["approved_for_push"] is False

    calls = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert calls, "the fake CLI should have recorded its argv"
    for argv in calls:
        assert "--publish" not in argv, "the MCP surface must never authorise a push"
        assert "--check" not in argv, "callers must not inject arbitrary check commands"
        assert argv[0] in {"submit", "package"}


def test_a_manifest_claiming_push_approval_is_reported_as_a_failure(tree, monkeypatch):
    monkeypatch.setenv("BFG_FAKE_MODE", "publish")
    approval = bft.mint_approval("bountyforge_package")
    result = bft.bountyforge_package("opire:abc123", str(tree / "repo"),
                                     approval_id=approval["id"])
    assert result["ok"] is False
    assert result["reason_code"] == "push_approval_leaked"
    assert result["side_effect_level"] == "WORKSPACE_MUTATION"


def test_status_advertises_the_fixed_actions_and_invariants(tree):
    report = bft.status()
    assert report["root"] == str(Path(bft.root()))
    assert set(report["actions"]) == {"doctor", "ledger_stats", "workspace_clean",
                                      "package", "submit"}
    assert report["invariants"] == {"approvedForPush": False,
                                    "publish_flag_reachable": False,
                                    "check_flag_reachable": False}
    names = {entry["name"] for entry in report["tools"]}
    assert names == set(bft.TOOL_SCHEMAS)
    for entry in report["tools"]:
        assert "read_only" in entry and "approval_required" in entry
        assert entry["side_effect_level"] in {"NONE", "WORKSPACE_MUTATION"}

def test_production_package_approval_is_core_owned_and_digest_bound(tree, monkeypatch, tmp_path):
    from modules import approval_authority
    from modules import core_tool_runtime

    monkeypatch.setattr(bft, "_test_approval_mode", lambda: False)
    monkeypatch.setattr(bft, "_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(core_tool_runtime, "current_command_scope",
                        lambda: {"actor_id": "human.operator", "workspace_id": "code"})
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *args, **kwargs: True)
    repo = str(tree / "repo")
    binding = {"workspace_root": str(tree.resolve()),
               "action": {"bounty_id": "opire:abc123", "repo": repo,
                          "action": "package"}}
    approval = bft.mint_approval("bountyforge_package", binding=binding,
                                 actor="human.operator")
    wrong = bft.bountyforge_package("opire:other", repo,
                                    approval_id=approval["approval_id"])
    assert wrong["ok"] is False
    assert wrong["reason_code"] == "approval_digest_mismatch"

    approval2 = bft.mint_approval("bountyforge_package", binding=binding,
                                  actor="human.operator")
    accepted = bft.bountyforge_package("opire:abc123", repo,
                                       approval_id=approval2["approval_id"])
    assert accepted["ok"] is True

def test_core_audit_failure_blocks_bountyforge_package(tree, monkeypatch):
    monkeypatch.setattr(bft, "_require_audit",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            bft.BountyForgePolicyError("audit_unavailable", "no Core audit")))
    monkeypatch.setenv("BFG_FAKE_RECORD", str(tree / "calls.jsonl"))
    approval = bft.mint_approval("bountyforge_package")
    result = bft.bountyforge_package("opire:abc123", str(tree / "repo"),
                                    approval_id=approval["id"])
    assert result["ok"] is False
    assert result["reason_code"] == "audit_unavailable"
    assert not (tree / "calls.jsonl").exists()
