from __future__ import annotations

from .agy import AgyDriver
from .base import Capabilities, ClientDriver, Diagnostic
from .claude import ClaudeDriver
from .codex import CodexDriver

DRIVERS: dict[str, type[ClientDriver]] = {
    "agy": AgyDriver,
    "codex": CodexDriver,
    "claude": ClaudeDriver,
}

__all__ = [
    "AgyDriver",
    "Capabilities",
    "ClaudeDriver",
    "ClientDriver",
    "CodexDriver",
    "DRIVERS",
    "Diagnostic",
]
