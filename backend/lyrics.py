"""Vocal lyrics transcription (faster-whisper), song structure analysis, and vocal-phrase forced alignment."""

from __future__ import annotations

import json
import logging
import re
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import librosa
import numpy as np
from scipy.ndimage import median_filter
from scipy.signal import butter, sosfiltfilt

from backend.jobs import MODELS_DIR

logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int, str], None]

WHISPER_CACHE_DIR = MODELS_DIR / "whisper"
WHISPER_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODELS: dict[str, Any] = {}

_VOWELS_RE = re.compile(r"[аеёиоуыэюяaeiouyАЕЁИОУЫЭЮЯAEIOUY]")
_WORD_CLEAN_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)
_LRC_LINE_RE = re.compile(r"^\s*\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]\s*(.*)$")

_HALLUCINATION_RE = re.compile(
    r"(субтитры\s+(сделал|создал|подготовил|добавил)|"
    r"редактор\s+субтитров|"
    r"корректор\s+[а-яёa-z]+|"
    r"продолжение\s+следует|"
    r"подписывайтесь\s+на|"
    r"ставьте\s+лайк|"
    r"спасибо\s+за\s+просмотр|"
    r"dima\s*torzok|"
    r"amara\.org)",
    re.IGNORECASE,
)

_SECTION_HEADER_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^\s*[\[\(]?\s*(?:вступление|интро|intro)\s*[\]\)]?\s*:?\s*$", re.I), "intro", "Вступление"),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:(\d+)\s*[-.]?\s*)?(?:куплет|verse)\s*(?:(\d+))?\s*[\]\)]?\s*:?\s*$", re.I),
        "verse",
        "Куплет",
    ),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:пред\s*-?\s*припев|pre\s*-?\s*chorus)\s*(?:\d+)?\s*[\]\)]?\s*:?\s*$", re.I),
        "bridge",
        "Предприпев",
    ),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:(\d+)\s*[-.]?\s*)?(?:припев|chorus)\s*(?:\d+)?\s*[\]\)]?\s*:?\s*$", re.I),
        "chorus",
        "Припев",
    ),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:проигрыш|инструментал|соло|interlude|instrumental|solo)\s*[\]\)]?\s*:?\s*$", re.I),
        "interlude",
        "Проигрыш",
    ),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:бридж|мост|bridge)\s*(?:\d+)?\s*[\]\)]?\s*:?\s*$", re.I),
        "bridge",
        "Бридж",
    ),
    (
        re.compile(r"^\s*[\[\(]?\s*(?:финал|концовка|кода|аутро|outro|coda|ending)\s*[\]\)]?\s*:?\s*$", re.I),
        "outro",
        "Финал",
    ),
]


def _normalize_word(word: str) -> str:
    s = str(word or "").lower().replace("ё", "е")
    return _WORD_CLEAN_RE.sub("", s)


def _count_syllables(word: str) -> int:
    clean = str(word or "")
    v = len(_VOWELS_RE.findall(clean))
    if v > 0:
        return v
    alnum = _normalize_word(clean)
    return 1 if alnum else 0


def _word_weight(word: str) -> float:
    syl = _count_syllables(word)
    norm = _normalize_word(word)
    if not norm:
        return 0.25
    return max(0.55, float(syl) + 0.12 * min(10, len(norm)))


def _word_similarity(w1: str, w2: str) -> float:
    a = _normalize_word(w1)
    b = _normalize_word(w2)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # Phonetic softening for sung Russian unstressed vowels / voiced consonants
    def _phonetic(s: str) -> str:
        s = s.replace("о", "а").replace("я", "а").replace("е", "и").replace("э", "и")
        s = s.replace("д", "т").replace("г", "к").replace("б", "п").replace("з", "с").replace("в", "ф")
        s = re.sub(r"(.)\1+", r"\1", s)
        return s

    pa, pb = _phonetic(a), _phonetic(b)
    if pa == pb and len(pa) >= 2:
        return 0.94
    raw_ratio = SequenceMatcher(None, a, b).ratio()
    phon_ratio = SequenceMatcher(None, pa, pb).ratio()
    return max(raw_ratio, 0.92 * phon_ratio)


def _line_similarity(text1: str, text2: str) -> float:
    a = _normalize_word(text1)
    b = _normalize_word(text2)
    if len(a) < 4 or len(b) < 4:
        return 0.0
    if a == b:
        return 1.0
    # Character 3-gram Jaccard + SequenceMatcher
    grams_a = {a[i : i + 3] for i in range(max(1, len(a) - 2))}
    grams_b = {b[i : i + 3] for i in range(max(1, len(b) - 2))}
    jacc = len(grams_a & grams_b) / max(1, len(grams_a | grams_b))
    seq = SequenceMatcher(None, a, b).ratio()
    return 0.5 * jacc + 0.5 * seq


# ---------------- Vocal Acoustic Envelope & Islands ----------------
def extract_vocal_envelope(
    vocals_path: Path,
    duration: float = 0.0,
    sr: int = 16000,
    hop: int = 320,
) -> dict[str, Any]:
    """
    Extract 20ms vocal-bandpass RMS envelope, adaptive vocal activity mask,
    phrase islands (merging gaps < 0.36s), and macro vocal blocks (merging gaps < 3.5s).
    """
    if not vocals_path.exists():
        n_frames = max(10, int(max(1.0, duration) * sr / hop))
        times = np.arange(n_frames, dtype=np.float64) * (hop / sr)
        zeros = np.zeros(n_frames, dtype=np.float64)
        return {
            "times": times,
            "rms": zeros,
            "active": np.zeros(n_frames, dtype=bool),
            "threshold": 0.01,
            "islands": [],
            "macro_blocks": [],
            "has_vocals": False,
            "duration": float(duration),
        }

    y, _ = librosa.load(str(vocals_path), sr=sr, mono=True)
    actual_dur = len(y) / float(sr)
    dur = float(duration) if duration > 0 else actual_dur

    # Bandpass 115 Hz .. 4600 Hz to isolate human vocal fundamental & formants
    try:
        sos = butter(4, [115.0 / (sr * 0.5), 4600.0 / (sr * 0.5)], btype="bandpass", output="sos")
        y_band = sosfiltfilt(sos, y).astype(np.float32)
    except Exception:
        y_band = y

    rms = librosa.feature.rms(y=y_band, frame_length=1024, hop_length=hop)[0].astype(np.float64)
    rms_smooth = median_filter(rms, size=5)
    times = librosa.frames_to_time(np.arange(len(rms_smooth)), sr=sr, hop_length=hop)

    peak90 = float(np.percentile(rms_smooth, 90)) if len(rms_smooth) else 0.0
    max_rms = float(np.max(rms_smooth)) if len(rms_smooth) else 0.0
    if max_rms < 0.006:
        return {
            "times": times,
            "rms": rms_smooth,
            "active": np.zeros(len(rms_smooth), dtype=bool),
            "threshold": 0.006,
            "islands": [],
            "macro_blocks": [],
            "has_vocals": False,
            "duration": dur,
        }

    thr = max(0.0075, min(0.025, peak90 * 0.13))
    raw_active = rms_smooth > thr

    # Extract phrase islands (merge consonant micro-gaps < 0.36s, drop blips < 0.22s)
    dt = hop / float(sr)
    islands: list[list[float]] = []
    in_seg = False
    st_t = 0.0
    for idx, val in enumerate(raw_active):
        t_cur = float(times[idx])
        if val and not in_seg:
            in_seg = True
            st_t = t_cur
        elif not val and in_seg:
            in_seg = False
            en_t = t_cur
            if islands and (st_t - islands[-1][1]) < 0.36:
                islands[-1][1] = en_t
            else:
                islands.append([st_t, en_t])
    if in_seg:
        en_t = float(times[-1]) + dt
        if islands and (st_t - islands[-1][1]) < 0.36:
            islands[-1][1] = en_t
        else:
            islands.append([st_t, en_t])

    # Filter out tiny isolated blips (< 0.24s) unless loud
    clean_islands: list[tuple[float, float]] = []
    for a, b in islands:
        seg_mask = (times >= a) & (times <= b)
        seg_peak = float(np.max(rms_smooth[seg_mask])) if np.any(seg_mask) else 0.0
        if (b - a) >= 0.24 or seg_peak >= thr * 2.4:
            clean_islands.append((round(max(0.0, a - 0.04), 3), round(min(dur, b + 0.06), 3)))

    # Rebuild cleaned frame mask from clean_islands
    clean_active = np.zeros(len(rms_smooth), dtype=bool)
    for a, b in clean_islands:
        clean_active[(times >= a) & (times <= b)] = True

    # Build macro blocks by merging gaps < 3.4s
    macro_blocks: list[list[float]] = []
    for a, b in clean_islands:
        if macro_blocks and (a - macro_blocks[-1][1]) < 3.4:
            macro_blocks[-1][1] = b
        else:
            macro_blocks.append([a, b])

    total_voc_dur = sum(b - a for a, b in clean_islands)
    has_vocals = total_voc_dur >= 3.0

    return {
        "times": times,
        "rms": rms_smooth,
        "active": clean_active,
        "threshold": thr,
        "islands": clean_islands,
        "macro_blocks": [(round(a, 3), round(b, 3)) for a, b in macro_blocks],
        "has_vocals": has_vocals,
        "duration": dur,
    }


# ---------------- Faster-Whisper ASR Recognition ----------------
def _get_whisper_model(model_size: str = "small") -> Any:
    from faster_whisper import WhisperModel

    with _WHISPER_LOCK:
        if model_size not in _WHISPER_MODELS:
            logger.info("Loading faster-whisper model '%s' (CPU int8)...", model_size)
            _WHISPER_MODELS[model_size] = WhisperModel(
                model_size,
                device="cpu",
                compute_type="int8",
                download_root=str(WHISPER_CACHE_DIR),
            )
        return _WHISPER_MODELS[model_size]


def transcribe_vocals_whisper(
    vocals_path: Path,
    env: dict[str, Any],
    *,
    model_size: str = "small",
    language: str | None = None,
    progress_cb: ProgressCallback | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """
    Transcribe isolated vocals.wav into cleaned word-level timestamps using faster-whisper.
    Returns (words, detected_language, engine_label).
    """
    if not env.get("has_vocals") or not vocals_path.exists():
        return [], language or "ru", "Нет вокальной партии"

    times: np.ndarray = env["times"]
    rms: np.ndarray = env["rms"]
    thr: float = float(env["threshold"])
    dur: float = float(env["duration"])

    tried_models = [model_size] if model_size == "base" else [model_size, "base"]
    last_err: Exception | None = None

    # Load 16 kHz mono float32 waveform directly as ndarray (bypasses PyAV >= 19 av.open breaking change)
    sr_w = 16000
    y_16k, _ = librosa.load(str(vocals_path), sr=sr_w, mono=True)
    y_16k = np.ascontiguousarray(y_16k, dtype=np.float32)
    macro_blocks: list[tuple[float, float]] = env.get("macro_blocks") or [(0.0, dur)]

    for m_size in tried_models:
        try:
            if progress_cb:
                progress_cb(95, f"Распознавание слов песни и таймкодов (Whisper {m_size})...")
            model = _get_whisper_model(m_size)
            det_lang = language or "ru"
            words: list[dict[str, Any]] = []

            # Transcribe only vocal-active macro blocks (avoids speech-VAD dropping choral singing
            # and prevents hallucinations during instrumental intros/interludes/outros)
            for b_start, b_end in macro_blocks:
                pad_s = max(0.0, float(b_start) - 0.35)
                pad_e = min(dur, float(b_end) + 0.35)
                i0 = max(0, int(pad_s * sr_w))
                i1 = min(len(y_16k), int(pad_e * sr_w))
                if i1 - i0 < int(0.35 * sr_w):
                    continue
                chunk = np.ascontiguousarray(y_16k[i0:i1], dtype=np.float32)

                segments_iter, info = model.transcribe(
                    chunk,
                    language=language,
                    beam_size=5,
                    word_timestamps=True,
                    vad_filter=False,
                    no_speech_threshold=0.90,
                    log_prob_threshold=-1.45,
                    condition_on_previous_text=False,
                )
                if not language and getattr(info, "language", None):
                    det_lang = info.language

                for seg in segments_iter:
                    seg_text = (seg.text or "").strip()
                    if not seg_text or _HALLUCINATION_RE.search(seg_text):
                        continue
                    abs_seg_s = pad_s + float(seg.start)
                    abs_seg_e = pad_s + float(seg.end)
                    seg_mask = (times >= abs_seg_s - 0.1) & (times <= abs_seg_e + 0.1)
                    seg_rms = float(np.mean(rms[seg_mask])) if np.any(seg_mask) else 0.0
                    seg_peak = float(np.max(rms[seg_mask])) if np.any(seg_mask) else 0.0
                    if seg_peak < thr * 0.85 and seg_rms < thr * 0.45:
                        continue

                    seg_words = getattr(seg, "words", None) or []
                    if seg_words:
                        for w_obj in seg_words:
                            tok = (w_obj.word or "").strip()
                            if not tok or not _normalize_word(tok):
                                continue
                            ws = max(0.0, min(dur, pad_s + float(w_obj.start)))
                            we = max(ws + 0.10, min(dur, pad_s + float(w_obj.end)))
                            w_mask = (times >= ws - 0.12) & (times <= we + 0.12)
                            w_peak = float(np.max(rms[w_mask])) if np.any(w_mask) else 0.0
                            if w_peak < thr * 0.55:
                                continue
                            words.append(
                                {
                                    "word": tok,
                                    "start": round(ws, 3),
                                    "end": round(min(ws + 4.2, we), 3),
                                }
                            )
                    else:
                        toks = [t for t in seg_text.split() if _normalize_word(t)]
                        if not toks:
                            continue
                        weights = [_word_weight(t) for t in toks]
                        tot_w = sum(weights) or 1.0
                        cur_t = max(0.0, abs_seg_s)
                        span = max(0.2, min(dur, abs_seg_e) - cur_t)
                        for tok, wt in zip(toks, weights):
                            w_dur = span * (wt / tot_w)
                            words.append(
                                {
                                    "word": tok,
                                    "start": round(cur_t, 3),
                                    "end": round(min(dur, cur_t + max(0.1, w_dur)), 3),
                                }
                            )
                            cur_t += w_dur

            words = _sanitize_word_timings(words, env)
            return words, det_lang, f"faster-whisper ({m_size}, int8)"
        except Exception as exc:
            last_err = exc
            logger.warning("faster-whisper (%s) failed: %s", m_size, exc)

    logger.warning("All faster-whisper attempts failed (%s); falling back to vocal phrase segmentation", last_err)
    return [], language or "ru", "Анализ вокальных фраз (фоллбэк)"


def _sanitize_word_timings(words: list[dict[str, Any]], env: dict[str, Any]) -> list[dict[str, Any]]:
    """Trim word spans so they never cross long silent vocal gaps and remain strictly ordered."""
    if not words:
        return []
    dur = float(env["duration"])
    islands: list[tuple[float, float]] = env.get("islands") or []

    cleaned: list[dict[str, Any]] = []
    for w in words:
        tok = str(w.get("word") or "").strip()
        if not tok:
            continue
        ws = max(0.0, min(dur, float(w["start"])))
        we = max(ws + 0.10, min(dur, float(w["end"])))

        # Snap/trim to overlapping vocal island if word stretches into a >=0.5s silence
        if islands:
            overlapping = [isl for isl in islands if isl[1] > ws - 0.15 and isl[0] < we + 0.15]
            if overlapping:
                first_isl = overlapping[0]
                if ws < first_isl[0] - 0.2:
                    ws = first_isl[0]
                if we > first_isl[1] + 0.25:
                    we = max(ws + 0.12, first_isl[1])

        if cleaned and ws < cleaned[-1]["end"]:
            mid = round((cleaned[-1]["end"] + ws) * 0.5, 3)
            if mid > cleaned[-1]["start"] + 0.08:
                cleaned[-1]["end"] = mid
                ws = mid
            else:
                ws = cleaned[-1]["end"]
        we = max(ws + 0.10, min(dur, we))
        cleaned.append({"word": tok, "start": round(ws, 3), "end": round(we, 3)})

    return cleaned


def group_words_into_lines(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group word timestamps into readable songbook phrases (4..9 words, natural breath pauses)."""
    if not words:
        return []

    lines: list[dict[str, Any]] = []
    cur_words: list[dict[str, Any]] = []

    def _flush() -> None:
        if not cur_words:
            return
        text = " ".join(w["word"] for w in cur_words)
        text = re.sub(r"\s+([,.;:!?…])", r"\1", text).strip()
        lines.append(
            {
                "index": len(lines),
                "start": cur_words[0]["start"],
                "end": cur_words[-1]["end"],
                "text": text,
                "words": list(cur_words),
            }
        )
        cur_words.clear()

    for idx, w in enumerate(words):
        if not cur_words:
            cur_words.append(w)
            continue

        prev = cur_words[-1]
        gap = float(w["start"]) - float(prev["end"])
        line_dur = float(w["end"]) - float(cur_words[0]["start"])
        prev_tok = prev["word"]
        ends_sentence = bool(re.search(r"[.!?…;]$", prev_tok))
        ends_clause = bool(re.search(r"[,:—–-]$", prev_tok))

        should_split = False
        if gap >= 0.58:
            should_split = True
        elif ends_sentence and len(cur_words) >= 3:
            should_split = True
        elif (len(cur_words) >= 6 or line_dur >= 5.6) and (gap >= 0.22 or ends_clause):
            should_split = True
        elif len(cur_words) >= 9 or line_dur >= 7.5:
            should_split = True

        if should_split:
            _flush()
        cur_words.append(w)

    _flush()
    return lines


# ---------------- Song Structure Analysis (Sections) ----------------
def _compute_mix_features(audio_path: Path, duration: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (frame_times, smooth_rms, chroma_12xT) at ~0.25s resolution for structure analysis."""
    if not audio_path.exists():
        t = np.linspace(0.0, max(1.0, duration), 100)
        return t, np.ones_like(t) * 0.1, np.zeros((12, len(t)))
    sr = 16000
    hop = 4096  # 0.256s per frame
    y, _ = librosa.load(str(audio_path), sr=sr, mono=True)
    rms = librosa.feature.rms(y=y, frame_length=4096, hop_length=hop)[0].astype(np.float64)
    rms_s = median_filter(rms, size=5)
    try:
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=hop)
    except Exception:
        chroma = librosa.feature.chroma_stft(y=y, sr=sr, hop_length=hop)
    times = librosa.frames_to_time(np.arange(len(rms_s)), sr=sr, hop_length=hop)
    return times, rms_s, chroma


def detect_song_sections(
    orig_path: Path,
    env: dict[str, Any],
    lines: list[dict[str, Any]],
    duration: float,
    bpm: float = 100.0,
) -> list[dict[str, Any]]:
    """
    Divide the track into clear, contiguous musical sections:
    Вступление, Куплет 1, Припев, Проигрыш, Куплет 2, Бридж, Финал.
    """
    dur = round(max(1.0, float(duration or env.get("duration") or 1.0)), 3)
    mix_t, mix_rms, mix_chroma = _compute_mix_features(orig_path, dur)

    def _mean_mix_rms(t0: float, t1: float) -> float:
        m = (mix_t >= t0) & (mix_t <= t1)
        return float(np.mean(mix_rms[m])) if np.any(m) else 0.0

    # Case A: Purely instrumental track (no vocals detected and no lyrics lines)
    if not env.get("has_vocals") and not lines:
        return _detect_instrumental_only_sections(mix_t, mix_rms, mix_chroma, dur, bpm)

    # Case B: Lines carry explicit section hints from user-edited headers ([Куплет 1], [Припев], etc.)
    if lines and any(ln.get("_section_hint") for ln in lines):
        return _build_sections_from_hints(lines, env, dur)

    # Case C: Automatic section segmentation from vocal pauses + lyric repetition + mix energy/chroma
    # 1. Establish vocal phrases: prefer `lines` if present, else `env["islands"]`
    if lines:
        phrases = [
            {
                "start": float(ln["start"]),
                "end": float(ln["end"]),
                "text": str(ln.get("text") or ""),
                "line_idx": i,
            }
            for i, ln in enumerate(lines)
        ]
    else:
        phrases = [
            {"start": float(a), "end": float(b), "text": "", "line_idx": -1}
            for a, b in (env.get("islands") or [])
        ]

    if not phrases:
        return _detect_instrumental_only_sections(mix_t, mix_rms, mix_chroma, dur, bpm)

    # 2. Identify chorus-like repeating lines (repeating across macro-cycles separated by >= 28s)
    n_phr = len(phrases)
    distant_repeat_score = [0.0] * n_phr
    local_repeat_score = [0.0] * n_phr
    for i in range(n_phr):
        ti = phrases[i]["text"]
        if len(_normalize_word(ti)) < 5:
            continue
        for j in range(n_phr):
            if i == j:
                continue
            dt = abs(phrases[i]["start"] - phrases[j]["start"])
            sim = _line_similarity(ti, phrases[j]["text"])
            if dt >= 28.0:
                if sim > distant_repeat_score[i]:
                    distant_repeat_score[i] = sim
            elif 3.0 <= dt < 24.0:
                if sim > local_repeat_score[i]:
                    local_repeat_score[i] = sim

    has_text_repeats = any(s >= 0.44 for s in distant_repeat_score)

    # Smooth chorus affinity across neighboring lines
    is_chorus_line = [False] * n_phr
    if has_text_repeats:
        for i in range(n_phr):
            win = distant_repeat_score[max(0, i - 1) : min(n_phr, i + 2)]
            if distant_repeat_score[i] >= 0.43 or (
                distant_repeat_score[i] >= 0.30 and sum(1 for x in win if x >= 0.45) >= 1
            ):
                is_chorus_line[i] = True
        # Fill single-line gaps inside a chorus run (e.g. a 3-word line surrounded by chorus lines)
        for i in range(1, n_phr - 1):
            if not is_chorus_line[i] and is_chorus_line[i - 1] and is_chorus_line[i + 1]:
                if phrases[i]["start"] - phrases[i - 1]["end"] < 2.2:
                    is_chorus_line[i] = True

    # 3. Group phrases into macro vocal spans separated by instrumental breaks (>= 3.8s)
    #    or medium structural pauses (>= 2.5s)
    raw_spans: list[dict[str, Any]] = []
    first_start = phrases[0]["start"]
    if first_start >= 2.8:
        raw_spans.append(
            {"start": 0.0, "end": first_start, "type": "intro", "label": "Вступление", "has_vocals": False}
        )

    vocal_groups: list[list[int]] = [[0]]
    for i in range(1, n_phr):
        gap = phrases[i]["start"] - phrases[i - 1]["end"]
        if gap >= 2.6:
            vocal_groups.append([i])
        else:
            vocal_groups[-1].append(i)

    # Within each vocal group, split further when transitioning between non-chorus and chorus runs
    # OR when a long vocal group (> 30s) has an acoustic energy/chroma shift!
    refined_groups: list[tuple[list[int], str | None]] = []
    for grp in vocal_groups:
        g_start = phrases[grp[0]]["start"]
        g_end = phrases[grp[-1]]["end"]
        g_dur = g_end - g_start

        if has_text_repeats and len(grp) >= 4:
            # Split at clean transitions between non-chorus (>=2 lines) and chorus (>=2 lines)
            sub: list[int] = [grp[0]]
            cur_flag = is_chorus_line[grp[0]]
            for idx in grp[1:]:
                flag = is_chorus_line[idx]
                if flag != cur_flag and len(sub) >= 2:
                    # Confirm remaining lines in grp mostly have `flag`
                    rem_pos = grp.index(idx)
                    rem = grp[rem_pos : rem_pos + 2]
                    if all(is_chorus_line[r] == flag for r in rem):
                        refined_groups.append((sub, "chorus" if cur_flag else None))
                        sub = [idx]
                        cur_flag = flag
                        continue
                sub.append(idx)
            refined_groups.append((sub, "chorus" if cur_flag and len(sub) >= 2 else None))
        elif g_dur >= 30.0 and len(grp) >= 4:
            # Acoustic energy / novelty split for long continuous vocal blocks when lyrics lack repeats
            best_k = None
            best_jump = -1e9
            for k in range(2, len(grp) - 1):
                t_split = phrases[grp[k]]["start"]
                if (t_split - g_start) < 12.0 or (g_end - t_split) < 12.0:
                    continue
                rms_before = _mean_mix_rms(g_start, t_split)
                rms_after = _mean_mix_rms(t_split, g_end)
                gap_bonus = min(1.5, phrases[grp[k]]["start"] - phrases[grp[k - 1]]["end"]) * 0.04
                jump = abs(rms_after - rms_before) + gap_bonus
                if jump > best_jump:
                    best_jump = jump
                    best_k = k
            if best_k is not None:
                g1 = grp[:best_k]
                g2 = grp[best_k:]
                r1 = _mean_mix_rms(phrases[g1[0]]["start"], phrases[g1[-1]]["end"])
                r2 = _mean_mix_rms(phrases[g2[0]]["start"], phrases[g2[-1]]["end"])
                refined_groups.append((g1, "chorus" if r1 > r2 * 1.18 else None))
                refined_groups.append((g2, "chorus" if r2 >= r1 * 1.08 else None))
            else:
                refined_groups.append((grp, None))
        else:
            all_ch = has_text_repeats and sum(1 for i in grp if is_chorus_line[i]) >= max(1, int(len(grp) * 0.6))
            refined_groups.append((grp, "chorus" if all_ch else None))

    # Merge adjacent tiny groups (< 7s) or consecutive identical chorus groups separated by < 3.8s
    merged_groups: list[tuple[list[int], str | None]] = []
    for grp, hint in refined_groups:
        if merged_groups:
            prev_grp, prev_hint = merged_groups[-1]
            gap = phrases[grp[0]]["start"] - phrases[prev_grp[-1]]["end"]
            g_dur = phrases[grp[-1]]["end"] - phrases[grp[0]]["start"]
            if gap < 3.8 and ((prev_hint == "chorus" and hint == "chorus") or g_dur < 6.5):
                merged_groups[-1] = (prev_grp + grp, prev_hint or hint)
                continue
        merged_groups.append((grp, hint))

    # Compute overall vocal section energy median to help classify Verse vs Chorus vs Bridge
    grp_energies = [
        _mean_mix_rms(phrases[g[0]]["start"], phrases[g[-1]]["end"]) for g, _ in merged_groups
    ]
    med_energy = float(np.median(grp_energies)) if grp_energies else 0.1

    verse_num = 0
    seen_chorus = False
    seen_verse_count = 0

    for g_idx, (grp, hint) in enumerate(merged_groups):
        s_start = phrases[grp[0]]["start"]
        s_end = phrases[grp[-1]]["end"]

        # Check gap from previous span: if >= 3.8s, insert Проигрыш!
        if raw_spans:
            prev_end = raw_spans[-1]["end"]
            gap = s_start - prev_end
            if gap >= 3.8:
                raw_spans.append(
                    {
                        "start": prev_end,
                        "end": s_start,
                        "type": "interlude",
                        "label": "Проигрыш",
                        "has_vocals": False,
                    }
                )
            else:
                # Close small breath gap smoothly
                mid = round((prev_end + s_start) * 0.5, 3) if raw_spans[-1]["has_vocals"] else prev_end
                if raw_spans[-1]["has_vocals"]:
                    raw_spans[-1]["end"] = mid
                    s_start = mid
                else:
                    s_start = prev_end
        else:
            s_start = 0.0

        # Decide type: chorus / bridge / verse
        sec_type = hint
        if sec_type is None:
            e_cur = grp_energies[g_idx]
            avg_local_rep = float(np.mean([local_repeat_score[i] for i in grp]))
            # If we already had at least 1 verse and 1 chorus, and we're past 48% of the track,
            # a contrasting or locally-repeated section before the final chorus is a Bridge!
            has_later_vocal = g_idx < len(merged_groups) - 1
            if (
                seen_chorus
                and seen_verse_count >= 2
                and s_start >= dur * 0.45
                and (has_later_vocal or avg_local_rep >= 0.45)
            ):
                sec_type = "bridge"
            elif not has_text_repeats and seen_verse_count >= 1 and e_cur >= med_energy * 1.12 and not seen_chorus:
                sec_type = "chorus"
            else:
                sec_type = "verse"

        if sec_type == "chorus":
            seen_chorus = True
            label = "Припев"
        elif sec_type == "bridge":
            label = "Бридж"
        else:
            verse_num += 1
            seen_verse_count += 1
            label = f"Куплет {verse_num}"

        raw_spans.append(
            {
                "start": s_start,
                "end": s_end,
                "type": sec_type,
                "label": label,
                "has_vocals": True,
            }
        )

    # Trailing outro
    last_end = raw_spans[-1]["end"]
    if dur - last_end >= 3.2:
        raw_spans.append(
            {
                "start": last_end,
                "end": dur,
                "type": "outro",
                "label": "Финал",
                "has_vocals": False,
            }
        )
    else:
        raw_spans[-1]["end"] = dur

    # If only 1 verse exists across the whole song, keep "Куплет 1" or "Куплет" (Куплет 1 is requested in spec)
    return _finalize_sections(raw_spans, lines, dur)


def _detect_instrumental_only_sections(
    mix_t: np.ndarray,
    mix_rms: np.ndarray,
    mix_chroma: np.ndarray,
    dur: float,
    bpm: float,
) -> list[dict[str, Any]]:
    """Fallback structure segmentation for purely instrumental tracks using chroma agglomerative clustering."""
    n_frames = mix_chroma.shape[1]
    target_k = max(2, min(6, int(round(dur / 32.0))))
    if n_frames < target_k * 4:
        return _finalize_sections(
            [{"start": 0.0, "end": dur, "type": "interlude", "label": "Инструментал", "has_vocals": False}],
            [],
            dur,
        )

    try:
        bounds = librosa.segment.agglomerative(mix_chroma, k=target_k)
        b_times = [float(mix_t[min(n_frames - 1, idx)]) for idx in bounds]
    except Exception:
        b_times = [i * (dur / target_k) for i in range(target_k)]

    b_times[0] = 0.0
    b_times.append(dur)

    spans: list[dict[str, Any]] = []
    part_idx = 0
    for i in range(len(b_times) - 1):
        a, b = b_times[i], b_times[i + 1]
        if b - a < 4.0 and spans:
            spans[-1]["end"] = b
            continue
        if i == 0 and (b - a) <= 22.0:
            s_type, lbl = "intro", "Вступление"
        elif i == len(b_times) - 2 and (b - a) <= 25.0:
            s_type, lbl = "outro", "Финал"
        else:
            part_idx += 1
            s_type, lbl = "interlude", f"Часть {part_idx}"
        spans.append({"start": a, "end": b, "type": s_type, "label": lbl, "has_vocals": False})

    if spans:
        spans[-1]["end"] = dur
    return _finalize_sections(spans, [], dur)


def _build_sections_from_hints(
    lines: list[dict[str, Any]],
    env: dict[str, Any],
    dur: float,
) -> list[dict[str, Any]]:
    """Build contiguous sections honoring explicit user section headers plus long instrumental breaks."""
    spans: list[dict[str, Any]] = []
    first_start = float(lines[0]["start"])
    if first_start >= 2.8:
        spans.append({"start": 0.0, "end": first_start, "type": "intro", "label": "Вступление", "has_vocals": False})

    groups: list[tuple[str, str, list[dict[str, Any]]]] = []
    for ln in lines:
        h_type, h_label = ln.get("_section_hint") or ("verse", "Куплет 1")
        if groups and groups[-1][1] == h_label and (float(ln["start"]) - float(groups[-1][2][-1]["end"])) < 5.4:
            groups[-1][2].append(ln)
        else:
            groups.append((h_type, h_label, [ln]))

    for h_type, h_label, grp_lines in groups:
        s_start = float(grp_lines[0]["start"])
        s_end = float(grp_lines[-1]["end"])
        if spans:
            prev_end = spans[-1]["end"]
            gap = s_start - prev_end
            if gap >= 4.2:
                spans.append(
                    {"start": prev_end, "end": s_start, "type": "interlude", "label": "Проигрыш", "has_vocals": False}
                )
            elif spans[-1]["has_vocals"]:
                mid = round((prev_end + s_start) * 0.5, 3)
                spans[-1]["end"] = mid
                s_start = mid
            else:
                s_start = prev_end
        else:
            s_start = 0.0

        spans.append(
            {
                "start": s_start,
                "end": s_end,
                "type": h_type,
                "label": h_label,
                "has_vocals": True,
            }
        )

    if spans:
        if dur - spans[-1]["end"] >= 3.2:
            spans.append(
                {"start": spans[-1]["end"], "end": dur, "type": "outro", "label": "Финал", "has_vocals": False}
            )
        else:
            spans[-1]["end"] = dur

    return _finalize_sections(spans, lines, dur)


def _finalize_sections(
    raw_spans: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    dur: float,
) -> list[dict[str, Any]]:
    """Assign IDs, clamp contiguous boundaries [0..dur], and tag every line with section_id & section_label."""
    sections: list[dict[str, Any]] = []
    for idx, sp in enumerate(raw_spans):
        st = 0.0 if idx == 0 else sections[-1]["end"]
        en = dur if idx == len(raw_spans) - 1 else round(max(st + 0.2, min(dur, float(sp["end"]))), 3)
        sections.append(
            {
                "id": f"sec_{idx}",
                "start": round(st, 3),
                "end": round(en, 3),
                "type": sp["type"],
                "label": sp["label"],
                "has_vocals": bool(sp.get("has_vocals", True)),
            }
        )

    for ln in lines:
        ln.pop("_section_hint", None)
        mid_t = 0.5 * (float(ln["start"]) + float(ln["end"]))
        matched_sec = sections[0] if sections else None
        for sec in sections:
            if sec["start"] - 0.05 <= mid_t <= sec["end"] + 0.05:
                matched_sec = sec
                if sec["has_vocals"]:
                    break
        if matched_sec:
            ln["section_id"] = matched_sec["id"]
            ln["section_label"] = matched_sec["label"]

    return sections


def format_raw_lyrics_text(sections: list[dict[str, Any]], lines: list[dict[str, Any]]) -> str:
    """Render clean editable songbook text with [Section] headers for the Lyrics Editor modal."""
    if not lines:
        return ""
    blocks: list[str] = []
    last_sec_id: str | None = None
    sec_by_id = {s["id"]: s for s in sections}

    for ln in lines:
        sid = ln.get("section_id")
        if sid and sid != last_sec_id:
            sec = sec_by_id.get(sid)
            if sec:
                if blocks:
                    blocks.append("")
                blocks.append(f"[{sec['label']}]")
            last_sec_id = sid
        blocks.append(str(ln.get("text") or "").strip())

    return "\n".join(blocks).strip()


# ---------------- Manual Lyrics Parsing & Forced Vocal Alignment ----------------
def _parse_section_header(raw_line: str, auto_verse_counter: list[int]) -> tuple[str, str] | None:
    stripped = raw_line.strip()
    if not stripped:
        return None
    for rx, s_type, base_label in _SECTION_HEADER_PATTERNS:
        m = rx.match(stripped)
        if m:
            if s_type == "verse":
                num_str = (m.group(1) or m.group(2) or "").strip()
                if num_str:
                    v_num = int(num_str)
                    auto_verse_counter[0] = max(auto_verse_counter[0], v_num)
                else:
                    auto_verse_counter[0] += 1
                    v_num = auto_verse_counter[0]
                return ("verse", f"Куплет {v_num}")
            return (s_type, base_label)
    return None


def _align_words_to_vocal_energy(
    parsed_lines: list[dict[str, Any]],
    asr_words: list[dict[str, Any]],
    env: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Synchronize user-supplied lines & words to `vocals.wav` using:
    1. Needleman-Wunsch phonetic/character sequence alignment against ASR word anchors, AND
    2. Cumulative vocal-bandpass RMS energy distribution across active vocal frames (skipping silences!).
    """
    dur = float(env["duration"])
    times: np.ndarray = env["times"]
    rms: np.ndarray = env["rms"]
    active: np.ndarray = env["active"]
    dt = float(times[1] - times[0]) if len(times) > 1 else 0.02

    # Flatten user words with line metadata
    flat_user: list[dict[str, Any]] = []
    for l_idx, pl in enumerate(parsed_lines):
        for w_pos, tok in enumerate(pl["tokens"]):
            flat_user.append(
                {
                    "word": tok,
                    "norm": _normalize_word(tok),
                    "weight": _word_weight(tok),
                    "line_idx": l_idx,
                    "is_line_start": w_pos == 0,
                    "stanza_break": pl.get("stanza_break", False) and w_pos == 0,
                }
            )

    m_len = len(flat_user)
    if m_len == 0:
        return []

    # Build cumulative vocal energy curve over `times`:
    # Active vocal frames contribute (0.18 + sqrt(rms/max_rms)); silent frames contribute near-zero (0.0015)
    # so words NEVER get placed inside instrumental intros, interludes, or breath pauses!
    max_rms = max(1e-4, float(np.max(rms)) if len(rms) else 1.0)
    frame_density = np.where(active, 0.22 + np.sqrt(np.clip(rms / max_rms, 0.0, 1.0)), 0.0012)
    cum_energy = np.concatenate([[0.0], np.cumsum(frame_density)])

    def _time_to_frame(t_val: float) -> int:
        return int(np.clip(round(t_val / dt), 0, len(times) - 1))

    def _distribute_span_on_energy(u_indices: list[int], t_left: float, t_right: float) -> dict[int, tuple[float, float]]:
        out_map: dict[int, tuple[float, float]] = {}
        if not u_indices:
            return out_map
        t_l = max(0.0, min(dur, t_left))
        t_r = max(t_l + 0.12 * len(u_indices), min(dur, t_right))

        f0 = _time_to_frame(t_l)
        f1 = max(f0 + 1, min(len(times), _time_to_frame(t_r) + 1))

        e0 = cum_energy[f0]
        e_total = max(1e-6, cum_energy[f1] - e0)

        # Add small virtual pause weights before line breaks / stanza breaks so lines naturally separate at breaths
        item_weights: list[tuple[str, int, float]] = []
        for k_pos, ui in enumerate(u_indices):
            uw = flat_user[ui]
            if k_pos > 0 and uw["stanza_break"]:
                item_weights.append(("pause", -1, 1.35))
            elif k_pos > 0 and uw["is_line_start"]:
                item_weights.append(("pause", -1, 0.45))
            item_weights.append(("word", ui, uw["weight"]))

        tot_w = sum(w for _, _, w in item_weights) or 1.0
        acc_w = 0.0
        seg_slice = cum_energy[f0 : f1 + 1]

        for kind, ui, wt in item_weights:
            e_start = e0 + e_total * (acc_w / tot_w)
            acc_w += wt
            e_end = e0 + e_total * (acc_w / tot_w)
            if kind != "word":
                continue

            idx_s = f0 + int(np.searchsorted(seg_slice, e_start, side="left"))
            idx_e = f0 + int(np.searchsorted(seg_slice, e_end, side="right"))
            idx_s = min(len(times) - 1, max(f0, idx_s))
            idx_e = min(len(times) - 1, max(idx_s, idx_e))

            # Trim leading/trailing inactive silence frames from this word's window
            while idx_s < idx_e and not active[idx_s]:
                idx_s += 1
            while idx_e > idx_s and not active[idx_e]:
                idx_e -= 1

            ws = float(times[idx_s])
            we = max(ws + 0.12, float(times[idx_e]) + dt)
            # Cap unrealistically long single-word sustain (> 4.2s) if silence follows
            if we - ws > 4.2:
                we = ws + 4.2
            out_map[ui] = (round(ws, 3), round(min(dur, we), 3))

        return out_map

    # 1. Needleman-Wunsch alignment against cached ASR words (if available)
    anchors: dict[int, tuple[float, float]] = {}
    n_len = len(asr_words)
    if n_len >= 3:
        dp = np.full((m_len + 1, n_len + 1), -1e9, dtype=np.float64)
        ptr = np.zeros((m_len + 1, n_len + 1), dtype=np.uint8)  # 1=diag, 2=up(skip user), 3=left(skip asr)
        dp[0, 0] = 0.0
        skip_u = -0.42
        skip_a = -0.38

        for i in range(1, m_len + 1):
            dp[i, 0] = i * skip_u
            ptr[i, 0] = 2
        for j in range(1, n_len + 1):
            dp[0, j] = j * skip_a
            ptr[0, j] = 3

        for i in range(1, m_len + 1):
            u_word = flat_user[i - 1]["word"]
            u_pos_frac = (i - 1) / max(1.0, float(m_len))
            for j in range(1, n_len + 1):
                a_word = asr_words[j - 1]["word"]
                a_pos_frac = (j - 1) / max(1.0, float(n_len))
                sim = _word_similarity(u_word, a_word)
                pos_pen = -0.32 * abs(u_pos_frac - a_pos_frac)
                m_score = (3.4 * sim + pos_pen) if sim >= 0.44 else (-1.15 + sim + pos_pen)

                c_diag = dp[i - 1, j - 1] + m_score
                c_up = dp[i - 1, j] + skip_u
                c_left = dp[i, j - 1] + skip_a

                if c_diag >= c_up and c_diag >= c_left:
                    dp[i, j] = c_diag
                    ptr[i, j] = 1
                elif c_up >= c_left:
                    dp[i, j] = c_up
                    ptr[i, j] = 2
                else:
                    dp[i, j] = c_left
                    ptr[i, j] = 3

        # Backtrack
        ii, jj = m_len, n_len
        raw_pairs: list[tuple[int, int, float]] = []
        while ii > 0 or jj > 0:
            move = int(ptr[ii, jj])
            if ii > 0 and jj > 0 and move == 1:
                sim = _word_similarity(flat_user[ii - 1]["word"], asr_words[jj - 1]["word"])
                if sim >= 0.48:
                    raw_pairs.append((ii - 1, jj - 1, sim))
                ii -= 1
                jj -= 1
            elif ii > 0 and (jj == 0 or move == 2):
                ii -= 1
            else:
                jj -= 1
        raw_pairs.reverse()

        for ui, aj, _ in raw_pairs:
            aw = asr_words[aj]
            anchors[ui] = (float(aw["start"]), float(aw["end"]))

    # 2. Fill all unanchored user words across active vocal energy between anchors
    islands = env.get("islands") or []
    t_voc_first = islands[0][0] if islands else 0.0
    t_voc_last = islands[-1][1] if islands else dur

    word_timings: dict[int, tuple[float, float]] = dict(anchors)
    sorted_anchor_idxs = sorted(anchors.keys())

    if not sorted_anchor_idxs:
        word_timings.update(_distribute_span_on_energy(list(range(m_len)), t_voc_first, t_voc_last))
    else:
        # Leading unanchored words
        first_a = sorted_anchor_idxs[0]
        if first_a > 0:
            t_r = max(t_voc_first + 0.15, anchors[first_a][0])
            word_timings.update(_distribute_span_on_energy(list(range(0, first_a)), t_voc_first, t_r))

        # Interior unanchored gaps
        for k in range(len(sorted_anchor_idxs) - 1):
            a_left = sorted_anchor_idxs[k]
            a_right = sorted_anchor_idxs[k + 1]
            if a_right - a_left > 1:
                unmatched = list(range(a_left + 1, a_right))
                t_l = anchors[a_left][1]
                t_r = max(t_l + 0.08 * len(unmatched), anchors[a_right][0])
                word_timings.update(_distribute_span_on_energy(unmatched, t_l, t_r))

        # Trailing unanchored words
        last_a = sorted_anchor_idxs[-1]
        if last_a < m_len - 1:
            t_l = anchors[last_a][1]
            t_r = max(t_l + 0.25, t_voc_last)
            word_timings.update(_distribute_span_on_energy(list(range(last_a + 1, m_len)), t_l, t_r))

    # 3. Reassemble sanitized lines with exact word timings
    all_aligned_words: list[dict[str, Any]] = []
    for ui in range(m_len):
        ws, we = word_timings.get(ui, (0.0, 0.2))
        all_aligned_words.append({"word": flat_user[ui]["word"], "start": ws, "end": we})
    all_aligned_words = _sanitize_word_timings(all_aligned_words, env)

    out_lines: list[dict[str, Any]] = []
    cursor = 0
    for l_idx, pl in enumerate(parsed_lines):
        cnt = len(pl["tokens"])
        l_words = all_aligned_words[cursor : cursor + cnt]
        cursor += cnt
        if not l_words:
            continue
        ln_obj: dict[str, Any] = {
            "index": len(out_lines),
            "start": l_words[0]["start"],
            "end": l_words[-1]["end"],
            "text": pl["text"],
            "words": l_words,
        }
        if pl.get("section_hint"):
            ln_obj["_section_hint"] = pl["section_hint"]
        out_lines.append(ln_obj)

    return out_lines


# ---------------- Public Project Pipeline Functions ----------------
def load_project_lyrics(pdir: Path) -> dict[str, Any] | None:
    fpath = pdir / "lyrics.json"
    if not fpath.exists():
        return None
    try:
        data = json.loads(fpath.read_text(encoding="utf-8"))
        # Strip internal ASR cache before sending large payload to browser if needed, or keep compact
        public = dict(data)
        public.pop("_asr_words", None)
        return public
    except Exception as exc:
        logger.warning("Failed to parse %s: %s", fpath, exc)
        return None


def analyze_project_lyrics(
    pdir: Path,
    meta: dict[str, Any],
    *,
    model_size: str = "small",
    language: str | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """
    Run automatic vocals transcription + musical structure section detection
    and write `pdir / lyrics.json`.
    """
    orig_wav = pdir / "original.wav"
    stems_dir = pdir / "stems"
    stems = meta.get("stems") or {}

    vocals_wav = stems_dir / (stems.get("vocals") or "vocals.wav")
    duration = float(meta.get("duration") or 0.0)
    bpm = float(meta.get("bpm") or 100.0)

    if progress_cb:
        progress_cb(94, "Анализ вокальной дорожки и структуры частей песни...")

    env = extract_vocal_envelope(vocals_wav, duration=duration)
    dur = float(env["duration"] or duration)

    words, det_lang, engine_label = transcribe_vocals_whisper(
        vocals_wav,
        env,
        model_size=model_size,
        language=language,
        progress_cb=progress_cb,
    )
    lines = group_words_into_lines(words)
    sections = detect_song_sections(orig_wav, env, lines, duration=dur, bpm=bpm)
    raw_text = format_raw_lyrics_text(sections, lines)

    payload: dict[str, Any] = {
        "engine": engine_label,
        "language": det_lang,
        "duration": round(dur, 3),
        "bpm": bpm,
        "has_vocals": bool(env["has_vocals"]),
        "raw_text": raw_text,
        "sections": sections,
        "lines": lines,
        "_asr_words": words,
    }

    out_path = pdir / "lyrics.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    meta["has_lyrics"] = True
    meta["section_count"] = len(sections)

    public = dict(payload)
    public.pop("_asr_words", None)
    return public


def sync_manual_lyrics(
    pdir: Path,
    meta: dict[str, Any],
    raw_text: str,
) -> dict[str, Any]:
    """
    Synchronize user-edited or pasted lyrics text against `stems/vocals.wav`
    and update `lyrics.json` with accurate section, line, and word timestamps.
    """
    orig_wav = pdir / "original.wav"
    stems_dir = pdir / "stems"
    stems = meta.get("stems") or {}
    vocals_wav = stems_dir / (stems.get("vocals") or "vocals.wav")
    duration = float(meta.get("duration") or 0.0)
    bpm = float(meta.get("bpm") or 100.0)

    env = extract_vocal_envelope(vocals_wav, duration=duration)
    dur = float(env["duration"] or duration)

    # Load cached ASR anchors if available (or run Whisper once if vocals exist and no cache yet)
    existing_raw: dict[str, Any] = {}
    lyrics_file = pdir / "lyrics.json"
    if lyrics_file.exists():
        try:
            existing_raw = json.loads(lyrics_file.read_text(encoding="utf-8"))
        except Exception:
            existing_raw = {}

    asr_words: list[dict[str, Any]] = existing_raw.get("_asr_words") or []
    if not asr_words and existing_raw.get("lines"):
        for ln in existing_raw["lines"]:
            for w in ln.get("words") or []:
                asr_words.append({"word": w["word"], "start": w["start"], "end": w["end"]})
    if not asr_words and env.get("has_vocals") and vocals_wav.exists():
        asr_words, _, _ = transcribe_vocals_whisper(vocals_wav, env, model_size="small")

    text_clean = (raw_text or "").replace("\r\n", "\n").strip()
    if not text_clean:
        sections = detect_song_sections(orig_wav, env, [], duration=dur, bpm=bpm)
        payload = {
            "engine": "Ручная разметка (без текста)",
            "language": existing_raw.get("language") or "ru",
            "duration": round(dur, 3),
            "bpm": bpm,
            "has_vocals": bool(env["has_vocals"]),
            "raw_text": "",
            "sections": sections,
            "lines": [],
            "_asr_words": asr_words,
        }
        lyrics_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        public = dict(payload)
        public.pop("_asr_words", None)
        return public

    # Check if user pasted LRC timestamped lines `[mm:ss.xx] ...`
    raw_rows = text_clean.split("\n")
    lrc_matches = [(_LRC_LINE_RE.match(r), r) for r in raw_rows if r.strip()]
    is_lrc = sum(1 for m, _ in lrc_matches if m) >= max(2, int(len(lrc_matches) * 0.5))

    auto_verse_counter = [0]
    current_hint: tuple[str, str] | None = None

    if is_lrc:
        lrc_entries: list[tuple[float, str, tuple[str, str] | None]] = []
        for r in raw_rows:
            s = r.strip()
            if not s:
                continue
            hdr = _parse_section_header(s, auto_verse_counter)
            if hdr:
                current_hint = hdr
                continue
            m = _LRC_LINE_RE.match(s)
            if m:
                mm = int(m.group(1))
                ss = int(m.group(2))
                frac_s = m.group(3) or "0"
                frac = int(frac_s) / (1000.0 if len(frac_s) == 3 else (100.0 if len(frac_s) == 2 else 10.0))
                t_sec = mm * 60.0 + ss + frac
                body = m.group(4).strip()
                hdr_body = _parse_section_header(body, auto_verse_counter)
                if hdr_body:
                    current_hint = hdr_body
                elif body:
                    lrc_entries.append((t_sec, body, current_hint))

        lines: list[dict[str, Any]] = []
        for idx, (t_st, body, hint) in enumerate(lrc_entries):
            next_t = lrc_entries[idx + 1][0] - 0.12 if idx + 1 < len(lrc_entries) else min(dur, t_st + 5.0)
            t_en = max(t_st + 0.4, min(dur, next_t, t_st + 7.5))
            toks = [tok for tok in body.split() if tok.strip()]
            weights = [_word_weight(t) for t in toks]
            tot_w = sum(weights) or 1.0
            cur_t = t_st
            w_list: list[dict[str, Any]] = []
            for tok, wt in zip(toks, weights):
                wd = (t_en - t_st) * (wt / tot_w)
                w_list.append({"word": tok, "start": round(cur_t, 3), "end": round(cur_t + max(0.1, wd), 3)})
                cur_t += wd
            ln_item: dict[str, Any] = {
                "index": len(lines),
                "start": round(t_st, 3),
                "end": round(w_list[-1]["end"], 3) if w_list else round(t_en, 3),
                "text": body,
                "words": w_list,
            }
            if hint:
                ln_item["_section_hint"] = hint
            lines.append(ln_item)
    else:
        parsed_lines: list[dict[str, Any]] = []
        pending_stanza_break = False

        for r in raw_rows:
            s = r.strip()
            if not s:
                pending_stanza_break = True
                continue
            hdr = _parse_section_header(s, auto_verse_counter)
            if hdr:
                current_hint = hdr
                pending_stanza_break = True
                continue
            toks = [tok for tok in s.split() if _normalize_word(tok) or len(tok.strip()) > 0]
            toks = [tok for tok in toks if any(ch.isalnum() for ch in tok)]
            if not toks:
                continue
            parsed_lines.append(
                {
                    "text": s,
                    "tokens": toks,
                    "section_hint": current_hint,
                    "stanza_break": pending_stanza_break,
                }
            )
            pending_stanza_break = False

        lines = _align_words_to_vocal_energy(parsed_lines, asr_words, env)

    sections = detect_song_sections(orig_wav, env, lines, duration=dur, bpm=bpm)
    formatted_raw = format_raw_lyrics_text(sections, lines) or text_clean

    payload = {
        "engine": "Синхронизация по вокалу (vocals.wav)",
        "language": existing_raw.get("language") or "ru",
        "duration": round(dur, 3),
        "bpm": bpm,
        "has_vocals": bool(env["has_vocals"]),
        "raw_text": formatted_raw,
        "sections": sections,
        "lines": lines,
        "_asr_words": asr_words,
    }
    lyrics_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    meta["has_lyrics"] = True
    meta["section_count"] = len(sections)

    public = dict(payload)
    public.pop("_asr_words", None)
    return public
