# Simulator performance on the Yoga Pro 7: requirements and design

| | |
| --- | --- |
| Status | Working on the target laptop. Results, gaps and open work are in section 9. |
| Date | 2026-12-12 |
| Target machine | Lenovo Yoga Pro 7 14APH8, Windows 11 Home, WSL 2 |
| Goal | The iPhone simulator feels as smooth and responsive as Apple's Simulator on a Mac |

## 1. Summary

The simulator is slow because the CPU is drawing every pixel. WSL 2 doesn't give Linux a Vulkan driver that x86sim accepts, so x86sim falls back to `llvmpipe`, a software renderer. The Radeon 780M does nothing.

**The plan is to send the simulator's GPU work to a small Windows helper that uses the real AMD driver.** An open x86sim pull request, [#329](https://github.com/x86sim/x86sim/pull/329), does this. It was opened on 2026-12-12, is unmerged and shows no CI results, so we build it ourselves from a pinned commit and test it before relying on it.

Three smaller limits would still hold the simulator back with a working GPU: the viewer defaults to 30 fps, the phone renders more pixels than this screen can show, and app builds read source files across the slow Windows/Linux boundary.

Everything stays inside Windows. Native Linux was considered and ruled out, so if the helper misses the targets, the next steps are less copying, newer helper versions and lower display settings (phase 4).

The old Ubuntu WSL disk was a 0-byte file (section 3.3), so Ubuntu had to be rebuilt first.

### What "like a Mac Pro" can and can't mean

| Area | Can it match? | Why |
| --- | --- | --- |
| Scrolling, animations, taps | This is the target | x86sim publishes at most 60 fps by default. Reaching that is mostly GPU and transport work. |
| App builds | Probably close | Swift compiles natively on this CPU. |
| CPU-heavy app code | No | iOS code is ARM64. An Apple silicon Mac runs it directly; here it is translated to x86. |
| Heavy 3D and Metal compute | No | The 780M is a laptop integrated GPU, and each frame also crosses between Windows and Linux. |

## 2. The machine

Read from the laptop on 2026-12-12.

| Part | Value | Consequence |
| --- | --- | --- |
| CPU | Ryzen 7 7840HS, 8 cores / 16 threads | Newer than the Ryzen 7 5800H behind the README benchmarks |
| GPU | Radeon 780M, AMD driver 26.11.2 | Vulkan **1.4** on Windows |
| RAM | 32 GB fitted, 27.7 GiB usable, 11.6 GiB free when checked | Shared by Windows, WSL and the GPU |
| Screen | 2560×1600 at 90 Hz | Too short to show a 2868-pixel-tall phone screen 1:1 |
| Disk | One 512 GB NVMe, 97 GiB free | Enough for a rebuild, but no second drive for backups |
| WSL | 2.7.8, kernel 6.18.33.1 | `.wslconfig` sets only `nestedVirtualization=true` |
| Power | "Best performance" on AC, Balanced on battery | Measure on AC only |
| Build tools | VS 2022 with MSVC 14.44 and the Windows SDK; no Rust | Only Rust is missing for the Windows helper |
| Stability | 13 unexpected shutdowns in 30 days: 6 blue screens (`0x139`, 12–16 November) and 7 since then with no crash code, which fits power loss or a freeze | A real risk to the WSL disk |

## 3. Findings

### 3.1 Baseline from 2026-12-11

Taken from the setup session logs: x86sim 0.12.9, iPhone 18 Pro Max, iOS 27.2.

| Measurement | This laptop | README laptop (weaker, native Linux) |
| --- | ---: | ---: |
| Renderer | `llvmpipe` (CPU) | Radeon Vega (GPU) |
| Screenshot median, full resolution | 1,465 ms | 232 ms |
| Screenshot median, `fast` fidelity | 1,164 ms | not published |
| Restart to Home Screen | 12.9 s (`fast`) | 30.5 s |
| Scrolling frame rate | **never measured** | "60fps" claimed |

Boot time looks fine, though simbox still listed the phone as "starting" just after that 12.9 s, so Phase 0 re-measures it. Drawing is the problem.

The benchmark did report "Peak 1s FPS: 1.0", but that isn't a rendering speed. x86sim re-sends an unchanged screen at most once a second, and `simbox native benchmark` never moves the screen. We need a better benchmark before we can claim any improvement (FR-2).

### 3.2 Bottlenecks, in expected order of impact

| # | Bottleneck | Evidence | Fix |
| --- | --- | --- | --- |
| B1 | CPU rendering | `GPU: CPU (llvmpipe)`. #329's author measured UI compositing at 3.9–4.9 s on `llvmpipe` against 0.61 ms of GPU time through the bridge, on a faster desktop with an RX 6750 XT. | Windows Vulkan helper |
| B2 | Viewer asks for 30 fps | `engine.js`: `this.fps = p.fps ?? 30`. The server accepts up to 60. | Set the viewer to 60 fps |
| B3 | Too many pixels | The phone renders 1320×2868; this screen is 1600 pixels tall. | Render at 2x (880×1912), 44% of the pixels |
| B4 | Frames copied between Windows and Linux | No shared GPU memory across the boundary. At 60 fps, uncompressed: 908 MB/s at 3x, 404 MB/s at 2x. #329 measured 1.2–1.7 GB/s on its author's PC. | 2x rendering plus #329's compression and skipping |
| B5 | Source files on `/mnt/c` | The 2026-12-11 app build read its project from the Windows drive. | Build from a copy on the Linux disk |
| B6 | Engine limits | Devices default to a 40 MB/s disk cap and CPU weight 40. It is **unverified** whether the disk cap takes effect under WSL. | Test, then raise if it matters |
| B7 | ARM64 translation | Inherent to x86sim. 0.13.1 includes a "translator speed batch". | Upgrade to 0.13.2 and keep AOT current |

### 3.3 The WSL disk is gone

- `ext4.vhdx` is 0 bytes with no allocated extents, last written 2026-12-11 23:39:52. WSL fails with `0x80070570`.
- Windows then logged an unclean shutdown and a Startup Repair on 2026-12-12. Either could be responsible; the logs don't prove which.
- No shadow copy was visible without admin rights, and no other copy of the disk was found on C:.
- Lost with it: the simulator, iOS runtime, imported Xcode parts, Swift SDK, build output, and anything else kept in that Ubuntu since November 2025.
- App source under the Windows user folder is unaffected. `Xcode.xip` is no longer on C:, so it must be downloaded again.

Recovery is unlikely but not ruled out. **Anything written to C: lowers the odds**, so decide whether to attempt it before the rebuild.

### 3.4 Can the Radeon meet x86sim's requirements?

| Route | Vulkan | Result |
| --- | --- | --- |
| Mesa Dozen inside WSL (tried 2026-12-11) | 1.2 | Rejected: x86sim requires 1.3 |
| **AMD driver on Windows** | **1.4** | All 67 required features and all 3 required extensions reported. The descriptor limits checked are far above the minimum. |

This compares `vulkaninfo` output with `floor.rs` in x86sim's pinned graphics library. Formats and memory types weren't compared, so `mtlvk.exe --list-gpus` is the deciding test (Phase 1).

## 4. Requirements

The numeric targets are proposals. No Mac was measured. Measure on AC power at 2x scale, with the viewer open and no build running.

### 4.1 Performance

| ID | Requirement | Target | Minimum |
| --- | --- | ---: | ---: |
| PR-1 | Frames published while scrolling Settings | ≥ 55 fps | 45 fps |
| PR-2 | 90th-percentile frame gap while scrolling | ≤ 25 ms | 34 ms |
| PR-3 | Frames decoded in the Windows browser while scrolling | ≥ 55 fps | 45 fps |
| PR-4 | Tap to first changed frame, median | ≤ 100 ms | 150 ms |
| PR-5 | Screenshot median | ≤ 400 ms | 700 ms |
| PR-6 | GPU stalls over 1 s in a 10-minute session | 0 | 0 |
| PR-7 | Warm boot to Home Screen | ≤ 15 s | 30 s |
| PR-8 | One-file Swift change: build, install and launch | Baseline first, then halve it | No slower than baseline |

### 4.2 Functional

| ID | Requirement |
| --- | --- |
| FR-1 | The simulator renders on the Radeon 780M from Windows + WSL 2, without dual-booting. |
| FR-2 | A repeatable benchmark drives real scrolling and reports fps, frame gaps and GPU wait. It must never report an idle screen as a frame rate. |
| FR-3 | If the helper is missing or fails, the simulator still boots on the CPU and simbox says so clearly. |
| FR-4 | One command switches between GPU and CPU rendering. |
| FR-5 | `doctor` and `host tune` give advice that is correct on WSL. Once an AMD GPU is listed through the helper, the current code would suggest `/dev/udmabuf`, which can't help here. |
| FR-6 | Liquid Glass transparency and motion stay on by default. Reducing them is the user's choice. |
| FR-7 | The whole setup can be rebuilt from a written procedure, and a backup is restored successfully once. |

### 4.3 Constraints

| ID | Constraint |
| --- | --- |
| C-1 | Follow `AGENTS.md`: Python standard library only, strict typing, module layering, and every listed check passing. |
| C-2 | Native Linux, cloud and CPU-only behavior must not change. WSL code runs only when WSL is detected. |
| C-3 | Never commit Apple files or helper binaries. `mtlvk` is GPL/LGPL and simbox is MIT, so `mtlvk` stays a separate program. |
| C-4 | Pin third-party code to an exact commit and read the diff before running it. |
| C-5 | No open network ports: use the helper's `--stdio` mode, not TCP. |
| C-6 | simbox never changes Windows settings, `.wslconfig` or power plans by itself. It prints the suggested change. |
| C-7 | The Apple licensing limits in [NOTICE.md](../NOTICE.md) still apply. Faster rendering doesn't change them. |

## 5. Options considered

| Option | Strength | Weakness | Decision |
| --- | --- | --- | --- |
| **A. WSL + Windows Vulkan helper** | Stays in Windows, uses the real AMD driver | New, unmerged code; every frame is copied | **Chosen, behind a go/no-go gate** |
| B. Native Linux (dual boot or external SSD) | Highest ceiling: no frame copies, and the README's 60 fps claim is on a weaker AMD laptop | Rebooting to switch, partitioning or buying a drive | Rejected by the laptop's owner |
| C. Mesa Dozen in WSL | No Windows helper | Fails x86sim's Vulkan 1.3 minimum | Rejected |
| D. Tune CPU rendering | Low risk | 2x scale cut screenshot time by only 21% | Rejected as the main fix |
| E. macOS VM | Full macOS | Heavier than x86sim, and needs a GPU driver WSL doesn't provide | Rejected |

## 6. Design

### 6.1 How a frame travels

```mermaid
flowchart LR
    subgraph WSL["WSL 2 (Ubuntu)"]
        APP["iOS app<br/>ARM64, translated"] --> MH["metalhostd"]
        MH --> LX["mtlvk<br/>bridge mode"]
        RING["Frame ring<br/>max 60 fps"] --> HUB["x86sim serve<br/>H.264 encode"]
    end
    subgraph WIN["Windows"]
        EXE["mtlvk.exe --stdio"] --> GPU["Radeon 780M<br/>Vulkan 1.4"]
        BR["Browser viewer"]
    end
    LX -- "commands + changed pages" --> EXE
    EXE -- "finished pixels" --> LX
    LX --> RING
    HUB -- "localhost" --> BR
    BR -- "taps, keys" --> HUB
```

Only the two `mtlvk` programs are custom. Everything else is the official x86sim 0.13.2 release.

### 6.2 The GPU helper

- **Source:** x86sim PR #329 at commit `b202a718f248c026597bb4a68441534d132f6cb8`. Its base is exactly the v0.13.2 release commit, so it should match the official AppImage.
- **Two builds from that commit:** Linux `mtlvk` inside Ubuntu, and `mtlvk.exe` on Windows with Rust and the installed MSVC tools.
- **Location:** the Linux helper goes under `SIMBOX_HOME`; `mtlvk.exe` goes on the Windows drive under `%LOCALAPPDATA%\simbox\`.
- **Connection:** two existing settings, with no AppImage changes:
  - `X86SIM_MTLVK` selects our Linux helper.
  - `MTLVK_WIN_EXE` tells it where `mtlvk.exe` is.
- **Opt-out:** `MTLVK_REMOTE=0`, or setting the device's GPU to `cpu`.

Phase 1 must confirm that both settings reach the helper when the simulator starts from the web hub as well as from the CLI.

PRs [#330](https://github.com/x86sim/x86sim/pull/330) and [#332](https://github.com/x86sim/x86sim/pull/332) also reduce copying, but both conflict with #329 in `conn.rs`. Start with #329 alone, and merge them only if measurements show copying is still the limit.

### 6.3 Display settings

1. **Render at 2x with effects on.** `fidelity fast` sets 2x but also turns on Reduce Motion and Reduce Transparency, so turn those two off again afterwards with `x86sim ui`. Use 3x only for pixel-exact screenshots.
2. **Set the viewer to 60 fps and the JPEG codec.** The browser remembers both per site, so it is a one-time step in the viewer.
3. **Why JPEG.** The hub encodes H.264 on one CPU thread. That thread is full at 880 pixels wide and delivers only 19 fps. JPEG delivers every frame the phone draws. It needs 20–43 Mbit/s, which is fine on the same computer but not over a slow network.

### 6.4 WSL settings

Starting values to test, not known optimums. `.wslconfig` affects every WSL distro.

| Setting | Start with | Compare against |
| --- | --- | --- |
| `memory` | 10 GB, because Windows runs out of commit at 14 GB | 8 and 12 GB |
| `processors` | 12, leaving 4 threads for the helper and browser | 16 (today's default) |
| x86sim `io_max` | 40M default | 400M |
| x86sim `cpu_weight` | 40 default | 100 |
| Sparse disk | Off | Not tested: avoid extra risk to the disk |

Keep a setting only if it improves a section 4.1 number by more than run-to-run variation.

### 6.5 Builds

Keep the app's Git repository on Windows as the source of truth, and build from a second clone on the Linux disk. Keep one DerivedData folder so builds stay incremental. Time the same one-file change from both locations to confirm the gain.

### 6.6 simbox code changes

Phases 1 and 2 need no simbox changes. These make a proven setup permanent.

| Change | Where | Serves |
| --- | --- | --- |
| `is_wsl()` from the kernel release string | `core/host.py` | C-2 |
| Find, verify (SHA-256 manifest) and enable the two helpers; explicit user settings win | new `native/wsl_gpu.py`, used by `_build_x86sim_env` in `native/models.py` | FR-1, FR-3 |
| `simbox native gpu-bridge status\|register\|disable` | `cli/native.py` | FR-4 |
| Describe the bridge as its own GPU transport | `describe_gpu_transport` in `native/models.py` | FR-5 |
| WSL checks for renderer, `.wslconfig` and source location; hide `/dev/udmabuf` advice | `doctor.py`, `turbo/host_tune.py` | FR-5 |
| `benchmark --drive scroll`: swipe during measurement and parse the frame gaps and GPU wait that x86sim already prints | `native/client.py`, `native/models.py`, `cli/formatting.py` | FR-2 |
| Update the verified x86sim baseline to 0.13.2 after testing | `compat.py` | B7 |

Tests use fake `/proc` files and stub programs, so CI needs neither WSL nor a GPU. They must cover: not WSL, helper missing, checksum mismatch, user override, and helper crash followed by CPU fallback.

### 6.7 Protecting the WSL disk

- Run `wsl --shutdown` before shutting down, and before leaving the laptop asleep on low battery.
- Once the setup works, save it with `wsl --export`. Keep a copy off this laptop, since C: is the only drive.
- Keep no unique files in Ubuntu. Push code to Git.
- Investigate the unexpected shutdowns separately. Until they stop, the disk can be lost again.

## 7. Plan

### Phase 0: Rebuild

1. Replace the broken distro with Ubuntu 24.04. The owner confirmed there was nothing to recover.
2. Install the build tools.
3. Install simbox and x86sim 0.13.2, import a freshly downloaded `Xcode.xip`, and fetch iOS 27.2 (`24B8117`). simbox's disk guard wants 45 GB free.
4. Boot on the CPU and record the true baseline with scripted scrolling.

**Done when** every section 4.1 row has a CPU-rendered number.

### Phase 1: Prove the GPU path

1. Read the #329 diff, then build both helpers from the pinned commit.
2. Run `mtlvk.exe --list-gpus` and `mtlvk.exe selftest` on Windows. This part doesn't need WSL, so it can run before Phase 0.
3. Run `mtlvk --list-gpus` in WSL and confirm it shows the Radeon.
4. Boot the phone and check the Home Screen, Settings, Safari and your own app for drawing errors.

**Go/no-go:** the Radeon is listed as usable, the self-test passes, and the phone boots on it without visual errors. Otherwise go to Phase 4.

### Phase 2: Tune

Change one thing at a time, with at least three runs each:

1. GPU at 3x, then at 2x with effects on.
2. Viewer at 60 fps.
3. The section 6.4 settings.
4. Build location.

**Go/no-go on PR-1 at 2x:**

| Result | Next step |
| --- | --- |
| ≥ 45 fps | Continue to Phase 3 |
| 25–44 fps | Use GPU-wait and sync timings to find the limit. If it is copying, try #330 and #332. Re-test once. |
| < 25 fps | Go to Phase 4 |

### Phase 3: Make it permanent

1. Implement section 6.6 in small pull requests, starting with the benchmark.
2. Document WSL setup in the README.
3. Export the working distro and test restoring it under a different name.
4. Switch to the official x86sim release once #329 or an equivalent ships.

### Phase 4: If the targets are missed

All of these stay in Windows and WSL. Try them in order and re-run the same benchmark after each:

1. Merge the copy-reducing work from #330 or #332 onto #329.
2. Lower the cost per frame: 2x scale with Reduce Transparency on, then a phone with a smaller screen.
3. Re-test newer #329 commits and x86sim releases as they come out.

If #329 doesn't work at all, CPU rendering at 2x is what remains until x86sim supports this another way.

## 8. Risks

| Risk | Likelihood | Response |
| --- | --- | --- |
| #329 fails on the AMD Windows driver for this GPU | Medium: its author tested a different AMD card | Phase 1 finds out before any simbox work |
| Round trips between Windows and Linux keep it under 45 fps | Medium: x86sim allows one frame in flight by default | 2x scale, then Phase 4 |
| The laptop crashes and destroys the disk again | High until the crashes are fixed | Section 6.7 |
| Unreviewed third-party code runs on Windows | Medium | Pinned commit, diff review, no open ports, run only your own apps |
| Memory pressure with a browser, builds and the simulator | Medium | Memory tests in 6.4; `turbo freeze` when idle |
| #329 changes or is rejected upstream | Medium | The pinned commit keeps working with 0.13.2, but x86sim upgrades wait |

## 9. Decisions and progress

Decisions made on 2026-12-12:

1. **Old Ubuntu disk:** nothing to recover, so it was replaced.
2. **Unmerged code:** building and running the pinned #329 commit is approved.
3. **Native Linux:** ruled out.

Progress:

| Step | Result |
| --- | --- |
| Read the full #329 diff | Done. It starts only the configured `mtlvk.exe`, and TCP mode listens on loopback unless overridden. |
| Build `mtlvk.exe` (Rust 1.100.1, MSVC) | Done |
| `mtlvk.exe --list-gpus` | Radeon 780M, `usable: true`, chosen automatically |
| `mtlvk.exe selftest` | PASS |
| Ubuntu 24.04, simbox, x86sim 0.13.2, iOS 27.2 runtime | Installed |
| Radeon visible in WSL | Yes, from a shell, through simbox and from a systemd user scope |
| iPhone 18 Pro Max boots on the Radeon | Yes. Home Screen, Settings, Safari, and the first screens of Maps, Photos and Calendar draw with no visible errors. |
| iOS pre-translation | Complete, 1729 of 1729 chunks |
| GPU bridge on by default in simbox | Done: `simbox native gpu-bridge`. It survives closing the terminal that started it. |
| `doctor` and `gpus` name the bridge instead of suggesting `/dev/udmabuf` | Done. `host tune` is unchanged. |

### Results

All on AC power with the iPhone 18 Pro Max. The scrolling test swipes up and down in Settings.

| Setup | Best one-second fps | Median gap between frames |
| --- | ---: | ---: |
| CPU, 3x (before) | 22–24 | 47–52 ms |
| GPU, 3x, two frames in flight | 45–47 | 23 ms |
| GPU, 2x, one frame in flight | 47–50 | 21–23 ms |
| **GPU, 2x, two frames in flight (simbox default setup)** | **51–56** | **19–21 ms** |

On battery the same phone drops to 26–27 fps at 2x, because Windows holds the CPU below 60% of its speed.

What reaches a client on Windows while scrolling, with the hub's video at 60 fps unless noted:

| Codec and width | Average fps |
| --- | ---: |
| H.264, 608 wide, 30 fps (viewer default) | 30 |
| H.264, 608 wide | 46 |
| **JPEG, 608 wide** | **50** |
| H.264, 880 wide | 19 |
| JPEG, 880 wide | 46–50 |

608 is about what the viewer asks for on this screen. These hold after a full restart of Ubuntu (38 s to a usable link), but the first scrolling test after that restart averaged only 37 fps before settling at 49–51.

| ID | Target / minimum | Result |
| --- | --- | --- |
| PR-1 Scrolling | 55 / 45 fps | 51–56 fps at best, 45–50 on average including pauses between swipes. Minimum met. |
| PR-2 90th-percentile gap | 25 / 34 ms | 23 ms. Met. |
| PR-3 Frames in the browser | 55 / 45 fps | 50 fps received. Measured with a test client, not by counting frames a browser decoded. |
| PR-4 Tap to changed picture | 100 / 150 ms | 71 ms median, 55–86 ms over 12 taps. Met, excluding the browser's own decoding and drawing. |
| PR-5 Screenshot | 400 / 700 ms | About 630 ms with simbox, 186 ms with x86sim directly. Minimum met. |
| PR-6 GPU stalls in 10 minutes | 0 | Not measured |
| PR-7 Warm boot | 15 / 30 s | About 25 s. Minimum met. |
| PR-8 One-file Swift change | Halve the baseline | Not measured |

App switching reached 42 fps at best, with a 90th-percentile gap of 92 ms, so it is still visibly less smooth than scrolling.

PRs #330 and #332 were not tried: the minimum is met without them, and both conflict with #329.

### Still open

- PR-6 and PR-8, and the app-build location in section 6.5.
- `benchmark --drive scroll`, WSL advice in `host tune`, the `compat.py` baseline and README notes from section 6.6.
- A tested `wsl --export` backup (section 6.7). Until then a disk failure means rebuilding everything again.
- The `cloud-compatibility` check runs only in CI and has not run on these changes.

Problems found on the way:

- **Windows runs out of commit, not RAM.** The limit is about 33 GB and other apps use about 20 GB. With WSL at its default 14 GB this stopped WSL from starting processes. `.wslconfig` now sets `memory=10GB` and `swap=8GB`.
- **Preparing a new runtime needs a lot of memory.** x86sim runs up to six `ipsw` processes at over 2 GB each. Run the first device creation under `taskset -c 0-3` to limit it to two.
- **`simbox native create` timed out after 60 s** during that step and left a half-made device. The limit is now 30 minutes.
- **Screenshots can't be saved to `/mnt/c` with `simbox native screenshot`**, because it requires private folder permissions there. Save inside Ubuntu instead.

## 10. Sources

- x86sim [#329](https://github.com/x86sim/x86sim/pull/329), [#330](https://github.com/x86sim/x86sim/pull/330), [#332](https://github.com/x86sim/x86sim/pull/332) and [release 0.13.2](https://github.com/x86sim/x86sim/releases/tag/v0.13.2), read on 2026-12-12
- x86sim v0.13.2 source: `docs/METAL.md`, `docs/LIMITS.md`, `docs/ARCHITECTURE.md`, `tools/launcher/web/js/engine.js`, `tools/launcher/core/src/share/video.rs`
- metal2vulkan at `de040ff8`: `crates/metal2vulkan-runtime/src/floor.rs`
- This laptop: `vulkaninfo`, Windows event logs, WSL state, and the 2026-12-11 setup session logs
