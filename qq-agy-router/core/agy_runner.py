#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一 Antigravity CLI 运行器、物理隔离沙箱与本地 Ollama 客户端（core/agy_runner.py）：
- 合并 run_agy 与 run_agy_stream 的公共命令拼装与物理隔离沙箱逻辑；
- 收拢 extract_json_object、as_bool、call_ollama_json 与 VIDEO_URL_DOMAINS 供全仓复用。
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from core.proc_utils import atomic_write_text, kill_proc_tree, run_proc_with_tree_kill

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = BASE_DIR / "state"
ISOLATED_SANDBOX_DIR = STATE_DIR / "isolated_sandbox"
SANDBOX_GATE_SCRIPT = BASE_DIR / "policy" / "sandbox_tool_gate.py"

VIDEO_URL_DOMAINS = (
    "bilibili.com",
    "b23.tv",
    "bili2233.cn",
    "youtube.com",
    "youtu.be",
    "douyin.com",
    "v.douyin.com",
    "ixigua.com",
    "nicovideo.jp",
    "vimeo.com",
)

_SANDBOX_HOOKS_LOCK = threading.Lock()

_EN_TRANSITION_LINE_RE = re.compile(
    r"^\s*(?:I(?:'ll| will| am|'m)\s+(?:wait|run|check|monitor|proceed|now)|"
    r"Waiting\s+for\b|Running\s+(?:the\s+)?|Checking\s+|Let\s+me\s+(?:wait|check|run)|"
    r"The\s+(?:command|task|test|script)\s+is\s+(?:still\s+)?running\b)",
    flags=re.IGNORECASE,
)


class ToolLoopDetector:
    """流式工具调用死循环哈希熔断器：连续 N 轮不同调用执行完全相同工具签名即触发熔断。"""

    _IGNORED_STEP_TYPES = frozenset(
        {"", "user_input", "agent_response", "planner_response", "thinking", "checkpoint", "system_message"}
    )

    def __init__(self, max_consecutive: int = 6) -> None:
        self.max_consecutive = max(2, int(max_consecutive))
        self._last_sig: str = ""
        self._streak: int = 0
        self._seen_step_indices: set[int] = set()
        self._seen_call_ids: set[str] = set()
        self.tripped: bool = False
        self.tripped_detail: str = ""

    @staticmethod
    def _extract_args_str(container: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, str]:
        for k in keys:
            val = container.get(k)
            if val is not None:
                if isinstance(val, (dict, list)):
                    return True, json.dumps(val, ensure_ascii=False, sort_keys=True)
                s = str(val).strip()
                if s:
                    return True, s
        return False, ""

    def observe_event(self, ev: dict[str, Any]) -> bool:
        """观察一条 stream-json 事件，若触发死循环熔断返回 True。"""
        if self.tripped:
            return True
        ev_type = str(ev.get("event") or "")
        tool_name = ""
        has_args = False
        args_str = ""
        sidx: int | None = None

        if ev_type == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                return False
            stype = str(su.get("step_type") or "").strip().lower()
            state = str(su.get("state") or "").strip().upper()
            if state != "DONE" or stype in self._IGNORED_STEP_TYPES:
                return False
            raw_sidx = su.get("step_index")
            if isinstance(raw_sidx, int):
                if raw_sidx in self._seen_step_indices:
                    return False
                sidx = raw_sidx
            call_id = str(su.get("tool_call_id") or su.get("call_id") or "").strip()
            if call_id and call_id in self._seen_call_ids:
                return False
            # 优先适配 agy.exe 真实 stream-json 协议（嵌套 tool_info: {name, parameters, output}）
            tinfo = su.get("tool_info")
            if isinstance(tinfo, dict):
                tool_name = str(tinfo.get("name") or tinfo.get("tool_name") or su.get("tool_name") or stype).strip()
                has_args, args_str = self._extract_args_str(
                    tinfo, ("parameters", "args", "input", "command", "tool_args")
                )
            if not has_args:
                tool_name = str(su.get("tool_name") or su.get("name") or tool_name or stype).strip()
                has_args, args_str = self._extract_args_str(
                    su, ("tool_args", "args", "parameters", "command", "input", "summary")
                )
        elif ev_type in ("tool_use", "tool_call"):
            raw_sidx = ev.get("step_index")
            if isinstance(raw_sidx, int):
                if raw_sidx in self._seen_step_indices:
                    return False
                sidx = raw_sidx
            call_id = str(ev.get("tool_call_id") or ev.get("call_id") or ev.get("id") or "").strip()
            if call_id and call_id in self._seen_call_ids:
                return False
            tool_name = str(ev.get("tool_name") or ev.get("name") or "").strip()
            has_args, args_str = self._extract_args_str(ev, ("parameters", "tool_args", "args", "input"))
        else:
            return False

        # 无参数明细的裸事件不参与同签名误判，也不提前污染去重集合
        if not tool_name or not has_args:
            self._last_sig = ""
            self._streak = 0
            return False

        if sidx is not None:
            self._seen_step_indices.add(sidx)
        if call_id:
            self._seen_call_ids.add(call_id)

        sig = hashlib.sha1(f"{tool_name}\x1f{args_str}".encode("utf-8", errors="replace")).hexdigest()[:16]
        if sig == self._last_sig:
            self._streak += 1
        else:
            self._last_sig = sig
            self._streak = 1

        if self._streak >= self.max_consecutive:
            self.tripped = True
            step_suffix = f"（step={sidx}）" if sidx is not None else ""
            self.tripped_detail = f"工具 {tool_name} 连续 {self._streak} 轮执行完全相同参数{step_suffix}"
            return True
        return False


def as_bool(val: Any, default: bool = False) -> bool:
    """严格解析弱模型 JSON 中的布尔值，避免 bool('false') == True 绕过安全/触发判定。"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == val and val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "y", "on", "是"):
            return True
        if s in ("false", "0", "no", "n", "off", "否", ""):
            return False
    return default


def extract_agy_text(raw_stdout: str) -> str:
    text = (raw_stdout or "").strip()
    if not text:
        return ""
    data = _parse_agy_json_envelope(text)
    if isinstance(data, dict):
        if isinstance(data.get("structured_output"), (dict, list)):
            return json.dumps(data["structured_output"], ensure_ascii=False)
        for key in ("response", "result", "text", "content", "output"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        if data.get("denied_actions"):
            return ""
        return ""
    return text


def cleanup_stale_sandbox_policies(
    max_age_sec: float = 600.0,
    sandbox_dir: Path | None = None,
) -> int:
    """清理隔离沙箱内因异常退出残留的孤立 _policy_*.json 临时策略文件。"""
    target_dir = sandbox_dir or ISOLATED_SANDBOX_DIR
    if not target_dir.exists():
        return 0
    cutoff = time.time() - max(0.0, float(max_age_sec))
    removed = 0
    for p in target_dir.glob("_policy_*.json"):
        try:
            if p.is_file() and p.stat().st_mtime <= cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def ensure_isolated_sandbox_hooks(sandbox_dir: Path | None = None) -> Path:
    """确保隔离沙箱目录及其 .agents/hooks.json 就绪（线程安全、幂等、原子写入）。"""
    target_dir = sandbox_dir or ISOLATED_SANDBOX_DIR
    agents_dir = target_dir / ".agents"
    hooks_file = agents_dir / "hooks.json"
    py_exe = sys.executable or "python"
    cmd_str = f'"{py_exe}" "{SANDBOX_GATE_SCRIPT}"'
    desired = json.dumps(
        {
            "qq-isolated-sandbox-gate": {
                "enabled": True,
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": cmd_str,
                                "timeout": 10,
                            }
                        ],
                    }
                ],
            }
        },
        ensure_ascii=False,
        indent=2,
    )
    with _SANDBOX_HOOKS_LOCK:
        agents_dir.mkdir(parents=True, exist_ok=True)
        try:
            if hooks_file.exists() and hooks_file.read_text(encoding="utf-8") == desired:
                return target_dir
        except Exception:
            pass
        atomic_write_text(hooks_file, desired)
    return target_dir


def build_isolation_context(
    isolation: str,
    allowed_read_paths: list[str] | None = None,
    sandbox_dir: Path | None = None,
) -> tuple[str, str, dict[str, str]]:
    """
    构建物理隔离运行环境，返回 (isolated_cwd, settings_file_path, env_overrides)。
    调用方必须在 finally 中删除 settings_file_path。
    """
    sdir = ensure_isolated_sandbox_hooks(sandbox_dir=sandbox_dir)
    norm_allowed: list[str] = []
    for raw in allowed_read_paths or []:
        if not raw:
            continue
        try:
            rp = str(Path(raw).resolve())
            if rp not in norm_allowed:
                norm_allowed.append(rp)
        except Exception:
            pass

    if isolation == "no_tools":
        settings_obj: dict[str, Any] = {
            "permissions": {
                "deny": [
                    "command(*)",
                    "read_file(*)",
                    "write_file(*)",
                    "read_url(*)",
                    "execute_url(*)",
                    "mcp(*)",
                ]
            }
        }
    elif isolation in ("image_read_only", "image_gen_only"):
        allow_rules: list[str] = []
        for p in norm_allowed:
            allow_rules.append(f"read_file({p})")
            fwd = p.replace("\\", "/")
            if fwd != p:
                allow_rules.append(f"read_file({fwd})")
        settings_obj = {
            "permissions": {
                "deny": [
                    "command(*)",
                    "write_file(*)",
                    "read_url(*)",
                    "execute_url(*)",
                    "mcp(*)",
                ],
                "allow": allow_rules,
            }
        }
    else:
        raise ValueError(f"Unknown isolation policy: {isolation}")

    fd, settings_path = tempfile.mkstemp(
        prefix="_policy_",
        suffix=".json",
        dir=str(sdir),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings_obj, f, ensure_ascii=False)
    except Exception:
        try:
            os.unlink(settings_path)
        except OSError:
            pass
        raise

    env_overrides = {
        "QQ_SANDBOX_POLICY": isolation,
        "QQ_SANDBOX_ALLOWED_READ": json.dumps(norm_allowed, ensure_ascii=False),
    }
    return str(sdir), settings_path, env_overrides


_MODEL_EFFORT_SUFFIX_RE = re.compile(r"-(none|low|medium|high|xhigh|max)$", re.IGNORECASE)
_TRANSIENT_NET_ERR_RE = re.compile(
    r"(?:fetchuserinfo\":\s*eof|unexpected\s+eof|connection\s+reset\s+by\s+peer|wsarecv|tls\s+handshake\s+timeout|broken\s+pipe|eof\s*$)",
    re.IGNORECASE,
)


def resolve_model_effort(model: str, env_key: str, default_effort: str = "") -> str:
    """
    统一推导 --effort：
    - 若对应环境变量显式配置（且非空），优先采用；
    - 否则若 model 名称本身已带 -low/-medium/-high/-xhigh 等变体后缀，返回空串交给 agy 按模型名直选，防止参数冲突；
    - 否则回退到 default_effort。
    """
    explicit = os.environ.get(env_key)
    if explicit is not None:
        return explicit.strip()
    if _MODEL_EFFORT_SUFFIX_RE.search((model or "").strip()):
        return ""
    return (default_effort or "").strip()


def _is_transient_network_error(err_text: str) -> bool:
    return bool(_TRANSIENT_NET_ERR_RE.search((err_text or "").strip()))


def build_agy_command(
    *,
    prompt: str,
    model: str,
    effort: str,
    workdir: str,
    output_format: str,
    json_schema: str | None = None,
    allow_tools: bool = False,
    sandbox: bool = False,
    mode_override: str | None = None,
    isolation: str | None = None,
    allowed_read_paths: list[str] | None = None,
    sandbox_dir: Path | None = None,
    resume_id: str | None = None,
) -> tuple[list[str], str, dict[str, str], str | None, str]:
    """统一拼装 agy CLI 参数与隔离上下文，返回 (cmd, run_cwd, run_env, settings_path, agy_bin)。"""
    eff_isolation = isolation or (None if allow_tools else "no_tools")
    agy_bin = os.environ.get("AGY_BIN", "agy.exe")
    agy_mode = (mode_override or os.environ.get("AGY_MODE", "auto")).strip()
    if eff_isolation and agy_mode == "plan":
        agy_mode = "auto"

    run_cwd = workdir
    run_env = os.environ.copy()
    settings_path: str | None = None
    if eff_isolation:
        run_cwd, settings_path, env_ov = build_isolation_context(
            eff_isolation, allowed_read_paths, sandbox_dir=sandbox_dir
        )
        run_env.update(env_ov)
        sandbox = True

    use_stdin = len(prompt or "") > 8000
    cmd = [
        agy_bin,
        "--model",
        model,
        "--mode",
        agy_mode,
        "--disable-slash-commands",
        "--output-format",
        output_format,
    ]
    clean_effort = (effort or "").strip()
    if clean_effort:
        cmd[3:3] = ["--effort", clean_effort]
    if not use_stdin:
        cmd[1:1] = ["-p", prompt]
    if sandbox:
        cmd.append("--sandbox")
    if settings_path:
        cmd.extend(["--settings", settings_path])
    if allow_tools and not eff_isolation and os.environ.get("AGY_SKIP_PERMISSIONS", "0").strip() == "1":
        cmd.append("--dangerously-skip-permissions")
    if json_schema:
        cmd.extend(["--json-schema", json_schema])
    clean_resume = (resume_id or "").strip()
    if clean_resume:
        cmd.extend(["--resume", clean_resume])
    return cmd, run_cwd, run_env, settings_path, agy_bin


def strip_leading_transition_lines(text: str) -> str:
    """温和剥离回复最开头残留的纯英文后台等待/过渡句（仅当后面仍有实质中文/正文时）。"""
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        ln = lines[idx].strip()
        if not ln:
            idx += 1
            continue
        if len(ln) <= 180 and not re.search(r"[\u4e00-\u9fff]", ln) and _EN_TRANSITION_LINE_RE.match(ln):
            idx += 1
            continue
        break
    rem = "\n".join(lines[idx:]).strip()
    return rem if rem else text.strip()


def select_final_stream_response(
    result_response: str,
    agent_steps: dict[int, list[str]],
    agent_step_order: list[int],
    delta_buf: list[str],
    has_structured_output: bool = False,
) -> str:
    """
    从 stream-json 的多轮 agent_response 与 result.response 中精确提取最终回复：
    - 剥离中间短过渡句（避坑铁律 #25）；
    - 当存在前序实质长正文（>120字）且最后一步仅为短收尾时，保留长正文并拼接收尾防误丢报告。
    """
    if has_structured_output and result_response:
        return result_response

    segments: list[str] = []
    for s_idx in agent_step_order:
        seg = "".join(agent_steps.get(s_idx, [])).strip()
        if seg:
            segments.append(seg)

    if len(segments) >= 2:
        last_seg = segments[-1]
        prev_segs = segments[:-1]
        prev_max_len = max(len(s) for s in prev_segs)
        if (
            prev_max_len > 120
            and "[SEND_IMAGE:" not in last_seg
            and len(last_seg) < 80
            and len(last_seg) < int(prev_max_len * 0.35)
        ):
            long_prev = [
                strip_leading_transition_lines(s)
                for s in prev_segs
                if len(s) > 120
            ]
            combined = "\n\n".join(p for p in long_prev if p)
            tail = strip_leading_transition_lines(last_seg)
            if combined and tail and tail not in combined:
                return f"{combined}\n\n{tail}"
            return combined or strip_leading_transition_lines(result_response or "\n".join(segments))
        return strip_leading_transition_lines(last_seg)

    if result_response:
        return strip_leading_transition_lines(result_response)
    if segments:
        return strip_leading_transition_lines(segments[-1])
    return strip_leading_transition_lines("".join(delta_buf).strip())


def run_agy_stream(
    prompt: str,
    model: str,
    effort: str,
    workdir: str,
    idle_timeout_sec: int = 360,
    max_total_sec: int = 1200,
    allow_tools: bool = True,
    sandbox: bool = False,
    mode_override: str | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    heartbeat_first_sec: int = 90,
    heartbeat_interval_sec: int = 120,
    state_tracker: dict[str, Any] | None = None,
    isolation: str | None = None,
    allowed_read_paths: list[str] | None = None,
    sandbox_dir: Path | None = None,
) -> tuple[bool, str]:
    """流式运行 agy.exe (--output-format stream-json)，支持空闲看门狗、进度心跳与优雅中止。"""
    cmd, run_cwd, run_env, settings_path, agy_bin = build_agy_command(
        prompt=prompt,
        model=model,
        effort=effort,
        workdir=workdir,
        output_format="stream-json",
        allow_tools=allow_tools,
        sandbox=sandbox,
        mode_override=mode_override,
        isolation=isolation,
        allowed_read_paths=allowed_read_paths,
        sandbox_dir=sandbox_dir,
    )

    use_stdin = "-p" not in cmd
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=run_cwd,
            env=run_env,
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        if settings_path:
            try:
                os.unlink(settings_path)
            except OSError:
                pass
        if getattr(exc, "winerror", None) == 206:
            return False, f"命令行参数过长 (WinError 206): {exc}"
        return False, f"找不到命令 {agy_bin}，请检查 AGY_BIN 配置或 PATH"
    except Exception as exc:
        if settings_path:
            try:
                os.unlink(settings_path)
            except OSError:
                pass
        return False, f"启动 agy 异常: {exc}"

    if use_stdin and proc.stdin is not None:
        def _feed_stream_stdin(pipe: Any, payload: str) -> None:
            try:
                pipe.write(payload)
                pipe.flush()
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        threading.Thread(target=_feed_stream_stdin, args=(proc.stdin, prompt), daemon=True).start()

    line_q: queue.Queue[str | None] = queue.Queue()
    stderr_chunks: list[str] = []

    def _read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for ln in proc.stdout:
                line_q.put(ln)
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            line_q.put(None)

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            data = proc.stderr.read()
            if data:
                stderr_chunks.append(data)
        except Exception:
            pass
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    start_ts = time.time()
    last_activity = start_ts
    next_heartbeat = start_ts + heartbeat_first_sec if heartbeat_first_sec > 0 else float("inf")
    step_count = 0
    last_step_type = "initializing"
    final_response = ""
    has_structured_output = False
    got_result_event = False
    result_has_error = False
    result_error_msg = ""
    delta_buf: list[str] = []
    agent_steps: dict[int, list[str]] = {}
    agent_step_order: list[int] = []
    eof = False
    proc_exited_at: float | None = None
    try:
        max_loop_rounds = max(2, int(os.environ.get("AGY_MAX_IDENTICAL_TOOL_ROUNDS", "6")))
    except ValueError:
        max_loop_rounds = 6
    loop_detector = ToolLoopDetector(max_consecutive=max_loop_rounds)

    def _consume_line(raw_item: str) -> None:
        nonlocal last_activity, step_count, last_step_type, final_response
        nonlocal has_structured_output, got_result_event, result_has_error, result_error_msg
        line = raw_item.strip()
        if not line:
            return
        last_activity = time.time()
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(ev, dict):
            return

        loop_detector.observe_event(ev)

        ev_type = ev.get("event")
        if ev_type == "step_update":
            su = ev.get("step_update") or {}
            stype = str(su.get("step_type") or "")
            state = str(su.get("state") or "")
            if stype:
                last_step_type = stype
            if state == "DONE" and stype not in ("user_input", ""):
                step_count += 1
            delta = su.get("text_delta")
            if isinstance(delta, str) and delta:
                delta_buf.append(delta)
                if stype in ("agent_response", "planner_response", ""):
                    raw_sidx = su.get("step_index")
                    sidx = int(raw_sidx) if isinstance(raw_sidx, int) else -1
                    if sidx not in agent_steps:
                        agent_steps[sidx] = []
                        agent_step_order.append(sidx)
                    agent_steps[sidx].append(delta)
            if state_tracker is not None:
                state_tracker["step_count"] = step_count
                state_tracker["last_step_type"] = last_step_type
                state_tracker["last_activity"] = last_activity
        elif ev_type == "result":
            got_result_event = True
            res = ev.get("result") or {}
            res_status = str(res.get("status") or "").strip().upper()
            if (
                res.get("error")
                or ev.get("error")
                or res.get("is_error") is True
                or ev.get("is_error") is True
                or res_status in ("ERROR", "FAILED", "FAILURE")
            ):
                result_has_error = True
                result_error_msg = str(
                    res.get("error") or ev.get("error") or res.get("message") or res.get("response") or res_status or "error"
                )[:300]
            if isinstance(res.get("structured_output"), (dict, list)):
                final_response = json.dumps(res["structured_output"], ensure_ascii=False)
                has_structured_output = True
            elif isinstance(res.get("response"), str) and res["response"].strip():
                final_response = res["response"].strip()
        elif ev_type == "error":
            result_has_error = True
            result_error_msg = str(ev.get("error") or ev.get("message") or "")[:300]

    try:
        while not eof:
            if cancel_event is not None and cancel_event.is_set():
                kill_proc_tree(proc)
                return False, "任务已按你的指令中止喵~ (=^･ω･^=)"

            now = time.time()
            elapsed = now - start_ts
            idle = now - last_activity

            if elapsed >= max_total_sec:
                kill_proc_tree(proc)
                return False, f"任务总耗时达到上限（{max_total_sec} 秒），已自动中止防止卡死"
            if idle >= idle_timeout_sec:
                kill_proc_tree(proc)
                return False, f"主模型连续 {idle_timeout_sec} 秒无新进展（疑似网络卡住），已自动中止"

            if on_progress is not None and now >= next_heartbeat:
                try:
                    on_progress(int(elapsed), step_count, last_step_type)
                except Exception:
                    pass
                next_heartbeat = now + max(30, heartbeat_interval_sec)

            try:
                item = line_q.get(timeout=0.3)
            except queue.Empty:
                if proc.poll() is not None:
                    if not t_out.is_alive() and line_q.empty():
                        break
                    if proc_exited_at is None:
                        proc_exited_at = time.time()
                    elif time.time() - proc_exited_at >= 5.0:
                        kill_proc_tree(proc)
                        break
                continue

            if item is None:
                eof = True
                break

            _consume_line(item)
            if loop_detector.tripped:
                kill_proc_tree(proc)
                return (
                    False,
                    f"检测到死循环（{loop_detector.tripped_detail}），已自动熔断中止防止浪费额度喵~",
                )

        while True:
            try:
                rem_item = line_q.get_nowait()
            except queue.Empty:
                break
            if rem_item is None:
                break
            _consume_line(rem_item)
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            kill_proc_tree(proc)
        t_out.join(timeout=1)
        t_err.join(timeout=1)
        if settings_path:
            try:
                os.unlink(settings_path)
            except OSError:
                pass

    stderr_text = "".join(stderr_chunks).strip()
    if result_has_error:
        return False, f"agy 返回错误: {(result_error_msg or stderr_text)[:300]}"
    if proc.returncode != 0 and not got_result_event:
        err_detail = result_error_msg or stderr_text or "进程非零退出且未收到正常 result 事件"
        return False, f"agy 返回错误 (code={proc.returncode}): {err_detail[:300]}"

    final_response = select_final_stream_response(
        final_response,
        agent_steps,
        agent_step_order,
        delta_buf,
        has_structured_output=has_structured_output,
    )

    if proc.returncode != 0 and not final_response:
        return False, f"agy 返回错误 (code={proc.returncode}): {stderr_text[:300]}"
    if not final_response:
        return False, "主模型已结束但未返回文本内容"
    return True, final_response


def extract_agy_conversation_id(raw_stdout: str) -> str:
    """从 agy --output-format json 输出中提取 conversation_id / session_id（兼容前后杂讯或 JSONL）。"""
    text = (raw_stdout or "").strip()
    if not text:
        return ""
    keys = ("conversation_id", "session_id", "conversationId", "sessionId")

    def _pick(obj: Any) -> str:
        if not isinstance(obj, dict):
            return ""
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for sub_k in ("meta", "metadata", "result"):
            sub = obj.get(sub_k)
            if isinstance(sub, dict):
                for k in keys:
                    v = sub.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
        return ""

    # 优先尝试整段 JSON，再按行倒序（兼容 JSONL / 前后杂讯），最后兜底 extract_json_object
    try:
        cid = _pick(json.loads(text))
        if cid:
            return cid
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        ln = line.strip()
        if not ln.startswith("{"):
            continue
        try:
            cid = _pick(json.loads(ln))
            if cid:
                return cid
        except json.JSONDecodeError:
            continue
    obj = extract_json_object(text, predicate=lambda d: bool(_pick(d)))
    return _pick(obj) if obj else ""


def _parse_agy_json_envelope(stdout: str) -> dict[str, Any] | None:
    """尝试解析 agy --output-format json 的顶层响应对象。"""
    if not stdout:
        return None
    try:
        obj = json.loads(stdout)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(stdout.splitlines()):
        ln = line.strip()
        if ln.startswith("{"):
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return extract_json_object(stdout)


def _envelope_has_error(obj: dict[str, Any] | None) -> str:
    """检查 agy JSON 响应中是否包含 error / is_error / status=ERROR 标志，返回错误描述或空串。"""
    if not isinstance(obj, dict):
        return ""
    if obj.get("is_error") is True:
        return str(obj.get("error") or obj.get("message") or obj.get("response") or "is_error=true")[:300]
    err = obj.get("error")
    if err:
        return str(err)[:300]
    status = str(obj.get("status") or "").strip().upper()
    if status in ("ERROR", "FAILED", "FAILURE"):
        return str(obj.get("message") or obj.get("response") or f"status={status}")[:300]
    return ""


def run_agy_session(
    prompt: str,
    model: str,
    effort: str,
    workdir: str,
    timeout_sec: int,
    json_schema: str | None = None,
    allow_tools: bool = False,
    sandbox: bool = False,
    mode_override: str | None = None,
    isolation: str | None = None,
    allowed_read_paths: list[str] | None = None,
    sandbox_dir: Path | None = None,
    resume_id: str | None = None,
    proc_runner: Callable[..., tuple[int, str, str, bool]] | None = None,
) -> tuple[bool, str, str]:
    """同步运行 agy.exe (--output-format json)，支持 --resume、偶发 EOF 瞬时抖动静默重试 1 次并返回 (ok, text, conversation_id)。"""
    max_attempts = 2 if (proc_runner is None or proc_runner is run_proc_with_tree_kill) else 1
    last_err = ""
    t_start = time.monotonic()

    for attempt in range(max_attempts):
        rem_timeout = timeout_sec if attempt == 0 else max(20, int(timeout_sec - (time.monotonic() - t_start)))
        cmd, run_cwd, run_env, settings_path, agy_bin = build_agy_command(
            prompt=prompt,
            model=model,
            effort=effort,
            workdir=workdir,
            output_format="json",
            json_schema=json_schema,
            allow_tools=allow_tools,
            sandbox=sandbox,
            mode_override=mode_override,
            isolation=isolation,
            allowed_read_paths=allowed_read_paths,
            sandbox_dir=sandbox_dir,
            resume_id=resume_id,
        )
        runner = proc_runner or run_proc_with_tree_kill
        use_stdin = "-p" not in cmd

        try:
            run_kwargs: dict[str, Any] = {
                "cwd": run_cwd,
                "env": run_env,
                "timeout_sec": rem_timeout,
            }
            if use_stdin:
                run_kwargs["stdin_text"] = prompt
            rc, raw_out, raw_err, timed_out = runner(cmd, **run_kwargs)
        except FileNotFoundError as exc:
            if getattr(exc, "winerror", None) == 206:
                return False, f"命令行参数过长 (WinError 206): {exc}", ""
            return False, f"找不到命令 {agy_bin}，请检查 AGY_BIN 配置或 PATH", ""
        except Exception as exc:
            return False, f"调用 agy 异常: {exc}", ""
        finally:
            if settings_path:
                try:
                    os.unlink(settings_path)
                except OSError:
                    pass

        if timed_out:
            return False, f"执行超时（超过 {rem_timeout} 秒），已强杀进程树", ""

        stdout = (raw_out or "").strip()
        stderr = (raw_err or "").strip()
        envelope = _parse_agy_json_envelope(stdout)
        env_err = _envelope_has_error(envelope)
        if env_err:
            last_err = f"agy 返回错误: {env_err}"
            if attempt + 1 < max_attempts and _is_transient_network_error(env_err) and (time.monotonic() - t_start) < max(10, timeout_sec - 25):
                print(f"[agy-net-retry] 检测到瞬时网络抖动，1.2s 后静默重试一次: {env_err[:120]}", flush=True)
                time.sleep(1.2)
                continue
            return False, last_err, ""

        extracted = extract_agy_text(stdout)
        if isinstance(envelope, dict) and envelope.get("denied_actions") and not extracted:
            return False, "agy 工具权限被沙箱策略拦截且未产出正文回复", ""
        if rc != 0:
            has_valid_json_reply = bool(
                envelope is not None
                and not env_err
                and extracted
                and (envelope.get("structured_output") is not None or envelope.get("response"))
            )
            if not has_valid_json_reply:
                err_detail = stderr or stdout
                last_err = f"agy 返回错误 (code={rc}): {err_detail[:300]}"
                if attempt + 1 < max_attempts and _is_transient_network_error(err_detail) and (time.monotonic() - t_start) < max(10, timeout_sec - 25):
                    print(f"[agy-net-retry] 检测到瞬时网络抖动 (code={rc})，1.2s 后静默重试一次: {err_detail[:120]}", flush=True)
                    time.sleep(1.2)
                    continue
                return False, last_err, ""
        if not extracted:
            err_detail = stderr or stdout or "stdout 为空"
            last_err = f"agy 未返回有效内容: {err_detail[:300]}"
            if attempt + 1 < max_attempts and _is_transient_network_error(err_detail) and (time.monotonic() - t_start) < max(10, timeout_sec - 25):
                print(f"[agy-net-retry] 检测到空输出伴随瞬时网络抖动，1.2s 后静默重试一次: {err_detail[:120]}", flush=True)
                time.sleep(1.2)
                continue
            return False, last_err, ""

        parsed_cid = extract_agy_conversation_id(stdout)
        conv_id = parsed_cid or ((resume_id or "").strip() if envelope is not None else "")
        return True, extracted, conv_id

    return False, last_err or "agy 调用失败", ""


def run_agy(
    prompt: str,
    model: str,
    effort: str,
    workdir: str,
    timeout_sec: int,
    json_schema: str | None = None,
    allow_tools: bool = False,
    sandbox: bool = False,
    mode_override: str | None = None,
    isolation: str | None = None,
    allowed_read_paths: list[str] | None = None,
    sandbox_dir: Path | None = None,
    proc_runner: Callable[..., tuple[int, str, str, bool]] | None = None,
) -> tuple[bool, str]:
    """同步运行 agy.exe (--output-format json)，带进程树强杀与严格非零退出码/空输出判错。"""
    ok, text, _ = run_agy_session(
        prompt=prompt,
        model=model,
        effort=effort,
        workdir=workdir,
        timeout_sec=timeout_sec,
        json_schema=json_schema,
        allow_tools=allow_tools,
        sandbox=sandbox,
        mode_override=mode_override,
        isolation=isolation,
        allowed_read_paths=allowed_read_paths,
        sandbox_dir=sandbox_dir,
        proc_runner=proc_runner,
    )
    return ok, text


def extract_json_object(
    raw: str,
    predicate: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    """
    使用 JSONDecoder.raw_decode 从任意文本中提取首个满足 predicate 的 JSON 对象：
    - 兼容纯 JSON、```json``` 代码块包裹、多份 JSON 对象连续拼接（Extra data）以及前后附带说明文本。
    """
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()

    def _matches(obj: Any) -> dict[str, Any] | None:
        if not isinstance(obj, dict):
            return None
        if predicate is None or predicate(obj):
            return obj
        # 若外层是 agy 信封对象，优先检查嵌套 structured_output / result 字典
        for sub_k in ("structured_output", "result"):
            sub = obj.get(sub_k)
            if isinstance(sub, dict) and (predicate is None or predicate(sub)):
                return sub
        return None

    try:
        obj = json.loads(cleaned)
        matched = _matches(obj)
        if matched is not None:
            return matched
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    pos = 0
    n = len(text)
    while pos < n:
        idx = text.find("{", pos)
        if idx < 0:
            break
        try:
            obj, end_idx = decoder.raw_decode(text, idx)
            matched = _matches(obj)
            if matched is not None:
                return matched
            pos = max(idx + 1, end_idx)
        except json.JSONDecodeError:
            pos = idx + 1
    return None


_OLLAMA_LAST_WARN_TS = 0.0
_OLLAMA_WARN_LOCK = threading.Lock()
_FAST_LLM_SANDBOX_DIR = STATE_DIR / "_fast_llm_sandbox"


def _call_helium_low_json(
    system_prompt: str,
    user_prompt: str,
    timeout: int = 45,
) -> dict[str, Any] | None:
    """用 Antigravity CLI (gemini-helium-low) 在物理零工具隔离沙箱中执行单轮纯 JSON 分类/摘要。"""
    global _OLLAMA_LAST_WARN_TS
    model = os.environ.get("AGY_FAST_LLM_MODEL", "gemini-helium-low").strip() or "gemini-helium-low"
    effort = resolve_model_effort(model, "AGY_FAST_LLM_EFFORT", "low")
    eff_timeout = max(35, int(timeout))

    combined_prompt = (
        f"[SYSTEM]\n{system_prompt.strip()}\n"
        "【硬性要求】你是无状态纯 JSON 处理节点，严禁调用任何工具或读写文件，"
        "只输出一个合法 JSON 对象，不要附加任何解释或 Markdown 围栏。\n\n"
        f"[USER]\n{user_prompt.strip()}"
    )
    try:
        try:
            _FAST_LLM_SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        ok, reply, _ = run_agy_session(
            prompt=combined_prompt,
            model=model,
            effort=effort,
            workdir=str(_FAST_LLM_SANDBOX_DIR),
            timeout_sec=eff_timeout,
            allow_tools=False,
            isolation="no_tools",
            sandbox_dir=_FAST_LLM_SANDBOX_DIR,
        )
        if not ok:
            raise RuntimeError((reply or "")[:180])
        cleaned = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.DOTALL).strip()
        obj = extract_json_object(cleaned)
        if isinstance(obj, dict):
            return obj
        raise ValueError(f"非 JSON 响应: {cleaned[:160]}")
    except Exception as exc:
        now = time.monotonic()
        with _OLLAMA_WARN_LOCK:
            if now - _OLLAMA_LAST_WARN_TS >= 30.0:
                _OLLAMA_LAST_WARN_TS = now
                print(f"[fast-llm-warn] 调用 {model} 失败（已降级）: {exc}", file=sys.stderr)
        return None


def call_ollama_json(
    system_prompt: str,
    user_prompt: str,
    num_predict: int = 96,
    timeout: int = 12,
    num_ctx: int | None = None,
) -> dict[str, Any] | None:
    """公共轻量 JSON 调用（默认走 gemini-helium-low，设 AGY_FAST_LLM_BACKEND=ollama 可切回本地 Ollama）。"""
    global _OLLAMA_LAST_WARN_TS
    backend = os.environ.get("AGY_FAST_LLM_BACKEND", "helium_low").strip().lower()
    if backend != "ollama":
        return _call_helium_low_json(system_prompt, user_prompt, timeout=max(45, int(timeout)))

    ollama_url = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    ollama_model = os.environ.get("OLLAMA_MODEL", "qwen3.5:4b")
    options: dict[str, Any] = {"temperature": 0.0, "num_predict": num_predict}
    if num_ctx is not None and num_ctx > 0:
        options["num_ctx"] = int(num_ctx)
    payload = {
        "model": ollama_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": "15s",
        "options": options,
    }
    req = urllib.request.Request(
        f"{ollama_url}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw.get("message", {}).get("content", "").strip()
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        obj = json.loads(content)
        return obj if isinstance(obj, dict) else None
    except Exception as exc:
        now = time.monotonic()
        with _OLLAMA_WARN_LOCK:
            if now - _OLLAMA_LAST_WARN_TS >= 30.0:
                _OLLAMA_LAST_WARN_TS = now
                print(f"[ollama-warn] 调用本地模型 {ollama_model} 失败（已降级）: {exc}", file=sys.stderr)
        return None
