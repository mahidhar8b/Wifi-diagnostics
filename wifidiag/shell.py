"""Running an external Windows command and getting its text back.

Phase 1 had this logic inside netsh.py. Phase 2 needs exactly the same thing
for `ping` and `route`, so rather than copy it, it moved here and netsh.py now
uses it too. Extracting shared code the second time you need it -- not the
first, when you cannot yet see the shape of it -- is a decent rule of thumb.
"""

import subprocess

from .parsing import decode_output


class CommandError(Exception):
    """The command could not be run at all (missing, timed out, or not Windows)."""


class CommandResult:
    """What one command produced.

    We keep the return code and stderr instead of raising on failure. Windows
    tools often print something useful on stdout even when they exit non-zero
    -- `ping` reporting 100% loss is a FAILED command and a SUCCESSFUL
    measurement at the same time. The caller decides what it means.
    """

    def __init__(self, stdout: str, stderr: str, returncode: int):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_command(args: list[str], timeout: float) -> CommandResult:
    """Run a program and return its decoded output.

    Two deliberate choices, both worth knowing:

    * The command is a LIST, and shell=True is never used. With a list,
      Windows starts the program directly and the arguments are passed
      through untouched. A string would go via the shell, where characters
      like & or | get interpreted -- the classic shell-injection footgun.

    * We capture raw BYTES (no text=True) so decode_output can make the
      encoding decision itself. This matters more than it sounds: on this
      machine netsh emits UTF-8 but ping and route emit the legacy OEM
      codepage. Letting Python guess produces mojibake for one or the other.
    """
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            check=False,  # we inspect returncode ourselves
        )
    except FileNotFoundError as exc:
        raise CommandError(f"{args[0]} was not found -- this tool only runs on Windows") from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"{args[0]} did not respond within {timeout}s") from exc
    except OSError as exc:
        raise CommandError(f"could not run {args[0]}: {exc}") from exc

    return CommandResult(
        stdout=decode_output(completed.stdout or b""),
        stderr=decode_output(completed.stderr or b""),
        returncode=completed.returncode,
    )
