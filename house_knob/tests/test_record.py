from ha_knob.record import GONE, Recorder, value_of


def st(state, **attrs):
    return {"state": state, "attributes": attrs}


def rows(rec, name):
    return rec.db.execute("SELECT ts, num, txt FROM samples WHERE series = ? ORDER BY ts",
                          (rec.ids[name],)).fetchall()


def test_value_of_numbers_text_attributes_and_gaps():
    assert value_of(st("21.5"), None) == (21.5, None)
    assert value_of(st("Heating"), None) == (None, "Heating")
    assert value_of(st("unknown", temperature=18.0), "temperature") == (18.0, None)
    assert value_of(st("off", temperature=None), "temperature") == (None, "none")
    assert value_of(st(GONE, temperature=18.0), "temperature") == (None, GONE)
    assert value_of(None, None) == (None, GONE)


def test_sample_writes_changes_only_and_a_keyframe_each_hour(tmp_path):
    rec = Recorder(tmp_path / "h.sqlite", ["sensor.t", "climate.f#temperature"])
    states = {"sensor.t": st("20.0"), "climate.f": st("unknown", temperature=18.0)}
    assert rec.sample(states, 600) == 2            # first sample is a keyframe
    assert rec.sample(states, 660) == 0            # nothing changed
    states["sensor.t"] = st("20.5")
    assert rec.sample(states, 720) == 1
    assert rec.sample(states, 600 + 3600) == 2     # hourly keyframe: everything again
    assert rows(rec, "sensor.t") == [(600, 20.0, None), (720, 20.5, None), (4200, 20.5, None)]
    assert rec.status() == {"last": 4200, "rows": 5, "series": 2}


def test_a_missing_entity_is_recorded_as_unavailable(tmp_path):
    rec = Recorder(tmp_path / "h.sqlite", ["sensor.t"])
    rec.sample({}, 600)
    assert rows(rec, "sensor.t") == [(600, None, GONE)]


def test_history_is_thinned_to_a_value_a_minute_and_never_overwrites(tmp_path):
    rec = Recorder(tmp_path / "h.sqlite", ["sensor.t"])
    rec.sample({"sensor.t": st("30.0")}, 180)      # already recorded at minute 3
    points = [{"s": "20.0", "lu": 0.0}, {"s": "20.0", "lu": 70.0},      # unchanged: dropped
              {"s": "21.0", "lu": 125.0}, {"s": "22.0", "lu": 150.0},   # same minute: last wins
              {"s": "23.0", "lu": 185.0}]                               # minute 3 is taken
    rec.load_history("sensor.t", points)
    assert rows(rec, "sensor.t") == [(0, 20.0, None), (120, 22.0, None), (180, 30.0, None)]
