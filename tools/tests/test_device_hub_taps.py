from __future__ import annotations

import pytest

from tools.acceptance.mac import device_hub_taps


def test_compare_uses_monotonic_spacing_not_wall_clock_spacing():
    result = device_hub_taps.compare(
        cadence=250,
        taps=3,
        offsets=[0, 250, 500],
        received={"epoch_ms": [1000, 2250, 2320], "uptime_ms": [5000, 5250, 5500],
                  "touch_uptime_ms": [4999, 5249, 5499]},
    )

    assert result["every_tap_arrived"] is True
    assert result["cadence_held"] is True
    assert result["cadence_evaluable"] is True
    assert result["app_spacing_ms"] == [250, 250]
    assert result["worst_cadence_drift_ms"] == 0


def test_compare_reports_the_touchs_own_times_beside_the_handlers():
    """A busy app delays its handler and not the touch: both are reported, so bunched
    receipt can be told from late delivery. The handler's spacing is what is judged."""
    result = device_hub_taps.compare(
        cadence=250, taps=3, offsets=[0, 250, 500],
        received={
            "epoch_ms": [3000, 3250, 3500],
            "uptime_ms": [7000, 7250, 7500],
            "touch_uptime_ms": [6999, 7249, 7480],
        },
    )

    assert result["every_tap_arrived"] is True and result["cadence_held"] is True
    assert result["app_spacing_ms"] == [250, 250]
    assert result["touch_spacing_ms"] == [250, 231]
    assert result["handler_delay_ms"] == [1, 1, 20]


def test_compare_rejects_evidence_without_monotonic_timestamps():
    with pytest.raises(ValueError, match="uptime_ms"):
        device_hub_taps.compare(
            cadence=250, taps=2, offsets=[0, 250], received={"epoch_ms": [1000, 1250]}
        )


def test_compare_requires_equal_timestamp_stream_lengths():
    with pytest.raises(ValueError, match="equal lengths"):
        device_hub_taps.compare(
            cadence=250,
            taps=2,
            offsets=[0, 250],
            received={"epoch_ms": [1000], "uptime_ms": [5000, 5250]},
        )


@pytest.mark.parametrize("touched", [None, [4999]])
def test_compare_requires_a_touch_time_for_every_tap(touched):
    received = {"epoch_ms": [1000, 1250], "uptime_ms": [5000, 5250]}
    if touched is not None:
        received["touch_uptime_ms"] = touched
    with pytest.raises(ValueError, match="touch_uptime_ms"):
        device_hub_taps.compare(cadence=250, taps=2, offsets=[0, 250], received=received)


def test_compare_accepts_single_tap_without_claiming_cadence_evidence():
    result = device_hub_taps.compare(
        cadence=250,
        taps=1,
        offsets=[0],
        received={"epoch_ms": [1000], "uptime_ms": [5000], "touch_uptime_ms": [4999]},
    )

    assert result["every_tap_arrived"] is True
    assert result["cadence_evaluable"] is False
    assert result["cadence_held"] is True


def test_compare_reports_missing_tap_and_bad_cadence_separately():
    missing = device_hub_taps.compare(
        cadence=250,
        taps=3,
        offsets=[0, 250, 500],
        received={"epoch_ms": [1000, 1250], "uptime_ms": [5000, 5500],
                  "touch_uptime_ms": [4999, 5499]},
    )
    late = device_hub_taps.compare(
        cadence=250,
        taps=3,
        offsets=[0, 250, 500],
        received={"epoch_ms": [1000, 1250, 1500], "uptime_ms": [5000, 5500, 6000],
                  "touch_uptime_ms": [4999, 5499, 5999]},
    )

    assert missing["every_tap_arrived"] is False
    assert missing["cadence_held"] is False
    assert late["every_tap_arrived"] is True
    assert late["cadence_held"] is False
