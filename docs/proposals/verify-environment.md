# Verification environment: why features go unchecked, and what this branch changes

Branch `verify-env-autoprovision`, 2026-12-13. Asked by 念誠: let the verification agent build the environment a tool
depends on, wire root and the API key into watch's production flow, and make sure the simulated hardware (screen,
keyboard, mouse, microphone) is complete. Nothing here was run on a cloud box: every change is covered by unit tests,
and section 5 is the pilot that checks it for real.

## 1. Why features are not checked (data/software, best run per record)

1,276 records: inference 19, service 192, function 522, install 189, unverified 353, failed 1.
2,232 features were not checked or failed. By cause:

| # | Cause | Features | Records | Example |
|---|---|---:|---:|---|
| 1 | Install-only runs (max_operations 0: 46 runs on 11/02, 8 on 11/04) | 193 | 52 | most of the 189 install-level records |
| 1b | Past the 4-feature cap (beyond_budget) | 44 | 28 | ansible |
| 1c | The agent never tried (empty note 301; budget or commands ran out; operator gave up) | 381 | 144 | anki |
| 2 | No LLM backend (provider key or a local server) | 236 | 122 | aar, anything-llm, 3toks |
| 3 | No service or network (database, server; replay has the network off) | 138 | 78 | agent-database-cli, agent-mini |
| 4 | A real third-party account | 134 | 61 | |
| 5 | Root, Docker, a build toolchain | 74 | 38 | act, bandwhich (cap_net_raw) |
| 6 | Screen, hardware, desktop parts | 129 | 80 | audacity (no input in the VM) |
| 7 | GPU, memory, disk | 96 | 43 | comfyui |
| 8 | The verdict, the replay, how the check was written | 749 | 371 | age, appflowy (passed in the agent's box, not the fresh one) |
| 9 | Tool broken or its docs wrong | 16 | 14 | himalaya (released binary lacks `mcp`) |
| 10 | Another OS | 2 | 2 | |
| 11 | Other (ROMs, game data) | 40 | 30 | |

Category 8 in detail: not_shown 454 (26 mention an LLM, 23 a server or database), "check did not pass in the log"
123, "no failed check in the log" 63, failed the fresh-box replay 49, sandbox test_failed 45, "too long for the
record" 25 (features.py:399, result.py:283).

Records still unverified (353): not_run 285 (no Linux guide 64, Linux desktop app 44, runnable but not run 39, GPU 36,
macOS only 27, Apple Silicon 26, Windows only 21, mac or Windows 14, web app 12, browser extension 2), needs_root 15,
needs_account 12, suspected_tool_fault 11, needs_more_resources 8, needs_toolchain 7, needs_container 6, needs_gpu 5,
gui_only 3, model_too_large 1.

## 2. Work lines that can run in parallel

| Line | Covers | What to do | Needs credit |
|---|---|---|---|
| L1 backlog and budget | 1, 1b, 1c (618 features) | Re-run the 52 install-only records with max_operations > 0; raise the 4-feature cap for records with more; look at why the agent stops (turn budget, command budget) | Modal minutes |
| L2 LLM backend | 2 (236), part of 8 | This branch: Ollama with qwen3:0.6b in the services box, and the metered key proxy | proxy: Anthropic tokens, capped |
| L3 services and network | 3 (138) | This branch: the dependency catalog routes aliases to the services pickfit runs. Next: let replay keep loopback services up | none beyond L1 |
| L4 accounts | 4 (134) | Test identities per service, set up by a person; or mark the feature untestable | a person's time |
| L5 root, Docker, toolchain | 5 (74) | This branch: the root VM in watch reruns, Docker and toolchain on request | EC2 |
| L6 display and hardware | 6 (129) | This branch: display on request; see section 4 for camera and speaker | none |
| L7 GPU and resources | 7 (96) | This branch: a T4 rerun with 16 GB memory and 8 GB disk | Modal GPU |
| L8 verdict and replay | 8 (749) | Done in code (3b): long checks kept, unsupported claims sent back, replay output kept. Left: re-judge or re-run the 454 not_shown (most are help, status or empty outputs from runs before 11/16) | model calls for a re-judge |
| L9 tool faults | 9 (16) | Report upstream | none |
| L10 other OS | 10 and the not_run macOS/Windows records | The tart (mac) and Windows lanes already exist | Mac rent, EC2 |

L8 is the largest and needs no cloud credit, so it can start first. L1 and L2 together cover about 850 features.

## 3. What this branch changes

- **The agent builds its environment** (`pickfit/verify/deps.py`). The agent's instructions now say: install without
  root first (`uv python install`, `npx node@X`, pip, npm, cargo, a release binary), then ask with
  `request_capability`, and report a gap only after a refusal. A catalog maps the names READMEs use (LM Studio,
  llama.cpp, PostgreSQL, MariaDB, Valkey, MinIO, docker-compose, CUDA, keyboard, mouse, rust, go) to the rule pickfit
  has. A package request stays a package, so sysdeps keeps its own refusals.
- **Ollama in the services box** (`services.py`). Ollama v0.40.22 (CPU only, the CUDA and ROCm libraries removed)
  with Qwen3-0.6B Q8_0 made into `qwen3:0.6b` at image build; both downloads are pinned by SHA-256.
  `pickfit-services start ollama` serves it on 127.0.0.1:11434 with the model store in the box user's home.
- **Grants policy switched on** (`grants_policy.json`, a protected file: changed because 念誠 asked).
  `"enabled": true`. New rules: service `ollama` (rerun, services box); system_package `cargo`, `rustc`, `rustup`,
  `golang`, `golang-go` (rerun, toolchain box); virtual_device `display` (rerun, display) and `gpu` (rerun, T4). The
  fallback texts now list what pickfit has. No new kind or reason code.
- **Root VM and reruns in watch** (`watch.py`). With `PICKFIT_ROOT_BOX=1`, a record that ended needs_root or
  needs_container starts in the full-privilege EC2 VM, and a rerun can add services, toolchain, a display, a T4 or
  the root VM. Only one record holds root VMs at a time.
- **Metered model key** (`pickfit/verify/llm_proxy.py`, `llm-proxy/`). A box gets a one-hour ticket, never a real key.
  The Worker checks its HMAC, forces `claude-haiku-5-5`, at most 1024 output tokens, low effort, no server tools; it
  stops a ticket at US$0.20 and everything at US$5 a UTC day, and allows 20 requests a minute per ticket. Without
  `PICKFIT_LLM_PROXY_URL` and `PICKFIT_LLM_PROXY_SECRET` the provider refuses and points the agent to Ollama.
  Anthropic's Messages API only; OpenAI-style tools use Ollama.

## 3b. Second round (12/13): what needs no credit

What could be fixed in code without a run. None of it changes a stored record: each takes effect on the next run.

- **Long checks are kept** (`result.fold_check`). A passing check over 500 characters that cannot be split at `&&`
  used to be dropped ("too long for the record", 25 features, 12 of them after 11/16 although the guide warned).
  Now an example check becomes a setup step that writes it to `~/.pickfit/checks/<hash>.sh` and the command
  `bash ~/.pickfit/checks/<hash>.sh`; a probe tool call keeps its probe line and moves `--args` into a JSON file
  passed with the new `mcp_probe --args-file`. Kinds the replay reads from the command text (version, generation,
  a launch, an operation, a listen, a handshake) are never folded.
- **Unsupported feature claims go back to the agent once** (`agent.py` finish). Until now finish went back only for
  the level or for features not reported at all, so a claim the log did not support ended the run with commands
  left: 123 "did not pass in the log" and 63 "no failed check in the log". Now these, a checked feature whose every
  check prints only a usage text or nothing (`features.weak_check`), and a feature left not_attempted with 3 or more
  commands to spare (381 never tried) are listed in one send-back. Install-only runs are left alone.
- **A replay failure keeps what the fresh box printed** (`features.coverage`). The 40 "did not pass again in a fresh
  box" features say only that; the note now ends with the fresh box's output, so the cause can be read later.
- **The confidence test that failed on main** (`tests/test_coverage.py`) now applies b3.v8's new-record discount
  (`score.new_confidence`, 0.85 while standing is "new"), which web.v1 does not have. The stored records were right.

Not done here, because it needs a run or a person: re-judging the 454 not_shown features (a model call each),
re-running the 52 install-only records, and anything in section 4 that needs a new box image.

## 4. Hardware audit

| Device | State | Where |
|---|---|---|
| Screen | Xvfb 1280x800 (1920x1080 with PICKFIT_GUI_DESKTOP), no window manager, no GPU | gui.py |
| Keyboard, mouse | XTEST through xdotool, as the display uid | gui_operate.py |
| Clipboard | xclip | gui_operate.py |
| Microphone | PulseAudio null sink, its monitor remapped as `pickfit_mic`; flite speaks fresh words | audio.py |
| Speaker | Apps play into `pickfit_speaker`, but nothing checks what they play | missing check |
| Camera | none | missing |
| Window manager | none (dialogs and focus can misbehave) | missing |
| Gamepad, USB, serial, Bluetooth | none | refused with a clear reason |

Proposed next, not in this branch because each touches the box image or `limits.py` probes:

1. **Speaker check**: record `pickfit_speaker.monitor` with `parec` during an operation and count it as output when
   its level passes a threshold. Fits audio.py; needs a verdict rule for "the app made sound".
2. **Camera**: in the root VM, `v4l2loopback` plus `ffmpeg` feeding a test pattern with fresh random text, found by
   OCR in what the app saved. In the web lane, Chromium's fake media device. Both need a real box to test.
3. **Window manager**: a minimal one (e.g. openbox) as an option of the display box, compared on a sample of GUI
   records before it becomes the default.

## 5. Pilot (needs 念誠's yes: it spends credit)

| Step | What | Cost (estimate) |
|---|---|---|
| E1 | Build the services image; confirm both Ollama SHA-256 values and that `qwen3:0.6b` answers | Modal build, under US$1 |
| E2 | Run tests/test_verify_limits.py's services check in a real box (it now expects Ollama's port too) | under US$1 |
| E3 | Re-run 20 records from categories 2 and 3 with the policy on | about US$10 |
| E4 | Deploy llm-proxy (D1, two secrets) and run 10 records that need a provider key | under US$5 tokens |
| E5 | Re-run the 15 needs_root and 6 needs_container records with PICKFIT_ROOT_BOX=1 | EC2, about US$10 |
| E6 | Re-run 10 GPU records on a T4 and check 16 GB memory and 8 GB disk are enough | about US$15 |

Total under US$45, within the US$150 cap set earlier.

## 3c. Third round (12/14): cost and depth of a re-run

- **Where the money went.** The 1,087 stored runs cost US$151. Since 11/16 every run is Claude Opus: on a plain
  Linux box (modal-gvisor) a run's model and judges average US$0.245 (163 runs), so a record re-run is about US$0.35
  with the boxes, not the US$0.25 that section 6 first assumed from older, cheaper models. Opus also checks the most:
  54% of listed features after 11/16, against 22-28% for the Muse Spark runs before, so it is the cheapest per
  feature checked (about US$0.11). Runs that end unverified cost US$6 in all, so routing them away would save little.
- **A re-run starts from the record** (`--prior`, `batch.prior_runs`, `agent.render_prior`). The agent is told the
  install steps that worked last time, to try first, and each listed feature that run left unchecked with its reason
  code (F-numbers as the task lists them). Only pickfit's own structured record goes in: no note or excerpt a model
  wrote. It must still check every feature, since the record keeps the best run. Fewer turns go to rediscovering the
  install, and the turns left go to the open features; the sample re-run measures by how much.
- **The sample is a list, not a judgment call** (`scripts/rerun_sample.py`, $0). It sorts each record's latest
  modal-gvisor run into judged_out (237), never_tried (41) and install_only (67), counts only features this branch can
  now reach (not an account, a service or hardware), and takes the records with the most first, in proportion. It
  prints the estimate and writes the repo list for `pickfit verify --batch 50 --runner modal --force --prior
  --repos-from FILE`. The 50 it picks hold 186 features in reach, about US$17.75, or US$0.095 a feature.

## 6. What is left, and all of it costs credit (12/13; re-estimated 12/14)

| Item | Records | Estimate | Why |
|---|---:|---:|---|
| Pilot E1-E6 (section 5) | about 60 | under US$45 | proves the branch on real boxes first |
| Sample re-run with this branch | 50 | about US$18 (US$13 buys 37) | measures how much the send-back, the long-check fold and `--prior` recover before spending more |
| Re-run the rest of category 8 (not_shown, unsupported claims, replay, too long) | 360 | about US$126 | the stored outputs are only 300-character excerpts, so a re-judge without a re-run is not possible |
| Re-run records with features never tried | 144 | about US$50 | |
| Re-run the install-only records | 52 | about US$18 | |

The three re-runs overlap: 528 records in all, about US$185. The first estimate (US$130) used the mean model cost of
all 1,087 runs, US$0.14, mostly Muse Spark before 11/16; the runs now use Claude Opus, US$0.245 on a plain Linux box
(section 3c), plus about US$0.11 of sandbox time for the agent's box and the fresh box. `--prior` should lower it; the
sample re-run says by how much.
