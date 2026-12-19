import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[1]
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import llm_worker
import llm_worker_agent

LOOPBACK = "127.0.0.1"


def _init_temp_git_repo(repo_dir: Path) -> None:
    def _git(*args: str) -> None:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if p.returncode != 0:
            raise RuntimeError(f"git {args} failed: {p.stdout} {p.stderr}")

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    (repo_dir / "math_mod.py").write_text(
        "def safe_div(a, b):\n    return a / b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "secret.txt").write_text("do-not-touch\n", encoding="utf-8", newline="\n")
    (repo_dir / "test_math_mod.py").write_text(
        "import unittest\n"
        "from math_mod import safe_div\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_zero(self):\n"
        "        self.assertEqual(safe_div(10, 0), 0.0)\n"
        "    def test_normal(self):\n"
        "        self.assertEqual(safe_div(10, 2), 5.0)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
        newline="\n",
    )
    _git("add", "-A")
    _git("commit", "-m", "init")


class SubAgentMockHandler(BaseHTTPRequestHandler):
    scenario: str = "native_tools"
    step_counter: int = 0
    calls: list[dict] = []

    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        cls = self.__class__
        cls.calls.append(body)
        model = body.get("model")

        # Handle tool-calling probe calls
        if body.get("tools") and len(body["tools"]) == 1 and body["tools"][0]["function"]["name"] == "ping":
            if model == "no-tools-model":
                self._send(400, {"error": "Unsupported parameter: 'tools' is not supported by this model"})
                return
            self._send(200, {
                "model": model,
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_ping",
                            "type": "function",
                            "function": {"name": "ping", "arguments": '{"msg": "ok"}'},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"total_tokens": 15},
            })
            return

        # Handle simple probe calls ("Reply with OK." / JSON mode)
        msgs = body.get("messages") or []
        if len(msgs) == 1 and msgs[0].get("role") == "user":
            txt = str(msgs[0].get("content") or "")
            if txt.startswith("Reply with OK") or txt.startswith("Return JSON"):
                self._send(200, {
                    "model": model,
                    "choices": [{
                        "message": {"content": '{"ok": true}' if body.get("response_format") else "OK"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"total_tokens": 10},
                })
                return

        cls.step_counter += 1
        st = cls.step_counter

        if cls.scenario == "ask_echo":
            self._send(200, {
                "model": model,
                "choices": [{
                    "message": {"content": "Analyzed attached header ranges."},
                    "finish_reason": "stop",
                }],
                "usage": {"total_tokens": 55},
            })
            return

        if cls.scenario == "native_tools":
            if st == 1:
                # Try reading + illegally writing secret.txt to verify whitelist gate
                self._send(200, {
                    "model": model,
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "math_mod.py"})}},
                                {"id": "c2", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "secret.txt", "content": "hacked"})}},
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"total_tokens": 120},
                })
                return
            if st == 2:
                # Apply valid patch to math_mod.py
                self._send(200, {
                    "model": model,
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "c3",
                                "type": "function",
                                "function": {
                                    "name": "apply_patch",
                                    "arguments": json.dumps({
                                        "path": "math_mod.py",
                                        "edits": [{
                                            "search": "def safe_div(a, b):\n    return a / b",
                                            "replace": "def safe_div(a, b):\n    return 0.0 if b == 0 else a / b",
                                        }],
                                    }),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"total_tokens": 140},
                })
                return
            # Step 3: call finish directly (finish gate must automatically execute run_check and pass!)
            self._send(200, {
                "model": model,
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "c4",
                            "type": "function",
                            "function": {
                                "name": "finish",
                                "arguments": json.dumps({
                                    "summary": "Fixed division by zero in safe_div.",
                                    "verification_note": "All unit tests pass.",
                                }),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"total_tokens": 80},
            })
            return

        if cls.scenario == "fallback_json":
            if body.get("tools"):
                self._send(400, {"error": "Unsupported parameter: tools not supported"})
                return
            if st == 2:
                action = {"thought": "read file", "action": "read_lines", "args": {"path": "math_mod.py"}}
            elif st == 3:
                action = {
                    "thought": "patch safe_div",
                    "action": "apply_patch",
                    "args": {
                        "path": "math_mod.py",
                        "edits": [{
                            "search": "return a / b",
                            "replace": "return 0.0 if b == 0 else a / b",
                        }],
                    },
                }
            elif st == 4:
                action = {"thought": "run tests", "action": "run_check", "args": {}}
            else:
                action = {"thought": "done", "action": "finish", "args": {"summary": "Fixed via JSON fallback mode."}}
            self._send(200, {
                "model": model,
                "choices": [{
                    "message": {"content": json.dumps(action)},
                    "finish_reason": "stop",
                }],
                "usage": {"total_tokens": 90},
            })
            return

        if cls.scenario == "escalate_on_stall":
            if model == "low-model":
                # Keep running check without fixing -> 2 identical check failures -> trigger escalation
                self._send(200, {
                    "model": model,
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{"id": f"c_{st}", "type": "function", "function": {"name": "run_check", "arguments": "{}"}}],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"total_tokens": 60},
                })
                return
            # Escalated to mid-model -> fix and finish
            if not any(m.get("role") == "tool" and "edits_applied" in str(m.get("content")) for m in msgs):
                self._send(200, {
                    "model": model,
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": f"cm_{st}",
                                "type": "function",
                                "function": {
                                    "name": "apply_patch",
                                    "arguments": json.dumps({
                                        "path": "math_mod.py",
                                        "edits": [{
                                            "search": "return a / b",
                                            "replace": "return 0.0 if b == 0 else a / b",
                                        }],
                                    }),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"total_tokens": 100},
                })
                return
            self._send(200, {
                "model": model,
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": f"cf_{st}",
                            "type": "function",
                            "function": {
                                "name": "finish",
                                "arguments": json.dumps({"summary": "Escalated mid-model fixed safe_div."}),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"total_tokens": 70},
            })
            return

        self._send(500, {"error": f"unknown scenario {cls.scenario}"})


class SubAgentAndBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gw = ThreadingHTTPServer((LOOPBACK, 0), SubAgentMockHandler)
        cls.gw_port = cls.gw.server_address[1]
        cls.gw_url = f"http://{LOOPBACK}:{cls.gw_port}/v1"
        cls.gw_thread = threading.Thread(target=cls.gw.serve_forever, daemon=True)
        cls.gw_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.gw.shutdown()
        cls.gw.server_close()

    def setUp(self):
        SubAgentMockHandler.step_counter = 0
        SubAgentMockHandler.calls.clear()

    def _make_cfg(self, default_model: str = "low-model") -> llm_worker.WorkerConfig:
        return llm_worker.WorkerConfig(
            base_url=self.gw_url,
            api_key="test-key",
            default_model=default_model,
            allowed_models=("low-model", "mid-model", "high-model", "no-tools-model"),
            timeout_sec=30,
            max_concurrency=2,
            max_file_bytes=160000,
            model_tiers=(
                ("low_cost_medium_capability", "低价 · 中等能力", ("low-model", "no-tools-model")),
                ("mid_cost_medium_capability", "中价 · 中等能力", ("mid-model",)),
                ("high_cost_strong_capability", "高价 · 强能力（默认不下放）", ("high-model",)),
            ),
            max_mcp_response_chars=2500,
        )

    def test_mcp_budget_and_artifact_offloading(self):
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td)
            _init_temp_git_repo(repo_dir)

            # Bulky audit output
            huge_findings = [
                {
                    "severity": "high" if i % 5 == 0 else "low",
                    "line": i + 1,
                    "category": "bug",
                    "issue": f"Detailed finding #{i}: " + ("x" * 120),
                    "evidence": "code_line()",
                    "suggestion": "fix it",
                }
                for i in range(40)
            ]
            audit_res = {
                "model": "low-model",
                "root": str(repo_dir),
                "total_files": 1,
                "counts": {"high": 8, "medium": 0, "low": 32, "files_ok": 1, "files_error": 0, "files_skipped": 0},
                "checklist": ["check1"],
                "results": [{"file": "math_mod.py", "status": "ok", "summary": "many issues", "findings": huge_findings}],
            }
            compacted_text = llm_worker_agent.compact_mcp_response(
                "worker_audit", audit_res, max_chars=2000, artifact_base_dir=repo_dir
            )
            self.assertLessEqual(len(compacted_text), 2000)
            parsed = json.loads(compacted_text)
            self.assertTrue(parsed["truncated_for_mcp"])
            self.assertTrue(Path(parsed["artifacts"]["result_json"]).is_file())
            self.assertTrue(Path(parsed["artifacts"]["summary_md"]).is_file())
            # Ensure .llm-worker/ was excluded from git status
            st = subprocess.run(["git", "-C", str(repo_dir), "status", "--short"], capture_output=True, text=True)
            self.assertEqual(st.stdout.strip(), "")

            # Bulky worktree diff output
            diff_res = {
                "action": "diff",
                "worktree": str(repo_dir),
                "status_short": " M math_mod.py",
                "untracked_files": [],
                "diff": "diff --git a/math_mod.py b/math_mod.py\n" + ("+line\n" * 1500),
            }
            diff_text = llm_worker_agent.compact_mcp_response(
                "worker_worktree", diff_res, max_chars=1800, artifact_base_dir=repo_dir
            )
            self.assertLessEqual(len(diff_text), 1800)
            diff_parsed = json.loads(diff_text)
            self.assertTrue(Path(diff_parsed["artifacts"]["diff_patch"]).is_file())
            self.assertEqual(diff_parsed["diff_stat"]["files_changed"], 1)

    def test_subagent_native_tools_auto_worktree_and_whitelist(self):
        SubAgentMockHandler.scenario = "native_tools"
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td)
            _init_temp_git_repo(repo_dir)
            cfg = self._make_cfg("low-model")
            res = llm_worker_agent.dispatch_subproject_task(
                cfg,
                task="Fix ZeroDivisionError in safe_div to return 0.0 when b == 0.",
                repo=str(repo_dir),
                allowed_globs=["math_*.py"],
                check_cmd=f'"{sys.executable}" -B -m unittest test_math_mod.py',
                max_steps=8,
            )
            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["protocol_used"], "tools")
            self.assertTrue(res["worktree_created"])
            self.assertEqual(res["changed_files"], ["math_mod.py"])
            self.assertEqual(res["last_check_returncode"], 0)
            # Main repo remained completely untouched!
            self.assertIn("return a / b", (repo_dir / "math_mod.py").read_text(encoding="utf-8"))
            # Worktree has the fix, and secret.txt was NOT modified
            wt_dir = Path(res["workdir"])
            self.assertIn("0.0 if b == 0", (wt_dir / "math_mod.py").read_text(encoding="utf-8"))
            self.assertEqual((wt_dir / "secret.txt").read_text(encoding="utf-8"), "do-not-touch\n")
            # Artifacts saved cleanly
            self.assertTrue(Path(res["artifacts"]["summary_md"]).is_file())
            self.assertTrue(Path(res["artifacts"]["diff_patch"]).is_file())
            self.assertTrue(Path(res["artifacts"]["trace_jsonl"]).is_file())
            # MCP return compact
            self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 4500)

    def test_subagent_auto_fallback_to_json_protocol(self):
        SubAgentMockHandler.scenario = "fallback_json"
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td)
            _init_temp_git_repo(repo_dir)
            cfg = self._make_cfg("no-tools-model")
            res = llm_worker_agent.dispatch_subproject_task(
                cfg,
                task="Fix ZeroDivisionError in safe_div.",
                repo=str(repo_dir),
                allowed_files=["math_mod.py"],
                check_cmd=f'"{sys.executable}" -B -m unittest test_math_mod.py',
                max_steps=8,
                protocol="auto",
            )
            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["protocol_used"], "json")
            self.assertEqual(res["last_check_returncode"], 0)

    def test_subagent_stalled_escalation_and_safety_redlines(self):
        cfg = self._make_cfg("low-model")
        # 1. High-cost tier fallback rejected
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td)
            _init_temp_git_repo(repo_dir)
            with self.assertRaises(ValueError):
                llm_worker_agent.dispatch_subproject_task(
                    cfg,
                    task="Fix bug",
                    workdir=str(repo_dir),
                    allowed_files=["math_mod.py"],
                    fallback_model="high-model",
                )
            # 2. Missing whitelist in non-read_only mode rejected
            with self.assertRaises(ValueError):
                llm_worker_agent.dispatch_subproject_task(
                    cfg,
                    task="Fix bug",
                    workdir=str(repo_dir),
                )
            # 3. Stalled check failure triggers single escalation to mid-model and passes
            SubAgentMockHandler.scenario = "escalate_on_stall"
            res = llm_worker_agent.dispatch_subproject_task(
                cfg,
                task="Fix ZeroDivisionError in safe_div.",
                repo=str(repo_dir),
                allowed_files=["math_mod.py"],
                check_cmd=f'"{sys.executable}" -B -m unittest test_math_mod.py',
                fallback_model="mid-model",
                max_steps=10,
            )
            self.assertEqual(res["status"], "passed")
            self.assertTrue(res["escalated"])
            self.assertEqual(res["model"], "mid-model")

    def test_probe_detects_tool_calling(self):
        ok_res = llm_worker.probe_model_capabilities(
            self.gw_url, "test-key", "low-model", test_json_mode=False, test_tool_calling=True
        )
        self.assertTrue(ok_res["ok"])
        self.assertTrue(ok_res["params"]["supports_tool_calling"])

        no_res = llm_worker.probe_model_capabilities(
            self.gw_url, "test-key", "no-tools-model", test_json_mode=False, test_tool_calling=True
        )
        self.assertTrue(no_res["ok"])
        self.assertFalse(no_res["params"]["supports_tool_calling"])



    def test_ask_with_local_files_and_line_ranges(self):
        SubAgentMockHandler.scenario = "ask_echo"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            header = root / "Actor.h"
            # 1200 lines header (> small byte budget if read whole, but slice should work cleanly)
            lines = [f"// line {i}: int field_{i} = {i};" for i in range(1, 1201)]
            header.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            bin_f = root / "mod.pdb"
            bin_f.write_bytes(b"\x00\x01\x02BINARY")

            cfg = self._make_cfg("low-model")
            res = llm_worker.run_ask(
                cfg,
                prompt="Summarize fields in the sliced range.",
                files=["Actor.h:500-510"],
                file_ranges=[{"path": "Actor.h", "start_line": 1000, "max_lines": 5}],
                root=str(root),
            )
            self.assertIn("attached_files", res)
            self.assertEqual(len(res["attached_files"]), 2)
            self.assertEqual(res["attached_files"][0]["start_line"], 500)
            self.assertEqual(res["attached_files"][0]["end_line"], 510)
            self.assertEqual(res["attached_files"][0]["total_lines"], 1200)
            self.assertFalse(res["attached_files"][0]["truncated"])
            self.assertEqual(res["attached_files"][1]["start_line"], 1000)
            self.assertEqual(res["attached_files"][1]["end_line"], 1004)

            # Verify numbered lines actually sent to worker LLM
            sent_user = SubAgentMockHandler.calls[-1]["messages"][-1]["content"]
            self.assertIn("500: // line 500: int field_500 = 500;", sent_user)
            self.assertIn("1004: // line 1004: int field_1004 = 1004;", sent_user)
            self.assertNotIn("511: // line 511", sent_user)

            # Binary file rejected
            with self.assertRaises(ValueError):
                llm_worker.run_ask(cfg, prompt="Read binary", files=["mod.pdb"], root=str(root))

            # Path traversal outside root rejected
            with self.assertRaises(ValueError):
                llm_worker.run_ask(cfg, prompt="Escape", files=["../outside.txt"], root=str(root))

    def test_compile_loop_head_tail_truncation_and_mcp_schemas(self):
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td)
            _init_temp_git_repo(repo_dir)
            msvc_log = (
                "Actor.cpp(42): error C2039: 'GetFormID': is not a member of 'RE::Actor'\n"
                + ("note: see template instantiation context ...\n" * 400)
                + "ninja: build stopped: subcommand failed.\n"
            )
            comp_res = {
                "status": "failed",
                "model": "low-model",
                "workdir": str(repo_dir),
                "check_cmd": "cmake --build build",
                "iterations_used": 2,
                "max_iters": 3,
                "changed_files": ["math_mod.py"],
                "last_check_returncode": 1,
                "last_check_output": msvc_log,
                "git_status_short": " M math_mod.py",
                "total_tokens": 500,
                "iterations": [],
            }
            compacted = llm_worker_agent.compact_mcp_response(
                "worker_compile_loop", comp_res, max_chars=2400, artifact_base_dir=repo_dir
            )
            self.assertLessEqual(len(compacted), 2400)
            parsed = json.loads(compacted)
            excerpt = parsed["last_check_output_tail"]
            # Both head root-cause error AND tail ninja summary preserved!
            self.assertIn("error C2039", excerpt)
            self.assertIn("ninja: build stopped", excerpt)
            self.assertTrue(Path(parsed["artifacts"]["check_log"]).is_file())

        # Every MCP tool declares max_response_chars
        for tool in llm_worker.MCP_TOOLS:
            props = tool["inputSchema"]["properties"]
            self.assertIn("max_response_chars", props, f"{tool['name']} missing max_response_chars")


if __name__ == "__main__":
    unittest.main()
