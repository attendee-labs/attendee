import json
import logging

from django.conf import settings
from kubernetes import client, config

from bots.bot_pod_creator import BotPodCreator, BotRunnerPodAssigner

from .bot_launcher import BotLauncher, BotTerminationError, LaunchResult

logger = logging.getLogger(__name__)

# How long a graceful terminate gives the bot's pod to shut down
GRACEFUL_TERMINATION_GRACE_PERIOD_SECONDS = 60

FINISHED_POD_PHASES = ("Succeeded", "Failed")


class KubernetesBotLauncher(BotLauncher):
    """Runs the bot in a Kubernetes pod: either a pod created for it, or a bot runner pod from the pool.

    A dedicated pod is named Bot.k8s_pod_name(). A runner pod gets an assigned-bot-id label when it
    is claimed for a bot. Those two are how we find a bot's pods again.
    """

    method = "kubernetes"
    supports_additional_storage = True
    supports_relaunch = True
    supports_relaunch_after_bot_stops_itself = True
    supports_saving_bot_logs_to_dashboard = True
    supports_conserving_redis_connections = True
    shuts_down_static_file_servers_after_an_hour = False

    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        if allow_bot_runner_pool and bot.should_launch_bot_pod_with_runner_pool():
            return self._launch_with_runner_pool(bot)
        return self._launch_dedicated_pod(bot)

    def is_running(self, bot) -> bool:
        # A pod that is being deleted still counts: its containers may still be running, and
        # its name is taken until it is gone, so a dedicated pod could not be created in its place.
        return any(pod.status.phase not in FINISHED_POD_PHASES or pod.metadata.deletion_timestamp is not None for pod in self._find_pods(self._client(), bot))

    def terminate(self, bot, *, graceful: bool = False) -> None:
        v1 = self._client()
        grace_period_seconds = GRACEFUL_TERMINATION_GRACE_PERIOD_SECONDS if graceful else 0

        # Always try the dedicated pod name, even if the lookup didn't find it, in case it is being created right now.
        pod_names = [bot.k8s_pod_name()]
        errors = []
        try:
            pod_names += [pod.metadata.name for pod in self._find_pods(v1, bot) if pod.metadata.name not in pod_names]
        except client.ApiException as e:
            errors.append(f"looking up pods: {e}")

        for pod_name in pod_names:
            try:
                v1.delete_namespaced_pod(name=pod_name, namespace=self._namespace(), grace_period_seconds=grace_period_seconds)
                logger.info(f"Deleted pod: {pod_name}")
            except client.ApiException as e:
                # 404 means pod doesn't exist, which is fine
                if e.status != 404:
                    errors.append(f"deleting pod {pod_name}: {e}")

        if errors:
            raise BotTerminationError(f"Failed to terminate bot {bot.object_id}: {'; '.join(errors)}")

    def clean_up_finished(self, bot) -> None:
        # A finished dedicated pod still holds the bot's pod name, so a new one couldn't be created in its place
        v1 = self._client()
        try:
            pods = self._find_pods(v1, bot)
        except client.ApiException as e:
            raise BotTerminationError(f"Failed to clean up finished pods for bot {bot.object_id}: looking up pods: {e}") from e

        errors = []
        for pod in pods:
            if pod.status.phase not in FINISHED_POD_PHASES or pod.metadata.deletion_timestamp is not None:
                continue
            # Only delete the finished pod we looked at: if it was replaced or changed since, the delete fails
            options = client.V1DeleteOptions(grace_period_seconds=0, preconditions=client.V1Preconditions(uid=pod.metadata.uid, resource_version=pod.metadata.resource_version))
            try:
                v1.delete_namespaced_pod(name=pod.metadata.name, namespace=self._namespace(), body=options)
                logger.info(f"Deleted finished pod {pod.metadata.name} for bot {bot.object_id}")
            except client.ApiException as e:
                # 404 means it is already gone. 409 means it changed since we looked, so it may be running again.
                if e.status != 404:
                    errors.append(f"deleting finished pod {pod.metadata.name}: {e}")

        if errors:
            raise BotTerminationError(f"Failed to clean up finished pods for bot {bot.object_id}: {'; '.join(errors)}")

    def diagnostics(self, bot) -> dict | None:
        try:
            v1 = self._client()
            pods = self._find_pods(v1, bot)
            pod_name = pods[0].metadata.name if pods else bot.k8s_pod_name()
        except Exception:
            logger.exception(f"Failed to gather bot pod information for bot {bot.object_id}")
            return None
        return self._retrieve_pod_information(v1, pod_name)

    def webpage_streamer_hostname(self, bot) -> str:
        # The streamer runs in another pod, addressable via a per-pod service
        return bot.k8s_webpage_streamer_service_hostname()

    # Launching

    def _launch_with_runner_pool(self, bot) -> LaunchResult:
        """Assign the bot to an existing bot runner pod from the pool, falling back to a dedicated pod if none is available."""
        assign_result = BotRunnerPodAssigner().assign_bot(bot_object_id=bot.object_id)

        if assign_result.get("assigned"):
            logger.info("Bot %s (%s) assigned to bot runner pod %s", bot.object_id, bot.id, assign_result.get("pod_name"))
            return LaunchResult.launched(assign_result=assign_result)

        if assign_result.get("outcome_unknown"):
            logger.error(
                "Bot %s (%s) may or may not have been assigned to a runner pod: %s. Not falling back to pod creation.",
                bot.object_id,
                bot.id,
                assign_result.get("error"),
            )
            return LaunchResult.outcome_unknown(assign_result=assign_result)

        logger.warning(
            "Bot %s (%s) could not be assigned to a runner pod: %s. Falling back to pod creation.",
            bot.object_id,
            bot.id,
            assign_result.get("error"),
        )
        return self._launch_dedicated_pod(bot)

    def _launch_dedicated_pod(self, bot) -> LaunchResult:
        create_pod_result = BotPodCreator().create_bot_pod(
            bot_pod_cmd=bot.k8s_pod_cmd(),
            bot_pod_name=bot.k8s_pod_name(),
            bot_pod_cpu_request=bot.cpu_request(),
            add_webpage_streamer=bot.should_launch_webpage_streamer(),
            add_persistent_storage=bot.reserve_additional_storage(),
            bot_pod_spec_type=bot.bot_pod_spec_type,
            assigned_bot_object_id=bot.object_id,
        )
        logger.info(f"Bot {bot.object_id} ({bot.id}) launched via Kubernetes: {create_pod_result}")
        if not create_pod_result.get("created"):
            logger.error(f"Bot {bot.object_id} ({bot.id}) failed to launch via Kubernetes.")
            return LaunchResult.failed(create_pod_result=create_pod_result)
        return LaunchResult.launched(create_pod_result=create_pod_result)

    # Lookups

    def _client(self):
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        return client.CoreV1Api()

    def _namespace(self):
        return settings.BOT_POD_NAMESPACE

    def _find_pods(self, v1, bot) -> list:
        """Return the pods running this bot: its dedicated pod and any bot runner pod assigned to it.

        Listing pods requires an extra RBAC permission that some deployments don't grant, so if
        we can't list we only return the dedicated pod.
        """
        namespace = self._namespace()
        pods = []
        try:
            pods.append(v1.read_namespaced_pod(name=bot.k8s_pod_name(), namespace=namespace))
        except client.ApiException as e:
            if e.status != 404:
                raise

        try:
            labelled_pods = v1.list_namespaced_pod(namespace=namespace, label_selector=f"assigned-bot-id={bot.object_id}").items
        except client.ApiException as e:
            if e.status != 403:
                raise
            logger.warning("Not permitted to list pods in namespace %s, so cannot look up pod for bot %s by label: %s", namespace, bot.object_id, e)
            labelled_pods = []

        found_names = {pod.metadata.name for pod in pods}
        pods += [pod for pod in labelled_pods if pod.metadata.name not in found_names]
        return pods

    # Diagnostics

    def _retrieve_pod_information(self, v1, pod_name):
        """Best-effort snapshot of a bot pod's infrastructure state.

        Reads the pod's current status and its recent Kubernetes events. The container
        waiting/terminated reasons (e.g. ``ImagePullBackOff``, ``CreateContainerError``)
        persist on the pod object even after Kubernetes Events expire (~1h), so this is
        still useful when called well after the failure.

        Always returns a JSON-serializable dict and never raises, so callers can attach
        the result to event metadata without risking the surrounding workflow.
        """
        try:
            return self._read_pod_information(v1, pod_name)
        except Exception as e:
            logger.warning("Failed to gather bot pod information for %s: %s", pod_name, e)
            return {"pod_name": pod_name, "diagnostics_error": str(e)}

    def _read_pod_information(self, v1, pod_name):
        namespace = self._namespace()
        diagnostics = {"pod_name": pod_name}

        try:
            pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)
        except client.ApiException as e:
            diagnostics["pod_found"] = False
            diagnostics["pod_read_error"] = "not_found" if e.status == 404 else str(e)
            pod = None

        if pod is not None:
            status = getattr(pod, "status", None)
            diagnostics["pod_found"] = True
            diagnostics["phase"] = getattr(status, "phase", None)
            diagnostics["reason"] = getattr(status, "reason", None)
            diagnostics["message"] = getattr(status, "message", None)
            diagnostics["conditions"] = [
                {
                    "type": getattr(c, "type", None),
                    "status": getattr(c, "status", None),
                    "reason": getattr(c, "reason", None),
                    "message": getattr(c, "message", None),
                }
                for c in (getattr(status, "conditions", None) or [])
            ]
            diagnostics["container_statuses"] = [_summarize_container_status(cs) for cs in (getattr(status, "container_statuses", None) or [])]

        try:
            events = v1.list_namespaced_event(namespace=namespace, field_selector=f"involvedObject.name={pod_name}")
            diagnostics["events"] = [_summarize_event(ev) for ev in (getattr(events, "items", None) or [])]
        except Exception as e:
            diagnostics["events_error"] = str(e)

        # Guarantee serializability so attaching diagnostics can never block recording the failure.
        try:
            return json.loads(json.dumps(diagnostics, default=str))
        except (TypeError, ValueError):
            return {"pod_name": pod_name, "serialization_error": True}


def _summarize_container_status(cs):
    summary = {
        "name": getattr(cs, "name", None),
        "ready": getattr(cs, "ready", None),
        "restart_count": getattr(cs, "restart_count", None),
    }
    state = getattr(cs, "state", None)
    waiting = getattr(state, "waiting", None)
    terminated = getattr(state, "terminated", None)
    running = getattr(state, "running", None)
    if waiting is not None:
        summary["state"] = "waiting"
        summary["reason"] = getattr(waiting, "reason", None)
        summary["message"] = getattr(waiting, "message", None)
    elif terminated is not None:
        summary["state"] = "terminated"
        summary["reason"] = getattr(terminated, "reason", None)
        summary["message"] = getattr(terminated, "message", None)
        summary["exit_code"] = getattr(terminated, "exit_code", None)
    elif running is not None:
        summary["state"] = "running"
    return summary


def _summarize_event(ev):
    last_timestamp = getattr(ev, "last_timestamp", None)
    return {
        "type": getattr(ev, "type", None),
        "reason": getattr(ev, "reason", None),
        "message": getattr(ev, "message", None),
        "count": getattr(ev, "count", None),
        "last_timestamp": last_timestamp.isoformat() if hasattr(last_timestamp, "isoformat") else last_timestamp,
    }
