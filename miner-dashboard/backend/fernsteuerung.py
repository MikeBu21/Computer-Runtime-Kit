# -*- coding: utf-8 -*-
"""Tailscale-Adresse und Fernsteuerung der anderen Steuerungen.

Die Adressen liegen nur lokal. Der öffentliche Backup-Katalog bleibt ohne IP.
SSH nutzt OpenSSH ControlMaster, Weiter-Schalten den offenen Master als Sprunghost.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pty

DEFAULT_SSH_USER = "piminer"
DEFAULT_VNC_PORT = 5900
STORE_NAME = "fernsteuerung.json"
FLEET_KEY_NAME = "id_ed25519"

_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_PUBKEY_TYPES = (
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
)
_PUBKEY_BLOB_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_PUBKEY_COMMENT_RE = re.compile(r"^[A-Za-z0-9@._:+ -]{1,120}$")
_ALIAS_RE = re.compile(r"^fleet-[0-9a-f]{16}$")
_VNC_ALIAS_RE = re.compile(r"^vnc-[0-9a-f]{16}$")
_TERM_RE = re.compile(r"^[0-9a-f]{32}$")
_VIEWERS = (
    "vncviewer",
    str(Path.home() / ".local" / "bin" / "vncviewer"),
    "/usr/bin/vncviewer",
    "/usr/bin/realvnc-vncviewer",
)

_LOCK = threading.Lock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_TERMINALS: Dict[str, "Terminal"] = {}


class FernError(ValueError):
    """Eingabe oder Verbindung, die der Aufrufer als Meldung zeigen kann."""

    def __init__(self, message: str, need_password: bool = False) -> None:
        super().__init__(message)
        self.need_password = need_password


def store_path() -> Path:
    return Path(__file__).resolve().parent / STORE_NAME


def socket_dir() -> Path:
    override = os.environ.get("FERNSTEUERUNG_SSH_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".ssh" / "cm-fleet"


def fleet_key_paths(work: Optional[Path] = None) -> Tuple[Path, Path]:
    directory = Path(work or socket_dir())
    return directory / FLEET_KEY_NAME, directory / f"{FLEET_KEY_NAME}.pub"


def ensure_fleet_key(work: Optional[Path] = None) -> Path:
    """Ed25519-Schlüssel für die Flotte anlegen, falls er fehlt."""
    directory = Path(work or socket_dir())
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    private, public = fleet_key_paths(directory)
    if private.is_file() and public.is_file():
        os.chmod(private, 0o600)
        return private
    if private.exists():
        private.unlink()
    if public.exists():
        public.unlink()
    try:
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-f",
                str(private),
                "-C",
                "cm-fleet@piminer",
                "-q",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise FernError("SSH-Schlüssel für die Flotte konnte nicht erzeugt werden.") from exc
    os.chmod(private, 0o600)
    return private


def fleet_public_key(work: Optional[Path] = None) -> str:
    ensure_fleet_key(work)
    _, public = fleet_key_paths(work)
    return public.read_text(encoding="utf-8").strip()


def clear_runtime() -> None:
    """Sessions und Terminals verwerfen. Für Tests."""
    with _LOCK:
        for term in list(_TERMINALS.values()):
            term.close()
        _TERMINALS.clear()
        _SESSIONS.clear()


def load_store(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path or store_path())
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"v": 1, "devices": {}}
    if not isinstance(data, dict):
        return {"v": 1, "devices": {}}
    devices = data.get("devices") if isinstance(data.get("devices"), dict) else {}
    clean: Dict[str, Any] = {}
    for key, raw in devices.items():
        if isinstance(key, str) and isinstance(raw, dict):
            clean[key] = raw
    return {"v": 1, "devices": clean}


def _write_store(store: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(store, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _ipv4(value: Any) -> str:
    text = str(value or "").strip()
    parts = text.split(".")
    if len(parts) != 4:
        return ""
    numbers: List[str] = []
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            return ""
        number = int(part)
        if number > 255:
            return ""
        numbers.append(str(number))
    return ".".join(numbers)


def _port(value: Any) -> Optional[int]:
    if value is None or value == "":
        return DEFAULT_VNC_PORT
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def _user(value: Any) -> str:
    text = str(value or "").strip()
    if _USER_RE.fullmatch(text):
        return text
    return ""


def _device_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 128 or "/" in text or "\\" in text or ".." in text:
        return ""
    return text


def save_override(
    device_id: str,
    ip: str,
    ssh_user: str,
    vnc_port: Any,
    path: Optional[Path] = None,
    ssh_password: Optional[str] = None,
    clear_password: bool = False,
) -> Dict[str, Any]:
    """Lokale Adresse, SSH-Benutzer und VNC-Port. Leere IP fällt auf Tailscale zurück."""
    ident = _device_id(device_id)
    if not ident:
        raise FernError("Unbekannte Steuerung.")
    raw_ip = str(ip or "").strip()
    if raw_ip and not _ipv4(raw_ip):
        raise FernError("Adresse muss eine IPv4 sein.")
    user = _user(ssh_user) or (DEFAULT_SSH_USER if not str(ssh_user or "").strip() else "")
    if not user:
        raise FernError("SSH-Benutzer ist ungültig.")
    port = _port(vnc_port)
    if port is None:
        raise FernError("VNC-Port ist ungültig.")
    target = Path(path or store_path())
    store = load_store(target)
    previous = store["devices"].get(ident) if isinstance(store["devices"].get(ident), dict) else {}
    saved: Dict[str, Any] = {
        "ip": _ipv4(raw_ip) if raw_ip else "",
        "ssh_user": user,
        "vnc_port": port,
    }
    if clear_password:
        pass
    elif ssh_password is not None and str(ssh_password) != "":
        saved["ssh_password"] = str(ssh_password)
    elif previous.get("ssh_password"):
        saved["ssh_password"] = previous["ssh_password"]
    store["devices"][ident] = saved
    _write_store(store, target)
    return {
        "ip": saved["ip"],
        "ssh_user": saved["ssh_user"],
        "vnc_port": saved["vnc_port"],
        "has_ssh_password": bool(saved.get("ssh_password")),
    }


def _paren_host(name: str) -> str:
    match = re.search(r"\(([^)]+)\)\s*$", name or "")
    return match.group(1).strip() if match else ""


def _tokens(text: str) -> List[str]:
    skip = {"piminer"}
    return [
        part
        for part in re.findall(r"[a-z0-9]+", (text or "").casefold())
        if len(part) >= 3 and part not in skip
    ]


def _score(device_name: str, peer_name: str) -> int:
    """Gleicher Name trotz Bindestrich, Leerzeichen und gemeinsamem Klammer-Host."""
    device = _tokens(device_name)
    peer = _tokens(peer_name)
    if not device or not peer:
        return 0
    if device == peer:
        return 100
    overlap = [part for part in peer if part in device]
    if overlap and len(overlap) == len(peer):
        return 80 + len(peer)
    long = [part for part in overlap if len(part) >= 5]
    if len(long) == 1 and len(peer) > 1:
        return 40 + len(long[0])
    return 0


def match_peer(name: str, peers: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Gegenstelle, deren Kurzname im Gerätenamen oder im Klammer-Hostnamen steckt."""
    usable = [peer for peer in peers if isinstance(peer, dict) and _ipv4(peer.get("ip"))]
    host = _paren_host(name).casefold()
    if host and host != "piminer":
        for peer in usable:
            if str(peer.get("name") or "").casefold() == host:
                return peer
    folded = (name or "").casefold()
    for peer in usable:
        if str(peer.get("name") or "").casefold() == folded:
            return peer
    scored = [(_score(name or "", str(peer.get("name") or "")), peer) for peer in usable]
    scored = [item for item in scored if item[0] >= 40]
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


def _online_for_ip(ip: str, peers: List[Dict[str, Any]]) -> Optional[bool]:
    for peer in peers:
        if isinstance(peer, dict) and _ipv4(peer.get("ip")) == ip:
            return bool(peer.get("online"))
    return None


def current_peers() -> List[Dict[str, Any]]:
    try:
        from energiegemeinschaft_mesh import tailscale_snapshot

        snap = tailscale_snapshot()
    except Exception:
        return []
    peers = snap.get("peers") if isinstance(snap, dict) else None
    return [peer for peer in peers if isinstance(peer, dict)] if isinstance(peers, list) else []


def resolve_row(row: Dict[str, Any], peers: List[Dict[str, Any]], store: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    ident = str(row.get("id") or "")
    saved = (store.get("devices") or {}).get(ident) or {}
    if not isinstance(saved, dict):
        saved = {}
    manual_ip = _ipv4(saved.get("ip") or "")
    user = _user(saved.get("ssh_user") or "") or DEFAULT_SSH_USER
    port = _port(saved.get("vnc_port"))
    if port is None:
        port = DEFAULT_VNC_PORT
    peer = match_peer(str(row.get("name") or ""), peers)
    if manual_ip:
        item["ip"] = manual_ip
        item["ip_source"] = "manuell"
        item["online"] = _online_for_ip(manual_ip, peers)
    elif peer:
        item["ip"] = _ipv4(peer.get("ip"))
        item["ip_source"] = "tailscale"
        item["online"] = bool(peer.get("online"))
    else:
        item["ip"] = ""
        item["ip_source"] = ""
        item["online"] = None
    item["ssh_user"] = user
    item["vnc_port"] = port
    item["has_ssh_password"] = bool(str(saved.get("ssh_password") or "").strip())
    item["id"] = ident
    return item


def _stored_password(device_id: str, path: Optional[Path] = None) -> str:
    ident = str(device_id or "")
    if not ident:
        return ""
    saved = (load_store(path).get("devices") or {}).get(ident) or {}
    if not isinstance(saved, dict):
        return ""
    return str(saved.get("ssh_password") or "")


def enrich(
    rows: List[Dict[str, Any]],
    peers: Optional[List[Dict[str, Any]]] = None,
    store: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    peer_rows = current_peers() if peers is None else peers
    saved = load_store() if store is None else store
    return [resolve_row(row, peer_rows, saved) for row in rows if isinstance(row, dict)]


def direct_alias(device_id: str) -> str:
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:16]
    return "fleet-" + digest


def hop_alias(device_id: str, via_alias: str) -> str:
    digest = hashlib.sha256(f"{device_id}\n{via_alias}".encode("utf-8")).hexdigest()[:16]
    return "fleet-" + digest


def vnc_alias(device_id: str) -> str:
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:16]
    return "vnc-" + digest


def _route(path: List[str]) -> str:
    if len(path) <= 1:
        return "direkt"
    return "über " + " → ".join(path[:-1])


def public_session(session: Dict[str, Any]) -> Dict[str, Any]:
    path = [str(part) for part in session.get("path") or []]
    return {
        "alias": session.get("alias") or "",
        "id": session.get("id") or "",
        "name": session.get("name") or "",
        "ip": session.get("ip") or "",
        "kind": session.get("kind") or "",
        "route": _route(path),
        "via_alias": session.get("via_alias") or "",
        "via_id": session.get("via_id") or "",
        "opened_at": session.get("opened_at") or "",
    }


def _config_file(work: Path) -> Path:
    return work / "config"


def _socket_path(alias: str, work: Path) -> Path:
    return work / f"{alias}.sock"


def _quote_config(value: str) -> str:
    if re.search(r"[\s#\"]", value):
        return '"' + value.replace('"', "") + '"'
    return value


def render_ssh_config(rows: List[Dict[str, Any]], sessions: List[Dict[str, Any]], work: Path) -> str:
    identity = str(fleet_key_paths(work)[0])
    lines = [
        "Host fleet-*",
        "  ServerAliveInterval 30",
        "  ServerAliveCountMax 3",
        "  ConnectTimeout 8",
        "  StrictHostKeyChecking accept-new",
        "  BatchMode yes",
        "  IdentitiesOnly yes",
        f"  IdentityFile {_quote_config(identity)}",
        "  ControlMaster auto",
        "  ControlPersist 30m",
        "",
    ]
    seen = set()
    for row in rows:
        ip = _ipv4(row.get("ip"))
        ident = str(row.get("id") or "")
        if not ip or not ident:
            continue
        alias = direct_alias(ident)
        if alias in seen:
            continue
        seen.add(alias)
        lines.extend(_host_block(alias, ip, _user(row.get("ssh_user")) or DEFAULT_SSH_USER, work))
    for session in sessions:
        if session.get("kind") != "ssh":
            continue
        alias = str(session.get("alias") or "")
        if not _ALIAS_RE.fullmatch(alias) or alias in seen:
            continue
        ip = _ipv4(session.get("ip"))
        if not ip:
            continue
        via = str(session.get("via_alias") or "")
        if via and not _ALIAS_RE.fullmatch(via):
            continue
        seen.add(alias)
        lines.extend(
            _host_block(
                alias,
                ip,
                _user(session.get("user")) or DEFAULT_SSH_USER,
                work,
                via=via,
            )
        )
    return "\n".join(lines) + "\n"


def _host_block(alias: str, ip: str, user: str, work: Path, via: str = "") -> List[str]:
    lines = [
        f"Host {alias}",
        f"  HostName {ip}",
        f"  User {user}",
        f"  ControlPath {_quote_config(str(_socket_path(alias, work)))}",
    ]
    if via:
        lines.append(f"  ProxyJump {via}")
    lines.append("")
    return lines


def write_ssh_config(rows: List[Dict[str, Any]], sessions: List[Dict[str, Any]], work: Optional[Path] = None) -> Path:
    directory = Path(work or socket_dir())
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    ensure_fleet_key(directory)
    target = _config_file(directory)
    target.write_text(render_ssh_config(rows, sessions, directory), encoding="utf-8")
    os.chmod(target, 0o600)
    return target


def _run(args: List[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _ssh_base(work: Path) -> List[str]:
    return ["ssh", "-F", str(_config_file(work))]


def _auth_denied(detail: str) -> bool:
    low = (detail or "").casefold()
    return "permission denied" in low


def _run_ssh_password(args: List[str], password: str, timeout: float = 20) -> subprocess.CompletedProcess:
    """SSH mit Passwort über SSH_ASKPASS, ohne TTY."""
    folder = Path(tempfile.mkdtemp(prefix="fleet-askpass-"))
    ask = folder / "askpass"
    ask.write_text("#!/bin/sh\nprintf '%s\\n' \"$FLEET_SSH_PASS\"\n", encoding="utf-8")
    os.chmod(ask, 0o700)
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"
    env["SSH_ASKPASS"] = str(ask)
    env["SSH_ASKPASS_REQUIRE"] = "force"
    env["FLEET_SSH_PASS"] = password
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    finally:
        try:
            ask.unlink(missing_ok=True)
            folder.rmdir()
        except OSError:
            pass


def push_fleet_pubkey(
    alias: str,
    work: Optional[Path] = None,
    password: str = "",
    runner: Optional[Callable] = None,
) -> None:
    """Öffentlichen Flottenschlüssel auf der Gegenstelle in authorized_keys hinterlegen."""
    if not _ALIAS_RE.fullmatch(alias):
        return
    directory = Path(work or socket_dir())
    try:
        key_line = fleet_public_key(directory)
    except FernError:
        return
    if not key_line:
        return
    remote = (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
        f"grep -qxF {shlex.quote(key_line)} ~/.ssh/authorized_keys || "
        f"printf '%s\\n' {shlex.quote(key_line)} >> ~/.ssh/authorized_keys"
    )
    args = _ssh_base(directory) + ["-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1", alias, remote]
    try:
        if password:
            _run_ssh_password(args, password, 20)
        else:
            (runner or _run)(args, 20)
    except (OSError, subprocess.TimeoutExpired):
        return


def normalize_public_key(raw: str) -> str:
    """Eine Zeile eines öffentlichen SSH-Schlüssels, ohne Shell-Sonderzeichen."""
    text = str(raw or "").strip()
    if not text:
        raise FernError("Öffentlicher SSH-Schlüssel fehlt.")
    if "PRIVATE KEY" in text.upper():
        raise FernError("Das ist ein privater Schlüssel. Bitte den öffentlichen Schlüssel eintragen.")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if len(lines) != 1:
        raise FernError("Bitte genau einen öffentlichen SSH-Schlüssel eintragen.")
    parts = lines[0].split()
    if len(parts) < 2 or parts[0] not in _PUBKEY_TYPES:
        raise FernError("Das ist kein öffentlicher SSH-Schlüssel.")
    blob = parts[1]
    if not _PUBKEY_BLOB_RE.fullmatch(blob) or not 40 <= len(blob) <= 4000:
        raise FernError("Das ist kein öffentlicher SSH-Schlüssel.")
    comment = " ".join(parts[2:])
    if comment and not _PUBKEY_COMMENT_RE.fullmatch(comment):
        raise FernError("Der Kommentar im Schlüssel enthält ungültige Zeichen.")
    return parts[0] + " " + blob + ((" " + comment) if comment else "")


def _authorized_keys_path(user: str) -> str:
    if user == DEFAULT_SSH_USER:
        return "/home/piminer/.ssh/authorized_keys"
    return "~/.ssh/authorized_keys"


def _authorized_keys_command(key_line: str, user: str) -> str:
    path = _authorized_keys_path(user)
    folder = path.rsplit("/", 1)[0]
    quoted = shlex.quote(key_line)
    return (
        f"mkdir -p {folder} && chmod 700 {folder} && "
        f"touch {path} && chmod 600 {path} && "
        f"grep -qxF {quoted} {path} || printf '%s\\n' {quoted} >> {path}"
    )


def _prepare_ssh_alias(
    row: Dict[str, Any],
    via_alias: str,
    rows: Optional[List[Dict[str, Any]]],
    directory: Path,
    runner: Callable,
) -> Tuple[str, str]:
    ident = str(row.get("id") or "")
    ip = _ipv4(row.get("ip"))
    if not ident:
        raise FernError("Unbekannte Steuerung.")
    if not ip:
        raise FernError("Adresse fehlt.")
    user = _user(row.get("ssh_user")) or DEFAULT_SSH_USER
    via = str(via_alias or "").strip()
    known = _session_snapshot()
    if via:
        if not _ALIAS_RE.fullmatch(via):
            raise FernError("Sprunghost ist nicht verbunden.")
        with _LOCK:
            via_session = dict(_SESSIONS[via]) if via in _SESSIONS else None
        if not via_session or via_session.get("kind") != "ssh":
            raise FernError("Sprunghost ist nicht verbunden.")
        if via_session.get("id") == ident or ident in (via_session.get("path_ids") or []):
            raise FernError("Diese Steuerung ist schon Teil des Sprungs.")
        if not master_open(via, directory, runner):
            raise FernError("Sprunghost ist nicht verbunden.")
        alias = hop_alias(ident, via)
        known.append(
            {
                "alias": alias,
                "id": ident,
                "kind": "ssh",
                "ip": ip,
                "user": user,
                "via_alias": via,
            }
        )
    else:
        alias = direct_alias(ident)
    write_ssh_config(rows or [row], known, directory)
    return alias, user


def install_authorized_key(
    row: Dict[str, Any],
    public_key: str = "",
    password: str = "",
    via_alias: str = "",
    rows: Optional[List[Dict[str, Any]]] = None,
    work: Optional[Path] = None,
    runner: Optional[Callable] = None,
) -> List[str]:
    """Eingegebenen Schlüssel und den Flottenschlüssel in authorized_keys der Gegenstelle schreiben."""
    directory = Path(work or socket_dir())
    run = runner or _run
    fleet_key = normalize_public_key(fleet_public_key(directory))
    entered = str(public_key or "").strip()
    keys = [fleet_key]
    if entered:
        chosen = normalize_public_key(entered)
        if chosen != fleet_key:
            keys.insert(0, chosen)
    secret = str(password or "").strip() or _stored_password(str(row.get("id") or ""))
    alias, user = _prepare_ssh_alias(row, via_alias, rows, directory, run)
    remote = " && ".join(_authorized_keys_command(key, user) for key in keys)
    args = _ssh_base(directory) + [
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "BatchMode=no" if secret else "BatchMode=yes",
        "-o",
        "NumberOfPasswordPrompts=1",
    ]
    if secret:
        args.extend(["-o", "PreferredAuthentications=password,publickey"])
    args.extend([alias, remote])
    try:
        if secret and runner is None:
            proc = _run_ssh_password(args, secret, 25)
        else:
            proc = run(args, 25)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FernError("SSH-Verbindung fehlgeschlagen.") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "Schlüssel konnte nicht eingetragen werden.").strip()
        if _auth_denied(detail):
            raise FernError(
                "SSH nicht erreichbar. Passwort oder einen bereits hinterlegten Schlüssel eingeben, "
                "damit der öffentliche Schlüssel auf dem Gerät gespeichert werden kann.",
                need_password=True,
            )
        raise FernError(detail[:400] or "Schlüssel konnte nicht eingetragen werden.")
    return keys


def master_open(alias: str, work: Optional[Path] = None, runner: Optional[Callable] = None) -> bool:
    if not _ALIAS_RE.fullmatch(alias):
        return False
    directory = Path(work or socket_dir())
    if not _config_file(directory).is_file():
        return False
    run = runner or _run
    try:
        proc = run(_ssh_base(directory) + ["-O", "check", alias], 8)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _session_snapshot() -> List[Dict[str, Any]]:
    with _LOCK:
        return [dict(item) for item in _SESSIONS.values()]


def open_ssh(
    row: Dict[str, Any],
    via_alias: str = "",
    rows: Optional[List[Dict[str, Any]]] = None,
    work: Optional[Path] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Master öffnen, optional über den Alias einer schon offenen Session."""
    ident = str(row.get("id") or "")
    ip = _ipv4(row.get("ip"))
    if not ident:
        raise FernError("Unbekannte Steuerung.")
    if not ip:
        raise FernError("Adresse fehlt.")
    user = _user(row.get("ssh_user")) or DEFAULT_SSH_USER
    name = str(row.get("name") or ident)
    via = via_alias.strip()
    directory = Path(work or socket_dir())
    run = runner or _run
    via_session: Optional[Dict[str, Any]] = None
    if via:
        if not _ALIAS_RE.fullmatch(via):
            raise FernError("Sprunghost ist nicht verbunden.")
        with _LOCK:
            via_session = dict(_SESSIONS[via]) if via in _SESSIONS else None
        if not via_session or via_session.get("kind") != "ssh":
            raise FernError("Sprunghost ist nicht verbunden.")
        if via_session.get("id") == ident or ident in (via_session.get("path_ids") or []):
            raise FernError("Diese Steuerung ist schon Teil des Sprungs.")
        if not master_open(via, directory, run):
            raise FernError("Sprunghost ist nicht verbunden.")
        alias = hop_alias(ident, via)
        path = list(via_session.get("path") or []) + [name]
        path_ids = list(via_session.get("path_ids") or []) + [ident]
    else:
        alias = direct_alias(ident)
        path = [name]
        path_ids = [ident]
    with _LOCK:
        existing = dict(_SESSIONS[alias]) if alias in _SESSIONS else None
    if existing and existing.get("kind") == "ssh" and master_open(alias, directory, run):
        return public_session(existing)
    record = {
        "alias": alias,
        "id": ident,
        "name": name,
        "ip": ip,
        "user": user,
        "kind": "ssh",
        "via_alias": via,
        "via_id": (via_session or {}).get("id") or "",
        "path": path,
        "path_ids": path_ids,
        "opened_at": _now(),
    }
    known = _session_snapshot()
    known.append(record)
    write_ssh_config(rows or [row], known, directory)
    password = str(row.get("ssh_password") or "").strip() or _stored_password(ident)
    used_password = False
    try:
        proc = run(_ssh_base(directory) + ["-fN", alias], 20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FernError("SSH-Verbindung fehlgeschlagen.") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "SSH-Verbindung fehlgeschlagen.").strip()
        if _auth_denied(detail) and password:
            pass_args = _ssh_base(directory) + [
                "-o",
                "BatchMode=no",
                "-o",
                "NumberOfPasswordPrompts=1",
                "-o",
                "PreferredAuthentications=password,publickey",
                "-fN",
                alias,
            ]
            try:
                if runner is None:
                    proc = _run_ssh_password(pass_args, password, 20)
                else:
                    proc = run(pass_args, 20)
                used_password = True
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise FernError("SSH-Verbindung fehlgeschlagen.") from exc
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or detail).strip()
                raise FernError(
                    "SSH-Passwort abgelehnt. Bitte das Passwort dieser Steuerung erneut eingeben.",
                    need_password=True,
                )
        elif _auth_denied(detail):
            raise FernError(
                "SSH-Schlüssel wird abgelehnt. Bitte das Passwort dieser Steuerung eingeben. "
                "Danach wird der Flottenschlüssel auf dem Gerät hinterlegt.",
                need_password=True,
            )
        else:
            raise FernError(detail[:400] or "SSH-Verbindung fehlgeschlagen.")
    if used_password and password and runner is None:
        push_fleet_pubkey(alias, directory, password)
    with _LOCK:
        _SESSIONS[alias] = record
    return public_session(record)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def list_sessions(work: Optional[Path] = None, runner: Optional[Callable] = None) -> List[Dict[str, Any]]:
    directory = Path(work or socket_dir())
    run = runner or _run
    with _LOCK:
        items = list(_SESSIONS.items())
    stale: List[str] = []
    live: List[Dict[str, Any]] = []
    for alias, session in items:
        kind = session.get("kind")
        if kind == "ssh":
            alive = master_open(alias, directory, run)
        elif kind == "vnc":
            alive = _pid_alive(int(session.get("pid") or 0))
        else:
            alive = False
        if alive:
            live.append(public_session(session))
        else:
            stale.append(alias)
    if stale:
        with _LOCK:
            for alias in stale:
                _SESSIONS.pop(alias, None)
    live.sort(key=lambda item: (str(item.get("opened_at") or ""), str(item.get("name") or "")))
    return live


def close_session(alias: str, work: Optional[Path] = None, runner: Optional[Callable] = None) -> None:
    directory = Path(work or socket_dir())
    run = runner or _run
    with _LOCK:
        session = dict(_SESSIONS.get(alias) or {})
    if not session:
        raise FernError("Keine solche Verbindung.")
    if session.get("kind") == "ssh" and _ALIAS_RE.fullmatch(alias):
        try:
            run(_ssh_base(directory) + ["-O", "exit", alias], 8)
        except (OSError, subprocess.TimeoutExpired):
            pass
        with _LOCK:
            terms = [term for term in _TERMINALS.values() if term.alias == alias]
        for term in terms:
            term.close()
            with _LOCK:
                _TERMINALS.pop(term.term_id, None)
    elif session.get("kind") == "vnc":
        pid = int(session.get("pid") or 0)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    with _LOCK:
        _SESSIONS.pop(alias, None)


def _desktop_env() -> Dict[str, str]:
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"
    auth = Path.home() / ".Xauthority"
    if not env.get("XAUTHORITY") and auth.is_file():
        env["XAUTHORITY"] = str(auth)
    return env


def launch_local_terminal(session: Dict[str, Any], work: Optional[Path] = None) -> None:
    alias = str(session.get("alias") or "")
    if not _ALIAS_RE.fullmatch(alias):
        raise FernError("Keine SSH-Verbindung.")
    if not shutil.which("lxterminal"):
        raise FernError("lxterminal fehlt auf dieser Steuerung.")
    directory = Path(work or socket_dir())
    title = ("SSH " + str(session.get("name") or "Steuerung"))[:80]
    inner = (
        "ssh -F "
        + shlex.quote(str(_config_file(directory)))
        + " "
        + shlex.quote(alias)
        + "; echo; read -p 'Fenster schließen mit Enter...'"
    )
    try:
        subprocess.Popen(
            ["lxterminal", "--no-remote", "--title", title, "-e", "bash", "-c", inner],
            env=_desktop_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise FernError("Terminal auf diesem Pi konnte nicht geöffnet werden.") from exc


def find_viewer() -> str:
    for candidate in _VIEWERS:
        if "/" in candidate:
            if os.access(candidate, os.X_OK):
                return candidate
            continue
        found = shutil.which(candidate)
        if found:
            return found
    return ""


def launch_vnc(row: Dict[str, Any], viewer: Optional[str] = None) -> Dict[str, Any]:
    ident = str(row.get("id") or "")
    ip = _ipv4(row.get("ip"))
    if not ident:
        raise FernError("Unbekannte Steuerung.")
    if not ip:
        raise FernError("Adresse fehlt.")
    port = _port(row.get("vnc_port")) or DEFAULT_VNC_PORT
    binary = viewer if viewer is not None else find_viewer()
    if not binary:
        raise FernError("RealVNC Viewer (vncviewer) ist auf dieser Steuerung nicht installiert.")
    alias = vnc_alias(ident)
    with _LOCK:
        existing = dict(_SESSIONS[alias]) if alias in _SESSIONS else None
    if existing and _pid_alive(int(existing.get("pid") or 0)):
        return public_session(existing)
    name = str(row.get("name") or ident)
    try:
        proc = subprocess.Popen(
            [binary, f"{ip}::{port}"],
            env=_desktop_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise FernError("RealVNC konnte nicht gestartet werden.") from exc
    record = {
        "alias": alias,
        "id": ident,
        "name": name,
        "ip": ip,
        "user": "",
        "kind": "vnc",
        "via_alias": "",
        "via_id": "",
        "path": [name],
        "path_ids": [ident],
        "opened_at": _now(),
        "pid": proc.pid,
    }
    with _LOCK:
        _SESSIONS[alias] = record
    return public_session(record)


class Terminal:
    def __init__(self, alias: str, pid: int, fd: int) -> None:
        self.term_id = os.urandom(16).hex()
        self.alias = alias
        self.pid = pid
        self.fd = fd
        self.closed = False
        self._lock = threading.Lock()

    def resize(self, cols: int, rows: int) -> None:
        if self.closed or self.fd < 0:
            return
        cols = max(20, min(int(cols), 300))
        rows = max(5, min(int(rows), 80))
        try:
            import fcntl
            import termios

            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except (OSError, ImportError, ValueError):
            return

    def write(self, data: bytes) -> None:
        with self._lock:
            if self.closed or self.fd < 0 or not data:
                return
            os.write(self.fd, data)

    def read(self, timeout: float = 0.4) -> bytes:
        if self.closed or self.fd < 0:
            return b""
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
        except (ValueError, OSError):
            return b""
        if not ready:
            return b""
        try:
            return os.read(self.fd, 4096)
        except OSError:
            self.closed = True
            return b""

    def exited(self) -> bool:
        if self.pid <= 0:
            return True
        try:
            pid, _status = os.waitpid(self.pid, os.WNOHANG)
        except OSError:
            self.pid = 0
            return True
        if pid == 0:
            return False
        self.pid = 0
        return True

    def close(self) -> None:
        with self._lock:
            if self.closed and self.fd < 0 and self.pid <= 0:
                return
            self.closed = True
            pid = self.pid
            fd = self.fd
            self.pid = 0
            self.fd = -1
        if pid > 0:
            try:
                os.kill(pid, signal.SIGHUP)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def open_terminal(alias: str, work: Optional[Path] = None) -> str:
    if not _ALIAS_RE.fullmatch(alias):
        raise FernError("Keine SSH-Verbindung.")
    with _LOCK:
        session = _SESSIONS.get(alias)
        if not session or session.get("kind") != "ssh":
            raise FernError("Keine SSH-Verbindung.")
    directory = Path(work or socket_dir())
    config = _config_file(directory)
    if not config.is_file():
        raise FernError("SSH-Konfiguration fehlt.")
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execvp("ssh", ["ssh", "-F", str(config), "-tt", alias])
        finally:
            os._exit(127)
    term = Terminal(alias, pid, fd)
    term.resize(100, 24)
    with _LOCK:
        _TERMINALS[term.term_id] = term
    return term.term_id


def terminal_for(term_id: str) -> Optional[Terminal]:
    if not _TERM_RE.fullmatch(term_id or ""):
        return None
    with _LOCK:
        return _TERMINALS.get(term_id)


def close_terminal(term_id: str) -> None:
    with _LOCK:
        term = _TERMINALS.pop(term_id, None)
    if term:
        term.close()


def write_terminal(term_id: str, data: str) -> None:
    term = terminal_for(term_id)
    if term is None or term.closed:
        raise FernError("Terminal ist nicht offen.")
    raw = data.encode("utf-8", errors="replace")
    if len(raw) > 8192:
        raise FernError("Eingabe ist zu lang.")
    term.write(raw)


def resize_terminal(term_id: str, cols: Any, rows: Any) -> None:
    term = terminal_for(term_id)
    if term is None or term.closed:
        raise FernError("Terminal ist nicht offen.")
    try:
        term.resize(int(cols), int(rows))
    except (TypeError, ValueError) as exc:
        raise FernError("Terminalgröße ist ungültig.") from exc


def iter_terminal(term_id: str) -> Iterator[bytes]:
    term = terminal_for(term_id)
    if term is None:
        return
    try:
        while not term.closed:
            data = term.read()
            if data:
                yield data
            elif term.exited():
                break
    finally:
        close_terminal(term_id)

