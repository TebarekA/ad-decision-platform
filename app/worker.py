"""Scheduled platform pull. Runs as the Railway `worker` service.

Phase 1 does exactly two things: pull metrics, compute recommendations. It does not
touch an ad account. ENABLE_AUTO_ACT exists so the shape is visible, and it is not
wired to anything.
"""
from __future__ import annotations

import logging
import time

from app import config, refresh

log = logging.getLogger("worker")


def run_once() -> dict:
    """One pull-and-diagnose cycle. Returns a summary for telemetry.

    Reports OUTCOMES, not attempts - `clients_total` being non-zero while
    `accounts_written` is zero is the green-but-broken state to watch for.
    """
    if not config.ENABLE_PLATFORM_PULL:
        log.info("worker: ENABLE_PLATFORM_PULL is false - no pull performed")
        summary = refresh.empty_summary()
        summary["skipped"]["flag_disabled"] = 1
        return summary

    # Every skip names itself. A pull that does nothing because a credential never
    # arrived must not look like a pull that found nothing to do.
    blocked = [g for g in config.PHASE_1_INTEGRATIONS if not config.is_configured(g)]
    if blocked:
        summary = refresh.empty_summary()
        for group in blocked:
            log.warning("worker: %s not configured - missing %s",
                        group, ", ".join(config.missing(group)))
            summary["skipped"][f"no_credentials:{group}"] = 1
        return summary

    summaries = refresh.run_cycle()
    return summaries[-1] if summaries else refresh.empty_summary()


def main() -> None:
    logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log.info("worker start env=%s pull=%s sweep=%s recs=%s act=%s",
             config.ENV_NAME, config.ENABLE_PLATFORM_PULL,
             config.ENABLE_SNAPSHOT_REFRESH,
             config.ENABLE_RECOMMENDATIONS, config.ENABLE_AUTO_ACT)
    while True:
        try:
            summary = run_once()
            log.info("cycle complete %s", summary)
        except Exception:
            log.exception("cycle failed")
        time.sleep(config.SNAPSHOT_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
