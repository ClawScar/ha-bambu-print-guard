# Bambu Print Guard

[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2025.1%2B-41B883?style=for-the-badge&logo=homeassistant&logoColor=white)](https://www.home-assistant.io)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange?style=for-the-badge&logo=homeassistantcommunitystore&logoColor=white)](https://github.com/ClawScar/ha-bambu-print-guard)
[![License](https://img.shields.io/github/license/ClawScar/ha-bambu-print-guard?style=for-the-badge&label=license&color=green)](LICENSE)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ClawScar&repository=ha-bambu-print-guard&category=integration)

Kostenlose Home-Assistant-Integration für den **Bambu Lab P1S im Cloud-Modus**. Sie holt
den G-Code eines Druckauftrags **automatisch** – ohne manuelles Kopieren, ohne KI und
ohne Abo – und meldet mögliche Druckfehler über die Home-Assistant-Companion-App.

Die Prüfung stammt aus dem Open-Source-Projekt
[3d-print-monitor](https://github.com/kdmukAI-bot/3d-print-monitor) (MIT-Lizenz, ohne
KI-Review). Der P1S fährt das Bett nur in Z und den Druckkopf nur in X/Y. Darum bleibt
die gedruckte Schicht immer an derselben Stelle im Kamerabild. Aus dem G-Code wird
gezeichnet, wie das Teil aussehen müsste, und mit dem Kamerabild verglichen:

- **Steht jedes Teil noch?** Anteil der erwarteten Umrisse, der im Bild zu sehen ist.
- **Liegt Filament an einer falschen Stelle?** Abweichung vom gelernten leeren Druckbett.

Die Integration **stoppt den Druck nie**. Standardmäßig alarmiert sie nur. In den Optionen lässt sich je Fehlerart eine **automatische Pause** einschalten.

Der Wächter holt höchstens **alle 10 Sekunden** ein Kamerabild und rechnet daran. Das
senkt die CPU-Last und hält den Raspberry Pi kühl. Die Prüfung braucht mehrere Bilder
in Folge; ein Alarm kommt deshalb erst nach etwa einer Minute (siehe „Prüfintervall“
unter Grenzen).

## Automatischer G-Code-Abruf im Cloud-Modus

Der Drucker bleibt in Bambu Handy und Bambu Studio normal nutzbar. Für den Wächter sind
keine Zugangsdaten zum Bambu-Konto nötig:

1. **Lokales MQTT (Port 8883)** mit Benutzer `bblp` und dem **Zugangscode** des Druckers
   (Bildschirm → Netzwerkeinstellungen). Der Drucker meldet darüber Status, Schicht,
   Fehlercodes und – bei einem Cloud-Druck – die Bestätigung des `project_file`-Befehls
   mit Dateiname, MD5 und Download-Link.
2. **Lokales FTPS (Port 990)**, ebenfalls mit `bblp` und Zugangscode. Das wird auch im
   Cloud-Modus vom Drucker angeboten. Die Datei liegt auf der microSD-Karte im
   Hauptordner oder in `/cache`, meist als `<Job>.gcode.3mf` oder `<Job>.3mf`. Die
   Integration probiert beide Ordner und übliche Namen, vergleicht die Schichtzahl mit
   der des Druckers und sucht bei abweichender Schreibweise zusätzlich per Ordnerliste.
3. **Cloud-Link als Rückfallebene**, falls per FTP keine passende Datei zu finden ist.
   Der Link ist eine presignte `https://`-Adresse (kein Login), etwa eine Stunde gültig.
   Die Integration prüft Ablaufzeit, MD5 und Schichtzahl. Der Link wird **nie** in Logs
   oder Sensoren geschrieben.

Kommt beides nicht rechtzeitig (standardmäßig 10 Minuten ab Druckstart), bleibt der
Status auf **Kein G-Code**; die Überwachung ist für diesen Druck dann blind.

## Voraussetzungen

- Home Assistant 2025.1 oder neuer, HACS empfohlen
- Bambu Lab **P1S** mit microSD-Karte (ab Werk), Drucker und Home Assistant im selben
  Netzwerk; Ports **8883**, **990** und **6000** erreichbar
- Drucker im Cloud-Modus (nicht LAN-Only, kein Entwicklermodus nötig)
- Python-Pakete `numpy` und `scipy` – Home Assistant installiert sie beim Einrichten
  automatisch aus `manifest.json`; `Pillow` ist bereits Teil von Home Assistant
- Für Alarme auf dem Handy: Home-Assistant-Companion-App

> **Kamera:** Die Kamera darf in Home Assistant rund um die Uhr angezeigt werden. Der
> Wächter nutzt bevorzugt das Kamerabild einer vorhandenen Kamera-Entität des Druckers –
> etwa von `ha-bambulab` – und öffnet dann **keine eigene Kamerastream-Verbindung**. Die
> `ha-bambulab`-Kamera-Entität des Druckers wird automatisch erkannt; unter
> **Konfigurieren** kann eine andere Kamera-Entität eingetragen werden. Ist keine Entität
> vorhanden oder liefert sie kein Bild, öffnet der Wächter eine eigene Verbindung auf
> Port 6000. Der P1S bedient zwei Verbindungen gleichzeitig; die Daueranzeige in
> `ha-bambulab` kann also weiterlaufen.

## Installation mit HACS

1. HACS → Integrationen → drei Punkte → **Benutzerdefinierte Repositories** →
   `https://github.com/ClawScar/ha-bambu-print-guard` eintragen, Kategorie
   **Integration** → Hinzufügen.
2. **Bambu Print Guard** installieren, Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → **Integration hinzufügen** → *Bambu Print Guard*.

Ohne HACS: Ordner `custom_components/bambu_print_guard` in den HA-Konfigurationsordner
kopieren und neu starten.

### Felder beim Einrichten

| Feld | Bedeutung |
|---|---|
| IP-Adresse | Adresse des Druckers im Netzwerk (im Router fest reservieren) |
| Seriennummer | Vom Druckerbildschirm oder Rückseite; das Druckerzertifikat muss darauf ausgestellt sein |
| Zugangscode | Vom Druckerbildschirm unter Netzwerkeinstellungen |
| Benachrichtigungsdienst | Optional, z. B. `notify.mobile_app_dein_telefon` (Companion-App); genauso eintragen, wie der Dienst unter Entwicklerwerkzeuge → Aktionen heißt |

Das Feld zeigt die vorhandenen Notify-Dienste als Auswahlliste an. Du kannst einen Eintrag wählen oder einen anderen Namen frei eintippen. Die Liste findest du auch unter **Entwicklerwerkzeuge → Aktionen** mit der Suche nach `notify`. Ein Name mit oder ohne `notify.` davor wird akzeptiert.

Der Zugangscode ändert sich, wenn du am Drucker in den LAN-Only-Modus und zurück
wechselst. Dann unter **Konfigurieren** einen neuen Zugangscode eintragen.

Unter **Konfigurieren** lassen sich außerdem der Benachrichtigungsdienst und optional
eine **Kamera-Entität** ändern. Bleibt das Kamera-Feld leer, wird die
`ha-bambulab`-Kamera-Entität des Druckers automatisch erkannt und verwendet.

Unter **Konfigurieren → Pausieren bei Fehlern** gibt es vier Checkboxen:

- **Pause, wenn ein Teil umfällt**
- **Pause, wenn Filament an falscher Stelle liegt**
- **Pause, wenn der Drucker einen Fehler meldet**
- **Pause, wenn die Prüfung gestört ist**

Ist eine Checkbox an, sendet die Integration bei diesem Alarm einmal je Druck einen
Pause-Befehl an den Drucker. Die Änderung gilt sofort, auch während eines laufenden
Drucks. Standardmäßig sind alle Checkboxen aus. Einen Stopp-Befehl sendet die
Integration nie.

## Kalibrierung

Für den P1S ist **keine Kalibrierung und kein zusätzlicher Druck nötig**. Die Integration
bringt das nötige Paket eingebaut mit:

| Teil | Umsetzung | Eigene Datei (optional) |
|---|---|---|
| Kameramodell | eingebautes P1S-Modell | `camera.json` |
| Druckkopf-Maske | aus G-Code, gemeldeter Schicht und Kameramodell berechnet; kein Rasterdruck nötig | `toolhead-library.npz` |
| Leeres Druckbett | Helligkeitsgrenze wird während des Drucks aus den laufenden Stills gelernt | `plates/<Typ>.npz` |

Eigene Dateien unter `/config/bambu_print_guard/` haben Vorrang. Der Sensor **Status**
zeigt unter `calibration`, was gerade verwendet wird (`camera`: `default_p1s` oder
`custom`, `toolhead`: `builtin` oder `custom`, `plates`: `online` oder `custom`,
`mode: full`) und den letzten Kamera-Abgleich.

### Kamera-Abgleich

Bei jedem Druck vergleicht die Integration die erwarteten Umrisse mit dem Kamerabild und
misst einen möglichen Versatz in Pixeln (`calibration.alignment`). Der Abgleich ist
normalerweise „ok“. Ein gemessener Versatz bis 10 Pixel, der gut zu einer reinen
Bildverschiebung passt, wird ab der zweiten passenden Messung **automatisch** für die
Teil-Prüfung genutzt. Solange der Abgleich nicht sauber passt, gilt die Lage als unklar:
Die Teil-Prüfung bewertet die Umrisse nicht und löst keinen „Teil umgefallen“-Alarm
aus. Der Status zeigt dann den Hinweis „Kamera-Abgleich unklar“. Zusätzlich kann der
Versatz in den Optionen dauerhaft in `camera.json` übernommen werden
(`shift_u`/`shift_v`).

### Optionen → Kalibrierung

Unter **Konfigurieren → Kalibrierung** gibt es:

- **Status** der verwendeten Kalibrierung und des letzten Kamera-Abgleichs
- **Kalibrierbilder beim nächsten Druck aufnehmen:** speichert bis zu acht Stills mit
  Schicht, Teilwerten und Abgleich unter `/config/bambu_print_guard/capture/`; der
  Schalter geht am Druckende wieder aus
- **Zuletzt gemessenen Kamera-Versatz übernehmen**
- **Kalibrierpaket als ZIP exportieren:** Kamera-, Druckkopf-, Platten-, Abgleich- und
  Aufnahmedaten landen als `calibration.zip` unter
  `http://<home-assistant>:8123/bambu_print_guard/calibration.zip`
- **Kalibrierpaket importieren:** ein solches ZIP wieder einlesen; die Dateien
  überschreiben die eingebauten Werte

Ein Kalibrierdruck mit dem Originalprojekt ist damit nicht mehr erforderlich.

## Entitäten

| Entität | Bedeutung |
|---|---|
| `binary_sensor.bambu_print_guard_problem` | An bei Teil umgefallen, Filament an falscher Stelle, Druckerfehler oder wenn G-Code/Prüfung nicht laufen |
| `sensor.bambu_print_guard_verdict` | Status: `idle`, `starting`, `downloading_gcode`, `watching`, `part_failed`, `filament_out_of_place`, `printer_error`, `gcode_unavailable`, `finished`, `print_failed`, `error` |
| `sensor.bambu_print_guard_lowest_part_score` | Niedrigster Teilwert in Prozent (Anteil sichtbarer Umrisse) |
| `sensor.bambu_print_guard_g_code_source` | `ftp`, `cloud` oder `none` |

Attribute am Status-Sensor: `task`, `layer`, `layers`, `failed_parts`, `part_scores`,
`filament_out_of_place`, `gcode_source`, `calibration`, `last_alert`.

## Dashboard-Karte

Eine fertige Karte liegt in [`docs/dashboard-card.yaml`](docs/dashboard-card.yaml). Sie
nutzt nur eingebaute Home-Assistant-Karten und braucht keine Zusatzintegration. Sie zeigt
Druckauftrag, Schicht, Status, Teilwert und G-Code-Quelle. Bei einem Alarm erscheint das
letzte Alarmbild; ein Tippen öffnet die Alarmseite.

So einfügen: Dashboard → Bearbeiten → Karte hinzufügen → **Manuell** → YAML einfügen.

```yaml
type: vertical-stack
cards:
  - type: markdown
    content: |
      {% set verdict = 'sensor.bambu_print_guard_verdict' %}
      {% set task = state_attr(verdict, 'task') %}
      {% set layer = state_attr(verdict, 'layer') %}
      {% set layers = state_attr(verdict, 'layers') %}
      {% set failed = state_attr(verdict, 'failed_parts') %}
      {% set message = state_attr(verdict, 'message') %}
      {% set alert = state_attr(verdict, 'last_alert') %}
      {% if task %}
      **Druck:** {{ task }}
      {% endif %}
      {% if layer is not none %}
      **Schicht:** {{ layer }}{% if layers is not none %} / {{ layers }}{% endif %}
      {% endif %}
      {% if not task and layer is none %}
      Kein Druckauftrag aktiv.
      {% endif %}
      {% if failed %}
      **Umgefallene Teile:** {{ failed | join(', ') }}
      {% endif %}
      {% if message %}
      **Hinweis:** {{ message }}
      {% endif %}
      {% if alert %}
      **Letzter Alarm:** {{ as_timestamp(alert.time) | timestamp_custom('%d.%m. %H:%M') }} – {{ alert.message }}
      {% endif %}
  - type: entities
    title: Bambu Print Guard
    entities:
      - entity: binary_sensor.bambu_print_guard_problem
        name: Fehler erkannt
      - entity: sensor.bambu_print_guard_verdict
        name: Status
      - entity: sensor.bambu_print_guard_lowest_part_score
        name: Niedrigster Teilwert
      - entity: sensor.bambu_print_guard_g_code_source
        name: G-Code-Quelle
  - type: conditional
    conditions:
      - entity: binary_sensor.bambu_print_guard_problem
        state: "on"
    card:
      type: picture
      image: /bambu_print_guard/latest.jpg
      alt_text: Letztes Alarmbild
      tap_action:
        action: url
        url_path: /bambu_print_guard/latest.html
```

Bei mehreren eingerichteten Druckern vergibt Home Assistant an weitere Entitäten eine
Nummer, zum Beispiel `sensor.bambu_print_guard_verdict_2`. Dann die Entitäten in der Karte
anpassen.

## Alarme

Bei jedem Alarm passiert Folgendes:

1. **Interne Benachrichtigung** in Home Assistant (`persistent_notification`).
2. **Companion-App**: Falls ein Notify-Dienst eingetragen ist, wird
   `notify.<dienst>` mit Titel, Text und – wenn vorhanden – einem Alarmbild aufgerufen
   (`data.image: /bambu_print_guard/latest.jpg`, aufgenommenes Kamerabild mit grünen
   Soll-Umrissen und roten Markierungen). Das Bild ist auch ohne Anmeldung unter
   `http://<home-assistant>:8123/bambu_print_guard/latest.jpg` abrufbar; wer das nicht
   möchte, kann den Dienst leer lassen. Bei Fehlern, die pausieren können, hat die
   Companion-Benachrichtigung den Knopf **Pausieren**. Nach dem Tippen kommt eine
   Bestätigung mit **Ja, pausieren** und **Abbrechen**. Pausiert wird erst nach
   **Ja, pausieren**. Die dauerhafte Benachrichtigung in Home Assistant hat keine
   Knöpfe.
3. **Ereignis** `bambu_print_guard_alert` mit `type`, `title`, `message`, `task`,
   `layer`, `layers`, `parts`, `source`, `image`, `time`, `entry_id`, `paused`.

Ausgelöste Alarmarten: `part_failed` (sofort, je Teil einmal), `filament_out_of_place`
(höchstens alle 10 Minuten), `printer_error` (je Fehlercode einmal),
`printer_unreachable` (nach 5 Minuten ohne Drucker während eines Drucks),
`print_failed`, `error`.

Beispiel-Automation für eigene Wege (z. B. anderes Handy oder Telegram):

```yaml
alias: Bambu Print Guard Alarm
trigger:
  - platform: event
    event_type: bambu_print_guard_alert
action:
  - service: notify.mobile_app_mein_telefon
    data:
      title: "{{ trigger.event.data.title }}"
      message: "{{ trigger.event.data.message }}"
```

## Grenzen

### Teststand

- **Kein Test auf echtem P1S:** Die Prüfung mit Kalibrierung, Kamera-Abgleich,
  Online-Druckbett und Alarmen wurde nicht an einem echten P1S durchgeführt. Diese
  Cloud-Umgebung hat keinen Zugang zum lokalen Netz des Druckers.
- Alle automatischen Tests laufen mit simuliertem Drucker, aufgezeichneten
  G-Code-Dateien und selbst erzeugten Bildern. Die eingebauten Masken und der
  Kamera-Abgleich sind aus dem eingebauten Kameramodell abgeleitet.
- Vor dem Einsatz bitte zuerst einen echten Druck mit **Kalibrierbilder aufnehmen**
  laufen lassen. Danach den Status und den Abgleich prüfen. Erst danach Alarme als
  zuverlässig ansehen.

### Kalibrierung und Druckkopf

- Das eingebaute Kameramodell stammt von einem P1S aus dem Originalprojekt. Andere
  Kamera-Positionen, Linsen oder Firmware können abweichen.
- Die Druckkopf-Form ist gemessen und etwa 1 mm größer als das Original. Die Maske
  wird aus G-Code, Schicht und Kamerazeit berechnet. Fehlt die Zeit seit dem
  Schichtwechsel, wird die ganze Schicht maskiert. Dann werden weniger Teile
  geprüft.
- Eigene Dateien unter `/config/bambu_print_guard/` (`camera.json`,
  `toolhead-library.npz`) werden nicht automatisch auf Plausibilität geprüft.
- Die ersten **10 Schichten** werden nicht bewertet; während einer Pause und während
  eines Filamentwechsels ebenfalls nicht.

### Kamera-Abgleich

- Der Abgleich wird ab der ersten Schicht mit bewertbaren Umrissen bei den
  Prüfbildern 1, 2, 3, 12, 30 und 60 gemessen. Dafür müssen genug erwartete Umrisse
  sichtbar sein (mindestens 12 Randpunkte mit Kontrast). Sonst bleibt der Wert leer.
  Für die automatische Korrektur müssen zwei Messungen gut zusammenpassen (gleicher
  Versatz, Restfehler höchstens 2 Pixel, Versatz höchstens 10 Pixel).
- „In Ordnung“ gilt bei einem Versatz bis 5 Pixel, einem Wert ab 0,5 und einem
  Restfehler bis 2 Pixel. Ob diese Grenzen und das Vorzeichen des Versatzes auf einem
  echten P1S stimmen, ist nicht geprüft.
- Die Teil-Prüfung bewertet nur, wenn der Abgleich sauber passt oder der gemessene
  Versatz automatisch korrigiert wird. Sonst bleiben die Teilwerte leer, frühere Werte
  werden verworfen und es gibt keinen „Teil umgefallen“-Alarm. Auch ein wirklich
  umgefallenes Teil wird in dieser Zeit nicht gemeldet.
- Der Versatz wird **nicht automatisch** übernommen. Jedes Übernehmen in den
  Optionen addiert den Wert erneut auf `shift_u`/`shift_v` in `camera.json`. Bei
  Bedarf die Datei sichern oder löschen und neu messen.

### Online-Druckbett

- Das leere Druckbett wird nur während des laufenden Drucks gelernt. Es wird
  **nicht gespeichert** und beginnt bei jedem Druck neu.
- Für die Helligkeitsanpassung werden sichtbare Wände der Kammer mit mittlerer
  Helligkeit gebraucht. Verdeckt der Druckkopf zu viele Wandpixel, fehlt die
  Grenze für dieses Bild.
- Die Prüfung „Filament an falscher Stelle“ braucht **helles Filament** (getestet
  mit Weiß auf strukturierter Platte). Dunkles Filament, starke Reflexionen,
  wechselndes Licht oder Schatten können Fehlalarme auslösen oder Filament
  übersehen. Für andere Filamente und Plattentypen ist das nicht geprüft.
- Eigene Leerplatten-Dateien unter `plates/<Typ>.npz` sind weiter möglich und
  müssen zum Plattentyp im G-Code passen.

### Alarme

- **Pause nur auf Wunsch:** Die Checkboxen senden automatisch eine Pause. Zusätzlich
  kann man in der Companion-Benachrichtigung **Pausieren** antippen und danach
  bestätigen. Einen Stopp-Befehl gibt es nicht. Ab Firmware mit
  Bambu-Autorisierung (Januar 2025) nimmt der Drucker Steuerbefehle von fremder
  Software nur im LAN-Only-Modus mit Entwicklermodus an. Sonst steht im Alarm, dass
  die Pause nicht geklappt hat. Auf einem echten P1S ist die Pause nicht geprüft.
- Die Zustellung über die Companion-App hängt vom eingetragenen Notify-Dienst ab.
  Das Alarmbild muss vom Handy erreichbar sein. Die interne Benachrichtigung und
  das Ereignis `bambu_print_guard_alert` funktionieren auch ohne Companion-App.
- Alarmbild (`/bambu_print_guard/latest.jpg`), Kalibrierpaket
  (`/bambu_print_guard/calibration.zip`) und Kalibrieraufnahmen werden von Home
  Assistant **ohne Anmeldung** im lokalen Netz ausgeliefert. Das Kalibrierpaket
  enthält Kamerabilder. Wer das nicht möchte, sollte diese Pfade im Netz sperren
  oder die Aufnahme nicht nutzen.
- Ein Cloud-Link ist nur etwa **eine Stunde** gültig. Wird die Integration erst
  während eines laufenden Cloud-Drucks gestartet, fehlt die Bestätigung des
  Druckstarts; dann muss die Datei per FTP auf der Karte liegen.
- **Nur P1S** mit 1280×720-Kamera; andere Modelle sind nicht getestet.

### Prüfintervall

- Der Wächter prüft höchstens alle **10 Sekunden** ein Kamerabild. Diese Pause senkt
  die CPU-Last, damit der Raspberry Pi während des Drucks kühl bleibt.
- Jede Prüfung braucht mehrere Bilder in Folge. „Teil steht nicht mehr“ braucht zuerst
  8 gute Prüfungen (etwa 80 Sekunden ab Schicht 10) und danach 5 schlechte in Folge
  (etwa 40 bis 50 Sekunden). „Filament an falscher Stelle“ braucht 5 gleiche Prüfungen
  in Folge (etwa 40 bis 50 Sekunden). Ein Alarm kommt daher erst nach etwa einer Minute.
- Fällt ein Teil, bevor 8 gute Prüfungen vorliegen (in den ersten etwa 80 Sekunden ab
  Schicht 10 oder nach einer Pause), erkennt die Teil-Prüfung es nicht als umgefallen.
  Die Prüfung auf Filament an falscher Stelle kann es weiterhin melden.
- Der Kamera-Abgleich wird bei den ersten drei Prüfungen mit bewertbaren Umrissen
  sowie bei den Prüfungen 12, 30 und 60 gemessen, also etwa 2, 5 und 10 Minuten ab
  Schicht 10. Ein gemessener Versatz wird ab der zweiten passenden Messung für die
  Teil-Prüfung genutzt.

## Entwicklung und Tests

```bash
python3 -m venv .venv
.venv/bin/pip install numpy scipy Pillow pytest
.venv/bin/python -m pytest
```

Die Tests in `tests/` prüfen den G-Code-Abruf (FTP zuerst, Cloud-Link als Rückfallebene,
Schichtzahl, MD5, Ablaufzeit, keine URL in Fehlermeldungen), die Drucker-Verbindung gegen
einen simulierten Drucker (MQTT, Projekt-Echo, FTPS, Kamera) und den übernommenen
Prüfkern aus `3d-print-monitor`. Zusätzlich gibt es Tests mit echtem Home-Assistant-
Kern (`test_ha_setup.py`, `test_manager_ha.py`): Einrichtung, Entitäten, Konfigurations-
und Optionsdialog, Kamerabild über eine vorhandene Kamera-Entität ohne eigene
Kameraverbindung, automatische Erkennung der `ha-bambulab`-Kamera, Alarm ohne Pause
und Pause auf Wunsch, Pause per Bestätigung in der Benachrichtigung, Cloud-Link-Rückfallebene, Kalibrierungsexport/-import und die Aufnahme von
Kalibrierbildern. `test_calibration.py` prüft die eingebaute Druckkopf-Maske aus dem
G-Code, den selbstlernenden Druckbett-Abgleich (ohne Leerplatten-Datei), die
Kamera-Abgleichsmessung und ZIP-Export/Import. Sie brauchen `pytest-homeassistant-custom-component` und
werden sonst übersprungen. GitHub Actions prüfen Hassfest, HACS-Validierung und die Tests.

Lizenz: MIT, siehe [LICENSE](LICENSE) und [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
