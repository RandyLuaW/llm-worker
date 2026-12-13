# LLM Worker

让强模型做“大脑”、低成本模型做“手脚”的主从调度桥：父 Agent 负责规划、定契约与验收合并，把代码审计初筛、有限轮次编译修错、样板生成以及受控多步子项目修复派给 OpenAI 兼容网关上的子模型。

![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Deps](https://img.shields.io/badge/dependencies-stdlib%20only-green) ![MCP](https://img.shields.io/badge/MCP-stdio-purple) ![License](https://img.shields.io/badge/license-MIT-lightgrey)

## 特性

- **零第三方依赖**：仅用 Python 标准库；核心模块 `llm_worker.py` 同时提供 CLI 与 stdio MCP 服务器（`--mcp`），配套 `llm_worker_ui.py`（本地可视化配置 Web UI）与 `llm_worker_agent.py`（受控自治子代理 + MCP 响应预算与产物落盘引擎）。
- **受控自治子代理（`dispatch_subproject_task` / `agent`）**：
  - 单次粗粒度调用自动闭环：创建隔离 Git worktree → 子模型自主只读探索（`list_dir` / `search_text` / `read_lines` / `git_status` / `git_diff`）→ 严格白名单原子改码（`allowed_files` / `allowed_globs`）→ 执行确定性验收命令（`check_cmd`）循环修复；
  - 协议自适应：支持原生 OpenAI `tools` 调用，网关返回不支持时自动回退 JSON 动作模式；
  - 多重熔断与安全红线：`max_steps`（默认 14，上限 24）、`max_tokens_budget`、`wall_timeout_sec`、重复工具调用/连续相同报错熔断，可选单次升档至中价备援模型（严禁升档至高价档）。
- **MCP 回传长度硬控与本地产物落盘**：
  - 默认把所有 MCP 工具返回控制在 `4500` 字符（约 1,200~1,500 Token，可通过 `max_mcp_response_chars` / `LLM_WORKER_MAX_MCP_CHARS` 或单次调用的 `max_response_chars` 调整）以内，编译/测试日志采用**头尾保留截断**（兼顾 C++/MSVC 首个根因报错与尾部构建汇总）；
  - 超出预算时自动将全量产物（`result.json`、`summary.md`、`diff.patch`、`check.log`、`trace.jsonl`）落盘至 `.llm-worker/runs/<run_id>/`（自动写入 `.git/info/exclude`，不污染仓库），MCP 仅回传精简交接摘要与文件路径。
- **单发零污染本地读盘（`worker_ask` / `ask --file`）**：支持直接传入 `files`（支持 `path:start-end` 行范围切片）与 `file_ranges`，由后台进程带 1-based 行号读取后发给子模型，父模型上下文无需读入大头文件或长日志。
- **多提供商与模型级参数**：支持在配置中维护多个 OpenAI 兼容提供商（`providers`）并一键切换激活或通过 `--provider` 指定；支持按模型配置 `context_window`、`max_tokens`、`max_tokens_field`（`max_tokens` / `max_completion_tokens`）、`temperature`、`top_p`、`supports_temperature`、`supports_json_mode`、`supports_tool_calling`、`supports_reasoning`、`reasoning_effort`，运行时自动生效。
- **可视化配置界面与一键探测**：运行 `python llm_worker.py ui`（或 Windows 一键脚本）打开本地 Web UI，支持多提供商管理、零 Token 探测可用模型、深度探测模型参数（含 `max_completion_tokens` 回退、温度限制、JSON 模式、Tool Calling 与推理识别）并一键自动填入。
- **按成本 / 能力分档派单与可选硬白名单**：模型按档位编排（低价中等能力 / 中价中等能力 / 高价强能力默认不下放），代码与文档不含任何厂商模型名；`allowed_models` 仅绑定声明它的网关地址。

## 快速开始

### 方式一：可视化配置界面（推荐）

Windows 用户可双击或直接运行一键启动脚本（自动探测 Python 与 UTF-8 编码，无需手敲参数）：

- 双击运行 `start-webui.bat`（支持透传 `--port` / `--no-browser` / `--config` 等参数）
- 或在 PowerShell 运行 `.\start-webui.ps1`（支持 `-Port`、`-HostAddr`、`-ConfigPath`、`-NoBrowser`）
- 跨平台命令行启动：`python llm_worker.py ui`

浏览器将自动打开本地配置页（仅监听 `127.0.0.1` 随机端口并带一次性会话令牌）：
1. 填写网关 `base_url` 与密钥（推荐使用 `api_key_file` 或环境变量）；
2. 点击 **「探测可用模型（零 Token）」** 拉取该 Key 下可用模型；
3. 勾选需要的模型，可选点击 **「深度探测选中模型参数」**（含 JSON 模式与 Tool Calling 检测），再点击 **「自动填入选中模型与参数」**；
4. 点击右上角 **「保存配置」**，默认原子写入 `~/.config/llm-worker/config.json`（不污染仓库）。

### 方式二：环境变量 / CLI 直接运行

```bash
# 1. 三个必填项：网关地址、密钥、默认模型（ID 以你网关 /v1/models 返回为准）
export LLM_WORKER_BASE_URL=https://YOUR_GATEWAY/v1      # Windows: $env:LLM_WORKER_BASE_URL="https://YOUR_GATEWAY/v1"
export LLM_WORKER_API_KEY=sk-xxx                        # Windows: $env:LLM_WORKER_API_KEY="sk-xxx"
export LLM_WORKER_MODEL=YOUR_MODEL_ID                   # Windows: $env:LLM_WORKER_MODEL="YOUR_MODEL_ID"

# 2. 查看可用模型 / 探测模型与参数
python llm_worker.py models
python llm_worker.py probe
python llm_worker.py probe --deep --model YOUR_MODEL_ID

# 3. 派发受控自治子代理任务（自动创建隔离 worktree，内部自主探索 -> 改码 -> 跑验收）
python llm_worker.py agent \
  --repo ./myrepo \
  --allow-glob "src/math_*.py" \
  --task "修复空列表或除零导致的异常，保持对外函数签名不变" \
  --check "python -m unittest test_math_utils.py" \
  --max-steps 14

# 4. 单轮问答（支持后台直接读本地大文件 / 行切片，父上下文零污染）与并发审计
python llm_worker.py ask --root ./myrepo --file "include/BigHeader.h:1-800" "列出该段定义的公开接口与虚函数"
python llm_worker.py ask "把这段编译日志归类成根因清单"
python llm_worker.py audit src/ --ext .py --output audit_report.md
```

手动管理隔离工作树 + 编译修错示例：

```bash
python llm_worker.py worktree create --repo ./myrepo --name fix-avg
python llm_worker.py compile-loop --workdir ./myrepo/.worktrees/fix-avg \
  --allow math_utils.py \
  --task "修复空列表导致的 ZeroDivisionError，返回 0.0，不改签名" \
  --check "python -m unittest test_math_utils.py"
python llm_worker.py worktree diff --repo ./myrepo --name fix-avg
python llm_worker.py worktree cleanup --repo ./myrepo --name fix-avg --force
```

## 作为 MCP 服务器

```json
{
  "mcpServers": {
    "llm-worker": {
      "command": "python",
      "args": ["/path/to/llm_worker.py", "--mcp"],
      "env": {
        "LLM_WORKER_BASE_URL": "https://YOUR_GATEWAY/v1",
        "LLM_WORKER_API_KEY": "sk-xxx",
        "LLM_WORKER_MODEL": "YOUR_MODEL_ID"
      }
    }
  }
}
```

暴露工具：
- `dispatch_subproject_task`（推荐粗粒度入口）：受控自治子代理，自动隔离 worktree、内部多步探索修改验收、产物落盘，只回传精简交接摘要。
- `worker_list_models`、`worker_ask`、`worker_audit`、`worker_compile_loop`、`worker_worktree`。

> **上下文治理建议**：所有 MCP 返回默认硬控在 `max_mcp_response_chars`（4,500 字符）以内，完整结果落盘 `.llm-worker/runs/<run_id>/`。配合宿主 Agent 使用时，建议将单会话上下文控制在 150k~200k 以内，接近阈值时主动落盘交接单（如 `HANDOFF.md`）并开启新会话，避免反复触发自动压缩导致提示词缓存失效。

## 配置

优先级：命令行 / 工具参数 ＞ 环境变量 ＞ 用户配置文件 ＞ 仓库内 `config.json`。同时完全兼容旧版扁平单网关 `config.json`。

| 项 | 环境变量 | 说明 |
|---|---|---|
| 提供商选择 | `LLM_WORKER_PROVIDER` | 选择 `providers` 中的提供商 ID（默认取 `active_provider`） |
| 网关地址 | `LLM_WORKER_BASE_URL` | **默认为空，必须自填**；回环地址自动绕过系统代理 |
| 密钥 | `LLM_WORKER_API_KEY` / `LLM_WORKER_KEY_FILE` | 密钥不要写进仓库，用环境变量或密钥文件 |
| 默认模型 | `LLM_WORKER_MODEL` | **默认为空**；不填则每次调用都要传 `--model` |
| 用户配置文件 | `LLM_WORKER_CONFIG` | 默认 `~/.config/llm-worker/config.json` |
| MCP 回传预算 | `LLM_WORKER_MAX_MCP_CHARS` | 默认 `4500`（约 1,200~1,500 Token，范围 `1000..32000`），超限自动摘要并落盘 |
| 模型参数 | — | `providers.<id>.models.<model_id>`，自动应用最大输出、字段名、温度及 Tool Calling 兼容性 |
| 档位映射 | — | `model_tiers`，仅用于在 `models` 输出里标注档位，不参与派单逻辑 |

多提供商用户配置示例（`~/.config/llm-worker/config.json`）：

```json
{
  "schema_version": 2,
  "active_provider": "primary",
  "providers": {
    "primary": {
      "name": "主网关",
      "api_type": "openai_compat",
      "base_url": "https://YOUR_GATEWAY/v1",
      "api_key_file": "~/.config/llm-worker/gateway.key",
      "default_model": "<LOW_COST_MEDIUM_MODEL>",
      "allowed_models": ["<LOW_COST_MEDIUM_MODEL>", "<MID_COST_MEDIUM_MODEL>"],
      "max_mcp_response_chars": 4500,
      "model_tiers": {
        "low_cost_medium_capability": { "label": "低价 · 中等能力", "models": ["<LOW_COST_MEDIUM_MODEL>"] },
        "mid_cost_medium_capability": { "label": "中价 · 中等能力", "models": ["<MID_COST_MEDIUM_MODEL>"] },
        "high_cost_strong_capability": { "label": "高价 · 强能力（默认不下放）", "models": [] }
      },
      "models": {
        "<LOW_COST_MEDIUM_MODEL>": {
          "context_window": 128000,
          "max_tokens": 8192,
          "max_tokens_field": "max_tokens",
          "temperature": 0.2,
          "supports_temperature": true,
          "supports_json_mode": true,
          "supports_tool_calling": true,
          "supports_reasoning": false
        }
      }
    }
  }
}
```

## 选型原则

派单只看任务难度和档位，不看模型名：

| 任务特征 | 档位 |
|---|---|
| 批量审计初筛、单文件简单修复、日志归类、样板草稿、边界清晰的子项目探索修复 | 低价 · 中等能力 |
| 2~4 个文件局部联动、分支较多的 bug 修复、低价档位受阻或未修通的明确任务 | 中价 · 中等能力（可作 `fallback_model` 互备） |
| 跨模块架构重构、复杂并发、需求模糊、鉴权 / 资金 / 系统权限等高风险代码 | **不下放**，由父模型自己完成 |

中价档位跑满轮次仍未通过时立即收回，由父模型定位；不要无限重试，也不要为了“跑通”而升到高价档位。

Agent 使用规范见 [SKILL.md](SKILL.md)。

## 安全

- 子模型产出必须由父模型审阅 `diff.patch` / `git diff` 并复跑验证后才能合并。
- `dispatch_subproject_task` / `compile-loop` 会在隔离工作目录执行 `--check` 命令，且非 `read_only` 模式强制要求提供 `allowed_files` 或 `allowed_globs` 白名单。
- Web UI 仅允许绑定回环地址（`127.0.0.1` / `localhost`），启用随机 `X-LLM-Worker-Token` 与 `Origin` 校验，且不会向前端回显明文 API Key。
- 仓库内不放任何密钥、网关地址或模型清单；这些一律通过环境变量或用户配置文件提供。

## License

[MIT](LICENSE)
