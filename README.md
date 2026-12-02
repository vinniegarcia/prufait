# prufait

Proof of the fait accompli. A checklist in plain sentences goes in; a replay on an iOS simulator and a
folder of evidence come out.

`prufait` is one Python file, [`prufait.py`](./prufait.py), standard library only. It runs locally, on a
simulator you name, never on a phone.

[Watch a real VeganSwap run with captions](https://vinniegarcia.com/prufait/#veganswap-demo).

## Install

```sh
pipx install git+https://github.com/vinniegarcia/prufait.git
prufait --version
brew install xcodebuildmcp
```

Use Python 3.9 or later. `compile` and `check` don't need Xcode; `run` needs a Mac with Xcode and
XcodeBuildMCP. Install FFmpeg only for a standalone captioned MP4. A model is optional and never needed
for replay. Prefer a checkout? Run `pipx install .` from the repo, or run `python3 prufait.py` directly.

## What it does

```mermaid
flowchart TD
    A[Checklist in plain sentences] --> B{compile}
    B -->|line with a quoted label| C[Matched by pattern, no model]
    B -->|unmatched line| D[Selected compiler, or error in no-model mode]
    B -->|line starting Manual| M[Kept as a manual check]
    C --> P[plan.json]
    D --> P
    M --> P
    P --> K[check: validate offline]
    K --> R{run}
    R --> S[Boot simulator, install app, start recording, cold launch]
    S --> L[For each step]
    L --> U[Read the screen's UI tree]
    U --> X[Tap or type, or wait for text to appear or go, or look for a new file]
    X --> SH[Screenshot]
    SH -->|passed, more steps| L
    SH -->|failed, or last step| F[Stop recording, add captions]
    F --> O[Proof folder and exit code]
```

Three commands:

- **`compile`** reads the checklist and writes a plan. Recognized literal lines never reach a model.
  The selected compiler can translate unmatched lines, one at a time. A translation is rejected if its
  label, identifier, path or text is not in the line.
- **`check`** validates a plan offline. A plan must contain at least one assertion.
- **`run`** replays the plan on one named simulator. It finds controls by exact label or identifier, waits up
  to 8 seconds per step for the expected state (`--wait`, 1 to 60), and stops at the first failure.

## Run it

```sh
prufait compile checklist.md --no-model -o plan.json
prufait check plan.json
prufait run plan.json --simulator <UUID> --app /path/to/MyApp.app --out /tmp/myapp-proof
open /tmp/myapp-proof/index.html
```

- `xcodebuildmcp simulator list` shows the simulator UUIDs. Use a dedicated simulator with test data.
- `--app` installs a simulator build. `--bundle com.example.myapp` reuses an installed app and keeps its data.
- `--out` must be a new folder every run. `--no-video` skips the recording.
- Setup and fixtures are the app's business and happen before the run. The runner cold-launches the app and
  does not reset its data.
- Exit codes: `0` passed, `1` the scenario failed, `2` setup or tooling failed.
- Use `-` for stdin with any command. For example, `prufait compile checklist.md --no-model | prufait check -`
  validates the plan without creating a file. `compile` and `check` keep their JSON on stdout.

## Writing a checklist

One action or one check per line, with exact labels in quotes. This one is
[examples/checklist.md](./examples/checklist.md).

```markdown
# Saved model export

1. Tap "Export Model".
2. Check that "Prepare Export" is visible.
3. Tap "Prepare Export".
4. Check that "Save or Share" is visible.
5. Check that a new file exists at `tmp/*/model.usdz`.

Manual: Verify live LiDAR tracking on supported hardware.
```

These shapes compile with no model:

| Line | Becomes |
|---|---|
| `Tap "Label".` (also `Press`, `Choose`) | a tap on the control with that exact label |
| `Tap match 2 of "Label".` | a tap on the second control with that label |
| `Type "butter" into "Ingredient".` | replace the field's text with the quoted string |
| `Check that "Text" is visible.` (also `Verify`, `Make sure`, `appears`) | wait until it is on screen |
| `Check that "Text" is gone.` (also `is not visible`, `is absent`) | wait until it is off screen |
| ``Check that a new file exists at `tmp/*/model.usdz`.`` | one new or changed, nonempty file in the app's data container |
| `Scroll to "Label".` | swipe the area that scrolls until that control is on screen: down its content first, then back up |
| `Scroll to "Label" in "controls.list".` | the same, in the scrolling area with that label or accessibility identifier. Needed when more than one area scrolls; without it the step fails and lists them |
| `Relaunch the app.` | quit and reopen the app |
| `Manual: ...` | listed in the report as not run |

Unmatched phrasing goes to local Ollama by default. Read the compiled plan before running it: a
translation may misread the intent. You can also write a plan directly, including steps that use
an accessibility `identifier` or `role`.

### Choose a compiler

| Option for `prufait compile checklist.md` | What it uses |
|---|---|
| `--no-model` | Literal grammar only. Reports the line number of the first unsupported line. No model or credentials needed. |
| `--provider ollama` | Local Ollama, the default. Default model: `phi4`. |
| `--provider anthropic` | Claude via the Anthropic Messages API. Set `ANTHROPIC_API_KEY`. Default model: `claude-haiku-4-5-20251001`. |
| `--provider openai` | OpenAI Chat Completions. Set `OPENAI_API_KEY`. Default model: `gpt-4o-mini`. |

Use `--model` to select a different model. For OpenAI-compatible servers, set `OPENAI_BASE_URL` to
the API base (for example, `http://127.0.0.1:8000/v1`) and select a model the server supports. The
server must support strict JSON Schema outputs. A remote base requires HTTPS and an API key; a
loopback server can run without a key. A custom endpoint receives the key if set, so only point
it at a server you trust. Claude support uses an API key, not a Claude Code login.

Cloud compilation is opt-in. Only the unmatched line, translation instructions and schema are
sent. Never put secrets in the checklist itself. No screenshots, UI trees, app files or runtime
state go to the compiler.

## The proof folder

| File | What it is |
|---|---|
| `index.html` | the report: pass or fail, each step with its links, the video, the manual checks not run |
| `report.json` | the same, for a program |
| `plan.json` | the plan that was run |
| `01.png`, `02.png` | the screen after each step |
| `01-ui.json`, `02-ui.json` | the UI tree each step was matched against |
| `screen.mov`, `captions.vtt` | the simulator recording and its step captions, available without FFmpeg |
| `replay.mp4` | a standalone MP4 with embedded captions, when optional FFmpeg packaging succeeds |

Screenshots and UI trees show whatever was on the simulator. Look through a proof folder before sharing it.
If FFmpeg is missing or packaging fails, the report still links the recording and captions. A packaging warning
does not change the test result.

## What it touches

| Where | Reads | Writes or changes |
|---|---|---|
| Your files | the checklist; the plan | the plan file (never overwrites one); a new proof folder (refuses an existing one) |
| Temp folder | | one lock file per simulator, so two runs cannot share one |
| The app's bundle | `Info.plist`, for bundle id, version and build | |
| The app's data container | names, sizes and dates of files matching a file step; never their contents | nothing directly |
| The simulator | its UI tree and screen | boots it; installs the app if given a `.app`; quits and relaunches the app; taps and types |
| Network | | `compile` only: unmatched lines go to local Ollama or the compiler endpoint you explicitly select. `--no-model` makes no model request. |

- It changes app data indirectly: it taps real buttons, so whatever the app does on those taps happens.
- It cannot reach a phone. A `.app` that is not a simulator build is refused, and everything else goes through
  `simctl`, which only drives simulators.
- `run` never calls a compiler or model. XcodeBuildMCP reads the UI tree and sends taps and typing,
  not prompts. It reports its own errors to Sentry by default. prufait calls it with
  `XCODEBUILDMCP_SENTRY_DISABLED=true`, the switch XcodeBuildMCP reads to turn that off, unless you have set
  that variable yourself.

## What it cannot do

- Drag or move a slider. It can scroll to a control, then tap or see it; that is all.
- Tell whether a tap worked. A tap step passes when the tap was sent, so follow each tap with a check.
- Guarantee that text landed. Follow typing with a check. XcodeBuildMCP's typing uses single-line US keyboard characters.
- Tell that a menu item has scrolled out of sight. It is still listed, and a tap on it does nothing.
- Catch text that shows for under about 8 seconds (a "Copied" caption). Each step takes a few seconds, so
  check what the action left behind.
- Judge a file. A file check proves one new or changed nonempty file exists, not its format or content.
- Guess between two controls with the same label. It fails and asks for `Tap match N of`.

A tap is held for 0.2 seconds: a bare tap landed 0 times in 6 on an app that was busy drawing, and 6 in 6 with
the hold (2026-11-30, iOS 27.2).

## What it leans on

- Xcode's `simctl` for boot, install, launch, screenshots and video.
- [XcodeBuildMCP](https://github.com/getsentry/XcodeBuildMCP)'s command line (MIT) for reading the screen and
  tapping.
- Optional FFmpeg, to package the recording and its captions together.
- Optional models for compiling unmatched lines: Ollama, Claude via Anthropic, or OpenAI-compatible.

## The name

"Pruf" for proof, and the French "fait": a thing done, as in fait accompli. The tool does not do the task. It
shows the task was done.

## Tests

```sh
python3 -m unittest discover -s tests
```

They need no simulator and no model.

## License

[MIT](./LICENSE).
