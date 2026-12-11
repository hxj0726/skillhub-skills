---
name: openai-whisper
description: "Local speech-to-text with the Whisper CLI (no API key)."
description_zh: "本地语音转文字（无需 API 密钥）"
description_en: "Local speech-to-text (no API key needed)"
version: 1.0.1
display_name: "openai-whisper"
display_name_en: "openai-whisper"
visibility: "public"
---

# Whisper (CLI)

Use `whisper` to transcribe audio locally.

Quick start
- `whisper /path/audio.mp3 --model small --output_format txt --output_dir .`
- `whisper /path/audio.m4a --model small --task translate --output_format srt` (translation: never `turbo`)

## Mandatory workflow

1. **Preflight** — check `whisper` and `ffmpeg` are on PATH, and whether the target model is already cached (`~/.cache/whisper`, or the HF cache if using faster-whisper). If whisper is missing, tell the user it is a prerequisite and how to install it (see `references/model-selection.md` § Install) before building any substitute environment.
2. **Pick the model by rule, not by default** — never let `--model` fall back to the install default; choose explicitly via the decision table in `references/model-selection.md` (a cached model, including a cached `turbo`, is fine to use):
   - User explicitly named a model → use it (no forced trial run), but still state its download size first if it is not cached.
   - Otherwise, first run / model not cached / network speed unknown → start with a small model (`base` or `small`) for a trial run; only move to a larger model after the trial succeeds or the user asks.
   - Before any download of a model ≥ ~500 MB, tell the user the model name, approximate download size, and that the first run may take a while.
   - Whenever you pick a smaller model than the task ideally needs (e.g. verbatim/high-accuracy transcript), state the accuracy trade-off to the user and offer the larger model as a follow-up.
3. **Watch the download; never wait silently** — if a model download shows no meaningful progress within a few minutes (see stall thresholds in the reference), stop it and fall back in this order: already-cached model that meets the need → smaller model → API-based transcription skill if available (only with the user's API key **and** explicit consent to upload the audio to a third party) → tell the user clearly what failed and what they can do (e.g. pre-download the model, retry on a better network).
4. **Deliver** — write output with `--output_format` / `--output_dir`, and report the model used plus any accuracy caveat.

## Notes
- Models download to `~/.cache/whisper` on first run.
- `--model` defaults to `turbo` on this install; always pass `--model` explicitly.
- Model sizes, hardware guidance, stall thresholds and fallback details: `references/model-selection.md` (load when choosing a model or when a download is slow).
