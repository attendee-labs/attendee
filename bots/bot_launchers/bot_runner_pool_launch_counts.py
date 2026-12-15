"""
Counts of bot launches that asked the bot runner pool for a runner, shared by the Kubernetes and ECS runner pools.
The pool managers size their pools from these.
"""

import logging

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

# Redis hash of how many bot launches asked for a runner, by outcome ("assigned", "not_assigned" or
# "outcome_unknown"). The pool manager sizes the pool from how fast these grow. They are running totals
# that are never reset, so only the difference between two readings means anything.
BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY = "bot_runner_pool:launch_counts"

# A pool manager can keep more than one pool, e.g. ECS keeps a separate pool for bots with a webpage streamer.
# Each pool's launches are counted separately, so that it is sized from its own demand.
DEFAULT_BOT_RUNNER_POOL = "default"


def bot_runner_pool_launch_counts_redis_key(pool: str) -> str:
    # The default pool keeps the key from before there were several pools
    if pool == DEFAULT_BOT_RUNNER_POOL:
        return BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY
    return f"{BOT_RUNNER_POOL_LAUNCH_COUNTS_REDIS_KEY}:{pool}"


_redis_client = None


def _get_redis_client():
    # Shared across the process. The short timeouts keep a slow Redis from holding up bot launches.
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(settings.REDIS_URL_WITH_PARAMS, socket_timeout=2, socket_connect_timeout=2)
    return _redis_client


def record_bot_runner_pool_launch(outcome: str, pool: str = DEFAULT_BOT_RUNNER_POOL):
    # This is only used for sizing the pool, so a Redis problem must never fail the launch
    try:
        _get_redis_client().hincrby(bot_runner_pool_launch_counts_redis_key(pool), outcome, 1)
    except Exception as e:
        logger.warning("Failed to record bot runner pool launch with outcome %s for pool %s: %s", outcome, pool, e)


def get_bot_runner_pool_launch_counts(pool: str = DEFAULT_BOT_RUNNER_POOL) -> dict[str, int]:
    """Returns the running total of bot launches that asked this pool for a runner, by outcome. Raises redis.RedisError if Redis can't be reached."""
    launch_counts = _get_redis_client().hgetall(bot_runner_pool_launch_counts_redis_key(pool))
    return {outcome.decode(): int(count) for outcome, count in launch_counts.items()}
