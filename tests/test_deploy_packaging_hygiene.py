"""Static packaging hygiene and public compose.stack.yaml structural checks."""

from __future__ import annotations

import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Generic structural patterns (no plaintext private IPs, hostnames, paths, or personal names).
FORBIDDEN_REGEX_PATTERNS = (
    ("nas_volume_path", re.compile(r"/vol\d+/\d{4}")),
    ("local_proxy_7890", re.compile(r"127\.0\.0\.1:7890")),
    ("rfc1918_lan_ip", re.compile(r"\b192\.168\.\d+\.\d+\b")),
    ("private_vps_ip", re.compile(r"\b192\.144\.\d+\.\d+\b")),
    ("nas_hostname_pattern", re.compile(r"\btrim-[0-9a-f]{4}\b", re.IGNORECASE)),
)

# SHA-256[:16] digests of forbidden lowercase ASCII tokens and CJK phrases (no plaintext secrets/PII committed).
FORBIDDEN_TOKEN_SHA256 = frozenset({
    "ae7c4ed2777dec8a",
    "4aa9006ed5075bd0",
    "24f8c85657a64e1b",
    "2064223849135214",
    "fbb16e8cdeeadd5e",
    "9d82a503d30580c1",
    "ac2b4162c1ef7269",
    "99b8b5c33e236f8c",
    "97c011e01f93d58c",
    "31145473622f1719",
    "57df6fb09d50145c",
    "2b8a6c782ea00a14",
    "f499a9e0d1f472f3",
    "9376a6b52adb1ce1",
})

# SHA-256[:16] digests checked on non-design-demo source/deploy/dev artifacts.
FORBIDDEN_PERSONAL_SHA256 = frozenset({
    "09583030dd1a6eda",
    "04b81d60d79a0181",
})
FORBIDDEN_QUOTED_PERSONAL_SHA256 = frozenset({
    "06b9a6eacd7a77b9",
})


def _sha16(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _extract_hygiene_tokens(line: str) -> set[str]:
    low = line.lower()
    tokens: set[str] = set()
    # Compound ASCII identifiers (e.g. hyphenated/underscored names) and sub-words
    for tok in re.findall(r"[a-z0-9][a-z0-9_-]{2,}", low):
        tokens.add(tok)
        for part in re.split(r"[-_]+", tok):
            if len(part) >= 3:
                tokens.add(part)
    # CJK contiguous spans and 2..7 char n-grams
    for span in re.findall(r"[\u4e00-\u9fff]{2,}", line):
        tokens.add(span)
        n = len(span)
        for width in range(2, min(8, n) + 1):
            for i in range(n - width + 1):
                tokens.add(span[i : i + width])
    return tokens


def _find_forbidden_matches(text: str, *, include_quoted_personal: bool = False) -> list[str]:
    hits: list[str] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        for label, rx in FORBIDDEN_REGEX_PATTERNS:
            if rx.search(line):
                hits.append(f"L{idx}: matched pattern {label}")
        tokens = _extract_hygiene_tokens(line)
        for tok in tokens:
            h = _sha16(tok)
            if h in FORBIDDEN_TOKEN_SHA256:
                hits.append(f"L{idx}: matched forbidden token digest {h}")
            elif include_quoted_personal and h in FORBIDDEN_PERSONAL_SHA256:
                hits.append(f"L{idx}: matched personal token digest {h}")
        if include_quoted_personal:
            for qtok in re.findall(r"""['"]([A-Za-z]{3,20})['"]""", line):
                h = _sha16(qtok.lower())
                if h in FORBIDDEN_QUOTED_PERSONAL_SHA256:
                    hits.append(f"L{idx}: matched personal token digest {h}")
    return hits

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
            rel = path.relative_to(ROOT).as_posix()
            for item in _find_forbidden_matches(text):
                hits.append(f"{rel}:{item}")
        self.assertEqual(hits, [], "Private deployment leftovers found:\n" + "\n".join(hits))

    def test_deprecated_mrmem_docker_relay_removed(self) -> None:
        self.assertFalse((ROOT / "deploy" / "mrmem_docker_relay.py").exists())

    def test_no_unscrubbed_personal_preview_artifacts(self) -> None:
        hits: list[str] = []
        for path in _iter_scan_files(("deploy", "src", "host", "docs", "db", "dev", "scripts")):
            text = path.read_text(encoding="utf-8", errors="replace")
            rel = path.relative_to(ROOT).as_posix()
            for item in _find_forbidden_matches(text, include_quoted_personal=True):
                hits.append(f"{rel}:{item}")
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
        self.assertEqual(_find_forbidden_matches(comp_df), [])

    def test_workbench_env_example_uses_neutral_defaults(self) -> None:
        text = (ROOT / "deploy" / "workbench.env.example").read_text(encoding="utf-8")
        self.assertIn("WORKBENCH_COMPANION_BOT_ID=companion", text)
        self.assertIn("WORKBENCH_NAV_LINKS_JSON=", text)
        self.assertIn("MR_HTTP_URL=", text)
        self.assertEqual(_find_forbidden_matches(text), [])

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
