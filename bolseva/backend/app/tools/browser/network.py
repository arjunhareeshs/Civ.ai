"""Record request failures, HTTP errors and page errors around each action.

A submit can fail at the API even when the button click "worked"; this makes that visible.
"""

from __future__ import annotations

from ..registry import NetworkSummary

_TRACKED = {"document", "xhr", "fetch"}


class NetworkRecorder:
    def __init__(self) -> None:
        self.failed: list[str] = []
        self.http_errors: list[str] = []
        self.page_errors: list[str] = []
        self.blocked: list[str] = []

    def attach(self, page) -> None:
        page.on("requestfailed", self._on_failed)
        page.on("response", self._on_response)
        page.on("pageerror", self._on_pageerror)

    def _on_failed(self, request) -> None:
        if request.resource_type in _TRACKED:
            self.failed.append(f"{request.resource_type} {request.url[:150]} ({request.failure or 'failed'})")

    def _on_response(self, response) -> None:
        try:
            if response.status >= 400 and response.request.resource_type in _TRACKED:
                self.http_errors.append(f"{response.status} {response.url[:150]}")
        except Exception:  # noqa: BLE001
            pass

    def _on_pageerror(self, err) -> None:
        self.page_errors.append(str(err)[:200])

    def reset(self) -> None:
        self.failed.clear()
        self.http_errors.clear()
        self.page_errors.clear()
        self.blocked.clear()

    def summary(self) -> NetworkSummary:
        return NetworkSummary(failed_requests=self.failed[-5:], http_errors=self.http_errors[-5:],
                              page_errors=self.page_errors[-3:])
