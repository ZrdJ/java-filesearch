#!/usr/bin/env python3
# GENERIERT aus personal/tools-ref/traceability/ — nicht hier editieren; Aenderungen gehoeren nach ~/.claude/tools-ref/traceability/.
# source: personal-provider-ref
# ref-hash: sha256:7cbf734c0282ebac16547d6f76c69fc295afa7e666367152d3c8767461a40374
"""
traceability.py — prueft die Verkettung zwischen Anforderungen und Tests.

Zwei Richtungen, absichtlich verschieden hart:

    Test -> Anforderung   loest jeder Verweis auf?      BRICHT den Lauf
    Anforderung -> Test   wie viele Verweise hat sie?   Zahl ohne Schwelle

Waeren beide hart, stuende der Lauf am ersten Tag rot und wuerde binnen Wochen
umgangen. Waere keine hart, meldete ein toter Verweis nichts.

Dazwischen, weich wie Richtung 2: "Umzug offen". Die Ist-Spec gilt, bis ein
Change archiviert ist; eine offene Delta-Spec ist ein Plan. Hebt ein offener
Change eine Anforderung an oder entfernt sie, loesen Verweise auf die
geltende Revision weiter auf (Ist-Spec; fehlt sie dort, die des einfuehrenden
offenen Changes), zaehlen aber nicht als abgedeckt, sondern als
"Umzug offen" mit dem haltenden Change. Verweise auf die hoechste offene
Revision zaehlen (vorgezogene Tests); jede andere Revision bricht.

Eine dritte Haerte, unabhaengig von beiden: der Lauf berichtet immer, wieviele
Testdateien er tatsaechlich gescannt hat (siehe die Zusammenfassungszeile) -
"0 Verweise" ist fuer eine einzelne Anforderung legitim, "0 gescannte Dateien
im ganzen Repo trotz testaehnlicher Quellen" ist es nicht und bricht mit
Exit 2 ab (collect_references). Mit --require-tests bricht jeder Lauf mit 0
gescannten Dateien mit Exit 2 ab, auch ohne testaehnliche Quellen - fuer Repos,
die sicher Tests haben.

Die Regeln stehen im Skill `traceability`; hier steht ihre Umsetzung. Wo dieses
Skript laeuft und mit welchen Argumenten, steht in der CLAUDE.md des Repos.

Aufruf:
    traceability.py --spec-root .docs --source contracttest
    traceability.py --spec-root .docs --source-root app --require-tests
    traceability.py --selftest

Rueckgabe: 0 sauber · 1 Befunde in Richtung 1 · 2 Aufruf- oder Selbstpruefungsfehler
"""
import argparse
import hashlib
import io
import re
import sys
import tempfile
from collections import defaultdict
from contextlib import redirect_stderr
from pathlib import Path

# Muss deckungsgleich mit bin/vendor-sync.py bleiben. Bewusst dupliziert und
# nicht importiert: die Kopie liegt in einem fremden Repo und erreicht das
# Meta-Repo nicht — genau der Grund, warum sie ueberhaupt eine Kopie ist.
INJECTED = ("# GENERIERT ", "# source:", "# ref-hash:")

REQUIREMENT = re.compile(r"^### Requirement:\s*(.+?)\s*$")
TOMBSTONE = re.compile(r"^### Superseded:\s*(.+?)\s*$")
MARKER = re.compile(r"^## (ADDED|MODIFIED|REMOVED) Requirements")
IDENTIFIER = re.compile(r"^\s*`req~([a-z0-9][a-z0-9.\-]*)~(\d+)`\s*$")
SUCCESSOR = re.compile(r"^Superseded by:\s*`req~([a-z0-9][a-z0-9.\-]*)~(\d+)`\s*$")
REFERENCE = re.compile(r"\[impl->req~([a-z0-9][a-z0-9.\-]*)~(\d+)\]")

TEST_PATTERNS = ("*_test.go", "*.test.ts", "*.test.tsx", "*.spec.ts", "*.spec.tsx",
                  "*.test.js", "*.test.mjs", "*.spec.js", "*.spec.mjs", "*Test.java",
                  "*Tests.swift", "*Test.swift")
SOURCE_SUFFIXES = (".go", ".ts", ".tsx", ".js", ".mjs", ".java", ".swift")

SKIP = {"node_modules", ".git", "dist", "coverage", ".pnpm-store",
        "graphify-out", "vendor", "__pycache__", "target"}

# Records (.docs/records/): Personen und Meetings, verkettet ueber origin: und
# participants:. Die beiden Felder brauchen kein gemeinsames Muster - sie sind
# im Bestand eindeutig getrennt. participants: enthaelt ausschliesslich
# Personen; jeder Wert muss auf persons/{wert}.md aufloesen, ein Muster ist
# dafuer nicht noetig. origin: ist gemischt (Dateinamen, Pfade, freie Worte);
# geprueft wird dort nur, was dem Themenblock- oder Meeting-Muster entspricht:
# Kuerzel in Grossbuchstaben vor dem Datum, mit optionaler laufender Nummer
# (NWC-2026-08-11, NWC-2026-08-11-2). Das Grossbuchstaben-Praefix trennt eine
# Record-Id von den uebrigen origin:-Werten im Bestand: ein Dateiname
# (....md), ein Pfad (a/b/....md) oder ein freies Wort (rekonstruiert) faellt
# schon durchs Muster, nicht erst durch eine separate Endungspruefung.
RECORD_ID = re.compile(r"^[A-Z]{2,4}-\d{4}-\d{2}-\d{2}(-\d+)?$")
BLOCK_HEADING = re.compile(r"^### (\S+)\s*—\s*(.+?)\s*$")


def fail(text: str):
    """Aufruf- und Selbstpruefungsfehler enden mit 2, Befunde mit 1.

    Der Unterschied ist fuer das Tor wesentlich: 1 heisst "die Verkettung ist
    kaputt", 2 heisst "die Pruefung konnte gar nicht stattfinden".
    """
    print(text, file=sys.stderr)
    sys.exit(2)


class Requirement:
    def __init__(self, base, revision, title, file, line):
        self.base, self.revision, self.title = base, revision, title
        self.file, self.line = file, line


class Reference:
    def __init__(self, base, revision, file, line):
        self.base, self.revision = base, revision
        self.file, self.line = file, line


class Finding:
    def __init__(self, kind, text, file=None, line=None):
        self.kind, self.text, self.file, self.line = kind, text, file, line

    def __str__(self):
        location = f"{self.file}:{self.line}: " if self.file else ""
        return f"{location}{self.kind} — {self.text}"


# ----------------------------------------------------------------- Einlesen

def _files(root: Path, pattern):
    """rglob mit uebersprungenen Verzeichnissen — sonst dauert es in node_modules."""
    for p in root.rglob(pattern):
        if p.is_file() and not (SKIP & set(p.relative_to(root).parts[:-1])):
            yield p


def read_spec(path: Path, is_delta: bool):
    """(definitions, removed, tombstones, removed_revisions) einer Spec-Datei.

    In einer Delta-Spec definieren nur ADDED und MODIFIED. Was unter REMOVED
    steht, ist in der Ist-Spec definiert und verschwindet erst beim Archivieren
    — es zaehlt hier als "entfernt", nicht als Definition. removed_revisions
    haelt die Revision, die ein REMOVED nennt: nur wer die geltende Revision
    entfernt, zieht etwas um (collect_requirements).
    """
    definitions, removed, tombstones, removed_revisions = [], {}, {}, {}
    lines = path.read_text(encoding="utf-8").split("\n")
    section = "ADDED"
    pending = None          # (title, is_tombstone, header_line)
    for line_no, line in enumerate(lines, start=1):
        m = MARKER.match(line)
        if m:
            section, pending = m.group(1), None
            continue
        m = REQUIREMENT.match(line) or TOMBSTONE.match(line)
        if m:
            pending = (m.group(1), bool(TOMBSTONE.match(line)), line_no)
            continue
        if pending is None:
            continue
        m = IDENTIFIER.match(line)
        if m:
            base, rev = m.group(1), int(m.group(2))
            title, is_tombstone, header_line = pending
            if is_tombstone:
                tombstones[base] = None
                pending = ("__tombstone__" + base, True, header_line)
            elif is_delta and section == "REMOVED":
                removed[base] = None
                removed_revisions[base] = rev
                pending = ("__removed__" + base, False, header_line)
            else:
                definitions.append(Requirement(base, rev, title, path, header_line))
                pending = None
            continue
        m = SUCCESSOR.match(line)
        if m and pending:
            title = pending[0]
            if title.startswith("__tombstone__"):
                tombstones[title.removeprefix("__tombstone__")] = f"req~{m.group(1)}~{m.group(2)}"
            elif title.startswith("__removed__"):
                removed[title.removeprefix("__removed__")] = f"req~{m.group(1)}~{m.group(2)}"
    return definitions, removed, tombstones, removed_revisions


class Move:
    """Ein offener Change, der eine geltende Anforderung umzieht.

    Entweder hebt er sie auf eine hoehere Revision (revision gesetzt), oder er
    entfernt sie (removed, mit oder ohne Nachfolger).
    """
    def __init__(self, change, revision=None, removed=False, successor=None):
        self.change, self.revision = change, revision
        self.removed, self.successor = removed, successor

    def __str__(self):
        if not self.removed:
            return f"{self.change} hebt auf ~{self.revision}"
        if self.successor:
            return f"{self.change} entfernt sie, Nachfolger {self.successor}"
        return f"{self.change} entfernt sie, ohne Nachfolger"


def collect_requirements(spec_root: Path):
    """(definitions, removed, tombstones, duplicates, current, moves).

    Die Ist-Spec gilt, bis ein Change archiviert ist; eine offene Delta-Spec
    ist ein Plan. Frueher ueberschrieb die Delta-Spec sofort - dann brach ein
    reiner Planungs-PR, der eine MODIFIED-Anforderung von ~3 auf ~4 hob, jeden
    bestehenden Test auf ~3 als "veraltet", obwohl es den Code fuer ~4 noch
    gar nicht gab (gloude, bis zu sechs Stunden blockierte Releases).

    Deshalb zwei Sichten:
      definitions  Kurzname -> Ziel: die hoechste Revision ueber Ist-Spec und
                   alle offenen Deltas. Dorthin zeigt ein fertiger Test.
      current      Kurzname -> (Anforderung, Change): der geltende Stand.
                   Change ist None, wenn die Ist-Spec ihn definiert, sonst der
                   offene Change, der die Anforderung eingefuehrt hat.
      moves        Kurzname -> [Move] fuer jede Anforderung, die ein offener
                   Change ueber den geltenden Stand hebt oder entfernt. Nur
                   solange es einen Move gibt, ist der geltende Stand ein
                   "Umzug offen".

    Definieren mehrere offene Delta-Specs denselben Kurznamen, gewinnt die
    hoechste Revision, nicht die zuletzt in Sortierreihenfolge gelesene Datei:
    Revisionen werden der Reihe nach vergeben, die hoehere ist immer das
    spaetere Wort.
    """
    definitions, duplicates = {}, []
    removed, tombstones = {}, {}
    ist_tombstones, delta_tombstones = {}, {}
    ist, moves = {}, defaultdict(list)
    planned = []            # (change, Requirement) aus offenen Deltas
    planned_removals = []   # (change, base, revision, successor)

    specs_dir = spec_root / "specs"
    if specs_dir.is_dir():
        for p in sorted(_files(specs_dir, "*.md")):
            d, r, t, _ = read_spec(p, is_delta=False)
            for a in d:
                previous = ist.get(a.base)
                if previous is not None:
                    duplicates.append(Finding(
                        "doppelter Kurzname",
                        f"req~{a.base} steht auch in {previous.file}:{previous.line}",
                        a.file, a.line))
                    continue
                ist[a.base] = a
            removed.update(r)
            ist_tombstones.update(t)

    changes = spec_root / "changes"
    if changes.is_dir():
        for p in sorted(_files(changes, "*.md")):
            if "specs" not in p.parts:
                continue
            change = p.relative_to(changes).parts[0]
            d, r, t, rr = read_spec(p, is_delta=True)
            planned.extend((change, a) for a in d)
            planned_removals.extend((change, b, rr[b], s) for b, s in r.items())
            removed.update(r)
            delta_tombstones.update(t)

    # Archiviert schlaegt offen: ein Grabstein in der Ist-Spec ist
    # beschlossen, ein offenes Delta auf denselben Kurznamen ist ein
    # liegengebliebener Plan. Frueher belebte so ein Delta die Anforderung
    # wieder, und ein Verweis auf die alte Revision brach als "veraltete
    # Revision" statt den Nachfolger zu nennen. Deshalb definiert ein Delta
    # dort nichts und zieht nichts um, und der Ist-Grabstein ueberschreibt
    # einen gleichnamigen aus einem Delta.
    planned = [(c, a) for c, a in planned if a.base not in ist_tombstones]
    planned_removals = [x for x in planned_removals if x[1] not in ist_tombstones]
    tombstones.update(delta_tombstones)
    tombstones.update(ist_tombstones)

    # Geltender Stand je Kurzname: die Ist-Spec, und wo sie nichts definiert,
    # die niedrigste Revision der offenen Changes - das ist der Change, der die
    # Anforderung eingefuehrt hat (ADDED loest auf, auch unarchiviert). Ohne
    # diesen Rueckfall braeche ein Planungs-PR alle Tests einer Anforderung,
    # deren einfuehrender Change fertig, aber noch nicht archiviert ist.
    current = {b: (a, None) for b, a in ist.items()}
    for change, a in planned:
        if a.base in ist:
            continue
        previous = current.get(a.base)
        if previous is None or a.revision < previous[0].revision:
            current[a.base] = (a, change)

    definitions.update(ist)
    for change, a in planned:
        previous = definitions.get(a.base)
        if previous is None or a.revision > previous.revision:
            definitions[a.base] = a
        # Ein Delta auf derselben oder einer niedrigeren Revision als der
        # geltende Stand zieht nichts um - nur ein echtes Anheben ist ein Plan.
        if a.revision > current[a.base][0].revision:
            moves[a.base].append(Move(change, revision=a.revision))
    # Wie bei MODIFIED: nur ein REMOVED, das die geltende Revision (oder eine
    # hoehere) nennt, zieht um. Ein liegengebliebenes REMOVED auf ~2, waehrend
    # ~3 gilt, entfernt etwas, das es nicht mehr gibt - es machte sonst jeden
    # Verweis auf ~3 weich und versteckte ihn aus "abgedeckt".
    for change, base, revision, successor in planned_removals:
        if base in current and revision >= current[base][0].revision:
            moves[base].append(Move(change, removed=True, successor=successor))

    return definitions, removed, tombstones, duplicates, current, dict(moves)


# ------------------------------------------------------ Ungescannte Tests
#
# Ausgangspunkt: dreimal ist in dieser Arbeit dieselbe Fehlerklasse
# aufgetreten - eine Pruefung meldet Erfolg, ohne etwas geprueft zu haben. Am
# naechsten an diesem Werkzeug: TEST_PATTERNS sucht *Test.java, ein Repo hielt
# seine @Test-Methoden aber in Abstract*Testcase.java - null Treffer, null
# Verweise, gruen. "0 Verweise" ist fuer eine einzelne Anforderung legitim
# (siehe distribution); "0 gescannte Dateien im ganzen Repo, obwohl
# testaehnliche Quelldateien existieren" ist es nicht. Die Heuristik unten
# unterscheidet beides, ohne auf eine feste Namensliste angewiesen zu sein:
# sie zerlegt Datei- und Verzeichnisnamen in Woerter (camelCase/snake_case)
# und prueft, ob eines mit "test" beginnt - faengt "AbstractFooTestcase.java"
# und "tests/bar.go" gleichermassen, ohne bei "latest"/"contest"/"detest"
# anzuschlagen (die zerlegen sich nicht zu einem Wort, das mit "test" beginnt).

def _words(stem: str):
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", stem)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", spaced) if w]


def _looks_like_test_source(root: Path, p: Path) -> bool:
    if p.suffix not in SOURCE_SUFFIXES:
        return False
    for part in p.relative_to(root).parts[:-1]:
        if any(w.startswith("test") for w in _words(part)):
            return True
    return any(w.startswith("test") for w in _words(p.stem))


def collect_references(root: Path, extra_sources, require_tests=False):
    """(referenzen, Zahl der gescannten Dateien) - Testdateien plus namentlich
    genannte Testhilfs-Pakete.

    Absichtlich nicht "jede Quelldatei": die Konvention verkettet Tests, und ein
    engerer Scan haelt sie wenigstens teilweise erzwingbar. Ein Vertragsszenario
    ausserhalb einer Testdatei wird ueber --source nachgereicht.

    Scannt der Lauf am Ende NICHTS (weder TEST_PATTERNS noch --source treffen),
    ist das fuer sich genommen kein Fehler - ein Repo kann legitim ganz ohne
    Tests sein. Bricht wird es erst, wenn trotzdem Dateien im Baum liegen, die
    wie Tests aussehen (_looks_like_test_source): dann hat die Pruefung nicht
    "nichts gefunden", sondern "am falschen Ort gesucht", und das ist ein
    Aufruffehler (exit 2), keine stille Null. Mit require_tests bricht schon
    die Null selbst.
    """
    files = set()
    for pattern in TEST_PATTERNS:
        files.update(_files(root, pattern))
    for q in extra_sources:
        folder = (root / q).resolve()
        if not folder.is_dir():
            fail(f"FEHLER: --source zeigt auf kein Verzeichnis: {q}")
        for p in folder.rglob("*"):
            if p.is_file() and p.suffix in SOURCE_SUFFIXES:
                files.add(p)

    if not files and require_tests:
        fail(
            "FEHLER: 0 Testdateien gescannt (Muster "
            f"{', '.join(TEST_PATTERNS)}) unter {root}, aber --require-tests "
            "verlangt welche.\n"
            "        --source-root falsch, TEST_PATTERNS passt nicht, oder --source fehlt.")

    if not files:
        candidates = sorted(p for p in _files(root, "*")
                             if _looks_like_test_source(root, p))
        if candidates:
            listed = "\n".join(f"  - {c.relative_to(root)}" for c in candidates[:10])
            more = (f"\n  ... und {len(candidates) - 10} weitere"
                     if len(candidates) > 10 else "")
            fail(
                "FEHLER: 0 Testdateien gescannt (Muster "
                f"{', '.join(TEST_PATTERNS)}), aber Dateien, die wie Tests "
                f"aussehen, liegen unter {root}:\n{listed}{more}\n"
                "        TEST_PATTERNS passt nicht, oder --source fehlt.\n"
                "        Ein Repo ganz ohne Tests waere hier ohne solche "
                "Kandidaten durchgelaufen.")

    references = []
    for p in sorted(files):
        for line_no, line in enumerate(p.read_text(encoding="utf-8",
                                                     errors="replace").split("\n"), start=1):
            for m in REFERENCE.finditer(line):
                references.append(Reference(m.group(1), int(m.group(2)), p, line_no))
    return references, len(files)


# ----------------------------------------------------------------- Pruefen

def analyse(spec_root: Path, source_root: Path, extra_sources=(), require_tests=False):
    """(definitions, counts, findings, scanned, pending).

    pending: Kurzname -> (Zahl der Verweise, geltende Revision, Herkunft,
    [Move]) fuer jede Anforderung, auf deren geltende Revision noch Tests
    zeigen, waehrend ein offener Change sie umzieht. Weich wie Richtung 2: zaehlt, bricht nicht, und zaehlt
    ausdruecklich nicht als abgedeckt - der Test prueft ja noch das alte Wort.
    """
    definitions, removed, tombstones, findings, current, moves = \
        collect_requirements(spec_root)
    references, scanned = collect_references(source_root, extra_sources, require_tests)
    findings = list(findings)
    counts = defaultdict(int)
    pending = {}

    for r in references:
        if r.base in definitions:
            a = definitions[r.base]
            valid, introduced_by = current[r.base]
            if r.base in moves and r.revision == valid.revision:
                origin = f"offen in {introduced_by}" if introduced_by else "Ist-Spec"
                n = pending.get(r.base, (0,))[0]
                pending[r.base] = (n + 1, valid.revision, origin, moves[r.base])
                continue
            if r.revision == a.revision:
                counts[r.base] += 1
                continue
            # Jede andere Revision bricht wie bisher: eine Zwischenrevision
            # zweier offener Changes ist weder geltend noch Ziel, und eine
            # Revision, die nirgends steht, ist ein Tippfehler oder ein Rest.
            stand = f"die Anforderung steht auf ~{a.revision}"
            if r.base in moves:
                stand = (f"geltend ist ~{valid.revision}, "
                         f"offen: {'; '.join(str(m) for m in moves[r.base])}")
            kind = "veraltete Revision" if r.revision < a.revision \
                else "vorgegriffene Revision"
            findings.append(Finding(
                kind, f"Verweis auf req~{r.base}~{r.revision}, {stand}",
                r.file, r.line))
            continue

        successor = tombstones.get(r.base, removed.get(r.base, "__missing__"))
        if successor == "__missing__":
            findings.append(Finding(
                "nicht aufloesbar",
                f"req~{r.base}~{r.revision} findet keine Anforderung",
                r.file, r.line))
        elif successor:
            findings.append(Finding(
                "abgeloest",
                f"req~{r.base} wurde abgeloest durch {successor}",
                r.file, r.line))
        else:
            findings.append(Finding(
                "abgeloest",
                f"req~{r.base} wurde entfernt, ohne Nachfolger",
                r.file, r.line))

    return definitions, counts, findings, scanned, pending


# ----------------------------------------------------------------- Records

def _frontmatter(path: Path):
    """Liest den Frontmatter-Block: `schluessel: wert` und `schluessel: [a, b]`.

    Kein YAML-Parser - deckt nur das schmale Schema dieses Layers ab, ein Feld
    je Zeile. Gibt (felder, zeilennummern) zurueck; Letzteres, damit ein Befund
    auf die Zeile zeigen kann, die ihn ausgeloest hat.
    """
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    fields, field_lines = {}, {}
    if not lines or lines[0].strip() != "---":
        return fields, field_lines
    for line_no, line in enumerate(lines[1:], start=2):
        if line.strip() == "---":
            break
        m = re.match(r"^([a-zA-Z_][a-zA-Z0-9_-]*):\s*(.*)$", line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            value = [v.strip().strip("'\"") for v in inner.split(",") if v.strip()] \
                if inner else []
        else:
            value = value.strip("'\"")
        fields[key] = value
        field_lines[key] = line_no
    return fields, field_lines


def _looks_like_record_id(value: str) -> bool:
    """Themenblock- oder Meeting-Id: KUERZEL-JJJJ-MM-TT[-n], Kuerzel in Grossbuchstaben."""
    return bool(RECORD_ID.match(value))


def analyse_records(spec_root: Path, records_root: Path):
    """None, wenn records_root fehlt - dann bleibt das Werkzeug unveraendert.

    Sonst (personen, ziele, befunde): ein Ziel ist ein Meeting oder einer
    seiner Themenbloecke, je mit [titel, folgen-zaehler, ist_meeting].
    """
    if not records_root.is_dir():
        return None

    findings = []

    persons = {}
    for p in sorted(_files(records_root / "persons", "*.md")):
        fields, _ = _frontmatter(p)
        person_id = fields.get("id")
        if person_id:
            persons[person_id] = p

    targets = {}
    for p in sorted(_files(records_root / "meetings", "*.md")):
        fields, field_lines = _frontmatter(p)
        meeting_id = fields.get("id")
        if not meeting_id:
            continue
        targets[meeting_id] = [fields.get("title", ""), 0, True]

        for line in p.read_text(encoding="utf-8", errors="replace").split("\n"):
            m = BLOCK_HEADING.match(line)
            if m and _looks_like_record_id(m.group(1)):
                targets[m.group(1)] = [m.group(2), 0, False]

        participants = fields.get("participants", [])
        participant_line = field_lines.get("participants")
        for participant in participants:
            if participant not in persons:
                findings.append(Finding(
                    "participant nicht aufloesbar",
                    f"participants nennt {participant}, das keine Personen-Id findet",
                    p, participant_line))

    origin_sources = list(_files(spec_root / "changes", "proposal.md")) + \
        list(_files(spec_root / "project" / "decisions", "*.md"))

    for p in sorted(origin_sources):
        fields, field_lines = _frontmatter(p)
        origins = fields.get("origin", [])
        origin_line = field_lines.get("origin")
        is_consequence = p.name == "proposal.md" or fields.get("status") == "rejected"
        for value in origins:
            if not _looks_like_record_id(value):
                continue
            if value in targets:
                if is_consequence:
                    targets[value][1] += 1
            else:
                findings.append(Finding(
                    "origin nicht aufloesbar",
                    f"origin nennt {value}, das keine Meeting- oder Themenblock-Id findet",
                    p, origin_line))

    return persons, targets, findings


def report(definitions, counts, findings, scanned, records=None, output=sys.stdout,
           pending=None):
    pending = pending or {}
    print("Verkettung\n", file=output)
    for base in sorted(definitions):
        a = definitions[base]
        print(f"  {counts[base]:>3} Verweise  req~{base}~{a.revision}  {a.title}",
              file=output)
        # Der haltende Change steht mit Namen da: ein nie archivierter Change
        # soll im Bericht auffallen, statt den Umzug zum Dauerzustand zu machen.
        if base in pending:
            n, valid_revision, origin, moves = pending[base]
            print(f"        Umzug offen: {n} Verweis(e) auf ~{valid_revision} ({origin}) — "
                  f"{'; '.join(str(m) for m in moves)}", file=output)
    # Umzug-offen-Verweise zeigen auf die geltende, nicht auf die Ziel-Revision
    # - abgedeckt ist das Ziel damit nicht. Frueher fiel so eine Anforderung
    # aus der Summe, obwohl ihre Zeile "0 Verweise" zeigte.
    zero = sum(1 for b in definitions if counts[b] == 0)
    print(f"\n{len(definitions)} Anforderungen, {sum(counts.values())} Verweise aus "
          f"{scanned} Testdatei(en), {zero} ohne Verweis.", file=output)
    if pending:
        print(f"{sum(p[0] for p in pending.values())} Verweis(e) mit Umzug offen bei "
              f"{len(pending)} Anforderung(en) — bricht nicht, gilt bis zum "
              f"Archivieren des Changes.", file=output)
    if records is not None:
        persons, targets = records
        print("\nRecords\n", file=output)
        for target_id in sorted(targets):
            title, count, _ = targets[target_id]
            print(f"  {count:>3} Folgen  {target_id}  {title}", file=output)
        zero_records = sum(1 for t in targets.values() if t[1] == 0)
        meetings_count = sum(1 for t in targets.values() if t[2])
        blocks_count = len(targets) - meetings_count
        print(f"\n{len(persons)} Personen, {meetings_count} Meetings, "
              f"{blocks_count} Themenbloecke, {zero_records} ohne Folgen.", file=output)
    if findings:
        print(f"\n{len(findings)} Befund(e) — der Lauf bricht:\n", file=output)
        for finding in findings:
            print(f"  {finding}", file=output)
    else:
        print("Kein toter Verweis.", file=output)


# ----------------------------------------------------------------- Selbstausweis

def _header(lines):
    start = 1 if lines and lines[0].startswith("#!") else 0
    i = start
    while i < len(lines) and (lines[i].startswith("#") or not lines[i].strip()):
        i += 1
    return start, i


def _without_injected(data: bytes) -> bytes:
    lines = data.decode("utf-8").split("\n")
    start, end = _header(lines)
    kept = [line for line in lines[start:end] if not line.startswith(INJECTED)]
    return "\n".join(lines[:start] + kept + lines[end:]).encode("utf-8")


def self_check():
    """Bricht ab, wenn diese Kopie von ihrer Referenz abweicht.

    Eine abgewichene Kopie hiesse, dass zwei Repos verschieden streng pruefen —
    und eine Zusicherung, deren Haelften sich uneinig sein koennen, sichert nichts
    zu. Laeuft das Skript aus seiner Referenz heraus, gibt es nichts auszuweisen.
    """
    this_file = Path(__file__).resolve()
    lines = this_file.read_text(encoding="utf-8").split("\n")
    start, end = _header(lines)
    recorded = None
    for line in lines[start:end]:
        content = line[1:].lstrip() if line.startswith("#") else line
        if content.startswith("ref-hash: sha256:"):
            recorded = content.split("sha256:", 1)[1].strip()
    if recorded is None:
        return                                   # Referenz, keine Kopie

    root = this_file.parent
    h = hashlib.sha256()
    for p in sorted((q for q in root.rglob("*") if q.is_file()),
                    key=lambda q: q.relative_to(root).as_posix()):
        rel = p.relative_to(root).as_posix()
        data = p.read_bytes()
        if rel == this_file.name:
            data = _without_injected(data)
        h.update(rel.encode("utf-8") + b"\0")
        h.update(hashlib.sha256(data).hexdigest().encode("ascii") + b"\0")
    if h.hexdigest() != recorded:
        fail(
            "FEHLER: diese Kopie der Verkettungspruefung weicht von ihrer Referenz ab.\n"
            "        Aenderung in tools-ref/traceability/ uebernehmen und neu zustellen.\n"
            "        Bis dahin prueft dieses Repo anders als die anderen.")


# ----------------------------------------------------------------- Selbsttest

# Sentinel statt Finding-Art: dieser Fall erwartet keinen Finding-Katalog,
# sondern dass analyse() selbst per fail() mit exit 2 abbricht.
ABORT = "__abort__"

FIXTURES = {
    "sauber": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~1]\nfunc TestA(t *T){}\n",
    }, []),

    "sauber, java": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "src/test/java/ZugangTest.java":
            "// [impl->req~zugang.ohne-anmeldung~1]\n"
            "class ZugangTest { void test() {} }\n",
        # Ein target/-Verzeichnis mit einer .java-Datei darf nicht mitgezaehlt
        # werden -- Maven legt so etwas bei generierten Quellen ab, und ein
        # zweiter Treffer derselben Kennung waere kein doppelter Kurzname,
        # sondern nur derselbe Bau-Output zweimal gelesen.
        "target/generated-sources/ZugangTest.java":
            "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, []),

    "nicht aufloesbar": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "a_test.go": "// [impl->req~zugang.gibt-es-nicht~1]\n",
    }, ["nicht aufloesbar"]),

    "sauber, js": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "test/herdr-tui/compose.test.mjs":
            "// [impl->req~zugang.ohne-anmeldung~1]\n"
            "test('compose', () => {});\n",
    }, []),

    "toter verweis in js-test": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "compose.test.js": "// [impl->req~zugang.gibt-es-nicht~1]\n",
    }, ["nicht aufloesbar"]),

    "veraltete Revision": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~2`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, ["veraltete Revision"]),

    "vorgegriffene Revision": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~2]\n",
    }, ["vorgegriffene Revision"]),

    "grabstein nennt nachfolger": ({
        ".docs/specs/zugang/spec.md":
            "### Superseded: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n"
            "Superseded by: `req~zugang.rolle-entscheidet~1`\n"
            "\n### Requirement: Die Rolle entscheidet\n"
            "`req~zugang.rolle-entscheidet~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, ["abgeloest"]),

    "delta-spec loest auf": ({
        ".docs/changes/2026-01-01-x/specs/zugang/spec.md":
            "## ADDED Requirements\n\n### Requirement: Neu\n"
            "`req~zugang.ganz-neu~1`\n",
        "a_test.go": "// [impl->req~zugang.ganz-neu~1]\n",
    }, []),

    # Zwei offene Delta-Specs auf demselben Kurznamen: "b" sortiert vor "g",
    # die niedrigere Revision wird also NACH der hoeheren gelesen. Gewaenne
    # die zuletzt gelesene Datei (der fruehere Fehler), stuende die Anforderung
    # auf ~2 und der Verweis auf ~3 gaelte faelschlich als vorgegriffen.
    "delta ueberholt delta: hoehere revision gewinnt trotz dateireihenfolge": ({
        ".docs/changes/2026-09-21-bot-name-patterns/specs/pulls/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Bot-Filter\n"
            "`req~pulls.bot-filter~3`\n",
        ".docs/changes/2026-09-21-gitea-bot-logins/specs/pulls/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Bot-Filter\n"
            "`req~pulls.bot-filter~2`\n",
        "a_test.go": "// [impl->req~pulls.bot-filter~3]\n",
    }, []),

    "doppelter kurzname": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Eins\n`req~zugang.doppelt~1`\n"
            "\n### Requirement: Zwei\n`req~zugang.doppelt~1`\n",
    }, ["doppelter Kurzname"]),

    "test ohne kennung schweigt": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "a_test.go": "func TestOhneKennung(t *T){}\n",
    }, []),

    "zusatzquelle wird gelesen": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "contracttest/suite.go": "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, []),

    "records: origin loest auf": ({
        ".docs/records/meetings/2026-08-11-kickoff.md":
            "---\nid: NWC-2026-08-11\n---\n"
            "\n### NWC-2026-08-11-2 — Freigabeprozess\n",
        ".docs/changes/2026-08-11-freigabe/proposal.md":
            "---\nstatus: draft\norigin: [NWC-2026-08-11-2]\n---\n",
    }, []),

    "records: origin ohne ziel": ({
        ".docs/records/meetings/2026-08-11-kickoff.md":
            "---\nid: NWC-2026-08-11\n---\n",
        ".docs/changes/2026-08-11-x/proposal.md":
            "---\nstatus: draft\norigin: [NWC-2026-08-11-9]\n---\n",
    }, ["origin nicht aufloesbar"]),

    "records: origin ohne grossbuchstaben-praefix wird ignoriert": ({
        ".docs/records/meetings/.keep": "",
        ".docs/changes/2026-08-11-y/proposal.md":
            "---\nstatus: draft\n"
            "origin: [2026-08-11-etwas.md, rekonstruiert]\n---\n",
    }, []),

    "records: participants loest auf": ({
        ".docs/records/persons/max-mustermann.md":
            "---\nid: max-mustermann\n---\n",
        ".docs/records/meetings/2026-08-11-kickoff.md":
            "---\nid: NWC-2026-08-11\nparticipants: [max-mustermann]\n---\n",
    }, []),

    "records: participants ohne person": ({
        ".docs/records/meetings/2026-08-11-kickoff.md":
            "---\nid: NWC-2026-08-11\nparticipants: [erika-musterfrau]\n---\n",
    }, ["participant nicht aufloesbar"]),

    "records: meeting ohne folgen": ({
        ".docs/records/meetings/2026-08-11-kickoff.md":
            "---\nid: NWC-2026-08-11\n---\n",
    }, []),

    "records: kein verzeichnis": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, []),

    # Die drei Faelle unten decken die Haertung ab: TEST_PATTERNS trifft
    # nichts, obwohl das Repo testaehnliche Quelldateien hat (ABORT, exit 2),
    # ein Repo ganz ohne Tests bleibt legitim (leer, kein Abbruch), und ein
    # haeufiges Wort, das zufaellig "test" enthaelt, loest keinen Fehlalarm
    # aus (die Wortgrenzen-Heuristik trennt "Testcase" von "Latest").

    "testaehnliche datei ohne treffer bricht ab": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "src/test/java/testcases/AbstractZugangTestcase.java":
            "// [impl->req~zugang.ohne-anmeldung~1]\n"
            "abstract class AbstractZugangTestcase { }\n",
    }, [ABORT]),

    "repo ganz ohne tests bleibt legitim": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "src/main/java/Zugang.java": "class Zugang {}\n",
    }, []),

    "sauber, swift": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "Tests/ZugangTests/ZugangTests.swift":
            "// [impl->req~zugang.ohne-anmeldung~1]\n"
            "final class ZugangTests: XCTestCase { func testA() {} }\n",
    }, []),

    "swift ohne passenden namen bricht ab": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "Tests/ZugangTests/Helpers.swift":
            "// [impl->req~zugang.ohne-anmeldung~1]\n",
    }, [ABORT]),

    # Wie "repo ganz ohne tests bleibt legitim", aber mit --require-tests
    # (REQUIRE_TESTS): dann ist schon die Null ein Abbruch.
    "require-tests: 0 gescannte dateien bricht ab": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "Sources/Zugang.swift": "struct Zugang {}\n",
    }, [ABORT]),

    "latest ist kein testaehnlicher dateiname": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n",
        "src/main/java/LatestConfig.java": "class LatestConfig {}\n",
    }, []),

    # Umzug offen: eine offene Delta-Spec ist ein Plan, die Ist-Spec gilt bis
    # zum Archivieren. Ausloeser war gloude: reine Planungs-PRs hoben
    # MODIFIED-Anforderungen an, bevor es Code gab, und die bestehenden Tests
    # auf der Ist-Revision brachen als "veraltet" bis zu sechs Stunden lang
    # jeden Release. Die Faelle unten halten fest, was dabei weich wird (Ist-
    # und Ziel-Revision) und was hart bleibt (jede andere Revision, Tippfehler,
    # alles nach dem Archivieren). Die erwarteten Umzugs-Zaehler stehen in
    # PENDING, die erwarteten Treffer in COUNTED, Berichtstext in REPORT_CONTAINS.

    "umzug offen: ist-revision loest auf, solange der change offen ist": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n"
                     "// [impl->req~zugang.ohne-anmeldung~3]\n",
    }, []),

    "umzug offen: vorgezogener test auf der delta-revision zaehlt": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~4]\n",
    }, []),

    # Zwei offene Changes heben nacheinander an (~3 -> ~4 -> ~5): ~3 (Ist) und
    # ~5 (hoechste) loesen auf, die Zwischenrevision ~4 ist weder geltend noch
    # Ziel und bricht. Die Dateireihenfolge ("a" vor "b") darf nichts aendern.
    "umzug offen: zwischenrevision zweier offener deltas bricht": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-02-b-zweiter/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~5`\n",
        ".docs/changes/2026-12-02-a-erster/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n"
                     "// [impl->req~zugang.ohne-anmeldung~4]\n"
                     "// [impl->req~zugang.ohne-anmeldung~5]\n",
    }, ["veraltete Revision"]),

    "umzug offen: andere revision bleibt hart": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~2]\n"
                     "// [impl->req~zugang.ohne-anmeldung~5]\n",
    }, ["veraltete Revision", "vorgegriffene Revision"]),

    "umzug offen: tippfehler im kurznamen bleibt hart": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldng~3]\n",
    }, ["nicht aufloesbar"]),

    # Ohne Ist-Spec gilt, was der einfuehrende offene Change (niedrigste
    # Revision) definiert - ADDED loest auf. Hebt ein zweiter offener Change
    # an, ist das derselbe Umzug wie oben. So lag es in gloude bei
    # backlog.plan-deploys: ADDED ~1 in einem fertigen, noch nicht
    # archivierten Change, ein Planungs-PR hob auf ~2.
    "umzug offen: ohne ist-spec gilt der einfuehrende change": ({
        ".docs/changes/2026-11-26-plan/specs/backlog/spec.md":
            "## ADDED Requirements\n\n### Requirement: Deploys planen\n"
            "`req~backlog.plan-deploys~1`\n",
        ".docs/changes/2026-12-05-fixes/specs/backlog/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Deploys planen\n"
            "`req~backlog.plan-deploys~2`\n",
        "a_test.go": "// [impl->req~backlog.plan-deploys~1]\n",
    }, []),

    # REMOVED in einem offenen Change: die Ist-Spec definiert die Anforderung
    # noch, Verweise darauf sind ein offener Umzug zum Nachfolger.
    "umzug offen: removed im offenen delta nennt nachfolger": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-03-rollen/specs/zugang/spec.md":
            "## ADDED Requirements\n\n### Requirement: Die Rolle entscheidet\n"
            "`req~zugang.rolle-entscheidet~1`\n"
            "\n## REMOVED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n"
            "Superseded by: `req~zugang.rolle-entscheidet~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n"
                     "// [impl->req~zugang.rolle-entscheidet~1]\n",
    }, []),

    # Nach dem Archivieren liegt der Change unter .docs/archive/ und wird nicht
    # mehr gelesen; die Ist-Spec steht auf der neuen Revision bzw. traegt den
    # Grabstein. Ab dann bricht die alte Revision wie bisher.
    "nach dem archivieren bricht die alte revision": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        ".docs/archive/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n",
    }, ["veraltete Revision"]),

    "nach dem archivieren bricht die entfernte anforderung": ({
        ".docs/specs/zugang/spec.md":
            "### Superseded: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n"
            "Superseded by: `req~zugang.rolle-entscheidet~1`\n"
            "\n### Requirement: Die Rolle entscheidet\n"
            "`req~zugang.rolle-entscheidet~1`\n",
        ".docs/archive/2026-12-03-rollen/specs/zugang/spec.md":
            "## REMOVED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n"
            "Superseded by: `req~zugang.rolle-entscheidet~1`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n",
    }, ["abgeloest"]),

    # Nur Umzug-offen-Verweise: kein Test zeigt auf das Ziel ~4, also zaehlt
    # die Anforderung als "ohne Verweis". Frueher stand "0 Verweise" in der
    # Zeile, die Summe schloss sie aber aus - Zeile und Summe widersprachen sich.
    "umzug offen: nur alte verweise zaehlt als ohne verweis": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-12-01-anmeldung-neu/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~4`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n",
    }, []),

    # Grabstein in der Ist-Spec, daneben ein liegengebliebenes offenes Delta,
    # das die Anforderung noch anhebt. Archiviert schlaegt offen: das Delta
    # belebt sie nicht wieder, beide Verweise brechen als abgeloest - nicht
    # der alte als "veraltete Revision" mit verschwiegenem Nachfolger.
    "ist-grabstein schlaegt offenes delta": ({
        ".docs/specs/zugang/spec.md":
            "### Superseded: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~1`\n"
            "Superseded by: `req~zugang.rolle-entscheidet~1`\n"
            "\n### Requirement: Die Rolle entscheidet\n"
            "`req~zugang.rolle-entscheidet~1`\n",
        ".docs/changes/2026-11-01-alt/specs/zugang/spec.md":
            "## MODIFIED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~2`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~1]\n"
                     "// [impl->req~zugang.ohne-anmeldung~2]\n",
    }, ["abgeloest", "abgeloest"]),

    # Ein liegengebliebenes REMOVED auf ~2, waehrend ~3 gilt: es entfernt
    # eine Revision, die es nicht mehr gibt, und zieht nichts um - wie ein
    # MODIFIED unterhalb des geltenden Stands. Verweise auf ~3 zaehlen normal.
    "veraltetes removed zieht nichts um": ({
        ".docs/specs/zugang/spec.md":
            "### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~3`\n",
        ".docs/changes/2026-11-01-alt/specs/zugang/spec.md":
            "## REMOVED Requirements\n\n### Requirement: Ohne Anmeldung kein Zugriff\n"
            "`req~zugang.ohne-anmeldung~2`\n",
        "a_test.go": "// [impl->req~zugang.ohne-anmeldung~3]\n",
    }, []),
}

# Faelle, die mit --require-tests laufen.
REQUIRE_TESTS = {"require-tests: 0 gescannte dateien bricht ab"}

# Erwartete Umzug-offen-Zaehler je Fall; fehlt ein Fall, wird {} erwartet - so
# haelt jeder alte Fall zugleich fest, dass er keinen Umzug meldet.
PENDING = {
    "umzug offen: ohne ist-spec gilt der einfuehrende change":
        {"backlog.plan-deploys": 1},
    "umzug offen: ist-revision loest auf, solange der change offen ist":
        {"zugang.ohne-anmeldung": 2},
    "umzug offen: zwischenrevision zweier offener deltas bricht":
        {"zugang.ohne-anmeldung": 1},
    "umzug offen: removed im offenen delta nennt nachfolger":
        {"zugang.ohne-anmeldung": 1},
    "umzug offen: nur alte verweise zaehlt als ohne verweis":
        {"zugang.ohne-anmeldung": 1},
}

# Erwartete "abgedeckt"-Zaehler: der Umzug zaehlt dort ausdruecklich nicht mit.
COUNTED = {
    "umzug offen: ist-revision loest auf, solange der change offen ist":
        {"zugang.ohne-anmeldung": 0},
    "umzug offen: vorgezogener test auf der delta-revision zaehlt":
        {"zugang.ohne-anmeldung": 1},
    "umzug offen: zwischenrevision zweier offener deltas bricht":
        {"zugang.ohne-anmeldung": 1},
    "umzug offen: removed im offenen delta nennt nachfolger":
        {"zugang.ohne-anmeldung": 0, "zugang.rolle-entscheidet": 1},
    "veraltetes removed zieht nichts um":
        {"zugang.ohne-anmeldung": 1},
}

# Der Bericht muss den haltenden Change nennen - sonst bleibt ein nie
# archivierter Change unsichtbar, und der Umzug wird stillschweigend Dauerzustand.
REPORT_CONTAINS = {
    "umzug offen: ohne ist-spec gilt der einfuehrende change": [
        "Umzug offen: 1 Verweis(e) auf ~1 (offen in 2026-11-26-plan) — "
        "2026-12-05-fixes hebt auf ~2",
    ],
    "umzug offen: ist-revision loest auf, solange der change offen ist": [
        "Umzug offen: 2 Verweis(e) auf ~3 (Ist-Spec) — "
        "2026-12-01-anmeldung-neu hebt auf ~4",
        "2 Verweis(e) mit Umzug offen bei 1 Anforderung(en)",
    ],
    "umzug offen: zwischenrevision zweier offener deltas bricht": [
        "2026-12-02-a-erster hebt auf ~4; 2026-12-02-b-zweiter hebt auf ~5",
    ],
    "umzug offen: removed im offenen delta nennt nachfolger": [
        "Umzug offen: 1 Verweis(e) auf ~3 (Ist-Spec) — "
        "2026-12-03-rollen entfernt sie, Nachfolger req~zugang.rolle-entscheidet~1",
    ],
    "umzug offen: nur alte verweise zaehlt als ohne verweis": [
        "1 Anforderungen, 0 Verweise aus 1 Testdatei(en), 1 ohne Verweis.",
    ],
    "ist-grabstein schlaegt offenes delta": [
        "req~zugang.ohne-anmeldung wurde abgeloest durch req~zugang.rolle-entscheidet~1",
    ],
}


def selftest() -> int:
    failures = []
    for name, (files, expected) in sorted(FIXTURES.items()):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, content in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            extra = ["contracttest"] if (root / "contracttest").is_dir() else []
            require_tests = name in REQUIRE_TESTS

            if expected == [ABORT]:
                # fail() schreibt nach stderr und beendet den Prozess selbst -
                # das gehoert hier abgefangen, nicht in der Ausgabe des
                # Selbsttests zu erscheinen.
                stderr = io.StringIO()
                try:
                    with redirect_stderr(stderr):
                        analyse(root / ".docs", root, extra, require_tests)
                    failures.append(f"  {name}: erwarteter Abbruch blieb aus")
                except SystemExit as e:
                    if e.code != 2:
                        failures.append(
                            f"  {name}: Abbruch mit Exit {e.code}, erwartet 2")
                continue

            definitions, counts, findings, scanned, pending = analyse(
                root / ".docs", root, extra, require_tests)
            records = analyse_records(root / ".docs", root / ".docs" / "records")
            findings = findings + (records[2] if records is not None else [])
            kinds = sorted(f.kind for f in findings)
            got_pending = {b: p[0] for b, p in pending.items()}
            got_counted = {b: counts[b] for b in COUNTED.get(name, {})}
            rendered = io.StringIO()
            report(definitions, counts, findings, scanned,
                   output=rendered, pending=pending)
            missing_text = [t for t in REPORT_CONTAINS.get(name, [])
                            if t not in rendered.getvalue()]
            if kinds != sorted(expected):
                failures.append(f"  {name}: erwartet {sorted(expected)}, bekommen {kinds}")
            elif got_pending != PENDING.get(name, {}):
                failures.append(f"  {name}: Umzug offen erwartet "
                                f"{PENDING.get(name, {})}, bekommen {got_pending}")
            elif got_counted != COUNTED.get(name, {}):
                failures.append(f"  {name}: Verweise erwartet "
                                f"{COUNTED.get(name, {})}, bekommen {got_counted}")
            elif missing_text:
                failures.append(f"  {name}: Bericht ohne {missing_text}")
            elif name == "zusatzquelle wird gelesen" and counts["zugang.ohne-anmeldung"] != 1:
                failures.append(f"  {name}: Verweis aus der Zusatzquelle nicht gezaehlt")
            elif name == "sauber, java" and counts["zugang.ohne-anmeldung"] != 1:
                failures.append(f"  {name}: *Test.java nicht gefunden oder target/ nicht "
                                 f"uebersprungen (erwartet 1 Verweis, gezaehlt "
                                 f"{counts['zugang.ohne-anmeldung']})")
            elif name == "sauber, swift" and (
                    scanned != 1 or counts["zugang.ohne-anmeldung"] != 1):
                failures.append(f"  {name}: *Tests.swift nicht gefunden (erwartet 1 Datei "
                                 f"und 1 Verweis, gezaehlt {scanned} und "
                                 f"{counts['zugang.ohne-anmeldung']})")
            elif name == "sauber, js" and counts["zugang.ohne-anmeldung"] != 1:
                failures.append(f"  {name}: *.test.mjs nicht gefunden (erwartet 1 Verweis, "
                                 f"gezaehlt {counts['zugang.ohne-anmeldung']})")
            elif name == "records: meeting ohne folgen" and (
                    records is None or records[1]["NWC-2026-08-11"][1] != 0):
                failures.append(f"  {name}: Meeting wurde nicht als Ziel mit 0 Folgen gezaehlt")
            elif name == "records: kein verzeichnis" and records is not None:
                failures.append(f"  {name}: Records-Pruefung haette uebersprungen werden muessen")
            elif name == "sauber" and scanned != 1:
                failures.append(f"  {name}: erwartet 1 gescannte Datei, gezaehlt {scanned}")
            elif name == "repo ganz ohne tests bleibt legitim" and scanned != 0:
                failures.append(f"  {name}: erwartet 0 gescannte Dateien, gezaehlt {scanned}")

    if failures:
        print(f"Selbsttest: {len(failures)} von {len(FIXTURES)} Faellen fehlgeschlagen.")
        print("\n".join(failures))
        return 2
    print(f"Selbsttest: {len(FIXTURES)} Faelle, alle gruen.")
    return 0


# ----------------------------------------------------------------- Aufruf

def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec-root", default=".docs",
                    help="Verzeichnis mit specs/ und changes/ (Vorgabe: .docs)")
    ap.add_argument("--source-root", default=".",
                    help="Wurzel, unter der Tests gesucht werden (Vorgabe: .)")
    ap.add_argument("--source", action="append", default=[], metavar="PATH",
                    help="zusaetzliches Verzeichnis mit Vertragsszenarien "
                         "ausserhalb von Testdateien; mehrfach erlaubt")
    ap.add_argument("--selftest", action="store_true",
                    help="nur die mitgelieferten Faelle pruefen, kein Repo lesen")
    ap.add_argument("--records-root", default=".docs/records",
                    help="Verzeichnis mit Personen- und Meeting-Datensaetzen "
                         "(Vorgabe: .docs/records); fehlt es, wird die "
                         "Records-Pruefung stillschweigend uebersprungen")
    ap.add_argument("--require-tests", action="store_true",
                    help="0 gescannte Testdateien bricht mit Exit 2 ab, auch "
                         "ohne testaehnliche Quellen")
    args = ap.parse_args()

    self_check()

    if args.selftest:
        sys.exit(selftest())

    spec_root = Path(args.spec_root).resolve()
    if not spec_root.is_dir():
        fail(f"FEHLER: --spec-root zeigt auf kein Verzeichnis: {args.spec_root}")

    definitions, counts, findings, scanned, pending = analyse(
        spec_root, Path(args.source_root).resolve(), args.source, args.require_tests)

    records = analyse_records(spec_root, Path(args.records_root).resolve())
    all_findings = findings + (records[2] if records is not None else [])

    report(definitions, counts, all_findings, scanned,
           records=(records[0], records[1]) if records is not None else None,
           pending=pending)
    sys.exit(1 if all_findings else 0)


if __name__ == "__main__":
    main()
