import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import docker
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings
from django.utils import timezone
from kubernetes import client

from bots.bot_launchers import _LAUNCHER_CLASS_PATHS, LaunchResult, enabled_launchers, get_launcher, launcher_for_this_bot, primary_launcher
from bots.bot_launchers.bot_launcher import BotTerminationError
from bots.bot_launchers.celery_bot_launcher import CeleryBotLauncher
from bots.bot_launchers.docker_compose_multi_host_bot_launcher import DockerComposeMultiHostBotLauncher
from bots.bot_launchers.kubernetes_bot_launcher import KubernetesBotLauncher
from bots.launch_bot_utils import launch_bot
from bots.management.commands.run_correct_failed_bot_launches import Command as CorrectFailedBotLaunchesCommand
from bots.models import Bot, BotEventManager, BotEventSubTypes, BotEventTypes, BotStates, Organization, Project
from bots.tasks.restart_bot_pod_task import WAIT_FOR_TERMINATION_ATTEMPTS, restart_bot_pod


class BotLauncherTestCase(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(project=project, meeting_url="https://meet.google.com/abc-defg-hij")


class GetLauncherTest(BotLauncherTestCase):
    def test_every_supported_method_has_a_launcher(self):
        self.assertEqual(set(_LAUNCHER_CLASS_PATHS), set(settings.SUPPORTED_LAUNCH_BOT_METHODS))
        for method in settings.SUPPORTED_LAUNCH_BOT_METHODS:
            self.assertEqual(get_launcher(method).method, method)

    def test_unsupported_launch_bot_methods_mean_celery_and_no_alternate(self):
        # Settings are only read once, so load them in a fresh process
        result = subprocess.run(
            [sys.executable, "-c", "import attendee.settings.base as settings; print(settings.LAUNCH_BOT_METHOD, settings.ALTERNATE_LAUNCH_BOT_METHOD)"],
            env={**os.environ, "LAUNCH_BOT_METHOD": "kubernetess", "ALTERNATE_LAUNCH_BOT_METHOD": "ecss"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip().splitlines()[-1], "celery None")

    def test_bot_pod_from_before_launch_method_for_this_bot_is_kubernetes(self):
        script = "import attendee.settings.base as settings; print(settings.LAUNCH_BOT_METHOD_FOR_THIS_BOT)"
        env = {key: value for key, value in os.environ.items() if key != "LAUNCH_BOT_METHOD_FOR_THIS_BOT"}
        result = subprocess.run([sys.executable, "-c", script], env={**env, "IS_A_BOT_POD": "true"}, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "kubernetes")

        # The method set by the launcher wins
        result = subprocess.run([sys.executable, "-c", script], env={**env, "IS_A_BOT_POD": "true", "LAUNCH_BOT_METHOD_FOR_THIS_BOT": "ecs"}, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "ecs")

    def test_unknown_method_is_an_error(self):
        with self.assertRaises(ImproperlyConfigured):
            get_launcher("docker")

    @override_settings(LAUNCH_BOT_METHOD="kubernetes")
    def test_primary_and_enabled_launchers_follow_setting(self):
        self.assertIsInstance(primary_launcher(), KubernetesBotLauncher)
        self.assertEqual([launcher.method for launcher in enabled_launchers()], ["kubernetes"])

    @override_settings(LAUNCH_BOT_METHOD="ecs", ALTERNATE_LAUNCH_BOT_METHOD="kubernetes")
    def test_enabled_launchers_include_alternate(self):
        self.assertEqual(primary_launcher().method, "ecs")
        self.assertEqual([launcher.method for launcher in enabled_launchers()], ["ecs", "kubernetes"])

    @override_settings(LAUNCH_BOT_METHOD="ecs", ALTERNATE_LAUNCH_BOT_METHOD="ecs")
    def test_alternate_equal_to_primary_is_ignored(self):
        self.assertEqual([launcher.method for launcher in enabled_launchers()], ["ecs"])

    @override_settings(LAUNCH_BOT_METHOD="ecs", ALTERNATE_LAUNCH_BOT_METHOD="kubernetes", LAUNCH_BOT_METHOD_FOR_THIS_BOT="kubernetes")
    def test_bot_launched_by_alternate_uses_alternate_launcher(self):
        launcher = launcher_for_this_bot()
        self.assertIsInstance(launcher, KubernetesBotLauncher)
        self.assertEqual(launcher.webpage_streamer_hostname(self.bot), self.bot.k8s_webpage_streamer_service_hostname())

    def test_launch_method_for_this_bot_defaults_to_celery(self):
        # The Celery launcher is the only one that doesn't set LAUNCH_BOT_METHOD_FOR_THIS_BOT, and tests run with it unset
        self.assertEqual(settings.LAUNCH_BOT_METHOD_FOR_THIS_BOT, "celery")
        with override_settings(LAUNCH_BOT_METHOD="kubernetes"):
            self.assertIsInstance(launcher_for_this_bot(), CeleryBotLauncher)

    @override_settings(LAUNCH_BOT_METHOD="celery", LAUNCH_BOT_METHOD_FOR_THIS_BOT="docker-compose-multi-host")
    def test_launcher_for_this_bot_prefers_method_set_by_launcher(self):
        self.assertIsInstance(launcher_for_this_bot(), DockerComposeMultiHostBotLauncher)

    def test_capabilities(self):
        kubernetes, docker_launcher, celery = KubernetesBotLauncher(), DockerComposeMultiHostBotLauncher(), CeleryBotLauncher()
        # The ECS launcher's capabilities are tested in test_ecs_bot_launcher
        self.assertTrue(kubernetes.supports_additional_storage and kubernetes.supports_relaunch and kubernetes.supports_saving_bot_logs_to_dashboard and kubernetes.supports_conserving_redis_connections)
        self.assertFalse(kubernetes.shuts_down_static_file_servers_after_an_hour)
        for launcher in (docker_launcher, celery):
            self.assertFalse(launcher.supports_additional_storage or launcher.supports_relaunch or launcher.supports_saving_bot_logs_to_dashboard or launcher.supports_conserving_redis_connections)
            self.assertTrue(launcher.shuts_down_static_file_servers_after_an_hour)
        self.assertTrue(kubernetes.supports_relaunch_after_bot_stops_itself and celery.supports_relaunch_after_bot_stops_itself)
        self.assertFalse(docker_launcher.supports_relaunch_after_bot_stops_itself)

    def test_webpage_streamer_hostname(self):
        self.assertEqual(KubernetesBotLauncher().webpage_streamer_hostname(self.bot), self.bot.k8s_webpage_streamer_service_hostname())
        self.assertEqual(DockerComposeMultiHostBotLauncher().webpage_streamer_hostname(self.bot), "attendee-webpage-streamer-local")
        self.assertEqual(CeleryBotLauncher().webpage_streamer_hostname(self.bot), "attendee-webpage-streamer-local")


@override_settings(BOT_POD_NAMESPACE="attendee")
@patch("kubernetes.config.load_incluster_config")
@patch("kubernetes.client.CoreV1Api")
class KubernetesBotLauncherTest(BotLauncherTestCase):
    def _pod(self, name, phase="Running", deletion_timestamp=None):
        return SimpleNamespace(metadata=SimpleNamespace(name=name, deletion_timestamp=deletion_timestamp, uid=f"uid-{name}", resource_version="7"), status=SimpleNamespace(phase=phase))

    def _mock_api(self, MockCoreV1Api, dedicated_pod=None, labelled_pods=()):
        MockCoreV1Api.reset_mock(return_value=True, side_effect=True)
        v1 = MockCoreV1Api.return_value
        if dedicated_pod is None:
            v1.read_namespaced_pod.side_effect = client.ApiException(status=404)
        else:
            v1.read_namespaced_pod.return_value = dedicated_pod
        v1.list_namespaced_pod.return_value = SimpleNamespace(items=list(labelled_pods))
        return v1

    def test_terminate_deletes_dedicated_and_assigned_runner_pods_immediately(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api, labelled_pods=[self._pod("bot-runner-a")])

        KubernetesBotLauncher().terminate(self.bot)

        self.assertEqual(
            v1.delete_namespaced_pod.call_args_list,
            [
                call(name=self.bot.k8s_pod_name(), namespace="attendee", grace_period_seconds=0),
                call(name="bot-runner-a", namespace="attendee", grace_period_seconds=0),
            ],
        )

    def test_graceful_terminate_gives_pods_time_to_shut_down(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api, dedicated_pod=self._pod(self.bot.k8s_pod_name()))

        KubernetesBotLauncher().terminate(self.bot, graceful=True)

        v1.delete_namespaced_pod.assert_called_once_with(name=self.bot.k8s_pod_name(), namespace="attendee", grace_period_seconds=60)

    def test_terminate_when_nothing_is_running_is_fine(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api)
        v1.delete_namespaced_pod.side_effect = client.ApiException(status=404)

        KubernetesBotLauncher().terminate(self.bot)

    def test_terminate_tries_every_pod_then_raises_if_any_failed(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api, labelled_pods=[self._pod("bot-runner-a")])
        v1.delete_namespaced_pod.side_effect = [client.ApiException(status=500), None]

        with self.assertRaises(BotTerminationError):
            KubernetesBotLauncher().terminate(self.bot)

        self.assertEqual(v1.delete_namespaced_pod.call_count, 2)

    def test_clean_up_finished_only_deletes_finished_pods_that_are_unchanged(self, MockCoreV1Api, _):
        labelled_pods = [self._pod("bot-runner-running"), self._pod("bot-runner-failed", "Failed"), self._pod("bot-runner-deleting", "Succeeded", deletion_timestamp="2026-01-01T00:00:00Z")]
        v1 = self._mock_api(MockCoreV1Api, dedicated_pod=self._pod(self.bot.k8s_pod_name(), "Succeeded"), labelled_pods=labelled_pods)

        KubernetesBotLauncher().clean_up_finished(self.bot)

        self.assertEqual([c.kwargs["name"] for c in v1.delete_namespaced_pod.call_args_list], [self.bot.k8s_pod_name(), "bot-runner-failed"])
        options = v1.delete_namespaced_pod.call_args_list[1].kwargs["body"]
        self.assertEqual((options.grace_period_seconds, options.preconditions.uid, options.preconditions.resource_version), (0, "uid-bot-runner-failed", "7"))

    def test_clean_up_finished_raises_if_a_pod_changed_since_it_was_looked_up(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api, dedicated_pod=self._pod(self.bot.k8s_pod_name(), "Failed"))
        v1.delete_namespaced_pod.side_effect = client.ApiException(status=409)

        with self.assertRaises(BotTerminationError):
            KubernetesBotLauncher().clean_up_finished(self.bot)

    def test_is_running(self, MockCoreV1Api, _):
        launcher = KubernetesBotLauncher()
        cases = [
            (None, [], False),
            (self._pod("dedicated", "Pending"), [], True),
            (self._pod("dedicated", "Succeeded"), [], False),
            (self._pod("dedicated", "Failed", deletion_timestamp="2026-01-01T00:00:00Z"), [], True),
            (None, [self._pod("bot-runner-a", "Running")], True),
        ]
        for dedicated_pod, labelled_pods, expected in cases:
            with self.subTest(dedicated_pod=dedicated_pod, labelled_pods=labelled_pods):
                v1 = self._mock_api(MockCoreV1Api, dedicated_pod, labelled_pods)
                self.assertEqual(launcher.is_running(self.bot), expected)
                v1.delete_namespaced_pod.assert_not_called()

    def test_is_running_without_permission_to_list_pods_checks_dedicated_pod(self, MockCoreV1Api, _):
        v1 = self._mock_api(MockCoreV1Api, dedicated_pod=self._pod(self.bot.k8s_pod_name()))
        v1.list_namespaced_pod.side_effect = client.ApiException(status=403)

        self.assertTrue(KubernetesBotLauncher().is_running(self.bot))

    @patch("bots.bot_launchers.kubernetes_bot_launcher.BotRunnerPodAssigner")
    @patch("bots.bot_launchers.kubernetes_bot_launcher.BotPodCreator")
    def test_launch_without_runner_pool_creates_dedicated_pod(self, MockBotPodCreator, MockBotRunnerPodAssigner, MockCoreV1Api, _):
        MockBotPodCreator.return_value.create_bot_pod.return_value = {"created": True}

        with patch.dict(os.environ, {"USE_BOT_RUNNER_POOL": "true"}):
            self.assertTrue(self.bot.should_launch_bot_pod_with_runner_pool())
            result = KubernetesBotLauncher().launch(self.bot, allow_bot_runner_pool=False)

        self.assertEqual(result.outcome, LaunchResult.LAUNCHED)
        MockBotRunnerPodAssigner.assert_not_called()
        self.assertEqual(MockBotPodCreator.return_value.create_bot_pod.call_args.kwargs["bot_pod_name"], self.bot.k8s_pod_name())

    @override_settings(LAUNCH_BOT_METHOD="kubernetes", STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA=True)
    @patch("bots.bot_launchers.kubernetes_bot_launcher.BotPodCreator")
    def test_launch_bot_records_failed_launch(self, MockBotPodCreator, MockCoreV1Api, _):
        create_pod_result = {"created": False, "error": "quota exceeded"}
        MockBotPodCreator.return_value.create_bot_pod.return_value = create_pod_result
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)

        result = launch_bot(self.bot)

        self.assertTrue(result.is_failed)
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.FATAL_ERROR)
        event = self.bot.bot_events.get(event_type=BotEventTypes.FATAL_ERROR)
        self.assertEqual(event.event_sub_type, BotEventSubTypes.FATAL_ERROR_BOT_NOT_LAUNCHED)
        self.assertEqual(json.loads(event.metadata["create_pod_result"]), create_pod_result)


@patch("bots.bot_launchers.docker_compose_multi_host_bot_launcher.docker.from_env")
class DockerComposeMultiHostBotLauncherTest(BotLauncherTestCase):
    def test_terminate_removes_container(self, mock_from_env):
        container = mock_from_env.return_value.containers.get.return_value

        DockerComposeMultiHostBotLauncher().terminate(self.bot)

        mock_from_env.return_value.containers.get.assert_called_once_with(self.bot.ephemeral_container_name())
        container.stop.assert_not_called()
        container.remove.assert_called_once_with(force=True)

    def test_graceful_terminate_stops_container_first(self, mock_from_env):
        container = mock_from_env.return_value.containers.get.return_value

        DockerComposeMultiHostBotLauncher().terminate(self.bot, graceful=True)

        container.stop.assert_called_once_with(timeout=60)

    def test_terminate_when_container_is_gone_is_fine(self, mock_from_env):
        mock_from_env.return_value.containers.get.side_effect = docker.errors.NotFound("gone")

        DockerComposeMultiHostBotLauncher().terminate(self.bot)

    def test_terminate_raises_if_container_cannot_be_removed(self, mock_from_env):
        mock_from_env.return_value.containers.get.return_value.remove.side_effect = docker.errors.APIError("boom")

        with self.assertRaises(BotTerminationError):
            DockerComposeMultiHostBotLauncher().terminate(self.bot)

    def test_is_running(self, mock_from_env):
        launcher = DockerComposeMultiHostBotLauncher()
        mock_from_env.return_value.containers.get.return_value = SimpleNamespace(status="running")
        self.assertTrue(launcher.is_running(self.bot))
        mock_from_env.return_value.containers.get.return_value = SimpleNamespace(status="exited")
        self.assertFalse(launcher.is_running(self.bot))
        mock_from_env.return_value.containers.get.side_effect = docker.errors.NotFound("gone")
        self.assertFalse(launcher.is_running(self.bot))

    @override_settings(LAUNCH_BOT_METHOD="docker-compose-multi-host")
    @patch("bots.tasks.run_bot_in_ephemeral_container_task.run_bot_in_ephemeral_container.apply_async")
    def test_launch_queues_task_for_bot_launcher_vm(self, mock_apply_async, mock_from_env):
        result = launch_bot(self.bot)

        self.assertEqual(result.outcome, LaunchResult.LAUNCHED)
        mock_apply_async.assert_called_once_with(args=[self.bot.id], queue="bot_launcher_vm")


@patch("bots.tasks.restart_bot_pod_task.time.sleep")
class RestartBotPodTest(BotLauncherTestCase):
    def setUp(self):
        super().setUp()
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)
        self.bot.first_heartbeat_timestamp = self.bot.last_heartbeat_timestamp = 1
        self.bot.save()
        self.launcher = MagicMock(method="kubernetes")
        for patcher in (
            patch("bots.tasks.restart_bot_pod_task.enabled_launchers", return_value=[self.launcher]),
            patch("bots.tasks.restart_bot_pod_task.primary_launcher", return_value=self.launcher),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_terminates_waits_and_relaunches_without_runner_pool(self, mock_sleep):
        self.launcher.is_running.side_effect = [True, True, False]

        restart_bot_pod(self.bot.id)

        self.launcher.terminate.assert_called_once_with(self.bot, graceful=True)
        self.assertEqual(mock_sleep.call_count, 2)
        self.launcher.launch.assert_called_once_with(self.bot, allow_bot_runner_pool=False)
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.first_heartbeat_timestamp)
        self.assertIsNone(self.bot.last_heartbeat_timestamp)
        self.assertEqual(len(self.bot.last_bot_event().metadata["pod_recreations"]), 1)

    def test_gives_up_if_bot_keeps_running(self, mock_sleep):
        self.launcher.is_running.return_value = True

        with self.assertRaises(Exception):
            restart_bot_pod(self.bot.id)

        self.assertEqual(self.launcher.is_running.call_count, WAIT_FOR_TERMINATION_ATTEMPTS)
        self.launcher.launch.assert_not_called()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.first_heartbeat_timestamp, 1)


class CorrectFailedBotLaunchesTest(BotLauncherTestCase):
    @override_settings(LAUNCH_BOT_METHOD="celery")
    @patch("bots.management.commands.run_correct_failed_bot_launches.Command._correct_failed_bot_launches")
    def test_does_nothing_when_primary_launcher_cannot_relaunch(self, mock_correct_failed_bot_launches):
        CorrectFailedBotLaunchesCommand().handle(interval=60)

        mock_correct_failed_bot_launches.assert_not_called()

    @override_settings(LAUNCH_BOT_METHOD="kubernetes")
    @patch("bots.management.commands.run_correct_failed_bot_launches.launch_bot")
    def test_relaunches_only_after_cleaning_up_what_is_left(self, mock_launch_bot):
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)
        Bot.objects.filter(id=self.bot.id).update(created_at=timezone.now() - timezone.timedelta(minutes=2))
        launcher = MagicMock(method="kubernetes")
        launcher.is_running.return_value = False

        with patch("bots.management.commands.run_correct_failed_bot_launches.enabled_launchers", return_value=[launcher]):
            # A transient failure leaves the bot for the next cycle, since launching now would conflict with what is left
            launcher.clean_up_finished.side_effect = BotTerminationError("boom")
            CorrectFailedBotLaunchesCommand()._correct_failed_bot_launches()
            mock_launch_bot.assert_not_called()

            launcher.clean_up_finished.side_effect = None
            CorrectFailedBotLaunchesCommand()._correct_failed_bot_launches()
            mock_launch_bot.assert_called_once()

        # Recovery never stops anything that is running
        launcher.terminate.assert_not_called()


class AlternateLaunchBotMethodTest(BotLauncherTestCase):
    """While migrating, a bot may be running under either method, so both are asked about it."""

    def setUp(self):
        super().setUp()
        self.primary = MagicMock(method="ecs", supports_relaunch=True)
        self.alternate = MagicMock(method="kubernetes", supports_relaunch=True)
        self.primary.is_running.return_value = False
        self.alternate.is_running.return_value = False
        self.primary.diagnostics.return_value = {"tasks": []}
        self.alternate.diagnostics.return_value = {"pod_found": True}

    def _patch_launchers(self, module, *, primary=True):
        patchers = [patch(f"{module}.enabled_launchers", return_value=[self.primary, self.alternate])]
        if primary:
            patchers.append(patch(f"{module}.primary_launcher", return_value=self.primary))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_cleanup_terminates_under_both_methods_and_records_both_diagnostics(self):
        from bots.management.commands.clean_up_bots_with_heartbeat_timeout_or_that_never_launched import Command

        self._patch_launchers("bots.management.commands.clean_up_bots_with_heartbeat_timeout_or_that_never_launched", primary=False)
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)

        with override_settings(STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA=True):
            Command().terminate_bot(self.bot, BotEventSubTypes.FATAL_ERROR_HEARTBEAT_TIMEOUT)

        self.primary.terminate.assert_called_once_with(self.bot)
        self.alternate.terminate.assert_called_once_with(self.bot)
        event = self.bot.bot_events.get(event_type=BotEventTypes.FATAL_ERROR)
        self.assertEqual(json.loads(event.metadata["infrastructure_information"]), {"ecs": {"tasks": []}, "kubernetes": {"pod_found": True}})

    @patch("bots.tasks.restart_bot_pod_task.time.sleep")
    def test_restart_waits_for_both_methods_and_launches_with_primary(self, mock_sleep):
        self._patch_launchers("bots.tasks.restart_bot_pod_task")
        BotEventManager.create_event(self.bot, BotEventTypes.JOIN_REQUESTED)
        self.alternate.is_running.side_effect = [True, False]

        restart_bot_pod(self.bot.id)

        self.primary.terminate.assert_called_once_with(self.bot, graceful=True)
        self.alternate.terminate.assert_called_once_with(self.bot, graceful=True)
        self.assertEqual(mock_sleep.call_count, 1)
        self.primary.launch.assert_called_once_with(self.bot, allow_bot_runner_pool=False)
        self.alternate.launch.assert_not_called()

    def test_correct_failed_bot_launches_skips_bot_running_under_alternate(self):
        self._patch_launchers("bots.management.commands.run_correct_failed_bot_launches")
        self.alternate.is_running.return_value = True

        self.assertTrue(CorrectFailedBotLaunchesCommand().bot_is_running(self.bot))

    def test_correct_failed_bot_launches_clears_both_methods_before_relaunching(self):
        self._patch_launchers("bots.management.commands.run_correct_failed_bot_launches")

        with patch("bots.management.commands.run_correct_failed_bot_launches.launch_bot") as mock_launch_bot:
            CorrectFailedBotLaunchesCommand().relaunch_bot(self.bot)

        self.primary.clean_up_finished.assert_called_once_with(self.bot)
        self.alternate.clean_up_finished.assert_called_once_with(self.bot)
        mock_launch_bot.assert_called_once_with(self.bot)
