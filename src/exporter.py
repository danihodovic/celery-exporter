# pylint: disable=protected-access,,attribute-defined-outside-init
import json
import re
import sys
import time
from collections import defaultdict
from typing import Callable, Optional

from celery import Celery
from celery.events.state import State  # type: ignore
from celery.utils import nodesplit  # type: ignore
from celery.utils.time import adjust_timestamp, maybe_iso8601, utcoffset  # type: ignore
from kombu.exceptions import ChannelError  # type: ignore
from loguru import logger
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.utils import INF

from .http_server import start_http_server

# Queue wait time is a saturation signal: healthy queues sit near zero, but a
# backlog can grow to minutes. Unlike the runtime default buckets there is no
# sub-50ms resolution, spending the buckets on the 10s-30min range instead.
DEFAULT_QUEUE_WAIT_BUCKETS = (
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
    5,
    10,
    30,
    60,
    120,
    300,
    600,
    1800,
    INF,
)


class Exporter:  # pylint: disable=too-many-instance-attributes,too-many-branches
    state: State = None

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(
        self,
        buckets=None,
        worker_timeout_seconds=5 * 60,
        purge_offline_worker_metrics_seconds=10 * 60,
        generic_hostname_task_sent_metric=False,
        generic_hostname_worker_task_metric=False,
        initial_queues=None,
        metric_prefix="celery_",
        default_queue_name="celery",
        static_label=None,
        queue_wait_buckets=None,
    ):
        self.registry = CollectorRegistry(auto_describe=True)
        self.queue_cache = set(initial_queues or [])
        self.worker_last_seen = {}
        # Series labeled with hostname="generic" are synthetic and cannot be discovered
        # through the worker heartbeat/online/offline lifecycle, so they need their own
        # last-seen bookkeeping to be purgeable. Keyed by (metric, label values).
        self.generic_last_seen = {}
        self.worker_timeout_seconds = worker_timeout_seconds
        self.purge_offline_worker_metrics_after_seconds = (
            purge_offline_worker_metrics_seconds
        )
        self.generic_hostname_task_sent_metric = generic_hostname_task_sent_metric
        self.generic_hostname_worker_task_metric = generic_hostname_worker_task_metric
        self.default_queue_name = default_queue_name

        # Static labels
        self.static_label = static_label or {}
        self.static_label_keys = self.static_label.keys()

        self.state_counters = {
            "task-sent": Counter(
                f"{metric_prefix}task_sent",
                "Sent when a task message is published.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-received": Counter(
                f"{metric_prefix}task_received",
                "Sent when the worker receives a task.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-started": Counter(
                f"{metric_prefix}task_started",
                "Sent just before the worker executes the task.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-succeeded": Counter(
                f"{metric_prefix}task_succeeded",
                "Sent if the task executed successfully.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-failed": Counter(
                f"{metric_prefix}task_failed",
                "Sent if the execution of the task failed.",
                [
                    "name",
                    "hostname",
                    "exception",
                    "queue_name",
                    *self.static_label_keys,
                ],
                registry=self.registry,
            ),
            "task-rejected": Counter(
                f"{metric_prefix}task_rejected",
                # pylint: disable=line-too-long
                "The task was rejected by the worker, possibly to be re-queued or moved to a dead letter queue.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-revoked": Counter(
                f"{metric_prefix}task_revoked",
                "Sent if the task has been revoked.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
            "task-retried": Counter(
                f"{metric_prefix}task_retried",
                "Sent if the task failed, but will be retried in the future.",
                ["name", "hostname", "queue_name", *self.static_label_keys],
                registry=self.registry,
            ),
        }
        self.celery_worker_up = Gauge(
            f"{metric_prefix}worker_up",
            "Indicates if a worker has recently sent a heartbeat.",
            ["hostname", *self.static_label_keys],
            registry=self.registry,
        )
        self.worker_tasks_active = Gauge(
            f"{metric_prefix}worker_tasks_active",
            "The number of tasks the worker is currently processing",
            ["hostname", *self.static_label_keys],
            registry=self.registry,
        )
        self.celery_task_runtime = Histogram(
            f"{metric_prefix}task_runtime",
            "Histogram of task runtime measurements.",
            ["name", "hostname", "queue_name", *self.static_label_keys],
            registry=self.registry,
            buckets=buckets or Histogram.DEFAULT_BUCKETS,
        )
        self.celery_task_queue_wait_time = Histogram(
            f"{metric_prefix}task_queue_wait_time",
            "Histogram of the time tasks spend waiting in the queue before "
            "being executed, excluding deliberate ETA/countdown delay.",
            ["name", "hostname", "queue_name", *self.static_label_keys],
            registry=self.registry,
            buckets=queue_wait_buckets or DEFAULT_QUEUE_WAIT_BUCKETS,
        )
        self.celery_queue_length = Gauge(
            f"{metric_prefix}queue_length",
            "The number of message in broker queue.",
            ["queue_name", *self.static_label_keys],
            registry=self.registry,
        )
        self.celery_active_consumer_count = Gauge(
            f"{metric_prefix}active_consumer_count",
            "The number of active consumer in broker queue.",
            ["queue_name", *self.static_label_keys],
            registry=self.registry,
        )
        self.celery_active_worker_count = Gauge(
            f"{metric_prefix}active_worker_count",
            "The number of active workers in broker queue.",
            ["queue_name", *self.static_label_keys],
            registry=self.registry,
        )
        self.celery_active_process_count = Gauge(
            f"{metric_prefix}active_process_count",
            "The number of active processes in broker queue.",
            ["queue_name", *self.static_label_keys],
            registry=self.registry,
        )

    def scrape(self):
        if (
            self.worker_timeout_seconds > 0
            or self.purge_offline_worker_metrics_after_seconds > 0
        ):
            self.track_timed_out_workers()
        self.prune_tasks_by_worker()
        self.track_queue_metrics()

    def prune_tasks_by_worker(self):
        # Celery's State indexes each task under the node that first reported it
        # (the producer's gen<pid>@host for task-sent) and never deletes the key.
        # The exporter never reads this index, so drop the sets left empty by
        # producers and workers that are gone, or memory grows with process churn.
        index = self.state.tasks_by_worker
        for hostname, tasks in list(index.items()):
            if not tasks:
                index.pop(hostname, None)

    def forget_worker(self, hostname):
        if hostname in self.worker_last_seen:
            self.celery_worker_up.labels(hostname=hostname, **self.static_label).set(0)
            self.worker_tasks_active.labels(hostname=hostname, **self.static_label).set(
                0
            )
            logger.debug(
                "Updated gauge='{}' value='{}'", self.worker_tasks_active._name, 0
            )
            logger.debug(
                "Updated gauge='{}' value='{}'", self.celery_worker_up._name, 0
            )
            self.worker_last_seen[hostname]["forgotten"] = True

            # If purging of metrics is enabled we should keep the last seen so that we can
            # use the timestamp to purge the metrics later
            if self.purge_offline_worker_metrics_after_seconds == 0:
                del self.worker_last_seen[hostname]

    def purge_worker_metrics(self, hostname):
        # Prometheus stores a copy of the metrics in memory, so we need to remove them
        # The key of the metrics is a string sequence e.g ('celery(queue_name)', 'host-1(hostname)')
        for label_seq in list(self.worker_tasks_active._metrics.keys()):
            if hostname in label_seq:
                self.worker_tasks_active.remove(*label_seq)

        for label_seq in list(self.celery_worker_up._metrics.keys()):
            if hostname in label_seq:
                self.celery_worker_up.remove(*label_seq)

        for counter in self.state_counters.values():
            for label_seq in list(counter._metrics.keys()):
                if hostname in label_seq:
                    counter.remove(*label_seq)

        for label_seq in list(self.celery_task_runtime._metrics.keys()):
            if hostname in label_seq:
                self.celery_task_runtime.remove(*label_seq)

        for label_seq in list(self.celery_task_queue_wait_time._metrics.keys()):
            if hostname in label_seq:
                self.celery_task_queue_wait_time.remove(*label_seq)

        del self.worker_last_seen[hostname]

    def track_timed_out_workers(self):
        now = time.time()
        # Make a copy of the last seen dict so we can delete from the dict with no issues
        for hostname, worker_status in list(self.worker_last_seen.items()):
            since = now - worker_status["ts"]
            if since > self.worker_timeout_seconds and not worker_status["forgotten"]:
                logger.info(
                    "Have not seen {} for {:0.2f} seconds. Removing from metrics",
                    hostname,
                    since,
                )
                self.forget_worker(hostname)

            if self.purge_offline_worker_metrics_after_seconds > 0:
                if since > self.purge_offline_worker_metrics_after_seconds:
                    logger.info(
                        "Have not seen {} for {:0.2f} seconds. Purging worker metrics",
                        hostname,
                        since,
                    )
                    self.purge_worker_metrics(hostname)

        if self.purge_offline_worker_metrics_after_seconds > 0:
            self.purge_stale_generic_metrics(now)

    def purge_stale_generic_metrics(self, now):
        for key, last_seen in list(self.generic_last_seen.items()):
            since = now - last_seen
            if since <= self.purge_offline_worker_metrics_after_seconds:
                continue

            metric, label_seq = key
            logger.info(
                "Have not seen generic metric='{}' labels='{}' for {:0.2f} seconds. "
                "Purging metric",
                metric._name,
                dict(zip(metric._labelnames, label_seq)),
                since,
            )
            metric.remove(*label_seq)
            del self.generic_last_seen[key]

    def track_generic_metric(self, metric, labels, now):
        """Record that a hostname="generic" series was just touched.

        The exporter's own clock is used rather than the event timestamp: generic series
        are aggregated across an arbitrary set of producers/workers whose clocks we do
        not control, and staleness here only ever means "no event reached us recently".
        """
        label_seq = tuple(str(labels[label_name]) for label_name in metric._labelnames)
        self.generic_last_seen[(metric, label_seq)] = now

    def track_queue_metrics(self):
        with self.app.connection() as connection:  # type: ignore
            transport = connection.info()["transport"]
            acceptable_transports = [
                "redis",
                "rediss",
                "amqp",
                "amqps",
                "memory",
                "sentinel",
            ]
            if transport not in acceptable_transports:
                logger.debug(
                    f"Queue length tracking is only implemented for {acceptable_transports}"
                )
                return

            concurrency_per_worker = {
                worker: len(stats["pool"].get("processes", []))
                for worker, stats in (self.app.control.inspect().stats() or {}).items()
            }
            processes_per_queue = defaultdict(int)
            workers_per_queue = defaultdict(int)

            # request workers to response active queues
            # we need to cache queue info in exporter in case all workers are offline
            # so that no worker response to exporter will make active_queues return None
            queues = self.app.control.inspect().active_queues() or {}
            for worker, info_list in queues.items():
                for queue_info in info_list:
                    name = queue_info["name"]
                    self.queue_cache.add(name)
                    workers_per_queue[name] += 1
                    processes_per_queue[name] += concurrency_per_worker.get(worker, 0)

            for queue in self.queue_cache:
                if transport in ["amqp", "amqps", "memory"]:
                    consumer_count = rabbitmq_queue_consumer_count(connection, queue)
                    self.celery_active_consumer_count.labels(
                        queue_name=queue, **self.static_label
                    ).set(consumer_count)

                self.celery_active_process_count.labels(
                    queue_name=queue, **self.static_label
                ).set(processes_per_queue[queue])
                self.celery_active_worker_count.labels(
                    queue_name=queue, **self.static_label
                ).set(workers_per_queue[queue])
                length = queue_length(transport, connection, queue)
                if length is not None:
                    self.celery_queue_length.labels(
                        queue_name=queue, **self.static_label
                    ).set(length)

    def track_task_event(self, event):
        self.state.event(event)
        task = self.state.tasks.get(event["uuid"])
        logger.debug("Received event='{}' for task='{}'", event["type"], task.name)

        if event["type"] not in self.state_counters:
            logger.warning("No counter matches task state='{}'", task.state)

        labels = {
            "name": task.name,
            "hostname": get_hostname(task.hostname),
            "queue_name": getattr(task, "queue", self.default_queue_name),
            **self.static_label,
        }
        generic_hostname = False
        if event["type"] == "task-sent":
            if self.generic_hostname_task_sent_metric:
                labels["hostname"] = "generic"
                generic_hostname = True
        elif self.generic_hostname_worker_task_metric:
            labels["hostname"] = "generic"
            generic_hostname = True

        # Only bookkeep when purging is enabled, so the map cannot grow when there is
        # nothing that would ever drain it.
        track_generic = (
            generic_hostname and self.purge_offline_worker_metrics_after_seconds > 0
        )
        now = time.time()

        for counter_name, counter in self.state_counters.items():
            _labels = labels.copy()

            if counter_name == "task-failed":
                if counter_name == event["type"]:
                    _labels["exception"] = get_exception_class_name(task.exception)
                else:
                    _labels["exception"] = ""

            if counter_name == event["type"]:
                counter.labels(**_labels).inc()
                logger.debug(
                    "Incremented metric='{}' labels='{}'", counter._name, labels
                )
            elif counter_name != "task-sent":
                # instantiate unaffected counters by zero in order to make them visible
                # task-sent is sent by various hosts (webservers, task creators)
                # this causes label cardinality, therefore we do not want to instantiate the counter
                counter.labels(**_labels).inc(0)
            else:
                continue

            # Every generic series touched above needs tracking, including the ones only
            # zero-instantiated, otherwise those would never become purgeable.
            if track_generic:
                self.track_generic_metric(counter, _labels, now)

        # observe queue wait time, excluding deliberate delay: countdown and
        # retry backoff are delivered as an ETA
        if event["type"] == "task-started" and task.sent is not None:
            baseline = task.sent
            eta = maybe_iso8601(task.eta)
            if eta is not None:
                # localise like the receiver localised the event timestamps
                eta_timestamp = eta.timestamp()
                if (event_utcoffset := event.get("utcoffset")) is not None:
                    eta_timestamp = adjust_timestamp(eta_timestamp, event_utcoffset)
                baseline = max(baseline, eta_timestamp)
            # clock skew between producer and worker can push this negative
            queue_wait_time = max(0.0, task.started - baseline)
            self.celery_task_queue_wait_time.labels(**labels).observe(queue_wait_time)
            if track_generic:
                self.track_generic_metric(self.celery_task_queue_wait_time, labels, now)
            logger.debug(
                "Observed metric='{}' labels='{}': {}s",
                self.celery_task_queue_wait_time._name,
                labels,
                queue_wait_time,
            )

        # observe task runtime; the event may not carry one
        if event["type"] == "task-succeeded" and task.runtime is not None:
            self.celery_task_runtime.labels(**labels).observe(task.runtime)
            if track_generic:
                self.track_generic_metric(self.celery_task_runtime, labels, now)
            logger.debug(
                "Observed metric='{}' labels='{}': {}s",
                self.celery_task_runtime._name,
                labels,
                task.runtime,
            )

    def track_worker_status(self, event, is_online):
        value = 1 if is_online else 0
        event_name = "worker-online" if is_online else "worker-offline"
        hostname = get_hostname(event["hostname"])
        logger.debug("Received event='{}' for hostname='{}'", event_name, hostname)

        if is_online:
            self.celery_worker_up.labels(hostname=hostname, **self.static_label).set(
                value
            )
            self.worker_last_seen[hostname] = {
                "ts": reverse_adjust_timestamp(
                    event["timestamp"], event.get("utcoffset")
                ),
                "forgotten": False,
            }
        else:
            self.forget_worker(hostname)

    def track_worker_heartbeat(self, event):
        hostname = get_hostname(event["hostname"])
        logger.debug("Received event='{}' for worker='{}'", event["type"], hostname)

        self.worker_last_seen[hostname] = {
            "ts": reverse_adjust_timestamp(event["timestamp"], event.get("utcoffset")),
            "forgotten": False,
        }
        worker_state = self.state.event(event)[0][0]
        active = worker_state.active or 0
        up = 1 if worker_state.alive else 0
        self.celery_worker_up.labels(hostname=hostname, **self.static_label).set(up)
        self.worker_tasks_active.labels(hostname=hostname, **self.static_label).set(
            active
        )
        logger.debug(
            "Updated gauge='{}' value='{}'", self.worker_tasks_active._name, active
        )
        logger.debug("Updated gauge='{}' value='{}'", self.celery_worker_up._name, up)

    def run(self, click_params):  # pylint: disable=too-many-locals,too-many-statements
        logger.remove()
        logger.add(sys.stdout, level=click_params["log_level"])
        self.app = Celery(broker=click_params["broker_url"])
        if click_params["accept_content"] is not None:
            accept_content_list = click_params["accept_content"].split(",")
            logger.info("Setting celery accept_content {}", accept_content_list)
            self.app.config_from_object(dict(accept_content=accept_content_list))
        transport_options = {}
        for transport_option in click_params["broker_transport_option"]:
            if transport_option is not None:
                option, value = transport_option.split("=", 1)
                if option is not None:
                    logger.debug(
                        "Setting celery broker_transport_option {}={}", option, value
                    )
                    transport_options[option] = transform_option_value(value)

        if transport_options is not None:
            self.app.conf["broker_transport_options"] = transport_options

        ssl_options = {}
        for ssl_option in click_params["broker_ssl_option"]:
            if ssl_option is not None:
                option, value = ssl_option.split("=", 1)
                if option is not None:
                    logger.debug("Setting celery ssl_option {}={}", option, value)
                    if value.isnumeric():
                        ssl_options[option] = int(value)
                    else:
                        ssl_options[option] = value

        if ssl_options is not None:
            self.app.conf["broker_use_ssl"] = ssl_options

        self.state = self.app.events.State()  # type: ignore
        self.retry_interval = click_params["retry_interval"]
        if self.retry_interval:
            logger.debug("Using retry_interval of {} seconds", self.retry_interval)

        handlers = {
            "worker-heartbeat": self.track_worker_heartbeat,
            "worker-online": lambda event: self.track_worker_status(event, True),
            "worker-offline": lambda event: self.track_worker_status(event, False),
        }
        for key in self.state_counters:
            handlers[key] = self.track_task_event

        with self.app.connection() as connection:  # type: ignore
            http_server_started = False
            while True:
                try:
                    # RabbitMQ >= 4.3 denies transient non-exclusive queues by default; this
                    # exporter's event and control queues are both transient and non-exclusive
                    # by default. Checked every attempt, so a broker reachable only on a later
                    # retry still counts. Must run before start_http_server(): self.app.control
                    # is a cached_property that bakes in control_queue_exclusive at first access.
                    if rabbitmq_requires_exclusive_queues(connection):
                        logger.info(
                            "Detected RabbitMQ >= 4.3, declaring exclusive event and control "
                            "queues"
                        )
                        self.app.conf["event_queue_exclusive"] = True
                        self.app.conf["control_queue_exclusive"] = True

                    if not http_server_started:
                        start_http_server(
                            self.registry,
                            connection,
                            click_params["host"],
                            click_params["port"],
                            self.scrape,
                        )
                        http_server_started = True

                    recv = self.app.events.Receiver(connection, handlers=handlers)  # type: ignore
                    recv.capture(limit=None, timeout=None, wakeup=True)  # type: ignore

                except (KeyboardInterrupt, SystemExit) as ex:
                    raise ex

                except Exception as e:  # pylint: disable=broad-except
                    logger.exception(
                        "celery-exporter exception '{}', retrying in {} seconds.",
                        str(e),
                        self.retry_interval,
                    )
                    if self.retry_interval == 0:
                        raise e

                time.sleep(self.retry_interval)


exception_pattern = re.compile(r"^(\w+)\(")


def reverse_adjust_timestamp(
    ts: float, offset: Optional[int] = None, here: Callable[..., float] = utcoffset
) -> float:
    """Adjust timestamp in reverse of celery, based on provided utcoffset."""
    return ts + ((offset or 0) - here()) * 3600


def get_exception_class_name(exception_name: str):
    m = exception_pattern.match(exception_name)
    if m:
        return m.group(1)
    return "UnknownException"


def get_hostname(name: str) -> str:
    """
    Get hostname from celery's hostname.

    Celery's hostname contains either worker's name or Process ID in it.
    >>> get_hostname("workername@hostname")
    'hostname'
    >>> get_hostname("gen531@hostname")
    'hostname'

    Prometheus suggests it:
    > Do not use labels to store dimensions with high cardinality (many different label values)
    """
    _, hostname = nodesplit(name)
    return hostname


def transform_option_value(value: str):
    """
    Make an attempt to transform option value to appropriate type

    Result type:
        - int - if input contains only digits
        - dict - if input may be correctly decoded from JSON string
        - str - in any other cases
    """
    if value.isnumeric():
        return int(value)
    try:
        return json.loads(value)
    except ValueError:
        return value


def redis_queue_length(connection, queue: str) -> int:
    return connection.default_channel.client.llen(queue)


def rabbitmq_queue_length(connection, queue: str) -> int:
    if queue_info := rabbitmq_queue_info(connection, queue):
        return queue_info.message_count
    return 0


def queue_length(transport, connection, queue: str) -> Optional[int]:
    if transport in ["redis", "rediss", "sentinel"]:
        return redis_queue_length(connection, queue)

    if transport in ["amqp", "amqps", "memory"]:
        return rabbitmq_queue_length(connection, queue)

    return None


def rabbitmq_queue_consumer_count(connection, queue: str) -> int:
    if queue_info := rabbitmq_queue_info(connection, queue):
        return queue_info.consumer_count
    return 0


def rabbitmq_queue_info(connection, queue: str):
    try:
        queue_info = connection.default_channel.queue_declare(queue=queue, passive=True)
        return queue_info
    except ChannelError as ex:
        if "NOT_FOUND" in ex.message:
            logger.debug(f"Queue '{queue}' not found")
            return None
        raise ex


def rabbitmq_requires_exclusive_queues(connection) -> bool:
    """
    RabbitMQ >= 4.3 denies transient non-exclusive queues by default (the deprecated
    transient_nonexcl_queues feature), so celery's event receiver and pidbox reply queues need
    to be declared exclusive on such a broker. Detected from the AMQP handshake's
    server_properties instead of assumed, so older RabbitMQ versions and non-RabbitMQ
    transports (e.g. redis) keep upstream's default (non-exclusive) behavior.
    """
    server_properties = getattr(connection.connection, "server_properties", None) or {}
    if server_properties.get("product") != "RabbitMQ":
        return False
    try:
        major, minor = (int(part) for part in server_properties["version"].split(".")[:2])
    except (KeyError, ValueError):
        return False
    return (major, minor) >= (4, 3)
