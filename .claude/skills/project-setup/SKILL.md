---
name: project-setup
version: 2
description: Ein neues Projekt oder einen Neuschrieb aufsetzen — elf Grundregeln unabhaengig von Sprache und Framework (Tech-Stack-Sparring mit Vorbild, erst beschreiben dann bauen, Grundgeruest, Logik im Backend, Eingaben an der Grenze, Schichtgrenzen als Test, Tests gegen echte Dienste, Geheimnisse, Schnittstellen, UI-Katalog, UI-Schichten) und die Reihenfolge vom Sparring bis zum ersten Feature. Triggers auf neues Projekt, neues Repo, Neuschrieb, Projektstart, Projekt aufsetzen, Projekt anlegen, Grundgeruest, Scaffold, Bootstrap, Vorbildprojekt, "wie fangen wir an", "was braucht ein neues Projekt", Storybook von Anfang an.
# GENERIERT aus personal/skills-ref/project-setup/ — nicht hier editieren; Aenderungen gehoeren nach ~/.claude/skills-ref/project-setup/.
source: personal-provider-ref
ref-hash: sha256:e731389b3171149bee2d915f9b508dcdde91c9ad88dd2429fcdb794c80a8eeda
---

# project-setup

Dieser Skill gilt, bevor in einem neuen Projekt oder einem Neuschrieb der erste Code entsteht. Er sagt,
was in jedem Projekt gleich ist. Das technische Wie steht in den Sprach-Skills, die Form der Notizen in
`docs` und `spec`.

Alle Beispiele stammen aus dem erfundenen Projekt `acme/shop` und zeigen nur die Form.

## Die elf Regeln

### Vor dem Code

**1. Tech-Stack mit dem User sparren und ein Vorbild nennen.** Das Sparring liegt vor dem ersten Change
und deckt auch die kleinen Bausteine ab: Datenbankzugriff, Migrationen, Router, Konfiguration,
Validierung, Logging, Testhilfen. Das Ergebnis ist ein ADR. Er nennt ein Nachbarprojekt, dessen Bausteine
uebernommen werden, und begruendet jede Abweichung vom Sprach-Skill.
Beispiel: `acme/shop` nimmt `acme/billing` zum Vorbild und uebernimmt dessen Migrationen und `./dev`.

**2. Nichts bauen, was nicht beschrieben oder gesparrt ist.** Beschrieben heisst: ein Change nach Skill
`spec`.
Beispiel: Beim Bau des Warenkorbs faellt auf, dass Gutscheine fehlen. Sie kommen als eigener Change, nicht
nebenbei in den Warenkorb.

**3. Das Grundgeruest steht vor dem ersten Feature.** Es besteht aus:

- `./dev` mit einem Pruefbefehl fuer alles, was vor dem Merge gruen sein muss
- Devcontainer, in dem `./dev` laeuft
- `CLAUDE.md` mit den Regeln des Repos und dem genannten Vorbild
- `.docs/` nach Skill `docs`
- CI, die denselben Pruefbefehl ruft und seine Schritte nicht nachbaut
- Review-Regeln unter `.claude/review/` nach den Skills `review-code` und `review-ui`

Beispiel: Der Workflow von `acme/shop` ruft `./dev check`. Kommt ein Linter dazu, aendert sich nur `./dev`.

### Backend

**4. Fachlogik und Berechtigung liegen im Backend.** Die Oberflaeche zeigt an und loest aus. Braucht sie
eine fachliche Aussage, liefert das Backend sie als Status oder Flag.
Beispiel: Das Backend liefert `state: "delivered"`. Die Oberflaeche rechnet das nicht aus den Sendungen
aus. Ein ausgeblendeter Knopf ersetzt keine Sperre im Backend.

**5. Eingaben von aussen werden an der Grenze geprueft und in feste Typen gewandelt.** Aussen ist jeder
Request, jede Nachricht, jede Datei und jede Antwort eines fremden Dienstes.
Beispiel: Der Endpunkt macht aus `"3"` eine Menge vom Typ `int` groesser null oder antwortet mit 400. Die
Fachlogik sieht nie den String.

**6. Schichtgrenzen prueft ein Test im Build.**
Beispiel: Ein Test liest die Importe und bricht den Build, sobald ein Handler SQL ausfuehrt.

**7. Tests laufen gegen echte Dienste.** Datenbank und Speicher laufen im Test wirklich. Ein Unit-Test ist
die Ausnahme und braucht einen Grund, etwa eine verzweigte Berechnung. Ersatzobjekte gibt es nur fuer
Dritte, die sich nicht lokal starten lassen.
Beispiel: Der Test legt eine Bestellung ueber die HTTP-Schnittstelle an und liest sie aus dem echten
PostgreSQL.

**8. Geheimnisse und Werte einer Installation stehen nie im Quellcode.** Das gilt auch fuer Tests,
Beispieldaten und Kommentare. Werte einer Installation kommen aus der Konfiguration, Geheimnisse aus dem
Geheimnisspeicher der Plattform.
Beispiel: Im Code steht `BASE_URL` als Variable und in Tests `shop.example.com`, nie der echte Hostname.

**9. Aendert sich eine Schnittstelle, ziehen beide Seiten gemeinsam nach.** Vertrag, Server und Client
aendern sich im selben Pull Request, ueber Repo-Grenzen in zusammengehoerenden. Ein Test haelt den Vertrag
fest, wo es geht.
Beispiel: Das Backend bekommt den Status `returned`. Das Schema im Frontend kennt ihn, bevor das Backend
ihn ausliefert.

### Oberflaeche

**10. Ab dem ersten Bildschirm gibt es einen Katalog.** Im Web ist das Storybook, in Swift eine
Katalog-App. Jeder Baustein und jede Seite hat eine Story pro Zustand, mindestens leer, laedt, Fehler und
gefuellt. Die Daten sind Beispieldaten; keine Story spricht mit dem Backend.
Beispiel: Die Seite „Bestellungen“ hat vier Stories und eine fuenfte mit sehr langen Kundennamen.

**11. UI-Bausteine trennen Fachlogik, Verdrahtung und Aussehen.**

| Schicht | Aufgabe | Beispiel |
|---|---|---|
| Fachlogik | Backend, sonst ein Modell ohne UI-Code und mit Tests | „laeuft in 18 Minuten ab“ aus einem Zeitstempel |
| Container | laedt Daten, fuehrt Aktionen aus, navigiert; duenn | Route `/orders` |
| Komponente | bekommt alles ueber Props, meldet Absichten ueber Callbacks | `OrderListView` mit `onOpen(id)` |
| Aussehen | Tokens und Grundbausteine | Farbe `danger` statt `#c00` |

Eine Komponente laedt nichts und navigiert nicht. Sie haelt nur fluechtigen UI-Zustand wie Hover oder
Fokus. Was eine Story zeigen soll, etwa eine aufgeklappte Zeile, kommt ueber Props.

## Reihenfolge beim Projektstart

1. **Vorhaben klaeren.** Festhalten, wer das Ergebnis nutzt, welches Problem es loest, was die erste
   Fassung kann und was bewusst draussen bleibt. Qualitaetsziele stehen als messbarer Wert, zum Beispiel
   „Suche antwortet in unter 300 ms“. Sind Fragen offen, fuehrt sie eine Karte nach Skill `wayfinder`.
2. **Tech-Stack sparren** (Regel 1). Vorher den Sprach-Skill und die Nachbarprojekte lesen. Hier auch
   entscheiden, was diese Regeln offen lassen: exakte Versionen oder Bereiche, Linter und Formatter,
   Ausloeser der CI. Ergebnis als ADR.
3. **Repo schneiden.** Nur Teile anlegen, die die erste Fassung braucht. Namen in kebab-case; bei mehreren
   Repos `{projekt}-{teil}`, zum Beispiel `shop-backend`.
4. **Grundgeruest bauen** (Regel 3). Es ist fertig, wenn der Pruefbefehl lokal und in der CI gruen ist.
5. **Schichten festlegen** und den Test dafuer schreiben (Regel 6), solange es kaum Code gibt.
6. **Mit Oberflaeche:** Tokens, Grundbausteine und Katalog einrichten (Regel 10 und 11), dann der erste
   Bildschirm.
7. **Erstes Feature** als Change, einmal durch alle Schichten, mit Test gegen echte Dienste.

Bestand wird nicht eigens umgebaut. Er wird dort nachgezogen, wo ein Pull Request ihn ohnehin anfasst.

## Wo es weitergeht

Nicht jeder Skill liegt in jedem Repo; fehlt einer, gilt nur die Regel oben.

| Thema | Skill |
|---|---|
| Sprache und Framework | `golang`, `java`, `typescript`, `react`, `solid`, `astro`, `native-rust-app` |
| Katalog und UI-Schichten im Code | `react` bzw. `solid` → `rules/convention-container-view.md` |
| Bauen und Pruefen ueber `./dev` | `build` |
| Notizen, ADR | `docs` |
| Change, Anforderung | `spec` |
| Offener Weg | `wayfinder` |
| UI entwerfen | `design` |
| Review-Regeln und Pruefung vor dem Merge | `review-code`, `review-ui` |
