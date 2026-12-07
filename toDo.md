# Orbito: engineering to-do

Goal: make Orbito feel instant, and prove every gain with numbers.

How each item works:

1. Measure.
2. Change one thing.
3. Run `scripts/bench_latency.py` again.
4. Write the before → after numbers here.

An item only counts as done if accuracy doesn't drop. **Rule: no accuracy loss for speed.**

---

## Where the time goes today

Measured on 2026-12-02. Push-to-talk, Bedrock `gpt-oss-120b` in Sydney, Groq Whisper.

| Stage | Time | Notes |
|---|---|---|
| Keys down → mic recording | not measured | The socket and audio engine are opened fresh for every command |
| Release → text back (speech to text) | ~260 ms | The whole WAV is uploaded after release |
| Text → task created | a few ms | The app gets the text, then POSTs `/tasks` |
| **AI planning, warm connection** | **~1.0 s** | ~400 ms round trip to Sydney, 2,099 input tokens, ~110 output tokens |
| **AI planning, cold connection** | **~1.75–1.9 s** | A new TLS connection to Sydney costs ~0.8 s. Real use is mostly cold. |
| App notices the plan | 0–400 ms | The app polls every 400 ms |
| Running the action on the Mac | 110–400 ms | An `osascript` launch is ~110–200 ms, plus fixed sleeps of 150–400 ms |
| **Benchmark total (warm)** | **1.8 s median, 2.65 s p90** | 30 commands × 3, 5 wrong actions |

Earlier results: tap mode 3.68 s → push-to-talk 2.77 s → 1.8 s now.

---

## The list (highest impact first)

### ☐ 1. Make the benchmark measure real use
**Problem:** the benchmark runs commands 1 s apart, so the Bedrock connection is always warm. A real user talks every few minutes, so most real commands are cold, which is about 0.8 s slower. The benchmark also skips the time it takes to run actions on the Mac.

**Do:**
- Add a `--cold` option that waits about 3 minutes between commands, or opens a new connection each time.
- Add one trace ID per command that goes through both the app and the backend, with a timestamp at every stage.
- Draw a timeline chart per command.

**Skills:** observability, tracing across processes.
**Done when:** every later item can show its gain on a timeline.

### ☐ 2. Warm the AI connection while the user is talking
**Problem:** measured cold calls take 1,832 / 1,642 / 1,927 ms; warm calls take 940–1,030 ms. After about 2 minutes idle, the connection goes cold again (1,749 ms). The round trip to Sydney is about 400 ms, and a fresh TLS connection needs several round trips.

**Do:**
- When the app sends `hold` or `command` mode (the keys go down), the backend opens or refreshes its Bedrock connection in the background. The user speaks for 1–3 s anyway, so the setup is done by release.
- Find a warm-up request that uses no tokens. One idea: a deliberately invalid `converse` call that returns quickly but leaves the TLS connection in the pool.

**Skills:** connection pooling, TCP/TLS handshakes, hiding latency behind user think-time.
**Expected:** about −0.8 s on real (cold) commands, with no effect on accuracy.

### ☐ 3. Replace 400 ms polling with push
**Problem:** the app checks the task every 400 ms, so on average a ready plan waits ~200 ms (up to 400 ms) before the app sees it. Long-polling measured last time took plan time from 1,235 to 922 ms (−25%).

**Do, step by step:**
1. **Long-poll:** `GET /tasks/{id}?after=rev&wait=8`, quick to rebuild.
2. **Better:** push task updates over the WebSocket the app already has open for audio, so one connection carries everything.
3. **Best:** when the transcript is ready, the backend creates the task itself and starts planning straight away. That removes the app → backend round trip. The app can still cancel.

**Skills:** push vs pull, protocol design, event-driven systems.
**Expected:** about −200 to −300 ms.

### ☐ 4. Make the AI call itself faster (~1.0 s warm)
Split the time first: round trip, time to first token, then generation. Measured: first token at ~870 ms, total ~1,250 ms, ~111 output tokens.

- **a. Shorter prompt.** The system prompt is 7,427 characters plus a 1,230-character tool schema, about 2,100 tokens. Measure the time per 500 tokens removed. Then compress: shorter action descriptions, no repeated rules, examples only where the model gets things wrong.
- **b. Shorter output.** Ask for shorter descriptions, or skip descriptions for single-step plans. `reasoning_effort: low` measured −50 ms with accuracy at 58/60 (vs 56/60 on default). Test it on the full benchmark.
- **c. Stream the plan.** Use `converse_stream` with an incremental JSON parser, and send step 1 to the app as soon as its JSON is complete, while step 2 is still being written.
- **d. Prompt caching.** The system prompt never changes; only the time, the history and the instruction do. Find out whether Bedrock supports caching for `gpt-oss`. If it does, the reading time for the fixed part mostly disappears.
- **e. Provider and location.** Your Bedrock key only works in Sydney; other regions refuse it. Groq on your plan hits its rate limit after a few calls. Options to look into: a key that works in a closer region (Mumbai), a paid Groq tier, or another fast host. Compare round trip times from India.

**Skills:** LLM inference cost model (prefill vs decode), streaming parsers, cache design.
**Expected:** −200 to −600 ms.

### ☐ 5. Instant path: simple commands without the AI
**Problem:** "Open Calculator" pays the same ~1–1.8 s as "summarize this page".

**Do:**
- Build an on-device intent router: embeddings with nearest neighbours, or a small trained classifier, plus a parameter extractor ("volume **40**", "open **Calculator**").
- Only use it when it's very sure; otherwise fall back to the AI.
- Build a test set: `commands.csv` plus 200+ ways of saying the same things, including Hinglish and typos.

**Target:** 0 wrong actions on the test set, and under 30 ms per command.

**Skills:** embeddings, classification, choosing confidence thresholds (precision vs recall), building a dataset.
**Expected:** simple commands go from ~1.8 s to ~0.3 s total.

### ☐ 6. Run actions on the Mac faster
**Problem:**
- 16 places call `osascript` as a new process each time, which measured 110–200 ms per launch (`SystemActions.swift`).
- Actions wait fixed times instead of until something actually happens: 250 ms after typing, 300 ms after a key press, 200 ms after a scroll, 150 ms after switching apps, 300–400 ms in `ActionExecutor+More.swift`.

**Do:**
- Run AppleScript inside the app (`NSAppleScript`, compiled once and cached), or use native APIs: `NSWorkspace`, CoreAudio for volume, Accessibility.
- Replace the fixed sleeps with waits that end when the change happens (Accessibility and `NSWorkspace` notifications), with a timeout as a safety net.

**Skills:** macOS internals, event-driven waiting instead of sleeping.
**Expected:** −100 to −400 ms per action.

### ☐ 7. Speech-to-text while you're still talking
**Problem:** speech-to-text only starts after release (~260 ms, plus upload).

**Do:**
- While the key is held, send finished pieces of speech (cut at natural pauses) to Groq. At release, only the last short piece is left to transcribe.
- Handle words that are cut in half at a boundary: overlap the pieces and merge the text.
- Accuracy must stay at Groq level. Whistle alone was rejected because it's less accurate.

**Skills:** streaming audio, segmenting speech, merging text.
**Expected:** 260 ms → about 100 ms after release, and more for long commands.

### ☐ 8. Plan before the user has finished
**Depends on #7.** When a partial transcript stays stable (for example "open calculator" during a pause), start planning in the background. At release, if the final text matches, the plan is already done. If it doesn't, throw it away.

**Skills:** speculative execution, cancellation, the cost of wasted work.
**Expected:** hides most of the planning time on longer commands.

### ☐ 9. Make "keys down → recording" instant
**Problem:** for every command the app opens a new WebSocket, starts the audio engine, and the backend loads the voice-activity model again (`voice_factory` runs once per connection).

**Do:**
- Measure the time from keys down to the first audio chunk.
- Load the voice-activity model once when the backend starts.
- Keep the socket open between commands, and start only the microphone on key press. That keeps it private: the mic indicator shows only while you talk.

**Skills:** resource lifecycle, measuring startup cost.

### ☐ 10. Fix the slow "ask" flow (two AI calls)
**Problem:** "What's on my screen?" makes one AI call to plan, then the app reads the screen, then a second AI call to answer: about 2.4 s. Also, the app cuts the screen text to 500 characters (`APIClient.swift` `prefix(500)`, and backend `max_length=500`), so answers are based on very little of the screen.

**Do:**
- Raise the limit for `ask` observations (up to the backend's 8,000).
- For obvious questions, read the screen right away (or in parallel) and answer with a single AI call.

**Expected:** about −1 s on questions, and better answers.

### ☐ 11. Backend hot-path cleanup
- `TaskRepository._flush` rewrites the whole `tasks.json` file synchronously on every task change, inside the event loop. Measure it, then make it write in the background with batching, or append to a log.
- Turn on asyncio's slow-callback warning to find anything that blocks the event loop.
- Count how often a plan is rejected and retried, because each retry doubles the AI time. Reduce it with a stricter schema or by forcing valid output.

**Skills:** async I/O, profiling.

### ☐ 12. Cut the slowest 10% (tail latency)
**Problem:** p90 is 2.65 s against a 1.8 s median.

**Do:** hedged requests. If the AI hasn't answered by the p90 time, send a second identical request and use whichever finishes first. Measure the extra cost in tokens.

**Skills:** tail latency at scale, a known technique from Google.

### ☐ 13. Accuracy fixes (must stay green while optimizing)
- #5 "Force quit Xcode" is heard as "Poor Squid's Code". Fix with stronger vocabulary hints or by correcting app names after transcription (fuzzy match against installed apps).
- #24 "Play lofi music on YouTube" is planned as `search_web` instead of `play_media`. Fix in the prompt or add an example.
- Target: 30/30 correct in the benchmark.

### ☐ 14. Make it visible (portfolio)
- Add a `/metrics` endpoint with per-stage medians.
- Add a chart of `history.csv` over time.
- Write a blog post, *"From 3.7 s to 0.3 s: making a voice agent feel instant"*, with a timeline chart for each step.

---

## Suggested order
1 → 2 → 3 → 4 → 5 → 6 → 13 → 9 → 7 → 8 → 10 → 11 → 12 → 14

## Done log
| Date | Item | Before | After | Accuracy |
|---|---|---|---|---|
| 2026-11-29 | Push-to-talk: no send pause | 2.77 s | 1.25 s* | 25/30 |
| 2026-12-02 | Wispr-style hold (pauses don't cut, mic starts on key-down) | — | 1.8 s | 25/30 |

\* That run also had long-polling, which was later removed. Today's 1.8 s uses 400 ms polling.
