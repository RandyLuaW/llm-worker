#!/usr/bin/env python3
"""Local Web UI for llm-worker provider & model parameter configuration.

Zero third-party Python dependencies (Python stdlib only).
Binds strictly to loopback (127.0.0.1) with a per-session random token.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure sibling llm_worker.py is importable when run directly
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import llm_worker  # noqa: E402


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    return f"{s[:4]}••••{s[-4:]}"


def _sanitize_doc_for_ui(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of normalized v2 config with raw api_key values masked."""
    norm = llm_worker.normalize_config_doc(doc)
    out_providers: dict[str, Any] = {}
    for pid, prov in norm["providers"].items():
        p_copy = dict(prov)
        raw_key = str(p_copy.get("api_key") or "").strip()
        p_copy["api_key"] = ""
        p_copy["has_api_key"] = bool(raw_key)
        p_copy["api_key_masked"] = _mask_secret(raw_key)
        p_copy["api_key_action"] = "keep"
        out_providers[pid] = p_copy
    return {
        "schema_version": 3,
        "active_provider": norm["active_provider"],
        "routing": norm["routing"],
        "providers": out_providers,
    }


def _merge_saved_secrets(incoming_doc: dict[str, Any], existing_doc: dict[str, Any]) -> dict[str, Any]:
    """Preserve existing inline api_key when UI sends api_key_action == 'keep'."""
    existing_norm = llm_worker.normalize_config_doc(existing_doc)
    existing_provs = existing_norm.get("providers", {})
    raw_provs = incoming_doc.get("providers") if isinstance(incoming_doc.get("providers"), dict) else {}
    merged_provs: dict[str, Any] = {}
    for pid, pval in raw_provs.items():
        if not isinstance(pval, dict):
            continue
        p_copy = dict(pval)
        action = str(p_copy.pop("api_key_action", "keep")).strip().lower()
        p_copy.pop("has_api_key", None)
        p_copy.pop("api_key_masked", None)
        new_key = str(p_copy.get("api_key") or "").strip()
        old_key = str(existing_provs.get(pid, {}).get("api_key") or "").strip()
        if action == "clear":
            p_copy["api_key"] = ""
        elif action == "set":
            p_copy["api_key"] = new_key
        else:
            p_copy["api_key"] = new_key if new_key else old_key
        merged_provs[pid] = p_copy

    raw_routing = incoming_doc.get("routing")
    if not isinstance(raw_routing, dict):
        raw_routing = existing_norm.get("routing")
    clean = llm_worker.normalize_config_doc({
        "schema_version": 3,
        "active_provider": incoming_doc.get("active_provider"),
        "routing": raw_routing,
        "providers": merged_provs,
    })
    return clean


def _resolve_draft_key(
    draft: dict[str, Any],
    existing_doc: dict[str, Any],
    provider_id: str,
) -> str:
    """Resolve API key for probe/test calls from draft UI inputs or saved config."""
    explicit_key = str(draft.get("api_key") or "").strip()
    key_action = str(draft.get("api_key_action") or "keep").strip().lower()
    saved_key = ""
    if key_action != "clear":
        norm = llm_worker.normalize_config_doc(existing_doc)
        saved_key = str(norm.get("providers", {}).get(provider_id, {}).get("api_key") or "").strip()
    return llm_worker.resolve_provider_api_key(
        api_key=explicit_key or saved_key,
        key_file=str(draft.get("api_key_file") or "").strip(),
        api_key_env=str(draft.get("api_key_env") or "LLM_WORKER_API_KEY").strip(),
        required=True,
    )


class ConfigTargetResolver:
    def __init__(self, custom_config_path: str | None = None) -> None:
        self.custom_path = Path(custom_config_path).expanduser().resolve() if custom_config_path else None
        self.default_target = "custom" if self.custom_path else "user"

    def resolve(self, target: str | None) -> tuple[str, Path]:
        t = (target or self.default_target).strip().lower()
        if t == "custom" and self.custom_path is not None:
            return ("custom", self.custom_path)
        if t == "default":
            return ("default", llm_worker.DEFAULT_CONFIG_PATH)
        return ("user", llm_worker.USER_CONFIG_PATH)

    def available_targets(self) -> list[dict[str, Any]]:
        items = [
            {
                "id": "user",
                "label": "用户配置（推荐，不入库）",
                "path": str(llm_worker.USER_CONFIG_PATH),
                "exists": llm_worker.USER_CONFIG_PATH.exists(),
            },
            {
                "id": "default",
                "label": "默认配置（技能/仓库目录）",
                "path": str(llm_worker.DEFAULT_CONFIG_PATH),
                "exists": llm_worker.DEFAULT_CONFIG_PATH.exists(),
            },
        ]
        if self.custom_path is not None:
            items.insert(0, {
                "id": "custom",
                "label": "指定配置文件",
                "path": str(self.custom_path),
                "exists": self.custom_path.exists(),
            })
        return items


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>LLM Worker · 可视化配置中心</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-2: #162032;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #0ea5e9;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #ef4444;
    --radius: 10px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    font-size: 14px;
    line-height: 1.5;
  }
  header {
    position: sticky; top: 0; z-index: 20;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 12px 20px;
    background: rgba(15, 23, 42, 0.94);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; }
  .brand-badge {
    background: linear-gradient(135deg, #38bdf8, #6366f1);
    color: #0f172a; font-weight: 800; font-size: 11px; padding: 2px 7px; border-radius: 999px;
  }
  .header-controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .path-pill {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12px; color: var(--muted); background: var(--panel);
    border: 1px solid var(--border); padding: 4px 10px; border-radius: 6px;
    max-width: 360px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .dirty-dot { display: none; color: var(--amber); font-weight: 600; font-size: 12px; }
  .dirty-dot.show { display: inline; }
  .layout {
    display: grid; grid-template-columns: 260px 1fr; gap: 16px;
    max-width: 1440px; margin: 0 auto; padding: 16px 20px 48px;
  }
  @media (max-width: 960px) { .layout { grid-template-columns: 1fr; } }
  aside, .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 16px;
  }
  aside { align-self: start; position: sticky; top: 68px; }
  .section-title {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    margin: 0 0 12px; font-size: 15px; font-weight: 700;
  }
  .provider-list { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
  .prov-item {
    display: flex; flex-direction: column; gap: 2px;
    padding: 10px 12px; border-radius: 8px; cursor: pointer;
    border: 1px solid var(--border); background: var(--panel-2);
    transition: border-color .15s, background .15s;
  }
  .prov-item:hover { border-color: var(--accent); }
  .prov-item.selected { border-color: var(--accent); background: rgba(56, 189, 248, 0.12); }
  .prov-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .prov-name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .prov-meta { font-size: 12px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .badge {
    display: inline-block; font-size: 11px; padding: 1px 7px; border-radius: 999px;
    background: rgba(148, 163, 184, 0.16); color: var(--text); white-space: nowrap;
  }
  .badge.active { background: rgba(34, 197, 94, 0.2); color: #86efac; }
  .badge.ok { background: rgba(34, 197, 94, 0.18); color: #86efac; }
  .badge.warn { background: rgba(245, 158, 11, 0.2); color: #fcd34d; }
  .badge.err { background: rgba(239, 68, 68, 0.2); color: #fca5a5; }
  .badge.info { background: rgba(56, 189, 248, 0.18); color: #7dd3fc; }
  .btn-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  button {
    appearance: none; border: 1px solid var(--border); background: var(--panel-2);
    color: var(--text); padding: 7px 12px; border-radius: 7px; cursor: pointer;
    font-size: 13px; font-weight: 500; transition: all .15s;
  }
  button:hover:not(:disabled) { border-color: var(--accent); background: #223047; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button.primary { background: var(--accent-2); border-color: var(--accent-2); color: #fff; font-weight: 600; }
  button.primary:hover:not(:disabled) { background: var(--accent); border-color: var(--accent); color: #0f172a; }
  button.success { background: #16a34a; border-color: #16a34a; color: #fff; font-weight: 600; }
  button.success:hover:not(:disabled) { background: #22c55e; border-color: #22c55e; color: #052e16; }
  button.danger { border-color: rgba(239, 68, 68, 0.5); color: #fca5a5; }
  button.danger:hover:not(:disabled) { background: rgba(239, 68, 68, 0.2); border-color: var(--red); }
  button.sm { padding: 4px 8px; font-size: 12px; }
  main { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .grid-3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  @media (max-width: 720px) { .grid-2, .grid-3 { grid-template-columns: 1fr; } }
  .field { display: flex; flex-direction: column; gap: 5px; }
  .field label { font-size: 12px; color: var(--muted); font-weight: 500; }
  input[type="text"], input[type="password"], input[type="number"], select, textarea {
    width: 100%; background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 7px; padding: 7px 10px;
    font-size: 13px; font-family: inherit;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); }
  textarea { resize: vertical; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
  .banner {
    padding: 9px 12px; border-radius: 8px; font-size: 12px;
    background: rgba(245, 158, 11, 0.14); border: 1px solid rgba(245, 158, 11, 0.4); color: #fde68a;
  }
  .probe-box {
    border: 1px solid rgba(56, 189, 248, 0.45);
    background: linear-gradient(180deg, rgba(56, 189, 248, 0.06), rgba(30, 41, 59, 0.9));
  }
  .table-wrap { overflow-x: auto; margin-top: 10px; border: 1px solid var(--border); border-radius: 8px; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
  th { background: var(--panel-2); color: var(--muted); font-weight: 600; white-space: nowrap; }
  tr:last-child td { border-bottom: none; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .inline-input { padding: 4px 6px !important; font-size: 12px !important; width: 88px !important; }
  .inline-select { padding: 4px 6px !important; font-size: 12px !important; width: auto !important; }
  .chk-label { display: inline-flex; align-items: center; gap: 5px; font-size: 12.5px; color: var(--text); cursor: pointer; }
  .muted { color: var(--muted); font-size: 12px; }
  .toast {
    position: fixed; right: 20px; bottom: 20px; z-index: 50;
    max-width: 440px; padding: 11px 15px; border-radius: 9px;
    background: #0f172a; border: 1px solid var(--border); color: var(--text);
    box-shadow: 0 10px 28px rgba(0,0,0,0.45); display: none; white-space: pre-wrap;
  }
  .toast.show { display: block; }
  .toast.ok { border-color: var(--green); }
  .toast.err { border-color: var(--red); color: #fecaca; }
  .empty { text-align: center; padding: 20px; color: var(--muted); }
  .tabs { display: flex; gap: 6px; margin-bottom: 8px; }
  .tab { padding: 4px 10px; font-size: 12px; border-radius: 6px; border: 1px solid var(--border); cursor: pointer; }
  .tab.on { background: rgba(56, 189, 248, 0.18); border-color: var(--accent); color: #7dd3fc; }
  .view-tabs { display: flex; gap: 8px; margin-bottom: 14px; border-bottom: 1px solid var(--border); padding-bottom: 10px; }
  .view-tab {
    padding: 7px 14px; font-size: 13px; font-weight: 600; border-radius: 8px;
    border: 1px solid var(--border); background: #0f172a; color: var(--muted); cursor: pointer;
  }
  .view-tab.on {
    background: rgba(56, 189, 248, 0.16); border-color: var(--accent); color: #7dd3fc;
  }
  .tier-card {
    background: #0d1526; border: 1px solid var(--border); border-radius: 10px;
    padding: 13px 15px; margin-bottom: 12px;
  }
  .tier-head {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    flex-wrap: wrap; margin-bottom: 10px;
  }
  .cand-add-bar {
    display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 10px;
    padding-top: 10px; border-top: 1px dashed var(--border);
  }
  .prio-pill {
    display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: rgba(56, 189, 248, 0.14); color: #7dd3fc;
  }
  .prio-pill.backup { background: rgba(148, 163, 184, 0.14); color: #cbd5e1; }
  .warn-pill {
    display: inline-block; padding: 2px 6px; border-radius: 6px; font-size: 11px;
    background: rgba(248, 113, 113, 0.15); color: #fca5a5;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>LLM Worker</span>
    <span class="brand-badge">Web UI</span>
  </div>
  <div class="header-controls">
    <select id="targetSelect" style="width:auto"></select>
    <span id="pathPill" class="path-pill" title=""></span>
    <span id="dirtyDot" class="dirty-dot">● 未保存</span>
    <button id="saveBtn" class="primary">保存配置 (Ctrl+S)</button>
    <button id="shutdownBtn" class="danger sm" title="停止本地 Web UI 服务">关闭服务</button>
  </div>
</header>

<div class="layout">
  <aside>
    <button id="openRoutingAsideBtn" class="primary" style="width:100%;margin-bottom:12px">⚡ 上级路由与档位控制</button>
    <div class="section-title">
      <span>模型提供商</span>
      <button id="addProvBtn" class="sm primary">+ 新增</button>
    </div>
    <div id="providerList" class="provider-list"></div>
    <div class="btn-row">
      <button id="setActiveBtn" class="sm">设为激活</button>
      <button id="dupProvBtn" class="sm">复制</button>
      <button id="delProvBtn" class="sm danger">删除</button>
    </div>
    <p class="muted" style="margin-top:12px">
      运行时默认使用带「激活」标记的提供商，也可用 <code>--provider &lt;id&gt;</code> 临时指定。
    </p>
  </aside>

  <main>
    <div id="repoWarn" class="banner" style="display:none">
      当前正在编辑默认配置路径。如果该文件位于 Git 仓库中，请勿直接写入明文 API Key（建议使用密钥文件或环境变量，或切回「用户配置」）。
    </div>

    <div class="view-tabs">
      <button id="tabRoutingBtn" class="view-tab on">⚡ 上级控制：跨源档位路由与备援</button>
      <button id="tabProvidersBtn" class="view-tab">🔌 提供商资源池与模型探测</button>
    </div>

    <!-- Upper-level Routing & Failover View -->
    <div id="routingView">
      <section class="card">
        <div class="section-title">
          <span>上级路由总控与故障转移策略</span>
          <span id="routingStatusBadge" class="badge"></span>
        </div>
        <div style="display:flex;gap:18px;flex-wrap:wrap;margin-bottom:12px">
          <label class="chk-label" style="font-weight:600">
            <input id="rEnabled" type="checkbox" /> 启用上级跨渠道路由（按档位混排多来源模型 + 首选不可用自动轮询备用）
          </label>
          <label class="chk-label" title="默认关闭：显式传入 --model / model 时严格直连不切备；开启后若命中某档位候选，故障时将自动沿所属档位顺延切备。">
            <input id="rExplicitFailover" type="checkbox" /> 显式指定模型失败时自动切所属档位备用（默认关闭 = 严格直连）
          </label>
          <label class="chk-label">
            <input id="rRetryNet" type="checkbox" /> 网络断开 / 超时 / 响应异常时切备
          </label>
        </div>
        <div class="grid-4">
          <div class="field">
            <label>默认派发档位 (default_tier)</label>
            <select id="rDefaultTier"></select>
          </div>
          <div class="field">
            <label>全局调度策略 (strategy)</label>
            <select id="rStrategy">
              <option value="priority_failover">priority_failover（严格首选，失败按序切备）</option>
              <option value="round_robin">round_robin（健康候选轮询分摊，失败跳过）</option>
            </select>
          </div>
          <div class="field">
            <label>单次请求最大尝试数 (max_attempts)</label>
            <input id="rMaxAttempts" type="number" min="1" max="16" />
          </div>
          <div class="field">
            <label>进程内熔断冷却秒数 (cooldown_sec，不落盘)</label>
            <input id="rCooldownSec" type="number" min="0" max="3600" />
          </div>
        </div>
        <div class="grid-2" style="margin-top:10px">
          <div class="field">
            <label>瞬态限流/服务故障切备状态码（逗号分隔）</label>
            <input id="rRetryStatus" type="text" placeholder="408, 429, 500, 502, 503, 504" />
          </div>
          <div class="field">
            <label>渠道鉴权/余额/下线切备状态码（逗号分隔）</label>
            <input id="rRetryChannel" type="text" placeholder="401, 402, 403, 404" />
          </div>
        </div>
        <p class="muted" style="margin-top:8px">
          说明：400 参数/工具不兼容错误不会误触发切备；熔断表仅存进程内存（不写临时文件），全冷却时自动半开探测最早冷却候选。
        </p>
      </section>

      <section class="card">
        <div class="section-title">
          <span>档位混排编排（支持将不同提供商的模型混入同一档位，按序号排定首选 → 备用）</span>
          <div class="btn-row">
            <input id="newTierKeyInput" type="text" placeholder="自定义档位 ID（如 fast）" style="width:180px" />
            <button id="addTierBtn" class="sm">+ 新增档位</button>
          </div>
        </div>
        <div id="routingTiersContainer"></div>
      </section>
    </div>

    <div id="providersView" style="display:none">
    <!-- 1. Provider Connection Card -->
    <section class="card">
      <div class="section-title">
        <span>1. 提供商连接与全局参数</span>
        <span id="activeBadge" class="badge"></span>
      </div>
      <div class="grid-2">
        <div class="field">
          <label>提供商名称</label>
          <input id="pName" type="text" placeholder="例如：本地反代 / 官方接口" />
        </div>
        <div class="field">
          <label>提供商 ID（用于 --provider 参数）</label>
          <input id="pId" type="text" readonly style="opacity:.75" />
        </div>
      </div>

      <div class="field" style="margin-top:10px">
        <label>OpenAI 兼容网关地址 (base_url)</label>
        <input id="pBaseUrl" type="text" placeholder="https://YOUR_GATEWAY/v1" />
      </div>

      <div style="margin-top:12px">
        <label style="font-size:12px;color:var(--muted);display:block;margin-bottom:6px">鉴权方式（优先级：环境变量 &gt; 直接填写 Key &gt; 密钥文件）</label>
        <div class="grid-3">
          <div class="field">
            <label>密钥文件路径 (api_key_file，推荐)</label>
            <input id="pKeyFile" type="text" placeholder="~/.config/llm-worker/gateway.key" />
          </div>
          <div class="field">
            <label>环境变量名 (api_key_env)</label>
            <input id="pKeyEnv" type="text" placeholder="LLM_WORKER_API_KEY" />
          </div>
          <div class="field">
            <label>直接填写 API Key（可选，已脱敏）</label>
            <div style="display:flex;gap:6px">
              <input id="pApiKey" type="password" placeholder="留空表示保持原值或不使用" />
              <button id="clearKeyBtn" class="sm danger" type="button" title="清除已保存的明文 Key">清除</button>
            </div>
            <span id="keyStatusHint" class="muted"></span>
          </div>
        </div>
      </div>

      <div class="grid-3" style="margin-top:12px">
        <div class="field">
          <label>默认模型 (default_model)</label>
          <input id="pDefaultModel" type="text" list="knownModelsDatalist" placeholder="可手动填写或由下方探测自动填入" />
          <datalist id="knownModelsDatalist"></datalist>
        </div>
        <div class="field">
          <label>超时秒数 (timeout_sec)</label>
          <input id="pTimeout" type="number" min="1" max="1800" />
        </div>
        <div class="field">
          <label>并发上限 (max_concurrency, 1..8)</label>
          <input id="pConcurrency" type="number" min="1" max="8" />
        </div>
      </div>

      <div class="grid-3" style="margin-top:12px">
        <div class="field">
          <label>单文件审计字节上限 (max_file_bytes)</label>
          <input id="pMaxBytes" type="number" min="4096" step="4096" />
        </div>
        <div class="field">
          <label>MCP 回传字符预算 (≈1500 Token)</label>
          <input id="pMaxMcpChars" type="number" min="1000" max="32000" step="500" />
        </div>
        <div class="field">
          <label>自定义请求头 (extra_headers，JSON 对象)</label>
          <input id="pExtraHeaders" type="text" placeholder='{}' />
        </div>
      </div>
    </section>

    <!-- 2. Probe & Auto-Fill Card -->
    <section class="card probe-box">
      <div class="section-title">
        <span>2. 探测 Key 可用模型与对应参数</span>
        <span id="probeSummary" class="muted">先点击「探测可用模型」拉取网关模型清单</span>
      </div>
      <div class="btn-row">
        <button id="probeModelsBtn" class="primary">探测可用模型（零 Token）</button>
        <button id="probeParamsBtn">深度探测选中模型参数</button>
        <button id="autoFillBtn" class="success">自动填入选中模型与参数</button>
        <label class="chk-label"><input id="chkJsonTest" type="checkbox" checked /> 深度探测含 JSON 模式</label>
        <label class="chk-label"><input id="chkToolTest" type="checkbox" checked /> 深度探测含 Tool Calling</label>
        <label class="chk-label"><input id="chkSyncAllowed" type="checkbox" /> 填入时同步白名单</label>
        <label class="chk-label"><input id="chkSetDefault" type="checkbox" checked /> 默认模型为空时自动填入</label>
      </div>
      <div class="btn-row" style="margin-top:10px">
        <input id="probeFilter" type="text" placeholder="按模型 ID 过滤..." style="max-width:260px" />
        <button id="selAllBtn" class="sm">全选当前</button>
        <button id="selNoneBtn" class="sm">取消全选</button>
        <button id="selNewBtn" class="sm">仅选未配置</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th style="width:34px"><input id="probeCheckAll" type="checkbox" /></th>
              <th>模型 ID</th>
              <th>状态 / 延迟</th>
              <th>上下文</th>
              <th>最大输出</th>
              <th>Token 字段</th>
              <th>能力特征</th>
              <th>来源</th>
            </tr>
          </thead>
          <tbody id="probeTbody">
            <tr><td colspan="8" class="empty">尚未探测。填好网关地址与 Key 后点击「探测可用模型」。</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 3. Configured Models & Parameters Card -->
    <section class="card">
      <div class="section-title">
        <span>3. 已配置模型参数与档位</span>
        <div class="btn-row">
          <input id="manualModelInput" type="text" placeholder="手动添加模型 ID" style="width:220px" />
          <button id="addModelBtn" class="sm">+ 添加模型</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>模型 ID</th>
              <th>上下文</th>
              <th>最大输出</th>
              <th>Token 字段</th>
              <th>温度</th>
              <th>Top-P</th>
              <th>兼容开关</th>
              <th>档位</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="modelsTbody">
            <tr><td colspan="9" class="empty">暂无模型参数配置，可使用上方「自动填入」或手动添加。</td></tr>
          </tbody>
        </table>
      </div>

      <div style="margin-top:14px">
        <div class="section-title" style="margin-bottom:6px">
          <span style="font-size:13.5px">硬白名单 (allowed_models，留空则不限制)</span>
          <div class="btn-row">
            <button id="syncAllowedFromModelsBtn" class="sm">从已配置模型同步</button>
            <button id="clearAllowedBtn" class="sm">清空白名单</button>
          </div>
        </div>
        <textarea id="pAllowedModels" rows="2" placeholder="每行一个模型 ID，留空表示允许该网关下的任意模型"></textarea>
      </div>
    </section>
    </div>
  </main>
</div>

<div id="toast" class="toast"></div>

<script>
const TOKEN = __SESSION_TOKEN__;
let state = {
  target: "user",
  targets: [],
  filePath: "",
  doc: null,
  selectedPid: null,
  dirty: false,
  activeView: "routing", // "routing" | "providers"
  tierTestResults: {},   // { tierKey: { "provider::model": { ok, latency_ms, error, skipped } } }
  probed: [],      // [{id, owned_by, has_metadata, params, deepOk, latency_ms, error, selected}]
};

const TIER_OPTIONS = [
  { key: "", label: "未分配" },
  { key: "low_cost_medium_capability", label: "低价 · 中等能力" },
  { key: "mid_cost_medium_capability", label: "中价 · 中等能力" },
  { key: "high_cost_strong_capability", label: "高价 · 强能力（不下放）" },
];

const $ = (id) => document.getElementById(id);

function showToast(msg, kind = "ok", ms = 3600) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast show " + kind;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = "toast"; }, ms);
}

async function api(path, opts = {}) {
  const headers = Object.assign({ "X-LLM-Worker-Token": TOKEN }, opts.headers || {});
  if (opts.body && typeof opts.body !== "string") {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(path, Object.assign({}, opts, { headers }));
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.error) {
    throw new Error(data.error || ("HTTP " + resp.status));
  }
  return data;
}

function setDirty(flag) {
  state.dirty = flag;
  $("dirtyDot").classList.toggle("show", flag);
}

function curProvider() {
  if (!state.doc || !state.selectedPid) return null;
  return state.doc.providers[state.selectedPid] || null;
}

function getTierOfModel(prov, mid) {
  const tiers = prov.model_tiers || {};
  for (const [k, v] of Object.entries(tiers)) {
    const arr = Array.isArray(v) ? v : (v && Array.isArray(v.models) ? v.models : []);
    if (arr.includes(mid)) return k;
  }
  return "";
}

function setTierOfModel(prov, mid, tierKey) {
  if (!prov.model_tiers) prov.model_tiers = {};
  for (const opt of TIER_OPTIONS) {
    if (!opt.key) continue;
    if (!prov.model_tiers[opt.key]) {
      prov.model_tiers[opt.key] = { label: opt.label, models: [] };
    }
    const arr = prov.model_tiers[opt.key].models || [];
    prov.model_tiers[opt.key].models = arr.filter((x) => x !== mid);
  }
  if (tierKey && prov.model_tiers[tierKey]) {
    prov.model_tiers[tierKey].models.push(mid);
  }
}

function renderTargets() {
  const sel = $("targetSelect");
  sel.innerHTML = "";
  for (const t of state.targets) {
    const o = document.createElement("option");
    o.value = t.id;
    o.textContent = t.label + (t.exists ? "" : "（新建）");
    if (t.id === state.target) o.selected = true;
    sel.appendChild(o);
  }
  $("pathPill").textContent = state.filePath;
  $("pathPill").title = state.filePath;
  $("repoWarn").style.display = state.target === "default" ? "block" : "none";
}

function switchView(view) {
  state.activeView = view === "providers" ? "providers" : "routing";
  $("routingView").style.display = state.activeView === "routing" ? "block" : "none";
  $("providersView").style.display = state.activeView === "providers" ? "block" : "none";
  $("tabRoutingBtn").classList.toggle("on", state.activeView === "routing");
  $("tabProvidersBtn").classList.toggle("on", state.activeView === "providers");
}

function ensureRoutingDoc() {
  if (!state.doc) return null;
  if (!state.doc.routing || typeof state.doc.routing !== "object") {
    state.doc.routing = {
      enabled: false,
      default_tier: "low",
      strategy: "priority_failover",
      failover: {
        explicit_model_failover: false,
        retry_on_status: [408, 429, 500, 502, 503, 504],
        retry_on_channel_error: [401, 402, 403, 404],
        retry_on_network_error: true,
        max_attempts: 4,
        cooldown_sec: 60,
      },
      tiers: {
        low: { label: "低价 · 轻量任务（默认）", aliases: ["low_cost_medium_capability"], allow_auto_delegate: true, strategy: "", candidates: [] },
        mid: { label: "中价 · 中等任务", aliases: ["mid_cost_medium_capability"], allow_auto_delegate: true, strategy: "", candidates: [] },
        high: { label: "高价 · 强能力（默认不下放）", aliases: ["high_cost_strong_capability"], allow_auto_delegate: false, strategy: "", candidates: [] },
      },
    };
  }
  return state.doc.routing;
}

function getKnownModelsForProvider(pid) {
  const p = state.doc && state.doc.providers && state.doc.providers[pid];
  if (!p) return [];
  const s = new Set();
  if (p.default_model) s.add(p.default_model);
  for (const m of Object.keys(p.models || {})) s.add(m);
  for (const m of (p.allowed_models || [])) s.add(m);
  return Array.from(s);
}

function parseStatusCodes(str) {
  const out = [];
  for (const part of String(str || "").split(/[,\s]+/)) {
    const n = Number(part.trim());
    if (Number.isInteger(n) && n >= 100 && n <= 599 && !out.includes(n)) out.push(n);
  }
  return out;
}

function renderRoutingView() {
  const r = ensureRoutingDoc();
  if (!r) return;
  const fo = r.failover || (r.failover = {});
  const tiers = r.tiers || (r.tiers = {});
  const providers = (state.doc && state.doc.providers) || {};
  const provIds = Object.keys(providers);

  $("rEnabled").checked = Boolean(r.enabled);
  $("rExplicitFailover").checked = Boolean(fo.explicit_model_failover);
  $("rRetryNet").checked = fo.retry_on_network_error !== false;
  $("rStrategy").value = r.strategy || "priority_failover";
  $("rMaxAttempts").value = fo.max_attempts != null ? fo.max_attempts : 4;
  $("rCooldownSec").value = fo.cooldown_sec != null ? fo.cooldown_sec : 60;
  $("rRetryStatus").value = (fo.retry_on_status || [408, 429, 500, 502, 503, 504]).join(", ");
  $("rRetryChannel").value = (fo.retry_on_channel_error || [401, 402, 403, 404]).join(", ");

  const badge = $("routingStatusBadge");
  if (r.enabled) {
    badge.className = "badge active";
    badge.textContent = "已启用 · 默认档位: " + (r.default_tier || "low");
  } else {
    badge.className = "badge";
    badge.textContent = "未启用（沿用激活提供商模式）";
  }

  const defSel = $("rDefaultTier");
  defSel.innerHTML = "";
  for (const [tkey, tval] of Object.entries(tiers)) {
    const opt = document.createElement("option");
    opt.value = tkey;
    opt.textContent = `${tkey} — ${tval.label || tkey}`;
    if (tkey === r.default_tier) opt.selected = true;
    defSel.appendChild(opt);
  }

  const wrap = $("routingTiersContainer");
  wrap.innerHTML = "";
  for (const [tkey, tval] of Object.entries(tiers)) {
    if (!Array.isArray(tval.candidates)) tval.candidates = [];
    const card = document.createElement("div");
    card.className = "tier-card";

    // Header
    const head = document.createElement("div");
    head.className = "tier-head";

    const headLeft = document.createElement("div");
    headLeft.style.cssText = "display:flex;align-items:center;gap:8px;flex-wrap:wrap";
    const keySpan = document.createElement("span");
    keySpan.className = "badge active mono";
    keySpan.textContent = tkey;
    const labelIn = document.createElement("input");
    labelIn.type = "text";
    labelIn.value = tval.label || tkey;
    labelIn.style.width = "210px";
    labelIn.oninput = () => { tval.label = labelIn.value; setDirty(true); };

    const autoLbl = document.createElement("label");
    autoLbl.className = "chk-label";
    const autoChk = document.createElement("input");
    autoChk.type = "checkbox";
    autoChk.checked = tval.allow_auto_delegate !== false;
    autoChk.onchange = () => { tval.allow_auto_delegate = autoChk.checked; setDirty(true); };
    autoLbl.appendChild(autoChk);
    autoLbl.appendChild(document.createTextNode("允许自动下放/升档"));

    const stratSel = document.createElement("select");
    stratSel.className = "inline-select";
    for (const [sv, sl] of [["", "策略：跟随全局"], ["priority_failover", "策略：首选顺延"], ["round_robin", "策略：轮询分摊"]]) {
      const o = document.createElement("option");
      o.value = sv; o.textContent = sl;
      if ((tval.strategy || "") === sv) o.selected = true;
      stratSel.appendChild(o);
    }
    stratSel.onchange = () => { tval.strategy = stratSel.value; setDirty(true); };

    headLeft.appendChild(keySpan);
    headLeft.appendChild(labelIn);
    headLeft.appendChild(autoLbl);
    headLeft.appendChild(stratSel);

    const headRight = document.createElement("div");
    headRight.className = "btn-row";
    const testTierBtn = document.createElement("button");
    testTierBtn.className = "sm primary";
    testTierBtn.textContent = "⚡ 一键巡检本档位";
    testTierBtn.onclick = async () => {
      if (!tval.candidates.length) { showToast(`档位 ${tkey} 暂无候选模型`, "err"); return; }
      testTierBtn.disabled = true;
      testTierBtn.textContent = "巡检中...";
      try {
        const res = await api("/api/test/tier", {
          method: "POST",
          body: {
            target: state.target,
            tier: tkey,
            routing: state.doc.routing,
            providers: state.doc.providers,
          },
        });
        const map = {};
        for (const item of (res.results || [])) {
          map[`${item.provider}::${item.model}`] = item;
        }
        state.tierTestResults[tkey] = map;
        const okCnt = (res.results || []).filter((x) => x.ok).length;
        const totalCnt = (res.results || []).filter((x) => !x.skipped).length;
        renderRoutingView();
        showToast(`档位 ${tkey} 巡检完成：${okCnt}/${totalCnt} 可用`, okCnt > 0 ? "ok" : "err", 5000);
      } catch (err) {
        showToast("档位巡检失败: " + err.message, "err", 6000);
      } finally {
        testTierBtn.disabled = false;
        testTierBtn.textContent = "⚡ 一键巡检本档位";
      }
    };
    headRight.appendChild(testTierBtn);

    if (!["low", "mid", "high"].includes(tkey)) {
      const delTierBtn = document.createElement("button");
      delTierBtn.className = "sm danger";
      delTierBtn.textContent = "删除档位";
      delTierBtn.onclick = () => {
        delete tiers[tkey];
        if (r.default_tier === tkey) r.default_tier = Object.keys(tiers)[0] || "low";
        setDirty(true);
        renderRoutingView();
      };
      headRight.appendChild(delTierBtn);
    }

    head.appendChild(headLeft);
    head.appendChild(headRight);
    card.appendChild(head);

    // Candidates Table
    const tw = document.createElement("div");
    tw.className = "table-wrap";
    const tbl = document.createElement("table");
    tbl.innerHTML = `<thead><tr>
      <th style="width:82px">优先级</th>
      <th>来源提供商</th>
      <th>模型 ID</th>
      <th style="width:70px">启用</th>
      <th style="width:96px">超时覆盖(s)</th>
      <th>巡检状态</th>
      <th style="width:155px">排序 / 删除</th>
    </tr></thead>`;
    const tb = document.createElement("tbody");
    const testMap = state.tierTestResults[tkey] || {};

    if (!tval.candidates.length) {
      tb.innerHTML = `<tr><td colspan="7" class="empty">该档位暂未分配模型，可在下方选择不同提供商的模型混排加入。</td></tr>`;
    } else {
      tval.candidates.forEach((cand, idx) => {
        const tr = document.createElement("tr");
        const tdPrio = document.createElement("td");
        const pill = document.createElement("span");
        pill.className = "prio-pill" + (idx === 0 ? "" : " backup");
        pill.textContent = idx === 0 ? "#1 首选" : `#${idx + 1} 备用`;
        tdPrio.appendChild(pill);
        tr.appendChild(tdPrio);

        const tdProv = document.createElement("td");
        const pObj = providers[cand.provider];
        const provIdSpan = document.createElement("span");
        provIdSpan.className = "mono";
        provIdSpan.textContent = cand.provider;
        tdProv.appendChild(provIdSpan);
        tdProv.appendChild(document.createTextNode(" "));
        const provMetaSpan = document.createElement("span");
        if (pObj) {
          provMetaSpan.className = "muted";
          provMetaSpan.textContent = "(" + (pObj.name || cand.provider) + ")";
        } else {
          provMetaSpan.className = "warn-pill";
          provMetaSpan.textContent = "未找到该提供商";
        }
        tdProv.appendChild(provMetaSpan);
        tr.appendChild(tdProv);

        const tdMod = document.createElement("td");
        tdMod.className = "mono";
        tdMod.textContent = cand.model;
        tr.appendChild(tdMod);

        const tdEn = document.createElement("td");
        const enChk = document.createElement("input");
        enChk.type = "checkbox";
        enChk.checked = cand.enabled !== false;
        enChk.onchange = () => { cand.enabled = enChk.checked; setDirty(true); };
        tdEn.appendChild(enChk);
        tr.appendChild(tdEn);

        const tdTo = document.createElement("td");
        const toIn = document.createElement("input");
        toIn.type = "number";
        toIn.className = "inline-input";
        toIn.placeholder = "默认";
        toIn.value = cand.timeout_sec != null ? cand.timeout_sec : "";
        toIn.oninput = () => {
          const n = Number(toIn.value);
          if (toIn.value.trim() && n > 0) cand.timeout_sec = n;
          else delete cand.timeout_sec;
          setDirty(true);
        };
        tdTo.appendChild(toIn);
        tr.appendChild(tdTo);

        const tdStat = document.createElement("td");
        const trRes = testMap[`${cand.provider}::${cand.model}`];
        if (!trRes) {
          tdStat.innerHTML = `<span class="muted">未巡检</span>`;
        } else if (trRes.skipped) {
          tdStat.innerHTML = `<span class="muted">已停用（跳过）</span>`;
        } else if (trRes.ok) {
          tdStat.innerHTML = `<span class="status-ok">可用 ${trRes.latency_ms}ms</span>`;
        } else {
          const errSpan = document.createElement("span");
          errSpan.className = "status-err";
          errSpan.textContent = "失败: " + String(trRes.error || "").slice(0, 48);
          errSpan.title = String(trRes.error || "");
          tdStat.appendChild(errSpan);
        }
        tr.appendChild(tdStat);

        const tdAct = document.createElement("td");
        const actWrap = document.createElement("div");
        actWrap.className = "btn-row";
        const upBtn = document.createElement("button");
        upBtn.className = "sm";
        upBtn.textContent = "↑";
        upBtn.disabled = idx === 0;
        upBtn.onclick = () => {
          if (idx <= 0) return;
          const tmp = tval.candidates[idx - 1];
          tval.candidates[idx - 1] = tval.candidates[idx];
          tval.candidates[idx] = tmp;
          setDirty(true);
          renderRoutingView();
        };
        const dnBtn = document.createElement("button");
        dnBtn.className = "sm";
        dnBtn.textContent = "↓";
        dnBtn.disabled = idx >= tval.candidates.length - 1;
        dnBtn.onclick = () => {
          if (idx >= tval.candidates.length - 1) return;
          const tmp = tval.candidates[idx + 1];
          tval.candidates[idx + 1] = tval.candidates[idx];
          tval.candidates[idx] = tmp;
          setDirty(true);
          renderRoutingView();
        };
        const delBtn = document.createElement("button");
        delBtn.className = "sm danger";
        delBtn.textContent = "移除";
        delBtn.onclick = () => {
          tval.candidates.splice(idx, 1);
          setDirty(true);
          renderRoutingView();
        };
        actWrap.appendChild(upBtn);
        actWrap.appendChild(dnBtn);
        actWrap.appendChild(delBtn);
        tdAct.appendChild(actWrap);
        tr.appendChild(tdAct);

        tb.appendChild(tr);
      });
    }
    tbl.appendChild(tb);
    tw.appendChild(tbl);
    card.appendChild(tw);

    // Quick add candidate bar
    const addBar = document.createElement("div");
    addBar.className = "cand-add-bar";

    const provSel = document.createElement("select");
    provSel.style.width = "190px";
    for (const pid of provIds) {
      const o = document.createElement("option");
      o.value = pid;
      o.textContent = `${pid} (${providers[pid].name || pid})`;
      provSel.appendChild(o);
    }

    const dlId = `dl_models_${tkey}`;
    const dl = document.createElement("datalist");
    dl.id = dlId;

    const modelIn = document.createElement("input");
    modelIn.type = "text";
    modelIn.setAttribute("list", dlId);
    modelIn.placeholder = "选择或输入该提供商下的模型 ID";
    modelIn.style.width = "260px";

    const refreshModelList = () => {
      dl.innerHTML = "";
      const mids = getKnownModelsForProvider(provSel.value);
      for (const m of mids) {
        const o = document.createElement("option");
        o.value = m;
        dl.appendChild(o);
      }
      if (mids.length && !modelIn.value) modelIn.value = mids[0];
    };
    provSel.onchange = () => { modelIn.value = ""; refreshModelList(); };
    refreshModelList();

    const addCandBtn = document.createElement("button");
    addCandBtn.className = "sm primary";
    addCandBtn.textContent = "+ 添加到该档位";
    addCandBtn.onclick = () => {
      const pid = provSel.value;
      const mid = modelIn.value.trim();
      if (!pid || !mid) { showToast("请选择提供商并填写模型 ID", "err"); return; }
      if (tval.candidates.some((c) => c.provider === pid && c.model === mid)) {
        showToast(`该档位已包含 ${pid}::${mid}`, "err");
        return;
      }
      tval.candidates.push({ provider: pid, model: mid, enabled: true });
      modelIn.value = "";
      setDirty(true);
      renderRoutingView();
    };

    addBar.appendChild(provSel);
    addBar.appendChild(modelIn);
    addBar.appendChild(dl);
    addBar.appendChild(addCandBtn);
    card.appendChild(addBar);
    wrap.appendChild(card);
  }
}

function renderProviderList() {
  const box = $("providerList");
  box.innerHTML = "";
  const provs = state.doc.providers || {};
  for (const [pid, p] of Object.entries(provs)) {
    const div = document.createElement("div");
    div.className = "prov-item" + (pid === state.selectedPid ? " selected" : "");
    const mCount = Object.keys(p.models || {}).length;
    const isActive = state.doc.active_provider === pid;
    div.innerHTML = `
      <div class="prov-row">
        <span class="prov-name"></span>
        ${isActive ? '<span class="badge active">激活</span>' : `<span class="badge">${mCount} 模型</span>`}
      </div>
      <div class="prov-meta"></div>
    `;
    div.querySelector(".prov-name").textContent = p.name || pid;
    div.querySelector(".prov-meta").textContent = p.base_url || "(未填 base_url)";
    div.onclick = () => {
      state.selectedPid = pid;
      state.probed = [];
      switchView("providers");
      renderAll();
    };
    box.appendChild(div);
  }
}

function renderProviderForm() {
  const p = curProvider();
  if (!p) return;
  const isActive = state.doc.active_provider === state.selectedPid;
  $("activeBadge").textContent = isActive ? "当前激活提供商" : "未激活";
  $("activeBadge").className = "badge " + (isActive ? "active" : "");
  $("pName").value = p.name || "";
  $("pId").value = state.selectedPid;
  $("pBaseUrl").value = p.base_url || "";
  $("pKeyFile").value = p.api_key_file || "";
  $("pKeyEnv").value = p.api_key_env || "LLM_WORKER_API_KEY";
  $("pApiKey").value = p.api_key_action === "set" ? (p.api_key || "") : "";
  if (p.api_key_action === "clear") {
    $("keyStatusHint").textContent = "保存时将清除明文 Key";
  } else if (p.api_key_action === "set" && p.api_key) {
    $("keyStatusHint").textContent = "已输入新 Key（未保存）";
  } else if (p.has_api_key) {
    $("keyStatusHint").textContent = "已保存明文 Key: " + (p.api_key_masked || "••••");
  } else {
    $("keyStatusHint").textContent = "未保存明文 Key（推荐用密钥文件或环境变量）";
  }
  $("pDefaultModel").value = p.default_model || "";
  $("pTimeout").value = p.timeout_sec || 120;
  $("pConcurrency").value = p.max_concurrency || 3;
  $("pMaxBytes").value = p.max_file_bytes || 160000;
  $("pMaxMcpChars").value = p.max_mcp_response_chars || 4500;
  $("pExtraHeaders").value = JSON.stringify(p.extra_headers || {});
  $("pAllowedModels").value = (p.allowed_models || []).join("\n");

  const dl = $("knownModelsDatalist");
  dl.innerHTML = "";
  const ids = new Set([...Object.keys(p.models || {}), ...state.probed.map((x) => x.id)]);
  for (const id of Array.from(ids).sort()) {
    const o = document.createElement("option");
    o.value = id;
    dl.appendChild(o);
  }
}

function renderProbeTable() {
  const tbody = $("probeTbody");
  const filter = ($("probeFilter").value || "").trim().toLowerCase();
  const rows = state.probed.filter((x) => !filter || x.id.toLowerCase().includes(filter));
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty">${state.probed.length ? "无匹配过滤条件的模型" : "尚未探测。填好网关地址与 Key 后点击「探测可用模型」。"}</td></tr>`;
    return;
  }
  tbody.innerHTML = "";
  const p = curProvider();
  const configured = new Set(Object.keys((p && p.models) || {}));
  for (const item of rows) {
    const tr = document.createElement("tr");
    const pr = item.params || {};
    let statusHtml = '<span class="badge info">已发现</span>';
    if (item.deepOk === true) {
      statusHtml = `<span class="badge ok">可用 · ${item.latency_ms}ms</span>`;
    } else if (item.deepOk === false) {
      statusHtml = `<span class="badge err" title="${(item.error || "").replace(/"/g, '&quot;')}">失败</span>`;
    }
    const caps = [];
    caps.push(pr.supports_temperature === false ? '<span class="badge warn">禁温度</span>' : '<span class="badge">温度</span>');
    if (pr.supports_json_mode === true) caps.push('<span class="badge ok">JSON</span>');
    else if (pr.supports_json_mode === false) caps.push('<span class="badge">无JSON</span>');
    if (pr.supports_tool_calling === true) caps.push('<span class="badge ok">Tools</span>');
    else if (pr.supports_tool_calling === false) caps.push('<span class="badge">无Tools</span>');
    if (pr.supports_reasoning) caps.push('<span class="badge info">推理</span>');

    const srcMap = { live_probe: "实测探测", api_metadata: "API元数据", default: "默认" };
    const srcLabel = srcMap[pr.probe_source] || pr.probe_source || "默认";
    const existTag = configured.has(item.id) ? ' <span class="badge">已配</span>' : "";

    tr.innerHTML = `
      <td><input type="checkbox" class="probe-chk" ${item.selected ? "checked" : ""} /></td>
      <td class="mono"></td>
      <td>${statusHtml}</td>
      <td class="mono">${pr.context_window ?? "-"}</td>
      <td class="mono">${pr.max_tokens ?? "-"}</td>
      <td class="mono">${pr.max_tokens_field || "max_tokens"}</td>
      <td>${caps.join(" ")}</td>
      <td><span class="badge">${srcLabel}</span></td>
    `;
    const tdId = tr.children[1];
    tdId.textContent = item.id;
    if (existTag) tdId.insertAdjacentHTML("beforeend", existTag);
    tr.querySelector(".probe-chk").onchange = (e) => { item.selected = e.target.checked; };
    tbody.appendChild(tr);
  }
}

function renderModelsTable() {
  const tbody = $("modelsTbody");
  const p = curProvider();
  const models = (p && p.models) || {};
  const ids = Object.keys(models);
  if (!ids.length) {
    tbody.innerHTML = '<tr><td colspan="9" class="empty">暂无模型参数配置，可使用上方「自动填入」或手动添加。</td></tr>';
    return;
  }
  tbody.innerHTML = "";
  for (const mid of ids) {
    const mp = models[mid];
    const tr = document.createElement("tr");
    const isDef = p.default_model === mid;
    const tier = getTierOfModel(p, mid);

    const tierOptsHtml = TIER_OPTIONS.map(
      (o) => `<option value="${o.key}" ${o.key === tier ? "selected" : ""}>${o.label}</option>`
    ).join("");

    tr.innerHTML = `
      <td class="mono" style="min-width:170px"></td>
      <td><input type="number" class="inline-input m-ctx" min="256" placeholder="-" value="${mp.context_window ?? ""}" /></td>
      <td><input type="number" class="inline-input m-max" min="16" placeholder="4096" value="${mp.max_tokens ?? ""}" /></td>
      <td>
        <select class="inline-select m-field">
          <option value="max_tokens" ${mp.max_tokens_field !== "max_completion_tokens" ? "selected" : ""}>max_tokens</option>
          <option value="max_completion_tokens" ${mp.max_tokens_field === "max_completion_tokens" ? "selected" : ""}>max_completion_tokens</option>
        </select>
      </td>
      <td><input type="number" class="inline-input m-temp" step="0.05" min="0" max="2" placeholder="0.2" value="${mp.temperature ?? ""}" ${mp.supports_temperature === false ? "disabled" : ""} /></td>
      <td><input type="number" class="inline-input m-topp" step="0.05" min="0" max="1" placeholder="-" value="${mp.top_p ?? ""}" /></td>
      <td style="white-space:nowrap">
        <label class="chk-label"><input type="checkbox" class="m-stemp" ${mp.supports_temperature !== false ? "checked" : ""} />温度</label>
        <label class="chk-label"><input type="checkbox" class="m-sjson" ${mp.supports_json_mode === true ? "checked" : ""} />JSON</label>
        <label class="chk-label"><input type="checkbox" class="m-stool" ${mp.supports_tool_calling === true ? "checked" : ""} />Tools</label>
        <label class="chk-label"><input type="checkbox" class="m-sreas" ${mp.supports_reasoning ? "checked" : ""} />推理</label>
      </td>
      <td><select class="inline-select m-tier">${tierOptsHtml}</select></td>
      <td style="white-space:nowrap">
        <button class="sm m-test">测试</button>
        <button class="sm m-def" ${isDef ? "disabled" : ""}>${isDef ? "默认" : "设默认"}</button>
        <button class="sm danger m-del">删</button>
      </td>
    `;
    const tdId = tr.children[0];
    tdId.textContent = mid;
    if (isDef) tdId.insertAdjacentHTML("beforeend", ' <span class="badge active">默认</span>');

    tr.querySelector(".m-ctx").onchange = (e) => { mp.context_window = e.target.value ? Number(e.target.value) : null; setDirty(true); };
    tr.querySelector(".m-max").onchange = (e) => { mp.max_tokens = e.target.value ? Number(e.target.value) : null; setDirty(true); };
    tr.querySelector(".m-field").onchange = (e) => { mp.max_tokens_field = e.target.value; setDirty(true); };
    tr.querySelector(".m-temp").onchange = (e) => { mp.temperature = e.target.value === "" ? null : Number(e.target.value); setDirty(true); };
    tr.querySelector(".m-topp").onchange = (e) => { mp.top_p = e.target.value === "" ? null : Number(e.target.value); setDirty(true); };
    tr.querySelector(".m-stemp").onchange = (e) => {
      mp.supports_temperature = e.target.checked;
      tr.querySelector(".m-temp").disabled = !e.target.checked;
      if (!e.target.checked) mp.temperature = null;
      setDirty(true);
    };
    tr.querySelector(".m-sjson").onchange = (e) => { mp.supports_json_mode = e.target.checked; setDirty(true); };
    tr.querySelector(".m-stool").onchange = (e) => { mp.supports_tool_calling = e.target.checked; setDirty(true); };
    tr.querySelector(".m-sreas").onchange = (e) => { mp.supports_reasoning = e.target.checked; setDirty(true); };
    tr.querySelector(".m-tier").onchange = (e) => { setTierOfModel(p, mid, e.target.value); setDirty(true); };
    tr.querySelector(".m-def").onclick = () => { p.default_model = mid; setDirty(true); renderAll(); };
    tr.querySelector(".m-del").onclick = () => {
      delete p.models[mid];
      setTierOfModel(p, mid, "");
      setDirty(true);
      renderAll();
    };
    tr.querySelector(".m-test").onclick = async (e) => {
      const btn = e.target;
      btn.disabled = true; btn.textContent = "测中...";
      try {
        const res = await api("/api/test", {
          method: "POST",
          body: { target: state.target, provider_id: state.selectedPid, provider: p, model_id: mid, params: mp },
        });
        showToast(`测试成功 (${mid})\n实际模型: ${res.served_model} | 延迟: ${res.latency_ms}ms\n回复: ${res.content.slice(0, 120)}`, "ok", 5000);
      } catch (err) {
        showToast(`测试失败 (${mid}): ${err.message}`, "err", 6000);
      } finally {
        btn.disabled = false; btn.textContent = "测试";
      }
    };
    tbody.appendChild(tr);
  }
}

function renderAll() {
  renderTargets();
  renderProviderList();
  renderRoutingView();
  renderProviderForm();
  renderProbeTable();
  renderModelsTable();
  switchView(state.activeView);
}

async function loadConfig(target) {
  const res = await api("/api/config?target=" + encodeURIComponent(target || ""));
  state.target = res.target;
  state.targets = res.targets || [];
  state.filePath = res.path;
  state.doc = res.config;
  state.selectedPid = state.doc.active_provider || Object.keys(state.doc.providers)[0];
  state.probed = [];
  setDirty(false);
  renderAll();
}

async function saveConfig() {
  const btn = $("saveBtn");
  btn.disabled = true;
  try {
    const res = await api("/api/config", {
      method: "POST",
      body: { target: state.target, config: state.doc },
    });
    state.doc = res.config;
    state.targets = res.targets || state.targets;
    setDirty(false);
    renderAll();
    showToast("配置已原子保存至:\n" + res.path, "ok");
  } catch (err) {
    showToast("保存失败: " + err.message, "err", 6000);
  } finally {
    btn.disabled = false;
  }
}

function bindFormInputs() {
  const bind = (id, fn) => {
    $(id).addEventListener("input", () => {
      const p = curProvider();
      if (!p) return;
      fn(p, $(id).value);
      setDirty(true);
    });
  };
  bind("pName", (p, v) => { p.name = v; renderProviderList(); });
  bind("pBaseUrl", (p, v) => { p.base_url = v.trim(); renderProviderList(); });
  bind("pKeyFile", (p, v) => { p.api_key_file = v.trim(); });
  bind("pKeyEnv", (p, v) => { p.api_key_env = v.trim(); });
  bind("pApiKey", (p, v) => {
    p.api_key = v.trim();
    p.api_key_action = v.trim() ? "set" : "keep";
    $("keyStatusHint").textContent = v.trim() ? "已输入新 Key（未保存）" : (p.has_api_key ? "保持已保存的明文 Key" : "未保存明文 Key");
  });
  bind("pDefaultModel", (p, v) => { p.default_model = v.trim(); renderModelsTable(); });
  bind("pTimeout", (p, v) => { p.timeout_sec = Math.max(1, Number(v) || 120); });
  bind("pConcurrency", (p, v) => { p.max_concurrency = Math.max(1, Math.min(8, Number(v) || 3)); });
  bind("pMaxBytes", (p, v) => { p.max_file_bytes = Math.max(4096, Number(v) || 160000); });
  bind("pMaxMcpChars", (p, v) => { p.max_mcp_response_chars = Math.max(1000, Math.min(32000, Number(v) || 4500)); });
  $("pExtraHeaders").addEventListener("change", () => {
    const p = curProvider();
    if (!p) return;
    const raw = $("pExtraHeaders").value.trim() || "{}";
    try {
      const obj = JSON.parse(raw);
      if (typeof obj !== "object" || Array.isArray(obj) || !obj) throw new Error("必须是 JSON 对象");
      p.extra_headers = obj;
      setDirty(true);
    } catch (err) {
      showToast("extra_headers JSON 格式错误: " + err.message, "err");
    }
  });
  bind("pAllowedModels", (p, v) => {
    p.allowed_models = v.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  });
  $("clearKeyBtn").onclick = () => {
    const p = curProvider(); if (!p) return;
    p.api_key = "";
    p.api_key_action = "clear";
    $("pApiKey").value = "";
    $("keyStatusHint").textContent = "保存时将清除明文 Key";
    setDirty(true);
  };
}

$("targetSelect").onchange = async (e) => {
  if (state.dirty && !confirm("当前有未保存修改，切换配置文件将丢弃这些修改，是否继续？")) {
    e.target.value = state.target;
    return;
  }
  await loadConfig(e.target.value);
};

$("saveBtn").onclick = saveConfig;
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
    e.preventDefault();
    saveConfig();
  }
});

$("shutdownBtn").onclick = async () => {
  if (!confirm("确认关闭本地 LLM Worker Web UI 服务？")) return;
  try { await api("/api/shutdown", { method: "POST" }); } catch (_) {}
  document.body.innerHTML = '<div style="padding:48px;text-align:center;color:#94a3b8"><h2>服务已关闭</h2><p>可以安全关闭此浏览器标签页。</p></div>';
};

$("addProvBtn").onclick = () => {
  const rawId = prompt("输入新提供商 ID（仅字母/数字/短横线/下划线，如 primary、backup）：", "provider_" + (Object.keys(state.doc.providers).length + 1));
  if (!rawId) return;
  const pid = rawId.trim().replace(/[^a-zA-Z0-9_-]/g, "_");
  if (!pid || state.doc.providers[pid]) {
    showToast("提供商 ID 无效或已存在", "err");
    return;
  }
  state.doc.providers[pid] = {
    name: pid, api_type: "openai_compat", base_url: "", api_key: "", has_api_key: false,
    api_key_masked: "", api_key_action: "keep", api_key_file: "", api_key_env: "LLM_WORKER_API_KEY",
    default_model: "", allowed_models: [],
    model_tiers: {
      low_cost_medium_capability: { label: "低价 · 中等能力", models: [] },
      mid_cost_medium_capability: { label: "中价 · 中等能力", models: [] },
      high_cost_strong_capability: { label: "高价 · 强能力（默认不下放）", models: [] },
    },
    timeout_sec: 120, max_concurrency: 3, max_file_bytes: 160000, max_mcp_response_chars: 4500, extra_headers: {}, models: {},
  };
  state.selectedPid = pid;
  state.probed = [];
  setDirty(true);
  renderAll();
};

$("dupProvBtn").onclick = () => {
  const p = curProvider(); if (!p) return;
  const pid = state.selectedPid + "_copy";
  if (state.doc.providers[pid]) { showToast("目标 ID 已存在: " + pid, "err"); return; }
  const copy = JSON.parse(JSON.stringify(p));
  copy.name = (p.name || state.selectedPid) + " (副本)";
  copy.api_key = ""; copy.has_api_key = false; copy.api_key_masked = ""; copy.api_key_action = "keep";
  state.doc.providers[pid] = copy;
  state.selectedPid = pid;
  setDirty(true);
  renderAll();
};

$("delProvBtn").onclick = () => {
  const keys = Object.keys(state.doc.providers);
  if (keys.length <= 1) { showToast("至少需要保留一个提供商配置", "err"); return; }
  if (!confirm(`确定删除提供商「${state.selectedPid}」？`)) return;
  delete state.doc.providers[state.selectedPid];
  const nextId = Object.keys(state.doc.providers)[0];
  if (state.doc.active_provider === state.selectedPid) state.doc.active_provider = nextId;
  state.selectedPid = nextId;
  state.probed = [];
  setDirty(true);
  renderAll();
};

$("setActiveBtn").onclick = () => {
  state.doc.active_provider = state.selectedPid;
  setDirty(true);
  renderAll();
  showToast("已设为激活提供商（别忘了保存）", "ok");
};

$("probeModelsBtn").onclick = async () => {
  const p = curProvider(); if (!p) return;
  const btn = $("probeModelsBtn");
  btn.disabled = true; btn.textContent = "探测中...";
  try {
    const res = await api("/api/probe/models", {
      method: "POST",
      body: { target: state.target, provider_id: state.selectedPid, provider: p },
    });
    const prevMap = new Map(state.probed.map((x) => [x.id, x]));
    state.probed = (res.models || []).map((m) => {
      const old = prevMap.get(m.id);
      return {
        id: m.id,
        owned_by: m.owned_by || "",
        has_metadata: !!m.has_metadata,
        params: m.params || {},
        deepOk: old ? old.deepOk : null,
        latency_ms: old ? old.latency_ms : null,
        error: old ? old.error : "",
        selected: old ? old.selected : (res.models.length <= 10),
      };
    });
    $("probeSummary").textContent = `发现 ${res.count} 个模型（耗时 ${res.latency_ms}ms）`;
    renderAll();
    showToast(`探测成功：发现 ${res.count} 个可用模型（${res.latency_ms}ms）`, "ok");
  } catch (err) {
    showToast("探测可用模型失败:\n" + err.message, "err", 6500);
  } finally {
    btn.disabled = false; btn.textContent = "探测可用模型（零 Token）";
  }
};

$("probeParamsBtn").onclick = async () => {
  const p = curProvider(); if (!p) return;
  const chosen = state.probed.filter((x) => x.selected);
  if (!chosen.length) { showToast("请先勾选要深度探测参数的模型", "err"); return; }
  const btn = $("probeParamsBtn");
  btn.disabled = true; btn.textContent = `探测中 (${chosen.length})...`;
  try {
    const seed_map = {};
    for (const c of chosen) seed_map[c.id] = c.params || {};
    const res = await api("/api/probe/params", {
      method: "POST",
      body: {
        target: state.target,
        provider_id: state.selectedPid,
        provider: p,
        model_ids: chosen.map((c) => c.id),
        test_json_mode: $("chkJsonTest").checked,
        test_tool_calling: $("chkToolTest").checked,
        seed_map,
      },
    });
    const byId = new Map((res.results || []).map((r) => [r.id, r]));
    let okCnt = 0;
    for (const item of state.probed) {
      const r = byId.get(item.id);
      if (!r) continue;
      item.deepOk = !!r.ok;
      item.latency_ms = r.latency_ms || 0;
      item.error = r.error || "";
      if (r.ok && r.params) {
        item.params = Object.assign({}, item.params, r.params);
        okCnt++;
      }
    }
    renderProbeTable();
    showToast(`深度探测完成：${okCnt}/${chosen.length} 个模型可用并已获取实测参数`, okCnt ? "ok" : "err", 5000);
  } catch (err) {
    showToast("深度探测失败:\n" + err.message, "err", 6500);
  } finally {
    btn.disabled = false; btn.textContent = "深度探测选中模型参数";
  }
};

$("autoFillBtn").onclick = () => {
  const p = curProvider(); if (!p) return;
  const chosen = state.probed.filter((x) => x.selected);
  if (!chosen.length) { showToast("请先在探测列表中勾选至少一个模型", "err"); return; }
  if (!p.models) p.models = {};
  const added = [];
  for (const item of chosen) {
    if (item.deepOk === false) continue;
    const prev = p.models[item.id] || {};
    p.models[item.id] = Object.assign({}, prev, item.params || {});
    added.push(item.id);
  }
  if (!added.length) {
    showToast("选中的模型均探测失败，未填入。请检查 Key 或取消失败项。", "err");
    return;
  }
  if ($("chkSyncAllowed").checked) {
    const merged = new Set([...(p.allowed_models || []), ...added]);
    p.allowed_models = Array.from(merged);
  }
  if ($("chkSetDefault").checked && !p.default_model) {
    p.default_model = added[0];
  }
  setDirty(true);
  renderAll();
  showToast(`已自动填入 ${added.length} 个模型及其对应参数（记得点击右上角「保存配置」）`, "ok", 4500);
};

$("probeFilter").oninput = renderProbeTable;
$("selAllBtn").onclick = () => {
  const f = ($("probeFilter").value || "").trim().toLowerCase();
  for (const x of state.probed) if (!f || x.id.toLowerCase().includes(f)) x.selected = true;
  renderProbeTable();
};
$("selNoneBtn").onclick = () => {
  for (const x of state.probed) x.selected = false;
  renderProbeTable();
};
$("selNewBtn").onclick = () => {
  const p = curProvider();
  const configured = new Set(Object.keys((p && p.models) || {}));
  for (const x of state.probed) x.selected = !configured.has(x.id);
  renderProbeTable();
};
$("probeCheckAll").onchange = (e) => {
  const f = ($("probeFilter").value || "").trim().toLowerCase();
  for (const x of state.probed) if (!f || x.id.toLowerCase().includes(f)) x.selected = e.target.checked;
  renderProbeTable();
};

$("addModelBtn").onclick = () => {
  const p = curProvider(); if (!p) return;
  const mid = $("manualModelInput").value.trim();
  if (!mid) return;
  if (!p.models) p.models = {};
  if (!p.models[mid]) {
    p.models[mid] = {
      context_window: null, max_tokens: 4096, max_tokens_field: "max_tokens",
      temperature: 0.2, top_p: null, supports_temperature: true,
      supports_json_mode: null, supports_tool_calling: null, supports_reasoning: false, reasoning_effort: "",
      owned_by: "", probe_source: "manual", probed_at: "",
    };
  }
  $("manualModelInput").value = "";
  setDirty(true);
  renderAll();
};

$("syncAllowedFromModelsBtn").onclick = () => {
  const p = curProvider(); if (!p) return;
  p.allowed_models = Object.keys(p.models || {});
  setDirty(true);
  renderProviderForm();
};

$("clearAllowedBtn").onclick = () => {
  const p = curProvider(); if (!p) return;
  p.allowed_models = [];
  setDirty(true);
  renderProviderForm();
};

$("tabRoutingBtn").onclick = () => switchView("routing");
$("tabProvidersBtn").onclick = () => switchView("providers");
$("openRoutingAsideBtn").onclick = () => switchView("routing");

$("rEnabled").onchange = () => { ensureRoutingDoc().enabled = $("rEnabled").checked; setDirty(true); renderRoutingView(); };
$("rExplicitFailover").onchange = () => { ensureRoutingDoc().failover.explicit_model_failover = $("rExplicitFailover").checked; setDirty(true); };
$("rRetryNet").onchange = () => { ensureRoutingDoc().failover.retry_on_network_error = $("rRetryNet").checked; setDirty(true); };
$("rDefaultTier").onchange = () => { ensureRoutingDoc().default_tier = $("rDefaultTier").value; setDirty(true); renderRoutingView(); };
$("rStrategy").onchange = () => { ensureRoutingDoc().strategy = $("rStrategy").value; setDirty(true); };
$("rMaxAttempts").oninput = () => { ensureRoutingDoc().failover.max_attempts = Math.max(1, Math.min(16, Number($("rMaxAttempts").value) || 4)); setDirty(true); };
$("rCooldownSec").oninput = () => { ensureRoutingDoc().failover.cooldown_sec = Math.max(0, Math.min(3600, Number($("rCooldownSec").value) || 0)); setDirty(true); };
$("rRetryStatus").onchange = () => { ensureRoutingDoc().failover.retry_on_status = parseStatusCodes($("rRetryStatus").value); setDirty(true); };
$("rRetryChannel").onchange = () => { ensureRoutingDoc().failover.retry_on_channel_error = parseStatusCodes($("rRetryChannel").value); setDirty(true); };
$("addTierBtn").onclick = () => {
  const key = ($("newTierKeyInput").value || "").trim().toLowerCase().replace(/[^a-z0-9_-]/g, "_");
  if (!key) { showToast("请输入合法档位 ID（字母/数字/_/-）", "err"); return; }
  const r = ensureRoutingDoc();
  if (r.tiers[key]) { showToast("档位已存在: " + key, "err"); return; }
  r.tiers[key] = { label: key, aliases: [], allow_auto_delegate: true, strategy: "", candidates: [] };
  $("newTierKeyInput").value = "";
  setDirty(true);
  renderRoutingView();
};

bindFormInputs();
loadConfig("").catch((err) => showToast("加载配置失败: " + err.message, "err", 6000));
</script>
</body>
</html>
"""


def create_ui_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    config_path: str | None = None,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create the local UI HTTP server and return (server, url, session_token)."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"安全限制：Web UI 仅允许绑定回环地址（127.0.0.1 / localhost），当前为 {host!r}")

    resolver = ConfigTargetResolver(config_path)
    token = secrets.token_hex(24)
    html_bytes = HTML_TEMPLATE.replace("__SESSION_TOKEN__", json.dumps(token)).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if self.headers.get("X-LLM-Worker-Token") != token:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "无效的会话令牌"})
                return False
            origin = self.headers.get("Origin")
            if origin:
                parsed = urllib.parse.urlparse(origin)
                if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站请求"})
                    return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2 * 1024 * 1024:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if parsed.path == "/api/config":
                if not self._check_auth():
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                target_arg = (qs.get("target") or [""])[0]
                target_id, cfg_path = resolver.resolve(target_arg)
                try:
                    raw_doc = llm_worker._load_json_file(cfg_path, required=False)
                    self._send_json(HTTPStatus.OK, {
                        "target": target_id,
                        "path": str(cfg_path),
                        "exists": cfg_path.exists(),
                        "targets": resolver.available_targets(),
                        "config": _sanitize_doc_for_ui(raw_doc),
                    })
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"无效请求体: {exc}"})
                return

            try:
                if parsed.path == "/api/config":
                    target_id, cfg_path = resolver.resolve(body.get("target"))
                    existing = llm_worker._load_json_file(cfg_path, required=False)
                    incoming = body.get("config")
                    if not isinstance(incoming, dict):
                        raise ValueError("缺少 config 对象")
                    clean_doc = _merge_saved_secrets(incoming, existing)
                    llm_worker.atomic_write_text(
                        cfg_path,
                        json.dumps(clean_doc, ensure_ascii=False, indent=2) + "\n",
                    )
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "target": target_id,
                        "path": str(cfg_path),
                        "targets": resolver.available_targets(),
                        "config": _sanitize_doc_for_ui(clean_doc),
                    })
                    return

                if parsed.path == "/api/probe/models":
                    _tid, cfg_path = resolver.resolve(body.get("target"))
                    existing = llm_worker._load_json_file(cfg_path, required=False)
                    pid = str(body.get("provider_id") or "default")
                    draft = body.get("provider") or {}
                    base_url = str(draft.get("base_url") or "").strip()
                    if not base_url:
                        raise ValueError("请先填写 base_url")
                    key = _resolve_draft_key(draft, existing, pid)
                    res = llm_worker.probe_provider_models(
                        base_url,
                        key,
                        timeout_sec=min(int(draft.get("timeout_sec") or 20), 30),
                        extra_headers=draft.get("extra_headers") or {},
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if parsed.path == "/api/probe/params":
                    _tid, cfg_path = resolver.resolve(body.get("target"))
                    existing = llm_worker._load_json_file(cfg_path, required=False)
                    pid = str(body.get("provider_id") or "default")
                    draft = body.get("provider") or {}
                    base_url = str(draft.get("base_url") or "").strip()
                    if not base_url:
                        raise ValueError("请先填写 base_url")
                    model_ids = body.get("model_ids") or []
                    if not isinstance(model_ids, list) or not model_ids:
                        raise ValueError("请至少选择一个模型")
                    key = _resolve_draft_key(draft, existing, pid)
                    results = llm_worker.probe_models_batch(
                        base_url,
                        key,
                        [str(m) for m in model_ids],
                        timeout_sec=min(int(draft.get("timeout_sec") or 25), 35),
                        extra_headers=draft.get("extra_headers") or {},
                        test_json_mode=bool(body.get("test_json_mode", True)),
                        test_tool_calling=bool(body.get("test_tool_calling", True)),
                        seed_map=body.get("seed_map") if isinstance(body.get("seed_map"), dict) else None,
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "results": results})
                    return

                if parsed.path == "/api/test":
                    _tid, cfg_path = resolver.resolve(body.get("target"))
                    existing = llm_worker._load_json_file(cfg_path, required=False)
                    pid = str(body.get("provider_id") or "default")
                    draft = body.get("provider") or {}
                    model_id = str(body.get("model_id") or "").strip()
                    if not model_id:
                        raise ValueError("缺少 model_id")
                    base_url = str(draft.get("base_url") or "").strip()
                    if not base_url:
                        raise ValueError("请先填写 base_url")
                    key = _resolve_draft_key(draft, existing, pid)
                    res = llm_worker.test_model_connection(
                        base_url,
                        key,
                        model_id,
                        params=body.get("params") if isinstance(body.get("params"), dict) else None,
                        timeout_sec=min(int(draft.get("timeout_sec") or 30), 45),
                        extra_headers=draft.get("extra_headers") or {},
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if parsed.path == "/api/test/tier":
                    _tid, cfg_path = resolver.resolve(body.get("target"))
                    existing = llm_worker._load_json_file(cfg_path, required=False)
                    tier_key = str(body.get("tier") or "").strip()
                    if not tier_key:
                        raise ValueError("缺少 tier 参数")
                    norm_existing = llm_worker.normalize_config_doc(existing)
                    draft_routing = llm_worker.normalize_routing_config(
                        body.get("routing") if isinstance(body.get("routing"), dict) else norm_existing.get("routing")
                    )
                    draft_providers = (
                        body.get("providers")
                        if isinstance(body.get("providers"), dict)
                        else norm_existing.get("providers", {})
                    )
                    tier_data = draft_routing.get("tiers", {}).get(tier_key)
                    if not isinstance(tier_data, dict):
                        raise ValueError(f"未找到档位: {tier_key}")
                    results: list[dict[str, Any]] = []
                    for idx, cand in enumerate(tier_data.get("candidates") or []):
                        c_pid = str(cand.get("provider") or "").strip()
                        c_mid = str(cand.get("model") or "").strip()
                        c_enabled = bool(cand.get("enabled", True))
                        if not c_enabled:
                            results.append({
                                "index": idx,
                                "provider": c_pid,
                                "model": c_mid,
                                "enabled": False,
                                "skipped": True,
                                "ok": False,
                            })
                            continue
                        p_draft = draft_providers.get(c_pid)
                        if not isinstance(p_draft, dict):
                            results.append({
                                "index": idx,
                                "provider": c_pid,
                                "model": c_mid,
                                "enabled": True,
                                "ok": False,
                                "error": f"未找到提供商 `{c_pid}`",
                            })
                            continue
                        base_url = str(p_draft.get("base_url") or "").strip()
                        if not base_url:
                            results.append({
                                "index": idx,
                                "provider": c_pid,
                                "model": c_mid,
                                "enabled": True,
                                "ok": False,
                                "error": f"提供商 `{c_pid}` 未配置 base_url",
                            })
                            continue
                        try:
                            key = _resolve_draft_key(p_draft, existing, c_pid)
                            m_params = (p_draft.get("models") or {}).get(c_mid)
                            t_sec = cand.get("timeout_sec") or p_draft.get("timeout_sec") or 25
                            tres = llm_worker.test_model_connection(
                                base_url,
                                key,
                                c_mid,
                                params=m_params if isinstance(m_params, dict) else None,
                                timeout_sec=min(int(t_sec), 45),
                                extra_headers=p_draft.get("extra_headers") or {},
                            )
                            results.append({
                                "index": idx,
                                "provider": c_pid,
                                "model": c_mid,
                                "enabled": True,
                                "ok": bool(tres.get("ok")),
                                "latency_ms": tres.get("latency_ms"),
                                "served_model": tres.get("served_model"),
                                "error": tres.get("error") or "",
                            })
                        except Exception as exc:
                            results.append({
                                "index": idx,
                                "provider": c_pid,
                                "model": c_mid,
                                "enabled": True,
                                "ok": False,
                                "error": str(exc),
                            })
                    self._send_json(HTTPStatus.OK, {"ok": True, "tier": tier_key, "results": results})
                    return

                if parsed.path == "/api/shutdown":
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    server = ThreadingHTTPServer((host, port), Handler)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    return server, url, token


def run_ui_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
    config_path: str | None = None,
) -> int:
    server, url, _token = create_ui_server(host=host, port=port, config_path=config_path)
    print(f"[llm-worker] Web UI 已启动: {url}", flush=True)
    print("[llm-worker] 按 Ctrl+C 或在页面右上角点击「关闭服务」退出。", flush=True)
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="llm_worker_ui", description="LLM Worker 本地可视化配置界面")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（仅允许回环地址，默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=0, help="监听端口（默认 0 自动分配）")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--config", dest="config_path", help="指定要编辑的配置文件路径")
    args = ap.parse_args(argv)
    return run_ui_server(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        config_path=args.config_path,
    )


if __name__ == "__main__":
    sys.exit(main())
