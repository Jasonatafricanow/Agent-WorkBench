"""Tests for ADR-0006 workspace governance modes (solo/team/org), migration v20, CLI, and governance console."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path

import test_owner_console
from workdesk.__main__ import main as cli_main
from workdesk.errors import InvalidOperation
from workdesk.policy import (
    DEFAULT_GOVERNANCE_MODE,
    ReviewBudget,
    ReviewPolicy,
    WorkspacePolicy,
    load_workspace_policy,
    policy_for_mode,
    set_workspace_policy,
)
from workdesk.storage import _migration_entries, connect, migrate, read_snapshot, schema_version, write_transaction


def _read_policy(db: str | Path, workspace_id: str) -> WorkspacePolicy:
    with read_snapshot(db) as conn:
        return load_workspace_policy(conn, workspace_id)


class GovernancePolicyUnitTests(unittest.TestCase):
    def test_mode_presets_distinguish_solo_team_org_and_preserve_owner_gate(self):
        solo = policy_for_mode("solo", workspace_id="ws")
        team = policy_for_mode("team", workspace_id="ws")
        org = policy_for_mode("org", workspace_id="ws")

        self.assertTrue(solo.allow_full_access_cli)
        self.assertFalse(solo.default_strict_mcp)
        self.assertEqual(solo.default_autonomy_level, "agent_bounded")
        self.assertTrue(solo.high_risk_approval_only)
        self.assertTrue(solo.telegram_one_click_confirm)
        self.assertTrue(solo.require_owner_final_acceptance)

        self.assertTrue(team.allow_full_access_cli)
        self.assertTrue(team.default_strict_mcp)
        self.assertEqual(team.default_autonomy_level, "agent_bounded")
        self.assertFalse(team.high_risk_approval_only)
        self.assertTrue(team.telegram_one_click_confirm)
        self.assertTrue(team.require_owner_final_acceptance)

        self.assertFalse(org.allow_full_access_cli)
        self.assertTrue(org.default_strict_mcp)
        self.assertEqual(org.default_autonomy_level, "agent_supervised")
        self.assertFalse(org.high_risk_approval_only)
        self.assertFalse(org.telegram_one_click_confirm)
        self.assertTrue(org.require_owner_final_acceptance)

        # ReviewPolicy defaults
        self.assertEqual(solo.review_policy.default_model, "gemini-4-carbon-medium")
        self.assertEqual(solo.review_policy.fallback_when_same_family, "claude-opus-5-5-high")
        self.assertEqual(solo.review_policy.fallback_when_unknown, "gemini-4-neon-medium")
        self.assertEqual(solo.review_policy.auto_review_kinds, frozenset({"code", "deploy"}))
        self.assertEqual(solo.review_policy.max_rework_rounds, 2)
        self.assertEqual(solo.review_policy.review_budget.idle_timeout_s, 180)
        self.assertEqual(solo.review_policy.review_budget.total_timeout_s, 480)

        # Solo mode enables recommended Phase 3 ReviewPolicy presets; team/org keep False
        self.assertTrue(solo.review_policy.rework_only_on_blocking)
        self.assertTrue(solo.review_policy.batch_low_risk_passed)
        self.assertTrue(solo.review_policy.require_evidence_on_deep_pass)
        for other in (team, org):
            self.assertFalse(other.review_policy.rework_only_on_blocking)
            self.assertFalse(other.review_policy.batch_low_risk_passed)
            self.assertFalse(other.review_policy.require_evidence_on_deep_pass)

        # Explicit overrides can still turn off individual solo preset flags
        solo_custom = policy_for_mode("solo", review_policy={"rework_only_on_blocking": False})
        self.assertFalse(solo_custom.review_policy.rework_only_on_blocking)
        self.assertTrue(solo_custom.review_policy.batch_low_risk_passed)
        self.assertTrue(solo_custom.review_policy.require_evidence_on_deep_pass)

    def test_fallback_when_same_family_ordered_list_skips_cooling_down_families(self):
        from workdesk.reviews import select_review_model

        rp = ReviewPolicy.from_raw({
            "fallback_when_same_family": [
                "claude-opus-5-5-high",
                "gemini-4-neon-medium",
                "claude-opus-5-5-high",  # duplicate deduplicated
            ]
        })
        self.assertEqual(rp.fallback_when_same_family, ("claude-opus-5-5-high", "gemini-4-neon-medium"))
        self.assertEqual(rp.to_dict()["fallback_when_same_family"], ["claude-opus-5-5-high", "gemini-4-neon-medium"])
        self.assertEqual(select_review_model("gemini-4-carbon-high", rp), "claude-opus-5-5-high")
        self.assertEqual(
            select_review_model("gemini-4-carbon-high", rp, cooling_down_families={"claude"}),
            "gemini-4-neon-medium",
        )
        # All cooled -> deterministic fallback to first entry
        self.assertEqual(
            select_review_model("gemini-4-carbon-high", rp, cooling_down_families={"claude", "neon"}),
            "claude-opus-5-5-high",
        )
        # Non-carbon producing model uses default_model
        self.assertEqual(select_review_model("claude-opus-5-5-high", rp), rp.default_model)

        # Invalid list values rejected
        with self.assertRaises(InvalidOperation):
            ReviewPolicy.from_raw({"fallback_when_same_family": []})
        with self.assertRaises(InvalidOperation):
            ReviewPolicy.from_raw({"fallback_when_same_family": ["  "]})
        with self.assertRaises(InvalidOperation):
            ReviewPolicy.from_raw({"fallback_when_same_family": [123]})

    def test_single_field_overrides_and_invariants(self):
        custom = policy_for_mode(
            "org",
            workspace_id="ws",
            overrides={"allow_full_access_cli": True, "telegram_one_click_confirm": True},
            review_policy={"max_rework_rounds": 3, "auto_review_kinds": ["code", "deploy", "device"]},
        )
        self.assertEqual(custom.governance_mode, "org")
        self.assertTrue(custom.allow_full_access_cli)
        self.assertTrue(custom.telegram_one_click_confirm)
        self.assertEqual(custom.review_policy.max_rework_rounds, 3)
        self.assertEqual(custom.review_policy.auto_review_kinds, frozenset({"code", "deploy", "device"}))

        # Core invariant: owner final acceptance can NEVER be disabled
        with self.assertRaises(InvalidOperation):
            policy_for_mode("solo", overrides={"require_owner_final_acceptance": False})
        with self.assertRaises(InvalidOperation):
            WorkspacePolicy(
                workspace_id="ws",
                governance_mode="solo",
                allow_full_access_cli=True,
                default_strict_mcp=False,
                default_autonomy_level="agent_bounded",
                high_risk_approval_only=True,
                telegram_one_click_confirm=True,
                require_owner_final_acceptance=False,
            )

        # Invalid mode / kinds / rework bounds rejected
        with self.assertRaises(InvalidOperation):
            policy_for_mode("anarchy")
        with self.assertRaises(InvalidOperation):
            ReviewPolicy.from_raw({"max_rework_rounds": 99})
        with self.assertRaises(InvalidOperation):
            ReviewPolicy.from_raw({"auto_review_kinds": ["code", "unknown_kind"]})
        with self.assertRaises(InvalidOperation):
            ReviewBudget.from_raw({"idle_timeout_s": 5})

    def test_migration_v20_db_constraints_and_cli_bootstrap_set_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "wb.sqlite")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "--db", db, "bootstrap",
                    "--workspace", "home", "--title", "Home NAS",
                    "--mode", "solo",
                    "--owner", "owner", "--owner-name", "Owner",
                    "--agent", "assistant", "--agent-name", "Assistant",
                ])
            self.assertEqual(rc, 0)
            latest = max(v for v, _, _ in _migration_entries())
            self.assertEqual(schema_version(db), latest)

            pol = _read_policy(db, "home")
            self.assertEqual(pol.governance_mode, "solo")
            self.assertTrue(pol.allow_full_access_cli)

            # Default workspace created without explicit governance_mode defaults to 'org'
            with write_transaction(db) as conn:
                conn.execute(
                    "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('corp','Corp','owner','UTC','2026-12-13T00:00:00Z')"
                )
            corp = _read_policy(db, "corp")
            self.assertEqual(corp.governance_mode, DEFAULT_GOVERNANCE_MODE)
            self.assertEqual(corp.governance_mode, "org")

            # SQLite CHECK constraints block invalid mode and invalid review_policy_json
            with closing(connect(db)) as conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE workspaces SET governance_mode='invalid' WHERE id='home'")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE workspaces SET review_policy_json='[]' WHERE id='home'")

            # CLI set-mode switches mode & merges review policy
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main([
                    "--db", db, "set-mode",
                    "--workspace", "corp", "--mode", "team",
                    "--review-policy-json", json.dumps({"max_rework_rounds": 3, "review_budget": {"idle_timeout_s": 90}}),
                ])
            self.assertEqual(rc2, 0)
            out = json.loads(buf2.getvalue())
            self.assertEqual(out["governance_mode"], "team")
            self.assertEqual(out["review_policy"]["max_rework_rounds"], 3)
            self.assertEqual(out["review_policy"]["review_budget"]["idle_timeout_s"], 90)
            self.assertEqual(out["review_policy"]["review_budget"]["total_timeout_s"], 480)

            # Subsequent partial update preserves prior review_policy fields
            pol2 = set_workspace_policy(db, "corp", review_policy={"default_model": "gemini-4-carbon-low"})
            self.assertEqual(pol2.review_policy.default_model, "gemini-4-carbon-low")
            self.assertEqual(pol2.review_policy.max_rework_rounds, 3)


class GovernanceConsoleModeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_owner_console.OwnerConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_owner_console_can_view_and_switch_governance_mode(self):
        html = self.fixture.get("/governance", self.fixture.owner_auth)
        self.assertIn("工作区治理模式", html)
        self.assertIn("mode=<b>org</b>", html)

        st, loc = self.fixture.post_form(self.fixture.form(
            action="set_governance_mode",
            back="/governance",
            nonce="gov-solo-1",
            governance_mode="solo",
            default_model="gemini-4-carbon-medium",
            max_rework_rounds="3",
            auto_review_kinds="code,deploy",
        ))
        self.assertEqual(st, 303, loc)
        self.assertIn("ok=", loc)

        pol = _read_policy(self.fixture.db, "ws")
        self.assertEqual(pol.governance_mode, "solo")
        self.assertEqual(pol.review_policy.max_rework_rounds, 3)

        html2 = self.fixture.get("/governance", self.fixture.owner_auth)
        self.assertIn("mode=<b>solo</b>", html2)
        self.assertIn("强制保留（永不跳过）", html2)


if __name__ == "__main__":
    unittest.main()
