"""Remember where each user's next check for new public stars starts."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


class StarCheckpoint:
    """Store one star window per GitHub login in the selected state directory."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "stars.sqlite3"

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("CREATE TABLE IF NOT EXISTS star_checkpoint "
                           "(login TEXT PRIMARY KEY, start TEXT NOT NULL, seen TEXT NOT NULL)")
        return connection

    @staticmethod
    def _read(connection, login):
        row = connection.execute("SELECT start, seen FROM star_checkpoint WHERE login = ?",
                                 (login.casefold(),)).fetchone()
        return None if row is None else {"start": row[0], "seen": json.loads(row[1])}

    def load(self, login):
        with closing(self._connect()) as connection:
            return self._read(connection, login)

    def advance(self, login, previous, window):
        """Save ``window`` unless another check replaced ``previous`` in the meantime."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._read(connection, login) != previous:
                return False
            connection.execute("INSERT INTO star_checkpoint(login, start, seen) VALUES (?, ?, ?) "
                               "ON CONFLICT(login) DO UPDATE SET start = excluded.start, seen = excluded.seen",
                               (login.casefold(), window["start"], json.dumps(sorted(window["seen"]))))
            return True
