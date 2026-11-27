"""电磁刹车解锁 / 上锁成功率压测（R3 v2 region 协议）。

时序对齐两份实机脚本（单线程按原先后顺序执行，不再用本机 TCP）::

    《负载电机_解锁上锁成功率测试.py》
    《被测电机_解锁上锁成功率测试.py》

每轮流程::

    负载: 清错 -> 推行模式 -> 先下发 100rpm -> 立刻改为 1000rpm/电流20，预运行 0.5s（每 0.1s 重发）
    被测: 清错 -> 运行模式 12 打开刹车 -> 轮询（错误码==0 且 刹车==OPENED）
    被测: 清错 -> 骑行模式 -> 转速 -1000/电流10，与负载反向对拖 1~2s（每 0.2s 重发）
    负载: 速度归零，等到反馈转速 < 10rpm（最多 3s）；被测在此期间继续重发 -1000
    负载: 再补 3 帧速度 0
    被测: 清错 -> 运行模式 3 上锁 -> 等待 0.5s -> 读一次刹车，CLOSED 为成功
    保压: 被测保持锁车，不再发转速。负载按配置的转速和电流顶住刹车。
          转速连续两拍超过阈值、刹车离开 CLOSED，或被测出现电磁刹车/离合器故障，本轮失败。
          堵转、过载、过流只说明刹车在受力，不单独判失败。保压时间为 0 时跳过，上锁判定不变。

转速指令只发一次时电机会转一下就停，所以运行窗口里按参考脚本的周期重发。
保压同样要按周期重发，否则负载顶一下就停，插梢盘上看不到持续扭矩。

异常策略：单条指令的通信/协议失败按旧脚本语义重试并判定本轮结果；串口断开时
重连一次，重连失败抛出 HardwareError 交由 StressRunner 终止测试。对拖结束时负载
反馈转速仍低于 10rpm，或同一轮里驱动故障、母线电压异常清除后又出现，本轮失败并停止后续轮次。
无论如何结束，
teardown 都会把两台电机速度归零、按配置给被测电机上锁，串口由 :func:`run` 在 finally 中关闭。
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ppx_testkit.core.context import HardwareContext
from ppx_testkit.core.factory import build_region_client, make_region_codec, open_serial
from ppx_testkit.core.protocol.ppx_types import BrakeStateV2, DevId, ModeV2
from ppx_testkit.core.report.writers import write_csv, write_html
from ppx_testkit.core.runner import CycleResult, RunSummary, StressRunner
from ppx_testkit.exceptions import (
    ConfigError,
    TestAbort,
    ToolError,
)
from ppx_testkit.logger import RunContext, get_logger
from ppx_testkit.profiles.r3 import R3, MotorLink, format_mcu_error, is_drive_fault
from ppx_testkit.settings import AppSettings
from ppx_testkit.utils.timing import responsive_sleep

log = get_logger(__name__)

#: 负载反馈转速低于该值（rpm）视为已经停稳，可以给被测上锁。
_LOAD_STOPPED_RPM = 10
#: 参考脚本在预运行循环里实际使用的重发周期；打印写的是 1 秒，循环条件是 0.5 秒。
_PRE_RUN_S = 0.5
_PRE_RUN_KEEPALIVE_S = 0.1
#: 推行模式后的第一帧转速。紧接着的循环改为 1000rpm。
_LOAD_BOOT_SPEED = 100
#: 清错后的固定等待，以及模式切换前的固定等待。
_PREP_SETTLE_S = 0.3
_MODE_SETTLE_S = 0.2
#: 进入锁车模式后再等这么久，读一次刹车。
_LOCK_SETTLE_S = 0.5
#: 负载停稳后额外补发的零速帧数和间隔。
_POST_STOP_PULSES = 3
_POST_STOP_GAP_S = 0.2
#: 负载运行中错误码连续出现这么多次就结束本轮。
_LOAD_ERROR_LIMIT = 3
#: 保压转速要连续这么多拍超过 slip_rpm，单次抖动不判打滑。
_SLIP_SAMPLES = 2
#: 电磁刹车故障（bit11）和离合器故障（bit13）。出现在被测电机上视为刹车没守住。
_BRAKE_MECH_MASK = (1 << 11) | (1 << 13)
#: 堵转、过载、过流。保压时出现只说明力矩顶到了刹车上。
_HOLD_TORQUE_MASK = (1 << 2) | (1 << 4) | (1 << 5)


# ============================================================ 配置
@dataclass(frozen=True)
class RegionProtocolConfig:
    dll_path: Path
    dev_id: int = DevId.MCB
    rx_timeout_s: float = 0.3
    retries: int = 3
    retry_delay_s: float = 0.03

    def __post_init__(self) -> None:
        if self.rx_timeout_s <= 0:
            raise ConfigError("protocol.rx_timeout_s 必须 > 0")
        if self.retries < 1:
            raise ConfigError("protocol.retries 至少为 1")
        if self.retry_delay_s < 0:
            raise ConfigError("protocol.retry_delay_s 不能为负数")


@dataclass(frozen=True)
class MotorProfile:
    run_mode: int
    speed: int
    accel: int = 100
    current: int = 0


@dataclass(frozen=True)
class OverheatConfig:
    """超温保护，默认开启。

    MOSFET 或电机温度任一大于 limit 即停机。被测和负载两侧的 MOSFET、电机温度
    都小于 recover 之后才继续。等于阈值不算超限，也不算已经恢复。
    """

    enabled: bool = True
    mos_limit: float = 85.0
    motor_limit: float = 150.0
    mos_recover: float = 50.0
    motor_recover: float = 80.0
    check_interval_s: float = 0.2
    cooldown_poll_s: float = 2.0
    max_read_failures: int = 10
    cooldown_timeout_s: float = 0.0  # 0 表示不限时

    def __post_init__(self) -> None:
        if self.mos_recover >= self.mos_limit or self.motor_recover >= self.motor_limit:
            raise ConfigError("overheat: 恢复阈值必须低于超温阈值（回差）")
        if self.check_interval_s <= 0 or self.cooldown_poll_s <= 0:
            raise ConfigError("overheat: check_interval_s / cooldown_poll_s 必须 > 0")
        if self.max_read_failures < 1:
            raise ConfigError("overheat.max_read_failures 至少为 1")
        if self.cooldown_timeout_s < 0:
            raise ConfigError("overheat.cooldown_timeout_s 不能为负数")


@dataclass(frozen=True)
class BrakeTestConfig:
    cycles: int = 1000
    round_interval_s: float = 3.0
    stop_on_fail: bool = False
    max_consecutive_failures: int = 3  # 同一台连续通信失败这么多次，或连续这么多轮失败，就停。0 表示不熔断
    clear_error_on_start: bool = True
    clear_error_each_round: bool = True  # 负载电机每轮清错
    clear_error_before_unlock: bool = True  # 被测电机解锁前读错误码，非 0 则清除
    command_retries: int = 5
    command_retry_delay_s: float = 0.5
    #: brake_reg: 写 brake_state；clutch_mode/lock_mode: 写 run_mode=12/3（参考脚本）
    unlock_method: Literal["brake_reg", "clutch_mode"] = "clutch_mode"
    lock_method: Literal["brake_reg", "lock_mode"] = "lock_mode"
    unlock_check_timeout_s: float = 1.0
    unlock_poll_interval_s: float = 0.1
    relock_on_unlock_fail: bool = True
    verify_lock: bool = True
    lock_check_timeout_s: float = 1.0
    lock_poll_interval_s: float = 0.1
    #: 上锁确认闭合后，负载继续顶刹车的时间。0 表示不测刚性，上锁判定与原来一致。
    hold_after_lock_s: float = 2.0
    #: 保压时负载目标转速。符号就是顶的方向，应与 load.speed 同号。
    hold_speed: int = 1000
    #: 保压电流，单位 0.1A。加大这个值就是加大插梢盘上的扭矩。
    hold_current: int = 20
    #: 反馈转速绝对值大于该值才算打滑。等于该值不算。
    slip_rpm: int = 30
    hold_poll_s: float = 0.1
    pre_run_s: float = _PRE_RUN_S
    run_time_min_s: float = 1.0
    run_time_max_s: float = 2.0
    stop_before_lock_s: float = 3.0
    stop_accel: int = 50
    #: 电机应转动时，按该周期重发转速和电流。0 表示不重发，电机会转一下就停。
    keepalive_interval_s: float = 0.2
    hold_slice_s: float = 0.02
    lock_on_teardown: bool = True
    reconnect_delay_s: float = 0.5
    tested: MotorProfile = field(default_factory=lambda: MotorProfile(ModeV2.RUNNING, -1000, 50, 10))
    load: MotorProfile = field(default_factory=lambda: MotorProfile(ModeV2.PWR_PUSH, 1000, 50, 20))
    overheat: OverheatConfig = field(default_factory=OverheatConfig)

    def __post_init__(self) -> None:
        if self.cycles <= 0:
            raise ConfigError("brake_test.cycles 必须 > 0")
        if self.command_retries < 1:
            raise ConfigError("brake_test.command_retries 至少为 1")
        if self.run_time_max_s < self.run_time_min_s:
            raise ConfigError("brake_test.run_time_max_s 不能小于 run_time_min_s")
        if self.unlock_check_timeout_s <= 0 or self.lock_check_timeout_s <= 0:
            raise ConfigError("brake_test 解锁/上锁检测超时必须 > 0")
        if self.hold_slice_s <= 0:
            raise ConfigError("brake_test.hold_slice_s 必须 > 0")
        if self.hold_poll_s <= 0:
            raise ConfigError("brake_test.hold_poll_s 必须 > 0")
        if self.max_consecutive_failures < 0:
            raise ConfigError("brake_test.max_consecutive_failures 不能为负数")
        if self.slip_rpm < 0:
            raise ConfigError("brake_test.slip_rpm 不能为负数")
        if self.hold_current < 0:
            raise ConfigError("brake_test.hold_current 不能为负数")
        if self.hold_after_lock_s > 0 and self.hold_current <= 0:
            raise ConfigError("brake_test.hold_current 在保压开启时必须 > 0")
        if self.hold_after_lock_s > 0 and self.hold_speed == 0:
            raise ConfigError("brake_test.hold_speed 在保压开启时不能为 0")
        if self.hold_after_lock_s > 0 and self.hold_after_lock_s <= self.hold_poll_s * (_SLIP_SAMPLES - 1):
            raise ConfigError("brake_test.hold_after_lock_s 必须长于一拍采样间隔，否则确认不了打滑")
        negatives = [n for n in ("round_interval_s", "command_retry_delay_s", "unlock_poll_interval_s",
                                 "lock_poll_interval_s", "pre_run_s", "run_time_min_s", "stop_before_lock_s",
                                 "keepalive_interval_s", "reconnect_delay_s", "hold_after_lock_s")
                     if getattr(self, n) < 0]
        if negatives:
            raise ConfigError(f"brake_test 以下时间参数不能为负数: {negatives}")



class _OverheatInterrupt(Exception):
    """运行阶段检测到超温（内部控制流，仅在本模块内捕获）。"""


class _LoadRunAbort(Exception):
    """负载运行中错误码连续出现，结束本轮（内部控制流）。"""


class _DriveFaultStop(Exception):
    """负载没有转起来，或驱动故障、母线电压异常清除后又出现。本轮失败并停止后续轮次。"""


class _CommFuse:
    """同一台电机连续通信失败达到阈值时停止整次测试。

    一次计数是一条指令在协议重试用尽之后仍失败。另一台电机的成功不会把这一台的计数清掉。
    收尾期间暂停，避免停机指令再次触发熔断。
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.fails: dict[str, int] = {}
        self.tripped = False
        self._armed = True
        self._paused = 0

    def disarm(self) -> None:
        """收尾开始后不再熔断。"""
        self._armed = False

    def pause(self) -> None:
        """停机指令期间不计数。"""
        self._paused += 1

    def resume(self) -> None:
        """停机指令结束。disarm 之后仍然不再熔断。"""
        self._paused = max(0, self._paused - 1)

    def bind(self, label: str) -> Callable[[bool], None]:
        """给一台电机生成收发结果回调。

        :param label: 电机名称，写入熔断原因。
        :return: 供电机链路调用的回调，参数为该次收发是否成功。
        """

        def note(ok: bool) -> None:
            self._note(label, ok)

        return note

    def _note(self, label: str, ok: bool) -> None:
        """记录一台电机的一次收发。达到阈值时抛出 :class:`TestAbort`。

        :param label: 电机名称。
        :param ok: 该次收发是否成功。
        :return: 无。
        """
        if not self._armed or self._paused or self.limit <= 0:
            return
        if ok:
            self.fails[label] = 0
            return
        count = self.fails.get(label, 0) + 1
        self.fails[label] = count
        if count >= self.limit:
            self.tripped = True
            self._armed = False
            raise TestAbort(f"{label}连续通信失败 {count} 次")


def _brake_mech_fault(code: int | None) -> bool:
    """被测电机是否报了电磁刹车故障或离合器故障。

    堵转、过载、过流不算。那些位在保压里只说明力矩已经顶到刹车上。

    :param code: ``mcu_errcode`` 原值。没读到或为 0 时返回 False。
    :return: 含 bit11 或 bit13 时为 True。
    """
    if not code:
        return False
    return bool(int(code) & 0xFFFFFFFF & _BRAKE_MECH_MASK)


def _fmt_err(err: int | None) -> str:
    """把故障码格式化成带中文位名的说明。

    :param err: ``mcu_errcode`` 原值。``None`` 表示通信没读到。
    :return: 例如 ``0x2000（离合器故障）``；读失败时为 ``读取失败``。
    """
    return format_mcu_error(err)


# ============================================================ 压测循环
class BrakeLockUnlockCycle:
    def __init__(
        self,
        tested: MotorLink,
        load: MotorLink,
        cfg: BrakeTestConfig,
        *,
        sleep: Callable[[float], None] = responsive_sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        comm_fuse: _CommFuse | None = None,
    ) -> None:
        self.tested = tested
        self.load = load
        self.cfg = cfg
        self._fuse = comm_fuse or _CommFuse(0)
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self.rows: list[dict[str, Any]] = []
        self.unlock_attempts = 0
        self.unlock_success = 0
        self.lock_attempts = 0
        self.lock_success = 0
        self.overheat_interrupts = 0
        self.cooldowns = 0
        self.last_temps: dict[str, tuple[int, int]] = {}
        self._overheat_pending = False
        # 下一次重发转速的时刻。手动下发后由 _arm_keepalive 推后一个周期。
        self._next_keepalive = 0.0
        self._hold_keepalive_s: float | None = None
        self._load_error_streak = 0
        self._load_seen_zero = False
        self._load_sticky_logged = False
        self._drive_fault_cleared = False
        self._slip_streak = 0
        self._slip_who = ""
        self._slip_speed = 0
        self._hold_torque_logged = False
        self._saw_closed = False

    # ------------------------------------------------------------ StressCycle
    def setup(self) -> None:
        if self.cfg.clear_error_on_start:
            for link in (self.tested, self.load):
                link.clear_error()
                log.info(">>> %s启动时清除一次错误码", link.label)

    def run_cycle(self, index: int) -> CycleResult:
        row: dict[str, Any] = {"index": index}
        if self.cfg.overheat.enabled:
            self._precheck_temperature()
        abort_reason: str | None = None
        try:
            passed, detail = self._round(row)
        except _OverheatInterrupt as exc:
            self.overheat_interrupts += 1
            self._overheat_pending = True
            log.error("超温！%s，立即停止双机并上锁", exc)
            self._stop_all(lock=True)
            passed, detail = False, f"超温中断: {exc}"
            row["overheat"] = True
        except _DriveFaultStop as exc:
            log.error("%s，停止测试", exc)
            self._stop_all(lock=True)
            passed, detail = False, str(exc)
            abort_reason = str(exc)
        row["verdict"] = "PASS" if passed else "FAIL"
        row["detail"] = detail
        row.update({f"{k}_temp": f"{v[0]}/{v[1]}" for k, v in self.last_temps.items()})
        self.rows.append(row)
        self._log_rates(index)
        return CycleResult(
            index=index, passed=passed, detail=detail, data=row, abort_reason=abort_reason,
        )

    def teardown(self, summary: RunSummary) -> None:
        self._fuse.disarm()
        log.info(">>> 收尾：双机速度归零%s", "，被测电机上锁" if self.cfg.lock_on_teardown else "")
        self._stop_all(lock=self.cfg.lock_on_teardown)
        summary.extra.update(self.stats())
        self._hw_released = True

    # ------------------------------------------------------------ 统计
    @staticmethod
    def _rate(ok: int, total: int) -> str:
        return f"{ok}/{total} ({ok / total * 100:.1f}%)" if total else "0/0"

    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "解锁成功率": self._rate(self.unlock_success, self.unlock_attempts),
            "上锁成功率": self._rate(self.lock_success, self.lock_attempts),
        }
        if self.cfg.overheat.enabled:
            out["超温中断轮数"] = self.overheat_interrupts
            out["冷却等待次数"] = self.cooldowns
        return out

    def _log_rates(self, index: int) -> None:
        log.info(">>> 第 %d 轮完成 | 解锁: %s | 上锁: %s", index,
                 self._rate(self.unlock_success, self.unlock_attempts),
                 self._rate(self.lock_success, self.lock_attempts))

    # ------------------------------------------------------------ 单轮流程
    def _round(self, row: dict[str, Any]) -> tuple[bool, str]:
        """执行一轮解锁、对拖、上锁。负载错误码连续超限时本轮失败。

        :param row: 本轮要写入报告的字段，就地更新。
        :return: (是否通过, 说明)。
        """
        try:
            return self._round_body(row)
        except _LoadRunAbort as exc:
            log.error("%s，停止当前轮次", exc)
            self._zero_both()
            return False, str(exc)

    def _zero_both(self) -> None:
        """把两台电机的目标转速清成 0。先停负载，它是保压时的扭矩来源。

        通信失败只记日志。

        :return: 无。
        """
        cfg = self.cfg
        for link in (self.load, self.tested):
            try:
                link.set_speed(0, cfg.stop_accel, 0, retry=False)
            except ToolError as exc:
                log.error("%s停机失败: %s", link.label, exc)

    def _prepare_load(self) -> None:
        """负载每轮启动前清错。参考脚本清错后等 0.3 秒，有残留错误码再清一次。

        :return: 无。
        """
        if not self.cfg.clear_error_each_round:
            return
        load = self.load
        load.clear_error()
        self._sleep(_PREP_SETTLE_S)
        err = load.read_error_code()
        if err:
            log.warning("负载初始错误码 %s，再清一次", _fmt_err(err))
            load.clear_error()
        self._sleep(_PREP_SETTLE_S)

    def _round_body(self, row: dict[str, Any]) -> tuple[bool, str]:
        """单轮对拖本体。调用方负责把 :class:`_LoadRunAbort` 收成失败。

        :param row: 本轮报告字段。
        :return: (是否通过, 说明)。
        """
        cfg = self.cfg
        t, ld = self.tested, self.load
        self._load_error_streak = 0
        self._load_seen_zero = False
        self._load_sticky_logged = False
        self._drive_fault_cleared = False
        self._prepare_load()

        log.info(">>> 负载切换到推行模式")
        if not ld.set_run_mode(cfg.load.run_mode):
            return False, "负载无法切换到推行模式"
        log.info(">>> 负载启动（先速度%d，随后 %d rpm，电流%d）",
                 _LOAD_BOOT_SPEED, cfg.load.speed, cfg.load.current)
        if not ld.set_speed(_LOAD_BOOT_SPEED, cfg.load.accel, cfg.load.current):
            return False, "负载启动失败"
        row["load_started"] = True
        if cfg.pre_run_s > 0:
            self._send_speed(ld, cfg.load, retry=False)
            self._arm_keepalive(_PRE_RUN_KEEPALIVE_S)
            log.info(">>> 预运行 %.1fs，每 %.1fs 重发", cfg.pre_run_s, _PRE_RUN_KEEPALIVE_S)
            self._hold(cfg.pre_run_s, [(ld, cfg.load)], interval_s=_PRE_RUN_KEEPALIVE_S)
        else:
            self._send_speed(ld, cfg.load, retry=False)
            self._arm_keepalive()

        self.unlock_attempts += 1
        unlock_ok, unlock_detail = self._unlock(row)
        row["unlock_ok"] = unlock_ok
        if not unlock_ok:
            log.error("解锁失败：%s，停止当前轮次", unlock_detail)
            self._zero_both()
            if cfg.relock_on_unlock_fail:
                self._lock_command()
            return False, f"解锁失败: {unlock_detail}"
        self.unlock_success += 1

        log.info(">>> 被测切换到骑行模式，目标转速 %d", cfg.tested.speed)
        self._settle_before_mode(t)
        if not t.set_run_mode(cfg.tested.run_mode):
            self._zero_both()
            return False, "切换骑行模式失败"
        t.set_speed(cfg.tested.speed, cfg.tested.accel, cfg.tested.current)
        self._arm_keepalive()
        run_time = cfg.run_time_min_s
        if cfg.run_time_max_s > cfg.run_time_min_s:
            run_time = self._rng.uniform(cfg.run_time_min_s, cfg.run_time_max_s)
        row["run_time_s"] = round(run_time, 2)
        log.info(">>> 对拖运行 %.1fs（负载 %d rpm / 被测 %d rpm）", run_time, cfg.load.speed, cfg.tested.speed)
        self._hold(run_time, [(ld, cfg.load), (t, cfg.tested)])
        self._coast_load()

        lock_ok, lock_detail = self._lock(row)
        row["lock_ok"] = lock_ok
        if not lock_ok:
            self._zero_both()
            return False, f"上锁失败: {lock_detail}"
        self.lock_success += 1
        hold_ok, hold_detail = self._stall_hold(row)
        self._zero_both()
        if not hold_ok:
            return False, f"保压失败: {hold_detail}"
        if cfg.hold_after_lock_s > 0:
            return True, f"{unlock_detail}; {lock_detail}; {hold_detail}"
        return True, f"{unlock_detail}; {lock_detail}"

    def _settle_before_mode(self, link: MotorLink) -> None:
        """模式指令前清错并等待 0.2 秒。参考脚本每次切模式都这样做。

        :param link: 要清错的电机。
        :return: 无。
        """
        if not self.cfg.clear_error_before_unlock:
            return
        link.clear_error()
        self._sleep(_MODE_SETTLE_S)

    def _unlock(self, row: dict[str, Any]) -> tuple[bool, str]:
        cfg = self.cfg
        t = self.tested
        self._settle_before_mode(t)
        clutch = cfg.unlock_method != "brake_reg"
        log.info(">>> 执行解锁（%s）", "运行模式12" if clutch else "写刹车寄存器")
        if clutch:
            cmd_ok = t.set_run_mode(ModeV2.CLUTCH_OPEN)
        else:
            cmd_ok = t.write_brake(BrakeStateV2.OPENED)
        if not cmd_ok:
            return False, "打开刹车失败"

        start = self._clock()
        err: int | None = None
        brk: int | None = None
        load_run = [(self.load, cfg.load)]
        while self._clock() - start < cfg.unlock_check_timeout_s:
            # 轮询被测刹车时负载仍在推行，转速指令要继续重发
            self._pump_keepalive(load_run)
            err = t.read_error_code()
            brk = t.read_brake_state()
            log.info("解锁轮询: 错误码=%s, 刹车状态=%s", _fmt_err(err), brk)
            if err == 0 and brk == BrakeStateV2.OPENED:
                elapsed_ms = (self._clock() - start) * 1000
                row["unlock_ms"] = round(elapsed_ms, 1)
                log.info("解锁成功（错误码=0，刹车已打开）")
                return True, f"解锁成功({elapsed_ms:.0f}ms)"
            self._hold(cfg.unlock_poll_interval_s, load_run)
        row["unlock_err"] = _fmt_err(err)
        row["unlock_brake"] = brk
        return False, f"错误码={_fmt_err(err)}, 刹车状态={brk}"

    def _lock_command(self, *, retry: bool = True) -> bool:
        """给被测电机上锁。``retry=False`` 时只发一帧，用于通信已经中断后的收尾。

        :param retry: 是否按配置重试。
        :return: 指令是否成功。
        """
        if self.cfg.lock_method == "brake_reg":
            return self.tested.write_brake(BrakeStateV2.CLOSED, retry=retry)
        return self.tested.set_run_mode(ModeV2.LOCK, retry=retry)

    def _stopped(self, profile: MotorProfile) -> MotorProfile:
        """同一运行模式下的零转速配置，用来把已经停下的电机保持在 0。

        :param profile: 该电机对拖时的转速配置。
        :return: 转速和电流都为 0 的配置。
        """
        return MotorProfile(profile.run_mode, 0, self.cfg.stop_accel, 0)

    def _coast_load(self) -> None:
        """结束对拖：负载速度归零并等待转速回落，被测继续重发对拖转速。

        参考脚本先发一帧速度 0，轮询反馈转速直到低于 10rpm 或超时，再补 3 帧速度 0。
        等待期间不再给负载发运行转速。``stop_before_lock_s`` 为 0 时只发一帧归零，不判断转速。
        归零后第一次读到的转速仍低于 10rpm 时，视为对拖期间没有转起来。

        :return: 无。
        :raises _DriveFaultStop: 对拖结束时负载反馈转速仍低于停稳阈值。
        """
        cfg = self.cfg
        self.load.set_speed(0, cfg.stop_accel, 0)
        if cfg.stop_before_lock_s <= 0:
            return
        tested_run = [(self.tested, cfg.tested)]
        log.info(">>> 负载减速，被测保持 %d rpm，最多等待 %.1fs", cfg.tested.speed, cfg.stop_before_lock_s)
        start = self._clock()
        stopped = False
        saw_speed = False
        while self._clock() - start < cfg.stop_before_lock_s:
            speed = self.load.read_motor_speed()
            if speed is not None:
                if not saw_speed:
                    saw_speed = True
                    if abs(speed) < _LOAD_STOPPED_RPM:
                        raise _DriveFaultStop(
                            f"对拖结束时负载转速 {speed} rpm，低于 {_LOAD_STOPPED_RPM} rpm",
                        )
                elif abs(speed) < _LOAD_STOPPED_RPM:
                    log.info("负载转速已回落到 %d rpm", speed)
                    stopped = True
                    break
            remaining = cfg.stop_before_lock_s - (self._clock() - start)
            self._hold(min(0.1, remaining), tested_run)
        if not stopped:
            log.info("负载未在 %.1fs 内停稳，继续上锁", cfg.stop_before_lock_s)
        for _ in range(_POST_STOP_PULSES):
            self.load.set_speed(0, cfg.stop_accel, 0)
            self._hold(_POST_STOP_GAP_S, tested_run)

    def _lock(self, row: dict[str, Any]) -> tuple[bool, str]:
        """给被测电机上锁。锁车模式先清错，进入模式 3 后等 0.5 秒再读一次刹车。

        :param row: 失败时写入 ``lock_brake``。
        :return: (是否成功, 说明)。
        """
        cfg = self.cfg
        t = self.tested
        self._settle_before_mode(t)
        self.lock_attempts += 1
        by_mode = cfg.lock_method != "brake_reg"
        log.info(">>> 执行上锁（%s）", "运行模式3" if by_mode else "写刹车寄存器")
        if not self._lock_command():
            return False, "上锁指令失败"
        if not cfg.verify_lock:
            return True, "上锁指令已发送(未回读校验)"
        load_hold = [(self.load, self._stopped(cfg.load))]
        if by_mode:
            self._hold(_LOCK_SETTLE_S, load_hold)
            brk = t.read_brake_state()
            if brk == BrakeStateV2.CLOSED:
                log.info("刹车已闭合，上锁成功")
                return True, "上锁成功"
            row["lock_brake"] = brk
            log.error("刹车状态异常: %s，上锁失败", brk)
            return False, f"刹车状态={brk}"
        stopped = [(self.load, self._stopped(cfg.load)), (t, self._stopped(cfg.tested))]
        start = self._clock()
        brk: int | None = None
        while self._clock() - start < cfg.lock_check_timeout_s:
            self._pump_keepalive(stopped)
            brk = t.read_brake_state()
            if brk == BrakeStateV2.CLOSED:
                log.info("刹车已闭合，上锁成功")
                return True, "上锁成功"
            self._hold(cfg.lock_poll_interval_s, stopped)
        row["lock_brake"] = brk
        log.error("刹车状态异常: %s，上锁失败", brk)
        return False, f"刹车状态={brk}"

    def _stall_hold(self, row: dict[str, Any]) -> tuple[bool, str]:
        """锁死后让负载顶住刹车，看插梢盘会不会打滑。

        被测停在锁车模式，这段时间不给它发转速。负载按 ``hold_speed`` / ``hold_current``
        周期重发。转速连续两拍超过 ``slip_rpm``、刹车离开闭合，或被测报出刹车/离合器故障，
        本轮失败。堵转、过载、过流不单独判失败。

        :param row: 写入 ``hold_ok`` 和 ``hold_peak_rpm``。保压关闭时不写。
        :return: (是否守住, 说明)。关闭保压时视为通过。
        """
        cfg = self.cfg
        if cfg.hold_after_lock_s <= 0:
            return True, "未保压"
        speed = cfg.hold_speed
        current = cfg.hold_current
        accel = cfg.load.accel
        log.info(
            ">>> 刹车保压 %.1fs：负载 %d rpm / %.1fA，连续 %d 拍超过 %d rpm 视为打滑",
            cfg.hold_after_lock_s, speed, current / 10, _SLIP_SAMPLES, cfg.slip_rpm,
        )
        self._slip_streak = 0
        self._slip_who = ""
        self._slip_speed = 0
        self._hold_torque_logged = False
        self._saw_closed = False
        interval = cfg.keepalive_interval_s if cfg.keepalive_interval_s > 0 else cfg.hold_poll_s
        end = self._clock() + cfg.hold_after_lock_s
        next_cmd = self._clock()
        next_sample = self._clock()
        next_temp = self._clock()
        peak = 0
        saw_speed = False
        sent = False
        reason: str | None = None
        while self._clock() < end:
            now = self._clock()
            if now >= next_cmd:
                if self.load.set_speed(speed, accel, current, retry=False):
                    sent = True
                next_cmd = now + interval
            if now >= next_sample:
                sample, why = self._observe_hold()
                if sample is not None:
                    saw_speed = True
                    peak = max(peak, sample)
                if why:
                    reason = why
                    break
                next_sample = now + cfg.hold_poll_s
            if cfg.overheat.enabled and now >= next_temp:
                self._check_overheat()
                next_temp = now + cfg.overheat.check_interval_s
            self._sleep(min(cfg.hold_slice_s, max(0.0, end - self._clock())))
        row["hold_peak_rpm"] = peak
        if reason:
            row["hold_ok"] = False
            log.error("保压失败：%s", reason)
            return False, reason
        if not sent:
            row["hold_ok"] = False
            return False, "保压转速没有发出"
        if not saw_speed:
            row["hold_ok"] = False
            return False, "保压期间没有读到转速"
        if not self._saw_closed:
            row["hold_ok"] = False
            return False, "保压期间没有读到闭合的刹车"
        row["hold_ok"] = True
        log.info("保压通过，峰值转速 %d rpm", peak)
        return True, f"保压通过(峰值{peak}rpm)"

    def _observe_hold(self) -> tuple[int | None, str | None]:
        """读一次被测刹车、被测故障和两侧转速。

        :return: (本拍转速绝对值的最大值, 失败说明)。没读到转速时第一个值为 None。
                 没有失败时说明为 None。等于 ``slip_rpm`` 不算打滑。
        """
        cfg = self.cfg
        brake = self.tested.read_brake_state()
        if brake is not None and brake != BrakeStateV2.CLOSED:
            return None, f"刹车离开闭合({brake})"
        if brake == BrakeStateV2.CLOSED:
            self._saw_closed = True
        err = self.tested.read_error_code()
        if _brake_mech_fault(err):
            return None, f"被测刹车故障 {_fmt_err(err)}"
        self._note_hold_torque(self.load.read_error_code())
        peak: int | None = None
        over = False
        for link in (self.tested, self.load):
            speed = link.read_motor_speed()
            if speed is None:
                continue
            magnitude = abs(speed)
            peak = magnitude if peak is None else max(peak, magnitude)
            if magnitude > cfg.slip_rpm:
                over = True
                self._slip_who = link.label
                self._slip_speed = speed
        if over:
            self._slip_streak += 1
            if self._slip_streak >= _SLIP_SAMPLES:
                return peak, f"{self._slip_who}转速 {self._slip_speed} rpm，超过 {cfg.slip_rpm} rpm"
        elif peak is not None:
            self._slip_streak = 0
        return peak, None

    def _note_hold_torque(self, err: int | None) -> None:
        """堵转、过载或过流只记一笔，不结束保压。

        :param err: 负载电机故障码。没读到时忽略。
        :return: 无。
        """
        if self._hold_torque_logged or not err:
            return
        if int(err) & 0xFFFFFFFF & _HOLD_TORQUE_MASK:
            log.info("%s保压中出现 %s，转速没爬起来就继续", self.load.label, _fmt_err(err))
            self._hold_torque_logged = True

    # ------------------------------------------------------------ 运行保持 / 超温
    def _send_speed(self, link: MotorLink, prof: MotorProfile, *, retry: bool) -> bool:
        """下发转速。负载在运行转速下若读到错误码就清掉并重发。

        启动前就存在、清除后仍在的错误码只记录，不结束本轮。曾经读到 0 之后又连续
        出现的错误码达到上限时抛出 :class:`_LoadRunAbort`。驱动故障或母线电压异常在本轮
        已经清除过又出现时，抛出 :class:`_DriveFaultStop`。

        :param link: 目标电机。
        :param prof: 转速、加速度和电流。
        :param retry: 为 True 时按配置重试这一帧。
        :return: 转速帧是否发出成功。
        :raises _DriveFaultStop: 本轮驱动故障或母线电压异常清除后又出现。
        """
        ok = link.set_speed(prof.speed, prof.accel, prof.current, retry=retry)
        if link is not self.load or prof.speed == 0:
            return ok
        err = link.read_error_code()
        if not err:
            self._load_seen_zero = True
            self._load_error_streak = 0
            return ok
        if is_drive_fault(err) and self._drive_fault_cleared:
            raise _DriveFaultStop(f"负载故障清掉后又出现: {_fmt_err(err)}")
        log.warning("负载运行中错误码 %s，自动清除", _fmt_err(err))
        link.clear_error()
        self._sleep(0.1)
        link.set_speed(prof.speed, prof.accel, prof.current, retry=False)
        again = link.read_error_code()
        if not again:
            self._load_seen_zero = True
            self._load_error_streak = 0
            if is_drive_fault(err):
                self._drive_fault_cleared = True
            return ok
        if not self._load_seen_zero:
            if not self._load_sticky_logged:
                log.warning("负载错误码 %s 清除后仍在，继续本轮", _fmt_err(again))
                self._load_sticky_logged = True
            return ok
        self._load_error_streak += 1
        if self._load_error_streak >= _LOAD_ERROR_LIMIT:
            raise _LoadRunAbort(f"负载错误码连续出现 {self._load_error_streak} 次")
        return ok

    def _arm_keepalive(self, interval_s: float | None = None) -> None:
        """把下一次转速重发排到一个周期之后。

        刚手动下发过转速时调用，避免同一时刻连发两帧。

        :param interval_s: 这一段使用的重发周期。省略时用 ``keepalive_interval_s``。
        :return: 无。
        """
        ka = self.cfg.keepalive_interval_s if interval_s is None else interval_s
        self._next_keepalive = self._clock() + ka if ka > 0 else self._clock()

    def _keepalive_interval(self) -> float:
        """当前这段等待使用的重发周期。

        :return: 秒。``_hold`` 传入的周期优先于配置里的 ``keepalive_interval_s``。
        """
        if self._hold_keepalive_s is not None:
            return self._hold_keepalive_s
        return self.cfg.keepalive_interval_s

    def _pump_keepalive(self, running: list[tuple[MotorLink, MotorProfile]]) -> None:
        """到点则给仍应转动的电机重发转速和电流。

        参考脚本在对拖窗口里大约每 0.2 秒重发一次，预运行是每 0.1 秒。
        周期为 0，或 ``running`` 为空时不发。

        :param running: 当前应保持转动的电机及目标转速。
        :return: 无。
        """
        ka = self._keepalive_interval()
        if ka <= 0 or not running:
            return
        now = self._clock()
        if now < self._next_keepalive:
            return
        for link, prof in running:
            self._send_speed(link, prof, retry=False)
        self._next_keepalive = now + ka

    def _hold(
        self,
        seconds: float,
        running: list[tuple[MotorLink, MotorProfile]],
        *,
        interval_s: float | None = None,
    ) -> None:
        """等待 ``seconds`` 秒，等待期间重发转速并检测超温。

        超温时抛出 :class:`_OverheatInterrupt`。不重发且未开超温保护时，一次睡完。

        :param seconds: 等待秒数，小于等于 0 时立即返回。
        :param running: 这段时间里应保持转动的电机及其转速配置。
        :param interval_s: 本段重发周期。省略时用 ``keepalive_interval_s``。
        :return: 无。
        """
        if seconds <= 0:
            return
        cfg = self.cfg
        ka = cfg.keepalive_interval_s if interval_s is None else interval_s
        if not cfg.overheat.enabled and ka <= 0:
            self._sleep(seconds)
            return
        previous = self._hold_keepalive_s
        self._hold_keepalive_s = ka
        try:
            end = self._clock() + seconds
            next_temp = self._clock()
            while self._clock() < end:
                now = self._clock()
                self._pump_keepalive(running)
                if cfg.overheat.enabled and now >= next_temp:
                    self._check_overheat()
                    next_temp = now + cfg.overheat.check_interval_s
                self._sleep(min(cfg.hold_slice_s, max(0.0, end - self._clock())))
        finally:
            self._hold_keepalive_s = previous

    def _read_temps(self) -> dict[str, tuple[int, int] | None]:
        temps: dict[str, tuple[int, int] | None] = {}
        for key, link in (("tested", self.tested), ("load", self.load)):
            value = link.read_temperatures()
            temps[key] = value
            if value is not None:
                self.last_temps[key] = value
        return temps

    def _hot_reason(self, temps: Mapping[str, tuple[int, int] | None]) -> str | None:
        oh = self.cfg.overheat
        for key, value in temps.items():
            if value is None:
                continue
            mos, motor = value
            if mos > oh.mos_limit or motor > oh.motor_limit:
                label = self.tested.label if key == "tested" else self.load.label
                return f"{label} MOSFET:{mos}℃ 电机:{motor}℃"
        return None

    def _check_overheat(self) -> None:
        reason = self._hot_reason(self._read_temps())
        if reason:
            raise _OverheatInterrupt(reason)

    def _precheck_temperature(self) -> None:
        reason = self._hot_reason(self._read_temps())
        if reason or self._overheat_pending:
            if reason:
                log.warning("轮次开始前温度超限: %s", reason)
            self._cooldown()

    def _cooldown(self) -> None:
        oh = self.cfg.overheat
        self.cooldowns += 1
        log.warning(">>> 超温暂停：电机已停止，等待双方温度恢复 (MOSFET<%g℃ 且 电机<%g℃)...",
                    oh.mos_recover, oh.motor_recover)
        self._stop_all(lock=False)
        start = self._clock()
        failures = 0
        while True:
            temps = self._read_temps()
            if any(v is None for v in temps.values()):
                failures += 1
                log.warning("冷却期间温度读取失败（连续 %d 次）", failures)
                if failures >= oh.max_read_failures:
                    raise TestAbort(f"温度连续读取失败 {failures} 次，无法监控温度")
            else:
                failures = 0
                if all(v[0] < oh.mos_recover and v[1] < oh.motor_recover for v in temps.values() if v):
                    log.info("温度已恢复，继续测试: %s", temps)
                    self._overheat_pending = False
                    return
                log.info("冷却中: %s", temps)
            if oh.cooldown_timeout_s > 0 and self._clock() - start >= oh.cooldown_timeout_s:
                raise TestAbort(f"超温冷却超过 {oh.cooldown_timeout_s:g}s 仍未恢复")
            self._sleep(oh.cooldown_poll_s)

    def _stop_all(self, *, lock: bool) -> None:
        """尽力把双机恢复到安全状态，任何异常只记录。

        先停负载，再停被测。通信熔断已经发生时，每台只试一次零速和一次上锁。
        """
        quick = self._fuse.tripped
        self._fuse.pause()
        try:
            for link in (self.load, self.tested):
                for _ in range(1 if quick else 3):
                    try:
                        if link.set_speed(0, self.cfg.stop_accel, 0, retry=False):
                            break
                    except ToolError as exc:
                        log.error("%s停机失败: %s", link.label, exc)
                        break
                    self._sleep(0.1)
            if lock:
                try:
                    self._lock_command(retry=not quick)
                except ToolError as exc:
                    log.error("%s上锁失败（请人工确认刹车状态）: %s", self.tested.label, exc)
        finally:
            self._fuse.resume()


# ============================================================ 应用入口
CodecFactory = Callable[[Path], Any]

REPORT_COLUMNS = ["index", "verdict", "detail", "load_started", "unlock_ok", "unlock_ms", "unlock_err",
                  "unlock_brake", "run_time_s", "lock_ok", "lock_brake", "hold_ok", "hold_peak_rpm",
                  "overheat", "tested_temp", "load_temp"]


def _default_codec(dll_path: Path) -> Any:
    """按 R3 协议版本加载 region 编解码器。

    :param dll_path: region DLL 路径。
    :return: 与 :data:`R3.version` 对应的编解码器。
    """
    return make_region_codec(dll_path, R3.version)


def write_reports(ctx: RunContext, cycle: BrakeLockUnlockCycle, summary: RunSummary) -> None:
    if ctx.run_dir is None or not cycle.rows:
        return
    write_csv(ctx.run_dir / "brake_lock_unlock.csv", cycle.rows, REPORT_COLUMNS)
    head = {
        "目标轮数": summary.target_cycles, "已执行": summary.executed,
        "通过": summary.passed, "失败": summary.failed, **cycle.stats(),
    }
    if summary.abort_reason:
        head["熔断原因"] = summary.abort_reason
    if summary.error:
        head["程序异常"] = summary.error
    write_html(ctx.run_dir / "brake_lock_unlock.html", title="电磁刹车解锁/上锁成功率测试", summary=head,
               rows=cycle.rows, columns=REPORT_COLUMNS)


def run(
    settings: AppSettings,
    ctx: RunContext,
    *,
    codec_factory: CodecFactory | None = None,
    serial_factory: Any = None,
    sleep: Callable[[float], None] = responsive_sleep,
    clock: Callable[[], float] = time.monotonic,
    rng: random.Random | None = None,
    stop_event: threading.Event | None = None,
) -> int:
    proto = settings.section("protocol", RegionProtocolConfig)
    cfg = settings.section("brake_test", BrakeTestConfig)
    make_codec = codec_factory or _default_codec
    tested_codec = make_codec(proto.dll_path)
    load_codec = make_codec(proto.dll_path)

    with HardwareContext() as hw:
        tested_tr = open_serial(settings, "tested", factory=serial_factory)
        hw.enter_resource(tested_tr)
        load_tr = open_serial(settings, "load", exclude=[tested_tr.port], factory=serial_factory)
        hw.enter_resource(load_tr)

        fuse = _CommFuse(cfg.max_consecutive_failures)

        def _link(codec: Any, transport: Any, label: str, name: str) -> MotorLink:
            client = build_region_client(
                codec, transport, dev_id=proto.dev_id, rx_timeout_s=proto.rx_timeout_s,
                retries=proto.retries, retry_delay_s=proto.retry_delay_s, name=name,
            )
            return MotorLink(client, label, retries=cfg.command_retries, retry_delay_s=cfg.command_retry_delay_s,
                             reconnect_delay_s=cfg.reconnect_delay_s, sleep=sleep, on_result=fuse.bind(label))

        cycle = BrakeLockUnlockCycle(
            _link(tested_codec, tested_tr, "被测电机", "tested"),
            _link(load_codec, load_tr, "负载电机", "load"),
            cfg, sleep=sleep, clock=clock, rng=rng, comm_fuse=fuse,
        )
        log.info(
            "电磁刹车解锁/上锁成功率测试：被测 %s | 负载 %s | 目标 %d 轮 | 连续通信失败熔断 %s | 超温保护 %s | 转速重发 %s",
            tested_tr.port, load_tr.port, cfg.cycles,
            f"每台 {cfg.max_consecutive_failures} 次" if cfg.max_consecutive_failures else "关闭",
            "开启" if cfg.overheat.enabled else "关闭",
            f"每 {cfg.keepalive_interval_s:g}s" if cfg.keepalive_interval_s > 0 else "关闭",
        )
        if cfg.hold_after_lock_s > 0:
            log.info(
                "锁死后保压 %.1fs：负载 %d rpm / %.1fA，转速连续 %d 拍超过 %d rpm 判打滑",
                cfg.hold_after_lock_s, cfg.hold_speed, cfg.hold_current / 10, _SLIP_SAMPLES, cfg.slip_rpm,
            )

        def _safe_motors() -> None:
            """串口关闭前把双机速度归零。teardown 已做完时不再重复发令。"""
            if getattr(cycle, "_hw_released", False):
                return
            cycle._stop_all(lock=cfg.lock_on_teardown)

        hw.register_emergency_stop(_safe_motors, name="motors-safe")
        runner = StressRunner(
            cycle, cfg.cycles, station=settings.station, stop_on_fail=cfg.stop_on_fail,
            max_consecutive_failures=cfg.max_consecutive_failures or None,
            interval_s=cfg.round_interval_s, stop_event=stop_event,
        )
        summary = runner.run()

    write_reports(ctx, cycle, summary)
    return summary.exit_code
