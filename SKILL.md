---
name: llm-worker
description: >-
  主从多模型调度桥：父模型负责规划、定契约与验收合并，按任务难度通过受控自治子代理（dispatch_subproject_task）或单项工具把探索、审计初筛、编译修错、样板生成派给跨源混排档位（low/mid）上的子模型，支持首选不可用时自动轮询备用与 MCP 回传预算硬控。高难度与高风险任务严禁下放。
---

# llm-worker

## 一、档位、跨源混排与故障切备（Schema v3）

模型按成本与实测能力编排到全局档位（`routing.tiers`），支持将不同来源（多提供商）的模型混入同一档位并按顺序配置首选与备用：

> 能力：`low`（低价 · 轻量任务） ＜ `mid`（中价 · 中等任务）；`high`（高价 · 强能力，`allow_auto_delegate=false`）默认不下放。

| 档位 | 定位 | 适用任务 |
|---|---|---|
| **`low`**（默认） | 轻量、低单价 | 批量静态审计初筛、单文件或报错明确的简单修复、日志归类、简单样板、范围明确的子项目探索修复 |
| **`mid`** | 强于 `low` 档 | 2~4 个文件的局部联动修改、分支较多的 bug 修复、`low` 档受阻时的 `fallback_tier` 升档目标 |

调度与容灾规则：
- **按档位派发（推荐）**：传 `tier="low"` 或 `tier="mid"`（启用 `routing.enabled=true` 时不传参数默认走 `default_tier`），遇 429/5xx/断连/超时/鉴权异常时自动按序切至同档位备用模型，并在进程内存中短时冷却故障候选（不落盘）。
- **显式模型默认直连**：传入 `model`（支持 `provider::model` 跨源精准指定）时默认严格直连不切备；若用户在配置/Web UI 开启了 `explicit_model_failover` 或单次传入 `allow_failover=true`，失败时将自动沿所属档位顺延切备。
- **400 不误切**：请求参数/工具协议 `400` 报错不触发渠道切换；子代理原生 `tools` 400 不兼容时自动本地降级 JSON 动作协议。

## 二、选型与禁派红线

1. **轻任务 / 明确子模块修复** → 优先用 `dispatch_subproject_task` 派给 `tier="low"`，内部自主完成“读档 → 修改 → 跑验收 → 修复”，减少父模型高频微操。
2. **中等局部任务** → 主动指定 `tier="mid"`，或在 `low` 档任务中传 `fallback_tier="mid"` 作为逻辑受阻时的单次纵向升档目标。
3. **高难度任务严禁下放**，由父模型亲自完成：
   - 跨模块架构设计与重构、全局接口契约调整
   - 复杂并发、隐蔽状态污染、底层协议级排障
   - 需求模糊、没有文件白名单或没有确定性验收命令
   - 鉴权、资金、系统权限、不可逆数据操作等高风险代码
4. **止损**：中价档跑满步数/轮次仍未通过，不得无限重试、不得升到 `high` 档，立即收回由父模型处理。

## 三、角色分工与上下文治理

- **父模型**：定级、拆出最小契约与写入白名单（`allowed_files` / `allowed_globs`）、提供 `check_cmd`、审阅落盘的 `diff.patch` / `summary.md`、亲自复跑验证后合并。
- **子模型**：只在隔离 worktree 与文件白名单内执行；读全工作区开放，写盘严格锁白名单，命令仅限 `check_cmd`。
- **回传预算与长会话治理**：
  - MCP 所有工具回传默认硬截断在 `max_mcp_response_chars`（默认 4,500 字符 ≈ 1,200~1,500 Token），完整 `result.json` / `summary.md` / `diff.patch` / `check.log` / `trace.jsonl` 自动落盘至 `.llm-worker/runs/<run_id>/`。
  - 宿主长会话建议控制在 150k~200k 上下文以内，达到阈值前主动整理交接单（如 `HANDOFF.md`）并重开会话，避免多次自动压缩导致缓存重算。

## 四、调用方式

MCP 工具：
- `dispatch_subproject_task`（推荐粗粒度子代理入口，支持 `tier` / `fallback_tier` / `allow_failover`）
- `worker_list_models` / `worker_ask`（支持 `files` / `file_ranges` 后台直读大文件）/ `worker_audit` / `worker_worktree` / `worker_compile_loop`（均支持 `tier` / `allow_failover` / `max_response_chars`）

命令行：

```bash
python llm_worker.py ui
python llm_worker.py models
python llm_worker.py agent --repo <repo> \
  --allow-glob "src/foo/*.py" \
  --task "修复参数校验遗漏，保留对外签名" \
  --check "pytest tests/test_foo.py" \
  --tier low --fallback-tier mid --max-steps 14
python llm_worker.py audit src/ --tier low --ext .py --output audit_report.md
python llm_worker.py ask --tier low --root <repo> --file "include/BigHeader.h:1-800" "总结该头文件接口"
python llm_worker.py ask --model "provider_a::<MID_MODEL>" "为以下接口生成单元测试草稿"
```

## 五、标准流程

1. 定级拆单 → 2. 调用 `dispatch_subproject_task`（自动建隔离 worktree + 内部多步闭环 + 横向切备/纵向升档 + 产物落盘） → 3. 按需审阅 `artifacts.summary_md` 与 `artifacts.diff_patch`、复跑测试 → 4. 合并并 `worktree cleanup`。

## 六、配置

`base_url`、密钥、`default_model` 在仓库内 `config.json` 中均留空，必须由使用者提供：

- 可视化界面：`python llm_worker.py ui`（Windows 可直接运行 `start-webui.bat` / `start-webui.ps1`），支持上级跨源档位编排与一键档位巡检
- 环境变量：`LLM_WORKER_TIER` / `LLM_WORKER_PROVIDER` / `LLM_WORKER_BASE_URL` / `LLM_WORKER_API_KEY`（或 `LLM_WORKER_KEY_FILE`）/ `LLM_WORKER_MODEL` / `LLM_WORKER_MAX_MCP_CHARS`
- 或用户配置文件 `~/.config/llm-worker/config.json`（路径可用 `LLM_WORKER_CONFIG` 覆盖）
