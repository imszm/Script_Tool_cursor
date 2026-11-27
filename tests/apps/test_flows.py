"""刹车、LRD 点灯、FCT/组装/PC 工具里不依赖屏幕和 DLL 的流程。"""

from __future__ import annotations

from typing import Any

import pytest

from ppx_testkit.apps.assembly.r3_assembly_upgrade import make_vin
from ppx_testkit.apps.fct.common import ColorVerdict, PointSample, classify_points, poll_decision
from ppx_testkit.apps.fct.p3_fcb import (
    ChannelState,
    P3FctConfig,
    advance,
    check_timeout,
    generate_sn_list,
    green_decision,
    register_green,
)
from ppx_testkit.apps.motor.brake_lock_unlock import (
    BrakeLockUnlockCycle,
    BrakeTestConfig,
    MotorLink,
    MotorProfile,
    OverheatConfig,
    _CommFuse,
)
from ppx_testkit.apps.pctool.l5_upgrade_stress import SnRule, make_sn, next_sequence, render_text
from ppx_testkit.apps.pctool.upgrade_log_stress import classify_log, new_log_part
from ppx_testkit.apps.whitebox.lrd_debug import LrdLedConfig, apply_and_verify
from ppx_testkit.core.protocol.ble_client import BleResult
from ppx_testkit.core.protocol.ppx_types import BrakeStateV2, ModeV2, RegionDataV2, RegV2
from ppx_testkit.core.runner.result import CycleResult
from ppx_testkit.core.runner.stress_runner import StressRunner
from ppx_testkit.exceptions import ConfigError, HardwareError, TestAbort
from ppx_testkit.profiles.r3 import is_drive_fault
from ppx_testkit.settings import load_settings


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class _Motor:
    """按写入更新刹车状态，读寄存器返回对应字段。"""

    def __init__(self, trace: list[tuple[str, int]] | None = None, name: str = "") -> None:
        self.brake = int(BrakeStateV2.CLOSED)
        self.speed_fb = 0
        self.err = 0
        self.mos = 40
        self.motor_temp = 50
        self.writes: list[tuple[int, dict[str, Any]]] = []
        self.trace = trace
        self.name = name
        self.transport = type("T", (), {"reconnect": lambda *a, **k: None})()

    def write(self, reg: int, fields: dict[str, Any], **_kw: Any) -> None:
        self.writes.append((reg, dict(fields)))
        if "brake_state" in fields:
            self.brake = int(fields["brake_state"])
        mode = fields.get("run_mode")
        if mode == int(ModeV2.CLUTCH_OPEN):
            self.brake = int(BrakeStateV2.OPENED)
        elif mode == int(ModeV2.LOCK):
            self.brake = int(BrakeStateV2.CLOSED)
        if self.trace is not None and "target_speed" in fields:
            self.trace.append((self.name, int(fields["target_speed"])))

    def read(self, reg: int, nums: int = 1, **_kw: Any) -> RegionDataV2:
        data = RegionDataV2()
        data.mcu_errcode = self.err
        data.brake_state = self.brake
        data.motor_speed = self.speed_fb
        data.mosfet_temp = self.mos
        data.motor_temp = self.motor_temp
        return data


def test_brake_round_unlock_and_lock() -> None:
    clock = _Clock()
    tested, load = _Motor(), _Motor()
    cfg = BrakeTestConfig(
        cycles=1,
        pre_run_s=0,
        run_time_min_s=0,
        run_time_max_s=0,
        stop_before_lock_s=0,
        round_interval_s=0,
        command_retry_delay_s=0,
        clear_error_on_start=True,
        overheat=OverheatConfig(enabled=False),
        tested=MotorProfile(2, -1000, 100, 10),
        load=MotorProfile(4, 1000, 100, 20),
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    cycle.setup()
    result = cycle.run_cycle(1)
    assert result.passed, result.detail
    assert tested.brake == int(BrakeStateV2.CLOSED)
    from ppx_testkit.core.runner.result import RunSummary

    cycle.teardown(RunSummary(station="st", target_cycles=1))
    assert "1/1" in cycle.stats()["解锁成功率"]


def _speed_writes(motor: _Motor, speed: int) -> list[dict[str, Any]]:
    """取出写进目标转速且数值等于 speed 的字段。"""
    return [fields for _reg, fields in motor.writes if fields.get("target_speed") == speed]


def test_brake_keepalive_resends_speed_while_running() -> None:
    """转速要按周期重发。只发一次时电机转一下就停。"""
    clock = _Clock()
    tested, load = _Motor(), _Motor()
    cfg = BrakeTestConfig(
        cycles=1,
        pre_run_s=0.5,
        run_time_min_s=0.5,
        run_time_max_s=0.5,
        stop_before_lock_s=0,
        round_interval_s=0,
        command_retry_delay_s=0,
        keepalive_interval_s=0.2,
        hold_slice_s=0.02,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
        tested=MotorProfile(2, -1000, 100, 10),
        load=MotorProfile(4, 1000, 100, 20),
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    result = cycle.run_cycle(1)
    assert result.passed, result.detail
    assert len(_speed_writes(load, 1000)) >= 4
    assert len(_speed_writes(tested, -1000)) >= 2
    stopped = False
    for _reg, fields in tested.writes:
        if fields.get("target_speed") == 0:
            stopped = True
        assert not (stopped and fields.get("target_speed") == -1000)


def test_drag_stops_load_while_tested_keeps_running() -> None:
    """对拖结束后先停负载；负载还在转时，被测继续保持反向转速，且不再把负载拉回 1000。"""
    clock = _Clock()
    trace: list[tuple[str, int]] = []
    tested, load = _Motor(trace, "tested"), _Motor(trace, "load")
    load.speed_fb = 800
    cfg = BrakeTestConfig(
        cycles=1,
        pre_run_s=0,
        run_time_min_s=0.2,
        run_time_max_s=0.2,
        stop_before_lock_s=0.3,
        hold_after_lock_s=0,
        keepalive_interval_s=0.2,
        hold_slice_s=0.02,
        command_retry_delay_s=0,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
        tested=MotorProfile(2, -1000, 50, 10),
        load=MotorProfile(4, 1000, 50, 20),
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    result = cycle.run_cycle(1)
    assert result.passed, result.detail
    load_stop = trace.index(("load", 0))
    tested_stop = trace.index(("tested", 0))
    assert load_stop < tested_stop
    assert ("tested", -1000) in trace[load_stop:tested_stop]
    assert ("load", 1000) not in trace[load_stop:]


def test_drive_fault_bits_follow_warning_flags() -> None:
    """离合器故障和母线电压过高、过低会停测。电磁刹车位和空码不会。"""
    assert is_drive_fault(0x2000)
    assert is_drive_fault(0x40000)
    assert is_drive_fault(0x80000)
    assert not is_drive_fault(0x800)
    assert not is_drive_fault(0)


class _RelatchFault(_Motor):
    """第一次清错成功；之后的第二次非零转速再把故障置上。"""

    def __init__(self, code: int) -> None:
        super().__init__()
        self.code = code
        self.err = code
        self._armed = False
        self._speeds_after_clear = 0

    def write(self, reg: int, fields: dict[str, Any], **kwargs: Any) -> None:
        super().write(reg, fields, **kwargs)
        if "rt_setting" in fields:
            self.err = 0
            self._armed = True
            self._speeds_after_clear = 0
        speed = fields.get("target_speed")
        if self._armed and isinstance(speed, int) and speed != 0:
            self._speeds_after_clear += 1
            if self._speeds_after_clear >= 2:
                self.err = self.code


def test_drive_fault_returning_stops_the_run() -> None:
    """离合器故障清掉又出现时，本轮失败，后面的轮次不再跑。"""
    clock = _Clock()
    tested, load = _Motor(), _RelatchFault(0x2000)
    cfg = BrakeTestConfig(
        cycles=2,
        pre_run_s=0.2,
        run_time_min_s=0,
        run_time_max_s=0,
        stop_before_lock_s=0,
        round_interval_s=0,
        command_retry_delay_s=0,
        keepalive_interval_s=0.1,
        hold_slice_s=0.02,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
        overheat=OverheatConfig(enabled=False),
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    summary = StressRunner(cycle, 2, station="r3_brake_lock_unlock", interval_s=0).run()
    assert summary.aborted
    assert summary.executed == 1 and summary.failed == 1
    assert summary.abort_reason is not None and "清掉后又出现" in summary.abort_reason
    assert tested.brake == int(BrakeStateV2.CLOSED)


def test_load_not_spinning_stops_the_run() -> None:
    """对拖结束时负载反馈仍低于 10rpm，本轮失败并停止。正在转的不因此失败。"""
    clock = _Clock()
    tested, load = _Motor(), _Motor()
    load.speed_fb = 0
    cfg = BrakeTestConfig(
        cycles=2,
        pre_run_s=0,
        run_time_min_s=0,
        run_time_max_s=0,
        stop_before_lock_s=0.3,
        keepalive_interval_s=0,
        hold_slice_s=0.02,
        command_retry_delay_s=0,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
        overheat=OverheatConfig(enabled=False),
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    summary = StressRunner(cycle, 2, station="r3_brake_lock_unlock", interval_s=0).run()
    assert summary.aborted and summary.executed == 1 and summary.failed == 1
    assert summary.abort_reason is not None and "低于 10 rpm" in summary.abort_reason
    assert tested.brake == int(BrakeStateV2.CLOSED)


def test_sticky_load_error_does_not_stop_the_round() -> None:
    """清除不掉的错误码不能在预运行阶段把整轮停掉。"""
    clock = _Clock()
    tested, load = _Motor(), _Motor()
    load.err = 0x800
    cfg = BrakeTestConfig(
        cycles=1,
        pre_run_s=0.2,
        run_time_min_s=0,
        run_time_max_s=0,
        stop_before_lock_s=0,
        round_interval_s=0,
        command_retry_delay_s=0,
        keepalive_interval_s=0.1,
        hold_slice_s=0.02,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    result = cycle.run_cycle(1)
    assert result.passed, result.detail
    assert "解锁成功" in result.detail


def _hold_cfg(**overrides: Any) -> BrakeTestConfig:
    """保压用例的短时序配置。电流 40 用来和前面的对拖电流分开。"""
    fields: dict[str, Any] = {
        "cycles": 1,
        "pre_run_s": 0,
        "run_time_min_s": 0,
        "run_time_max_s": 0,
        "stop_before_lock_s": 0,
        "round_interval_s": 0,
        "command_retry_delay_s": 0,
        "clear_error_on_start": False,
        "clear_error_each_round": False,
        "clear_error_before_unlock": False,
        "overheat": OverheatConfig(enabled=False),
        "keepalive_interval_s": 0.2,
        "hold_slice_s": 0.02,
        "hold_after_lock_s": 0.3,
        "hold_poll_s": 0.1,
        "hold_current": 40,
        "slip_rpm": 30,
    }
    fields.update(overrides)
    return BrakeTestConfig(**fields)


def _run_hold(tested: _Motor, load: _Motor, **overrides: Any) -> tuple[BrakeLockUnlockCycle, CycleResult]:
    """用虚拟时钟跑一轮带保压的刹车测试。"""
    clock = _Clock()
    cfg = _hold_cfg(**overrides)
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=clock.sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=clock.sleep),
        cfg, sleep=clock.sleep, clock=clock,
    )
    return cycle, cycle.run_cycle(1)


class _SpeedSteps(_Motor):
    """按 MOTOR_SPEED 的读取次序返回转速，用完后保持最后一个值。"""

    def __init__(self, speeds: list[int]) -> None:
        super().__init__()
        self._speeds = speeds
        self._n = 0

    def read(self, reg: int, nums: int = 1, **_kw: Any) -> RegionDataV2:
        data = super().read(reg, nums, **_kw)
        if reg == RegV2.MOTOR_SPEED and self._speeds:
            data.motor_speed = self._speeds[min(self._n, len(self._speeds) - 1)]
            self._n += 1
        return data


class _StallOnHoldCurrent(_Motor):
    """见到保压电流就报堵转，转速保持为 0。"""

    def write(self, reg: int, fields: dict[str, Any], **kw: Any) -> None:
        super().write(reg, fields, **kw)
        if fields.get("target_current") == 40:
            self.err = 1 << 2
            self.speed_fb = 0


class _OpenBrakeOnSecondRead(_Motor):
    """上锁后的第一次刹车回读仍是闭合，从第二次起变成打开。"""

    def __init__(self) -> None:
        super().__init__()
        self._locked = False
        self._brake_reads = 0

    def write(self, reg: int, fields: dict[str, Any], **kw: Any) -> None:
        super().write(reg, fields, **kw)
        if fields.get("run_mode") == int(ModeV2.LOCK):
            self._locked = True

    def read(self, reg: int, nums: int = 1, **_kw: Any) -> RegionDataV2:
        data = super().read(reg, nums, **_kw)
        if self._locked and reg == RegV2.BRAKE_STATE:
            self._brake_reads += 1
            if self._brake_reads >= 2:
                data.brake_state = int(BrakeStateV2.OPENED)
        return data


class _BrakeFaultAfterLock(_Motor):
    """进入锁车模式后报电磁刹车故障。"""

    def write(self, reg: int, fields: dict[str, Any], **kw: Any) -> None:
        super().write(reg, fields, **kw)
        if fields.get("run_mode") == int(ModeV2.LOCK):
            self.err = 1 << 11


def test_stall_hold_passes_at_slip_threshold_despite_stall_fault() -> None:
    """转速等于阈值不算打滑。负载报堵转只说明刹车吃到了力矩。"""
    tested = _SpeedSteps([30])
    load = _StallOnHoldCurrent()
    cycle, result = _run_hold(tested, load)
    assert result.passed, result.detail
    assert "保压通过(峰值30rpm)" in result.detail
    assert result.data["hold_ok"] is True
    held = [fields for _reg, fields in load.writes if fields.get("target_current") == 40]
    assert held
    assert all(fields.get("target_speed") == 1000 for fields in held)
    assert load.err == 1 << 2
    assert cycle.lock_success == 1


def test_stall_hold_fails_when_speed_stays_over_threshold() -> None:
    """转速连续两拍超过阈值，本轮失败，但上锁本身仍算成功。随后先停负载。"""
    trace: list[tuple[str, int]] = []
    tested = _SpeedSteps([31])
    tested.trace = trace
    tested.name = "tested"
    load = _Motor(trace, "load")
    cycle, result = _run_hold(tested, load)
    assert not result.passed
    assert "保压失败" in result.detail
    assert "31 rpm" in result.detail
    assert cycle.lock_success == 1 and cycle.lock_attempts == 1
    assert result.data["hold_ok"] is False
    last_push = max(i for i, item in enumerate(trace) if item == ("load", 1000))
    tail = trace[last_push + 1:]
    assert tail.index(("load", 0)) < tail.index(("tested", 0))


def test_one_speed_spike_does_not_fail_the_hold() -> None:
    """单拍超速随后回到阈值以内，不判打滑。"""
    tested = _SpeedSteps([200, 0])
    _cycle, result = _run_hold(tested, _Motor())
    assert result.passed, result.detail
    assert result.data["hold_peak_rpm"] == 200


def test_stall_hold_fails_when_brake_opens() -> None:
    """保压过程中刹车离开闭合，立刻失败。"""
    cycle, result = _run_hold(_OpenBrakeOnSecondRead(), _Motor())
    assert not result.passed
    assert "离开闭合" in result.detail
    assert cycle.lock_success == 1


def test_stall_hold_fails_on_brake_mechanism_fault() -> None:
    """被测报出电磁刹车故障时，保压失败。堵转不走这条。"""
    _cycle, result = _run_hold(_BrakeFaultAfterLock(), _Motor())
    assert not result.passed
    assert "电磁刹车故障" in result.detail


def test_hold_rejects_zero_current_or_speed() -> None:
    with pytest.raises(ConfigError, match="hold_current"):
        BrakeTestConfig(hold_after_lock_s=1, hold_current=0)
    with pytest.raises(ConfigError, match="hold_speed"):
        BrakeTestConfig(hold_after_lock_s=1, hold_speed=0)
    with pytest.raises(ConfigError, match="hold_after_lock_s"):
        BrakeTestConfig(hold_after_lock_s=0.1, hold_poll_s=0.1)


def test_three_consecutive_failures_stop_the_run() -> None:
    """连续 3 轮失败停止；中间有一轮通过则重新计数。单轮判定不变。"""

    class _Rounds:
        def __init__(self, outcomes: list[bool]) -> None:
            self.outcomes = outcomes
            self.ran: list[int] = []
            self.torn_down = False

        def setup(self) -> None:
            return None

        def run_cycle(self, index: int) -> CycleResult:
            self.ran.append(index)
            passed = self.outcomes[index - 1]
            return CycleResult(index, passed, "ok" if passed else "通信失败")

        def teardown(self, summary: object) -> None:
            self.torn_down = True

    cfg = BrakeTestConfig()
    isolated = _Rounds([False, True, False, False])
    kept = StressRunner(
        isolated, 4, station="r3_brake_lock_unlock",
        max_consecutive_failures=cfg.max_consecutive_failures or None,
    ).run()
    assert not kept.aborted and isolated.ran == [1, 2, 3, 4] and isolated.torn_down

    streak = _Rounds([False, False, False, True])
    stopped = StressRunner(
        streak, 4, station="r3_brake_lock_unlock",
        max_consecutive_failures=cfg.max_consecutive_failures or None,
    ).run()
    assert stopped.aborted and stopped.abort_reason == "连续失败 3 轮"
    assert streak.ran == [1, 2, 3] and streak.torn_down

    with pytest.raises(ConfigError, match="max_consecutive_failures"):
        BrakeTestConfig(max_consecutive_failures=-1)


def test_three_comm_failures_on_one_motor_abort() -> None:
    """同一台连续 3 次通信失败立即停止，不再把指令重试做完。另一台成功不清这台的计数。"""

    class _Dead:
        def __init__(self) -> None:
            self.calls = 0

        def write(self, *_args: object, **_kwargs: object) -> None:
            self.calls += 1
            raise HardwareError("无应答")

    class _Ok:
        def write(self, *_args: object, **_kwargs: object) -> None:
            return None

    dead = _Dead()
    fuse = _CommFuse(3)
    link = MotorLink(
        dead, "负载电机", retries=5, retry_delay_s=0, sleep=lambda _s: None, on_result=fuse.bind("负载电机"),
    )
    with pytest.raises(TestAbort, match="负载电机连续通信失败 3 次"):
        link.set_run_mode(4)
    assert dead.calls == 3 and fuse.tripped

    other = _CommFuse(3)
    tested = MotorLink(
        _Dead(), "被测电机", retries=1, retry_delay_s=0, sleep=lambda _s: None, on_result=other.bind("被测电机"),
    )
    load = MotorLink(
        _Ok(), "负载电机", retries=1, retry_delay_s=0, sleep=lambda _s: None, on_result=other.bind("负载电机"),
    )
    assert tested.clear_error() is False
    assert load.set_run_mode(4) is True
    assert tested.clear_error() is False
    with pytest.raises(TestAbort, match="被测电机连续通信失败 3 次"):
        tested.clear_error()


def test_overheat_requires_hysteresis() -> None:
    with pytest.raises(ConfigError, match="回差"):
        OverheatConfig(mos_recover=90, mos_limit=85)


def test_overheat_defaults_pause_until_both_temps_drop() -> None:
    """任一温度超限就暂停；两侧 MOSFET 和电机都低于恢复值才继续。"""
    settings = load_settings("r3_brake_lock_unlock", use_local=False, environ={})
    brake = settings.section("brake_test", BrakeTestConfig)
    assert brake.max_consecutive_failures == 3
    shipped = brake.overheat
    assert shipped.enabled is True
    assert (shipped.mos_limit, shipped.mos_recover) == (85.0, 50.0)
    assert (shipped.motor_limit, shipped.motor_recover) == (150.0, 80.0)
    assert brake.hold_after_lock_s == 2.0
    assert (brake.hold_speed, brake.hold_current, brake.slip_rpm) == (1000, 20, 30)

    clock = _Clock()
    tested, load = _Motor(), _Motor()
    tested.mos, tested.motor_temp = 86, 40
    load.mos, load.motor_temp = 40, 151
    stage = {"n": 0}

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if seconds < 2:
            return
        stage["n"] += 1
        if stage["n"] == 1:
            # 等于恢复阈值仍不能继续
            tested.mos, tested.motor_temp = 50, 40
            load.mos, load.motor_temp = 40, 80
        else:
            tested.mos, tested.motor_temp = 49, 79
            load.mos, load.motor_temp = 49, 79

    cfg = BrakeTestConfig(
        cycles=1,
        pre_run_s=0,
        run_time_min_s=0,
        run_time_max_s=0,
        stop_before_lock_s=0,
        command_retry_delay_s=0,
        clear_error_on_start=False,
        clear_error_each_round=False,
        clear_error_before_unlock=False,
        keepalive_interval_s=0,
    )
    cycle = BrakeLockUnlockCycle(
        MotorLink(tested, "被测", retries=1, retry_delay_s=0, sleep=sleep),
        MotorLink(load, "负载", retries=1, retry_delay_s=0, sleep=sleep),
        cfg, sleep=sleep, clock=clock,
    )
    assert cycle._hot_reason({"tested": (85, 150), "load": (40, 40)}) is None
    assert cycle._hot_reason({"tested": (86, 40), "load": (40, 40)})
    assert cycle._hot_reason({"tested": (40, 151), "load": (40, 40)})
    result = cycle.run_cycle(1)
    assert result.passed, result.detail
    assert cycle.cooldowns == 1
    assert stage["n"] == 2


class _Led:
    def __init__(self, led: dict[str, int] | None = None, fail: str | None = None) -> None:
        self.led = led
        self.fail = fail
        self.written: dict[str, int] | None = None

    def set_led(self, values: dict[str, int], *, timeout_s: float | None = None) -> BleResult:
        self.written = dict(values)
        if self.fail:
            return BleResult(False, b"", None, error=self.fail)
        return BleResult(True, b"\xa5\x55", 1)

    def read_led(self, *, timeout_s: float | None = None) -> BleResult:
        return BleResult(True, b"\xa5\x55", 1, led=self.led)


def test_lrd_apply_and_verify() -> None:
    cfg = LrdLedConfig()
    board = _Led(cfg.values())
    ok, detail = apply_and_verify(board, cfg)  # type: ignore[arg-type]
    assert ok and board.written == cfg.values()
    board.led = {**cfg.values(), "digital": 1}
    ok, detail = apply_and_verify(board, cfg)  # type: ignore[arg-type]
    assert not ok and "digital" in detail
    board.fail = "SerialDisconnectedError: gone"
    ok, detail = apply_and_verify(board, cfg)  # type: ignore[arg-type]
    assert not ok and "写 LED 失败" in detail


def test_sn_and_log_helpers() -> None:
    assert generate_sn_list("P3FCT000001", 6, 2) == ["P3FCT000001", "P3FCT000002"]
    assert make_vin("VIN", 12, 5) == "VIN00012"
    with pytest.raises(ConfigError):
        make_vin("VIN", 100000, 5)
    rule = SnRule(mode="sequence", prefix="A", start=3, width=2)
    assert make_sn(rule, 2, __import__("random").Random(0)) == "A04"
    assert render_text("SN-{sn}-{index}", sn="X", index=2) == "SN-X-2"
    assert next_sequence(0, 2, passed=True) == 1
    assert next_sequence(0, 2, passed=False) == 0
    assert new_log_part("abc", "abcdef") == "def"
    assert new_log_part("abcdef", "ab") == ""
    assert classify_log("升级超时", ["失败", "超时"]) == (False, ["超时"])
    assert classify_log("升级完成", ["失败"]) == (True, [])


def test_color_and_green_state_machine() -> None:
    assert green_decision(0.3, 10, 0.2, 180)
    assert green_decision(0.0, 200, 0.2, 180)
    assert not green_decision(0.1, 10, 0.2, 180)
    samples = [PointSample((1, 1), True, False), PointSample((2, 2), False, True)]
    verdict = classify_points(samples)
    assert not verdict.all_green and verdict.has_red and verdict.not_green == [(2, 2)]
    assert poll_decision(verdict, fail_on_red=True) == "FAIL"
    assert poll_decision(ColorVerdict(True, False), fail_on_red=True) == "PASS"

    state = ChannelState(channel=1)
    assert register_green(state, False, 3) is False
    assert register_green(state, True, 2) is False
    assert register_green(state, True, 2) is True
    advance(state, "WAIT_DATABASE", 10.0)
    assert state.state == "WAIT_DATABASE" and state.green_streak == 0


def test_channel_timeout(settings_factory: Any) -> None:
    cfg = settings_factory(
        {"fct": {"sn_base": "P3FCT000001", "channels": [{
            "pass_button": [1, 1], "database_point": [1, 2],
            "final_pass_roi": [0, 0, 2, 2], "status_points": {"a": [1, 3]},
        }]}},
        app="fct.p3_fcb",
    ).section("fct", P3FctConfig)
    state = ChannelState(channel=1)
    state.start_time = 0.0
    state.phase_start_time = 0.0
    reason, tag = check_timeout(state, cfg.status_timeout_s + 1, cfg) or ("", "")
    assert "状态灯" in reason and tag == "WAIT_STATUS_TIMEOUT"
