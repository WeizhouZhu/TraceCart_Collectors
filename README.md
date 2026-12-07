# TraceCart 采集器

面向 TraceCart QA 环境的 Windows 采集端。包含四种 Agent、Playwright 和 HTTP 脚本、批量运行入口及共用的浏览器和采集模块。

| 入口 | 用途 |
| --- | --- |
| `collect_batch.py` | 批量规划、下发、运行、续跑和重试 |
| `visual_gui_agent/`、`browser_semantic_agent/`、`workflow_hybrid_agent/`、`multi_agent/` | 四种 Agent 实现 |
| `script_playwright/`、`script_http_client/` | 浏览器脚本和独立 HTTP 客户端 |
| `tracecart_common/` | 票据、采集生命周期、浏览器驱动、模型配置和运行记录 |

## 安装

在仓库目录使用 Python 3.12 和 PowerShell。

```powershell
py -3.12 -m venv .venv-crawlers
.\.venv-crawlers\Scripts\python.exe -m pip install -r visual_gui_agent\requirements.txt
.\.venv-crawlers\Scripts\python.exe -m playwright install chromium
```

浏览器采集需要 [TraceCart 平台](https://github.com/WeizhouZhu/TraceCart) 构建的配套扩展。把平台仓库放在同级的 `tracecart-platform`，或将 `TRACECART_EXTENSION_DIST` 指向已经构建的扩展目录。扩展的目标商城和数据版本应与运行环境匹配。

## 批量运行

以下命令只打印任务计划。示例各安排 5 条 Playwright 脚本任务和每种 Agent 各 5 条任务。

```powershell
.\.venv-crawlers\Scripts\python.exe -m collect_batch --plan --scripts 5 --agents 5 --agent-subtype all
```

执行采集时指定 `--origin`、`--control-origin` 和任务数量，并在当前终端配置 `TRACECART_SCRIPT_API_KEY` 或 `TRACECART_AGENT_API_KEY`。运行 Agent 还需配置 `LLM_BASE_URL`、`LLM_API_KEY` 和 `LLM_MODEL`。批次启动时会核对平台、采集扩展、数据版本和修订号。单独运行 HTTP 客户端可查看 `python -m script_http_client.run --help`。

Agent 运行结果和批次日志写入 `tmp_runs/`。批次续跑使用原参数、原批次 ID 和 `--resume`。
