#!/usr/bin/env python3
"""prufait: compile a checklist locally, then prove it on an iOS simulator."""

import argparse
import fcntl
import html
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid


UI = {"tap", "type", "see", "gone"}
ACTIONS = sorted(UI | {"relaunch", "file"})
ASSERTIONS = {"see", "gone", "file"}


class Failed(Exception):
    """A scenario assertion or requested interaction failed."""


class Invalid(Exception):
    """Invalid input or unavailable tooling."""


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def plan(value, *, fragment=False):
    if not isinstance(value, dict) or set(value) - {"version", "title", "steps", "manual"}:
        raise Invalid("Expected a version 1 scenario with title, steps and optional manual checks")
    if type(value.get("version")) is not int or value["version"] != 1 or not nonempty(value.get("title")):
        raise Invalid("A scenario requires version 1 and a nonempty title")
    steps, manual = value.get("steps"), value.get("manual", [])
    if (not isinstance(steps, list) or not isinstance(manual, list)
            or not (steps or (fragment and manual)) or not all(map(nonempty, manual))):
        raise Invalid("Expected nonempty steps and an optional array of manual check descriptions")
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not nonempty(step.get("action")):
            raise Invalid(f"Step {i}: missing action")
        action = step["action"]
        if action not in ACTIONS:
            raise Invalid(f"Step {i}: unsupported action {action!r}")
        allowed = {"action", "caption"}
        if action in UI:
            allowed |= {"label", "identifier", "role"}
            if not any(nonempty(step.get(key)) for key in ("label", "identifier")):
                raise Invalid(f"Step {i}: {action} requires an exact label or identifier")
        if action == "tap" and "occurrence" in step:
            allowed.add("occurrence")
            if type(step["occurrence"]) is not int or step["occurrence"] < 1:
                raise Invalid(f"Step {i}: occurrence is a positive 1-based match number")
        if action == "type":
            allowed.add("text")
            if not isinstance(step.get("text"), str):
                raise Invalid(f"Step {i}: type requires text")
        if action == "file":
            allowed.add("path")
            path = step.get("path")
            if (not nonempty(path) or PurePosixPath(path).is_absolute() or path in {".", ".."}
                    or ".." in PurePosixPath(path).parts or "**" in path or "\0" in path):
                raise Invalid(f"Step {i}: file requires a container-relative path or single-level glob")
        if set(step) - allowed or any(not nonempty(v) for k, v in step.items() if k not in {"text", "occurrence"}):
            raise Invalid(f"Step {i}: invalid fields for {action}")
    if not fragment and not any(step["action"] in ASSERTIONS for step in steps):
        raise Invalid("A scenario must contain at least one assertion (see, gone or file)")
    return value


def compile_checklist(checklist, model):
    # Only the supplied checklist goes to the local model, not app files, screenshots or runtime state.
    variants = []
    for action in ACTIONS:
        select_by = ("label", "identifier") if action in UI else (None,)
        for selector in select_by:
            required = ["action"] + ([selector] if selector else [])
            possible = {"action", "caption"} | ({"label", "identifier", "role"} if selector else set())
            if action in {"type", "file"}:
                field = "text" if action == "type" else "path"
                required.append(field)
                possible.add(field)
            fields = {field: {"type": "string"} for field in sorted(possible)}
            fields["action"]["enum"] = [action]
            variants.append({"type": "object", "properties": fields, "required": required,
                             "additionalProperties": False})
    schema = {
        "type": "object", "additionalProperties": False, "required": ["version", "title", "steps", "manual"],
        "properties": {
            "version": {"type": "integer", "enum": [1]}, "title": {"type": "string"},
            "steps": {"type": "array", "maxItems": 1, "items": {"anyOf": variants}},
            "manual": {"type": "array", "maxItems": 1, "items": {"type": "string"}},
        },
    }
    instructions = (
        'Translate exactly one line of an iOS simulator checklist. Return one step or one manual check, not both. '
        'The app starts already launched. "Tap" is tap. "Check visible" is see. "Check absent" is gone. '
        'Only typing into an input uses type, with both label and text. Use exact visible labels, or explicit '
        'accessibility identifiers. Do not invent labels, actions, paths, or outcomes. Role is optional. '
        'Use relaunch to reopen the app. Use file only for a provided relative app container path or glob. '
        'Put checks explicitly marked manual, hardware-only, or impossible to express into manual. '
        'Do not convert a manual check into a simulator assertion. Omit irrelevant fields.\n\n'
        'Checklist:\n'
    )
    request = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps({"model": model, "prompt": instructions + checklist, "format": schema,
                         "stream": False, "options": {"temperature": 0}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=180) as response:
        result = plan(json.loads(json.load(response)["response"]), fragment=True)
    steps, manual = result["steps"], result.get("manual", [])
    if len(steps) + len(manual) != 1 or any(
        value not in checklist for step in steps for key, value in step.items()
        if key in {"label", "identifier", "path", "text"}
    ):
        raise Invalid(f"Could not translate one literal step from {checklist!r}. Quote the exact label or use Manual:")
    return steps, [checklist] if manual else []


def parse_checklist(checklist, model):
    title, steps, manual = "iOS simulator checklist", [], []
    for raw in checklist.splitlines():
        line = re.sub(r"^\s*(?:\d+[.)]\s+|[-*]\s+)?", "", raw).strip()
        if not line:
            continue
        if line.startswith("# ") and not (steps or manual):
            title = line[2:].strip()
            continue
        note = re.match(r"Manual(?:ly\b\s*|:\s*)", line, re.IGNORECASE)
        if note:
            manual.append(line[note.end():].strip())
            continue
        if re.match(r"On (?:a |an )?(?:real|physical|supported) (?:device|iPhone|iPad)\b", line, re.IGNORECASE):
            manual.append(line)
            continue
        # Exact quoted selectors are literal, not guesses for a model to reorder or rewrite.
        clause = line.removesuffix(".").strip().translate(str.maketrans("“”", '""'))
        phrase = r'(?:"([^"]+)"|`([^`]+)`)'
        tap = re.fullmatch(r'(?:Tap|Press|Choose) (?:the )?' + phrase + r'(?: button)?', clause, re.IGNORECASE)
        numbered_tap = re.fullmatch(r'Tap match ([1-9]\d*) of ' + phrase, clause, re.IGNORECASE)
        see = re.fullmatch(r'(?:Check|Verify|Make sure) that (?:the )?' + phrase
                           + r'(?: label| button| text)? (is visible|appears|is not visible|is gone|is absent)',
                           clause, re.IGNORECASE)
        file = re.fullmatch(r'(?:Check|Verify) that a new file exists at ' + phrase, clause, re.IGNORECASE)
        if tap:
            steps.append({"action": "tap", "label": tap[1] or tap[2]})
        elif numbered_tap:
            steps.append({"action": "tap", "label": numbered_tap[2] or numbered_tap[3],
                          "occurrence": int(numbered_tap[1])})
        elif see:
            steps.append({"action": "see" if see[3].lower() in {"is visible", "appears"} else "gone",
                          "label": see[1] or see[2]})
        elif file:
            steps.append({"action": "file", "path": file[1] or file[2]})
        elif clause.lower() in {"relaunch", "relaunch the app", "reopen the app"}:
            steps.append({"action": "relaunch"})
        else:
            translated, notes = compile_checklist(line, model)
            steps.extend(translated)
            manual.extend(notes)
    return plan({"version": 1, "title": title, "steps": steps, "manual": manual})


def command(*args, timeout=60):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise Invalid(f"{args[0]} {args[1]} failed ({result.returncode}): {detail[-1500:]}")
    return result.stdout


def sim(udid, *args):
    return command("xcrun", "simctl", args[0], udid, *args[1:])


def mcp(udid, action, *, timeout, **kwargs):
    # XcodeBuildMCP reports its own errors to Sentry unless this is "true". A run should send
    # nothing anywhere, so it is switched off here unless the person has set it either way.
    env = {"XCODEBUILDMCP_SENTRY_DISABLED": "true", **os.environ}
    result = subprocess.run(
        ("xcodebuildmcp", "ui-automation", action, "--json", json.dumps({"simulatorId": udid, **kwargs}),
         "--output", "json"), text=True, capture_output=True, timeout=timeout, env=env,
    )
    try:
        envelope = json.loads(result.stdout)
    except ValueError as error:
        raise Invalid(f"{action}: {result.stderr.strip() or str(error)}") from error
    if result.returncode or envelope.get("didError") or envelope.get("data", {}).get("summary", {}).get("status") != "SUCCEEDED":
        message = envelope.get("error") or envelope.get("data", {}).get("summary") or result.stderr.strip()
        raise Invalid(f"{action}: {message}")
    return envelope["data"]


def matches(capture, step):
    rows = capture["targets"]
    if step["action"] not in {"tap", "type"}:
        rows = rows + (capture.get("text") or [])
    candidates = {}
    for row in rows:
        ref, affordance, role, label, _, identifier = re.split(r"(?<!\\)\|", row, maxsplit=5)
        label, identifier = (item.replace(r"\|", "|").replace(r"\\", "\\") for item in (label, identifier))
        if step["action"] == "tap" and "tap" not in affordance.split(","):
            continue
        if (("label" not in step or label == step["label"])
                and ("identifier" not in step or identifier == step["identifier"])
                and ("role" not in step or role == step["role"])):
            candidates[ref] = row
    return candidates


def describe(step):
    return step.get("caption") or " ".join(filter(None, (step["action"].capitalize(),
                        step.get("label") or step.get("identifier") or step.get("path"))))


def find_files(container, pattern):
    files = {}
    for path in container.glob(pattern):
        resolved = path.resolve()
        if not resolved.is_relative_to(container) or not resolved.is_file():
            continue
        stat = resolved.stat()
        files[path.relative_to(container).as_posix()] = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return files


def execute(step, udid, bundle, container, before, evidence, wait):
    action = step["action"]
    if action == "relaunch":
        command("xcrun", "simctl", "launch", "--terminate-running-process", udid, bundle)
        return "Relaunched the installed app"
    deadline = time.monotonic() + wait
    while True:
        if action == "file":
            files = find_files(container, step["path"])
            new = {name: stat[2] for name, stat in files.items() if before.get(name) != stat and stat[2] > 0}
            if len(new) > 1:
                raise Failed(f"File assertion matched multiple new or modified files: {', '.join(new)}")
            if new:
                name, size = next(iter(new.items()))
                return f"{name} ({size:,} bytes, created or modified in this run)"
            failure = f"No new or modified nonempty app file matched {step['path']!r}"
        else:
            capture = mcp(udid, "snapshot-ui", timeout=max(30, wait))["capture"]
            evidence.write_text(json.dumps(capture, ensure_ascii=False, indent=2) + "\n")
            refs = matches(capture, step)
            selector = step.get("label") or step["identifier"]
            if action == "gone" and not refs and (capture["targets"] or capture.get("text")):
                return f"Not on screen: {selector}"
            if action == "see" and refs:
                return f"Observed: {selector}"
            occurrence = step.get("occurrence")
            if action in {"tap", "type"} and len(refs) >= (occurrence or 1):
                if len(refs) > 1 and occurrence is None:
                    raise Failed(f"Ambiguous target {selector!r}; add a role or identifier, or an explicit tap occurrence")
                ref = list(refs)[(occurrence or 1) - 1]
                args = {"elementRef": ref}
                if action == "type":
                    args.update(text=step["text"], replaceExisting=True)
                else:
                    # A bare tap is too short for an app that is busy drawing: on a WebGL app it
                    # landed 0 times in 6, and 6 in 6 with this delay (2026-11-30, iOS 27.2).
                    args["postDelay"] = 0.2
                mcp(udid, "tap" if action == "tap" else "type-text", timeout=max(30, wait), **args)
                suffix = f" (match {occurrence} of {len(refs)})" if occurrence else ""
                return f"{'Tapped' if action == 'tap' else 'Entered text in'}: {selector}{suffix}"
            expected = f"match {occurrence} of {selector}" if occurrence else selector
            failure = f"{'Still on screen' if action == 'gone' else 'Not found on screen'}: {expected}"
        if time.monotonic() >= deadline:
            raise Failed(failure)
        time.sleep(0.25)


def timestamp(seconds):
    ms = max(0, round(seconds * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}"


def start_recording(udid, path):
    proc = subprocess.Popen(("xcrun", "simctl", "io", udid, "recordVideo", "--codec=h264", str(path)),
                            stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, bufsize=0)
    diagnostic = bytearray()
    end = time.monotonic() + 15
    try:
        while time.monotonic() < end:
            if not select.select([proc.stderr], [], [], max(0, end - time.monotonic()))[0]:
                break
            line = proc.stderr.readline()
            if b"Recording started" in line:
                return proc, time.monotonic()
            if not line:
                break
            diagnostic.extend(line)
    except BaseException:
        finish_recording(proc)
        raise
    finish_recording(proc)
    raise Invalid(f"Simulator recording did not start: {diagnostic.decode(errors='replace').strip()}")


def finish_recording(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
    try:
        _, error = proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise Invalid("Simulator did not finalize the video in 15 seconds")
    if proc.returncode not in (0, -signal.SIGINT, 130):
        raise Invalid(f"Simulator recording failed: {error.decode(errors='replace').strip()}")


def caption_video(out, report):
    rows = report["steps"]
    if not rows:
        return
    cues = []
    for i, row in enumerate(rows):
        end = rows[i + 1]["start"] if i + 1 < len(rows) else row["end"]
        headline = " ".join(row["title"].split()).replace("-->", "→")
        cues.append(f"{timestamp(row['start'])} --> {timestamp(end)}\n"
                    f"{row['number']}. {html.escape(headline)} [{row['status']}]")
    (out / "captions.vtt").write_text("WEBVTT\n\n" + "\n\n".join(cues) + "\n")
    command("ffmpeg", "-v", "error", "-i", str(out / "screen.mov"), "-i", str(out / "captions.vtt"),
            "-map", "0:v:0", "-map", "1:0", "-c:v", "copy", "-c:s", "mov_text", "-metadata:s:s:0",
            "language=eng", "-movflags", "+faststart", str(out / "replay.mp4"))
    report["video"] = "replay.mp4"


def write_report(out, report):
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    escape = html.escape
    title = escape(report["title"])
    status = escape(report["status"])
    build = " ".join(f"{report[key]}" for key in ("version", "build") if report.get(key))
    target = f'{report["bundle"]} ({build})' if build else report["bundle"]
    video = f'<p><a href="{report["video"]}">Download captioned recording</a></p>' if "video" in report else ""
    screen = "replay.mp4" if "video" in report else "screen.mov"
    if (out / screen).exists():
        video = (f'<video controls playsinline preload="metadata" width="360" src="{screen}">'
                 '<track kind="captions" src="captions.vtt" srclang="en" default></video>' + video)
    rows = []
    for step in report["steps"]:
        links = " ".join(f'<a href="{step[key]}">{key}</a>' for key in ("screenshot", "snapshot") if key in step)
        rows.append(f"<li><strong>{escape(step['status'])}: {escape(step['title'])}</strong> "
                    f"{escape(step.get('detail', ''))} {links}</li>")
    manual = "".join(f"<li>{escape(check)}</li>" for check in report["manual"])
    error = f"<p>{escape(report['error'])}</p>" if "error" in report else ""
    (out / "index.html").write_text(f'<!doctype html><html lang="en"><meta charset="utf-8">'
                                  f'<meta name="viewport" content="width=device-width">'
                                  f'<title>{title} | prufait</title><h1>{title}</h1><p><b>{status}</b> '
                                  f'· {escape(target)} · {escape(report["simulator"])}</p>{error}{video}'
                                  f'<ol>{"".join(rows)}</ol>' + (f'<h2>Not run: manual checks</h2><ul>{manual}</ul>' if manual else "")
                                  + '<p><a href="report.json">JSON report</a></p></html>\n')


def bundle_for(args):
    if args.app:
        with (args.app / "Info.plist").open("rb") as file:
            info = plistlib.load(file)
        if "iPhoneSimulator" not in info.get("CFBundleSupportedPlatforms", []):
            raise Invalid("--app must be built for iOS Simulator, not a physical device")
        bundle = info.get("CFBundleIdentifier")
    else:
        bundle = args.bundle
    if not isinstance(bundle, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]+", bundle):
        raise Invalid("Supply a valid app bundle identifier")
    return bundle


def run(args, scenario):
    udid = str(uuid.UUID(args.simulator)).upper()
    bundle = bundle_for(args)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    report = {"title": scenario["title"], "simulator": udid, "bundle": bundle, "status": "ERROR",
              "steps": [], "manual": scenario.get("manual", [])}
    common_errors = (Invalid, OSError, ValueError, KeyError, subprocess.SubprocessError)
    try:
        with (Path(tempfile.gettempdir()) / f"prufait-{udid}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Invalid("Another prufait run is using this simulator") from error
            run_on_sim(args, scenario, out, report)
    except common_errors as error:
        report.update(status="ERROR", error=str(error))
    except KeyboardInterrupt:
        report.update(status="ERROR", error="Run interrupted")
    write_report(out, report)
    print(f"{report['status']}: {out / 'index.html'}")
    return {"PASS": 0, "FAIL": 1, "ERROR": 2}[report["status"]]


def run_on_sim(args, scenario, out, report):
    udid, bundle = report["simulator"], report["bundle"]
    if not args.no_video:
        command("ffmpeg", "-version")
    sim(udid, "bootstatus", "-b")
    if args.app:
        sim(udid, "install", str(args.app.resolve()))
    app = Path(sim(udid, "get_app_container", bundle, "app").strip())
    with (app / "Info.plist").open("rb") as file:
        info = plistlib.load(file)
    report.update(version=info.get("CFBundleShortVersionString"), build=info.get("CFBundleVersion"))
    container = Path(sim(udid, "get_app_container", bundle, "data").strip()).resolve(strict=True)
    before = {step["path"]: find_files(container, step["path"]) for step in scenario["steps"] if step["action"] == "file"}
    (out / "plan.json").write_text(json.dumps(scenario, ensure_ascii=False, indent=2) + "\n")
    recorder, started = (None, time.monotonic()) if args.no_video else start_recording(udid, out / "screen.mov")
    try:
        command("xcrun", "simctl", "launch", "--terminate-running-process", udid, bundle)
        report["status"] = "PASS"
        for index, step in enumerate(scenario["steps"], 1):
            row = {"number": index, "title": describe(step), "status": "PASS", "start": time.monotonic() - started}
            report["steps"].append(row)
            json_name, image_name = f"{index:02d}-ui.json", f"{index:02d}.png"
            try:
                row["detail"] = execute(step, udid, bundle, container, before.get(step.get("path"), {}),
                                        out / json_name, args.wait)
            except Failed as error:
                report["status"] = row["status"] = "FAIL"
                row["detail"] = str(error)
            except BaseException as error:
                row.update(status="ERROR", detail=str(error))
                raise
            finally:
                if (out / json_name).exists():
                    row["snapshot"] = json_name
                try:
                    sim(udid, "io", "screenshot", str(out / image_name))
                    row["screenshot"] = image_name
                except (Invalid, OSError, subprocess.SubprocessError) as error:
                    row["screenshot_error"] = str(error)
                    if row["status"] == "PASS":
                        row.update(status="ERROR", detail=str(error))
                        raise
                finally:
                    row["end"] = time.monotonic() - started
            print(f"{row['status']} {index}. {row['title']}: {row['detail']}", flush=True)
            if row["status"] != "PASS":
                break
    finally:
        if recorder:
            finish_recording(recorder)
            caption_video(out, report)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="prufait", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    compile_cmd = commands.add_parser("compile", help="Translate a UTF-8 checklist into a reviewable JSON plan")
    compile_cmd.add_argument("checklist", help="Checklist file, or - for stdin")
    compile_cmd.add_argument("--model", default="phi4", help="Local Ollama model (default: phi4)")
    compile_cmd.add_argument("-o", "--out", type=Path, help="Write a new plan file instead of stdout")
    check = commands.add_parser("check", help="Validate a plan offline and print its JSON")
    check.add_argument("plan", type=Path)
    replay = commands.add_parser("run", help="Run plan against one explicit iOS simulator UUID")
    replay.add_argument("plan", type=Path)
    replay.add_argument("--simulator", required=True, help="Test simulator UUID (never a real device)")
    target = replay.add_mutually_exclusive_group(required=True)
    target.add_argument("--app", type=Path, help="Install and run this simulator .app")
    target.add_argument("--bundle", help="Run an already-installed bundle ID")
    replay.add_argument("--out", required=True, type=Path, help="New run directory for evidence")
    replay.add_argument("--wait", type=int, default=8, choices=range(1, 61), metavar="SECONDS",
                        help="Per-step wait for the expected state (1-60; default 8)")
    replay.add_argument("--no-video", action="store_true", help="Save screenshots and results but skip video")
    args = parser.parse_args(argv)
    try:
        if args.command == "compile":
            text = sys.stdin.read() if args.checklist == "-" else Path(args.checklist).read_text()
            if not nonempty(text):
                raise Invalid("The checklist is empty")
            scenario = parse_checklist(text, args.model)
        else:
            scenario = plan(json.loads(args.plan.read_text()))
        if args.command == "run":
            return run(args, scenario)
        output = json.dumps(scenario, ensure_ascii=False, indent=2) + "\n"
        if args.command == "compile" and args.out:
            with args.out.open("x") as file:
                file.write(output)
            print(args.out)
        else:
            print(output, end="")
    except (Invalid, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"prufait: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
