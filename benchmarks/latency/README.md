# Latency benchmark

The same 30 spoken commands (one for every action Orbito can take), timed stage by
stage. Run it before and after every speed change and compare.

## Run it

```bash
scripts/dev.sh backend                        # in one terminal (or have the app running)
backend/.venv/bin/python scripts/bench_latency.py --label baseline
backend/.venv/bin/python scripts/bench_latency.py --label shorter-pause     # after a change
backend/.venv/bin/python scripts/bench_latency.py --compare baseline shorter-pause
```

Options: `--repeats 3` (median of N runs per command), `--only 1,9,22` (a subset),
`--voice Rishi` (any voice from `say -v '?'`).

## What it measures

Each command is spoken by a macOS voice once and cached in `audio/`, so every run hears
exactly the same audio. It's streamed into the backend in real time, like the microphone.

| Column | From → to |
|---|---|
| `vad_ms` | you stop talking → Orbito notices (end-of-speech detection) |
| `stt_ms` | → the text is back from speech recognition |
| `auto_send_ms` | the app's pause before sending (read from the Swift source) |
| `plan_ms` | task sent → the first step is ready (planning + the app's polling) |
| `steps_ms` | first step → task finished (polling, approvals, the LLM answer for questions) |
| `first_action_ms` | you stop talking → the first step starts |
| `total_ms` | you stop talking → done |

Not included: how long the Mac takes to perform a step (usually 50–400 ms), and how long
you take to say "yes" to an approval (the benchmark approves instantly). Nothing is
actually executed on your Mac.

## Files

- `commands.csv`: the 30 commands and the action each should produce. Editing a command
  makes a new audio clip, so compare only runs that used the same list.
- `runs/<date>-<label>/raw.csv`: every attempt.
- `runs/<date>-<label>/summary.csv`: the median per command.
- `history.csv`: one line per run with the overall medians, for tracking progress.
- `compare-A-vs-B.csv`: written by `--compare`.

Network speed affects the speech and planning stages, so compare runs made on the same
connection, and use `--repeats 3` or more.
