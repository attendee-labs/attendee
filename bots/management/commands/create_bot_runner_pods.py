import logging
import os
import uuid

from django.conf import settings
from kubernetes import client, config

from bots.bot_launchers.bot_runner_pool_manager import BotRunnerPoolManagerCommand
from bots.bot_pod_creator.bot_pod_creator import BotPodCreator

logger = logging.getLogger(__name__)


class Command(BotRunnerPoolManagerCommand):
    help = "Maintains a pool of unassigned bot runner pods"

    def _connect(self):
        # Initialize kubernetes client
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.v1 = client.CoreV1Api()
        self.namespace = settings.BOT_POD_NAMESPACE

        # Get the current release version to filter pods by matching version
        self.app_version = os.getenv("CUBER_RELEASE_VERSION")
        if not self.app_version:
            raise ValueError("CUBER_RELEASE_VERSION environment variable is required")

        logger.info("Initialized kubernetes client for namespace %s with version %s", self.namespace, self.app_version)

    def _get_unassigned_bot_runner_pods(self):
        """
        Get all unassigned bot runner pods in the namespace that match the current version.
        Returns None if the pods could not be listed.

        A pod is considered an unassigned bot runner if:
        - It has the label "is-bot-runner=true"
        - It has the label "assigned-bot-id" set to "none"
        - It is in a Running or Pending phase (not completed/failed)
        - It is not being deleted (no deletion_timestamp)
        - It has the same app.kubernetes.io/version label as this command
        """
        try:
            pods = self.v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector=f"is-bot-runner=true,assigned-bot-id=none,app.kubernetes.io/version={self.app_version}",
            )

            return [pod for pod in pods.items if pod.status.phase in ("Running", "Pending") and pod.metadata.deletion_timestamp is None]

        except client.ApiException as e:
            logger.error("Failed to list bot runner pods: %s", e)
            return None

    def _get_stale_unassigned_bot_runner_pods(self):
        """
        Get all unassigned bot runner pods that are on a different version than the current release.

        These pods should be cleaned up during rolling deployments.
        """
        try:
            # Get all unassigned bot runner pods, then filter out current version
            pods = self.v1.list_namespaced_pod(
                namespace=self.namespace,
                label_selector="is-bot-runner=true,assigned-bot-id=none",
            )

            stale_pods = []
            for pod in pods.items:
                # Only consider pods that have a different release version
                labels = pod.metadata.labels or {}
                pod_version = labels.get("app.kubernetes.io/version")
                if pod_version != self.app_version:
                    stale_pods.append(pod)

            return stale_pods

        except client.ApiException as e:
            logger.error("Failed to list stale bot runner pods: %s", e)
            return []

    def _delete_pod_if_unchanged(self, pod) -> bool:
        pod_name = pod.metadata.name
        opts = client.V1DeleteOptions(
            preconditions=client.V1Preconditions(
                uid=pod.metadata.uid,
                resource_version=pod.metadata.resource_version,
            )
        )
        try:
            self.v1.delete_namespaced_pod(
                name=pod_name,
                namespace=self.namespace,
                body=opts,
            )
            logger.info("Deleted pod %s (rv=%s)", pod_name, pod.metadata.resource_version)
            return True
        except client.ApiException as e:
            # 409 Conflict is typical for failed preconditions
            if e.status == 409:
                logger.info("Skip deleting %s: pod changed since list (precondition failed)", pod_name)
                return False
            if e.status == 404:
                logger.info("Pod %s already gone", pod_name)
                return False
            logger.error("Failed to delete pod %s: %s", pod_name, e)
            return False

    def _maintain_bot_runner_pool(self, desired_count: int):
        """
        Ensure there are exactly `desired_count` unassigned bot runner pods.
        Creates new pods if the current count is below the desired count, and deletes
        unassigned pods if it is above.
        Also cleans up stale unassigned pods from previous versions.
        """
        # First, clean up stale unassigned pods from previous versions
        stale_pods = self._get_stale_unassigned_bot_runner_pods()
        if stale_pods:
            logger.info("Found %s stale unassigned bot runner pods from previous versions", len(stale_pods))
            for pod in stale_pods:
                if not self._keep_running:
                    logger.info("Shutdown requested, stopping stale pod cleanup")
                    break
                pod_name = pod.metadata.name
                pod_version = (pod.metadata.labels or {}).get("app.kubernetes.io/version", "unknown")
                logger.info("Deleting stale unassigned pod %s (version: %s, current: %s)", pod_name, pod_version, self.app_version)
                self._delete_pod_if_unchanged(pod)

        unassigned_pods = self._get_unassigned_bot_runner_pods()
        if unassigned_pods is None:
            # Don't create pods blindly when we can't see the current pool
            return
        current_count = len(unassigned_pods)

        logger.info(
            "Bot runner pool status: %s unassigned pods (current version), desired: %s",
            current_count,
            desired_count,
        )

        if current_count > desired_count:
            surplus = current_count - desired_count
            logger.info("Deleting %s unassigned bot runner pods to shrink to desired pool size", surplus)
            # Pending pods can't be claimed yet, so give those up first.
            # The delete precondition on resourceVersion keeps us from deleting a pod that was just claimed.
            for pod in sorted(unassigned_pods, key=lambda p: p.status.phase != "Pending")[:surplus]:
                if not self._keep_running:
                    logger.info("Shutdown requested, stopping pool shrink")
                    break
                self._delete_pod_if_unchanged(pod)
            return

        if current_count == desired_count:
            logger.debug("Pool size is sufficient, no new pods needed")
            return

        pods_to_create = desired_count - current_count
        logger.info("Creating %s new bot runner pods to reach desired pool size", pods_to_create)

        for i in range(pods_to_create):
            bot_pod_creator = BotPodCreator()
            if not self._keep_running:
                logger.info("Shutdown requested, stopping pod creation")
                break

            bot_runner_uuid = uuid.uuid4().hex[:12]
            try:
                result = bot_pod_creator.create_bot_pod(
                    bot_pod_cmd=["python", "manage.py", "wait_for_bot_runner_assignment"],
                    bot_pod_name=f"bot-runner-{bot_runner_uuid}",
                    bot_pod_extra_labels={"is-bot-runner": "true"},
                    add_webpage_streamer=False,
                    add_downward_api_volume_for_labels=True,
                )

                if result.get("created"):
                    logger.info(
                        "Created bot runner pod %s (%s/%s)",
                        result["name"],
                        i + 1,
                        pods_to_create,
                    )
                else:
                    logger.error(
                        "Failed to create bot runner pod: %s",
                        result.get("error", "Unknown error"),
                    )

            except Exception as e:
                logger.exception("Exception creating bot runner pod: %s", e)
