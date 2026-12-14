import logging
import time

from celery import shared_task

from bots.bot_launchers import enabled_launchers, primary_launcher
from bots.models import Bot, BotEventTypes, BotStates

logger = logging.getLogger(__name__)

# How long to wait for the bot's old infrastructure to go away before launching it again
WAIT_FOR_TERMINATION_ATTEMPTS = 20
WAIT_FOR_TERMINATION_INTERVAL_SECONDS = 5


def bot_was_asked_to_leave_before_joining(last_bot_event):
    return last_bot_event.event_type == BotEventTypes.LEAVE_REQUESTED and last_bot_event.old_state in (BotStates.STAGED, BotStates.JOINING)


def _bot_is_running_anywhere(bot, launchers):
    for launcher in launchers:
        try:
            if launcher.is_running(bot):
                return True
        except Exception as e:
            # Can't tell, so assume it may still be running
            logger.error(f"Error checking whether bot {bot.object_id} is running via {launcher.method}: {str(e)}")
            return True
    return False


# The task name is derived from this module path and function name, and CELERY_TASK_ROUTES refers to it.
# Keep both, even though the task now relaunches bots via whichever launcher is configured.
@shared_task(bind=True, soft_time_limit=3600)
def restart_bot_pod(self, bot_id):
    """
    Stop the bot's infrastructure and launch the bot again.
    """

    logger.info(f"Restarting bot {bot_id}")

    bot = Bot.objects.get(id=bot_id)

    last_bot_event = bot.last_bot_event()

    # If the bot was asked to leave while its pod was down, the restarted pod will start in the LEAVING state and leave
    if last_bot_event.event_type not in (BotEventTypes.JOIN_REQUESTED, BotEventTypes.STAGED) and not bot_was_asked_to_leave_before_joining(last_bot_event):
        logger.info(f"Bot {bot_id} is not in JOINING or STAGED state and was not asked to leave before joining, so not restarting it")
        return

    launchers = enabled_launchers()
    for launcher in launchers:
        launcher.terminate(bot, graceful=True)

    # Wait until the old infrastructure is gone
    for attempt in range(WAIT_FOR_TERMINATION_ATTEMPTS):
        if not _bot_is_running_anywhere(bot, launchers):
            break
        if attempt == WAIT_FOR_TERMINATION_ATTEMPTS - 1:
            raise Exception(f"Bot {bot_id} was still running after {WAIT_FOR_TERMINATION_ATTEMPTS} checks")
        time.sleep(WAIT_FOR_TERMINATION_INTERVAL_SECONDS)

    last_bot_event.requested_bot_action_taken_at = None
    if "pod_recreations" not in last_bot_event.metadata:
        last_bot_event.metadata["pod_recreations"] = []
    last_bot_event.metadata["pod_recreations"].append(int(time.time()))
    last_bot_event.save()

    bot.first_heartbeat_timestamp = None
    bot.last_heartbeat_timestamp = None
    bot.save()

    launch_result = primary_launcher().launch(bot, allow_bot_runner_pool=False)

    logger.info(f"Bot {bot_id} relaunch result: {launch_result}")
