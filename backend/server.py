#!/usr/bin/env python3
"""SI Switch Backend - Kiro Crew app backend.

Switches Kiro Crew's agent ACP backend - the ``agent`` block of
``~/.kiro/crew/config.json`` - between four presets:

  * ``kiro-default``   the stock Kiro backend (``member_acp_backend: "kas"``)
  * ``claude-local``   Claude Code harness -> local inference (ninfer)
  * ``claude-aws``     Claude Code harness -> AWS Bedrock
  * ``opencode-zen``   Claude Code harness -> OpenCode Zen gateway

The Kiro Crew gateway reverse-proxies ``/apps/si-switch-backend/api/*`` to
this server; the UI talks to the gateway, and the gateway signs every proxied
request with an HMAC. This backend is a plain, dependency-free
``http.server`` (stdlib only).

Endpoints (as seen by the gateway, which prepends /api/):
  GET    /health            open liveness probe (must stay unauthenticated)
  GET    /api/state         current agent block, detected preset, health checks
  GET    /api/presets       preset definitions (options + env shapes)
  POST   /api/preview       {preset, options} -> dry-run diff, nothing written
  POST   /api/apply         {preset, options} -> atomic write + backup
  GET    /api/backups       list of app-made backups
  POST   /api/restore       {backup_id} -> restore config (+ claude settings)
  GET    /api/zen-key       {present} (never returns the key itself)
  POST   /api/zen-key       {key} -> store + inject into ~/.claude/settings.json
  DELETE /api/zen-key       remove stored key + drop it from claude settings

Safety model
------------
* Every write to ``config.json`` goes through the SAME sidecar advisory lock
  (``config.json.lock``) Kiro Crew's own writers use, so we can never
  interleave with the gateway's read-modify-write.
* A timestamped backup of every touched file lands in the app's data
  directory (``data/backups/``) BEFORE the write, indexed in
  ``data/backups/index.json``; ``POST /api/restore`` rolls back.
* Writes are atomic: temp file + fsync + rename, permission bits preserved.
* ``agent.env`` names are validated against Kiro Crew's own policy (denied
  prefixes/suffixes, credential-looking names) so a refused entry can never
  be written and then silently dropped at load.
* The OpenCode Zen API key is a credential: Kiro Crew refuses
  credential-looking names in ``agent.env`` (stored in plaintext), so the key
  lives in the app's data dir (mode 0600) and is injected into the Claude
  CLI's own ``~/.claude/settings.json`` ``env`` block instead.
* The gateway hot-reloads ``config.json`` on a ~2 s fingerprint poll, so a
  switch takes effect without a gateway restart.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "si-switch-backend"
APP_VERSION = "0.1.0"

# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

CREW_HOME = Path(
    os.environ.get("KIROCREW_HOME")
    or (Path.home() / ".kiro" / "crew")
)
CONFIG_PATH = CREW_HOME / "config.json"
CONFIG_LOCK = CREW_HOME / "config.json.lock"
LOCAL_OVERLAY = CREW_HOME / "config.local.json"
PROVIDER_MODELS = CREW_HOME / "provider_models.json"
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"

DATA_DIR = CREW_HOME / "apps" / APP_NAME / "data"
BACKUP_DIR = DATA_DIR / "backups"
ZEN_KEY_FILE = DATA_DIR / "zen.json"

# ---------------------------------------------------------------------------
# Preset definitions
# ---------------------------------------------------------------------------

ZEN_BASE_URL = "https://opencode.ai/zen"

ZEN_FREE_MODELS = [
    "big-pickle",
    "deepseek-v4-flash-free",
    "mimo-v2.5-free",
    "qwen3.6-plus-free",
    "minimax-m3-free",
    "nemotron-3-ultra-free",
    "north-mini-code-free",
]
ZEN_PAID_MODELS = [
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-opus-4-6",
    "claude-haiku-4-5",
    "qwen3.7-max",
    "qwen3.6-plus",
]

DEFAULTS = {
    "ninfer_url": "http://127.0.0.1:1234",
    "local_model": "qwen/qwen3.8-27b",
    "aws_region": "us-east-1",
    "aws_profile": "default",
    "bedrock_model": "anthropic.claude-sonnet-4-5-20250929-v1:0",
    "zen_model": "big-pickle",
}

PRESETS = {
    "kiro-default": {
        "title": "Kiro default",
        "summary": "Stock Kiro backend. No Claude Code harness, no custom env.",
        "agent": {
            "provider": "acp",
            "acp_backend": "",
            "member_acp_backend": "kas",
        },
        "env": {},
        "options": [],
    },
    "claude-local": {
        "title": "Claude Code + local inference",
        "summary": "Claude Code harness pointed at a local OpenAI-compatible "
        "inference server (ninfer). No API key needed.",
        "agent": {
            "provider": "acp",
            "acp_backend": "claude",
            "member_acp_backend": "claude",
        },
        "options": ["base_url", "model"],
    },
    "claude-aws": {
        "title": "Claude Code + AWS Bedrock",
        "summary": "Claude Code harness in Bedrock mode. Credentials come "
        "from your ~/.aws (profile); only region/profile/model are written.",
        "agent": {
            "provider": "acp",
            "acp_backend": "claude",
            "member_acp_backend": "claude",
        },
        "options": ["region", "profile", "model"],
    },
    "opencode-zen": {
        "title": "Claude Code + OpenCode Zen",
        "summary": "Claude Code harness pointed at the OpenCode Zen gateway "
        "(free + paid models). The Zen API key is stored in the app data dir "
        "and injected into the Claude CLI's own settings file, because Kiro "
        "Crew refuses credential-looking names in agent.env.",
        "agent": {
            "provider": "acp",
            "acp_backend": "claude",
            "member_acp_backend": "claude",
        },
        "options": ["model", "key"],
    },
}

# ---------------------------------------------------------------------------
# agent.env name policy (mirrors kiro_crew.config.sections_agent_env so a
# refused name is caught BEFORE we write, not dropped at gateway load)
# ---------------------------------------------------------------------------

ENV_NAME_GRAMMAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ENV_DENIED_PREFIXES = (
    "KIROCREW_", "KIRO_", "DSH_", "OPENCODE_", "MIMOCODE_",
    "LD_", "DYLD_", "PYTHON", "SYSTEMD_", "GIT_", "SSH_", "BASH",
    "PERL", "RUBY", "GEM_", "LUA_", "LESS", "OPENSSL_", "XDG_",
    "COR_", "CORECLR_", "KRB5",
)
ENV_DENIED_SUFFIXES = (
    "PATH", "LIB", "LIBS", "MODULE", "MODULES", "OPT", "OPTS", "OPTIONS",
    "FLAGS", "_PRELOAD", "COMMAND", "SHELL", "EXECUTABLE", "EDITOR",
    "PAGER", "ASKPASS", "BROWSER", "_RSH", "WRAPPER", "RUNNER",
    "CONFIG", "CONFIG_DIR", "CONFIG_FILE", "CONFIG_HOME",
)
ENV_CREDENTIAL_RE = re.compile(
    r"(?:^|_)[A-Z0-9]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)S?[0-9]*(?:_|\Z)",
    re.IGNORECASE,
)


def env_name_refusal(name: str) -> str | None:
    """Why agent.env would refuse *name*, or None when accepted."""
    if not ENV_NAME_GRAMMAR.fullmatch(name):
        return "not an environment-variable name"
    upper = name.upper()
    if upper.startswith(ENV_DENIED_PREFIXES):
        return "name is in a reserved namespace (Kiro Crew/sandbox owns it)"
    if upper.endswith(ENV_DENIED_SUFFIXES):
        return "name can make a tool load code or config it did not name"
    if ENV_CREDENTIAL_RE.search(name):
        return "name looks like a credential; agent.env is plaintext"
    return None


# ---------------------------------------------------------------------------
# Platform sidecar lock (interops with the gateway's own msvcrt/flock lock)
# ---------------------------------------------------------------------------

if os.name == "nt":
    import msvcrt

    def _lock_try(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

else:
    import fcntl

    def _lock_try(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class LockBusy(Exception):
    pass


def acquire_sidecar_lock(lock_path: Path, timeout: float = 20.0) -> int:
    """Acquire the sidecar advisory lock, bounded. Returns the fd to close."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    while True:
        try:
            _lock_try(fd)
            return fd
        except (OSError, BlockingIOError):
            if time.monotonic() >= deadline:
                os.close(fd)
                raise LockBusy(
                    f"config writer holds {lock_path.name} (tried {timeout:.0f}s); "
                    "try again in a moment"
                )
            time.sleep(0.15)


# ---------------------------------------------------------------------------
# Atomic file plumbing
# ---------------------------------------------------------------------------

def atomic_write(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically (tmp + fsync + rename), preserving mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_json(path: Path, doc: dict) -> None:
    atomic_write(path, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def _backup_index_path() -> Path:
    return BACKUP_DIR / "index.json"


def _read_index() -> list:
    idx = read_json(_backup_index_path())
    return idx if isinstance(idx, list) else []


def make_backup(preset: str, touch_claude_settings: bool) -> dict:
    """Snapshot the files this write will touch. Returns the index entry."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Two switches in the same second must not clobber each other's
    # snapshots: keep the id (and therefore the .bak filenames) unique.
    idx = _read_index()
    used = {e.get("id") for e in idx}
    entry_id, n = ts, 2
    while entry_id in used:
        entry_id = f"{ts}-{n}"
        n += 1
    entry = {
        "id": entry_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "preset": preset,
        "config": None,
        "claude_settings": None,
        "sizes": {},
    }
    if CONFIG_PATH.exists():
        name = f"config.json-{entry_id}.bak"
        shutil.copy2(CONFIG_PATH, BACKUP_DIR / name)
        entry["config"] = name
        entry["sizes"]["config"] = CONFIG_PATH.stat().st_size
    if touch_claude_settings and CLAUDE_SETTINGS.exists():
        name = f"claude-settings.json-{entry_id}.bak"
        shutil.copy2(CLAUDE_SETTINGS, BACKUP_DIR / name)
        entry["claude_settings"] = name
        entry["sizes"]["claude_settings"] = CLAUDE_SETTINGS.stat().st_size
    idx.append(entry)
    # keep the index bounded
    write_json(_backup_index_path(), idx[-50:])
    return entry


def list_backups() -> list:
    return _read_index()[-15:][::-1]


def restore_backup(backup_id: str) -> dict:
    for entry in _read_index():
        if entry.get("id") != backup_id:
            continue
        restored = {}
        if entry.get("config"):
            src = BACKUP_DIR / entry["config"]
            lock_fd = acquire_sidecar_lock(CONFIG_LOCK)
            try:
                atomic_write(CONFIG_PATH, src.read_bytes())
            finally:
                os.close(lock_fd)
            restored["config"] = entry["config"]
        if entry.get("claude_settings"):
            src = BACKUP_DIR / entry["claude_settings"]
            atomic_write(CLAUDE_SETTINGS, src.read_bytes())
            restored["claude_settings"] = entry["claude_settings"]
        return {"ok": True, "restored": restored, "backup_id": backup_id}
    return {"ok": False, "error": f"backup {backup_id!r} not found"}


# ---------------------------------------------------------------------------
# Preset -> target state
# ---------------------------------------------------------------------------

def build_env(preset: str, options: dict) -> dict:
    """The full agent.env mapping a preset produces (empty = key removed)."""
    opts = {**{k: DEFAULTS[k] for k in (
        "ninfer_url", "local_model", "aws_region", "aws_profile",
        "bedrock_model", "zen_model")}, **{k: v for k, v in (options or {}).items() if v}}
    if preset == "kiro-default":
        return {}
    if preset == "claude-local":
        base = str(opts.get("base_url") or DEFAULTS["ninfer_url"]).rstrip("/")
        model = str(opts.get("model") or DEFAULTS["local_model"])
        return {
            "ANTHROPIC_BASE_URL": base,
            "ANTHROPIC_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
        }
    if preset == "claude-aws":
        return {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_REGION": str(opts.get("region") or DEFAULTS["aws_region"]),
            "AWS_PROFILE": str(opts.get("profile") or DEFAULTS["aws_profile"]),
            "ANTHROPIC_MODEL": str(opts.get("model") or DEFAULTS["bedrock_model"]),
        }
    if preset == "opencode-zen":
        model = str(opts.get("model") or DEFAULTS["zen_model"])
        return {
            "ANTHROPIC_BASE_URL": ZEN_BASE_URL,
            "ANTHROPIC_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
        }
    raise ValueError(f"unknown preset {preset!r}")


def validate_env(env: dict) -> list:
    """Refusals (name: reason) for entries the gateway would drop at load."""
    out = []
    for name, value in (env or {}).items():
        reason = env_name_refusal(name)
        if reason:
            out.append(f"{name}: {reason}")
        elif not isinstance(value, str) or "\x00" in value:
            out.append(f"{name}: value must be a NUL-free string")
    return out


def current_agent_block() -> dict:
    doc = read_json(CONFIG_PATH) or {}
    agent = doc.get("agent")
    return agent if isinstance(agent, dict) else {}


def detect_preset(agent: dict) -> str:
    env = agent.get("env") if isinstance(agent.get("env"), dict) else {}
    backend = agent.get("acp_backend")
    if backend == "claude":
        if str(env.get("CLAUDE_CODE_USE_BEDROCK")) == "1":
            return "claude-aws"
        base = str(env.get("ANTHROPIC_BASE_URL") or "").lower()
        if "opencode.ai/zen" in base:
            return "opencode-zen"
        if base.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
            return "claude-local"
        return "claude-custom"
    if not backend:
        return "kiro-default"
    return f"custom:{backend}"


def diff_env(old: dict, new: dict) -> dict:
    old = old or {}
    new = new or {}
    return {
        "added": {k: v for k, v in new.items() if k not in old},
        "removed": {k: v for k, v in old.items() if k not in new},
        "changed": {
            k: {"from": old[k], "to": new[k]}
            for k in new if k in old and old[k] != new[k]
        },
        "kept": {k: v for k, v in new.items() if k in old and old[k] == v},
    }


# ---------------------------------------------------------------------------
# Claude CLI settings (~/.claude/settings.json) - zen key injection
# ---------------------------------------------------------------------------

def claude_settings_env() -> dict:
    doc = read_json(CLAUDE_SETTINGS) or {}
    env = doc.get("env")
    return env if isinstance(env, dict) else {}


def store_zen_key(key: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(ZEN_KEY_FILE, json.dumps({"key": key}).encode("utf-8"))
    try:
        os.chmod(ZEN_KEY_FILE, 0o600)
    except OSError:
        pass


def load_zen_key() -> str | None:
    doc = read_json(ZEN_KEY_FILE)
    key = doc.get("key") if isinstance(doc, dict) else None
    return key if isinstance(key, str) and key else None


def drop_zen_key() -> None:
    try:
        ZEN_KEY_FILE.unlink()
    except OSError:
        pass


def inject_zen_key(key: str | None) -> bool:
    """Merge ANTHROPIC_AUTH_TOKEN into the Claude CLI settings env block."""
    doc = read_json(CLAUDE_SETTINGS) or {}
    env = doc.get("env")
    if not isinstance(env, dict):
        env = {}
    changed = False
    if key:
        if env.get("ANTHROPIC_AUTH_TOKEN") != key:
            env["ANTHROPIC_AUTH_TOKEN"] = key
            changed = True
    else:
        # Only remove the token WE stored - never touch a user-managed value.
        stored = load_zen_key()
        if stored and env.get("ANTHROPIC_AUTH_TOKEN") == stored:
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
            changed = True
    if not changed:
        return False
    doc["env"] = env
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    write_json(CLAUDE_SETTINGS, doc)
    return True


# ---------------------------------------------------------------------------
# provider_models.json - custom model registration (idempotent)
# ---------------------------------------------------------------------------

def ensure_provider_model(model: str) -> bool:
    """Register *model* under claude_code if missing. Returns True when added."""
    doc = read_json(PROVIDER_MODELS)
    if not isinstance(doc, dict):
        return False
    catalog = doc.setdefault("claude_code", [])
    if not isinstance(catalog, list):
        return False
    if model in catalog:
        return False
    catalog.append(model)
    labels = doc.setdefault("__labels__", {})
    cc_labels = labels.setdefault("claude_code", {})
    if isinstance(cc_labels, dict) and model not in cc_labels:
        cc_labels[model] = {"name": model, "description": "Custom model"}
    write_json(PROVIDER_MODELS, doc)
    return True


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

def probe_ninfer(url: str) -> dict:
    """Probe an OpenAI-compatible local server: /v1/models, else TCP connect."""
    out = {"checked": True, "url": url, "online": False, "models": [], "error": None}
    if not url:
        out["error"] = "no base URL configured"
        return out
    try:
        req = urllib.request.Request(url.rstrip("/") + "/v1/models")
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        items = data.get("data") if isinstance(data, dict) else data
        out["online"] = True
        if isinstance(items, list):
            out["models"] = [
                (m.get("id") if isinstance(m, dict) else str(m)) for m in items
            ]
    except Exception as e:  # noqa: BLE001 - report, don't crash state
        # fall back to a plain TCP connect so "port open but no /v1/models"
        # still reads as reachable
        import socket
        host = url.split("//")[-1].split("/")[0]
        if ":" in host and host.startswith("["):
            host, port = host[1:].split("]", 1)
        elif ":" in host:
            host, port = host.rsplit(":", 1)
        else:
            host, port = host, "80"
        try:
            with socket.create_connection((host, int(port)), timeout=2.5):
                out["online"] = True
                out["error"] = "port open (no /v1/models)"
        except OSError as e2:
            out["error"] = f"unreachable: {e2}"
    return out


def aws_profile_info() -> dict:
    import configparser

    home = Path.home()
    creds = home / ".aws" / "credentials"
    cfg = home / ".aws" / "config"
    profiles = set()
    # credentials: every section name IS the profile name.
    # config: "profile X" sections name X; a bare [default] implies default.
    for path, is_config in ((creds, False), (cfg, True)):
        if not path.exists():
            continue
        cp = configparser.ConfigParser()
        try:
            cp.read(str(path))
        except configparser.Error:
            continue
        for s in cp.sections():
            if is_config:
                m = re.match(r"^profile (.+)$", s)
                if m:
                    profiles.add(m.group(1))
                elif s == "default":
                    profiles.add("default")
            else:
                profiles.add(s)
    return {
        "credentials_file": creds.exists(),
        "config_file": cfg.exists(),
        "profiles": sorted(profiles),
    }


def gateway_state() -> dict:
    log = CREW_HOME / "gateway.log"
    active = False
    try:
        active = time.time() - log.stat().st_mtime < 90
    except OSError:
        pass
    return {
        "active": active,
        "lock_present": CONFIG_LOCK.exists(),
        "hot_reload": "the gateway polls config.json every ~2 s and hot-reloads; "
                     "a switch takes effect without a restart",
    }


def agent_model_state_summary() -> list:
    doc = read_json(CREW_HOME / "agent_model_state.json") or {}
    out = []
    for name, entry in doc.items():
        if isinstance(entry, dict) and entry.get("cc_model"):
            out.append({"agent": name, "cc_model": entry["cc_model"]})
    return out


def build_state() -> dict:
    agent = current_agent_block()
    env = agent.get("env") if isinstance(agent.get("env"), dict) else {}
    base_url = env.get("ANTHROPIC_BASE_URL") or DEFAULTS["ninfer_url"]
    ninfer = probe_ninfer(base_url)
    claude = shutil.which("claude")
    zen_stored = load_zen_key() is not None
    zen_in_settings = "ANTHROPIC_AUTH_TOKEN" in claude_settings_env()
    overlay = read_json(LOCAL_OVERLAY)
    overlay_agent = isinstance(overlay, dict) and isinstance(overlay.get("agent"), dict)
    return {
        "app": {"name": APP_NAME, "version": APP_VERSION},
        "paths": {
            "crew_home": str(CREW_HOME),
            "config": str(CONFIG_PATH),
            "claude_settings": str(CLAUDE_SETTINGS),
            "provider_models": str(PROVIDER_MODELS),
            "data_dir": str(DATA_DIR),
        },
        "agent": agent,
        "detected_preset": detect_preset(agent),
        "gateway": gateway_state(),
        "checks": {
            "ninfer": ninfer,
            "claude_cli": {"found": bool(claude), "path": claude},
            "aws": aws_profile_info(),
            "zen_key": {"stored": zen_stored, "in_claude_settings": zen_in_settings},
        },
        "warnings": (
            ["config.local.json carries an agent section that overlays "
             "config.json - a switch may be shadowed"]
            if overlay_agent else []
        ),
        "pinned_cc_models": agent_model_state_summary(),
        "backups": list_backups(),
    }


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def compute_target(preset: str, options: dict) -> dict:
    """The full plan for a switch: new agent block, env, side effects."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}")
    new_env = build_env(preset, options)
    refusals = validate_env(new_env)
    if refusals:
        raise ValueError("agent.env entries refused by Kiro Crew policy: "
                         + "; ".join(refusals))

    agent = dict(current_agent_block())
    for k, v in PRESETS[preset]["agent"].items():
        agent[k] = v
    if new_env:
        agent["env"] = new_env
    else:
        agent.pop("env", None)

    side_effects = []
    zen_key = None
    if preset == "opencode-zen":
        zen_key = str((options or {}).get("key") or load_zen_key() or "").strip()
        if not zen_key:
            raise ValueError(
                "OpenCode Zen needs an API key: paste it into the key field "
                "(it is stored in the app data dir, mode 0600, and injected "
                "into ~/.claude/settings.json - it never lands in config.json)"
            )
        side_effects.append(
            "inject ANTHROPIC_AUTH_TOKEN into ~/.claude/settings.json (env block)"
        )
    if preset == "claude-local":
        model = new_env.get("ANTHROPIC_MODEL", "")
        if model and ensure_will_register(model):
            side_effects.append(f"register custom model {model!r} in provider_models.json")
    if preset == "kiro-default" and load_zen_key():
        side_effects.append("drop stored OpenCode Zen key from ~/.claude/settings.json")

    return {
        "preset": preset,
        "agent": agent,
        "env": new_env,
        "zen_key": zen_key,
        "side_effects": side_effects,
    }


def ensure_will_register(model: str) -> bool:
    """Would *model* need registering in provider_models.json? (read-only)"""
    doc = read_json(PROVIDER_MODELS)
    if not isinstance(doc, dict):
        return False
    catalog = doc.get("claude_code")
    return isinstance(catalog, list) and model not in catalog


def apply_switch(preset: str, options: dict) -> dict:
    plan = compute_target(preset, options)
    old_agent = current_agent_block()
    old_env = old_agent.get("env") if isinstance(old_agent.get("env"), dict) else {}

    touch_claude = bool(plan["zen_key"]) or (
        preset == "kiro-default" and load_zen_key() is not None
    )
    entry = make_backup(preset, touch_claude_settings=touch_claude)

    # 1) config.json under the shared sidecar lock
    lock_fd = acquire_sidecar_lock(CONFIG_LOCK)
    try:
        doc = read_json(CONFIG_PATH)
        if not isinstance(doc, dict):
            doc = {}
        doc["agent"] = plan["agent"]
        atomic_write(CONFIG_PATH, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(lock_fd)

    # 2) zen key -> claude CLI settings
    if plan["zen_key"]:
        store_zen_key(plan["zen_key"])
        inject_zen_key(plan["zen_key"])
    if preset == "kiro-default" and load_zen_key() is not None:
        inject_zen_key(None)  # removes only the token we stored
        drop_zen_key()

    # 3) custom model registration
    if preset == "claude-local":
        model = plan["env"].get("ANTHROPIC_MODEL", "")
        if model:
            ensure_provider_model(model)

    return {
        "ok": True,
        "preset": preset,
        "diff": {
            "agent": {
                k: {"from": old_agent.get(k), "to": plan["agent"].get(k)}
                for k in set(old_agent) | set(plan["agent"])
                if old_agent.get(k) != plan["agent"].get(k)
            },
            "env": diff_env(old_env, plan["env"]),
        },
        "side_effects": plan["side_effects"],
        "backup": entry,
        "note": "written under the shared config lock; the gateway hot-reloads "
                "within ~2 s - no restart needed. Running agent sessions pick "
                "the new backend up at their next session start.",
    }


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "si-switch-backend/" + APP_VERSION

    def log_message(self, fmt, *args):  # keep the gateway log quiet
        pass

    # -- helpers ------------------------------------------------------------
    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            doc = json.loads(raw.decode("utf-8"))
            return doc if isinstance(doc, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _err(self, code: int, msg: str) -> None:
        self._send(code, {"ok": False, "error": msg})

    # -- routes -------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        try:
            self._get()
        except Exception as e:  # noqa: BLE001 - never drop the connection
            try:
                self._err(500, f"internal error: {e.__class__.__name__}: {e}")
            except OSError:
                pass

    def _get(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._send(200, {"ok": True, "app": APP_NAME})
        if path == "/api/state":
            return self._send(200, build_state())
        if path == "/api/presets":
            return self._send(200, {
                "presets": PRESETS,
                "defaults": DEFAULTS,
                "zen_models": {"free": ZEN_FREE_MODELS, "paid": ZEN_PAID_MODELS},
                "zen_base_url": ZEN_BASE_URL,
            })
        if path == "/api/backups":
            return self._send(200, {"backups": list_backups()})
        if path == "/api/zen-key":
            return self._send(200, {"present": load_zen_key() is not None})
        return self._err(404, f"no such route: {path}")

    def do_POST(self):  # noqa: N802
        try:
            self._post()
        except Exception as e:  # noqa: BLE001 - never drop the connection
            try:
                self._err(500, f"internal error: {e.__class__.__name__}: {e}")
            except OSError:
                pass

    def _post(self) -> None:
        path = self.path.split("?", 1)[0]
        body = self._body()
        if path == "/api/preview":
            preset = body.get("preset")
            try:
                plan = compute_target(preset, body.get("options") or {})
            except ValueError as e:
                return self._err(400, str(e))
            old_agent = current_agent_block()
            old_env = old_agent.get("env") if isinstance(old_agent.get("env"), dict) else {}
            return self._send(200, {
                "ok": True,
                "preset": preset,
                "agent": plan["agent"],
                "diff": {
                    "agent": {
                        k: {"from": old_agent.get(k), "to": plan["agent"].get(k)}
                        for k in set(old_agent) | set(plan["agent"])
                        if old_agent.get(k) != plan["agent"].get(k)
                    },
                    "env": diff_env(old_env, plan["env"]),
                },
                "side_effects": plan["side_effects"],
            })
        if path == "/api/apply":
            preset = body.get("preset")
            if not preset:
                return self._err(400, "preset is required")
            try:
                return self._send(200, apply_switch(preset, body.get("options") or {}))
            except LockBusy as e:
                return self._err(409, str(e))
            except ValueError as e:
                return self._err(400, str(e))
            except OSError as e:
                return self._err(500, f"write failed: {e}")
        if path == "/api/restore":
            bid = body.get("backup_id")
            if not bid:
                return self._err(400, "backup_id is required")
            try:
                return self._send(200, restore_backup(bid))
            except LockBusy as e:
                return self._err(409, str(e))
            except OSError as e:
                return self._err(500, f"restore failed: {e}")
        if path == "/api/zen-key":
            key = str(body.get("key") or "").strip()
            if not key:
                return self._err(400, "key is required")
            store_zen_key(key)
            inject_zen_key(key)
            return self._send(200, {"ok": True, "injected": True})
        return self._err(404, f"no such route: {path}")

    def do_DELETE(self):  # noqa: N802
        try:
            self._delete()
        except Exception as e:  # noqa: BLE001 - never drop the connection
            try:
                self._err(500, f"internal error: {e.__class__.__name__}: {e}")
            except OSError:
                pass

    def _delete(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/zen-key":
            if load_zen_key() is None:
                return self._send(200, {"ok": True, "was_present": False})
            inject_zen_key(None)
            drop_zen_key()
            return self._send(200, {"ok": True, "was_present": True})
        return self._err(404, f"no such route: {path}")


def main() -> None:
    port = int(os.environ.get("PORT") or "9150")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"{APP_NAME} v{APP_VERSION} listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
