"""
ECS helpers shared by the ECS launcher and its bot runner pool, so that runner tasks are configured and found
like dedicated bot tasks.
"""

import os

import boto3
from django.core.exceptions import ImproperlyConfigured

# describe_tasks accepts at most this many task ARNs per call
DESCRIBE_TASKS_BATCH_SIZE = 100

# Bot runner tasks are started with this startedBy. When one is assigned to a bot, it is tagged with the bot's object ID.
BOT_RUNNER_STARTED_BY = "attendee-bot-runner"
BOT_ID_TAG_KEY = "attendee-bot-id"
# Bot runner tasks are started with this tag, whose value is the pool they belong to
BOT_RUNNER_POOL_TAG_KEY = "attendee-bot-runner-pool"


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


def webpage_streamer_task_definition():
    """The task definition for bots with a webpage streamer sidecar, or None if there isn't one."""
    return os.getenv("ECS_WEBPAGE_STREAMER_TASK_DEFINITION") or None


def bot_class_task_definition(bot_class: str):
    """The task definition for bots that the bot selector named bot_class matches. See bots.bot_launchers.bot_selectors."""
    env_var = f"ECS_TASK_DEFINITION_{bot_class.upper()}"
    task_definition = os.getenv(env_var)
    if not task_definition:
        raise ImproperlyConfigured(f"{env_var} must be set to launch bots that bot selector {bot_class} matches via ECS")
    return task_definition


def run_bot_tasks(client, cluster, *, task_definition, command, started_by, count=1, tags=None):
    """Start bot containers on Fargate. Returns the run_task response."""
    extra = {"tags": tags} if tags else {}
    return client.run_task(
        **extra,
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
                        {"name": "LAUNCH_BOT_METHOD_FOR_THIS_BOT", "value": "ecs"},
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
