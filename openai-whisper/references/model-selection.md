# Whisper model selection, download & fallback

## Model reference (openai-whisper official checkpoints, approximate)

| Model  | Download | VRAM / RAM need | Relative speed | Use for |
|--------|----------|-----------------|----------------|---------|
| tiny   | ~75 MB   | ~1 GB           | fastest        | connectivity / pipeline smoke test |
| base   | ~140 MB  | ~1 GB           | very fast      | first-run trial, quick drafts |
| small  | ~460 MB  | ~2 GB           | fast           | default for everyday transcription on CPU |
| medium | ~1.5 GB  | ~5 GB           | slow on CPU    | higher accuracy, GPU recommended |
| turbo  | ~1.6 GB  | ~6 GB           | fast on GPU    | high accuracy + speed when GPU and model are available |
| large  | ~2.9 GB  | ~10 GB          | slowest        | maximum accuracy, GPU required in practice |

faster-whisper / HF-hosted variants have similar sizes. Download time ≈ size ÷ measured speed; if speed is unknown, say so instead of promising a duration.

## Decision table

Evaluate in order; first match wins.

1. **User explicitly specified a model** → use it; if not cached, state its download size (and that duration depends on network) before downloading — no forced trial run.
2. **Model already cached** → use it (no download) if it meets the accuracy need (a cached `turbo` is fine for transcription, not for translation).
3. **First run, model not cached, network speed unknown** → trial with `base` (or `small`) on the audio (or a short clip). Measure real download speed and processing speed from this trial.
4. **Everyday / quick transcription** → `small` on CPU; `turbo` only if a GPU is present and the download is acceptable.
5. **Verbatim / high-accuracy requirement** →
   - GPU present and download feasible (measured speed makes it finish in reasonable time) → `turbo` or `medium`/`large`; inform the user of size before downloading.
   - No GPU, low RAM, long audio, or slow/unknown network → use `small`, and explicitly tell the user the accuracy trade-off; offer to rerun with a larger model later. (Rationale: on CPU/slow networks a GB-scale model often produces no output at all; a delivered `small` result plus a disclosed trade-off is preferable, and the user can opt into the larger model.)
6. **Translation to English** → `--task translate`; do not use `turbo` for translation (it is not trained for it), prefer `medium`/`small`.

Always pass `--model` and, when known, `--language` explicitly.

## Download monitoring & stall handling

- Run long downloads/transcriptions in the background and check progress (cache directory size, log output).
- Treat as **stalled** if: < ~10% of the expected size after ~3 minutes, or no size growth between two checks a minute apart.
- On stall, do not keep "observing". Act immediately:
  1. Kill the job; retry with an already-cached model that meets the need, otherwise a smaller model.
  2. If a mirror/alternate endpoint is configured and the small model also stalls, report network failure rather than looping.
  3. If an API-based transcription skill (e.g. an OpenAI Whisper API skill) is available and the user has/accepts using an API key, offer it as fallback — it uploads audio to a third party, so ask before using it.
  4. If nothing works, tell the user plainly: which model, how much downloaded, and options (manual pre-download into the cache dir, better network, API route).

## Install (when `whisper` is missing)

- `pip install -U openai-whisper` (needs `ffmpeg` on PATH; install via OS package manager).
- Alternative without system ffmpeg: `pip install faster-whisper` (bundles decoding); the same model-selection and stall rules apply.
- Tell the user this setup is required before transcription starts; keep the first model download small.
