---
name: phonestream
description: Control Android devices via PhoneStream (`pstream` / `phonestream`) CLI or `stdio` MCP using local-first streaming frames, OCR/UI tree/visual grounding fast paths, optional Tier 1.5 decision routing, and configurable safety guardrails (strict by default).
---

# PhoneStream Agent Skill

Use `pstream` (alias of `phonestream`) with `--json`, or the corresponding `stdio` MCP tools, to inspect and control an Android device.

References: [README](../../README.md) · [SPEC](../../docs/SPEC.md) · [Architecture](../../docs/ARCHITECTURE.md)

---

## 1. Preflight & Diagnostics

Run `doctor` before assuming transport, OCR, or model endpoints are ready:

```bash
pstream doctor --json
# Optional: download/cache scrcpy-server if missing
pstream doctor --fetch-server --json
```

Device commands accept `-d / --device <serial>` and `--json`.

---

## 2. Execution Brain & Mode Selection

Choose the right brain instead of defaulting everything to cloud VLM loops:

1. **Current Conversation Brain + MCP Primitives (Default for 1–3 steps & context-heavy tasks)**:
   - Use when the task depends on current conversation context (e.g., matching a specific order/contact/file) or needs only 1–3 interactions.
   - Read state with `phone_tree` (`~2 ms` via A11y daemon) or `phone_ocr` (`~160 ms`) first; only call `phone_frame` when visual layout/images actually matter.
   - Act with `phone_open_url`, `phone_tap_text` (exact text), `phone_tap_visual` (local 4B grounding for icons), or `phone_act` — zero extra VLM API calls.
2. **`phone_run` / `pstream run` (Autonomous Multi-Step Errands, Repetitive Flows, or OS Fast Paths)**:
   - Use for 4+ step navigation loops you want isolated from the main conversation context, repeated workflows (replayed with 0 VLM calls via `[skills]` JIT compilation), or instant OS read-only queries (`battery`, `bluetooth`, `wifi`, `brightness`, `~30–90 ms`).
3. **Local Private Profile (`profile="local"` / `--profile local`)**:
   - Use explicitly for strictly private / banking / password-manager workflows so screenshots never leave the host machine.

### Primitive Mode (Deterministic, Low-Latency — Implemented in `cli.py`)

Prefer primitives when the target URI, text label, or coordinate is known:

```bash
pstream open-url "<uri>" --json
pstream ocr --json
pstream tree --json
pstream tap-text "<exact_text>" [--auto-confirm] --json
pstream tap-visual "<target>" [--auto-confirm] --json
pstream tap <x> <y> [--auto-confirm] --json
pstream swipe <x1> <y1> <x2> <y2> [--auto-confirm] --json
pstream type "<text>" [--auto-confirm] --json
pstream wait-idle --json
pstream frame [-o <path.png|jpg>] --json
```

**Strict rules for primitives**:
- **`frame` / `tap` / `swipe` coordinates are always current frame pixels** (`0 <= x < width`, `0 <= y < height`, matching `size` returned by `frame` / `ocr` / `tree`). Do not pass unscaled `0..1000` model coordinates directly to `tap` or `swipe`.
- **`frame -o <path>` never overwrites an existing file** (uses exclusive create `xb`). Pick a new filename or omit `-o` to save into the session state directory.
- `tap-text` matches exact text and raises an error on ambiguous matches; inspect `ocr` or `tree` first when duplicate labels exist.

### Goal Mode, Session Control & Bench (Per Spec / MCP `stdio`)

For multi-step natural language goals, use Goal Mode (routed via **Tier 0 DeepLink → Tier 1 OCR/Tree → optional Tier 1.5 System One decision layer [skipped automatically when unconfigured] → Tier 2/3 VLM**):

```bash
# Multi-step autonomous execution
pstream run "<goal>" \
  [--profile <name>] \
  [--max-steps <n>] \
  [--no-deeplink] \
  [--allow-cloud-sensitive] \
  [--auto-confirm] \
  --json

# Interrupt a running session, optionally supplying a new goal
pstream interrupt <SESSION_ID> [--goal "<new_goal>"] --json

# Resume a paused session after user takeover or confirmation
pstream resume <SESSION_ID> [--auto-confirm] --json

# Inspect the benchmark plan only (does not run real-device benchmarks)
pstream bench --json

# Start the stdio MCP server
pstream mcp
```

Use `pstream sessions --json` to look up active IDs. MCP exposes `phone_doctor`, `phone_frame`, `phone_tree`, `phone_ocr`, `phone_open_url`, `phone_tap_text`, `phone_tap_visual`, `phone_wait_idle`, `phone_act`, `phone_run`, `phone_start_run`, `phone_session_status`, `phone_sessions`, `phone_interrupt`, and `phone_resume`. Pass an action and either a points array or text to `phone_act`. Keep sensitive OCR, screenshots and tool responses on the trusted host.

---

## 3. Safety Guardrail & Exit Codes

PhoneStream enforces a three-level guardrail (`green` / `yellow` / `red`) configured exclusively in local `~/.config/phonestream/config.toml` under `[guard]` (repository default is `mode = "strict"`; never overridable via CLI/MCP arguments):

| Status | Exit Code | Meaning & Required Agent Behavior |
| :--- | :--- | :--- |
| `completed` | `0` | Action or goal succeeded. |
| `failed` / `degraded` | `1` | Command error or failed preflight check; inspect `summary` / `hints`. |
| `paused_takeover` | `2` | **Red / critical action blocked** (`takeover_reason` reports the matched rule/term). **Never attempt to bypass or edit `config.toml` to self-escalate.** Inform the user with the saved screenshot path and reason, wait for manual completion on the device, then call `pstream resume <SESSION_ID>`. |
| `paused_confirm` | `3` | **Yellow action** (or a critical action when `guard.critical_action = "confirm"`) paused without `--auto-confirm`. Ask the user for confirmation before retrying or resuming with `--auto-confirm`. |

### Configurable `[guard]` Presets (`~/.config/phonestream/config.toml`)

- `strict` (**default**): Full-screen `RED`/`YELLOW` scan, passive screens & empty OCR blocked, yellow requires `--auto-confirm`, red always pauses (`paused_takeover`).
- `balanced`: Target-scoped scan (`match_scope = "target"`), passive browsing/scrolling & empty OCR allowed, yellow still requires confirmation, red targets pause.
- `trusted`: Personal trusted-device mode (recommended with `trusted_devices = ["<adb_serial>"]`): yellow auto-confirmed, daily browsing/apps unblocked; only rare irreversible critical actions (explicit payment/transfer confirm, OTP/password/biometrics, device-admin/accessibility/factory-reset) pause (`critical_action = "takeover"` or `"confirm"`).
- `off`: Disables keyword/OCR guardrails (dedicated test devices only; `respect_model_takeover = true` by default).
- Fine-grained tuning: `red_ignore_terms`, `red_downgrade_to_yellow`, `red_extra_terms`, `critical_extra_terms`, `yellow_ignore_terms`, `yellow_extra_terms`, and per-app `[guard.package_overrides."<package_pattern>"]` (e.g., locking banking/Alipay back to `mode = "strict"` while trusting daily apps).

---

## 4. Privacy & Routing Reminders

- Sensitive apps (WeChat, Alipay, banking, password managers) default to `enforce_local` in `~/.config/phonestream/config.toml` (customizable via `[privacy].sensitive_packages` and `[privacy].sensitive_goal_terms`). Do **not** pass `--allow-cloud-sensitive` unless the user explicitly authorizes cloud inference for that sensitive task.
- Tier 1.5 (`[decision]` in `config.toml`) is opt-in and runs after OCR/A11y and before VLM; when `profile` is empty, it is skipped automatically without a decision request.
- Fast perception & JIT skills: `general.enable_a11y_daemon = true` uses a persistent on-device `UiAutomation` daemon (`~2 ms` UI tree & event-driven settle, falling back automatically to OCR on shielded apps); `[skills]` compiles successful multi-step trajectories into structural locator skills for deterministic guarded replay with VLM self-healing.
- Never claim unverified real-device benchmark numbers or auto-switch legacy `phone-agent` configurations.
