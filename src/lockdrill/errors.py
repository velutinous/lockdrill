"""Error types. Each maps to a CLI exit code."""


class LockdrillError(Exception):
    """Base error."""

    exit_code = 3


class ConfigError(LockdrillError):
    """The lab file or its referenced files are invalid."""

    exit_code = 2


class SafetyError(LockdrillError):
    """A safety guard refused to continue (for example a non-disposable database)."""

    exit_code = 2


class ProvisionError(LockdrillError):
    """The disposable database could not be created or reached."""

    exit_code = 3


class Cancelled(LockdrillError):
    """The run was cancelled by the user (SIGINT/SIGTERM)."""

    exit_code = 130


class DeadlineExceeded(LockdrillError):
    """The run exceeded limits.total_timeout."""

    exit_code = 124
