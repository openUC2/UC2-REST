"""Galvo.set_circle: payload sent to /galvo_act and the checks done before sending."""

import pytest

from uc2rest.galvo import Galvo


class FakeParent:
    """Records post_json calls instead of talking to a board."""

    def __init__(self):
        self.calls = []

    def post_json(self, path, payload, getReturn=True, nResponses=1, timeout=1):
        self.calls.append((path, payload))
        return {"return": 1, "qid": 1}


def make():
    parent = FakeParent()
    return Galvo(parent), parent


def test_circle_defaults():
    galvo, parent = make()
    galvo.set_circle(r=300)
    path, payload = parent.calls[-1]
    assert path == "/galvo_act" and "bits" not in payload
    c = payload["circle"]
    assert (c["cx"], c["cy"], c["rx"], c["ry"]) == (2048, 2048, 300, 300)
    assert (c["points"], c["period_us"], c["turns"], c["trigger_every"]) == (100, 5000, 0, 0)
    assert (c["rx2"], c["ry2"]) == (0, 0)


def test_circle_freq_ellipse_and_second_radius():
    galvo, parent = make()
    galvo.set_circle(rx=300, ry=310, freq_hz=250, r2=340, trigger_every=10, phase_deg=45,
                     line_trigger=True)
    c = parent.calls[-1][1]["circle"]
    assert (c["rx"], c["ry"], c["rx2"], c["ry2"]) == (300, 310, 340, 340)
    assert c["period_us"] == 4000 and c["phase_deg"] == 45.0 and c["line_trigger"] is True


def test_circle_16_bit_units():
    galvo, parent = make()
    galvo.set_circle(r=4800, bits=16)
    payload = parent.calls[-1][1]
    assert payload["bits"] == 16 and payload["circle"]["cx"] == 32768


@pytest.mark.parametrize("kwargs", [
    dict(),                                  # no radius
    dict(r=2100),                            # leaves 0..4095
    dict(r=300, cx=200),                     # leaves at the left edge
    dict(r=300, points=4),                   # too few points
    dict(r=300, points=1024, period_us=5000),  # 4.7 us per sample
    dict(r=300, r2=340),                     # r2 without frames
    dict(r=300, bits=17),
])
def test_circle_rejected_before_sending(kwargs):
    galvo, parent = make()
    with pytest.raises(ValueError):
        galvo.set_circle(**kwargs)
    assert parent.calls == []


def test_stop_circle_sends_stop():
    galvo, parent = make()
    galvo.stop_circle()
    assert parent.calls[-1][1] == {"task": "/galvo_act", "stop": True}
