# ppx_testkit — 嵌入式整机测试工具集

用于四轮电动代步车和电动轮椅的自动化测试：FCT、白盒协议、继电器上下电、PC 工具点击、灯光、电机、充电和舵机，以及坐标、车速等辅助工具。通过 yaml 配置驱动的 Windows 工位测试框架。

## 环境要求

Python 3.11 及以上。运行硬件工位需要 Windows、串口与继电器。离线单测在 ubuntu 与 windows 上都能跑。

## 安装与依赖

在项目根目录执行：

```bat
scripts\setup_env.bat
```

脚本会创建 `.venv`，执行 `python -m pip install -e ".[win,gui,report,dev]"`，并在缺少时从 `config\local.yaml.example` 复制 `config\local.yaml`。依赖的唯一来源是 `pyproject.toml`。

- `win`：pywin32、pywinauto
- `gui`：pyautogui、pygetwindow、psutil、pillow、opencv-python、numpy
- `report`：pandas、openpyxl、chardet
- `dev`：pytest、ruff、pytest-cov、pytest-timeout

`requirements.txt` 是运行期依赖镜像。`requirements-dev.txt` 在其上追加开发工具。两个文件都不安装 `ppx-test` 入口。

## 快速开始

`ppx-test` 与 `python -m ppx_testkit` 是同一个入口。复制并修改 `config\local.yaml` 后：

```bat
ppx-test ports
ppx-test show relay_power_cycle
scripts\run_station.bat relay_power_cycle --set test.cycles=2 --port relay=COM3 --port device=COM13
scripts\start_ui.bat
```

`scripts\start_ui.bat` 打开 `http://127.0.0.1:8765`。`COM3`、`COM13` 是示例，以 `ports` 打出来的口为准。`relay_power_cycle` 默认 200000 轮，失败保持上电。其余用法见 [使用说明书](docs/user_guide.md)。

## 目录结构

```
config/default.yaml
config/local.yaml                         本机串口，不入库
config/stations/*.yaml                    32 个工位
config/stations/_fragments/               关键字、继电器口、W3 点击坐标
src/ppx_testkit/
  cli.py                                  ppx-test 入口
  __main__.py                             python -m ppx_testkit
  settings.py                             配置合并
  station_schema.py                       配置校验
  logger.py                               日志目录
  exceptions.py                           异常
  exit_codes.py                           退出码
  utils/                                  timing.py  paths.py  sn.py  notify.py  ansi.py
  core/context.py                         硬件复位
  core/factory.py                         打开串口、解析 run
  core/registry.py                        注册表
  core/                                   serial  relay  protocol  monitor  runner  report  gui
  profiles/                               l5.py  p3.py  r3.py  w3.py
  apps/                                   工位流程
  web/                                    网页运行台
resources/dll/l5/                         5 个 DLL
resources/dll/r3/                         2 个 DLL
resources/dll/manifest.json
resources/include/l5/                     头文件
resources/include/r3/                     头文件
resources/images/
resources/testcases/
resources/docs/r3_protocol.pdf
scripts/                                  setup_env.bat  start_ui.bat  run_station.bat
.github/workflows/ci.yml                  CI
git_sync.bat                              多台测试机共用仓库时的 git 同步脚本，不提交 local.yaml / logs
tests/core/  tests/apps/                  离线 Fake
tests/hardware/                           真实串口 / 继电器
```

## 工位

共 32 个，`ppx-test list` 可以列出。`app:` 的点号对应 `src/ppx_testkit/apps/<域>/<模块>.py` 中的 `run(settings, ctx) -> int`。按用途分组的完整清单见 [使用说明书](docs/user_guide.md) 的「选哪个工位」。

## 新增工位

1. 在 `config/stations/` 新建 `<工位名>.yaml`，能复用的继电器口、关键字和点击坐标用 `include` 引用 `_fragments/`。
2. `app:` 指向已有模块，或在 `src/ppx_testkit/apps/<域>/` 实现 `run(settings, ctx) -> int`。机型差异写在 `src/ppx_testkit/profiles/`。辅助工具用 `@register_tool` 登记，注册名与 `app:` 一致。不要使用已删除的 `src/ppx_testkit/tools/`。网页上要单独提示的工位，在 yaml 顶层写 `caution:` 字符串。
3. 在 `src/ppx_testkit/station_schema.py` 登记该应用的配置段和串口名。
4. 串口号只写 `config/local.yaml` 或通过 `--port` 传入。
5. 先 `ppx-test show <工位名>`，再限制轮次试跑。

## 开发与检查

```bash
ruff check .
pytest --ignore=tests/hardware
pytest -m hardware
```

GitHub Actions 在 ubuntu 与 windows 上用 Python 3.11 安装 `-e ".[report,dev]"`，执行 `ruff check src tests` 与 `python -m pytest -q`。编码与架构约束见 [AGENTS.md](AGENTS.md)。L5 和 R3 的 `ppx_region.dll` 分目录存放，不合并加载器。
