<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/orbito-logo-dark.png">
    <img src="docs/assets/orbito-logo-light.png" alt="Orbito" width="320">
  </picture>
</p>

<p align="center">
  <b>A voice agent for macOS.</b> Hold a key, say what you want, let go. Your Mac does it.
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#design-decisions">Design decisions</a> ·
  <a href="#performance">Performance</a> ·
  <a href="#security-model">Security</a> ·
  <a href="#development">Development</a>
</p>

---

Orbito lives in the MacBook's notch. It turns speech into text, has an LLM plan a short
sequence of **allowlisted** actions, and executes them natively through the Accessibility
API, AppleScript and system frameworks. Each step reports its result before the next one runs. Risky
steps wait for a spoken "yes".

```
"Open Safari and search for AI news"   →  open_application(Safari) → search_web("AI news")
"Put this window on the left half"     →  window_control(left_half)
"Remind me in 10 minutes to stretch"   →  create_reminder("stretch", in_minutes=10)
"What's on my screen?"                 →  ask(source=screen) → answer in the notch
```

It's model-agnostic: bring your own key for OpenAI, Anthropic, Google Gemini, Groq or
OpenRouter, or point it at a local OpenAI-compatible server (Ollama, LM Studio, vLLM).

## Install

Requires **Apple Silicon** and **macOS 14+**. The installer also needs the **Xcode Command
Line Tools** and **Python 3.11+**, and it checks for both.

```bash
curl -fsSL https://raw.githubusercontent.com/Niket420/inferenceEngine/main/website/install.sh | bash
```

The installer:
1. Clones the source into `~/.orbito/src`.
2. Builds `Orbito.app` and gives its backend a private Python environment inside the bundle.
3. Installs the app into `/Applications`, or `~/Applications` if that isn't writable.

It never uses `sudo`. Run it again to update. [Read it first](website/install.sh): it's short.

Then:

1. Open **Settings → AI provider**, pick a provider and paste your key. Keys are stored in
   the macOS Keychain.
2. **Hold ⌃ Control + ⌥ Option**, speak, and release.
3. Grant Microphone and Accessibility access when macOS asks.

<details>
<summary>Build from source manually</summary>

```bash
git clone https://github.com/Niket420/inferenceEngine.git orbito && cd orbito
scripts/dev.sh setup     # backend/.venv with FastAPI, Silero VAD, Whistle
scripts/dev.sh app       # build and run; the app starts and supervises the backend
scripts/package.sh       # optional: build build/Orbito.app
```
</details>

## Using it

| Gesture | Behaviour |
|---|---|
| **Hold** ⌃⌥, speak, release | Push-to-talk. Recording starts on key-down, pauses are ignored, and release sends immediately. |
| **Tap** ⌃⌥, speak | Hands-free. On-device VAD ends the command when you stop talking, and the transcript waits ~1 s so you can cancel it. |
| Say "yes" / "no" | Answers an approval prompt ("go ahead", "deny", "cancel" also work). |
| **Agent mode** (switch in the notch) | Continuous listening. "Open Calculator" → "type 2 plus 2" → "now close it". Say "stop" to cancel. Times out after 5 idle minutes. |

<details>
<summary>Supported actions (30)</summary>

| Area | Examples | Approval |
|---|---|---|
| Apps | open, close, switch, switch back, hide, hide others | – |
| | force quit | **required** |
| Windows | full screen, left/right/top/bottom half, minimize, center, next display, close | – |
| Editing and tabs | copy, paste, undo, save, find, new/close/reopen tab, back, reload, zoom | – |
| Typing and keys | "type hello world", "press command shift 4" | **required** (short typing is automatic in agent mode) |
| Clicking | "click Sign in", "click the File menu" | **required** for labels like Delete, Buy, Send, Submit |
| Reading | "what's on my screen?", "summarize the selection", "translate the clipboard" | – |
| Web and media | open URL, web search, "play lo-fi on YouTube/Spotify", play/pause/next | – |
| Files | open Downloads, find a file, new folder | – |
| | move the Finder selection to the Trash | **required** |
| System | volume, mute, brightness, dark mode, Wi-Fi on, open a Settings pane | – |
| | Wi-Fi off, lock screen, sleep | **required** |
| Info | battery, storage, time, running apps, clipboard | – |
| Productivity | notes, reminders, timers, today's/tomorrow's events, email drafts | – |
| | create a calendar event | **required** |

Never possible, by design: shell commands, passwords or payment details, sending messages or
email (drafts only), installing software, emptying the Trash, restart, shut down or log out.
The full contract is in [`shared/api-contract.md`](shared/api-contract.md).
</details>

## Architecture

```
┌────────────────────────── macOS app (Swift / SwiftUI) ──────────────────────────┐
│  Shortcut detector ─► AVAudioEngine mic ─► 16 kHz PCM frames (80 ms)            │
│  Notch UI · approvals · Keychain (API keys)                                     │
│  ActionExecutor: Accessibility API · AppleScript (args only) · NSWorkspace      │
└──────────────┬──────────────────────────────────────────────▲───────────────────┘
               │ WebSocket /voice/stream (audio + control)    │ next_action
               │ HTTP /tasks (create, poll, approve, report)  │
┌──────────────▼──────────────────────────────────────────────┴───────────────────┐
│  Backend (Python / FastAPI, 127.0.0.1 only, bearer token)                       │
│  VoiceStream: Silero VAD (on-device) ─► STT: Groq/OpenAI Whisper | Whistle      │
│  Planner: LLM tool call ─► schema validation ─► policy (allowlist, risk)        │
│  TaskManager: state machine, at-most-once actions, persisted to tasks.json      │
└──────────────┬──────────────────────────────────────────────────────────────────┘
               ▼
   OpenAI · Anthropic · Gemini · Groq · OpenRouter · Bedrock · local server
```

**What happens for one command:**

1. **Key-down.** The app opens the audio stream in `hold` mode before the user's first word.
2. **Release.** The app sends `finish`. The backend transcribes the audio, with the installed
   app names as a vocabulary hint, and returns the text.
3. **Plan.** The app creates a task. The backend asks the LLM for a plan through a forced tool
   call, validates it against a strict schema, then applies the policy: action allowlist,
   parameter bounds, and a risk level per action.
4. **Execute.** The backend exposes exactly one `next_action` at a time. The app checks it
   against its own allowlist, asks for approval if needed, runs it, and reports the observation.
5. **Loop.** The result moves the state machine forward until the task is completed, failed
   or cancelled.

```
macos/     SwiftUI app: shortcut, audio capture, notch UI, action execution, backend supervision
backend/   FastAPI service: voice stream, STT, LLM providers, planner, policy, task state
shared/    api-contract.md: the HTTP/WebSocket contract between the two
scripts/   dev.sh (setup/run/test), package.sh (build .app), bench_latency.py
website/   landing page and install.sh
```

## Design decisions

**Two processes, not one.** Swift owns what only macOS can do: Accessibility, audio capture,
UI and permissions. Python owns the ML ecosystem. Keeping them in separate processes means a
model crash or hang can't freeze the UI (the app restarts the backend), each side has its own
test suite, and the backend acts as a second, independent security check. The costs are
communication over localhost, a bearer token, supervising the backend, and shipping a Python
runtime.

**The LLM proposes; deterministic code decides.** The model never executes anything. Its output
is a tool call that must pass schema validation. A rejected plan gets one retry with the
validator's error. Every action is then checked against an allowlist **twice**, once by the
backend and once by the app before execution. User text reaches AppleScript only as `argv`,
never spliced into source, so a transcript can't become script code.

**At-most-once execution.** Each step is identified by `(action_id, attempt)`. The app executes
a given pair at most once, and the backend accepts a result only for the current `next_action`.
Only idempotent actions are retried. After a backend restart, an in-flight task is marked failed
rather than resumed, so no step can run twice.

**Audio over a WebSocket.** Microphone frames are streamed as they're captured, so end-of-speech
detection runs live and nothing is uploaded after release except the transcription request.
Push-to-talk (`hold` mode) ignores VAD pauses. Tap mode uses Silero VAD with a 0.9 s endpoint.

**Model-agnostic providers.** One adapter covers every OpenAI-compatible API (OpenAI, Groq,
Gemini, OpenRouter, local servers). Anthropic and Bedrock have native adapters. All of them
return the same raw plan shape, so validation and policy don't depend on the provider.

## Performance

Latency is measured, not guessed. [`scripts/bench_latency.py`](scripts/bench_latency.py) replays
30 cached spoken commands, one per action type, through the real backend in real time. It times
every stage, takes the median of 3 runs, and appends a line to a history file.

| Milestone (release → task done, median of 90 runs) | Latency |
|---|---|
| Tap mode: VAD endpoint + 1.2 s confirmation window | 3.68 s |
| Push-to-talk: release ends the command, no confirmation pause | **1.80 s** (p90 2.65 s) |

Where the remaining time goes (Bedrock `gpt-oss-120b` in ap-southeast-2, Groq Whisper, client in India):

| Stage | Time | Note |
|---|---|---|
| Speech-to-text | ~260 ms | whole utterance uploaded after release |
| Planning, warm connection | ~1.0 s | ~400 ms RTT, ~2.1k prompt tokens, ~110 output tokens |
| Planning, cold connection | ~1.8 s | a TLS handshake to a distant region costs ~0.8 s |
| Task pickup | 0–400 ms | app polls every 400 ms |

Next, in order of expected gain:
- Pre-warm the provider connection on key-down.
- Push task updates instead of polling.
- Shorten the prompt and stream the plan.
- An on-device intent router for simple commands.
- Streaming STT.

```bash
backend/.venv/bin/python scripts/bench_latency.py --label my-change   # push-to-talk mode
backend/.venv/bin/python scripts/bench_latency.py --compare baseline my-change
```

## Security model

- **Localhost only.** The backend binds to `127.0.0.1` and rejects any non-loopback `Host`
  header, which defeats DNS rebinding.
- **Authenticated.** Every endpoint except `/health` requires a bearer token stored at
  `~/Library/Application Support/Orbito/api-token` (mode 0600).
- **Keys.** Your keys live in the macOS Keychain (`WhenUnlockedThisDeviceOnly`) and reach only
  the backend process the app spawns, through its environment. Each key is sent only to its own
  provider. Keys are never written to disk, logged or returned by any endpoint.
- **Least privilege.** A fixed action allowlist, risky actions gated behind approval, no shell,
  and no sending on the user's behalf.
- **Private by default.**
  - Audio is never saved.
  - Logs record event names, IDs and action types, never transcripts or typed text.
  - Screen, selection or clipboard text is sent to your LLM provider only when you ask a
    question about it.
  - For fully local operation, use on-device speech (Whistle) with a local model server.

## Configuration

The app's **Settings → AI provider** covers most needs. For development, the backend also reads
`backend/.env` (see [`backend/.env.example`](backend/.env.example)); this is the "Built-in"
option in Settings.

| Variable | Purpose |
|---|---|
| `ORBITO_LLM_PROVIDER` | `auto` · `openai` · `anthropic` · `gemini` · `groq` · `openrouter` · `bedrock` · `custom` · `mock` |
| `ORBITO_LLM_MODEL` | model override; each provider has a tool-calling default |
| `ORBITO_LLM_BASE_URL` | for `custom`, e.g. `http://localhost:11434/v1` |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY` | provider keys |
| `AWS_REGION`, `ORBITO_BEDROCK_MODEL_ID` (+ AWS credentials) | Bedrock via the Converse API |
| `ORBITO_SPEECH_PROVIDER` | `auto` · `groq` · `openai` · `whistle` (on-device) · `mock` |

With no provider configured, a clearly labelled mock planner handles simple commands such
as "open Notes".

## Development

```bash
scripts/dev.sh setup     # once
scripts/dev.sh app       # build + run the app (it starts the backend)
scripts/dev.sh backend   # backend only, in the foreground
scripts/dev.sh test      # pytest (113 tests) + swift test (27 tests)
```

- **Logs:** the backend writes to `~/Library/Application Support/Orbito/backend.log`. For app
  logs, run `log stream --predicate 'subsystem == "dev.orbito.assistant"'`.
- **Permissions in development:** when run from a terminal, macOS grants Accessibility and
  Microphone access to the *terminal*. Use the packaged app to test permissions as users will
  see them.
- **The contract comes first.** Change [`shared/api-contract.md`](shared/api-contract.md)
  together with both sides. The backend validates strictly (unknown fields are rejected), so
  drift fails loudly.

## Status and roadmap

Orbito is a working prototype under active development. Planning, speech, push-to-talk, agent
mode and all 30 actions work end to end.

- [ ] Self-contained `.app` with an embedded Python runtime, signing and notarization
- [ ] Latency: connection pre-warming, push updates, a prompt diet, streaming plans, a local intent router
- [ ] Streaming speech-to-text and speculative planning
- [ ] Event-driven action execution instead of fixed delays
- [ ] Vision-based observation for apps with poor Accessibility trees

Issues and pull requests are welcome. Please include the benchmark output for
performance changes.

## License

[MIT](LICENSE)
