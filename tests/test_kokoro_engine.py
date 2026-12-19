"""Tests for the optional Kokoro engine tier (core/tts_kokoro.py).

Kokoro is a second offline engine next to Piper: higher quality, no output
token cap. Its Python packages ship as their own tier and the weights are a
separate on-demand download, so these tests pin the tier wiring, the voice
validation and the rate mapping — not the actual synthesis.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.tts_kokoro as tts_kokoro  # noqa: E402


def _fake_model_files(root, *, model_bytes=50_000_001, voices_bytes=1_000_001):
    """Create plausible-sized weight files WITHOUT writing 50 MB each.

    truncate() produces a sparse file of the requested length instantly; the
    readiness checks only look at the size, so the content is irrelevant. The
    previous write_bytes(b"\\0" * 50_000_001) paid real disk I/O on every
    test and stretched the suite from ~30 s to several minutes.
    """
    model = root / tts_kokoro.MODEL_FILE
    voices = root / tts_kokoro.VOICES_FILE
    with open(model, "wb") as f:
        f.truncate(model_bytes)
    with open(voices, "wb") as f:
        f.truncate(voices_bytes)
    return model, voices


class TestVoiceCatalogue:
    def test_the_four_curated_voices_are_male_english(self):
        assert set(tts_kokoro.KOKORO_VOICES) == {
            "am_michael",
            "am_puck",
            "bm_daniel",
            "bm_george",
        }
        for vid, meta in tts_kokoro.KOKORO_VOICES.items():
            assert meta["gender"] == "male"
            assert meta["lang"] in ("en-us", "en-gb")
            # the id prefix must agree with the declared locale
            assert (vid[0] == "b") == (meta["lang"] == "en-gb")

    def test_default_voice_is_curated(self):
        assert tts_kokoro.DEFAULT_KOKORO_VOICE in tts_kokoro.KOKORO_VOICES

    def test_validate_accepts_a_curated_voice(self):
        assert tts_kokoro.validate_kokoro_voice("am_puck") == "am_puck"
        assert tts_kokoro.validate_kokoro_voice("  bm_george  ") == "bm_george"

    def test_validate_rejects_unknown_and_empty(self):
        with pytest.raises(ValueError):
            tts_kokoro.validate_kokoro_voice("xx_nobody")
        with pytest.raises(ValueError):
            tts_kokoro.validate_kokoro_voice("")
        with pytest.raises(ValueError):
            tts_kokoro.validate_kokoro_voice(None)


class TestRateMapping:
    def test_normal_rate_is_unity(self):
        assert tts_kokoro.rate_to_speed("+0%") == pytest.approx(1.0)

    def test_faster_rate_raises_speed(self):
        assert tts_kokoro.rate_to_speed("+25%") == pytest.approx(1.25)

    def test_slower_rate_lowers_speed(self):
        assert tts_kokoro.rate_to_speed("-25%") == pytest.approx(0.75)

    def test_speed_is_clamped_like_piper(self):
        assert tts_kokoro.rate_to_speed("+100%") == pytest.approx(2.0)
        assert tts_kokoro.rate_to_speed("-100%") == pytest.approx(0.75)

    def test_bare_number_is_accepted(self):
        """An int is a rate; a bare numeric STRING is garbage (no '%' sign).

        This mirrors normalize_tts_rate / the Piper mapping exactly: the two
        offline engines must interpret the same stored value identically, or
        switching engines would silently change the reading speed.
        """
        assert tts_kokoro.rate_to_speed(25) == pytest.approx(1.25)
        assert tts_kokoro.rate_to_speed("25") == pytest.approx(1.0)

    def test_matches_the_piper_mapping(self):
        from core.tts_local import rate_to_length_scale

        for value in ("+0%", "+25%", "-25%", "+100%", "-100%", 25, -10):
            piper_speed = 1.0 / rate_to_length_scale(value)
            assert tts_kokoro.rate_to_speed(value) == pytest.approx(piper_speed), value


class TestModelReadiness:
    def test_missing_files_mean_not_ready(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        assert tts_kokoro.kokoro_model_ready() is False

    def test_small_files_are_rejected(self, tmp_path, monkeypatch):
        """A truncated download must never count as ready."""
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        (tmp_path / tts_kokoro.MODEL_FILE).write_bytes(b"x" * 1024)
        (tmp_path / tts_kokoro.VOICES_FILE).write_bytes(b"x" * 1024)
        assert tts_kokoro.kokoro_model_ready() is False

    def test_plausible_sizes_are_ready(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        _fake_model_files(tmp_path)
        assert tts_kokoro.kokoro_model_ready() is True

    def test_ready_requires_the_engine_too(self, tmp_path, monkeypatch):
        """Model present but packages absent must not report ready."""
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        _fake_model_files(tmp_path)
        monkeypatch.setattr(tts_kokoro, "kokoro_available", lambda: False)
        assert tts_kokoro.kokoro_ready("am_michael") is False


class TestListPayload:
    def test_payload_lists_the_curated_voices(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        payload = tts_kokoro.list_kokoro_voices()
        ids = [v["id"] for v in payload["voices"]]
        assert ids == list(tts_kokoro.KOKORO_VOICES)
        assert payload["default"] == tts_kokoro.DEFAULT_KOKORO_VOICE
        assert payload["modelReady"] is False
        assert "modelsDir" in payload
        for v in payload["voices"]:
            assert v["gender"] == "male"
            assert isinstance(v["downloaded"], bool)


class TestEngineTier:
    def test_engine_root_is_overridable(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_ENGINE_DIR", str(tmp_path / "k"))
        assert tts_kokoro.kokoro_engine_root() == tmp_path / "k"

    def test_engine_site_is_none_without_a_descriptor_hash(self, monkeypatch):
        monkeypatch.setattr(tts_kokoro, "_runtime_descriptor", lambda: {})
        assert tts_kokoro._engine_site() is None

    def test_ensure_reports_unavailable_without_a_descriptor(self, monkeypatch):
        monkeypatch.setattr(tts_kokoro, "kokoro_available", lambda: False)
        monkeypatch.setattr(tts_kokoro, "_runtime_descriptor", lambda: {})
        result = tts_kokoro.ensure_kokoro_engine()
        assert result["ok"] is False
        assert "not part of this build" in result["message"]


class TestDescriptorTiers:
    def test_split_tiers_separates_kokoro(self):
        from scripts.runtime_descriptor import split_tiers

        text = (
            "# --- core ---\nrequests==1\n"
            "# --- local ---\npiper-tts==1\n"
            "# --- kokoro ---\nkokoro-onnx==0.6.1\n"
        )
        core, local, kokoro = split_tiers(text)
        assert core == ["requests==1"]
        assert local == ["piper-tts==1"]
        assert kokoro == ["kokoro-onnx==0.6.1"]

    def test_split_requirements_stays_backward_compatible(self):
        from scripts.runtime_descriptor import split_requirements

        text = "# --- core ---\nrequests==1\n# --- local ---\npiper==1\n# --- kokoro ---\nk==1\n"
        core, local = split_requirements(text)
        assert core == ["requests==1"]
        assert local == ["piper==1"]

    def test_descriptor_carries_the_kokoro_tier(self):
        from scripts.runtime_descriptor import build_descriptor

        req = "# --- core ---\nrequests==1\n# --- local ---\npiper==1\n# --- kokoro ---\nk==1\n"
        d = build_descriptor("3.11.17+x", req, "https://example.com/releases/download/v1")
        assert len(d["kokoro_hash"]) == 16
        assert d["kokoro_asset"] == f"speak-epub-kokoro-{d['kokoro_hash']}.zip"

    def test_kokoro_hash_does_not_disturb_the_other_tiers(self):
        from scripts.runtime_descriptor import build_descriptor

        base = "# --- core ---\nrequests==1\n# --- local ---\npiper==1\n"
        a = build_descriptor("3.11.17+x", base)
        b = build_descriptor("3.11.17+x", base + "# --- kokoro ---\nk==1\n")
        # adding the Kokoro tier must not invalidate runtime or Piper caches
        assert a["hash"] == b["hash"]
        assert a["local_hash"] == b["local_hash"]
        assert a["kokoro_hash"] != b["kokoro_hash"]


class TestModelDownloadAlsoInstallsTheEngine:
    """Downloading the model must leave the engine usable.

    Regression (v0.3.25, reported from the field): the weights and the engine
    packages are two separate downloads. A machine that had the weights but
    was missing the engine tier saw "Kokoro model already downloaded" on every
    click, the picker still offered "Download voice", and every build failed
    with "download the Kokoro model in Settings first" — advice that could
    never help, because the model WAS downloaded.
    """

    @pytest.fixture()
    def weights_only(self, tmp_path, monkeypatch):
        """Weights present, engine missing — exactly the broken machine."""
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        _fake_model_files(tmp_path)
        calls = []

        def _fake_ensure(on_log=None):
            calls.append(True)
            if on_log:
                on_log("fake: engine tier installed")
            return {"ok": True, "downloaded": True, "message": "Kokoro engine downloaded"}

        monkeypatch.setattr(tts_kokoro, "ensure_kokoro_engine", _fake_ensure)
        # the engine becomes importable once the fake install ran
        monkeypatch.setattr(tts_kokoro, "kokoro_available", lambda: bool(calls))
        monkeypatch.setattr(tts_kokoro, "validate_kokoro_voice", lambda v: v)
        return tmp_path, calls

    def test_download_installs_the_missing_engine(self, weights_only):
        _tmp, calls = weights_only
        assert tts_kokoro.kokoro_ready("am_michael") is False  # before

        result = tts_kokoro.download_kokoro_model()

        assert calls, "ensure_kokoro_engine was never called"
        assert result["engineDownloaded"] is True
        assert result["modelDownloaded"] is False, "the weights were already there"
        # the whole point: the voice is usable afterwards
        assert tts_kokoro.kokoro_ready("am_michael") is True

    def test_download_fails_loudly_when_the_engine_cannot_install(self, weights_only, monkeypatch):
        """A model-only download must not report success."""
        monkeypatch.setattr(
            tts_kokoro,
            "ensure_kokoro_engine",
            lambda on_log=None: {"ok": False, "downloaded": False, "message": "no engine asset"},
        )
        with pytest.raises(RuntimeError) as exc:
            tts_kokoro.download_kokoro_model()
        assert "no engine asset" in str(exc.value)


class TestStatusPayloadSeparatesFilesFromReadiness:
    def test_weights_without_engine_are_reported_not_ready(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        _fake_model_files(tmp_path)
        monkeypatch.setattr(tts_kokoro, "kokoro_available", lambda: False)

        payload = tts_kokoro.list_kokoro_voices()

        assert payload["modelReady"] is True
        assert payload["engineAvailable"] is False
        # files present but nothing can speak — the two are NOT the same
        assert payload["ready"] is False
        for voice in payload["voices"]:
            assert voice["downloaded"] is True
            assert voice["ready"] is False

    def test_both_present_means_ready(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        _fake_model_files(tmp_path)
        monkeypatch.setattr(tts_kokoro, "kokoro_available", lambda: True)

        payload = tts_kokoro.list_kokoro_voices()

        assert payload["ready"] is True
        for voice in payload["voices"]:
            assert voice["ready"] is True


class TestGpuTier:
    """The Kokoro GPU tier: detection, cache key, opt-in download."""

    def test_split_tiers_all_separates_kokoro_gpu(self):
        from scripts.runtime_descriptor import split_tiers_all

        text = (
            "# --- core ---\nrequests==1\n"
            "# --- local ---\npiper-tts==1\n"
            "# --- kokoro ---\nkokoro-onnx==0.6.1\n"
            "# --- kokoro-gpu ---\nonnxruntime-gpu==1.32.0\n"
        )
        core, local, kokoro, gpu = split_tiers_all(text)
        assert core == ["requests==1"]
        assert local == ["piper-tts==1"]
        assert kokoro == ["kokoro-onnx==0.6.1"]
        assert gpu == ["onnxruntime-gpu==1.32.0"]

    def test_gpu_marker_does_not_swallow_the_kokoro_tier(self):
        """`kokoro-gpu` starts with `kokoro` — the narrow marker must win."""
        from scripts.runtime_descriptor import split_tiers, split_tiers_all

        text = "# --- kokoro ---\nkokoro-onnx==0.6.1\n# --- kokoro-gpu ---\nonnxruntime-gpu==1.32.0\n"
        _core, _local, kokoro, gpu = split_tiers_all(text)
        assert kokoro == ["kokoro-onnx==0.6.1"]
        assert gpu == ["onnxruntime-gpu==1.32.0"]
        # the historical 3-way view keeps GPU packages out of the CPU tier
        assert split_tiers(text)[2] == ["kokoro-onnx==0.6.1"]

    def test_descriptor_carries_the_gpu_tier(self):
        from scripts.runtime_descriptor import build_descriptor

        req = "# --- core ---\nrequests==1\n# --- kokoro ---\nk==1\n# --- kokoro-gpu ---\nort==1\n"
        d = build_descriptor("3.11.17+x", req, "https://example.com/releases/download/v1")
        assert len(d["kokoro_gpu_hash"]) == 16
        assert d["kokoro_gpu_asset"] == f"speak-epub-kokoro-gpu-{d['kokoro_gpu_hash']}.zip"

    def test_gpu_hash_does_not_disturb_the_other_tiers(self):
        from scripts.runtime_descriptor import build_descriptor

        base = "# --- core ---\nrequests==1\n# --- local ---\npiper==1\n# --- kokoro ---\nk==1\n"
        a = build_descriptor("3.11.17+x", base)
        b = build_descriptor("3.11.17+x", base + "# --- kokoro-gpu ---\nort==1\n")
        assert a["hash"] == b["hash"]
        assert a["local_hash"] == b["local_hash"]
        assert a["kokoro_hash"] == b["kokoro_hash"]
        assert a["kokoro_gpu_hash"] != b["kokoro_gpu_hash"]

    def test_detect_gpu_reports_the_card_name(self, monkeypatch):
        class _Done:
            returncode = 0
            stdout = b"NVIDIA GeForce RTX 3060 Ti\n"
            stderr = b""

        monkeypatch.setattr(tts_kokoro, "_nvidia_smi_path", lambda: "nvidia-smi")
        monkeypatch.setattr(tts_kokoro.subprocess, "run", lambda *a, **k: _Done())
        info = tts_kokoro.detect_gpu()
        assert info["available"] is True
        assert info["name"] == "NVIDIA GeForce RTX 3060 Ti"

    def test_detect_gpu_is_false_without_the_tool(self, monkeypatch):
        monkeypatch.setattr(tts_kokoro, "_nvidia_smi_path", lambda: None)
        info = tts_kokoro.detect_gpu()
        assert info["available"] is False
        assert "nvidia-smi" in info["reason"]

    def test_gpu_requested_env_override(self, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_GPU", "0")
        assert tts_kokoro.gpu_requested() is False
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_GPU", "1")
        assert tts_kokoro.gpu_requested() is True

    def test_gpu_tier_fetch_uses_the_descriptor_hash(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_GPU_ENGINE_DIR", str(tmp_path / "gpu"))
        monkeypatch.setattr(
            tts_kokoro,
            "_runtime_descriptor",
            lambda: {
                "kokoro_gpu_hash": "gpu123",
                "kokoro_gpu_asset": "speak-epub-kokoro-gpu-gpu123.zip",
                "release_url": "https://example.com/releases/download/v1",
            },
        )
        seen = {}

        def _fake_download(url, target, on_log=None):
            seen["url"] = url
            seen["target"] = target
            (target / "onnxruntime").mkdir(parents=True)
            (target / "nvidia" / "cu13").mkdir(parents=True)

        monkeypatch.setattr(tts_kokoro, "_download_and_extract", _fake_download)
        res = tts_kokoro.ensure_kokoro_gpu_engine()
        assert res["ok"] is True and res["downloaded"] is True
        assert seen["url"].endswith("speak-epub-kokoro-gpu-gpu123.zip")
        assert seen["target"] == tmp_path / "gpu" / "gpu123"

    def test_prepare_without_download_reports_missing_tier(self, tmp_path, monkeypatch):
        """A build must never start a 1.2 GB download mid-synthesis."""
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_GPU", "1")
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_GPU_ENGINE_DIR", str(tmp_path / "gpu"))
        monkeypatch.setattr(tts_kokoro, "_engine_site", lambda: tmp_path)
        monkeypatch.setattr(tts_kokoro, "detect_gpu", lambda: {"available": True, "name": "RTX", "reason": ""})
        monkeypatch.setattr(tts_kokoro, "_gpu_engine_site", lambda: None)
        res = tts_kokoro._use_gpu_if_possible(download=False)
        assert res["active"] is False
        assert res["error"] == "GPU tier not downloaded"

    def test_status_payload_exposes_the_gpu_state(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPEAK_EPUB_KOKORO_MODELS_DIR", str(tmp_path))
        monkeypatch.setattr(
            tts_kokoro, "detect_gpu", lambda: {"available": True, "name": "RTX 3060 Ti", "reason": ""}
        )
        payload = tts_kokoro.list_kokoro_voices()
        assert payload["gpuAvailable"] is True
        assert payload["gpuDevice"] == "RTX 3060 Ti"
        assert payload["gpuRequested"] is True
