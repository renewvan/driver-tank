"""Persistent MQTT connection with LWT and a retained-topic publish helper.

Per hub docs/authoring-a-driver.md: connect with retry/backoff, an
LWT on a status topic so downstream consumers can detect a dead driver,
and a long-lived connection (this driver is the source of truth, not a
re-publisher).

Ticket 06: Added subscription support for command topics (last_inspected_at/set).
"""

from __future__ import annotations

import logging
import time
from typing import Callable

import paho.mqtt.client as mqtt

from driver_tank.config import MqttConfig

logger = logging.getLogger(__name__)

# An unchanged value is resent this often, so history keeps a point and a lost message heals.
HEARTBEAT_S = 300.0

HEALTH_TOPIC = "renewvan/driver/tank/health"
INFO_TOPIC = "renewvan/driver/tank/info"


class Publisher:
    def __init__(self, config: MqttConfig, info: str) -> None:
        self._config = config
        self._info = info
        self._client = mqtt.Client(client_id=config.client_id, clean_session=False)
        if config.username:
            self._client.username_pw_set(config.username, config.password)
        self._client.will_set(HEALTH_TOPIC, payload="offline", qos=1, retain=True)
        self._client.reconnect_delay_set(
            min_delay=config.reconnect_min_delay, max_delay=config.reconnect_max_delay
        )
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._subscriptions: dict[str, Callable[[str], None]] = {}
        self._sent: dict[str, tuple[str, float]] = {}  # topic -> (payload, monotonic sent-at)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        if rc == 0:
            self._sent.clear()  # a new connection resends every value once
            logger.info("Connected to MQTT broker %s:%s", self._config.host, self._config.port)
            # Info first, then online: a consumer that sees online always finds info
            # retained. Never cleared on offline or by the will ("last seen vX").
            client.publish(INFO_TOPIC, payload=self._info, qos=1, retain=True)
            client.publish(HEALTH_TOPIC, payload="online", qos=1, retain=True)
            # Re-subscribe to all topics after reconnect
            for topic in self._subscriptions:
                client.subscribe(topic, qos=1)
        else:
            logger.error("MQTT connect failed with rc=%s", rc)

    def _on_disconnect(self, client, userdata, rc):  # noqa: ANN001
        if rc != 0:
            logger.warning("Unexpected MQTT disconnect (rc=%s); paho will auto-reconnect", rc)

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        """Handle incoming MQTT messages for subscribed topics."""
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="replace")
        if topic in self._subscriptions:
            try:
                self._subscriptions[topic](payload)
            except Exception:
                logger.exception(f"Error handling message on topic {topic}")
        else:
            logger.debug(f"Ignoring message on unsubscribed topic {topic}")

    def connect(self) -> None:
        self._client.connect(self._config.host, self._config.port)
        self._client.loop_start()

    def publish(self, topic: str, payload: str) -> None:
        """Publish a retained value, skipping one the bus already holds (resent every
        HEARTBEAT_S): most readings repeat, and every message costs the mobile uplink."""
        now = time.monotonic()
        last = self._sent.get(topic)
        if last is not None and last[0] == payload and now - last[1] < HEARTBEAT_S:
            return
        self._sent[topic] = (payload, now)
        self._client.publish(topic, payload=payload, qos=1, retain=True)

    def subscribe(self, topic: str, callback: Callable[[str], None]) -> None:
        """Subscribe to a topic and call callback with the payload (ticket 06).

        Args:
            topic: MQTT topic to subscribe to
            callback: Function to call with payload string when message arrives
        """
        self._subscriptions[topic] = callback
        self._client.subscribe(topic, qos=1)
        logger.info(f"Subscribed to {topic}")

    def disconnect(self) -> None:
        self._client.publish(HEALTH_TOPIC, payload="offline", qos=1, retain=True)
        self._client.loop_stop()
        self._client.disconnect()
