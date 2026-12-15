"""
Bot selectors sort bots into named classes, so that each class can be launched with its own resources and have its own
bot runner pool. Only the ECS launcher uses them so far.

Selectors are declared with environment variables:

    BOT_SELECTOR_NAMES=meet_voice_agent,audio_only
    BOT_SELECTOR_MEET_VOICE_AGENT={"meeting_platform": "google_meet", "has_webpage_streamer": true}
    BOT_SELECTOR_AUDIO_ONLY={"recording_type": ["audio_only", "no_recording"]}

A selector maps traits of the bot to the value it must have, or a list of values it may have. A bot matches if every
trait matches. Selectors are tried in the order BOT_SELECTOR_NAMES lists them, then the built-in webpage_streamer
selector, which matches bots with a webpage streamer (they need different resources, e.g. a sidecar on ECS). A bot
that matches none of them is in the default class.
"""

import json
import os
import re
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

# The class of bots that no selector matches. Its bot runner pool is the default pool, so it has the same name.
DEFAULT_BOT_CLASS = "default"
# The class of bots with a webpage streamer that no declared selector matches
WEBPAGE_STREAMER_BOT_CLASS = "webpage_streamer"

_SELECTOR_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class _Trait:
    value_of: callable
    allowed_values: tuple


# The traits a selector can match on, each computed by the bot the way the rest of the code sees it, so that
# defaults (e.g. a bot with no recording settings records mp4) and derived values (e.g. the meeting platform) apply.
# The allowed values are written out, rather than taken from the enums in bots.models, because the ECS launcher
# imports this module while settings load, before models can be imported. A test keeps them in step with the enums.
BOT_TRAITS = {
    # MeetingTypes
    "meeting_platform": _Trait(lambda bot: bot.meeting_type(), ("zoom", "google_meet", "teams", "webex")),
    # RecordingFormats
    "recording_format": _Trait(lambda bot: bot.recording_format(), ("mp4", "webm", "mp3", "none")),
    # RecordingTypes, by name
    "recording_type": _Trait(lambda bot: bot.recording_type().name.lower(), ("audio_and_video", "audio_only", "no_recording")),
    # Whether the bot runs a webpage streamer, which voice_agent_settings.reserve_resources asks for
    "has_webpage_streamer": _Trait(lambda bot: bot.should_launch_webpage_streamer(), (True, False)),
}


@dataclass(frozen=True)
class BotSelector:
    name: str
    # Trait name -> the values the trait may have
    expected_values: dict

    def matches(self, bot) -> bool:
        return all(BOT_TRAITS[trait].value_of(bot) in values for trait, values in self.expected_values.items())


def _parse_bot_selector(name: str) -> BotSelector:
    env_var = f"BOT_SELECTOR_{name.upper()}"
    specification = os.getenv(env_var)
    if not specification:
        raise ImproperlyConfigured(f"{env_var} must be set, because BOT_SELECTOR_NAMES lists {name}")
    try:
        specification = json.loads(specification)
    except json.JSONDecodeError as e:
        raise ImproperlyConfigured(f"{env_var} is not valid JSON: {e}")
    if not isinstance(specification, dict) or not specification:
        raise ImproperlyConfigured(f'{env_var} must be a JSON object of traits, such as {{"recording_type": "audio_only"}}')

    expected_values = {}
    for trait, values in specification.items():
        if trait not in BOT_TRAITS:
            raise ImproperlyConfigured(f"{env_var} has unknown trait {trait}. Known traits: {', '.join(BOT_TRAITS)}")
        values = tuple(values) if isinstance(values, list) else (values,)
        allowed_values = BOT_TRAITS[trait].allowed_values
        # Compare types too, so that e.g. 1 isn't accepted for true
        invalid_values = [value for value in values if not any(type(value) is type(allowed) and value == allowed for allowed in allowed_values)]
        if not values or invalid_values:
            raise ImproperlyConfigured(f"{env_var} has invalid values {invalid_values} for trait {trait}. Allowed values: {list(allowed_values)}")
        expected_values[trait] = values
    return BotSelector(name, expected_values)


def bot_selectors() -> list[BotSelector]:
    """The selectors from BOT_SELECTOR_NAMES, in order, then the built-in ones. Raises ImproperlyConfigured if any of them is invalid."""
    names = [name.strip() for name in os.getenv("BOT_SELECTOR_NAMES", "").split(",") if name.strip()]
    for name in names:
        if not _SELECTOR_NAME_PATTERN.match(name) or name in (DEFAULT_BOT_CLASS, WEBPAGE_STREAMER_BOT_CLASS):
            raise ImproperlyConfigured(f"Invalid bot selector name {name!r} in BOT_SELECTOR_NAMES: use lowercase letters, digits and underscores, and not {DEFAULT_BOT_CLASS!r} or {WEBPAGE_STREAMER_BOT_CLASS!r}")
    if len(set(names)) != len(names):
        raise ImproperlyConfigured("BOT_SELECTOR_NAMES lists a selector more than once")
    return [_parse_bot_selector(name) for name in names] + [BotSelector(WEBPAGE_STREAMER_BOT_CLASS, {"has_webpage_streamer": (True,)})]


def bot_class(bot) -> str:
    """The name of the first selector that matches the bot, or DEFAULT_BOT_CLASS if none does."""
    for selector in bot_selectors():
        if selector.matches(bot):
            return selector.name
    return DEFAULT_BOT_CLASS
