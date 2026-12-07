#!/usr/bin/env python3
"""Orbito latency benchmark: the same 30 spoken commands, timed stage by stage.

It replays the commands from benchmarks/latency/commands.csv through the running
backend exactly the way the Mac app does:

  1. Streams pre-recorded speech (macOS `say`, cached as WAV) into /voice/stream in
     real time, like the microphone does.
     --mode push (default): hold-to-talk. The keys are "released" the moment speech
       ends, so the command ends then; it's sent as soon as the text is back.
     --mode tap: tap-to-talk. Silence follows until end-of-speech detection (VAD)
       ends the command, then the app's auto-send pause (read from the Swift source).
  2. Times end-of-speech (or release) handling and transcription.
  3. Adds the auto-send pause for tap mode.
  4. Creates the task, polls it at the app's polling interval (also read from the
     source), approves any approval step instantly, and reports each action as
     executed instantly, until the task finishes.

What it does NOT include: the time the Mac takes to execute an action (usually
50-400 ms) and the time a person takes to say "yes" to an approval.

Usage (backend must be running, e.g. `scripts/dev.sh backend`):
  backend/.venv/bin/python scripts/bench_latency.py --label baseline
  backend/.venv/bin/python scripts/bench_latency.py --label tap-mode --mode tap
  backend/.venv/bin/python scripts/bench_latency.py --label after-fix --repeats 3
  backend/.venv/bin/python scripts/bench_latency.py --only 1,9,22
  backend/.venv/bin/python scripts/bench_latency.py --compare baseline after-fix

Results go to benchmarks/latency/runs/<date>-<label>/ (raw.csv, summary.csv) and one
line per run is appended to benchmarks/latency/history.csv.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
import wave
from pathlib import Path

import httpx
import numpy as np
import websockets

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "benchmarks" / "latency"
AUDIO_DIR = BENCH / "audio"
RUNS_DIR = BENCH / "runs"
HISTORY = BENCH / "history.csv"
SWIFT_CONTROLLER = ROOT / "macos" / "Sources" / "App" / "AssistantController.swift"
TOKEN_FILE = Path.home() / "Library" / "Application Support" / "Orbito" / "api-token"

RATE = 16000
CHUNK = 1280                 # 80 ms, the backend's VAD step
LEAD_SILENCE_S = 0.32        # mic is open a moment before you speak
MAX_TAIL_SILENCE_S = 4.0     # stop streaming silence if no end-of-speech by then
TASK_TIMEOUT_S = 45.0
TERMINAL = {"completed", "failed", "cancelled"}

# What the "Mac" reports back for actions whose output matters to the backend.
SCREEN_TEXT = (
    "Nokia: The rise and fall of a phone giant. In 2007 Nokia sold half of all smartphones "
    "in the world. Within six years its phone business was sold to Microsoft. The article "
    "looks at how the iPhone and Android changed what people expected from a phone, why "
    "Nokia's Symbian software struggled to keep up, and what the company did next. "
) * 4
OBSERVATIONS = {
    "ask": SCREEN_TEXT,
    "get_info": "Battery: 82%, not charging, about 5 hours left.",
    "find_file": "Found 1 file: ~/Documents/Resume 2026.pdf",
    "list_events": "Tomorrow: 10:00 Team standup (30 min); 15:00 Design review (1 h).",
}

STAGES = ["vad_ms", "stt_ms", "auto_send_ms", "plan_ms", "steps_ms", "first_action_ms", "total_ms"]


# ---------- setup helpers ----------

def app_constants() -> tuple[int, int]:
    """(auto-send pause ms, polling interval ms) as currently set in the Swift app."""
    auto_send, poll = 1200, 400
    try:
        src = SWIFT_CONTROLLER.read_text()
        if m := re.search(r"autoSendDelay: Duration = \.milliseconds\((\d+)\)", src):
            auto_send = int(m.group(1))
        if block := re.search(r"func startPolling.*?\n    }\n", src, re.S):
            if m := re.search(r"Task\.sleep\(for: \.milliseconds\((\d+)\)\)", block.group(0)):
                poll = int(m.group(1))
    except OSError:
        print("! couldn't read the Swift source; using defaults 1200 ms / 400 ms", file=sys.stderr)
    return auto_send, poll


def load_commands(only: set[int] | None) -> list[dict]:
    with open(BENCH / "commands.csv", newline="") as f:
        rows = [dict(r, id=int(r["id"])) for r in csv.DictReader(f)]
    return [r for r in rows if not only or r["id"] in only]


def speech_audio(text: str, voice: str) -> np.ndarray:
    """Cached TTS clip for `text`, trimmed to the spoken part (int16 mono, 16 kHz)."""
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{voice}|{text}".encode()).hexdigest()[:10]
    path = AUDIO_DIR / f"{voice.lower()}-{key}.wav"
    if not path.exists():
        subprocess.run(["say", "-v", voice, "-o", str(path), "--file-format=WAVE",
                        "--data-format=LEI16@16000", text], check=True)
    with wave.open(str(path)) as w:
        assert w.getframerate() == RATE and w.getnchannels() == 1 and w.getsampwidth() == 2
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    # Trim leading/trailing silence so "end of speech" is exactly the end of the clip.
    frame = RATE // 100
    rms = np.array([np.sqrt(np.mean(audio[i:i + frame].astype(np.float32) ** 2))
                    for i in range(0, len(audio) - frame, frame)])
    loud = np.where(rms > max(200.0, rms.max() * 0.03))[0]
    if len(loud):
        audio = audio[loud[0] * frame:(loud[-1] + 1) * frame]
    return audio


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    return float(np.percentile(values, p))


# ---------- one command ----------

async def listen(ws, audio: np.ndarray, mode: str) -> dict:
    """Stream one command like the mic does; return end-of-command and transcription timings."""
    await ws.send(json.dumps({"mode": "hold" if mode == "push" else "command"}))
    silence = np.zeros(CHUNK, dtype=np.int16)
    lead = np.zeros(int(LEAD_SILENCE_S * RATE), dtype=np.int16)
    speech = np.concatenate([lead, audio])
    pad = (-len(speech)) % CHUNK
    speech = np.concatenate([speech, np.zeros(pad, dtype=np.int16)])
    chunks = [speech[i:i + CHUNK] for i in range(0, len(speech), CHUNK)]
    tail = int(MAX_TAIL_SILENCE_S * RATE / CHUNK)

    result: dict = {}
    got_transcribing = asyncio.Event()
    done = asyncio.Event()

    async def receive():
        async for raw in ws:
            msg = json.loads(raw)
            now = time.perf_counter()
            if msg.get("type") == "transcribing":
                result["t_transcribing"] = now
                got_transcribing.set()
            elif msg.get("type") == "transcript":
                result["t_transcript"] = now
                result["transcript"] = msg.get("text", "")
                result["stt_provider"] = msg.get("provider", "")
                done.set()
                return
            elif msg.get("type") in {"no_speech", "error"}:
                result["error"] = msg.get("message") or msg["type"]
                got_transcribing.set()
                done.set()
                return

    receiver = asyncio.create_task(receive())
    start = time.perf_counter()
    step = CHUNK / RATE
    n = 0
    for chunk in chunks:           # real-time pacing against an absolute clock
        await asyncio.sleep(max(0.0, start + n * step - time.perf_counter()))
        await ws.send(chunk.tobytes())
        n += 1
    speech_end = start + n * step  # the moment the last spoken sample "left the mouth"
    if mode == "push":
        await ws.send(json.dumps({"action": "finish"}))  # the keys are released
        tail = 0
    for _ in range(tail):
        if got_transcribing.is_set():
            break
        await asyncio.sleep(max(0.0, start + n * step - time.perf_counter()))
        await ws.send(silence.tobytes())
        n += 1
    try:
        await asyncio.wait_for(done.wait(), timeout=20)
    except asyncio.TimeoutError:
        result.setdefault("error", "no transcript within 20 s")
    receiver.cancel()

    out = {"audio_s": round(len(audio) / RATE, 2), "transcript": result.get("transcript", ""),
           "stt_provider": result.get("stt_provider", ""), "error": result.get("error", "")}
    if "t_transcribing" in result and "t_transcript" in result:
        out["vad_ms"] = (result["t_transcribing"] - speech_end) * 1000
        out["stt_ms"] = (result["t_transcript"] - result["t_transcribing"]) * 1000
    return out


async def run_task(http: httpx.AsyncClient, instruction: str, poll_ms: int) -> dict:
    """Submit and drive a task the way the app does; return planning and step timings."""
    t0 = time.perf_counter()
    r = await http.post("/tasks", json={"instruction": instruction})
    if r.status_code == 409:
        return {"error": "another task is active", "status": "skipped"}
    r.raise_for_status()
    task_id = r.json()["task_id"]
    first_action = None
    done_at = None
    actions: list[str] = []
    approvals = 0
    reported: set[tuple[str, int]] = set()
    task: dict = {}
    while time.perf_counter() - t0 < TASK_TIMEOUT_S:
        task = (await http.get(f"/tasks/{task_id}")).json()
        now = time.perf_counter()
        status = task["status"]
        if status in TERMINAL:
            done_at = now
            if first_action is None:
                first_action = now
            break
        if status == "waiting_for_approval":
            first_action = first_action or now
            approvals += 1
            await http.post(f"/tasks/{task_id}/approval", json={"approved": True})
            await asyncio.sleep(poll_ms / 1000)   # the app picks it up on its next poll
            continue
        action = task.get("next_action")
        if action and (action["action_id"], action["attempt"]) not in reported:
            first_action = first_action or now
            reported.add((action["action_id"], action["attempt"]))
            actions.append(action["type"])
            reply = await http.post(f"/tasks/{task_id}/actions/{action['action_id']}/result", json={
                "attempt": action["attempt"], "success": True,
                # The app (APIClient.swift) cuts observations to 500 characters; do the same.
                "observation": OBSERVATIONS.get(action["type"], "Done")[:500],
                "error": None, "retryable": False,
            })
            if reply.status_code >= 400:
                await http.post(f"/tasks/{task_id}/cancel")
                return {"error": f"result rejected ({reply.status_code})", "status": "error",
                        "actions": "+".join(actions)}
            continue           # the app re-polls straight after reporting
        await asyncio.sleep(poll_ms / 1000)
    else:
        await http.post(f"/tasks/{task_id}/cancel")
        return {"error": "task timed out", "status": "timeout",
                "actions": "+".join(actions)}
    return {
        "status": task.get("status", ""),
        "actions": "+".join(actions),
        "approvals": approvals,
        "plan_ms": (first_action - t0) * 1000,
        "steps_ms": (done_at - first_action) * 1000,
        "finish_ms": (done_at - t0) * 1000,
        "result": (task.get("result") or "")[:120],
        "error": task.get("error") or "",
    }


# ---------- a whole run ----------

async def run(args) -> None:
    token = os.environ.get("ORBITO_API_TOKEN") or TOKEN_FILE.read_text().strip()
    headers = {"Authorization": f"Bearer {token}"}
    auto_send_ms, poll_ms = app_constants()
    if args.mode == "push":
        auto_send_ms = 0  # releasing the keys sends the command as soon as the text is back
    commands = load_commands({int(x) for x in args.only.split(",")} if args.only else None)

    async with httpx.AsyncClient(base_url=args.url, headers=headers, timeout=30) as http:
        health = (await http.get("/health")).json()
        print(f"backend: llm={health['llm_provider']} speech={health['speech_provider']}  "
              f"app: mode {args.mode}, auto-send {auto_send_ms} ms, polling {poll_ms} ms  "
              f"voice: {args.voice}")
        print("preparing audio…")
        clips = {c["id"]: speech_audio(c["command"], args.voice) for c in commands}

        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
        run_dir = RUNS_DIR / f"{stamp}-{args.label}"
        run_dir.mkdir(parents=True, exist_ok=True)
        rows: list[dict] = []
        ws_url = args.url.replace("http", "ws", 1) + "/voice/stream"
        async with websockets.connect(ws_url, additional_headers=headers, max_size=None) as ws:
            ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
            if ready.get("type") != "ready":
                sys.exit(f"voice stream not ready: {ready}")
            for rep in range(1, args.repeats + 1):
                for c in commands:
                    row = {"run": args.label, "repeat": rep, "id": c["id"], "command": c["command"],
                           "expected_action": c["expected_action"], "auto_send_ms": auto_send_ms}
                    row.update(await listen(ws, clips[c["id"]], args.mode))
                    if row.get("transcript"):
                        row.update(await run_task(http, row["transcript"], poll_ms))
                    if "plan_ms" in row and "vad_ms" in row:
                        heard = row["vad_ms"] + row["stt_ms"] + auto_send_ms
                        row["first_action_ms"] = heard + row["plan_ms"]
                        row["total_ms"] = heard + row["finish_ms"]
                    row["action_ok"] = c["expected_action"] in row.get("actions", "").split("+")
                    rows.append(row)
                    shown = f"{row['total_ms'] / 1000:5.2f}s" if "total_ms" in row else "  —  "
                    flag = "" if row["action_ok"] else f"  ⚠ planned {row.get('actions') or '-'}"
                    err = f"  ✖ {row['error']}" if row.get("error") else ""
                    print(f"[{rep}/{args.repeats}] #{c['id']:>2} {shown}  "
                          f"“{row.get('transcript', '')[:45]}”{flag}{err}")
                    await asyncio.sleep(args.gap)

    write_outputs(run_dir, rows, args, health, auto_send_ms, poll_ms)


def write_outputs(run_dir: Path, rows: list[dict], args, health: dict, auto_send_ms: int, poll_ms: int):
    raw_cols = ["run", "repeat", "id", "command", "expected_action", "transcript", "actions", "action_ok",
                "status", "approvals", "audio_s", *STAGES[:5], "finish_ms", *STAGES[5:],
                "stt_provider", "result", "error"]
    with open(run_dir / "raw.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=raw_cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v) if isinstance(v, float) and k.endswith("_ms") else v) for k, v in r.items()})

    # Per-command medians across repeats.
    summary = []
    for cid in sorted({r["id"] for r in rows}):
        group = [r for r in rows if r["id"] == cid]
        s = {"id": cid, "command": group[0]["command"], "expected_action": group[0]["expected_action"],
             "runs_ok": sum("total_ms" in r for r in group), "action_ok": sum(bool(r["action_ok"]) for r in group),
             "transcript": group[0].get("transcript", "")}
        for stage in STAGES:
            vals = [r[stage] for r in group if stage in r]
            s[stage] = round(statistics.median(vals)) if vals else ""
        summary.append(s)
    with open(run_dir / "summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "command", "expected_action", "transcript", "runs_ok",
                                          "action_ok", *STAGES])
        w.writeheader()
        w.writerows(summary)

    totals = [r["total_ms"] for r in rows if "total_ms" in r]
    firsts = [r["first_action_ms"] for r in rows if "first_action_ms" in r]
    def med(stage):
        vals = [r[stage] for r in rows if stage in r]
        return round(statistics.median(vals)) if vals else ""
    line = {
        "date": dt.datetime.now().isoformat(timespec="minutes"), "label": args.label, "folder": run_dir.name,
        "mode": args.mode, "llm": health["llm_provider"], "speech": health["speech_provider"], "voice": args.voice,
        "commands": len(summary), "repeats": args.repeats, "auto_send_ms": auto_send_ms, "poll_ms": poll_ms,
        "vad_ms": med("vad_ms"), "stt_ms": med("stt_ms"), "plan_ms": med("plan_ms"), "steps_ms": med("steps_ms"),
        "first_action_median_ms": round(statistics.median(firsts)) if firsts else "",
        "total_median_ms": round(statistics.median(totals)) if totals else "",
        "total_p90_ms": round(pct(totals, 90)) if totals else "",
        "failures": len(rows) - len(totals), "wrong_action": sum(not r["action_ok"] for r in rows),
    }
    new = not HISTORY.exists()
    with open(HISTORY, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(line))
        if new:
            w.writeheader()
        w.writerow(line)

    print(f"\nSaved {run_dir.relative_to(ROOT)}/raw.csv and summary.csv; appended to {HISTORY.relative_to(ROOT)}")
    print(f"median per stage  VAD {line['vad_ms']} · STT {line['stt_ms']} · auto-send {auto_send_ms} · "
          f"plan {line['plan_ms']} · steps {line['steps_ms']} ms")
    print(f"speech end → first action: median {line['first_action_median_ms']} ms")
    print(f"speech end → done:         median {line['total_median_ms']} ms, p90 {line['total_p90_ms']} ms")
    if line["failures"] or line["wrong_action"]:
        print(f"failures: {line['failures']}, wrong action planned: {line['wrong_action']}")


# ---------- compare two runs ----------

def find_run(label: str) -> Path:
    matches = sorted(p for p in RUNS_DIR.glob(f"*-{label}") if p.is_dir()) or \
              sorted(p for p in RUNS_DIR.glob(f"{label}*") if p.is_dir())
    if not matches:
        sys.exit(f"no run called {label!r} in {RUNS_DIR}")
    return matches[-1]


def compare(a_label: str, b_label: str) -> None:
    a_dir, b_dir = find_run(a_label), find_run(b_label)
    load = lambda d: {int(r["id"]): r for r in csv.DictReader(open(d / "summary.csv"))}
    a, b = load(a_dir), load(b_dir)
    out_rows = []
    print(f"{'#':>2}  {'command':38} {a_label:>10} {b_label:>10}   change")
    for cid in sorted(set(a) & set(b)):
        ta, tb = a[cid]["total_ms"], b[cid]["total_ms"]
        if not ta or not tb:
            continue
        ta, tb = int(ta), int(tb)
        change = (tb - ta) / ta * 100
        out_rows.append({"id": cid, "command": a[cid]["command"], f"{a_label}_ms": ta, f"{b_label}_ms": tb,
                         "delta_ms": tb - ta, "change_pct": round(change, 1)})
        print(f"{cid:>2}  {a[cid]['command'][:38]:38} {ta:>8}ms {tb:>8}ms   {change:+6.1f}%")
    for stage in STAGES:
        va = [int(r[stage]) for r in a.values() if r[stage]]
        vb = [int(r[stage]) for r in b.values() if r[stage]]
        if va and vb:
            ma, mb = statistics.median(va), statistics.median(vb)
            print(f"    median {stage:16} {ma:>8.0f}ms {mb:>8.0f}ms   {((mb - ma) / ma * 100 if ma else 0):+6.1f}%")
    path = BENCH / f"compare-{a_label}-vs-{b_label}.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)
    print(f"\nSaved {path.relative_to(ROOT)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--label", default="run", help="name for this run, e.g. baseline or shorter-pause")
    p.add_argument("--mode", choices=["push", "tap"], default="push",
                   help="push: hold the keys and release (default); tap: end-of-speech detection")
    p.add_argument("--repeats", type=int, default=3, help="times to run each command (median is reported)")
    p.add_argument("--only", help="comma-separated command ids, e.g. 1,9,22")
    p.add_argument("--voice", default="Rishi", help="macOS voice for the test audio (say -v '?')")
    p.add_argument("--gap", type=float, default=1.0, help="seconds to wait between commands")
    p.add_argument("--url", default="http://127.0.0.1:8765")
    p.add_argument("--compare", nargs=2, metavar=("RUN_A", "RUN_B"), help="compare two runs by label")
    args = p.parse_args()
    if args.compare:
        compare(*args.compare)
    else:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.label):
            sys.exit("--label may only use letters, digits, - _ .")
        asyncio.run(run(args))


if __name__ == "__main__":
    main()
