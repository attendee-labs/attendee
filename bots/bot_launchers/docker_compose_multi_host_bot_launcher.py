import logging

import docker

from .bot_launcher import BotLauncher, BotTerminationError, LaunchResult

logger = logging.getLogger(__name__)

# How long a graceful terminate waits for the bot's process to exit before killing it
GRACEFUL_STOP_TIMEOUT_SECONDS = 60


class DockerComposeMultiHostBotLauncher(BotLauncher):
    """Runs the bot in an ephemeral Docker container started by a worker on a bot launcher VM.

    The container is named after the bot (Bot.ephemeral_container_name), which is how we find it again.
    """

    method = "docker-compose-multi-host"

    # The container does exit with the bot, but this stays False so these bots keep the behaviour they had
    # before launchers existed (e.g. the static file servers' one-hour shutdown timer).
    process_exits_with_bot = False

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        from bots.tasks.run_bot_in_ephemeral_container_task import run_bot_in_ephemeral_container

        # Assign task to specific queue so that it gets picked up by a worker running in a bot launcher VM.
        run_bot_in_ephemeral_container.apply_async(args=[bot.id], queue="bot_launcher_vm")
        logger.info(f"Bot {bot.object_id} ({bot.id}) launched via run_bot_in_ephemeral_container task in queue bot_launcher_vm")
        return LaunchResult.launched()

    def is_running(self, bot) -> bool:
        container = self._find_container(docker.from_env(), bot)
        return container is not None and container.status in ("created", "running", "restarting", "paused")

    def terminate(self, bot, *, graceful: bool = False) -> None:
        container_name = bot.ephemeral_container_name()
        try:
            container = self._find_container(docker.from_env(), bot)
            if container is None:
                return
            if graceful:
                container.stop(timeout=GRACEFUL_STOP_TIMEOUT_SECONDS)
            container.remove(force=True)
            logger.info(f"Removed ephemeral container: {container_name}")
        except docker.errors.NotFound:
            # Container already gone (e.g. auto-removed after stopping), which is fine
            pass
        except Exception as e:
            raise BotTerminationError(f"Failed to remove container {container_name} for bot {bot.object_id}: {e}") from e

    def _find_container(self, client, bot):
        try:
            return client.containers.get(bot.ephemeral_container_name())
        except docker.errors.NotFound:
            return None
