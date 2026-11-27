"""Start the dashboard.

    python -m wifidiag.web
    python -m wifidiag.web --port 8000 --database wifi.db
"""

import argparse

from . import DEFAULT_DATABASE, create_app

DEFAULT_PORT = 5000

# 127.0.0.1 is "this machine only". Binding to 0.0.0.0 would expose the
# dashboard to everyone on the WiFi -- including the neighbours whose network
# names it lists. There is no login here, so the address is the only thing
# keeping it private.
DEFAULT_HOST = "127.0.0.1"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m wifidiag.web",
        description="Serve the WiFi diagnostics dashboard on localhost.",
    )
    parser.add_argument("--database", "-d", default=DEFAULT_DATABASE,
                        help=f"database to read (default: {DEFAULT_DATABASE})")
    parser.add_argument("--port", "-p", type=int, default=DEFAULT_PORT,
                        help=f"port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="address to bind (default: 127.0.0.1, this machine only)")
    args = parser.parse_args(argv)

    app = create_app(args.database)
    print(f"dashboard on http://{args.host}:{args.port}  (reading {args.database})")
    print("Ctrl+C to stop\n")

    try:
        # debug=False on purpose. Flask's debug mode exposes an interactive
        # console that can run Python on this machine -- fine behind a
        # firewall you trust, a bad default for anything else.
        app.run(host=args.host, port=args.port, debug=False)
    except KeyboardInterrupt:
        print("\nstopped")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
