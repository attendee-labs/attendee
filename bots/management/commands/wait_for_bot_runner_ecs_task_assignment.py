import logging
import os
import signal
import time

import requests
from django.core.management.base import BaseCommand

from bots.bot_launchers.bot_runner_ecs_task_assigner import (
    RUNNER_ASSIGNMENT_GRACE_SECONDS,
    RUNNER_CHECK_IN_INTERVAL_SECONDS,
    assignment_key,
    check_in_idle_runner,
    get_redis_client,
    idle_runners_key,
    register_idle_runner,
    remove_idle_runner,
)
from bots.bot_launchers.bot_runner_pool_launch_counts import DEFAULT_BOT_RUNNER_POOL
from bots.models import Bot
from bots.tasks import run_bot

logger = logging.getLogger(__name__)

# The webpage streamer exits after 15 minutes without a keepalive. Its bot sends them once it runs, so an idle runner
# sends them while it waits, in case its task has a webpage streamer sidecar.
WEBPAGE_STREAMER_KEEPALIVE_URL = "http://localhost:8000/keepalive"
WEBPAGE_STREAMER_KEEPALIVE_INTERVAL_SECONDS = 60


def read_task_metadata() -> dict:
    """Returns this task's ARN, task definition family and revision, from the ECS task metadata endpoint."""
    metadata_uri = os.getenv("ECS_CONTAINER_METADATA_URI_V4")
    if not metadata_uri:
        raise RuntimeError("ECS_CONTAINER_METADATA_URI_V4 is not set, so this is not running in an ECS task")
    response = requests.get(f"{metadata_uri}/task", timeout=5)
    response.raise_for_status()
    metadata = response.json()
    return {"task_arn": metadata["TaskARN"], "family": metadata["Family"], "revision": metadata["Revision"]}


class Command(BaseCommand):
    help = "Waits in the pool of idle ECS bot runner tasks until a bot is assigned to this task, then runs the bot"

    _keep_running = True
    _next_webpage_streamer_keepalive_at = 0.0
    _webpage_streamer_answered = False

    def add_arguments(self, parser):
        parser.add_argument("--pool", default=DEFAULT_BOT_RUNNER_POOL, help="The bot runner pool this task belongs to (default: default)")

    def _graceful_exit(self, signum, frame):
        logger.info("Received signal %s, shutting down...", signum)
        self._keep_running = False

    def handle(self, *args, **options):
        signal.signal(signal.SIGINT, self._graceful_exit)
        signal.signal(signal.SIGTERM, self._graceful_exit)

        task_metadata = read_task_metadata()
        task_arn = task_metadata["task_arn"]
        idle_key = idle_runners_key(options.get("pool", DEFAULT_BOT_RUNNER_POOL), task_metadata["family"], task_metadata["revision"])
        # Waiting for an assignment blocks on the socket, so the timeout has to be longer than each wait
        redis_client = get_redis_client(socket_timeout=RUNNER_CHECK_IN_INTERVAL_SECONDS + 10)

        register_idle_runner(redis_client, idle_key, task_arn)
        logger.info("Bot runner task %s waiting for a bot in %s...", task_arn, idle_key)
        bot_object_id = self._wait_for_assignment(redis_client, idle_key, task_arn)
        if bot_object_id is None:
            logger.info("Bot runner task exiting without assignment")
            return

        bot_id = Bot.objects.filter(object_id=bot_object_id).values_list("id", flat=True).first()
        if bot_id is None:
            logger.error("Bot runner task was assigned to unknown bot_object_id=%s, exiting", bot_object_id)
            return

        logger.info("Running run bot task for bot %s (%s)...", bot_object_id, bot_id)
        result = run_bot.run(bot_id)
        logger.info("Run bot task completed with result: %s", result)

    def _wait_for_assignment(self, redis_client, idle_key: str, task_arn: str) -> str | None:
        """
        Check in to the idle set until a bot is sent to this task.

        Returns the assigned bot object id, or None if shutdown was requested or this task was removed from
        the idle set and wasn't sent a bot.
        """
        removed_from_idle_set_at = None
        while self._keep_running:
            self._send_webpage_streamer_keepalive_if_due()
            try:
                if check_in_idle_runner(redis_client, idle_key, task_arn):
                    removed_from_idle_set_at = None
                elif removed_from_idle_set_at is None:
                    # Either a launch claimed us and is about to send a bot, or the pool manager is stopping us
                    logger.info("Bot runner task %s is no longer in the idle set, waiting up to %ss for a bot", task_arn, RUNNER_ASSIGNMENT_GRACE_SECONDS)
                    removed_from_idle_set_at = time.monotonic()
                elif time.monotonic() - removed_from_idle_set_at > RUNNER_ASSIGNMENT_GRACE_SECONDS:
                    logger.info("Bot runner task %s was not sent a bot after leaving the idle set", task_arn)
                    return None

                assignment = redis_client.blpop([assignment_key(task_arn)], timeout=RUNNER_CHECK_IN_INTERVAL_SECONDS)
            except Exception as e:
                # If this lasts, we stop checking in and drop out of the idle set, and then exit once Redis is back
                logger.warning("Bot runner task %s failed to check in or read its assignment: %s", task_arn, e)
                time.sleep(RUNNER_CHECK_IN_INTERVAL_SECONDS)
                continue

            if assignment is not None:
                bot_object_id = assignment[1].decode()
                logger.info("Bot runner task %s was assigned to bot %s", task_arn, bot_object_id)
                return bot_object_id

        # Stopping. Leave the idle set so that no launch claims us now.
        try:
            if not remove_idle_runner(redis_client, idle_key, task_arn):
                assignment = redis_client.lpop(assignment_key(task_arn))
                if assignment is not None:
                    logger.error("Bot runner task %s is stopping, so it can't run bot %s, which it was just assigned", task_arn, assignment.decode())
        except Exception as e:
            logger.warning("Bot runner task %s failed to leave the idle set: %s", task_arn, e)
        return None

    def _send_webpage_streamer_keepalive_if_due(self):
        if time.monotonic() < self._next_webpage_streamer_keepalive_at:
            return
        self._next_webpage_streamer_keepalive_at = time.monotonic() + WEBPAGE_STREAMER_KEEPALIVE_INTERVAL_SECONDS
        try:
            requests.post(WEBPAGE_STREAMER_KEEPALIVE_URL, json={}, timeout=5).raise_for_status()
            self._webpage_streamer_answered = True
        except Exception as e:
            if self._webpage_streamer_answered:
                logger.warning("Bot runner task failed to send a keepalive to its webpage streamer: %s", e)
            else:
                # Either this task has no webpage streamer, or it is still starting up
                logger.debug("No webpage streamer answered the keepalive: %s", e)
