---
name: llm-worker
description: >-
  主从多模型调度桥：父模型负责规划、定契约与验收合并，按任务难度通过受控自治子代理（dispatch_subproject_task）或单项工具把探索、审计初筛、编译修错、样板生成派给 OpenAI 兼容网关上的低/中价子模型，并严控 MCP 回传长度落盘产物。高难度与高风险任务严禁下放。
---

# llm-worker

## 一、档位与能力梯度

模型按成本与实测能力分档，工具与文档只认档位，不认厂商模型名：

> 能力：`低价 · 中等能力` ＜ `中价 · 中等能力`；`高价 · 强能力` 默认不下放。

| 档位 | 定位 | 适用任务 |
|---|---|---|
| **低价 · 中等能力**（默认） | 轻量、低单价 | 批量静态审计初筛、单文件或报错明确的简单修复、日志归类、简单样板、范围明确的子项目探索修复 |
| **中价 · 中等能力**（同级互备，2 个为宜） | 强于低价档 | 2~4 个文件的局部联动修改、分支较多的 bug 修复、低价档受阻时的 `fallback_model` 备援 |

配置里用 `model_tiers` 把档位映射到你网关上的真实模型 ID；`allowed_models` 是可选的硬白名单，只作用于声明它的那个网关地址，换网关后自动失效。

## 二、选型与禁派红线

1. **轻任务 / 明确子模块修复** → 优先用 `dispatch_subproject_task` 派给低价档，内部自主完成“读档 → 修改 → 跑验收 → 修复”，减少父模型高频微操。
2. **中等局部任务** → 主动指定中价档模型，或传 `fallback_model` 作为低价档受阻时的单次升档备援。
3. **高难度任务严禁下放**，由父模型亲自完成：
   - 跨模块架构设计与重构、全局接口契约调整
   - 复杂并发、隐蔽状态污染、底层协议级排障
   - 需求模糊、没有文件白名单或没有确定性验收命令
   - 鉴权、资金、系统权限、不可逆数据操作等高风险代码
4. **止损**：中价档跑满步数/轮次仍未通过，不得无限重试、不得升到高价档，立即收回由父模型处理。

## 三、角色分工与上下文治理

- **父模型**：定级、拆出最小契约与写入白名单（`allowed_files` / `allowed_globs`）、提供 `check_cmd`、审阅落盘的 `diff.patch` / `summary.md`、亲自复跑验证后合并。
- **子模型**：只在隔离 worktree 与文件白名单内执行；读全工作区开放，写盘严格锁白名单，命令仅限 `check_cmd`。
- **回传预算与长会话治理**：
  - MCP 所有工具回传默认硬截断在 `max_mcp_response_chars`（默认 4,500 字符 ≈ 1,200~1,500 Token），完整 `result.json` / `summary.md` / `diff.patch` / `check.log` / `trace.jsonl` 自动落盘至 `.llm-worker/runs/<run_id>/`。
  - 宿主长会话建议控制在 150k~200k 上下文以内，达到阈值前主动整理交接单（如 `HANDOFF.md`）并重开会话，避免多次自动压缩导致缓存重算。

## 四、调用方式

MCP 工具：
- `dispatch_subproject_task`（推荐粗粒度子代理入口）
- `worker_list_models` / `worker_ask`（支持 `files` / `file_ranges` 后台直读大文件）/ `worker_audit` / `worker_worktree` / `worker_compile_loop`（所有工具均支持 `max_response_chars`）

命令行（`<LOW_COST_MODEL>` / `<MID_COST_MODEL>` 换成你配置里的真实模型 ID）：

```bash
python llm_worker.py ui
python llm_worker.py models
python llm_worker.py probe --deep --model <LOW_COST_MODEL>
python llm_worker.py agent --repo <repo> \
  --allow-glob "src/foo/*.py" \
  --task "修复参数校验遗漏，保留对外签名" \
  --check "pytest tests/test_foo.py" \
  --fallback-model <MID_COST_MODEL> --max-steps 14
python llm_worker.py audit src/ --ext .py --output audit_report.md
python llm_worker.py ask --root <repo> --file "include/BigHeader.h:1-800" "总结该头文件接口与结构体布局"
python llm_worker.py ask --model <MID_COST_MODEL> "为以下接口生成单元测试草稿"
```

## 五、标准流程

1. 定级拆单 → 2. 调用 `dispatch_subproject_task`（自动建隔离 worktree + 内部多步闭环 + 产物落盘） → 3. 按需审阅 `artifacts.summary_md` 与 `artifacts.diff_patch`、复跑测试 → 4. 合并并 `worktree cleanup`。

## 六、必填配置

`base_url`、密钥、`default_model` 三项在仓库内 `config.json` 中都留空，必须由使用者提供：

- 可视化界面：`python llm_worker.py ui`（Windows 可直接运行 `start-webui.bat` / `start-webui.ps1`）
- 环境变量：`LLM_WORKER_PROVIDER` / `LLM_WORKER_BASE_URL` / `LLM_WORKER_API_KEY`（或 `LLM_WORKER_KEY_FILE`）/ `LLM_WORKER_MODEL` / `LLM_WORKER_MAX_MCP_CHARS`
- 或用户配置文件 `~/.config/llm-worker/config.json`（路径可用 `LLM_WORKER_CONFIG` 覆盖）
