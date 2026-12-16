import logging
import math
import os
import signal
import time
from abc import ABC, abstractmethod
from collections import deque

import redis
from django.core.management.base import BaseCommand
from django.db import connection

from .bot_runner_pool_launch_counts import DEFAULT_BOT_RUNNER_POOL, get_bot_runner_pool_launch_counts

logger = logging.getLogger(__name__)


class BotRunnerPoolSizer:
    """Sizes one pool of bot runners from the recent bot launches that asked that pool for a runner."""

    def __init__(self, pool: str, *, min_size: int, max_size: int, peak_launch_multiplier: float, peak_launch_lookback_cycles: int, hold_max_size_seconds: float):
        self.pool = pool
        self.min_size = min_size
        self.max_size = max_size
        self.peak_launch_multiplier = peak_launch_multiplier
        self._launches_per_cycle = deque(maxlen=max(1, peak_launch_lookback_cycles))
        self._prev_launch_counts = None
        # Without launch history the pool would start at min_size, e.g. right before a spike after a deploy
        self._hold_max_size_until = time.monotonic() + hold_max_size_seconds

    def _count_new_launches(self):
        """
        Count the bot launches that asked for a runner since the previous call, by outcome.
        Returns None if the counts could not be read.

        The assigners record these as the launches happen, so they include launches that fell back to a
        dedicated pod or task because the pool was empty, and runners that were claimed and are already gone.
        """
        try:
            launch_counts = get_bot_runner_pool_launch_counts(self.pool)
        except redis.RedisError as e:
            logger.error("Failed to read launch counts for bot runner pool %s: %s", self.pool, e)
            return None

        new_launches = {}
        if self._prev_launch_counts is not None:
            for outcome, count in launch_counts.items():
                prev_count = self._prev_launch_counts.get(outcome, 0)
                # A total can only go down if the key was lost from Redis, in which case it restarted from zero
                new_launches[outcome] = count - prev_count if count >= prev_count else count
        self._prev_launch_counts = launch_counts
        return new_launches

    def desired_pool_size(self) -> int:
        """
        Size the pool from the poll cycle that had the most launches during the lookback. A claimed runner
        takes about a poll interval plus runner startup time to be replaced, so the pool keeps
        peak_launch_multiplier runners for each launch in that cycle to cover the launches that arrive in the meantime.
        Using the peak grows the pool on the cycle after a burst, and only shrinks it once the burst
        is older than the lookback.

        The pool is held at max_size on any cycle where the launch counts could not be read.
        """
        new_launches = self._count_new_launches()
        if new_launches is not None:
            self._launches_per_cycle.append(sum(new_launches.values()))

        peak_launches_per_cycle = max(self._launches_per_cycle, default=0)
        if new_launches is None:
            # Launches can't be seen right now, so the lookback may be missing a burst
            target = self.max_size
        elif time.monotonic() < self._hold_max_size_until:
            target = self.max_size
        else:
            target = math.ceil(peak_launches_per_cycle * self.peak_launch_multiplier)
        desired_count = max(self.min_size, min(self.max_size, target))

        logger.info(
            "Bot runner pool %s sizing: new launches this cycle %s, peak launches per cycle in lookback %s, desired pool size %s, launches per cycle in lookback (oldest first): %s",
            self.pool,
            new_launches,
            peak_launches_per_cycle,
            desired_count,
            ",".join(map(str, self._launches_per_cycle)),
        )
        return desired_count


class BotRunnerPoolManager(BaseCommand, ABC):
    """
    Base for the commands that keep pools of idle bot runners: create_bot_runner_pods (Kubernetes) and
    create_bot_runner_ecs_tasks (ECS). This sizes each pool from recent bot launches and runs the polling loop.
    Subclasses connect to their backend in _connect, and start or stop runners in _maintain_bot_runner_pool.
    Kubernetes has just the default pool. ECS can have more, declared in BOT_RUNNER_POOL_NAMES: see
    bots.bot_launchers.bot_runner_ecs_task_assigner.

    The default pool is sized by BOT_RUNNER_POOL_MIN_SIZE and BOT_RUNNER_POOL_MAX_SIZE (or the matching options).
    Any other pool, e.g. "audio", by BOT_RUNNER_POOL_AUDIO_MIN_SIZE and BOT_RUNNER_POOL_AUDIO_MAX_SIZE, which default
    to 0, so that the pool is off until it is sized. The peak launch multiplier and lookback apply
    to every pool.
    """

    def __init__(self):
        super().__init__()
        self._connect()

    @abstractmethod
    def _connect(self):
        """Set up the clients the pool needs. Called once, when the command is created."""

    @abstractmethod
    def _maintain_bot_runner_pool(self, pool: str, desired_count: int):
        """Ensure there are exactly `desired_count` unassigned bot runners in this pool."""

    def _bot_runner_pools(self) -> list[str]:
        """The pools this manager keeps. Each is sized on its own, from the launches recorded for it."""
        return [DEFAULT_BOT_RUNNER_POOL]

    def _clean_up_removed_bot_runner_pools(self, pools: list[str]):
        """Called after each cycle's pools are maintained, to stop runners from pools that are gone, if there can be any."""

    def add_arguments(self, parser):
        parser.add_argument(
            "--interval",
            type=int,
            default=60,
            help="Polling interval in seconds (default: 60)",
        )
        parser.add_argument(
            "--desired-count",
            type=int,
            default=None,
            help="Deprecated. Keeps the default pool at a fixed size by setting both --min-size and --max-size (default: from BOT_RUNNER_POOL_SIZE env var)",
        )
        parser.add_argument(
            "--min-size",
            type=int,
            default=None,
            help="Smallest size of the default pool, used when no bots have asked for a runner recently (default: from BOT_RUNNER_POOL_MIN_SIZE env var or 1)",
        )
        parser.add_argument(
            "--max-size",
            type=int,
            default=None,
            help="Largest size of the default pool, also held for the first --peak-launch-lookback-seconds after startup (default: from BOT_RUNNER_POOL_MAX_SIZE env var or 5)",
        )
        parser.add_argument(
            "--peak-launch-multiplier",
            type=float,
            default=None,
            help="Pool runners kept for each bot launch in the poll cycle that had the most launches during the lookback (default: from BOT_RUNNER_POOL_PEAK_LAUNCH_MULTIPLIER env var or 2)",
        )
        parser.add_argument(
            "--peak-launch-lookback-seconds",
            type=int,
            default=None,
            help="How far back to look for the poll cycle that had the most bot launches. A pool only shrinks once a burst of launches is older than this (default: from BOT_RUNNER_POOL_PEAK_LAUNCH_LOOKBACK_SECONDS env var or 3600)",
        )

    # Graceful shutdown flags
    _keep_running = True

    def _graceful_exit(self, signum, frame):
        logger.info("Received %s, shutting down after current cycle", signum)
        self._keep_running = False

    def _pool_size_limits(self, pool: str, opts) -> tuple[int, int]:
        if pool != DEFAULT_BOT_RUNNER_POOL:
            env_prefix = f"BOT_RUNNER_POOL_{pool.upper()}"
            return int(os.getenv(f"{env_prefix}_MIN_SIZE", "0")), int(os.getenv(f"{env_prefix}_MAX_SIZE", "0"))

        desired_count = opts["desired_count"] if opts["desired_count"] is not None else os.getenv("BOT_RUNNER_POOL_SIZE")
        min_size = opts["min_size"] if opts["min_size"] is not None else int(os.getenv("BOT_RUNNER_POOL_MIN_SIZE", desired_count if desired_count is not None else "1"))
        max_size = opts["max_size"] if opts["max_size"] is not None else int(os.getenv("BOT_RUNNER_POOL_MAX_SIZE", desired_count if desired_count is not None else "5"))
        return min_size, max_size

    def handle(self, *args, **opts):
        # Trap SIGINT / SIGTERM so the container can be stopped cleanly
        signal.signal(signal.SIGINT, self._graceful_exit)
        signal.signal(signal.SIGTERM, self._graceful_exit)

        interval = opts["interval"]
        peak_launch_multiplier = opts["peak_launch_multiplier"] if opts["peak_launch_multiplier"] is not None else float(os.getenv("BOT_RUNNER_POOL_PEAK_LAUNCH_MULTIPLIER", "2"))
        peak_launch_lookback_seconds = opts["peak_launch_lookback_seconds"] or int(os.getenv("BOT_RUNNER_POOL_PEAK_LAUNCH_LOOKBACK_SECONDS", "3600"))

        pools = self._bot_runner_pools()
        if not pools:
            logger.warning("No bot runner pools are configured, so there are none to keep")
        sizers = []
        for pool in pools:
            min_size, max_size = self._pool_size_limits(pool, opts)
            sizers.append(
                BotRunnerPoolSizer(
                    pool,
                    min_size=min_size,
                    max_size=max_size,
                    peak_launch_multiplier=peak_launch_multiplier,
                    peak_launch_lookback_cycles=math.ceil(peak_launch_lookback_seconds / interval),
                    hold_max_size_seconds=peak_launch_lookback_seconds,
                )
            )
            logger.info(
                "Bot runner pool %s: min size %s, max size %s, peak launch multiplier %s, peak launch lookback %ss",
                pool,
                min_size,
                max_size,
                peak_launch_multiplier,
                peak_launch_lookback_seconds,
            )
        logger.info("Bot runner pool manager started, polling every %s seconds", interval)

        while self._keep_running:
            began = time.monotonic()
            try:
                for sizer in sizers:
                    if not self._keep_running:
                        break
                    try:
                        self._maintain_bot_runner_pool(sizer.pool, sizer.desired_pool_size())
                    except Exception:
                        logger.exception("Bot runner pool %s maintenance cycle failed", sizer.pool)
                if self._keep_running:
                    self._clean_up_removed_bot_runner_pools(pools)
            except Exception:
                logger.exception("Cleaning up removed bot runner pools failed")
            finally:
                # Close stale connections so the loop never inherits a dead socket
                connection.close()

            # Sleep the remainder of the interval
            elapsed = time.monotonic() - began
            remaining_sleep = max(0, interval - elapsed)

            # Break sleep into smaller chunks to allow for more responsive shutdown
            sleep_chunk = 1
            while remaining_sleep > 0 and self._keep_running:
                chunk_sleep = min(sleep_chunk, remaining_sleep)
                time.sleep(chunk_sleep)
                remaining_sleep -= chunk_sleep

            if elapsed > interval:
                logger.warning(
                    "Bot runner pool maintenance cycle took %.1fs, which is longer than the interval of %ss",
                    elapsed,
                    interval,
                )

        logger.info("Bot runner pool manager exited")
