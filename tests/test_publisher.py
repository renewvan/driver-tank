import pytest

import driver_tank.publisher as publisher_module
from driver_tank.config import load_config
from driver_tank.publisher import HEALTH_TOPIC, INFO_TOPIC, Publisher

INFO = '{"driver": "tank", "version": "v1"}'


class FakeClient:
    """Records what the broker would receive, in order."""

    def __init__(self, *args, **kwargs) -> None:
        self.published: list[tuple[str, str, bool]] = []
        self.will: tuple[str, str, bool] | None = None

    def username_pw_set(self, *args) -> None: ...
    def reconnect_delay_set(self, **kwargs) -> None: ...
    def subscribe(self, *args, **kwargs) -> None: ...
    def loop_stop(self) -> None: ...
    def disconnect(self) -> None: ...

    def will_set(self, topic, payload, qos, retain) -> None:
        self.will = (topic, payload, retain)

    def publish(self, topic, payload, qos, retain) -> None:
        self.published.append((topic, payload, retain))


@pytest.fixture
def publisher(monkeypatch) -> Publisher:
    monkeypatch.setattr(publisher_module.mqtt, "Client", FakeClient)
    return Publisher(load_config().mqtt, info=INFO)


def connect(publisher: Publisher) -> FakeClient:
    client = publisher._client
    publisher._on_connect(client, None, {}, 0)
    return client


def test_info_is_published_retained_immediately_before_online(publisher: Publisher) -> None:
    client = connect(publisher)
    assert client.published == [(INFO_TOPIC, INFO, True), (HEALTH_TOPIC, "online", True)]


def test_info_is_published_again_on_every_reconnect(publisher: Publisher) -> None:
    client = connect(publisher)
    client.published.clear()
    connect(publisher)
    assert client.published == [(INFO_TOPIC, INFO, True), (HEALTH_TOPIC, "online", True)]


def test_failed_connect_publishes_nothing(publisher: Publisher) -> None:
    client = publisher._client
    publisher._on_connect(client, None, {}, 5)
    assert client.published == []


def test_info_is_never_cleared_when_the_driver_goes_offline(publisher: Publisher) -> None:
    client = connect(publisher)
    client.published.clear()
    publisher.disconnect()
    assert client.published == [(HEALTH_TOPIC, "offline", True)]
    # the broker publishes the last will on an unclean death: offline on health only
    assert client.will == (HEALTH_TOPIC, "offline", True)


def test_an_unchanged_value_is_skipped_until_the_heartbeat_or_a_reconnect(
    publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(publisher_module.time, "monotonic", lambda: now[0])
    topic = "renewvan/x/1/value"
    for value in ("1", "1", "1", "2"):
        publisher.publish(topic, value)
    now[0] = publisher_module.HEARTBEAT_S
    publisher.publish(topic, "2")
    connect(publisher)
    publisher.publish(topic, "2")

    sent = [payload for t, payload, _ in publisher._client.published if t == topic]
    assert sent == ["1", "2", "2", "2"]


def test_info_and_health_live_under_the_driver_kind() -> None:
    assert INFO_TOPIC == "renewvan/driver/tank/info"
    assert HEALTH_TOPIC == "renewvan/driver/tank/health"
