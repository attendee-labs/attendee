"""Launchers start, inspect and stop the infrastructure that runs bots, one per LAUNCH_BOT_METHOD.

Launcher classes are resolved lazily: launchers import bots.models, which imports
bots.bot_pod_creator, so importing them eagerly here would create an import cycle.
"""

import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from .bot_launcher import BotLauncher, LaunchResult

# Set by each launcher on the process it launches; see launcher_for_this_bot(). Internal: operators never set it.
LAUNCH_BOT_METHOD_FOR_THIS_BOT_ENV_VAR = "LAUNCH_BOT_METHOD_FOR_THIS_BOT"

_LAUNCHER_CLASS_PATHS = {
    "celery": "bots.bot_launchers.celery_bot_launcher.CeleryBotLauncher",
    "kubernetes": "bots.bot_launchers.kubernetes_bot_launcher.KubernetesBotLauncher",
    "docker-compose-multi-host": "bots.bot_launchers.docker_bot_launcher.DockerBotLauncher",
}


def get_launcher(method: str) -> BotLauncher:
    class_path = _LAUNCHER_CLASS_PATHS.get(method)
    if class_path is None:
        raise ImproperlyConfigured(f"Unknown launch bot method {method!r}. Expected one of {sorted(_LAUNCHER_CLASS_PATHS)}.")
    return import_string(class_path)()


def primary_launcher() -> BotLauncher:
    """The launcher that new bots are launched with."""
    return get_launcher(settings.LAUNCH_BOT_METHOD)


def enabled_launchers() -> list[BotLauncher]:
    """Every launcher a bot's infrastructure may be running under."""
    return [primary_launcher()]


def launcher_for_this_bot() -> BotLauncher:
    """The launcher that launched the bot running in this process. Only meaningful inside a bot process.

    Launchers set LAUNCH_BOT_METHOD_FOR_THIS_BOT on the processes they launch. The Celery launcher
    sets nothing, because its bots run inside the worker process, so we fall back to LAUNCH_BOT_METHOD.
    This is the only place that reads LAUNCH_BOT_METHOD_FOR_THIS_BOT.
    """
    return get_launcher(os.getenv(LAUNCH_BOT_METHOD_FOR_THIS_BOT_ENV_VAR) or settings.LAUNCH_BOT_METHOD)


__all__ = [
    "BotLauncher",
    "LaunchResult",
    "LAUNCH_BOT_METHOD_FOR_THIS_BOT_ENV_VAR",
    "get_launcher",
    "primary_launcher",
    "enabled_launchers",
    "launcher_for_this_bot",
]
