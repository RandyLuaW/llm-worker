---
name: llm-worker
description: >-
  主从多模型调度桥：父模型负责规划、定契约与验收合并，按任务难度把审计初筛、编译修错、样板生成派给 OpenAI 兼容网关上的低成本子模型（分低价中等能力 / 中价中等能力两档，具体模型 ID 由使用者配置），高难度任务严禁下放。当用户要求“派给便宜模型做审计或修编译”、“主从协作”、“换用某个子模型跑任务”或“打开配置界面探测可用模型”时使用。
---

# llm-worker

## 一、档位与能力梯度

模型按成本与实测能力分档，工具与文档只认档位，不认厂商模型名：

> 能力：`低价 · 中等能力` ＜ `中价 · 中等能力`；`高价 · 强能力` 默认不下放。

| 档位 | 定位 | 适用任务 |
|---|---|---|
| **低价 · 中等能力**（默认） | 轻量、低单价 | 批量静态审计初筛、单文件或报错明确的简单修复、日志归类、简单样板 |
| **中价 · 中等能力**（同级互备，2 个为宜） | 强于低价档 | 2~4 个文件的局部联动修改、分支较多的 bug 修复、低价档一轮未修通的明确任务；一个限流或格式不稳时切另一个 |

配置里用 `model_tiers` 把档位映射到你网关上的真实模型 ID；`allowed_models` 是可选的硬白名单，只作用于声明它的那个网关地址，换网关后自动失效。

## 二、选型与禁派红线

1. **轻任务** → 默认用低价档。
2. **中等局部任务** → 主动指定中价档模型；一个限流或格式不稳时切另一个。
3. **高难度任务严禁下放**，由父模型亲自完成：
   - 跨模块架构设计与重构、全局接口契约调整
   - 复杂并发、隐蔽状态污染、底层协议级排障
   - 需求模糊、没有文件白名单或没有确定性验收命令
   - 鉴权、资金、系统权限、不可逆数据操作等高风险代码
4. **止损**：中价档跑满轮次仍未通过，不得无限重试、不得升到高价档，立即收回由父模型处理。

## 三、角色分工

- **父模型**：定级、拆出最小契约与 `allowed_files`、提供 `check_cmd`、逐行审 `git diff`、亲自复跑验证后合并。
- **子模型**：只在隔离 worktree 与文件白名单内执行。
- 禁止无白名单写盘、禁止直接改主分支、禁止不审 diff 就采信“已通过”。

## 四、调用方式

MCP 工具：`worker_list_models` / `worker_ask` / `worker_audit` / `worker_worktree` / `worker_compile_loop`。

命令行（`<LOW_COST_MODEL>` / `<MID_COST_MODEL>` 换成你配置里的真实模型 ID）：

```bash
python llm_worker.py ui
python llm_worker.py models
python llm_worker.py probe --deep --model <LOW_COST_MODEL>
python llm_worker.py audit src/ --ext .py --output audit_report.md
python llm_worker.py ask --model <MID_COST_MODEL> "为以下接口生成单元测试草稿"
python llm_worker.py worktree create --repo <repo> --name fix-123
python llm_worker.py compile-loop --model <MID_COST_MODEL> \
  --workdir <repo>/.worktrees/fix-123 \
  --allow src/foo.py --allow src/bar.py \
  --task "修复跨文件参数校验遗漏，保留对外签名" \
  --check "pytest tests/test_foo.py" --max-iters 3
python llm_worker.py worktree diff --repo <repo> --name fix-123
```

## 五、标准流程

1. 定级拆单 → 2. `worktree create` 隔离 → 3. `compile-loop` / `audit` 派发 → 4. `worktree diff` 审阅、复跑测试、合并并 `worktree cleanup`。

## 六、必填配置

`base_url`、密钥、`default_model` 三项在仓库内 `config.json` 中都留空，必须由使用者提供：

- 可视化界面：`python llm_worker.py ui`（支持多提供商、探测 Key 可用模型与参数并一键自动填入，默认写入 `~/.config/llm-worker/config.json`）
- 环境变量：`LLM_WORKER_PROVIDER` / `LLM_WORKER_BASE_URL` / `LLM_WORKER_API_KEY`（或 `LLM_WORKER_KEY_FILE`）/ `LLM_WORKER_MODEL`
- 或用户配置文件 `~/.config/llm-worker/config.json`（路径可用 `LLM_WORKER_CONFIG` 覆盖）
