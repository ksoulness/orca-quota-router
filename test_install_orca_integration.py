"""install_orca_integration.py 单测：<QUOTA_ROUTER_DIR> 占位符自动渲染、--dry-run 零写盘、Router 双路径同步。

全部用例只在 tempfile 临时目录里读写，绝不触碰本机真实 ~/.orca/bots/ 与生产 out/。
"""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import install_orca_integration as inst

PLACEHOLDER = "<QUOTA_ROUTER_DIR>"
HERE = Path(inst.__file__).resolve().parent
PATROL_TEMPLATE = HERE / "bot-templates" / "router" / "patrol-prompt.txt"
PATROL_EXAMPLE = HERE / "bot-templates" / "router" / "patrol-automation.example.json"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = inst.main([*argv, "--skip-doctor"])
    return rc, json.loads(buf.getvalue())


def _snapshot(root: Path) -> dict:
    return {
        str(p): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class InstallOrcaIntegrationTests(unittest.TestCase):
    def _set_config(self, tmp: Path, bots: list[str]) -> None:
        cfg = {
            "three_layer_exempt_bots": ["Router", "Hub"],
            "analysis_chats": {"旧名": {"bot_id": "biz-id-0001", "session_id": "s1"}},
        }
        _write(tmp / "config.json", json.dumps(cfg, ensure_ascii=False, indent=2))
        self.addCleanup(setattr, inst, "CONFIG_PATH", inst.CONFIG_PATH)
        inst.CONFIG_PATH = tmp / "config.json"

    def _make_bots_root(self, tmp: Path) -> Path:
        bots = tmp / "bots"
        # 业务 Bot：无技能目录、SOUL 待注入顶置硬禁令
        _write(bots / "biz" / "bot.json", json.dumps({"id": "biz-id-0001", "name": "BizBot"}))
        _write(bots / "biz" / "SOUL.md", "# BizBot\n\n你是业务助手。\n")
        # 豁免 Bot：SOUL 里残留旧三层规则段，应被清理
        _write(bots / "hub" / "bot.json", json.dumps({"id": "hub-id-0001", "name": "Hub"}))
        _write(
            bots / "hub" / "SOUL.md",
            f"# Hub\n\n轻量中转 Bot。\n\n{inst.MARKER}\n\n旧的三层规则段。\n",
        )
        # Router：只吃监督技能，不吃业务策略
        _write(bots / "router" / "bot.json", json.dumps({"id": "router-id-0001", "name": "Router"}))
        _write(bots / "router" / "SOUL.md", "# Router\n\n监督 Bot。\n")
        return bots

    def _make_clone(self, tmp: Path) -> Path:
        repo = tmp / "clone"
        if PATROL_TEMPLATE.is_file():
            _write(repo / "bot-templates" / "router" / "patrol-prompt.txt",
                   PATROL_TEMPLATE.read_text(encoding="utf-8"))
        return repo

    # --- 纯函数 ---------------------------------------------------------

    def test_render_quota_router_dir_helper(self):
        self.assertEqual(inst.render_quota_router_dir("no placeholder here", Path("x")), "no placeholder here")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            rendered = inst.render_quota_router_dir(f"python {PLACEHOLDER}\\dispatch_branch.py", root)
            self.assertEqual(rendered, f"python {root}\\dispatch_branch.py")
            self.assertNotIn(PLACEHOLDER, rendered)

    def test_render_patrol_prompt_returns_none_without_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(inst.render_patrol_prompt(Path(tmp)))
            self.assertFalse((Path(tmp) / "out").exists())

    def test_patrol_prompt_template_matches_automation_example(self):
        if not PATROL_TEMPLATE.is_file() or not PATROL_EXAMPLE.is_file():
            self.skipTest("bot-templates/ 未随该 checkout 发布")
        prompt = PATROL_TEMPLATE.read_text(encoding="utf-8")
        example = json.loads(PATROL_EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(prompt.strip(), example["prompt"].strip())
        self.assertIn(PLACEHOLDER, prompt)
        self.assertIn("muse_reset_status.summary", prompt)
        self.assertIn("patrol-precheck-error.json", prompt)
        self.assertIn("严禁回 `NO_REPLY` 隐身", prompt)

    def test_sanitized_sources_keep_the_placeholder(self):
        sources = (inst.SOURCE_SKILL, inst.SOURCE_SUPERVISOR_SKILL)
        if any(PLACEHOLDER not in s.read_text(encoding="utf-8") for s in sources):
            self.skipTest("该 checkout 的技能源文件是生产副本（已写字面路径，无 <QUOTA_ROUTER_DIR> 占位符）")
        for source in sources:
            self.assertIn(PLACEHOLDER, source.read_text(encoding="utf-8"))

    # --- main() 集成 -----------------------------------------------------

    def test_install_renders_placeholder_into_business_skill_and_router_dual_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            repo = self._make_clone(tmp)
            root_str = str(repo.resolve())

            rc, out = _run(["--bot-root", str(bots), "--render-root", str(repo)])

            self.assertEqual(rc, 0)
            self.assertFalse(out["dry_run"])

            # 业务 Bot：技能已按本机目录渲染，源文件仍保持脱敏占位符
            skill_path = bots / "biz" / "skills" / "quota-router" / "SKILL.md"
            skill = skill_path.read_text(encoding="utf-8")
            source_skill = inst.SOURCE_SKILL.read_text(encoding="utf-8")
            self.assertEqual(skill, inst.render_quota_router_dir(source_skill, repo.resolve()))
            if PLACEHOLDER in source_skill:
                self.assertNotIn(PLACEHOLDER, skill)
                self.assertIn(root_str, skill)

            # 业务 Bot 双路径同写：DSH/AGY 读的 .agents/skills 必须与 skills/ 逐字节一致
            agents_skill_path = bots / "biz" / ".agents" / "skills" / "quota-router" / "SKILL.md"
            self.assertTrue(agents_skill_path.is_file(), agents_skill_path)
            self.assertEqual(agents_skill_path.read_text(encoding="utf-8"), skill)
            self.assertEqual(
                hashlib.sha256(agents_skill_path.read_bytes()).hexdigest(),
                hashlib.sha256(skill_path.read_bytes()).hexdigest(),
            )
            # 落盘字节必须与渲染真源逐字节一致（LF 原样写，SHA-256 能直接对齐）
            self.assertEqual(
                hashlib.sha256(skill_path.read_bytes()).hexdigest(),
                hashlib.sha256(skill.encode("utf-8")).hexdigest(),
            )
            soul = (bots / "biz" / "SOUL.md").read_text(encoding="utf-8")
            self.assertIn(inst.TOP_GUARD_MARKER, soul)
            self.assertIn(inst.MARKER, soul)

            # Router：skills/ 与 .agents/skills/ 双路径同步为同一份渲染后监督技能
            dual = [
                bots / "router" / "skills" / "quota-router-supervisor" / "SKILL.md",
                bots / "router" / ".agents" / "skills" / "quota-router-supervisor" / "SKILL.md",
            ]
            for path in dual:
                self.assertTrue(path.is_file(), path)
            first, second = (p.read_text(encoding="utf-8") for p in dual)
            self.assertEqual(first, second)
            source_supervisor = inst.SOURCE_SUPERVISOR_SKILL.read_text(encoding="utf-8")
            self.assertEqual(first, inst.render_quota_router_dir(source_supervisor, repo.resolve()))
            self.assertEqual(
                hashlib.sha256(dual[0].read_bytes()).hexdigest(),
                hashlib.sha256(first.encode("utf-8")).hexdigest(),
            )
            if PLACEHOLDER in source_supervisor:
                self.assertNotIn(PLACEHOLDER, first)
                self.assertIn(root_str, first)
            self.assertNotIn(inst.MARKER, (bots / "router" / "SOUL.md").read_text(encoding="utf-8"))

            # 巡查 prompt 渲染件
            rendered = repo / "out" / "patrol-prompt.rendered.txt"
            if PATROL_TEMPLATE.is_file():
                self.assertTrue(rendered.is_file())
                self.assertEqual(out["patrol_prompt_rendered"], str(rendered))
                body = rendered.read_text(encoding="utf-8")
                self.assertNotIn(PLACEHOLDER, body)
                self.assertIn(f'python "{root_str}/auto_patrol_rescue.py" execute', body)
            else:
                self.assertIsNone(out["patrol_prompt_rendered"])

            # analysis_chats 键名按永久 bot_id 迁移
            cfg = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
            self.assertIn("BizBot", cfg["analysis_chats"])
            self.assertNotIn("旧名", cfg["analysis_chats"])
            self.assertEqual(len(out["migrated_analysis_keys"]), 1)

    def test_exempt_bot_policy_removed_and_no_skill_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)

            _run(["--bot-root", str(bots), "--render-root", str(tmp / "clone")])

            hub_soul = (bots / "hub" / "SOUL.md").read_text(encoding="utf-8")
            self.assertNotIn(inst.MARKER, hub_soul)
            self.assertIn("# Hub", hub_soul)
            self.assertFalse((bots / "hub" / "skills").exists())

    def test_self_repair_policy_preserves_business_text_and_applies_to_all_bots(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            argv = ["--bot-root", str(bots), "--render-root", str(tmp / "clone")]
            for bot in ("biz", "hub", "router"):
                soul = bots / bot / "SOUL.md"
                with soul.open("a", encoding="utf-8") as stream:
                    stream.write("\n## Existing business settings\n\nLeave this section intact.\n")
                _write(bots / bot / "AGENTS.md", "Orca-generated reference to SOUL.md\n")

            self.assertEqual(_run(argv)[0], 0)
            for bot in ("biz", "hub", "router"):
                soul = (bots / bot / "SOUL.md").read_text(encoding="utf-8")
                self.assertIn("Leave this section intact.", soul)
                self.assertEqual(soul.count(inst.SELF_REPAIR_HEADING), 1)
                self.assertIn("真实外部阻塞", soul)
                self.assertEqual((bots / bot / "AGENTS.md").read_text(encoding="utf-8"),
                                 "Orca-generated reference to SOUL.md\n")
            self.assertEqual(_run(argv)[1]["changed_count"], 0)
            self.assertEqual(_run(argv + ["--dry-run"])[1]["agents_attention"], [])

    def test_dry_run_reports_changes_without_writing_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            repo = self._make_clone(tmp)
            before = _snapshot(tmp)

            rc, out = _run(["--bot-root", str(bots), "--render-root", str(repo), "--dry-run"])

            self.assertEqual(rc, 0)
            self.assertTrue(out["dry_run"])
            self.assertIsNone(out["patrol_prompt_rendered"])
            self.assertEqual(out["migrated_analysis_keys"], [])
            self.assertTrue(any(p.endswith("SKILL.md") for p in out["changed_files"]))
            self.assertFalse((bots / "biz" / "skills").exists())
            self.assertFalse((bots / "biz" / ".agents").exists())
            self.assertFalse((bots / "router" / "skills").exists())
            self.assertFalse((repo / "out" / "patrol-prompt.rendered.txt").exists())
            self.assertNotIn(inst.TOP_GUARD_MARKER, (bots / "biz" / "SOUL.md").read_text(encoding="utf-8"))
            self.assertIn(inst.MARKER, (bots / "hub" / "SOUL.md").read_text(encoding="utf-8"))
            self.assertEqual(_snapshot(tmp), before)

    def test_strip_top_guard_keeps_bot_prose(self):
        soul = f"# BizBot\n\n你是业务助手。\n\n{inst.build_top_guard('BizBot').strip()}\n"
        stripped = inst.strip_top_guard(soul, "BizBot")
        self.assertNotIn(inst.TOP_GUARD_MARKER, stripped)
        self.assertIn("你是业务助手。", stripped)

    # --- 跨 Bot 单业主建单 / 单口出卡铁律 ---------------------------------

    CROSS_BOT_RULE = "跨 Bot 派活单业主建单 / 单口出卡铁律"
    CROSS_BOT_STAMP = "单口出卡：本台已建单跟踪，请勿重复建单或另挂 Needs you，需拍板请回传本台统一出卡"
    CROSS_BOT_POLICY = "跨 Bot 单口出卡（防重复事项与双弹窗）"

    def test_top_guard_injects_cross_bot_single_owner_rule_after_needs_you(self):
        guard = inst.build_top_guard("BizBot")
        self.assertIn(self.CROSS_BOT_RULE, guard)
        self.assertIn("严禁为同一件事重复新建本 Bot 事项", guard)
        self.assertIn("严禁自己另挂 `Needs you` 卡片", guard)
        self.assertIn("orca orchestration reply", guard)
        self.assertIn(self.CROSS_BOT_STAMP, guard)
        # 必须紧跟「待拍板必进右侧事项」条款，且仍留在顶置硬禁令块内
        self.assertLess(guard.index("待拍板必进右侧「事项（Needs you）」"), guard.index(self.CROSS_BOT_RULE))
        self.assertLess(guard.index(self.CROSS_BOT_RULE), guard.index("- 下文若出现"))

    def test_policy_layer1_summarizes_cross_bot_single_card(self):
        policy = inst.build_policy("BizBot")
        self.assertIn(self.CROSS_BOT_POLICY, policy)
        self.assertIn(self.CROSS_BOT_STAMP, policy)
        # 必须落在第一层规则段落里，不越级写进第二层
        self.assertIn(self.CROSS_BOT_POLICY, policy.split("2. **第二层")[0])

    def test_top_guard_assigns_work_and_reporting_to_the_dispatching_layer(self):
        guard = inst.build_top_guard("BizBot")
        self.assertIn("禁止亲自改文件、读代码、跑业务命令或排查脚本、做复杂分析", guard)
        self.assertIn("由 L1 直派 L3，且只由 L1 管理", guard)
        self.assertIn("由接单的 L2 管理自己派出的 L3", guard)
        self.assertIn("3–5 句明文汇报", guard)
        self.assertIn("保持原模型，豁免冲刺、回落和撞限自动切换", guard)
        self.assertIn("三层体系内仅 L1 Home 可给主人建立决策卡", guard)
        self.assertIn("L2 和 L3 禁止直接建卡或向主人提问", guard)
        self.assertIn("主人手动新建的独立或临时聊天豁免本条", guard)
        home_tools = next(line for line in guard.splitlines() if line.startswith("- **Home 工具范围**"))
        self.assertNotIn("rollover_analysis.py", home_tools)

    def test_skill_source_documents_single_owner_needs_you_dedup(self):
        skill = inst.SOURCE_SKILL.read_text(encoding="utf-8")
        self.assertIn("Single-Owner Item & Needs-You Deduplication across Bots", skill)
        self.assertIn("MUST NOT create a new Item for the same work", skill)
        self.assertIn("MUST NOT hang its own `Needs you` card", skill)
        self.assertIn(self.CROSS_BOT_STAMP, skill)

    def test_business_bot_skill_dual_path_overwrites_agents_zombie(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            repo = self._make_clone(tmp)
            # 复刻线上事故：.agents/skills 停在 12-21 的 1533B 僵尸旧版
            zombie = bots / "biz" / ".agents" / "skills" / "quota-router" / "SKILL.md"
            _write(zombie, "---\nname: quota-router\ndescription: ZOMBIE-1533B\n---\n\n旧版僵尸技能。\n")

            rc, out = _run(["--bot-root", str(bots), "--render-root", str(repo)])

            primary = bots / "biz" / "skills" / "quota-router" / "SKILL.md"
            expected = inst.render_quota_router_dir(inst.SOURCE_SKILL.read_text(encoding="utf-8"), repo.resolve())
            self.assertEqual(rc, 0)
            self.assertEqual(primary.read_text(encoding="utf-8"), expected)
            self.assertEqual(zombie.read_text(encoding="utf-8"), expected)
            self.assertNotIn("ZOMBIE", zombie.read_text(encoding="utf-8"))
            self.assertEqual(
                hashlib.sha256(primary.read_bytes()).hexdigest(),
                hashlib.sha256(zombie.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                hashlib.sha256(zombie.read_bytes()).hexdigest(),
                hashlib.sha256(expected.encode("utf-8")).hexdigest(),
            )
            self.assertIn(str(primary), out["changed_files"])
            self.assertIn(str(zombie), out["changed_files"])

            # 二次同步幂等：双路径都不再被写
            rc2, out2 = _run(["--bot-root", str(bots), "--render-root", str(repo)])
            self.assertEqual(rc2, 0)
            self.assertEqual(out2["changed_count"], 0)
            self.assertEqual(zombie.read_text(encoding="utf-8"), expected)

    def test_skill_source_carries_in_place_switch_chat_section(self):
        skill = inst.SOURCE_SKILL.read_text(encoding="utf-8")
        self.assertIn("单聊原地探测 / 切换 / 救援（`switch_chat.py`）", skill)
        for sub in (
            "switch_chat.py inspect --session",
            "switch_chat.py switch --session",
            "switch_chat.py rescue --session",
            "switch_chat.py status",
        ):
            self.assertIn(sub, skill)
        self.assertIn("--owner-approved", skill)
        self.assertIn("原地换模型", skill)
        self.assertIn("cua-driver", skill)
        self.assertIn("Switches to ... for your next message", skill)
        self.assertIn("orca automations edit --agent", skill)

    def test_cross_bot_rule_injected_once_and_second_sync_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            repo = self._make_clone(tmp)
            _run(["--bot-root", str(bots), "--render-root", str(repo)])

            soul_path = bots / "biz" / "SOUL.md"
            first = soul_path.read_text(encoding="utf-8")
            self.assertEqual(first.count(self.CROSS_BOT_RULE), 1)
            self.assertEqual(first.count(self.CROSS_BOT_STAMP), 2)  # 顶置硬禁令 1 + 第一层策略 1
            skill = (bots / "biz" / "skills" / "quota-router" / "SKILL.md").read_text(encoding="utf-8")
            self.assertEqual(skill.count("Single-Owner Item & Needs-You Deduplication across Bots"), 1)

            rc, out = _run(["--bot-root", str(bots), "--render-root", str(repo)])
            self.assertEqual(rc, 0)
            self.assertEqual(out["changed_count"], 0)
            self.assertEqual(soul_path.read_text(encoding="utf-8"), first)

    def test_second_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._set_config(tmp, ["Router", "Hub"])
            bots = self._make_bots_root(tmp)
            repo = self._make_clone(tmp)
            _run(["--bot-root", str(bots), "--render-root", str(repo)])
            second = _snapshot(tmp)

            rc, out = _run(["--bot-root", str(bots), "--render-root", str(repo)])

            self.assertEqual(rc, 0)
            self.assertEqual(out["changed_files"], [])
            self.assertEqual(_snapshot(tmp), second)
            # 重复安装绝不能吞掉 Bot 自己的 SOUL 正文
            soul = (bots / "biz" / "SOUL.md").read_text(encoding="utf-8")
            self.assertIn("你是业务助手。", soul)
            self.assertEqual(soul.count(inst.TOP_GUARD_MARKER), 1)
            self.assertEqual(soul.count(inst.MARKER), 1)

    def test_describe_host_profile_and_dynamic_render_win_vs_codex_host(self):
        win_cfg = {
            "diy": {
                "layers": {
                    "router": {"default_choice": "dsh", "choices": {"dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"}}},
                    "execution": {
                        "choices": {
                            "dsh": {"agent": "dsh", "model": "nas/group/deepseek-v4-1-flash", "effort": "low"},
                            "free": {"agent": "dsh", "model": "nas/group/free", "effort": "default"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        }
                    },
                }
            }
        }
        js_cfg = {
            "diy": {
                "layers": {
                    "router": {"default_choice": "dsh", "choices": {"dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "low"}}},
                    "execution": {
                        "choices": {
                            "dsh": {"agent": "codex", "model": "nas-magpie/group/deepseek-v4-1-flash", "effort": "low"},
                            "free": {"agent": "codex", "model": "nas-magpie/group/free", "effort": "low"},
                            "helium": {"agent": "antigravity", "model": "gemini-helium", "effort": "medium"},
                        }
                    },
                }
            }
        }

        win_guard = inst.build_top_guard("Win", win_cfg)
        win_policy = inst.build_policy("Win", win_cfg)
        self.assertIn("`dsh` (`nas/group/deepseek-v4-1-flash`)", win_guard)
        self.assertIn("2.0MB", win_policy)
        self.assertIn("nas/group/", win_policy)

        js_profile = inst.describe_host_profile(js_cfg)
        self.assertEqual(js_profile["l1_agent"], "codex")
        self.assertEqual(js_profile["home_dsh_mb_note"], "")
        js_guard = inst.build_top_guard("JsBot", js_cfg)
        js_policy = inst.build_policy("JsBot", js_cfg)
        self.assertIn("`codex` (`nas-magpie/group/deepseek-v4-1-flash`)", js_guard)
        self.assertNotIn("2.0MB", js_policy)
        self.assertNotIn("3.5MB", js_policy)
        self.assertNotIn("nas/group/", js_policy)
        self.assertIn("v4 三主力", js_policy)
        self.assertIn("💎agy主控", js_policy)


if __name__ == "__main__":
    unittest.main()
