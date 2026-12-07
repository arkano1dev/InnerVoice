"""Whisper API server - Flask-based transcription service with ROCm/GPU support."""
import os
import gc
import time
import tempfile
import subprocess
import logging
import threading
from flask import Flask, request, jsonify
from private_memory import require_private_memory

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

model_size = os.getenv("WHISPER_MODEL", "medium")
engine = os.environ.get("WHISPER_ENGINE", "openai-whisper")
device = os.getenv("WHISPER_DEVICE", "cuda").strip().lower()
if device != "cuda":
    raise RuntimeError("This ROCm production worker requires GPU inference; CPU fallback is disabled")
if engine != "faster-whisper":
    raise RuntimeError("This production profile requires the configured Faster-Whisper engine")
weights = os.environ.get("WHISPER_LOCAL_WEIGHTS")
if not weights or not os.path.exists(weights):
    raise ValueError("Mount a trusted local model and configure WHISPER_LOCAL_WEIGHTS")
if os.getuid() == 0 or os.getgid() == 0:
    raise RuntimeError("Private inference requires a non-root identity")
require_private_memory("/tmp")
tempfile.tempdir = "/tmp"
if model_size.endswith(".en") or "turbo" in model_size:
    raise ValueError("Selected weights must support speech-to-English translation")


class FasterEngine:
    def __init__(self):
        from faster_whisper import WhisperModel
        self.model = WhisperModel(weights, device="cuda", compute_type="float16", local_files_only=True)

    def transcribe(self, audio, **options):
        parts, _ = self.model.transcribe(audio, task=options["task"], language=options["language"],
                                         beam_size=options["beam_size"], temperature=0,
                                         condition_on_previous_text=options["condition_on_previous_text"])
        segments = [dict(start=p.start,end=p.end,text=p.text) for p in parts]
        return dict(text="".join(p["text"] for p in segments),segments=segments)


VRAM_THRESHOLD_FREE_MB = int(os.getenv("VRAM_THRESHOLD_FREE_MB", "1536"))
MIN_HOST_AVAILABLE_MB = int(os.getenv("IV_MIN_HOST_AVAILABLE_MB", "8192"))
MIN_CGROUP_AVAILABLE_MB = int(os.getenv("IV_MIN_CGROUP_AVAILABLE_MB", "512"))
MODEL_PRELOAD = os.getenv("MODEL_PRELOAD", "false").lower() in ("1", "true", "yes")
USE_FP16 = os.getenv("WHISPER_FP16", "true").lower() in ("1", "true", "yes")  # fp16 reduces VRAM for medium
# torch.compile can substantially increase transient RAM use and is not used by Faster-Whisper.
USE_TORCH_COMPILE = os.getenv("WHISPER_TORCH_COMPILE", "false").lower() in ("1", "true", "yes")
BEAM_SIZE = int(os.getenv("WHISPER_BEAM_SIZE", "1"))  # 1=greedy (fast), 5=default (slower, better accuracy)
CONDITION_ON_PREVIOUS = os.getenv("WHISPER_CONDITION_ON_PREVIOUS_TEXT", "false").lower() in ("1", "true", "yes")

# Idle-unload tuning: unload Whisper from GPU after this many seconds without use
IDLE_UNLOAD_SECONDS = int(os.getenv("WHISPER_IDLE_UNLOAD_SECONDS", str(15 * 60)))
IDLE_CHECK_INTERVAL_SECONDS = int(os.getenv("WHISPER_IDLE_CHECK_INTERVAL_SECONDS", "60"))

# Lazy-load model on first request so the server can bind to port 9000 before any GPU load (avoids startup segfault on some ROCm setups)
_model = None
_model_load_error = None
_last_used_monotonic = None
_model_lock = threading.Lock()
_inference_slot = threading.Lock()


def _probe_gpu():
    """Minimal GPU probe - call before model load to diagnose ROCm/HIP issues."""
    try:
        import torch
        available = torch.cuda.is_available()
        device_count = torch.cuda.device_count() if available else 0
        device_name = torch.cuda.get_device_name(0) if device_count else None
        return {"available": available, "count": device_count, "name": device_name}
    except Exception as e:
        logger.exception("GPU probe failed")
        return {"available": False, "error": str(e)}


def get_model():
    global _model, _model_load_error, _last_used_monotonic
    # Fast path without lock if model is already loaded
    if _model is not None:
        _last_used_monotonic = time.monotonic()
        return _model

    with _model_lock:
        # Re-check inside lock to avoid double-load
        if _model is not None:
            _last_used_monotonic = time.monotonic()
            return _model
        # Previous load failed: only re-raise if VRAM is still not available. When VRAM is
        # free again (e.g. Ollama unloaded), clear the error and retry loading.
        if _model_load_error is not None:
            if check_vram_available():
                logger.info("VRAM is free again; clearing previous load error and retrying.")
                _model_load_error = None
            else:
                raise RuntimeError(
                    "Cannot load model: GPU/VRAM is busy. Try again when other GPU workloads are idle."
                ) from _model_load_error

        try:
            logger.info("Loading Whisper model %s with engine=%s device=%s (lazy GPU load)...",
                        model_size, engine, device)
            gpu = _probe_gpu() if device=="cuda" else {"available":True}
            if not gpu.get("available"):
                err = gpu.get("error", "GPU not available")
                raise RuntimeError(f"Cannot load model: {err}. Check ROCm/iGPU setup.")

            # Guard against low VRAM before attempting to load the model. This uses the
            # same threshold as the /transcribe endpoint so we fail fast and gracefully
            # instead of triggering a HIP OOM during model.to("cuda").
            if not check_vram_available():
                raise RuntimeError(
                    f"Cannot load model: GPU/shared-memory headroom below configured limits "
                    f"(host >= {MIN_HOST_AVAILABLE_MB} MiB, ROCm >= {VRAM_THRESHOLD_FREE_MB} MiB when reported). "
                    "Try again when other GPU workloads are idle."
                )

            if engine == "openai-whisper":
                import whisper
                _model = whisper.load_model(weights, device=device)
            elif engine == "faster-whisper" and weights:
                _model = FasterEngine()
            else:
                raise RuntimeError("Unsupported engine configuration")
            if engine == "openai-whisper" and device=="cuda" and USE_TORCH_COMPILE:
                try:
                    import torch
                    _model = torch.compile(_model, mode="reduce-overhead")
                    logger.info("Applied torch.compile to Whisper model")
                except Exception as e:
                    logger.warning("torch.compile failed, using eager: %s", e)
            logger.info("Loaded Whisper model: %s | engine=%s | device=%s", model_size, engine, device)
            _last_used_monotonic = time.monotonic()
        except Exception as e:
            _model_load_error = e
            # Best-effort cache clear in case we partially allocated before failing
            try:
                _gpu_cache_clear()
            except Exception:
                pass
            logger.exception("Failed to load Whisper model: %s", e)
            raise
    return _model


def get_vram_stats():
    """Return global ROCm memory usage when rocm-smi exposes it.

    Do not substitute PyTorch allocated memory here: it is process-local and
    cannot represent other GPU clients. On APUs, system RAM is the shared
    graphics-memory pool, so host MemAvailable is the authoritative fallback.
    """
    try:
        result = subprocess.run(
            ["rocm-smi", "--showmemuse"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if result.returncode == 0:
            import re
            for line in result.stdout.splitlines():
                match = re.search(r"(\d+)\s*MiB\s*/\s*(\d+)\s*MiB", line, re.I)
                if match:
                    return int(match.group(1)), int(match.group(2))
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("Global ROCm memory query unavailable: %s", error)
    return None, None


def get_resource_stats():
    """Read host and container memory headroom without initializing another GPU context."""
    stats = {"host_available_mb": None, "container_available_mb": None,
             "gpu_used_mb": None, "gpu_total_mb": None}
    try:
        with open("/proc/meminfo", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    stats["host_available_mb"] = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        root = "/sys/fs/cgroup/"
        with open(root + "memory.max", encoding="ascii") as stream:
            limit = stream.read().strip()
        with open(root + "memory.current", encoding="ascii") as stream:
            current = int(stream.read().strip())
        if limit != "max":
            stats["container_available_mb"] = max(0, (int(limit) - current) // (1024 * 1024))
    except (OSError, ValueError):
        pass
    used, total = get_vram_stats()
    stats["gpu_used_mb"], stats["gpu_total_mb"] = used, total
    return stats


def check_vram_available():
    """Admission guard for shared-memory APUs and discrete ROCm GPUs.

    Unknown global VRAM is not treated as zero usage. On an APU the graphics
    allocation is backed by host RAM; require reliable host and cgroup
    headroom instead. If host memory cannot be measured, fail closed.
    """
    stats = get_resource_stats()
    host_free = stats["host_available_mb"]
    if host_free is None:
        logger.error("GPU admission denied: host MemAvailable could not be read")
        return False
    if host_free < MIN_HOST_AVAILABLE_MB:
        logger.warning("GPU admission denied: host available RAM %s MiB < %s MiB",
                       host_free, MIN_HOST_AVAILABLE_MB)
        return False
    container_free = stats["container_available_mb"]
    if container_free is not None and container_free < MIN_CGROUP_AVAILABLE_MB:
        logger.warning("GPU admission denied: container headroom %s MiB < %s MiB",
                       container_free, MIN_CGROUP_AVAILABLE_MB)
        return False
    used, total = stats["gpu_used_mb"], stats["gpu_total_mb"]
    if used is not None and total is not None and total - used < VRAM_THRESHOLD_FREE_MB:
        logger.warning("GPU admission denied: ROCm free memory %s MiB < %s MiB",
                       total - used, VRAM_THRESHOLD_FREE_MB)
        return False
    if used is None:
        logger.info("ROCm global VRAM stats unavailable; using shared host/cgroup RAM guard")
    return True



def _gpu_cache_clear():
    """Release GPU cache after each transcribe to reduce VRAM fragmentation over many chunks (long audio)."""
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
    except Exception as e:
        logger.debug("GPU cache clear: %s", e)


@app.route("/transcribe", methods=["POST"])
def transcribe():
    """Claim the single model slot before accepting an inference request."""
    global _last_used_monotonic
    if not _inference_slot.acquire(blocking=False):
        return jsonify(error="gpu_busy", message="Whisper is processing audio. Try again when free."), 503
    try:
        return _transcribe()
    finally:
        if _model is not None:
            _last_used_monotonic = time.monotonic()
        _inference_slot.release()


def _transcribe():
    """Accept an audio file and legacy task, language and timestamp options."""
    profile=request.headers.get("X-Dispatch-Profile")
    if profile and profile!=os.environ.get("PROFILE_REVISION"):
        return jsonify(error="profile_mismatch"),409
    if "audio" not in request.files:
        return jsonify({"error": "No audio file"}), 400

    # Check VRAM before processing
    if not check_vram_available():
        return (
            jsonify({
                "error": "gpu_busy",
                "message": "GPU/VRAM is busy (e.g. Ollama in use). Try again when free.",
            }),
            503,
        )

    audio_file = request.files["audio"]
    language = request.form.get("language") or request.args.get("language")
    task = request.form.get("task", "transcribe")
    return_segments = request.form.get("return_segments", "false").lower() in ("1", "true", "yes")

    if task not in ("transcribe", "translate"):
        task = "transcribe"

    with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as tmp:
        try:
            audio_file.save(tmp.name)
            model_start = time.monotonic()
            model = get_model()
            inference_start = time.monotonic()
            result = model.transcribe(
                tmp.name,
                task=task,
                fp16=USE_FP16 and device=="cuda",
                language=language if language else None,
                verbose=False,
                beam_size=BEAM_SIZE,
                condition_on_previous_text=CONDITION_ON_PREVIOUS,
                temperature=(0.0,),  # single temp avoids fallback loops
            )
            inference_ms = (time.monotonic() - inference_start) * 1000
        except Exception as e:
            logger.error("Transcription failed (%s)", type(e).__name__)
            _gpu_cache_clear()
            err_str = str(e).lower()
            # Return 503 so clients can queue and retry when VRAM is free (same UX for busy and OOM)
            if "out of memory" in err_str or "outofmemoryerror" in err_str:
                return (
                    jsonify({
                        "error": "gpu_oom",
                        "message": "GPU ran out of memory. Try again in a moment.",
                    }),
                    503,
                )
            if "vram" in err_str or "gpu" in err_str and "busy" in err_str or "cannot load model" in err_str:
                return (
                    jsonify({
                        "error": "gpu_busy",
                        "message": "GPU/VRAM is busy. Try again when free.",
                    }),
                    503,
                )
            return jsonify({"error": "inference_failed"}), 500
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
            # Reduce VRAM fragmentation / driver stress over many chunks (long audio)
            _gpu_cache_clear()

    out = {"text": result.get("text", "").strip()}
    if return_segments and "segments" in result:
        out["segments"] = result["segments"]
    response=jsonify(out)
    if request.headers.get("X-Dispatch-Token"):
        response.headers["X-Model-Ready-Ms"] = f"{(inference_start - model_start) * 1000:.1f}"
        response.headers["X-Inference-Ms"] = f"{inference_ms:.1f}"
        for key in ("Job","Index","Token","Profile"):
            header="X-Dispatch-"+key
            response.headers[header]=request.headers.get(header,"")
    return response


@app.route("/can-transcribe", methods=["GET"])
def can_transcribe():
    """Check if GPU has enough free VRAM to accept a transcribe request (without loading the model).
    Bot uses this to know when to process the pending queue."""
    if not _inference_slot.locked() and check_vram_available():
        return jsonify({"can_transcribe": True}), 200
    return (
        jsonify({"can_transcribe": False, "message": "GPU/VRAM busy. Try again when free."}),
        503,
    )


@app.route("/health", methods=["GET"])
def health():
    """Health check with optional GPU/VRAM stats (only after model loaded to avoid GPU init at startup)."""
    resp = {"status": "healthy", "model": model_size, "engine": engine, "device": device,
            "profile": os.getenv("PROFILE_REVISION"), "resources": get_resource_stats()}
    if _model is not None:
        used_mb, total_mb = get_vram_stats()
        if used_mb is not None and total_mb is not None:
            resp["vram_used_mb"] = used_mb
            resp["vram_total_mb"] = total_mb
            resp["vram_free_mb"] = total_mb - used_mb
    return jsonify(resp)


@app.route("/gpu-check", methods=["GET"])
def gpu_check():
    """Diagnostic: minimal GPU probe without loading the full model. Use to verify ROCm/HIP before first transcribe."""
    probe = _probe_gpu()
    return jsonify({"gpu": probe, "model_loaded": _model is not None,
                    "resources": get_resource_stats(), "admission": check_vram_available()})


def _unload_model_if_idle():
    """Background loop: unload Whisper model from GPU if idle for too long."""
    global _model, _last_used_monotonic
    if IDLE_UNLOAD_SECONDS <= 0:
        logger.info("WHISPER_IDLE_UNLOAD_SECONDS <= 0: idle unload disabled")
        return

    logger.info(
        "Starting idle-unload watcher: idle=%ss, check_interval=%ss",
        IDLE_UNLOAD_SECONDS,
        IDLE_CHECK_INTERVAL_SECONDS,
    )
    while True:
        try:
            time.sleep(IDLE_CHECK_INTERVAL_SECONDS)
            if _model is None:
                continue

            now = time.monotonic()
            last = _last_used_monotonic
            if last is None:
                _last_used_monotonic = now
                continue

            idle_for = now - last
            if idle_for < IDLE_UNLOAD_SECONDS:
                continue

            if not _inference_slot.acquire(blocking=False):
                continue
            try:
                if _model is None:
                    continue
                if _last_used_monotonic is not None and (time.monotonic() - _last_used_monotonic) < IDLE_UNLOAD_SECONDS:
                    continue

                logger.info(
                    "Whisper model idle for %.1fs (>= %ss). Unloading from GPU...",
                    idle_for,
                    IDLE_UNLOAD_SECONDS,
                )
                try:
                    model_ref = _model
                    _model = None
                    _last_used_monotonic = None
                    del model_ref
                    gc.collect()
                    _gpu_cache_clear()
                    logger.info("Whisper model successfully unloaded due to idle timeout")
                except Exception as e:
                    logger.warning("Error while unloading idle Whisper model: %s", e)
            finally:
                _inference_slot.release()
        except Exception as e:
            logger.warning("Idle-unload watcher loop error: %s", e)


def _preload_model():
    """Optionally load model at startup (MODEL_PRELOAD=true) to surface load errors in logs before serving."""
    if not MODEL_PRELOAD:
        return
    logger.info("MODEL_PRELOAD=true: probing GPU and loading model at startup...")
    probe = _probe_gpu()
    logger.info("GPU probe: %s", probe)
    if not probe.get("available"):
        logger.error("GPU not available. Set MODEL_PRELOAD=false to defer and rely on /gpu-check + first request.")
        return
    get_model()


def _start_idle_unload_thread():
    """Start the background thread that unloads the model after idle periods."""
    t = threading.Thread(target=_unload_model_if_idle, name="whisper-idle-unload", daemon=True)
    t.start()


# Start background housekeeping when the module is imported (works for Gunicorn and Flask dev server)
_preload_model()
_start_idle_unload_thread()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=9000)
