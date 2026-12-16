"""FlareSolverr transport: fallback for the Xing source when Cloudflare challenges direct requests."""

from __future__ import annotations

import time

import httpx

FLARESOLVERR_MAX_TIMEOUT_MS = 60_000
FLARESOLVERR_CLIENT_TIMEOUT_S = 90


class FlareSolverrError(RuntimeError):
    """FlareSolverr failed or could not fetch the page."""


def flare_get(base_url: str, url: str, *, session: str | None = None) -> str:
    """HTML of `url` through FlareSolverr.

    "": the target answered 404/410, i.e. the page does not exist (not a failure).
    Raises FlareSolverrError when FlareSolverr fails or the target answers otherwise than 200.
    """
    payload: dict = {"cmd": "request.get", "url": url, "maxTimeout": FLARESOLVERR_MAX_TIMEOUT_MS}
    if session is not None:
        payload["session"] = session
    data: dict | None = None
    last_exc: Exception | None = None
    # one retry: a single FlareSolverr blip must not kill the whole run
    for attempt in range(2):
        if attempt:
            time.sleep(2.0)
        try:
            resp = httpx.post(
                f"{base_url.rstrip('/')}/v1",
                json=payload,
                timeout=FLARESOLVERR_CLIENT_TIMEOUT_S,
            )
            data = resp.json()
            last_exc = None
            break
        except (httpx.HTTPError, ValueError) as exc:
            last_exc = exc
    if last_exc is not None:
        raise FlareSolverrError(f"request failed: {last_exc!r}")
    solution = data.get("solution") if isinstance(data, dict) else None
    if not isinstance(solution, dict):
        solution = {}
    status = data.get("status") if isinstance(data, dict) else None
    if status == "ok" and solution.get("status") in (404, 410):
        return ""
    if status != "ok" or solution.get("status") != 200:
        message = data.get("message") if isinstance(data, dict) else None
        raise FlareSolverrError(str(message or f"status={status} http={solution.get('status')}"))
    body = solution.get("response")
    if not isinstance(body, str):
        raise FlareSolverrError("response without body")
    return body
