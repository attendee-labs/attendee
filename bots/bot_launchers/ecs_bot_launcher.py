import json
import logging
import os

import boto3
from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError
from django.core.exceptions import ImproperlyConfigured

from .bot_launcher import BotLauncher, BotTerminationError, LaunchResult

logger = logging.getLogger(__name__)

# describe_tasks accepts at most this many task ARNs per call
DESCRIBE_TASKS_BATCH_SIZE = 100


class EcsBotLauncher(BotLauncher):
    """Runs the bot as an ECS task on Fargate.

    Each task is started with startedBy set to the bot's object ID, which is how we find it again.
    Bots that need a webpage streamer use a second task definition in which the streamer runs as a
    sidecar container, reachable from the bot container at localhost.

    Configured with these environment variables:
        ECS_CLUSTER: cluster to run bot tasks in
        ECS_TASK_DEFINITION: task definition (family, family:revision or ARN) for bots
        ECS_WEBPAGE_STREAMER_TASK_DEFINITION: task definition for bots with a webpage streamer sidecar.
            Only needed if bots use voice_agent_settings.reserve_resources.
        ECS_BOT_CONTAINER_NAME: name of the bot container in those task definitions (default "bot")
        ECS_SUBNETS: comma-separated subnet IDs for the task's network interface
        ECS_SECURITY_GROUPS: comma-separated security group IDs for the task's network interface
        ECS_ASSIGN_PUBLIC_IP: "true" to give tasks a public IP (default "false")

    In the task definitions, the bot container must be essential, so the task (and its sidecar) stops when the bot exits.
    """

    method = "ecs"
    supports_saving_bot_logs_to_dashboard = True
    supports_conserving_redis_connections = True
    shuts_down_static_file_servers_after_an_hour = False

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        # There is no runner pool on ECS, so allow_bot_runner_pool has no effect
        task_definition = self._task_definition(bot)
        if task_definition is None:
            logger.error(f"Bot {bot.object_id} ({bot.id}) needs a webpage streamer, but ECS_WEBPAGE_STREAMER_TASK_DEFINITION is not set")
            return LaunchResult.failed(run_task_error="ECS_WEBPAGE_STREAMER_TASK_DEFINITION is not set")

        # Resolve configuration first, so a configuration error isn't mistaken for a launch with an unknown outcome
        cluster = self._cluster()
        client = self._client()
        try:
            response = client.run_task(
                cluster=cluster,
                taskDefinition=task_definition,
                launchType="FARGATE",
                count=1,
                startedBy=self._started_by(bot),
                networkConfiguration={
                    "awsvpcConfiguration": {
                        "subnets": _comma_separated(os.getenv("ECS_SUBNETS")),
                        "securityGroups": _comma_separated(os.getenv("ECS_SECURITY_GROUPS")),
                        "assignPublicIp": "ENABLED" if os.getenv("ECS_ASSIGN_PUBLIC_IP", "false").lower() == "true" else "DISABLED",
                    }
                },
                overrides={
                    "containerOverrides": [
                        {
                            "name": os.getenv("ECS_BOT_CONTAINER_NAME", "bot"),
                            "command": bot.k8s_pod_cmd(),
                            "environment": [
                                # So that the bot knows how it was launched. See bots.bot_launchers.launcher_for_this_bot
                                {"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": self.method},
                            ],
                        }
                    ]
                },
            )
        except (ClientError, ParamValidationError, NoCredentialsError) as e:
            # ECS answered and refused, or the request was never sent, so no task was started
            logger.error(f"Bot {bot.object_id} ({bot.id}) failed to launch via ECS: {e}")
            return LaunchResult.failed(run_task_error=str(e))
        except Exception as e:
            # No answer from ECS (e.g. a timeout), so a task may or may not have started
            logger.error(f"Bot {bot.object_id} ({bot.id}) may or may not have launched via ECS: {e}")
            return LaunchResult.outcome_unknown(run_task_error=str(e))

        task_arns = [task["taskArn"] for task in response.get("tasks", [])]
        failures = _json_safe(response.get("failures", []))
        if not task_arns:
            logger.error(f"Bot {bot.object_id} ({bot.id}) failed to launch via ECS: {failures}")
            return LaunchResult.failed(run_task_failures=failures)

        logger.info(f"Bot {bot.object_id} ({bot.id}) launched via ECS: {task_arns}")
        return LaunchResult.launched(task_arns=task_arns)

    def is_running(self, bot) -> bool:
        # A task that is stopping still counts until it has stopped, like a pod that is being deleted
        return any(task.get("lastStatus") != "STOPPED" for task in self._find_tasks(self._client(), bot))

    def terminate(self, bot, *, graceful: bool = False) -> None:
        # ECS has no per-call grace period: StopTask sends SIGTERM, then SIGKILL after the container's
        # stopTimeout from the task definition. So graceful and immediate terminations are the same here.
        client = self._client()
        try:
            tasks = self._find_tasks(client, bot)
        except Exception as e:
            raise BotTerminationError(f"Failed to terminate bot {bot.object_id}: looking up ECS tasks: {e}") from e

        errors = []
        for task in tasks:
            if task.get("lastStatus") == "STOPPED":
                continue
            try:
                client.stop_task(cluster=self._cluster(), task=task["taskArn"], reason=f"Terminated by Attendee for bot {bot.object_id}")
                logger.info(f"Stopped ECS task: {task['taskArn']}")
            except Exception as e:
                errors.append(f"stopping ECS task {task['taskArn']}: {e}")

        if errors:
            raise BotTerminationError(f"Failed to terminate bot {bot.object_id}: {'; '.join(errors)}")

    def diagnostics(self, bot) -> dict | None:
        try:
            tasks = self._find_tasks(self._client(), bot)
        except Exception:
            logger.exception(f"Failed to gather ECS task information for bot {bot.object_id}")
            return None
        return _json_safe({"started_by": self._started_by(bot), "tasks": [_summarize_task(task) for task in tasks]})

    def webpage_streamer_hostname(self, bot) -> str:
        # The streamer is a sidecar container in the same task, which shares its network namespace
        return "localhost"

    # Configuration

    def _client(self):
        return boto3.client("ecs")

    def _cluster(self):
        cluster = os.getenv("ECS_CLUSTER")
        if not cluster:
            raise ImproperlyConfigured("ECS_CLUSTER must be set to launch bots via ECS")
        return cluster

    def _task_definition(self, bot):
        if bot.should_launch_webpage_streamer():
            return os.getenv("ECS_WEBPAGE_STREAMER_TASK_DEFINITION") or None
        task_definition = os.getenv("ECS_TASK_DEFINITION")
        if not task_definition:
            raise ImproperlyConfigured("ECS_TASK_DEFINITION must be set to launch bots via ECS")
        return task_definition

    def _started_by(self, bot):
        # startedBy allows up to 36 letters, numbers, hyphens and underscores. Object IDs fit and are unique.
        return bot.object_id

    # Lookups

    def _find_tasks(self, client, bot) -> list[dict]:
        """Return this bot's tasks, including ones that are stopping or recently stopped.

        Tasks that are being stopped have desired status STOPPED while they shut down, so we list both desired statuses.
        """
        cluster = self._cluster()
        task_arns = []
        paginator = client.get_paginator("list_tasks")
        for desired_status in ("RUNNING", "STOPPED"):
            for page in paginator.paginate(cluster=cluster, startedBy=self._started_by(bot), desiredStatus=desired_status):
                task_arns += [arn for arn in page.get("taskArns", []) if arn not in task_arns]

        tasks = []
        for i in range(0, len(task_arns), DESCRIBE_TASKS_BATCH_SIZE):
            tasks += client.describe_tasks(cluster=cluster, tasks=task_arns[i : i + DESCRIBE_TASKS_BATCH_SIZE]).get("tasks", [])
        return tasks


def _comma_separated(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _summarize_task(task):
    return {
        "task_arn": task.get("taskArn"),
        "last_status": task.get("lastStatus"),
        "desired_status": task.get("desiredStatus"),
        "stop_code": task.get("stopCode"),
        "stopped_reason": task.get("stoppedReason"),
        "created_at": task.get("createdAt"),
        "stopped_at": task.get("stoppedAt"),
        "containers": [
            {
                "name": container.get("name"),
                "last_status": container.get("lastStatus"),
                "exit_code": container.get("exitCode"),
                "reason": container.get("reason"),
            }
            for container in task.get("containers", [])
        ],
    }


def _json_safe(value):
    # describe_tasks and run_task return datetimes, and diagnostics and launch details end up in event metadata
    return json.loads(json.dumps(value, default=str))
