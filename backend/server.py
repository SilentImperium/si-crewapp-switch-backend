#!/usr/bin/env python3
"""SI Switch Backend - Kiro Crew app backend.

Switches Kiro Crew's agent ACP backend - the ``agent`` block of
``~/.kiro/crew/config.json`` - between four presets:

  * ``kiro-default``   the stock Kiro backend (``member_acp_backend: "kas"``)
  * ``claude-local``   Claude Code harness -> local inference (ninfer)
  * ``claude-aws``     Claude Code harness -> AWS Bedrock
  * ``opencode-zen``   OpenCode harness (``opencode acp``) -> OpenCode Zen
                     gateway, via the ``zen`` provider in opencode's own
                     settings file (``~/.config/opencode/opencode.json``)

The Kiro Crew gateway reverse-proxies ``/apps/si-crewapp-switch-backend/api/*`` to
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
  GET    /api/zen-key       {present, in_opencode_json} (never returns the key)
  POST   /api/zen-key       {key} -> store + upsert the zen provider in opencode.json
  DELETE /api/zen-key       remove stored key + drop the zen provider from opencode.json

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
  lives in the app's data dir (mode 0600) and is written into the ``zen``
  provider entry of opencode's own ``~/.config/opencode/opencode.json``
  (``settings.apiKey``), which the OpenCode harness reads at launch.
* The opencode-zen preset switches the ACP backend to ``opencode`` and
  manages opencode's settings file; the gateway launches ``opencode acp``
  (binary resolved from ``OPENCODE_BIN`` / PATH, major 1 only) and pulls its
  model list from that file, so the ``zen`` provider + top-level ``model``
  are what make the preset work.
* The claude-local preset writes the model's token caps
  (CLAUDE_CODE_MAX_CONTEXT_TOKENS / CLAUDE_CODE_MAX_OUTPUT_TOKENS) into
  the ``env`` block of ``~/.claude/settings.json`` and the model's context
  window into ``model_windows.json``: both cap names end in TOKENS, which
  Kiro Crew's agent.env credential filter refuses (they would be silently
  dropped at gateway load), and an unlisted model is budgeted the 1M
  ``auto`` window, which overflows a local server. Those files get the
  same atomic-write + backup/restore treatment as everything else.
* Switches that change the agent env, the Claude-settings caps, or the
  model's window budget need a GATEWAY RESTART (those values are read at
  gateway/ACP spawn time, not by the ~2 s config.json poll). The
  apply/preview responses report this via ``restart_required``; the
  KiroCrew desktop app respawns a wedged gateway within ~1 minute.
* The gateway hot-reloads the rest of ``config.json`` on a ~2 s
  fingerprint poll, so a switch whose env is unchanged takes effect
  without a gateway restart.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "si-crewapp-switch-backend"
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
# kirocrew's per-model context-window budget: {"<model ref>": <tokens>}. An
# unknown model falls back to the "auto" entry (a 1M budget), which overflows
# a local server's real window - so the claude-local preset writes the model's
# true window here.
MODEL_WINDOWS = CREW_HOME / "model_windows.json"
OPENCODE_JSON = Path(
    os.environ.get("OPENCODE_CONFIG")
    or (Path.home() / ".config" / "opencode" / "opencode.json")
)
# opencode's own write-lock sidecar for opencode.json (msvcrt/flock, same
# family as the crew sidecar lock); we take it before writing the file.
OPENCODE_JSON_LOCK = OPENCODE_JSON.parent / ".opencode.json.write-lock"
# The gateway's opencode harness is measured against major 1 and refuses any
# other major at launch (kiro_crew.acp.harness.opencode._OPENCODE_TESTED_MAJOR).
OPENCODE_TESTED_MAJOR = 1

DATA_DIR = CREW_HOME / "apps" / APP_NAME / "data"
BACKUP_DIR = DATA_DIR / "backups"
ZEN_KEY_FILE = DATA_DIR / "zen.json"
# The top-level opencode.json model ref that existed before we pointed it at
# zen/*; restored when the zen key is deleted so a standalone opencode install
# goes back to the model it used before the preset.
ZEN_PREV_MODEL_FILE = DATA_DIR / "zen_prev_model.json"
# The CLAUDE_CODE_MAX_*_TOKENS values the app last wrote into
# ~/.claude/settings.json env - so a switch away can remove only the keys
# WE own and never a user-managed value.
CLAUDE_LOCAL_KNOBS_STATE = DATA_DIR / "claude_local_knobs.json"

# ---------------------------------------------------------------------------
# Preset definitions
# ---------------------------------------------------------------------------

ZEN_BASE_URL = "https://opencode.ai/zen"
# OpenAI-compatible base for the openai-compatible provider package (the SDK
# appends /chat/completions etc.); the zen gateway serves it at /zen/v1.
ZEN_PROVIDER_BASE_URL = ZEN_BASE_URL + "/v1"
ZEN_PROVIDER_NAME = "zen"
ZEN_PROVIDER_LABEL = "OpenCode Zen"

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
    # Token caps for the local model (the ninfer server's real window). These
    # ride in the ~/.claude/settings.json env block, NOT in agent.env: both
    # knob names end in TOKENS, which Kiro Crew's agent.env credential
    # filter refuses (it silently drops them at gateway load).
    "local_context": "131072",
    "local_max_output": "16384",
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
        "options": ["base_url", "model", "context", "max_output"],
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
        "title": "OpenCode + OpenCode Zen",
        "summary": "OpenCode harness (opencode acp) pointed at the OpenCode Zen "
        "gateway (free + paid models). The app manages opencode's own settings "
        "file: it upserts a 'zen' provider (with your API key) and sets the "
        "active model there. The key is stored in the app data dir (mode 0600) "
        "and written into the provider entry - it never lands in config.json.",
        "agent": {
            "provider": "acp",
            "acp_backend": "opencode",
            "member_acp_backend": "opencode",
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


def make_backup(
    preset: str,
    touch_claude_settings: bool,
    touch_opencode: bool = False,
    touch_model_windows: bool = False,
) -> dict:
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
        "opencode": None,
        "model_windows": None,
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
    if touch_opencode and OPENCODE_JSON.exists():
        name = f"opencode.json-{entry_id}.bak"
        shutil.copy2(OPENCODE_JSON, BACKUP_DIR / name)
        entry["opencode"] = name
        entry["sizes"]["opencode"] = OPENCODE_JSON.stat().st_size
    if touch_model_windows and MODEL_WINDOWS.exists():
        name = f"model-windows.json-{entry_id}.bak"
        shutil.copy2(MODEL_WINDOWS, BACKUP_DIR / name)
        entry["model_windows"] = name
        entry["sizes"]["model_windows"] = MODEL_WINDOWS.stat().st_size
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
        if entry.get("opencode"):
            src = BACKUP_DIR / entry["opencode"]
            lock_fd = acquire_sidecar_lock(OPENCODE_JSON_LOCK)
            try:
                atomic_write(OPENCODE_JSON, src.read_bytes())
            finally:
                os.close(lock_fd)
            restored["opencode"] = entry["opencode"]
        if entry.get("model_windows"):
            src = BACKUP_DIR / entry["model_windows"]
            atomic_write(MODEL_WINDOWS, src.read_bytes())
            restored["model_windows"] = entry["model_windows"]
        return {"ok": True, "restored": restored, "backup_id": backup_id}
    return {"ok": False, "error": f"backup {backup_id!r} not found"}


# ---------------------------------------------------------------------------
# Preset -> target state
# ---------------------------------------------------------------------------

def build_env(preset: str, options: dict) -> dict:
    """The full agent.env mapping a preset produces (empty = key removed)."""
    opts = {**{k: DEFAULTS[k] for k in (
        "ninfer_url", "local_model", "local_context", "local_max_output",
        "aws_region", "aws_profile", "bedrock_model", "zen_model")},
        **{k: v for k, v in (options or {}).items() if v}}
    if preset == "kiro-default":
        return {}
    if preset == "claude-local":
        base = str(opts.get("base_url") or DEFAULTS["ninfer_url"]).rstrip("/")
        model = str(opts.get("model") or DEFAULTS["local_model"])
        # The token-cap knobs (CLAUDE_CODE_MAX_CONTEXT_TOKENS /
        # CLAUDE_CODE_MAX_OUTPUT_TOKENS) deliberately do NOT land here: both
        # names end in TOKENS, which Kiro Crew's agent.env credential filter
        # refuses. compute_target routes them to the ~/.claude/settings.json
        # env block instead (see set_claude_local_knobs).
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
        # No agent.env at all: the OpenCode harness reads its provider (and
        # key) from opencode.json, and the gateway refuses OPENCODE_* names in
        # agent.env anyway.
        return {}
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
    if backend == "opencode":
        # The only opencode preset this app manages is the zen one; a manual
        # opencode backend reads the same opencode.json the app manages.
        return "opencode-zen"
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
# Claude CLI settings (~/.claude/settings.json) - zen key injection +
# local-model token knobs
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


def save_zen_prev_model(model_ref: str | None) -> None:
    """Remember a non-zen top-level model ref before we overwrite it."""
    if not isinstance(model_ref, str) or model_ref.startswith(ZEN_PROVIDER_NAME + "/"):
        return  # nothing new to remember (already zen, or unset)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(ZEN_PREV_MODEL_FILE, json.dumps({"model": model_ref}).encode("utf-8"))


def load_zen_prev_model() -> str | None:
    doc = read_json(ZEN_PREV_MODEL_FILE)
    m = doc.get("model") if isinstance(doc, dict) else None
    return m if isinstance(m, str) and m else None


def drop_zen_prev_model() -> None:
    try:
        ZEN_PREV_MODEL_FILE.unlink()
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
# Local-model token knobs (claude-local preset)
#
# Claude Code caps output at 32k and kirocrew budgets an unknown model 1M
# context, so a local model needs two explicit caps:
#   CLAUDE_CODE_MAX_CONTEXT_TOKENS  the server's real context window
#   CLAUDE_CODE_MAX_OUTPUT_TOKENS   a sane max generation length
# Both names end in TOKENS, which Kiro Crew's agent.env credential filter
# (sections_agent_env.AGENT_ENV_CREDENTIAL_CLASS) refuses - they would be
# silently dropped at gateway load. The Claude CLI/SDK applies the `env`
# block of ~/.claude/settings.json to the spawned process, and that file is
# not subject to the agent.env filter, so the app owns these two keys there
# (same backup/restore treatment as the zen key).
# ---------------------------------------------------------------------------

CLAUDE_LOCAL_KNOB_NAMES = (
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
)


def claude_local_knobs_written() -> dict:
    """The knob values the app last wrote (empty dict = we own nothing)."""
    doc = read_json(CLAUDE_LOCAL_KNOBS_STATE)
    return doc if isinstance(doc, dict) else {}


def set_claude_local_knobs(context: str, max_output: str) -> bool:
    """Merge the two token knobs into the Claude CLI settings env block."""
    doc = read_json(CLAUDE_SETTINGS)
    if not isinstance(doc, dict):
        doc = {}
    env = doc.get("env")
    if not isinstance(env, dict):
        env = {}
    changed = False
    for name, value in (
        ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", context),
        ("CLAUDE_CODE_MAX_OUTPUT_TOKENS", max_output),
    ):
        if env.get(name) != value:
            env[name] = value
            changed = True
    if not changed:
        return False
    doc["env"] = env
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    write_json(CLAUDE_SETTINGS, doc)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(
        CLAUDE_LOCAL_KNOBS_STATE,
        json.dumps(
            {
                "CLAUDE_CODE_MAX_CONTEXT_TOKENS": context,
                "CLAUDE_CODE_MAX_OUTPUT_TOKENS": max_output,
            }
        ).encode("utf-8"),
    )
    return True


def clear_claude_local_knobs() -> bool:
    """Remove the knobs, but only when they still carry the values we wrote.

    A user-managed value (different content) is left untouched, mirroring
    the zen-key removal policy.
    """
    written = claude_local_knobs_written()
    if not written:
        return False
    doc = read_json(CLAUDE_SETTINGS)
    if not isinstance(doc, dict):
        return False
    env = doc.get("env")
    if not isinstance(env, dict):
        return False
    changed = False
    for name in CLAUDE_LOCAL_KNOB_NAMES:
        value = written.get(name)
        if value is not None and env.get(name) == value:
            env.pop(name, None)
            changed = True
    if not changed:
        return False
    doc["env"] = env
    write_json(CLAUDE_SETTINGS, doc)
    try:
        CLAUDE_LOCAL_KNOBS_STATE.unlink()
    except OSError:
        pass
    return True


def claude_local_knobs_state() -> dict:
    """Read-only view of the knobs for /api/state."""
    env = claude_settings_env()
    return {
        name: env.get(name) for name in CLAUDE_LOCAL_KNOB_NAMES
    }


# ---------------------------------------------------------------------------
# OpenCode settings (~/.config/opencode/opencode.json) - zen provider manager
#
# The gateway launches the opencode harness (``opencode acp``) and the model
# list it offers comes from opencode's OWN settings file. So the opencode-zen
# preset manages that file: it upserts a ``zen`` provider (openai-compatible
# package, baseURL = the zen gateway, apiKey = the stored key) and points the
# top-level ``model`` at ``zen/<model>``.
#
# opencode 1.x and 2.x use incompatible schemas for the same file (1.x:
# ``provider``/``npm``/``options``; 2.x: ``providers``/``package``/
# ``settings``) but each ignores the other's key, so the app writes BOTH
# entries: the gateway's major-1 harness reads the v1 entry, a standalone 2.x
# install reads the v2 entry. Writes go through opencode's own write-lock
# sidecar, are atomic, and are backed up like everything else.
# ---------------------------------------------------------------------------

def zen_provider_entry(key: str) -> dict:
    """The 2.x provider entry this app owns in opencode.json's ``providers`` map."""
    return {
        "package": "aisdk:@ai-sdk/openai-compatible",
        "name": ZEN_PROVIDER_LABEL,
        "settings": {"baseURL": ZEN_PROVIDER_BASE_URL, "apiKey": key},
        "models": {m: {"name": m} for m in ZEN_FREE_MODELS + ZEN_PAID_MODELS},
    }


def zen_provider_entry_v1(key: str) -> dict:
    """The 1.x provider entry for opencode.json's ``provider`` (singular) map.

    opencode 1.x and 2.x use incompatible schemas for the same file: 1.x reads
    ``provider`` with ``npm`` + ``options`` keys, 2.x reads ``providers`` with
    ``package`` + ``settings``. Each version ignores the other's key (verified
    against 1.19.6 and 2.4.1), so the app writes BOTH: the gateway's 1.x
    harness uses the v1 entry, a standalone 2.x install uses the v2 entry.
    """
    return {
        "npm": "@ai-sdk/openai-compatible",
        "name": ZEN_PROVIDER_LABEL,
        "options": {"baseURL": ZEN_PROVIDER_BASE_URL, "apiKey": key},
        "models": {m: {"name": m} for m in ZEN_FREE_MODELS + ZEN_PAID_MODELS},
    }


def _zen_entry_api_key(entry: dict) -> str | None:
    """The apiKey of a zen entry in either schema (v2 settings / v1 options)."""
    for block_name in ("settings", "options"):
        block = entry.get(block_name)
        if isinstance(block, dict) and block.get("apiKey"):
            return block["apiKey"]
    return None


def upsert_zen_provider(model: str, key: str) -> bool:
    """Upsert the zen provider (both schema generations) + top-level model."""
    lock_fd = acquire_sidecar_lock(OPENCODE_JSON_LOCK)
    try:
        doc = read_json(OPENCODE_JSON)
        if not isinstance(doc, dict):
            doc = {"$schema": "https://opencode.ai/config.json"}
        providers = doc.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        providers_v1 = doc.get("provider")
        if not isinstance(providers_v1, dict):
            providers_v1 = {}
        # Remember the user's current default model (if it is not already a
        # zen/* ref) so remove_zen_provider can put it back.
        save_zen_prev_model(doc.get("model"))
        providers[ZEN_PROVIDER_NAME] = zen_provider_entry(key)
        providers_v1[ZEN_PROVIDER_NAME] = zen_provider_entry_v1(key)
        doc["providers"] = providers
        doc["provider"] = providers_v1
        doc["model"] = f"{ZEN_PROVIDER_NAME}/{model}"
        write_json(OPENCODE_JSON, doc)
        return True
    finally:
        os.close(lock_fd)


def remove_zen_provider(stored_key: str | None) -> dict:
    """Drop the app-managed zen provider (both schemas) + dangling model ref."""
    lock_fd = acquire_sidecar_lock(OPENCODE_JSON_LOCK)
    try:
        doc = read_json(OPENCODE_JSON)
        if not isinstance(doc, dict):
            return {"changed": False, "reason": "no opencode.json"}
        changed = False
        for map_name in ("providers", "provider"):
            providers = doc.get(map_name)
            if not isinstance(providers, dict):
                continue
            entry = providers.get(ZEN_PROVIDER_NAME)
            if not isinstance(entry, dict):
                continue
            api_key = _zen_entry_api_key(entry)
            # Only remove an entry that carries an apiKey (ours). A
            # user-managed provider named 'zen' without one is left alone.
            if api_key is not None and (stored_key is None or api_key == stored_key):
                providers.pop(ZEN_PROVIDER_NAME, None)
                changed = True
        model_ref = doc.get("model")
        if isinstance(model_ref, str) and model_ref.startswith(ZEN_PROVIDER_NAME + "/"):
            doc.pop("model", None)
            changed = True
            # Put the user's pre-zen default model back (if we remember one).
            prev = load_zen_prev_model()
            if prev:
                doc["model"] = prev
        if changed:
            write_json(OPENCODE_JSON, doc)
        return {"changed": changed}
    finally:
        os.close(lock_fd)


def zen_provider_state() -> dict:
    """Read-only view of the zen provider + top-level model for /api/state."""
    doc = read_json(OPENCODE_JSON) or {}
    providers = doc.get("providers")
    entry = providers.get(ZEN_PROVIDER_NAME) if isinstance(providers, dict) else None
    providers_v1 = doc.get("provider")
    entry_v1 = providers_v1.get(ZEN_PROVIDER_NAME) if isinstance(providers_v1, dict) else None
    model_ref = doc.get("model")
    return {
        "provider_present": isinstance(entry, dict),
        "provider_present_v1": isinstance(entry_v1, dict),
        "has_api_key": bool(
            (isinstance(entry, dict) and _zen_entry_api_key(entry))
            or (isinstance(entry_v1, dict) and _zen_entry_api_key(entry_v1))
        ),
        "model_ref": model_ref if isinstance(model_ref, str) else None,
    }


def opencode_binary_state() -> dict:
    """Where the gateway would resolve the opencode binary, and its major.

    Mirrors kiro_crew's ladder (OPENCODE_BIN override, then PATH +
    ~/.opencode/bin; the mise rung is skipped - it is not installed here)
    and the major gate in the gateway's opencode harness. The version probe
    is cached for 60 s so the 5 s UI poll does not spawn a child every time.
    """
    out = {
        "found": False,
        "path": None,
        "version": None,
        "major": None,
        "major_ok": None,
        "issue": None,
    }
    candidate = os.environ.get("OPENCODE_BIN")
    if candidate and Path(candidate).is_file():
        out["path"] = candidate
        out["found"] = True
    else:
        import shutil

        dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
        dirs.append(str(Path.home() / ".opencode" / "bin"))
        resolved = shutil.which("opencode", path=os.pathsep.join(dirs))
        if resolved:
            out["path"] = resolved
            out["found"] = True
    if not out["found"]:
        out["issue"] = (
            "opencode not found (searched OPENCODE_BIN, PATH and "
            "~/.opencode/bin). Install it with 'npm i -g opencode-ai@1' or "
            "the opencode.ai installer, then restart KiroCrew"
        )
        return out

    now = time.time()
    if (
        _OPENCODE_PROBE_CACHE["path"] == out["path"]
        and now - _OPENCODE_PROBE_CACHE["at"] < 60.0
        and _OPENCODE_PROBE_CACHE["state"]
    ):
        return {**out, **_OPENCODE_PROBE_CACHE["state"]}

    extra: dict = {}
    try:
        import subprocess

        r = subprocess.run(
            [out["path"], "--version"],
            capture_output=True, text=True, timeout=10,
        )
        banner = ((r.stdout or r.stderr) or "").strip()
        extra["version"] = banner.splitlines()[0] if banner else None
    except Exception as e:  # noqa: BLE001 - report, don't crash state
        extra["issue"] = f"version probe failed: {e.__class__.__name__}: {e}"
        _OPENCODE_PROBE_CACHE.update(path=out["path"], at=now, state=extra)
        return {**out, **extra}

    # Same shape the gateway's gate parses: first "major.minor" in the banner.
    m = re.search(r"(?:^|\D)(\d+)\.\d+", extra.get("version") or "")
    if m:
        extra["major"] = int(m.group(1))
        extra["major_ok"] = extra["major"] == OPENCODE_TESTED_MAJOR
        if not extra["major_ok"]:
            extra["issue"] = (
                f"the gateway's opencode harness only accepts major "
                f"{OPENCODE_TESTED_MAJOR} (its tested line); this binary is "
                f"major {extra['major']}. Install 'npm i -g opencode-ai@1' "
                "so a 1.x binary resolves first (it currently loses to a "
                "newer one on PATH), or set OPENCODE_BIN to a 1.x binary, "
                "then restart KiroCrew"
            )
    else:
        extra["issue"] = "could not parse the binary's version banner"
    _OPENCODE_PROBE_CACHE.update(path=out["path"], at=now, state=extra)
    return {**out, **extra}


_OPENCODE_PROBE_CACHE: dict = {"path": None, "at": 0.0, "state": None}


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
# model_windows.json - per-model context-window budget
#
# kirocrew budgets an unlisted model with the "auto" entry (a 1M ceiling),
# which overflows a local server's real window and surfaces as
# max_output_tokens / context-window errors. The claude-local preset writes
# the model's true window here, under the same sidecar-locked, atomic,
# backup-aware discipline as every other file this app touches.
# ---------------------------------------------------------------------------

def set_model_window(model: str, window: int) -> bool:
    """Set the context window kirocrew budgets for *model*. True when changed."""
    doc = read_json(MODEL_WINDOWS)
    if not isinstance(doc, dict):
        doc = {}
    if doc.get(model) == window:
        return False
    doc[model] = window
    write_json(MODEL_WINDOWS, doc)
    return True


def model_window_of(model: str) -> int | None:
    doc = read_json(MODEL_WINDOWS)
    if not isinstance(doc, dict):
        return None
    v = doc.get(model)
    return v if isinstance(v, int) else None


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
    zen_prov = zen_provider_state()
    opencode = opencode_binary_state()
    overlay = read_json(LOCAL_OVERLAY)
    overlay_agent = isinstance(overlay, dict) and isinstance(overlay.get("agent"), dict)

    warnings = []
    if overlay_agent:
        warnings.append("config.local.json carries an agent section that overlays "
                        "config.json - a switch may be shadowed")
    if detect_preset(agent) == "opencode-zen":
        if not opencode["found"]:
            warnings.append(
                "opencode binary not found - the gateway cannot launch the "
                "opencode backend until it is installed (see the opencode chip)"
            )
        elif opencode.get("major_ok") is False:
            warnings.append(
                f"opencode binary major {opencode.get('major')} is not the "
                f"major the gateway's harness accepts ({OPENCODE_TESTED_MAJOR}) - "
                f"{opencode.get('issue')}"
            )

    return {
        "app": {"name": APP_NAME, "version": APP_VERSION},
        "paths": {
            "crew_home": str(CREW_HOME),
            "config": str(CONFIG_PATH),
            "claude_settings": str(CLAUDE_SETTINGS),
            "opencode_json": str(OPENCODE_JSON),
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
            "opencode": opencode,
            "local_knobs": {
                **claude_local_knobs_state(),
                "model_window": model_window_of(
                    env.get("ANTHROPIC_MODEL") or DEFAULTS["local_model"]
                ),
            },
            "zen_key": {
                "stored": zen_stored,
                "in_opencode_json": zen_prov["has_api_key"],
                "provider_present": zen_prov["provider_present"],
                "provider_present_v1": zen_prov["provider_present_v1"],
                "model_ref": zen_prov["model_ref"],
                "in_claude_settings": zen_in_settings,
            },
        },
        "warnings": warnings,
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

    old_agent = current_agent_block()
    agent = dict(old_agent)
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
                "(it is stored in the app data dir, mode 0600, and written into "
                "the 'zen' provider of opencode's settings file - it never "
                "lands in config.json)"
            )
        zen_model = str((options or {}).get("model") or DEFAULTS["zen_model"])
        side_effects.append(
            f"upsert 'zen' provider (baseURL {ZEN_PROVIDER_BASE_URL}, key, "
            f"model {zen_model!r}) into {OPENCODE_JSON} and set its top-level "
            f"model to 'zen/{zen_model}'"
        )
    # -- claude-local: token caps (settings.json env) + window budget -----
    settings_env = None
    clear_knobs = False
    model_window = None
    if preset == "claude-local":
        model = new_env.get("ANTHROPIC_MODEL", "")
        if model and ensure_will_register(model):
            side_effects.append(f"register custom model {model!r} in provider_models.json")
        context = str((options or {}).get("context") or DEFAULTS["local_context"])
        max_output = str((options or {}).get("max_output") or DEFAULTS["local_max_output"])
        try:
            context_i, max_output_i = int(context), int(max_output)
        except (TypeError, ValueError):
            raise ValueError("context / max_output must be integers")
        if context_i <= 0 or max_output_i <= 0:
            raise ValueError("context / max_output must be positive")
        if model and model_window_of(model) != context_i:
            model_window = {"model": model, "window": context_i}
            auto = (read_json(MODEL_WINDOWS) or {}).get("auto")
            suffix = (
                f" (the 'auto' budget is {auto} and would overflow the local server)"
                if isinstance(auto, int) and auto > context_i else ""
            )
            side_effects.append(
                f"set {model!r} context window to {context_i} in model_windows.json"
                + suffix
            )
        settings_env = {
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": context,
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": max_output,
        }
        side_effects.append(
            f"set CLAUDE_CODE_MAX_CONTEXT_TOKENS={context} / "
            f"CLAUDE_CODE_MAX_OUTPUT_TOKENS={max_output} in the "
            f"~/.claude/settings.json env block (agent.env refuses "
            f"TOKENS-suffixed names, so the caps ride there)"
        )
    elif claude_local_knobs_written():
        # Switching away from the local preset: drop the caps WE wrote so a
        # cloud model is not silently limited by the local server's window.
        clear_knobs = True
        side_effects.append(
            "remove the app-written CLAUDE_CODE_MAX_*_TOKENS keys from the "
            "~/.claude/settings.json env block"
        )

    if preset == "kiro-default" and load_zen_key():
        side_effects.append(
            "keep the stored OpenCode Zen key (re-switching back needs no re-entry)"
        )

    # A gateway restart is needed whenever something a RUNNING ACP process
    # inherited changes: the agent.env map, the Claude-settings caps, or the
    # model's window budget. The rest of config.json hot-reloads in ~2 s, but
    # env + these files are read at gateway / ACP spawn time.
    old_env = old_agent.get("env") if isinstance(old_agent.get("env"), dict) else {}
    env_diff = diff_env(old_env, new_env)
    restart_required = bool(
        env_diff["added"] or env_diff["removed"] or env_diff["changed"]
        or settings_env or clear_knobs or model_window
    )

    return {
        "preset": preset,
        "agent": agent,
        "env": new_env,
        "zen_key": zen_key,
        "side_effects": side_effects,
        "settings_env": settings_env,
        "clear_claude_knobs": clear_knobs,
        "model_window": model_window,
        "restart_required": restart_required,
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

    # Legacy migration: older app versions injected ANTHROPIC_AUTH_TOKEN
    # into the Claude CLI settings; back that file up when we may clean it.
    legacy_token = "ANTHROPIC_AUTH_TOKEN" in claude_settings_env()
    touch_claude = (
        legacy_token and (plan["zen_key"] is not None or load_zen_key() is not None)
    ) or plan["settings_env"] is not None or plan["clear_claude_knobs"]
    touch_opencode = preset == "opencode-zen"
    touch_model_windows = plan["model_window"] is not None
    entry = make_backup(
        preset,
        touch_claude_settings=touch_claude,
        touch_opencode=touch_opencode,
        touch_model_windows=touch_model_windows,
    )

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

    # 2) zen key -> opencode settings (provider upsert + top-level model)
    if plan["zen_key"]:
        store_zen_key(plan["zen_key"])
        zen_model = str((options or {}).get("model") or DEFAULTS["zen_model"])
        upsert_zen_provider(zen_model, plan["zen_key"])

    # 3) legacy cleanup: drop the old ANTHROPIC_AUTH_TOKEN we used to inject
    #    (only when it matches the key we store - a user-managed value stays).
    if legacy_token:
        inject_zen_key(None)

    # 4) custom model registration
    if preset == "claude-local":
        model = plan["env"].get("ANTHROPIC_MODEL", "")
        if model:
            ensure_provider_model(model)

    # 5) claude-local: token caps in the Claude CLI settings env block
    #    (agent.env refuses TOKENS-suffixed names, so they ride here)
    if plan["settings_env"]:
        set_claude_local_knobs(
            plan["settings_env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"],
            plan["settings_env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"],
        )
    if plan["clear_claude_knobs"]:
        clear_claude_local_knobs()

    # 6) claude-local: the model's context-window budget
    if plan["model_window"]:
        set_model_window(plan["model_window"]["model"], plan["model_window"]["window"])

    if plan["restart_required"]:
        note = (
            "written under the shared config lock. A GATEWAY RESTART is "
            "required for this switch: quit and reopen KiroCrew (the desktop "
            "app respawns the gateway within ~1 min if it ever stops "
            "responding). Running sessions keep their current backend until "
            "then."
        )
    else:
        note = (
            "written under the shared config lock; the gateway hot-reloads "
            "within ~2 s - no restart needed. Running agent sessions pick "
            "the new backend up at their next session start."
        )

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
        "restart_required": plan["restart_required"],
        "model_window": plan["model_window"],
        "note": note,
    }


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "si-crewapp-switch-backend/" + APP_VERSION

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
                "zen_provider_base_url": ZEN_PROVIDER_BASE_URL,
                "opencode_json": str(OPENCODE_JSON),
                "opencode_tested_major": OPENCODE_TESTED_MAJOR,
            })
        if path == "/api/backups":
            return self._send(200, {"backups": list_backups()})
        if path == "/api/zen-key":
            prov = zen_provider_state()
            return self._send(200, {
                "present": load_zen_key() is not None,
                "in_opencode_json": prov["has_api_key"],
                "model_ref": prov["model_ref"],
            })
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
                "settings_env": plan["settings_env"],
                "model_window": plan["model_window"],
                "restart_required": plan["restart_required"],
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
            # Make the key usable right away: upsert the provider, keeping an
            # existing zen/* model choice if there is one.
            doc = read_json(OPENCODE_JSON) or {}
            model_ref = doc.get("model")
            if isinstance(model_ref, str) and model_ref.startswith(ZEN_PROVIDER_NAME + "/"):
                model = model_ref.split("/", 1)[1]
            else:
                model = DEFAULTS["zen_model"]
            upsert_zen_provider(model, key)
            return self._send(200, {
                "ok": True,
                "injected": True,
                "model": f"{ZEN_PROVIDER_NAME}/{model}",
            })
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
            stored = load_zen_key()
            if stored is None:
                return self._send(200, {"ok": True, "was_present": False})
            # legacy cleanup first (it compares against the stored key)
            inject_zen_key(None)
            # remove the provider (restores the pre-zen model ref), then drop
            # the stored key + the remembered model ref
            removed = remove_zen_provider(stored)
            drop_zen_key()
            drop_zen_prev_model()
            return self._send(200, {
                "ok": True,
                "was_present": True,
                "opencode_provider_removed": removed.get("changed", False),
            })
        return self._err(404, f"no such route: {path}")


def main() -> None:
    port = int(os.environ.get("PORT") or "9150")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"{APP_NAME} v{APP_VERSION} listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
