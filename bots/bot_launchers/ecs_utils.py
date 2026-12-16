"""
ECS helpers shared by the ECS launcher and its bot runner pool, so that runner tasks are configured and found
like dedicated bot tasks.
"""

import os

import boto3
from django.core.exceptions import ImproperlyConfigured

from .bot_launch_rules import parse_name
from .bot_runner_pool_launch_counts import DEFAULT_BOT_RUNNER_POOL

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
    "webpage_streamer", is ECS_TASK_DEFINITION_<NAME>, e.g. ECS_TASK_DEFINITION_WEBPAGE_STREAMER."""
    return "ECS_TASK_DEFINITION" if name == DEFAULT_ECS_TASK_DEFINITION else f"ECS_TASK_DEFINITION_{name.upper()}"


def ecs_task_definition(name: str) -> str:
    """The task definition (family, family:revision or ARN) with this name. Raises ImproperlyConfigured if it isn't set."""
    env_var = ecs_task_definition_env_var(name)
    task_definition = os.getenv(env_var)
    if not task_definition:
        raise ImproperlyConfigured(f"{env_var} must be set to launch bots via ECS with task definition {name}")
    return task_definition


def declared_bot_runner_pools() -> dict[str, str]:
    """The pools from BOT_RUNNER_POOL_NAMES, each mapped to the name of the task definition its runners start from.
    Raises ImproperlyConfigured if any of them is invalid. Bot launch rules send bots to them by name:

        BOT_RUNNER_POOL_NAMES=meet_streamer,audio
        BOT_RUNNER_POOL_MEET_STREAMER_ECS_TASK_DEFINITION=webpage_streamer
        BOT_RUNNER_POOL_MEET_STREAMER_MIN_SIZE=1
        BOT_RUNNER_POOL_MEET_STREAMER_MAX_SIZE=10
        ...

    A pool's runners start from the task definition with that name, so pick one that has what the bots the rules send
    there need: e.g. the webpage streamer sidecar. Without BOT_LAUNCH_RULES there are no pools.
    """
    pools = {}
    for name in [name.strip() for name in os.getenv("BOT_RUNNER_POOL_NAMES", "").split(",") if name.strip()]:
        pool = parse_name(name, "BOT_RUNNER_POOL_NAMES")
        if pool == DEFAULT_BOT_RUNNER_POOL:
            # The pool manager sizes the default pool with BOT_RUNNER_POOL_MIN_SIZE and BOT_RUNNER_POOL_MAX_SIZE, which are Kubernetes'
            raise ImproperlyConfigured(f"BOT_RUNNER_POOL_NAMES can't declare {DEFAULT_BOT_RUNNER_POOL!r}, which is the Kubernetes bot runner pool")
        if pool in pools:
            raise ImproperlyConfigured(f"BOT_RUNNER_POOL_NAMES lists {pool} more than once")
        env_var = f"BOT_RUNNER_POOL_{pool.upper()}_ECS_TASK_DEFINITION"
        if not os.getenv(env_var):
            raise ImproperlyConfigured(f"{env_var} must be set, because BOT_RUNNER_POOL_NAMES lists {pool}")
        pools[pool] = parse_name(os.getenv(env_var), env_var)
    return pools


def bot_runner_pool_task_definition(pool: str) -> str:
    """The task definition the pool's runner tasks are started from."""
    task_definition_name = declared_bot_runner_pools().get(pool)
    if task_definition_name is None:
        raise ImproperlyConfigured(f"Bot runner pool {pool} is not in BOT_RUNNER_POOL_NAMES")
    return ecs_task_definition(task_definition_name)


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
