"""Phase 3: sample on a schedule and write to the database.

    python -m wifidiag.runner
    python -m wifidiag.runner --interval 10 --database wifi.db

Runs until you stop it with Ctrl+C. Everything interesting here is about the
two ways a long-running loop goes wrong: drifting off schedule, and dying
badly.
"""

import argparse
import signal
import sys
import threading
import time

from .collector import collect_sample
from .models import Status
from .probes import run_probes
from .storage import Database

DEFAULT_INTERVAL_SECONDS = 30
DEFAULT_DATABASE = "wifi.db"


class Stopper:
    """Turns Ctrl+C into an orderly shutdown instead of a stack trace.

    The problem with `time.sleep(30)` in a loop is that it is dead time. A
    stop request arriving one second in has to wait out the other 29, and if
    the interval were 5 minutes the program would look hung.

    A threading.Event fixes both halves. `wait(timeout)` sleeps like sleep()
    but returns the moment the event is set, so the signal handler only has
    to flip a flag and the loop wakes up immediately.

    Signal handlers must do as little as possible -- they interrupt whatever
    the program was doing, at any instruction. Setting a flag is safe;
    writing to a database from inside one is not, which is why this class
    only ever sets a flag.
    """

    def __init__(self):
        self._event = threading.Event()

        # SIGINT is Ctrl+C. SIGBREAK is Ctrl+Break, the Windows-only signal
        # that a parent process can actually send to a child. SIGTERM is the
        # polite "please exit" used by schedulers and service managers on
        # other systems; registering it costs nothing here and makes the same
        # code behave properly if it is ever run elsewhere.
        #
        # getattr guards each one because which signals exist depends on the
        # platform -- asking for signal.SIGBREAK on Linux is an AttributeError.
        for signal_name in ("SIGINT", "SIGBREAK", "SIGTERM"):
            handler = getattr(signal, signal_name, None)
            if handler is not None:
                signal.signal(handler, self._on_signal)

    def _on_signal(self, _signum, _frame) -> None:
        self._event.set()

    @property
    def stopped(self) -> bool:
        return self._event.is_set()

    def wait(self, seconds: float) -> None:
        """Sleep, but wake up instantly if a stop was requested."""
        if seconds > 0:
            self._event.wait(seconds)


def run(
    database_path: str = DEFAULT_DATABASE,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    include_scan: bool = True,
) -> int:
    """Sample in a loop until interrupted. Returns the number of samples written."""
    stopper = Stopper()
    written = 0

    with Database(database_path) as database:
        print(f"logging to {database.path} every {interval:g}s -- Ctrl+C to stop")
        print(f"{database.count_samples()} samples already in this database\n")

        while not stopper.stopped:
            # The deadline is set BEFORE the work, not after. Sampling takes a
            # few seconds (the scan is slow, and a failing ping waits for its
            # timeout), so sleeping a full interval afterwards would make the
            # real gap interval + however long the work took. Over a night of
            # logging that drift adds up and the samples stop being evenly
            # spaced -- which quietly distorts every average computed later.
            deadline = time.monotonic() + interval

            try:
                wifi = collect_sample(include_scan=include_scan)
                # Pass the adapter name so the DNS probe asks Windows for the
                # servers configured on THIS interface, not on Ethernet or a
                # virtual adapter that happens to be listed first.
                probes = run_probes(
                    interface_name=wifi.connection.interface_name if wifi.connection else None
                )
            except Exception as exc:  # noqa: BLE001
                # A background logger that dies at 3am has recorded nothing
                # about why. The collector and probes already handle their own
                # expected failures; this is the backstop for the unexpected
                # ones, so that one bad sample costs one sample.
                print(f"  sample failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                stopper.wait(deadline - time.monotonic())
                continue

            if stopper.stopped:
                # Interrupted mid-sample. The reading is half taken, so drop
                # it rather than storing something misleading.
                break

            sample_id = database.insert_sample(wifi, probes)
            written += 1
            print(_summarise(sample_id, wifi, probes))

            remaining = deadline - time.monotonic()
            if remaining < 0:
                # The work outlasted the interval. Carry on with the next
                # sample immediately rather than trying to catch up on the
                # slots we missed -- a backlog of pings would only make the
                # network slower and the readings worse.
                print(f"  (sampling took longer than the {interval:g}s interval)")
            stopper.wait(remaining)

        print(f"\nstopped. {written} samples written this run, "
              f"{database.count_samples()} in total, "
              f"{database.size_bytes() / 1024:.0f} KB on disk")

    return written


def _summarise(sample_id: int, wifi, probes) -> str:
    """One compact line per sample, so the terminal shows it is alive."""
    stamp = wifi.timestamp.astimezone().strftime("%H:%M:%S")

    if wifi.status is not Status.CONNECTED:
        return f"{stamp}  #{sample_id}  {wifi.status}"

    signal_text = f"{wifi.connection.signal_percent}%"
    gateway = probes.gateway
    internet = probes.internet
    dns = probes.dns

    def latency(result) -> str:
        if result is None:
            return "  --  "
        if result.avg_ms is None:
            return " LOST "
        return f"{result.avg_ms:5.1f}ms"

    loss = ""
    for result in (gateway, internet):
        if result is not None and result.loss_percent > 0:
            loss += f"  {result.label} loss {result.loss_percent:g}%"

    dns_text = f"{dns.duration_ms:.0f}ms" if dns and dns.resolved else "FAIL"

    return (
        f"{stamp}  #{sample_id}  {signal_text:>4}  "
        f"gw {latency(gateway)}  net {latency(internet)}  dns {dns_text:>6}{loss}"
    )


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and start logging.

    argparse is the standard library's option parser. It gives --help for
    free and handles the tedious parts (types, defaults, errors).
    """
    parser = argparse.ArgumentParser(
        prog="python -m wifidiag.runner",
        description="Sample WiFi state on a schedule and log it to SQLite.",
    )
    parser.add_argument(
        "--database", "-d", default=DEFAULT_DATABASE,
        help=f"database file to write to (default: {DEFAULT_DATABASE})",
    )
    parser.add_argument(
        "--interval", "-i", type=float, default=DEFAULT_INTERVAL_SECONDS,
        help=f"seconds between samples (default: {DEFAULT_INTERVAL_SECONDS})",
    )
    parser.add_argument(
        "--no-scan", action="store_true",
        help="skip the scan of nearby networks (faster, but no congestion data)",
    )
    args = parser.parse_args(argv)

    if args.interval < 1:
        parser.error("--interval must be at least 1 second")

    try:
        run(
            database_path=args.database,
            interval=args.interval,
            include_scan=not args.no_scan,
        )
    except KeyboardInterrupt:
        # Belt and braces. The signal handler normally catches Ctrl+C first,
        # but if it arrives at an awkward moment this stops the program from
        # ending in a stack trace, which looks like a crash to a user.
        print("\ninterrupted")
        return 130  # the conventional exit code for "killed by Ctrl+C"

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
