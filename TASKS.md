# iot-bot v2 tasks

Native Claude Code task tools were not available in the 2026-10-09 session, so tasks are tracked here.
Source of truth for decisions: `PLAN.md`. Build order: 1, 3, 2, 5, 6, 7 (4 = LLM, after planning).
Each numbered task gets a reviewer subagent before it is marked done.

Where things stand (2026-11-22): phases 1, D, 3, 2, 4, 6, 8, 9 and 10 are shipped; build 5be2697 runs on the
Pi. Left to build: Phase 7 (weekly report). Left for the user: D10 (reboot test). 6.6 dropped by the user.
4.12, 4.14, 4.15 and 6.5 closed 2026-11-22 from the live logs (Oct-Nov: 434 ok turns, no errors; /stats,
Pause and chat cards used; +30m never tapped, covered by tests).

Status: `[ ]` pending, `[~]` in progress, `[r]` built, in review, `[u]` shipped, waiting for the user's live check,
`[x]` done + reviewed, `[-]` dropped

## Phase 1 -- Foundation (done 2026-10-09)

| #   | Status | Task                                                                                                                                                                                              |
|-----|--------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1.1 | [x]    | Scaffold: uv + pyproject (py3.13, PTB 22.8, broadlink 0.19, python-dotenv), `.env` config (B16), gitignore real data + `*.example.json` (B23), pytest                                             |
| 1.2 | [x]    | Storage: atomic JSON store (tmp + fsync file/dir + rename, `.bak`, load `.bak` on parse failure), monthly JSONL event log                                                                         |
| 1.3 | [x]    | Device model: load devices.json + commands.json, pre-decoded bytes, data-driven feature allowlist (B2, B17), duplicate ids rejected (B19), per-device load errors never drop a room (B10)         |
| 1.4 | [x]    | Broadlink hub: async wrapper, per-RM lock, discover by MAC, per-device try at startup, rediscover + retry on failed send (B9), any RM with `send_data` (B7), idempotent-only retry, SP2/SP4 plugs |
| 1.5 | [x]    | Service layer: `Result{ok,data,warnings,conflicts,error}`, DeviceService.run (actor + surface, device_events JSONL), UserService (auth by id B5, add/delete with rechecks B13)                    |
| 1.6 | [x]    | Telegram layer on PTB 22 async: /start /ping /status /list /keyboard /on /off /d /user /adduser, compact string callback data (B18), HTML escaping (B11), error handler (B15), UI nits (B26-28)   |
| 1.7 | [x]    | Entry point + README rewrite for Pi/.env/tunnel (B22) + systemd unit example + local smoke run                                                                                                    |

## Phase D -- Deploy to the Pi in Docker (planned 2026-10-09; in-place upgrade on the real token)

Pi facts (D2): Pi 3 Model B, 1 GB RAM, 32-bit OS (glibc 2.23), Docker 20.10.7, libseccomp 2.5.1.
Why Docker: glibc 2.23 is too old for cryptography's armv7 wheel (needs 2.31) and Rust builds on 1 GB are not viable.
Docker 20.10.7 blocks clone3 with EPERM, so glibc 2.34+ images cannot start threads. Fix (proven on the Pi):
`deploy/seccomp-clone3.json` = moby v20.10.7 default profile + `clone3 -> SCMP_ACT_TRACE` (no tracer, so ENOSYS,
glibc falls back to clone). `errnoRet` is not honoured by this runc, hence TRACE.

| #   | Status | Task                                                                                                                                                                                                                 |
|-----|--------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| D1  | [x]    | Key login works                                                                                                                                                                                                      |
| D2  | [x]    | Read-only inspection (facts above)                                                                                                                                                                                   |
| D2a | [x]    | Cleanup: old containers and files on the Pi (99 MB -> 15 GB free)                                                                                                                                                    |
| D3  | [x]    | Runtime: Docker on the existing OS, custom seccomp profile (threads, clock, DNS, to_thread verified)                                                                                                                 |
| D4  | [x]    | Docker packaging in repo: Dockerfile (python:3.13-slim, uv, gcc for cffi in a build stage, uid 1001), `deploy/seccomp-clone3.json`, run script, `--check` + hub-only discovery mode, log cap; reviewer               |
| D5  | [x]    | Push `v2` branch to GitHub (branch only, no merge to master)                                                                                                                                                         |
| D6  | [x]    | Image cross-built on the PC (`deploy/docker.sh ship`, Pi Docker cannot build with the profile) and loaded on the Pi; `discover` in the container on the Pi: 2/2 RMs online in 10s. v2 not started (cutover deferred) |
| D7  | [x]    | Cutover to v2 on the Pi (steps kept outside the repo)                                                                                                                                                                |
| D8b | [x]    | 2026-10-12: user ran `sudo dpkg --configure -a` + reinstalled linux-firmware; all packages configured; boot files rebuilt (script/dtb same)                                                                          |
| D10 | [ ]    | Reboot test (user, when home): Pi boots on the rebuilt initrd, iotbot container comes back by itself, `/status` OK                                                                                                   |

Follow-up from the 3.1 review (a parseable-but-invalid file could replace a good `.bak`): fixed in 2.0.


## Phase 3 -- AC state engine (rescoped 2026-10-09, full auto, stop before cutover)

| #   | Status | Task                                                                                                                                                                                                                                                                                                            |
|-----|--------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 3.1 | [x]    | AC state model: frozen `AcState(power, mode=cool, temp 16-31, fan auto/1-4/quiet, vane auto/1-5/swing, powerful)`, strict validation (no bool/float/str-digit), `AcStateStore` cache in `state/ac_state.json` (damaged file -> start empty + warning); reviewed                                                 |
| 3.2 | [x]    | Mitsubishi 144-bit encoder + strict decoder (decoded state always re-encodes byte-exact) + Broadlink packet builder (capture-average timings, rounded ticks, frame twice, 0x0d05 end gap) + packet/pulse/frame parsers; reviewed                                                                                |
| 3.3 | [x]    | Golden tests: 6 captures byte-exact both ways, packet header, per-pulse timing vs the real remote (bits <= 100 us, header/gaps <= 160 us), 2 IRremoteESP8266 real-remote vectors. Not backed by a real capture: fan 2/4/quiet, vane 2-5, temps other than 22-24/26 (reachable only from Phase 2); reviewed      |
| 3.4 | [x]    | `AcService`: preset = decoded captured power_on; On = preset, Powerful = preset + powerful + fan auto, Off = last state powered off; per-AC lock across build/send/save; `DeviceService.send_ac_state` for Phase 2; `ac_state` in device_events; `AC_ENCODER=off` kill switch; `/status` aircon lines; reviewed |
| 3.5 | [x]    | Image `iotbot:8d23986` (= latest) shipped to the Pi, Pi clone at 8d23986, `discover` 2/2 online, encoder in the arm image gives the bedroom capture byte-exact. v2 not started, v1 untouched. STOPPED before D7                                                                                                 |

## Phase 2 -- Scheduling (full design, started 2026-10-10)

Design: PLAN.md "Scheduling design" + adversarial review outcomes. Backend first (2.1-2.5), UI after.
Ships (2.11) only after D7 and a few days of using the AC buttons.

| #    | Status | Task                                                                                                                                                                                                                                                                                                      |
|------|--------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 2.0  | [x]    | Store fix: `write_json_atomic` backs up the current file only if it parses AND passes `validate`; reviewed                                                                                                                                                                                                |
| 2.1  | [x]    | Schedule model + store: `schedules.json`, short ids, `rev`, limits (50 / 10 timers per device), AC action = AcState dict, typed steps on/off/adjust                                                                                                                                                       |
| 2.2  | [x]    | Time engine: weekly/once in Asia/Singapore, skip dates (fire-date semantics), paused_until, occurrence keys, pruning; DST-safe for any TZ_NAME, pause searched from its resume time; reviewed                                                                                                             |
| 2.3  | [x]    | Scheduler loop: own tick (sleep to next due, max 60s), never fire <= last fired, clock guard, startup missed detection, per-device action sequence, AC retry 3x/60s; NTP sync via adjtimex (verified on the Pi + container), adjust under the AC lock, no send without the started marker; reviewed twice |
| 2.4  | [x]    | Schedule service: plan/apply, list/get/update/delete, pause(filter, until)/resume, skip/unskip, `schedule_events` + revert, 7-day conflict simulation, agenda; replace only deletes clashes the user saw, edits rebuilt from the stored version, revert by change batch with the same checks; reviewed    |
| 2.5  | [x]    | Notifications: silent fire msg [Undo][Skip next][Pause] (10 min undo, superseded check), loud failure [Retry], edits-by-others, conflicts to both owners, broken device; Retry single-use + checks newer actions + never re-toggles, scheduler stops in post_stop; reviewed                               |
| 2.6  | [x]    | AC picker card (+/- temp, fan, vane, Powerful), reusable; reviewed                                                                                                                                                                                                                                        |
| 2.7  | [x]    | `/schedule` wizard: menu, steps, quick-pick + typed time, preview, conflict choice, "already passed tonight"; double taps safe, typed time waits for one message only; reviewed                                                                                                                           |
| 2.8  | [x]    | AC [Timer] fast path: Off in 30m/1h/2h/3h / At a time; per-device lock, clash re-checked inside the save; reviewed                                                                                                                                                                                        |
| 2.9  | [x]    | One-liner `/schedule add ...` + `/schedule tonight`; room names, in 2h, today/tomorrow; reviewed                                                                                                                                                                                                          |
| 2.10 | [x]    | User removal reassigns their schedules to the remover; orphans adopted on every removal, no rev bump; reviewed                                                                                                                                                                                            |
| 2.11 | [x]    | Shipped b4fed93 to the Pi 2026-10-12 14:43 (user chose not to wait). Next ship carries 6872a03 (wizard labels). Try untested AC states                                                                                                                                                                    |
| 2.12 | [x]    | Offline backlog gate (messages > 2 min old, taps queued at startup) + token scrubbed from logs; from the pre-cutover review of 8d23986                                                                                                                                                                    |
| 2.13 | [x]    | AC quick buttons -1C/+1C/Swing/Fan (last state, one change, never turns on, ends Powerful); AC screen shows last state sent; reviewed                                                                                                                                                                     |
| 2.14 | [x]    | Settings card on each AC: picker + [Send now] (may turn on, says so), back to the AC screen after sending; reviewed                                                                                                                                                                                       |

## Phase 6 -- Telemetry (planned 2026-10-12)

Design: PLAN.md "Phase 6 decisions". No push alerts, no /help notice.

| #   | Status | Task                                                                                                                                                                                               |
|-----|--------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 6.1 | [x]    | `iotbot/telemetry.py`: `Turn` in a contextvar, `TurnLog` -> monthly `turns-YYYY-MM.jsonl`, kept forever                                                                                            |
| 6.2 | [x]    | Application subclass wraps `process_update`: one line per update (crash + offline drop included), lag_s + total_ms                                                                                 |
| 6.3 | [x]    | Fill turns: intent from command/button, device service adds ir_ms + outcome; strangers `denied` (id, name, text); scheduler fires as surface `scheduler`; reviewed                                 |
| 6.4 | [x]    | `/stats [days]` (any approved user, default 7, max 365, in a thread): p50/p95 by surface, lag, % under 300 ms, failures by who, slowest 3 RM/plugs, strangers, offline drops, LLM health; reviewed |
| 6.5 | [x]    | Tests, README, reviewer per task; shipped 3347df5 -- user checks /stats (7 days, 1, 0, abc) on the live bot                                                                                        |
| 6.6 | [-]    | Speed (after Phase 4): time-until-feedback metric, why one IR send takes ~570 ms, fewer Telegram round trips                                                                                       |

## Phase 4 -- LLM assistant (planned 2026-10-13)

Design: PLAN.md "Phase 4 decisions". Ships in 3 waves, each after a reviewer and the user's OK.

| #    | Status | Task                                                                                                                      |
|------|--------|---------------------------------------------------------------------------------------------------------------------------|
| 4.0  | [x]    | Spike done 2026-10-13: 460-690 ms full turn from the Pi, 12/12 correct; see PLAN '4.0 spike results'                      |
| 4.1  | [x]    | LLM client: OpenAI-style tool calls, slot 1, health/busy check, 3 rounds / 20 s, strict tool-call validation, LLM_ENABLED |
| 4.2  | [x]    | Text routing (private chats, wizard rule), per-person lock + rate limit, chat context, tool registry (open for 5/7)       |
| 4.3  | [x]    | Confirm cards + Undo button (code-drawn, stale check by seq/rev, short callback tokens)                                   |
| 4.4  | [x]    | Home tools: home state, AC set/adjust, idempotent features, timers + schedules via wizard Draft                           |
| 4.5  | [x]    | Telemetry + replay log (turn fields, llm JSONL 90 days), /stats LLM section; WAVE 1 ship                                  |
| 4.6  | [x]    | Memory store: facts, house facts, recipes (Save card), tidy on write, guardrails, /memory                                 |
| 4.7  | [x]    | Diary search (events + own messages, forgotten filter); WAVE 2 ship                                                       |
| 4.8  | [x]    | Outside tool + /outside (NEA, AQI as aqicn, bands, cache, throttle, stale data)                                           |
| 4.9  | [x]    | Holidays tool (MOM list, eves, long weekends), PH marks on dates and schedule cards; WAVE 3 ship                          |
| 4.10 | [x]    | Tests throughout (fake LLM server, broken replies, no IR), README, reviewer per task; 914 pass at 202b35e                 |
| 4.11 | [x]    | Live-test fixes: answer + card for mixed asks, already-paused refused, no ids, fresh state, 2 new schedules per card      |
| 4.12 | [x]    | Live-test fixes (202b35e): list before change, said-time guard, 'which aircon?' asked in code, plain cards; user re-test  |
| 4.13 | [x]    | Security leftovers (202b35e): ADMIN_IDS (empty = all equal), private chats only, notices/Undo per recipient, NEA prune    |
| 4.14 | [x]    | Notice buttons follow state: Pause<->Resume, Skip next<->Don't skip, 'Now:' line, old notices redraw; same on /schedule   |
| 4.15 | [x]    | Timer [+30m] (rev-checked, clash -> preview) + [Cancel timer] on the saved timer, its card and chat done cards            |

## Phase 8 -- Presence (planned 2026-10-20/23)

Design: PLAN.md "Phase 8 decisions". No 24h test; offers on from the start (user, 2026-10-23).

| #   | Status | Task                                                                                                      |
|-----|--------|-----------------------------------------------------------------------------------------------------------|
| 8.0 | [-]    | 24h detection test: skipped by the user; tune from presence_events after ship                             |
| 8.1 | [x]    | `presence/net.py`: TCP-connect probe (refused/accepted/timeout = there), ARP table, sweep, fake LAN tests |
| 8.2 | [x]    | `/phone`: setup by Wi-Fi toggle, confirm, remove, arrival/departure toggles, delete my history            |
| 8.3 | [x]    | `presence/tracker.py`: home/away (15 min), arrival after 30+ min, restart = unknown, IP moves by sweep    |
| 8.4 | [x]    | On-since per aircon in ac_state.json (kept by changes while on)                                           |
| 8.5 | [x]    | Arrival offer: per-aircon buttons, last state powered on, Undo, expiry 30 min                             |
| 8.6 | [x]    | Departure offer: everyone set up, first tap wins, copies redrawn, silent 23-07, closes on return          |
| 8.7 | [x]    | `/status` "Home: N of M phones"; chat home state gets people_home (counts) and on_since                   |
| 8.8 | [x]    | Tests (fake LAN/clock, no IR), README, reviewer; shipped 2026-10-26 (5e28261)                             |

## Phase 9 -- Fixes from live use (planned 2026-11-17; telemetry review + replay eval; shipped 4069dcd 2026-11-20)

| #    | Status | Task                                                                                                      |
|------|--------|-----------------------------------------------------------------------------------------------------------|
| 9.1  | [x]    | Prompt: short on/off messages are orders; several changes get a call each; card waits for a second change |
| 9.2  | [x]    | Claim guard: first-person claims always, state claims when no tool ran; promises; "may have been" is fine |
| 9.3  | [x]    | No retry after a claim: "Nothing was changed"; already-set text points to /keyboard                       |
| 9.4  | [x]    | History: [HH:MM] times, reads kept as calls, a claim drops the answer it copied (never a card/question)   |
| 9.5  | [x]    | Later timer delete/pause/add joins the ready card when the message asks; "(made by X)"; "Could not add"   |
| 9.6  | [x]    | Timed setting change on an aircon that will be off warns; "powerful on"; no never-off note on timers      |
| 9.7  | [x]    | No-card notes (skip_card) + set_ac_now: the LLM decides from the person's own note; result + Undo         |
| 9.7e | [x]    | Eval of 9.7: 8/9 "now" ran; 2 of 4 orders without "now" also ran without a card; user decides             |
| 9.8  | [x]    | Logging: polling errors one line, build in startup line, 6 h heartbeat                                    |
| 9.9  | [x]    | Philips TV on/off added to Later                                                                          |
| 9.10 | [x]    | Timer dates: stamp dates as YYYY-MM-DD with "today"; date only for a later day; "on Sunday" is one-off    |

## Phase 10 -- Generated IR + device-agnostic chat; first device: bedroom Philips TV (planned 2026-11-22)

Decisions: 40 rounds of user answers (U1-U40), kept with the private plan. Main ones: TV codes generated
from a codeset (RC6), never learned; one chat tool `set_device` for every device (eval-gated); a TV only
switched when named; "off bedroom" asks with tap buttons unless a note says; Send anyway; one ship after
the real-TV test.

| #     | Status | Task                                                                                                     |
|-------|--------|----------------------------------------------------------------------------------------------------------|
| 10.0  | [x]    | Evidence: real remote's Mute capture as a test fixture; eval harness rebuilt on the real bot; baseline   |
| 10.1  | [x]    | iotbot/ir/packet.py (Broadlink packets, 30.45 us tick); Mitsubishi moved onto it, byte-identical         |
| 10.2  | [x]    | iotbot/ir/rc6.py: RC6 mode 0 frames + decode; golden test vs the real capture                            |
| 10.3  | [x]    | iotbot/ir/codesets.py: philips-rc6 power on/off (numbers checked in 10.12), discrete vs toggle           |
| 10.4  | [x]    | devices.json "codeset" entries build generated buttons; toggle never named power_on/off                  |
| 10.5  | [x]    | Toggle bit per press, expect_seq + lock, last send seeded after a restart                                |
| 10.6  | [x]    | Timers / schedules / one-liner only use discrete keys                                                    |
| 10.7  | [x]    | Chat: set_device (+ now twin) for aircons and TVs; TV only when named; Send anyway; Undo as aircon       |
| 10.8  | [x]    | "Which one?" taps + offer a note; TV timers / recipes / status / diary / away offer / stats; TV rules    |
| 10.9  | [x]    | Tests (fake hub, scripted LLM)                                                                           |
| 10.10 | [x]    | Eval: baseline 4069dcd vs new without/with TV: aircon 72/93 -> 81/93, no harm, TV all pass               |
| 10.11 | [x]    | Docs, two reviews + full 3-area review, all fixed; secret scan                                           |
| 10.12 | [x]    | Real-TV test: 61 does nothing, mute 13 works, toggle 12 turns it off and on from standby                 |
| 10.13 | [x]    | Shipped 5be2697 2026-11-22: rollback tag, devices.json backup, bedroom-tv added; user tested chat + keys |
| 10.14 | [x]    | Guarded power: on/off both send toggle 12; refused if the bot's own last send (12h) says so; Send anyway |
| 10.15 | [x]    | Model swap eval (2026-11-22): Inkling-2-Mini vs Qwen3.6-35B-A3B: 93/93 and 148/153, 0 harm, rerun same   |
| 10.16 | [x]    | Basalt server (2026-12-01): reasoning_effort low sent per request; no more orders without a card         |
| 10.17 | [x]    | Prompt tune for Basalt: 'Message:' line, temperature = aircon, no-card word in code; 90/93, 147/153      |

## Phase 11 -- /rain: radar map, next hour, 6 h outlook, laundry (planned 2026-12-05, one ship)

Decisions (user, 2026-12-05): replace Rain Korkor; /rain and any weather, rain or laundry question get
one GIF (last hour + 30 min forecast, island view, 5 km home ring, 6 h strip) with a code-built caption;
home = OUTSIDE_AREA centre, HOME_LATLON optional; % shown from day one, marked rough; record every 5 min,
30 days; 6 h outlook + drying score for exposed window poles; Open-Meteo asked for a fixed Singapore
point only; all approved users; alerts later. Research notes kept privately.

| #     | Status | Task                                                                                                     |
|-------|--------|----------------------------------------------------------------------------------------------------------|
| 11.0  | [x]    | Pi 3 benchmark in a throwaway container: numpy + Pillow (piwheels) +21 MB image, GIF 2.4 s, 47 MB peak   |
| 11.1  | [x]    | radar.py: data.gov.sg 70 km frame (never weather.gov.sg, ToU 6.2), geometry, 33 levels; optional API key |
| 11.2  | [x]    | Recorder in the bot: frame every 5 min, state/radar/ day folders -> zips, 30 days; logs/radar summary    |
| 11.3  | [x]    | Own base map from OSM coastlines (tools/make_basemap.py), island view, place names                       |
| 11.4  | [x]    | nowcast.py: one motion vector, slide forward, 25-member ensemble %; rain = level 8+ (gauge check)        |
| 11.5  | [x]    | outlook.py: Open-Meteo at a fixed SG point + NEA 2 h / 24 h text + radar, hourly max, 6 h                |
| 11.6  | [x]    | Drying score (exposed poles): evaporation from T, RH, wind, sun; rain veto; window + bring-in-by         |
| 11.7  | [x]    | rainmap.py GIF: map + 6 h strip, fixed palette, hatched forecast frames, holds; caption from code        |
| 11.8  | [x]    | /rain + chat: rain tool, the code-built card replaces the model's words; promise safety net              |
| 11.9  | [x]    | Backfill 110 days (PC, keyless), backtest: +0.15 Brier skill vs persistence (test 20 d); fit; Pi refits  |
| 11.10 | [x]    | Tests, reviews, chat eval (weather 54/54; aircon + TV suites vs 90/93, 147/153), docs                    |
| 11.11 | [x]    | Shipped 2026-12-05 (build 50b1c5f): Pi card 4.3 s cold, 61 MB peak; --check clean; secret scan; push     |
| 11.12 | [x]    | Sharp map: Telegram shrank the GIF to 320x236 at 40 kbit/s; now a 1954 px H.264 MP4 (own small ffmpeg)   |
| 11.13 | [x]    | Render at SCALE 9, smooth rain contours, palette with edge shades, 3x base map; built in the background  |
| 11.14 | [x]    | Per-module review (10 agents, 22 confirmed): card blocked as fake claim, night laundry line, + 20 minor  |
| 11.15 | [x]    | Shipped 7e02d4c: weather 54/54, skill +0.15 kept, Pi MP4 21 s in background, peak 180 MB; pushed         |
| 11.16 | [ ]    | Forecast to +60 min (archive: slide beats 'stays put' to 60, 0.01-0.02 past 90); same marking all frames |

## Later phases (coarse; split into numbered subtasks when started)

| # | Status | Task                                                                                            |
|---|--------|-------------------------------------------------------------------------------------------------|
| 3 | [x]    | AC state engine (done 2026-10-09, see Phase 3 table above)                                      |
| 2 | [x]    | Scheduling (shipped 2026-10-12, see Phase 2 table above)                                        |
| 6 | [x]    | Telemetry: shipped 3347df5; 6.6 speed dropped by the user 2026-11-22                            |
| 4 | [x]    | LLM: shipped in 3 waves (see Phase 4 table above)                                               |
| 7 | [ ]    | Weekly report + hours-run + kWh/SGD; habit nudges ('turn it on?', live); daily brief (opt-in)   |
| 5 | [-]    | Dropped 2026-10-20 by the user: run-time nudges and pre-schedule heads-ups (too noisy)          |
| 8 | [x]    | Presence: shipped 2026-10-26 (see Phase 8 table above)                                          |
| 9 | [x]    | Fixes from live use: shipped 4069dcd 2026-11-20 (see Phase 9 table above)                       |
| R | [~]    | /rain (Phase 11, see table above); proactive rain alerts are a later item                       |
| T | [x]    | Philips TV on/off: became Phase 10, shipped 5be2697 2026-11-22 (generated IR, guarded toggle)   |
