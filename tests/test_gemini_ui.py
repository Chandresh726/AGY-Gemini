"""Unit tests for agy_gemini.browser.gemini_ui helpers."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import tests  # noqa: F401
from agy_gemini.browser import gemini_ui as ui


class _FakeBrowser:
    def __init__(self, *, refs=None, snapshots=None, evals=None):
        self._refs = dict(refs or {})
        self._snapshots = list(snapshots or [])
        self._evals = list(evals or [])
        self.commands: list[tuple] = []
        self.activated = 0

    def try_ref(self, pattern: str, tries: int = 1, delay: float = 0.0):
        return self._refs.get(pattern)

    def wait_fn(self, expr: str, timeout_ms: int = 0):
        return True

    def run(self, *args, **kwargs):
        self.commands.append(args)
        if args and args[0] == "snapshot":
            if self._snapshots:
                return self._snapshots.pop(0) if len(self._snapshots) > 1 else self._snapshots[0]
            return ""
        return ""

    def eval(self, js: str):
        if self._evals:
            return self._evals.pop(0) if len(self._evals) > 1 else self._evals[0]
        return None

    def activate_composer(self):
        self.activated += 1


class TextAndPickerParsingTests(unittest.TestCase):
    def test_clean_and_norm_label(self) -> None:
        self.assertEqual(ui._clean("  Hello \n\t  world  "), "Hello world")
        self.assertEqual(ui._clean(None), "")
        self.assertEqual(ui._norm_label("Code & Complex Work"), "code and complex work")

    def test_read_picker_mode_variants(self) -> None:
        self.assertEqual(
            ui._read_picker_mode('button "Open mode picker, currently Deeper analysis" [ref=e1]'),
            "Deeper analysis",
        )
        self.assertEqual(
            ui._read_picker_mode('button "Selected model: Auto" [ref=e2]'),
            "Auto",
        )
        self.assertEqual(ui._read_picker_mode('button "Send message" [ref=e3]'), "")

    def test_canonical_mode_id(self) -> None:
        self.assertEqual(ui._canonical_mode_id("Auto", "Gemini 3"), "auto")
        self.assertEqual(ui._canonical_mode_id("Everyday help", "Helium"), "helium")
        self.assertEqual(ui._canonical_mode_id("Deeper analysis", ""), "neon")
        self.assertEqual(ui._canonical_mode_id("Everyday help", ""), "helium")
        self.assertEqual(ui._canonical_mode_id("Code & complex work", ""), "carbon")
        self.assertEqual(ui._canonical_mode_id("Custom Experimental!", ""), "custom-experimental")
        self.assertEqual(ui._canonical_mode_id("!!!", ""), "mode")

    def test_parse_picker_modes_catalog_and_quota(self) -> None:
        raw = [
            "not-a-dict",
            {"label": "", "sublabel": "", "text_lines": []},
            {"label": "Auto", "sublabel": "Chooses the best model", "locked": False},
            {"label": "Everyday help", "sublabel": "Helium", "locked": False},
            # Duplicate should be skipped
            {"label": "Everyday help", "sublabel": "Helium", "locked": False},
            # Fallback to text_lines
            {"label": "", "sublabel": "", "text_lines": ["Code & complex work", "Carbon"]},
            # Locked with quota message -> quota_message set, model_name cleared
            {
                "label": "Deeper analysis",
                "sublabel": "Limit reached. Try again tomorrow",
                "locked": True,
                "disabled": True,
                "has_lock": True,
            },
        ]
        parsed = ui.parse_picker_modes(raw)
        by_id = {item["id"]: item for item in parsed}
        self.assertEqual(list(by_id.keys()), ["auto", "helium", "carbon", "neon"])

        self.assertEqual(by_id["auto"]["display_name"], "Auto")
        self.assertEqual(by_id["auto"]["model_name"], "")

        self.assertEqual(by_id["helium"]["model_name"], "Helium")
        self.assertEqual(by_id["helium"]["display_name"], "Helium")
        self.assertFalse(by_id["helium"]["locked"])

        self.assertEqual(by_id["carbon"]["model_name"], "Carbon")
        self.assertEqual(by_id["carbon"]["display_name"], "Carbon")

        neon = by_id["neon"]
        self.assertTrue(neon["locked"])
        self.assertTrue(neon["disabled"])
        self.assertTrue(neon["has_lock"])
        self.assertEqual(neon["model_name"], "")
        self.assertEqual(neon["display_name"], "Deeper analysis")
        self.assertIn("Limit reached", neon["quota_message"])

    def test_parse_thinking_levels(self) -> None:
        raw = [
            "bad",
            {"label": "Disabled", "sublabel": "skip", "disabled": True},
            {"label": "Low", "sublabel": "Fast and efficient"},
            {"label": "Low", "sublabel": "Duplicate"},
            {"label": "", "sublabel": "", "text_lines": ["Extra High", "Deepest reasoning"]},
            {"label": "!!!", "sublabel": "no alnum"},
        ]
        levels = ui.parse_thinking_levels(raw)
        self.assertEqual(
            levels,
            [
                {"value": "low", "name": "Low", "description": "Fast and efficient"},
                {"value": "extra_high", "name": "Extra High", "description": "Deepest reasoning"},
            ],
        )

    def test_mode_matches(self) -> None:
        self.assertFalse(ui._mode_matches("", "Auto"))
        self.assertTrue(ui._mode_matches("Code & complex work", "Code and complex work"))
        self.assertTrue(ui._mode_matches("Helium", "Everyday help", alias="Helium"))
        self.assertTrue(ui._mode_matches("Gemini 3 Neon", "Deeper analysis", alias="Neon"))
        self.assertFalse(ui._mode_matches("Carbon", "Everyday help", alias="Helium"))

    def test_read_picker_modes_and_thinking_levels_with_browser(self) -> None:
        empty_br = _FakeBrowser()
        self.assertEqual(ui.read_picker_modes(empty_br), [])
        self.assertEqual(ui.read_picker_thinking_levels(empty_br), [])

        br = _FakeBrowser(
            refs={ui._PICKER_BTN_RE: "@e1"},
            evals=[[{"label": "Auto", "sublabel": "", "locked": False}]],
        )
        modes = ui.read_picker_modes(br, close_after=True)
        self.assertEqual([m["id"] for m in modes], ["auto"])
        self.assertIn(("press", "Escape"), br.commands)

        br_tl = _FakeBrowser(
            refs={ui._PICKER_BTN_RE: "@e1"},
            snapshots=['menuitem "Thinking level: Medium" [ref=e9]'],
            evals=[[{"label": "High", "sublabel": "Thorough"}]],
        )
        levels = ui.read_picker_thinking_levels(br_tl, close_after=True)
        self.assertEqual(levels, [{"value": "high", "name": "High", "description": "Thorough"}])
        self.assertIn(("click", "@e9"), br_tl.commands)
        self.assertIn(("press", "Escape"), br_tl.commands)

        br_no_tl = _FakeBrowser(
            refs={ui._PICKER_BTN_RE: "@e1"},
            snapshots=['menuitem "Other option" [ref=e2]'],
        )
        self.assertEqual(ui.read_picker_thinking_levels(br_no_tl), [])


class DialogAndLimitTests(unittest.TestCase):
    def test_detect_upgrade_modal(self) -> None:
        snap_unlock = 'heading "Unlock Gemini Pro" [ref=e1]\nbutton "Not now" [ref=e7]'
        self.assertEqual(ui._detect_upgrade_modal(snap_unlock), (True, "@e7"))

        snap_upgrade = 'button "Upgrade now" [ref=e3]\nbutton "Not now" [ref=e4]'
        self.assertEqual(ui._detect_upgrade_modal(snap_upgrade), (True, "@e4"))

        snap_upgrade_only = 'button "Upgrade now" [ref=e3]'
        self.assertEqual(ui._detect_upgrade_modal(snap_upgrade_only), (False, None))

        dialog = {"heading": "Unlock more models", "text": "Try Pro"}
        self.assertEqual(ui._detect_upgrade_modal("", dialog), (True, None))

        dialog_text = {"heading": "Notice", "text": "Upgrade to Pro or click Not now"}
        self.assertEqual(ui._detect_upgrade_modal("", dialog_text), (True, None))

        self.assertEqual(ui._detect_upgrade_modal("button \"OK\" [ref=e1]", {"heading": "Info", "text": "Done"}), (False, None))

    def test_dismiss_upgrade_modal(self) -> None:
        br1 = _FakeBrowser()
        ui._dismiss_upgrade_modal(br1, "@e5")
        self.assertEqual(br1.commands, [("click", "@e5")])

        br2 = _FakeBrowser(evals=[True])
        ui._dismiss_upgrade_modal(br2, None)
        self.assertEqual(br2.commands, [])

        br3 = _FakeBrowser(evals=[False])
        ui._dismiss_upgrade_modal(br3, None)
        self.assertEqual(br3.commands, [("press", "Escape")])

    def test_extract_limit_message(self) -> None:
        banner = "Hello there. You've reached your daily usage limit for Neon. Try again tomorrow at 9 AM. Extra noise."
        msg = ui.extract_limit_message(banner)
        self.assertIsNotNone(msg)
        self.assertIn("reached your daily usage limit", msg)
        self.assertIn("Try again tomorrow", msg)
        self.assertNotIn("Extra noise", msg)

        # Short reply triggers REPLY_LIMIT
        short_reply = "You have reached your limit. Please try again later."
        self.assertEqual(ui.extract_limit_message("", reply=short_reply), short_reply)

        # Long reply (>= 400 chars) should NOT be treated as a limit error
        long_reply = ("Here is your detailed explanation about API usage limit handling. " * 10)
        self.assertGreaterEqual(len(long_reply), 400)
        self.assertIsNone(ui.extract_limit_message("", reply=long_reply))

        # No limit text anywhere
        self.assertIsNone(ui.extract_limit_message("Everything looks great!"))

    def test_is_google_verification_url(self) -> None:
        self.assertTrue(ui._is_google_verification_url("https://www.google.com/sorry/index?continue=x"))
        self.assertTrue(ui._is_google_verification_url("https://google.co.in/sorry"))
        self.assertFalse(ui._is_google_verification_url("https://gemini.google.com/app"))
        self.assertFalse(ui._is_google_verification_url(""))
        self.assertFalse(ui._is_google_verification_url(None))  # type: ignore[arg-type]


class ConnectorAndSubmitStateTests(unittest.TestCase):
    @patch("agy_gemini.browser.gemini_ui.time.sleep", return_value=None)
    def test_find_and_type_connector(self, _sleep) -> None:
        br = _FakeBrowser(
            snapshots=[
                'menuitem "Google Workspace" [ref=e1]\noption "AGY-Gemini" [ref=e42]',
            ]
        )
        ref, seen = ui._find_connector_item(br, "agy-gemini", tries=2, delay=0.01)
        self.assertEqual(ref, "@e42")
        self.assertEqual(seen, [])

        br_miss = _FakeBrowser(
            snapshots=['menuitem "Docs" [ref=e1]\nmenuitem "Docs" [ref=e2]\noption "Drive" [ref=e3]']
        )
        ref2, seen2 = ui._type_connector(br_miss, "@box", "AGY-Gemini", tries=1, delay=0.0)
        self.assertIsNone(ref2)
        self.assertEqual(seen2, ["Docs", "Drive"])
        self.assertIn(("type", "@box", "@AGY-Gemini"), br_miss.commands)

    @patch("agy_gemini.browser.gemini_ui.time.sleep", return_value=None)
    def test_type_connector_activates_composer_and_checks_chip(self, _sleep) -> None:
        br = _FakeBrowser(snapshots=['option "AGY-Gemini" [ref=e9]'])
        activated: list[bool] = []
        br.activate_composer = lambda: activated.append(True)
        ref, _ = ui._type_connector(br, "@box", "AGY-Gemini", tries=1, delay=0.0)
        self.assertEqual(ref, "@e9")
        self.assertEqual(activated, [True])

        self.assertIs(ui._composer_has_connector(_FakeBrowser(evals=[{"hasChip": True, "chipText": "@AGY-Gemini"}]), "AGY-Gemini"), True)
        self.assertIs(ui._composer_has_connector(_FakeBrowser(evals=[{"hasChip": True, "chipText": ""}]), "AGY-Gemini"), True)
        self.assertIs(ui._composer_has_connector(_FakeBrowser(evals=[{"hasChip": False, "chipText": "@AGY-Gemini"}]), "AGY-Gemini"), False)
        self.assertIs(ui._composer_has_connector(_FakeBrowser(evals=[{"hasChip": True, "chipText": "@Docs"}]), "AGY-Gemini"), False)
        self.assertIsNone(ui._composer_has_connector(_FakeBrowser(evals=["bad"]), "AGY-Gemini"))

    def test_submit_state_normalization(self) -> None:
        br_bad = _FakeBrowser(evals=["not-a-dict"])
        self.assertEqual(
            ui._submit_state(br_bad),
            {
                "url": "",
                "composer": "",
                "generating": False,
                "canSend": False,
                "userQueryCount": None,
                "dialog": None,
                "banners": [],
            },
        )

        br_ok = _FakeBrowser(
            evals=[
                {
                    "url": "https://gemini.google.com/app/abc123",
                    "composer": "hi",
                    "generating": 1,
                    "canSend": 0,
                    "userQueryCount": True,  # bool must become None
                    "dialog": {"heading": "H"},
                    "banners": ["b1", 2],
                }
            ]
        )
        st = ui._submit_state(br_ok)
        self.assertTrue(st["generating"])
        self.assertFalse(st["canSend"])
        self.assertIsNone(st["userQueryCount"])
        self.assertEqual(st["dialog"], {"heading": "H"})
        self.assertEqual(st["banners"], ["b1", "2"])

    def test_accepted_and_prompt_still_in_composer(self) -> None:
        # Fresh chat: generating or /app/<hex> URL accepts
        self.assertTrue(ui._accepted({"generating": True}, resume_chat=False, before_composer="hi"))
        self.assertTrue(
            ui._accepted(
                {"generating": False, "url": "https://gemini.google.com/app/deadbeef"},
                resume_chat=False,
                before_composer="hi",
            )
        )
        self.assertFalse(
            ui._accepted(
                {"generating": False, "url": "https://gemini.google.com/app"},
                resume_chat=False,
                before_composer="hi",
            )
        )

        # Resumed chat with userQueryCount
        self.assertTrue(
            ui._accepted(
                {"generating": False, "userQueryCount": 3},
                resume_chat=True,
                before_composer="hi",
                before_user_queries=2,
            )
        )
        self.assertFalse(
            ui._accepted(
                {"generating": False, "userQueryCount": 2},
                resume_chat=True,
                before_composer="hi",
                before_user_queries=2,
            )
        )
        # Resumed chat fallback when before_user_queries is None
        self.assertTrue(
            ui._accepted(
                {"generating": False, "url": "https://gemini.google.com/app/abc", "composer": ""},
                resume_chat=True,
                before_composer="hi",
                before_user_queries=None,
            )
        )

        self.assertTrue(ui._prompt_still_in_composer({"composer": "hello marker world"}, "marker"))
        self.assertFalse(ui._prompt_still_in_composer({"composer": "hello world"}, "marker"))
        self.assertFalse(ui._prompt_still_in_composer({"composer": "   "}, "marker"))

    @patch("agy_gemini.browser.gemini_ui.time.sleep", return_value=None)
    def test_paste_prompt_happy_and_fallback(self, _sleep) -> None:
        br_ok = _FakeBrowser(evals=[True, True])
        ui._paste_prompt(br_ok, "line1\nline2")
        self.assertEqual(br_ok.activated, 0)
        self.assertEqual(br_ok.commands, [])

        br_fallback = _FakeBrowser(evals=[False, False])
        ui._paste_prompt(br_fallback, "line1\nline2")
        self.assertEqual(br_fallback.activated, 2)
        self.assertEqual(
            br_fallback.commands,
            [
                ("keyboard", "inserttext", "line1 line2"),
                ("keyboard", "inserttext", "line1 line2"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
