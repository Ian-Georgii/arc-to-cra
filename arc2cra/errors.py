"""Exit codes and the exceptions that carry them.

Every command uses the same exit codes:

    0  done, or a dry run that passed
    1  a check failed
    2  refused, or bad usage
    3  the input is not in a state this tool covers (unknown version, unexpected shape)
    4  Cra or Arc is running
    5  a choice is needed from you

Messages are fixed text written in this package. They may name a file, a table or a settings
key, and they may carry counts. They never carry a value from your data.
"""

EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_REFUSED = 2
EXIT_UNSUPPORTED = 3
EXIT_BROWSER_RUNNING = 4
EXIT_CHOICE_NEEDED = 5

EXIT_NAMES = {
    EXIT_OK: "ok",
    EXIT_CHECK_FAILED: "check failed",
    EXIT_REFUSED: "refused",
    EXIT_UNSUPPORTED: "not covered",
    EXIT_BROWSER_RUNNING: "browser running",
    EXIT_CHOICE_NEEDED: "choice needed",
}


class Arc2CraError(Exception):
    """Base class. `message` is safe to print; `hint` says what to do next."""

    exit_code = EXIT_REFUSED

    def __init__(self, message, hint=None):
        Exception.__init__(self, message)
        self.message = message
        self.hint = hint


class CheckFailed(Arc2CraError):
    """A check failed. Nothing was changed, unless the message says otherwise."""

    exit_code = EXIT_CHECK_FAILED


class Refused(Arc2CraError):
    """A safety rule said no. Nothing was changed."""

    exit_code = EXIT_REFUSED


class UsageError(Arc2CraError):
    """Bad command line."""

    exit_code = EXIT_REFUSED


class Unsupported(Arc2CraError):
    """An input is in a state this tool does not cover (a version, a shape). Nothing was changed."""

    exit_code = EXIT_UNSUPPORTED


class BrowserRunning(Arc2CraError):
    """Cra or Arc is running. Nothing was changed."""

    exit_code = EXIT_BROWSER_RUNNING


class ChoiceNeeded(Arc2CraError):
    """The tool needs a decision from you before it can go on. Nothing was changed."""

    exit_code = EXIT_CHOICE_NEEDED


class AfterSwapError(CheckFailed):
    """Something failed after a file in Cra's folder was replaced.

    `undo_command` is the exact command that puts the backup back. It is always printed.
    """

    def __init__(self, message, undo_command=None, hint=None):
        CheckFailed.__init__(self, message, hint=hint)
        self.undo_command = undo_command
