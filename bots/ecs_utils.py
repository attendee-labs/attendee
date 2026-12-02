import logging
import os

import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)


def _ecs_client():
    return boto3.client("ecs", region_name=os.getenv("ECS_REGION") or None)


def _cluster():
    return os.environ["ECS_CLUSTER"]


def _csv(name):
    return [value.strip() for value in os.getenv(name, "").split(",") if value.strip()]


def ecs_bot_task_started_by(bot):
    # ECS limits startedBy to 36 characters.
    return f"attendee-bot-{bot.id}"[:36]


def run_bot_task(bot):
    """Run the bot in its own ECS task, from the task definition in ECS_BOT_TASK_DEFINITION.

    The task definition supplies the image, environment and secrets, like the bot pod spec does on
    Kubernetes. Only the command, IS_A_BOT_POD and optional CPU and memory are overridden here.
    """
    container_override = {
        "name": os.getenv("ECS_BOT_CONTAINER_NAME", "bot"),
        "command": bot.k8s_pod_cmd(),
        "environment": [{"name": "IS_A_BOT_POD", "value": "true"}],
    }
    overrides = {"containerOverrides": [container_override]}
    if os.getenv("ECS_BOT_TASK_CPU"):
        overrides["cpu"] = os.getenv("ECS_BOT_TASK_CPU")
    if os.getenv("ECS_BOT_TASK_MEMORY"):
        overrides["memory"] = os.getenv("ECS_BOT_TASK_MEMORY")

    params = {
        "cluster": _cluster(),
        "taskDefinition": os.environ["ECS_BOT_TASK_DEFINITION"],
        "count": 1,
        "startedBy": ecs_bot_task_started_by(bot),
        "overrides": overrides,
        "tags": [{"key": "attendee_bot_object_id", "value": bot.object_id}],
        "propagateTags": "TASK_DEFINITION",
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "subnets": _csv("ECS_BOT_SUBNETS"),
                "securityGroups": _csv("ECS_BOT_SECURITY_GROUPS"),
                "assignPublicIp": "ENABLED" if os.getenv("ECS_BOT_ASSIGN_PUBLIC_IP", "false") == "true" else "DISABLED",
            }
        },
    }
    capacity_provider = os.getenv("ECS_BOT_CAPACITY_PROVIDER")
    if capacity_provider:
        params["capacityProviderStrategy"] = [{"capacityProvider": capacity_provider, "weight": 1}]
    else:
        params["launchType"] = os.getenv("ECS_BOT_LAUNCH_TYPE", "FARGATE")

    try:
        response = _ecs_client().run_task(**params)
    except (BotoCoreError, ClientError) as e:
        return {"created": False, "error": str(e)}

    tasks = response.get("tasks", [])
    if not tasks:
        return {"created": False, "failures": response.get("failures", [])}
    return {"created": True, "task_arn": tasks[0]["taskArn"]}


def stop_bot_task(bot, reason):
    """Stop every running ECS task started for the bot. Returns the stopped task ARNs."""
    client = _ecs_client()
    task_arns = client.list_tasks(cluster=_cluster(), startedBy=ecs_bot_task_started_by(bot)).get("taskArns", [])
    for task_arn in task_arns:
        client.stop_task(cluster=_cluster(), task=task_arn, reason=reason[:1024])
    return task_arns


def retrieve_bot_task_information(bot):
    client = _ecs_client()
    task_arns = client.list_tasks(cluster=_cluster(), startedBy=ecs_bot_task_started_by(bot), desiredStatus="STOPPED").get("taskArns", [])
    task_arns += client.list_tasks(cluster=_cluster(), startedBy=ecs_bot_task_started_by(bot)).get("taskArns", [])
    if not task_arns:
        return None
    tasks = client.describe_tasks(cluster=_cluster(), tasks=task_arns).get("tasks", [])
    return [
        {
            "task_arn": task.get("taskArn"),
            "last_status": task.get("lastStatus"),
            "stop_code": task.get("stopCode"),
            "stopped_reason": task.get("stoppedReason"),
            "containers": [{"name": c.get("name"), "exit_code": c.get("exitCode"), "reason": c.get("reason")} for c in task.get("containers", [])],
        }
        for task in tasks
    ]
