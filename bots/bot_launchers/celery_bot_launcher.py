import logging

from .bot_launcher import BotLauncher, LaunchResult

logger = logging.getLogger(__name__)


class CeleryBotLauncher(BotLauncher):
    """Runs the bot as a task inside a Celery worker process.

    The bot shares the worker's process, so there is no infrastructure of its own to inspect
    or stop: is_running can't tell and terminate does nothing.
    """

    method = "celery"
    supports_relaunch_after_bot_stops_itself = True

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        from bots.tasks.run_bot_task import run_bot

        run_bot.delay(bot.id)
        return LaunchResult.launched()

    def is_running(self, bot) -> bool:
        # Always False because we can't tell: the bot is a task inside a shared worker process, with no
        # container or pod of its own to look up. This is why the Celery launcher doesn't support relaunch.
        return False

    def terminate(self, bot, *, graceful: bool = False) -> None:
        # There isn't a safe way to stop a bot that is running as a celery task
        logger.info("Not terminating bot %s: bots launched via celery cannot be terminated", bot.object_id)
