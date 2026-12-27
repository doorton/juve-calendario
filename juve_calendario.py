#!/usr/bin/env python3
"""
Calendario Juve: scarica le partite, genera public/juve.ics e avvisa su Telegram
quando esce un orario nuovo, una partita viene spostata o cancellata.

Solo libreria standard di Python: niente da installare.

Variabili d'ambiente (in GitHub vanno messe in Settings > Secrets and variables > Actions):
  TELEGRAM_TOKEN    token del bot (da @BotFather)          [segreto]
  TELEGRAM_CHAT_ID  il tuo chat id                         [segreto]
  SOURCE_URL        feed .ics di partenza (facoltativo)
  AVVISO_MINUTI     minuti di preavviso sull'iPhone (facoltativo, default 60)
"""

import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ROMA = ZoneInfo("Europe/Rome")
UTC = dt.timezone.utc

SOURCE_URL = (os.environ.get("SOURCE_URL", "").strip()
              or "https://matchcalendar.football/team/juventus/juventus.ics?src=team")
AVVISO_MINUTI = int(os.environ.get("AVVISO_MINUTI", "60") or 60)
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

QUI = os.path.dirname(os.path.abspath(__file__))
STATO = os.path.join(QUI, "data", "stato.json")
USCITA = os.path.join(QUI, "public", "juve.ics")

GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MESI = ["gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"]

ICONE = {
    "serie a": "🅰️",
    "europa league": "🇪🇺",
    "champions": "🇪🇺",
    "conference": "🇪🇺",
    "coppa italia": "🏆",
    "supercoppa": "🏆",
    "friendly": "🤝",
    "amichevol": "🤝",
}


# ---------------------------------------------------------------- lettura ics

def scarica(url):
    req = urllib.request.Request(url, headers={"User-Agent": "juve-calendario/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def unfold(testo):
    # Nel formato ics le righe lunghe continuano sulla riga dopo con uno spazio davanti
    return re.sub(r"\r?\n[ \t]", "", testo).splitlines()


def unescape(v):
    return (v.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",")
             .replace("\\;", ";").replace("\\\\", "\\"))


def leggi_data(valore, parametri):
    """Ritorna (datetime UTC, ha_orario)."""
    valore = valore.strip()
    if "VALUE=DATE" in parametri and "DATE-TIME" not in parametri or re.fullmatch(r"\d{8}", valore):
        d = dt.datetime.strptime(valore[:8], "%Y%m%d")
        return d.replace(hour=12, tzinfo=ROMA).astimezone(UTC), False
    if valore.endswith("Z"):
        return dt.datetime.strptime(valore, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC), True
    tz = ROMA
    m = re.search(r"TZID=([^;:]+)", parametri)
    if m:
        try:
            tz = ZoneInfo(m.group(1))
        except Exception:
            pass
    d = dt.datetime.strptime(valore[:15], "%Y%m%dT%H%M%S")
    return d.replace(tzinfo=tz).astimezone(UTC), True


def leggi_eventi(testo):
    eventi, cur, in_allarme = [], None, False
    for riga in unfold(testo):
        if riga == "BEGIN:VEVENT":
            cur = {}
        elif riga == "END:VEVENT":
            if cur is not None and "start" in cur:
                eventi.append(cur)
            cur = None
        elif riga == "BEGIN:VALARM":
            in_allarme = True   # gli avvisi del feed hanno una DESCRIPTION loro: la ignoro
        elif riga == "END:VALARM":
            in_allarme = False
        elif cur is not None and not in_allarme and ":" in riga:
            testa, valore = riga.split(":", 1)
            nome, _, parametri = testa.partition(";")
            nome = nome.upper()
            if nome == "DTSTART":
                cur["start"], cur["con_orario"] = leggi_data(valore, parametri)
            elif nome in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION", "STATUS", "CATEGORIES", "URL"):
                cur[nome.lower()] = unescape(valore.strip())
    return eventi


# ---------------------------------------------------------------- pulizia dati

def competizione(ev):
    pezzi = " ".join([ev.get("categories", ""), ev.get("description", ""), ev.get("summary", "")])
    basso = pezzi.lower()
    for chiave, nome in [
        ("champions league", "Champions League"),
        ("europa league", "Europa League"),
        ("conference league", "Conference League"),
        ("supercoppa", "Supercoppa"),
        ("supercup", "Supercoppa"),
        ("coppa italia", "Coppa Italia"),
        ("serie a", "Serie A"),
        ("friendly", "Amichevole"),
        ("amichevol", "Amichevole"),
    ]:
        if chiave in basso:
            return nome
    return ""


def partita(summary):
    """Da 'AZ Alkmaar vs Juventus (UEFA Europa League)' a 'AZ Alkmaar - Juventus'.
    Toglie anche eventuali risultati, che cambiano e non servono nel titolo."""
    s = re.sub(r"[⚽🏆]", "", summary)
    s = re.sub(r"\s*[\(\[].*?[\)\]]\s*", " ", s)        # (Serie A), [FT] ...
    s = re.sub(r"^\s*[^:]{2,40}:\s+(?=.+ (vs|v|-) )", "", s)  # "Serie A: " davanti
    s = re.sub(r"\s+\d+\s*[-:–]\s*\d+\s+", " - ", s)    # "Juventus 2-0 Napoli"
    s = re.sub(r"\s+(vs\.?|v)\s+", " - ", s, flags=re.I)
    s = re.sub(r"\s*[\u2013\u2014]\s*", " - ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -")
    s = s.replace("AS Roma", "Roma").replace("AC Milan", "Milan").replace("Internazionale", "Inter")
    return s or summary.strip()


def risultato(summary):
    m = re.search(r"\b(\d+)\s*[-:–]\s*(\d+)\b", summary)
    return f"{m.group(1)}-{m.group(2)}" if m else ""


def dettaglio(ev):
    """Prima riga della descrizione del feed, tradotta: 'Serie A - Round 17' -> 'Giornata 17'."""
    riga = ev.get("description", "").split("\n")[0]
    m = re.search(r"Round (\d+)$", riga)
    if m:
        return f"Giornata {m.group(1)}"
    m = re.search(r"League Stage - (\d+)$", riga)
    if m:
        return f"Fase campionato, giornata {m.group(1)}"
    for en, it in [("Round of 32", "Sedicesimi"), ("Round of 16", "Ottavi"),
                   ("Quarter-final", "Quarti"), ("Semi-final", "Semifinale"),
                   ("Final", "Finale"), ("Play-off", "Playoff")]:
        if en.lower() in riga.lower():
            return it
    return ""


def chiave(ev):
    if ev.get("uid"):
        return ev["uid"]
    base = partita(ev.get("summary", "")) + ev["start"].strftime("%Y%m")
    return hashlib.sha1(base.encode()).hexdigest()


def quando(iso, con_orario=True):
    d = dt.datetime.fromisoformat(iso).astimezone(ROMA)
    testo = f"{GIORNI[d.weekday()]} {d.day} {MESI[d.month - 1]}"
    return f"{testo} ore {d:%H:%M}" if con_orario else f"{testo} (orario da definire)"


# ---------------------------------------------------------------- scrittura ics

def escape(v):
    return v.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def piega(riga):
    b = riga.encode("utf-8")
    if len(b) <= 74:
        return riga
    out, cur = [], ""
    for ch in riga:
        if len((cur + ch).encode("utf-8")) > 73:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def genera_ics(partite):
    ora = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    righe = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//juve-calendario//IT",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Juventus",
        "X-WR-TIMEZONE:Europe/Rome",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    for p in sorted(partite, key=lambda x: x["start"]):
        inizio = dt.datetime.fromisoformat(p["start"]).astimezone(UTC)
        comp = p["competizione"]
        icona = next((v for k, v in ICONE.items() if k in comp.lower()), "⚽")
        titolo = f"{icona} {p['partita']}"
        if p.get("risultato"):
            titolo += f" ({p['risultato']})"
        note = [" - ".join(x for x in (comp, p.get("dettaglio", "")) if x)] if comp else []
        if not p["con_orario"]:
            note.append("Orario non ancora ufficiale")
        uid = hashlib.sha1(p["id"].encode()).hexdigest() + "@juve-calendario"
        righe += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{ora}"]
        if p["con_orario"]:
            fine = inizio + dt.timedelta(hours=2)
            righe += [f"DTSTART:{inizio:%Y%m%dT%H%M%SZ}", f"DTEND:{fine:%Y%m%dT%H%M%SZ}"]
        else:
            giorno = inizio.astimezone(ROMA).date()
            righe += [f"DTSTART;VALUE=DATE:{giorno:%Y%m%d}",
                      f"DTEND;VALUE=DATE:{giorno + dt.timedelta(days=1):%Y%m%d}"]
        righe.append(f"SUMMARY:{escape(titolo)}")
        if note:
            righe.append(f"DESCRIPTION:{escape(chr(10).join(note))}")
        if p.get("luogo"):
            righe.append(f"LOCATION:{escape(p['luogo'])}")
        if p["con_orario"] and AVVISO_MINUTI > 0 and not p.get("risultato"):
            righe += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{escape(titolo)}",
                      f"TRIGGER:-PT{AVVISO_MINUTI}M", "END:VALARM"]
        righe.append("END:VEVENT")
    righe.append("END:VCALENDAR")
    return "\r\n".join(piega(r) for r in righe) + "\r\n"


# ---------------------------------------------------------------- telegram

def telegram(testo):
    if not (TOKEN and CHAT_ID):
        print("[telegram non configurato]\n" + testo)
        return
    dati = urllib.parse.urlencode({
        "chat_id": CHAT_ID, "text": testo, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        with urllib.request.urlopen(url, data=dati, timeout=20) as r:
            r.read()
    except Exception as e:
        print(f"Errore Telegram: {e}", file=sys.stderr)


# ---------------------------------------------------------------- main

def main():
    try:
        eventi = leggi_eventi(scarica(SOURCE_URL))
    except Exception as e:
        print(f"Non riesco a scaricare il calendario: {e}", file=sys.stderr)
        sys.exit(1)
    if not eventi:
        print("Il feed non contiene partite: non tocco niente.", file=sys.stderr)
        sys.exit(1)

    ora = dt.datetime.now(UTC)
    partite = {}
    for ev in eventi:
        if ev.get("status", "").upper() == "CANCELLED":
            continue
        k = chiave(ev)
        partite[k] = {
            "id": k,
            "partita": partita(ev.get("summary", "")),
            "risultato": risultato(ev.get("summary", "")) if ev["start"] < ora else "",
            "competizione": competizione(ev),
            "dettaglio": dettaglio(ev),
            "start": ev["start"].isoformat(),
            "con_orario": ev["con_orario"],
            "luogo": ev.get("location", ""),
        }

    try:
        with open(STATO, encoding="utf-8") as f:
            stato = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        stato = {}
    vecchie = stato.get("partite", {})
    avvisati = stato.get("promemoria_inviati", [])

    messaggi = []
    if not vecchie:
        future = sorted((p for p in partite.values()
                         if dt.datetime.fromisoformat(p["start"]) > ora), key=lambda p: p["start"])
        righe = [f"• {p['partita']}, {quando(p['start'], p['con_orario'])}" for p in future[:5]]
        messaggi.append("✅ <b>Calendario Juve attivo</b>\n"
                        f"{len(future)} partite in programma. Le prossime:\n" + "\n".join(righe))
    else:
        for k, p in partite.items():
            inizio = dt.datetime.fromisoformat(p["start"])
            if inizio < ora - dt.timedelta(hours=3):
                continue  # partite già giocate: non interessa
            v = vecchie.get(k)
            if v is None:
                messaggi.append(f"🆕 <b>{p['partita']}</b>\n{p['competizione']}, "
                                f"{quando(p['start'], p['con_orario'])}")
            elif v["start"] != p["start"] or v["con_orario"] != p["con_orario"]:
                if not v["con_orario"] and p["con_orario"] and v["start"][:10] == p["start"][:10]:
                    messaggi.append(f"🕒 <b>Ufficiale l'orario di {p['partita']}</b>\n"
                                    f"{quando(p['start'])}")
                else:
                    messaggi.append(f"🔁 <b>{p['partita']} spostata</b>\n"
                                    f"prima: {quando(v['start'], v['con_orario'])}\n"
                                    f"ora: {quando(p['start'], p['con_orario'])}")
        for k, v in vecchie.items():
            if k not in partite and dt.datetime.fromisoformat(v["start"]) > ora:
                messaggi.append(f"❌ <b>{v['partita']}</b> ({quando(v['start'], v['con_orario'])}) "
                                "non c'è più nel calendario. Rinviata o cancellata?")

    # Promemoria la mattina della partita (dalle 9 in poi, una volta sola)
    oggi_roma = ora.astimezone(ROMA)
    if oggi_roma.hour >= 9:
        for p in partite.values():
            d = dt.datetime.fromisoformat(p["start"]).astimezone(ROMA)
            if d.date() == oggi_roma.date() and d > oggi_roma and p["id"] not in avvisati:
                orario = f"alle {d:%H:%M}" if p["con_orario"] else "(orario da definire)"
                messaggi.append(f"⚽ <b>Oggi gioca la Juve</b>\n{p['partita']} {orario}"
                                + (f", {p['competizione']}" if p["competizione"] else ""))
                avvisati.append(p["id"])

    for m in messaggi:
        telegram(m)

    os.makedirs(os.path.dirname(USCITA), exist_ok=True)
    with open(USCITA, "w", encoding="utf-8", newline="") as f:
        f.write(genera_ics(list(partite.values())))

    os.makedirs(os.path.dirname(STATO), exist_ok=True)
    with open(STATO, "w", encoding="utf-8") as f:
        json.dump({"partite": partite,
                   "promemoria_inviati": avvisati[-50:]}, f, ensure_ascii=False, indent=1)

    print(f"OK: {len(partite)} partite, {len(messaggi)} messaggi inviati.")


if __name__ == "__main__":
    main()
