# 项目概述

康养代步设备（L5 / R3 / W3 / P3）自动化测试框架。Python 3.11 及以上。入口是 `ppx-test`（`ppx_testkit.cli:main`）和 `python -m ppx_testkit`。

# 常用命令

- `ppx-test list` 列出工位，`ports` 列出串口，`show` 打印合并后的生效配置，`run` 运行工位，`ui` 打开本机网页运行台。
- 本地门禁：`pytest --ignore=tests/hardware` 与 `ruff check .`。`pyproject.toml` 已默认跳过 `hardware` 标记，单测超时 120 秒。
- GitHub Actions 在 ubuntu 与 windows 上用 Python 3.11 安装 `-e ".[report,dev]"`，执行 `ruff check src tests` 与 `python -m pytest -q`。

# 目录职责

| 目录 | 职责 |
| --- | --- |
| `core/` | 串口、继电器、GUI、监控、C DLL 协议、报告、Runner。禁止 L5/R3/W3/P3 常量、寄存器地址和专属业务。 |
| `profiles/` | `l5` / `p3` / `r3` / `w3` 的机型差异：DLL 路径、节点 ID、寄存器表、按键/菜单枚举、通道状态机。W3 没有 region DLL。 |
| `apps/` | 各工站业务流程，按 `assembly/` `charge/` `fct/` `lamp/` `motor/` `pctool/` `power_cycle/` `servo/` `whitebox/` `calculators/` 划分。工位只编排：只读配置、组装 core 对象、按步骤执行，不组 DLL 报文，不直接调用 pyserial / ctypes。 |
| `cli.py`、`settings.py`、`station_schema.py`、`logger.py`、`exceptions.py`、`exit_codes.py`、`utils/` | 入口、配置合并与校验、日志目录、异常与退出码、通用工具（timing / paths / sn / notify / ansi）。不做硬件操作。 |
| `web/` | 参数、配置、会话、状态展示。不做硬件操作。 |

# 已废弃路径

不要新增或恢复以下路径：

- 根目录 `main.py`、`core/`、`cases/`、`tools/`
- 已删除的 `L5*`、`R3*`、`P3*`
- `Tool/`、`ppx_testkit.tools`
- `src/ppx_testkit/stations/`（不要另起一套并行工位目录）

调用方和 `station_schema.py` 从 `apps.<app>` 导入，不要再复制一份业务逻辑。

# 应用契约与关键接口

- `run(settings, ctx) -> int`。`ctx` 提供 `write_text`、`write_json`、`artifact`。
- 退出码：0 通过，1 失败，2 配置错误，3 硬件或通信故障，130 中断。`ConfigError` 得到 2，其他 `ToolError` 得到 3，`KeyboardInterrupt` 得到 130，未预期异常得到 1；`resolve_runner` 抛 `ImportError` 时得到 2。
- `open_serial(settings, "<名字>")` 的名字必须与工位 yaml 的 `serial` 键一致。另有 `relay_from_settings`、`keyword_evaluator`。`resolve_runner` 先查注册表，再导入 `ppx_testkit.apps.<app>`。
- `StressRunner`：`setup()` 失败则不进入循环；`run_cycle(index)` 的 index 从 1 开始，返回 `CycleResult`；`teardown(summary)` 在中断和异常后仍会调用。要停整场测试时抛 `TestAbort`，`keep_power=True` 表示保留现场。
- 只有 `core/serial/` 可以 `import serial`。
- 业务代码只用 `get_logger(__name__)`，不自行添加 handler。

# 新增工位与辅助工具

`config/stations/<工位>.yaml` 的 `app:` 决定加载 `ppx_testkit.apps.<app>.run`。禁止在 `core/factory.py` 或 `web/catalog.py` 堆 if-elif 工位表或其他集中式分发字典，禁止在工位代码里按机型写分支。机型常量、DLL 路径、寄存器和窗口身份放 profile，业务流程放 apps。新增工位或机型功能只扩展 `apps/` 与 `profiles/`。

`@register_station` 与 `BaseStation` 已存在，当前 YAML 工位仍走 `apps` 的 `run(settings, ctx)`。新增工位沿用这条路径：

1. 在 `config/stations/<工位>.yaml` 写 `app:`，并优先 `include` `config/stations/_fragments/`（片段见「配置驱动」）。
2. 在 `station_schema.py` 登记配置段。
3. 在对应的 `apps/` 子目录实现 `run(settings, ctx)`。
4. 在 `tests/apps/` 加离线单测。
5. 网页上的单独提示写在工位 YAML 顶层的 `caution`（字符串），不要写回注册表或 `web/catalog.py`。

## 辅助工具

辅助工具写在对应的 `apps/` 模块里，用 `@register_tool` 登记，注册名与 YAML 的 `app:` 一致。不接入压测统计报告。`pctool.p3_ccb_smt`、`pctool.barcode_type_loop` 自带轮次并写 `summary.json`。现有注册名以 `rg "@register_tool" src` 为准，例如：`calculators.speed_calc`、`calculators.time_diff`、`pctool.mouse_locate`、`power_cycle.relay_probe`、`whitebox.lrd_debug`、`pctool.p3_ccb_smt`、`pctool.barcode_type_loop`。

## R3 白盒

`apps/whitebox/r3_names.py` 只重导出 `profiles/r3.py`。改 R3 名称、菜单文案和日志器只改 profile，禁止两处复制。`apps/whitebox/r3_menu.py` 是 `R3McbTester` 的菜单 mixin，入口是 `r3_mcb_whitebox`（`r3_mcb.action: interactive`），不登记。

# 配置驱动

新增或修改 `config/stations/*.yaml` 时，优先 `include` `config/stations/_fragments/` 下的 `keywords_assertion.yaml`、`relay_ch340.yaml`、`relay_cmd_50_4f.yaml`、`w3_pctool_clicks.yaml`。

合并后的配置必须通过 `src/ppx_testkit/station_schema.py`：未知字段、类型不符、缺少必填段在打开硬件前失败。配置模型用 dataclass。

本机串口号、程序路径等环境差异只写 `config/local.yaml`（不入库）。新环境从 `config/local.yaml.example` 复制。禁止写进工位代码、`config/default.yaml` 或将要提交的工位 yaml。

文件优先级（后者覆盖前者）：`config/default.yaml` → `config/stations/<工位>.yaml`（含片段）→ `config/local.yaml`。其后还有环境变量 `PPX__A__B` 和命令行 `--set` / `--port`。

# C DLL 协议

`resources/dll/l5/` 有 5 个运行库：`ppx_ble.dll`、`ppx_factory.dll`、`ppx_iap.dll`、`ppx_log.dll`、`ppx_region.dll`。`resources/dll/r3/` 有 2 个：`ppx_ble.dll`、`ppx_region.dll`。两边的 `ppx_region.dll` 同名但接口不同，含 C 全局/静态状态，禁止合并加载器。`resources/dll/manifest.json` 按机型记录文件名、大小和 sha256，是运行库清单。进程内加载不读这份清单：`profiles/l5.py` 与 `profiles/r3.py` 给出路径，`core/protocol/dll_loader.py` 的 `PpxDll` 用 `ctypes.CDLL` 加载。`resources/dll/` 只保留运行所需 `.dll` 与 `manifest.json`，不要提交 `.a` / `.o`。

修改 `core/protocol/`（`ppx_types.py`、`ble_client.py`、`region_client.py` 等）时，字段顺序和类型必须对齐 `resources/include/l5/`、`resources/include/r3/` 的头文件，并同步更新 `tests/core/test_ppx_types.py` 与 `tests/core/test_protocol_clients.py`。Web 启动工位走独立子进程。禁止在 Web 主进程用多线程加载不同机型 DLL。

# 硬件复位

串口、继电器、心跳注册到 `core/context.py` 的 `HardwareContext`。供电或启动后立刻登记逆序紧急复位：停心跳 → 电机/抱闸释能 → 继电器断开 → 释放串口。断言失败、串口闪断、`SIGINT` / `SIGTERM`、Web 停止，都要在 `finally` 里走到该复位。

写完供电或启动路径后核对：每次供电、启动电机或打开心跳之后都有对应的 `register_emergency_stop`，并且 `finally` 能走到上述复位。

# 测试隔离

`tests/core/` 与 `tests/apps/` 必须用 Fake/Mock 脱离物理硬件，写法参考 `tests/apps/_whitebox_fakes.py`。依赖真实串口、继电器或下位机的用例放在 `tests/hardware/`，并标记 `hardware`。

# 编码规则与运行约定

- 串口与硬件路径必须 try/except/finally，异常写入当次 `logs/<工位>/<YYYYmmdd_HHMMSS>/full.log`。
- 业务路径使用 logging。`print` 只用于 `cli.py` 的 `list` / `ports` / `show` 和启动前配置错误。
- 全量 Type Hints，中文注释说明功能、入参和返回值。重构不改变通过/失败判定、时序和关键字规则。搬代码前先用 `tests/core/`、`tests/apps/` 的现有离线单测锁住行为。
- 主线程超过 0.2 秒的等待用 `responsive_sleep` 或 `timing.sleep(秒, stop_event)`。可注入 `sleep` 的默认值用 `responsive_sleep`。后台线程和毫秒级轮询不要改成这种等待。
- 压测工位返回 `summary.exit_code`。
- 禁止跨层反向依赖，分层由 `tests/core/test_layering.py` 守卫。
