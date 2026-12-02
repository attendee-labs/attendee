import json
import logging
import os

import docker
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import models
from django.utils import timezone
from kubernetes import client, config

from bots.k8s_utils import find_bot_pod_name, retrieve_bot_pod_information
from bots.models import Bot, BotEventManager, BotEventSubTypes, BotEventTypes

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Terminates bots that have not sent a heartbeat in the last ten minutes or that never launched"

    def __init__(self):
        super().__init__()
        self.namespace = settings.BOT_POD_NAMESPACE

    def create_k8s_client(self):
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        return client.CoreV1Api()

    def retrieve_bot_infrastructure_information(self, bot) -> dict | None:
        if settings.LAUNCH_BOT_METHOD == "kubernetes":
            try:
                v1 = self.create_k8s_client()
                return retrieve_bot_pod_information(v1, self.namespace, find_bot_pod_name(v1, self.namespace, bot))
            except Exception:
                logger.exception(f"Failed to gather bot pod information for bot {bot.object_id}")
        elif os.getenv("LAUNCH_BOT_METHOD") == "ecs":
            from bots.ecs_utils import retrieve_bot_task_information

            try:
                return {"ecs_tasks": retrieve_bot_task_information(bot)}
            except Exception:
                logger.exception(f"Failed to gather ECS task information for bot {bot.object_id}")
        return None

    def terminate_bot(self, bot, event_sub_type):
        try:
            # Retrieve the bot infrastructure information this may help understand why it needed to be terminated
            infrastructure_information = self.retrieve_bot_infrastructure_information(bot)
            event_metadata = None
            if settings.STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA:
                event_metadata = {"infrastructure_information": json.dumps(infrastructure_information)}
            else:
                logger.warning(
                    "Infrastructure information for bot %s (not stored in event metadata because STORE_INFRASTRUCTURE_INFORMATION_IN_BOT_EVENT_METADATA is false): %s",
                    bot.object_id,
                    json.dumps(infrastructure_information),
                )

            BotEventManager.create_event(
                bot=bot,
                event_type=BotEventTypes.FATAL_ERROR,
                event_sub_type=event_sub_type,
                event_metadata=event_metadata,
            )
        except Exception as e:
            logger.error(f"Failed to create fatal error {event_sub_type} event for bot {bot.id}: {str(e)}")

        # There isn't really a safe way to terminate the bot if it's running as a celery task
        if settings.LAUNCH_BOT_METHOD == "kubernetes":
            self._terminate_kubernetes_pod(bot)
        elif settings.LAUNCH_BOT_METHOD == "docker-compose-multi-host":
            self._terminate_ephemeral_docker_container(bot)
        elif os.getenv("LAUNCH_BOT_METHOD") == "ecs":
            self._terminate_ecs_task(bot, event_sub_type)

    def _terminate_ecs_task(self, bot, event_sub_type):
        from bots.ecs_utils import stop_bot_task

        try:
            stopped = stop_bot_task(bot, reason=f"Attendee terminated bot {bot.object_id}: {event_sub_type}")
            if stopped:
                logger.info(f"Stopped ECS tasks for bot {bot.object_id}: {stopped}")
        except Exception as e:
            logger.warning(f"Error stopping ECS task for bot {bot.object_id}: {e}")

    def _terminate_kubernetes_pod(self, bot):
        v1 = self.create_k8s_client()

        # Try to delete the pod if it exists
        try:
            pod_name = find_bot_pod_name(v1, self.namespace, bot)
            v1.delete_namespaced_pod(
                name=pod_name,
                namespace=self.namespace,
                grace_period_seconds=0,
            )
            logger.info(f"Deleted pod: {pod_name}")
        except client.ApiException as pod_error:
            # 404 means pod doesn't exist, which is fine
            if pod_error.status != 404:
                logger.warning(f"Error deleting pod for bot {bot.object_id}: {str(pod_error)}")

    def _terminate_ephemeral_docker_container(self, bot):
        """Remove the ephemeral Docker container for this bot (container name: bot-{id})."""
        try:
            client = docker.from_env()
        except Exception as e:
            logger.warning(f"Cannot connect to Docker to terminate bot {bot.id}: {e}")
            return

        container_name = bot.ephemeral_container_name()
        try:
            container = client.containers.get(container_name)
            container.remove(force=True)
            logger.info(f"Removed ephemeral container: {container_name}")
        except docker.errors.NotFound:
            # Container already gone, which is fine
            pass
        except Exception as e:
            logger.warning(f"Error removing container {container_name}: {e}")

    def handle(self, *args, **options):
        self.terminate_bots_with_heartbeat_timeout()
        self.terminate_bots_with_global_runtime_timeout()
        self.terminate_bots_that_never_launched()

    def terminate_bots_with_global_runtime_timeout(self):
        logger.info("Terminating bots with global runtime timeout...")
        global_runtime_timeout_seconds = int(os.getenv("GLOBAL_BOT_RUNTIME_TIMEOUT_SECONDS", "108000"))

        try:
            runtime_q_filter = models.Q(first_heartbeat_timestamp__isnull=False) & models.Q(last_heartbeat_timestamp__isnull=False)
            problem_bots = Bot.objects.filter(~BotEventManager.get_post_meeting_states_q_filter() & runtime_q_filter).annotate(runtime_seconds=models.F("last_heartbeat_timestamp") - models.F("first_heartbeat_timestamp")).filter(runtime_seconds__gt=global_runtime_timeout_seconds)

            logger.info(f"Found {problem_bots.count()} bots with global runtime timeout")

            for bot in problem_bots:
                try:
                    logger.info(f"Terminating bot {bot.object_id} due to global runtime timeout (runtime: {bot.runtime_seconds}s, limit: {global_runtime_timeout_seconds}s)")
                    self.terminate_bot(bot, BotEventSubTypes.FATAL_ERROR_GLOBAL_RUNTIME_TIMEOUT)
                except Exception as e:
                    logger.error(f"Failed to terminate bot {bot.object_id}: {str(e)}")

            logger.info("Finished terminating bots with global runtime timeout")

        except client.ApiException as e:
            logger.error(f"Failed to terminate bots with global runtime timeout: {str(e)}")

    def terminate_bots_with_heartbeat_timeout(self):
        logger.info("Terminating bots with heartbeat timeout...")

        try:
            ten_minutes_ago_timestamp = int(timezone.now().timestamp() - 600)

            # Find non post-meeting bots where the last heartbeat is over 10 minutes ago
            heartbeat_timeout_q_filter = models.Q(last_heartbeat_timestamp__isnull=False) & models.Q(last_heartbeat_timestamp__lt=ten_minutes_ago_timestamp)
            problem_bots = Bot.objects.filter(~BotEventManager.get_post_meeting_states_q_filter() & heartbeat_timeout_q_filter)

            logger.info(f"Found {problem_bots.count()} bots with heartbeat timeout")

            # Create fatal error events for each bot
            for bot in problem_bots:
                try:
                    logger.info(f"Terminating bot {bot.object_id} due to heartbeat timeout")
                    self.terminate_bot(bot, BotEventSubTypes.FATAL_ERROR_HEARTBEAT_TIMEOUT)

                except Exception as e:
                    logger.error(f"Failed to terminate bot {bot.object_id}: {str(e)}")

            logger.info("Finished terminating bots with heartbeat timeout")

        except client.ApiException as e:
            logger.error(f"Failed to terminate bots with heartbeat timeout: {str(e)}")

    def terminate_bots_that_never_launched(self):
        logger.info("Terminating bots that never launched...")

        try:
            # Calculate timestamps for 7 days ago and 1 hour ago
            seven_days_ago = timezone.now() - timezone.timedelta(days=7)
            one_hour_ago = timezone.now() - timezone.timedelta(hours=1)

            # Find non-post-meeting bots where:
            # - created between 7 days and 1 hour ago AND join_at is null OR join_at is between 7 days and 1 hour ago
            # - first heartbeat is null (never launched)
            never_launched_q_filter = models.Q(created_at__gt=seven_days_ago, created_at__lt=one_hour_ago, first_heartbeat_timestamp__isnull=True, join_at__isnull=True) | models.Q(join_at__gt=seven_days_ago, join_at__lt=one_hour_ago, first_heartbeat_timestamp__isnull=True)
            problem_bots = Bot.objects.filter(~BotEventManager.get_post_meeting_states_q_filter() & never_launched_q_filter)

            logger.info(f"Found {problem_bots.count()} bots that never launched")

            # Create fatal error events for each bot
            for bot in problem_bots:
                try:
                    logger.info(f"Terminating bot {bot.object_id} that never launched")
                    self.terminate_bot(bot, BotEventSubTypes.FATAL_ERROR_BOT_NOT_LAUNCHED)

                except Exception as e:
                    logger.error(f"Failed to terminate bot {bot.object_id}: {str(e)}")

            logger.info("Finished terminating bots that never launched")

        except Exception as e:
            logger.error(f"Failed to terminate bots that never launched: {str(e)}")
