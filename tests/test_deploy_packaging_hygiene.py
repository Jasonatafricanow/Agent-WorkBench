"""Static packaging hygiene and public compose.stack.yaml structural checks."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_PATTERNS = (
    "/srv/example",
    "xiyue-pi-runtime",
    "/opt/xiyue-runtime",
    "XIYUE_BOT_TOKEN",
    "127.0.0.1:7890",
    "192.0.2.10",
    "家里的面板",
)

FORBIDDEN_BRAND_PATTERNS = (
    "xiyue",
    "溪月",
    "成员B",
    "kayla",
)

FORBIDDEN_PERSONAL_DATA_PATTERNS = (
    "涨停板",
    "注册的两个小号",
    '"Jason"',
    "'Jason'",
)

TEXT_SUFFIXES = {
    "",
    ".py",
    ".mjs",
    ".js",
    ".ts",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".md",
    ".example",
    ".env",
    ".sh",
    ".ps1",
    ".sql",
    ".html",
    ".css",
    ".companion",
}


def _iter_scan_files(roots: tuple[str, ...] = ("deploy", "src", "host", "docs", "design-demos", "db", "dev", "scripts")) -> list[Path]:
    files: list[Path] = []
    for p in sorted(ROOT.glob("Dockerfile*")):
        if p.is_file():
            files.append(p)
    for rel in roots:
        base = ROOT / rel
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix == ".pyc":
                continue
            if p.suffix.lower() in TEXT_SUFFIXES or p.name.startswith("Dockerfile"):
                files.append(p)
    return files


class DeployPackagingHygieneTests(unittest.TestCase):
    def test_no_private_deployment_artifacts_in_source_deploy_or_dockerfiles(self) -> None:
        hits: list[str] = []
        for path in _iter_scan_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), start=1):
                low = line.lower()
                for needle in FORBIDDEN_PATTERNS:
                    if needle in line:
                        rel = path.relative_to(ROOT).as_posix()
                        hits.append(f"{rel}:{idx}: matched {needle!r}")
                for brand in FORBIDDEN_BRAND_PATTERNS:
                    if brand in low:
                        rel = path.relative_to(ROOT).as_posix()
                        hits.append(f"{rel}:{idx}: matched brand {brand!r}")
        self.assertEqual(hits, [], "Private deployment leftovers found:\n" + "\n".join(hits))

    def test_deprecated_mrmem_docker_relay_removed(self) -> None:
        self.assertFalse((ROOT / "deploy" / "mrmem_docker_relay.py").exists())

    def test_no_unscrubbed_personal_preview_artifacts(self) -> None:
        hits: list[str] = []
        for path in _iter_scan_files(("deploy", "src", "host", "docs", "db", "dev", "scripts")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), start=1):
                for needle in FORBIDDEN_PERSONAL_DATA_PATTERNS:
                    if needle in line:
                        rel = path.relative_to(ROOT).as_posix()
                        hits.append(f"{rel}:{idx}: matched personal data {needle!r}")
        self.assertEqual(hits, [], "Unscrubbed personal data found:\n" + "\n".join(hits))
        self.assertFalse((ROOT / "dev" / "preview_dashboard.py").exists())

    def test_root_and_deploy_dockerfiles_in_sync_and_hardened(self) -> None:
        root_df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        deploy_df = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
        self.assertEqual(root_df, deploy_df)
        self.assertIn("FROM python:3.12-slim", root_df)
        self.assertIn("USER workbench", root_df)
        self.assertIn("HEALTHCHECK", root_df)
        self.assertIn("ProxyHandler({})", root_df)
        self.assertIn("/healthz", root_df)
        self.assertIn('ENTRYPOINT ["workdesk"]', root_df)
        self.assertIn('CMD ["serve", "--host", "0.0.0.0", "--port", "8790"]', root_df)
        self.assertIn("EXPOSE 8790 8791", root_df)
        self.assertIn("python -m pip install --no-cache-dir . && python -m pip check", root_df)

        comp_df = (ROOT / "Dockerfile.companion").read_text(encoding="utf-8")
        self.assertIn("FROM node:22-bookworm-slim", comp_df)
        self.assertIn("USER node", comp_df)
        self.assertIn("host/mind-runtime-companion/daemon.mjs", comp_df)
        self.assertNotIn("xiyue-companion", comp_df)

    def test_workbench_env_example_uses_neutral_defaults(self) -> None:
        text = (ROOT / "deploy" / "workbench.env.example").read_text(encoding="utf-8")
        self.assertIn("WORKBENCH_COMPANION_BOT_ID=companion", text)
        self.assertIn("WORKBENCH_NAV_LINKS_JSON=", text)
        self.assertIn("MR_HTTP_URL=", text)
        self.assertNotIn("xiyue", text.lower())

    def test_compose_stack_yaml_structure_and_services(self) -> None:
        stack_path = ROOT / "deploy" / "compose.stack.yaml"
        raw = stack_path.read_text(encoding="utf-8")
        self.assertNotIn("\t", raw, "YAML must not contain tab indentation")
        self.assertTrue((ROOT / "deploy" / "stack.env.example").exists())

        expected_services = {
            "mr-mem",
            "mind-runtime",
            "workbench",
            "workbench-outbox",
            "wb-mr-companion",
            "facetide",
            "atlas",
            "nutrition-mcp",
            "statebar",
        }
        expected_volumes = {
            "mrmem-data",
            "mind-runtime-data",
            "workbench-data",
            "facetide-data",
            "atlas-data",
            "statebar-data",
            "nutrition-data",
        }

        try:
            import yaml  # type: ignore
        except ImportError:
            yaml = None

        if yaml is not None:
            parsed = yaml.safe_load(raw)
            self.assertIsInstance(parsed, dict)
            self.assertEqual(set(parsed["services"].keys()), expected_services)
            self.assertEqual(set(parsed["volumes"].keys()), expected_volumes)

            outbox = parsed["services"]["workbench-outbox"]
            self.assertEqual(outbox["command"], ["dispatch-outbox", "--interval-seconds", "15"])
            self.assertNotIn("volumes", outbox)
            for svc_name in ("workbench", "workbench-outbox"):
                env = parsed["services"][svc_name]["environment"]
                self.assertEqual(env.get("WORKBENCH_STATEBAR_URL"), "${WORKBENCH_STATEBAR_URL:-}")
                self.assertEqual(env.get("WORKBENCH_STATEBAR_TOKEN"), "${WORKBENCH_STATEBAR_TOKEN:-}")
            self.assertEqual(parsed["services"]["facetide"]["profiles"], ["insights"])
            self.assertEqual(parsed["services"]["atlas"]["profiles"], ["insights"])
            self.assertEqual(parsed["services"]["nutrition-mcp"]["profiles"], ["health"])
            self.assertEqual(parsed["services"]["statebar"]["profiles"], ["health"])
        else:
            # Stdlib fallback structural validation when PyYAML is not installed in minimal CI
            svc_section = raw.split("\nvolumes:\n", 1)[0]
            vol_section = raw.split("\nvolumes:\n", 1)[1]
            found_svcs = set(re.findall(r"^  ([a-z0-9-]+):$", svc_section, flags=re.M))
            found_vols = set(re.findall(r"^  ([a-z0-9-]+):$", vol_section, flags=re.M))
            self.assertEqual(found_svcs, expected_services)
            self.assertEqual(found_vols, expected_volumes)
            self.assertIn('command: ["dispatch-outbox", "--interval-seconds", "15"]', raw)
            self.assertIn('WORKBENCH_STATEBAR_URL: ${WORKBENCH_STATEBAR_URL:-}', raw)
            self.assertIn('WORKBENCH_STATEBAR_TOKEN: ${WORKBENCH_STATEBAR_TOKEN:-}', raw)
            self.assertIn('profiles: ["insights"]', raw)
            self.assertIn('profiles: ["health"]', raw)

        # All 6 external repo build contexts must use ../../<Repo> in both compose.stack.yaml and stack.env.example
        env_example = (ROOT / "deploy" / "stack.env.example").read_text(encoding="utf-8")
        expected_contexts = {
            "MRMEM_BUILD_CONTEXT": "../../MR-Mem",
            "MIND_RUNTIME_BUILD_CONTEXT": "../../Mind-Runtime",
            "FACETIDE_BUILD_CONTEXT": "../../facetide-mcp",
            "ATLAS_BUILD_CONTEXT": "../../Atlas",
            "NUTRITION_BUILD_CONTEXT": "../../Nutrition-Tracker-MCP",
            "STATEBAR_BUILD_CONTEXT": "../../Statebar-mcp",
        }
        for var_name, rel_path in expected_contexts.items():
            self.assertIn(f"${{{var_name}:-{rel_path}}}", raw)
            self.assertIn(f"{var_name}={rel_path}", env_example)


if __name__ == "__main__":
    unittest.main()
