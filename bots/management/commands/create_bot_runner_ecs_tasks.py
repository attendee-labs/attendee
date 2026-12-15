import logging

from botocore.exceptions import ClientError

from bots.bot_launchers.bot_runner_ecs_task_assigner import (
    BOT_RUNNER_ECS_TASK_POOLS,
    bot_runner_command,
    bot_runner_pool_task_definition,
    get_redis_client,
    idle_runners_key,
    remove_idle_runner,
    resolve_task_definition,
)
from bots.bot_launchers.bot_runner_pool_manager import BotRunnerPoolManager
from bots.bot_launchers.ecs_utils import BOT_ID_TAG_KEY, BOT_RUNNER_STARTED_BY, describe_tasks, ecs_client, ecs_cluster, list_task_arns, run_bot_tasks, task_tag

logger = logging.getLogger(__name__)

# run_task starts at most this many tasks per call
RUN_TASK_MAX_COUNT = 10


def _task_definition_family_and_revision(task_definition_arn: str) -> tuple[str, str]:
    # arn:aws:ecs:<region>:<account>:task-definition/<family>:<revision>
    family, _, revision = task_definition_arn.rsplit("/", 1)[-1].rpartition(":")
    return family, revision


class Command(BotRunnerPoolManager):
    """The ECS version of create_bot_runner_pods. See bots.bot_launchers.bot_runner_ecs_task_assigner."""

    help = "Maintains pools of idle ECS bot runner tasks"

    bot_runner_pools = BOT_RUNNER_ECS_TASK_POOLS

    def _connect(self):
        self.client = ecs_client()
        self.cluster = ecs_cluster()
        self.redis_client = get_redis_client()
        # The task definition family of each pool, as of its last cycle. Runners are matched to pools by family.
        self._pool_families = {}
        logger.info("Initialized ECS client for cluster %s", self.cluster)

    def _get_unassigned_bot_runner_tasks(self, family: str) -> list[dict]:
        """Runner tasks from this task definition family that aren't stopping and haven't been assigned a bot.
        Runners from other families belong to some other deployment sharing the cluster, so they are left alone."""
        task_arns = list_task_arns(self.client, self.cluster, started_by=BOT_RUNNER_STARTED_BY, desired_statuses=("RUNNING",))
        tasks = describe_tasks(self.client, self.cluster, task_arns, include_tags=True)
        return [task for task in tasks if task.get("desiredStatus") == "RUNNING" and task_tag(task, BOT_ID_TAG_KEY) is None and _task_definition_family_and_revision(task["taskDefinitionArn"])[0] == family]

    def _stop_idle_runner_task(self, task: dict, family: str, revision: str) -> bool:
        """Stop a runner task if it is waiting in the idle set. Removing it from the set first means no launch can
        claim it while it stops. A runner that hasn't joined the set yet is left alone, because it could join and be
        claimed before it stops."""
        task_arn = task["taskArn"]
        if not remove_idle_runner(self.redis_client, idle_runners_key(family, revision), task_arn):
            logger.info("Skip stopping bot runner task %s: it isn't idle (it is starting up, or was just claimed)", task_arn)
            return False
        try:
            self.client.stop_task(cluster=self.cluster, task=task_arn, reason="Bot runner pool shrinking or replacing an old revision")
            logger.info("Stopped bot runner task %s", task_arn)
        except ClientError as e:
            # It is out of the idle set, so it exits by itself before long
            logger.error("Failed to stop bot runner task %s: %s", task_arn, e)
        return True

    def _maintain_bot_runner_pool(self, pool: str, desired_count: int):
        """
        Ensure there are exactly `desired_count` unassigned bot runner tasks in the pool, on the current revision of its
        task definition. Starts tasks if there are too few, and stops idle ones if there are too many.
        Also stops the pool's idle runner tasks on previous revisions.
        """
        task_definition = bot_runner_pool_task_definition(pool)
        if task_definition is None:
            if desired_count > 0:
                logger.error("Bot runner pool %s should have %s runners, but no task definition is configured for it", pool, desired_count)
            return
        current = resolve_task_definition(self.client, task_definition)
        family, current_revision = current["family"], str(current["revision"])

        pools_with_same_family = [other_pool for other_pool, other_family in self._pool_families.items() if other_pool != pool and other_family == family]
        if pools_with_same_family:
            logger.error("Bot runner pools %s and %s both use task definition family %s, so not maintaining %s: they need different families", pool, pools_with_same_family[0], family, pool)
            return
        self._pool_families[pool] = family

        unassigned_tasks = self._get_unassigned_bot_runner_tasks(family)
        current_tasks = []
        for task in unassigned_tasks:
            revision = _task_definition_family_and_revision(task["taskDefinitionArn"])[1]
            if revision == current_revision:
                current_tasks.append(task)
                continue
            if not self._keep_running:
                logger.info("Shutdown requested, stopping stale task cleanup")
                return
            logger.info("Stopping unassigned bot runner task %s on revision %s (current: %s)", task["taskArn"], revision, current_revision)
            self._stop_idle_runner_task(task, family, revision)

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
                if self._stop_idle_runner_task(task, family, current_revision):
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
                )
            except Exception:
                logger.exception("Exception starting bot runner tasks")
                return
            for task in response.get("tasks", []):
                logger.info("Started bot runner task %s", task["taskArn"])
            if response.get("failures"):
                logger.error("Failed to start some bot runner tasks: %s", response["failures"])
