#!/usr/bin/env python3
"""Akquise-Betrieb: priorisierte Briefwellen aus dem Leadbestand, versandfertige Briefe, Nachfasskadenz, Rücklauf.

Ergänzt Vertriebs- und Paket-Agenten um den operativen Sprint: statt eines Erwartungswerts je Brief zählt hier vor allem
die Aktualität des Kaufsignals (offene Bürostelle mit Telefonbezug), die mit jedem Tag verfällt.

    python infrastruktur/akquise.py plan [--heute JJJJ-MM-TT] [--absender absender.toml] [--out DIR]
        → Akquiseplan_<Datum>.xlsx (Prioliste, Wellen, Kadenz, Freigabe), Erstbriefe je Lead (HTML/PDF) und je Welle
          eine Druckdatei (alle Briefe einer Welle in einer PDF).
    python infrastruktur/akquise.py einlesen <Akquiseplan_….xlsx>
        → Versanddatum und Reaktionen aus dem Bogen in pipeline.db (Kadenz, Sperren, Rückkopplung der Vertriebs-Agenten).
    python infrastruktur/akquise.py nachfass [--heute …]
        → Nachfassbriefe für alle Leads, deren Erstbrief versandt ist und deren Nachfasstermin fällig ist.

Rechtsrahmen: Erst- und Nachfasskontakt ausschließlich per Brief (§ 7 Abs. 1 UWG); kein angekündigter Anruf, Telefon erst
nach Rückmeldung bzw. dokumentierter Einwilligung (Antwortbogen). Widerspruch sperrt dauerhaft (Art. 21 DSGVO).
Versandt wird nichts automatisch: Druck und Einwurf erfolgen erst nach Freigabe im Bogen.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import build  # noqa: E402
from kundenpaket import bedarf as bedarf_agent  # noqa: E402
from kundenpaket import leads as lead_agent  # noqa: E402
from kundenpaket.dokumente import anbieterdaten, datum_lang, preise  # noqa: E402
from vertrieb.erfassung import lead_id as vertrieb_lead_id, telefon_norm  # noqa: E402

BASIS = Path(__file__).resolve().parent
VORLAGEN = BASIS / "kundenpaket" / "vorlagen" / "akquise"
PROJEKT = Path("/mnt/project-files")
GESAMTLISTE = PROJEKT / "leads" / "wellen" / "Gesamtliste_Wellen.xlsx"
PIPELINE = PROJEKT / "leads" / "vertrieb" / "pipeline.db"
AUSGABE = PROJEKT / "akquise"
_e = html.escape

# Ferienfenster des Handwerks: Briefe, die hier zugehen, gehen unter. Nachfassbriefe werden ans Ende verschoben.
FERIEN = [(dt.date(2026, 12, 19), dt.date(2027, 1, 6))]
NACHFASS_TAGE = 14
KADENZENDE_TAGE = 14
WIEDERVORLAGE_TAGE = 90
WELLE_2_GROESSE = 25
WELLE_FOLGE_GROESSE = 25
HALBWERTSZEIT_TAGE = 21          # Verfall des Stellenanzeigen-Signals (Annahme bis zum ersten Rücklauf)
B2B = re.compile(r"überwiegend gewerblich|B2B|Objektgeschäft|Objekt/öffentliche|überwiegend Objekt", re.I)
TELEFON = re.compile(r"telefon|anruf|zentrale|empfang|kundenannahme|serviceannahme|auftragsannahme", re.I)
GRUNDPUNKTE = [
    ("Parallel und nach Feierabend:", "Auch wenn zwei Kunden gleichzeitig anrufen oder das Büro geschlossen ist, geht kein Anruf verloren; "
     "dringende Fälle leitet der Assistent nach Ihren Regeln an Sie weiter."),
    ("Alles an einem Ort:", "Jedes Anliegen kommt mit Name, Rückrufnummer und Anliegen strukturiert bei Ihnen an – keine Zettel, "
     "keine Mailbox zum Abhören."),
]
FERIEN_LEAD = re.compile(r"Betriebsferien\s+(?:ab\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})?", re.I)


# ----------------------------------------------------------------------------------------------- Priorisierung

def _int(text: str, standard: int | None = None) -> int | None:
    try:
        return int(float(str(text).replace(",", ".")))
    except (TypeError, ValueError):
        return standard


def wellendatum(welle: str) -> dt.date | None:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", welle or "")
    return dt.date(*map(int, m.groups())) if m else None


def signalalter(lead: lead_agent.Lead, heute: dt.date) -> int | None:
    """Alter der Stellenanzeige heute: Alter bei Erfassung + Tage seit der Welle."""
    alter = _int(lead.alter)
    if alter is None or alter >= 999:
        return None
    erfasst = wellendatum(lead.welle)
    return alter + ((heute - erfasst).days if erfasst else 0)


def ferienbeginn(lead: lead_agent.Lead, heute: dt.date) -> dt.date | None:
    m = FERIEN_LEAD.search(lead.befund or "")
    if not m:
        return None
    tag, monat, jahr = int(m.group(1)), int(m.group(2)), int(m.group(3) or heute.year)
    try:
        d = dt.date(jahr, monat, tag)
    except ValueError:
        return None
    return d if d >= heute else None


def prioritaet(lead: lead_agent.Lead, heute: dt.date) -> tuple[float, dict]:
    score = (_int(lead.score, 50) or 50) / 100
    alter = signalalter(lead, heute)
    frische = math.exp(-math.log(2) * alter / HALBWERTSZEIT_TAGE) if alter is not None else 0.15
    fit = 0.85 if B2B.search(lead.befund or "") else 1.0
    tel = 1.15 if TELEFON.search(f"{lead.stelle} {lead.befund}") else 1.0
    wert = 100 * score * (0.4 + 0.6 * frische) * fit * tel
    return round(wert, 1), {"alter": alter, "frische": round(frische, 2), "fit": fit, "telefonbezug": tel > 1}


def versandfaehig(lead: lead_agent.Lead) -> str:
    if not lead.strasse or not lead.plz or not lead.ort:
        return "Anschrift unvollständig"
    if lead.status != "verifiziert":
        return f"Status {lead.status or 'leer'}"
    return ""


def sperren_laden(pfad: Path) -> tuple[set[str], set[str], dict[str, list[tuple[str, str]]]]:
    """Sperrliste (Lead-IDs, Rufnummern) und Ereignisse aus pipeline.db; fehlt die DB, ist nichts gesperrt."""
    if not pfad.exists():
        return set(), set(), {}
    db = sqlite3.connect(f"file:{pfad}?mode=ro", uri=True)
    ids, tels = set(), set()
    for schluessel, lid in db.execute("SELECT schluessel, lead_id FROM sperrliste"):
        (tels.add(schluessel[2:]) if schluessel.startswith("t:") else ids.add(lid))
    ereignisse: dict[str, list[tuple[str, str]]] = {}
    for lid, typ, datum in db.execute("SELECT lead_id, typ, datum FROM ereignisse ORDER BY datum"):
        ereignisse.setdefault(lid, []).append((typ, datum))
    db.close()
    return ids, tels, ereignisse


# ----------------------------------------------------------------------------------------------- Kalender

def werktag(d: dt.date) -> dt.date:
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def ausserhalb_ferien(d: dt.date) -> dt.date:
    for von, bis in FERIEN:
        if von <= d <= bis:
            d = bis + dt.timedelta(days=1)
    return werktag(d)


def zugang(einwurf: dt.date) -> dt.date:
    """Regellaufzeit Deutsche Post: E+1 bis E+2 Werktage; konservativ E+2."""
    d = einwurf
    for _ in range(2):
        d = werktag(d + dt.timedelta(days=1))
    return d


def kadenz(einwurf: dt.date) -> dict[str, dt.date]:
    nachfass = ausserhalb_ferien(einwurf + dt.timedelta(days=NACHFASS_TAGE))
    ende = nachfass + dt.timedelta(days=KADENZENDE_TAGE)
    return {"einwurf": einwurf, "zugang": zugang(einwurf), "nachfass": nachfass, "ende": ende,
            "wiedervorlage": ende + dt.timedelta(days=WIEDERVORLAGE_TAGE)}


# ----------------------------------------------------------------------------------------------- Briefe

def firma_kurz(firma: str) -> str:
    """Anschriftsfähiger Firmenname ohne Klammerzusätze; „Inh. …“ bleibt."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", firma).strip()


def ort_kurz(ort: str) -> str:
    return re.split(r"\s*[(;]", ort)[0].strip()


def person(lead: lead_agent.Lead) -> str:
    erste = re.sub(r"\s*\(.*?\)", "", re.split(r",|;| und | / ", lead.entscheider or "")[0]).strip()
    erste = re.sub(r"\b(Dipl\.-[A-Za-zäöü.]+|Inh\.|Inhaber(in)?|GF|Geschäftsführer(in)?)\s*", "", erste).strip()
    return erste if len(erste.split()) >= 2 else ""


def stellentitel(lead: lead_agent.Lead) -> str:
    t = re.split(r"\s+[–-]\s+|:|;|!|\s+bei\s+|\s+für unser|,", lead.stelle or "")[0]
    t = re.split(r"\s*\|\s*|\s+gerne\s+", t)[0]
    t = re.sub(r"\s*\([^)]*\)|\s*\([^)]*$", "", t)
    t = re.sub(r"^.*\bsucht\s+", "", t)
    t = re.sub(r"\s+((in|im)\s+)?(Vollzeit|Teilzeit|Voll-)\b.*$", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" .")
    return t[:80]


def _teil(name: str) -> str:
    return (VORLAGEN / f"_{name}.html").read_text(encoding="utf-8")


def _rahmen(vorlage: str, daten: dict[str, str]) -> str:
    """Bausteine einsetzen, dann Stammdaten ({{…}}); die Lead-Platzhalter [[…]] bleiben für _lead()."""
    for teil in ("stil", "kopf", "anschrift", "datenschutz", "antwort"):
        vorlage = vorlage.replace(f"[[{teil}]]", _teil(teil))
    vorlage = vorlage.replace("[[kopf]]", _teil("kopf"))   # Kopf im Antwortbogen
    offen: set[str] = set()
    return build.rendern(vorlage, daten, offen, set())


def _lead(vorlage: str, werte: dict[str, str]) -> str:
    return re.sub(r"\[\[([a-z_]+)\]\]", lambda m: werte.get(m.group(1), m.group(0)), vorlage)


def briefwerte(lead: lead_agent.Lead, zeichen: str, heute: dt.date, datum_erstbrief: dt.date | None = None) -> dict[str, str]:
    bedarf = bedarf_agent.analysieren(lead)
    module = [m for m in bedarf.module if m.code != "P9"]     # Rechtsrisiko der fremden Website nur im Gespräch, nie im Brief
    brief_module = sorted([m for m in module if m.beobachtung], key=lambda m: bedarf_agent.PRIORITAET.index(m.code)
                          if m.code in bedarf_agent.PRIORITAET else 99)[:3]
    punkte = [(("Telefon und Büro:" if m.code == "P8" and lead.stelle else m.beobachtung), m.loesung) for m in brief_module]
    for zusatz in GRUNDPUNKTE:
        if len(punkte) >= 3:
            break
        punkte.append(zusatz)
    p = preise().get("pilot", {})
    name = person(lead)
    kurz = firma_kurz(lead.firma)
    stelle = stellentitel(lead)
    if stelle:
        betreff = f"Ihre Stellenanzeige „{stelle}“: Anrufe abgedeckt, bis die Stelle besetzt ist"
        einstieg = ("Bis eine Bürostelle im Handwerk besetzt ist, vergehen erfahrungsgemäß "
                    "Wochen bis Monate – das Telefon klingelt in dieser Zeit weiter, oft genau dann, wenn niemand abnehmen kann.")
    else:
        betreff = f"Für {kurz}: kein Anruf und keine Anfrage geht mehr verloren"
        einstieg = "Viele Anfragen kommen im Handwerk per Telefon – oft genau dann, wenn alle beim Kunden oder auf der Baustelle sind."
    if datum_erstbrief:
        betreff = f"Nachtrag zu meinem Schreiben vom {datum_lang(datum_erstbrief)}: Was ein unbesetztes Telefon kostet"
    frist = ""
    ferien = ferienbeginn(lead, heute)
    if ferien:
        letzter = ferien - dt.timedelta(days=1)
        while letzter.weekday() >= 5:
            letzter -= dt.timedelta(days=1)
        frist = (f"Da Ihr Betrieb ab {datum_lang(ferien)} in den Betriebsferien ist, finden wir gern noch einen Termin bis zum "
                 f"{datum_lang(letzter)} – oder gleich nach Ihrer Rückkehr im Januar.")
    if stelle:
        bezug = f"solange die Stelle „{stelle}“ offen ist."
    else:
        bezug = "auch wenn im Büro gerade niemand abnehmen kann."
    return {
        "firma": _e(kurz), "firma_kurz": _e(kurz), "zu_haenden": f"z. Hd. {_e(name)}<br>" if name else "",
        "strasse": _e(lead.strasse), "plz": _e(lead.plz), "ort": _e(ort_kurz(lead.ort)), "datum": datum_lang(heute), "zeichen": zeichen,
        "anrede": _e(f"Guten Tag {name}," if name else "Sehr geehrte Damen und Herren,"),
        "betreff": _e(betreff), "einstieg": _e(einstieg), "frist": _e(frist), "bezug": _e(bezug),
        "punkte": "".join(f"<li><b>{_e(b)}</b> {_e(lo)}</li>" for b, lo in punkte),
        "tabelle": "".join(f"<tr><td>{_e(m.code)}</td><td>{_e(m.problem)}</td><td>{_e(m.name)}</td><td>{_e(m.loesung)}</td></tr>" for m in module),
        "pilot_wochen": str(p.get("dauer_wochen", 8)), "nachlass_einrichtung": str(p.get("nachlass_einrichtung_prozent", 50)),
        "nachlass_monat": str(p.get("nachlass_monat_prozent", 30)), "preisgarantie": str(p.get("preisgarantie_monate", 12)),
        "quelle": _e((lead.quelle or "öffentliche Stellenanzeige") + (" der Bundesagentur für Arbeit" if lead.quelle == "Jobbörse" else "")),
        "datum_erstbrief": datum_lang(datum_erstbrief) if datum_erstbrief else "",
    }


def _seiten(dokument: str) -> str:
    return dokument[dokument.index("<body>") + 6: dokument.rindex("</body>")]


def briefe_schreiben(art: str, eintraege: list[tuple[lead_agent.Lead, str, dt.date | None]], ziel: Path, daten: dict[str, str],
                     heute: dt.date, pdf: bool) -> tuple[list[Path], Path | None]:
    vorlage = _rahmen((VORLAGEN / f"{art}.html").read_text(encoding="utf-8"), daten)
    ziel.mkdir(parents=True, exist_ok=True)
    dateien, koerper = [], []
    for lead, zeichen, erstbrief in eintraege:
        text = _lead(vorlage, briefwerte(lead, zeichen, heute, erstbrief))
        datei = ziel / f"{zeichen}_{lead.schluessel[:50]}.html"
        datei.write_text(text, encoding="utf-8")
        dateien.append(datei)
        koerper.append(_seiten(text))
        if pdf:
            build.pdf_drucken(datei, datei.with_suffix(".pdf"))
    druck = None
    if eintraege:
        kopf = vorlage[: vorlage.index("<body>") + 6]
        druck = ziel / f"DRUCK_{art}_{ziel.name}.html"
        druck.write_text(kopf + "\n".join(koerper) + "</body></html>", encoding="utf-8")
        if pdf:
            build.pdf_drucken(druck, druck.with_suffix(".pdf"))
    return dateien, druck


# ----------------------------------------------------------------------------------------------- Plan

def absenderdaten(pfad: Path | None) -> dict[str, str]:
    daten = anbieterdaten()
    if pfad and pfad.exists():
        for k, v in build.flach(build.toml_laden(pfad)).items():
            if v:
                daten[k] = v
    return daten


ABSENDER_VORLAGE = """# Absenderangaben für die Akquisebriefe (überschreiben stammdaten.toml, liegen bewusst NICHT im Repository).
# Ausfüllen, speichern, dann: python infrastruktur/akquise.py plan  (oder Claude im Thread Bescheid geben).
# Pflicht für den Versand: bezeichnung, gesellschafter_1, strasse, plz_ort, telefon, email
# (Art. 14 DSGVO verlangt Name und Kontaktdaten des Verantwortlichen im Brief).

[anbieter]
bezeichnung = ""        # bis zur UG-Eintragung z. B. "Jonathan Nachname" oder "Vorname Nachname und Vorname Nachname GbR"
gesellschafter_1 = ""   # Unterzeichner, vollständiger Name
strasse = ""            # ladungsfähige Anschrift, kein Postfach
plz_ort = ""

[kontakt]
telefon = ""            # Nummer, unter der Rückrufe wirklich angenommen werden (Mobil genügt)
email = ""              # möglichst eigene Domain; Freemail geht notfalls
"""

PFLICHT = ["anbieter.bezeichnung", "anbieter.gesellschafter_1", "anbieter.strasse", "anbieter.plz_ort", "kontakt.telefon", "kontakt.email"]


def plan(args) -> int:
    heute = dt.date.fromisoformat(args.heute) if args.heute else dt.date.today()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    absender = Path(args.absender) if args.absender else out / "absender.toml"
    if not absender.exists():
        absender.write_text(ABSENDER_VORLAGE, encoding="utf-8")
    daten = absenderdaten(absender)
    fehlend = [k for k in PFLICHT if not daten.get(k)]

    ids, tels, ereignisse = sperren_laden(Path(args.pipeline))
    leads = lead_agent.laden(Path(args.liste))
    gesehen: set[str] = set()
    zeilen = []
    for le in leads:
        if le.schluessel in gesehen:
            continue
        gesehen.add(le.schluessel)
        lid = vertrieb_lead_id(le.firma, le.plz, le.telefon)
        gesperrt = le.gesperrt or lid in ids or (telefon_norm(le.telefon) in tels if telefon_norm(le.telefon) else False)
        kontakte = [t for t, _ in ereignisse.get(lid, []) if t.startswith("brief")]
        wert, merkmale = prioritaet(le, heute)
        hinderung = "gesperrt" if gesperrt else ("bereits angeschrieben" if kontakte else versandfaehig(le))
        zeilen.append({"lead": le, "id": lid, "prio": wert, "merkmale": merkmale, "hinderung": hinderung,
                       "ferien": ferienbeginn(le, heute)})

    def stufe(z) -> int:
        le, m = z["lead"], z["merkmale"]
        if z["hinderung"]:
            return 9
        if le.akut:
            return 1
        if le.klasse in ("A+", "A") and le.stelle and m["alter"] is not None and m["alter"] <= 45:
            return 2
        if le.klasse in ("A+", "A"):
            return 3
        return 4

    for z in zeilen:
        z["stufe"] = stufe(z)
    # Sortierung: Stufe, dann Fristdruck (Betriebsferien), dann Priorität
    zeilen.sort(key=lambda z: (z["stufe"], z["ferien"] or dt.date.max, -z["prio"]))

    einwurf_1 = werktag(heute)
    einwurf_2 = werktag(einwurf_1 + dt.timedelta(days=1))
    welle2 = [z for z in zeilen if z["stufe"] in (2, 3)][:WELLE_2_GROESSE]   # Stufe 2 zuerst, Rest aus Stufe 3
    for z in zeilen:
        z["welle"], z["einwurf"] = "", None
    for z in zeilen:
        if z["stufe"] == 1:
            z["welle"], z["einwurf"] = "W1 sofort", einwurf_1
    for z in welle2:
        z["welle"], z["einwurf"] = "W2", einwurf_2
    # Folgewellen ab Januar: wöchentlich montags, nach Priorität
    rest = [z for z in zeilen if not z["welle"] and z["stufe"] in (2, 3)]
    start = ausserhalb_ferien(FERIEN[0][1] + dt.timedelta(days=1))
    while start.weekday() != 0:
        start += dt.timedelta(days=1)
    for i, z in enumerate(rest[: WELLE_FOLGE_GROESSE * 8]):
        n = i // WELLE_FOLGE_GROESSE
        z["welle"], z["einwurf"] = f"W{3 + n}", start + dt.timedelta(weeks=n)
    for z in zeilen:
        z["kadenz"] = kadenz(z["einwurf"]) if z["einwurf"] else {}

    # Briefe für W1 und W2
    briefordner = out / heute.isoformat()
    erzeugt = {}
    for welle in ("W1 sofort", "W2"):
        auswahl = [z for z in zeilen if z["welle"] == welle]
        name = "W1" if welle.startswith("W1") else "W2"
        dateien, druck = briefe_schreiben("erstbrief", [(z["lead"], z["id"], None) for z in auswahl], briefordner / name, daten, heute,
                                          pdf=not args.ohne_pdf)
        for z, d in zip(auswahl, dateien):
            z["brief"] = str(d.with_suffix(".pdf") if not args.ohne_pdf else d)
        erzeugt[name] = (len(dateien), druck)

    mappe = out / f"Akquiseplan_{heute.isoformat()}.xlsx"
    bogen_schreiben(mappe, zeilen, heute, fehlend, erzeugt)
    print(json.dumps({"plan": str(mappe), "briefe": {k: [n, str(d) if d else None] for k, (n, d) in erzeugt.items()},
                      "stufen": {s: sum(1 for z in zeilen if z["stufe"] == s) for s in (1, 2, 3, 4, 9)},
                      "absender_offen": fehlend, "absender_datei": str(absender)}, ensure_ascii=False, indent=2))
    return 0


def bogen_schreiben(pfad: Path, zeilen: list[dict], heute: dt.date, fehlend: list[str], erzeugt: dict) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    from vertrieb.speicher import EREIGNISSE

    wb = openpyxl.Workbook()
    fett = Font(bold=True)
    kopf_fill = PatternFill("solid", fgColor="F2F0EC")
    w1_fill = PatternFill("solid", fgColor="F6E6DA")

    ws = wb.active
    ws.title = "Freigabe W1+W2"
    spalten = ["Welle", "Rang", "Zeichen (Lead-ID)", "Freigabe (ja/nein)", "Versandt am", "Reaktion", "Reaktionsdatum", "Notiz",
               "Firma", "Ansprechpartner", "Straße", "PLZ", "Ort", "Telefon", "Gewerk", "Stelle", "Signalalter (T)", "Priorität",
               "Einwurf (Plan)", "Zugang (erw.)", "Nachfassbrief", "Kadenzende", "Frist/Besonderheit", "Brief (PDF)", "Quell-URL"]
    ws.append(spalten)
    rang = 0
    for z in zeilen:
        if z["welle"] not in ("W1 sofort", "W2"):
            continue
        rang += 1
        le, k = z["lead"], z["kadenz"]
        besonder = []
        if z["ferien"]:
            besonder.append(f"Betriebsferien ab {z['ferien']:%d.%m.} – Zugang vorher sicherstellen")
        if B2B.search(le.befund or ""):
            besonder.append("Kundschaft B2B-lastig")
        if not person(le):
            besonder.append("ohne Ansprechpartner")
        ws.append([z["welle"], rang, z["id"], "", "", "", "", "", firma_kurz(le.firma), person(le), le.strasse, le.plz, ort_kurz(le.ort), le.telefon,
                   le.gewerk[:60], stellentitel(le), z["merkmale"]["alter"], z["prio"], k["einwurf"], k["zugang"], k["nachfass"], k["ende"],
                   "; ".join(besonder), z.get("brief", ""), le.quell_url])
        if z["welle"].startswith("W1"):
            for c in ws[ws.max_row]:
                c.fill = w1_fill
    dv_ja = DataValidation(type="list", formula1='"ja,nein"', allow_blank=True)
    dv_re = DataValidation(type="list", formula1='"' + ",".join(t for t in EREIGNISSE if not t.startswith("brief")) + '"', allow_blank=True)
    ws.add_data_validation(dv_ja)
    ws.add_data_validation(dv_re)
    dv_ja.add(f"D2:D{max(ws.max_row, 2)}")
    dv_re.add(f"F2:F{max(ws.max_row, 2)}")

    ws2 = wb.create_sheet("Prioliste")
    ws2.append(["Stufe", "Welle", "Einwurf", "Priorität", "Signalalter (T)", "Frische", "Telefonbezug", "B2B-Abschlag", "Klasse", "Score", "AKUT",
                "Firma", "Ort", "Gewerk", "Stelle", "Hinderung", "Zeichen (Lead-ID)", "Telefon", "Website"])
    for z in zeilen:
        if z["stufe"] == 9 and z["hinderung"].startswith("Status"):
            continue
        le, m = z["lead"], z["merkmale"]
        ws2.append([z["stufe"], z["welle"], z["einwurf"], z["prio"], m["alter"], m["frische"], "ja" if m["telefonbezug"] else "", "ja" if m["fit"] < 1 else "",
                    le.klasse, _int(le.score), "AKUT" if le.akut else "", firma_kurz(le.firma), ort_kurz(le.ort), le.gewerk[:60], stellentitel(le),
                    z["hinderung"], z["id"], le.telefon, le.website])

    ws3 = wb.create_sheet("Kadenz")
    ws3.append(["Schritt", "Auslöser", "Frist", "Kanal", "Inhalt", "Rechtsgrundlage"])
    for r in [
        ("1 Erstbrief", "Freigabe im Bogen", "W1: sofort; W2: nächster Werktag; ab Januar montags 25 Briefe", "Brief", "3 Seiten: Brief, Bedarfsanalyse + Pilotablauf, Antwortbogen", "§ 7 Abs. 1 UWG"),
        ("2 Rücklauf erfassen", "Anruf, E-Mail, Antwortbogen", "taggleich", "–", "Reaktion + Datum im Bogen, dann akquise.py einlesen", "Art. 5 Abs. 2 DSGVO (Nachweis)"),
        ("3 Rückruf", "Rückmeldung mit Interesse oder Einwilligung", "binnen 24 h (Werktag)", "Telefon", "Termin für 20-Minuten-Vorführung vereinbaren", "Einwilligung / Anfrage des Betriebs"),
        ("4 Vorführung", "Termin", "binnen 5 Werktagen nach Rückmeldung", "vor Ort / Bildschirm", "Kundenpaket erzeugen (paketagent.py --firma …), Demo-Instanz zeigen", "–"),
        ("5 Angebot / Pilotvereinbarung", "Vorführung", "binnen 2 Werktagen", "E-Mail/Brief", "Pilotvereinbarung (8 Wochen kostenfrei) oder Angebot aus kunde.toml", "Vertragsanbahnung"),
        ("6 Angebot nachfassen", "Angebot ohne Antwort", "nach 7 Tagen", "Telefon/E-Mail", "Rückfrage, Einwände klären", "bestehender Geschäftskontakt"),
        ("7 Nachfassbrief", "keine Reaktion auf Erstbrief", f"Einwurf + {NACHFASS_TAGE} T; Zugang nie {FERIEN[0][0]:%d.%m.}–{FERIEN[0][1]:%d.%m.}", "Brief",
         "1 Seite Rechenbeispiel + Antwortbogen; letzter Brief", "§ 7 Abs. 1 UWG"),
        ("8 Kadenzende", "keine Reaktion auf Nachfassbrief", f"Nachfass + {KADENZENDE_TAGE} T", "–", f"Wiedervorlage nach {WIEDERVORLAGE_TAGE} Tagen, nur bei neuem Signal (neue Stellenanzeige)", "–"),
        ("Sperre", "„Kein Interesse“ / Widerspruch", "sofort", "–", "Reaktion widerspruch bzw. antwort_negativ → dauerhafte Sperre (Lead-ID + Rufnummer)", "Art. 21 Abs. 3 DSGVO, § 7 Abs. 1 S. 2 UWG"),
    ]:
        ws3.append(list(r))

    ws5 = wb.create_sheet("Rückruf-Leitfaden")
    for r in [
        ("Phase", "Inhalt"),
        ("Ziel", "Aus jeder Rückmeldung binnen 24 h einen 20-Minuten-Termin machen; Abschlussziel ist der unterschriebene Pilot, nicht der Preis."),
        ("Einstieg (30 s)", "„Guten Tag, … von KUHN. Sie hatten auf meinen Brief geantwortet – danke. Passt es gerade zwei Minuten, oder lieber später?“"),
        ("Bedarf 1", "„Wie viele Anrufe kommen an einem normalen Tag, und wer nimmt sie heute an?“"),
        ("Bedarf 2", "„Was passiert mit Anrufen, wenn alle draußen sind oder nach Feierabend?“ (Mailbox? Rückruf wann?)"),
        ("Bedarf 3", "„Seit wann ist die Bürostelle offen, und was bleibt bis dahin liegen?“"),
        ("Quantifizieren", "„Wenn pro Woche nur zwei Aufträge am Telefon verloren gehen – was ist ein durchschnittlicher Auftrag bei Ihnen wert?“ (Zahl notieren)"),
        ("Brücke", "„Genau dafür ist der Pilot: acht Wochen, kostenfrei, Ihre Nummer bleibt. Danach sehen Sie schwarz auf weiß, wie viele Anrufe der Assistent angenommen hat.“"),
        ("Termin", "Zwei konkrete Zeitfenster anbieten (vor Ort bevorzugt), Entscheider + Büro dazu; danach paketagent.py --firma … für die Demo."),
        ("Einwand: kein Bedarf/Stelle besetzt", "„Dann ist der Assistent die Vertretung bei Urlaub, Krankheit und nach 16 Uhr – genau dann klingelt es bei Ihnen auch.“"),
        ("Einwand: Kunden wollen Menschen", "„Der Assistent sagt offen, dass er digital ist, und verbindet sofort, wenn der Kunde das möchte. Sie bestimmen, wann er überhaupt rangeht.“"),
        ("Einwand: Preis?", "„Im Pilot kostet es nichts. Den Preis machen wir nach dem Pilot an Ihren echten Anrufzahlen fest – als Gründungspartner mit Nachlass und Preisgarantie.“"),
        ("Abschluss", "Pilotvereinbarung (unterlagen/vertrag/pilotvereinbarung.md) noch im Termin ausfüllen; Start innerhalb von 5 Werktagen."),
        ("Dokumentation", "Jede Reaktion im Bogen (Reaktion + Datum) und akquise.py einlesen – sonst lernt die Priorisierung nicht."),
    ]:
        ws5.append(list(r))
    ws5.column_dimensions["A"].width = 34
    ws5.column_dimensions["B"].width = 140
    ws5["A1"].font = ws5["B1"].font = fett

    ws4 = wb.create_sheet("Anleitung")
    zeilen_anl = [
        [f"Akquiseplan vom {heute:%d.%m.%Y}"],
        [""],
        ["1. Blatt „Freigabe W1+W2“: Spalte „Freigabe (ja/nein)“ ausfüllen. Es wird nichts automatisch versendet."],
        ["2. Druckdateien: W1/DRUCK_erstbrief_W1.pdf und W2/DRUCK_erstbrief_W2.pdf – je Brief 3 Seiten (Brief, Analyse, Antwortbogen); "
         "Brief+Analyse duplex, Antwortbogen separat; DIN-lang-Fensterumschlag, Falz nach Marken links."],
        ["3. Nach dem Einwurf „Versandt am“ (TT.MM.JJJJ) eintragen; Reaktionen in „Reaktion“ + „Reaktionsdatum“."],
        ["4. python infrastruktur/akquise.py einlesen <diese Datei> → Ereignisse in pipeline.db; Nachfassbriefe: akquise.py nachfass."],
        [""],
        ["Absenderangaben offen: " + (", ".join(fehlend) if fehlend else "keine – versandbereit")],
        ["Erzeugt: " + ", ".join(f"{k}: {n} Briefe" for k, (n, _) in erzeugt.items())],
        [""],
        ["Priorität = 100 × Score × (0,4 + 0,6 × Frische) × Kundenfit × Telefonbezug; Frische = 2^(−Signalalter/21 T). "
         "Annahmen bis zum ersten Rücklauf; danach Gewichte über die Vertriebs-Agenten (Bayes-Rückkopplung) kalibrieren."],
        ["Stufe 1 = AKUT (Anzeige ≤ 14 T bei Prüfung, verifiziert, schwache Infrastruktur); Stufe 2 = A/A+ mit Stellenanzeige ≤ 45 T; "
         "Stufe 3 = übrige A/A+; Stufe 4 = B/C; Stufe 9 = gesperrt, schon angeschrieben oder Anschrift unvollständig."],
    ]
    for r in zeilen_anl:
        ws4.append(r)

    for blatt in (ws, ws2, ws3):
        for c in blatt[1]:
            c.font, c.fill = fett, kopf_fill
        blatt.freeze_panes = "A2"
        for spalte in blatt.columns:
            breite = min(48, max(8, *(len(str(c.value or "")) for c in list(spalte)[:60])))
            blatt.column_dimensions[spalte[0].column_letter].width = breite
        for zeile in blatt.iter_rows(min_row=2):
            for c in zeile:
                if isinstance(c.value, dt.date):
                    c.number_format = "DD.MM.YYYY"
                c.alignment = Alignment(vertical="top")
    ws4.column_dimensions["A"].width = 160
    ws4["A1"].font = Font(bold=True, size=13)
    wb.move_sheet("Anleitung", offset=-4)
    wb.save(pfad)


# ----------------------------------------------------------------------------------------------- Rücklauf und Nachfass

def einlesen(args) -> int:
    import openpyxl

    from vertrieb import speicher
    mappe = openpyxl.load_workbook(args.bogen, data_only=True)
    ws = mappe["Freigabe W1+W2"]
    kopf = [c.value for c in ws[1]]
    ix = {k: i for i, k in enumerate(kopf)}
    db = speicher.oeffnen(Path(args.pipeline))
    jetzt = dt.datetime.now().isoformat(timespec="seconds")
    neu = {"brief_1": 0, "reaktion": 0}

    def datum(v) -> str:
        if isinstance(v, (dt.date, dt.datetime)):
            return v.strftime("%Y-%m-%d")
        m = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", str(v or ""))
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}" if m else ""

    for r in ws.iter_rows(min_row=2, values_only=True):
        lid = r[ix["Zeichen (Lead-ID)"]]
        if not lid:
            continue
        if not db.execute("SELECT 1 FROM leads WHERE id=?", (lid,)).fetchone():
            werte = {"firma": r[ix["Firma"]], "plz": r[ix["PLZ"]], "ort": r[ix["Ort"]], "strasse": r[ix["Straße"]], "telefon": r[ix["Telefon"]]}
            db.execute("INSERT INTO leads (id, firma, werte, probleme, score, akut, gesperrt, sperrgrund, ausgeschlossen, herkunft, erstmals, aktualisiert) "
                       "VALUES (?,?,?,?,?,?,0,'','',?,?,?)", (lid, r[ix["Firma"]], json.dumps(werte, ensure_ascii=False), "[]", r[ix["Priorität"]],
                                                              1 if str(r[ix["Welle"]]).startswith("W1") else 0, "akquise.py", jetzt, jetzt))
        versandt = datum(r[ix["Versandt am"]])
        if versandt and str(r[ix["Freigabe (ja/nein)"]] or "").lower() == "ja":
            neu["brief_1"] += speicher.ereignis(db, lid, "brief_1", versandt, quelle="akquise.py")
        reaktion = (r[ix["Reaktion"]] or "").strip()
        if reaktion:
            neu["reaktion"] += speicher.ereignis(db, lid, reaktion, datum(r[ix["Reaktionsdatum"]]) or dt.date.today().isoformat(),
                                                 notiz=str(r[ix["Notiz"]] or ""), quelle="akquise.py")
    db.commit()
    print(json.dumps(neu))
    return 0


def nachfass(args) -> int:
    heute = dt.date.fromisoformat(args.heute) if args.heute else dt.date.today()
    _, _, ereignisse = sperren_laden(Path(args.pipeline))
    ids, tels, _ = sperren_laden(Path(args.pipeline))
    leads = {vertrieb_lead_id(le.firma, le.plz, le.telefon): le for le in lead_agent.laden(Path(args.liste))}
    faellig = []
    for lid, ev in ereignisse.items():
        typen = {t for t, _ in ev}
        if lid in ids or "brief_2" in typen or "brief_1" not in typen or typen - {"brief_1", "unzustellbar"}:
            continue
        erst = dt.date.fromisoformat(max(d for t, d in ev if t == "brief_1"))
        if kadenz(erst)["nachfass"] <= heute and lid in leads:
            faellig.append((leads[lid], lid, erst))
    out = Path(args.out) / heute.isoformat() / "Nachfass"
    dateien, druck = briefe_schreiben("nachfassbrief", faellig, out, absenderdaten(Path(args.out) / "absender.toml"), heute, pdf=not args.ohne_pdf)
    print(json.dumps({"faellig": len(faellig), "druck": str(druck) if druck else None}, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--liste", default=str(GESAMTLISTE))
    parser.add_argument("--pipeline", default=str(PIPELINE))
    parser.add_argument("--out", default=str(AUSGABE))
    parser.add_argument("--heute")
    parser.add_argument("--ohne-pdf", action="store_true")
    sub = parser.add_subparsers(dest="befehl", required=True)
    p = sub.add_parser("plan", help="Prioliste, Wellen, Kadenz und Erstbriefe W1/W2")
    p.add_argument("--absender", help="TOML mit Absenderangaben (Standard: <out>/absender.toml)")
    e = sub.add_parser("einlesen", help="Freigabe, Versanddatum und Reaktionen in pipeline.db übernehmen")
    e.add_argument("bogen")
    sub.add_parser("nachfass", help="fällige Nachfassbriefe erzeugen")
    args = parser.parse_args()
    return {"plan": plan, "einlesen": einlesen, "nachfass": nachfass}[args.befehl](args)


if __name__ == "__main__":
    sys.exit(main())
