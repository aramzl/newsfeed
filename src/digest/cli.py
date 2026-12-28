"""Command line interface."""

from __future__ import annotations

import logging
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from . import db
from .config import Config, ConfigError, load_config
from .http import HttpFetcher
from .logging_setup import configure_logging
from .models import RunCounts
from .notify import build_notifier
from .ollama import OllamaClient, OllamaUnavailable
from .pipeline import DigestPipeline, send_failure_alert
from .preferences import RatingError, record_rating

log = logging.getLogger(__name__)

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"

app = typer.Typer(
    help="Personal daily news digest: fetch, select, summarize, deliver.",
    no_args_is_help=True,
    add_completion=False,
)
sources_app = typer.Typer(help="Inspect configured sources.", no_args_is_help=True)
app.add_typer(sources_app, name="sources")
attacks_app = typer.Typer(
    help="The cyber attack tracker: a separate search, extracted into incidents.",
    no_args_is_help=True,
)
app.add_typer(attacks_app, name="attacks")

ConfigDir = Annotated[
    Path, typer.Option("--config", "-c", help="Directory holding the config files.")
]


@dataclass
class Context:
    """Everything a command needs, built once."""

    config: Config
    conn: sqlite3.Connection


def _bootstrap(config_dir: Path, *, verbose: bool = False, quiet: bool = False) -> Context:
    """Load config, start logging, open and migrate the database.

    ``quiet`` silences the console handler for commands that print their own
    report; the log file still records everything at the configured level.
    """
    try:
        config = load_config(config_dir)
    except ConfigError as exc:
        typer.secho(f"Configuration error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    console_level = "DEBUG" if verbose else ("CRITICAL" if quiet else None)
    configure_logging(config.settings.logging, console_level=console_level)

    try:
        conn = db.connect(config.settings.database_path)
        db.migrate(conn)
    except Exception as exc:
        typer.secho(f"Database error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    return Context(config=config, conn=conn)


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


@app.command()
def run(
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the digest instead of sending it.")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Show per-article decisions on the console.")
    ] = False,
    skip_enrich: Annotated[
        bool,
        typer.Option("--skip-enrich", help="Skip classification, clustering and the KEV refresh."),
    ] = False,
    skip_attacks: Annotated[
        bool, typer.Option("--skip-attacks", help="Skip the cyber attack sweep.")
    ] = False,
) -> None:
    """Fetch, select, summarize and deliver today's digest, then enrich it."""
    ctx = _bootstrap(config_dir, verbose=verbose)
    settings = ctx.config.settings
    notifier = build_notifier(settings.notifications, force_console=dry_run)

    with OllamaClient(settings.ollama) as ollama:
        try:
            ollama.check_ready(settings.ollama.required_models)
        except OllamaUnavailable as exc:
            log.error("Ollama not ready: %s", exc)
            typer.secho(f"Ollama not ready:\n{exc}", fg=typer.colors.RED, err=True)
            run_id = db.start_run(ctx.conn)
            db.finish_run(
                ctx.conn,
                run_id,
                status="failed",
                counts=RunCounts(),
                error_summary=str(exc),
            )
            if not dry_run:
                send_failure_alert(notifier, ctx.config, "failed", [str(exc)])
            raise typer.Exit(code=1) from exc

        with HttpFetcher(settings.fetch) as fetcher:
            pipeline = DigestPipeline(ctx.config, ctx.conn, ollama, fetcher, notifier)
            outcome = pipeline.run()

            # The digest is out; report on it before the slower enrichment.
            if outcome.status != "success":
                typer.secho(
                    f"Run {outcome.run_id} finished {outcome.status}: "
                    f"{len(outcome.errors)} problem(s). See `digest status`.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
                if not dry_run:
                    send_failure_alert(notifier, ctx.config, outcome.status, outcome.errors)
            else:
                typer.secho(
                    f"Run {outcome.run_id} success: "
                    f"{outcome.counts.summarized} article(s) delivered.",
                    fg=typer.colors.GREEN,
                )

            if settings.analytics.enabled and not skip_enrich and outcome.status != "failed":
                _enrich_after_run(ctx, ollama, fetcher, outcome)

            attacks = settings.attacks
            if (attacks.enabled and attacks.run_with_digest and not skip_attacks
                    and outcome.status != "failed"):
                _sweep_after_run(ctx, ollama, fetcher)

    if outcome.status == "failed":
        raise typer.Exit(code=1)


def _enrich_after_run(ctx: Context, ollama, fetcher, outcome) -> None:
    """Classify, cluster and refresh KEV. Problems here never fail the run."""
    from .analytics.enrich import Enricher

    try:
        result = Enricher(ctx.config, ctx.conn, ollama, fetcher).run(
            run_id=outcome.run_id,
            article_ids=outcome.article_ids,
            backlog=ctx.config.settings.analytics.backlog_per_run,
        )
    except Exception:
        log.exception("Enrichment failed")
        return
    typer.echo(
        f"Enrichment {result.status}: {result.classified} classified, "
        f"{result.clustered} clustered, {result.classify_remaining} unclassified left."
    )


def _sweep_after_run(ctx: Context, ollama, fetcher) -> None:
    """The cyber attack sweep. Problems here never fail the digest run."""
    from .attacks.sweep import AttackSweep

    try:
        result = AttackSweep(ctx.config, ctx.conn, ollama, fetcher).run()
    except Exception:
        log.exception("Attack sweep failed")
        return
    typer.echo(_sweep_line(result))


def _sweep_line(result) -> str:
    return (
        f"Attack sweep {result.status}: {result.new} new of {result.fetched} fetched,"
        f" {result.read} read, {result.reports} incident report(s)"
        f" ({result.ai_reports} with AI involvement), {result.remaining} left to read."
    )


# --------------------------------------------------------------------------- #
# rate
# --------------------------------------------------------------------------- #


@app.command()
def rate(
    item_id: Annotated[
        str | None, typer.Argument(help="Short id of a digest item, e.g. k7f2.")
    ] = None,
    rating: Annotated[
        str | None, typer.Argument(help="good or bad.")
    ] = None,
    last: Annotated[
        bool, typer.Option("--last", help="Rate every item in the latest digest, one by one.")
    ] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Record feedback so future selections improve."""
    ctx = _bootstrap(config_dir, quiet=True)

    if last:
        _rate_interactively(ctx)
        return

    if not item_id or not rating:
        typer.secho(
            "Give an id and a rating (`digest rate k7f2 good`) or use --last.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    try:
        record_rating(ctx.conn, item_id, rating)
    except RatingError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(f"Recorded {rating.lower()} for {item_id}.", fg=typer.colors.GREEN)
    _report_learning_state(ctx)


def _rate_interactively(ctx: Context) -> None:
    run_id = db.last_run_with_digest(ctx.conn)
    if run_id is None:
        typer.echo("No digest has been produced yet.")
        return

    rows = db.digest_items_for_run(ctx.conn, run_id)
    typer.echo(f"Rating {len(rows)} item(s) from run {run_id}. [g]ood / [b]ad / [s]kip / [q]uit\n")

    for row in rows:
        typer.secho(f"[{row['short_id']}] {row['title']}", bold=True)
        typer.echo(f"  {row['summary'] or '(no summary)'}")
        typer.echo(f"  {row['url_original']}")
        answer = typer.prompt("  rate", default="s").strip().lower()

        if answer in ("q", "quit"):
            break
        if answer in ("s", "skip", ""):
            typer.echo("  skipped\n")
            continue

        value = {"g": "good", "good": "good", "b": "bad", "bad": "bad"}.get(answer)
        if value is None:
            typer.echo("  not understood — skipped\n")
            continue

        record_rating(ctx.conn, row["short_id"], value)
        typer.echo(f"  recorded {value}\n")

    _report_learning_state(ctx)


def _report_learning_state(ctx: Context) -> None:
    total = db.feedback_count(ctx.conn)
    needed = ctx.config.settings.selection.min_ratings_for_learning
    if total >= needed:
        weight = ctx.config.settings.selection.learned_weight
        typer.echo(f"{total} rated article(s) — learned signal active at weight {weight:.2f}.")
    else:
        typer.echo(f"{total}/{needed} rated article(s) — learned signal not active yet.")


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #


@app.command()
def status(
    limit: Annotated[int, typer.Option("-n", "--limit", help="How many runs to show.")] = 10,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Show recent runs and anything that failed."""
    ctx = _bootstrap(config_dir, quiet=True)
    runs = db.recent_runs(ctx.conn, limit)

    if not runs:
        typer.echo("No runs recorded yet.")
        return

    colors = {
        "success": typer.colors.GREEN,
        "partial": typer.colors.YELLOW,
        "failed": typer.colors.RED,
        "running": typer.colors.BLUE,
    }

    typer.echo(f"{'run':>5}  {'kind':<7} {'started':<20} {'status':<8} {'dur':>8} {'fetch':>5} "
               f"{'new':>4} {'sel':>4} {'sum':>4}")
    for row in runs:
        typer.secho(
            f"{row['id']:>5}  {row['kind']:<7} {row['started_at'][:19]:<20} {row['status']:<8} "
            f"{_duration(row):>8} {row['n_fetched']:>5} {row['n_new']:>4} "
            f"{row['n_selected']:>4} {row['n_summarized']:>4}",
            fg=colors.get(row["status"]),
        )

    for row in runs:
        failures = db.failed_sources_for_run(ctx.conn, row["id"])
        if not row["error_summary"] and not failures:
            continue
        typer.echo(f"\nRun {row['id']} ({row['status']}):")
        for failure in failures:
            typer.echo(f"  source {failure['source_name']}: {failure['error']}")
        if row["error_summary"]:
            typer.echo(f"  {row['error_summary']}")

    typer.echo(f"\nLog: {ctx.config.settings.logging.file}")


def _duration(row) -> str:
    """Wall-clock length of a run, for the status table."""
    if not row["ended_at"]:
        return "-"
    try:
        start = datetime.fromisoformat(row["started_at"])
        end = datetime.fromisoformat(row["ended_at"])
    except ValueError:
        return "-"
    seconds = (end - start).total_seconds()
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    if seconds >= 60:
        return f"{seconds / 60:.0f}m"
    return f"{seconds:.0f}s"


# --------------------------------------------------------------------------- #
# show
# --------------------------------------------------------------------------- #


@app.command()
def show(
    for_date: Annotated[
        str | None,
        typer.Option("--date", help="Digest date as YYYY-MM-DD. Defaults to the latest."),
    ] = None,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Re-display a digest that was already produced."""
    ctx = _bootstrap(config_dir, quiet=True)

    if for_date:
        try:
            when = datetime.strptime(for_date, "%Y-%m-%d").date()  # noqa: DTZ007
        except ValueError as exc:
            typer.secho(f"Bad date {for_date!r} — expected YYYY-MM-DD.", fg=typer.colors.RED,
                        err=True)
            raise typer.Exit(code=2) from exc
        run_id = db.run_id_for_date(ctx.conn, when.isoformat())
        if run_id is None:
            typer.echo(f"No digest found for {for_date}.")
            raise typer.Exit(code=1)
    else:
        run_id = db.last_run_with_digest(ctx.conn)
        if run_id is None:
            typer.echo("No digest has been produced yet.")
            raise typer.Exit(code=1)
        when = date.today()  # noqa: DTZ011

    rows = db.digest_items_for_run(ctx.conn, run_id)
    typer.echo(f"Digest from run {run_id}\n")
    for row in rows:
        score = f"{row['final_score']:.2f}" if row["final_score"] is not None else "n/a"
        typer.secho(f"{row['position']}. [{row['short_id']}] {row['title']}", bold=True)
        typer.echo(f"   {row['summary'] or '(no summary)'}")
        typer.echo(f"   {row['url_original']}")
        typer.echo(f"   — {row['source_name']} · {score} · {row['llm_reason'] or ''}\n")


# --------------------------------------------------------------------------- #
# enrich
# --------------------------------------------------------------------------- #


@app.command()
def enrich(
    limit: Annotated[
        int | None,
        typer.Option("--limit", "-n", help="Classify at most this many articles (newest first)."),
    ] = None,
    reclassify: Annotated[
        bool, typer.Option("--reclassify", help="Redo articles from an older taxonomy version.")
    ] = False,
    recluster: Annotated[
        bool, typer.Option("--recluster", help="Rebuild every story cluster from scratch.")
    ] = False,
    no_classify: Annotated[
        bool, typer.Option("--no-classify", help="Only refresh KEV, embeddings and clusters.")
    ] = False,
    no_kev: Annotated[bool, typer.Option("--no-kev", help="Skip the CISA KEV download.")] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Classify the backlog, refresh CISA KEV and story clusters. Safe to stop and rerun."""
    from .analytics.enrich import Enricher

    ctx = _bootstrap(config_dir)
    settings = ctx.config.settings
    with OllamaClient(settings.ollama) as ollama:
        models = [settings.ollama.embedding_model]
        if not no_classify:
            models.append(settings.classify_model)
        try:
            ollama.check_ready(models)
        except OllamaUnavailable as exc:
            typer.secho(f"Ollama not ready:\n{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        with HttpFetcher(settings.fetch) as fetcher:
            result = Enricher(ctx.config, ctx.conn, ollama, None if no_kev else fetcher).run(
                backlog=limit,
                reclassify=reclassify,
                recluster=recluster,
                classify=not no_classify,
            )
    color = typer.colors.GREEN if result.status == "success" else typer.colors.YELLOW
    kev = {True: f"ok ({result.kev_entries} entries)", False: "failed, kept stored copy"}.get(
        result.kev_ok, "skipped"
    )
    classified = (
        "classification skipped"
        if no_classify
        else f"{result.classified} classified ({result.classify_failed} failed,"
        f" {result.classify_remaining} left)"
    )
    typer.secho(
        f"{result.status}: KEV {kev}, {result.embedded} embedded, {classified},"
        f" {result.clustered} clustered.",
        fg=color,
    )
    for error in result.errors:
        typer.echo(f"  {error}")


# --------------------------------------------------------------------------- #
# dashboard
# --------------------------------------------------------------------------- #


@app.command()
def dashboard(
    port: Annotated[int | None, typer.Option("--port", "-p", help="Port to listen on.")] = None,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Do not open the browser.")
    ] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Serve the trends dashboard on localhost until Ctrl-C."""
    from .dashboard.server import serve

    ctx = _bootstrap(config_dir, quiet=True)
    ctx.conn.close()
    analytics = ctx.config.settings.analytics
    serve(
        ctx.config,
        host=analytics.dashboard_host,
        port=port or analytics.dashboard_port,
        open_browser=not no_open,
    )


# --------------------------------------------------------------------------- #
# sources test
# --------------------------------------------------------------------------- #


@sources_app.command("test")
def sources_test(
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
    include_disabled: Annotated[
        bool, typer.Option("--all", help="Test disabled sources too.")
    ] = False,
    attacks: Annotated[
        bool, typer.Option("--attacks", help="Test the cyber attack search (attacks.yaml).")
    ] = False,
) -> None:
    """Fetch each source once and report whether it works."""
    from .sources import fetch_source

    ctx = _bootstrap(config_dir, quiet=True)
    pool = ctx.config.attack_sources if attacks else ctx.config.sources
    targets = pool if include_disabled else [s for s in pool if s.enabled]
    failures = 0

    with HttpFetcher(ctx.config.settings.fetch) as fetcher:
        for source in targets:
            result = fetch_source(source, fetcher, ctx.config.settings.fetch)
            if result.ok:
                sample = result.items[0].title[:60] if result.items else "(no items)"
                typer.secho(
                    f"OK    {source.name}: {len(result.items)} item(s) — {sample}",
                    fg=typer.colors.GREEN,
                )
            else:
                failures += 1
                typer.secho(f"FAIL  {source.name}: {result.error}", fg=typer.colors.RED)

    typer.echo(f"\n{len(targets) - failures}/{len(targets)} source(s) OK")
    if failures:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- #
# attacks
# --------------------------------------------------------------------------- #


@attacks_app.command("run")
def attacks_run(
    no_fetch: Annotated[
        bool, typer.Option("--no-fetch", help="Only read stored articles; do not search.")
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option("--limit", "-n",
                     help="Read at most this many articles for incidents (default:"
                          " attacks.max_per_run). -1 reads the whole backlog."),
    ] = None,
    reextract: Annotated[
        bool, typer.Option("--reextract", help="Redo articles read with an older schema.")
    ] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Search for cyber attacks worldwide and extract them into incidents."""
    from .attacks.sweep import AttackSweep

    ctx = _bootstrap(config_dir)
    settings = ctx.config.settings
    if not settings.attacks.enabled:
        typer.secho("The attack tracker is disabled (attacks.enabled in settings.yaml).",
                    fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    if not no_fetch and not ctx.config.enabled_attack_sources:
        typer.secho("No enabled sources in config/attacks.yaml; reading stored articles only.",
                    fg=typer.colors.YELLOW)
    with OllamaClient(settings.ollama) as ollama:
        models = [settings.extract_model]
        if not no_fetch:
            models += [settings.ollama.embedding_model]
            if settings.attacks.classify:
                models.append(settings.classify_model)
        try:
            ollama.check_ready(models)
        except OllamaUnavailable as exc:
            typer.secho(f"Ollama not ready:\n{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        with HttpFetcher(settings.fetch) as fetcher:
            result = AttackSweep(ctx.config, ctx.conn, ollama,
                                 None if no_fetch else fetcher).run(
                fetch=not no_fetch, limit=limit, reextract=reextract)
    color = typer.colors.GREEN if result.status == "success" else typer.colors.YELLOW
    typer.secho(_sweep_line(result), fg=color)
    for error in result.errors[:20]:
        typer.echo(f"  {error}")


@attacks_app.command("list")
def attacks_list(
    limit: Annotated[int, typer.Option("-n", "--limit", help="How many incidents.")] = 25,
    ai_only: Annotated[
        bool, typer.Option("--ai", help="Only incidents with AI involvement.")
    ] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Show the most recently reported incidents."""
    from .attacks.export import incident_rows

    ctx = _bootstrap(config_dir, quiet=True)
    rows = incident_rows(ctx.conn, ai_only=ai_only, limit=limit)
    if not rows:
        typer.echo("No incidents yet. Run `digest attacks run`.")
        return
    for r in rows:
        victim = r["victim_name"] or f"unnamed {r['victim_type'].replace('_', ' ')}"
        where = r["country_name"] or "?"
        ai = f"  AI: {r['ai_involvement']}" if r["ai_involvement"] != "none" else ""
        typer.echo(
            f"{(r['reported_at'] or '')[:10]}  {victim[:38]:<38} {where[:16]:<16}"
            f" {r['attack_type']:<18} {r['impact_level']:<8}{ai}"
        )
        if r["ai_involvement"] != "none" and r["ai_description"]:
            typer.echo(f"{'':12}{r['ai_description']}")


@attacks_app.command("export")
def attacks_export(
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="File to write (default: stdout).")
    ] = None,
    fmt: Annotated[str, typer.Option("--format", "-f", help="csv or json.")] = "csv",
    days: Annotated[
        int | None, typer.Option("--days", help="Only incidents reported in the last N days.")
    ] = None,
    ai_only: Annotated[
        bool, typer.Option("--ai", help="Only incidents with AI involvement.")
    ] = False,
    config_dir: ConfigDir = DEFAULT_CONFIG_DIR,
) -> None:
    """Export every incident with all its attributes and source links."""
    from datetime import UTC, timedelta

    from .attacks.export import incident_rows, to_csv, to_json

    if fmt not in ("csv", "json"):
        typer.secho("--format must be csv or json", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    ctx = _bootstrap(config_dir, quiet=True)
    since = None
    if days:
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = incident_rows(ctx.conn, since=since, ai_only=ai_only)
    text = to_csv(rows) if fmt == "csv" else to_json(rows)
    if out is None:
        typer.echo(text, nl=False)
    else:
        out.expanduser().write_text(text)
        typer.echo(f"Wrote {len(rows)} incident(s) to {out}", err=True)


def main() -> None:
    app()


if __name__ == "__main__":
    sys.exit(app())
