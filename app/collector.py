"""Central background collector for shared cricket match data."""

import argparse
import logging
import os
import re
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .config import Config
from .database import (
    get_connection,
    get_backfill_candidates,
    get_collector_state,
    initialize_database,
    cleanup_expired_data,
    save_collector_state,
    save_commentary,
    save_match,
    save_match_snapshot,
)
from .scraper import (
    extract_live_matches,
    extract_match_data,
    fetch_match_commentary,
    fetch_page,
)

logger = logging.getLogger(__name__)

COLLECTOR_LOCK_ID = 84721931
MAX_MATCH_WORKERS = max(1, min(int(os.getenv("COLLECTOR_WORKERS", "3")), 5))
COLLECTOR_INTERVAL = max(10, int(os.getenv("COLLECTOR_INTERVAL", "20")))
UPCOMING_REFRESH_INTERVAL = max(
    60, int(os.getenv("UPCOMING_REFRESH_INTERVAL", "3600"))
)
UNKNOWN_REFRESH_INTERVAL = max(
    20, int(os.getenv("UNKNOWN_REFRESH_INTERVAL", "60"))
)
BACKFILL_MAX_MATCHES = max(1, min(
    int(os.getenv("BACKFILL_MAX_MATCHES", "50")), 500
))
BACKFILL_DELAY = max(1.0, float(os.getenv("BACKFILL_DELAY", "2")))
CLEANUP_INTERVAL = max(3600, int(os.getenv("CLEANUP_INTERVAL", "3600")))
CLEANUP_BATCH_SIZE = max(
    1,
    min(int(os.getenv("CLEANUP_BATCH_SIZE", "1000")), 1000)
)
STOP_EVENT = threading.Event()

_LIVE_STATES = (
    "live", "in progress", "match in progress", "innings break",
    "stumps", "lunch", "lunch break", "tea", "tea break",
)
_UPCOMING_STATES = ("upcoming", "preview", "scheduled", "not started")
_COMPLETED_STATES = (
    "complete", "completed", "finished", "match over", "draw", "drawn",
    "abandoned", "cancelled", "canceled", "no result",
)


def _status_category(value):
    """Classify a structured status/state value, never a match title."""
    if not isinstance(value, str):
        return None
    status = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    if not status:
        return None
    if any(
        status == state or status.startswith(state + " ")
        for state in _COMPLETED_STATES
    ) or re.search(r"\b(won|wins|abandoned)\b", status):
        return "Completed"
    if status in _LIVE_STATES or any(
        status.startswith(state + " ")
        for state in (
            "live", "in progress", "match in progress", "innings break",
            "stumps day", "lunch break", "tea break",
        )
    ):
        return "Live"
    if any(
        status == state or status.startswith(state + " ")
        for state in _UPCOMING_STATES
    ):
        return "Upcoming"
    return None


def _normalized_status(*values):
    categories = [_status_category(value) for value in values]
    if "Completed" in categories:
        return "Completed"
    return next(
        (category for category in categories if category),
        "Unknown",
    )


def _is_live(match):
    return _normalized_status(
        match.get("state"),
        match.get("status"),
    ) == "Live"


def _match_state_key(match_id):
    return f"match:{int(match_id)}"


def _run_scheduled_cleanup(now=None):
    """Run one bounded cleanup per interval without blocking collection."""
    current_time = int(time.time() if now is None else now)
    state_key = "retention_cleanup"
    try:
        state = get_collector_state(state_key) or {}
        if not isinstance(state, dict):
            state = {}
        last_attempt = int(state.get("last_attempt_at") or 0)
        if current_time - last_attempt < CLEANUP_INTERVAL:
            return None
        state["last_attempt_at"] = current_time
        save_collector_state(state_key, state)
    except Exception:
        logger.exception("Could not schedule retention cleanup")
        return None

    try:
        deleted = cleanup_expired_data(batch_size=CLEANUP_BATCH_SIZE)
    except Exception:
        logger.exception("Retention cleanup failed; collection will continue")
        return None

    try:
        state.update({
            "last_success_at": current_time,
            "last_deleted_counts": deleted,
        })
        save_collector_state(state_key, state)
    except Exception:
        logger.exception("Could not save retention cleanup status")
    return deleted


def _effective_status(match, state):
    reported = _normalized_status(match.get("state"), match.get("status"))
    previous = _normalized_status(state.get("last_status"))
    if previous == "Completed" and reported != "Completed":
        return "Completed"
    if previous == "Live" and reported in ("Upcoming", "Unknown"):
        return "Live"
    return reported


def _should_collect(match, now, state=None):
    """Choose one collection policy using persisted successful timestamps."""
    match_id = int(match["id"])
    if state is None:
        state = get_collector_state(_match_state_key(match_id)) or {}
    if not isinstance(state, dict):
        state = {}
    status = _effective_status(match, state)
    if status == "Live":
        return "live"
    if status == "Completed":
        if state.get("final_scorecard_completed"):
            return None
        return "completed"
    last_metadata = float(state.get("last_metadata_success_at") or 0)
    refresh_interval = (
        UPCOMING_REFRESH_INTERVAL if status == "Upcoming"
        else UNKNOWN_REFRESH_INTERVAL
    )
    if now - last_metadata >= refresh_interval:
        return "upcoming"
    return None


def _collect_one_match(match, schedule=None):
    """Fetch and persist one scheduled match; failures stay isolated."""
    match_id = int(match["id"])
    url = f"{Config.CRICBUZZ_URL}/live-cricket-scorecard/{match_id}"

    soup, error = fetch_page(url)
    if soup is None:
        raise RuntimeError(f"Scorecard fetch failed: {error}")

    details = extract_match_data(soup)
    if not details.get("title"):
        raise RuntimeError("Scorecard did not contain a valid match title")

    combined = dict(match)
    combined.update(details)
    combined["id"] = match_id
    combined["match_id"] = match_id
    normalized_status = _normalized_status(
        details.get("state"),
        details.get("status"),
        match.get("state"),
        match.get("status"),
    )
    confirmed_completed = any(
        _status_category(value) == "Completed"
        for value in (details.get("state"), details.get("status"))
    )
    combined["status"] = normalized_status
    combined["state"] = details.get("state") or match.get("state")

    # Parent match must exist before snapshots and deliveries are inserted.
    save_match(combined, confirm_completed=confirmed_completed)

    live_payload = {
        "match_id": match_id,
        "title": details.get("title"),
        "teams": details.get("teams", []),
        "team_details": details.get("team_details", []),
        "status": normalized_status,
        "start_time": details.get("start_time") or match.get("start_time"),
        "current_score": details.get("current_score"),
        "innings": details.get("innings", []),
        "innings_scorecards": details.get("innings_scorecards", []),
        "run_rate": details.get("run_rate"),
        "batting": details.get("batting", []),
        "bowling": details.get("bowling", []),
    }

    save_match_snapshot(match_id, "live", live_payload)
    save_match_snapshot(
        match_id,
        "scorecard",
        details.get("innings_scorecards", [])
    )

    new_deliveries = 0
    commentary_ok = False

    if normalized_status == "Live":
        commentary_result = fetch_match_commentary(match_id)
        commentary_ok = bool(commentary_result.get("success"))
        if commentary_ok:
            new_deliveries = save_commentary(
                match_id,
                commentary_result.get("commentary", [])
            )
            save_match_snapshot(
                match_id,
                "miniscore",
                commentary_result.get("miniscore")
            )
        else:
            logger.warning("Commentary unavailable for match %s", match_id)

    collected_at = int(time.time())
    state = get_collector_state(_match_state_key(match_id)) or {}
    if not isinstance(state, dict):
        state = {}
    state.update({
        "last_success_at": collected_at,
        "last_status": normalized_status,
    })
    if normalized_status == "Live":
        state["last_live_success_at"] = collected_at
    else:
        state["last_metadata_success_at"] = collected_at
    if normalized_status == "Completed" and confirmed_completed:
        state["final_scorecard_completed"] = True
        state["final_scorecard_completed_at"] = collected_at
    save_collector_state(_match_state_key(match_id), state)

    return {
        "match_id": match_id,
        "new_deliveries": new_deliveries,
        "commentary_ok": commentary_ok,
        "status": normalized_status,
        "last_success_at": collected_at,
        "confirmed_completed": confirmed_completed,
    }


def run_cycle():
    """Refresh the listing and collect matches according to their schedules."""
    started = time.monotonic()
    homepage_url = f"{Config.CRICBUZZ_URL}/"
    soup, error = fetch_page(homepage_url)

    if soup is None:
        raise RuntimeError(f"Match listing fetch failed: {error}")

    matches = extract_live_matches(soup)
    valid_matches = []

    for match in matches:
        if not isinstance(match, dict) or not match.get("id"):
            continue
        try:
            match["id"] = int(match["id"])
            valid_matches.append(match)
        except (TypeError, ValueError) as exc:
            logger.warning("Skipping invalid match record: %s", exc)

    save_collector_state(
        "current_matches",
        [match["id"] for match in valid_matches]
    )

    scheduled_matches = []
    now = time.time()
    for match in valid_matches:
        status = _normalized_status(match.get("state"), match.get("status"))
        try:
            match_state = get_collector_state(
                _match_state_key(match["id"])
            ) or {}
            if not isinstance(match_state, dict):
                match_state = {}
            status = _effective_status(match, match_state)
            match["status"] = status
            save_match(match)
            schedule = _should_collect(match, now, match_state)
        except Exception as exc:
            logger.exception(
                "Could not determine collection schedule for match %s",
                match["id"],
            )
            schedule = None
            match["_schedule_error"] = str(exc)
            match["status"] = status
        if schedule:
            scheduled_matches.append((match, schedule))

    successful = 0
    failed = 0
    new_deliveries = 0
    failures = []
    result_successes = []

    with ThreadPoolExecutor(max_workers=MAX_MATCH_WORKERS) as executor:
        futures = {
            executor.submit(_collect_one_match, match, schedule): match["id"]
            for match, schedule in scheduled_matches
        }

        for future in as_completed(futures):
            match_id = futures[future]
            try:
                result = future.result()
                successful += 1
                new_deliveries += result["new_deliveries"]
                result_successes.append(result["last_success_at"])
            except Exception as exc:
                failed += 1
                failures.append({
                    "match_id": match_id,
                    "error": str(exc)[:250],
                })
                logger.exception("Collector failed for match %s", match_id)

    duration = round(time.monotonic() - started, 2)
    completed_at = int(time.time())
    previous_status = get_collector_state("collector_status") or {}
    if not isinstance(previous_status, dict):
        previous_status = {}
    last_match_success = max(
        result_successes,
        default=int(previous_status.get("last_match_collection_success_at") or 0)
    ) or None
    status = {
        "last_cycle_started_at": int(completed_at - duration),
        "last_success_at": completed_at,
        "last_match_collection_success_at": last_match_success,
        "duration_seconds": duration,
        "data_freshness_seconds": (
            max(0, completed_at - last_match_success)
            if last_match_success is not None else None
        ),
        "matches_discovered": len(valid_matches),
        "live_matches": sum(1 for match in valid_matches if _is_live(match)),
        "matches_attempted": len(scheduled_matches),
        "matches_collected": successful,
        "matches_failed": failed,
        "new_deliveries": new_deliveries,
        "failures": failures[:20],
    }

    save_collector_state("collector_status", status)
    logger.info("Collector cycle completed: %s", status)
    try:
        _run_scheduled_cleanup()
    except Exception:
        logger.exception("Retention cleanup failed; collection will continue")
    return status


def run_backfill(limit=None):
    """Backfill at most a configured number of unarchived completed matches."""
    initialize_database()
    requested_limit = BACKFILL_MAX_MATCHES if limit is None else int(limit)
    if requested_limit < 1:
        raise ValueError("Backfill limit must be at least 1")
    bounded_limit = min(requested_limit, BACKFILL_MAX_MATCHES)
    lock_connection = get_connection()
    acquired_lock = False
    try:
        lock_connection.autocommit = True
        with lock_connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(%s)",
                (COLLECTOR_LOCK_ID,)
            )
            result = cursor.fetchone()
        if not result or not result[0]:
            raise RuntimeError(
                "The collector advisory lock is held; backfill did not start"
            )
        acquired_lock = True

        candidates = get_backfill_candidates(bounded_limit)[:bounded_limit]
        successful = 0
        failed = 0
        for index, match in enumerate(candidates):
            normalized = {
                "id": match["match_id"],
                "match_id": match["match_id"],
                "title": match.get("title"),
                "status": "Completed",
                "start_time": match.get("start_time"),
            }
            try:
                result = _collect_one_match(normalized, "backfill")
                if (
                    result["status"] == "Completed"
                    and result.get("confirmed_completed")
                ):
                    successful += 1
                else:
                    failed += 1
                    logger.warning(
                        "Backfill match %s was not confirmed completed",
                        match["match_id"],
                    )
            except Exception:
                failed += 1
                logger.exception(
                    "Historical backfill failed for match %s",
                    match["match_id"],
                )
            if index + 1 < len(candidates):
                STOP_EVENT.wait(BACKFILL_DELAY)
                if STOP_EVENT.is_set():
                    break

        return {
            "matches_selected": len(candidates),
            "matches_collected": successful,
            "matches_failed": failed,
            "limit": bounded_limit,
        }
    finally:
        try:
            if acquired_lock:
                with lock_connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(%s)",
                        (COLLECTOR_LOCK_ID,)
                    )
                    cursor.fetchone()
        finally:
            lock_connection.close()


def _handle_shutdown_signal(signum, frame):
    logger.info("Collector received signal %s; shutting down", signum)
    STOP_EVENT.set()


def run_forever():
    """Run one collector process, protected by a PostgreSQL advisory lock."""
    initialize_database()
    lock_connection = get_connection()
    acquired_lock = False
    old_handlers = {}

    try:
        STOP_EVENT.clear()
        lock_connection.autocommit = True
        with lock_connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(%s)",
                (COLLECTOR_LOCK_ID,)
            )
            result = cursor.fetchone()

        if not result or not result[0]:
            logger.warning("Another collector owns the database lock; exiting")
            return
        acquired_lock = True

        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                old_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, _handle_shutdown_signal)

        logger.info(
            "Central collector started; interval=%ss workers=%s",
            COLLECTOR_INTERVAL,
            MAX_MATCH_WORKERS,
        )

        while not STOP_EVENT.is_set():
            try:
                with lock_connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
            except Exception:
                logger.exception(
                    "Collector lock connection was lost; exiting safely"
                )
                break

            cycle_started = time.monotonic()
            try:
                run_cycle()
            except Exception as exc:
                logger.exception("Collector cycle failed: %s", exc)
                try:
                    previous = get_collector_state("collector_status") or {}
                    if not isinstance(previous, dict):
                        previous = {}
                    previous.update({
                        "last_error": str(exc)[:500],
                        "last_error_at": int(time.time()),
                    })
                    save_collector_state(
                        "collector_status",
                        previous
                    )
                except Exception:
                    logger.exception("Could not save collector failure status")

            elapsed = time.monotonic() - cycle_started
            STOP_EVENT.wait(max(1, COLLECTOR_INTERVAL - elapsed))

    finally:
        for signum, old_handler in old_handlers.items():
            signal.signal(signum, old_handler)
        try:
            if acquired_lock:
                with lock_connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(%s)",
                        (COLLECTOR_LOCK_ID,)
                    )
                    cursor.fetchone()
        except Exception:
            logger.exception("Could not release collector advisory lock")
        try:
            lock_connection.close()
        except Exception:
            logger.exception("Could not close collector lock connection")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Fetch a bounded batch of completed matches without archived finals",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help=(
            "Maximum backfill matches (capped by BACKFILL_MAX_MATCHES); "
            "only valid with --backfill"
        ),
    )
    args = parser.parse_args(argv)
    if args.limit is not None and not args.backfill:
        parser.error("--limit requires --backfill")
    if args.backfill:
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be at least 1")
        STOP_EVENT.clear()
        logger.info("Historical backfill: %s", run_backfill(args.limit))
        return
    logging.basicConfig(level=logging.INFO)
    run_forever()


if __name__ == "__main__":
    main()
