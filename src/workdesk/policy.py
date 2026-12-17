"""Workspace governance modes (solo / team / org) and Auto-Reviewer policy (ADR-0006).

Default workspace governance mode is `'org'` so existing deployments and strict multi-role
governance keep identical behavior unless explicitly switched to `'solo'` or `'team'`.

Core invariant: `require_owner_final_acceptance` is ALWAYS True across every mode — even
when a deliverable passes Auto-Reviewer, final ACCEPTED / DONE sign-off belongs to the owner.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from .errors import InvalidOperation, NotFound
from .storage import read_snapshot, write_transaction

GOVERNANCE_MODES = ("solo", "team", "org")
DEFAULT_GOVERNANCE_MODE = "org"

VALID_DELIVERABLE_KINDS = frozenset({"code", "deploy", "device", "general"})
VALID_AUTONOMY_LEVELS = frozenset({
    "human_executes", "agent_prepares", "agent_supervised", "agent_bounded", "agent_exception_only"
})


@dataclass(frozen=True)
class ReviewBudget:
    """Hard time and prompt budgets for independent read-only Auto-Reviewer runs."""
    queue_timeout_s: int = 180
    idle_timeout_s: int = 180
    total_timeout_s: int = 480
    max_summary_chars: int = 1200
    max_diff_chars: int = 8000

    def to_dict(self) -> dict[str, int]:
        return {
            "queue_timeout_s": self.queue_timeout_s,
            "idle_timeout_s": self.idle_timeout_s,
            "total_timeout_s": self.total_timeout_s,
            "max_summary_chars": self.max_summary_chars,
            "max_diff_chars": self.max_diff_chars,
        }

    @classmethod
    def from_raw(cls, raw: Any) -> "ReviewBudget":
        if not raw:
            return cls()
        if not isinstance(raw, dict):
            raise InvalidOperation("review_budget must be an object", field="review_budget")
        base = cls()
        kwargs: dict[str, int] = {}
        limits = {
            "queue_timeout_s": (10, 3600),
            "idle_timeout_s": (10, 1800),
            "total_timeout_s": (30, 3600),
            "max_summary_chars": (200, 16000),
            "max_diff_chars": (500, 100000),
        }
        for key, (lo, hi) in limits.items():
            if key in raw and raw[key] is not None:
                val = raw[key]
                if isinstance(val, bool) or not isinstance(val, int):
                    raise InvalidOperation(f"review_budget.{key} must be an integer", field=f"review_budget.{key}")
                if not (lo <= val <= hi):
                    raise InvalidOperation(
                        f"review_budget.{key} must be between {lo} and {hi}", field=f"review_budget.{key}"
                    )
                kwargs[key] = val
        return replace(base, **kwargs)


@dataclass(frozen=True)
class ReviewPolicy:
    """Workspace-configurable Auto-Reviewer model routing, rework limits, and budgets."""
    enabled: bool = True
    default_model: str = "gemini-4-carbon-medium"
    fallback_when_same_family: str | tuple[str, ...] = "claude-opus-5-5-high"
    fallback_when_unknown: str = "gemini-4-neon-medium"
    same_family_marker: str = "carbon"
    auto_review_kinds: frozenset[str] = field(default_factory=lambda: frozenset({"code", "deploy"}))
    max_rework_rounds: int = 2
    quiet_rework: bool = True
    require_evidence_on_deep_pass: bool = False
    rework_only_on_blocking: bool = False
    batch_low_risk_passed: bool = False
    review_budget: ReviewBudget = field(default_factory=ReviewBudget)
    project_device_priorities: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def same_family_fallbacks(self) -> tuple[str, ...]:
        """Return ordered candidate fallback models when the producing model is in the same family."""
        if isinstance(self.fallback_when_same_family, tuple):
            return self.fallback_when_same_family
        val = str(self.fallback_when_same_family or "").strip()
        return (val,) if val else ()

    def resolve_fallback_when_same_family(
        self, cooling_down_families: Iterable[str] | None = None
    ) -> str:
        """Pick the first ordered fallback model not matching any cooling-down family/marker."""
        candidates = self.same_family_fallbacks()
        if not candidates:
            return self.fallback_when_unknown
        cooled = {str(f).strip().lower() for f in (cooling_down_families or ()) if str(f).strip()}
        if cooled:
            for cand in candidates:
                low = cand.lower()
                if not any(cf in low for cf in cooled):
                    return cand
        return candidates[0]

    def to_dict(self) -> dict[str, Any]:
        fb_val: Any = (
            list(self.fallback_when_same_family)
            if isinstance(self.fallback_when_same_family, tuple)
            else self.fallback_when_same_family
        )
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "default_model": self.default_model,
            "fallback_when_same_family": fb_val,
            "fallback_when_unknown": self.fallback_when_unknown,
            "same_family_marker": self.same_family_marker,
            "auto_review_kinds": sorted(self.auto_review_kinds),
            "max_rework_rounds": self.max_rework_rounds,
            "quiet_rework": self.quiet_rework,
            "require_evidence_on_deep_pass": self.require_evidence_on_deep_pass,
            "rework_only_on_blocking": self.rework_only_on_blocking,
            "batch_low_risk_passed": self.batch_low_risk_passed,
            "review_budget": self.review_budget.to_dict(),
        }
        if self.project_device_priorities:
            out["project_device_priorities"] = {
                k: list(v) for k, v in self.project_device_priorities.items()
            }
        return out

    @classmethod
    def from_raw(
        cls, raw: dict[str, Any] | str | None, *, base: "ReviewPolicy | None" = None
    ) -> "ReviewPolicy":
        eff_base = base if base is not None else cls()
        if raw is None or raw == "" or raw == "{}":
            return eff_base
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise InvalidOperation("review_policy_json must be valid JSON", field="review_policy") from exc
        else:
            parsed = raw
        if not isinstance(parsed, dict):
            raise InvalidOperation("review_policy must be a JSON object", field="review_policy")

        kwargs: dict[str, Any] = {}

        if "enabled" in parsed and parsed["enabled"] is not None:
            if not isinstance(parsed["enabled"], bool):
                raise InvalidOperation("review_policy.enabled must be boolean", field="enabled")
            kwargs["enabled"] = parsed["enabled"]

        for str_key in ("default_model", "fallback_when_unknown", "same_family_marker"):
            if str_key in parsed and parsed[str_key] is not None:
                val = str(parsed[str_key]).strip()
                if not val or len(val) > 120:
                    raise InvalidOperation(f"review_policy.{str_key} must be 1..120 chars", field=str_key)
                kwargs[str_key] = val

        if "fallback_when_same_family" in parsed and parsed["fallback_when_same_family"] is not None:
            raw_fb = parsed["fallback_when_same_family"]
            if isinstance(raw_fb, (list, tuple)):
                if not raw_fb:
                    raise InvalidOperation(
                        "review_policy.fallback_when_same_family list must not be empty",
                        field="fallback_when_same_family",
                    )
                cleaned_fb: list[str] = []
                for item in raw_fb:
                    if not isinstance(item, str):
                        raise InvalidOperation(
                            "review_policy.fallback_when_same_family entries must be strings",
                            field="fallback_when_same_family",
                        )
                    val = item.strip()
                    if not val or len(val) > 120:
                        raise InvalidOperation(
                            "review_policy.fallback_when_same_family entries must be 1..120 chars",
                            field="fallback_when_same_family",
                        )
                    if val not in cleaned_fb:
                        cleaned_fb.append(val)
                kwargs["fallback_when_same_family"] = tuple(cleaned_fb)
            elif isinstance(raw_fb, str):
                val = raw_fb.strip()
                if not val or len(val) > 120:
                    raise InvalidOperation(
                        "review_policy.fallback_when_same_family must be 1..120 chars",
                        field="fallback_when_same_family",
                    )
                kwargs["fallback_when_same_family"] = val
            else:
                raise InvalidOperation(
                    "review_policy.fallback_when_same_family must be a string or list of strings",
                    field="fallback_when_same_family",
                )

        if "auto_review_kinds" in parsed and parsed["auto_review_kinds"] is not None:
            raw_kinds = parsed["auto_review_kinds"]
            if not isinstance(raw_kinds, (list, tuple, set, frozenset)):
                raise InvalidOperation("auto_review_kinds must be a list of deliverable kinds", field="auto_review_kinds")
            kinds = frozenset(str(k).strip().lower() for k in raw_kinds if str(k).strip())
            bad = kinds - VALID_DELIVERABLE_KINDS
            if bad:
                raise InvalidOperation(
                    f"unknown auto_review_kinds: {', '.join(sorted(bad))}", field="auto_review_kinds"
                )
            kwargs["auto_review_kinds"] = kinds

        if "max_rework_rounds" in parsed and parsed["max_rework_rounds"] is not None:
            mr = parsed["max_rework_rounds"]
            if isinstance(mr, bool) or not isinstance(mr, int) or not (0 <= mr <= 10):
                raise InvalidOperation("max_rework_rounds must be an integer between 0 and 10", field="max_rework_rounds")
            kwargs["max_rework_rounds"] = mr

        for bool_key in (
            "quiet_rework",
            "require_evidence_on_deep_pass",
            "rework_only_on_blocking",
            "batch_low_risk_passed",
        ):
            if bool_key in parsed and parsed[bool_key] is not None:
                if not isinstance(parsed[bool_key], bool):
                    raise InvalidOperation(f"{bool_key} must be boolean", field=bool_key)
                kwargs[bool_key] = parsed[bool_key]

        if "review_budget" in parsed and parsed["review_budget"] is not None:
            kwargs["review_budget"] = ReviewBudget.from_raw(parsed["review_budget"])

        if "project_device_priorities" in parsed and parsed["project_device_priorities"] is not None:
            raw_prio = parsed["project_device_priorities"]
            if not isinstance(raw_prio, dict):
                raise InvalidOperation("project_device_priorities must be an object", field="project_device_priorities")
            prio: dict[str, tuple[str, ...]] = {}
            for proj, devs in raw_prio.items():
                pkey = str(proj).strip()[:120]
                if not pkey:
                    continue
                if not isinstance(devs, (list, tuple)):
                    raise InvalidOperation(
                        f"project_device_priorities[{pkey!r}] must be a list of executor/device ids",
                        field="project_device_priorities",
                    )
                clean = tuple(dict.fromkeys(str(d).strip()[:120] for d in devs if str(d).strip()))
                if clean:
                    prio[pkey] = clean
            kwargs["project_device_priorities"] = prio

        return replace(eff_base, **kwargs)

    @classmethod
    def for_mode(cls, mode: str, raw: dict[str, Any] | str | None = None) -> "ReviewPolicy":
        norm = normalize_governance_mode(mode)
        base = cls(**_REVIEW_MODE_PRESETS[norm])
        return cls.from_raw(raw, base=base)


_REVIEW_MODE_PRESETS: dict[str, dict[str, Any]] = {
    "solo": {
        "rework_only_on_blocking": True,
        "batch_low_risk_passed": True,
        "require_evidence_on_deep_pass": True,
    },
    "team": {},
    "org": {},
}


@dataclass(frozen=True)
class LoopPolicy:
    """Workspace-configurable Always-On self-loop auto-continue & dual circuit breaker policy (ADR-0007)."""
    auto_continue_enabled: bool = False
    max_auto_continues: int = 3
    continue_cooldown_seconds: int = 30
    max_stuck_repeats: int = 2
    max_task_elapsed_seconds: int = 3600
    fallback_executor_on_stuck: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_continue_enabled": self.auto_continue_enabled,
            "max_auto_continues": self.max_auto_continues,
            "continue_cooldown_seconds": self.continue_cooldown_seconds,
            "max_stuck_repeats": self.max_stuck_repeats,
            "max_task_elapsed_seconds": self.max_task_elapsed_seconds,
            "fallback_executor_on_stuck": self.fallback_executor_on_stuck,
        }

    @classmethod
    def for_mode(cls, mode: str, raw: dict[str, Any] | str | None = None) -> "LoopPolicy":
        norm = normalize_governance_mode(mode)
        base = cls(**_LOOP_MODE_PRESETS[norm])
        if raw is None or raw == "" or raw == "{}":
            return base
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise InvalidOperation("loop_policy_json must be valid JSON", field="loop_policy") from exc
        else:
            parsed = raw
        if not isinstance(parsed, dict):
            raise InvalidOperation("loop_policy must be a JSON object", field="loop_policy")

        kwargs: dict[str, Any] = {}
        for bool_key in ("auto_continue_enabled", "fallback_executor_on_stuck"):
            if bool_key in parsed and parsed[bool_key] is not None:
                val = parsed[bool_key]
                if not isinstance(val, bool):
                    raise InvalidOperation(f"loop_policy.{bool_key} must be boolean", field=bool_key)
                kwargs[bool_key] = val

        int_limits = {
            "max_auto_continues": (0, 50),
            "continue_cooldown_seconds": (0, 3600),
            "max_stuck_repeats": (1, 20),
            "max_task_elapsed_seconds": (60, 86400),
        }
        for int_key, (lo, hi) in int_limits.items():
            if int_key in parsed and parsed[int_key] is not None:
                val = parsed[int_key]
                if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
                    raise InvalidOperation(
                        f"loop_policy.{int_key} must be an integer between {lo} and {hi}",
                        field=int_key,
                    )
                kwargs[int_key] = val

        return replace(base, **kwargs)


_LOOP_MODE_PRESETS: dict[str, dict[str, Any]] = {
    "solo": {
        "auto_continue_enabled": True,
        "max_auto_continues": 5,
        "continue_cooldown_seconds": 15,
        "max_stuck_repeats": 2,
        "max_task_elapsed_seconds": 5400,
        "fallback_executor_on_stuck": True,
    },
    "team": {
        "auto_continue_enabled": False,
        "max_auto_continues": 3,
        "continue_cooldown_seconds": 30,
        "max_stuck_repeats": 2,
        "max_task_elapsed_seconds": 3600,
        "fallback_executor_on_stuck": False,
    },
    "org": {
        "auto_continue_enabled": False,
        "max_auto_continues": 3,
        "continue_cooldown_seconds": 30,
        "max_stuck_repeats": 2,
        "max_task_elapsed_seconds": 3600,
        "fallback_executor_on_stuck": False,
    },
}


@dataclass(frozen=True)
class WorkspacePolicy:
    """Read-only resolved governance policy for one workspace."""
    workspace_id: str
    governance_mode: str
    allow_full_access_cli: bool
    default_strict_mcp: bool
    default_autonomy_level: str
    high_risk_approval_only: bool
    telegram_one_click_confirm: bool
    require_owner_final_acceptance: bool = True
    review_policy: ReviewPolicy = field(default_factory=ReviewPolicy)
    loop_policy: LoopPolicy = field(default_factory=LoopPolicy)

    def __post_init__(self) -> None:
        if self.governance_mode not in GOVERNANCE_MODES:
            raise InvalidOperation(
                f"governance_mode must be one of {', '.join(GOVERNANCE_MODES)}", field="governance_mode"
            )
        if not self.require_owner_final_acceptance:
            raise InvalidOperation(
                "require_owner_final_acceptance cannot be disabled (ADR-0006 invariant)",
                field="require_owner_final_acceptance",
            )
        if self.default_autonomy_level not in VALID_AUTONOMY_LEVELS:
            raise InvalidOperation(
                f"invalid default_autonomy_level: {self.default_autonomy_level!r}", field="default_autonomy_level"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "governance_mode": self.governance_mode,
            "allow_full_access_cli": self.allow_full_access_cli,
            "default_strict_mcp": self.default_strict_mcp,
            "default_autonomy_level": self.default_autonomy_level,
            "high_risk_approval_only": self.high_risk_approval_only,
            "telegram_one_click_confirm": self.telegram_one_click_confirm,
            "require_owner_final_acceptance": self.require_owner_final_acceptance,
            "review_policy": self.review_policy.to_dict(),
            "loop_policy": self.loop_policy.to_dict(),
        }


_MODE_PRESETS: dict[str, dict[str, Any]] = {
    "solo": {
        "allow_full_access_cli": True,
        "default_strict_mcp": False,
        "default_autonomy_level": "agent_bounded",
        "high_risk_approval_only": True,
        "telegram_one_click_confirm": True,
    },
    "team": {
        "allow_full_access_cli": True,
        "default_strict_mcp": True,
        "default_autonomy_level": "agent_bounded",
        "high_risk_approval_only": False,
        "telegram_one_click_confirm": True,
    },
    "org": {
        "allow_full_access_cli": False,
        "default_strict_mcp": True,
        "default_autonomy_level": "agent_supervised",
        "high_risk_approval_only": False,
        "telegram_one_click_confirm": False,
    },
}

_OVERRIDABLE_FIELDS = frozenset({
    "allow_full_access_cli",
    "default_strict_mcp",
    "default_autonomy_level",
    "high_risk_approval_only",
    "telegram_one_click_confirm",
})


def normalize_governance_mode(raw: str | None) -> str:
    mode = (raw or DEFAULT_GOVERNANCE_MODE).strip().lower()
    if mode not in GOVERNANCE_MODES:
        raise InvalidOperation(
            f"governance_mode must be one of {', '.join(GOVERNANCE_MODES)}", field="governance_mode"
        )
    return mode


def policy_for_mode(
    mode: str,
    *,
    workspace_id: str = "",
    review_policy: dict[str, Any] | str | ReviewPolicy | None = None,
    loop_policy: dict[str, Any] | str | LoopPolicy | None = None,
    overrides: dict[str, Any] | None = None,
) -> WorkspacePolicy:
    """Resolve a WorkspacePolicy from a mode preset (`solo`/`team`/`org`) plus optional field overrides."""
    norm = normalize_governance_mode(mode)
    params = dict(_MODE_PRESETS[norm])
    rp = review_policy if isinstance(review_policy, ReviewPolicy) else ReviewPolicy.for_mode(norm, review_policy)
    lp = loop_policy if isinstance(loop_policy, LoopPolicy) else LoopPolicy.for_mode(norm, loop_policy)

    # Allow single-field policy overrides inside `overrides` or top-level `policy_overrides` in review_policy_json
    extra: dict[str, Any] = {}
    if isinstance(review_policy, str) and review_policy.strip():
        try:
            raw_obj = json.loads(review_policy)
        except ValueError:
            raw_obj = {}
        if isinstance(raw_obj, dict) and isinstance(raw_obj.get("policy_overrides"), dict):
            extra.update(raw_obj["policy_overrides"])
    elif isinstance(review_policy, dict) and isinstance(review_policy.get("policy_overrides"), dict):
        extra.update(review_policy["policy_overrides"])
    if overrides:
        extra.update(overrides)

    if extra.get("require_owner_final_acceptance") is False:
        raise InvalidOperation(
            "require_owner_final_acceptance cannot be disabled (ADR-0006 invariant)",
            field="require_owner_final_acceptance",
        )
    for k, v in extra.items():
        if k in _OVERRIDABLE_FIELDS and v is not None:
            params[k] = v

    return WorkspacePolicy(
        workspace_id=workspace_id,
        governance_mode=norm,
        require_owner_final_acceptance=True,
        review_policy=rp,
        loop_policy=lp,
        **params,
    )


def load_workspace_policy(conn, workspace_id: str) -> WorkspacePolicy:
    """Load `WorkspacePolicy` using an open SQLite connection (tolerates pre-v20/v21 schemas safely)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(workspaces)").fetchall()}
    has_mode = "governance_mode" in cols
    has_rp = "review_policy_json" in cols
    has_lp = "loop_policy_json" in cols
    sel = ["id"]
    if has_mode:
        sel.append("governance_mode")
    if has_rp:
        sel.append("review_policy_json")
    if has_lp:
        sel.append("loop_policy_json")
    row = conn.execute(f"SELECT {', '.join(sel)} FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    if row is None:
        return policy_for_mode(DEFAULT_GOVERNANCE_MODE, workspace_id=workspace_id)
    mode = row["governance_mode"] if has_mode else DEFAULT_GOVERNANCE_MODE
    rp_raw = row["review_policy_json"] if has_rp else "{}"
    lp_raw = row["loop_policy_json"] if has_lp else "{}"
    return policy_for_mode(mode, workspace_id=workspace_id, review_policy=rp_raw, loop_policy=lp_raw)


def get_workspace_policy(database: str | Path, workspace_id: str) -> WorkspacePolicy:
    with read_snapshot(database) as conn:
        return load_workspace_policy(conn, workspace_id)


def set_workspace_policy(
    database: str | Path,
    workspace_id: str,
    *,
    governance_mode: str | None = None,
    review_policy: dict[str, Any] | str | None = None,
    loop_policy: dict[str, Any] | str | None = None,
    merge_review_policy: bool = True,
    merge_loop_policy: bool = True,
) -> WorkspacePolicy:
    """Validate and persist workspace governance mode, review_policy_json, and/or loop_policy_json."""
    with write_transaction(database) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workspaces)").fetchall()}
        has_lp = "loop_policy_json" in cols
        sel_cols = "governance_mode, review_policy_json" + (", loop_policy_json" if has_lp else "")
        row = conn.execute(
            f"SELECT {sel_cols} FROM workspaces WHERE id=?",
            (workspace_id,),
        ).fetchone()
        if row is None:
            raise NotFound("workspace not found")
        new_mode = normalize_governance_mode(governance_mode) if governance_mode is not None else row["governance_mode"]
        if review_policy is None:
            new_rp_json = row["review_policy_json"] or "{}"
        else:
            if isinstance(review_policy, str):
                try:
                    incoming = json.loads(review_policy)
                except ValueError as exc:
                    raise InvalidOperation("review_policy must be valid JSON", field="review_policy") from exc
            else:
                incoming = review_policy
            if not isinstance(incoming, dict):
                raise InvalidOperation("review_policy must be a JSON object", field="review_policy")
            if merge_review_policy:
                try:
                    existing = json.loads(row["review_policy_json"] or "{}")
                except ValueError:
                    existing = {}
                merged = dict(existing) if isinstance(existing, dict) else {}
                for k, v in incoming.items():
                    if k == "review_budget" and isinstance(v, dict) and isinstance(merged.get("review_budget"), dict):
                        merged["review_budget"] = {**merged["review_budget"], **v}
                    elif (
                        k == "project_device_priorities"
                        and isinstance(v, dict)
                        and isinstance(merged.get("project_device_priorities"), dict)
                    ):
                        merged["project_device_priorities"] = {**merged["project_device_priorities"], **v}
                    else:
                        merged[k] = v
                candidate = merged
            else:
                candidate = incoming
            policy_for_mode(new_mode, workspace_id=workspace_id, review_policy=candidate)
            new_rp_json = json.dumps(candidate, ensure_ascii=False, sort_keys=True)

        existing_lp_raw = (row["loop_policy_json"] or "{}") if has_lp else "{}"
        if loop_policy is None:
            new_lp_json = existing_lp_raw
        else:
            if isinstance(loop_policy, str):
                try:
                    incoming_lp = json.loads(loop_policy)
                except ValueError as exc:
                    raise InvalidOperation("loop_policy must be valid JSON", field="loop_policy") from exc
            else:
                incoming_lp = loop_policy
            if not isinstance(incoming_lp, dict):
                raise InvalidOperation("loop_policy must be a JSON object", field="loop_policy")
            if merge_loop_policy:
                try:
                    existing_lp = json.loads(existing_lp_raw)
                except ValueError:
                    existing_lp = {}
                candidate_lp = {**(existing_lp if isinstance(existing_lp, dict) else {}), **incoming_lp}
            else:
                candidate_lp = incoming_lp
            LoopPolicy.for_mode(new_mode, candidate_lp)
            new_lp_json = json.dumps(candidate_lp, ensure_ascii=False, sort_keys=True)

        resolved = policy_for_mode(
            new_mode, workspace_id=workspace_id, review_policy=new_rp_json, loop_policy=new_lp_json
        )
        if has_lp:
            conn.execute(
                "UPDATE workspaces SET governance_mode=?, review_policy_json=?, loop_policy_json=? WHERE id=?",
                (resolved.governance_mode, new_rp_json, new_lp_json, workspace_id),
            )
        else:
            conn.execute(
                "UPDATE workspaces SET governance_mode=?, review_policy_json=? WHERE id=?",
                (resolved.governance_mode, new_rp_json, workspace_id),
            )
        return resolved
