# SI Switch Backend — Kiro Crew app

Switches the **Kiro Crew agent backend** — the `agent` block of
`~/.kiro/crew/config.json` — between four presets, in one click:

| Preset | What it does |
|---|---|
| **Kiro default** | Stock Kiro backend: `acp_backend: ""`, `member_acp_backend: "kas"`, `agent.env` removed |
| **Claude Code + local inference** | `acp_backend: "claude"` pointed at your local OpenAI-compatible server (ninfer) via `ANTHROPIC_BASE_URL` + `ANTHROPIC_MODEL` — no API key needed. Also writes the model's token caps (`CLAUDE_CODE_MAX_CONTEXT_TOKENS` / `CLAUDE_CODE_MAX_OUTPUT_TOKENS`) into `~/.claude/settings.json` `env` and the model's context window into `model_windows.json` (both cap names end in `TOKENS`, which Kiro Crew's `agent.env` credential filter refuses, and an unlisted model would be budgeted the 1M `auto` window) |
| **Claude Code + AWS Bedrock** | `acp_backend: "claude"` in Bedrock mode: `CLAUDE_CODE_USE_BEDROCK=1`, `AWS_REGION`, `AWS_PROFILE`, `ANTHROPIC_MODEL`. Credentials come from your `~/.aws` — nothing secret is written |
| **Claude Code + OpenCode Zen** | `acp_backend: "claude"` pointed at the OpenCode Zen gateway (`https://opencode.ai/zen`) with free models (`big-pickle`, `deepseek-v4-flash-free`, `mimo-v2.5-free`, `qwen3.6-plus-free`, `minimax-m3-free`, `nemotron-3-ultra-free`, `north-mini-code-free`) or paid ones |

> **Trust note.** Enabling this app runs its backend with the same privileges
> as Kiro Crew itself, and the backend writes `~/.kiro/crew/config.json` and
> `~/.claude/settings.json`. It only ever writes the preset shapes documented
> above — never free-form values — and every write is backed up first.

## How it's safe

- **Shared lock.** Every write to `config.json` goes through the same
  sidecar advisory lock (`config.json.lock`) Kiro Crew's own writers use, so
  the app can never interleave with the gateway's read-modify-write.
- **Backups first.** Before each switch, timestamped copies of every touched
  file land in `data/backups/` (indexed in `index.json`). The UI lists them
  and can **restore** any of them.
- **Atomic writes.** Temp file + fsync + rename, permission bits preserved.
- **Env policy pre-check.** `agent.env` names are validated against Kiro
  Crew's own policy (reserved prefixes/suffixes, credential-looking names)
  *before* writing, so a refused entry can never be written and then
  silently dropped at gateway load.
- **Secrets stay out of config.json.** The OpenCode Zen API key is a
  credential; Kiro Crew refuses credential-looking names in `agent.env`
  (it's stored in plaintext). The key is kept in the app data dir (mode
  0600) and injected into the Claude CLI's own `~/.claude/settings.json`
  `env` block instead. Switching back to *Kiro default* drops it again.
- **Hot-reload, with one exception.** The gateway polls `config.json`
  every ~2 s and hot-reloads — a switch whose `agent.env` is unchanged
  takes effect **without a gateway restart**. Running agent sessions pick
  the new backend up at their next session start.
  **But** env values are read at gateway/ACP *spawn* time, so a switch
  that changes `agent.env`, the Claude-settings token caps, or the
  model's window budget **needs a gateway restart** (quit and reopen
  KiroCrew; the desktop app respawns a wedged gateway within ~1 min).
  The apply/preview responses report this via `restart_required`, and the
  UI shows an amber restart banner after such a switch.

## What it touches

| File | When |
|---|---|
| `~/.kiro/crew/config.json` | every switch (the `agent` block only) |
| `~/.claude/settings.json` | Zen preset (adds/removes `env.ANTHROPIC_AUTH_TOKEN`) and claude-local (adds/removes `env.CLAUDE_CODE_MAX_CONTEXT_TOKENS` + `env.CLAUDE_CODE_MAX_OUTPUT_TOKENS` — removed only when they still carry the app-written values), backed up |
| `~/.kiro/crew/provider_models.json` | when a local model isn't in the `claude_code` catalog yet (idempotent registration + label) |
| `~/.kiro/crew/model_windows.json` | claude-local preset (sets the model's context window so kirocrew doesn't budget it the 1M `auto` ceiling), backed up |
| `~/.kiro/crew/agent_model_state.json` | **read-only** (gateway-managed; the UI shows any `cc_model` pins) |

The app never touches `agent_model_state.json` — the gateway owns it
(integrity digests, mirrored entries).

## Install (local directory)

```powershell
kirocrew app install D:\dev\silent-imperium-organisation\kirocrew-apps\si-crewapp-switch-backend
kirocrew app enable si-crewapp-switch-backend
```

The first enable shows a consent dialog naming what the app receives —
confirm it to grant trust to this app only. While developing,
`kirocrew app dev si-crewapp-switch-backend` toggles dev mode (live reload on
file change).

## Where things live

- App data: `~/.kiro/crew/apps/si-crewapp-switch-backend/data/`
  - `zen.json` — the OpenCode Zen API key (mode 0600), if the Zen preset is in use
  - `backups/` — timestamped `config.json-*.bak` / `claude-settings.json-*.bak`
    / `model-windows.json-*.bak` + `index.json`
  - `claude_local_knobs.json` — the token-cap values the app wrote into
    `~/.claude/settings.json` (so a switch away removes only app-owned keys)
- Backend stdout: `~/.kiro/crew/apps/si-crewapp-switch-backend/data/logs/backend.log`

Disabling or uninstalling the app keeps this data directory;
`kirocrew app uninstall si-crewapp-switch-backend --purge-data` deletes it.

## Notes & caveats

- **OpenCode Zen free models** are officially served to the OpenCode client;
  some free models may be restricted from third-party clients (the Claude
  Code harness counts as one). Paid Zen models and Go-plan models work from
  any client. If a free model 403s, pick a paid one or a Go model.
- **Bedrock** uses the standard AWS credential chain from `~/.aws`
  (profile, SSO, or instance role). The app writes only the
  region/profile/model env vars — it never writes AWS credentials.
- If a `config.local.json` overlay carries an `agent` section, it
  deep-merges over `config.json` and can shadow a switch — the UI shows a
  warning when that file exists with an `agent` block.
- The gateway's per-agent `cc_model` pins (heartbeat/lite agents) are
  reconciled by the gateway itself; the UI surfaces them for awareness.

## API

All routes are proxied by the gateway under `/apps/si-crewapp-switch-backend/api/*`:

```
GET    /health           liveness (open)
GET    /api/state        agent block, detected preset, health checks, backups
GET    /api/presets      preset definitions, defaults, zen model lists
POST   /api/preview      {preset, options} -> dry-run diff
POST   /api/apply        {preset, options} -> atomic switch + backup
GET    /api/backups      backup index
POST   /api/restore      {backup_id}
GET    /api/zen-key      {present}
POST   /api/zen-key      {key}
DELETE /api/zen-key
```

`options` per preset: `claude-local` → `base_url`, `model`, `context`
(default `131072`), `max_output` (default `16384`);
`claude-aws` → `region`, `profile`, `model`;
`opencode-zen` → `model`, `key` (key optional if already stored).
