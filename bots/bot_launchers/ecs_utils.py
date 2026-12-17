"""
ECS helpers shared by the ECS launcher and its bot runner pool, so that runner tasks are configured and found
like dedicated bot tasks.
"""

import os

import boto3
from django.core.exceptions import ImproperlyConfigured

from .bot_launch_rules import configured_bot_runner_pools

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


# The task definition name for ECS_TASK_DEFINITION
DEFAULT_ECS_TASK_DEFINITION = "default"


def ecs_task_definition_env_var(name: str) -> str:
    """Task definitions are referred to by name: "default" is ECS_TASK_DEFINITION, and any other name, e.g.
    "voice_agent", is ECS_TASK_DEFINITION_<NAME>, e.g. ECS_TASK_DEFINITION_VOICE_AGENT."""
    return "ECS_TASK_DEFINITION" if name == DEFAULT_ECS_TASK_DEFINITION else f"ECS_TASK_DEFINITION_{name.upper()}"


def ecs_task_definition(name: str) -> str:
    """The task definition (family, family:revision or ARN) with this name. Raises ImproperlyConfigured if it isn't set."""
    env_var = ecs_task_definition_env_var(name)
    task_definition = os.getenv(env_var)
    if not task_definition:
        raise ImproperlyConfigured(f"{env_var} must be set to launch bots via ECS with task definition {name}")
    return task_definition


def bot_runner_pool_task_definition(pool: str) -> str:
    """The task definition the pool's runner tasks are started from."""
    bot_runner_pool = configured_bot_runner_pools().get(pool)
    if bot_runner_pool is None:
        raise ImproperlyConfigured(f"Bot runner pool {pool} is not in BOT_RUNNER_POOLS")
    return ecs_task_definition(bot_runner_pool.ecs_task_definition)


ECS_LAUNCH_TYPES = ("FARGATE", "EC2")


def ecs_task_placement() -> dict:
    """Where bot tasks run: on the capacity provider ECS_CAPACITY_PROVIDER if it is set, otherwise with the launch
    type ECS_LAUNCH_TYPE (default FARGATE). RunTask takes one or the other. Raises ImproperlyConfigured if invalid."""
    capacity_provider = os.getenv("ECS_CAPACITY_PROVIDER")
    launch_type = os.getenv("ECS_LAUNCH_TYPE")
    if capacity_provider and launch_type:
        raise ImproperlyConfigured("Set either ECS_CAPACITY_PROVIDER or ECS_LAUNCH_TYPE, not both")
    if capacity_provider:
        return {"capacityProviderStrategy": [{"capacityProvider": capacity_provider, "weight": 1}]}
    launch_type = (launch_type or "FARGATE").upper()
    if launch_type not in ECS_LAUNCH_TYPES:
        raise ImproperlyConfigured(f"ECS_LAUNCH_TYPE must be one of {', '.join(ECS_LAUNCH_TYPES)}, not {launch_type}")
    return {"launchType": launch_type}


def run_ecs_tasks(client, cluster, *, task_definition, command, started_by, tags, count=1):
    """Call RunTask with our network configuration and task placement, running command in the bot container. Starts
    both dedicated bot tasks and bot runner tasks. Returns the run_task response.

    Tasks get the given tags, plus the task definition's own tags (e.g. for cost allocation). Tagging a task when it
    starts needs ecs:TagResource as well as ecs:RunTask."""
    return client.run_task(
        **ecs_task_placement(),
        cluster=cluster,
        taskDefinition=task_definition,
        count=count,
        startedBy=started_by,
        tags=tags,
        propagateTags="TASK_DEFINITION",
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
