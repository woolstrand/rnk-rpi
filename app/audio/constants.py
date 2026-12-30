"""Tunable parameters for audio playback."""

#: PCM format used for the ffmpeg (decode) -> aplay (ALSA output) pipeline.
SAMPLE_RATE = 44100
CHANNELS = 2

#: Silence played before every sound. A Bluetooth speaker's audio link
#: (A2DP) is opened only when playback starts and takes a few hundred ms to
#: carry sound, so without this the first syllable is lost ("click-ль
#: обнаружена" for "Цель обнаружена", 2026-12-30). Costs this much latency.
LEAD_IN_SILENCE_S = 0.8

#: Maximum accepted size for an uploaded audio file, in bytes.
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MB

#: Default/allowed range for the optional "volume" field on POST /rnk/audio/play
#: (a gain multiplier applied by ffmpeg during decode; 1.0 = unchanged).
DEFAULT_VOLUME = 1.0
MIN_VOLUME = 0.0
MAX_VOLUME = 4.0
