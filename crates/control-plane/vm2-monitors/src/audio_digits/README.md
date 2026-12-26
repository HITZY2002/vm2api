# Synthetic listening fixtures

These are isolated spoken English digits, numbered 0 to 9. They contain no recorded human voice or customer data. Each file is mono signed little-endian 16-bit PCM at 16 kHz. Only the synthesized output is shipped. No speech engine runs in the gateway or account container.

Generated offline with eSpeak NG 1.51 (Ubuntu 1.51+dfsg-12build1, https://github.com/espeak-ng/espeak-ng). For each word from zero through nine, use `espeak-ng -v en-us -s 150 -a 90 -z --stdout WORD`. Read the WAV frames and resample 22050 Hz to 16000 Hz with CPython 3.12 audioop.ratecv (width 2, channels 1, initial state None). Keep the raw frames. The review assembles a fresh five-digit challenge in memory with silence between the words.
