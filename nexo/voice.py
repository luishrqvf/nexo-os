"""Transcrição de voz local (faster-whisper). O áudio nunca sai da máquina."""
import asyncio
import os
import tempfile
import threading

_model = {"name": None, "obj": None}
_lock = threading.Lock()


class VoiceError(Exception):
    pass


def _load(name):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise VoiceError("Voz indisponível: instale com  pip install faster-whisper")
    with _lock:
        if _model["name"] != name:
            try:
                _model["obj"] = WhisperModel(name, device="cpu", compute_type="int8")
            except Exception as e:
                raise VoiceError(f"Não consegui carregar o modelo de voz '{name}' "
                                 f"(na primeira vez ele é baixado da internet): {e}")
            _model["name"] = name
        return _model["obj"]


def _transcribe(audio: bytes, name: str, suffix: str):
    model = _load(name)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(audio)
        path = f.name
    try:
        segments, _ = model.transcribe(path, language="pt", vad_filter=True, beam_size=5)
        return " ".join(s.text.strip() for s in segments).strip()
    finally:
        os.unlink(path)


async def transcribe(audio: bytes, name="small", content_type="audio/webm"):
    if not audio:
        raise VoiceError("Áudio vazio.")
    suffix = ".ogg" if "ogg" in content_type else ".mp4" if "mp4" in content_type else ".webm"
    return await asyncio.to_thread(_transcribe, audio, name, suffix)
