# LLM Worker

让强模型做“大脑”、低成本模型做“手脚”的主从调度桥：父 Agent 负责规划、定契约与验收合并，把代码审计初筛、有限轮次编译修错、样板生成以及受控多步子项目修复派给 OpenAI 兼容网关上的子模型；并支持**上级跨源档位路由与故障自动轮询切备**。

![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Deps](https://img.shields.io/badge/dependencies-stdlib%20only-green) ![MCP](https://img.shields.io/badge/MCP-stdio-purple) ![License](https://img.shields.io/badge/license-MIT-lightgrey)

## 特性

- **零第三方依赖**：仅用 Python 标准库；核心模块 `llm_worker.py` 同时提供 CLI 与 stdio MCP 服务器（`--mcp`），配套 `llm_worker_ui.py`（本地可视化配置 Web UI）与 `llm_worker_agent.py`（受控自治子代理 + MCP 响应预算与产物落盘引擎）。
- **上级跨源档位路由与自动故障切备（Schema v3，向下兼容 v1/v2）**：
  - **跨提供商混排**：在全局 `routing.tiers`（如 `low` / `mid` / `high` 及自定义档位）中自由混排来自不同提供商的模型，按序号排定首选与备用顺序；支持 `provider::model` 安全语法，不与含 `/` 或 `:` 的模型 ID 冲突。
  - **自动轮询与内存熔断**：支持 `priority_failover`（严格首选、失败顺延）与 `round_robin`（健康候选轮询分摊）两种策略；遇 429/5xx/断连/超时/鉴权异常自动切备，并在**进程内存**中短时冷却故障候选（不写临时文件、重启即清零），全冷却时自动半开探测最早冷却候选；HTTP 400 参数/工具不兼容错误不误切渠道。
  - **显式模型默认直连、可配置切备**：显式传 `--model` / `model` 时默认严格直连不切备；可在配置或 Web UI 开启 `explicit_model_failover`，或单次传入 `--allow-failover` / `--no-failover` 覆盖。
- **受控自治子代理（`dispatch_subproject_task` / `agent`）**：
  - 单次粗粒度调用自动闭环：创建隔离 Git worktree → 子模型自主只读探索（`list_dir` / `search_text` / `read_lines` / `git_status` / `git_diff`）→ 严格白名单原子改码（`allowed_files` / `allowed_globs`）→ 执行确定性验收命令（`check_cmd`）循环修复；
  - **双层容灾**：单步请求遇渠道故障在当前档位内**横向自动切备**不中断任务；逻辑受阻时支持通过 `fallback_tier`（兼容旧 `fallback_model`）**纵向单次升档**（严格守住禁自动下放的高价档红线）；
  - 协议自适应：支持原生 OpenAI `tools` 调用，网关返回不支持时自动回退 JSON 动作模式。
- **MCP 回传长度硬控与本地产物落盘**：
  - 默认把所有 MCP 工具返回控制在 `4500` 字符（约 1,200~1,500 Token，可通过 `max_mcp_response_chars` / `LLM_WORKER_MAX_MCP_CHARS` 或单次调用的 `max_response_chars` 调整）以内，编译/测试日志采用**头尾保留截断**；
  - 超出预算时自动将全量产物（`result.json`、`summary.md`、`diff.patch`、`check.log`、`trace.jsonl`）落盘至 `.llm-worker/runs/<run_id>/`（自动写入 `.git/info/exclude`），MCP 仅回传精简交接摘要与文件路径。
- **单发零污染本地读盘（`worker_ask` / `ask --file`）**：支持直接传入 `files`（支持 `path:start-end` 行范围切片）与 `file_ranges`，由后台进程带 1-based 行号读取后发给子模型，父模型上下文无需读入大头文件或长日志。
- **可视化配置界面与一键探测 / 档位巡检**：运行 `python llm_worker.py ui`（或 Windows 一键脚本）打开本地 Web UI，提供「⚡ 上级控制：跨源档位路由与备援」与「🔌 提供商资源池与模型探测」双视图，支持多提供商管理、零 Token 探测模型、深度参数探测、跨源档位排序与**一键档位巡检**（`POST /api/test/tier`）。

## 快速开始

### 方式一：可视化配置界面（推荐）

Windows 用户可双击或直接运行一键启动脚本（自动探测 Python 与 UTF-8 编码）：

- 双击运行 `start-webui.bat`（支持透传 `--port` / `--no-browser` / `--config` 等参数）
- 或在 PowerShell 运行 `.\start-webui.ps1`（支持 `-Port`、`-HostAddr`、`-ConfigPath`、`-NoBrowser`）
- 跨平台命令行启动：`python llm_worker.py ui`

浏览器将自动打开本地配置页（仅监听 `127.0.0.1` 随机端口并带一次性会话令牌）：
1. 在「提供商资源池与模型探测」页添加 1 个或多个网关（填写 `base_url` 与密钥，推荐使用 `api_key_file` 或环境变量），点击 **「探测可用模型」** / **「深度探测」** 并自动填入模型参数；
2. 切回「⚡ 上级控制：跨源档位路由与备援」页，勾选启用上级路由，将不同来源的模型混排加入 `low` / `mid` 等档位并排定首选与备用顺序；
3. 按需勾选 **「显式指定模型失败时自动切所属档位备用」**（默认关闭 = 严格直连），点击 **「⚡ 一键巡检本档位」** 验证整条备援链路；
4. 点击右上角 **「保存配置」**，默认原子写入 `~/.config/llm-worker/config.json`（不污染仓库）。

### 方式二：环境变量 / CLI 直接运行

```bash
# 1. 基础单网关用法：网关地址、密钥、默认模型（ID 以网关 /v1/models 返回为准）
export LLM_WORKER_BASE_URL=https://YOUR_GATEWAY/v1
export LLM_WORKER_API_KEY=sk-xxx
export LLM_WORKER_MODEL=YOUR_MODEL_ID

# 2. 查看可用模型与上级路由档位状态 / 探测参数
python llm_worker.py models
python llm_worker.py probe --deep --model YOUR_MODEL_ID

# 3. 按档位派发（跨源混排，首选不可用自动轮询备用）
python llm_worker.py ask --tier low "把这段编译日志归类成根因清单"
python llm_worker.py audit src/ --tier low --ext .py --output audit_report.md

# 4. 精准直连某提供商模型（默认不切备；加 --allow-failover 允许失败切同档备用）
python llm_worker.py ask --model "provider_a::YOUR_MODEL_ID" "解释该函数状态流转"
python llm_worker.py ask --model "provider_a::YOUR_MODEL_ID" --allow-failover "生成单元测试草稿"

# 5. 派发受控自治子代理任务（横向同档切备 + 纵向 fallback_tier 升档）
python llm_worker.py agent \
  --repo ./myrepo \
  --allow-glob "src/math_*.py" \
  --task "修复空列表或除零导致的异常，保持对外函数签名不变" \
  --check "python -m unittest test_math_utils.py" \
  --tier low --fallback-tier mid --max-steps 14

# 6. 单发零污染本地读盘（后台带行号切片读取）
python llm_worker.py ask --root ./myrepo --file "include/BigHeader.h:1-800" "列出该段公开接口"
```

## 作为 MCP 服务器

```json
{
  "mcpServers": {
    "llm-worker": {
      "command": "python",
      "args": ["/path/to/llm_worker.py", "--mcp"]
    }
  }
}
```

> 推荐通过 `python llm_worker.py ui` 将多提供商与上级路由配置保存到 `~/.config/llm-worker/config.json`，MCP 服务启动时自动加载，无需在 `mcp_config.json` 中硬编码单网关密钥。

暴露工具：
- `dispatch_subproject_task`（推荐粗粒度入口）：受控自治子代理，支持 `tier` / `fallback_tier` / `allow_failover` / `model` / `fallback_model`，自动隔离 worktree 并落盘产物。
- `worker_list_models`、`worker_ask`、`worker_audit`、`worker_compile_loop`、`worker_worktree`（均支持 `tier`、`allow_failover`、`provider::model` 与 `max_response_chars`）。

## 配置（Schema v3）

优先级：命令行 / 工具参数 ＞ 环境变量 ＞ 用户配置文件（`~/.config/llm-worker/config.json`）＞ 仓库内 `config.json`。同时向下兼容旧版 v1 扁平与 v2 多提供商配置。

| 项 | 环境变量 | 说明 |
|---|---|---|
| 档位选择 | `LLM_WORKER_TIER` | 按上级路由档位派发（如 `low` / `mid`） |
| 提供商选择 | `LLM_WORKER_PROVIDER` | 选择 `providers` 中的提供商 ID（默认取 `active_provider`） |
| 网关地址 | `LLM_WORKER_BASE_URL` | **默认为空，必须自填**；回环地址自动绕过系统代理 |
| 密钥 | `LLM_WORKER_API_KEY` / `LLM_WORKER_KEY_FILE` | 密钥不要写进仓库，用环境变量或密钥文件 |
| 默认模型 | `LLM_WORKER_MODEL` | 支持 `provider::model` 语法；显式指定时默认严格直连 |
| 用户配置文件 | `LLM_WORKER_CONFIG` | 默认 `~/.config/llm-worker/config.json` |
| MCP 回传预算 | `LLM_WORKER_MAX_MCP_CHARS` | 默认 `4500`（范围 `1000..32000`），超限自动摘要并落盘 |
| MCP 总超时预算 | `LLM_WORKER_MCP_TOTAL_TIMEOUT_SEC` | 默认 `360` 秒（范围 `30..1800`），按剩余预算裁剪单跳请求与验收命令超时 |
| MCP 滚动日志 | `LLM_WORKER_MCP_LOG_FILE` | 默认 `~/.config/llm-worker/mcp.log`（超 1 MiB 自动轮转 `.1`）；设 `0`/`off` 关闭 |

跨源路由配置示例（`~/.config/llm-worker/config.json`）：

```json
{
  "schema_version": 3,
  "active_provider": "gateway_a",
  "routing": {
    "enabled": true,
    "default_tier": "low",
    "strategy": "priority_failover",
    "failover": {
      "explicit_model_failover": false,
      "retry_on_status": [408, 429, 500, 502, 503, 504],
      "retry_on_channel_error": [401, 402, 403, 404],
      "retry_on_network_error": true,
      "max_attempts": 4,
      "cooldown_sec": 60
    },
    "tiers": {
      "low": {
        "label": "低价 · 轻量任务（默认）",
        "allow_auto_delegate": true,
        "candidates": [
          { "provider": "gateway_a", "model": "<LOW_MODEL_A>", "enabled": true },
          { "provider": "gateway_b", "model": "<LOW_MODEL_B>", "enabled": true }
        ]
      },
      "mid": {
        "label": "中价 · 中等任务",
        "allow_auto_delegate": true,
        "candidates": [
          { "provider": "gateway_b", "model": "<MID_MODEL_B>", "enabled": true },
          { "provider": "gateway_a", "model": "<MID_MODEL_A>", "enabled": true }
        ]
      },
      "high": {
        "label": "高价 · 强能力（默认不下放）",
        "allow_auto_delegate": false,
        "candidates": []
      }
    }
  },
  "providers": {
    "gateway_a": {
      "name": "主网关 A",
      "base_url": "https://YOUR_GATEWAY_A/v1",
      "api_key_file": "~/.config/llm-worker/gateway_a.key",
      "default_model": "<LOW_MODEL_A>",
      "models": {}
    },
    "gateway_b": {
      "name": "备用网关 B",
      "base_url": "https://YOUR_GATEWAY_B/v1",
      "api_key_file": "~/.config/llm-worker/gateway_b.key",
      "default_model": "<LOW_MODEL_B>",
      "models": {}
    }
  }
}
```

## 选型原则

派单只看任务难度和档位，不看厂商模型名：

| 任务特征 | 推荐档位 |
|---|---|
| 批量审计初筛、单文件简单修复、日志归类、样板草稿、边界清晰的子项目探索修复 | `low`（低价 · 轻量任务） |
| 2~4 个文件局部联动、分支较多的 bug 修复、低价档受阻时的 `fallback_tier` 升档 | `mid`（中价 · 中等任务） |
| 跨模块架构重构、复杂并发、需求模糊、鉴权 / 资金 / 系统权限等高风险代码 | **不下放**，由父模型自己完成 |

中价档跑满轮次仍未通过时立即收回，由父模型定位；不要无限重试，也不要为了“跑通”而升到高价档。

Agent 使用规范见 [SKILL.md](SKILL.md)。

## 安全

- 子模型产出必须由父模型审阅 `diff.patch` / `git diff` 并复跑验证后才能合并。
- `dispatch_subproject_task` / `compile-loop` 会在隔离工作目录执行 `--check` 命令，且非 `read_only` 模式强制要求提供 `allowed_files` 或 `allowed_globs` 白名单。
- Web UI 仅允许绑定回环地址（`127.0.0.1` / `localhost`），启用随机 `X-LLM-Worker-Token` 与 `Origin` 校验，且不会向前端回显明文 API Key。
- 熔断冷却状态仅保存在进程内存中，不向磁盘写入临时状态文件；仓库内不放任何密钥、网关地址或模型清单。

## License

[MIT](LICENSE)
