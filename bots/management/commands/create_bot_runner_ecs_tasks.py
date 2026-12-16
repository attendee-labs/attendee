import logging

from botocore.exceptions import ClientError

from bots.bot_launchers.bot_launch_rules import configured_bot_runner_pools
from bots.bot_launchers.bot_runner_ecs_task_assigner import (
    bot_runner_command,
    get_redis_client,
    idle_runners_key,
    remove_idle_runner,
    resolve_task_definition,
)
from bots.bot_launchers.bot_runner_pool_manager import BotRunnerPoolManager
from bots.bot_launchers.ecs_bot_launcher import bot_runner_ecs_task_pools
from bots.bot_launchers.ecs_utils import BOT_ID_TAG_KEY, BOT_RUNNER_POOL_TAG_KEY, BOT_RUNNER_STARTED_BY, bot_runner_pool_task_definition, describe_tasks, ecs_client, ecs_cluster, list_task_arns, run_bot_tasks, task_tag

logger = logging.getLogger(__name__)

# run_task starts at most this many tasks per call
RUN_TASK_MAX_COUNT = 10


def _task_definition_family_and_revision(task_definition_arn: str) -> tuple[str, str]:
    # arn:aws:ecs:<region>:<account>:task-definition/<family>:<revision>
    family, _, revision = task_definition_arn.rsplit("/", 1)[-1].rpartition(":")
    return family, revision


class Command(BotRunnerPoolManager):
    """The ECS version of create_bot_runner_pods, which keeps the pools declared in BOT_RUNNER_POOLS.
    See bots.bot_launchers.bot_runner_ecs_task_assigner."""

    help = "Maintains pools of idle ECS bot runner tasks"

    def _connect(self):
        self.client = ecs_client()
        self.cluster = ecs_cluster()
        self.redis_client = get_redis_client()
        logger.info("Initialized ECS client for cluster %s", self.cluster)

    def _bot_runner_pools(self) -> list[str]:
        return bot_runner_ecs_task_pools()

    def _pool_size_limits(self, pool: str, opts) -> tuple[int, int]:
        bot_runner_pool = configured_bot_runner_pools()[pool]
        return bot_runner_pool.min_size, bot_runner_pool.max_size

    def _get_unassigned_bot_runner_tasks(self) -> list[dict]:
        """Runner tasks in the cluster that aren't stopping and haven't been assigned a bot, from every pool."""
        task_arns = list_task_arns(self.client, self.cluster, started_by=BOT_RUNNER_STARTED_BY, desired_statuses=("RUNNING",))
        tasks = describe_tasks(self.client, self.cluster, task_arns, include_tags=True)
        return [task for task in tasks if task.get("desiredStatus") == "RUNNING" and task_tag(task, BOT_ID_TAG_KEY) is None]

    def _stop_idle_runner_task(self, task: dict) -> bool:
        """Stop a runner task if it is waiting in its idle set. Removing it from the set first means no launch can
        claim it while it stops. A runner that hasn't joined the set yet is left alone, because it could join and be
        claimed before it stops. So is one in another deployment's idle sets, since it isn't in ours."""
        task_arn = task["taskArn"]
        family, revision = _task_definition_family_and_revision(task["taskDefinitionArn"])
        idle_key = idle_runners_key(task_tag(task, BOT_RUNNER_POOL_TAG_KEY), family, revision)
        if not remove_idle_runner(self.redis_client, idle_key, task_arn):
            logger.info("Skip stopping bot runner task %s: it isn't idle (it is starting up, or was just claimed)", task_arn)
            return False
        try:
            self.client.stop_task(cluster=self.cluster, task=task_arn, reason="Bot runner pool shrinking, replacing an old revision, or removed")
            logger.info("Stopped bot runner task %s", task_arn)
        except ClientError as e:
            # It is out of the idle set, so it exits by itself before long
            logger.error("Failed to stop bot runner task %s: %s", task_arn, e)
        return True

    def _clean_up_removed_bot_runner_pools(self, pools: list[str]):
        """Stop the idle runners of pools that are gone, because they were removed from BOT_RUNNER_POOLS."""
        for task in self._get_unassigned_bot_runner_tasks():
            if task_tag(task, BOT_RUNNER_POOL_TAG_KEY) in pools:
                continue
            if not self._keep_running:
                return
            logger.info("Stopping bot runner task %s from removed pool %s", task["taskArn"], task_tag(task, BOT_RUNNER_POOL_TAG_KEY))
            self._stop_idle_runner_task(task)

    def _maintain_bot_runner_pool(self, pool: str, desired_count: int):
        """
        Ensure there are exactly `desired_count` unassigned bot runner tasks in the pool, on its current task definition.
        Starts tasks if there are too few, and stops idle ones if there are too many. Also stops the pool's idle runner
        tasks on any other task definition: a previous revision, or another family if the pool's task definition changed.
        Launches only claim runners on the current task definition, so the others would never be used.

        Runner tasks that aren't in this deployment's idle sets, e.g. another deployment's sharing the cluster, are never
        stopped: see _stop_idle_runner_task.
        """
        current = resolve_task_definition(self.client, bot_runner_pool_task_definition(pool))
        family, current_revision = current["family"], str(current["revision"])

        unassigned_tasks = [task for task in self._get_unassigned_bot_runner_tasks() if task_tag(task, BOT_RUNNER_POOL_TAG_KEY) == pool]
        current_tasks = []
        for task in unassigned_tasks:
            if task["taskDefinitionArn"] == current["arn"]:
                current_tasks.append(task)
                continue
            if not self._keep_running:
                logger.info("Shutdown requested, stopping stale task cleanup")
                return
            logger.info("Stopping unassigned bot runner task %s on task definition %s (current: %s)", task["taskArn"], task["taskDefinitionArn"], current["arn"])
            self._stop_idle_runner_task(task)

        current_count = len(current_tasks)
        logger.info("Bot runner pool %s status: %s unassigned tasks (current revision %s:%s), desired: %s", pool, current_count, family, current_revision, desired_count)

        if current_count > desired_count:
            surplus = current_count - desired_count
            logger.info("Stopping %s idle bot runner tasks to shrink to desired pool size", surplus)
            for task in current_tasks:
                if surplus == 0:
                    break
                if not self._keep_running:
                    logger.info("Shutdown requested, stopping pool shrink")
                    break
                if self._stop_idle_runner_task(task):
                    surplus -= 1
            return

        if current_count == desired_count:
            logger.debug("Pool size is sufficient, no new tasks needed")
            return

        tasks_to_start = desired_count - current_count
        logger.info("Starting %s new bot runner tasks to reach desired pool size", tasks_to_start)
        while tasks_to_start > 0 and self._keep_running:
            count = min(tasks_to_start, RUN_TASK_MAX_COUNT)
            tasks_to_start -= count
            try:
                response = run_bot_tasks(
                    self.client,
                    self.cluster,
                    task_definition=current["arn"],
                    command=bot_runner_command(pool),
                    started_by=BOT_RUNNER_STARTED_BY,
                    count=count,
                    tags=[{"key": BOT_RUNNER_POOL_TAG_KEY, "value": pool}],
                )
            except Exception:
                logger.exception("Exception starting bot runner tasks")
                return
            for task in response.get("tasks", []):
                logger.info("Started bot runner task %s", task["taskArn"])
            if response.get("failures"):
                logger.error("Failed to start some bot runner tasks: %s", response["failures"])
