# qq-agy-router — Production Reference Implementation

A full-featured, privacy-sanitized multi-tier personal QQ Agent router built on top of the `qq-db-bridge` architecture (read-only NTQQ store + Linux QQ X11 client sending inside an isolated container).

## Highlights

- **Event-Driven Bridge (`scripts/qq_bridge_daemon.py`)**: Replaces blind polling with an inotify event push daemon (~100 ms read latency), cross-process X11 locking, dual-frame empty-input verification, and auto-recovery from modal popups (`综合搜索` / `openbox`).
- **3-Tier Model Routing (`policy/agy_router.py`)**:
  - **Tier 1 (Companion / Chat)**: Native persistent `--resume` multi-turn session (auto-rollover at 120 turns), read-only sandbox image understanding (`image_read_only`), and natural anti-AI-cliché persona.
  - **Tier 2 (Task Execution)**: Full-capability model for coding, local file editing, video digesting (`scripts/video_digest.py`), and image generation.
  - **Tier 3 (High-Intensity Review)**: Dual-gated (regex + local 4B semantic confirmation) review tier.
- **Layered Personal Memory (`policy/private_context.py`, `policy/private_memory_deepener.py`)**:
  - 80-turn / 28k-char backing store + local `qwen3.5:4b` rolling summary with `epoch` & `seq` guards.
  - Frequency-based memory promotion (candidate → promoted long-term memory, `/mem` management).
  - `/undo [N]` surgical turn rollback + remote session reset to prevent context pollution.
- **Strict Isolation & Safety (`policy/group_agent.py`, `policy/sandbox_tool_gate.py`, `policy/safety_guard.py`)**:
  - Group & guest chats run inside a dual-layer physical sandbox (`no_tools` / `image_read_only` / `image_gen_only`) with prompt-injection fencing and DFA outbound risk guard.
  - Private stickers (`stickers_private/`) are strictly isolated from group/guest sessions.
- **Quiet Breaking-News Radar & Cross-Session Bridge (`policy/breaking_news_watcher.py`, `policy/agy_conv_bridge.py`)**:
  - Zero-cloud-quota background radar using local `qwen3.5:4b` scoring (pushes only ≥90-score breaking AI news during active hours).
  - Quick commands: `/status`, `/ctx`, `/undo`, `/mem`, `/triage on|off`, `/radar on|off|now`, `/x [topic]`, `/gui <msg>`.
- **Battle-Tested Engineering Logs**: 38 real-world failure modes and fixes documented in [`docs/decisions/00-雷点与踩坑.md`](docs/decisions/00-雷点与踩坑.md) plus ADRs `001`–`012`.

## Quick Setup (Sanitized Template)

1. Copy `start_qq_agent.example.ps1` → `start_qq_agent.ps1` and fill in your own `QQ_SELF_UIN`, `QQ_ALLOW_UINS`, `ADMIN_UINS`, and container paths.
2. Copy `state/private_profile_card.example.txt` → `state/private_profile_card.txt` to customize your persistent profile card.
3. Provide your SQLCipher database key via `QQ_DB_KEY` / `QQ_DB_KEY_FILE` (never commit keys or `state/` to git).
4. Start the router with `powershell -File start_qq_agent.ps1`.
