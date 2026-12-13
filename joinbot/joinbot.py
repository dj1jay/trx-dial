#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#########################################################################
###########################D#J##1##J#A#Y#################################
################    Telegram-Beitrittsanfragen prüfen    ################
#######                                                         #########
#                                                                       #
#   Wer einer der konfigurierten Gruppen beitreten will, wird vom Bot   #
#   privat nach Vorname, Rufzeichen, Ort und ein paar Worten über sich  #
#   gefragt. Das Rufzeichen wird gegen die eigene Liste, die BNetzA-    #
#   Rufzeichenliste und RadioID geprüft. Das Ergebnis landet mit den    #
#   Knöpfen "Freischalten" / "Ablehnen" in der Admin-Gruppe.            #
#                                                                       #
#   Jede Gruppe wird für sich gewertet: eine Freigabe in Gruppe A gilt  #
#   nicht für Gruppe B.                                                 #
#                                                                       #
#######            FM-Funknetz.de by DJ1JAY / Jens              #########
#########################################################################

import configparser
import html
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional

log = logging.getLogger("joinbot")

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
USER_AGENT = "joinbot/1.0"
ALLOWED_UPDATES = ["message", "callback_query", "chat_join_request", "chat_member"]
HISTORY_MAX = 5000

DEFAULTS = {
    "telegram": {
        "token": "",
        "admin_chat": "",
        "state_file": "/var/lib/joinbot/state.json",
    },
    "dialog": {
        "timeout_hours": "24",
        "allow_no_call": "yes",
        "about_min_chars": "10",
    },
    "check": {
        "list": "",
        "bnetza": "",
        "radioid": "https://radioid.net/api/dmr/user/?callsign={call}",
        "refresh": "86400",
        "cache_dir": "/var/lib/joinbot",
    },
}

# Präfix (DL, F, 9A, S5, HB) + Ziffer + 1-4 Buchstaben
CALL_RE = re.compile(r"\b(?:[A-Z]{1,2}|[0-9][A-Z]|[A-Z][0-9])[0-9][A-Z]{1,4}\b")
GERMAN_RE = re.compile(r"D[A-R][0-9][A-Z]{1,4}")
NO_CALL_WORDS = {"kein", "keins", "keines", "nein", "swl", "ohne", "-", "none", "no"}

FIELDS = [
    ("vorname", "Wie ist dein Vorname?"),
    ("rufzeichen", "Wie lautet dein Rufzeichen?"),
    ("ort", "Aus welchem Ort (QTH) kommst du?"),
    ("about", "Erzähl uns kurz etwas über dich: Was machst du im Amateurfunk, "
              "und was führt dich in die Gruppe?"),
]
LABELS = {"vorname": "Vorname", "rufzeichen": "Rufzeichen", "ort": "Ort", "about": "Über sich"}


def find_call(text: str) -> str:
    """Erstes Rufzeichen im Text, ohne Zusätze wie /P oder -P50."""
    m = CALL_RE.search((text or "").upper())
    return m.group(0) if m else ""


def esc(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def http_get(url: str, timeout: float = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ======================= Rufzeichenlisten =======================

class CallList:
    """Liest eine beliebige Textdatei oder URL (eine Zeile je Eintrag, CSV,
    pdftotext-Ausgabe der BNetzA-Liste ...) und merkt sich zu jedem darin
    gefundenen Rufzeichen die Zeile, in der es steht."""

    def __init__(self, label: str, source: str, refresh: int = 86400, cache: str = "",
                 fetch: Callable[[str], str] = http_get, now: Callable[[], float] = time.time):
        self.label = label
        self.source = source.strip()
        self.refresh = refresh
        self.cache = cache
        self.fetch = fetch
        self.now = now
        self.calls: Dict[str, str] = {}
        self.loaded_at = 0.0
        self.next_try = 0.0
        self.mtime = None
        self.error = ""

    @property
    def is_url(self) -> bool:
        return self.source.lower().startswith(("http://", "https://"))

    @staticmethod
    def parse(text: str) -> Dict[str, str]:
        calls: Dict[str, str] = {}
        for line in text.splitlines():
            for call in CALL_RE.findall(line.upper()):
                calls.setdefault(call, " ".join(line.split())[:160])
        return calls

    def update(self) -> None:
        """Lädt neu, wenn die Datei sich geändert hat bzw. die URL fällig ist."""
        if not self.source:
            return
        now = self.now()
        try:
            if self.is_url:
                if now < self.next_try:
                    return
                self.next_try = now + self.refresh
                text = self.fetch(self.source)
                if self.cache:
                    try:
                        with open(self.cache, "w", encoding="utf-8") as fh:
                            fh.write(text)
                    except OSError as e:
                        log.warning("%s: Cache %s nicht schreibbar: %s", self.label, self.cache, e)
            else:
                mtime = os.path.getmtime(self.source)
                if mtime == self.mtime:
                    return
                with open(self.source, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                self.mtime = mtime
            self.calls = self.parse(text)
            self.loaded_at = now
            self.error = ""
            log.info("%s: %d Rufzeichen geladen", self.label, len(self.calls))
        except (OSError, ValueError) as e:
            self.error = str(e)
            log.warning("%s: %s nicht lesbar: %s", self.label, self.source, e)
            if self.is_url:
                self.next_try = now + min(self.refresh, 600)
                if not self.calls and self.cache and os.path.exists(self.cache):
                    with open(self.cache, encoding="utf-8", errors="replace") as fh:
                        self.calls = self.parse(fh.read())
                    self.loaded_at = os.path.getmtime(self.cache)
                    log.info("%s: %d Rufzeichen aus dem Cache", self.label, len(self.calls))

    @property
    def usable(self) -> bool:
        return bool(self.calls)

    def lookup(self, call: str) -> Optional[str]:
        return self.calls.get(call.upper())


@dataclass
class Check:
    label: str
    status: str          # ok | no | unknown
    detail: str = ""

    def line(self) -> str:
        icon = {"ok": "✅", "no": "❌"}.get(self.status, "❔")
        return f"{icon} <b>{esc(self.label)}:</b> {esc(self.detail)}"


class Checker:
    def __init__(self, own: Optional[CallList], bnetza: Optional[CallList], radioid_url: str,
                 fetch: Callable[[str], str] = http_get):
        self.own = own
        self.bnetza = bnetza
        self.radioid_url = radioid_url.strip()
        self.fetch = fetch

    def lists(self) -> List[CallList]:
        return [lst for lst in (self.own, self.bnetza) if lst]

    def update(self) -> None:
        for lst in self.lists():
            lst.update()

    @staticmethod
    def check_list(lst: CallList, call: str) -> Check:
        lst.update()
        if not lst.usable:
            return Check(lst.label, "unknown", "Liste nicht verfügbar")
        hit = lst.lookup(call)
        if hit is None:
            return Check(lst.label, "no", "nicht gefunden")
        return Check(lst.label, "ok", "gefunden" if hit.upper() == call else hit)

    def check_radioid(self, call: str) -> Check:
        label = "RadioID"
        try:
            url = self.radioid_url.replace("{call}", urllib.parse.quote(call))
            data = json.loads(self.fetch(url))
            results = [r for r in data.get("results", [])
                       if str(r.get("callsign", "")).upper() == call]
        except urllib.error.HTTPError as e:
            if e.code == 404:           # manche Versionen der API melden "kein Treffer" so
                return Check(label, "no", "kein Eintrag")
            return Check(label, "unknown", f"nicht erreichbar (HTTP {e.code})")
        except (OSError, ValueError, AttributeError) as e:
            log.warning("RadioID-Abfrage für %s fehlgeschlagen: %s", call, e)
            return Check(label, "unknown", "nicht erreichbar")
        if not results:
            return Check(label, "no", "kein Eintrag")
        r = results[0]
        name = " ".join(str(r.get(k) or "").strip() for k in ("fname", "surname")).strip()
        place = ", ".join(str(r.get(k) or "").strip() for k in ("city", "country")
                          if str(r.get(k) or "").strip())
        detail = ", ".join(p for p in (name, place) if p) + f" (ID {r.get('id')})"
        if len(results) > 1:
            detail += f", {len(results)} IDs"
        return Check(label, "ok", detail)

    def run(self, call: str, group_list: Optional[CallList] = None) -> List[Check]:
        checks: List[Check] = []
        for lst in (group_list, self.own):
            if lst:
                checks.append(self.check_list(lst, call))
        if self.bnetza:
            if GERMAN_RE.fullmatch(call):
                checks.append(self.check_list(self.bnetza, call))
            else:
                checks.append(Check(self.bnetza.label, "unknown", "kein deutsches Rufzeichen"))
        if self.radioid_url:
            checks.append(self.check_radioid(call))
        return checks


# ======================= Telegram =======================

class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after: int = 0):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after


class TelegramApi:
    def __init__(self, token: str):
        self.token = token

    def call(self, method: str, _timeout: float = 20, **params):
        params = {k: v for k, v in params.items() if v is not None}
        url = TELEGRAM_API.format(token=self.token, method=method)
        for attempt in (1, 2):
            req = urllib.request.Request(
                url, data=json.dumps(params).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))["result"]
            except urllib.error.HTTPError as e:
                try:
                    body = json.loads(e.read().decode("utf-8", "replace"))
                except ValueError:
                    body = {}
                retry = int((body.get("parameters") or {}).get("retry_after", 0) or 0)
                if e.code == 429 and attempt == 1 and 0 < retry <= 30:
                    time.sleep(retry + 0.5)
                    continue
                raise TelegramError(e.code, str(body.get("description", e.reason)), retry) from None
        raise TelegramError(429, "Too Many Requests")


# ======================= Zustand =======================

class Store:
    """Offene Anfragen und die Historie der Entscheidungen als JSON-Datei."""

    def __init__(self, path: str):
        self.path = path
        self.apps: Dict[str, dict] = {}
        self.history: Dict[str, List[dict]] = {}
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                self.apps = data.get("apps", {})
                self.history = data.get("history", {})
            except (OSError, ValueError) as e:
                log.error("Zustand %s nicht lesbar, starte leer: %s", path, e)

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"apps": self.apps, "history": self.history}, fh,
                          ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("Zustand %s nicht schreibbar: %s", self.path, e)


@dataclass
class Group:
    key: str
    chat: str                       # @name oder numerische ID
    name: str
    admin_chat: str
    auto_approve: bool = False
    welcome: str = ""
    calls: Optional[CallList] = None
    chat_id: Optional[int] = None   # wird beim Start bzw. bei der ersten Anfrage gelernt

    def matches(self, chat: dict) -> bool:
        if self.chat_id is not None and chat.get("id") == self.chat_id:
            return True
        if self.chat.startswith("@"):
            return ("@" + str(chat.get("username") or "")).lower() == self.chat.lower()
        return str(chat.get("id")) == self.chat

    @property
    def link(self) -> str:
        return f"https://t.me/{self.chat[1:]}" if self.chat.startswith("@") else ""


def load_groups(cfg: configparser.ConfigParser, fetch=http_get) -> List[Group]:
    groups = []
    refresh = cfg.getint("check", "refresh")
    cache_dir = cfg.get("check", "cache_dir")
    for section in cfg.sections():
        if not section.lower().startswith("group:"):
            continue
        key = section.split(":", 1)[1].strip()
        sec = cfg[section]
        chat = sec.get("chat", "").strip()
        admin = sec.get("admin_chat", "").strip() or cfg.get("telegram", "admin_chat").strip()
        if not chat or not admin:
            raise ValueError(f"[{section}]: 'chat' und 'admin_chat' werden gebraucht")
        if not re.fullmatch(r"-?\d+", admin):
            raise ValueError(f"[{section}]: admin_chat muss die numerische Chat-ID sein (/id)")
        name = sec.get("name", "").strip() or chat
        src = sec.get("list", "").strip()
        calls = None
        if src:
            calls = CallList(f"Liste {name}", src, refresh,
                             os.path.join(cache_dir, f"list-{key}.txt") if cache_dir else "",
                             fetch=fetch)
        groups.append(Group(key=key, chat=chat, name=name, admin_chat=admin,
                            auto_approve=sec.getboolean("auto_approve", fallback=False),
                            welcome=sec.get("welcome", "").strip(), calls=calls))
    if not groups:
        raise ValueError("keine [group:...]-Abschnitte in der Konfiguration")
    return groups


# ======================= Der Bot =======================

class JoinBot:
    def __init__(self, cfg: configparser.ConfigParser, api, store: Store, checker: Checker,
                 groups: List[Group], now: Callable[[], float] = time.time):
        self.cfg = cfg
        self.api = api
        self.store = store
        self.checker = checker
        self.groups = groups
        self.now = now
        self.timeout = cfg.getfloat("dialog", "timeout_hours") * 3600
        self.allow_no_call = cfg.getboolean("dialog", "allow_no_call")
        self.about_min = cfg.getint("dialog", "about_min_chars")
        self.username = ""

    # ---------- Hilfen ----------

    def group_for_chat(self, chat: dict) -> Optional[Group]:
        for g in self.groups:
            if g.matches(chat):
                if g.chat_id is None:
                    g.chat_id = chat.get("id")
                return g
        return None

    def group_by_key(self, key: str) -> Optional[Group]:
        return next((g for g in self.groups if g.key == key), None)

    def send(self, chat_id, text: str, **kw) -> Optional[dict]:
        try:
            return self.api.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                                 link_preview_options={"is_disabled": True}, **kw)
        except TelegramError as e:
            log.warning("sendMessage an %s fehlgeschlagen: %s", chat_id, e)
        except OSError as e:
            log.warning("sendMessage an %s fehlgeschlagen: %s", chat_id, e)
        return None

    def user_apps(self, user_id: int, state: Optional[str] = None) -> List[dict]:
        apps = [a for a in self.store.apps.values() if a["user_id"] == user_id
                and (state is None or a["state"] == state)]
        return sorted(apps, key=lambda a: a["created"])

    @staticmethod
    def app_key(user_id: int, chat_id: int) -> str:
        return f"{user_id}:{chat_id}"

    def stamp(self) -> str:
        return datetime.fromtimestamp(self.now()).strftime("%d.%m.%Y %H:%M")

    # ---------- Eingang ----------

    def handle_update(self, upd: dict) -> None:
        if "chat_join_request" in upd:
            self.on_join_request(upd["chat_join_request"])
        elif "callback_query" in upd:
            self.on_callback(upd["callback_query"])
        elif "chat_member" in upd:
            self.on_chat_member(upd["chat_member"])
        elif "message" in upd:
            msg = upd["message"]
            if msg.get("chat", {}).get("type") == "private":
                self.on_private_message(msg)
            else:
                self.on_group_message(msg)

    def on_join_request(self, req: dict) -> None:
        group = self.group_for_chat(req["chat"])
        if not group:
            log.info("Beitrittsanfrage für unbekannten Chat %s ignoriert", req["chat"].get("id"))
            return
        user = req["from"]
        key = self.app_key(user["id"], req["chat"]["id"])
        old = self.store.apps.get(key)
        if old and old["state"] == "review":
            return                                      # liegt schon bei den Admins
        app = {
            "user_id": user["id"],
            "chat_id": req["chat"]["id"],
            "group": group.key,
            "user_chat_id": req.get("user_chat_id", user["id"]),
            "tg_name": " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p),
            "first_name": user.get("first_name", ""),
            "username": user.get("username", ""),
            "bio": req.get("bio", ""),
            "state": "queued",
            "step": 0,
            "answers": {},
            "created": self.now(),
        }
        self.store.apps[key] = app
        busy = [a for a in self.user_apps(user["id"], "asking") if a is not app]
        if busy:
            other = self.group_by_key(busy[0]["group"])
            self.send(app["user_chat_id"],
                      f"Deine Anfrage für <b>{esc(group.name)}</b> ist angekommen. Sobald die "
                      f"Fragen zu {esc(other.name if other else 'der anderen Gruppe')} "
                      f"beantwortet sind, geht es damit weiter.")
        else:
            self.start_dialog(app)
        self.store.save()

    def start_dialog(self, app: dict) -> None:
        group = self.group_by_key(app["group"])
        app.update(state="asking", step=0, answers={}, started=self.now())
        sent = self.send(
            app["user_chat_id"],
            f"Hallo {esc(app['first_name'])}! 👋\n"
            f"Du möchtest der Gruppe <b>{esc(group.name)}</b> beitreten. Bevor dich ein Admin "
            f"freischaltet, brauchen wir ein paar Angaben. Es sind {len(FIELDS)} kurze Fragen, "
            f"antworte einfach hier im Chat. Mit /abbrechen ziehst du die Anfrage zurück.\n\n"
            + self.question(0))
        if sent is None:
            app["answers"] = {}
            self.to_review(app, note="⚠️ Der Nutzer konnte nicht angeschrieben werden, "
                                     "es gibt keine Angaben.")

    def question(self, step: int) -> str:
        text = f"<b>{step + 1}/{len(FIELDS)}</b> {esc(FIELDS[step][1])}"
        if FIELDS[step][0] == "rufzeichen" and self.allow_no_call:
            text += "\n(Noch kein Rufzeichen? Dann antworte mit „kein“.)"
        return text

    # ---------- Dialog mit dem Anfragenden ----------

    def on_private_message(self, msg: dict) -> None:
        user_id = msg["from"]["id"]
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        asking = self.user_apps(user_id, "asking")

        if cmd in ("/abbrechen", "/cancel"):
            apps = [a for a in self.user_apps(user_id) if a["state"] in ("asking", "queued")]
            if not apps:
                self.send(chat_id, "Es gibt keine offene Abfrage, die du abbrechen könntest.")
                return
            for app in apps:
                self.finish(app, approve=False, by="Nutzer (zurückgezogen)", notify=False)
            self.send(chat_id, "Deine Anfrage wurde zurückgezogen.")
            self.store.save()
            return

        if not asking:
            if self.user_apps(user_id, "review"):
                self.send(chat_id, "Deine Angaben liegen den Admins vor. Du bekommst hier "
                                   "Bescheid, sobald entschieden wurde.")
            else:
                links = "\n".join(f"• {esc(g.name)}" + (f": {g.link}" if g.link else "")
                                  for g in self.groups)
                self.send(chat_id, "Dieser Bot bearbeitet die Beitrittsanfragen für:\n"
                                   f"{links}\n\nStelle dort eine Beitrittsanfrage, dann melde "
                                   "ich mich bei dir mit ein paar Fragen.")
            return

        app = asking[0]
        if cmd == "/start":
            self.send(chat_id, self.question(app["step"]))
            return
        if not text or cmd:
            self.send(chat_id, "Bitte antworte mit einer Textnachricht.\n\n"
                      + self.question(app["step"]))
            return

        field = FIELDS[app["step"]][0]
        value, problem = self.validate(field, text)
        if problem:
            self.send(chat_id, f"{esc(problem)}\n\n{self.question(app['step'])}")
            return
        app["answers"][field] = value
        app["step"] += 1
        if app["step"] < len(FIELDS):
            self.send(chat_id, self.question(app["step"]))
        else:
            self.send(chat_id, "Danke! Deine Angaben sind bei den Admins. Du bekommst hier "
                               "Bescheid, sobald entschieden wurde.")
            self.to_review(app)
            self.start_next(user_id)
        self.store.save()

    def validate(self, field: str, text: str):
        text = " ".join(text.split()) if field != "about" else text.strip()
        if field == "rufzeichen":
            if text.lower() in NO_CALL_WORDS:
                if self.allow_no_call:
                    return "", None
                return None, "Für diese Gruppe brauchst du ein Rufzeichen."
            call = find_call(text)
            if not call:
                return None, "Das sieht nicht nach einem Rufzeichen aus (Beispiel: DL1ABC)."
            return call, None
        if field == "about":
            if len(text) < self.about_min:
                return None, "Ein, zwei Sätze dürfen es schon sein. 🙂"
            return text[:1000], None
        if len(text) > 80:
            return None, "Das ist etwas lang, bitte kürzer."
        return text, None

    def start_next(self, user_id: int) -> None:
        if self.user_apps(user_id, "asking"):
            return
        queued = self.user_apps(user_id, "queued")
        if queued:
            self.start_dialog(queued[0])

    # ---------- Prüfung und Karte für die Admins ----------

    def warnings(self, app: dict, call: str) -> List[str]:
        warns = []
        hist = self.store.history.get(str(app["chat_id"]), [])
        if call:
            others = {h["user_id"] for h in hist if h.get("call") == call
                      and h["decision"] == "approved" and h["user_id"] != app["user_id"]}
            if others:
                warns.append(f"⚠️ {call} wurde in dieser Gruppe schon von einem anderen "
                             f"Telegram-Konto verwendet (ID {', '.join(map(str, sorted(others)))}).")
        declined = [h for h in hist if h["user_id"] == app["user_id"]
                    and h["decision"] == "declined" and str(h.get("by", "")).startswith("@")]
        if declined:
            last = declined[-1]
            warns.append(f"⚠️ Wurde am {last.get('when', '?')} schon einmal abgelehnt "
                         f"(von {last.get('by')}).")
        return warns

    def to_review(self, app: dict, note: str = "") -> None:
        group = self.group_by_key(app["group"])
        ans = app["answers"]
        call = ans.get("rufzeichen", "")
        who = f'<a href="tg://user?id={app["user_id"]}">{esc(app["tg_name"] or "?")}</a>'
        if app.get("username"):
            who += f" (@{esc(app['username'])})"
        lines = [f"🆕 <b>Beitrittsanfrage {esc(group.name)}</b>",
                 f"👤 {who}, ID <code>{app['user_id']}</code>", ""]
        if note:
            lines.append(note)
        for field, _ in FIELDS:
            if field in ans:
                value = ans[field] or "— (keins angegeben)"
                lines.append(f"<b>{LABELS[field]}:</b> {esc(value)}")
        if app.get("bio"):
            lines.append(f"<b>Telegram-Bio:</b> {esc(app['bio'])}")

        checks: List[Check] = []
        warns: List[str] = []
        if call:
            checks = self.checker.run(call, group.calls)
            warns = self.warnings(app, call)
        elif "rufzeichen" in ans:
            warns = ["⚠️ Kein Rufzeichen angegeben."] + self.warnings(app, "")
        if checks:
            lines += ["", "<b>Prüfung</b>"] + [c.line() for c in checks]
        lines += ([""] + warns) if warns else []

        own_ok = any(c.status == "ok" for c in checks
                     if c.label in ((group.calls.label if group.calls else None),
                                    (self.checker.own.label if self.checker.own else None)))
        auto = bool(group.auto_approve and call and own_ok and not warns)

        app["state"] = "review"
        app["card"] = "\n".join(lines)
        markup = None if auto else {"inline_keyboard": [[
            {"text": "✅ Freischalten", "callback_data": f"ok:{app['user_id']}:{app['chat_id']}"},
            {"text": "❌ Ablehnen", "callback_data": f"no:{app['user_id']}:{app['chat_id']}"},
        ]]}
        sent = self.send(int(group.admin_chat), app["card"], reply_markup=markup)
        if sent:
            app["admin_msg"] = [sent["chat"]["id"] if "chat" in sent else int(group.admin_chat),
                                sent["message_id"]]
        else:
            log.error("Karte für %s konnte nicht in den Admin-Chat %s gepostet werden",
                      app["user_id"], group.admin_chat)
        if auto:
            self.finish(app, approve=True, by="automatisch (eigene Liste)")

    # ---------- Entscheidung ----------

    def on_callback(self, cq: dict) -> None:
        def answer(text: str, alert: bool = False):
            try:
                self.api.call("answerCallbackQuery", callback_query_id=cq["id"], text=text,
                              show_alert=alert)
            except (TelegramError, OSError) as e:
                log.debug("answerCallbackQuery: %s", e)

        m = re.fullmatch(r"(ok|no):(\d+):(-?\d+)", cq.get("data") or "")
        msg = cq.get("message") or {}
        if not m:
            return answer("Unbekannter Knopf.")
        app = self.store.apps.get(f"{m.group(2)}:{m.group(3)}")
        if not app or app["state"] != "review":
            return answer("Diese Anfrage ist schon erledigt.", True)
        group = self.group_by_key(app["group"])
        if str(msg.get("chat", {}).get("id")) != group.admin_chat:
            return answer("Das geht nur in der Admin-Gruppe.", True)
        admin = cq["from"]
        by = "@" + admin["username"] if admin.get("username") else (
            f"@{admin.get('first_name', '?')} ({admin['id']})")
        error = self.finish(app, approve=m.group(1) == "ok", by=by)
        self.store.save()
        answer(error or ("Freigeschaltet." if m.group(1) == "ok" else "Abgelehnt."), bool(error))

    def finish(self, app: dict, approve: bool, by: str, notify: bool = True,
               call_api: bool = True) -> str:
        """Schließt eine Anfrage ab. Gibt einen Fehlertext zurück, wenn Telegram
        die Entscheidung nicht angenommen hat (die Anfrage bleibt dann offen)."""
        group = self.group_by_key(app["group"])
        outcome = "✅ Freigeschaltet" if approve else "❌ Abgelehnt"
        if call_api:
            try:
                self.api.call("approveChatJoinRequest" if approve else "declineChatJoinRequest",
                              chat_id=app["chat_id"], user_id=app["user_id"])
            except TelegramError as e:
                if "USER_ALREADY_PARTICIPANT" in e.description:
                    outcome, approve, notify = "ℹ️ War bereits Mitglied", True, False
                elif "HIDE_REQUESTER_MISSING" in e.description:
                    outcome = "ℹ️ Anfrage existiert nicht mehr (zurückgezogen oder schon bearbeitet)"
                    approve, notify = False, False
                else:
                    log.error("Entscheidung für %s in %s fehlgeschlagen: %s",
                              app["user_id"], app["chat_id"], e)
                    return f"Telegram meldet: {e.description}"
            except OSError as e:
                return f"Telegram nicht erreichbar: {e}"

        if app.get("admin_msg") and app.get("card"):
            try:
                self.api.call("editMessageText", chat_id=app["admin_msg"][0],
                              message_id=app["admin_msg"][1], parse_mode="HTML",
                              text=f"{app['card']}\n\n<b>{outcome}</b> · {esc(by)} · {self.stamp()}",
                              link_preview_options={"is_disabled": True})
            except (TelegramError, OSError) as e:
                log.warning("Admin-Karte nicht änderbar: %s", e)

        if notify:
            if approve:
                text = f"✅ Du bist für <b>{esc(group.name)}</b> freigeschaltet. Willkommen!"
                if group.welcome:
                    text += "\n\n" + esc(group.welcome)
            else:
                text = (f"Deine Beitrittsanfrage für <b>{esc(group.name)}</b> wurde leider "
                        f"nicht angenommen.")
            self.send(app["user_chat_id"], text)

        hist = self.store.history.setdefault(str(app["chat_id"]), [])
        hist.append({"user_id": app["user_id"], "call": app["answers"].get("rufzeichen", ""),
                     "decision": "approved" if approve else "declined", "by": by,
                     "when": self.stamp()})
        del hist[:-HISTORY_MAX]
        self.store.apps.pop(self.app_key(app["user_id"], app["chat_id"]), None)
        return ""

    def on_chat_member(self, cm: dict) -> None:
        """Ein Admin hat direkt in Telegram entschieden, am Bot vorbei."""
        member = cm.get("new_chat_member") or {}
        user = member.get("user") or {}
        app = self.store.apps.get(self.app_key(user.get("id"), cm["chat"]["id"]))
        if not app:
            return
        status = member.get("status")
        actor = cm.get("from") or {}
        by = "@" + actor["username"] if actor.get("username") else str(actor.get("id", "?"))
        if status in ("member", "administrator", "creator", "restricted"):
            self.finish(app, approve=True, by=f"{by} direkt in Telegram", call_api=False)
        elif status == "kicked":
            self.finish(app, approve=False, by=f"{by} direkt in Telegram (gesperrt)",
                        call_api=False, notify=False)
        else:
            return
        self.start_next(user["id"])
        self.store.save()

    # ---------- Befehle in Gruppen ----------

    def on_group_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        cmd, _, target = text.split()[0].partition("@")
        if target and self.username and target.lower() != self.username.lower():
            return
        chat_id = msg["chat"]["id"]
        cmd = cmd.lower()
        if cmd == "/id":
            self.send(chat_id, f"Chat-ID: <code>{chat_id}</code>")
            return
        mine = [g for g in self.groups if g.admin_chat == str(chat_id)]
        if not mine:
            return
        if cmd == "/offen":
            keys = {g.key for g in mine}
            apps = sorted((a for a in self.store.apps.values() if a["group"] in keys),
                          key=lambda a: a["created"])
            if not apps:
                self.send(chat_id, "Keine offenen Anfragen.")
                return
            state = {"asking": "beantwortet gerade die Fragen", "queued": "wartet",
                     "review": "wartet auf eure Entscheidung"}
            lines = []
            for a in apps:
                g = self.group_by_key(a["group"])
                lines.append(f"• {esc(a['tg_name'])} ({esc(a['answers'].get('rufzeichen') or '?')})"
                             f" → {esc(g.name)}: {state.get(a['state'], a['state'])}")
            self.send(chat_id, "<b>Offene Anfragen</b>\n" + "\n".join(lines))
        elif cmd == "/status":
            lines = ["<b>Gruppen</b>"] + [f"• {esc(g.name)} ({esc(g.chat)})"
                                          + (", automatische Freigabe" if g.auto_approve else "")
                                          for g in mine]
            lines.append("\n<b>Listen</b>")
            lists = self.checker.lists() + [g.calls for g in mine if g.calls]
            for lst in lists:
                age = (datetime.fromtimestamp(lst.loaded_at).strftime("%d.%m.%Y %H:%M")
                       if lst.loaded_at else "nie geladen")
                lines.append(f"• {esc(lst.label)}: {len(lst.calls)} Rufzeichen, Stand {age}"
                             + (f" ⚠️ {esc(lst.error)}" if lst.error else ""))
            lines.append("• RadioID: " + ("Einzelabfrage" if self.checker.radioid_url else "aus"))
            self.send(chat_id, "\n".join(lines))

    # ---------- Zeitsteuerung ----------

    def tick(self) -> None:
        now = self.now()
        changed = False
        for app in list(self.store.apps.values()):
            if app["state"] in ("asking", "queued") and now - app["created"] > self.timeout:
                group = self.group_by_key(app["group"])
                self.finish(app, approve=False, by="Zeitablauf", notify=False)
                self.send(app["user_chat_id"],
                          f"Deine Beitrittsanfrage für <b>{esc(group.name if group else '?')}</b> "
                          f"wurde geschlossen, weil die Fragen nicht beantwortet wurden. Du kannst "
                          f"jederzeit eine neue Anfrage stellen.")
                self.start_next(app["user_id"])
                changed = True
        if changed:
            self.store.save()
        self.checker.update()
        for g in self.groups:
            if g.calls:
                g.calls.update()

    def startup_check(self) -> None:
        me = self.api.call("getMe")
        self.username = me.get("username", "")
        log.info("Angemeldet als @%s", self.username)
        for g in self.groups:
            try:
                chat = self.api.call("getChat", chat_id=g.chat if g.chat.startswith("@") else int(g.chat))
                g.chat_id = chat["id"]
                member = self.api.call("getChatMember", chat_id=g.chat_id, user_id=me["id"])
                if member.get("status") != "administrator" or not member.get("can_invite_users"):
                    log.warning("%s: Bot ist dort kein Admin mit dem Recht 'Nutzer einladen', "
                                "Anfragen kommen so nicht an", g.name)
                if not chat.get("join_by_request") and chat.get("username"):
                    log.warning("%s: 'Neue Mitglieder genehmigen' ist nicht eingeschaltet", g.name)
            except TelegramError as e:
                log.warning("%s (%s) nicht erreichbar: %s", g.name, g.chat, e)


# ======================= Start =======================

def load_config(path: Optional[str]) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as fh:
            cfg.read_file(fh)
    token = os.environ.get("JOINBOT_TOKEN", "").strip()
    if token:
        cfg.set("telegram", "token", token)
    return cfg


def build(cfg: configparser.ConfigParser, api, fetch=http_get) -> JoinBot:
    refresh = cfg.getint("check", "refresh")
    cache_dir = cfg.get("check", "cache_dir")

    def make(label: str, option: str) -> Optional[CallList]:
        src = cfg.get("check", option).strip()
        if not src:
            return None
        cache = os.path.join(cache_dir, f"{option}.txt") if cache_dir else ""
        return CallList(label, src, refresh, cache, fetch=fetch)

    checker = Checker(make("Eigene Liste", "list"), make("BNetzA", "bnetza"),
                      cfg.get("check", "radioid"), fetch=fetch)
    return JoinBot(cfg, api, Store(cfg.get("telegram", "state_file")), checker,
                   load_groups(cfg, fetch))


def main(argv: List[str]) -> int:
    logging.basicConfig(level=os.environ.get("JOINBOT_LOGLEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(argv[1] if len(argv) > 1 else None)
        if not cfg.get("telegram", "token"):
            raise ValueError("kein Token (JOINBOT_TOKEN oder [telegram] token)")
        bot = build(cfg, TelegramApi(cfg.get("telegram", "token")))
    except (OSError, ValueError, configparser.Error) as e:
        log.error("Konfiguration: %s", e)
        return 2

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    try:
        bot.startup_check()
    except (TelegramError, OSError) as e:
        log.error("Telegram: %s", e)
        return 1
    bot.tick()

    offset = None
    while running:
        try:
            updates = bot.api.call("getUpdates", _timeout=40, timeout=25, offset=offset,
                                   allowed_updates=ALLOWED_UPDATES)
        except (TelegramError, OSError) as e:
            if running:
                log.warning("getUpdates: %s", e)
                time.sleep(5)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            try:
                bot.handle_update(upd)
            except Exception:                       # ein kaputtes Update darf den Bot nicht stoppen
                log.exception("Fehler bei Update %s", upd.get("update_id"))
        try:
            bot.tick()
        except Exception:
            log.exception("Fehler im Zeitlauf")
    bot.store.save()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
