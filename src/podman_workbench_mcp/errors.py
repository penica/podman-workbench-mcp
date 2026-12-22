"""Errors that are reported to the MCP client."""


class WorkbenchError(Exception):
    """Base error."""


class PolicyError(WorkbenchError):
    """The request is not allowed by the configured policy."""


class PodmanError(WorkbenchError):
    """Podman returned an error."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status
