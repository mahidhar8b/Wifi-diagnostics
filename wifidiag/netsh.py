"""Run the netsh commands and hand back their text.

The subprocess machinery used to live here; Phase 2 moved it to shell.py so
that ping and route could share it. What is left is just the two commands we
care about and the reasons we call them.
"""

from .shell import CommandResult, run_command

# If netsh has not answered in this many seconds, something is wrong (a wedged
# WLAN service, for instance). We would rather record a failed sample than
# hang a background logger forever.
DEFAULT_TIMEOUT = 15


def show_interfaces(timeout: float = DEFAULT_TIMEOUT) -> CommandResult:
    """Current connection: SSID, BSSID, signal, channel, radio type, rates."""
    return run_command(["netsh", "wlan", "show", "interfaces"], timeout=timeout)


def show_networks(timeout: float = DEFAULT_TIMEOUT) -> CommandResult:
    """Every visible network and the channel each of its radios uses.

    mode=bssid is what makes netsh list the individual radios and their
    channels. Without it you get one line per network name and no channel
    information at all, which would make congestion analysis impossible.
    """
    return run_command(["netsh", "wlan", "show", "networks", "mode=bssid"], timeout=timeout)
