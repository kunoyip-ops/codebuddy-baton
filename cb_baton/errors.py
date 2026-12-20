"""Shared error types."""

from __future__ import annotations


class BatonError(Exception):
    """Expected, user-facing error with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class AcpError(BatonError):
    """ACP transport or process lifecycle error."""


class AcpTimeout(AcpError):
    def __init__(self, message: str, method: str | None = None):
        super().__init__("acp_timeout", message)
        self.method = method


class AcpRpcError(AcpError):
    def __init__(self, rpc_code, message: str, method: str | None = None):
        self.rpc_code = rpc_code
        self.method = method
        super().__init__("acp_rpc_error", message)
