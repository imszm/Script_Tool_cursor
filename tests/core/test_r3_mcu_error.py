"""R3 mcu_errcode 按 WARNING_MOTOR_FLG / WARNING_BOARD_FLG 解码。"""

from __future__ import annotations

from ppx_testkit.profiles.r3 import format_mcu_error


def test_absent_and_clear() -> None:
    assert format_mcu_error(None) == "读取失败"
    assert format_mcu_error(0) == "0x0"


def test_codes_seen_on_brake_bench() -> None:
    """抱闸压测日志里实际出现过的码。"""
    assert format_mcu_error(0x2000) == "0x2000（离合器故障）"
    assert format_mcu_error(0x40000) == "0x40000（母线电压过高）"
    assert format_mcu_error(0x80000) == "0x80000（母线电压过低）"
    assert format_mcu_error(0x200000) == "0x200000（通信故障）"
    assert format_mcu_error(0x280000) == "0x280000（通信故障，母线电压过低）"


def test_motor_and_board_bits_keep_their_names() -> None:
    assert format_mcu_error(0x4) == "0x4（堵转）"
    assert format_mcu_error(0x800) == "0x800（电磁刹车故障）"
    assert format_mcu_error(0x443) == "0x443（传感器初始化失败，传感器故障，电机温度过低，电机温度过高）"
    assert format_mcu_error(0x30000) == "0x30000（板温过低，板温过高）"
    assert format_mcu_error(0x100000) == "0x100000（未命名 bit20）"
    assert format_mcu_error(0x400000) == "0x400000（空转）"


def test_unknown_high_bits_stay_unnamed() -> None:
    assert format_mcu_error(0x1000000) == "0x1000000（未定义 bit24）"
    assert format_mcu_error(0x80000000) == "0x80000000（未定义 bit31）"
