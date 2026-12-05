# talkerbot – FM-Funknetz Talker-State nach Telegram

Der Bot (Telegram: **Fm-Funknetz-Lastheard**, `@FMFunkNetzHeard_bot`) hört
denselben MQTT-Topic ab wie die Live-Ansicht von
[dashboard.fm-funknetz.de](https://dashboard.fm-funknetz.de) und schreibt jede
Aussendung in einen oder mehrere Telegram-Chats:

```
07:30:12 DJ1JAY-P50 spricht TG26298 (Thüringen)
07:31:05 DJ1JAY-P50 Talk end
```

Es wird **keine Logdatei gelesen**. Alles kommt aus dem MQTT-Talker-State, der
Bot kann also auf jedem Rechner laufen, der den Broker erreicht.

## Was ankommt

Verstanden werden die drei im FM-Funknetz vorkommenden Payload-Formate:

| Quelle | Topic (Beispiel) | Payload |
|---|---|---|
| Dashboard / Master | `/server/statethr/1` | `{"time":"18:09:43","talk":"start","call":"DK0GH-HS","tg":"37574"}` |
| jayReflector (`TRUNK_MQTT_TALKER=1`) | `svxreflector/trunk/<name>/talker` | `{"tg":26298,"callsign":"DJ1JAY-P50","active":true,"timestamp":...}` |
| svx2mqtt (SvxLink-Node) | `svxlink/talker` | `{"talker":"1","TG":"26298","Call":"DJ1JAY-P50",...}` |

Doppelte Starts (mehrere Quellen) werden ignoriert, ein Stop ohne Start
ebenfalls. Wechselt ein Rufzeichen die TG ohne Stop, wird die alte Aussendung
beendet und die neue gemeldet. Bleibt ein Stop aus, wird der Talker nach
`stale_minutes` still vergessen.

## Meldungsarten (`stop_mode`)

| Modus | Verhalten |
|---|---|
| `message` | Zwei Nachrichten: Start und `Talk end` (Standard, wie der alte Bot) |
| `edit` | Eine Nachricht, die beim Ende um die Dauer ergänzt wird. Kürzer als `min_duration`: Nachricht wird wieder gelöscht (Kerchunk-Filter) |
| `summary` | Erst beim Ende eine Nachricht mit Dauer; kürzer als `min_duration` entfällt |
| `none` | Nur die Start-Nachricht |

Die Texte sind Vorlagen mit den Platzhaltern `{time}`, `{start_time}`,
`{date}`, `{call}`, `{tg}`, `{tgname}`, `{tgname_paren}` (` (Name)` oder leer)
und `{duration}`. TG-Namen kommen wie im Dashboard von
`tgdb.php`, alternativ aus einer lokalen Datei (`123,Name` je Zeile).
Das Laden läuft im Hintergrund und verzögert keine Meldung. Klappt der Abruf
nicht (Timeout, Server nicht erreichbar), meldet der Bot ohne Namen weiter,
nimmt die zuletzt geladene Liste aus `tgnames_cache` und versucht es nach
`tgnames_retry` Sekunden erneut.

Filter: `tgs` und `calls` als Kommaliste, exakt (`26298`), Präfix (`262*`),
Bereich (`2620-2629`) oder Wildcard (`DJ1JAY*`). Leer = alles.

## Telegram-Limits

Telegram erlaubt etwa eine Nachricht pro Sekunde an einen Privat-Chat und 20
pro Minute an eine Gruppe. Das ganze FM-Funknetz liefert bei Betrieb mehr
Starts und Stops als das. Der Bot schickt deshalb an eine Gruppe höchstens
alle `group_interval` Sekunden (Standard 3) eine Nachricht und fasst alles,
was dazwischen anfällt, als Zeilen in einer Nachricht zusammen:

```
10:24:47 DO2DOM-C4 spricht TG26486 (Rheinland-Pfalz)
10:24:49 DK4XI-APP spricht TG313
10:24:51 DO1OTD-AP2 Talk end
```

Bremst Telegram trotzdem (`429`), wird nur dieser Chat für die genannte Zeit
angehalten, die Zeilen bleiben erhalten und kommen gebündelt nach. Es geht
nichts verloren, nur die Latenz steigt.

Für eine Gruppe, die nur eine Region interessiert, ist ein TG-Filter der
bessere Weg, z. B. `tgs = 26298, 2629*` unter `[filter]`. Dann bleibt es bei
einer Zeile pro Ereignis.

## Wohin gemeldet wird

Zwei Wege, die sich kombinieren lassen:

- **Automatisch** (`auto_chats = yes`, Standard): Der Bot merkt sich jede
  Gruppe, in die er geholt wird, und jeden Chat, in dem jemand `/an` schreibt.
  `/aus`, Rauswurf aus der Gruppe oder Blockieren entfernen den Chat wieder.
  Die Liste liegt in `chats_file` (Standard `/var/lib/talkerbot/chats.json`)
  und überlebt Neustarts. Es muss nichts eingetragen werden.
- **Fest** (`chat_ids`): Komma-getrennte Chat-IDs in der Konfiguration. Auch
  die lassen sich mit `/aus` stummschalten und mit `/an` wieder einschalten;
  der Zustand steht ebenfalls in `chats_file`.

Kommandos im Chat (abschaltbar mit `commands = no`, dann geht nur `chat_ids`):

| Kommando | Antwort |
|---|---|
| `/an` oder `/start` | Ab jetzt hier melden |
| `/aus` oder `/stop` | Hier nicht mehr melden |
| `/id` | Chat-ID und ob hier gemeldet wird |
| `/status` | Wer gerade spricht, seit wann, und die Zahl der verbundenen Clients |
| `/hilfe` | Kommandoliste |

## Installation

```sh
sudo useradd -r -s /usr/sbin/nologin talkerbot
sudo mkdir -p /opt/talkerbot
sudo cp talkerbot.py requirements.txt /opt/talkerbot/
sudo python3 -m venv /opt/talkerbot/venv
sudo /opt/talkerbot/venv/bin/pip install -r /opt/talkerbot/requirements.txt

sudo cp talkerbot.conf.example /etc/talkerbot.conf      # Filter, Texte; chat_ids kann leer bleiben
sudo sh -c 'umask 077; echo TALKERBOT_TOKEN=123456:ABC... > /etc/talkerbot.env'

sudo cp talkerbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now talkerbot
journalctl -u talkerbot -f
```

Den Token vom @BotFather bitte nur in `/etc/talkerbot.env` (Modus 600) ablegen,
nicht in die Konfigurationsdatei und nicht ins Repository.

Danach den Bot einfach in die Gruppe holen: er begrüßt sich und meldet ab
dann dort. Kommandos wie `/an` oder `/status` kommen in Gruppen auch bei
eingeschaltetem Privacy Mode an, der Bot sieht nur keine normalen Nachrichten.
Soll ein Chat fest verdrahtet sein, `/id` schreiben und die ID (Gruppen:
`-100...`) in `chat_ids` eintragen.

Zum Ausprobieren ohne systemd:

```sh
TALKERBOT_TOKEN=123456:ABC... TALKERBOT_LOG=DEBUG python3 talkerbot.py talkerbot.conf
```

## Tests

```sh
python3 -m unittest test_talkerbot -v
```
