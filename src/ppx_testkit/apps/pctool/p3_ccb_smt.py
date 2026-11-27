"""P3 CCB SMT 上位机：逐轮键入递增序列号，并按右下角大字判断结果。

大字三种颜色对应三种状态：绿色「通过」、红色「不通过」、黑色「测试中」。
旁边的「通过: N / 不通过: N」会滞后，不能用来判断这一轮。
回车后屏幕上可能还留着上一轮的结果。看到「测试中」之前，通过和不通过都忽略。
看到「通过」或「不通过」立刻下一轮；从开始等待算起最长 90 秒，到点也进入下一轮。

序列号从配置起点开始，每进入一次「测试中」就把尾数 +1 写进状态文件。
下次再执行脚本时从文件里的号继续，例如 ``...001`` 之后是 ``...002``、``...003``。
没进入「测试中」的轮次不消耗序列号，下一轮仍用同一条。

运行::

    ppx-test run p3_ccb_smt

开始前有倒计时，请把光标点进序列号输入框，并让右下角大字露在前面。
Ctrl+C 或网页停止会在当前等待分段结束后退出。
"""

from __future__ import annotations

import datetime as _dt
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ppx_testkit.apps.pctool.barcode_type_loop import (
    CycleVerdict,
    StatusReader,
    TextTyper,
)
from ppx_testkit.core.registry import register_tool
from ppx_testkit.core.runner.result import RunSummary
from ppx_testkit.exceptions import ConfigError, WindowNotFoundError
from ppx_testkit.logger import RunContext
from ppx_testkit.settings import AppSettings
from ppx_testkit.utils.sn import increment_serial
from ppx_testkit.utils.timing import responsive_sleep

log = logging.getLogger(__name__)

# 连续这么多轮都没进入「测试中」，就不再往下键入。焦点丢了或结果区被挡住时，继续跑完没有意义。
_START_MISS_LIMIT = 3

_STATUS_LABEL = {"pass": "通过", "fail": "不通过", "running": "测试中", "unknown": "未识别"}
_VERDICT_LABEL = {"pass": "通过", "fail": "不通过", "timeout": "超时", "not_started": "未开始"}


@dataclass(frozen=True)
class P3CcbSmtConfig:
    """P3 CCB SMT 的序列号起点、轮数、结果区域和等待上限。"""

    sn_base: str = "2020005002R309GD006700001"
    # 下一条要键入的序列号。相对项目根目录。空字符串表示不落盘，每次从 sn_base 开始。
    sn_state: str = "logs/p3_ccb_smt/next_sn.txt"
    cycles: int = 1000
    # 从回车后开始计算。出现「通过」或「不通过」立刻结束本轮，不等满这段时间。
    wait_s: float = 90.0
    startup_delay_s: float = 5.0
    type_interval_s: float = 0.03
    poll_s: float = 0.5
    # 回车后这么久还没变成「测试中」，认为这一轮没有开始，序列号留到下一轮再用。
    arm_timeout_s: float = 20.0
    window_title: str = "P3_CCB"
    # 相对整个窗口的左、上、右、下。对准右下角结果大字，避开左侧绿色 PASS 圆点。
    verdict_roi: tuple[float, float, float, float] = (0.70, 0.78, 0.98, 0.96)

    def __post_init__(self) -> None:
        if _split_suffix(self.sn_base.strip()) is None:
            raise ConfigError(f"stress.sn_base 末尾必须是数字，才能逐轮 +1，实际 {self.sn_base!r}")
        if not str(self.window_title).strip():
            raise ConfigError("stress.window_title 不能为空")
        if self.cycles <= 0:
            raise ConfigError(f"stress.cycles 必须 > 0，实际 {self.cycles}")
        for name in ("wait_s", "startup_delay_s", "type_interval_s", "poll_s", "arm_timeout_s"):
            if getattr(self, name) < 0:
                raise ConfigError(f"stress.{name} 不能为负数，实际 {getattr(self, name)}")
        if self.wait_s <= 0 or self.poll_s <= 0 or self.arm_timeout_s <= 0:
            raise ConfigError("stress.wait_s、poll_s、arm_timeout_s 必须 > 0")
        left, top, right, bottom = self.verdict_roi
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise ConfigError(
                "stress.verdict_roi 必须是 0 到 1 之间、左上小于右下的四个比例，"
                f"实际 {self.verdict_roi}"
            )


@dataclass
class SmtLoopResult:
    """循环结束后的统计、逐轮记录，以及下一次要键入的序列号。"""

    summary: RunSummary
    rows: list[dict[str, Any]] = field(default_factory=list)
    next_sn: str = ""


def _split_suffix(sn: str) -> tuple[str, str] | None:
    """拆出末尾连续数字，供比较和递增。

    :param sn: 完整序列号。
    :return: ``(前缀, 数字段)``。末尾没有数字时返回 None。
    """
    end = len(sn)
    while end > 0 and sn[end - 1].isdigit():
        end -= 1
    digits = sn[end:]
    if not digits:
        return None
    return sn[:end], digits


def resolve_sn(sn_base: str, stored: str | None) -> str:
    """决定这一次从哪条序列号开始。

    状态文件里的号更大时沿用它，避免下次执行重复已经键入过的尾数。
    前缀不同、文件为空，或配置起点不小于文件中的号时，用配置起点。

    :param sn_base: 配置里的起始序列号。
    :param stored: 状态文件中的下一条序列号。没有时为 None。
    :return: 本轮要键入的序列号。
    """
    base = sn_base.strip()
    if stored is None or not stored.strip():
        return base
    saved = stored.strip()
    base_parts = _split_suffix(base)
    saved_parts = _split_suffix(saved)
    if base_parts is None or saved_parts is None:
        return base
    base_prefix, base_digits = base_parts
    saved_prefix, saved_digits = saved_parts
    if saved_prefix != base_prefix:
        return base
    if int(saved_digits) > int(base_digits):
        return saved
    return base


def load_stored_sn(path: Path | None) -> str | None:
    """读取上次记下的下一条序列号。

    :param path: 状态文件。空或文件不存在时返回 None。
    :return: 文件第一行去掉空白后的序列号。读失败或内容为空时返回 None。
    """
    if path is None or not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        log.exception("序列号进度读取失败，改从配置起点开始: %s", path)
        return None
    for line in lines:
        text = line.strip()
        if text:
            return text
    return None


def store_next_sn(path: Path | None, sn: str) -> None:
    """把下一条要键入的序列号写进状态文件。

    先写临时文件再替换，避免写到一半时进程退出，下次读到半条序列号。

    :param path: 状态文件。空则不写。
    :param sn: 下一次执行要用的完整序列号。
    """
    if path is None:
        return
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(sn + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError:
        log.exception("序列号进度写入失败: %s", path)


def await_smt_verdict(
    read: Callable[[], str],
    sleep: Callable[[float], None],
    *,
    index: int,
    total: int,
    arm_s: float,
    wait_s: float,
    poll_s: float,
    clock: Callable[[], float],
    on_armed: Callable[[], None] | None = None,
) -> CycleVerdict:
    """等这一轮的右下角大字，最多 ``wait_s`` 秒。

    上一轮的「通过」或「不通过」会留在屏幕上。看到「测试中」之前，这两种结果都忽略。
    变成「通过」或「不通过」立刻返回，不等满 ``wait_s``。
    一直没进入「测试中」时，``arm_s`` 到了就返回，不再把剩余时间睡完。
    ``sleep`` 必须让 ``clock`` 往前走。

    :param read: 读取当前大字状态，取值为 pass / fail / running / unknown。
    :param sleep: 两次查看之间的等待。
    :param index: 当前轮次，从 1 开始，只用于日志。
    :param total: 计划轮数。
    :param arm_s: 回车后多久还没进入「测试中」就结束这一轮。不会超过 ``wait_s``。
    :param wait_s: 从开始等待算起的最长秒数。到点还没有通过或不通过就返回超时。
    :param poll_s: 查看间隔秒数。
    :param clock: 单调时钟。
    :param on_armed: 第一次看到「测试中」时调用，用来把下一条序列号落盘。
    :return: ``pass`` / ``fail`` / ``timeout`` / ``not_started``。
    """
    start = clock()
    armed_at: float | None = None
    last_log = start
    arm_limit = min(arm_s, wait_s)
    while True:
        status = read()
        now = clock()
        elapsed = now - start
        if armed_at is None and status == "running":
            armed_at = now
            log.info("第 %d/%d 轮已进入测试中", index, total)
            if on_armed is not None:
                on_armed()
        if armed_at is not None and status in ("pass", "fail"):
            return status
        if elapsed >= wait_s:
            return "timeout" if armed_at is not None else "not_started"
        if armed_at is None and elapsed >= arm_limit:
            return "not_started"
        if now - last_log >= 10:
            log.info(
                "第 %d/%d 轮仍在等待，已 %.0f 秒，当前状态：%s",
                index,
                total,
                elapsed,
                _STATUS_LABEL.get(status, status),
            )
            last_log = now
        sleep(poll_s)


def _detail(verdict: CycleVerdict, cfg: P3CcbSmtConfig) -> str:
    """把这一轮结论写成报告里的一句说明。

    :param verdict: 等待函数返回的结论。
    :param cfg: 用来带上实际的等待上限。
    :return: 中文说明。
    """
    if verdict == "pass":
        return "右下角为通过"
    if verdict == "fail":
        return "右下角为不通过"
    if verdict == "timeout":
        return f"{cfg.wait_s:g} 秒内未出现通过或不通过"
    return f"{min(cfg.arm_timeout_s, cfg.wait_s):g} 秒内没有进入测试中"


def run_smt_loop(
    cfg: P3CcbSmtConfig,
    *,
    type_text: TextTyper,
    read_status: StatusReader,
    sleep: Callable[[float], None] = responsive_sleep,
    clock: Callable[[], float] | None = None,
    station: str = "p3_ccb_smt",
    before_type: Callable[[], None] | None = None,
    state_path: Path | None = None,
) -> SmtLoopResult:
    """按递增序列号循环键入，并用上位机大字统计通过率。

    看到「测试中」后才把尾数 +1 记入状态文件。没开始的轮次下次仍用同一条序列号。
    网页点「开始」时焦点常留在浏览器上，``before_type`` 用来在送键前把上位机拉到前台。

    :param cfg: 序列号起点、轮数、结果区域和等待上限。
    :param type_text: 实际送键函数。测试里换成记录调用的假对象。
    :param read_status: 读取右下角大字。测试里换成按脚本返回的假对象。
    :param sleep: 可中断等待。主线程长等待应能响应停止信号，并且要让 ``clock`` 前进。
    :param clock: 单调时钟。空则用 ``time.monotonic``。
    :param station: 写入统计摘要的工位名。
    :param before_type: 每次键入前调用。空则直接送键。
    :param state_path: 下一条序列号的保存位置。空则只在本次进程内递增。
    :return: 汇总、逐轮记录，以及下一次要键入的序列号。用户中途停止时 ``summary.interrupted`` 为 True。
    """
    now = clock or time.monotonic
    summary = RunSummary(station=station, target_cycles=cfg.cycles)
    rows: list[dict[str, Any]] = []
    result = SmtLoopResult(summary=summary, rows=rows)
    started = now()
    current = resolve_sn(cfg.sn_base, load_stored_sn(state_path))
    result.next_sn = current
    log.info(
        "起始序列号 %s，每轮尾数 +1。出现「通过」或「不通过」立刻下一轮，最长 %.0f 秒",
        current,
        cfg.wait_s,
    )
    if state_path is not None:
        log.info("下一条序列号记在 %s，下次启动从这里继续", state_path)
    completed = 0
    misses = 0
    try:
        if cfg.startup_delay_s > 0:
            log.info("请在 %.0f 秒内点击序列号输入框。到点后会键入并回车", cfg.startup_delay_s)
            sleep(cfg.startup_delay_s)
        for index in range(1, cfg.cycles + 1):
            sn = current
            log.info("第 %d/%d 轮：键入 %s 并回车", index, cfg.cycles, sn)
            cycle_started = now()
            if before_type is not None:
                before_type()
            type_text(sn, interval=cfg.type_interval_s, enter=True)

            def commit_next(serial: str = sn) -> None:
                """这一轮已经进入测试中，把下一条序列号记下来。

                :param serial: 本轮刚键入的序列号。默认取本轮的值，避免循环变量延后绑定。
                """
                nonlocal current
                nxt = increment_serial(serial)
                current = nxt
                result.next_sn = nxt
                store_next_sn(state_path, nxt)
                log.info("下一条序列号 %s", nxt)

            verdict = await_smt_verdict(
                read_status.read,
                sleep,
                index=index,
                total=cfg.cycles,
                arm_s=cfg.arm_timeout_s,
                wait_s=cfg.wait_s,
                poll_s=cfg.poll_s,
                clock=now,
                on_armed=commit_next,
            )
            elapsed = now() - cycle_started
            passed = verdict == "pass"
            summary.executed += 1
            if passed:
                summary.passed += 1
                misses = 0
            else:
                summary.failed += 1
                misses = misses + 1 if verdict == "not_started" else 0
            detail = _detail(verdict, cfg)
            rows.append({
                "cycle": index,
                "sn": sn,
                "verdict": "PASS" if passed else "FAIL",
                "detail": detail,
                "duration_s": round(elapsed, 1),
            })
            completed = index
            log.info(
                "第 %d/%d 轮结果：%s，序列号 %s，用时 %.0f 秒，%s | 通过 %d / 失败 %d | 通过率 %.1f%%",
                index,
                cfg.cycles,
                _VERDICT_LABEL[verdict],
                sn,
                elapsed,
                detail,
                summary.passed,
                summary.failed,
                summary.pass_rate,
            )
            if misses >= _START_MISS_LIMIT:
                summary.aborted = True
                summary.abort_reason = (
                    f"连续 {misses} 轮没有进入测试中。"
                    "请确认光标仍在序列号输入框内，且右下角结果没有被挡住。"
                )
                log.error(summary.abort_reason)
                break
    except KeyboardInterrupt:
        summary.interrupted = True
        log.info("已停止，完成 %d/%d 轮", completed, cfg.cycles)
    else:
        if summary.aborted:
            log.info("提前结束，完成 %d/%d 轮", completed, cfg.cycles)
        elif summary.error is None:
            log.info("全部完成，共 %d 轮", completed)
    summary.extra["下一条序列号"] = result.next_sn
    summary.duration_s = now() - started
    summary.ended_at = _dt.datetime.now().isoformat(timespec="seconds")
    log.info("\n%s", summary.render())
    return result


def _window_missing_message(title: str, probe: Any) -> str:
    """拼出找不到上位机时的说明，并附上当前能看到的窗口标题。

    :param title: 配置里的标题片段。
    :param probe: 提供 ``titles(limit=...)`` 的窗口探测器。没有该方法时只写配置标题。
    :return: 给操作员看的错误文本。
    """
    names: list[str] = []
    list_titles = getattr(probe, "titles", None)
    if callable(list_titles):
        try:
            names = list(list_titles(limit=30))
        except Exception:  # noqa: BLE001 - 枚举失败时仍要报告原来的窗口没找到
            log.debug("枚举窗口标题失败", exc_info=True)
    extra = f" 当前能看到的窗口：{' | '.join(names)}。" if names else ""
    return (
        f"找不到标题包含「{title}」的窗口。请先打开 P3 CCB SMT 上位机，并保持右下角结果可见。"
        f"若标题不同，修改 stress.window_title。{extra}"
    )


@register_tool("pctool.p3_ccb_smt", description="P3 CCB SMT 上位机扫码")
def run(settings: AppSettings, ctx: RunContext) -> int:
    """读取工位配置，按递增序列号循环键入，并用右下角大字统计通过率。

    :param settings: 合并后的工位配置。
    :param ctx: 本次运行目录，日志和报告写在这里。
    :return: 全部通过为 0，有失败或无法开始为 1，用户中断为 130。
    """
    cfg = settings.section("stress", P3CcbSmtConfig, required=False)
    from ppx_testkit.apps.pctool.barcode_type_loop import WindowStampReader, grab_window
    from ppx_testkit.apps.pctool.common import write_reports
    from ppx_testkit.core.gui.process import TitleWindowProbe
    from ppx_testkit.core.gui.screen import type_literal
    from ppx_testkit.utils.paths import resolve_path

    if ctx.run_dir is not None:
        log.info("日志目录: %s", ctx.run_dir)
    title = cfg.window_title.strip()
    probe = TitleWindowProbe()
    if probe.rect(title) is None:
        raise WindowNotFoundError(_window_missing_message(title, probe))
    reader = WindowStampReader(title, cfg.verdict_roi, probe, grab_window)
    state_path = resolve_path(cfg.sn_state.strip()) if cfg.sn_state.strip() else None

    def before_type() -> None:
        """焦点不在上位机上时，先把它拉到前台，避免序列号打进浏览器。"""
        try:
            if probe.is_foreground(title):
                return
        except Exception:  # noqa: BLE001 - 判断前台失败时仍尝试激活
            log.debug("判断前台窗口失败", exc_info=True)
        probe.activate(title)

    outcome = run_smt_loop(
        cfg,
        type_text=type_literal,
        read_status=reader,
        sleep=responsive_sleep,
        station=settings.station,
        before_type=before_type,
        state_path=state_path,
    )
    write_reports(
        ctx,
        "report",
        title=f"{settings.station} P3 CCB SMT",
        rows=outcome.rows,
        summary=outcome.summary.to_dict(),
        columns=["cycle", "sn", "verdict", "detail", "duration_s"],
        summary_name="summary.json",
    )
    return outcome.summary.exit_code
