"""Prepare public enrollment requests and activate an owner's device manifest."""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from device_store import client_name, credential, device_id, state_dir, store

FORMAT = "workbench-device-v1"


def fingerprint(client, create=False):
    return hashlib.sha256(credential(client, create=create).encode("ascii")).hexdigest()


def prepare(label, clients):
    if not label.strip() or len(label) > 64 or not label.isprintable() or not 1 <= len(set(clients)) <= 32:
        raise ValueError("provide a device label and at least one client")
    names = sorted({client_name(client) for client in clients})
    return {"format": FORMAT, "device_id": device_id(create=True), "label": label.strip(),
            "clients": {client: fingerprint(client, create=True) for client in names}}


def activate(doc, roots, url=None, target=None, identity=None):
    if doc.get("format") != FORMAT or doc.get("device_id") != device_id() or not doc.get("clients"):
        raise ValueError("configuration does not belong to this installation")
    path = state_dir() / "settings.json"
    current = json.loads(path.read_text("utf-8-sig")) if path.exists() else {}
    if current and (current.get("workspace") != doc["workspace"] or current.get("device_id", doc["device_id"]) != doc["device_id"]):
        raise ValueError("existing installation belongs to a different device or workspace")
    if url:
        parsed = urlsplit(url)
        local = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if (not local and parsed.scheme != "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("provide an HTTPS WorkBench endpoint or loopback HTTP")
        transport = {"url": url.rstrip("/")}
    elif target:
        if target.startswith("-") or any(c.isspace() for c in target):
            raise ValueError("invalid SSH target")
        transport = {"ssh": {"target": target, "port": 8790}}
        if identity:
            transport["ssh"]["identity_file"] = str(Path(identity).expanduser().resolve(strict=True))
    else:
        transport = {k: current[k] for k in ("url", "ssh") if k in current}
    if not transport:
        raise ValueError("choose an HTTPS endpoint or an existing SSH connection")
    folders = [Path(p).expanduser().resolve(strict=True) for p in roots] if roots else [Path(p) for p in current.get("roots", [])]
    if not folders or not all(p.is_dir() for p in folders):
        raise ValueError("provide at least one local project directory")
    # Preserve unadopted clients of the original single-device configuration.
    old_names = current.get("legacy_clients", []) if "device_id" in current else current.get("assignments", {})
    legacy = set(old_names) - doc["clients"].keys()
    assignments = {k: current["assignments"][k] for k in legacy}
    cards = {k: current["cards"][k] for k in legacy}
    principals = {k: k for k in assignments}
    for client, values in doc["clients"].items():
        if fingerprint(client) != values["sha256"]:
            raise ValueError("credential fingerprint differs for " + client)
        if values["principal"] not in (client, f"device-{doc['device_id']}-{client}"):
            raise ValueError("invalid execution identity")
        principals[client], cards[client], assignments[client] = values["principal"], values["card"], values["assignment"]
    config = dict(transport, workspace=doc["workspace"], project=doc["project"], device_id=doc["device_id"], label=doc["label"],
                  principals=principals, assignments=assignments, cards=cards, roots=[str(p) for p in folders])
    if legacy:
        config["legacy_clients"] = sorted(legacy)
    store(path, json.dumps(config, ensure_ascii=False, indent=2).encode())
    return config


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest="command", required=True)
    request = modes.add_parser("prepare")
    request.add_argument("--name", required=True)
    request.add_argument("--agents", nargs="+", required=True)
    request.add_argument("--out", type=Path)
    accept = modes.add_parser("activate")
    accept.add_argument("--manifest", type=Path, required=True)
    accept.add_argument("--root", type=Path, action="append", default=[])
    location = accept.add_mutually_exclusive_group()
    location.add_argument("--url")
    location.add_argument("--ssh-target")
    accept.add_argument("--identity", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        payload = json.dumps(prepare(args.name, args.agents), ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
    else:
        config = activate(json.loads(args.manifest.read_text("utf-8-sig")), args.root, args.url, args.ssh_target, args.identity)
        print(config["label"] + " / " + ", ".join(config["principals"]))
