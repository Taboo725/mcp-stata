# Stata MCP Server (mcp-stata)

[English](README.md) | 简体中文

**mcp-stata** 让 AI Agent 直接操作本机的 Stata：运行命令和 do 文件、查看数据、读取存储结果、导出图形。
项目自带一套技能（skills），覆盖实证研究的常见工作：数据审查、复现与稳健性检验、论文图表检查、
审稿意见回复、旧代码现代化等。

本项目延续自 [tmonk/mcp-stata](https://github.com/tmonk/mcp-stata)，原作者为
[Thomas Monk](https://tdmonk.com)（伦敦政治经济学院），上游最后一次更新是 2026 年 5 月。本项目在 `mine`
分支上独立开发，不发布到 PyPI：PyPI 上的 `mcp-stata` 是原项目。请按下文从本仓库安装。

## 相比原项目的改进

改进的出发点是长时间的实证研究会话。以前这种场景下用 batch 模式（`StataMP /e do`）更稳妥。
每项改动的原因和实测结果都记录在 [PATCHES.md](PATCHES.md)（英文）。

- **长任务不用轮询。** `stata_run(background=True)` 返回 `wait_cmd`，宿主把它作为后台命令运行，Stata
  结束时它会打印输出、rc 和错误。运行期间可以查看实时进度，并判断任务是在计算（`busy_silent`）还是可能卡住了
  （`possibly_stuck`）。
- **并行运行。** `session_id="auto"` 会在另一个 Stata 进程上运行，而不是排在正忙的会话后面。
- **重启不丢任务。** server 重启后，之前启动的任务仍可查询，结果保存在磁盘上。
- **快速调试 do 文件。** `section="120-180"` 或某个 `**#` 书签，可以在执行完文件的设置行之后只重跑这一部分；
  `fresh=True` 可以清掉上次失败留下的状态。
- **结果更紧凑。** 每段输出只出现一次；`include` 的设置文件默认不回显；帮助页面有长度上限；默认只暴露
  11 个工具；内存中的数据变化时，结果里会附一行 `dataset`。
- **问题修复。** 包括 Windows 上 worker 启动卡死、`break` 和取消无法中断 Stata、被 `capture`
  吞掉的错误导致整个运行判为失败等。

## 前提条件

- **Stata 17 及以上**（MP、SE 或 BE），已授权并安装在本机。
- **Python 3.11 及以上**，以及 [uv](https://docs.astral.sh/uv/)。

> **关于 `pystata`**：server 使用 Stata 自带的官方 `pystata` 模块，并会自动找到它。PyPI 上同名的
> `pystata` 是无关的第三方包，不要安装。

## 安装

```bash
uv tool install --from git+https://github.com/Taboo725/mcp-stata@mine mcp-stata
```

安装后 PATH 中会有两个命令：`mcp-stata`（server 本身）和 `mcp-stata-wait`（等待后台任务结束）。
更新用 `uv tool upgrade mcp-stata`，更新时不要有 MCP 客户端正连着 server。

在客户端中注册 server（stdio 传输）：

```json
{
  "mcpServers": {
    "mcp-stata": { "command": "mcp-stata" }
  }
}
```

| 客户端 | 配置位置 |
|---|---|
| Claude Code | `claude mcp add mcp-stata -- mcp-stata` |
| Claude Desktop | Settings → Developer → Edit Config（`claude_desktop_config.json`），改完重启 |
| Codex | `~/.codex/config.toml`：`[mcp_servers.mcp-stata]`，写 `command = "mcp-stata"` |
| Cursor | `~/.cursor/mcp.json` 或 `.cursor/mcp.json` |
| Windsurf | `~/.codeium/windsurf/mcp_config.json`，改完在界面里刷新 |
| Antigravity | Manage MCP Servers → View raw config（`mcp_config.json`） |
| VS Code | `.vscode/mcp.json`，顶层键用 `servers` 而不是 `mcpServers`，并加上 `"type": "stdio"` |

请直接启动安装好的命令，不要用 `uvx --from git+...`：分支一有更新，`uvx` 就会重新解析和构建，耗时可能
超过客户端的连接超时（Claude Code 是 30 秒）。

装好后，可以让 Agent 加载 auto 数据集，做 price 对 mpg 的回归试试。

## 配置

server 会自动查找 Stata 的安装位置（支持标准路径和 StataNow）。找不到时，把环境变量 `STATA_PATH`
设为 Stata 可执行文件的路径：

```bash
# macOS
export STATA_PATH="/Applications/StataNow/StataMP.app/Contents/MacOS/stata-mp"

# Windows (cmd.exe)
set STATA_PATH="C:\Program Files\Stata18\StataMP-64.exe"
```

如果临时文件没有写权限（Windows 上较常见），可以用 `MCP_STATA_TEMP` 指定临时目录。server 依次尝试：
`MCP_STATA_TEMP`、系统临时目录、`~/.mcp-stata/temp`、当前目录下的 `.tmp/`。

### 行为设置

| 变量 | 默认值 | 作用 |
|---|---|---|
| `MCP_STATA_TOOLS` | core | 额外暴露 `research`、`tests` 或 `all` 中的工具 |
| `MCP_STATA_ALLOWED_ROOTS` | | 除项目、当前目录和临时目录外，允许运行 do 文件的目录 |
| `MCP_STATA_MAX_AUTO_SESSIONS` | 3 | `session_id="auto"` 最多可启动的独立 Stata 进程数 |
| `MCP_STATA_AUTO_BACKGROUND_AFTER` | 60 | 同步调用运行多少秒后转入后台；`0` 表示从不 |
| `MCP_STATA_TASK_WAIT_MAX` | 1800 | 单次 `stata_task_status(wait=True)` 的最长等待秒数 |
| `MCP_STATA_TASK_DIR` | `~/.mcp-stata/tasks` | 任务记录和结果的存放目录（保留 7 天） |
| `MCP_STATA_HELP_MAX_CHARS` | 4000 | 单次 `stata_get_help` 返回的字符上限；`0` 表示不限 |
| `MCP_STATA_SESSION_INIT_TIMEOUT` | 45 | 等待新 Stata 会话启动的秒数 |

### 启动 do 文件

会话启动时，按与原生 Stata 相同的顺序加载启动文件：

1. **`MCP_STATA_STARTUP_DO_FILE`**（环境变量）：一个或多个自定义 do 文件，Unix 用 `:` 分隔，Windows 用 `;`。
2. **`sysprofile.do`**：沿 Stata 搜索路径找到的第一个。
3. **`profile.do`**：沿 Stata 搜索路径找到的第一个。

执行清除程序的命令（`clear all`、`clear programs`、`program drop _all`）后，server 会自动重新执行启动文件，
让其中定义的程序继续可用。如果希望 `clear all` 的行为与原生 Stata 完全一致，设置
`MCP_STATA_NO_RELOAD_ON_CLEAR=1`。

这些变量都可以写在 MCP 配置的 `env` 里：

```json
"env": {
  "STATA_PATH": "/Applications/StataNow/StataMP.app/Contents/MacOS/stata-mp",
  "MCP_STATA_STARTUP_DO_FILE": "/path/to/my/startup.do",
  "MCP_STATA_NO_RELOAD_ON_CLEAR": "1"
}
```

## 技能目录

技能为 Agent 提供领域知识，位于 `plugin/skills/`：

- [stata-toolkit](plugin/skills/stata-toolkit/SKILL.md)：总入口，分派到其他技能。
- [stata-modernize](plugin/skills/stata-modernize/SKILL.md)：替换旧的 Stata 写法（例如用 frames 代替 `preserve`/`restore`）。
- [stata-replication](plugin/skills/stata-replication/SKILL.md)：复现与稳健性检验流程。
- [stata-data-audit](plugin/skills/stata-data-audit/SKILL.md)：数据质量与合理性检查。
- [stata-publication-qa](plugin/skills/stata-publication-qa/SKILL.md)：检查表格和图形是否达到发表要求。
- [stata-environment-diagnose](plugin/skills/stata-environment-diagnose/SKILL.md)：安装与平台问题排查。
- 另有因果推断、制表、功效分析、数据溯源、审稿回复等技能。

## 工具

默认暴露 11 个工具。研究审计工具（`stata_research_audit`、`stata_estimation_plan`、
`stata_compare_specs`、`stata_publication_check`、`stata_project_reproducibility_report`）和 statest
测试工具（`stata_run_tests`、`stata_run_test`、`stata_discover_tests`、`stata_get_test_results`）需要通过
`MCP_STATA_TOOLS` 开启：`research`、`tests`、`research,tests` 或 `all`。

- `stata_run`：运行 Stata 命令或 do 文件。
  - `is_file=True` 时 `code` 是 do 文件的绝对路径；`section="120-180"` 或 `**#` 书签只运行该部分。
  - `session_id="auto"` 在空闲的独立 Stata 进程上运行；`fresh=True` 先执行 `clear all`。
  - `filter_pattern` 只返回匹配的行。输出超过 5,000 字符时保留开头一小段和结尾大部分，其余留在日志里。
  - `background=True` 立即返回 `task_id` 和 `wait_cmd`（即 `mcp-stata-wait <task_id>`）。把它作为宿主的
    后台命令运行：任务结束时它打印输出、rc 和错误后退出，成功时退出码为 0；宿主随后唤醒 Agent，
    等待期间不占上下文。
  - 内存中的数据变化时，结果里带一行 `dataset`，例如 `"census.dta: 4,173,655 obs, 52 vars"`。
- `stata_task_status`：查询或等待后台任务；`task_id="all"` 列出所有任务。
- `stata_control`：`action="break"` 中断会话，`action="cancel"` 取消后台任务。
- `stata_read_log`：读取、截取末尾或搜索日志（`query=`）。
- `stata_load_data`：加载数据（sysuse、webuse、use、路径或 URL）。
- `stata_inspect_data`：`describe`、`codebook`、`summary`、`search`、`list`、`get`，以及对 do/ado 文件做静态检查的 `lint`。
- `stata_manage_graphs`：列出和导出图形。
- `stata_get_results`：结构化读取 `r()`、`e()`、`s()`，可选包含 Mata 状态。
- `stata_get_help`：Stata 帮助，Markdown 或纯文本。
- `stata_manage_session`：会话的创建、停止和列表，状态历史，数据浏览器通道，以及 `detect`（Stata 版本、版型和已装的包）。
- `stata_doctor`：诊断 server 和 Stata 环境。

完整参数、调用示例、取消协议、数据浏览器 HTTP API 和错误格式见[英文版 README](README.md)。

## 许可证

本项目采用 GNU Affero General Public License v3.0 or later，与其所基于的原项目
[tmonk/mcp-stata](https://github.com/tmonk/mcp-stata)（Thomas Monk）相同。全文见 LICENSE 文件。

## 开发

构建、测试和贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)（英文）。

```bash
uv sync --extra dev --no-install-project   # 安装依赖
pytest                           # 运行测试（需要 Stata）
pytest -m "not requires_stata"   # 不需要 Stata 的测试
```
