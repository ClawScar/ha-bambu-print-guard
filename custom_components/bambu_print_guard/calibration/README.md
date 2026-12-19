# Eingebautes P1S-Kalibrierpaket

Ein eigenes Kalibrierpaket ist für den Bambu Lab P1S nicht mehr nötig. Die Integration
bringt die nötigen Vorgaben eingebaut mit:

- **Kameramodell:** `cameras/p1s.json` (aus einem P1S eingemessen).
- **Druckkopf-Masken:** aus dem G-Code, der gemeldeten Schicht und dem Kameramodell
  berechnet (`engine/toolhead.py`, `GcodeHead`). Die gemessene Körperform wird an den
  wirklichen Druckkopfpositionen projiziert; ein 4-Stunden-Rasterdruck entfällt.
- **Leeres Druckbett:** die Helligkeitsgrenze lernt die Integration während des Drucks
  selbst aus den laufenden Kamerabildern (`engine/empty_plate.py`, `OnlinePlate`).
- **Kamera-Abgleich:** wird bei jedem Druck automatisch an den erwarteten Umrissen
  gemessen. Ein kleiner gemessener Versatz kann in den Optionen übernommen und als
  `shift_u`/`shift_v` in `camera.json` gespeichert werden.

Eigene Dateien unter `/config/bambu_print_guard/` (`camera.json`,
`toolhead-library.npz`, `plates/*.npz`) haben weiter Vorrang. Kalibrierdaten und
Aufnahmen lassen sich in den Optionen als ZIP exportieren und importieren.
