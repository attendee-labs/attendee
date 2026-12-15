"""
A pool of idle bot runner tasks on ECS, which bots can be assigned to instead of waiting for a new task to start.

The ECS version of BotRunnerPodAssigner. Kubernetes gives us an atomic way to claim a runner pod (a patch that
tests its resourceVersion) and a way to tell the pod it was claimed (its labels, through a downward API volume).
ECS has neither, so both go through Redis:

- Each idle runner task keeps itself in a sorted set of idle runners for its task definition revision, refreshing
  its score (the time it last checked in) every few seconds. See the wait_for_bot_runner_ecs_task_assignment command.
- A launch claims a runner by removing it from that set, which only one launch can do. It then tags the task with
  the bot's object ID, so that ECS records which bot the task runs, and pushes the bot's object ID to a list that
  only that runner reads.
- A runner that finds itself removed from the set and isn't sent a bot exits, so that it can't be claimed and then left idle.

There is a pool for each bot class (see bots.bot_launchers.bot_selectors), named after it. A class's runners start from
the task definition its bots are launched with, so a bot only gets a runner with the resources it would get anyway.
The default class's pool is for bots without a webpage streamer, whose runners start from ECS_TASK_DEFINITION.
Runner tasks are tagged with their pool, and each pool has its own idle sets.

The pools are kept at the right size by the create_bot_runner_ecs_tasks command.
"""

import logging
import os

import redis
from django.conf import settings

from .bot_runner_pool_launch_counts import record_bot_runner_pool_launch
from .bot_selectors import DEFAULT_BOT_CLASS, bot_selectors
from .ecs_utils import BOT_ID_TAG_KEY, bot_class_task_definition, bot_task_definition, describe_tasks, ecs_cluster

logger = logging.getLogger(__name__)

# How often an idle runner checks in, and how long since its last check-in before it is no longer offered to launches.
# A runner that stops checking in (it crashed, or lost Redis) is dropped from the set once it is stale.
RUNNER_CHECK_IN_INTERVAL_SECONDS = 5
RUNNER_STALE_AFTER_SECONDS = 20

# How long a runner that was removed from the idle set waits to be sent a bot before it exits. A launch tags
# the task between removing it and sending the bot, so this has to allow for a slow TagResource call.
RUNNER_ASSIGNMENT_GRACE_SECONDS = 60

# How many idle runners a launch tries before giving up. It only moves on to another runner if the one it claimed turns out to be stopping.
MAX_RUNNERS_TO_TRY = 3

# Removes and returns one runner that checked in recently, and drops runners that haven't. Removing it is the
# claim: no other launch, and not the pool manager, can then take it.
_CLAIM_IDLE_RUNNER_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[1]))
local runners = redis.call('ZRANGE', KEYS[1], 0, 0)
if #runners == 0 then
    return false
end
redis.call('ZREM', KEYS[1], runners[1])
return runners[1]
"""

# Refreshes a runner's check-in time, but only if it is still in the set, so a claimed runner never puts itself back.
_CHECK_IN_SCRIPT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    redis.call('ZADD', KEYS[1], tonumber(redis.call('TIME')[1]), ARGV[1])
    return 1
end
return 0
"""

# Adds a runner to the set when it starts. Only used once per runner, for the same reason as above.
_REGISTER_SCRIPT = """
return redis.call('ZADD', KEYS[1], 'NX', tonumber(redis.call('TIME')[1]), ARGV[1])
"""


def bot_runner_ecs_task_pools() -> list[str]:
    """The pools there can be: one for each bot class. Each is sized by the pool manager, and off until it is."""
    return [DEFAULT_BOT_CLASS] + [selector.name for selector in bot_selectors()]


def bot_runner_ecs_task_pool(bot, bot_class: str) -> str | None:
    """The pool to assign the bot from, or None if it should get a dedicated task."""
    if os.getenv("USE_BOT_RUNNER_POOL", "false") != "true":
        return None
    if bot.join_at is not None:
        return None
    # The default pool's runners start from ECS_TASK_DEFINITION, which has no webpage streamer sidecar
    if bot_class == DEFAULT_BOT_CLASS and bot.should_launch_webpage_streamer():
        return None
    return bot_class


def bot_runner_pool_task_definition(pool: str) -> str:
    """The task definition the pool's runner tasks are started from."""
    if pool == DEFAULT_BOT_CLASS:
        return bot_task_definition()
    return bot_class_task_definition(pool)


def bot_runner_command(pool: str) -> list[str]:
    return ["python", "manage.py", "wait_for_bot_runner_ecs_task_assignment", "--pool", pool]


def get_redis_client(socket_timeout=2):
    return redis.from_url(settings.REDIS_URL_WITH_PARAMS, socket_timeout=socket_timeout, socket_connect_timeout=2)


def idle_runners_key(pool: str, task_definition_family: str, task_definition_revision) -> str:
    # One set per pool and revision, so that launches only get runners from their pool, started from its current task definition
    return f"bot_runner_ecs_tasks:idle:{pool}:{task_definition_family}:{task_definition_revision}"


def assignment_key(task_arn: str) -> str:
    return f"bot_runner_ecs_tasks:assignment:{task_arn}"


def register_idle_runner(redis_client, idle_key: str, task_arn: str) -> bool:
    return bool(redis_client.eval(_REGISTER_SCRIPT, 1, idle_key, task_arn))


def check_in_idle_runner(redis_client, idle_key: str, task_arn: str) -> bool:
    """Returns False if the runner is no longer in the idle set, because it was claimed or is being stopped."""
    return bool(redis_client.eval(_CHECK_IN_SCRIPT, 1, idle_key, task_arn))


def remove_idle_runner(redis_client, idle_key: str, task_arn: str) -> bool:
    """Returns True if the runner was idle and is now out of the set, so that no launch can claim it."""
    return bool(redis_client.zrem(idle_key, task_arn))


def resolve_task_definition(client, task_definition: str) -> dict:
    """Returns the task definition's ARN, family and revision. ECS_TASK_DEFINITION may be just a family,
    which ECS resolves to its latest active revision."""
    task_definition = client.describe_task_definition(taskDefinition=task_definition)["taskDefinition"]
    return {
        "arn": task_definition["taskDefinitionArn"],
        "family": task_definition["family"],
        "revision": task_definition["revision"],
    }


class BotRunnerEcsTaskAssigner:
    def __init__(self, client):
        self.client = client
        self.cluster = ecs_cluster()
        self.redis_client = get_redis_client()

    def assign_bot(self, bot_object_id: str, pool: str) -> dict:
        """
        Assign a bot to an idle bot runner task from the pool.

        Returns a dict with:
            - assigned: True if a runner task was sent the bot
            - task_arn: the runner task's ARN (if assigned)
            - error: what went wrong (if not assigned)
            - outcome_unknown: True if a runner may have been sent the bot. The bot must not be launched
              anywhere else, or it could end up running twice.
        """
        result = self._attempt_to_assign_bot(bot_object_id, pool)

        if result["assigned"]:
            record_bot_runner_pool_launch("assigned", pool)
        elif result.get("outcome_unknown"):
            record_bot_runner_pool_launch("outcome_unknown", pool)
        else:
            record_bot_runner_pool_launch("not_assigned", pool)
        return result

    def _attempt_to_assign_bot(self, bot_object_id: str, pool: str) -> dict:
        try:
            task_definition = resolve_task_definition(self.client, bot_runner_pool_task_definition(pool))
        except Exception as e:
            # Nothing was claimed yet, so the bot can safely go to a dedicated task
            logger.error("Failed to look up the bot task definition to assign bot %s: %s", bot_object_id, e)
            return {"assigned": False, "error": f"Failed to look up the bot task definition: {e}"}
        idle_key = idle_runners_key(pool, task_definition["family"], task_definition["revision"])

        for _ in range(MAX_RUNNERS_TO_TRY):
            try:
                task_arn = self.redis_client.eval(_CLAIM_IDLE_RUNNER_SCRIPT, 1, idle_key, RUNNER_STALE_AFTER_SECONDS)
            except redis.RedisError as e:
                # No runner was told anything yet, so the bot can safely go to a dedicated task. A runner that was
                # removed from the set by a script that did apply exits on its own once it isn't sent a bot.
                logger.error("Failed to claim a bot runner task for bot %s: %s", bot_object_id, e)
                return {"assigned": False, "error": f"Failed to claim a bot runner task: {e}"}
            if task_arn is None:
                logger.warning("No idle bot runner tasks available for bot %s", bot_object_id)
                return {"assigned": False, "error": "No idle bot runner tasks available"}
            task_arn = task_arn.decode() if isinstance(task_arn, bytes) else task_arn

            # From here on the runner is ours. If anything fails before it is sent the bot, it isn't put back:
            # it exits on its own after RUNNER_ASSIGNMENT_GRACE_SECONDS, and the pool manager replaces it.
            try:
                tasks = describe_tasks(self.client, self.cluster, [task_arn])
                if not any(task.get("lastStatus") == "RUNNING" and task.get("desiredStatus") == "RUNNING" for task in tasks):
                    # It checked in recently, but it is stopping (or already gone)
                    logger.info("Claimed bot runner task %s for bot %s is not running, trying another", task_arn, bot_object_id)
                    continue
                self.client.tag_resource(resourceArn=task_arn, tags=[{"key": BOT_ID_TAG_KEY, "value": bot_object_id}])
            except Exception as e:
                logger.error("Failed to prepare bot runner task %s for bot %s: %s", task_arn, bot_object_id, e)
                return {"assigned": False, "error": f"Failed to prepare bot runner task {task_arn}: {e}"}

            try:
                pipeline = self.redis_client.pipeline(transaction=True)
                pipeline.rpush(assignment_key(task_arn), bot_object_id)
                # In case the runner never reads it
                pipeline.expire(assignment_key(task_arn), 24 * 60 * 60)
                pipeline.execute()
            except redis.RedisError as e:
                # The push may have been applied even though we got an error
                logger.error("Bot runner task %s may or may not have been sent bot %s: %s", task_arn, bot_object_id, e)
                return {"assigned": False, "outcome_unknown": True, "task_arn": task_arn, "error": f"Bot runner task {task_arn} may or may not have been sent the bot: {e}"}

            logger.info("Assigned bot %s to bot runner task %s", bot_object_id, task_arn)
            return {"assigned": True, "task_arn": task_arn}

        return {"assigned": False, "error": f"Tried {MAX_RUNNERS_TO_TRY} bot runner tasks, and none were running"}
