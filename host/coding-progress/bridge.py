"""Incremental collector, local outbox and scoped WorkBench delivery."""
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from sources import AGENTS, candidates, digest, discover_repos, find_repo_dir, git_info, parse, render
from device_store import client_name, credential, state_dir


def settings():
    return json.loads((state_dir() / "settings.json").read_text(encoding="utf-8-sig"))


def principals(config):
    return config.get("principals", {agent: agent for agent in config.get("assignments", AGENTS)})


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=90)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE IF NOT EXISTS metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cursors(path TEXT PRIMARY KEY, pos INTEGER, signature TEXT, context TEXT);
        CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS links(agent TEXT, session TEXT, assignment TEXT NOT NULL, PRIMARY KEY(agent,session));
        CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, agent TEXT NOT NULL, session TEXT, assignment TEXT,
            body TEXT NOT NULL, sent TEXT, error TEXT, final INTEGER NOT NULL DEFAULT 0,
            next_action TEXT, keep_ready INTEGER NOT NULL DEFAULT 0);
        """)
        cols = {r[1] for r in db.execute("PRAGMA table_info(outbox)").fetchall()}
        if "next_action" not in cols:
            db.execute("ALTER TABLE outbox ADD COLUMN next_action TEXT")
        if "keep_ready" not in cols:
            db.execute("ALTER TABLE outbox ADD COLUMN keep_ready INTEGER NOT NULL DEFAULT 0")
        with db:
            yield db


def checkpoint(stream, offset):
    stream.seek(max(0, offset - 96))
    return hashlib.sha256(stream.read(min(offset, 96))).hexdigest()


def scan(db, home, roots, now=None, defaults=None):
    now = now or time.time()
    db.execute("BEGIN IMMEDIATE")
    last = db.execute("SELECT value FROM metadata WHERE name='scan'").fetchone()
    cutoff = float(last[0]) - 120 if last else now - 72 * 3600
    floor = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="milliseconds")
    buckets = defaultdict(list)
    bucket_meta = {}
    latest = {}
    errors = 0
    for agent, session, file in candidates(home, cutoff, enabled=defaults):
        saved = db.execute("SELECT * FROM cursors WHERE path=?", (str(file),)).fetchone()
        context = {}
        pos = 0
        try:
            with file.open("rb") as stream:
                appending = saved and file.stat().st_size >= saved["pos"] and checkpoint(stream, saved["pos"]) == saved["signature"]
                if appending:
                    pos, context = saved["pos"], json.loads(saved["context"])
                stream.seek(pos)
                for raw in stream:
                    if not raw.endswith(b"\n"):
                        break
                    pos += len(raw)
                    try:
                        row = json.loads(raw)
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(row, dict):
                        continue
                    for stamp, source, project, action, detail in parse(agent, row, context, roots):
                        if stamp < floor and (not appending or not last):
                            continue
                        uid = digest(agent, session, source, project, action, detail)
                        fresh = db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (uid,)).rowcount
                        if not fresh:
                            continue
                        key = (agent, session, project)
                        event = (stamp, action, detail, uid)
                        meta_snap = {k: context[k] for k in ("topic", "focus", "last_summary") if context.get(k)}
                        if last:
                            buckets[key].append(event)
                            bucket_meta[key] = meta_snap
                        elif agent not in latest or stamp > latest[agent][1][0]:
                            latest[agent] = (key, event)
                            bucket_meta[key] = meta_snap
                sig = checkpoint(stream, pos)
        except (PermissionError, FileNotFoundError, OSError):
            errors += 1
            continue
        db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?,?)", (str(file), pos, sig, json.dumps(context)))
    for key, event in latest.values():
        buckets[key].append(event)
    for (agent, session, project), events in buckets.items():
        link = db.execute("SELECT assignment FROM links WHERE agent=? AND session=?", (agent, session)).fetchone()
        events.sort()
        meta = dict(bucket_meta.get((agent, session, project), {}))
        meta.update(git_info(find_repo_dir(project, roots)))
        db.execute("INSERT OR IGNORE INTO outbox(id,agent,session,assignment,body) VALUES(?,?,?,?,?)",
                   (digest("batch", *sorted(e[3] for e in events)), agent, session, link[0] if link else (defaults or {}).get(agent),
                    render(session, project, [e[:3] for e in events], meta=meta)))
    if not errors:
        db.execute("INSERT OR REPLACE INTO metadata VALUES('scan',?)", (str(now),))
    db.commit()
    return {"batches": len(buckets), "unreadable": errors}


class TransportError(Exception):
    def __init__(self, status, detail=""):
        self.status = status
        self.detail = str(detail or "").strip()
        msg = f"WorkBench transport {status}" + (f": {self.detail}" if self.detail else "")
        super().__init__(msg)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


ALLOWED_ACTIONS = (
    "inbox", "claim", "report", "roster", "handoff", "delegate", "checkpoint",
    "heartbeat", "ask_human", "request_approval", "submit_deliverable", "submit_review",
    "submit_triage", "memory_search", "memory_write", "task_query", "apply_approved_ops",
    "resume_task", "promote_session_task", "find_active_tasks", "merge_tasks",
    "interactive_close", "pipeline_trace", "pipeline_explain",
    "full_triage_packet", "submit_full_triage", "list_agent_files",
    "worktree_sync", "worktree_ops",
)

REMOTE_EXECUTOR = f"""import http.client,json,sys
request=json.load(sys.stdin)
action=request["action"]
if action not in ({",".join(json.dumps(a) for a in ALLOWED_ACTIONS)}):
    sys.exit(2)
client=http.client.HTTPConnection("127.0.0.1",8790,timeout=12)
client.request("POST","/v1/executor/"+action,body=json.dumps(request["data"]).encode(),
               headers={{"Authorization":"Bearer "+request["token"],"Content-Type":"application/json"}})
response=client.getresponse()
print(json.dumps([response.status,json.load(response)]))
client.close()
"""


REMOTE_FILE_UPLOAD = """import http.client,json,sys,urllib.parse
meta=json.loads(sys.stdin.buffer.readline().decode("utf-8"))
raw=sys.stdin.buffer.read()
route=meta.get("route") or "/v1/executor/send_owner_file"
if route not in ("/v1/executor/send_owner_file", "/v1/executor/send_agent_file"):
    sys.exit(2)
hdrs={
 "Authorization":"Bearer "+meta["token"],
 "Content-Type":"application/octet-stream",
 "Content-Length":str(len(raw)),
 "X-File-Name":urllib.parse.quote(meta["filename"]),
 "X-Task-Id":meta.get("task_id",""),
}
if route == "/v1/executor/send_owner_file":
    hdrs["X-Caption"]=urllib.parse.quote(meta.get("caption",""))
    hdrs["X-File-Kind"]=meta.get("kind","document")
    hdrs["X-Idempotency-Key"]=meta.get("idempotency_key","")
else:
    hdrs["X-To-Executor"]=meta.get("to_executor_id","")
    hdrs["X-Note"]=urllib.parse.quote(meta.get("note",""))
client=http.client.HTTPConnection("127.0.0.1",8790,timeout=120)
client.request("POST",route,body=raw,headers=hdrs)
response=client.getresponse()
print(json.dumps([response.status,json.loads(response.read().decode("utf-8") or "{}")]))
client.close()
"""

REMOTE_FILE_DOWNLOAD = """import http.client,json,sys,urllib.parse
meta=json.load(sys.stdin)
client=http.client.HTTPConnection("127.0.0.1",8790,timeout=120)
client.request("POST","/v1/executor/download_agent_file",body=json.dumps({"file_id":meta["file_id"]}).encode(),
               headers={"Authorization":"Bearer "+meta["token"],"Content-Type":"application/json"})
resp=client.getresponse()
body=resp.read()
hdr={
 "status":resp.status,
 "filename":urllib.parse.unquote(resp.getheader("X-File-Name") or ""),
 "sha256":resp.getheader("X-File-Sha256") or "",
 "from_executor_id":resp.getheader("X-From-Executor") or "",
 "executor_id":resp.getheader("X-Executor-Id") or "",
 "error":(body.decode("utf-8","replace")[:300] if resp.status!=200 else ""),
}
sys.stdout.buffer.write((json.dumps(hdr,ensure_ascii=False)+"\\n").encode("utf-8"))
if resp.status==200:
    sys.stdout.buffer.write(body)
client.close()
"""


MAX_UPLOAD_BYTES = 50 * 1024 * 1024

_SENSITIVE_FILE_SUFFIXES = frozenset({
    ".dpapi", ".key", ".pem", ".p12", ".pfx", ".jks", ".kdbx", ".env",
})
_SENSITIVE_UPLOAD_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube"})
_SENSITIVE_DOWNLOAD_DIR_NAMES = frozenset({".ssh", ".gnupg", ".git", "startup", "start menu"})
_SENSITIVE_FILE_NAMES = frozenset({
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "authorized_keys", "known_hosts", ".env", ".netrc", ".npmrc", ".pypirc",
})
_SENSITIVE_FILE_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".env.")


def _norm_path(path):
    return Path(os.path.normcase(str(Path(path).resolve())))


def _is_within(path, base):
    try:
        return _norm_path(path).is_relative_to(_norm_path(base))
    except (OSError, ValueError):
        return False


def _authorized_roots(config):
    raw_roots = config.get("roots") if isinstance(config, dict) else config
    if not raw_roots:
        return []
    out = []
    for item in raw_roots:
        s = str(item or "").strip()
        if not s:
            continue
        try:
            out.append(Path(s).expanduser().resolve())
        except (OSError, ValueError):
            continue
    return out


def _is_sensitive_upload_path(path_obj):
    parts_low = [part.lower() for part in path_obj.parts]
    if any(part in _SENSITIVE_UPLOAD_DIR_NAMES for part in parts_low):
        return True
    name = path_obj.name.lower()
    if name in _SENSITIVE_FILE_NAMES or name.startswith(_SENSITIVE_FILE_PREFIXES):
        return True
    if any(suf.lower() in _SENSITIVE_FILE_SUFFIXES for suf in path_obj.suffixes):
        return True
    return False


def _is_sensitive_download_dir(path_obj):
    parts_low = [part.lower() for part in path_obj.parts]
    return any(part in _SENSITIVE_DOWNLOAD_DIR_NAMES for part in parts_low)


def validate_upload_path(file_path, config=None):
    """Resolve symlinks and enforce that upload file_path stays strictly inside authorized roots."""
    raw_str = str(file_path or "").strip()
    if not raw_str or "\x00" in raw_str:
        raise ValueError("invalid file_path")
    raw_p = Path(raw_str).expanduser()
    resolved_p = raw_p.resolve()
    if _is_within(resolved_p, state_dir()):
        raise ValueError("refusing to upload file from WorkBench state_dir")
    if _is_sensitive_upload_path(raw_p) or _is_sensitive_upload_path(resolved_p):
        raise ValueError("refusing to upload sensitive credential or secret file")
    roots = _authorized_roots(config)
    if not roots:
        raise ValueError("no authorized roots configured for file upload")
    resolved_norm = _norm_path(resolved_p)
    if not any(_is_within(resolved_p, r) and resolved_norm != _norm_path(r) for r in roots):
        raise ValueError("file_path must reside strictly inside authorized roots")
    if not resolved_p.is_file():
        raise ValueError(f"file not found: {file_path}")
    return resolved_p


def validate_download_dir(dest_dir, config=None):
    """Resolve symlinks and enforce that download dest_dir stays inside authorized roots or inbox."""
    sd = state_dir().resolve()
    inbox = sd / "inbox"
    if dest_dir is None or not str(dest_dir).strip():
        return inbox
    raw_str = str(dest_dir).strip()
    if "\x00" in raw_str:
        raise ValueError("invalid dest_dir")
    raw_d = Path(raw_str).expanduser()
    resolved_d = raw_d.resolve()
    if _is_sensitive_download_dir(raw_d) or _is_sensitive_download_dir(resolved_d):
        raise ValueError("refusing to download into sensitive directory")
    in_inbox = _is_within(resolved_d, inbox)
    if _is_within(resolved_d, sd) and not in_inbox:
        raise ValueError("refusing to download into WorkBench state_dir outside inbox")
    roots = _authorized_roots(config)
    if not in_inbox and not any(_is_within(resolved_d, r) for r in roots):
        raise ValueError("dest_dir must reside inside authorized roots or inbox directory")
    if resolved_d.exists() and not resolved_d.is_dir():
        raise ValueError("dest_dir is not a directory")
    return resolved_d


def _require_executor(config, agent):
    expected = principals(config).get(client_name(agent))
    if not expected:
        raise ValueError("unknown executor")
    return expected


def _validate_workbench_url(config):
    from urllib.parse import urlsplit

    url = config["url"].rstrip("/")
    parsed = urlsplit(url)
    is_loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if (parsed.scheme != "https" and not is_loopback) or parsed.username or parsed.password:
        raise ValueError("WorkBench requires loopback HTTP or HTTPS")
    return url


def _extract_error_detail(envelope):
    if not isinstance(envelope, dict):
        return ""
    err_obj = envelope.get("error")
    if isinstance(err_obj, dict) and err_obj.get("message"):
        return str(err_obj["message"])
    if envelope.get("message"):
        return str(envelope["message"])
    return ""


def _read_http_error_detail(exc):
    try:
        raw = exc.read(4096) or b""
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return text[:200]
    return _extract_error_detail(parsed) or text[:200]


def _run_ssh_python(remote, script, payload, *, connect_timeout=8, timeout=150, include_stderr=True):
    ssh = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", f"ConnectTimeout={connect_timeout}",
    ]
    if remote.get("identity_file"):
        ssh += ["-i", remote["identity_file"]]
    ssh += [remote["target"], "python3 -c " + shlex.quote(script)]
    try:
        proc = subprocess.run(
            ssh,
            input=payload,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise TransportError("ssh") from None
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace")[:200] if include_stderr else ""
        raise TransportError("ssh", detail)
    return proc.stdout


def _http_post_json(config, route, body, headers, *, timeout=15):
    req = Request(_validate_workbench_url(config) + route, data=body, headers=headers)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as resp:
            return resp.status, json.load(resp)
    except HTTPError as exc:
        raise TransportError(exc.code, _read_http_error_detail(exc)) from None
    except (OSError, ValueError, TypeError):
        raise TransportError("connection") from None


def _unwrap_envelope(status, envelope, expected, *, allow_missing_executor=False):
    if status != 200:
        raise TransportError(status, _extract_error_detail(envelope))
    result = envelope["result"]
    eid = result.get("executor_id")
    if eid != expected and not (allow_missing_executor and eid is None):
        raise TransportError("executor mismatch")
    return result


def _read_upload_file(file_path, *, config=None, roots=None, limit_label="50 MB"):
    eff_cfg = config if config is not None else ({"roots": list(roots)} if roots is not None else None)
    p = validate_upload_path(file_path, eff_cfg)
    size = p.stat().st_size
    if size <= 0:
        raise ValueError("file is empty")
    if size > MAX_UPLOAD_BYTES:
        raise ValueError(f"file exceeds {limit_label} limit ({size} bytes)")
    return p.name, p.read_bytes()


def _upload_file(config, agent, route, file_path, *, ssh_meta, http_headers, limit_label="50 MB"):
    from urllib.parse import quote

    expected = _require_executor(config, agent)
    filename, raw = _read_upload_file(file_path, config=config, limit_label=limit_label)
    token = credential(agent)
    if "ssh" in config:
        meta = {"route": route, "token": token, "filename": filename, **ssh_meta}
        header_line = json.dumps(meta, ensure_ascii=False).encode("utf-8") + b"\n"
        stdout = _run_ssh_python(config["ssh"], REMOTE_FILE_UPLOAD, header_line + raw, connect_timeout=8, timeout=150)
        try:
            status, envelope = json.loads(stdout)
        except (ValueError, TypeError):
            raise TransportError("response") from None
    else:
        hdrs = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(raw)),
            "X-File-Name": quote(filename),
            **http_headers,
        }
        status, envelope = _http_post_json(config, route, raw, hdrs, timeout=150)
    return _unwrap_envelope(status, envelope, expected)


def upload_agent_file(config, agent, to_executor_id, file_path, note="", task_id=""):
    """Stream a local file (<= 50 MB) to WorkBench /v1/executor/send_agent_file for another executor (zero clipboard touch)."""
    from urllib.parse import quote

    target = str(to_executor_id or "").strip()
    clean_note = str(note or "")[:500]
    clean_tid = str(task_id or "")
    return _upload_file(
        config,
        agent,
        "/v1/executor/send_agent_file",
        file_path,
        ssh_meta={"to_executor_id": target, "note": clean_note, "task_id": clean_tid},
        http_headers={"X-To-Executor": target, "X-Note": quote(clean_note), "X-Task-Id": clean_tid},
    )


def download_agent_file(config, agent, file_id, dest_dir=None):
    """Download a staged peer file from WorkBench to local inbox (or dest_dir) and verify SHA-256."""
    from urllib.parse import unquote

    expected = _require_executor(config, agent)
    out_dir = validate_download_dir(dest_dir, config)
    token = credential(agent)
    if "ssh" in config:
        payload = json.dumps({"token": token, "file_id": file_id}).encode("utf-8")
        stdout = _run_ssh_python(config["ssh"], REMOTE_FILE_DOWNLOAD, payload, connect_timeout=8, timeout=150)
        if b"\n" not in stdout:
            raise TransportError("ssh", "malformed download header")
        hdr_raw, raw = stdout.split(b"\n", 1)
        try:
            hdr = json.loads(hdr_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            raise TransportError("response") from None
        if hdr.get("status") != 200:
            raise TransportError(hdr.get("status", "error"), hdr.get("error", ""))
        filename = hdr.get("filename") or f"{file_id}.bin"
        expected_sha = hdr.get("sha256") or ""
        from_exec = hdr.get("from_executor_id") or ""
        if hdr.get("executor_id") != expected:
            raise TransportError("executor mismatch")
    else:
        req = Request(
            _validate_workbench_url(config) + "/v1/executor/download_agent_file",
            data=json.dumps({"file_id": file_id}).encode("utf-8"),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=150) as resp:
                raw = resp.read()
                filename = unquote(resp.headers.get("X-File-Name") or f"{file_id}.bin")
                expected_sha = resp.headers.get("X-File-Sha256") or ""
                from_exec = resp.headers.get("X-From-Executor") or ""
                if resp.headers.get("X-Executor-Id") != expected:
                    raise TransportError("executor mismatch")
        except HTTPError as exc:
            raise TransportError(exc.code, _read_http_error_detail(exc)) from None
        except OSError:
            raise TransportError("connection") from None

    expected_sha = str(expected_sha or "").strip().lower()
    if not expected_sha or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise TransportError("missing_checksum", "missing or invalid X-File-Sha256 header")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha:
        raise TransportError("checksum_mismatch", f"expected {expected_sha}, got {actual_sha}")
    raw_base = Path(str(filename or "").replace("\\", "/")).name
    raw_base = re.sub(r"[\x00-\x1f\x7f]", "", raw_base).strip()
    safe_base = raw_base if raw_base and raw_base not in (".", "..") else f"{file_id}.bin"
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = out_dir / safe_base
    if saved.exists() or saved.is_symlink():
        saved = out_dir / f"{saved.stem}_{file_id[-6:]}{saved.suffix}"
    if saved.is_symlink() or not _is_within(saved, out_dir):
        raise ValueError("resolved download destination escapes dest_dir")
    saved.write_bytes(raw)
    return {
        "file_id": file_id,
        "from_executor_id": from_exec,
        "filename": safe_base,
        "saved_path": str(saved),
        "size_bytes": len(raw),
        "sha256": actual_sha,
        "verified": True,
    }


def upload_owner_file(config, agent, file_path, caption="", kind="document", task_id="", idempotency_key=""):
    """Stream a local file (<= 50 MB) to WorkBench /v1/executor/send_owner_file for Telegram delivery to the owner."""
    from urllib.parse import quote

    clean_caption = str(caption or "")[:900]
    clean_kind = str(kind or "document")
    clean_tid = str(task_id or "")
    clean_key = str(idempotency_key or "")
    return _upload_file(
        config,
        agent,
        "/v1/executor/send_owner_file",
        file_path,
        ssh_meta={
            "caption": clean_caption,
            "kind": clean_kind,
            "task_id": clean_tid,
            "idempotency_key": clean_key,
        },
        http_headers={
            "X-Caption": quote(clean_caption),
            "X-File-Kind": clean_kind,
            "X-Task-Id": clean_tid,
            "X-Idempotency-Key": clean_key,
        },
        limit_label="50 MB Telegram",
    )


def http_call(config, agent, action, data):
    expected = principals(config).get(client_name(agent))
    if not expected or action not in ALLOWED_ACTIONS:
        raise ValueError("unknown executor or action")
    token = credential(agent)
    route = "/v1/executor/" + action
    if "ssh" in config:
        request = json.dumps({"action": action, "token": token, "data": data}).encode()
        stdout = _run_ssh_python(
            config["ssh"], REMOTE_EXECUTOR, request, connect_timeout=5, timeout=20, include_stderr=False
        )
        try:
            status, envelope = json.loads(stdout)
        except (ValueError, TypeError):
            raise TransportError("response") from None
    else:
        body = json.dumps(data, ensure_ascii=False).encode()
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        status, envelope = _http_post_json(config, route, body, headers, timeout=15)
    return _unwrap_envelope(
        status,
        envelope,
        expected,
        allow_missing_executor=action in (
            "memory_search", "memory_write", "find_active_tasks", "merge_tasks",
            "interactive_close", "pipeline_trace", "pipeline_explain",
            "full_triage_packet", "submit_full_triage",
        ),
    )


def _standing_body_key(item) -> str:
    first_line = (item["body"] or "").splitlines()[0] if item["body"] else ""
    return f"{item['session'] or ''}|{first_line[:60]}"


def flush(db, config, call=http_call, now=None):
    now = time.time() if now is None else float(now)
    sent = 0
    errors = {}
    standing_map = config.get("assignments") or {}
    min_interval = int(config.get("standing_min_interval_seconds", 1800))
    for agent in principals(config):
        items = db.execute("SELECT * FROM outbox WHERE agent=? AND sent IS NULL AND COALESCE(error,'') NOT IN ('404','409','422') ORDER BY rowid",
                           (agent,)).fetchall()
        if not items:
            continue
        standing_aid = standing_map.get(agent)
        standing_items = []
        business_items = []
        for item in items:
            assignment = item["assignment"] or standing_aid
            if standing_aid and assignment == standing_aid and not item["final"]:
                standing_items.append(item)
            else:
                business_items.append(item)
        assignments = {}

        def _ensure_claimed(aid):
            if aid not in assignments:
                # A successful report can be replayed even after a final report closed its lease.
                jobs = call(config, agent, "inbox", {})["assignments"]
                job = next((j for j in jobs if j["assignment_id"] == aid), None)
                if job and job["status"] == "pending":
                    call(config, agent, "claim", {"assignment_id": aid, "idempotency_key": "claim-" + aid})
                assignments[aid] = True

        # 1) Flush real business task assignments immediately, one by one.
        transport_failed = False
        for item in business_items:
            assignment = item["assignment"] or standing_aid
            if not assignment:
                errors[agent] = "missing assignment"
                continue
            try:
                _ensure_claimed(assignment)
                rep_payload = {"assignment_id": assignment, "idempotency_key": "progress-" + item["id"],
                               "text": item["body"], "final": bool(item["final"])}
                item_keys = item.keys() if hasattr(item, "keys") else ()
                if "next_action" in item_keys and (item["next_action"] or "").strip():
                    rep_payload["next_action"] = str(item["next_action"]).strip()
                if "keep_ready" in item_keys and item["keep_ready"]:
                    rep_payload["keep_ready"] = True
                result = call(config, agent, "report", rep_payload)
                if result["assignment_id"] != assignment:
                    raise TransportError("assignment mismatch")
                db.execute("UPDATE outbox SET sent=?,error=NULL WHERE id=?", (result["event_id"], item["id"]))
                db.commit()
                sent += 1
            except TransportError as exc:
                db.execute("UPDATE outbox SET error=? WHERE id=?", (str(exc.status), item["id"]))
                db.commit()
                errors[agent] = str(exc.status)
                if exc.status not in (404, 409, 422):
                    transport_failed = True
                    break

        # 2) Throttle & coalesce standing progress-card pushes so they never spam every scan tick.
        if standing_items and not transport_failed and config.get("standing_progress_enabled", True):
            meta_key = f"standing_flush:{agent}"
            last_row = db.execute("SELECT value FROM metadata WHERE name=?", (meta_key,)).fetchone()
            last_ts = float(last_row[0]) if last_row else None
            if last_ts is not None and min_interval > 0 and (now - last_ts) < min_interval:
                continue
            # Keep only the latest snapshot per (session, project header) within the batch.
            latest_by_key = {}
            for it in standing_items:
                latest_by_key[_standing_body_key(it)] = it
            coalesced = list(latest_by_key.values())
            combined_body = "\n\n".join(it["body"] for it in coalesced if it["body"])
            batch_id = standing_items[0]["id"] if len(standing_items) == 1 else digest("standing", *[it["id"] for it in standing_items])
            try:
                _ensure_claimed(standing_aid)
                result = call(config, agent, "report", {
                    "assignment_id": standing_aid,
                    "idempotency_key": "progress-" + batch_id,
                    "text": combined_body,
                    "final": False,
                })
                if result["assignment_id"] != standing_aid:
                    raise TransportError("assignment mismatch")
                for it in standing_items:
                    db.execute("UPDATE outbox SET sent=?,error=NULL WHERE id=?", (result["event_id"], it["id"]))
                db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (meta_key, str(now)))
                db.commit()
                sent += 1
            except TransportError as exc:
                for it in standing_items:
                    db.execute("UPDATE outbox SET error=? WHERE id=?", (str(exc.status), it["id"]))
                db.commit()
                errors[agent] = str(exc.status)
    return {"sent": sent, "errors": errors}


_NOTIFY_DESKTOP_PS = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "$n = New-Object System.Windows.Forms.NotifyIcon; "
    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
    "$n.Visible = $true; "
    "$n.ShowBalloonTip(8000, [string]$env:WB_NOTIFY_TITLE, [string]$env:WB_NOTIFY_BODY, "
    "[System.Windows.Forms.ToolTipIcon]::Info); "
    "Start-Sleep -Seconds 2; $n.Dispose()"
)


def _sanitize_notify_text(text, max_len):
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    return cleaned[:max_len]


def _notify_desktop(title, body):
    """Best-effort non-blocking Windows desktop notification for newly arrived peer tasks."""
    if os.name != "nt":
        return
    env = os.environ.copy()
    env["WB_NOTIFY_TITLE"] = _sanitize_notify_text(title, 80)
    env["WB_NOTIFY_BODY"] = _sanitize_notify_text(body, 200)
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", _NOTIFY_DESKTOP_PS],
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        pass


def poll_peer_inbox(config, db=None, call=http_call):
    """Check each enabled agent's inbox for real business tasks or peer handoffs (excluding standing progress cards)."""
    standing = set((config.get("assignments") or {}).values())
    found = {}
    newly_notified = 0
    for agent in principals(config):
        try:
            jobs = call(config, agent, "inbox", {}).get("assignments") or []
        except TransportError:
            continue
        real = [j for j in jobs if j.get("assignment_id") not in standing]
        if real:
            found[agent] = real
            for j in real:
                aid = j.get("assignment_id") or ""
                if db is not None and aid:
                    nid = digest("notified", agent, aid)
                    if db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (nid,)).rowcount:
                        db.commit()
                        newly_notified += 1
                        nxt = (j.get("latest_checkpoint") or {}).get("next_action") or j.get("next_action") or ""
                        _notify_desktop(f"WorkBench 新派单 ({agent})", f"{j.get('title', '')} {('· ' + nxt) if nxt else ''}".strip())
    out_path = state_dir() / "pending_tasks.json"
    out_path.write_text(json.dumps({"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    "tasks": found}, ensure_ascii=False, indent=2), encoding="utf-8")
    return sum(len(v) for v in found.values())


def discover_models_catalog(config, agent=None):
    """Build a compact catalog of locally configured models for heartbeat reporting."""
    raw = config.get("models_catalog")
    if isinstance(raw, dict):
        if agent and isinstance(raw.get(agent), list):
            return [str(m).strip()[:120] for m in raw[agent] if str(m).strip()][:30]
        if not agent:
            return {
                str(k)[:40]: [str(m).strip()[:120] for m in v if str(m).strip()][:30]
                for k, v in raw.items()
                if isinstance(v, list)
            }
    elif isinstance(raw, list):
        return [str(m).strip()[:120] for m in raw if str(m).strip()][:30]
    wr_agents = ((config.get("wake_runner") or {}).get("agents") or {})
    acfg = wr_agents.get(agent) or {} if agent else {}
    models = []
    for k in ("model", "force_model"):
        val = str(acfg.get(k) or "").strip()
        if val and val not in models:
            models.append(val[:120])
    if isinstance(acfg.get("models"), list):
        for m in acfg["models"]:
            s = str(m).strip()[:120]
            if s and s not in models:
                models.append(s)
    return models[:30]


_DESKFLOW_CACHE = {"at": 0.0, "data": None, "version": None}


def probe_deskflow_status():
    """Fast read-only probe of local modded Deskflow (:24800) + DeskBridge on Windows (cached 30s)."""
    import os
    import re as _re
    if os.name != "nt":
        return None
    now = time.time()
    if _DESKFLOW_CACHE["data"] is not None and (now - _DESKFLOW_CACHE["at"]) < 30.0:
        return _DESKFLOW_CACHE["data"]
    exe = Path(r"C:\Program Files\Deskflow\deskflow-core.exe")
    bridge_script = Path.home() / "DeskBridge" / "deskbridge.ps1"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    win_enc = "oem" if os.name == "nt" else "utf-8"

    def _run_cmd(cmd, timeout):
        return subprocess.run(
            cmd, capture_output=True, text=True, encoding=win_enc, errors="replace",
            timeout=timeout, creationflags=flags,
        ).stdout or ""

    try:
        tl = _run_cmd(["tasklist", "/FO", "CSV", "/NH"], 4).lower()
    except (OSError, subprocess.TimeoutExpired):
        return _DESKFLOW_CACHE["data"]
    core_up = "deskflow-core.exe" in tl
    daemon_up = "deskflow-daemon.exe" in tl
    if not exe.is_file() and not core_up and not daemon_up:
        _DESKFLOW_CACHE["at"] = now
        _DESKFLOW_CACHE["data"] = None
        return None
    listening = False
    peer_ip = ""
    try:
        ns = _run_cmd(["netstat", "-ano", "-p", "tcp"], 4)
        for line in ns.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[0] != "TCP":
                continue
            loc, rem, st = parts[1], parts[2], parts[3].upper()
            if loc.endswith(":24800") and st == "LISTENING":
                listening = True
            if st == "ESTABLISHED":
                if rem.endswith(":24800") or loc.endswith(":24800"):
                    peer_ip = rem.rsplit(":", 1)[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    if _DESKFLOW_CACHE["version"] is None and exe.is_file():
        ver = ""
        try:
            out = _run_cmd([str(exe), "--version"], 3)
            m = _re.search(r"v?\d+\.\d+\.\d+(?:\.\d+)?", out)
            if m:
                ver = m.group(0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _DESKFLOW_CACHE["version"] = ver
    bridge_log = Path.home() / "AppData" / "Local" / "DeskBridge" / "bridge.log"
    bridge_up = bool(bridge_script.is_file() and bridge_log.is_file() and (now - bridge_log.stat().st_mtime) < 12 * 3600)
    data = {
        "core_up": core_up,
        "daemon_up": daemon_up,
        "bridge_up": bridge_up,
        "peer_connected": bool(peer_ip),
        "role": "server" if listening else "client",
        "peer_ip": peer_ip,
        "version": _DESKFLOW_CACHE["version"] or "",
    }
    _DESKFLOW_CACHE["at"] = now
    _DESKFLOW_CACHE["data"] = data
    return data


def _read_local_wake_runs(db, agent):
    """Read running slots, count, and latest run record for `agent` from local SQLite."""
    running_payload = []
    recent_run = None
    running_count = 0
    try:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wake_runs'"
        ).fetchone()
        if not has_tbl:
            return running_payload, recent_run, running_count
        cols = {r[1] for r in db.execute("PRAGMA table_info(wake_runs)").fetchall()}
        has_pids = "worker_pid" in cols and "child_pid" in cols
        pid_cols = ", worker_pid, child_pid" if has_pids else ""
        running_rows = db.execute(
            f"SELECT assignment_id, task_id{pid_cols} FROM wake_runs "
            "WHERE agent=? AND status='running' ORDER BY started_at DESC",
            (agent,),
        ).fetchall()
        running_count = len(running_rows)
        for rrow in running_rows[:8]:
            entry = {
                "assignment_id": rrow["assignment_id"],
                "task_id": rrow["task_id"],
            }
            if has_pids and rrow["worker_pid"]:
                entry["worker_pid"] = int(rrow["worker_pid"])
            if has_pids and rrow["child_pid"]:
                entry["child_pid"] = int(rrow["child_pid"])
            running_payload.append(entry)
        last_r = db.execute(
            "SELECT assignment_id, task_id, status, exit_code, started_at, finished_at, summary "
            "FROM wake_runs WHERE agent=? ORDER BY started_at DESC LIMIT 1",
            (agent,),
        ).fetchone()
        if last_r:
            recent_run = dict(last_r)
    except sqlite3.Error:
        pass
    return running_payload, recent_run, running_count


def send_heartbeats(config, db=None, call=http_call, *, agent_filter=None, status_override=None,
                    active_assignment_id=None, active_task_id=None, run_telemetry=None,
                    renew_lease_seconds=None, ack_control_assignment_id=None, return_responses=False):
    """Report liveness, wake_runner readiness, busy/idle state, run telemetry, models catalog, and repo bindings."""
    import socket
    hostname = config.get("label") or socket.gethostname()
    repos = discover_repos(config.get("roots") or [])
    repo_bindings = [
        {
            "name": r.get("name", ""),
            "path_ok": bool(r.get("path_ok", True)),
            "git_branch": r.get("git_branch", r.get("branch", "")),
            "dirty": bool(r.get("dirty", False)),
        }
        for r in repos
    ]
    wr = config.get("wake_runner") or {}
    sent = 0
    responses = {}
    targets = [agent_filter] if agent_filter else list(principals(config).keys())
    if db is not None and not status_override:
        try:
            from wake_runner import reconcile_zombie_runs
            reconcile_zombie_runs(db, config=config, call=call)
        except (ImportError, OSError, sqlite3.Error, TransportError):
            pass
    for agent in targets:
        if agent not in principals(config):
            continue
        acfg = (wr.get("agents") or {}).get(agent) or {}
        wake_on = bool(wr.get("enabled") and acfg.get("enabled", True) and acfg.get("exe"))
        st = status_override or "idle"
        act_aid, act_tid = active_assignment_id, active_task_id
        recent_run = None
        active_runs_payload = []
        raw_mc = acfg.get("max_concurrent") if acfg.get("max_concurrent") is not None else wr.get("max_concurrent")
        try:
            max_conc = max(1, min(8, int(raw_mc))) if raw_mc is not None else 1
        except (TypeError, ValueError):
            max_conc = 1
        active_slots = 1 if (st == "busy" and act_aid) else 0
        if db is not None:
            active_runs_payload, recent_run, running_count = _read_local_wake_runs(db, agent)
            if active_runs_payload:
                if not status_override:
                    st = "busy"
                    act_aid = active_runs_payload[0]["assignment_id"]
                    act_tid = active_runs_payload[0]["task_id"]
                active_slots = max(active_slots, running_count)
        models_cat = discover_models_catalog(config, agent=agent)
        df_status = probe_deskflow_status()
        payload = {
            "status": st,
            "wake_enabled": wake_on,
            "active_assignment_id": act_aid,
            "active_task_id": act_tid,
            "active_slots": active_slots,
            "max_concurrent_runs": max_conc,
            "hostname": hostname,
            "repos": repos,
            "repo_bindings": repo_bindings,
            "models_catalog": models_cat,
            "capabilities": {
                "mode": acfg.get("mode", ""),
                "full_access": bool(acfg.get("full_access", wr.get("full_access", False))) if agent != "reviewer" else False,
                "timeout_seconds": int(acfg.get("timeout_seconds") or wr.get("timeout_seconds") or 900),
                "max_concurrent_runs": max_conc,
                "active_slots": active_slots,
                **({"recent_run": recent_run} if recent_run else {}),
                **({"deskflow": df_status} if df_status else {}),
            },
        }
        if active_runs_payload:
            payload["active_runs"] = active_runs_payload
        if isinstance(run_telemetry, dict) and run_telemetry:
            payload["run_telemetry"] = run_telemetry
        if renew_lease_seconds is not None:
            payload["renew_lease_seconds"] = int(renew_lease_seconds)
        if ack_control_assignment_id:
            payload["ack_control_assignment_id"] = str(ack_control_assignment_id)
        try:
            resp = call(config, agent, "heartbeat", payload)
            responses[agent] = resp if isinstance(resp, dict) else {}
            sent += 1
        except TransportError:
            pass
    return (sent, responses) if return_responses else sent


def run():
    config = settings()
    with database(state_dir() / "outbox.sqlite") as db:
        result = scan(db, Path.home(), tuple(Path(p).resolve() for p in config["roots"]), defaults=config["assignments"])
        result.update(flush(db, config))
        result["held"] = db.execute("SELECT COUNT(*) FROM outbox WHERE sent IS NULL AND error IN ('404','409','422')").fetchone()[0]
        result["pending"] = db.execute("SELECT COUNT(*) FROM outbox WHERE sent IS NULL").fetchone()[0] - result["held"]
        result["heartbeats"] = send_heartbeats(config, db=db)
        result["inbox_tasks"] = poll_peer_inbox(config, db=db)
        try:
            from worktree import execute_worktree_ops
            wt_agent = next(iter(principals(config)), None)
            result["worktree_ops"] = len(execute_worktree_ops(config, wt_agent)) if wt_agent else 0
        except (ImportError, OSError, ValueError, TransportError):
            result["worktree_ops"] = 0
        try:
            from wake_runner import dispatch_pending
            result["woken"] = len(dispatch_pending(config, db=db))
        except Exception:
            result["woken"] = 0
    print(json.dumps(result, ensure_ascii=True))
    return int(bool(result["errors"] or result["unreadable"]))


if __name__ == "__main__":
    raise SystemExit(run())
