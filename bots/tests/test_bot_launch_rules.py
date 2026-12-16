import json
import os
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from bots.bot_launchers.bot_launch_rules import BOT_TRAITS, configured_bot_launch_rules
from bots.models import Bot, MeetingTypes, Organization, Project, RecordingFormats, RecordingTypes


class BotLaunchRulesTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def _bot(self, meeting_url="https://meet.google.com/abc-defg-hij", **settings):
        return Bot.objects.create(project=self.project, meeting_url=meeting_url, settings=settings)

    def _rules(self, rules):
        return patch.dict(os.environ, {"BOT_LAUNCH_RULES": rules if isinstance(rules, str) else json.dumps(rules)})

    def _matching(self, bot):
        """The actions of the rules that match the bot, in order."""
        return [rule.bot_runner_pool or rule.ecs_task_definition for rule in configured_bot_launch_rules() if rule.matches(bot)]

    def test_no_rules_without_bot_launch_rules(self):
        with patch.dict(os.environ, {"BOT_LAUNCH_RULES": ""}):
            self.assertIsNone(configured_bot_launch_rules())

    def test_rules_keep_their_order_and_match_on_every_trait(self):
        rules = [
            {"match": {"meeting_platform": "google_meet", "recording_format": ["mp3", "none"]}, "bot_runner_pool": "Meet_Audio"},
            {"match": {"recording_type": "audio_only"}, "ecs_task_definition": "audio_only"},
            {"match": {}, "ecs_task_definition": "default"},
        ]
        with self._rules(rules):
            rule = configured_bot_launch_rules()[0]
            # Names are case-insensitive
            self.assertEqual((rule.bot_runner_pool, rule.ecs_task_definition), ("meet_audio", None))
            self.assertEqual(self._matching(self._bot(recording_settings={"format": "mp3"})), ["meet_audio", "audio_only", "default"])
            self.assertEqual(self._matching(self._bot("https://zoom.us/j/123456789", recording_settings={"format": "mp3"})), ["audio_only", "default"])
            self.assertEqual(self._matching(self._bot("https://zoom.us/j/123456789", recording_settings={"format": "none"})), ["default"])
            # Without recording settings, a bot records mp4
            self.assertEqual(self._matching(self._bot()), ["default"])

    def test_has_webpage_streamer(self):
        with self._rules([{"match": {"has_webpage_streamer": True}, "bot_runner_pool": "voice"}]):
            self.assertEqual(self._matching(self._bot(voice_agent_settings={"url": "https://example.com/agent", "reserve_resources": True})), ["voice"])
            self.assertEqual(self._matching(self._bot(voice_agent_settings={"url": "https://example.com/agent"})), [])

    def test_is_scheduled(self):
        with self._rules([{"match": {"is_scheduled": False}, "bot_runner_pool": "main"}]):
            self.assertEqual(self._matching(self._bot()), ["main"])
            scheduled_bot = Bot.objects.create(project=self.project, meeting_url="https://meet.google.com/abc-defg-hij", join_at="2026-12-15T12:00:00Z")
            self.assertEqual(self._matching(scheduled_bot), [])

    def test_invalid_rules_are_errors(self):
        cases = {
            "not json": "[{match: {}}]",
            "not a list": '{"match": {}, "bot_runner_pool": "audio"}',
            "empty": "[]",
            "not an object": '["audio"]',
            "no match": [{"bot_runner_pool": "audio"}],
            "match not an object": [{"match": ["audio_only"], "bot_runner_pool": "audio"}],
            "no action": [{"match": {}}],
            "two actions": [{"match": {}, "bot_runner_pool": "audio", "ecs_task_definition": "audio"}],
            "unknown key": [{"match": {}, "bot_runner_pool": "audio", "fallback": "default"}],
            "unknown trait": [{"match": {"recording_settings.format": "mp3"}, "bot_runner_pool": "audio"}],
            "invalid value": [{"match": {"recording_format": "wav"}, "bot_runner_pool": "audio"}],
            "wrong type": [{"match": {"has_webpage_streamer": 1}, "bot_runner_pool": "voice"}],
            "no values": [{"match": {"recording_format": []}, "bot_runner_pool": "audio"}],
            "invalid name": [{"match": {}, "bot_runner_pool": "audio-only"}],
            "name not a string": [{"match": {}, "ecs_task_definition": 7}],
        }
        for case, rules in cases.items():
            with self.subTest(case=case), self._rules(rules), self.assertRaises(ImproperlyConfigured):
                configured_bot_launch_rules()

    def test_allowed_trait_values_match_the_enums(self):
        self.assertEqual(set(BOT_TRAITS["meeting_platform"].allowed_values), set(MeetingTypes.values))
        self.assertEqual(set(BOT_TRAITS["recording_format"].allowed_values), set(RecordingFormats.values))
        self.assertEqual(set(BOT_TRAITS["recording_type"].allowed_values), {recording_type.name.lower() for recording_type in RecordingTypes})
