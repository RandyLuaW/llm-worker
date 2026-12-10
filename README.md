# LLM Worker

让强模型做“大脑”、低成本模型做“手脚”的主从调度桥：父 Agent 负责规划、定契约与验收合并，把代码审计初筛、有限轮次编译修错、样板生成派给 OpenAI 兼容网关上的子模型。

![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Deps](https://img.shields.io/badge/dependencies-stdlib%20only-green) ![MCP](https://img.shields.io/badge/MCP-stdio-purple) ![License](https://img.shields.io/badge/license-MIT-lightgrey)

## 特性

- **零第三方依赖**：仅用 Python 标准库；核心模块 `llm_worker.py` 同时提供 CLI 与 stdio MCP 服务器（`--mcp`），配套 `llm_worker_ui.py` 提供本地可视化配置 Web UI。
- **多提供商与模型级参数**：支持在配置中维护多个 OpenAI 兼容提供商（`providers`）并一键切换激活或通过 `--provider` 指定；支持为每个模型配置 `context_window`、`max_tokens`、`max_tokens_field`（`max_tokens` / `max_completion_tokens`）、`temperature`、`top_p`、`supports_temperature`、`supports_json_mode`、`supports_reasoning`、`reasoning_effort`，运行时自动生效。
- **可视化配置界面与一键探测**：运行 `python llm_worker.py ui` 打开本地 Web UI，支持：
  - 新增/复制/切换多个模型提供商及鉴权方式（密钥文件 / 环境变量 / 脱敏明文 Key）；
  - **探测可用模型（零 Token）**：调用 `GET /models` 解析网关返回的模型清单与元数据（上下文长度、输出上限、能力字段等）；
  - **深度探测模型参数**：向选中模型发送极短探针请求，实测 Key 连通性、延迟、`max_completion_tokens` 回退、温度参数限制、推理输出与 JSON 模式支持；
  - **一键自动填入**：把探测到的模型与对应参数自动写入当前提供商配置，并可同步白名单与默认模型。
- **按成本 / 能力分档派单**：模型只按档位编排——低价中等能力、中价中等能力、高价强能力（默认不下放）；档位与具体模型 ID 的对应关系写在配置的 `model_tiers` 里，代码与文档不含任何厂商模型名。
- **可选硬白名单**：`allowed_models` 只作用于声明它的那个网关地址；换网关后白名单自动失效，不会误拦别家模型。
- **安全写盘与隔离执行**：子模型只能改 `allowed_files` 白名单内文件，内存整批校验后原子替换；内置 Git worktree 管理（`create` / `diff` / `cleanup`）与有限轮次编译修错闭环。

## 快速开始

### 方式一：可视化配置界面（推荐）

Windows 用户可双击或直接运行一键启动脚本（自动探测 Python 与 UTF-8 编码，无需手敲参数）：

- 双击运行 `launch-webui.cmd`（命令提示符快捷启动，支持透传 `--port` / `--no-browser` / `--config` 等参数）
- 或在 PowerShell 运行 `.\launch-webui.ps1`（支持 `-Port`、`-HostAddr`、`-ConfigPath`、`-NoBrowser`）
- 跨平台命令行启动：`python llm_worker.py ui`

浏览器将自动打开本地配置页（仅监听 `127.0.0.1` 随机端口并带一次性会话令牌）：
1. 填写网关 `base_url` 与密钥（推荐使用 `api_key_file` 或环境变量）；
2. 点击 **「探测可用模型（零 Token）」** 拉取该 Key 下可用模型；
3. 勾选需要的模型，可选点击 **「深度探测选中模型参数」** 实测兼容参数，再点击 **「自动填入选中模型与参数」**；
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

# 3. 派发任务（多提供商时可用 --provider <id> 切换）
python llm_worker.py ask "把这段编译日志归类成根因清单"
python llm_worker.py audit src/ --ext .py --output audit_report.md
```

隔离修错示例：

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

暴露工具：`worker_list_models`、`worker_ask`、`worker_audit`、`worker_compile_loop`、`worker_worktree`。

## 配置

优先级：命令行 / 工具参数 ＞ 环境变量 ＞ 用户配置文件 ＞ 仓库内 `config.json`。同时完全兼容旧版扁平单网关 `config.json`。

| 项 | 环境变量 | 说明 |
|---|---|---|
| 提供商选择 | `LLM_WORKER_PROVIDER` | 选择 `providers` 中的提供商 ID（默认取 `active_provider`） |
| 网关地址 | `LLM_WORKER_BASE_URL` | **默认为空，必须自填**；回环地址自动绕过系统代理 |
| 密钥 | `LLM_WORKER_API_KEY` / `LLM_WORKER_KEY_FILE` | 密钥不要写进仓库，用环境变量或密钥文件 |
| 默认模型 | `LLM_WORKER_MODEL` | **默认为空**；不填则每次调用都要传 `--model` |
| 用户配置文件 | `LLM_WORKER_CONFIG` | 默认 `~/.config/llm-worker/config.json` |
| 模型参数 | — | `providers.<id>.models.<model_id>`，自动应用最大输出、字段名、温度兼容性等 |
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
| 批量审计初筛、单文件简单修复、日志归类、样板草稿 | 低价 · 中等能力 |
| 2~4 个文件局部联动、分支较多的 bug 修复、低价档位一轮未修通的明确任务 | 中价 · 中等能力（同级可互备，限流或格式不稳时互相切换） |
| 跨模块架构重构、复杂并发、需求模糊、鉴权 / 资金 / 系统权限等高风险代码 | **不下放**，由父模型自己完成 |

中价档位跑满轮次仍未通过时立即收回，由父模型定位；不要无限重试，也不要为了“跑通”而升到高价档位。

Agent 使用规范见 [SKILL.md](SKILL.md)。

## 安全

- 子模型产出必须由父模型审阅 diff 并复跑验证后才能合并。
- `compile-loop` 会在工作目录执行 `--check` 命令，请只在可信仓库和隔离 worktree 中使用。
- Web UI 仅允许绑定回环地址（`127.0.0.1` / `localhost`），启用随机 `X-LLM-Worker-Token` 与 `Origin` 校验，且不会向前端回显明文 API Key。
- 仓库内不放任何密钥、网关地址或模型清单；这些一律通过环境变量或用户配置文件提供。

## License

[MIT](LICENSE)
