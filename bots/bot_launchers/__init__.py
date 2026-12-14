"""Launchers start, inspect and stop the infrastructure that runs bots, one per LAUNCH_BOT_METHOD.

Launcher classes are resolved lazily: launchers import bots.models, which imports
bots.bot_pod_creator, so importing them eagerly here would create an import cycle.
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from .bot_launcher import BotLauncher, LaunchResult

_LAUNCHER_CLASS_PATHS = {
    "celery": "bots.bot_launchers.celery_bot_launcher.CeleryBotLauncher",
    "kubernetes": "bots.bot_launchers.kubernetes_bot_launcher.KubernetesBotLauncher",
    "docker-compose-multi-host": "bots.bot_launchers.docker_bot_launcher.DockerBotLauncher",
    "ecs": "bots.bot_launchers.ecs_bot_launcher.EcsBotLauncher",
}


def get_launcher_class(method: str) -> type[BotLauncher]:
    class_path = _LAUNCHER_CLASS_PATHS.get(method)
    if class_path is None:
        raise ImproperlyConfigured(f"Unknown launch bot method {method!r}. Expected one of {sorted(_LAUNCHER_CLASS_PATHS)}.")
    return import_string(class_path)


def get_launcher(method: str) -> BotLauncher:
    return get_launcher_class(method)()


def primary_launcher() -> BotLauncher:
    """The launcher that new bots are launched with."""
    return get_launcher(settings.LAUNCH_BOT_METHOD)


def enabled_launchers() -> list[BotLauncher]:
    """Every launcher a bot's infrastructure may be running under: the primary, then the alternate if one is configured."""
    launchers = [primary_launcher()]
    if settings.ALTERNATE_LAUNCH_BOT_METHOD and settings.ALTERNATE_LAUNCH_BOT_METHOD != settings.LAUNCH_BOT_METHOD:
        launchers.append(get_launcher(settings.ALTERNATE_LAUNCH_BOT_METHOD))
    return launchers


def launcher_for_this_bot() -> BotLauncher:
    """The launcher that launched the bot running in this process. Only meaningful inside a bot process.

    Launchers set the LAUNCH_BOT_METHOD_FOR_THIS_BOT env var on the processes they launch. Apart from the settings
    module, which derives BOT_HAS_DEDICATED_PROCESS from it, this is the only place that reads it.

    The Celery launcher sets nothing, because its bots run inside the worker process. So when it is unset, the bot was
    launched by Celery if Celery is enabled, and otherwise we fall back to LAUNCH_BOT_METHOD.
    """
    method = settings.LAUNCH_BOT_METHOD_FOR_THIS_BOT
    if not method:
        method = "celery" if "celery" in (settings.LAUNCH_BOT_METHOD, settings.ALTERNATE_LAUNCH_BOT_METHOD) else settings.LAUNCH_BOT_METHOD
    return get_launcher(method)


__all__ = [
    "BotLauncher",
    "LaunchResult",
    "get_launcher_class",
    "get_launcher",
    "primary_launcher",
    "enabled_launchers",
    "launcher_for_this_bot",
]
