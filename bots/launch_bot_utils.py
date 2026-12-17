import json
import logging

from django.conf import settings

from bots.bot_launchers import primary_launcher
from bots.models import BotEventManager, BotEventSubTypes, BotEventTypes

logger = logging.getLogger(__name__)


def launch_bot(bot):
    launcher = primary_launcher()
    logger.info(f"Launching bot {bot.object_id} ({bot.id}) with method {launcher.method}")
    launch_result = launcher.launch(bot)
    if launch_result.is_failed:
        try:
            event_metadata = None
            if settings.STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA:
                event_metadata = {key: json.dumps(value) for key, value in launch_result.details.items()}

            BotEventManager.create_event(
                bot=bot,
                event_type=BotEventTypes.FATAL_ERROR,
                event_sub_type=BotEventSubTypes.FATAL_ERROR_BOT_NOT_LAUNCHED,
                event_metadata=event_metadata,
            )
        except Exception as e:
            logger.error(f"Failed to create fatal error bot not launched event for bot {bot.object_id} ({bot.id}): {str(e)}")
    return launch_result


def launch_adhoc_bot_from_view(bot):
    """Launch an adhoc (non-scheduled) bot from a webserver view.

    When ``settings.LAUNCH_ADHOC_BOTS_ASYNC`` is enabled, the actual launch is
    handed off to a Celery worker so the request thread returns immediately.
    Otherwise the bot is launched inline in the current (webserver) process.
    """
    if settings.LAUNCH_ADHOC_BOTS_ASYNC:
        from .tasks.launch_adhoc_bot_task import launch_adhoc_bot

        launch_adhoc_bot.delay(bot.id)
    else:
        launch_bot(bot)
