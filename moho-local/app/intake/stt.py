"""Speech to text (spec 3.3 of the local plan). Uses faster-whisper when it is
installed; otherwise the simulator's 「模擬辨識文字」 field stands in for it."""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

from .. import db


class STTError(Exception):
    pass


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def active_provider() -> str:
    p = db.get_setting("stt_provider") or "auto"
    if p == "auto":
        return "whisper" if whisper_available() else "manual"
    return p


@lru_cache(maxsize=2)
def _model(size: str):
    from faster_whisper import WhisperModel
    return WhisperModel(size, device="auto", compute_type="int8")


def _to_traditional(text: str) -> str:
    try:
        import opencc  # opencc-python-reimplemented
        return opencc.OpenCC("s2twp").convert(text)
    except Exception:
        return text


def transcribe(path: Path, manual_text: str | None, hint_words: list[str]) -> tuple[str, float, list[dict]]:
    """Return (transcript, confidence 0..1, segments[{start,end,text,confidence}])."""
    provider = active_provider()
    if provider == "manual" or (manual_text and manual_text.strip()):
        text = (manual_text or "").strip()
        if not text:
            raise STTError("沒有安裝語音辨識，也沒有填「模擬辨識文字」")
        return text, 1.0, [{"start": 0.0, "end": 0.0, "text": text, "confidence": 1.0}]
    model = _model(db.get_setting("whisper_model") or "small")
    prompt = "以下是批發客戶用國語下訂單的語音，可能提到：" + "、".join(hint_words[:60])
    segs, _info = model.transcribe(str(path), language="zh", initial_prompt=prompt, vad_filter=True)
    out = []
    for s in segs:
        conf = math.exp(s.avg_logprob) if s.avg_logprob is not None else 0.0
        out.append({"start": round(s.start, 1), "end": round(s.end, 1),
                    "text": _to_traditional(s.text.strip()), "confidence": round(conf, 2)})
    if not out:
        raise STTError("語音裡沒有辨識出任何內容")
    text = "".join(s["text"] for s in out)
    conf = sum(s["confidence"] for s in out) / len(out)
    return text, round(conf, 2), out
