"""Shared runtime switches between bots, workers and the web admin."""

from __future__ import annotations


class ServiceControl:
    """Small in-process switch board.

    ``paused`` is checked when new tasks arrive and when queue workers pick
    them up.  Pausing is cooperative: an upload already talking to 115 will
    finish, but nothing new starts.
    """

    def __init__(self) -> None:
        self.paused = False
