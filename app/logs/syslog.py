from __future__ import annotations

from datetime import datetime


class SysLog:
    def __init__(self, mark: str = "") -> None:
        self.mark = mark.strip()

    def _prefix(self, level: str) -> str:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        mark = f"[{self.mark}]" if self.mark else ""
        return f"[{now}] [{level}] {mark}".strip()

    def log(self, message: str) -> None:
        print(f"{self._prefix('INFO')} {message}")

    def warn(self, message: str) -> None:
        print(f"{self._prefix('WARN')} {message}")

    def error(self, message: str) -> None:
        print(f"{self._prefix('ERROR')} {message}")
