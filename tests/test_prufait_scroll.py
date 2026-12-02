import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "prufait.py"
spec = importlib.util.spec_from_file_location("prufait", CLI)
prufait = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prufait)

CONTROLS = "e2|swipe|scroll-view|||controls.scroll"
STAGE = "e1|swipe|scroll-view|||"


def screen(name, *labels, scroll=(CONTROLS,)):
    """One look at the simulator: its buttons and the areas that scroll."""
    return {"screenHash": name, "targets": [f"e{n}|tap|button|{label}||" for n, label in enumerate(labels, 10)],
            "text": [], "scroll": list(scroll)}


class ScrollStepTests(unittest.TestCase):
    def scroll(self, step, screens, positions=None):
        """Runs one scroll step against a stand-in simulator whose screen is `screens[position]`."""
        state = {"at": 0, "swipes": []}

        def helper(udid, action, *, timeout, **arguments):
            if action == "swipe":
                state["swipes"].append((arguments["withinElementRef"], arguments["direction"]))
                move = 1 if arguments["direction"] == "up" else -1
                state["at"] = min(max(state["at"] + move, 0), len(screens) - 1)
                return {}
            return {"capture": screens[state["at"]]}

        with tempfile.TemporaryDirectory() as directory, patch.object(prufait, "mcp", helper):
            evidence = Path(directory) / "01-ui.json"
            if positions is not None:
                state["at"] = positions
            result = prufait.execute({"action": "scroll", **step}, "UDID", "app", None, {}, evidence, 1)
            return result, state["swipes"], json.loads(evidence.read_text())

    def test_swipes_the_one_scrolling_area_until_the_control_is_on_screen(self):
        screens = [screen("top", "Standing"), screen("middle", "Walking"), screen("bottom", "Contour")]
        result, swipes, evidence = self.scroll({"label": "Contour"}, screens)
        self.assertEqual(result, "Scrolled to: Contour (2 swipes)")
        self.assertEqual(swipes, [("e2", "up"), ("e2", "up")])
        self.assertEqual(evidence["screenHash"], "bottom", "the saved UI tree is not the one the control was found on")

    def test_does_not_swipe_when_the_control_is_already_on_screen(self):
        result, swipes, _ = self.scroll({"label": "Standing"}, [screen("top", "Standing")])
        self.assertEqual(result, "Already on screen: Standing")
        self.assertEqual(swipes, [])

    def test_comes_back_up_when_the_control_is_above(self):
        screens = [screen("top", "Standing"), screen("middle", "Walking"), screen("bottom", "Contour")]
        result, swipes, _ = self.scroll({"label": "Standing"}, screens, positions=1)
        self.assertEqual(result, "Scrolled to: Standing (4 swipes)")
        # Down to the end, one more that changes nothing, then back up twice.
        self.assertEqual([direction for _, direction in swipes], ["up", "up", "down", "down"])

    def test_fails_rather_than_guessing_between_two_scrolling_areas(self):
        screens = [screen("top", "Standing", scroll=(STAGE, CONTROLS)), screen("bottom", "Contour", scroll=(STAGE, CONTROLS))]
        with self.assertRaises(prufait.Failed) as failure:
            self.scroll({"label": "Contour"}, screens)
        self.assertIn("controls.scroll", str(failure.exception))
        result, swipes, _ = self.scroll({"label": "Contour", "within": "controls.scroll"}, screens)
        self.assertEqual((result, swipes), ("Scrolled to: Contour (1 swipe)", [("e2", "up")]))

    def test_fails_when_the_control_is_nowhere_or_nothing_scrolls(self):
        with self.assertRaises(prufait.Failed) as missing:
            self.scroll({"label": "Contour"}, [screen("top", "Standing"), screen("bottom", "Walking")])
        self.assertIn("Not found after scrolling: Contour", str(missing.exception))
        with self.assertRaises(prufait.Failed) as fixed:
            self.scroll({"label": "Contour"}, [screen("only", "Standing", scroll=())])
        self.assertIn("Nothing on screen scrolls", str(fixed.exception))
        with self.assertRaises(prufait.Failed) as unknown:
            self.scroll({"label": "Contour", "within": "sidebar"}, [screen("only", "Standing")])
        self.assertIn("'sidebar'", str(unknown.exception))


class ScrollGrammarTests(unittest.TestCase):
    def compile(self, checklist):
        return subprocess.run([sys.executable, str(CLI), "compile", "-", "--no-model"], input=checklist,
                              capture_output=True, text=True)

    def test_scroll_lines_compile_without_a_model(self):
        result = self.compile('1. Scroll to "Contour".\n2. Scroll to the "Lens" in "controls.scroll".\n'
                              '3. Check that "Lens" is visible.\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["steps"][:2], [
            {"action": "scroll", "label": "Contour"},
            {"action": "scroll", "label": "Lens", "within": "controls.scroll"},
        ])

    def test_scrolling_alone_proves_nothing(self):
        result = self.compile('1. Scroll to "Contour".\n')
        self.assertEqual(result.returncode, 2)
        self.assertIn("assertion", result.stderr)


if __name__ == "__main__":
    unittest.main()
