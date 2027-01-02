<div align="center">

# Co-Work Compendium

Coordinate multiple AI CLI subscriptions, track each run in a native Swift 6 macOS HUD or a zero-build live Web SSE console, and enforce cross-family blind review with code-level delivery gates.

[![Version](https://img.shields.io/badge/Version-3.3.0-2563eb)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](pyproject.toml)
[![macOS HUD](https://img.shields.io/badge/macOS_HUD-Swift_6_Native-f05138)](#visual-gallery)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP_%2F_stdio-475569)](#mcp)
[![Tests](https://img.shields.io/badge/Tests-931_passed-16803c)](tests/)
[![License](https://img.shields.io/badge/License-MIT-475569)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md) · [Interactive Compendium](docs/index.html) · [FAQ](FAQ.md)

<img src="docs/assets/showcase/pill-demo.gif" width="820" alt="macOS HUD showing dispatch, quota and completion">

Follow a task from dispatch to completion · [1080p demo](docs/assets/showcase/demo-v3.mp4) · [latest release](https://github.com/stilljade/cowork-compendium/releases/latest)

</div>

## Why Co-Work Compendium

| Pain Point | Code-Enforced Mechanism | Measured Outcome |
| --- | --- | --- |
| Same-family reviewers can miss the author's mistakes | `gate check-role` checks families. `gate check-delivery` verifies the HMAC receipt from `check --bind`. | Same-family pairs fail. Changing a verified file invalidates the receipt. |
| Sessions repeat the same 429 | Official quota probes, shared `state/quota_cooldowns.json` and `avoid_windows` | Other sessions see the cooldown and avoid dispatch during configured peak hours. |
| Headless context grows and routine jobs use premium tiers | Dynamic ROI routing (`routing_engine.py`), execution mode toggle, timed Codex speed tiers and all-member headless slimming | Baseline input tokens fell across CLIs while `AGENTS.md` and `config/guide.json` load details on demand. Interactive sessions are unchanged. |
| Background agents are hard to inspect | Upgraded Swift 6 macOS HUD, live Web SSE console with calibrated metrics, `monitor` and `watch` | Track cache-hit, net-input and first-pass metrics, switch execution modes, handle wake reconnects or take over via `manage.py resume --stop-running`. |
| Prompt rules drift and redundant comments accumulate | A standard-library-only Python core enforces `pm decide`, `frozen_guard.py`, `council_seats` and `annotation_guard`. | 931 tests passed, 0 skipped. |

**Headless input delta** · Codex -16.5% · DeepSeek ≈-39% · Claude -50.7% · Gemini Pi -63.0%. Savings depend on local MCP servers and installed skills. Timed `high_quality` reserves top tiers for `architecture`, `core_review`, `decision` and `breakthrough`.

## Quick Start

- Python 3.10+ and Git
- Installed, authenticated CLIs from two families for independent review
- Optional `.[mcp]` extra for the local server, console and HUD
- macOS 14+ and Swift 6 (`swiftc`) for the HUD only

**1. Clone and select your CLIs.** The wizard discovers installed clients and prompts for team members and a project manager (PM).

```bash
git clone https://github.com/stilljade/cowork-compendium.git
cd cowork-compendium
python3 -B manage.py init
```

To preview, use `python3 -B manage.py init --dry-run`. For scripted setup, use `python3 -B manage.py init --members claude,codex --pm claude`. Review eligibility follows the configured model family for each client.

**2. Check the environment and run the suite.**

```bash
python3 -B manage.py doctor --json
python3 -B manage.py check --workers 4 --json
```

P4 runs up to four isolated workers by default (`--workers 4`). It assigns the longest estimated test files first (LPT) and transparently reuses Swift builds through a strong-key cache. To reproduce a failure serially, run `python3 -B manage.py check --workers 1 --json`.

### MCP

**3. Optionally start the console and HUD.** MCP supports Streamable HTTP and stdio. Both views use the local HTTP service at `127.0.0.1:8765`. Run the last command only on macOS.

```bash
python3 -m venv tools/.venv
tools/.venv/bin/python -m pip install '.[mcp]'
bash tools/restart_cowork_http_mcp.sh
python3 -B manage.py ui --open
python3 -B manage.py pill start
```

## Core Capabilities

| Component | What it does |
| --- | --- |
| Native Swift 6 macOS HUD | Floating capsule with execution mode toggle, disconnect indicator, wake reconnect, model, effort and quota. |
| Zero-build Web SSE console | Stream dispatch events and logs with calibrated cache-hit, net-input and first-pass metrics. |
| Adapters | Nine CLI adapters (`agy`, `claude`, `codex`, `deepseek`, `doubao`, `codebuddy`, `quick`, `grok`, `pi`), a PM-only desktop entry (`antigravity`) and two optional Web media channels (`google_flow`, `chatgpt_web`). |
| Routing and context | Dynamic ROI routing (`routing_engine.py`), timed Codex speed tiers, all-member headless slimming and 5MB MCP log rotation. |
| Browser guardrail | Zero-conflict read-only browser policy (`browser_policy.py` and `browser_runtime/browsers.json`). |
| Quotas | Probe official sources where available, apply automatic cooldowns and avoid peak windows. |
| Session control | Observe with read-only `watch`, rotate sessions, take over mid-run or bring Terminal to the foreground in one click. |
| Code-First gates | Route with `pm decide`, enforce `council_seats`, protect frozen paths (`frozen_guard.py`), bind checks with HMAC and reject redundant annotations. |

## Who It's For

**Good fit** for independent developers and engineers who already pay for several AI CLIs and want one local record of execution, review and verification.

**Poor fit** if you work entirely in one IDE or need a hosted multi-tenant SaaS platform.

## Visual Gallery

<table>
  <tr>
    <td colspan="2" align="center" valign="top">
      <strong>Overview</strong><br>
      <img src="docs/assets/showcase/hero-overview.png" alt="Overview" width="100%">
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center" valign="top">
      <strong>Dispatch animation</strong><br>
      <img src="docs/assets/showcase/pill-flight.png" alt="Dispatch animation" width="100%">
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>Team quotas</strong><br>
      <img src="docs/assets/showcase/pill-team.png" alt="Team quotas" width="100%">
    </td>
    <td width="50%" align="center" valign="top">
      <strong>Member usage</strong><br>
      <img src="docs/assets/showcase/pill-member.png" alt="Member usage" width="100%">
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>Live dashboard</strong><br>
      <img src="docs/assets/showcase/web-dashboard.png" alt="Live dashboard" width="100%">
    </td>
    <td width="50%" align="center" valign="top">
      <strong>Interactive compendium</strong><br>
      <img src="docs/assets/showcase/docs-compendium.png" alt="Interactive compendium" width="100%">
    </td>
  </tr>
</table>

## Advanced Usage

### Full Team Workflow

| Command | Purpose |
| --- | --- |
| `run` | Preview or launch a task. Supply the task kind, profile, goal, scope, deliverable, verification and stop criteria to create a card on launch. |
| `status --task-id` | Inspect attempts and active runs for one task. |
| `accept --run-check` | Check the reviewed files and bind the result to the author and reviewer attempts in the contract. |

Use an active Codex session with the independent AGY worker enabled. Set `SESSION_ID` to the current session ID. This example adds a regression test for Chinese README links.

```bash
task=readme-links
file=tests/test_public_audit.py
python3 -B manage.py sessions claim --main-cli codex --session-id "${SESSION_ID:?}"
python3 -B manage.py status --json
python3 -B manage.py pm decide --task-kind code --task-profile core_review --risk high --verifiability strong --json
python3 -B manage.py pm start --task-id "$task" --mode auto --reviewer agy_worker \
  --task-kind code --task-profile core_review --risk high --verifiability strong \
  --goal "Detect broken Chinese README links" --scope "$file" \
  --deliverable "Regression test" --verify "python3 -B manage.py check --json" --stop "No commits"
python3 -B manage.py gate check-role --author codex --reviewer agy_worker
python3 -B manage.py quota mode --member codex --mode high_quality --duration 30m
python3 -B manage.py run --task-id "$task" --prompt "Test missing files and anchors" --dry-run
python3 -B manage.py run --task-id "$task" --prompt "Test missing files and anchors"
python3 -B manage.py status --task-id "$task" --json
```

For `current_session`, do the work here. For a running background job, inspect it first. Only run the last command to stop the worker and resume its supported native session.

```bash
python3 -B manage.py monitor --active --json
python3 -B manage.py watch --task-id "$task" --once
python3 -B manage.py resume --task-id "$task" --stop-running
```

Set `attempt` to the author's `attempt_id` on the board. Save `tasks/$task/author.log` after implementation succeeds, then mark the attempt complete.

```bash
python3 -B manage.py pm finish --task-id "$task" --attempt-id "${attempt:?}" --outcome ok
python3 -B manage.py gate pre-review --task-dir "tasks/$task" --task-id "$task" \
  --author-log "tasks/$task/author.log" --delivery-file "$file"
```

New cards store roles, project directory and acceptance criteria in `contract.json`. Once pre-review passes, request an independent read-only review with MCP `start_cli_job`.

| Parameter | Value for this example |
| --- | --- |
| `member` / `role` | `agy_ro` / `reviewer` |
| `task_kind` / `task_profile` | `doc_review` / `core_review` |
| `task_id` / `reviewed_attempt_id` | Original task ID and author’s attempt ID |
| `reviewed_files` | Same file list as the checks below |
| `prompt` | Review the actual files and diff. Give an explicit `VERDICT`. |

Save the original review from `read_job` to `tasks/$task/review.md`. Continue only with explicit approval such as `VERDICT: PASS`. Set `review_attempt` to the reviewer’s attempt ID before running this command.

```bash
python3 -B manage.py accept --run-check --task-id "$task" --attempt-id "$attempt" \
  --reviewer-attempt-id "${review_attempt:?}" --author-log "tasks/$task/author.log" \
  --review-file "tasks/$task/review.md" --delivery-file "$file" --json
```

Use `--dry-run` to preview acceptance without recording it. Changes to the file list or contents require another review. A matching signed check can be reused until one hour after the original check. Set `COWORK_NO_VERIFY_REUSE=1` to rerun the suite.

For rework, use `pm reject --rework-type` with `local_fix`, `missing_evidence`, `reasoning` or `env`. Two consecutive non-environment rejections stop automatic retries. For a local follow-up, use `review_scope=local_fix` and inspect the entire diff before checking prior findings. High risk or `review_scope=expanded` starts a fresh review session.

## Repository Layout

```text
manage.py
config/
  team.json
  guide.json
  deepseek_patches/headless_slim.yml
src/cowork/
  adapters/
    agy.py       claude.py   codex.py
    deepseek.py  doubao.py   codebuddy.py
    quick.py     grok.py     pi.py
  browser_runtime/browsers.json
  annotation_guard.py
  auto_route.py
  browser_policy.py
  check_engine.py
  contract.py
  frozen_guard.py
  queue_scheduler.py
  routing_engine.py
  swift_cache.py
  update_check.py
  verification.py
  dashboard.py
  dashboard.html
  pill/CoWorkPill.swift
tools/
  workflow_entry.py
  audit_public_repo.py
  render_compendium_html.py
tests/                         931 tests
```

## Documentation & Templates

- Subscribe on GitHub via `Watch → Custom → Releases`. Interactive `manage.py doctor` checks for updates every 24 hours. Set `COWORK_NO_UPDATE_CHECK=1` to disable the check.
- [Feature map](references/feature-map.md) · [Interactive compendium](docs/index.html) · [FAQ](FAQ.md) · [Changelog](CHANGELOG.md)
- [Workflow](SOP.template.md) · [Team](Team.template.md) · [Projects](PROJECTS.template.md) · [Global rules](GLOBAL_RULE.snippet.md)

**Public data.** The screenshots, GIF and video use synthetic demo data. Keep local paths, credentials, private projects and live balances out of shared files. Run `python3 -B tools/audit_public_repo.py --json` before sharing.

## License

[MIT](LICENSE)
