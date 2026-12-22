"""同 home 双 serve 锁：第二个实例明确报错，而不是抢同一份状态。

锁文件 ``<home>/.serve.lock`` 用 flock / msvcrt 非阻塞独占；进程退出
（正常或崩溃）时 OS 自动释放，不会留下死锁。锁内记录 pid/host/启动
时间，第二个实例报错时能告诉用户是谁占着。
"""

from __future__ import annotations

import contextlib
import os
import socket
import time
from pathlib import Path


class ServeLockError(RuntimeError):
    pass


class ServeLock:
    def __init__(self, home: Path | str):
        self.home = Path(home)
        self.path = self.home / ".serve.lock"
        self._fd: int | None = None

    def acquire(self) -> ServeLock:
        self.home.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            holder = ""
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                holder = os.read(fd, 512).decode("utf-8", errors="replace").strip()
            os.close(fd)
            raise ServeLockError(
                f"另一个 markbot serve 已在使用 home {self.home}"
                + (f"（{holder}）" if holder else "")
                + "；同一 home 不能跑两个 serve，请先停止已有实例"
                "（markbot gateway stop），或用 MARKBOT_HOME 指定另一个数据目录"
            ) from exc
        self._fd = fd
        info = (
            f"pid={os.getpid()} host={socket.gethostname()} "
            f"started_at={time.strftime('%Y-%m-%dT%H:%M:%S%z')}"
        )
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, info.encode("utf-8"))
            os.fsync(fd)
        return self

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if os.name == "posix":
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                import msvcrt

                with contextlib.suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> ServeLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def serve_lock_held(home: Path | str) -> bool:
    """home 是否正被 serve 占用（restore 前检查用，不真正占用）。"""
    if not Path(home).is_dir():
        return False
    lock = ServeLock(home)
    try:
        lock.acquire()
    except ServeLockError:
        return True
    lock.release()
    return False


__all__ = ["ServeLock", "ServeLockError", "serve_lock_held"]
