"""Incremental collector, local outbox and scoped WorkBench delivery."""
import hashlib
import json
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
            body TEXT NOT NULL, sent TEXT, error TEXT, final INTEGER NOT NULL DEFAULT 0);
        """)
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
    "resume_task", "promote_session_task", "list_agent_files",
)

REMOTE_EXECUTOR = """import http.client,json,sys
request=json.load(sys.stdin)
action=request["action"]
if action not in ("inbox","claim","report","roster","handoff","delegate","checkpoint","heartbeat","ask_human","request_approval","submit_deliverable","submit_review","submit_triage","memory_search","memory_write","task_query","apply_approved_ops","resume_task","promote_session_task","list_agent_files"):
    sys.exit(2)
client=http.client.HTTPConnection("127.0.0.1",8790,timeout=12)
client.request("POST","/v1/executor/"+action,body=json.dumps(request["data"]).encode(),
               headers={"Authorization":"Bearer "+request["token"],"Content-Type":"application/json"})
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


def upload_agent_file(config, agent, to_executor_id, file_path, note="", task_id=""):
    """Stream a local file (<= 50 MB) to WorkBench /v1/executor/send_agent_file for another executor (zero clipboard touch)."""
    from urllib.parse import quote, urlsplit

    expected = principals(config).get(client_name(agent))
    if not expected:
        raise ValueError("unknown executor")
    p = Path(file_path).expanduser().resolve()
    if not p.is_file():
        raise ValueError(f"file not found: {file_path}")
    size = p.stat().st_size
    if size <= 0:
        raise ValueError("file is empty")
    if size > 50 * 1024 * 1024:
        raise ValueError(f"file exceeds 50 MB limit ({size} bytes)")
    raw = p.read_bytes()
    token = credential(agent)
    if "ssh" in config:
        remote = config["ssh"]
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8"]
        if remote.get("identity_file"):
            ssh += ["-i", remote["identity_file"]]
        ssh += [remote["target"], "python3 -c " + shlex.quote(REMOTE_FILE_UPLOAD)]
        header_line = json.dumps({
            "route": "/v1/executor/send_agent_file",
            "token": token,
            "to_executor_id": str(to_executor_id or "").strip(),
            "filename": p.name,
            "note": str(note or "")[:500],
            "task_id": str(task_id or ""),
        }, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            proc = subprocess.run(ssh, input=header_line + raw, capture_output=True, timeout=150,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise TransportError("ssh") from None
        if proc.returncode:
            raise TransportError("ssh", proc.stderr.decode("utf-8", "replace")[:200])
        try:
            status, envelope = json.loads(proc.stdout)
        except (ValueError, TypeError):
            raise TransportError("response") from None
    else:
        url = config["url"].rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})) or parsed.username or parsed.password:
            raise ValueError("WorkBench requires loopback HTTP or HTTPS")
        hdrs = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(raw)),
            "X-To-Executor": str(to_executor_id or "").strip(),
            "X-File-Name": quote(p.name),
            "X-Note": quote(str(note or "")[:500]),
            "X-Task-Id": str(task_id or ""),
        }
        req = Request(url + "/v1/executor/send_agent_file", data=raw, headers=hdrs)
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=150) as resp:
                status, envelope = resp.status, json.load(resp)
        except HTTPError as exc:
            raise TransportError(exc.code, (exc.read(1024) or b"").decode("utf-8", "replace")[:200]) from None
        except OSError:
            raise TransportError("connection") from None
    if status != 200:
        detail = ""
        if isinstance(envelope, dict):
            err_obj = envelope.get("error")
            detail = str((err_obj.get("message") if isinstance(err_obj, dict) else None) or envelope.get("message") or "")
        raise TransportError(status, detail)
    result = envelope["result"]
    if result.get("executor_id") != expected:
        raise TransportError("executor mismatch")
    return result


def download_agent_file(config, agent, file_id, dest_dir=None):
    """Download a staged peer file from WorkBench to local inbox (or dest_dir) and verify SHA-256."""
    from urllib.parse import unquote, urlsplit

    expected = principals(config).get(client_name(agent))
    if not expected:
        raise ValueError("unknown executor")
    token = credential(agent)
    if "ssh" in config:
        remote = config["ssh"]
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8"]
        if remote.get("identity_file"):
            ssh += ["-i", remote["identity_file"]]
        ssh += [remote["target"], "python3 -c " + shlex.quote(REMOTE_FILE_DOWNLOAD)]
        try:
            proc = subprocess.run(ssh, input=json.dumps({"token": token, "file_id": file_id}).encode("utf-8"),
                                  capture_output=True, timeout=150,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise TransportError("ssh") from None
        if proc.returncode or b"\n" not in proc.stdout:
            raise TransportError("ssh", proc.stderr.decode("utf-8", "replace")[:200])
        hdr_raw, raw = proc.stdout.split(b"\n", 1)
        hdr = json.loads(hdr_raw.decode("utf-8"))
        if hdr.get("status") != 200:
            raise TransportError(hdr.get("status", "error"), hdr.get("error", ""))
        filename = hdr.get("filename") or f"{file_id}.bin"
        expected_sha = hdr.get("sha256") or ""
        from_exec = hdr.get("from_executor_id") or ""
        if hdr.get("executor_id") != expected:
            raise TransportError("executor mismatch")
    else:
        url = config["url"].rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})) or parsed.username or parsed.password:
            raise ValueError("WorkBench requires loopback HTTP or HTTPS")
        req = Request(url + "/v1/executor/download_agent_file",
                      data=json.dumps({"file_id": file_id}).encode("utf-8"),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=150) as resp:
                raw = resp.read()
                filename = unquote(resp.headers.get("X-File-Name") or f"{file_id}.bin")
                expected_sha = resp.headers.get("X-File-Sha256") or ""
                from_exec = resp.headers.get("X-From-Executor") or ""
                if resp.headers.get("X-Executor-Id") != expected:
                    raise TransportError("executor mismatch")
        except HTTPError as exc:
            raise TransportError(exc.code, (exc.read(1024) or b"").decode("utf-8", "replace")[:200]) from None
        except OSError:
            raise TransportError("connection") from None

    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        raise TransportError("checksum_mismatch", f"expected {expected_sha}, got {actual_sha}")
    safe_base = Path(filename.replace("\\", "/")).name or f"{file_id}.bin"
    out_dir = Path(dest_dir).expanduser().resolve() if dest_dir else (state_dir() / "inbox")
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = out_dir / safe_base
    if saved.exists():
        saved = out_dir / f"{saved.stem}_{file_id[-6:]}{saved.suffix}"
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
    from urllib.parse import quote, urlsplit

    expected = principals(config).get(client_name(agent))
    if not expected:
        raise ValueError("unknown executor")
    p = Path(file_path).expanduser().resolve()
    if not p.is_file():
        raise ValueError(f"file not found: {file_path}")
    size = p.stat().st_size
    if size <= 0:
        raise ValueError("file is empty")
    if size > 50 * 1024 * 1024:
        raise ValueError(f"file exceeds 50 MB Telegram limit ({size} bytes)")
    raw = p.read_bytes()
    token = credential(agent)
    if "ssh" in config:
        remote = config["ssh"]
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8"]
        if remote.get("identity_file"):
            ssh += ["-i", remote["identity_file"]]
        ssh += [remote["target"], "python3 -c " + shlex.quote(REMOTE_FILE_UPLOAD)]
        header_line = json.dumps({
            "token": token,
            "filename": p.name,
            "caption": str(caption or "")[:900],
            "kind": kind or "document",
            "task_id": str(task_id or ""),
            "idempotency_key": str(idempotency_key or ""),
        }, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            proc = subprocess.run(ssh, input=header_line + raw, capture_output=True, timeout=150,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise TransportError("ssh") from None
        if proc.returncode:
            raise TransportError("ssh", proc.stderr.decode("utf-8", "replace")[:200])
        try:
            status, envelope = json.loads(proc.stdout)
        except (ValueError, TypeError):
            raise TransportError("response") from None
    else:
        url = config["url"].rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})) or parsed.username or parsed.password:
            raise ValueError("WorkBench requires loopback HTTP or HTTPS")
        hdrs = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(raw)),
            "X-File-Name": quote(p.name),
            "X-Caption": quote(str(caption or "")[:900]),
            "X-File-Kind": str(kind or "document"),
            "X-Task-Id": str(task_id or ""),
            "X-Idempotency-Key": str(idempotency_key or ""),
        }
        req = Request(url + "/v1/executor/send_owner_file", data=raw, headers=hdrs)
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=150) as resp:
                status, envelope = resp.status, json.load(resp)
        except HTTPError as exc:
            detail = ""
            try:
                err_body = json.loads((exc.read(4096) or b"{}").decode("utf-8", "replace"))
                if isinstance(err_body, dict):
                    err_obj = err_body.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"])
                    elif err_body.get("message"):
                        detail = str(err_body["message"])
            except Exception:
                pass
            raise TransportError(exc.code, detail) from None
        except OSError:
            raise TransportError("connection") from None
    if status != 200:
        detail = ""
        if isinstance(envelope, dict):
            err_obj = envelope.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                detail = str(err_obj["message"])
            elif envelope.get("message"):
                detail = str(envelope["message"])
        raise TransportError(status, detail)
    result = envelope["result"]
    if result.get("executor_id") != expected:
        raise TransportError("executor mismatch")
    return result


def http_call(config, agent, action, data):
    expected = principals(config).get(client_name(agent))
    if not expected or action not in ALLOWED_ACTIONS:
        raise ValueError("unknown executor or action")
    token = credential(agent)
    body = json.dumps(data, ensure_ascii=False).encode()
    route = "/v1/executor/" + action
    if "ssh" in config:
        remote = config["ssh"]
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=5"]
        if remote.get("identity_file"):
            ssh += ["-i", remote["identity_file"]]
        ssh += [remote["target"], "python3 -c " + shlex.quote(REMOTE_EXECUTOR)]
        request = json.dumps({"action": action, "token": token, "data": data}).encode()
        try:
            p = subprocess.run(ssh, input=request, capture_output=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise TransportError("ssh") from None
        if p.returncode:
            raise TransportError("ssh")
        try:
            status, envelope = json.loads(p.stdout)
        except (ValueError, TypeError):
            raise TransportError("response") from None
    else:
        from urllib.parse import urlsplit
        url = config["url"].rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})) or parsed.username or parsed.password:
            raise ValueError("WorkBench requires loopback HTTP or HTTPS")
        req = Request(url + route, data=body, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=15) as resp:
                status, envelope = resp.status, json.load(resp)
        except HTTPError as exc:
            detail = ""
            try:
                err_body = json.loads((exc.read(4096) or b"{}").decode("utf-8", "replace"))
                if isinstance(err_body, dict):
                    err_obj = err_body.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"])
                    elif err_body.get("message"):
                        detail = str(err_body["message"])
            except Exception:
                pass
            raise TransportError(exc.code, detail) from None
        except OSError:
            raise TransportError("connection") from None
    if status != 200:
        detail = ""
        if isinstance(envelope, dict):
            err_obj = envelope.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                detail = str(err_obj["message"])
            elif envelope.get("message"):
                detail = str(envelope["message"])
        raise TransportError(status, detail)
    result = envelope["result"]
    eid = result.get("executor_id")
    if eid != expected and not (eid is None and action in ("memory_search", "memory_write")):
        raise TransportError("executor mismatch")
    return result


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
                result = call(config, agent, "report", {"assignment_id": assignment, "idempotency_key": "progress-" + item["id"],
                                                        "text": item["body"], "final": bool(item["final"])})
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


def _notify_desktop(title, body):
    """Best-effort non-blocking Windows desktop notification for newly arrived peer tasks."""
    import os
    if os.name != "nt":
        return
    t = title.replace("'", "''")[:80]
    b = body.replace("'", "''")[:200]
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.Visible = $true; "
        f"$n.ShowBalloonTip(8000, '{t}', '{b}', [System.Windows.Forms.ToolTipIcon]::Info); "
        "Start-Sleep -Seconds 2; $n.Dispose()"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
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
    try:
        tl = (subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4, creationflags=flags).stdout or "").lower()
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
        ns = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4, creationflags=flags).stdout or ""
        for line in ns.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[0] != "TCP":
                continue
            loc, rem, st = parts[1], parts[2], parts[3].upper()
            if loc.endswith(":24800") and st == "LISTENING":
                listening = True
            if st == "ESTABLISHED":
                if rem.endswith(":24800"):
                    peer_ip = rem.rsplit(":", 1)[0]
                elif loc.endswith(":24800"):
                    peer_ip = rem.rsplit(":", 1)[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    if _DESKFLOW_CACHE["version"] is None and exe.is_file():
        ver = ""
        try:
            out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3, creationflags=flags).stdout or ""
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
    for agent in targets:
        if agent not in principals(config):
            continue
        acfg = (wr.get("agents") or {}).get(agent) or {}
        wake_on = bool(wr.get("enabled") and acfg.get("enabled", True) and acfg.get("exe"))
        st = status_override or "idle"
        act_aid, act_tid = active_assignment_id, active_task_id
        recent_run = None
        if db is not None:
            try:
                has_tbl = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wake_runs'").fetchone()
                if has_tbl:
                    if not status_override:
                        running = db.execute(
                            "SELECT assignment_id, task_id FROM wake_runs WHERE agent=? AND status='running' ORDER BY started_at DESC LIMIT 1",
                            (agent,)).fetchone()
                        if running:
                            st = "busy"
                            act_aid = running["assignment_id"]
                            act_tid = running["task_id"]
                    last_r = db.execute(
                        "SELECT assignment_id, task_id, status, exit_code, started_at, finished_at, summary FROM wake_runs WHERE agent=? ORDER BY started_at DESC LIMIT 1",
                        (agent,)).fetchone()
                    if last_r:
                        recent_run = dict(last_r)
            except sqlite3.Error:
                pass
        models_cat = discover_models_catalog(config, agent=agent)
        df_status = probe_deskflow_status()
        payload = {
            "status": st,
            "wake_enabled": wake_on,
            "active_assignment_id": act_aid,
            "active_task_id": act_tid,
            "hostname": hostname,
            "repos": repos,
            "repo_bindings": repo_bindings,
            "models_catalog": models_cat,
            "capabilities": {
                "mode": acfg.get("mode", ""),
                "full_access": bool(acfg.get("full_access", wr.get("full_access", False))) if agent != "reviewer" else False,
                "timeout_seconds": int(acfg.get("timeout_seconds") or wr.get("timeout_seconds") or 900),
                **({"recent_run": recent_run} if recent_run else {}),
                **({"deskflow": df_status} if df_status else {}),
            },
        }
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
            from wake_runner import dispatch_pending
            result["woken"] = len(dispatch_pending(config, db=db))
        except Exception:
            result["woken"] = 0
    print(json.dumps(result, ensure_ascii=True))
    return int(bool(result["errors"] or result["unreadable"]))


if __name__ == "__main__":
    raise SystemExit(run())
