"""Pure-stdlib git worktree lifecycle primitives for WorkBench host runners (ADR-0008 Phase B).

Binding granularity: 1 Task = 1 Branch (`wb/t-<task_id>`) = 1 Worktree.
All operations are idempotent and fail-closed on HEAD mismatch, dirty trees, or sensitive paths.
Never copies or links `.env` or secret files into worktrees.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
from pathlib import Path

from sources import find_repo_dir, sanitize_text

WORKTREE_DIR_NAME = ".wb-worktrees"
BRANCH_PREFIX = "wb/t-"
_GIT_TIMEOUT_S = 30
_PUSH_TIMEOUT_S = 60
_FORBIDDEN_LINK_NAMES = frozenset(
    {
        ".env",
        ".git",
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        "secrets",
        "credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)
_FORBIDDEN_LINK_SUFFIXES = frozenset(
    {".env", ".key", ".pem", ".p12", ".pfx", ".dpapi", ".jks", ".kdbx"}
)


class WorktreeError(RuntimeError):
    """Base error for physical git worktree operations."""


class WorktreeConflictError(WorktreeError):
    """Raised when an existing worktree diverges from expected HEAD or target path is polluted."""

    def __init__(
        self,
        message: str,
        *,
        worktree_path: str = "",
        branch_name: str = "",
        expected_head_sha: str = "",
        actual_head_sha: str = "",
    ):
        super().__init__(message)
        self.worktree_path = worktree_path
        self.branch_name = branch_name
        self.expected_head_sha = expected_head_sha
        self.actual_head_sha = actual_head_sha


def safe_task_slug(task_id: str) -> str:
    raw = str(task_id or "").strip()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")[:64]
    if not slug:
        raise ValueError("task_id is required to derive worktree slug")
    return slug


def branch_name_for_task(task_id: str) -> str:
    return f"{BRANCH_PREFIX}{safe_task_slug(task_id)}"


def _git_run(
    cwd: str | Path, args: list[str], *, timeout: int = _GIT_TIMEOUT_S
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _norm(path: str | Path) -> Path:
    return Path(os.path.normcase(str(Path(path).resolve())))


def _is_within(path: str | Path, base: str | Path) -> bool:
    try:
        return _norm(path).is_relative_to(_norm(base))
    except (OSError, ValueError):
        return False


def is_real_git_repo(repo_dir: str | Path | None) -> bool:
    """Return True only when `repo_dir` is a real git repo (and subprocess.run isn't mocked)."""
    if not repo_dir or getattr(subprocess.run, "__module__", "") != "subprocess":
        return False
    p = Path(repo_dir)
    if not p.is_dir() or not (p / ".git").exists():
        return False
    try:
        res = _git_run(p, ["rev-parse", "--git-dir"], timeout=5)
        return res.returncode == 0 and bool((res.stdout or "").strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_local_git_exclude(repo_dir: Path, entry: str) -> None:
    """Add an entry to `.git/info/exclude` (local-only, never committed) when needed."""
    try:
        res = _git_run(repo_dir, ["rev-parse", "--git-common-dir"], timeout=5)
        if res.returncode != 0 or not res.stdout.strip():
            return
        gdir = Path(res.stdout.strip())
        if not gdir.is_absolute():
            gdir = (repo_dir / gdir).resolve()
        exclude = gdir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = (
            exclude.read_text(encoding="utf-8", errors="ignore").splitlines()
            if exclude.is_file()
            else []
        )
        if entry not in existing:
            with open(exclude, "a", encoding="utf-8") as fh:
                if existing and existing[-1].strip():
                    fh.write("\n")
                fh.write(entry + "\n")
    except (OSError, subprocess.SubprocessError):
        pass


def default_worktree_path(
    repo_dir: str | Path,
    task_id: str,
    *,
    worktree_root: str | Path | None = None,
    roots: list[str] | tuple[str, ...] | None = None,
) -> Path:
    """Resolve worktree directory, preferring `<authorized_root>/.wb-worktrees/<repo>/t-<slug>`."""
    repo = Path(repo_dir).resolve()
    slug = safe_task_slug(task_id)
    if worktree_root:
        return Path(worktree_root).expanduser().resolve() / repo.name / f"t-{slug}"
    if roots:
        resolved_roots = [Path(r).expanduser().resolve() for r in roots if str(r or "").strip()]
        if any(_is_within(repo.parent, r) for r in resolved_roots):
            return repo.parent / WORKTREE_DIR_NAME / repo.name / f"t-{slug}"
        if any(_norm(repo) == _norm(r) for r in resolved_roots):
            _ensure_local_git_exclude(repo, f"{WORKTREE_DIR_NAME}/")
            return repo / WORKTREE_DIR_NAME / repo.name / f"t-{slug}"
    return repo.parent / WORKTREE_DIR_NAME / repo.name / f"t-{slug}"


def list_worktrees(repo_dir: str | Path) -> list[dict]:
    """Parse `git worktree list --porcelain` into structured records."""
    res = _git_run(repo_dir, ["worktree", "list", "--porcelain"])
    if res.returncode != 0:
        raise WorktreeError(f"git worktree list failed: {res.stderr.strip()}")
    items: list[dict] = []
    cur: dict | None = None
    for raw_line in (res.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            if cur is not None:
                items.append(cur)
                cur = None
            continue
        if line.startswith("worktree "):
            if cur is not None:
                items.append(cur)
            cur = {
                "path": Path(line[len("worktree ") :].strip()).resolve(),
                "head": "",
                "branch": "",
                "bare": False,
                "detached": False,
                "prunable": False,
            }
        elif cur is not None:
            if line.startswith("HEAD "):
                cur["head"] = line[5:].strip()
            elif line.startswith("branch "):
                ref = line[7:].strip()
                cur["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
            elif line == "bare":
                cur["bare"] = True
            elif line == "detached":
                cur["detached"] = True
            elif line.startswith("prunable"):
                cur["prunable"] = True
    if cur is not None:
        items.append(cur)
    return items


def _sha_matches(actual: str, expected: str) -> bool:
    a = (actual or "").strip().lower()
    e = (expected or "").strip().lower()
    if not e:
        return True
    if not a:
        return False
    return a.startswith(e) or e.startswith(a)


def _is_safe_link_rel(rel: str) -> bool:
    clean = str(rel or "").strip().replace("\\", "/")
    if not clean or clean.startswith("/") or ":" in clean:
        return False
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    for p in parts:
        low = p.lower()
        if low in _FORBIDDEN_LINK_NAMES or low.startswith(".env."):
            return False
        if any(suf in _FORBIDDEN_LINK_SUFFIXES for suf in Path(low).suffixes):
            return False
    return True


def _apply_safe_link_hooks(
    repo_dir: Path, wt_path: Path, link_hooks: list[str] | tuple[str, ...] | None
) -> list[str]:
    """Optional shared dependency links (e.g. `node_modules`). Strictly blocks `.env`/secrets."""
    linked: list[str] = []
    for raw in link_hooks or ():
        rel = str(raw or "").strip()
        if not _is_safe_link_rel(rel):
            continue
        src = (repo_dir / rel).resolve()
        dst = wt_path / rel
        if not src.exists() or not _is_within(src, repo_dir) or dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt" and src.is_dir():
                import _winapi

                _winapi.CreateJunction(str(src), str(dst))
                linked.append(rel)
            else:
                os.symlink(str(src), str(dst), target_is_directory=src.is_dir())
                linked.append(rel)
        except OSError:
            continue
    return linked


def _branch_exists(repo_dir: Path, ref_name: str) -> bool:
    res = _git_run(repo_dir, ["rev-parse", "--verify", "--quiet", ref_name], timeout=10)
    return res.returncode == 0 and bool((res.stdout or "").strip())


def _resolve_base(repo_dir: Path, base_ref: str = "") -> tuple[str, str]:
    ref = (base_ref or "").strip()
    if not ref:
        br = _git_run(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
        ref = (br.stdout or "").strip() if br.returncode == 0 else "HEAD"
        if not ref or ref == "HEAD":
            ref = "HEAD"
    rev = _git_run(repo_dir, ["rev-parse", ref], timeout=10)
    if rev.returncode != 0 or not rev.stdout.strip():
        raise WorktreeError(f"cannot resolve base_ref {ref!r}: {rev.stderr.strip()}")
    return ref, rev.stdout.strip()


def _has_remote(repo_dir: Path, remote_name: str = "origin") -> bool:
    res = _git_run(repo_dir, ["remote"], timeout=5)
    if res.returncode != 0:
        return False
    return remote_name in {ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()}


def ensure_worktree(
    repo_dir: str | Path,
    task_id: str,
    *,
    base_ref: str = "",
    expected_head_sha: str = "",
    remote_pushed_sha: str = "",
    worktree_root: str | Path | None = None,
    roots: list[str] | tuple[str, ...] | None = None,
    link_hooks: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Idempotently ensure `1 Task = 1 Branch (wb/t-<task_id>) = 1 Worktree`.

    Reconciles against `git worktree list --porcelain` first; fails closed with
    `WorktreeConflictError` if an existing worktree diverges from `expected_head_sha`
    or if the target directory is polluted by a non-worktree checkout.
    """
    repo = Path(repo_dir).resolve()
    if not is_real_git_repo(repo):
        raise WorktreeError(f"not a git repository: {repo}")
    branch = branch_name_for_task(task_id)
    target_path = default_worktree_path(repo, task_id, worktree_root=worktree_root, roots=roots)
    eff_base_ref, base_sha = _resolve_base(repo, base_ref)

    registered = list_worktrees(repo)
    by_branch = next((w for w in registered if w["branch"] == branch and not w["bare"]), None)
    by_path = next((w for w in registered if _norm(w["path"]) == _norm(target_path)), None)

    existing = by_branch or by_path
    if existing is not None:
        wt_path = existing["path"]
        if not wt_path.is_dir():
            _git_run(repo, ["worktree", "prune"], timeout=15)
            existing = None
        else:
            if existing["branch"] != branch:
                raise WorktreeConflictError(
                    f"worktree path {wt_path} is checked out on branch {existing['branch']!r}, "
                    f"expected {branch!r}",
                    worktree_path=str(wt_path),
                    branch_name=branch,
                    expected_head_sha=expected_head_sha,
                    actual_head_sha=existing["head"],
                )
            hd = _git_run(wt_path, ["rev-parse", "HEAD"], timeout=10)
            actual_head = (hd.stdout or "").strip() if hd.returncode == 0 else existing["head"]
            if expected_head_sha and not _sha_matches(actual_head, expected_head_sha):
                raise WorktreeConflictError(
                    f"worktree HEAD mismatch on {branch}: expected {expected_head_sha[:12]}, "
                    f"found {actual_head[:12]}",
                    worktree_path=str(wt_path),
                    branch_name=branch,
                    expected_head_sha=expected_head_sha,
                    actual_head_sha=actual_head,
                )
            linked = _apply_safe_link_hooks(repo, wt_path, link_hooks)
            return {
                "repo_key": repo.name,
                "repo_dir": str(repo),
                "branch_name": branch,
                "worktree_path": str(wt_path),
                "base_ref": eff_base_ref,
                "base_sha": base_sha,
                "head_sha": actual_head,
                "created": False,
                "reused": True,
                "linked": linked,
                "state": "active",
            }

    if target_path.exists():
        raise WorktreeConflictError(
            f"target worktree directory already exists but is not registered in git: {target_path}",
            worktree_path=str(target_path),
            branch_name=branch,
            expected_head_sha=expected_head_sha,
        )

    target_path.parent.mkdir(parents=True, exist_ok=True)

    # Cross-device handoff: if remote branch exists & remote_pushed_sha is known, fetch it first.
    remote_ref = f"refs/remotes/origin/{branch}"
    if remote_pushed_sha and _has_remote(repo, "origin"):
        _git_run(repo, ["fetch", "origin", branch], timeout=_PUSH_TIMEOUT_S)

    local_ref = f"refs/heads/{branch}"
    if _branch_exists(repo, local_ref):
        add_res = _git_run(repo, ["worktree", "add", str(target_path), branch])
    elif remote_pushed_sha and _branch_exists(repo, remote_ref):
        add_res = _git_run(
            repo, ["worktree", "add", "-b", branch, str(target_path), f"origin/{branch}"]
        )
    else:
        add_res = _git_run(repo, ["worktree", "add", "-b", branch, str(target_path), base_sha])

    if add_res.returncode != 0:
        raise WorktreeError(f"git worktree add failed for {branch}: {add_res.stderr.strip()}")

    hd = _git_run(target_path, ["rev-parse", "HEAD"], timeout=10)
    actual_head = (hd.stdout or "").strip() if hd.returncode == 0 else base_sha
    if expected_head_sha and not _sha_matches(actual_head, expected_head_sha):
        raise WorktreeConflictError(
            f"attached worktree HEAD mismatch on {branch}: expected {expected_head_sha[:12]}, "
            f"found {actual_head[:12]}",
            worktree_path=str(target_path),
            branch_name=branch,
            expected_head_sha=expected_head_sha,
            actual_head_sha=actual_head,
        )

    linked = _apply_safe_link_hooks(repo, target_path, link_hooks)
    return {
        "repo_key": repo.name,
        "repo_dir": str(repo),
        "branch_name": branch,
        "worktree_path": str(target_path),
        "base_ref": eff_base_ref,
        "base_sha": base_sha,
        "head_sha": actual_head,
        "created": True,
        "reused": False,
        "linked": linked,
        "state": "active",
    }


def _collect_worktree_diff(wt: Path, base_sha: str) -> tuple[int, int, int, int, list[str], str]:
    files_changed = insertions = deletions = commits_ahead = 0
    changed_files: list[str] = []
    stat_text = ""
    valid_base = bool(base_sha and _branch_exists(wt, base_sha))
    diff_range = f"{base_sha}..HEAD" if valid_base else None
    if diff_range:
        cnt = _git_run(wt, ["rev-list", "--count", diff_range], timeout=10)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            commits_ahead = int(cnt.stdout.strip())
        ns_args = ["diff", "--numstat", diff_range]
        ds = _git_run(wt, ["diff", "--stat", diff_range], timeout=15)
        if ds.returncode == 0:
            stat_text = (ds.stdout or "").strip()[:1500]
    else:
        ns_args = ["diff", "--numstat"]
    ns = _git_run(wt, ns_args, timeout=15)
    if ns.returncode == 0:
        for ln in (ns.stdout or "").splitlines():
            parts = ln.split("\t", 2)
            if len(parts) == 3:
                files_changed += 1
                if parts[0].isdigit():
                    insertions += int(parts[0])
                if parts[1].isdigit():
                    deletions += int(parts[1])
                if len(changed_files) < 40:
                    changed_files.append(sanitize_text(parts[2].strip(), 180))
    return files_changed, insertions, deletions, commits_ahead, changed_files, stat_text


def snapshot_evidence(
    worktree_path: str | Path,
    *,
    base_sha: str = "",
    repo_key: str = "",
    test_exit_code: int | None = None,
    push_remote: bool = False,
    remote_name: str = "origin",
) -> dict:
    """Mechanically collect git status, diff stat, HEAD sha, and optional remote branch push."""
    wt = Path(worktree_path).resolve()
    if not is_real_git_repo(wt):
        raise WorktreeError(f"not a valid git worktree: {wt}")

    br = _git_run(wt, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
    branch_name = (br.stdout or "").strip() if br.returncode == 0 else ""
    hd = _git_run(wt, ["rev-parse", "HEAD"], timeout=10)
    head_sha = (hd.stdout or "").strip() if hd.returncode == 0 else ""

    st = _git_run(wt, ["status", "--porcelain"], timeout=10)
    dirty_lines = [ln for ln in (st.stdout or "").splitlines() if ln.strip()]
    dirty_files = [
        sanitize_text(ln[3:].strip() if len(ln) > 3 else ln.strip(), 180) for ln in dirty_lines[:30]
    ]
    dirty_count = len(dirty_lines)
    clean = dirty_count == 0

    files_changed, insertions, deletions, commits_ahead, changed_files, stat_text = (
        _collect_worktree_diff(wt, base_sha)
    )

    diff_summary = (
        f"+{insertions}/-{deletions} · {files_changed} files"
        if (files_changed or insertions or deletions)
        else ""
    )
    diff_stat = {
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
        "commits_ahead": commits_ahead,
        **({"files": changed_files} if changed_files else {}),
        **({"dirty_files": dirty_files} if dirty_files else {}),
        **({"stat_text": stat_text} if stat_text else {}),
        **({"test_exit_code": int(test_exit_code)} if test_exit_code is not None else {}),
    }

    remote_pushed_sha = ""
    push_error = ""
    if (
        push_remote
        and clean
        and branch_name.startswith(BRANCH_PREFIX)
        and _has_remote(wt, remote_name)
    ):
        pr = _git_run(wt, ["push", "-u", remote_name, branch_name], timeout=_PUSH_TIMEOUT_S)
        if pr.returncode == 0:
            remote_pushed_sha = head_sha
        else:
            push_error = sanitize_text(pr.stderr.strip() or pr.stdout.strip(), 240)

    eff_repo_key = repo_key or (
        wt.parent.name if wt.parent.parent.name == WORKTREE_DIR_NAME else wt.name
    )
    out = {
        "repo_key": eff_repo_key,
        "branch_name": branch_name,
        "worktree_path": str(wt),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "remote_pushed_sha": remote_pushed_sha,
        "dirty_count": dirty_count,
        "dirty_files": dirty_files,
        "clean": clean,
        "commits_ahead": commits_ahead,
        "diff_summary": diff_summary,
        "diff_stat": diff_stat,
    }
    if test_exit_code is not None:
        out["test_exit_code"] = int(test_exit_code)
    if push_error:
        out["push_error"] = push_error
    return out


def check_clean_for_handin(worktree_path: str | Path, *, base_sha: str = "") -> tuple[bool, dict]:
    """Anti-fake-done gate: verify the task worktree has zero uncommitted changes before hand-in."""
    snap = snapshot_evidence(worktree_path, base_sha=base_sha, push_remote=False)
    return bool(snap["clean"]), snap


def _apply_merge_mode(repo: Path, branch: str, mode: str, commit_message: str) -> dict | None:
    if mode == "merge_ff":
        m = _git_run(repo, ["merge", "--ff-only", branch], timeout=30)
        if m.returncode != 0:
            err = sanitize_text(
                m.stderr.strip() or m.stdout.strip() or "fast-forward merge failed", 300
            )
            return {"ok": False, "state": "conflict", "error": err}
        return None
    m = _git_run(repo, ["merge", "--squash", branch], timeout=30)
    if m.returncode != 0:
        _git_run(repo, ["reset", "--merge"], timeout=15)
        err = sanitize_text(m.stderr.strip() or m.stdout.strip() or "squash merge conflict", 300)
        return {"ok": False, "state": "conflict", "error": err}
    staged = _git_run(repo, ["diff", "--cached", "--quiet"], timeout=10)
    if staged.returncode != 0:
        msg = (commit_message or f"Merge {branch} (squash)").strip()
        cm = _git_run(repo, ["commit", "-m", msg], timeout=30)
        if cm.returncode != 0:
            _git_run(repo, ["reset", "--merge"], timeout=15)
            err = sanitize_text(
                cm.stderr.strip() or cm.stdout.strip() or "squash commit failed", 300
            )
            return {"ok": False, "state": "conflict", "error": err}
    return None


def merge_worktree(
    repo_dir: str | Path,
    branch_name: str,
    *,
    target_branch: str = "",
    mode: str = "merge_ff",
    worktree_path: str | Path = "",
    commit_message: str = "",
    push_remote: bool = False,
) -> dict:
    """Owner-authorized merge of `wb/t-<task_id>` into the repository's main/target branch."""
    repo = Path(repo_dir).resolve()
    branch = str(branch_name or "").strip()
    if not branch.startswith(BRANCH_PREFIX):
        return {
            "ok": False,
            "state": "conflict",
            "error": f"refusing to merge non-task branch {branch!r}",
        }
    if mode not in ("merge_ff", "merge_squash"):
        return {"ok": False, "state": "conflict", "error": f"unsupported merge mode {mode!r}"}
    if not is_real_git_repo(repo):
        return {"ok": False, "state": "conflict", "error": f"repository not found: {repo}"}
    if not _branch_exists(repo, f"refs/heads/{branch}"):
        return {"ok": False, "state": "conflict", "error": f"branch not found: {branch}"}

    # Fail closed if worktree has uncommitted edits
    if worktree_path and Path(worktree_path).is_dir():
        wt_st = _git_run(worktree_path, ["status", "--porcelain"], timeout=10)
        if wt_st.returncode == 0 and (wt_st.stdout or "").strip():
            return {
                "ok": False,
                "state": "conflict",
                "error": "worktree has uncommitted changes; commit or discard first",
            }

    # Fail closed if main checkout has uncommitted edits
    main_st = _git_run(repo, ["status", "--porcelain"], timeout=10)
    if main_st.returncode != 0 or (main_st.stdout or "").strip():
        return {
            "ok": False,
            "state": "conflict",
            "error": "main repository working tree is dirty; refusing to merge",
        }

    cur_br_res = _git_run(repo, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
    cur_br = (cur_br_res.stdout or "").strip() if cur_br_res.returncode == 0 else ""
    eff_target = (target_branch or cur_br or "main").strip()
    if not cur_br or cur_br == "HEAD" or eff_target == "HEAD":
        return {
            "ok": False,
            "state": "conflict",
            "error": (
                "main repository checkout is on detached HEAD; "
                "refusing to merge onto an unnamed commit"
            ),
        }
    if cur_br != eff_target:
        return {
            "ok": False,
            "state": "conflict",
            "error": (
                f"main repository checkout is on {cur_br!r} (expected {eff_target!r}); "
                "refusing to switch developer working branch automatically"
            ),
        }

    merge_err = _apply_merge_mode(repo, branch, mode, commit_message)
    if merge_err is not None:
        return merge_err

    hd = _git_run(repo, ["rev-parse", "HEAD"], timeout=10)
    merged_sha = (hd.stdout or "").strip() if hd.returncode == 0 else ""
    if push_remote and _has_remote(repo, "origin"):
        pr = _git_run(repo, ["push", "origin", eff_target], timeout=_PUSH_TIMEOUT_S)
        if pr.returncode != 0:
            err = sanitize_text(pr.stderr.strip() or pr.stdout.strip() or "git push failed", 240)
            return {
                "ok": False,
                "state": "conflict",
                "target_branch": eff_target,
                "head_sha": merged_sha,
                "error": (
                    f"merged locally at {merged_sha[:12]} but "
                    f"push origin/{eff_target} failed: {err}"
                ),
            }
    return {
        "ok": True,
        "state": "merged",
        "target_branch": eff_target,
        "merged_sha": merged_sha,
        "head_sha": merged_sha,
    }


def prune_worktree(
    repo_dir: str | Path,
    worktree_path: str | Path,
    branch_name: str = "",
    *,
    force: bool = False,
    delete_branch: bool = True,
    force_branch_delete: bool = False,
) -> dict:
    """Safely remove a task worktree and optionally delete its `wb/t-*` branch.

    Refuses to remove dirty worktrees unless `force=True` (explicit owner discard).
    Never removes the primary repository checkout or non-`wb/t-*` branches.
    """
    repo = Path(repo_dir).resolve()
    if not is_real_git_repo(repo):
        return {"ok": False, "state": "conflict", "error": f"repository not found: {repo}"}
    wt = Path(worktree_path).resolve() if worktree_path else None
    if wt is not None and _norm(wt) == _norm(repo):
        return {
            "ok": False,
            "state": "conflict",
            "error": "refusing to prune primary repository checkout",
        }

    if wt is not None and wt.is_dir():
        if not force:
            st = _git_run(wt, ["status", "--porcelain"], timeout=10)
            if st.returncode == 0 and (st.stdout or "").strip():
                return {
                    "ok": False,
                    "state": "conflict",
                    "error": "worktree has uncommitted changes; refusing non-forced prune",
                }
        rm_args = ["worktree", "remove"]
        if force:
            rm_args.append("--force")
        rm_args.append(str(wt))
        rm = _git_run(repo, rm_args, timeout=30)
        if rm.returncode != 0:
            return {
                "ok": False,
                "state": "conflict",
                "error": sanitize_text(
                    rm.stderr.strip() or rm.stdout.strip() or "git worktree remove failed", 300
                ),
            }

    _git_run(repo, ["worktree", "prune"], timeout=15)

    branch_deleted = False
    clean_br = str(branch_name or "").strip()
    if (
        delete_branch
        and clean_br.startswith(BRANCH_PREFIX)
        and _branch_exists(repo, f"refs/heads/{clean_br}")
    ):
        flag = "-D" if (force or force_branch_delete) else "-d"
        bd = _git_run(repo, ["branch", flag, clean_br], timeout=15)
        branch_deleted = bd.returncode == 0

    return {
        "ok": True,
        "state": "pruned",
        "branch_deleted": branch_deleted,
    }


def execute_worktree_ops(config: dict, agent: str, *, call=None, host_id: str = "") -> list[dict]:
    """Pull owner worktree intents (`merge_requested`, `prune_requested`) and run them locally."""
    from bridge import TransportError, http_call

    rpc = call or http_call
    eff_host = (host_id or config.get("label") or socket.gethostname()).strip()
    try:
        resp = rpc(config, agent, "worktree_ops", {"host_id": eff_host})
    except TransportError:
        return []
    ops = resp.get("ops") if isinstance(resp, dict) else []
    if not ops:
        return []

    roots = [Path(r) for r in (config.get("roots") or []) if str(r or "").strip()]
    results: list[dict] = []
    for op in ops:
        task_id = str(op.get("task_id") or "")
        repo_key = str(op.get("repo_key") or "")
        branch_name = str(op.get("branch_name") or "")
        wt_path = str(op.get("worktree_path") or "")
        req_action = str(op.get("requested_action") or "").strip().lower()
        state = str(op.get("state") or "").strip().lower()
        repo_dir = find_repo_dir(repo_key, roots)
        if not repo_dir:
            res = {"ok": False, "state": "conflict", "error": f"local repo not found: {repo_key}"}
        elif state == "merge_requested":
            mode = req_action if req_action in ("merge_ff", "merge_squash") else "merge_ff"
            push_merged = bool((config.get("wake_runner") or {}).get("worktree_push_merged", False))
            res = merge_worktree(
                repo_dir,
                branch_name,
                target_branch=str(op.get("base_ref") or ""),
                mode=mode,
                worktree_path=wt_path,
                commit_message=(
                    f"Merge {branch_name}: "
                    f"{sanitize_text(str(op.get('task_title') or task_id), 80)}"
                ),
                push_remote=push_merged,
            )
        elif state == "prune_requested":
            is_discard = req_action == "discard"
            res = prune_worktree(
                repo_dir,
                wt_path,
                branch_name,
                force=is_discard,
                delete_branch=True,
                force_branch_delete=True,
            )
        else:
            continue

        sync_payload = {
            "task_id": task_id,
            "host_id": eff_host,
            "repo_key": repo_key,
            "branch_name": branch_name,
            "worktree_path": wt_path,
            "head_sha": res.get("head_sha") or str(op.get("head_sha") or ""),
            "state": res["state"],
            "last_error": res.get("error") or "",
            "clear_request": True,
        }
        try:
            rpc(config, agent, "worktree_sync", sync_payload)
        except TransportError:
            pass
        results.append({"task_id": task_id, "action": req_action or state, **res})
    return results
