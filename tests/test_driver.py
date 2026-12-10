"""Fixture-sequence tests for the full/empty pure state
machine, and for timestamp-command validation -- no MQTT broker or ADC.

Prior art: tests/test_calibration.py (fixture input, pure function, no I/O).
"""

import json
from datetime import datetime, timedelta

from driver_tank.calibration import Calibration
from driver_tank.config import TankConfig
from driver_tank.publisher import INFO_TOPIC
from driver_tank.driver import (
    FullEmptyState,
    TankState,
    _compute_full_empty_state,
    _compute_volume_since_latch,
    _handle_timestamp_set_command,
    _migrate_timestamp_field,
    _normalize_timestamp_str,
)


def make_tank(
    *,
    capacity_l: float = 100.0,
    full_threshold_pct: float = 99.0,
    empty_threshold_pct: float = 1.0,
    alarm_delay_s: float = 0.0,
) -> TankConfig:
    return TankConfig(
        id="fresh",
        name="Fresh Water Tank",
        channel=0,
        fluid_type="fresh_water",
        capacity_l=capacity_l,
        update_interval_ms=3000,
        calibration=Calibration(
            fixed_resistor=220, reference_voltage=3.3, sensor_min=0.0, sensor_max=190.0
        ),
        alarm_direction=None,
        alarm_threshold=None,
        alarm_restore=None,
        alarm_delay_s=alarm_delay_s,
        temp_channel=None,
        temp_conversion=None,
        full_threshold_pct=full_threshold_pct,
        empty_threshold_pct=empty_threshold_pct,
    )


# --- _compute_full_empty_state --------------------------------------------


def _assert_is_recent_local_timestamp(value: str) -> None:
    """The committed value is a full ISO-8601 timestamp with a local UTC
    offset, close to real wall-clock "now" (volume-timestamp-telemetry
    ticket 01 -- committed via datetime.now().astimezone(), not derived
    from the synthetic `now` float the tests pass in)."""
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert abs(parsed - datetime.now().astimezone()) < timedelta(seconds=5)


def test_sustained_crossing_into_full_band_commits_once():
    tank = make_tank(full_threshold_pct=99.0, alarm_delay_s=5.0)
    state = FullEmptyState()
    # Enter the band: starts the timer, no commit yet.
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=0.0, full_empty_state=state)
    assert full is None
    assert state.full_delay_start == 0.0
    assert state.full_latched is False
    # Delay elapses while still in band: commits.
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=5.0, full_empty_state=state)
    _assert_is_recent_local_timestamp(full)
    assert state.full_latched is True


def test_retreat_before_delay_cancels_pending_commit():
    tank = make_tank(full_threshold_pct=99.0, alarm_delay_s=5.0)
    state = FullEmptyState()
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=0.0, full_empty_state=state)
    assert full is None
    # Retreat out of band before the delay elapses.
    full, empty, state = _compute_full_empty_state(tank, 90.0, now=2.0, full_empty_state=state)
    assert full is None
    assert state.full_delay_start is None
    assert state.full_latched is False
    # Even past the original delay window, no commit happens because the timer was cancelled.
    full, empty, state = _compute_full_empty_state(tank, 90.0, now=10.0, full_empty_state=state)
    assert full is None


def test_staying_latched_does_not_recommit():
    tank = make_tank(full_threshold_pct=99.0, alarm_delay_s=0.0)
    state = FullEmptyState()
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=0.0, full_empty_state=state)
    assert full is not None
    assert state.full_latched is True
    # Repeated in-band reads: no re-commit.
    full, empty, state = _compute_full_empty_state(tank, 99.9, now=1.0, full_empty_state=state)
    assert full is None
    full, empty, state = _compute_full_empty_state(tank, 100.0, now=2.0, full_empty_state=state)
    assert full is None


def test_leaving_and_reentering_band_rearms_and_can_commit_again():
    tank = make_tank(full_threshold_pct=99.0, alarm_delay_s=0.0)
    state = FullEmptyState()
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=0.0, full_empty_state=state)
    assert full is not None
    # Leave the band: re-arms.
    full, empty, state = _compute_full_empty_state(tank, 90.0, now=1.0, full_empty_state=state)
    assert full is None
    assert state.full_latched is False
    # Re-enter: commits again.
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=2.0, full_empty_state=state)
    assert full is not None


def test_zero_delay_commits_immediately_on_crossing():
    tank = make_tank(empty_threshold_pct=1.0, alarm_delay_s=0.0)
    state = FullEmptyState()
    full, empty, state = _compute_full_empty_state(tank, 0.5, now=0.0, full_empty_state=state)
    assert empty is not None
    assert state.empty_latched is True


def test_full_and_empty_latches_are_independent():
    tank = make_tank(full_threshold_pct=99.0, empty_threshold_pct=1.0, alarm_delay_s=0.0)
    state = FullEmptyState()
    full, empty, state = _compute_full_empty_state(tank, 99.5, now=0.0, full_empty_state=state)
    assert full is not None
    assert empty is None
    assert state.empty_latched is False


# --- timestamp validation / command handling -------------------------------


def test_normalize_timestamp_str_accepts_full_timestamp():
    value = "2020-01-01T10:00:00-05:00"
    assert _normalize_timestamp_str(value) == value


def test_normalize_timestamp_str_accepts_bare_date_and_normalizes_to_local_midnight():
    normalized = _normalize_timestamp_str("2020-01-01")
    parsed = datetime.fromisoformat(normalized)
    assert parsed.tzinfo is not None
    assert (parsed.year, parsed.month, parsed.day) == (2020, 1, 1)
    assert (parsed.hour, parsed.minute, parsed.second) == (0, 0, 0)


def test_normalize_timestamp_str_rejects_malformed_string():
    assert _normalize_timestamp_str("not-a-date") is None
    assert _normalize_timestamp_str("2020/01/01") is None


def test_normalize_timestamp_str_rejects_future_value():
    future_year = datetime.now().year + 5
    assert _normalize_timestamp_str(f"{future_year}-01-01") is None
    assert _normalize_timestamp_str(f"{future_year}-01-01T00:00:00+00:00") is None


class _FakePublisher:
    def __init__(self):
        self.published: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, payload))


def test_handle_timestamp_set_command_rejects_malformed_value(monkeypatch, tmp_path):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    tank = make_tank()
    tank_state = TankState()
    publisher = _FakePublisher()
    _handle_timestamp_set_command(
        publisher, tank, tank_state, "last_full_at", json.dumps("not-a-date")
    )
    assert publisher.published == []
    assert tank_state.last_full_at is None


def test_handle_timestamp_set_command_rejects_future_value(monkeypatch, tmp_path):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    future_year = datetime.now().year + 5
    tank = make_tank()
    tank_state = TankState()
    publisher = _FakePublisher()
    _handle_timestamp_set_command(
        publisher, tank, tank_state, "last_empty_at", json.dumps(f"{future_year}-01-01")
    )
    assert publisher.published == []
    assert tank_state.last_empty_at is None


def test_handle_timestamp_set_command_accepts_bare_date_and_persists_normalized(
    monkeypatch, tmp_path
):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    tank = make_tank()
    tank_state = TankState()
    publisher = _FakePublisher()
    _handle_timestamp_set_command(
        publisher, tank, tank_state, "last_full_at", json.dumps("2020-06-15")
    )
    parsed = datetime.fromisoformat(tank_state.last_full_at)
    assert (parsed.year, parsed.month, parsed.day) == (2020, 6, 15)
    assert parsed.tzinfo is not None
    assert publisher.published == [
        ("renewvan/entity/tank/fresh/last_full_at", json.dumps(tank_state.last_full_at))
    ]
    # Single round-trip persistence check (not exhaustive file-format testing).
    assert driver_mod._load_state_field("fresh", "last_full_at") == tank_state.last_full_at


def test_handle_timestamp_set_command_accepts_full_timestamp(monkeypatch, tmp_path):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    tank = make_tank()
    tank_state = TankState()
    publisher = _FakePublisher()
    value = "2020-06-15T08:30:00-04:00"
    _handle_timestamp_set_command(publisher, tank, tank_state, "last_empty_at", json.dumps(value))
    assert tank_state.last_empty_at == value
    assert publisher.published == [("renewvan/entity/tank/fresh/last_empty_at", json.dumps(value))]


# --- state-file upgrade path (_migrate_timestamp_field) -------------------


def test_migrate_timestamp_field_upgrades_legacy_bare_date_in_place(monkeypatch, tmp_path):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    state_file = tmp_path / "fresh.json"
    state_file.write_text(json.dumps({"last_full_date": "2020-06-15"}))

    result = _migrate_timestamp_field("fresh", "last_full_at")

    parsed = datetime.fromisoformat(result)
    assert (parsed.year, parsed.month, parsed.day) == (2020, 6, 15)
    assert parsed.tzinfo is not None

    on_disk = json.loads(state_file.read_text())
    assert on_disk["last_full_at"] == result
    assert "last_full_date" not in on_disk


def test_migrate_timestamp_field_reads_new_key_directly_when_already_upgraded(
    monkeypatch, tmp_path
):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    state_file = tmp_path / "fresh.json"
    value = "2021-03-01T09:00:00-05:00"
    state_file.write_text(json.dumps({"last_full_at": value}))

    assert _migrate_timestamp_field("fresh", "last_full_at") == value


def test_migrate_timestamp_field_returns_none_when_no_state_file(tmp_path, monkeypatch):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    assert _migrate_timestamp_field("fresh", "last_full_at") is None


# --- _compute_volume_since_latch -------------------------------------------


def test_volume_since_latch_is_zero_at_the_commit_level():
    tank = make_tank(capacity_l=100.0)
    full, empty = _compute_volume_since_latch(
        tank, level_pct=99.5, level_pct_at_full_commit=99.5, level_pct_at_empty_commit=None
    )
    assert full == 0.0
    assert empty == 0.0


def test_volume_since_latch_computes_net_delta_from_full_commit():
    tank = make_tank(capacity_l=100.0)
    # Drained 20 points off a full commit at 99.5 -> 20% of 100L = 20L.
    full, empty = _compute_volume_since_latch(
        tank, level_pct=79.5, level_pct_at_full_commit=99.5, level_pct_at_empty_commit=None
    )
    assert full == 20.0
    assert empty == 0.0


def test_volume_since_latch_computes_net_delta_from_empty_commit():
    tank = make_tank(capacity_l=100.0)
    # Filled 15 points up from an empty commit at 0.5 -> 15% of 100L = 15L.
    full, empty = _compute_volume_since_latch(
        tank, level_pct=15.5, level_pct_at_full_commit=None, level_pct_at_empty_commit=0.5
    )
    assert full == 0.0
    assert empty == 15.0


def test_volume_since_latch_partial_top_off_shrinks_the_figure():
    tank = make_tank(capacity_l=100.0)
    # Drained to 70L used, then topped off back up to 10L used off the same
    # full-commit anchor -- shrinks, no separate reset-on-refill bookkeeping.
    drained, _ = _compute_volume_since_latch(
        tank, level_pct=30.0, level_pct_at_full_commit=100.0, level_pct_at_empty_commit=None
    )
    topped_off, _ = _compute_volume_since_latch(
        tank, level_pct=90.0, level_pct_at_full_commit=100.0, level_pct_at_empty_commit=None
    )
    assert drained == 70.0
    assert topped_off == 10.0
    assert topped_off < drained


def test_volume_since_latch_is_zero_with_no_anchor_yet():
    tank = make_tank(capacity_l=100.0)
    # Covers both "never yet full/empty" and the upgrade case (a state file
    # with last_full_at but no level_pct_at_full_commit).
    full, empty = _compute_volume_since_latch(
        tank, level_pct=55.0, level_pct_at_full_commit=None, level_pct_at_empty_commit=None
    )
    assert (full, empty) == (0.0, 0.0)


# --- volume-since-latch restart durability (read_and_publish integration) -


class _FakeADC:
    def __init__(self, voltage: float):
        self.voltage = voltage

    def read_voltage(self, channel: int, pga) -> float:
        return self.voltage


def test_volume_since_full_l_survives_a_restart(monkeypatch, tmp_path):
    """A fresh TankState seeded with a persisted level_pct_at_full_commit/
    last_full_at pair (simulating a restart) reproduces the same
    volume_since_full_l a live process would have shown pre-restart --
    the anchor is identity data (persisted), not process-lifetime state."""
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    tank = make_tank(capacity_l=100.0)

    # Pre-restart: a tank that committed full at level_pct=99.5, then drained.
    pre_restart_state = TankState(
        last_full_at="2020-06-15T00:00:00-04:00",
        level_pct_at_full_commit=99.5,
    )
    pre_restart_volume, _ = _compute_volume_since_latch(
        tank,
        level_pct=70.0,
        level_pct_at_full_commit=pre_restart_state.level_pct_at_full_commit,
        level_pct_at_empty_commit=None,
    )

    # Simulate the restart: state/<tank_id>.json holds the persisted anchor,
    # a fresh TankState is constructed and loaded the way run() does.
    driver_mod._save_state_field("fresh", "last_full_at", "2020-06-15T00:00:00-04:00")
    driver_mod._save_state_field("fresh", "level_pct_at_full_commit", 99.5)
    post_restart_state = TankState()
    post_restart_state.last_full_at = driver_mod._migrate_timestamp_field("fresh", "last_full_at")
    post_restart_state.level_pct_at_full_commit = driver_mod._load_state_field(
        "fresh", "level_pct_at_full_commit"
    )

    publisher = _FakePublisher()
    adc = _FakeADC(voltage=0.0)  # irrelevant: Calibration.read is stubbed below
    from driver_tank.calibration import Calibration, Status

    monkeypatch.setattr(Calibration, "read", lambda self, voltage: (70.0, Status.OK))
    driver_mod.read_and_publish(publisher, adc, tank, post_restart_state, now=0.0)

    published = dict(publisher.published)
    post_restart_volume = json.loads(published["renewvan/entity/tank/fresh/volume_since_full_l"])
    assert post_restart_volume == round(pre_restart_volume, 2)


def test_volume_since_full_l_is_zero_when_upgrading_without_an_anchor(monkeypatch, tmp_path):
    """A state file with last_full_at but no level_pct_at_full_commit (an
    install upgrading from before this feature existed) publishes 0 until
    the next latch commit re-establishes both keys together."""
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    tank = make_tank(capacity_l=100.0, full_threshold_pct=99.0)

    driver_mod._save_state_field("fresh", "last_full_at", "2020-06-15T00:00:00-04:00")
    tank_state = TankState()
    tank_state.last_full_at = driver_mod._migrate_timestamp_field("fresh", "last_full_at")
    tank_state.level_pct_at_full_commit = driver_mod._load_state_field(
        "fresh", "level_pct_at_full_commit"
    )
    assert tank_state.level_pct_at_full_commit is None

    publisher = _FakePublisher()
    adc = _FakeADC(voltage=0.0)  # irrelevant: Calibration.read is stubbed below
    from driver_tank.calibration import Calibration, Status

    monkeypatch.setattr(Calibration, "read", lambda self, voltage: (70.0, Status.OK))
    driver_mod.read_and_publish(publisher, adc, tank, tank_state, now=0.0)

    published = dict(publisher.published)
    assert json.loads(published["renewvan/entity/tank/fresh/volume_since_full_l"]) == 0.0


# --- temperature publish/skip (ntc-temperature-sensor effort) -------------


class _ChannelADC:
    """Fake ADS1115 returning a per-channel voltage (level + NTC divider)."""

    def __init__(self, voltages: dict[int, float]):
        self.voltages = voltages

    def read_voltage(self, channel: int, pga) -> float:
        return self.voltages[channel]


def _temp_reading_tank() -> TankConfig:
    from dataclasses import replace

    from driver_tank.temperature import NTCConversion

    return replace(
        make_tank(),
        temp_channel=2,
        temp_conversion=NTCConversion(
            nominal_ohm=10000.0,
            beta=3950.0,
            fixed_resistor_ohm=10000.0,
            thermistor_low_side=True,
            reference_voltage=3.3,
        ),
    )


def _read_with_temp(monkeypatch, adc) -> dict:
    import driver_tank.driver as driver_mod
    from driver_tank.calibration import Calibration, Status

    monkeypatch.setattr(Calibration, "read", lambda self, voltage: (70.0, Status.OK))
    publisher = _FakePublisher()
    driver_mod.read_and_publish(publisher, adc, _temp_reading_tank(), TankState(), now=0.0)
    return dict(publisher.published)


def test_temperature_c_published_from_ntc_divider(monkeypatch):
    # Level sender on A0 (stubbed); NTC divider on A2 at mid-rail = 25.0 C.
    published = _read_with_temp(monkeypatch, _ChannelADC({0: 0.0, 2: 1.65}))
    assert json.loads(published["renewvan/entity/tank/fresh/temperature_c"]) == 25.0


def test_open_ntc_skips_temperature_publish_but_not_level(monkeypatch):
    # Tap pegged at the rail = open thermistor: warn + skip temperature_c,
    # every other live field still publishes.
    published = _read_with_temp(monkeypatch, _ChannelADC({0: 0.0, 2: 3.3}))
    assert "renewvan/entity/tank/fresh/temperature_c" not in published
    assert "renewvan/entity/tank/fresh/level_pct" in published
    assert "renewvan/entity/tank/fresh/status" in published


def test_unconfigured_temp_channel_publishes_nothing_temperature(monkeypatch):
    import driver_tank.driver as driver_mod
    from driver_tank.calibration import Calibration, Status

    monkeypatch.setattr(Calibration, "read", lambda self, voltage: (70.0, Status.OK))
    publisher = _FakePublisher()
    driver_mod.read_and_publish(publisher, _FakeADC(0.0), make_tank(), TankState(), now=0.0)
    assert "renewvan/entity/tank/fresh/temperature_c" not in dict(publisher.published)


def test_run_stamps_driver_version_env_into_published_info(monkeypatch) -> None:
    import driver_tank.driver as driver
    from driver_tank.config import load_config

    config = load_config()
    captured: dict[str, str] = {}

    class StopRun(Exception):
        pass

    class SpyPublisher:
        def __init__(self, mqtt_config, info: str) -> None:
            captured["info"] = info

        def connect(self) -> None:
            raise StopRun

        def disconnect(self) -> None: ...

    monkeypatch.setattr(driver, "Publisher", SpyPublisher)
    monkeypatch.setattr(driver, "read_board_serial", lambda: None)

    for env, expected in (("v4.5.6", "v4.5.6"), (None, "dev")):
        if env is None:
            monkeypatch.delenv("DRIVER_VERSION", raising=False)
        else:
            monkeypatch.setenv("DRIVER_VERSION", env)
        try:
            driver.run(config)
        except StopRun:
            pass
        assert json.loads(captured["info"])["version"] == expected


def test_run_subscribes_timestamp_set_commands_under_the_entity_kind(monkeypatch, tmp_path):
    import driver_tank.driver as driver
    from driver_tank.config import load_config

    topics: list[str] = []

    class StopRun(Exception):
        pass

    class SpyPublisher(_FakePublisher):
        def __init__(self, mqtt_config, info: str) -> None:
            super().__init__()

        def connect(self) -> None: ...
        def disconnect(self) -> None: ...

        def subscribe(self, topic: str, callback) -> None:
            topics.append(topic)

    class StubADC(_FakeADC):
        def __init__(self, **_kw) -> None:
            super().__init__(0.0)

        def close(self) -> None: ...

    def stop(_seconds: float) -> None:
        raise StopRun

    monkeypatch.setattr(driver, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(driver, "Publisher", SpyPublisher)
    monkeypatch.setattr(driver, "ADS1115", StubADC)
    monkeypatch.setattr(driver, "read_board_serial", lambda: None)
    monkeypatch.setattr(driver.time, "sleep", stop)
    try:
        driver.run(load_config())
    except StopRun:
        pass

    assert topics == [
        f"renewvan/entity/tank/{tank_id}/{field}/set"
        for tank_id in ("fresh", "grey")
        for field in ("last_inspected_at", "last_full_at", "last_empty_at")
    ]


# --- driver attribution (renewvan/entity/tank/<id>/driver) ------------------------


def test_publish_identity_names_the_owning_driver_for_every_tank():
    import driver_tank.driver as driver_mod
    from dataclasses import replace

    publisher = _FakePublisher()
    for tank_id in ("fresh", "grey"):
        driver_mod.publish_identity(publisher, replace(make_tank(), id=tank_id), TankState())

    published = dict(publisher.published)
    assert json.loads(published["renewvan/entity/tank/fresh/driver"]) == "tank"
    assert json.loads(published["renewvan/entity/tank/grey/driver"]) == "tank"
    # Tank has no `name` property on the wire; only `driver` is added.
    assert "renewvan/entity/tank/fresh/name" not in published


def test_driver_key_matches_manifest_and_info_topic():
    import driver_tank.driver as driver_mod
    from pathlib import Path

    manifest = json.loads((Path(driver_mod.__file__).parent.parent / "manifest.json").read_text())
    assert manifest["driver"] == driver_mod.DRIVER_KEY
    assert INFO_TOPIC == f"renewvan/driver/{driver_mod.DRIVER_KEY}/info"


# --- Level probes: Stepped level (hub ADR 0033) ------------------------------


class _ExcitationSpy:
    def __init__(self, events: list[str]):
        self.events = events

    def on(self) -> None:
        self.events.append("on")

    def off(self) -> None:
        self.events.append("off")


class _LoggingADC:
    def __init__(self, voltages: dict[int, float], events: list[str]):
        self.voltages = voltages
        self.events = events

    def read_voltage(self, channel: int, pga) -> float:
        self.events.append(f"read{channel}")
        return self.voltages[channel]


_DRY_V = 3.3
_WET_V = 0.58  # ~10 kohm against 47 kohm at 3.3 V


def make_probe_tank(*marks: float, alarm: bool = False, empty_threshold_pct: float = 1.0):
    from dataclasses import replace

    from driver_tank.probes import LevelProbes, Probe

    probes = LevelProbes(
        probes=tuple(Probe(channel=i, mark_pct=m) for i, m in enumerate(marks)),
        fixed_resistor=47_000.0,
        reference_voltage=3.3,
        wet_max_ohm=100_000.0,
        dry_min_ohm=150_000.0,
    )
    tank = replace(
        make_tank(capacity_l=70.0, empty_threshold_pct=empty_threshold_pct),
        id="grey",
        channel=None,
        calibration=None,
        level_probes=probes,
    )
    if alarm:
        tank = replace(tank, alarm_direction="high", alarm_threshold=90.0, alarm_restore=80.0)
    return tank


def _probe_read(monkeypatch, tmp_path, tank, voltages, tank_state=None, excitation=None):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    publisher = _FakePublisher()
    tank_state = tank_state or TankState()
    events: list[str] = []
    driver_mod.read_and_publish(
        publisher, _LoggingADC(voltages, events), tank, tank_state, now=0.0, excitation=excitation
    )
    return {t: json.loads(p) for t, p in publisher.published}, tank_state


def test_probe_tank_publishes_mark_of_highest_wet_probe(monkeypatch, tmp_path):
    tank = make_probe_tank(33, 66, 100)
    pub, _ = _probe_read(monkeypatch, tmp_path, tank, {0: _WET_V, 1: _WET_V, 2: _DRY_V})
    assert pub["renewvan/entity/tank/grey/level_pct"] == 66.0
    assert pub["renewvan/entity/tank/grey/status"] == "ok"


def test_probe_tank_all_dry_is_zero_and_ok(monkeypatch, tmp_path):
    pub, _ = _probe_read(monkeypatch, tmp_path, make_probe_tank(100), {0: _DRY_V})
    assert pub["renewvan/entity/tank/grey/level_pct"] == 0.0
    assert pub["renewvan/entity/tank/grey/status"] == "ok"


def test_inconsistent_probes_stay_ok(monkeypatch, tmp_path):
    tank = make_probe_tank(33, 66)
    pub, _ = _probe_read(monkeypatch, tmp_path, tank, {0: _DRY_V, 1: _WET_V})
    assert pub["renewvan/entity/tank/grey/status"] == "ok"
    assert pub["renewvan/entity/tank/grey/level_pct"] == 66.0


def test_probe_tank_high_alarm_trips_when_full_probe_wet(monkeypatch, tmp_path):
    pub, _ = _probe_read(monkeypatch, tmp_path, make_probe_tank(100, alarm=True), {0: _WET_V})
    assert pub["renewvan/entity/tank/grey/alarm_state"] == "alarm"


def test_probe_tank_volumes_are_always_zero(monkeypatch, tmp_path):
    tank = make_probe_tank(100)
    state = TankState(level_pct_at_full_commit=100.0, level_pct_at_empty_commit=0.0)
    pub, _ = _probe_read(monkeypatch, tmp_path, tank, {0: _DRY_V}, tank_state=state)
    assert pub["renewvan/entity/tank/grey/volume_since_full_l"] == 0.0
    assert pub["renewvan/entity/tank/grey/volume_since_empty_l"] == 0.0


def test_probe_tank_full_latch_commits_when_full_probe_wet(monkeypatch, tmp_path):
    pub, state = _probe_read(monkeypatch, tmp_path, make_probe_tank(100), {0: _WET_V})
    assert "renewvan/entity/tank/grey/last_full_at" in pub
    assert state.last_full_at is not None


def test_probe_tank_never_latches_empty_without_a_probe_at_the_empty_mark(monkeypatch, tmp_path):
    pub, state = _probe_read(monkeypatch, tmp_path, make_probe_tank(100), {0: _DRY_V})
    assert "renewvan/entity/tank/grey/last_empty_at" not in pub
    assert state.last_empty_at is None


def test_probe_tank_latches_empty_when_lowest_probe_is_at_the_empty_mark(monkeypatch, tmp_path):
    tank = make_probe_tank(5, 100, empty_threshold_pct=5.0)
    pub, _ = _probe_read(monkeypatch, tmp_path, tank, {0: _DRY_V, 1: _DRY_V})
    assert "renewvan/entity/tank/grey/last_empty_at" in pub


def test_probe_wet_state_is_remembered_for_hysteresis(monkeypatch, tmp_path):
    tank = make_probe_tank(100)
    between = 3.3 * 120_000 / (120_000 + 47_000)  # above wet_max, below dry_min
    state = TankState(probe_wet=[True])
    pub, state = _probe_read(monkeypatch, tmp_path, tank, {0: between}, tank_state=state)
    assert pub["renewvan/entity/tank/grey/level_pct"] == 100.0
    assert state.probe_wet == [True]


def test_excitation_is_on_only_while_probes_are_read(monkeypatch, tmp_path):
    import driver_tank.driver as driver_mod

    monkeypatch.setattr(driver_mod, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(driver_mod.time, "sleep", lambda s: None)
    events: list[str] = []
    driver_mod.read_and_publish(
        _FakePublisher(),
        _LoggingADC({0: _WET_V, 1: _DRY_V}, events),
        make_probe_tank(50, 100),
        TankState(),
        now=0.0,
        excitation=_ExcitationSpy(events),
    )
    assert events == ["on", "read0", "read1", "off"]


def test_publish_identity_publishes_level_marks_for_probe_tank():
    import driver_tank.driver as driver_mod

    publisher = _FakePublisher()
    driver_mod.publish_identity(publisher, make_probe_tank(33, 66, 100), TankState())
    published = dict(publisher.published)
    assert json.loads(published["renewvan/entity/tank/grey/level_marks_pct"]) == [33.0, 66.0, 100.0]


def test_publish_identity_omits_level_marks_for_sender_tank():
    import driver_tank.driver as driver_mod

    publisher = _FakePublisher()
    driver_mod.publish_identity(publisher, make_tank(), TankState())
    assert "renewvan/entity/tank/fresh/level_marks_pct" not in dict(publisher.published)
