# LLM Worker

让强模型做“大脑”、低成本模型做“手脚”的主从调度桥：父 Agent 负责规划、定契约与验收合并，把代码审计初筛、有限轮次编译修错、样板生成派给 OpenAI 兼容网关上的子模型。

![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Deps](https://img.shields.io/badge/dependencies-stdlib%20only-green) ![MCP](https://img.shields.io/badge/MCP-stdio-purple) ![License](https://img.shields.io/badge/license-MIT-lightgrey)

## 特性

- **单文件、零依赖**：仅用 Python 标准库，既是 CLI，也是 stdio MCP 服务器（`--mcp`）。
- **按成本 / 能力分档派单**：模型只按档位编排——低价中等能力、中价中等能力、高价强能力（默认不下放）；档位与具体模型 ID 的对应关系写在配置的 `model_tiers` 里，代码与文档不含任何厂商模型名。
- **可选硬白名单**：`allowed_models` 只作用于声明它的那个网关地址；换网关后白名单自动失效，不会误拦别家模型。
- **安全写盘**：子模型只能改 `allowed_files` 白名单内文件；所有修改先在内存整批校验（唯一匹配、UTF-8、越界路径），再原子替换。
- **隔离执行**：内置 Git worktree 管理（create / diff / cleanup），子模型改动不碰主分支。
- **编译修错闭环**：改代码 → 跑验收命令 → 报错回传重试，轮次有上限。
- **并发审计初筛**：输出结构化 JSON 或 Markdown 报告，供父模型复核。

## 快速开始

无需安装，单个 `llm_worker.py` 即可运行。先指向你自己的 OpenAI 兼容网关：

```bash
# 1. 三个必填项：网关地址、密钥、默认模型（ID 以你网关 /v1/models 返回为准）
export LLM_WORKER_BASE_URL=https://YOUR_GATEWAY/v1      # Windows: $env:LLM_WORKER_BASE_URL="https://YOUR_GATEWAY/v1"
export LLM_WORKER_API_KEY=sk-xxx                        # Windows: $env:LLM_WORKER_API_KEY="sk-xxx"
export LLM_WORKER_MODEL=YOUR_MODEL_ID                   # Windows: $env:LLM_WORKER_MODEL="YOUR_MODEL_ID"

# 2. 查看可用模型与档位标注
python llm_worker.py models

# 3. 派发任务
python llm_worker.py ask "把这段编译日志归类成根因清单"
python llm_worker.py audit src/ --ext .py --output audit_report.md
```

也可以不设环境变量，改用用户配置文件（推荐，见下节），配置里不写密钥、只写密钥文件路径更安全。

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

优先级：命令行 / 工具参数 ＞ 环境变量 ＞ 用户配置文件 ＞ 仓库内 `config.json`。

| 项 | 环境变量 | 说明 |
|---|---|---|
| 网关地址 | `LLM_WORKER_BASE_URL` | **默认为空，必须自填**；回环地址自动绕过系统代理 |
| 密钥 | `LLM_WORKER_API_KEY` / `LLM_WORKER_KEY_FILE` | 密钥不要写进仓库，用环境变量或密钥文件 |
| 默认模型 | `LLM_WORKER_MODEL` | **默认为空**；不填则每次调用都要传 `--model` |
| 用户配置文件 | `LLM_WORKER_CONFIG` | 默认 `~/.config/llm-worker/config.json` |
| 档位映射 | — | `model_tiers`，仅用于在 `models` 输出里标注档位，不参与派单逻辑 |

用户配置文件示例（把尖括号占位换成你网关上的真实模型 ID）：

```json
{
  "base_url": "https://YOUR_GATEWAY/v1",
  "default_model": "<LOW_COST_MEDIUM_MODEL>",
  "allowed_models": ["<LOW_COST_MEDIUM_MODEL>", "<MID_COST_MEDIUM_MODEL_A>", "<MID_COST_MEDIUM_MODEL_B>"],
  "model_tiers": {
    "low_cost_medium_capability": { "label": "低价 · 中等能力", "models": ["<LOW_COST_MEDIUM_MODEL>"] },
    "mid_cost_medium_capability": { "label": "中价 · 中等能力", "models": ["<MID_COST_MEDIUM_MODEL_A>", "<MID_COST_MEDIUM_MODEL_B>"] },
    "high_cost_strong_capability": { "label": "高价 · 强能力（默认不下放）", "models": [] }
  },
  "api_key_file": "~/.config/llm-worker/gateway.key"
}
```

`model_tiers` 是纯描述性映射：某模型属于哪一档，由使用者按自己网关的定价与实测能力填写；工具不会据此自动改写你指定的模型。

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
- 仓库内不放任何密钥、网关地址或模型清单；这些一律通过环境变量或用户配置文件提供。

## License

[MIT](LICENSE)
