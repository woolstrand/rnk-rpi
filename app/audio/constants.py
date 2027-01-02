"""Tunable parameters for audio playback."""

#: PCM format used for the ffmpeg (decode) -> aplay (ALSA output) pipeline.
SAMPLE_RATE = 44100
CHANNELS = 2

#: Lead-in played before every sound. A Bluetooth speaker's audio link
#: (A2DP) opens only when playback starts and takes a few hundred ms to carry
#: sound, and small speakers also mute their amplifier on digital silence and
#: fade in on real signal. Either way the first syllable was lost ("click-ль
#: обнаружена" for "Цель обнаружена", 2026-12-30; with a silent lead-in the
#: "Ц" was still cut). So the lead-in is very quiet pink noise, which keeps
#: the amplifier awake: about -46 dBFS, near the speaker's own hiss. Raise
#: the amplitude if starts are still cut; 0 = plain silence. Costs
#: LEAD_IN_S of latency per sound.
LEAD_IN_S = 0.8
LEAD_IN_NOISE_AMPLITUDE = 0.005

#: Maximum accepted size for an uploaded audio file, in bytes.
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MB

#: Default/allowed range for the optional "volume" field on POST /rnk/audio/play
#: (a gain multiplier applied by ffmpeg during decode; 1.0 = unchanged).
DEFAULT_VOLUME = 1.0
MIN_VOLUME = 0.0
MAX_VOLUME = 4.0

#: Speaker test sound (POST /rnk/audio/test) stops by itself after this long.
TEST_TONE_MAX_S = 120.0
