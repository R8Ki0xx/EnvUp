"""User facing errors: what happened, likely cause, and what to do next."""

from __future__ import annotations

from envup.i18n import has, t

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DOCKER = 2
EXIT_VERIFY = 3


class EnvUpError(Exception):
    """An expected failure, rendered without a Python traceback.

    Messages come from ``errors.<code>.what|why|next`` in the catalogue.
    """

    def __init__(self, code: str, /, *, exit_code: int = EXIT_ERROR, **params: object):
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code
        self.params = params

    def _part(self, part: str) -> str:
        key = f"errors.{self.code}.{part}"
        return t(key, **self.params) if has(key) else ""

    @property
    def what(self) -> str:
        return self._part("what") or self.code

    @property
    def why(self) -> str:
        return self._part("why")

    @property
    def next_step(self) -> str:
        return self._part("next")

    def __str__(self) -> str:
        return self.what

    def as_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "what": self.what,
            "why": self.why,
            "next": self.next_step,
        }
