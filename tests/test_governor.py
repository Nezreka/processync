"""the local governor's rules, with faked probes: owner pause wins,
then the person at the machine, then the battery, then the CPU."""

from processync import config as config_mod
from processync.governor import LocalGovernor


def _governor(tmp_path, *, idle=3600.0, cpu=5.0, battery=False, **settings):
    base = {"idle_minutes": 10.0, "cpu_max_percent": 35.0, "allow_on_battery": False}
    base.update(settings)
    return LocalGovernor(tmp_path, base,
                         idle_fn=lambda: idle, cpu_fn=lambda: cpu,
                         battery_fn=lambda: battery)


def test_idle_quiet_machine_may_start(tmp_path):
    ok, _ = _governor(tmp_path).can_start_heavy()
    assert ok


def test_recently_used_machine_may_not_start(tmp_path):
    ok, why = _governor(tmp_path, idle=60.0).can_start_heavy()
    assert not ok and "used" in why


def test_busy_cpu_may_not_start(tmp_path):
    ok, why = _governor(tmp_path, cpu=90.0).can_start_heavy()
    assert not ok and "busy" in why


def test_battery_blocks_unless_allowed(tmp_path):
    ok, why = _governor(tmp_path, battery=True).can_start_heavy()
    assert not ok and "battery" in why
    ok, _ = _governor(tmp_path, battery=True, allow_on_battery=True).can_start_heavy()
    assert ok


def test_unknown_idle_falls_back_to_cpu_only(tmp_path):
    ok, _ = _governor(tmp_path, idle=None).can_start_heavy()
    assert ok
    ok, _ = _governor(tmp_path, idle=None, cpu=99.0).can_start_heavy()
    assert not ok


def test_pause_blocks_start_and_yields(tmp_path):
    config_mod.set_pause(tmp_path, hours=1)
    gov = _governor(tmp_path)
    ok, why = gov.can_start_heavy()
    assert not ok and "paused" in why
    yield_now, why = gov.should_yield()
    assert yield_now and "paused" in why
    config_mod.clear_pause(tmp_path)
    ok, _ = gov.can_start_heavy()
    assert ok


def test_indefinite_pause(tmp_path):
    config_mod.set_pause(tmp_path, indefinite=True)
    assert config_mod.is_paused(tmp_path)
    assert not _governor(tmp_path).can_start_heavy()[0]


def test_yield_on_fresh_activity_only(tmp_path):
    yield_now, _ = _governor(tmp_path, idle=5.0).should_yield()
    assert yield_now
    yield_now, _ = _governor(tmp_path, idle=3600.0).should_yield()
    assert not yield_now
    # unknown idle never yields on a guess
    yield_now, _ = _governor(tmp_path, idle=None).should_yield()
    assert not yield_now


def test_yield_when_unplugged_mid_job(tmp_path):
    yield_now, why = _governor(tmp_path, battery=True).should_yield()
    assert yield_now and "battery" in why
