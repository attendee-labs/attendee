import json
import logging
import os

from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError
from django.core.exceptions import ImproperlyConfigured

from .bot_launch_rules import BotLaunchRule, BotMatcher, configured_bot_launch_rules
from .bot_launcher import BotLauncher, BotTerminationError, LaunchResult
from .bot_runner_ecs_task_assigner import BotRunnerEcsTaskAssigner
from .bot_runner_pool_launch_counts import DEFAULT_BOT_RUNNER_POOL
from .ecs_utils import BOT_ID_TAG_KEY, BOT_RUNNER_STARTED_BY, DEFAULT_ECS_TASK_DEFINITION, declared_bot_runner_pools, describe_tasks, ecs_client, ecs_cluster, ecs_task_definition_env_var, list_task_arns, run_bot_tasks, task_tag

logger = logging.getLogger(__name__)


def _default_ecs_bot_launch_rules() -> list[BotLaunchRule]:
    # The default pool's runners start from ECS_TASK_DEFINITION, which has no webpage streamer sidecar
    pool_rules = [BotLaunchRule(BotMatcher({"has_webpage_streamer": (False,), "is_scheduled": (False,)}), bot_runner_pool=DEFAULT_BOT_RUNNER_POOL)] if os.getenv("USE_BOT_RUNNER_POOL", "false") == "true" else []
    return pool_rules + [
        BotLaunchRule(BotMatcher({"has_webpage_streamer": (True,)}), ecs_task_definition="webpage_streamer"),
        BotLaunchRule(BotMatcher({}), ecs_task_definition=DEFAULT_ECS_TASK_DEFINITION),
    ]


def ecs_bot_launch_rules() -> list[BotLaunchRule]:
    """The bot launch rules for ECS: BOT_LAUNCH_RULES, or without it, rules that launch bots as before rules existed.
    Raises ImproperlyConfigured if they, or the pools they use, are invalid."""
    rules = configured_bot_launch_rules()
    if rules is None:
        if os.getenv("BOT_RUNNER_POOL_NAMES", "").strip():
            raise ImproperlyConfigured("BOT_RUNNER_POOL_NAMES needs BOT_LAUNCH_RULES, which send bots to the pools")
        return _default_ecs_bot_launch_rules()

    declared_pools = declared_bot_runner_pools()
    used_pools = {rule.bot_runner_pool for rule in rules if rule.bot_runner_pool is not None}
    for pool in used_pools - set(declared_pools):
        raise ImproperlyConfigured(f"BOT_LAUNCH_RULES uses bot runner pool {pool}, which isn't in BOT_RUNNER_POOL_NAMES")
    for pool in set(declared_pools) - used_pools:
        # It would be kept full of runners that no bot is ever sent to
        raise ImproperlyConfigured(f"BOT_RUNNER_POOL_NAMES lists {pool}, which no rule in BOT_LAUNCH_RULES uses")
    return rules


def bot_runner_ecs_task_pools() -> list[str]:
    """The pools for the pool manager to keep: the declared ones, or without BOT_LAUNCH_RULES, the default pool."""
    ecs_bot_launch_rules()
    if configured_bot_launch_rules() is None:
        return [DEFAULT_BOT_RUNNER_POOL]
    return list(declared_bot_runner_pools())


class EcsBotLauncher(BotLauncher):
    """Runs the bot as an ECS task on Fargate.

    Each task is started with startedBy set to the bot's object ID, which is how we find it again. Bots can instead be
    assigned to an idle bot runner task from a pool: see bot_runner_ecs_task_assigner. Those are found by the bot ID tag
    they get when assigned. Bots that need a webpage streamer use a task definition in which the streamer runs as a
    sidecar container, reachable from the bot container at localhost.

    Which pool or task definition a bot gets is decided by bot launch rules: see bots.bot_launchers.bot_launch_rules.
    Without BOT_LAUNCH_RULES, bots with a webpage streamer get a task from ECS_TASK_DEFINITION_WEBPAGE_STREAMER, and the
    rest get a runner from the default pool if USE_BOT_RUNNER_POOL is "true" and they aren't scheduled, or else a task
    from ECS_TASK_DEFINITION.

    Configured with these environment variables:
        ECS_CLUSTER: cluster to run bot tasks in
        ECS_TASK_DEFINITION: task definition (family, family:revision or ARN) for bots, named "default" in rules
        ECS_TASK_DEFINITION_WEBPAGE_STREAMER: task definition for bots with a webpage streamer sidecar.
            Only needed if bots use voice_agent_settings.reserve_resources.
        ECS_TASK_DEFINITION_<NAME>: any other task definition, which rules and pools refer to as NAME
        ECS_BOT_CONTAINER_NAME: name of the bot container in those task definitions (default "bot")
        ECS_SUBNETS: comma-separated subnet IDs for the task's network interface
        ECS_SECURITY_GROUPS: comma-separated security group IDs for the task's network interface
        ECS_ASSIGN_PUBLIC_IP: "true" to give tasks a public IP (default "false")

    In the task definitions, the bot container must be essential, so the task (and its sidecar) stops when the bot exits.

    The bot runner pool also needs ecs:DescribeTaskDefinition and ecs:TagResource, and the create_bot_runner_ecs_tasks
    command running to keep the pools filled.
    """

    method = "ecs"
    supports_saving_bot_logs_to_dashboard = True
    supports_conserving_redis_connections = True
    shuts_down_static_file_servers_after_an_hour = False

    def validate_configuration(self) -> None:
        ecs_cluster()
        ecs_bot_launch_rules()

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        try:
            return self._launch(bot, allow_bot_runner_pool=allow_bot_runner_pool)
        except ImproperlyConfigured as e:
            # Configuration is resolved before anything is started or claimed, so the bot isn't running anywhere.
            # Failing the launch, rather than raising, records the failure on the bot, which already exists.
            logger.error(f"Bot {bot.object_id} ({bot.id}) failed to launch via ECS because of its configuration: {e}")
            return LaunchResult.failed(configuration_error=str(e))

    def _launch(self, bot, *, allow_bot_runner_pool: bool) -> LaunchResult:
        for rule in ecs_bot_launch_rules():
            if not rule.matches(bot):
                continue
            if rule.bot_runner_pool is None:
                return self._launch_dedicated_task(bot, rule.ecs_task_definition)
            # Bots being restarted never use pools
            if not allow_bot_runner_pool:
                continue
            result = self._launch_with_runner_pool(bot, rule.bot_runner_pool)
            if result is not None:
                return result

        logger.error(f"Bot {bot.object_id} ({bot.id}) was not launched by any bot launch rule")
        return LaunchResult.failed(error="No bot launch rule launched the bot")

    def _launch_with_runner_pool(self, bot, pool: str) -> LaunchResult | None:
        """Assign the bot to an idle bot runner task from the pool. Returns None if none is available, so that the next rule applies."""
        assign_result = BotRunnerEcsTaskAssigner(self._client()).assign_bot(bot.object_id, pool)

        if assign_result.get("assigned"):
            logger.info(f"Bot {bot.object_id} ({bot.id}) assigned to bot runner task {assign_result['task_arn']} from pool {pool}")
            return LaunchResult.launched(assign_result=assign_result)

        if assign_result.get("outcome_unknown"):
            logger.error(f"Bot {bot.object_id} ({bot.id}) may or may not have been assigned to a bot runner task: {assign_result.get('error')}. Not trying the next rule.")
            return LaunchResult.outcome_unknown(assign_result=assign_result)

        logger.warning(f"Bot {bot.object_id} ({bot.id}) could not be assigned to a bot runner task from pool {pool}: {assign_result.get('error')}. Trying the next rule.")
        return None

    def _launch_dedicated_task(self, bot, task_definition_name: str) -> LaunchResult:
        env_var = ecs_task_definition_env_var(task_definition_name)
        task_definition = os.getenv(env_var)
        if not task_definition:
            # Only fails the bots that reach this rule, e.g. bots with a webpage streamer when there is no task definition for them
            logger.error(f"Bot {bot.object_id} ({bot.id}) needs task definition {task_definition_name}, but {env_var} is not set")
            return LaunchResult.failed(run_task_error=f"{env_var} is not set")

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
            raise BotTerminationError(f"Failed to terminate bot {bot.object_id}: looking up ECS tasks: {e}") from e

        errors = []
        for task in tasks:
            if task.get("lastStatus") == "STOPPED":
                continue
            try:
                client.stop_task(cluster=ecs_cluster(), task=task["taskArn"], reason=f"Terminated by Attendee for bot {bot.object_id}")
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
        return ecs_client()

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
