#!/usr/bin/env python3
"""prufait: compile a checklist, then prove it on a local iOS simulator."""

import argparse
import html
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

__version__ = "0.1.0"


UI = {"tap", "type", "see", "gone", "scroll"}
ACTIONS = sorted(UI | {"relaunch", "file"})
ASSERTIONS = {"see", "gone", "file"}
# Swipes each way before a scroll step gives up.
SCROLL_LIMIT = 12
MODELS = {"ollama": "phi4", "anthropic": "claude-haiku-4-5-20251001", "openai": "gpt-4o-mini"}
COMPILER_FIELDS = ("label", "identifier", "role", "path", "text")
COMPILER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", *COMPILER_FIELDS],
    "properties": {
        "action": {"type": "string", "enum": [*ACTIONS, "manual"]},
        **{field: {"type": ["string", "null"]} for field in COMPILER_FIELDS},
    },
}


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
        if action == "scroll":
            allowed.add("within")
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


def loopback_host(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class NoCompilerRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def compiler_json(url, headers, payload, provider):
    # Do not follow redirects with a checklist line or forward credentials to a different endpoint.
    handlers = [NoCompilerRedirect()]
    if loopback_host(urllib.parse.urlsplit(url).hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=180) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        raise Invalid(f"{provider} compiler returned HTTP {error.code}. Check the endpoint, key and model.") from None
    except OSError:
        raise Invalid(f"Could not reach the {provider} compiler. Check the endpoint and try again.") from None
    except ValueError:
        raise Invalid(f"{provider} returned an invalid compiler response.") from None


def compiler_output(text, provider):
    invalid = f"{provider} did not return a JSON object for the checklist line."
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        raise Invalid(invalid) from None
    if not isinstance(result, dict):
        raise Invalid(invalid)
    return result


def compile_ollama(prompt, model):
    response = compiler_json("http://127.0.0.1:11434/api/generate", {}, {
        "model": model, "prompt": prompt, "format": COMPILER_SCHEMA,
        "stream": False, "options": {"temperature": 0},
    }, "Ollama")
    if not isinstance(response, dict) or response.get("done_reason") == "length":
        raise Invalid("Ollama did not finish compiling the checklist line.")
    return compiler_output(response.get("response"), "Ollama")


def compile_anthropic(prompt, model):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key or not re.fullmatch(r"[!-~]+", key):
        raise Invalid("Set a valid ANTHROPIC_API_KEY to use the Claude compiler.")
    response = compiler_json("https://api.anthropic.com/v1/messages",
                             {"x-api-key": key, "anthropic-version": "2026-10-21"}, {
        "model": model, "max_tokens": 1024,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {"format": {"type": "json_schema", "schema": COMPILER_SCHEMA}},
    }, "Claude")
    malformed = "Claude returned a malformed compiler response."
    if not isinstance(response, dict):
        raise Invalid(malformed)
    reason = response.get("stop_reason")
    if reason == "refusal":
        raise Invalid("Claude refused to compile the checklist line.")
    if reason in ("max_tokens", "model_context_window_exceeded"):
        raise Invalid("Claude did not finish compiling the checklist line.")
    content = response.get("content")
    if reason != "end_turn" or not isinstance(content, list):
        raise Invalid(malformed)
    text = []
    for block in content:
        if not isinstance(block, dict):
            raise Invalid(malformed)
        if block.get("type") in ("thinking", "redacted_thinking"):
            continue
        if block.get("type") != "text" or not isinstance(block.get("text"), str):
            raise Invalid(malformed)
        text.append(block["text"])
    if len(text) != 1:
        raise Invalid(malformed)
    return compiler_output(text[0], "Claude")


def compile_openai(prompt, model):
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
    invalid_base = "OPENAI_BASE_URL must be an HTTP(S) base URL without credentials, query or fragment."
    if re.search(r"[^!-~]|[\\?#]", base):
        raise Invalid(invalid_base)
    try:
        parts = urllib.parse.urlsplit(base)
        port = parts.port
    except ValueError:
        raise Invalid(invalid_base) from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or port == 0 or not re.fullmatch(r"(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*", parts.path)):
        raise Invalid(invalid_base)
    local = loopback_host(parts.hostname)
    key = os.environ.get("OPENAI_API_KEY", "")
    if not local and parts.scheme != "https":
        raise Invalid("OPENAI_BASE_URL must use HTTPS for a non-loopback server.")
    if not key and not local:
        raise Invalid("Set OPENAI_API_KEY to use a non-loopback OpenAI endpoint.")
    if re.search(r"[^!-~]", key):
        raise Invalid("OPENAI_API_KEY must not contain whitespace or control characters.")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/chat/completions", "", ""))
    response = compiler_json(url, headers, {
        "model": model, "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "prufait_action", "strict": True, "schema": COMPILER_SCHEMA,
        }},
    }, "OpenAI")
    malformed = "OpenAI returned an invalid chat completion response."
    choices = response.get("choices") if isinstance(response, dict) else None
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise Invalid(malformed)
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise Invalid(malformed)
    if message.get("refusal"):
        raise Invalid("OpenAI refused to compile the checklist line.")
    if choice.get("finish_reason") != "stop":
        raise Invalid("OpenAI did not finish compiling the checklist line.")
    return compiler_output(message.get("content"), "OpenAI")


def compile_line(line, provider, model):
    instructions = (
        'Translate exactly one line of an iOS simulator checklist into one action. '
        'The app starts already launched. "Tap" is tap. "Check visible" is see. "Check absent" is gone. '
        'Only typing into an input uses type, with a label or identifier and the exact text. '
        'Use exact visible labels or explicit accessibility identifiers. Do not invent labels, '
        'identifiers, paths, text, or outcomes. Role is optional. '
        'Use relaunch to reopen the app. Use file only for a provided relative app container path or glob. '
        'Use scroll to bring a named control into view. '
        'Use manual for manual or hardware-only checks or wording that cannot be expressed as an action. '
        'Set every unused field to null.\n\nChecklist line:\n'
    )
    compile_with = {"ollama": compile_ollama, "anthropic": compile_anthropic, "openai": compile_openai}[provider]
    result = compile_with(instructions + line, model)
    if (set(result) != set(COMPILER_SCHEMA["required"])
            or result["action"] not in (*ACTIONS, "manual")
            or any(result[field] is not None and not isinstance(result[field], str) for field in COMPILER_FIELDS)):
        raise Invalid("Compiler output does not match the action schema.")
    step = {key: value for key, value in result.items() if value is not None}
    if step == {"action": "manual"}:
        return None
    if any(step[key] not in line for key in ("label", "identifier", "path", "text") if key in step):
        raise Invalid("Could not translate a literal step. Quote the exact label or use Manual:")
    plan({"version": 1, "title": "Checklist line", "steps": [step]}, fragment=True)
    return step


def parse_checklist(checklist, provider, model=None):
    title, steps, manual = "iOS simulator checklist", [], []
    for line_number, raw in enumerate(checklist.splitlines(), 1):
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
        raw_clause = line.removesuffix(".").strip()
        clause = raw_clause.translate(str.maketrans("“”", '""'))
        phrase = r'(?:"([^"]+)"|`([^`]+)`)'
        tap = re.fullmatch(r'(?:Tap|Press|Choose) (?:the )?' + phrase + r'(?: button)?', clause, re.IGNORECASE)
        numbered_tap = re.fullmatch(r'Tap match ([1-9]\d*) of ' + phrase, clause, re.IGNORECASE)
        typing = re.fullmatch(r'Type ("(?:[^"\\]|\\.)*") into ' + phrase, raw_clause, re.IGNORECASE)
        see = re.fullmatch(r'(?:Check|Verify|Make sure) that (?:the )?' + phrase
                           + r'(?: label| button| text)? (is visible|appears|is not visible|is gone|is absent)',
                           clause, re.IGNORECASE)
        file = re.fullmatch(r'(?:Check|Verify) that a new file exists at ' + phrase, clause, re.IGNORECASE)
        scroll = re.fullmatch(r'Scroll to (?:the )?' + phrase + r'(?: in (?:the )?' + phrase + r')?', clause, re.IGNORECASE)
        if tap:
            steps.append({"action": "tap", "label": tap[1] or tap[2]})
        elif scroll:
            area = scroll[3] or scroll[4]
            steps.append({"action": "scroll", "label": scroll[1] or scroll[2], **({"within": area} if area else {})})
        elif numbered_tap:
            steps.append({"action": "tap", "label": numbered_tap[2] or numbered_tap[3],
                          "occurrence": int(numbered_tap[1])})
        elif typing:
            try:
                text = json.loads(typing[1])
            except json.JSONDecodeError:
                raise Invalid(f"Line {line_number}: quote typed text as a JSON string.") from None
            steps.append({"action": "type", "label": typing[2] or typing[3], "text": text})
        elif see:
            steps.append({"action": "see" if see[3].lower() in {"is visible", "appears"} else "gone",
                          "label": see[1] or see[2]})
        elif file:
            steps.append({"action": "file", "path": file[1] or file[2]})
        elif clause.lower() in {"relaunch", "relaunch the app", "reopen the app"}:
            steps.append({"action": "relaunch"})
        else:
            if provider is None:
                raise Invalid(f"Line {line_number}: unsupported in --no-model mode. Use a documented literal form or Manual:")
            try:
                step = compile_line(line, provider, model or MODELS[provider])
            except Invalid as error:
                raise Invalid(f"Line {line_number}: {error}") from None
            if step is None:
                manual.append(line)
            else:
                steps.append(step)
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


def scroll_areas(capture, within):
    areas = {}
    for row in capture.get("scroll") or []:
        ref, affordance, _, label, _, identifier = re.split(r"(?<!\\)\|", row, maxsplit=5)
        if "swipe" in affordance.split(",") and (within is None or within in (label, identifier)):
            areas[ref] = identifier or label or "unnamed"
    return areas


def scroll_to(step, udid, evidence, wait):
    """Swipes one scrolling area until the target is on screen: first down the content, then back up."""
    selector = step.get("label") or step["identifier"]
    within = step.get("within")

    def look():
        capture = mcp(udid, "snapshot-ui", timeout=max(30, wait))["capture"]
        evidence.write_text(json.dumps(capture, ensure_ascii=False, indent=2) + "\n")
        return capture

    capture = look()
    if matches(capture, step):
        return f"Already on screen: {selector}"
    swipes = 0
    # A swipe up brings up what is below. When the screen stops changing, the end is reached.
    for direction in ("up", "down"):
        for _ in range(SCROLL_LIMIT):
            areas = scroll_areas(capture, within)
            if not areas:
                raise Failed(f"No scrolling area called {within!r} is on screen" if within else "Nothing on screen scrolls")
            if len(areas) > 1:
                names = ", ".join(sorted(set(areas.values())))
                raise Failed(f'Several areas scroll ({names}); name one: Scroll to "{selector}" in "<its identifier>"')
            mcp(udid, "swipe", timeout=max(30, wait), withinElementRef=next(iter(areas)), direction=direction)
            swipes += 1
            moved = look()
            if matches(moved, step):
                return f"Scrolled to: {selector} ({swipes} swipe{'s' if swipes != 1 else ''})"
            ended = moved["screenHash"] == capture["screenHash"]
            capture = moved
            if ended:
                break
    raise Failed(f"Not found after scrolling: {selector}")


def execute(step, udid, bundle, container, before, evidence, wait):
    action = step["action"]
    if action == "relaunch":
        command("xcrun", "simctl", "launch", "--terminate-running-process", udid, bundle)
        return "Relaunched the installed app"
    if action == "scroll":
        return scroll_to(step, udid, evidence, wait)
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
                return f"{'Tapped' if action == 'tap' else 'Sent text to'}: {selector}{suffix}"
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


def find_movie_box(file, limit, name):
    while (start := file.tell()) + 8 <= limit:
        size, kind = struct.unpack(">I4s", file.read(8))
        if size == 1 and start + 16 <= limit:
            size = int.from_bytes(file.read(8), "big")
        end = start + size if size else limit
        if not file.tell() <= end <= limit:
            break
        if kind == name:
            return end
        file.seek(end)
    raise Invalid("The simulator recording has no readable QuickTime movie header")


def movie_duration(screen):
    with screen.open("rb") as file:
        # simctl records one video track. The movie header can include time with no frames.
        movie = find_movie_box(file, os.fstat(file.fileno()).st_size, b"moov")
        track = find_movie_box(file, movie, b"trak")
        media = find_movie_box(file, track, b"mdia")
        header = find_movie_box(file, media, b"mdhd")
        data = file.read(min(header - file.tell(), 32))
    if len(data) >= 20 and data[0] == 0:
        timescale, duration = struct.unpack_from(">II", data, 12)
    elif len(data) >= 32 and data[0] == 1:
        timescale, duration = struct.unpack_from(">IQ", data, 20)
    else:
        raise Invalid("The simulator recording has an unsupported QuickTime movie header")
    if not timescale or not duration:
        raise Invalid("The simulator recording has no playable duration")
    return duration / timescale


def caption_video(out, report):
    rows = report["steps"]
    if not rows:
        return
    screen = out / "screen.mov"
    # simctl's video clock can fall behind wall time; keep every cue within the movie.
    duration = movie_duration(screen)
    scale = duration / max(duration, rows[-1]["end"])
    cues = []
    for i, row in enumerate(rows):
        end = rows[i + 1]["start"] if i + 1 < len(rows) else row["end"]
        headline = " ".join(row["title"].split()).replace("-->", "→")
        cues.append(f"{timestamp(row['start'] * scale)} --> {timestamp(end * scale)}\n"
                    f"{row['number']}. {html.escape(headline)} [{row['status']}]")
    captions = out / "captions.vtt"
    captions.write_text("WEBVTT\n\n" + "\n\n".join(cues) + "\n", encoding="utf-8")
    report["captions"] = captions.name
    try:
        # Publish the MP4 only when FFmpeg has finished writing it.
        with tempfile.TemporaryDirectory(dir=out) as directory:
            replay = Path(directory) / "replay.mp4"
            command("ffmpeg", "-v", "error", "-i", str(screen), "-i", str(captions),
                    "-map", "0:v:0", "-map", "1:0", "-c:v", "copy", "-c:s", "mov_text", "-metadata:s:s:0",
                    "language=eng", "-movflags", "+faststart", str(replay))
            replay.replace(out / replay.name)
    except (Invalid, OSError, ValueError, subprocess.SubprocessError) as error:
        report["video_warning"] = (f"Could not package replay.mp4: {error}. "
                                   "Install FFmpeg or fix the reported error, then rerun for a captioned MP4. "
                                   "The original recording and captions are available separately.")
    else:
        report["video"] = replay.name


def write_report(out, report):
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    escape = html.escape
    title = escape(report["title"])
    status = escape(report["status"])
    build = " ".join(f"{report[key]}" for key in ("version", "build") if report.get(key))
    target = f'{report["bundle"]} ({build})' if build else report["bundle"]
    video = ""
    screen = report.get("video")
    captions = report.get("captions")
    if screen:
        video = f'<video controls playsinline preload="metadata" width="360" src="{screen}">'
        if captions:
            video += f'<track id="captions" kind="captions" src="{captions}" srclang="en" default>'
        video += '</video>'
        if captions:
            # Some browsers block neighboring text tracks when the report is opened via file://.
            content = json.dumps((out / captions).read_text(encoding="utf-8")).replace("<", r"\u003c")
            video += ('<script>if (location.protocol === "file:") {'
                      'document.getElementById("captions").src = URL.createObjectURL('
                      f'new Blob([{content}], {{type: "text/vtt;charset=utf-8"}}));'
                      '}</script>')
    video_links = []
    if screen == "replay.mp4":
        video_links.append('<a href="replay.mp4" download>Download captioned MP4</a>')
    if (out / "screen.mov").is_file():
        video_links.append('<a href="screen.mov" download>Download simulator recording</a>')
    if captions:
        video_links.append(f'<a href="{captions}" download>Download captions</a>')
    if video_links:
        video += f'<p>{" · ".join(video_links)}</p>'
    if "video_warning" in report:
        video += f'<p><b>Video:</b> {escape(report["video_warning"])}</p>'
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
    if sys.platform != "darwin":
        raise Invalid("Replay needs macOS and Xcode. You can still compile or check a plan here.")
    import fcntl

    try:
        udid = str(uuid.UUID(args.simulator)).upper()
    except ValueError:
        raise Invalid("--simulator needs a UUID. Find one with `xcrun simctl list devices available`.") from None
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
    if report.get("error"):
        print(f"prufait: {report['error']}", file=sys.stderr)
    if report.get("video_warning"):
        print(f"prufait: {report['video_warning']}", file=sys.stderr)
    print(f"{report['status']}: {out / 'index.html'}")
    return {"PASS": 0, "FAIL": 1, "ERROR": 2}[report["status"]]


def run_on_sim(args, scenario, out, report):
    udid, bundle = report["simulator"], report["bundle"]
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
            preserve_result = report["status"] == "FAIL" or sys.exc_info()[0] is not None
            try:
                finish_recording(recorder)
                screen = out / "screen.mov"
                if not screen.is_file() or not screen.stat().st_size:
                    raise Invalid("Simulator did not produce a recording")
                report["video"] = screen.name
                caption_video(out, report)
            except (Invalid, OSError, subprocess.SubprocessError) as error:
                if not preserve_result:
                    raise
                report["video_warning"] = f"Video evidence could not be completed: {error}"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="prufait", description=__doc__,
        epilog="Example: prufait compile checklist.md --no-model | prufait check -",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    compile_cmd = commands.add_parser("compile", help="Translate a UTF-8 checklist into a reviewable JSON plan")
    compile_cmd.add_argument("checklist", help="Checklist file, or - for stdin")
    compiler = compile_cmd.add_mutually_exclusive_group()
    compiler.add_argument("--provider", choices=MODELS, default="ollama", help="Compiler for unmatched lines (default: ollama)")
    compiler.add_argument("--no-model", action="store_true", help="Compile literal forms only; reject unrecognized lines")
    compile_cmd.add_argument("--model", help="Override the selected provider's default model")
    compile_cmd.add_argument("-o", "--out", type=Path, help="Write a new plan file instead of stdout")
    check = commands.add_parser("check", help="Validate a plan offline and print its JSON")
    check.add_argument("plan", help="JSON plan file, or - for stdin")
    replay = commands.add_parser("run", help="Run plan against one explicit iOS simulator UUID")
    replay.add_argument("plan", help="JSON plan file, or - for stdin")
    replay.add_argument("--simulator", required=True,
                        help="Test simulator UUID from `xcrun simctl list devices available` (never a real device)")
    target = replay.add_mutually_exclusive_group(required=True)
    target.add_argument("--app", type=Path, help="Install and run this simulator .app")
    target.add_argument("--bundle", help="Run an already-installed bundle ID")
    replay.add_argument("--out", required=True, type=Path, help="New run directory for evidence")
    replay.add_argument("--wait", type=int, default=8, choices=range(1, 61), metavar="SECONDS",
                        help="Per-step wait for the expected state (1-60; default 8)")
    replay.add_argument("--no-video", action="store_true", help="Save screenshots and results but skip video")
    args = parser.parse_args(argv)
    if args.command == "compile" and args.model is not None:
        if args.no_model:
            compile_cmd.error("--model cannot be used with --no-model.")
        if not nonempty(args.model):
            compile_cmd.error("--model must not be empty.")
    try:
        source = args.checklist if args.command == "compile" else args.plan
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        if args.command == "compile":
            if not nonempty(text):
                raise Invalid("The checklist is empty")
            scenario = parse_checklist(text, None if args.no_model else args.provider, args.model)
        else:
            scenario = plan(json.loads(text))
        if args.command == "run":
            return run(args, scenario)
        output = json.dumps(scenario, ensure_ascii=False, indent=2) + "\n"
        if args.command == "compile" and args.out:
            with args.out.open("x", encoding="utf-8") as file:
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
