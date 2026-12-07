# ROCm desktop-stability profile and rollback

This branch keeps the existing Faster-Whisper model, ROCm/HIP runtime, ROCm CUDA device path and FP16 inference. It does not provide a CPU fallback.

## What changes

- The worker refuses to start if configured with a non-GPU device. The selected engine remains configured by the operator; Faster-Whisper remains the intended production engine.
- The worker checks host MemAvailable, its cgroup memory headroom, and global ROCm memory when rocm-smi reports it. On an APU where global VRAM is not exposed, host RAM is the shared graphics-memory budget. Missing host-memory telemetry fails closed.
- Initial conservative host reserve: 8192 MiB; cgroup headroom: 768 MiB; discrete/global ROCm free-memory reserve: 1536 MiB. Tune only after target-host measurements.
- torch.compile is disabled by default; inference remains serialized, FP16, beam size 1, lazy-loaded and idle-unloaded.
- Whisper container memory is capped at 7 GiB, CPU at 3.5 cores, tmpfs at 512 MiB and shared memory at 512 MiB. Docker container swap remains disabled. Host swap is not disabled.
- Health and GPU diagnostics include resource headroom. The GPU diagnostic performs a small runtime probe; it does not load the speech model.

## Important limits

ROCm on an integrated GPU shares system RAM with the desktop. Docker cgroups can cap the worker's charged memory, but cannot guarantee a hard GPU-only memory partition or prevent all kernel/driver faults. Admission checks reduce risk; they do not prove that the desktop can never be affected. A 7 GiB worker limit and 8 GiB host reserve are starting safeguards, not validated guarantees for every audio duration. Validate on the actual UM790 Pro under normal desktop load before production promotion.

The current Telegram bot still uses the Gateway's legacy compatibility endpoint and a separate in-memory/tmpfs pending queue. This branch does not yet migrate it to the persistent jobs API. Do not treat Telegram job durability across host/container restart as solved.

## Rollback before deployment

No running host is changed by this branch. Keep the current production checkout, active TOML, .env, image IDs and model weights unchanged.

To return to the exact pre-change source after checking out this branch:

```bash
git status --short --branch
git switch <your-production-branch>
git reset --hard 5defdfc15c339c41d5e923e41131680d66a30233
```

Prefer switching back to the existing production checkout/branch rather than resetting a branch with uncommitted work. The original source is also available at commit 5defdfc15c339c41d5e923e41131680d66a30233.

## Rollback after a candidate deployment

1. Stop new submissions and pause GPU dispatch: ./bin/innervoice gpu-pause.
2. Preserve diagnostics: ./bin/innervoice-incident --since 2h, ./bin/innervoice status, and docker stats --no-stream.
3. Return to the saved production checkout and its original Compose files/configuration.
4. Restore the exact previous worker image ID and model directory from the saved deployment configuration. Do not rebuild from floating ROCm tags during rollback.
5. Start the previous checkout with its original command and verify the worker's ROCm tensor probe and a short synthetic transcription before releasing queued Telegram work.
6. Keep state volumes and SQLite metadata. Do not delete audio/state directories as part of rollback.

Do not run git reset --hard on a checkout containing uncommitted user changes. Keep a filesystem or VM snapshot before the first host deployment.

## Validation still required

- Unit tests for resource admission and Python syntax checks.
- Build the upgraded worker wrapper from the exact pinned local image, then verify its source bundle includes gpu_resource_guard.py.
- On the UM790 Pro, test cold and warm Faster-Whisper transcriptions while the desktop is active, monitor host RAM/swap, cgroup peak/current, ROCm/HIP logs and desktop responsiveness.
- Exercise competing GPU workloads, low host RAM, unknown rocm-smi output, worker restart, timeout and GPU OOM. Verify admission closes and never attempts CPU fallback.
- Verify Telegram short/long voice notes, queue pressure and behavior after a bot/Gateway restart.
- Do not promote until observed memory peaks and host-responsiveness evidence support the selected thresholds.
