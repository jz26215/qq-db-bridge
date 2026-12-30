#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一 Antigravity CLI 运行器、物理隔离沙箱与本地 Ollama 客户端（core/agy_runner.py）：
- 合并 run_agy 与 run_agy_stream 的公共命令拼装与物理隔离沙箱逻辑；
- 收拢 extract_json_object、as_bool、call_ollama_json 与 VIDEO_URL_DOMAINS 供全仓复用。
"""

from __future__ import annotations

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
    text = raw_stdout.strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            if isinstance(data.get("structured_output"), (dict, list)):
                return json.dumps(data["structured_output"], ensure_ascii=False)
            for key in ("response", "result", "text", "content", "output"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            denied = data.get("denied_actions")
            if denied:
                return f"[权限被拦截] {json.dumps(denied, ensure_ascii=False)}"
            return ""
    except json.JSONDecodeError:
        pass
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

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--effort",
        effort,
        "--mode",
        agy_mode,
        "--disable-slash-commands",
        "--output-format",
        output_format,
    ]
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

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=run_cwd,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        if settings_path:
            try:
                os.unlink(settings_path)
            except OSError:
                pass
        return False, f"找不到命令 {agy_bin}，请检查 AGY_BIN 配置或 PATH"
    except Exception as exc:
        if settings_path:
            try:
                os.unlink(settings_path)
            except OSError:
                pass
        return False, f"启动 agy 异常: {exc}"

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
            if res.get("error") or ev.get("error"):
                result_has_error = True
                result_error_msg = str(res.get("error") or ev.get("error") or "")[:300]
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
    if proc.returncode != 0 and (not got_result_event or result_has_error):
        err_detail = result_error_msg or stderr_text or "进程非零退出且未收到正常 result 事件"
        return False, f"agy 返回错误 (code={proc.returncode}): {err_detail[:300]}"

    final_response = select_final_stream_response(
        final_response,
        agent_steps,
        agent_step_order,
        delta_buf,
        has_structured_output=has_structured_output,
    )

    if result_has_error and not final_response:
        return False, f"agy 返回错误: {(result_error_msg or stderr_text)[:300]}"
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
    """同步运行 agy.exe (--output-format json)，支持 --resume 并返回 (ok, text, conversation_id)。"""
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

    try:
        rc, raw_out, raw_err, timed_out = runner(
            cmd,
            cwd=run_cwd,
            env=run_env,
            timeout_sec=timeout_sec,
        )
    except FileNotFoundError:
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
        return False, f"执行超时（超过 {timeout_sec} 秒），已强杀进程树", ""

    stdout = (raw_out or "").strip()
    stderr = (raw_err or "").strip()
    envelope = _parse_agy_json_envelope(stdout)
    env_err = _envelope_has_error(envelope)
    if env_err:
        return False, f"agy 返回错误: {env_err}", ""

    extracted = extract_agy_text(stdout)
    if rc != 0:
        has_valid_json_reply = bool(
            envelope is not None
            and not env_err
            and extracted
            and (envelope.get("structured_output") is not None or envelope.get("response"))
        )
        if not has_valid_json_reply:
            err_detail = stderr or stdout
            return False, f"agy 返回错误 (code={rc}): {err_detail[:300]}", ""
    if not extracted:
        err_detail = stderr or stdout or "stdout 为空"
        return False, f"agy 未返回有效内容: {err_detail[:300]}", ""

    parsed_cid = extract_agy_conversation_id(stdout)
    conv_id = parsed_cid or ((resume_id or "").strip() if envelope is not None else "")
    return True, extracted, conv_id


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

    def _matches(obj: Any) -> bool:
        if not isinstance(obj, dict):
            return False
        return predicate(obj) if predicate is not None else True

    try:
        obj = json.loads(cleaned)
        if _matches(obj):
            return obj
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
            if _matches(obj):
                return obj
            pos = max(idx + 1, end_idx)
        except json.JSONDecodeError:
            pos = idx + 1
    return None


_OLLAMA_LAST_WARN_TS = 0.0
_OLLAMA_WARN_LOCK = threading.Lock()


def call_ollama_json(
    system_prompt: str,
    user_prompt: str,
    num_predict: int = 96,
    timeout: int = 12,
    num_ctx: int | None = None,
) -> dict[str, Any] | None:
    """公共本地 Ollama JSON 调用（agy_router / group_agent / safety_guard 共用）。"""
    global _OLLAMA_LAST_WARN_TS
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
        "keep_alive": "5m",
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
