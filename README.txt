MUSIC FOLDER  (para sa totoong background music sa Shorts at long-form)

Ilagay dito ang 4-8 audio files (.mp3 / .wav / .m4a), tig 1.5-4 minuto. Kapag may laman ang folder na ito,
ang bot ay pipili ng isang track kada video at ilalagay sa ilalim ng boses (bumababa ang volume kapag may nagsasalita).
Kapag walang laman o may problema ang file, automatic na babalik sa synthesized drone. Hindi mag-e-error ang run.

SAAN KUMUHA (ligtas para sa monetized YouTube):
  YouTube Studio > Audio library > Music > i-filter ang "Attribution not required" at mood na
  Dark / Dramatic / Calm / Inspirational. I-download ang 4-8 tracks at i-upload sa folder na ito
  (GitHub: Add file > Upload files).

HUWAG GUMAMIT NG:
  - music mula sa ibang YouTube videos o sa mga kanta (Content ID claim / copyright strike)
  - AI-generated music na non-commercial ang license (halimbawa MusicGen weights: CC-BY-NC)
  - tracks na kailangan ng credit, maliban kung isusulat mo ang credit sa description

Magtago ng listahan kung saan galing ang bawat track (gumawa ng SOURCES.txt dito). Hindi ito binabasa ng bot.

Kung masyadong malakas o mahina ang music: gumawa ng repo Variable na MUSIC_RMS
(Settings > Secrets and variables > Actions > Variables). Default 0.05, subukan ang 0.03 (mas mahina) hanggang 0.09 (mas malakas).
