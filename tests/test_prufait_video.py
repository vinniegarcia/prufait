import importlib.util
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid


spec = importlib.util.spec_from_file_location(
    "prufait", Path(__file__).resolve().parents[1] / "prufait.py"
)
prufait = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prufait)
MOVIE = struct.pack(
    ">I4sI4sI4s5II4sI4sI4s5I", 8, b"mdat", 80, b"moov", 28, b"mvhd", 0, 0, 0, 1000, 12000,
    44, b"trak", 36, b"mdia", 28, b"mdhd", 0, 0, 0, 1000, 9000,
)


@unittest.skipUnless(sys.platform == "darwin", "Simulator replay runs on macOS")
class VideoEvidenceTests(unittest.TestCase):
    def run_proof(self, *, ffmpeg="missing", no_video=False, outcome="PASS", recording_error=None,
                  write_recording=True):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        out = root / "proof"
        with (root / "Info.plist").open("wb") as file:
            plistlib.dump({"CFBundleShortVersionString": "1.0", "CFBundleVersion": "1"}, file)
        args = SimpleNamespace(simulator=str(uuid.uuid4()), app=None, bundle="test.prufait.app",
                               out=out, no_video=no_video, wait=1)
        scenario = {"version": 1, "title": "Proof", "steps": [{"action": "see", "label": "Saved",
                    "caption": "Saved </script> & ready"}]}

        def sim(_udid, action, *values):
            if action == "get_app_container":
                return str(root)
            if action == "io":
                self.assertEqual(values[0], "screenshot")
                Path(values[1]).write_bytes(b"screenshot")

        def start(_udid, path):
            if write_recording:
                path.write_bytes(MOVIE)
            return object(), prufait.time.monotonic()

        def execute(_step, _udid, _bundle, _container, _before, evidence, _wait):
            evidence.write_text("{}")
            if outcome == "FAIL":
                raise prufait.Failed("Expected screen not found")
            if outcome == "ERROR":
                raise prufait.Invalid("UI tool failed")
            return "Observed: Saved"

        def run_command(command, **_kwargs):
            if command[0] == "ffmpeg":
                self.assertNotIn("-version", command)
                self.assertEqual(Path(command[command.index("-i") + 1]), out / "screen.mov")
                self.assertTrue((out / "captions.vtt").is_file())
                if ffmpeg == "missing":
                    raise FileNotFoundError("ffmpeg is not on PATH")
                Path(command[-1]).write_bytes(b"mp4 output")
                if ffmpeg == "broken":
                    return subprocess.CompletedProcess(command, 1, "", "Bad <codec>")
            else:
                self.assertEqual(command[:3], ("xcrun", "simctl", "launch"))
            return subprocess.CompletedProcess(command, 0, "", "")

        with (patch.object(prufait, "sim", side_effect=sim),
              patch.object(prufait, "start_recording", side_effect=start) as start_mock,
              patch.object(prufait, "finish_recording", side_effect=recording_error) as finish_mock,
              patch.object(prufait, "execute", side_effect=execute),
              patch.object(prufait.subprocess, "run", side_effect=run_command) as commands,
              patch("builtins.print")):
            result = prufait.run(args, scenario)
        if no_video:
            start_mock.assert_not_called()
            finish_mock.assert_not_called()
        else:
            start_mock.assert_called_once()
            finish_mock.assert_called_once()
        self.assertEqual([call.args[0][0] for call in commands.call_args_list],
                         ["xcrun"] + (["ffmpeg"] if not no_video and not recording_error and write_recording else []))
        self.assertTrue((out / "plan.json").is_file())
        self.assertTrue((out / "01.png").is_file())
        self.assertTrue((out / "01-ui.json").is_file())
        return result, out, json.loads((out / "report.json").read_text()), (out / "index.html").read_text()

    def test_missing_ffmpeg_preserves_each_result_and_raw_captioned_playback(self):
        for code, status in enumerate(("PASS", "FAIL", "ERROR")):
            with self.subTest(status=status):
                result, out, report, page = self.run_proof(outcome=status)
                self.assertEqual((result, report["status"]), (code, status))
                self.assertIn(f"<b>{status}</b>", page)
                if status == "ERROR":
                    self.assertEqual(report["error"], "UI tool failed")
                self.assertEqual(report["video"], "screen.mov")
                self.assertEqual(report["captions"], "captions.vtt")
                self.assertIn("Install FFmpeg", report["video_warning"])
                self.assertIn("Install FFmpeg", page)
                self.assertEqual((out / "screen.mov").read_bytes(), MOVIE)
                self.assertIn(f"Saved &lt;/script&gt; &amp; ready [{status}]", (out / "captions.vtt").read_text())
                self.assertFalse((out / "replay.mp4").exists())
                self.assertIn('src="screen.mov"', page)
                self.assertIn('src="captions.vtt"', page)
                self.assertIn('href="screen.mov"', page)
                self.assertIn('href="captions.vtt"', page)
                self.assertIn('location.protocol === "file:"', page)
                self.assertIn('URL.createObjectURL(new Blob(["WEBVTT', page)

    def test_broken_mux_leaves_no_partial_mp4_and_preserves_recording(self):
        result, out, report, page = self.run_proof(ffmpeg="broken", outcome="FAIL")
        self.assertEqual((result, report["status"]), (1, "FAIL"))
        self.assertEqual(report["steps"][0]["detail"], "Expected screen not found")
        self.assertIn("Bad <codec>", report["video_warning"])
        self.assertIn("Bad &lt;codec&gt;", page)
        self.assertNotIn("Bad <codec>", page)
        self.assertEqual((out / "screen.mov").read_bytes(), MOVIE)
        self.assertTrue((out / "captions.vtt").is_file())
        self.assertEqual(list(out.rglob("*.mp4")), [])

    def test_successful_mux_publishes_mp4_alongside_source_files(self):
        result, out, report, page = self.run_proof(ffmpeg="working")
        self.assertEqual((result, report["status"]), (0, "PASS"))
        self.assertEqual(report["video"], "replay.mp4")
        self.assertNotIn("video_warning", report)
        self.assertIn('src="replay.mp4"', page)
        self.assertIn('href="replay.mp4"', page)
        self.assertTrue((out / "screen.mov").is_file())
        self.assertTrue((out / "captions.vtt").is_file())
        self.assertEqual((out / "replay.mp4").read_bytes(), b"mp4 output")

    def test_no_video_skips_both_recording_and_packaging(self):
        result, out, report, page = self.run_proof(no_video=True)
        self.assertEqual((result, report["status"]), (0, "PASS"))
        for key in ("video", "captions", "video_warning"):
            self.assertNotIn(key, report)
        for filename in ("screen.mov", "captions.vtt", "replay.mp4"):
            self.assertFalse((out / filename).exists())
        self.assertNotIn("<video", page)

    def test_recording_failure_is_an_error_on_its_own_but_does_not_hide_a_primary_failure(self):
        for outcome, code, status in (("PASS", 2, "ERROR"), ("FAIL", 1, "FAIL"), ("ERROR", 2, "ERROR")):
            with self.subTest(outcome=outcome):
                result, _, report, page = self.run_proof(outcome=outcome,
                    recording_error=prufait.Invalid("Simulator could not finalize recording"))
                self.assertEqual((result, report["status"]), (code, status))
                self.assertIn("Simulator could not finalize recording", page)
                if outcome == "PASS":
                    self.assertEqual(report["error"], "Simulator could not finalize recording")
                else:
                    self.assertIn("Simulator could not finalize recording", report["video_warning"])
                    if outcome == "ERROR":
                        self.assertEqual(report["error"], "UI tool failed")

    def test_recorder_producing_no_movie_is_a_tooling_error(self):
        result, _, report, _ = self.run_proof(write_recording=False)
        self.assertEqual((result, report["status"]), (2, "ERROR"))
        self.assertEqual(report["error"], "Simulator did not produce a recording")


class CaptionTimingTests(unittest.TestCase):
    def test_slow_wall_clock_cues_fit_the_raw_movie_without_ffmpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            (out / "screen.mov").write_bytes(MOVIE)
            report = {"steps": [
                {"number": 1, "start": 0, "end": 10, "title": "Save", "status": "PASS"},
                {"number": 2, "start": 10, "end": 12, "title": "Check Saved", "status": "PASS"},
            ]}
            with patch.object(prufait, "command", side_effect=FileNotFoundError("ffmpeg")):
                prufait.caption_video(out, report)
            self.assertIn("00:00:07.500 --> 00:00:09.000\n2. Check Saved [PASS]",
                          (out / "captions.vtt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
