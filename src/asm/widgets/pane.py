"""Base class for the app's tabs."""

import sqlite3

from textual.containers import Container


class Pane(Container):
    """A tab whose background work reports a failed read or write instead of closing the app."""

    def run_worker(self, work, *args, **kwargs):
        def guarded():
            try:
                return work()
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self.app.call_from_thread(self.app.notify, str(exc), severity="error")

        return super().run_worker(guarded, *args, **kwargs)
