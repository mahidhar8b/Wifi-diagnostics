"""Phase 4: a local web dashboard.

    python -m wifidiag.web

Flask serves two kinds of thing:

    /            one HTML page, which contains no data
    /api/...     JSON, which the page fetches for itself

Splitting them that way is what lets the page refresh its numbers without
reloading, and it means the data is inspectable on its own -- open
/api/status in a browser and you see exactly what the charts are drawing.

The route handlers here are deliberately tiny. All the SQL is in queries.py,
so a handler's whole job is: open the database, call one function, return
JSON. Anything more and the SQL becomes impossible to test without a web
server.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from .. import queries
from ..analysis import analyse

DEFAULT_DATABASE = "wifi.db"


def create_app(database_path: str | Path = DEFAULT_DATABASE) -> Flask:
    """Build the Flask application.

    This is the "application factory" pattern: instead of creating the app at
    import time, a function builds one when asked. That is what lets the tests
    create an app pointed at a throwaway database, rather than at yours.
    """
    app = Flask(__name__)
    app.config["DATABASE_PATH"] = Path(database_path)

    def open_database() -> sqlite3.Connection | None:
        """Open the database, or None if it is not there yet.

        Missing is a normal state, not an error: the dashboard may well be
        opened before the logger has ever run. The page says so rather than
        showing a 500.
        """
        path = app.config["DATABASE_PATH"]
        if not path.exists():
            return None
        return queries.connect(path)

    # NOTE ON `closing(...)` BELOW, because the obvious alternative is wrong:
    # `with connection:` on a sqlite3 connection is a TRANSACTION, not a
    # close -- it commits or rolls back and leaves the connection open. Using
    # it here leaked one open database handle per request, which a page
    # refreshing every 15 seconds turns into thousands. contextlib.closing
    # wraps any object with a .close() method so that `with` actually closes
    # it. Found by the tests: Windows refused to delete the temporary
    # database because files were still open.

    # -- the page ---------------------------------------------------------

    @app.route("/")
    def index():
        return render_template("index.html")

    # -- the data ---------------------------------------------------------

    @app.route("/api/status")
    def api_status():
        """Latest sample: the numbers across the top of the page."""
        connection = open_database()
        if connection is None:
            return jsonify({"database": False, "status": None, "summary": None})

        with closing(connection):
            return jsonify({
                "database": True,
                "status": queries.latest_status(connection),
                "summary": queries.summary(connection),
            })

    @app.route("/api/history")
    def api_history():
        """Time series for the charts. ?range=hour|day|week"""
        connection = open_database()
        if connection is None:
            return jsonify({"database": False, "points": [], "point_count": 0})

        # request.args holds the query string. Anything unrecognised falls
        # back to the default rather than erroring -- a hand-typed URL should
        # not be able to break the page.
        range_key = request.args.get("range", queries.DEFAULT_RANGE)

        with closing(connection):
            payload = queries.history(connection, range_key)
        payload["database"] = True
        return jsonify(payload)

    @app.route("/api/channels")
    def api_channels():
        """Nearby networks from recent scans, and how they crowd channels."""
        connection = open_database()
        if connection is None:
            return jsonify({"database": False, "networks": [], "channels": []})

        with closing(connection):
            payload = queries.nearby_networks(connection)
        payload["database"] = True
        return jsonify(payload)

    @app.route("/api/findings")
    def api_findings():
        """Phase 5: what the logged data actually supports saying."""
        connection = open_database()
        if connection is None:
            return jsonify({"database": False, "findings": [], "events": []})

        with closing(connection):
            rows = queries.analysis_rows(connection)
            # The channel verdict needs the scan, and the advice needs the
            # current channel and the router address, so both come along.
            scan = queries.nearby_networks(connection)
            latest = queries.latest_status(connection)

        payload = analyse(rows, radios=scan["networks"], latest=latest)
        payload["database"] = True
        return jsonify(payload)

    return app
