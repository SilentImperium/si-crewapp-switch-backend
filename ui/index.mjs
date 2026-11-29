// SI Switch Backend - dashboard page bundle.
//
// Hand-written ESM (no build step): the Kiro Crew host loads this module and
// renders the default-exported component. React and lucide-react are injected
// by the host on window.__kirocrew_modules before the import.
//
// Visuals: the SI "neon" theme (deep-space grid background, glass panels with
// neon borders, glow-on-hover). Scoped with a `swp-` prefix so it never
// collides with the host's own CSS.

import {
  getState,
  getPresets,
  previewSwitch,
  applySwitch,
  restoreBackup,
  zenKeyInfo,
  fmtTime,
} from "./lib.mjs"

const React = window.__kirocrew_modules.react
const { useState, useEffect, useRef, useCallback } = React
const h = React.createElement
const {
  Cpu,
  Server,
  Cloud,
  Zap,
  KeyRound,
  RotateCcw,
  Activity,
  AlertTriangle,
  CheckCircle2,
  XCircle,
  Loader2,
  ArrowRight,
  ShieldCheck,
} = window.__kirocrew_modules["lucide-react"]

const MONO = "'JetBrains Mono', 'Cascadia Code', Consolas, monospace"

// ---------------------------------------------------------------------------
// NEON theme - scoped swp-* classes
// ---------------------------------------------------------------------------

const NEON_CSS = `
@keyframes swp-spin { to { transform: rotate(360deg); } }
@keyframes swp-fade-up {
  from { opacity: 0; transform: translateY(12px); }
  to   { opacity: 1; transform: translateY(0); }
}
@keyframes swp-glow {
  0%, 100% { box-shadow: 0 0 10px rgba(34,211,238,.20); }
  50%      { box-shadow: 0 0 26px rgba(34,211,238,.45); }
}
@keyframes swp-dot-pulse {
  0%, 100% { transform: scale(1); }
  50%      { transform: scale(1.4); }
}
.swp-root {
  position: relative;
  min-height: 100vh;
  background-color: #05060f;
  background-image:
    radial-gradient(1200px 620px at 18% -8%, rgba(34,211,238,.16), transparent 62%),
    radial-gradient(1000px 520px at 92% 2%, rgba(168,85,247,.16), transparent 62%),
    radial-gradient(900px 460px at 50% 118%, rgba(52,211,153,.10), transparent 60%),
    linear-gradient(rgba(34,211,238,.05) 1px, transparent 1px),
    linear-gradient(90deg, rgba(34,211,238,.05) 1px, transparent 1px);
  background-size: auto, auto, auto, 44px 44px, 44px 44px;
  color: #e2e8f0;
}
.swp-title { text-shadow: 0 0 10px rgba(34,211,238,.7), 0 0 22px rgba(34,211,238,.35); }
.swp-card { transition: border-color .25s ease, box-shadow .25s ease; }
.swp-card:hover {
  border-color: rgba(34,211,238,.5);
  box-shadow: 0 0 24px rgba(34,211,238,.18), inset 0 0 16px rgba(34,211,238,.05);
}
.swp-card-active {
  border-color: rgba(52,211,153,.75) !important;
  box-shadow: 0 0 22px rgba(52,211,153,.35), inset 0 0 16px rgba(52,211,153,.08);
}
.swp-btn { transition: box-shadow .2s ease, transform .15s ease, filter .2s ease; }
.swp-btn:hover:not(:disabled) {
  box-shadow: 0 0 18px rgba(52,211,153,.55);
  transform: translateY(-1px);
  filter: brightness(1.1);
}
.swp-btn:active:not(:disabled) { transform: translateY(0); }
.swp-input { transition: border-color .2s ease, box-shadow .2s ease; }
.swp-input:focus {
  border-color: rgba(34,211,238,.75);
  box-shadow: 0 0 0 3px rgba(34,211,238,.16), 0 0 18px rgba(34,211,238,.25);
  outline: none;
}
.swp-fade-up { animation: swp-fade-up .55s cubic-bezier(.22,1,.36,1) both; }
.swp-glow-pulse { animation: swp-glow 3.2s ease-in-out infinite; }
.swp-dot-pulse { animation: swp-dot-pulse 1.6s ease-in-out infinite; }
@keyframes swp-flash {
  0%   { box-shadow: 0 0 0 rgba(52,211,153,0); }
  30%  { box-shadow: 0 0 34px rgba(52,211,153,.65), inset 0 0 22px rgba(52,211,153,.15); }
  100% { box-shadow: 0 0 22px rgba(52,211,153,.35), inset 0 0 16px rgba(52,211,153,.08); }
}
.swp-flash { animation: swp-flash 1.3s ease-out both; }
@media (prefers-reduced-motion: reduce) {
  .swp-fade-up, .swp-glow-pulse, .swp-dot-pulse { animation: none !important; }
  .swp-card, .swp-btn, .swp-input { transition: none !important; }
}
`

function NeonStyles() {
  return h("style", null, NEON_CSS)
}

// ---------------------------------------------------------------------------
// shared bits
// ---------------------------------------------------------------------------

function Dot({ tone = "#6b7280", pulse = false, size = 8 }) {
  return h(
    "span",
    {
      className: pulse ? "swp-dot-pulse" : undefined,
      style: {
        width: size,
        height: size,
        borderRadius: "50%",
        background: tone,
        display: "inline-block",
        flexShrink: 0,
        boxShadow: `0 0 ${size * 0.8}px ${tone}cc, 0 0 ${size * 1.8}px ${tone}55`,
      },
    }
  )
}

function Chip({ children, tone = "#94a3b8", title }) {
  return h(
    "span",
    {
      title,
      style: {
        display: "inline-flex",
        alignItems: "center",
        gap: 5,
        fontSize: 11,
        fontWeight: 600,
        color: tone,
        background: `rgba(148,163,184,.08)`,
        border: `1px solid ${tone}33`,
        borderRadius: 999,
        padding: "2px 9px",
        whiteSpace: "nowrap",
        textShadow: `0 0 8px ${tone}66`,
      },
    },
    children
  )
}

function btnStyle(kind = "ok") {
  if (kind === "ghost")
    return {
      background: "rgba(34,211,238,.04)",
      border: "1px solid rgba(34,211,238,.35)",
      color: "#a5f3fc",
    }
  if (kind === "danger")
    return {
      background: "rgba(248,113,113,.1)",
      border: "1px solid rgba(248,113,113,.45)",
      color: "#fca5a5",
      boxShadow: "0 0 14px rgba(248,113,113,.18)",
    }
  return {
    background: "linear-gradient(135deg, #4ade80, #22d3ee 70%, #818cf8)",
    border: "1px solid rgba(34,211,238,.6)",
    color: "#04120f",
    fontWeight: 700,
    boxShadow: "0 0 16px rgba(34,211,238,.35)",
  }
}

function Button({ kind, onClick, disabled, children, title, small }) {
  return h(
    "button",
    {
      onClick,
      disabled,
      title,
      className: "swp-btn",
      style: {
        ...btnStyle(kind),
        padding: small ? "4px 10px" : "7px 14px",
        borderRadius: 8,
        cursor: disabled ? "not-allowed" : "pointer",
        fontSize: small ? 12 : 13,
        opacity: disabled ? 0.5 : 1,
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
      },
    },
    children
  )
}

const inputStyle = {
  width: "100%",
  fontFamily: MONO,
  fontSize: 13,
  padding: "8px 10px",
  borderRadius: 8,
  border: "1px solid rgba(34,211,238,.28)",
  background: "rgba(5,7,18,.72)",
  color: "#e2e8f0",
  outline: "none",
  boxSizing: "border-box",
}

function Field({ label, hint, children }) {
  return h(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: 4 } },
    h(
      "label",
      {
        style: {
          fontSize: 10,
          fontWeight: 700,
          letterSpacing: "0.12em",
          textTransform: "uppercase",
          color: "#67e8f9",
        },
      },
      label
    ),
    children,
    hint
      ? h("div", { style: { fontSize: 11, color: "#64748b" } }, hint)
      : null
  )
}

function cardStyle(active = false) {
  return {
    background: "rgba(5,7,18,.72)",
    border: `1px solid ${active ? "rgba(52,211,153,.75)" : "rgba(34,211,238,.22)"}`,
    borderRadius: 16,
    padding: 16,
    backdropFilter: "blur(6px)",
  }
}

function sectionTitle({ children }) {
  return h(
    "div",
    {
      style: {
        fontSize: 11,
        fontWeight: 700,
        letterSpacing: "0.14em",
        textTransform: "uppercase",
        color: "#67e8f9",
        marginBottom: 10,
        display: "flex",
        alignItems: "center",
        gap: 8,
      },
    },
    children
  )
}

// ---------------------------------------------------------------------------
// preset metadata for the UI (icons + option labels)
// ---------------------------------------------------------------------------

const PRESET_META = {
  "kiro-default": {
    icon: ShieldCheck,
    tone: "#a78bfa",
    options: [],
  },
  "claude-local": {
    icon: Server,
    tone: "#34d399",
    options: [
      { key: "base_url", label: "Base URL", type: "text", hint: "OpenAI-compatible endpoint" },
      { key: "model", label: "Model", type: "text", hint: "e.g. qwen/qwen3.8-27b" },
      { key: "context", label: "Context window", type: "text", hint: "CLAUDE_CODE_MAX_CONTEXT_TOKENS - the server's real window (131072)" },
      { key: "max_output", label: "Max output", type: "text", hint: "CLAUDE_CODE_MAX_OUTPUT_TOKENS - max generation (16384)" },
    ],
  },
  "claude-aws": {
    icon: Cloud,
    tone: "#f59e0b",
    options: [
      { key: "region", label: "AWS region", type: "text", hint: "e.g. us-east-1" },
      { key: "profile", label: "AWS profile", type: "text", hint: "profile from ~/.aws" },
      { key: "model", label: "Bedrock model", type: "text", hint: "e.g. anthropic.claude-sonnet-4-5-20250929-v1:0" },
    ],
  },
  "opencode-zen": {
    icon: Zap,
    tone: "#22d3ee",
    options: [
      { key: "model", label: "Zen model", type: "select", hint: "free models are listed first; written into opencode.json as the active model" },
      { key: "key", label: "OpenCode API key", type: "password", hint: "stored in the app data dir (0600) and written into the 'zen' provider of ~/.config/opencode/opencode.json - never written to config.json. Leave blank to keep the stored key." },
    ],
  },
}

const PRESET_ORDER = ["kiro-default", "claude-local", "claude-aws", "opencode-zen"]

// ---------------------------------------------------------------------------
// page
// ---------------------------------------------------------------------------

export default function SISwitchBackendApp() {
  const [state, setState] = useState(null)
  const [presets, setPresets] = useState(null)
  const [selected, setSelected] = useState(null)
  const [opts, setOpts] = useState({})
  const [preview, setPreview] = useState(null)
  const [busy, setBusy] = useState(false)
  const [restoring, setRestoring] = useState(null)
  const [result, setResult] = useState(null)
  const [flashId, setFlashId] = useState(null)
  const [loadErr, setLoadErr] = useState(null)
  const previewTimer = useRef(null)

  const refresh = useCallback(async () => {
    try {
      const [s, p] = await Promise.all([getState(), getPresets()])
      setState(s)
      setPresets(p)
      setLoadErr(null)
    } catch (e) {
      setLoadErr(e.message)
    }
  }, [])

  useEffect(() => {
    refresh()
    const t = setInterval(refresh, 5000)
    return () => clearInterval(t)
  }, [refresh])

  // seed option defaults from the live state once we have it
  useEffect(() => {
    if (!state) return
    setOpts((prev) => {
      const env = (state.agent && state.agent.env) || {}
      const next = { ...prev }
      const lk = checks.local_knobs || {}
      if (!next["claude-local"])
        next["claude-local"] = {
          base_url: env.ANTHROPIC_BASE_URL || (checks.ninfer && checks.ninfer.url) || "http://127.0.0.1:1234",
          model: env.ANTHROPIC_MODEL || "qwen/qwen3.8-27b",
          context: lk.CLAUDE_CODE_MAX_CONTEXT_TOKENS || "131072",
          max_output: lk.CLAUDE_CODE_MAX_OUTPUT_TOKENS || "16384",
        }
      if (!next["claude-aws"])
        next["claude-aws"] = {
          region: "us-east-1",
          profile: (checks.aws && checks.aws.profiles && checks.aws.profiles[0]) || "default",
          model: "anthropic.claude-sonnet-4-5-20250929-v1:0",
        }
      const zenRef = checks && checks.zen_key && checks.zen_key.model_ref
      if (!next["opencode-zen"])
        next["opencode-zen"] = {
          model: typeof zenRef === "string" && zenRef.startsWith("zen/")
            ? zenRef.slice(4)
            : "big-pickle",
          key: "",
        }
      return next
    })
  }, [state])

  // live diff preview, debounced
  useEffect(() => {
    if (!selected) {
      setPreview(null)
      return
    }
    if (previewTimer.current) clearTimeout(previewTimer.current)
    previewTimer.current = setTimeout(async () => {
      try {
        setPreview(await previewSwitch(selected, opts[selected] || {}))
      } catch (e) {
        setPreview({ ok: false, error: e.message })
      }
    }, 300)
    return () => previewTimer.current && clearTimeout(previewTimer.current)
  }, [selected, opts])

  const doApplyPreset = async (id) => {
    if (!id) return
    setBusy(true)
    setResult(null)
    setFlashId(id)
    try {
      const res = await applySwitch(id, opts[id] || {})
      setResult({
        ok: true,
        msg: res.note,
        backup: res.backup,
        restart: res.restart_required
          ? "restart KiroCrew to activate (quit and reopen) - the new agent env / token caps are read at gateway spawn; a wedged gateway auto-respawns within ~1 min"
          : null,
      })
      setSelected(null)
      await refresh()
    } catch (e) {
      setResult({ ok: false, msg: e.message })
    } finally {
      setBusy(false)
      setTimeout(() => setFlashId(null), 1400)
    }
  }

  const doApply = () => doApplyPreset(selected)

  const doUndo = async () => {
    const b = state && state.backups && state.backups[0]
    if (!b) return
    await doRestore(b.id)
  }

  const doRestore = async (id) => {
    setRestoring(id)
    setResult(null)
    try {
      const res = await restoreBackup(id)
      setResult({ ok: true, msg: `restored backup ${id}: ${Object.keys(res.restored).join(", ")}` })
      await refresh()
    } catch (e) {
      setResult({ ok: false, msg: e.message })
    } finally {
      setRestoring(null)
    }
  }

  const setOpt = (presetId, key, value) =>
    setOpts((prev) => ({
      ...prev,
      [presetId]: { ...(prev[presetId] || {}), [key]: value },
    }))

  const agent = (state && state.agent) || {}
  const env = (agent.env && typeof agent.env === "object") ? agent.env : {}
  const detected = state ? state.detected_preset : null
  const gw = (state && state.gateway) || {}
  const checks = (state && state.checks) || {}

  const presetTitle = (id) =>
    (presets && presets.presets && presets.presets[id] && presets.presets[id].title) || id

  // zen model select options
  const zenModelOptions =
    presets && presets.zen_models
      ? [
          ...presets.zen_models.free.map((m) => ({ value: m, label: m + " (free)" })),
          ...presets.zen_models.paid.map((m) => ({ value: m, label: m + " (paid)" })),
        ]
      : []

  return h(
    "div",
    { className: "swp-root swp-fade-up" },
    h(NeonStyles),
    h(
      "div",
      { style: { maxWidth: 1100, margin: "0 auto", padding: "28px 22px 60px" } },
      // ---- header -------------------------------------------------------
      h(
        "div",
        { style: { display: "flex", alignItems: "center", gap: 14, marginBottom: 22, flexWrap: "wrap" } },
        h(Cpu, { size: 30, style: { color: "#22d3ee" } }),
        h(
          "div",
          { style: { flex: 1 } },
          h(
            "div",
            {
              className: "swp-title",
              style: { fontSize: 22, fontWeight: 800, letterSpacing: "0.06em", color: "#e0f2fe" },
            },
            "SI SWITCH BACKEND"
          ),
          h(
            "div",
            { style: { fontSize: 12, color: "#64748b", marginTop: 3 } },
            "switch the Kiro Crew agent backend - atomic writes, backups, gateway hot-reload"
          )
        ),
        detected && h(Chip, { tone: detected.startsWith("claude") ? "#34d399" : "#a78bfa" }, `current: ${detected}`),
        gw.active &&
          h(
            Chip,
            { tone: "#34d399", title: gw.hot_reload },
            h(Activity, { size: 11 }),
            "gateway live · hot-reload ~2s"
          ),
        state && (state.backups || []).length > 0 &&
          h(
            Button,
            {
              kind: "ghost",
              small: true,
              onClick: doUndo,
              disabled: restoring !== null,
              title: "restore the most recent backup (undo the last switch)",
            },
            h(RotateCcw, { size: 13 }),
            restoring ? "restoring…" : "undo last"
          )
      ),

      loadErr &&
        h(
          "div",
          {
            style: {
              ...cardStyle(),
              borderColor: "rgba(248,113,113,.5)",
              color: "#fca5a5",
              marginBottom: 16,
              display: "flex",
              gap: 8,
              alignItems: "center",
            },
          },
          h(XCircle, { size: 16 }),
          `cannot reach the app backend: ${loadErr}`
        ),

      result &&
        h(
          "div",
          {
            style: {
              ...cardStyle(),
              borderColor: result.ok ? "rgba(52,211,153,.45)" : "rgba(248,113,113,.45)",
              background: result.ok ? "rgba(52,211,153,.07)" : "rgba(248,113,113,.07)",
              marginBottom: 16,
              display: "flex",
              gap: 8,
              alignItems: "flex-start",
              color: result.ok ? "#86efac" : "#fca5a5",
              fontSize: 12,
            },
          },
          result.ok ? h(CheckCircle2, { size: 15 }) : h(XCircle, { size: 15 }),
          h(
            "div",
            { style: { flex: 1 } },
            result.msg,
            result.restart &&
              h(
                "div",
                { style: { color: "#fbbf24", marginTop: 4, fontWeight: 600 } },
                result.restart
              ),
            result.backup &&
              h(
                "div",
                { style: { fontFamily: MONO, fontSize: 11, color: "#64748b", marginTop: 4 } },
                `backup ${result.backup.id} · ${Object.entries(result.backup.sizes || {})
                  .map(([f, n]) => `${f} ${n} B`)
                  .join(" · ")}`
              )
          ),
          h(
            "span",
            {
              style: { cursor: "pointer", color: "#64748b", fontSize: 13, lineHeight: "14px" },
              onClick: () => setResult(null),
              title: "dismiss",
            },
            "✕"
          )
        ),

      // ---- current state -------------------------------------------------
      state &&
        h(
          "div",
          { style: { ...cardStyle(), marginBottom: 18, className: "swp-card" } },
          h(sectionTitle, null, h(ShieldCheck, { size: 14 }), "current agent block"),
          h(
            "div",
            { style: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))", gap: 10 } },
            h(
              "div",
              { style: { ...miniCard() } },
              miniLabel("provider"),
              miniVal(agent.provider || "—")
            ),
            h(
              "div",
              { style: { ...miniCard() } },
              miniLabel("acp_backend"),
              miniVal(agent.acp_backend === "" ? "(empty → kiro)" : agent.acp_backend || "—")
            ),
            h(
              "div",
              { style: { ...miniCard() } },
              miniLabel("member_acp_backend"),
              miniVal(agent.member_acp_backend || "—")
            ),
            h(
              "div",
              { style: { ...miniCard() } },
              miniLabel("model / cc_model"),
              miniVal(`${agent.model || "—"}${agent.cc_model ? " · " + agent.cc_model : ""}`)
            )
          ),
          Object.keys(env).length > 0 &&
            h(
              "div",
              { style: { marginTop: 12 } },
              miniLabel("agent.env"),
              h(
                "div",
                { style: { display: "flex", flexDirection: "column", gap: 4, marginTop: 6 } },
                ...Object.entries(env).map(([k, v]) =>
                  h(
                    "div",
                    {
                      key: k,
                      style: {
                        fontFamily: MONO,
                        fontSize: 12,
                        color: "#a5f3fc",
                        background: "rgba(34,211,238,.06)",
                        border: "1px solid rgba(34,211,238,.18)",
                        borderRadius: 6,
                        padding: "4px 8px",
                        overflowWrap: "anywhere",
                      },
                    },
                    h("span", { style: { color: "#67e8f9" }}, k),
                    h("span", { style: { color: "#64748b" }}, " = "),
                    v
                  )
                )
              )
            ),
          (state.warnings || []).length > 0 &&
            h(
              "div",
              {
                style: {
                  marginTop: 12,
                  display: "flex",
                  gap: 8,
                  alignItems: "center",
                  color: "#fbbf24",
                  fontSize: 12,
                },
              },
              h(AlertTriangle, { size: 14 }),
              ...state.warnings
            ),
          (state.pinned_cc_models || []).length > 0 &&
            h(
              "div",
              { style: { marginTop: 8, fontSize: 11, color: "#64748b" } },
              "gateway-managed cc_model pins: ",
              state.pinned_cc_models.map((p) => `${p.agent} → ${p.cc_model}`).join(" · ")
            )
        ),

      // ---- health strip --------------------------------------------------
      state &&
        h(
          "div",
          { style: { display: "flex", gap: 10, flexWrap: "wrap", marginBottom: 18 } },
          healthChip("ninfer", checks.ninfer),
          healthChip("claude CLI", checks.claude_cli),
          healthChip("aws", checks.aws),
          healthChip("opencode", checks.opencode),
          healthChip("zen key", checks.zen_key)
        ),

      // ---- section header above preset cards -------------------------------
      h(
        "div",
        { style: { marginBottom: 6 } },
        h(sectionTitle, null, h(Zap, { size: 14 }), "backend presets"),
        h(
          "div",
          { style: { fontSize: 11, color: "#64748b", marginTop: -4 } },
          "click a ready preset to switch the agent backend · atomic writes with automatic backup"
        )
      ),

      // ---- preset cards (one-click when ready) ---------------------------
      h(
        "div",
        { style: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(250px, 1fr))", gap: 14, marginBottom: 18 } },
        ...PRESET_ORDER.map((id) => {
          const meta = PRESET_META[id]
          const Icon = meta.icon
          const active = selected === id
          const isCurrent = detected === id
          const o = opts[id] || {}
          const rd = presetReadiness(id, checks)
          const chips = valueChips(id, o, checks)
          return h(
            "div",
            {
              key: id,
              className: `swp-card ${active ? "swp-card-active" : ""} ${flashId === id ? "swp-flash" : ""}`,
              style: { ...cardStyle(active), cursor: "pointer" },
              onClick: () => (rd.level === "ok" ? doApplyPreset(id) : setSelected(id)),
            },
            h(
              "div",
              { style: { display: "flex", alignItems: "center", gap: 8, marginBottom: 6 } },
              h(Icon, { size: 18, style: { color: meta.tone } }),
              h(
                "div",
                { style: { fontSize: 14, fontWeight: 700, color: "#e2e8f0", flex: 1 } },
                presetTitle(id)
              ),
              h(
                "span",
                {
                  title: rd.note || "ready — click to switch",
                  style: { display: "inline-flex" },
                },
                h(Dot, { tone: RD_TONE[rd.level], pulse: rd.level === "block", size: 8 })
              ),
              isCurrent && h(Chip, { tone: "#34d399" }, "current")
            ),
            h(
              "div",
              { style: { fontSize: 12, color: "#94a3b8", lineHeight: 1.5, marginBottom: 8, minHeight: 40 } },
              (presets && presets.presets && presets.presets[id] && presets.presets[id].summary) || ""
            ),
            chips.length > 0 &&
              h(
                "div",
                { style: { display: "flex", gap: 6, flexWrap: "wrap", marginBottom: 8 } },
                ...chips
              ),
            rd.note &&
              h(
                "div",
                {
                  style: {
                    fontSize: 11,
                    color: RD_TONE[rd.level],
                    marginBottom: 8,
                    display: "flex",
                    gap: 6,
                    alignItems: "flex-start",
                    lineHeight: 1.4,
                  },
                },
                h(AlertTriangle, { size: 11, style: { marginTop: 2, flexShrink: 0 } }),
                rd.note
              ),
            h(
              "div",
              { style: { display: "flex", alignItems: "center", justifyContent: "space-between" } },
              h(
                "span",
                {
                  style: {
                    fontSize: 11,
                    fontWeight: 700,
                    color: rd.level === "ok" ? "#34d399" : "#64748b",
                  },
                },
                rd.level === "ok" ? "click to switch" : "click to configure"
              ),
              h(
                "span",
                {
                  style: { fontSize: 11, fontWeight: 700, color: "#67e8f9", cursor: "pointer" },
                  onClick: (e) => {
                    e.stopPropagation()
                    setSelected(id)
                  },
                },
                "tweak"
              )
            )
          )
        })
      ),

      // ---- diff + apply --------------------------------------------------
      (selected || preview) &&
        h(
          "div",
          { style: { ...cardStyle(selected === detected), className: "swp-card", marginBottom: 18 } },
          h(
            sectionTitle,
            null,
            h(ArrowRight, { size: 14 }),
            selected ? `switch to: ${presetTitle(selected)}` : "preview"
          ),
          selected &&
            optionFields(
              selected,
              PRESET_META[selected],
              opts[selected] || {},
              setOpt,
              zenModelOptions,
              presets && presets.defaults,
              checks.zen_key && checks.zen_key.stored
            ),
          selected && presetReadiness(selected, checks).note &&
            h(
              "div",
              {
                style: {
                  fontSize: 11,
                  color: RD_TONE[presetReadiness(selected, checks).level],
                  marginBottom: 10,
                  display: "flex",
                  gap: 6,
                  alignItems: "center",
                },
              },
              h(AlertTriangle, { size: 11 }),
              presetReadiness(selected, checks).note
            ),
          preview && preview.ok === false &&
            h("div", { style: { color: "#fca5a5", fontFamily: MONO, fontSize: 12 } }, preview.error),
          preview && preview.ok &&
            h(
              "div",
              { style: { display: "flex", flexDirection: "column", gap: 12 } },
              diffBlock("agent fields", preview.diff.agent),
              h(
                "div",
                { style: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 } },
                envDiffList("env added", preview.diff.env.added, "#34d399"),
                envDiffList("env removed", preview.diff.env.removed, "#f87171"),
                envDiffList("env changed", preview.diff.env.changed, "#fbbf24"),
                envDiffList("env kept", preview.diff.env.kept, "#475569")
              ),
              (preview.side_effects || []).length > 0 &&
                h(
                  "div",
                  { style: { fontSize: 12, color: "#a5f3fc" } },
                  h("div", { style: { fontWeight: 700, marginBottom: 4 } }, "side effects"),
                  ...preview.side_effects.map((s) =>
                    h("div", { key: s, style: { display: "flex", gap: 6, alignItems: "center" } },
                      h(KeyRound, { size: 12 }), s)
                  )
                )
            ),
          h(
            "div",
            { style: { display: "flex", gap: 10, marginTop: 14, flexWrap: "wrap" } },
            h(
              Button,
              { kind: "ok", onClick: doApply, disabled: busy || !selected },
              busy ? h(Loader2, { size: 14, style: { animation: "swp-spin 1s linear infinite" } }) : h(ShieldCheck, { size: 14 }),
              busy ? "applying…" : "apply switch"
            ),
            h(
              "div",
              { style: { fontSize: 11, color: preview && preview.ok && preview.restart_required ? "#fbbf24" : "#64748b", alignSelf: "center" } },
              preview && preview.ok && preview.restart_required
                ? "writes under the shared lock · auto-backup · gateway restart required after applying"
                : "writes config.json under the shared lock · auto-backup · gateway hot-reloads in ~2 s"
            )
          )
        ),

      // ---- backups -------------------------------------------------------
      state && (state.backups || []).length > 0 &&
        h(
          "div",
          { style: { ...cardStyle(), className: "swp-card" } },
          h(sectionTitle, null, h(RotateCcw, { size: 14 }), "backups"),
          h(
            "div",
            { style: { display: "flex", flexDirection: "column", gap: 6 } },
            ...state.backups.map((b) =>
              h(
                "div",
                {
                  key: b.id,
                  style: {
                    display: "flex",
                    alignItems: "center",
                    gap: 10,
                    fontFamily: MONO,
                    fontSize: 12,
                    padding: "6px 10px",
                    borderRadius: 8,
                    background: "rgba(34,211,238,.04)",
                    border: "1px solid rgba(34,211,238,.14)",
                  },
                },
                h("span", { style: { color: "#67e8f9" }}, b.id),
                h("span", { style: { color: "#94a3b8" }}, `→ ${b.preset}`),
                h("span", { style: { color: "#64748b", flex: 1 }}, fmtTime(b.created_at)),
                h(
                  Button,
                  {
                    kind: "ghost",
                    small: true,
                    disabled: restoring === b.id,
                    onClick: () => doRestore(b.id),
                  },
                  restoring === b.id ? "restoring…" : "restore"
                )
              )
            )
          )
        )
    )
  )
}

// ---------------------------------------------------------------------------
// small render helpers
// ---------------------------------------------------------------------------

function dkey(presetId, optKey) {
  const map = {
    "claude-local": { base_url: "ninfer_url", model: "local_model", context: "local_context", max_output: "local_max_output" },
    "claude-aws": { region: "aws_region", profile: "aws_profile", model: "bedrock_model" },
    "opencode-zen": { model: "zen_model" },
  }
  return map[presetId] && map[presetId][optKey]
}

function miniCard() {
  return {
    background: "rgba(34,211,238,.04)",
    border: "1px solid rgba(34,211,238,.16)",
    borderRadius: 10,
    padding: "8px 10px",
  }
}
function miniLabel(t) {
  return h(
    "div",
    { style: { fontSize: 10, fontWeight: 700, letterSpacing: "0.12em", textTransform: "uppercase", color: "#67e8f9", marginBottom: 3 } },
    t
  )
}
function miniVal(t) {
  return h("div", { style: { fontFamily: MONO, fontSize: 13, color: "#e2e8f0", overflowWrap: "anywhere" } }, t)
}

function healthChip(label, c) {
  let tone = "#64748b"
  let text = "n/a"
  if (c) {
    if (label === "ninfer") {
      tone = c.online ? "#34d399" : "#f87171"
      text = c.online
        ? `online · ${c.url}`
        : c.error || "offline"
      if ((c.models || []).length) text += ` · ${c.models.length} models`
    } else if (label === "claude CLI") {
      tone = c.found ? "#34d399" : "#fbbf24"
      text = c.found ? `found · ${c.path}` : "not on PATH"
    } else if (label === "aws") {
      tone = c.credentials_file ? "#34d399" : "#fbbf24"
      text = c.credentials_file
        ? `profiles: ${(c.profiles || []).join(", ") || "?"}`
        : "no ~/.aws/credentials"
    } else if (label === "opencode") {
      if (c.found) {
        if (c.major_ok === false) {
          tone = "#f87171"
          text = `v${c.version || "?"} · major ${c.major} (gateway needs 1)`
        } else if (c.major_ok === true) {
          tone = "#34d399"
          text = `v${c.version} · ok`
        } else {
          tone = "#fbbf24"
          text = c.issue || `v${c.version || "?"}`
        }
      } else {
        tone = "#f87171"
        text = "not found"
      }
    } else if (label === "zen key") {
      tone = c.stored ? "#34d399" : "#64748b"
      text = c.stored
        ? `stored${c.in_opencode_json ? " · in opencode.json" : ""}`
        : "not stored"
    }
  }
  return h(
    "div",
    {
      style: {
        display: "inline-flex",
        alignItems: "center",
        gap: 7,
        fontSize: 11,
        fontFamily: MONO,
        color: "#cbd5e1",
        background: "rgba(5,7,18,.72)",
        border: "1px solid rgba(34,211,238,.18)",
        borderRadius: 999,
        padding: "4px 12px",
      },
      title: text,
    },
    h(Dot, { tone, pulse: tone === "#34d399", size: 7 }),
    h("span", { style: { color: tone, fontWeight: 700 }}, label),
    h("span", { style: { color: "#64748b", maxWidth: 260, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}, text)
  )
}

function diffBlock(title, changes) {
  const entries = Object.entries(changes || {})
  return h(
    "div",
    {},
    h("div", { style: { fontSize: 11, fontWeight: 700, letterSpacing: "0.12em", textTransform: "uppercase", color: "#67e8f9", marginBottom: 6 } }, title),
    entries.length === 0
      ? h("div", { style: { fontSize: 12, color: "#475569" } }, "no changes")
      : h(
          "div",
          { style: { display: "flex", flexDirection: "column", gap: 4 } },
          ...entries.map(([k, v]) =>
            h(
              "div",
              {
                key: k,
                style: {
                  fontFamily: MONO,
                  fontSize: 12,
                  background: "rgba(5,7,18,.6)",
                  border: "1px solid rgba(34,211,238,.14)",
                  borderRadius: 6,
                  padding: "4px 8px",
                  overflowWrap: "anywhere",
                },
              },
              h("span", { style: { color: "#67e8f9" }}, k),
              h("span", { style: { color: "#64748b" }}, "  "),
              h("span", { style: { color: "#f87171", textDecoration: "line-through" }}, String(v.from === undefined ? "∅" : v.from)),
              h("span", { style: { color: "#64748b", margin: "0 6px" }}, "→"),
              h("span", { style: { color: "#34d399" }}, String(v.to === undefined ? "∅" : v.to))
            )
          )
        )
  )
}

function envDiffList(title, map, tone) {
  const entries = Object.entries(map || {})
  return h(
    "div",
    {},
    h("div", { style: { fontSize: 11, fontWeight: 700, letterSpacing: "0.12em", textTransform: "uppercase", color: tone, marginBottom: 6 } }, title),
    entries.length === 0
      ? h("div", { style: { fontSize: 12, color: "#475569" } }, "—")
      : h(
          "div",
          { style: { display: "flex", flexDirection: "column", gap: 4 } },
          ...entries.map(([k, v]) => {
            const val =
              typeof v === "object" && v !== null
                ? [
                    h("span", { key: "f", style: { color: "#f87171" } }, String(v.from)),
                    h("span", { key: "a", style: { color: "#64748b", margin: "0 4px" } }, "→"),
                    h("span", { key: "t", style: { color: "#34d399" } }, String(v.to)),
                  ]
                : String(v)
            return h(
              "div",
              {
                key: k,
                style: {
                  fontFamily: MONO,
                  fontSize: 12,
                  color: tone,
                  background: "rgba(5,7,18,.6)",
                  border: `1px solid ${tone}2e`,
                  borderRadius: 6,
                  padding: "4px 8px",
                  overflowWrap: "anywhere",
                  textDecoration: title === "env removed" ? "line-through" : "none",
                },
              },
              h("span", {}, k),
              h("span", { style: { color: "#64748b" } }, " = "),
              val
            )
          })
        )
  )
}

// ---------------------------------------------------------------------------
// preset readiness + card value chips
// ---------------------------------------------------------------------------

const RD_TONE = { ok: "#34d399", warn: "#fbbf24", block: "#f87171" }

function presetReadiness(id, checks) {
  switch (id) {
    case "kiro-default":
      return { level: "ok", note: null }
    case "claude-local": {
      const n = checks.ninfer
      return n && n.online
        ? { level: "ok", note: null }
        : {
            level: "warn",
            note: `local inference server is offline${n && n.url ? ` (${n.url})` : ""} — the local backend won't respond until it's up`,
          }
    }
    case "claude-aws":
      return checks.aws && checks.aws.credentials_file
        ? { level: "ok", note: null }
        : { level: "warn", note: "no ~/.aws/credentials found — Bedrock calls will fail auth" }
    case "opencode-zen": {
      if (!checks.opencode || !checks.opencode.found)
        return { level: "block", note: "opencode binary not found on PATH" }
      if (checks.opencode.major_ok === false)
        return {
          level: "block",
          note: `opencode v${checks.opencode.version} — the gateway only accepts major 1 (install opencode-ai@1)`,
        }
      if (!checks.zen_key || !checks.zen_key.stored)
        return { level: "warn", note: "no zen key stored yet" }
      return { level: "ok", note: null }
    }
    default:
      return { level: "ok", note: null }
  }
}

function shortUrl(u) {
  if (!u) return ""
  return String(u).replace(/^https?:\/\//, "")
}

function valueChips(id, o, checks) {
  const chips = []
  const push = (key, label, value, tone) =>
    chips.push(h(Chip, { key, tone: tone || "#94a3b8" }, `${label} ${value}`))
  if (id === "claude-local") {
    push("base", "base", shortUrl(o.base_url))
    push("model", "model", o.model)
  } else if (id === "claude-aws") {
    push("profile", "profile", o.profile)
    push("model", "model", o.model)
  } else if (id === "opencode-zen") {
    push("model", "model", o.model)
    if (checks.zen_key && checks.zen_key.stored)
      chips.push(h(Chip, { key: "key", tone: "#34d399" }, h(KeyRound, { size: 10 }), "key stored"))
    else chips.push(h(Chip, { key: "key", tone: "#fbbf24" }, "no key"))
  }
  return chips
}

// option inputs, rendered in the detail panel (the cards stay input-free)
function optionFields(id, meta, o, setOpt, zenModelOptions, defaults, zenStored) {
  if (!meta.options.length) return null
  return h(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: 8, marginBottom: 12 } },
    ...meta.options.map((opt) => {
      if (opt.type === "select")
        return h(
          Field,
          { key: opt.key, label: opt.label, hint: opt.hint },
          h(
            "select",
            {
              className: "swp-input",
              style: { ...inputStyle, cursor: "pointer" },
              value: o[opt.key] || (zenModelOptions[0] ? zenModelOptions[0].value : ""),
              onChange: (e) => setOpt(id, opt.key, e.target.value),
            },
            zenModelOptions.map((m) => h("option", { key: m.value, value: m.value }, m.label))
          )
        )
      if (opt.type === "password")
        return h(
          Field,
          { key: opt.key, label: opt.label, hint: opt.hint },
          h(
            "div",
            { style: { display: "flex", gap: 8, alignItems: "center" } },
            h(
              "input",
              {
                className: "swp-input",
                style: { ...inputStyle, flex: 1 },
                type: "password",
                value: o[opt.key] || "",
                placeholder: zenStored ? "stored" : "opencode.ai API key",
                onChange: (e) => setOpt(id, opt.key, e.target.value),
              }
            ),
            zenStored && h(KeyRound, { size: 14, style: { color: "#34d399" } })
          )
        )
      return h(
        Field,
        { key: opt.key, label: opt.label, hint: opt.hint },
        h(
          "input",
          {
            className: "swp-input",
            style: inputStyle,
            value: o[opt.key] || "",
            placeholder: defaults && defaults[dkey(id, opt.key)] ? defaults[dkey(id, opt.key)] : "",
            onChange: (e) => setOpt(id, opt.key, e.target.value),
          }
        )
      )
    })
  )
}
