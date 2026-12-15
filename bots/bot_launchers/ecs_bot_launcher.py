import json
import logging
import os

import boto3
from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError
from django.core.exceptions import ImproperlyConfigured

from .bot_launcher import BotLauncher, LaunchResult

logger = logging.getLogger(__name__)

# describe_tasks accepts at most this many task ARNs per call
DESCRIBE_TASKS_BATCH_SIZE = 100

# Bot runner tasks are started with this startedBy. When one is assigned to a bot, it is tagged with the bot's object ID.
BOT_RUNNER_STARTED_BY = "attendee-bot-runner"
BOT_ID_TAG_KEY = "attendee-bot-id"


class EcsBotLauncher(BotLauncher):
    """Runs the bot as an ECS task on Fargate.

    Each task is started with startedBy set to the bot's object ID, which is how we find it again. When
    USE_BOT_RUNNER_POOL is "true", bots can instead be assigned to an idle bot runner task: see
    bot_runner_ecs_task_assigner. Those are found by the bot ID tag they get when assigned.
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

    The bot runner pool also needs ecs:DescribeTaskDefinition and ecs:TagResource, and the create_bot_runner_ecs_tasks
    command running to keep the pool filled.
    """

    method = "ecs"
    supports_saving_bot_logs_to_dashboard = True
    supports_conserving_redis_connections = True
    shuts_down_static_file_servers_after_an_hour = False

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        # Imported here because the assigner imports this module
        from .bot_runner_ecs_task_assigner import should_launch_with_bot_runner_ecs_task

        if allow_bot_runner_pool and should_launch_with_bot_runner_ecs_task(bot):
            return self._launch_with_runner_pool(bot)
        return self._launch_dedicated_task(bot)

    def _launch_with_runner_pool(self, bot) -> LaunchResult:
        """Assign the bot to an idle bot runner task from the pool, falling back to a dedicated task if none is available."""
        from .bot_runner_ecs_task_assigner import BotRunnerEcsTaskAssigner

        assign_result = BotRunnerEcsTaskAssigner(self._client()).assign_bot(bot.object_id)

        if assign_result.get("assigned"):
            logger.info(f"Bot {bot.object_id} ({bot.id}) assigned to bot runner task {assign_result['task_arn']}")
            return LaunchResult.launched(assign_result=assign_result)

        if assign_result.get("outcome_unknown"):
            logger.error(f"Bot {bot.object_id} ({bot.id}) may or may not have been assigned to a bot runner task: {assign_result.get('error')}. Not falling back to a dedicated task.")
            return LaunchResult.outcome_unknown(assign_result=assign_result)

        logger.warning(f"Bot {bot.object_id} ({bot.id}) could not be assigned to a bot runner task: {assign_result.get('error')}. Falling back to a dedicated task.")
        return self._launch_dedicated_task(bot)

    def _launch_dedicated_task(self, bot) -> LaunchResult:
        task_definition = self._task_definition(bot)
        if task_definition is None:
            logger.error(f"Bot {bot.object_id} ({bot.id}) needs a webpage streamer, but ECS_WEBPAGE_STREAMER_TASK_DEFINITION is not set")
            return LaunchResult.failed(run_task_error="ECS_WEBPAGE_STREAMER_TASK_DEFINITION is not set")

        # Resolve configuration first, so a configuration error isn't mistaken for a launch with an unknown outcome
        cluster = ecs_cluster()
        client = self._client()
        try:
            response = run_bot_tasks(client, cluster, task_definition=task_definition, command=bot.k8s_pod_cmd(), started_by=self._started_by(bot))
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
            logger.warning(f"Error looking up ECS tasks for bot {bot.object_id}: {str(e)}")
            return

        for task in tasks:
            if task.get("lastStatus") == "STOPPED":
                continue
            try:
                client.stop_task(cluster=ecs_cluster(), task=task["taskArn"], reason=f"Terminated by Attendee for bot {bot.object_id}")
                logger.info(f"Stopped ECS task: {task['taskArn']}")
            except ClientError as e:
                logger.warning(f"Error stopping ECS task {task['taskArn']} for bot {bot.object_id}: {str(e)}")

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
        return ecs_client()

    def _task_definition(self, bot):
        if bot.should_launch_webpage_streamer():
            return os.getenv("ECS_WEBPAGE_STREAMER_TASK_DEFINITION") or None
        return bot_task_definition()

    def _started_by(self, bot):
        # startedBy allows up to 36 letters, numbers, hyphens and underscores. Object IDs fit and are unique.
        return bot.object_id

    # Lookups

    def _find_tasks(self, client, bot) -> list[dict]:
        """Return this bot's tasks, including ones that are stopping or recently stopped: its dedicated task,
        and any bot runner task that was assigned to it."""
        cluster = ecs_cluster()
        tasks = describe_tasks(client, cluster, list_task_arns(client, cluster, started_by=self._started_by(bot)))
        runner_tasks = describe_tasks(client, cluster, list_task_arns(client, cluster, started_by=BOT_RUNNER_STARTED_BY), include_tags=True)
        return tasks + [task for task in runner_tasks if task_tag(task, BOT_ID_TAG_KEY) == bot.object_id]


# Shared with the bot runner pool, so that runner tasks are configured like dedicated bot tasks


def ecs_client():
    return boto3.client("ecs")


def ecs_cluster():
    cluster = os.getenv("ECS_CLUSTER")
    if not cluster:
        raise ImproperlyConfigured("ECS_CLUSTER must be set to launch bots via ECS")
    return cluster


def bot_task_definition():
    task_definition = os.getenv("ECS_TASK_DEFINITION")
    if not task_definition:
        raise ImproperlyConfigured("ECS_TASK_DEFINITION must be set to launch bots via ECS")
    return task_definition


def run_bot_tasks(client, cluster, *, task_definition, command, started_by, count=1):
    """Start bot containers on Fargate. Returns the run_task response."""
    return client.run_task(
        cluster=cluster,
        taskDefinition=task_definition,
        launchType="FARGATE",
        count=count,
        startedBy=started_by,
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
                    "command": command,
                    "environment": [
                        # So that the bot knows how it was launched. See bots.bot_launchers.launcher_for_this_bot
                        {"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": EcsBotLauncher.method},
                    ],
                }
            ]
        },
    )


def list_task_arns(client, cluster, *, started_by, desired_statuses=("RUNNING", "STOPPED")) -> list[str]:
    """Return the ARNs of tasks with this startedBy. Tasks that are being stopped have desired status STOPPED
    while they shut down, so by default both desired statuses are listed."""
    task_arns = []
    paginator = client.get_paginator("list_tasks")
    for desired_status in desired_statuses:
        for page in paginator.paginate(cluster=cluster, startedBy=started_by, desiredStatus=desired_status):
            task_arns += [arn for arn in page.get("taskArns", []) if arn not in task_arns]
    return task_arns


def describe_tasks(client, cluster, task_arns, *, include_tags=False) -> list[dict]:
    extra = {"include": ["TAGS"]} if include_tags else {}
    tasks = []
    for i in range(0, len(task_arns), DESCRIBE_TASKS_BATCH_SIZE):
        tasks += client.describe_tasks(cluster=cluster, tasks=task_arns[i : i + DESCRIBE_TASKS_BATCH_SIZE], **extra).get("tasks", [])
    return tasks


def task_tag(task, key):
    return next((tag.get("value") for tag in task.get("tags", []) if tag.get("key") == key), None)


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
