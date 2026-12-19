"""Local offline TTS via Kokoro-82M (ONNX) — optional engine next to Edge/Piper.

The model (`kokoro-v1.0.onnx`, ~310 MB) and the voice pack
(`voices-v1.0.bin`, ~27 MB) are a separate on-demand download, exactly like
Piper voice models: the engine *packages* ship in their own tier, the weights
are fetched when the user picks a voice.

Design notes:
- `kokoro_onnx` / `onnxruntime` are imported lazily so Edge-only runs and app
  startup never pay for them
- synthesis is fully offline; parts are encoded to the same 48k mono 24 kHz
  MP3 profile as Edge and Piper, so resume/verify/merge stay identical (parts
  are merged with `-c copy`, which cannot mix bitrates)
- unlike seq2seq models with a fixed token budget, Kokoro has no output cap,
  so a full 3500-char chunk synthesizes in one pass without truncation
- `rate` keeps its Edge meaning ("+25%" = 1.25x) and maps onto Kokoro `speed`
"""
import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from core.tts import normalize_tts_rate, user_output_base, verify_part_audio

#: Curated, tested male voices exposed in the UI. All four are English; the
#: voice pack also carries the rest of the catalogue, which
#: `validate_kokoro_voice` accepts once the pack is present.
KOKORO_VOICES: Dict[str, Dict[str, Any]] = {
    "am_michael": {"lang": "en-us", "gender": "male", "accent": "US", "note": "calm, measured"},
    "am_puck": {"lang": "en-us", "gender": "male", "accent": "US", "note": "brighter, faster"},
    "bm_daniel": {"lang": "en-gb", "gender": "male", "accent": "UK", "note": "neutral narrator"},
    "bm_george": {"lang": "en-gb", "gender": "male", "accent": "UK", "note": "deepest, audiobook"},
}

DEFAULT_KOKORO_VOICE = "am_michael"

#: File names inside the models directory.
MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"

#: Upstream weights (the kokoro-onnx v1.0 release assets).
_MODEL_URL = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
    "model-files-v1.0/kokoro-v1.0.onnx"
)
_VOICES_URL = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
    "model-files-v1.0/voices-v1.0.bin"
)

#: Socket timeout (s) and overall deadline for a weights download.
_DL_TIMEOUT_SEC = 30
_DL_TOTAL_TIMEOUT_SEC = 1800
_DL_PROGRESS_EVERY = 20 * 1024 * 1024

_ENGINE_DIR_NAME = "kokoro"
_GPU_ENGINE_DIR_NAME = "kokoro-gpu"

_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()
_GPU_CACHE: Dict[str, Any] = {}
_GPU_CACHE_LOCK = threading.Lock()


def kokoro_engine_root() -> Path:
    """Directory holding the optional Kokoro package tier (env override for tests)."""
    env = os.environ.get("SPEAK_EPUB_KOKORO_ENGINE_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "speak-epub" / _ENGINE_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "speak-epub" / _ENGINE_DIR_NAME
    return Path.home() / ".local" / "share" / "speak-epub" / _ENGINE_DIR_NAME


def kokoro_gpu_engine_root() -> Path:
    """Directory holding the optional Kokoro GPU-provider tier."""
    env = os.environ.get("SPEAK_EPUB_KOKORO_GPU_ENGINE_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "speak-epub" / _GPU_ENGINE_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "speak-epub" / _GPU_ENGINE_DIR_NAME
    return Path.home() / ".local" / "share" / "speak-epub" / _GPU_ENGINE_DIR_NAME


def _nvidia_smi_path() -> Optional[str]:
    """Locate nvidia-smi (the NVIDIA driver installs it into System32 on Windows)."""
    if os.name == "nt":
        sysdir = os.environ.get("SystemRoot") or r"C:\Windows"
        candidate = Path(sysdir) / "System32" / "nvidia-smi.exe"
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("nvidia-smi")
    return found


def detect_gpu() -> Dict[str, Any]:
    """Is there an NVIDIA GPU this machine can actually run ONNX on?

    Returns {"available": bool, "name": str, "reason": str}. The probe is
    `nvidia-smi`, not a package check: onnxruntime-gpu can be installed on a
    machine without a driver and then fails at the first inference. Driver
    absent -> no point downloading 1.2 GB of CUDA wheels.
    """
    smi = _nvidia_smi_path()
    if not smi:
        return {"available": False, "name": "", "reason": "nvidia-smi not found"}
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            timeout=15,
        )
    except Exception as e:
        return {"available": False, "name": "", "reason": f"nvidia-smi failed: {e}"}
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        return {"available": False, "name": "", "reason": err or "nvidia-smi returned non-zero"}
    name = (proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    name = name[0].strip() if name else ""
    if not name:
        return {"available": False, "name": "", "reason": "no NVIDIA GPU reported"}
    return {"available": True, "name": name, "reason": ""}


def gpu_requested() -> bool:
    """Should Kokoro use the GPU? Env override wins, then the store flag."""
    env = os.environ.get("SPEAK_EPUB_KOKORO_GPU", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    try:
        from core.config import load_store

        return bool(load_store().get("kokoroCuda", True))
    except Exception:
        return True


def kokoro_models_root() -> Path:
    """Directory holding the downloaded model + voice pack (env override for tests)."""
    env = os.environ.get("SPEAK_EPUB_KOKORO_MODELS_DIR")
    if env:
        return Path(env)
    return user_output_base() / "models" / "kokoro"


def _runtime_descriptor() -> Dict[str, Any]:
    """Read `runtime.json` (written next to the app tier by the release build)."""
    candidates = [
        Path.cwd() / "runtime.json",
        Path.cwd().parent / "runtime.json",
        Path(__file__).resolve().parent.parent.parent / "runtime.json",
        Path(__file__).resolve().parent.parent / "runtime.json",
    ]
    for path in candidates:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def _engine_site() -> Optional[Path]:
    """The cached Kokoro package directory, when it holds a usable kokoro_onnx."""
    descriptor = _runtime_descriptor()
    kh = descriptor.get("kokoro_hash") if descriptor else None
    if not isinstance(kh, str) or not kh:
        return None
    site = kokoro_engine_root() / kh
    if (site / "kokoro_onnx").is_dir():
        return site
    return None


def _add_engine_to_path() -> None:
    site = _engine_site()
    if site is None:
        return
    path = str(site)
    if path not in sys.path:
        sys.path.insert(0, path)


def _gpu_engine_site() -> Optional[Path]:
    """The cached Kokoro GPU tier, when it holds onnxruntime-gpu."""
    descriptor = _runtime_descriptor()
    gh = descriptor.get("kokoro_gpu_hash") if descriptor else None
    if not isinstance(gh, str) or not gh:
        return None
    site = kokoro_gpu_engine_root() / gh
    if (site / "onnxruntime").is_dir() and (site / "nvidia").is_dir():
        return site
    return None


def _add_gpu_engine_to_path() -> bool:
    """Put the GPU tier in front of the CPU Kokoro tier on sys.path.

    sys.path is searched in order, so the CUDA build of onnxruntime must come
    FIRST or the CPU wheel from the Kokoro tier wins.
    """
    site = _gpu_engine_site()
    if site is None:
        return False
    path = str(site)
    if path in sys.path:
        sys.path.remove(path)
    sys.path.insert(0, path)
    return True


def _activate_cuda_providers() -> bool:
    """Preload the CUDA/cuDNN DLLs and keep CUDA as the session provider.

    onnxruntime-gpu 1.32 ships TensorRT support that needs TensorRT DLLs we
    do not install; the automatic provider list would try TensorRT first,
    fail, and log noise. Setting ONNX_PROVIDER pins the list to CUDA only.
    """
    try:
        import onnxruntime as ort

        if hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()
            except Exception:
                pass
        providers = list(ort.get_available_providers())
        if "CUDAExecutionProvider" in providers:
            os.environ.setdefault("ONNX_PROVIDER", "CUDAExecutionProvider")
            return True
    except Exception:
        pass
    return False


def kokoro_available() -> bool:
    """True when kokoro_onnx + onnxruntime can be imported right now."""
    if _engine_site() is not None:
        return True
    try:
        importlib.import_module("kokoro_onnx")  # noqa: F401
        importlib.import_module("onnxruntime")  # noqa: F401
        return True
    except Exception:
        return False


def ensure_kokoro_engine(on_log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Make the Kokoro packages usable — downloads the tier once."""
    def _log(line: str) -> None:
        if on_log is not None:
            try:
                on_log(line)
            except Exception:
                pass

    if kokoro_available():
        _add_engine_to_path()
        gpu = _use_gpu_if_possible(on_log=_log)
        return {"ok": True, "downloaded": False, "message": "kokoro engine ready", **_gpu_payload(gpu)}

    descriptor = _runtime_descriptor()
    asset = descriptor.get("kokoro_asset")
    release_url = descriptor.get("release_url")
    kh = descriptor.get("kokoro_hash")
    if not (isinstance(asset, str) and asset and isinstance(release_url, str) and release_url):
        _log("the Kokoro engine is not available in this build")
        return {"ok": False, "downloaded": False, "message": "the Kokoro engine is not part of this build"}

    target = kokoro_engine_root() / str(kh)
    marker = target / ".ready"
    if not marker.is_file():
        url = f"{release_url.rstrip('/')}/{asset}"
        _log(f"downloading the Kokoro engine ({asset})…")
        try:
            _download_and_extract(url, target, _log)
        except Exception as e:
            _log(f"Kokoro engine download failed: {e}")
            return {"ok": False, "downloaded": False, "message": f"download failed: {e}"}
        try:
            marker.write_text("ok", encoding="utf-8")
        except OSError:
            pass
    _add_engine_to_path()
    if not kokoro_available():
        return {
            "ok": False,
            "downloaded": False,
            "message": "the Kokoro engine was extracted but kokoro_onnx is still missing",
        }
    gpu = _use_gpu_if_possible(on_log=_log)
    _log("Kokoro engine ready")
    return {"ok": True, "downloaded": True, "message": "Kokoro engine downloaded", **_gpu_payload(gpu)}


def _download_and_extract(url: str, target: Path, on_log: Optional[Callable[[str], None]] = None) -> None:
    """Download a tier zip and unpack it into `target`.

    Emits progress while downloading: the GUI aborts a sidecar call after
    300 s of silence, and a 1.2 GB GPU tier is well past that. An overall
    deadline keeps a stalled connection from hanging the build forever.
    """
    import urllib.request
    import zipfile

    def _log(line: str) -> None:
        if on_log is not None:
            try:
                on_log(line)
            except Exception:
                pass

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".staging-{target.name}-{os.getpid()}"
    started = time.monotonic()
    try:
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        archive = staging / "asset.zip"
        req = urllib.request.Request(url, headers={"User-Agent": "speak-epub/1 (kokoro engine)"})
        done = 0
        total: Optional[int] = None
        next_mark = _DL_PROGRESS_EVERY
        with urllib.request.urlopen(req, timeout=_DL_TIMEOUT_SEC) as resp:
            try:
                length = resp.headers.get("Content-Length")
                total = int(length) if length else None
            except Exception:
                total = None
            with open(archive, "wb") as f:
                while True:
                    if time.monotonic() - started > _DL_TOTAL_TIMEOUT_SEC:
                        raise RuntimeError(f"download timed out after {_DL_TOTAL_TIMEOUT_SEC}s")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if done >= next_mark:
                        next_mark = done + _DL_PROGRESS_EVERY
                        tail = f" of ~{total // (1024 * 1024)} MB" if total else ""
                        _log(f"downloading: {done // (1024 * 1024)} MB{tail}…")
        _log(f"downloaded {done // (1024 * 1024)} MB — extracting…")
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(staging)
        archive.unlink(missing_ok=True)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        shutil.move(str(staging), str(target))
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def ensure_kokoro_gpu_engine(on_log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Fetch the Kokoro GPU tier (onnxruntime-gpu + NVIDIA CUDA/cuDNN wheels)."""
    def _log(line: str) -> None:
        if on_log is not None:
            try:
                on_log(line)
            except Exception:
                pass

    if _gpu_engine_site() is not None:
        _add_gpu_engine_to_path()
        return {"ok": True, "downloaded": False, "message": "Kokoro GPU engine ready"}

    descriptor = _runtime_descriptor()
    asset = descriptor.get("kokoro_gpu_asset")
    release_url = descriptor.get("release_url")
    gh = descriptor.get("kokoro_gpu_hash")
    if not (isinstance(asset, str) and asset and isinstance(release_url, str) and release_url):
        _log("the Kokoro GPU engine is not available in this build")
        return {"ok": False, "downloaded": False, "message": "the Kokoro GPU engine is not part of this build"}

    target = kokoro_gpu_engine_root() / str(gh)
    marker = target / ".ready"
    if not marker.is_file():
        url = f"{release_url.rstrip('/')}/{asset}"
        _log(f"downloading the Kokoro GPU engine ({asset})…")
        try:
            _download_and_extract(url, target, _log)
        except Exception as e:
            _log(f"Kokoro GPU engine download failed: {e}")
            return {"ok": False, "downloaded": False, "message": f"download failed: {e}"}
        try:
            marker.write_text("ok", encoding="utf-8")
        except OSError:
            pass
    _add_gpu_engine_to_path()
    if _gpu_engine_site() is None:
        return {"ok": False, "downloaded": False, "message": "the Kokoro GPU tier was extracted but is incomplete"}
    _log("Kokoro GPU engine ready")
    return {"ok": True, "downloaded": True, "message": "Kokoro GPU engine downloaded"}


def _gpu_payload(gpu: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "gpuActive": bool(gpu.get("active")),
        "gpuDevice": str(gpu.get("device") or ""),
        "gpuError": str(gpu.get("error") or ""),
    }


def _use_gpu_if_possible(
    on_log: Optional[Callable[[str], None]] = None,
    download: bool = True,
) -> Dict[str, Any]:
    """Try to switch Kokoro to the GPU: detect the card, get the tier, activate.

    Never raises: any failure leaves the CPU path untouched and reports why.
    `download=False` only activates an already-installed tier (used by the
    synthesis path so a 1.2 GB download never starts inside a build).
    """
    def _log(line: str) -> None:
        if on_log is not None:
            try:
                on_log(line)
            except Exception:
                pass

    if not gpu_requested():
        return {"active": False, "device": "", "error": "GPU disabled in settings"}
    try:
        if _engine_site() is None and not kokoro_available():
            return {"active": False, "device": "", "error": "Kokoro engine not installed"}
        info = detect_gpu()
        if not info.get("available"):
            return {"active": False, "device": "", "error": str(info.get("reason") or "no GPU")}
        _log(f"NVIDIA GPU detected: {info.get('name')}")
        if _gpu_engine_site() is None:
            if not download:
                return {
                    "active": False,
                    "device": str(info.get("name") or ""),
                    "error": "GPU tier not downloaded",
                }
            res = ensure_kokoro_gpu_engine(on_log=_log)
            if not res.get("ok"):
                return {"active": False, "device": str(info.get("name") or ""), "error": str(res.get("message") or "")}
        if not _add_gpu_engine_to_path():
            return {"active": False, "device": str(info.get("name") or ""), "error": "GPU tier not found"}
        # drop a previously imported CPU onnxruntime so the CUDA build is the one that loads
        for mod in [m for m in list(sys.modules) if m == "onnxruntime" or m.startswith("onnxruntime.") or m == "kokoro_onnx" or m.startswith("kokoro_onnx.")]:
            sys.modules.pop(mod, None)
        if _activate_cuda_providers():
            return {"active": True, "device": str(info.get("name") or ""), "error": ""}
        return {"active": False, "device": str(info.get("name") or ""), "error": "CUDA provider unavailable"}
    except Exception as e:
        return {"active": False, "device": "", "error": str(e)}


def prepare_kokoro_gpu(on_log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Public entry point: detect the GPU, fetch the tier if missing, activate CUDA.

    Called before a Kokoro build and when the engine is ensured, so the
    download happens once, visibly, and never in the middle of synthesis.
    """
    result = _use_gpu_if_possible(on_log=on_log, download=True)
    try:
        _GPU_CACHE["last"] = result
    except Exception:
        pass
    return result


def kokoro_model_paths() -> tuple[Path, Path]:
    root = kokoro_models_root()
    return root / MODEL_FILE, root / VOICES_FILE


def validate_kokoro_voice(voice: Any) -> str:
    """Return a valid Kokoro voice id or raise ValueError."""
    if not isinstance(voice, str):
        raise ValueError(f"unknown Kokoro voice {voice!r}")
    wanted = voice.strip()
    if not wanted:
        raise ValueError("Kokoro voice must be non-empty")
    if wanted in KOKORO_VOICES:
        return wanted
    # accept any id present in the downloaded voice pack (the catalogue is
    # broader than the curated shortlist)
    model, voices = kokoro_model_paths()
    if voices.is_file():
        try:
            import numpy as np

            data = np.load(str(voices))
            if wanted in set(data.files):
                return wanted
        except Exception:
            pass
    raise ValueError(
        f"unknown Kokoro voice {wanted!r} (choose one of: {', '.join(KOKORO_VOICES)})"
    )


def kokoro_model_ready() -> bool:
    """True when both weight files are present and plausible."""
    model, voices = kokoro_model_paths()
    try:
        return (
            model.is_file()
            and voices.is_file()
            and model.stat().st_size > 50_000_000
            and voices.stat().st_size > 1_000_000
        )
    except OSError:
        return False


def kokoro_ready(voice: Any) -> bool:
    """True when the engine can synthesize this voice right now."""
    if not isinstance(voice, str) or not voice.strip():
        return False
    if not kokoro_model_ready():
        return False
    try:
        validate_kokoro_voice(voice)
    except ValueError:
        return False
    return kokoro_available()


def _download_file(url: str, dest: Path, label: str, log_fn: Callable[[str], None]) -> None:
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "speak-epub/1.0"})
    started = time.monotonic()
    done = 0
    total: Optional[int] = None
    next_mark = _DL_PROGRESS_EVERY
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=_DL_TIMEOUT_SEC) as resp:
            try:
                length = resp.headers.get("Content-Length")
                total = int(length) if length else None
            except Exception:
                total = None
            with open(tmp, "wb") as f:
                while True:
                    if time.monotonic() - started > _DL_TOTAL_TIMEOUT_SEC:
                        raise RuntimeError(f"download timed out after {_DL_TOTAL_TIMEOUT_SEC}s for {label}")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if done >= next_mark:
                        next_mark = done + _DL_PROGRESS_EVERY
                        tail = f" of ~{total // (1024 * 1024)} MB" if total else ""
                        log_fn(f"downloading {label}: {done // (1024 * 1024)} MB{tail}…")
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download failed for {label}: {e}") from e
    if done <= 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download failed for {label}: empty response")
    if total is not None and done < total:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download failed for {label}: incomplete body ({done} of {total} bytes)")
    os.replace(tmp, dest)


def download_kokoro_model(on_log: Optional[Callable[[str], None]] = None, force: bool = False) -> Dict[str, Any]:
    """Download the model + voice pack into the models directory."""
    def _log(msg: str) -> None:
        if on_log:
            try:
                on_log(msg)
            except Exception:
                pass

    root = kokoro_models_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RuntimeError(f"cannot create the Kokoro models directory {root}: {e}") from e

    # The model files and the engine packages are two separate downloads, and
    # a model without the engine cannot synthesize anything. Downloading the
    # model used to stop here when the weights were present, so a machine
    # missing only the engine tier reported "already downloaded" forever and
    # every build failed with "download the model first".
    engine_result = ensure_kokoro_engine(on_log=_log)
    if not engine_result.get("ok"):
        raise RuntimeError(str(engine_result.get("message") or "the Kokoro engine is unavailable"))
    engine_downloaded = bool(engine_result.get("downloaded"))

    model, voices = kokoro_model_paths()
    model_downloaded = False
    if kokoro_model_ready() and not force:
        _log("Kokoro model already downloaded")
    else:
        model_downloaded = True
        _log("downloading the Kokoro model (~310 MB)…")
        _download_file(_MODEL_URL, model, "kokoro-v1.0.onnx", _log)
        _log("downloading the Kokoro voice pack (~27 MB)…")
        _download_file(_VOICES_URL, voices, "voices-v1.0.bin", _log)
        if not kokoro_model_ready():
            raise RuntimeError("Kokoro download finished but the files are incomplete")
        _log("Kokoro model downloaded")
    return {
        "model": str(model),
        "voices": str(voices),
        "bytes": (model.stat().st_size if model.is_file() else 0)
        + (voices.stat().st_size if voices.is_file() else 0),
        # what actually happened, so the UI stops claiming a download that
        # did not happen (or hiding one that did)
        "engineDownloaded": engine_downloaded,
        "modelDownloaded": model_downloaded,
    }


def list_kokoro_voices() -> Dict[str, Any]:
    """Status payload for the Settings UI."""
    root = kokoro_models_root()
    model_ok = kokoro_model_ready()
    engine_ok = kokoro_available()
    ready = bool(model_ok and engine_ok)
    voices = []
    for vid, meta in KOKORO_VOICES.items():
        voices.append(
            {
                "id": vid,
                "lang": meta["lang"],
                "gender": meta["gender"],
                "accent": meta["accent"],
                "note": meta.get("note", ""),
                # `downloaded` is the literal state of the model FILES; `ready`
                # is whether the engine can actually speak. Conflating the two
                # made a machine with the weights but no engine look "not
                # downloaded" while the download button refused to act.
                "downloaded": model_ok,
                "ready": ready,
            }
        )
    gpu_info = detect_gpu()
    gpu_tier = _gpu_engine_site() is not None
    gpu_wanted = gpu_requested()
    # Each RPC is a fresh process, so a cached "active" flag would always be
    # empty here; report the state the next build will actually get.
    gpu_active = bool(gpu_info.get("available") and gpu_tier and gpu_wanted)
    return {
        "modelsDir": str(root),
        "default": DEFAULT_KOKORO_VOICE,
        "voices": voices,
        "engineAvailable": engine_ok,
        "modelReady": model_ok,
        "ready": ready,
        # GPU state: the card exists, the CUDA tier is on disk, it is in use
        "gpuAvailable": bool(gpu_info.get("available")),
        "gpuDevice": str(gpu_info.get("name") or ""),
        "gpuTierReady": gpu_tier,
        "gpuActive": gpu_active,
        "gpuRequested": gpu_requested(),
    }


def rate_to_speed(rate: Any) -> float:
    """Edge-style rate ('+25%') → Kokoro speed, clamped 0.75–2.0 like Piper."""
    try:
        num = int(normalize_tts_rate(rate).rstrip("%"))
    except Exception:
        num = 0
    num = max(-100, min(100, num))
    return max(0.75, min(2.0, 1.0 + num / 100.0))


def effective_kokoro_parallel() -> int:
    """Worker count for Kokoro: CPU-bound ONNX, clamped 1..4."""
    try:
        cores = os.cpu_count() or 4
    except Exception:
        cores = 4
    return max(1, min(int(cores) // 2, 4))


def _load_kokoro():
    with _CACHE_LOCK:
        cached = _CACHE.get("instance")
        if cached is not None:
            return cached
        _add_engine_to_path()
        if gpu_requested():
            _use_gpu_if_possible(download=False)
        from kokoro_onnx import Kokoro

        model, voices = kokoro_model_paths()
        if not (model.is_file() and voices.is_file()):
            raise RuntimeError(
                "the Kokoro model is not downloaded — download it in Settings first"
            )
        try:
            instance = Kokoro(str(model), str(voices))
        except Exception as e:
            # A CUDA session can still fail at creation (driver/CUDA mismatch,
            # GPU already busy). Falling back to the CPU keeps the build alive
            # instead of failing every part.
            if _gpu_active_import():
                print(f"Kokoro GPU failed ({e}) - falling back to the CPU")
                _drop_gpu_tier_from_path()
                for mod in [m for m in list(sys.modules) if m == "onnxruntime" or m.startswith("onnxruntime.") or m == "kokoro_onnx" or m.startswith("kokoro_onnx.")]:
                    sys.modules.pop(mod, None)
                os.environ.pop("ONNX_PROVIDER", None)
                _CACHE.pop("instance", None)
                _add_engine_to_path()
                from kokoro_onnx import Kokoro as _KokoroCpu

                instance = _KokoroCpu(str(model), str(voices))
            else:
                raise
        _CACHE["instance"] = instance
        return instance


def _gpu_active_import() -> bool:
    """True when the currently importable onnxruntime exposes the CUDA provider."""
    try:
        import onnxruntime as ort

        return "CUDAExecutionProvider" in list(ort.get_available_providers())
    except Exception:
        return False


def _drop_gpu_tier_from_path() -> None:
    """Remove the GPU tier from sys.path so the CPU Kokoro tier wins again."""
    site = _gpu_engine_site()
    if site is None:
        return
    path = str(site)
    if path in sys.path:
        sys.path.remove(path)


def _unavailable_message(voice: str) -> str:
    """Explain WHY this voice cannot speak, naming the voice.

    Every branch names the voice: a message that only says "the model is
    missing" leaves the user guessing which selection it refers to, and the
    build error is the only place the chosen voice is reported back.
    """
    if not kokoro_model_ready():
        return (
            f"Kokoro voice {voice} is unavailable — the Kokoro model is not "
            "downloaded (download it in Settings first)"
        )
    if not kokoro_available():
        # the engine is an optional DOWNLOAD, not a build property: saying
        # "not part of this build" told the user to give up instead of
        # telling them what to click
        return (
            f"Kokoro voice {voice} is unavailable — the Kokoro engine is not "
            "installed (download it in Settings; the model is already on disk)"
        )
    return f"Kokoro voice {voice} is unavailable"


def tts_text_to_mp3_kokoro(
    text: str,
    output_path: str,
    voice: str,
    retries: int = 5,
    rate: Optional[str] = None,
    ffmpeg_bin: str = "ffmpeg",
    on_retry: Optional[Callable[[int, Exception], None]] = None,
) -> None:
    """Synthesize `text` fully offline into an MP3 part (48k mono, like Edge)."""
    name = validate_kokoro_voice(voice)
    if not kokoro_model_ready():
        raise RuntimeError(_unavailable_message(name))
    if not kokoro_available():
        result = ensure_kokoro_engine()
        if not result.get("ok"):
            raise RuntimeError(
                "the Kokoro engine is not installed in this build — "
                "use another engine or install the components"
            )

    try:
        retries = int(retries)
        if retries < 1:
            retries = 1
    except Exception:
        retries = 5

    output = Path(output_path)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RuntimeError(f"cannot create the output directory {output.parent}: {e}") from e

    ffmpeg = shutil.which(ffmpeg_bin)
    if not ffmpeg:
        from core.ffmpeg_setup import ensure_ffmpeg

        try:
            ensure_ffmpeg()
        except Exception:
            pass
        ffmpeg = shutil.which(ffmpeg_bin)
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH — required for Kokoro MP3 encoding")

    meta = KOKORO_VOICES.get(name, {})
    lang = str(meta.get("lang") or ("en-gb" if name.startswith("b") else "en-us"))
    speed = rate_to_speed(rate)
    wav_path = output.with_suffix(".part.wav")

    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            engine = _load_kokoro()
            samples, sr = engine.create(text, voice=name, speed=speed, lang=lang)
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes((samples * 32767).astype("int16").tobytes())

            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(wav_path),
                    "-codec:a", "libmp3lame", "-b:a", "48k", "-ac", "1", "-ar", "24000",
                    str(output),
                ],
                capture_output=True,
                timeout=900,
            )
            if proc.returncode != 0 or not output.is_file():
                stderr = (proc.stderr or b"").decode("utf-8", "replace")[-400:]
                output.unlink(missing_ok=True)
                raise RuntimeError(f"ffmpeg failed to encode Kokoro output: {stderr}")

            ok, reason = verify_part_audio(str(output), text, rate=rate)
            if ok:
                return
            output.unlink(missing_ok=True)
            raise RuntimeError(f"Kokoro produced invalid audio ({reason}) for {output.name}")
        except Exception as e:
            last = e
            try:
                output.unlink(missing_ok=True)
            except Exception:
                pass
            if attempt < retries:
                print(f"        retry {attempt}/{retries - 1} for {output.name}: {e}")
                if on_retry is not None:
                    try:
                        on_retry(attempt, e)
                    except Exception:
                        pass
                time.sleep(min(20, 2 * attempt))
                continue
            raise RuntimeError(
                f"Kokoro TTS failed after {retries} attempts for {output.name}: {e}"
            ) from e
        finally:
            try:
                wav_path.unlink(missing_ok=True)
            except Exception:
                pass
    if last is not None:
        raise RuntimeError(f"Kokoro TTS failed for {output.name}: {last}")
