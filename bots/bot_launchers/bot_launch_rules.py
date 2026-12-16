"""
Bot launch rules decide how each bot is launched. Only the ECS launcher uses them so far.

They are an ordered list in the BOT_LAUNCH_RULES environment variable:

    BOT_LAUNCH_RULES='[
      {"match": {"meeting_platform": "google_meet", "has_webpage_streamer": true}, "bot_runner_pool": "meet_streamer"},
      {"match": {"has_webpage_streamer": true}, "ecs_task_definition": "webpage_streamer"},
      {"match": {"recording_type": ["audio_only", "no_recording"]}, "bot_runner_pool": "audio"},
      {"match": {}, "ecs_task_definition": "default"}
    ]'

A rule's matcher maps traits of the bot to the value it must have, or a list of values it may have. A bot matches if
every trait matches, so {} matches every bot. A rule has one action:

- "bot_runner_pool": assign the bot to an idle bot runner from this pool. If the pool has none (or the bot is being
  restarted, which never uses pools), move on to the next rule that matches.
- "ecs_task_definition": launch the bot in a dedicated task from the task definition with this name. That ends it.

Rules are tried in order, and if none launches the bot, its launch fails. Names are case-insensitive. The ECS launcher
says what pool and task definition names refer to, and which rules apply without BOT_LAUNCH_RULES.
"""

import json
import os
import re
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

# The actions a rule can have. Each rule has exactly one.
RULE_ACTIONS = ("bot_runner_pool", "ecs_task_definition")


@dataclass(frozen=True)
class _Trait:
    value_of: callable
    allowed_values: tuple


# The traits a matcher can match on, each computed by the bot the way the rest of the code sees it, so that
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
    # Whether the bot was created with a join_at, to join at a set time
    "is_scheduled": _Trait(lambda bot: bot.join_at is not None, (True, False)),
}


@dataclass(frozen=True)
class BotMatcher:
    # Trait name -> the values the trait may have
    expected_values: dict

    def matches(self, bot) -> bool:
        return all(BOT_TRAITS[trait].value_of(bot) in values for trait, values in self.expected_values.items())


@dataclass(frozen=True)
class BotLaunchRule:
    matcher: BotMatcher
    # Exactly one of these is set
    bot_runner_pool: str | None = None
    ecs_task_definition: str | None = None

    def matches(self, bot) -> bool:
        return self.matcher.matches(bot)


def parse_name(name, where: str) -> str:
    """A pool or task definition name, lowercased. Raises ImproperlyConfigured if it is invalid."""
    if not isinstance(name, str) or not _NAME_PATTERN.match(name.lower()):
        raise ImproperlyConfigured(f"Invalid name {name!r} in {where}: use letters, digits and underscores, starting with a letter")
    return name.lower()


def _parse_bot_matcher(specification, where: str) -> BotMatcher:
    if not isinstance(specification, dict):
        raise ImproperlyConfigured(f'"match" in {where} must be a JSON object of traits, such as {{"recording_type": "audio_only"}}, or {{}} to match every bot')

    expected_values = {}
    for trait, values in specification.items():
        if trait not in BOT_TRAITS:
            raise ImproperlyConfigured(f"{where} has unknown trait {trait}. Known traits: {', '.join(BOT_TRAITS)}")
        values = tuple(values) if isinstance(values, list) else (values,)
        allowed_values = BOT_TRAITS[trait].allowed_values
        # Compare types too, so that e.g. 1 isn't accepted for true
        invalid_values = [value for value in values if not any(type(value) is type(allowed) and value == allowed for allowed in allowed_values)]
        if not values or invalid_values:
            raise ImproperlyConfigured(f"{where} has invalid values {invalid_values} for trait {trait}. Allowed values: {list(allowed_values)}")
        expected_values[trait] = values
    return BotMatcher(expected_values)


def _parse_bot_launch_rule(rule, where: str) -> BotLaunchRule:
    if not isinstance(rule, dict) or "match" not in rule:
        raise ImproperlyConfigured(f'{where} must be a JSON object with "match" and one of {", ".join(RULE_ACTIONS)}')
    unknown_keys = set(rule) - {"match", *RULE_ACTIONS}
    if unknown_keys:
        raise ImproperlyConfigured(f"{where} has unknown keys {sorted(unknown_keys)}")
    actions = [action for action in RULE_ACTIONS if action in rule]
    if len(actions) != 1:
        raise ImproperlyConfigured(f"{where} must have exactly one of {', '.join(RULE_ACTIONS)}")
    action = actions[0]
    return BotLaunchRule(_parse_bot_matcher(rule["match"], where), **{action: parse_name(rule[action], f"{where} {action}")})


def configured_bot_launch_rules() -> list[BotLaunchRule] | None:
    """The rules from BOT_LAUNCH_RULES, in order, or None if it isn't set. Raises ImproperlyConfigured if they are invalid."""
    value = os.getenv("BOT_LAUNCH_RULES", "").strip()
    if not value:
        return None
    try:
        rules = json.loads(value)
    except json.JSONDecodeError as e:
        raise ImproperlyConfigured(f"BOT_LAUNCH_RULES is not valid JSON: {e}")
    if not isinstance(rules, list) or not rules:
        raise ImproperlyConfigured("BOT_LAUNCH_RULES must be a non-empty JSON list of rules")
    return [_parse_bot_launch_rule(rule, f"BOT_LAUNCH_RULES rule {index + 1}") for index, rule in enumerate(rules)]
