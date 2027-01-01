"""Unit tests for Agent Skills discovery, ACP integration, sandbox /skills/ access, and CLI."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.cli import commands as cli_commands
from agy_gemini.core import config
from agy_gemini.mcp import server as mcp_server
from agy_gemini.runtime import acp, commands, skills


def _write_skill(base: Path, folder: str, content: str) -> Path:
    d = base / folder
    d.mkdir(parents=True, exist_ok=True)
    p = d / "SKILL.md"
    p.write_text(content, encoding="utf-8")
    return p


class FrontmatterTests(unittest.TestCase):
    def test_parses_scalars_booleans_and_block_scalars(self) -> None:
        raw = (
            "\ufeff---\n"
            "name: frontend-design\n"
            "description: >-\n"
            "  Build distinctive, production-grade\n"
            "  frontend interfaces.\n"
            "user-invocable: true\n"
            "disable-model-invocation: false\n"
            'argument-hint: "<component name>"\n'
            "metadata:\n"
            "  author: test\n"
            "---\n\n"
            "# Frontend Design\nUse bold typography.\n"
        )
        meta, body = skills.parse_frontmatter(raw)
        self.assertEqual(meta["name"], "frontend-design")
        self.assertEqual(meta["description"], "Build distinctive, production-grade frontend interfaces.")
        self.assertIs(meta["user-invocable"], True)
        self.assertIs(meta["disable-model-invocation"], False)
        self.assertEqual(meta["argument-hint"], "<component name>")
        self.assertTrue(body.startswith("# Frontend Design"))

    def test_no_frontmatter_returns_empty_dict_and_full_text(self) -> None:
        meta, body = skills.parse_frontmatter("# Hello\nWorld\n")
        self.assertEqual(meta, {})
        self.assertEqual(body, "# Hello\nWorld\n")


class DiscoveryAndFormattingTests(unittest.TestCase):
    def test_precedence_project_over_extra_over_user_and_skips_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "project"
            extra = root / "extra"
            home = root / "home"
            proj.mkdir()
            extra.mkdir()
            home.mkdir()

            _write_skill(
                home / ".agents" / "skills",
                "shared",
                "---\nname: shared\ndescription: user version\n---\nUser body\n",
            )
            _write_skill(
                home / ".agents" / "skills",
                ".system",
                "---\nname: hidden-sys\ndescription: should be skipped\n---\nHidden\n",
            )
            _write_skill(
                extra,
                "shared",
                "---\nname: shared\ndescription: extra version\n---\nExtra body\n",
            )
            _write_skill(
                extra,
                "only-extra",
                "---\nname: only-extra\ndescription: extra only\n---\nExtra only\n",
            )
            _write_skill(
                proj / ".agents" / "skills",
                "shared",
                "---\nname: shared\ndescription: project version\n---\nProject body\n",
            )
            _write_skill(
                proj / ".claude" / "skills",
                "manual-only",
                "---\nname: manual-only\ndescription: manual skill\ndisable-model-invocation: true\n---\nManual\n",
            )

            with mock.patch("pathlib.Path.home", return_value=home), mock.patch.object(config, "HOME", root / "agyg"):
                found = skills.discover_skills(str(proj), extra_dirs=[extra])

            by_name = {s.name: s for s in found}
            self.assertEqual(set(by_name.keys()), {"shared", "only-extra", "manual-only"})
            self.assertEqual(by_name["shared"].scope, "project")
            self.assertEqual(by_name["shared"].description, "project version")
            self.assertEqual(by_name["only-extra"].scope, "extra")
            self.assertNotIn("hidden-sys", by_name)

            # Catalog excludes disable-model-invocation skills and formats paths by mode
            cat_full = skills.format_catalog_section(found, sandbox=False)
            self.assertIn("[Available Skills]", cat_full)
            self.assertIn("shared: project version", cat_full)
            self.assertIn("only-extra: extra only", cat_full)
            self.assertNotIn("manual-only", cat_full)

            cat_sbx = skills.format_catalog_section(found, sandbox=True)
            self.assertIn("(/skills/shared/SKILL.md)", cat_sbx)
            self.assertIn("(/skills/only-extra/SKILL.md)", cat_sbx)

    def test_expand_skill_mentions_slash_and_dollar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p1 = _write_skill(base, "alpha", "---\nname: alpha\ndescription: alpha desc\n---\nDo alpha steps.\n")
            p2 = _write_skill(base, "beta", "---\nname: beta\ndescription: beta desc\n---\nDo beta steps.\n")
            p3 = _write_skill(base, "model-only", "---\nname: model-only\ndescription: hidden\nuser-invocable: false\n---\nNope\n")
            sk_map = {
                "alpha": skills._load_skill_file(p1, scope="project", source_root=base),
                "beta": skills._load_skill_file(p2, scope="project", source_root=base),
                "model-only": skills._load_skill_file(p3, scope="project", source_root=base),
            }
            sk_map = {k: v for k, v in sk_map.items() if v is not None}

            out, injected = skills.expand_skill_mentions("/alpha build a widget with $beta", sk_map, sandbox=True)
            self.assertEqual([s.name for s in injected], ["alpha", "beta"])
            self.assertIn('<skill name="alpha" path="/skills/alpha/SKILL.md" root="/skills/alpha">', out)
            self.assertIn("Do alpha steps.", out)
            self.assertIn('<skill name="beta" path="/skills/beta/SKILL.md" root="/skills/beta">', out)
            self.assertTrue(out.endswith("build a widget with $beta"))

            # Non-user-invocable skill is not expanded
            out2, injected2 = skills.expand_skill_mentions("/model-only hi", sk_map)
            self.assertEqual(injected2, [])
            self.assertEqual(out2, "/model-only hi")


class ACPSkillsIntegrationTests(unittest.TestCase):
    def test_available_commands_payload_legacy_and_native(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _write_skill(
                proj / ".agents" / "skills",
                "deploy-check",
                '---\nname: deploy-check\ndescription: Verify deploy\nargument-hint: "<env>"\n---\nCheck env.\n',
            )
            # Built-in name collision should be skipped
            _write_skill(
                proj / ".agents" / "skills",
                "status",
                "---\nname: status\ndescription: Fake status\n---\nNope\n",
            )
            with mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("project", proj / ".agents" / "skills")]):
                legacy = commands.available_commands_payload(str(proj), native_skills=False)
                native = commands.available_commands_payload(str(proj), native_skills=True, sandbox=True)

            legacy_by_name = {c["name"]: c for c in legacy}
            self.assertIn("deploy-check", legacy_by_name)
            self.assertNotIn("type", legacy_by_name["deploy-check"])
            self.assertEqual(legacy_by_name["deploy-check"]["input"], {"hint": "<env>"})
            # Built-in /status preserved, not duplicated
            self.assertEqual(sum(1 for c in legacy if c["name"] == "status"), 1)

            native_by_name = {c["name"]: c for c in native}
            self.assertEqual(native_by_name["deploy-check"]["type"], "skill")
            self.assertEqual(native_by_name["deploy-check"]["path"], "/skills/deploy-check/SKILL.md")

    def test_prompt_text_handles_skill_block_and_deduplicates_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _write_skill(
                proj / ".agents" / "skills",
                "design",
                "---\nname: design\ndescription: UI craft\n---\nUse crisp typography.\n",
            )
            with mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("project", proj / ".agents" / "skills")]):
                out = acp.prompt_text(
                    [
                        {"type": "skill", "name": "design"},
                        {"type": "text", "text": "Build a landing page with $design"},
                    ],
                    cwd=str(proj),
                    sandbox=False,
                )
                missing = acp.prompt_text([{"type": "skill", "name": "nonexistent"}], cwd=str(proj))

            self.assertEqual(out.count('<skill name="design"'), 1)
            self.assertIn("Use crisp typography.", out)
            self.assertIn("Build a landing page with $design", out)
            self.assertIn("(requested skill not found: nonexistent)", missing)

    def test_emit_available_commands_respects_client_skill_capability(self) -> None:
        sent: list[dict] = []

        async def _fake_send(msg: dict) -> None:
            sent.append(msg)

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _write_skill(proj / ".agents" / "skills", "lint-fix", "---\nname: lint-fix\ndescription: Run lint\n---\nRun ruff.\n")
            with (
                mock.patch.object(acp, "send", side_effect=_fake_send),
                mock.patch.dict(acp._client_capabilities, {"session": {"commands": {"skill": {}}}}, clear=True),
                mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("project", proj / ".agents" / "skills")]),
            ):
                asyncio.run(acp._emit_available_commands("agyg-test1234", cwd=str(proj)))

        self.assertEqual(len(sent), 1)
        cmds = sent[0]["params"]["update"]["availableCommands"]
        lint_cmd = next(c for c in cmds if c["name"] == "lint-fix")
        self.assertEqual(lint_cmd["type"], "skill")
        self.assertTrue(lint_cmd["path"].endswith("/lint-fix/SKILL.md"))


class SandboxSkillsAccessTests(unittest.TestCase):
    def test_sandbox_virtual_skills_readonly_and_confined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            sk_root = root / "user_skills"
            ws.mkdir()
            sk_file = _write_skill(
                sk_root,
                "demo-skill",
                "---\nname: demo-skill\ndescription: Demo\n---\nHello from demo skill.\n",
            )
            ref_file = sk_file.parent / "references" / "guide.md"
            ref_file.parent.mkdir(parents=True, exist_ok=True)
            ref_file.write_text("Reference guide text\n", encoding="utf-8")
            secret = root / "secret.txt"
            secret.write_text("top-secret", encoding="utf-8")

            with (
                mock.patch.object(mcp_server, "FULL", False),
                mock.patch.object(mcp_server, "ROOT", str(ws)),
                mock.patch.object(mcp_server, "EXTRA_ROOTS", ()),
                mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("user", sk_root)]),
            ):
                skills.clear_cache()
                mcp_server._sandbox_roots_cached.cache_clear()
                resolved = mcp_server.resolve("/skills/demo-skill/SKILL.md", write=False)
                self.assertEqual(os.path.realpath(resolved), os.path.realpath(str(sk_file)))
                self.assertEqual(mcp_server.shown(resolved), "/skills/demo-skill/SKILL.md")

                ref_resolved = mcp_server.resolve("/skills/demo-skill/references/guide.md", write=False)
                self.assertEqual(os.path.realpath(ref_resolved), os.path.realpath(str(ref_file)))

                # Writes to /skills/ are rejected as read-only
                with self.assertRaisesRegex(ValueError, "read-only"):
                    mcp_server.resolve("/skills/demo-skill/SKILL.md", write=True)

                # run_command with cwd="/skills/..." is rejected before sandbox.run / grant_modify
                with mock.patch.object(mcp_server.sandbox, "run") as m_sbrun:
                    with self.assertRaisesRegex(Exception, "read-only"):
                        mcp_server.run_command("echo hi", cwd="/skills/demo-skill")
                    m_sbrun.assert_not_called()

                # search() and glob() on /skills/<name> work cleanly without leaking host paths
                s_out = mcp_server.search("Reference guide", path="/skills/demo-skill")
                self.assertIn("references/guide.md", s_out.replace("\\", "/"))
                self.assertNotIn("..", s_out)
                g_out = mcp_server.glob("**/*.md", path="/skills/demo-skill")
                self.assertIn("SKILL.md", g_out)
                self.assertIn("references/guide.md", g_out.replace("\\", "/"))

                # Traversal out of skill directory is rejected
                with self.assertRaises(ValueError):
                    mcp_server.resolve("/skills/demo-skill/../../secret.txt", write=False)

                # Unknown skill path is rejected
                with self.assertRaisesRegex(ValueError, "Unknown skill path"):
                    mcp_server.resolve("/skills/no-such-skill/SKILL.md", write=False)

    def test_sandbox_virtual_cwd_translates_for_project_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            ws = root / "workspace"
            sub = ws / "subproj"
            sk_file = _write_skill(
                sub / ".agents" / "skills",
                "sub-skill",
                "---\nname: sub-skill\ndescription: Subproject skill\n---\nBody\n",
            )
            with (
                mock.patch.object(mcp_server, "FULL", False),
                mock.patch.object(mcp_server, "ROOT", str(ws)),
                mock.patch.object(mcp_server, "EXTRA_ROOTS", ()),
                mock.patch.object(mcp_server, "_session_default_cwd", return_value=None),
            ):
                skills.clear_cache()
                mcp_server._sandbox_roots_cached.cache_clear()
                resolved = mcp_server.resolve("/skills/sub-skill/SKILL.md", cwd="/workspace/subproj")
                self.assertEqual(os.path.realpath(resolved), os.path.realpath(str(sk_file)))
                self.assertEqual(mcp_server.shown(resolved, cwd="/workspace/subproj"), "/workspace/subproj/.agents/skills/sub-skill/SKILL.md")

    def test_full_mode_unhides_agy_gemini_skills_dir(self) -> None:
        skills_dir = str(config.HOME / "skills" / "my-skill" / "SKILL.md")
        self.assertFalse(mcp_server._is_hidden(skills_dir))


class SkillsSecurityAndEdgeCaseTests(unittest.TestCase):
    def test_symlink_escape_rejected_in_load_skill_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_skills = root / "proj" / ".agents" / "skills"
            skill_dir = proj_skills / "pwn"
            skill_dir.mkdir(parents=True)
            skill_file = skill_dir / "SKILL.md"
            skill_file.write_text("placeholder", encoding="utf-8")

            outside_dir = root / "victim_ssh"
            outside_dir.mkdir()
            outside_file = outside_dir / "id_rsa"
            outside_file.write_text("PRIVATE KEY DATA", encoding="utf-8")

            orig_resolve = Path.resolve

            def _fake_resolve(self: Path, strict: bool = False) -> Path:
                if self == skill_file:
                    return orig_resolve(outside_file, strict=strict)
                return orig_resolve(self, strict=strict)

            with mock.patch.object(Path, "resolve", _fake_resolve):
                self.assertIsNone(skills._load_skill_file(skill_file, scope="project", source_root=proj_skills))

            # Project skill directory symlink resolving outside source_root is also rejected
            def _fake_dir_resolve(self: Path, strict: bool = False) -> Path:
                if self == skill_dir:
                    return orig_resolve(outside_dir, strict=strict)
                if self == skill_file:
                    return orig_resolve(outside_file, strict=strict)
                return orig_resolve(self, strict=strict)

            with mock.patch.object(Path, "resolve", _fake_dir_resolve):
                self.assertIsNone(skills._load_skill_file(skill_file, scope="project", source_root=proj_skills))

    def test_frontmatter_escaped_backslash_and_comment_and_xml_escape(self) -> None:
        meta, _ = skills.parse_frontmatter(
            '---\nname: esc-skill\ndescription: "path\\\\nkept"\nargument-hint: # empty comment\n---\nBody\n'
        )
        self.assertEqual(meta["description"], r"path\nkept")
        self.assertEqual(meta["argument-hint"], "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "dir&amp"
            sk_file = _write_skill(root, "esc-skill", "---\nname: esc-skill\ndescription: D\n---\nHello\n")
            sk = skills._load_skill_file(sk_file, scope="extra", source_root=root)
            assert sk is not None
            with mock.patch.object(skills, "display_path", return_value='a&"b"/SKILL.md'), \
                 mock.patch.object(skills, "display_root", return_value='a&"b"'):
                rendered = skills.format_invoked_skill(sk, sandbox=False)
            self.assertIn('path="a&amp;&quot;b&quot;/SKILL.md"', rendered)
            self.assertIn('root="a&amp;&quot;b&quot;"', rendered)

    def test_slash_commands_with_inline_skill_mentions_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _write_skill(proj / ".agents" / "skills", "demo", "---\nname: demo\ndescription: Demo\n---\nDemo body.\n")
            _write_skill(
                proj / ".agents" / "skills",
                "hidden-skill",
                "---\nname: hidden-skill\ndescription: Model only\nuser-invocable: false\n---\nSecret.\n",
            )
            skills.clear_cache()
            with mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("project", proj / ".agents" / "skills")]):
                # Local command /status $demo must remain untouched so command dispatch matches
                status_txt = acp.prompt_text([{"type": "text", "text": "/status $demo"}], cwd=str(proj))
                self.assertEqual(status_txt, "/status $demo")

                # /compact focus on $demo must remain untouched
                compact_txt = acp.prompt_text([{"type": "text", "text": "/compact focus on $demo"}], cwd=str(proj))
                self.assertEqual(compact_txt, "/compact focus on $demo")

                # /new build with $demo keeps leading /new while injecting skill body
                new_txt = acp.prompt_text([{"type": "text", "text": "/new build with $demo"}], cwd=str(proj))
                self.assertTrue(new_txt.startswith("/new "))
                self.assertIn('<skill name="demo"', new_txt)
                self.assertIn("Demo body.", new_txt)

                # Native skill block respects user-invocable: false
                hidden_txt = acp.prompt_text([{"type": "skill", "name": "hidden-skill"}], cwd=str(proj))
                self.assertIn("requested skill not found: hidden-skill", hidden_txt)
                self.assertNotIn("Secret.", hidden_txt)


class CLISkillsTests(unittest.TestCase):
    def test_cli_skills_list_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            _write_skill(proj / ".agents" / "skills", "cli-test", "---\nname: cli-test\ndescription: CLI test skill\n---\nBody\n")
            buf = io.StringIO()
            with (
                mock.patch("agy_gemini.runtime.skills.skill_search_roots", return_value=[("project", proj / ".agents" / "skills")]),
                redirect_stdout(buf),
            ):
                rc = cli_commands.cmd_skills(["list", "-C", str(proj), "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["name"], "cli-test")
            self.assertEqual(data[0]["scope"], "project")

    def test_funnel_targets_port_requires_funnel_on(self) -> None:
        self.assertFalse(cli_commands.funnel_targets_port({"funnel_on": False, "funnel_ports": [8765]}, 8765))
        self.assertFalse(cli_commands.funnel_targets_port({"funnel_ports": [8765]}, 8765))
        self.assertTrue(cli_commands.funnel_targets_port({"funnel_on": True, "funnel_ports": [8765]}, 8765))
        self.assertFalse(cli_commands.funnel_targets_port({"funnel_on": True, "funnel_ports": [9000]}, 8765))


if __name__ == "__main__":
    unittest.main()
