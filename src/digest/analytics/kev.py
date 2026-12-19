"""The CISA Known Exploited Vulnerabilities catalog.

Refreshed once per run. Any problem — network, HTTP status, bad JSON, missing
fields, a suspiciously short catalog — stops the refresh, is recorded in
``kev_refreshes``, and leaves the stored catalog exactly as it was. The next
run tries again. Rows are only ever upserted, so a bad download can never
remove an entry an earlier good one stored.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ..config import KevSettings
from ..db import transaction
from ..http import FetchError, HttpFetcher

log = logging.getLogger(__name__)

_CVE_ID = re.compile(r"^CVE-\d{4}-\d{4,7}$")


class KevError(Exception):
    """The downloaded catalog cannot be trusted."""


@dataclass
class KevResult:
    ok: bool
    n_entries: int
    error: str | None = None
    catalog_version: str | None = None


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def stored_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM kev").fetchone()[0])


def parse_catalog(text: str, *, previous_count: int, min_fraction: float) -> tuple[list[dict],
                                                                                    str | None]:
    """Validate a downloaded catalog. Raises :class:`KevError` if it looks wrong."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise KevError(f"not valid JSON ({exc.msg} at char {exc.pos})") from exc
    if not isinstance(data, dict) or not isinstance(data.get("vulnerabilities"), list):
        raise KevError("no `vulnerabilities` list in the catalog")

    entries: list[dict] = []
    bad = 0
    for item in data["vulnerabilities"]:
        cve = str(item.get("cveID") or "").strip().upper() if isinstance(item, dict) else ""
        if not _CVE_ID.match(cve):
            bad += 1
            continue
        entries.append({**item, "cveID": cve})

    if not entries:
        raise KevError("the catalog holds no valid entries")
    if bad > len(entries) * 0.05:
        raise KevError(f"{bad} malformed entries out of {bad + len(entries)}")
    if previous_count and len(entries) < previous_count * min_fraction:
        raise KevError(
            f"only {len(entries)} entries against {previous_count} stored — looks truncated"
        )
    return entries, data.get("catalogVersion")


def store_catalog(conn: sqlite3.Connection, entries: list[dict]) -> None:
    now = _now()
    with transaction(conn):
        conn.executemany(
            "INSERT INTO kev (cve_id, vendor, product, name, date_added, due_date, ransomware,"
            " short_description, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (cve_id) DO UPDATE SET vendor = excluded.vendor,"
            "   product = excluded.product, name = excluded.name,"
            "   date_added = excluded.date_added, due_date = excluded.due_date,"
            "   ransomware = excluded.ransomware,"
            "   short_description = excluded.short_description,"
            "   updated_at = excluded.updated_at",
            [
                (
                    e["cveID"],
                    e.get("vendorProject"),
                    e.get("product"),
                    e.get("vulnerabilityName"),
                    e.get("dateAdded"),
                    e.get("dueDate"),
                    e.get("knownRansomwareCampaignUse"),
                    e.get("shortDescription"),
                    now,
                )
                for e in entries
            ],
        )


def _record(conn: sqlite3.Connection, run_id: int | None, result: KevResult) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO kev_refreshes (run_id, attempted_at, status, n_entries,"
            " catalog_version, error) VALUES (?, ?, ?, ?, ?, ?)",
            (
                run_id,
                _now(),
                "ok" if result.ok else "failed",
                result.n_entries,
                result.catalog_version,
                result.error,
            ),
        )


def refresh(
    conn: sqlite3.Connection,
    fetcher: HttpFetcher,
    settings: KevSettings,
    *,
    run_id: int | None = None,
) -> KevResult:
    """Download and store the catalog. Never raises; failures are values."""
    previous = stored_count(conn)
    try:
        text = fetcher.get_text(settings.url, user_agent=settings.user_agent)
        entries, version = parse_catalog(
            text, previous_count=previous, min_fraction=settings.min_fraction
        )
        store_catalog(conn, entries)
        result = KevResult(ok=True, n_entries=len(entries), catalog_version=version)
        log.info("CISA KEV refreshed: %d entries (catalog %s)", len(entries), version)
    except (FetchError, KevError) as exc:
        result = KevResult(ok=False, n_entries=previous, error=str(exc)[:500])
        log.warning("CISA KEV refresh failed, keeping %d stored entries: %s", previous, exc)
    except Exception as exc:
        result = KevResult(ok=False, n_entries=previous, error=f"{type(exc).__name__}: {exc}")
        log.exception("CISA KEV refresh failed unexpectedly; keeping stored entries")
    try:
        _record(conn, run_id, result)
    except sqlite3.Error:
        log.exception("Could not record the KEV refresh")
    return result
