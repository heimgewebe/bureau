# HEIMGEWEBE-FORGEJO-V1

Stand 2026-12-03. Nutzerauftrag: Forgejo als produktive Open-Source-Plattform für den Vibe-Coding-mit-Kids-Kurs einführen und den realen Betrieb als ergebnisoffene GitHub-Migrationsstudie nutzen. Der Kurs hat eigenständigen Nutzen; eine Komplettmigration ist eine Option, keine Vorentscheidung.

## Entscheidungen und Grenzen

- Jeweils aktuelle stabile Forgejo-Version (17.x als Ausgangspunkt; Patchstand und Support vor Auslieferung upstream verifizieren), exakt reproduzierbar pinnen; regulären Upgradepfad testen, nächste LTS nach gleicher Eignung bewerten. Keine vorsorgliche Bindung an ältere LTS.
- Bevorzugter Betriebsort commonserver, unabhängig vom Heim-PC. Vorhandene Betriebs-, Proxy-, DNS- und Backup-Konventionen verwenden; SQLite als Startkandidat, sofern Konsistenz und Last passen. Keine neuen Schlüsselverwaltungsdienste, Identitätsplattformen, Datenbanken oder generische Forge-Abstraktion ohne belegten Bedarf.
- Geschlossene Registrierung, private Kursprojekte, pseudonyme Konten oder bestehende Kursoberfläche; keine Altersgrenzen von KI-Diensten umgehen. Rechtsgrundlage, gegebenenfalls Zustimmung der Sorgeberechtigten, Anbieterbedingungen, Auftragsverarbeitung, Löschung und Export vor echten Kinderdaten klären. Synthetische Teilnehmerdaten für Tests. Keine Spiegelung von Kursdaten zu GitHub.
- Kursausführung strikt von privilegierten Heimgewebe-Runnern, produktiven Zugangsdaten, Host-Docker-Socket und fremden Kursprojekten trennen. Keine schwere CI/KI-Last auf commonserver ohne Bedarf und Ressourcenbeleg.
- Bestehende produktive GitHub-Repositories bleiben maßgeblich; pro Repo genau eine schreibende Quelle. Keine irreversible oder massenhafte Migration durch dieses Vorhaben.
- Commonthing-P0 und Day2-Konvergenz haben Ressourcenvorrang. Vor jeder Mutation frische Git/PR/Lease/Runtime-Prüfung; T001 ist kleine disjunkte Bestandsaufnahme; T002–T006 zunächst geplant, nach verifiziertem Vorgänger und Nichtkollision gezielt ausführbar machen. Keine fremden Arbeitspfade oder laufenden Dienste verändern.
- Grabowski alleiniger primärer Writer; Maulwurf nur autorisierter nichtkonkurrierender Fallback. Bureau koordiniert, Chronik hält Entscheidungen/Evidenz; keine neue Steuerungsebene.

## Ausgangsevidenz

Historische Live-Momentaufnahme 03.12.2026: commonserver SSH erreichbar; 7945 MiB RAM gesamt, 5731 MiB verfügbar, kein Swap belegt; Root-Dateisystem 251 GiB, 144 GiB verfügbar; Docker, containerd und restic-rest-server aktiv. Kein konsistentes Forgejo-Backup, keine Installation und keine Kapazitätsgarantie nachgewiesen. Vor Nutzung erneut messen. Forgejo Stable-Patchstand erneut über upstream prüfen.

Bureau-Kandidat candidate-33afc29fe35ecab4ac48a21a, Event 23348, korrigiert gegenüber 23338, Assessment promote ohne exakte Duplikate. Chronik-Entscheidung heimgewebe-forgejo-v1-course-and-migration-decision-20261203, Event sha256:6cba02f72bfcb92284f6b6b98d1cc46d9934b8fdaced15b952e34831bf2fa00a, committed readback. Planregistrierung ist keine Deployment-Freigabe.

## Arbeitspakete

| Task | Abhängigkeit | Ergebnis und Abnahme |
|---|---|---|
| T001 | keine | Aktuelle Host-/Dienst-/Backup- und Kapazitätslage; bestehende Kurs-/Schauwerk-Architektur aus Primärquellen, GitHub-API/CI-Abhängigkeiten und benötigte Forgejo-Funktionen; kleinster tragfähiger Installations-, Zugangs-, Isolations- und Rückfallpfad. Dokumentierter Befund; keine Produktionsmutation. |
| T002 | T001 | Reproduzierbar gepinnte Stable-Installation, bestehender HTTPS-Zugang, private Testprojekte, geschlossene Registrierung; Clone/Push/Pull mit Testkonto, kontrollierter Neustart, konsistentes Backup und Restore in getrenntem Testziel einschließlich Metadaten/Anhängen, andere Dienste unverändert; regulärer Update-/Rückfallpfad. |
| T003 | T002 | Synthetischer Teilnehmer auf Browser/Tablet: Projekt anlegen, bearbeiten, Vorschau, Version wiederherstellen, exportieren, löschen; keine fremden Kursdaten/Produktionsressourcen erreichbar. Alters- und Datenschutzbedingungen vor echten Teilnehmerdaten geklärt. |
| T004 | T002 | Grabowski autonom: Auftrag, Branch, Änderung, Test, PR, Review, Merge, nutzbares Ergebnis und Fehler/Wiederaufnahme auf isoliertem Repo. Bestehende Git-Werkzeuge nutzen, nur konkret fehlende Forge-Funktionen ergänzen. |
| T005 | T003, T004 | Ein nichtkritisches bestehendes Repo probeweise importieren, Git-Historie, Issues/PRs/Kommentare, Releases/Assets und Metadaten inventarisieren und vergleichen. CI/Review/Deployment und Recovery erproben, Rückfall testen. Keine schreibende Doppelsynchronisation und kein endgültiger Produktiv-Cutover. |
| T006 | T005 | Gemessene Entscheidung: Kurs-only, Teilmigration oder Komplettmigration empfehlen, verbleibende Lücken, Übergangs- und Rückfallkosten ausweisen. Weitergehende produktive Migration separat entscheiden. |

## Vergleichsmessung

Mindestens drei vergleichbare Aufgaben auf beiden Plattformen: PR/Review, CI/Deployment, fehlerhafte Ausführung mit Wiederaufnahme. Vergleichbare Änderungen, Modelle und Testanforderungen wählen. Erfolg, Durchlaufzeit, menschliche Eingriffe, Modell-/Runner-Kosten soweit beobachtbar, Plattformfehler, Nacharbeit und Wartungsaufwand erfassen. Realer Upgrade- und Backup-/Restore-Test gehören dazu. Kleine Stichprobe nicht verallgemeinern.

Nutzwertgewichtung (Vorschlag, 0–5): Integration 20 %, Unabhängigkeit 15 %, Betriebsaufwand 15 %, Gesamtkosten 10 %, Recovery 10 %, Ökosystem 5 %, Open Source/Governance 15 %, Kursnutzen 10 %. Altersgeeigneter Zugang ist Muss-Anforderung für den Kurs; Datenintegrität, notwendige Zugriffsgrenzen, Wiederherstellbarkeit und korrekte produktive Abläufe sind nicht kompensierbare Muss-Anforderungen für Migration. Komplettmigration nur empfehlen, wenn benötigte Integrationen ersetzt oder nachweislich entbehrlich sind und der gemessene Gesamtaufwand einschließlich Wartung, Migration und Störungen vertretbar ist. Keine erfundene Amortisationsgrenze; proprietäre Spiegel optional.

Abnahme anhand aktiver Version und tatsächlicher Ende-zu-Ende-Funktion, nicht Merge/CI/Health allein. Offene Voraussetzungen im vorhandenen Bureau fortschreiben, keine parallele Registry. Quellen: https://forgejo.org/releases/ und https://forgejo.org/docs/latest/admin/upgrade/.
