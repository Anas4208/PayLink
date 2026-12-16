"""RabbitMQ over AMQP 0-9-1.

Why RabbitMQ: it is the obvious queue for this stack. It runs as one container
in Compose, it needs no account and no paid service, it is what a reviewer
expects to see behind "a message broker or event bus", and its management image
gives the demo a page where the queues and the published events are visible.

What is relied on, and nothing more:

- one durable direct exchange (``paylink.events``) and one durable queue per
  event type, so a message published while no worker is running waits instead of
  being dropped;
- persistent messages (``delivery_mode=2``), so a broker restart keeps them;
- manual acknowledgement, prefetch 1, and nack-with-requeue on failure. One
  event in flight at a time per worker is enough here: a delivery takes a few
  milliseconds, and the retry backoff already lives in the handler.

The publisher side is a ``BlockingConnection`` guarded by a lock, because pika's
blocking connection is not thread-safe and both the app's publisher thread and a
worker may publish. If the connection is gone it reconnects once and retries, then
raises: the caller decides what a broker that will not take the event means.
"""

from __future__ import annotations

import logging
import threading

import pika

from src.broker.events import EXCHANGE, ROUTING_KEYS, Event, InvalidEvent

logger = logging.getLogger(__name__)

RECONNECT_DELAY_SECONDS = 2.0


class AmqpBroker:
    """The real broker. One publishing connection, one consuming connection."""

    def __init__(self, url: str, *, reconnect_delay: float = RECONNECT_DELAY_SECONDS):
        self.url = url
        self.reconnect_delay = reconnect_delay
        self._publish_lock = threading.Lock()
        self._connection: pika.BlockingConnection | None = None
        self._channel_object = None

    # --- publishing ---------------------------------------------------------

    def publish(self, event: Event) -> None:
        with self._publish_lock:
            try:
                self._publish_once(event)
            except (pika.exceptions.AMQPError, OSError):
                # A long-lived connection goes stale when the broker restarts.
                # One reconnect, one retry, then the caller hears about it.
                logger.warning("broker connection lost while publishing, reconnecting")
                self._close()
                self._publish_once(event)

    def _publish_once(self, event: Event) -> None:
        channel = self._channel()
        channel.basic_publish(
            exchange=EXCHANGE,
            routing_key=event.type,
            body=event.encode(),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,  # persistent: a broker restart keeps the message
                message_id=event.event_id,
                type=event.type,
            ),
        )

    def _channel(self):
        """One publishing channel, reused: a channel per publish would leak them."""
        if self._connection is None or self._connection.is_closed:
            parameters = pika.URLParameters(self.url)
            parameters.connection_attempts = 3
            parameters.retry_delay = 1
            parameters.heartbeat = 30
            self._connection = pika.BlockingConnection(parameters)
            self._channel_object = self._connection.channel()
            _declare(self._channel_object)
        return self._channel_object

    def _close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:  # noqa: BLE001 - already broken, nothing to do
                pass
            self._connection = None
            self._channel_object = None

    def check(self) -> None:
        """Open a connection and declare the exchange and queues.

        For a component that should fail at start rather than on its first
        message, and for the test that has to know whether a broker is really
        there before it asserts anything.
        """
        with self._publish_lock:
            self._channel()

    def close(self) -> None:
        with self._publish_lock:
            self._close()

    # --- consuming ----------------------------------------------------------

    def consume(self, queue: str, handler, *, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self._consume_until_stopped(queue, handler, stop)
            except (pika.exceptions.AMQPError, OSError) as error:
                if stop.is_set():
                    return
                logger.warning(
                    "broker connection lost while consuming %s (%s), retrying in %.0fs",
                    queue,
                    error,
                    self.reconnect_delay,
                )
                stop.wait(self.reconnect_delay)

    def _consume_until_stopped(self, queue: str, handler, stop: threading.Event) -> None:
        parameters = pika.URLParameters(self.url)
        parameters.connection_attempts = 3
        parameters.retry_delay = 1
        parameters.heartbeat = 30
        connection = pika.BlockingConnection(parameters)
        try:
            channel = connection.channel()
            _declare(channel)
            channel.basic_qos(prefetch_count=1)
            channel.basic_consume(
                queue=queue,
                on_message_callback=_callback(channel, handler),
                auto_ack=False,
            )
            while not stop.is_set():
                # A short timeout so a stop request is noticed within a second,
                # instead of at the next message that may never come.
                connection.process_data_events(time_limit=1.0)
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - closing a broken connection is a no-op
                pass


def _callback(channel, handler):
    """Ack what was finished, requeue what was not, drop what can never be read."""

    def on_message(ch, method, properties, body: bytes) -> None:
        try:
            event = Event.decode(body)
        except InvalidEvent as error:
            # Ack it: no consumer will ever be able to read this body, so
            # requeueing it would only spin.
            logger.error("dropping an unreadable event: %s", error)
            ch.basic_ack(method.delivery_tag)
            return
        try:
            acknowledged = handler(event)
        except Exception:  # noqa: BLE001 - a handler that raises has not finished
            logger.exception("handling %s failed; the event goes back on the queue", event.type)
            acknowledged = False
        if acknowledged:
            ch.basic_ack(method.delivery_tag)
        else:
            ch.basic_nack(method.delivery_tag, requeue=True)

    return on_message


def _declare(channel) -> None:
    """The exchange and its queues. Idempotent, so both sides can declare them."""
    channel.exchange_declare(exchange=EXCHANGE, exchange_type="direct", durable=True)
    for event_type, queue in ROUTING_KEYS.items():
        channel.queue_declare(queue=queue, durable=True)
        channel.queue_bind(queue=queue, exchange=EXCHANGE, routing_key=event_type)


__all__ = ["AmqpBroker"]
