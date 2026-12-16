"""kununu employer score and salary ranges (kind: scraper, with a browser-issued WAF token).

kununu.com sits behind an AWS WAF JavaScript challenge: HTTP clients without a valid
`aws-waf-token` cookie get HTTP 202 and a "Human Verification" page. A token copied from a
real browser works with curl_cffi (Chrome TLS impersonation); plain httpx is rejected.
How to get one: open www.kununu.com in a browser, devtools -> Application -> Cookies ->
`www.kununu.com` -> copy the value of `aws-waf-token` (or the whole Cookie request header),
and paste it on the Runs page (or into the terminal prompt of `stellenradar run`).
Only the `aws-waf-token` value is stored (`kununu_token.json` in the data dir) and sent.

The server never renews the token, so it expires at some point. A challenged request is
retried once after a pause (challenges can be transient). If it is still challenged the
token is marked expired: manual runs then ask for a fresh one (`ask_token`), scheduled runs
record the error and the pipeline posts one Discord notice.

robots.txt disallows the search page (`/*/search?*`); like the Xing source this module does
not honour robots.txt, and it fetches only one search page and one salary page per employer,
cached for `kununu.refresh_days`.

Data comes from the `__NEXT_DATA__` JSON of two pages:
- `/de/search?q=<name>`: `dehydratedState.queries[queryKey[0]=="profiles"]` -> profiles
- `/<country>/<slug>/gehalt`: `initialReduxState.salary.ranges` -> per-role salary ranges
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from .config import KununuCfg
from .normalize import norm_company
from .util import dumps_json, utcnow

log = logging.getLogger(__name__)

BASE_URL = "https://www.kununu.com"
TOKEN_FILE = "kununu_token.json"
CHALLENGE_RETRY_SLEEP_S = 30.0
MAX_TOKEN_PROMPTS = 3
MATCH_MIN_RATIO = 90
NO_TOKEN_MESSAGE = "kununu: no aws-waf-token saved; paste one on the Runs page"
EXPIRED_MESSAGE = "kununu: aws-waf-token rejected (AWS WAF challenge); paste a fresh one on the Runs page"
_TOKEN_COOKIE = re.compile(r"aws-waf-token=([^;\s]+)")
_BARE_TOKEN = re.compile(r"[0-9a-f-]{36}:[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+")

# LLM-rated, visible jobs above the score threshold (shared with llm/salary.py)
QUALIFYING_JOBS_SQL = (
    "j.status = 'active' AND j.hidden = 0 AND j.blocked_reasons = '[]' AND j.llm_score IS NOT NULL "
    "AND j.final_score > :score_above AND j.company_norm != ''"
)


class KununuParseError(RuntimeError):
    """A kununu page lacks the expected embedded JSON."""


class KununuBlocked(RuntimeError):
    """kununu still answers with the AWS WAF challenge."""


class KununuFetchError(RuntimeError):
    """Network error or unexpected HTTP status while fetching a kununu page."""


@dataclass(frozen=True)
class KununuProfile:
    slug: str
    country: str
    name: str
    score: float | None
    reviews: int | None


@dataclass
class KununuReport:
    looked_up: int = 0
    not_found: int = 0
    errors: list[str] = field(default_factory=list)
    newly_expired: bool = False  # the saved token flipped to expired during this run


@dataclass(frozen=True)
class TokenState:
    token: str
    saved_at: str
    expired_at: str | None


def _write_token_file(data_dir: Path, state: dict) -> None:
    path = data_dir / TOKEN_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_token(data_dir: Path) -> TokenState | None:
    path = data_dir / TOKEN_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("kununu: cannot read %s: %s", path, exc)
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        log.warning("kununu: %s is invalid; ignoring it", path)
        return None
    saved_at = data.get("saved_at")
    expired_at = data.get("expired_at")
    return TokenState(
        token=token,
        saved_at=saved_at if isinstance(saved_at, str) else "",
        expired_at=expired_at if isinstance(expired_at, str) else None,
    )


def save_token(data_dir: Path, token: str) -> None:
    _write_token_file(data_dir, {"token": token, "saved_at": utcnow(), "expired_at": None})


def mark_expired(data_dir: Path) -> bool:
    """Flag the saved token as rejected. True only when this flips it from valid to expired."""
    state = load_token(data_dir)
    if state is None or state.expired_at is not None:
        return False
    _write_token_file(
        data_dir, {"token": state.token, "saved_at": state.saved_at, "expired_at": utcnow()}
    )
    return True


def parse_token(raw: str) -> str | None:
    """The aws-waf-token value of a pasted bare token or Cookie header; None if there is none."""
    match = _TOKEN_COOKIE.search(raw)
    if match:
        return match.group(1)
    stripped = raw.strip()
    return stripped if _BARE_TOKEN.fullmatch(stripped) else None


class TokenPrompt:
    """One pending request for a fresh token while a manual web run waits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event: threading.Event | None = None
        self._reason = ""
        self._deadline = 0.0
        self._answer: str | None = None

    def ask(self, reason: str, timeout_s: float) -> str | None:
        """Block until `answer` is called or the timeout passes. None: timeout or skip."""
        event = threading.Event()
        with self._lock:
            self._event = event
            self._reason = reason
            self._deadline = time.monotonic() + timeout_s
            self._answer = None
        try:
            event.wait(timeout_s)
        finally:
            with self._lock:
                answer = self._answer
                self._event = None
                self._answer = None
        return answer

    def answer(self, token: str | None) -> bool:
        """Release the waiting run with `token` (None: skip). False when nothing waits."""
        with self._lock:
            if self._event is None:
                return False
            self._answer = token
            self._event.set()
            return True

    def pending(self) -> tuple[str, int] | None:
        """(reason, whole seconds left) of the waiting request, or None."""
        with self._lock:
            if self._event is None:
                return None
            return self._reason, max(0, int(self._deadline - time.monotonic()))


PROMPT = TokenPrompt()


def _next_data(html: str) -> dict:
    tag = BeautifulSoup(html, "html.parser").find("script", id="__NEXT_DATA__")
    if tag is None:
        raise KununuParseError("no __NEXT_DATA__")
    try:
        data = json.loads(tag.get_text())
    except ValueError as exc:
        raise KununuParseError("no __NEXT_DATA__") from exc
    if not isinstance(data, dict):
        raise KununuParseError("no __NEXT_DATA__")
    return data


def _dig(obj: object, *path: str) -> object:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def parse_search(html: str) -> list[KununuProfile]:
    queries = _dig(_next_data(html), "props", "pageProps", "dehydratedState", "queries")
    profiles_raw: list | None = None
    for query in queries if isinstance(queries, list) else []:
        key = query.get("queryKey") if isinstance(query, dict) else None
        if isinstance(key, list) and key and key[0] == "profiles":
            found = _dig(query, "state", "data", "profiles")
            profiles_raw = found if isinstance(found, list) else []
            break
    if profiles_raw is None:
        raise KununuParseError("no profiles query")
    out: list[KununuProfile] = []
    for p in profiles_raw:
        if not isinstance(p, dict) or not p.get("slug") or not p.get("name"):
            continue
        value = _dig(p, "score", "value")
        score = float(value) if isinstance(value, int | float) and value > 0 else None
        reviews = p.get("totalReviews")
        out.append(
            KununuProfile(
                slug=str(p["slug"]),
                country=str(p.get("countryCode") or "de"),
                name=str(p["name"]),
                score=score,
                reviews=reviews if isinstance(reviews, int) else None,
            )
        )
    return out


def best_match(company: str, profiles: list[KununuProfile]) -> KununuProfile | None:
    target = norm_company(company)
    if not target:
        return None
    best: tuple[tuple[float, bool, int], KununuProfile] | None = None
    for p in profiles:
        ratio = fuzz.token_set_ratio(norm_company(p.name), target)
        if ratio < MATCH_MIN_RATIO:
            continue
        key = (ratio, p.country == "de", p.reviews or 0)
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


def parse_salary_ranges(html: str) -> list[dict]:
    ranges = _dig(_next_data(html), "props", "initialReduxState", "salary", "ranges")
    out: list[dict] = []
    for r in ranges if isinstance(ranges, list) else []:
        if not isinstance(r, dict) or not r.get("jobRoleTitle"):
            continue
        out.append(
            {
                "role": r["jobRoleTitle"],
                "min": r.get("profileRangeMin"),
                "max": r.get("profileRangeMax"),
                "median": r.get("profileMedian"),
                "average": r.get("profileAverage"),
                "entries": r.get("profileNumberOfEntries"),
            }
        )
    return out


def _new_session():
    """Chrome-impersonating session (the WAF checks the TLS fingerprint along with the token)."""
    from curl_cffi.requests import Session

    session = Session(impersonate="chrome")
    session.headers.setdefault("Accept-Language", "de-DE,de;q=0.9,en;q=0.8")
    return session


def _is_challenge(status: int, headers, html: str) -> bool:
    if headers.get("x-amzn-waf-action") == "challenge":
        return True
    return "gokuProps" in html and "__NEXT_DATA__" not in html


def _request(session, url: str, token: str):
    try:
        return session.get(url, cookies={"aws-waf-token": token}, timeout=30)
    except Exception as exc:
        raise KununuFetchError(repr(exc)) from exc


def _fetch(session, url: str, token: str) -> str:
    """HTML of `url`; "" when the page does not exist (404/410)."""
    resp = _request(session, url, token)
    if _is_challenge(resp.status_code, resp.headers, resp.text):
        # challenges can be transient: pause, then one more try before calling the token expired
        time.sleep(CHALLENGE_RETRY_SLEEP_S)
        resp = _request(session, url, token)
        if _is_challenge(resp.status_code, resp.headers, resp.text):
            raise KununuBlocked("blocked by AWS WAF challenge")
    if resp.status_code in (404, 410):
        return ""
    if resp.status_code != 200:
        raise KununuFetchError(f"HTTP {resp.status_code} for {url}")
    return resp.text


def check_token(token: str) -> bool:
    """Whether kununu accepts `token` right now (one search request, no retry pause).

    Raises KununuFetchError when kununu cannot be reached or answers unexpectedly.
    """
    session = _new_session()
    try:
        resp = _request(session, f"{BASE_URL}/de/search?q=kununu", token)
    finally:
        session.close()
    if _is_challenge(resp.status_code, resp.headers, resp.text):
        return False
    if resp.status_code == 200 and "__NEXT_DATA__" in resp.text:
        return True
    raise KununuFetchError(f"HTTP {resp.status_code} without page data")


def pending_companies(conn: sqlite3.Connection, cfg: KununuCfg) -> list[sqlite3.Row]:
    """Employers of qualifying jobs without a fresh lookup: never looked up first, then oldest."""
    if cfg.max_companies_per_run == 0:
        return []
    cutoff = (datetime.now(UTC) - timedelta(days=cfg.refresh_days)).isoformat(timespec="seconds")
    return conn.execute(
        f"""SELECT j.company_norm AS company_norm, MIN(j.company) AS company
            FROM jobs j LEFT JOIN kununu_companies k ON k.company_norm = j.company_norm
            WHERE {QUALIFYING_JOBS_SQL} AND (k.company_norm IS NULL OR k.fetched_at < :cutoff)
            GROUP BY j.company_norm
            ORDER BY (k.company_norm IS NULL) DESC, k.fetched_at ASC, MAX(j.final_score) DESC
            LIMIT :limit""",
        {"score_above": cfg.score_above, "cutoff": cutoff, "limit": cfg.max_companies_per_run},
    ).fetchall()


_UPSERT = """
INSERT INTO kununu_companies (company_norm, query, slug, country, name, score, reviews, salary_ranges_json, fetched_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(company_norm) DO UPDATE SET
  query = excluded.query, slug = excluded.slug, country = excluded.country, name = excluded.name,
  score = excluded.score, reviews = excluded.reviews, salary_ranges_json = excluded.salary_ranges_json,
  fetched_at = excluded.fetched_at
"""


def enrich_companies(
    conn: sqlite3.Connection,
    data_dir: Path,
    cfg: KununuCfg,
    *,
    ask_token: Callable[[str], str | None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> KununuReport:
    """Look up the pending employers on kununu; a failed company stores nothing (retried next run).

    The token comes from `kununu_token.json` in `data_dir`. When it is missing or rejected,
    `ask_token(reason)` may supply a fresh one (it saves it itself; None: give up), at most
    MAX_TOKEN_PROMPTS times per run; the company that hit the challenge is then retried.

    `on_progress(done, total)` is invoked after each employer (looked up or
    not), so a long lookup can report progress.
    """
    report = KununuReport()
    rows = pending_companies(conn, cfg)
    if not rows:
        return report
    prompts = 0

    def renew(reason: str) -> str | None:
        nonlocal prompts
        if ask_token is None or prompts >= MAX_TOKEN_PROMPTS:
            return None
        prompts += 1
        return ask_token(reason)

    state = load_token(data_dir)
    token = state.token if state is not None else renew("no kununu token saved")
    if token is None:
        report.errors.append(NO_TOKEN_MESSAGE)
        return report
    session = _new_session()
    try:
        first = True
        index = 0
        while index < len(rows):
            row = rows[index]
            company = row["company"]
            if not first:
                time.sleep(cfg.request_delay_s)
            first = False
            try:
                search_html = _fetch(session, f"{BASE_URL}/de/search?{urlencode({'q': company})}", token)
                match = best_match(company, parse_search(search_html)) if search_html else None
                ranges: list[dict] = []
                if match is not None:
                    time.sleep(cfg.request_delay_s)
                    gehalt_html = _fetch(session, f"{BASE_URL}/{match.country}/{match.slug}/gehalt", token)
                    ranges = parse_salary_ranges(gehalt_html) if gehalt_html else []
            except KununuBlocked:
                report.newly_expired |= mark_expired(data_dir)
                fresh = renew("kununu rejected the saved token (AWS WAF challenge)")
                if fresh is None:
                    report.errors.append(EXPIRED_MESSAGE)
                    break
                token = fresh
                first = True  # the retry follows the pause the prompt already took
                continue
            except KununuFetchError as exc:
                report.errors.append(f"kununu: {exc}")
                break
            except KununuParseError as exc:
                report.errors.append(f"kununu: {company}: {exc}")
                index += 1
                continue
            if match is None:
                values = (None, None, None, None, None)
                report.not_found += 1
            else:
                values = (match.slug, match.country, match.name, match.score, match.reviews)
            conn.execute(
                _UPSERT,
                (row["company_norm"], company, *values, dumps_json(ranges), utcnow()),
            )
            conn.commit()
            report.looked_up += 1
            index += 1
            if on_progress is not None:
                on_progress(index, len(rows))
    finally:
        session.close()
    return report
