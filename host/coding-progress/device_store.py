"""Installation-local identity and credentials, shared by manual setup and the running bridge."""
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from uuid import UUID, uuid4


def state_dir():
    override = os.environ.get("WORKBENCH_PROGRESS_DIR")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_DATA_HOME")
    fallback = Path.home() if os.name == "nt" else Path.home() / ".local" / "share"
    return (Path(base) if base else fallback) / "AgentWorkBench" / "coding-progress"


def store(path, data, *, once=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if once:
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        else:
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def device_id(create=False):
    path = state_dir() / "device-id"
    if create and not path.exists():
        store(path, str(uuid4()).encode("ascii"), once=True)
    return str(UUID(path.read_text("ascii").strip()))


def client_name(name):
    if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", name):
        raise ValueError("invalid client name")
    return name


def credential(client, *, create=False):
    client_name(client)
    windows = os.name == "nt"
    path = state_dir() / (client + (".dpapi" if windows else ".key"))
    if windows:
        import win32crypt
    if create and not path.exists():
        key = secrets.token_urlsafe(40).encode("ascii")
        blob = win32crypt.CryptProtectData(key, "WorkBench " + client, None, None, None, 0) if windows else key
        store(path, blob, once=True)
    if not windows:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise PermissionError("the client credential must be an owner-only file")
    blob = path.read_bytes()
    return (win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1] if windows else blob).decode("ascii")
