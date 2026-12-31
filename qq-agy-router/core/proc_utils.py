#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公共进程、跨进程文件锁与原子文件写入工具（core/proc_utils.py）：
- 统一收拢进程树强杀（Windows taskkill /F /T）与无死锁外部进程执行器；
- 统一收拢 Windows (msvcrt) / POSIX (fcntl) 跨进程互斥文件锁；
- 统一收拢同目录临时文件 + os.replace 原子写入工具。
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Iterator


def kill_proc_tree(proc_or_pid: subprocess.Popen[Any] | int) -> None:
    """按进程树彻底终止子进程及其孙进程，防止 Windows 下管道句柄残留导致挂死。"""
    pid = proc_or_pid if isinstance(proc_or_pid, int) else getattr(proc_or_pid, "pid", None)
    if pid is not None and os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    if not isinstance(proc_or_pid, int):
        try:
            proc_or_pid.kill()
        except Exception:
            pass


def run_proc_with_tree_kill(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout_sec: float = 120.0,
    stdin_text: str | None = None,
) -> tuple[int, str, str, bool]:
    """
    统一外部进程执行器：使用 Popen + 后台排空管道，超时或孙进程占住管道时按进程树彻底强杀，
    杜绝 Windows subprocess.run 因孙进程继承管道句柄导致的挂死；支持通过 stdin_text 喂入超长 prompt。
    返回 (returncode, stdout, stderr, timed_out)。
    """
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=cflags,
    )
    if stdin_text is not None and proc.stdin is not None:
        def _feed_stdin(pipe: Any, payload: str) -> None:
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

        threading.Thread(target=_feed_stdin, args=(proc.stdin, stdin_text), daemon=True).start()
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(pipe: Any, sink: list[str]) -> None:
        try:
            if pipe is not None:
                sink.append(pipe.read())
        except Exception:
            pass
        finally:
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=max(1.0, float(timeout_sec)))
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_proc_tree(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    t_out.join(timeout=3.0)
    t_err.join(timeout=3.0)
    if t_out.is_alive() or t_err.is_alive():
        kill_proc_tree(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    rc = proc.returncode if proc.returncode is not None else -1
    return rc, "".join(out_chunks), "".join(err_chunks), timed_out


@contextmanager
def acquire_file_lock(
    lock_file: Path,
    *,
    timeout_sec: float = 30.0,
    poll_interval: float = 0.08,
    thread_lock: threading.Lock | None = None,
) -> Iterator[bool]:
    """跨进程（可选叠加进程内线程锁）互斥文件锁，兼容 Windows msvcrt 与 POSIX fcntl。"""
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    thread_acquired = False
    if thread_lock is not None:
        thread_acquired = thread_lock.acquire(timeout=max(0.5, deadline - time.monotonic()))
        if not thread_acquired:
            yield False
            return

    fh = None
    locked = False
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_file, "a+b")
        if os.name == "nt":
            import msvcrt  # type: ignore

            fh.seek(0)
            try:
                if lock_file.stat().st_size == 0:
                    fh.write(b"0")
                    fh.flush()
            except OSError:
                pass
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(poll_interval)
        else:
            import fcntl  # type: ignore

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(poll_interval)
        yield locked
    finally:
        if locked and fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt  # type: ignore

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl  # type: ignore

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if thread_acquired and thread_lock is not None:
            thread_lock.release()


_IO_RETRY_BACKOFFS = (0.02, 0.04, 0.06, 0.08, 0.10)


def read_json_safe(
    path: Path,
    default: Any,
    *,
    expected_type: type | tuple[type, ...] | None = None,
) -> tuple[Any, bool]:
    """
    带 Windows 瞬时 PermissionError 短退避重试（5 次 20~100ms）的安全 JSON 读取：
    - 文件不存在（FileNotFoundError）返回 (default 副本, True)，允许调用方初始化写入；
    - 读取并解析成功返回 (data, True)；
    - 持续 PermissionError / JSONDecodeError / 根类型异常返回 (default 副本, False)，
      调用方应据此**拒绝用空值/默认值覆写现有文件**，避免配置与历史上下文丢失。
    """
    def _clone_default() -> Any:
        try:
            return json.loads(json.dumps(default, ensure_ascii=False))
        except Exception:
            return default

    last_exc: Exception | None = None
    for attempt, delay in enumerate(_IO_RETRY_BACKOFFS):
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if expected_type is not None and not isinstance(data, expected_type):
                print(
                    f"[json-read-err] {path.name} 根类型异常({type(data).__name__})，拒绝覆写",
                    flush=True,
                )
                return _clone_default(), False
            return data, True
        except FileNotFoundError:
            return _clone_default(), True
        except PermissionError as exc:
            last_exc = exc
            if attempt < len(_IO_RETRY_BACKOFFS) - 1:
                time.sleep(delay)
        except (json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            if attempt < len(_IO_RETRY_BACKOFFS) - 1:
                time.sleep(delay)
    print(f"[json-read-err] 读取 {path.name} 失败({last_exc})，拒绝覆写以保护原文件", flush=True)
    return _clone_default(), False


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """同目录临时文件 + os.replace 原子写入文本（含 Windows PermissionError 5 次短退避重试），异常时清理临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(content, encoding=encoding)
        last_exc: Exception | None = None
        for attempt, delay in enumerate(_IO_RETRY_BACKOFFS):
            try:
                os.replace(tmp, path)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                if attempt < len(_IO_RETRY_BACKOFFS) - 1:
                    time.sleep(delay)
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def atomic_write_json(path: Path, data: Any, *, indent: int | None = 2) -> None:
    """原子写入 UTF-8 JSON 文件。"""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent))


def safe_int(val: Any, default: int = 0) -> int:
    """安全将任意值转为整数，解析失败返回 default。"""
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int, minimum: int = 0) -> int:
    """读取整型环境变量并施加下界保护，未设置或非法值回退 default。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return max(minimum, default)
    return max(minimum, safe_int(raw.strip(), default))
