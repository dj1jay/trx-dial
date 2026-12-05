#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#########################################################################
###########################D#J##1##J#A#Y#################################
################     FM-Funknetz Talker -> Telegram      ################
#######                                                         #########
#                                                                       #
#   Hört den MQTT-Talker-State ab (derselbe Topic wie die Live-Ansicht  #
#   des Dashboards) und schreibt Start/Ende jeder Aussendung in einen   #
#   oder mehrere Telegram-Chats. Es wird keine Logdatei gelesen.        #
#                                                                       #
#       07:30:12 DJ1JAY-P50 spricht TG26298 (Thüringen)                 #
#       07:31:05 DJ1JAY-P50 Talk end                                    #
#                                                                       #
#######            FM-Funknetz.de by DJ1JAY / Jens              #########
#########################################################################

import configparser
import fnmatch
import json
import logging
import os
import queue
import random
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("talkerbot")

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_MAX_TEXT = 4000          # harte Grenze sind 4096 Zeichen
TELEGRAM_PRIVATE_INTERVAL = 1.1   # s zwischen zwei Nachrichten an denselben Privat-Chat (Limit: 1/s)
TELEGRAM_GROUP_INTERVAL = 3.0     # s zwischen zwei Nachrichten an dieselbe Gruppe (Limit: 20/min)

DEFAULTS = {
    "mqtt": {
        "url": "wss://status.thueringen.link/mqtt",
        "username": "",
        "password": "",
        "topics": "/server/statethr/1",
        "clients_topic": "/server/state/logins",
        "client_id": "",
        "ignore_retained": "yes",
    },
    "telegram": {
        "token": "",
        "chat_ids": "",
        "auto_chats": "yes",
        "chats_file": "/var/lib/talkerbot/chats.json",
        "commands": "yes",
        "parse_mode": "",
        "group_interval": "3",
    },
    "filter": {
        "tgs": "",
        "calls": "",
        "min_duration": "0",
    },
    "format": {
        "timezone": "Europe/Berlin",
        "time_format": "%H:%M:%S",
        "stop_mode": "message",
        "start": "{time} {call} spricht TG{tg}{tgname_paren}",
        "stop": "{time} {call} Talk end",
        "summary": "{start_time} {call} sprach TG{tg}{tgname_paren}, {duration}",
        "tgnames": "https://dashboard.fm-funknetz.de/tgdb.php",
        "tgnames_refresh": "3600",
        "tgnames_retry": "300",
        "tgnames_cache": "/var/lib/talkerbot/tgnames.csv",
        "stale_minutes": "10",
    },
}


# ======================= MQTT-Payload -> Ereignis =======================

@dataclass
class TalkEvent:
    call: str
    tg: str
    active: bool
    topic: str = ""


def parse_event(topic: str, payload: str) -> Optional[TalkEvent]:
    """Versteht die drei im FM-Funknetz vorkommenden Talker-Formate.

    Dashboard (/server/statethr/1):
        {"time":"18:09:43","talk":"start|stop","call":"DK0GH-HS","tg":"37574"}
    jayReflector (<prefix>/<name>/talker):
        {"tg":26298,"callsign":"DJ1JAY-P50","active":true,"timestamp":1700000000}
    svx2mqtt (svxlink/talker):
        {"time":"...","talker":"1|0","TG":"26298","Call":"DJ1JAY-P50","tx":"0","rx":"1"}
    """
    try:
        d = json.loads(payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None

    if "talk" in d:
        kind = str(d.get("talk", "")).strip().lower()
        if kind not in ("start", "stop"):
            return None
        call, tg, active = d.get("call"), d.get("tg"), kind == "start"
    elif "callsign" in d and "active" in d:
        call, tg, active = d.get("callsign"), d.get("tg"), bool(d.get("active"))
    elif "talker" in d:
        call, tg = d.get("Call"), d.get("TG")
        active = str(d.get("talker", "0")).strip() in ("1", "true", "True")
    else:
        return None

    call = str(call or "").strip()
    tg = str(tg if tg is not None else "").strip()
    if not call or call.upper() in ("N0CALL", "NOCALL") or tg.upper() == "N0TG":
        return None
    return TalkEvent(call=call, tg=tg, active=active, topic=topic)


# ======================= Filter =======================

class Matcher:
    """Kommaliste: exakt (26298), Präfix (262*), Bereich (2620-2629),
    Wildcards wie bei Dateinamen (DJ1JAY*, DB0?). Leer = alles."""

    def __init__(self, spec: str):
        self.rules: List[Callable[[str], bool]] = []
        for raw in (spec or "").split(","):
            tok = raw.strip()
            if not tok:
                continue
            m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", tok)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                self.rules.append(lambda v, lo=lo, hi=hi: v.isdigit() and lo <= int(v) <= hi)
            elif "*" in tok or "?" in tok:
                pat = tok.upper()
                self.rules.append(lambda v, pat=pat: fnmatch.fnmatchcase(v.upper(), pat))
            else:
                self.rules.append(lambda v, t=tok.upper(): v.upper() == t)

    def matches(self, value: str) -> bool:
        if not self.rules:
            return True
        return any(rule(str(value)) for rule in self.rules)


# ======================= TG-Namen =======================

def _tgdb_from_json(data) -> Dict[str, str]:
    """{"26298":"Thüringen"} | [{"tg":26298,"name":"Thüringen"}, ...] |
    [[26298,"Thüringen"], ...] | {"tgs": <eins davon>}"""
    names: Dict[str, str] = {}
    if isinstance(data, dict):
        if all(str(k).isdigit() for k in data) and data:
            for k, v in data.items():
                if isinstance(v, dict):
                    v = v.get("name") or v.get("label") or v.get("title") or v.get("tgname") or ""
                names[str(k)] = str(v).strip()
            return names
        for v in data.values():                      # z. B. {"tgs": [...]} oder {"data": {...}}
            if isinstance(v, (dict, list)):
                names = _tgdb_from_json(v)
                if names:
                    return names
        return names
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                tg = next((item[k] for k in ("tg", "TG", "id", "talkgroup", "tgid", "number") if k in item), None)
                name = next((item[k] for k in ("name", "label", "title", "tgname", "beschreibung") if k in item), "")
                if tg is not None and str(tg).strip().isdigit():
                    names[str(tg).strip()] = str(name).strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[0]).strip().isdigit():
                names[str(item[0]).strip()] = str(item[1]).strip()
    return names


def parse_tgdb(text: str) -> Dict[str, str]:
    """TG-Datenbank wie im Dashboard (tgdb.php): JSON, PHP-Array
    ('123' => 'Name') oder Zeilen "123,Name" / "123;Name" / "123<TAB>Name" / "123 Name"."""
    names: Dict[str, str] = {}
    stripped = text.strip()
    if stripped[:1] in "[{":
        try:
            names = _tgdb_from_json(json.loads(stripped))
        except ValueError:
            pass
        if names:
            return names
    for m in re.finditer(r"['\"](\d+)['\"]\s*=>\s*['\"]([^'\"]*)['\"]", text):
        names[m.group(1)] = m.group(2).strip()
    if names:
        return names
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;/":
            continue
        parts = re.split(r"\s*[,;\t]\s*", line, maxsplit=1)
        if len(parts) == 1:
            mm = re.match(r"^(\d+)\s+(.+)$", line)
            parts = [mm.group(1), mm.group(2)] if mm else parts
        if len(parts) == 2 and parts[0].isdigit():
            names[parts[0]] = parts[1].strip()
    return names


class TgNames:
    """TG-Namen wie im Dashboard. Laden passiert immer im Hintergrund, damit
    ein hängender Abruf keine Meldung verzögert. Die letzte gute Liste wird in
    cache_file gesichert und beim Start wieder gelesen; nach einem Fehlschlag
    wird nach retry Sekunden erneut versucht, sonst nach refresh Sekunden."""

    TIMEOUT = 30

    def __init__(self, source: str, refresh: int, cache_file: str = "", retry: int = 300):
        self.source = (source or "").strip()
        self.refresh = max(60, refresh)
        self.retry = max(30, retry)
        self.cache_file = (cache_file or "").strip()
        self._names: Dict[str, str] = {}
        self._next = 0.0                     # monotonic: nächster Ladeversuch
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()    # nie zwei Ladevorgänge gleichzeitig
        self._loading = False
        if self.cache_file and os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    self._names = parse_tgdb(f.read())
                log.info("TG-Namen aus Cache %s: %d Einträge", self.cache_file, len(self._names))
            except OSError as e:
                log.warning("TG-Namen-Cache %s nicht lesbar: %s", self.cache_file, e)

    def __len__(self) -> int:
        return len(self._names)

    def get(self, tg: str) -> str:
        if not self.source:
            return ""
        self.refresh_if_due()
        return self._names.get(str(tg), "")

    def refresh_if_due(self) -> None:
        with self._lock:
            if self._loading or time.monotonic() < self._next:
                return
            self._loading = True
        threading.Thread(target=self.load, name="tgnames", daemon=True).start()

    def _fetch(self) -> str:
        if self.source.startswith(("http://", "https://")):
            req = urllib.request.Request(self.source, headers={"User-Agent": "talkerbot"})
            with urllib.request.urlopen(req, timeout=self.TIMEOUT) as r:
                return r.read().decode("utf-8", errors="replace")
        with open(self.source, "r", encoding="utf-8", errors="replace") as f:
            return f.read()

    def load(self) -> bool:
        """Lädt synchron (wird normalerweise im Hintergrund aufgerufen)."""
        with self._load_lock:
            return self._load()

    def _load(self) -> bool:
        ok = False
        try:
            names = parse_tgdb(self._fetch())
            if names:
                self._names = names
                ok = True
                log.info("TG-Namen geladen: %d Einträge", len(names))
                self._save_cache(names)
            else:
                log.warning("TG-Namen: keine Einträge in %s gefunden", self.source)
        except Exception as e:  # noqa: BLE001
            log.warning("TG-Namen konnten nicht geladen werden (%s), nächster Versuch in %d s%s",
                        e, self.retry, f", nutze {len(self._names)} gecachte" if self._names else "")
        finally:
            with self._lock:
                self._next = time.monotonic() + (self.refresh if ok else self.retry)
                self._loading = False
        return ok

    def _save_cache(self, names: Dict[str, str]) -> None:
        if not self.cache_file or self.source == self.cache_file:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_file) or ".", exist_ok=True)
            tmp = self.cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(f"{tg},{name}\n" for tg, name in sorted(names.items())))
            os.replace(tmp, self.cache_file)
        except OSError as e:
            log.warning("TG-Namen-Cache %s nicht schreibbar: %s", self.cache_file, e)


# ======================= Telegram =======================

class TelegramError(Exception):
    def __init__(self, description: str, code: int = 0, retry_after: int = 0):
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str, parse_mode: str = "", timeout: int = 20):
        self.token = token
        self.parse_mode = parse_mode
        self.timeout = timeout

    def call(self, method: str, _timeout: Optional[float] = None, **params) -> dict:
        url = TELEGRAM_API.format(token=self.token, method=method)
        data = urllib.parse.urlencode(
            {k: v for k, v in params.items() if v is not None and v != ""}).encode()
        req = urllib.request.Request(url, data=data, headers={"User-Agent": "talkerbot"})
        try:
            with urllib.request.urlopen(req, timeout=_timeout or self.timeout) as r:
                body = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                raise TelegramError(f"HTTP {e.code}", e.code) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise TelegramError(str(e)) from e
        if not body.get("ok"):
            raise TelegramError(
                body.get("description", "unbekannter Fehler"),
                int(body.get("error_code", 0)),
                int((body.get("parameters") or {}).get("retry_after", 0)))
        return body.get("result")

    def send(self, chat_id, text: str) -> int:
        res = self.call("sendMessage", chat_id=chat_id, text=text,
                        parse_mode=self.parse_mode, disable_web_page_preview="true")
        return int(res["message_id"])

    def edit(self, chat_id, message_id: int, text: str) -> None:
        self.call("editMessageText", chat_id=chat_id, message_id=message_id,
                  text=text, parse_mode=self.parse_mode)

    def delete(self, chat_id, message_id: int) -> None:
        self.call("deleteMessage", chat_id=chat_id, message_id=message_id)

    def get_updates(self, offset: int, timeout: int = 30) -> list:
        # Long-Polling: die HTTP-Frist muss länger sein als Telegrams Wartezeit
        return self.call("getUpdates", _timeout=timeout + 15, offset=offset, timeout=timeout,
                         allowed_updates='["message","my_chat_member"]') or []


class ChatList:
    """Ziel-Chats: feste IDs aus der Konfiguration plus gelernte Chats
    (Gruppen, in die der Bot geholt wurde, oder /an). Jeder Chat, auch ein
    fester, lässt sich mit /aus stummschalten. Gelernte Chats und die
    Stummliste liegen in einer JSON-Datei und überleben Neustarts."""

    def __init__(self, static: str, path: str = "", auto: bool = True):
        self.static = [c.strip() for c in (static or "").split(",") if c.strip()]
        self.path = (path or "").strip()
        self.auto = auto
        self.learned: Dict[str, str] = {}
        self.muted: set = set()
        self._lock = threading.Lock()
        if self.path and os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and "chats" in data:
                    self.learned = {str(k): str(v) for k, v in dict(data.get("chats") or {}).items()}
                    self.muted = {str(c) for c in (data.get("muted") or [])}
                else:                                        # altes Format: nur {id: titel}
                    self.learned = {str(k): str(v) for k, v in dict(data).items()}
                log.info("%d gelernte Chats aus %s, %d stumm", len(self.learned), self.path, len(self.muted))
            except (OSError, ValueError) as e:
                log.error("Chat-Liste %s nicht lesbar: %s", self.path, e)

    def all(self) -> List[str]:
        """Aktive Chats in Reihenfolge: feste zuerst, ohne stummgeschaltete."""
        with self._lock:
            return [c for c in self.static + [c for c in self.learned if c not in self.static]
                    if c not in self.muted]

    def __contains__(self, chat_id) -> bool:
        return str(chat_id) in self.all()

    def is_static(self, chat_id) -> bool:
        return str(chat_id) in self.static

    def known(self, chat_id) -> bool:
        with self._lock:
            return str(chat_id) in self.static or str(chat_id) in self.learned

    def add(self, chat_id, title: str = "") -> bool:
        """Chat aktivieren. True, wenn er dadurch neu aktiv wurde."""
        chat_id = str(chat_id)
        with self._lock:
            was_active = (chat_id in self.static or chat_id in self.learned) and chat_id not in self.muted
            if chat_id not in self.static:
                if not self.auto:
                    return False
                self.learned[chat_id] = title or self.learned.get(chat_id, "")
            unmuted = chat_id in self.muted
            self.muted.discard(chat_id)
            self._save()
        if not was_active:
            log.info("Chat %s: %s %s", "wieder an" if unmuted else "neu", chat_id, title)
        return not was_active

    def remove(self, chat_id) -> bool:
        """Chat abschalten: gelernte vergessen, feste stummschalten. True, wenn er aktiv war."""
        chat_id = str(chat_id)
        with self._lock:
            if chat_id in self.muted:
                return False
            if chat_id in self.static:
                self.muted.add(chat_id)
                title = "(fest, stumm)"
            elif chat_id in self.learned:
                title = self.learned.pop(chat_id)
            else:
                return False
            self._save()
        log.info("Chat aus: %s %s", chat_id, title)
        return True

    def _save(self) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"chats": self.learned, "muted": sorted(self.muted)}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("Chat-Liste %s nicht schreibbar: %s", self.path, e)


@dataclass
class Job:
    kind: str                      # send | edit | delete
    chat_id: str
    text: str = ""
    ref: Optional[dict] = None     # ref["message_id"] wird beim Senden gesetzt / beim Editieren gelesen
    mergeable: bool = True
    attempts: int = 0


class Sender(threading.Thread):
    """Sendet Telegram-Aufträge je Chat in Reihenfolge und hält Telegrams
    Limits ein: höchstens eine Nachricht pro Sekunde an einen Privat-Chat
    und etwa 20 pro Minute an eine Gruppe (group_interval). Alles, was in
    der Wartezeit für denselben Chat anfällt, geht als Zeilen in EINER
    Nachricht raus. Antwortet Telegram mit 429, wird nur dieser Chat für die
    genannte Zeit angehalten, die Zeilen bleiben erhalten."""

    _WAKE = object()

    def __init__(self, tg: Telegram, on_unreachable: Optional[Callable[[str], None]] = None,
                 group_interval: float = TELEGRAM_GROUP_INTERVAL,
                 private_interval: float = TELEGRAM_PRIVATE_INTERVAL):
        super().__init__(name="telegram-sender", daemon=True)
        self.tg = tg
        self.on_unreachable = on_unreachable
        self.group_interval = group_interval
        self.private_interval = private_interval
        self.q: "queue.Queue[Optional[Job]]" = queue.Queue()
        self._chats: Dict[str, deque] = {}            # chat_id -> Aufträge in Reihenfolge
        self._not_before: Dict[str, float] = {}       # chat_id -> monotonic

    def put(self, job: Job) -> None:
        self.q.put(job)

    def stop(self) -> None:
        self.q.put(None)

    def interval(self, chat_id: str) -> float:
        return self.group_interval if str(chat_id).startswith("-") else self.private_interval

    # ---- Schleife ----
    def run(self) -> None:
        stopping = False
        while True:
            if not stopping:
                stopping = self._drain(self._next_due())
            now = time.monotonic()
            for chat_id, dq in list(self._chats.items()):
                if dq and self._not_before.get(chat_id, 0) <= now:
                    self._send_next(chat_id, dq)
            if stopping:
                if not any(self._chats.values()):
                    return
                nxt = self._next_due()
                if nxt is not None:
                    time.sleep(max(0.0, nxt - time.monotonic()))

    def _next_due(self) -> Optional[float]:
        due = [self._not_before.get(c, 0) for c, dq in self._chats.items() if dq]
        return min(due) if due else None

    def _drain(self, until: Optional[float]) -> bool:
        """Neue Aufträge aus der Queue holen; blockiert bis zum nächsten
        fälligen Chat. Liefert True, wenn das Stop-Signal kam."""
        timeout = None if until is None else max(0.0, until - time.monotonic())
        try:
            job = self.q.get(timeout=timeout)
        except queue.Empty:
            return False
        stopping = False
        while True:
            if job is None:
                stopping = True
            else:
                self._chats.setdefault(job.chat_id, deque()).append(job)
            try:
                job = self.q.get_nowait()
            except queue.Empty:
                return stopping

    def _send_next(self, chat_id: str, dq: deque) -> None:
        job = dq.popleft()
        if job.kind == "send" and job.mergeable:
            texts = [job.text]
            while dq and dq[0].kind == "send" and dq[0].mergeable and \
                    sum(len(t) + 1 for t in texts) + len(dq[0].text) < TELEGRAM_MAX_TEXT:
                texts.append(dq.popleft().text)
            if len(texts) > 1:
                job = Job("send", chat_id, "\n".join(texts), attempts=job.attempts)
        pause = self._execute(job)
        if pause is None:                                   # erledigt oder endgültig verworfen
            self._not_before[chat_id] = time.monotonic() + self.interval(chat_id)
        else:                                               # später noch einmal, vorne einreihen
            dq.appendleft(job)
            self._not_before[chat_id] = time.monotonic() + pause

    # ---- ein Auftrag ----
    def _execute(self, job: Job) -> Optional[float]:
        """Führt einen Auftrag aus. Liefert None, wenn er erledigt (oder
        endgültig verworfen) ist, sonst die Pause in Sekunden vor dem nächsten Versuch."""
        job.attempts += 1
        try:
            if job.kind == "send":
                mid = self.tg.send(job.chat_id, job.text)
                if job.ref is not None:
                    job.ref["message_id"] = mid
            elif job.kind == "edit":
                mid = (job.ref or {}).get("message_id")
                if mid:
                    self.tg.edit(job.chat_id, mid, job.text)
            elif job.kind == "delete":
                mid = (job.ref or {}).get("message_id")
                if mid:
                    self.tg.delete(job.chat_id, mid)
            return None
        except TelegramError as e:
            if e.code == 429 or e.retry_after:
                pause = max(1, e.retry_after)
                log.warning("Telegram bremst (%s): warte %ds, Zeilen werden gesammelt", job.chat_id, pause)
                return pause
            if e.code in (400, 403):
                # falsche chat_id, Bot aus der Gruppe geworfen, Text unverändert, ...
                log.error("Telegram %s an %s: %s", job.kind, job.chat_id, e)
                desc = str(e).lower()
                if job.kind == "send" and self.on_unreachable and (
                        e.code == 403 or "chat not found" in desc or "group chat was upgraded" in desc):
                    self.on_unreachable(job.chat_id)
                return None
            if job.attempts >= 4:
                log.error("Telegram %s an %s aufgegeben: %s", job.kind, job.chat_id, e)
                return None
            log.warning("Telegram %s an %s fehlgeschlagen (%s), Versuch %d",
                        job.kind, job.chat_id, e, job.attempts)
            return 2.0 * job.attempts


# ======================= Bot-Logik =======================

def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}:{s:02d} min"
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d} h"


@dataclass
class Talk:
    call: str
    tg: str
    started: float                       # time.time()
    start_time: str                      # formatiert
    refs: Dict[str, dict] = field(default_factory=dict)   # chat_id -> {"message_id": ...}


class TalkerBot:
    def __init__(self, cfg: configparser.ConfigParser, sender: Sender, tgnames: TgNames,
                 clock: Callable[[], float] = time.time):
        self.sender = sender
        self.tgnames = tgnames
        self.clock = clock
        self.chats = ChatList(cfg.get("telegram", "chat_ids"), cfg.get("telegram", "chats_file"),
                              cfg.getboolean("telegram", "auto_chats"))
        self.tg_filter = Matcher(cfg.get("filter", "tgs"))
        self.call_filter = Matcher(cfg.get("filter", "calls"))
        self.min_duration = cfg.getfloat("filter", "min_duration")
        self.tz = ZoneInfo(cfg.get("format", "timezone"))
        self.time_format = cfg.get("format", "time_format")
        self.stop_mode = cfg.get("format", "stop_mode").strip().lower()
        if self.stop_mode not in ("message", "edit", "summary", "none"):
            raise ValueError(f"stop_mode '{self.stop_mode}' unbekannt (message|edit|summary|none)")
        self.tpl_start = cfg.get("format", "start", raw=True)
        self.tpl_stop = cfg.get("format", "stop", raw=True)
        self.tpl_summary = cfg.get("format", "summary", raw=True)
        self.stale = cfg.getfloat("format", "stale_minutes") * 60
        self.active: Dict[str, Talk] = {}
        self.clients: Optional[int] = None
        self.lock = threading.Lock()

    @property
    def chat_ids(self) -> List[str]:
        return self.chats.all()

    # ---- Zeit & Text ----
    def now_str(self, ts: Optional[float] = None) -> str:
        return datetime.fromtimestamp(ts if ts is not None else self.clock(), self.tz).strftime(self.time_format)

    def render(self, tpl: str, talk: Talk, duration: Optional[float] = None) -> str:
        name = self.tgnames.get(talk.tg)
        values = {
            "time": self.now_str(),
            "start_time": talk.start_time,
            "date": datetime.fromtimestamp(self.clock(), self.tz).strftime("%d.%m.%Y"),
            "call": talk.call,
            "tg": talk.tg,
            "tgname": name,
            "tgname_paren": f" ({name})" if name else "",
            "duration": fmt_duration(duration) if duration is not None else "",
        }
        try:
            return tpl.format(**values)
        except (KeyError, IndexError, ValueError) as e:
            log.error("Fehler in Vorlage '%s': %s", tpl, e)
            return f"{values['time']} {talk.call} TG{talk.tg}"

    def broadcast(self, kind: str, text: str, talk: Optional[Talk] = None, mergeable: bool = True) -> None:
        for chat in self.chat_ids:
            ref = None
            if talk is not None:
                ref = talk.refs.setdefault(chat, {})
            self.sender.put(Job(kind, chat, text, ref, mergeable))

    # ---- Ereignisse ----
    def on_event(self, ev: TalkEvent) -> None:
        if not self.tg_filter.matches(ev.tg) or not self.call_filter.matches(ev.call):
            log.debug("gefiltert: %s TG%s", ev.call, ev.tg)
            return
        with self.lock:
            if ev.active:
                self._start(ev)
            else:
                self._stop(ev)

    def _start(self, ev: TalkEvent) -> None:
        cur = self.active.get(ev.call)
        if cur is not None:
            if cur.tg == ev.tg:
                return                              # doppelter Start (mehrere Quellen)
            self._finish(cur)                       # TG-Wechsel ohne Stop
        talk = Talk(ev.call, ev.tg, self.clock(), self.now_str())
        self.active[ev.call] = talk
        log.info("Start: %s TG%s", ev.call, ev.tg)
        if self.stop_mode in ("message", "edit", "none"):
            # im Edit-Modus nicht zusammenfassen, damit die message_id eindeutig bleibt
            self.broadcast("send", self.render(self.tpl_start, talk), talk,
                           mergeable=(self.stop_mode != "edit"))

    def _stop(self, ev: TalkEvent) -> None:
        talk = self.active.pop(ev.call, None)
        if talk is None:
            return                                  # Stop ohne Start (z. B. Neustart)
        self._finish(talk)

    def _finish(self, talk: Talk) -> None:
        duration = max(0.0, self.clock() - talk.started)
        log.info("Ende:  %s TG%s nach %s", talk.call, talk.tg, fmt_duration(duration))
        if self.stop_mode == "message":
            self.broadcast("send", self.render(self.tpl_stop, talk, duration), talk)
        elif self.stop_mode == "edit":
            if duration < self.min_duration:
                self.broadcast("delete", "", talk)
            else:
                self.broadcast("edit", self.render(self.tpl_summary, talk, duration), talk)
        elif self.stop_mode == "summary":
            if duration >= self.min_duration:
                self.broadcast("send", self.render(self.tpl_summary, talk, duration), talk)

    def tick(self) -> None:
        """Vergessene Talker (kein Stop erhalten) still austragen."""
        with self.lock:
            now = self.clock()
            for call, talk in list(self.active.items()):
                if now - talk.started > self.stale:
                    log.warning("Kein Stop für %s TG%s seit %s, trage aus",
                                call, talk.tg, fmt_duration(now - talk.started))
                    del self.active[call]

    def on_clients(self, payload: str) -> None:
        try:
            self.clients = int(str(payload).strip())
        except ValueError:
            pass

    # ---- /status ----
    def status_text(self) -> str:
        with self.lock:
            talks = sorted(self.active.values(), key=lambda t: t.started)
            lines = []
            if talks:
                lines.append("Gerade aktiv:")
                for t in talks:
                    name = self.tgnames.get(t.tg)
                    lines.append(f"{t.start_time} {t.call} TG{t.tg}{' (' + name + ')' if name else ''}, "
                                 f"{fmt_duration(self.clock() - t.started)}")
            else:
                lines.append("Gerade spricht niemand.")
            if self.clients is not None:
                lines.append(f"Verbundene Clients: {self.clients}")
            return "\n".join(lines)


# ======================= Telegram-Kommandos =======================

class Commands(threading.Thread):
    """Beantwortet /an, /aus, /id, /status und /hilfe per Long-Polling und
    merkt sich Gruppen, in die der Bot geholt wird."""

    def __init__(self, tg: Telegram, bot: TalkerBot, sender: Sender):
        super().__init__(name="telegram-commands", daemon=True)
        self.tg, self.bot, self.sender = tg, bot, sender
        self.offset = 0
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            me = self.tg.call("getMe") or {}
            log.info("Telegram-Kommandos aktiv als @%s (Gruppen-Privacy: %s)", me.get("username", "?"),
                     "aus" if me.get("can_read_all_group_messages") else "an, Kommandos kommen trotzdem an")
        except TelegramError as e:
            log.error("getMe fehlgeschlagen, Token falsch? %s", e)
        while not self._stop.is_set():
            try:
                for upd in self.tg.get_updates(self.offset, timeout=30):
                    self.offset = max(self.offset, int(upd["update_id"]) + 1)
                    if "my_chat_member" in upd:
                        self.handle_membership(upd["my_chat_member"])
                    else:
                        self.handle(upd.get("message") or {})
            except TelegramError as e:
                if e.code == 409:
                    log.error("getUpdates: ein anderer Prozess (zweite Instanz, alter Bot, Webhook) "
                              "nutzt diesen Bot-Token, Kommandos kommen hier nicht an (%s)", e)
                    time.sleep(30)
                else:
                    log.warning("getUpdates: %s", e)
                    time.sleep(5)
            except Exception as e:  # noqa: BLE001
                log.exception("Kommando-Verarbeitung: %s", e)
                time.sleep(5)

    @staticmethod
    def chat_title(chat: dict) -> str:
        return str(chat.get("title") or chat.get("username") or chat.get("first_name") or "")

    def handle_membership(self, upd: dict) -> None:
        """Bot wurde in eine Gruppe geholt oder entfernt."""
        chat = upd.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        status = str((upd.get("new_chat_member") or {}).get("status", ""))
        if not chat_id:
            return
        log.info("Mitgliedschaft in Chat %s %s: %s", chat_id, self.chat_title(chat), status)
        if status in ("member", "administrator", "restricted"):
            if self.bot.chats.add(chat_id, self.chat_title(chat)):
                self.sender.put(Job("send", chat_id,
                                    "Hallo! Ab jetzt melde ich hier die Aussendungen aus dem FM-Funknetz.\n"
                                    "/aus beendet das, /hilfe zeigt alle Kommandos.", mergeable=False))
        elif status in ("left", "kicked"):
            self.bot.chats.remove(chat_id)

    def handle(self, msg: dict) -> None:
        text = str(msg.get("text") or "").strip()
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if not text.startswith("/") or not chat_id:
            return
        cmd = text.split()[0].split("@")[0].lower()
        sender = msg.get("from") or {}
        log.info("Kommando %s von %s in Chat %s %s", cmd,
                 sender.get("username") or sender.get("first_name") or sender.get("id", "?"),
                 chat_id, self.chat_title(chat))
        chats = self.bot.chats
        if cmd in ("/start", "/an", "/on"):
            if chat_id in chats:
                reply = "Ich melde hier schon. /aus beendet das."
            elif chats.add(chat_id, self.chat_title(chat)):
                reply = "Ab jetzt melde ich hier die Aussendungen aus dem FM-Funknetz. /aus beendet das."
            else:
                reply = (f"Chat-ID: {chat_id}\n"
                         "Trage diese Chat-ID unter [telegram] chat_ids ein, damit ich hier melde.")
        elif cmd in ("/aus", "/stop", "/off"):
            if chats.remove(chat_id):
                reply = "Ok, hier melde ich nichts mehr. /an schaltet es wieder ein."
            else:
                reply = "Hier war ich gar nicht aktiv."
        elif cmd == "/id":
            reply = f"Chat-ID: {chat_id}\n" + (
                "Hier melde ich." if chat_id in chats else "Hier melde ich nicht (/an schaltet es ein).")
        elif cmd == "/status":
            reply = self.bot.status_text() if chat_id in chats else "Hier bin ich nicht aktiv (/an schaltet es ein)."
        elif cmd in ("/hilfe", "/help"):
            reply = ("/an  Aussendungen hier melden\n/aus  nicht mehr melden\n"
                     "/status  wer gerade spricht\n/id  Chat-ID anzeigen\n/hilfe  diese Hilfe")
        else:
            return
        self.sender.put(Job("send", chat_id, reply, mergeable=False))


# ======================= MQTT =======================

def make_mqtt(cfg: configparser.ConfigParser, bot: TalkerBot):
    import paho.mqtt.client as mqtt
    from paho.mqtt.client import CallbackAPIVersion

    url = urllib.parse.urlparse(cfg.get("mqtt", "url").strip())
    scheme = (url.scheme or "mqtt").lower()
    if scheme not in ("mqtt", "mqtts", "tcp", "ssl", "ws", "wss"):
        raise ValueError(f"MQTT-URL: Schema '{scheme}' unbekannt (mqtt, mqtts, ws, wss)")
    websockets = scheme in ("ws", "wss")
    tls = scheme in ("mqtts", "ssl", "wss")
    port = url.port or (443 if scheme == "wss" else 80 if scheme == "ws" else 8883 if tls else 1883)
    topics = [t.strip() for t in cfg.get("mqtt", "topics").split(",") if t.strip()]
    clients_topic = cfg.get("mqtt", "clients_topic").strip()
    ignore_retained = cfg.getboolean("mqtt", "ignore_retained")
    client_id = cfg.get("mqtt", "client_id").strip() or f"talkerbot-{random.randrange(16**8):08x}"

    client = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION2, client_id=client_id,
                         protocol=mqtt.MQTTv311,
                         transport="websockets" if websockets else "tcp")
    if websockets:
        client.ws_set_options(path=url.path or "/mqtt")
    if tls:
        client.tls_set()
    if cfg.get("mqtt", "username"):
        client.username_pw_set(cfg.get("mqtt", "username"), cfg.get("mqtt", "password") or None)
    client.reconnect_delay_set(min_delay=1, max_delay=60)

    def on_connect(cli, userdata, flags, reason, props=None):
        if getattr(reason, "is_failure", reason != 0):
            log.error("MQTT verbinden fehlgeschlagen: %s", reason)
            return
        log.info("MQTT verbunden mit %s, Topics %s", url.geturl(), ", ".join(topics))
        for t in topics:
            cli.subscribe(t, qos=0)
        if clients_topic:
            cli.subscribe(clients_topic, qos=0)

    def on_disconnect(cli, userdata, flags, reason, props=None):
        log.warning("MQTT getrennt (%s), verbinde neu", reason)

    def on_message(cli, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace")
        if clients_topic and msg.topic == clients_topic:
            bot.on_clients(payload)
            return
        if msg.retain and ignore_retained:
            log.debug("retained ignoriert: %s %s", msg.topic, payload)
            return
        ev = parse_event(msg.topic, payload)
        if ev is None:
            log.debug("kein Talker-Payload: %s %s", msg.topic, payload)
            return
        bot.on_event(ev)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(url.hostname, port, keepalive=30)
    return client


# ======================= Start =======================

def load_config(path: Optional[str]) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(DEFAULTS)
    if path:
        if not cfg.read(path, encoding="utf-8"):
            raise FileNotFoundError(path)
    token = os.environ.get("TALKERBOT_TOKEN") or cfg.get("telegram", "token")
    cfg.set("telegram", "token", token.strip())
    return cfg


def main(argv: List[str]) -> int:
    logging.basicConfig(level=os.environ.get("TALKERBOT_LOG", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    path = argv[1] if len(argv) > 1 else next(
        (p for p in ("talkerbot.conf", "/etc/talkerbot.conf") if os.path.exists(p)), None)
    try:
        cfg = load_config(path)
    except FileNotFoundError as e:
        log.error("Konfigurationsdatei nicht gefunden: %s", e)
        return 2
    if not cfg.get("telegram", "token"):
        log.error("Kein Telegram-Token: [telegram] token=... oder Umgebungsvariable TALKERBOT_TOKEN")
        return 2
    tg = Telegram(cfg.get("telegram", "token"), cfg.get("telegram", "parse_mode"))
    sender = Sender(tg, group_interval=cfg.getfloat("telegram", "group_interval"))
    tgnames = TgNames(cfg.get("format", "tgnames"), cfg.getint("format", "tgnames_refresh"),
                      cfg.get("format", "tgnames_cache"), cfg.getint("format", "tgnames_retry"))
    bot = TalkerBot(cfg, sender, tgnames)
    sender.on_unreachable = bot.chats.remove
    if not bot.chat_ids:
        if cfg.getboolean("telegram", "auto_chats") and cfg.getboolean("telegram", "commands"):
            log.warning("Noch keine Chats: hol mich in eine Gruppe oder schreib mir /an")
        else:
            log.warning("Keine chat_ids konfiguriert: ich melde nichts")
    client = make_mqtt(cfg, bot)

    sender.start()
    if tgnames.source:
        tgnames.refresh_if_due()
    commands = None
    if cfg.getboolean("telegram", "commands"):
        commands = Commands(tg, bot, sender)
        commands.start()

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    client.loop_start()
    log.info("talkerbot läuft, melde an %s", ", ".join(bot.chat_ids) or "(niemanden)")
    try:
        while not stop.wait(30):
            bot.tick()
    finally:
        client.loop_stop()
        client.disconnect()
        if commands:
            commands.stop()
        sender.stop()
        sender.join(timeout=10)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
