"""P3 CCB SMT：序列号尾数递增，结果出来就下一轮，不把 90 秒睡满。"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from ppx_testkit.apps.pctool.p3_ccb_smt import (
    P3CcbSmtConfig,
    load_stored_sn,
    resolve_sn,
    run_smt_loop,
    store_next_sn,
)
from ppx_testkit.exceptions import ConfigError
from ppx_testkit.settings import load_settings
from ppx_testkit.utils.sn import increment_serial

_BASE = "2020005002R309GD006700001"


class _Script:
    """按给定顺序返回大字状态。多读一次就失败，避免测试悄悄卡住。"""

    def __init__(self, states: list[str]) -> None:
        self.states = list(states)

    def read(self) -> str:
        if not self.states:
            raise AssertionError("状态脚本提前用完")
        return self.states.pop(0)


def _clock(sleeps: list[float]) -> tuple[Callable[[float], None], Callable[[], float]]:
    """等待会把虚拟时钟往前拨，和真实的 monotonic 配合方式一样。"""
    now = [0.0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    return sleep, lambda: now[0]


def _cfg(**overrides: object) -> P3CcbSmtConfig:
    """测试用的短等待配置。未改的字段保持工位默认。"""
    data: dict[str, object] = {
        "sn_base": _BASE,
        "cycles": 1,
        "wait_s": 90,
        "startup_delay_s": 0,
        "poll_s": 1,
        "arm_timeout_s": 20,
    }
    data.update(overrides)
    return P3CcbSmtConfig(**data)  # type: ignore[arg-type]


def test_suffix_steps_to_02_then_03() -> None:
    second = increment_serial(_BASE)
    third = increment_serial(second)
    assert second == "2020005002R309GD006700002"
    assert third == "2020005002R309GD006700003"


def test_resolve_sn_keeps_the_later_saved_suffix() -> None:
    assert resolve_sn(_BASE, None) == _BASE
    assert resolve_sn(_BASE, "  ") == _BASE
    assert resolve_sn(_BASE, _BASE) == _BASE
    assert resolve_sn(_BASE, "2020005002R309GD006700004") == "2020005002R309GD006700004"
    assert resolve_sn("2020005002R309GD006700010", "2020005002R309GD006700004") == (
        "2020005002R309GD006700010"
    )
    assert resolve_sn(_BASE, "OTHER0001") == _BASE
    assert resolve_sn(_BASE, "not-a-serial") == _BASE


def test_state_file_round_trip(tmp_path) -> None:
    path = tmp_path / "next_sn.txt"
    assert load_stored_sn(path) is None
    store_next_sn(path, "2020005002R309GD006700002")
    assert load_stored_sn(path) == "2020005002R309GD006700002"
    assert not (tmp_path / "next_sn.txt.tmp").exists()


def test_config_rejects_bad_values() -> None:
    with pytest.raises(ConfigError, match="sn_base"):
        P3CcbSmtConfig(sn_base="")
    with pytest.raises(ConfigError, match="sn_base"):
        P3CcbSmtConfig(sn_base="ABCDEF")
    with pytest.raises(ConfigError, match="cycles"):
        P3CcbSmtConfig(cycles=0)
    with pytest.raises(ConfigError, match="wait_s"):
        P3CcbSmtConfig(wait_s=0)
    with pytest.raises(ConfigError, match="window_title"):
        P3CcbSmtConfig(window_title="  ")
    with pytest.raises(ConfigError, match="verdict_roi"):
        P3CcbSmtConfig(verdict_roi=(0.9, 0.1, 0.2, 0.8))


def test_pass_or_fail_continues_without_sleeping_the_full_wait(tmp_path) -> None:
    sleeps: list[float] = []
    calls: list[tuple[str, bool]] = []
    sleep, clock = _clock(sleeps)
    script = _Script(["running", "pass", "running", "fail"])
    state = tmp_path / "next_sn.txt"

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        calls.append((text, enter))

    outcome = run_smt_loop(
        _cfg(cycles=2),
        type_text=type_text,
        read_status=script,
        sleep=sleep,
        clock=clock,
        state_path=state,
    )
    assert calls == [(_BASE, True), ("2020005002R309GD006700002", True)]
    assert sleeps == [1, 1]
    assert sum(sleeps) < 90
    assert outcome.summary.passed == 1
    assert outcome.summary.failed == 1
    assert outcome.summary.exit_code == 1
    assert [row["verdict"] for row in outcome.rows] == ["PASS", "FAIL"]
    assert outcome.rows[0]["sn"] == _BASE
    assert outcome.next_sn == "2020005002R309GD006700003"
    assert load_stored_sn(state) == "2020005002R309GD006700003"


def test_previous_pass_is_ignored_until_running() -> None:
    sleeps: list[float] = []
    sleep, clock = _clock(sleeps)
    script = _Script(["pass", "pass", "running", "pass"])

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        return None

    outcome = run_smt_loop(
        _cfg(),
        type_text=type_text,
        read_status=script,
        sleep=sleep,
        clock=clock,
    )
    assert outcome.summary.passed == 1
    assert outcome.summary.exit_code == 0
    assert sleeps == [1, 1, 1]


def test_timeout_at_the_cap_still_advances_and_continues() -> None:
    sleeps: list[float] = []
    calls: list[str] = []
    sleep, clock = _clock(sleeps)

    class _Running:
        def read(self) -> str:
            return "running"

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        calls.append(text)

    outcome = run_smt_loop(
        _cfg(cycles=2, wait_s=30, poll_s=10),
        type_text=type_text,
        read_status=_Running(),
        sleep=sleep,
        clock=clock,
    )
    assert calls == [_BASE, "2020005002R309GD006700002"]
    assert outcome.summary.executed == 2
    assert outcome.summary.failed == 2
    assert outcome.summary.exit_code == 1
    assert outcome.rows[0]["detail"] == "30 秒内未出现通过或不通过"
    assert sleeps == [10, 10, 10, 10, 10, 10]
    assert outcome.next_sn == "2020005002R309GD006700003"


def test_not_started_reuses_the_serial_and_stops_after_three(tmp_path) -> None:
    sleeps: list[float] = []
    calls: list[str] = []
    sleep, clock = _clock(sleeps)
    state = tmp_path / "next_sn.txt"

    class _StalePass:
        def read(self) -> str:
            return "pass"

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        calls.append(text)

    outcome = run_smt_loop(
        _cfg(cycles=5, wait_s=90, poll_s=10, arm_timeout_s=20),
        type_text=type_text,
        read_status=_StalePass(),
        sleep=sleep,
        clock=clock,
        state_path=state,
    )
    assert calls == [_BASE, _BASE, _BASE]
    assert outcome.summary.failed == 3
    assert outcome.summary.aborted
    assert outcome.summary.exit_code == 1
    assert outcome.next_sn == _BASE
    assert not state.exists()
    assert sum(sleeps) == 60


def test_next_run_continues_from_the_saved_suffix(tmp_path) -> None:
    """同一次进程里的下一轮，以及下次再执行脚本，尾数都要 +1。"""
    sleeps: list[float] = []
    calls: list[str] = []
    sleep, clock = _clock(sleeps)
    state = tmp_path / "next_sn.txt"
    script = _Script(["running", "pass", "running", "pass"])

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        calls.append(text)

    first = run_smt_loop(
        _cfg(cycles=1),
        type_text=type_text,
        read_status=script,
        sleep=sleep,
        clock=clock,
        state_path=state,
    )
    second = run_smt_loop(
        _cfg(cycles=1),
        type_text=type_text,
        read_status=script,
        sleep=sleep,
        clock=clock,
        state_path=state,
    )
    assert calls == [_BASE, "2020005002R309GD006700002"]
    assert first.next_sn == "2020005002R309GD006700002"
    assert second.next_sn == "2020005002R309GD006700003"
    assert second.summary.passed == 1


def test_interrupt_before_the_round_starts_keeps_the_serial() -> None:
    calls: list[str] = []

    def type_text(text: str, *, interval: float = 0.03, enter: bool = False) -> None:
        calls.append(text)

    class _StalePass:
        def read(self) -> str:
            return "pass"

    def sleep(_seconds: float) -> None:
        if calls:
            raise KeyboardInterrupt

    outcome = run_smt_loop(
        _cfg(cycles=5),
        type_text=type_text,
        read_status=_StalePass(),
        sleep=sleep,
        clock=lambda: 0.0,
    )
    assert calls == [_BASE]
    assert outcome.summary.interrupted
    assert outcome.summary.executed == 0
    assert outcome.summary.exit_code == 130
    assert outcome.next_sn == _BASE


def test_station_yaml_loads_requested_values() -> None:
    from ppx_testkit.web.catalog import cycle_field

    settings = load_settings("p3_ccb_smt", use_local=False, environ={})
    cfg = settings.section("stress", P3CcbSmtConfig)
    assert settings.app == "pctool.p3_ccb_smt"
    assert cfg.sn_base == _BASE
    assert cfg.cycles == 1000
    assert cfg.wait_s == 90.0
    assert cfg.arm_timeout_s == 20.0
    assert cfg.poll_s == 0.5
    assert cfg.window_title == "P3_CCB"
    assert cfg.verdict_roi == (0.70, 0.78, 0.98, 0.96)
    assert cfg.sn_state == "logs/p3_ccb_smt/next_sn.txt"
    assert cycle_field(dict(settings.data)) == ("stress.cycles", 1000)
