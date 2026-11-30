"""OpenRouter's text-to-speech (OpenAI-compatible endpoint): one voice, the emotion as an inline tag."""

from __future__ import annotations

from typing import Any

from openai import BadRequestError
from pipecat.frames.frames import ErrorFrame, LLMFullResponseStartFrame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.services.openai.tts import OpenAITTSService

from aipet.emotions import RESP_KEY, EmotionFrame, letter_count


class OpenRouterTTSService(OpenAITTSService):
    """OpenAI-compatible speech endpoint of OpenRouter (e.g. Voxtral). Pipecat's OpenAI TTS only
    accepts OpenAI voice names, so the request is rebuilt here with the provider's own voice.

    `emotion_tags`: the pet's emotion → the provider's inline tag, e.g. joie → "[emotion=happy]"
    (Voxtral 3: emotion and pace tags, played and not spoken). Every sentence keeps the same voice;
    it starts with the tag of the emotion in force where it starts (same character offsets as the
    face animation). A new reply starts without a tag (Voxtral reads the tone from the text), and so
    do canned lines (TTSSpeakFrame: fillers, sleepy lines). One voice throughout: switching between
    preset voices per emotion (fr_marie_happy, _sad…) sounded like different people."""

    _settings: Any  # Pipecat's settings object (model, voice, speed), untyped upstream

    def __init__(self, *, voice: str, emotion_tags: dict[str, str] | None = None, **kw):
        super().__init__(**kw)
        self.voice, self.emotion_tags = voice, dict(emotion_tags or {})
        self._emotions: dict[int, list[tuple[int, str]]] = {}  # reply → [(offset, emotion)]
        self._reply, self._spoken, self._speaking_line = 0, 0, False

    def tag_for(self, text: str) -> str:
        """Inline tag for the next sentence of the current reply, "" if none (and count its characters)."""
        if self._speaking_line or not self.emotion_tags:  # filler / canned line: no tag
            return ""
        start, end = self._spoken, self._spoken + letter_count(text)
        self._spoken = end
        current = [e for off, e in self._emotions.get(self._reply, []) if off < end or off == start]
        return self.emotion_tags.get(current[-1], "") if current else ""

    async def process_frame(self, frame, direction):
        if isinstance(frame, EmotionFrame):
            self._emotions.setdefault(frame.response, []).append((frame.offset, frame.emotion))
            for old in [k for k in self._emotions if k < frame.response - 2]:
                del self._emotions[old]
        elif isinstance(frame, LLMFullResponseStartFrame) and RESP_KEY in frame.metadata:
            self._reply, self._spoken = frame.metadata[RESP_KEY], 0
        if isinstance(frame, TTSSpeakFrame):
            self._speaking_line = True
            try:
                await super().process_frame(frame, direction)
            finally:
                self._speaking_line = False
            return
        await super().process_frame(frame, direction)

    async def run_tts(self, text: str, context_id: str):
        tag = self.tag_for(text)
        params = {"input": f"{tag} {text}" if tag else text, "model": self._settings.model, "voice": self.voice}
        params["response_format"] = "pcm"  # raw 16-bit mono at 24 kHz
        if self._settings.speed and self._settings.speed != 1.0:
            params["speed"] = self._settings.speed
        try:
            async with self._client.audio.speech.with_streaming_response.create(**params) as resp:
                if resp.status_code != 200:
                    yield ErrorFrame(error=f"TTS error {resp.status_code}: {await resp.text()}")
                    return
                await self.start_tts_usage_metrics(text)
                async for chunk in resp.iter_bytes(self.chunk_size):
                    if chunk:
                        await self.stop_ttfb_metrics()
                        yield TTSAudioRawFrame(chunk, self.sample_rate, 1, context_id=context_id)
        except BadRequestError as e:
            yield ErrorFrame(error=f"TTS error: {e}")
