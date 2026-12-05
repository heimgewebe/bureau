# Bureau Runtime Refresh v1

## Zweck

`bureau-runtime-refresh` schließt die Verzögerung zwischen einer verifizierten Änderung auf
`heimgewebe/bureau` `main` und dem installierten, unveränderlichen Bureau-Release samt
kanonischem read-only Registry-Snapshot. Der Pfad ersetzt weder GitHub-Merge-Autorität noch
Grabowski-Leases und verändert niemals den konventionellen Checkout
`~/repos/bureau`.

Der Installer veröffentlicht zwei gleich gebundene Launcher:

- `~/.local/bin/bureau`
- `~/.local/bin/bureau-runtime-refresh`

Beide prüfen vor dem Import den SHA-256 des Deployment-Manifests und laden ausschließlich
das im Manifest gebundene immutable Release.

## Regulärer Refresh ohne Bureau-TaskSpec

Für gewöhnliche Releases von geschütztem `main` ist die reservierte Grabowski-Operation
bereits die zweckgebundene Mutationsautorität. Mit kompatiblen installierten Versionen
beider Komponenten gilt:

1. `bureau-runtime-refresh observe`
2. `bureau-runtime-refresh prepare-intent --candidate ~/.local/state/bureau/runtime-refresh/latest-observation.json`
3. `grabowski_task_start` mit `host=heim-pc`, `resume_policy=never` und `argv`:
   `grabowski-bureau-runtime-refresh-apply --intent <intent-path> --expected-intent-sha256 <intent-sha256>`.
4. Terminalen Task und Ergebnis lesen; die bestehenden nativen Lease-Abschlussoperationen
   geben ausschließlich die exakt an diese Ausführung gebundenen Ressourcen frei.

Der Intent ohne `--approval-task-id` hat `authority_mode=reserved_executor`. Der installierte
Bureau-Validator prüft kanonisches Repository, Pflicht-CI-Policy, Pfade und Ressourcenumfang.
Grabowski leitet Owner und tatsächliche Executor-Unit serverseitig ab. Die Live-Beobachtung,
Create-only Attempt-Ledger, immutable Installation und Readback bleiben unverändert.
Die vorhandene Lease-Metadatenbindung `executor_unit` ist die reservierte
Operator-Attestierung: Grabowski #1936 verbietet dieses Feld und den vorhandenen
Prelaunch-Acquisition-Marker in der öffentlichen Resource-Acquire-Schnittstelle.
Nur der serverseitige reservierte Start bindet die tatsächliche Executor-Unit.
Bureau verlangt zusätzlich den exakten `intent_sha256` und die tatsächliche
Unit des aufrufenden Prozesses. Ein generischer Task ohne servergebundene
Executor-Leases kann daher keinen Effekt starten. Wie bei allen Operatorpfaden
bleibt ein direkt privilegierter Host-/Datenbankzugriff außerhalb dieser
API-Autoritätsgrenze; es wird kein zweites Autoritätssystem eingeführt.
Der Routinepfad liest oder verändert keine TaskSpec-Autorität und erzeugt keinen Standby.
Unklare Ergebnisse bleiben gesperrt; es gibt keinen automatischen Installer-Retry.

Während des Versionsübergangs ist der explizite historische Pfad mit `--approval-task-id`
weiterhin kompatibel. Die folgenden TaskSpec-/Consumption-/Closeout-Abschnitte gelten
nur für diesen Pfad und historische Spezialverträge. Ein älterer Grabowski-Executor
akzeptiert den Routine-Intent nicht; er ist zuerst kompatibel zu aktualisieren.

## Wahrheits- und Autoritätsgrenzen

| Aussage oder Effekt | Autorität |
| --- | --- |
| aktueller `main`-Commit, zugehöriger Merge-PR, Pflicht-CI | GitHub |
| aktuell installierter Commit, Paket- und Snapshot-Hashes | Bureau-Deployment-Manifest und Runtime-Identity |
| aktuelle Runtime-Autoritäts-Task, Revision, Zustand und Verbrauch | autoritative Bureau-StateStore-TaskSpec; ein installierter Registry-Snapshot ist dafür niemals hinreichend |
| expliziter Ziel- und Zeitrahmen | create-only Runtime-Refresh-Intent |
| Wirkungserlaubnis für Routine-Runtime-Mutationen | exakter kanonischer Intent, reservierter Grabowski-Executor und live, exakt executor-/intentgebundene Leases; historische explizite TaskSpec-Verträge behalten ihre jeweilige Autoritätsprüfung |
| Konfliktfreiheit der Effektpfade | live gelesene Grabowski-Leases |
| eigentliche Installation | bestehender immutable Bureau-Installer |
| Erfolg | Receipt plus Manifest-, Launcher-, Paket-, Snapshot- und CLI-Readback |

Für neue oder kanonisch auf `operator` migrierte Runtime-Refresh-TaskSpecs genügt die typisierte Operator-Freigabe. Bereits publizierte TaskSpecs, die in `execution.approval.required_level` ausdrücklich `break_glass` verlangen, behalten dagegen dieses strengere Gate: Ein Operator-Claim wird für sie absichtlich fail-closed abgelehnt, bis die Autorität über den kanonischen Migrationspfad aktualisiert ist. Es gibt keine implizite Abschwächung historischer Autoritäten.

Nicht behauptet werden:

- allgemeine oder dauerhafte Deploy-Autorität;
- automatische Merge-Autorität;
- Modellverständnis oder externe Identität des Intent-Autors;
- sichere Wiederholbarkeit nach einem unklaren Effekt;
- semantische Richtigkeit jeder Registry-Aussage;
- zukünftige Runtime-Gesundheit.

Eine Autoritäts-TaskSpec ist nur zulässig, wenn ihr strukturierter
`metadata.runtime_refresh_authority`-Vertrag eine vom tatsächlich ausführenden Runner
unterstützte Vertragsgeneration deklariert. Der Legacy-Modus `single-use-target-bound`
bleibt nur für Authorities ohne `source_precondition` gültig. Sobald eine
Source-Precondition verpflichtend ist, muss der Modus
`single-use-target-bound-source-precondition-v1` lauten. Ein älterer Runner, der diese
Generation nicht kennt, lehnt sie vor Intent- oder Runtime-Wirkung ab; ein neues
sicherheitskritisches Feld kann damit nicht mehr still unter einer alten
Vertragsgeneration ignoriert werden.

Unabhängig von der Generation muss der Vertrag `runtime_mutation`, den
Write-Claim `component.bureau.runtime`, die erlaubten Zustände `ready` und `active`, die
Bindung `candidate.target_sha256` sowie das Verbot fremder Task- und historischer
Target-Substitution enthalten. Prosa, Acceptance-Text und ein alter Registry-Snapshot
ersetzen keinen dieser maschinenlesbaren Werte.

## Zustandsmaschine

### 1. `observe`

`observe` liest das aktive Deployment-Manifest und GitHub. Wenn `main` neuer ist, muss
exakt ein zugehöriger, gemergter PR vorliegen. Dessen Merge-Commit muss exakt `main`
entsprechen, die Base muss `main` sein und beide Pflichtchecks müssen den Zustand
`SUCCESS` haben:

- `validate (3.10)`
- `validate (3.12)`

`SKIPPED`, `NEUTRAL`, fehlende, laufende und fehlgeschlagene Checks sind nicht grün.
`main` wird nach der PR- und CI-Prüfung erneut gelesen. Eine Änderung während der
Beobachtung blockiert den Kandidaten.

Mögliche Zustände:

- `already_current`: Runtime und `main` stimmen überein;
- `candidate`: exakt gebundener, innerhalb des Freshness-SLO liegender Kandidat;
- `alert`: exakt gebundener Kandidat oberhalb des SLO;
- `blocked`: uneindeutiger Merge, CI-Problem, Drift oder fehlende Evidenz.

Die Beobachtung trägt `target_sha256` und `observation_sha256` und wird create-only im
State-Root archiviert. `latest-observation.json` ist nur eine atomare Projektion.

```bash
bureau-runtime-refresh observe
```

Standard-State-Root:

```text
~/.local/state/bureau/runtime-refresh
```

Standard-SLO: 5.400 Sekunden.

### 2. `prepare-intent`

Nur `candidate` und `alert` können einen Intent erzeugen. Der Intent bindet:

- Repository, Merge-PR, Merge- und Head-Commit;
- Pflichtchecks und Zielhash;
- derzeit installierten Commit und Manifest-Hash;
- Prefix, Bin-Verzeichnis, isolierten Workspace und State-Root;
- die autoritative Bureau-TaskSpec mit exakter Task-ID, Revision und Digest sowie dem Single-Use-Vertrag für `runtime_mutation`;
- Nonce, Erzeugungs- und Ablaufzeit;
- alle erforderlichen Grabowski-Ressourcen.

Standardgültigkeit: 900 Sekunden; maximal 3.600 Sekunden.

```bash
bureau-runtime-refresh prepare-intent \
  --candidate ~/.local/state/bureau/runtime-refresh/latest-observation.json \
  --approval-task-id '<exact Bureau task id>'
```

`prepare-intent` verweigert bereits die Erzeugung, wenn Zielhash oder autoritative
Taskbindung fehlen oder nicht exakt zusammenpassen. Humanes Break-Glass ist dabei bewusst
kein Autoritätseingang. Der Intent ist trotzdem keine alleinige Wirkungserlaubnis: `apply`
revalidiert die autoritative TaskSpec, bindet sie per CAS an Target und Intent und verlangt
zusätzlich den konkreten Grabowski-Executor sowie die live Grabowski-Leases.

Unmittelbar vor dem create-only Intent liest `prepare-intent` außerdem
`approval_task_id` über die typisierte `StateStore.task_spec()`-API. Die aktuelle
TaskSpec muss die exakte Task-ID, eine positive Revision samt Digest, einen erlaubten
nichtterminalen Zustand und den oben beschriebenen Single-Use-Vertrag besitzen. Sie darf
weder bereits an einen anderen Target/Intent gebunden noch verbraucht oder durch einen
`runtime_closeout` geschlossen sein. Revision, TaskSpec-Digest und `contract_mode` sowie der exakte StateStore-Pfad werden
in den Intent aufgenommen. Fehlt die autoritative TaskSpec, ist sie
terminal/supersedet, semantisch falsch oder widerspricht sie dem Snapshot, endet der Aufruf
vor einer Intent-Datei. Die Registry-Projektion kann eine Task auffindbar machen, begründet
aber keine Runtime-Autorität.

### 3. Grabowski-Leases

Vor `apply` müssen alle im Intent genannten Ressourcen atomar mit demselben Owner geleast
sein. Typisch sind:

```text
path:~/.local/bin/bureau
path:~/.local/bin/bureau-runtime-refresh
path:~/.local/share/bureau
path:~/.local/state/bureau/runtime-refresh
path:~/.local/state/bureau/runtime-refresh/workspaces/<main-commit>
```

Die tatsächlichen Werte sind die kanonischen absoluten Pfade aus
`required_resource_keys` des Intents.

`apply` vertraut keiner frei übergebenen Ressourcenliste. Es liest unmittelbar vor der
Wirkung die private Grabowski-Datenbank
`~/.local/state/grabowski/resources.sqlite3` read-only und verlangt:

- genau eine Metadatenzeile `resource_lease_contract_version=1`;
- jede exakte Ressourcenzeile vorhanden;
- identischer Owner;
- gültige Zeitordnung und mindestens zehn Minuten Restlaufzeit;
- gültiger Metadaten-SHA-256;
- private, reguläre, nicht verlinkte Datenbank im Besitz des aktuellen Nutzers.

Der Lease-Vertrag ist absichtlich vom aggregierten Grabowski-Datenbankschema getrennt.
Neue Tabellen oder Indizes dürfen dessen `schema_version` erhöhen, ohne den Refresh zu
blockieren, solange die von Bureau gelesene `metadata`-/`leases`-Projektion weiterhin
explizit als Vertrag 1 publiziert wird. Fehlende, mehrdeutige, beschädigte oder unbekannte
Vertragsversionen blockieren vor dem ersten Zugriff auf Lease-Zeilen und liefern eine
begrenzte Recovery-Diagnose; Tabellenform allein begründet keine Kompatibilität.

Der Datenbankpfad ist im installierten CLI nicht überschreibbar. Testcode kann die
Prüffunktion mit einer synthetischen Datenbank aufrufen. Die beobachteten Aggregat- und
Lease-Vertragsversionen werden beide in die Lease-Bindung und damit in das
Ergebnisreceipt aufgenommen.

### 4. `apply`

`apply` prüft zuerst den Intent-Digest und liest erneut die aktuelle autoritative
TaskSpec. Es verlangt exakt die im Intent gespeicherte Revision
und denselben Digest. Bereits verbrauchte Autorität, terminaler/supersedeter Zustand,
Target-Bindung eines anderen Intents oder jede TaskSpec-Revision dazwischen blockiert vor
Observation, Attempt-Receipt und Runtime-Wirkung. Zusätzlich muss der im Intent gebundene
`contract_mode` der aktuellen Authority-Generation entsprechen. Dieser Generationstest gilt
nicht nur im frischen `apply`, sondern bereits bei der Target-Bindung und vor der erstmaligen
Consumption eines vorhandenen erfolgreichen Results. Ein historischer Intent ohne
`contract_mode` darf ausschließlich den Legacy-Modus ausführen; eine neuere
Source-Precondition-Generation blockiert damit auch Result-Reuse vor StateStore-Wirkung.
Erst danach werden Ablaufzeit und
Live-Leases geprüft. Anschließend wird GitHub erneut beobachtet. Zielhash, `main`,
Pflicht-CI sowie installierter Ausgangscommit und Manifest-Hash müssen unverändert sein.

```bash
bureau-runtime-refresh apply \
  --intent <intent-path> \
  --lease-owner <grabowski-owner> \
  --lease-task-id <grabowski-task-id>
```

Der Runner:

1. bindet die noch unverbrauchte TaskSpec über `StateStore.put_task_spec()` und
   Revision-CAS an Task-ID, ursprüngliche Autoritätsrevision/-digest,
   `target_sha256` und `intent_sha256`;
2. liest diese Bindung über `StateStore.task_spec()` unverändert zurück;
3. legt für `target_sha256` ein create-only Startreceipt an;
4. klont ausschließlich `main` in den intentgebundenen Workspace;
5. verlangt `origin/main == intent.main_commit`;
6. checkt exakt diesen Commit detached aus und verlangt einen sauberen Status;
7. startet den bestehenden immutable Installer mit exakt gebundenem Prefix, Bin-Pfad und Runtime-Refresh-Intent; der historische CLI-Name `--approval-intent` bleibt nur als Kompatibilitätsschreibweise bestehen;
8. liest Manifest, alle Launcher, Paketbaum, Registry-Snapshot,
   `bureau --json check` und `bureau --json runtime-identity` zurück;
9. schreibt ein create-only Ergebnisreceipt;
10. bindet den erfolgreichen Verbrauch per TaskSpec-CAS dauerhaft an ursprüngliche
    Autoritätsrevision/-digest, Task-ID, Target, Intent und den finalen `result_sha256`
    und liest ihn aus der TaskSpec zurück;
11. entfernt nur nach bewiesenem Erfolg und Consumption-Readback den eigenen Workspace.

Die Target-Bindungs-CAS ist die letzte Autoritätsoperation vor Attempt- und Runtime-Wirkung.
Scheitert die Consumption-CAS nach einem physisch erfolgreichen, immutable gelesenen
Result, bleibt das Result kanonisch erhalten und der Workspace wird bewahrt. Ein erneuter
Aufruf darf dann ausschließlich dasselbe digestgültige Result gegen dieselbe Task-/Target-/
Intent-Bindung konsumieren; Installer, Source-Checkout und Runtime-Wirkung werden nicht
wiederholt. Ein abweichender oder manipulierter Result-/Consumption-Digest blockiert.

Der konventionelle Checkout wird nicht gelesen, aktualisiert, zurückgesetzt, gestasht,
gesäubert oder entfernt.

## Einmaligkeit und unklare Ergebnisse

Die Effektledger sind nach `target_sha256`, nicht nach Intent, adressiert. Mehrere vor der
Target-CAS erzeugte Intents derselben Task für dasselbe exakte Ziel teilen daher einen
Versuch. Ein vorhandenes terminales Ergebnis wird nur nach Digestprüfung und exakter
Task-/Target-/StateStore-Bindung zurückgegeben; ein Startreceipt ohne Ergebnis wird als
`unclear_existing_attempt` gemeldet. Erfolgsreplay ist wirkungsfrei. Dieselbe konsumierte
Single-Use-Autorität kann weder für einen späteren Target-Hash noch für eine fremde Task
verwendet werden.

Nach Beginn der Installerphase führt jeder Timeout, unerwartete Abbruch oder ungültige
Readback zu `unclear`. Der Workspace bleibt erhalten. Es gibt keinen Retry und keine
Selbstheilung. Ein neuer Intent für denselben Zielhash darf keinen zweiten Effekt starten.

Eine Fortsetzung ist erst nach einer gesonderten, operatorautorisierten Reconciliation
zulässig, die den realen Manifest-, Launcher-, Paket- und Snapshotzustand beweist. Dieser
Vertrag implementiert absichtlich keine automatische Reconciliation.

## Receiptgebundener Closeout ohne Bureau-Run

Der erfolgreiche No-Run-Closeout wird über den reservierten TaskSpec-Idempotency-
Namensraum `runtime-refresh-no-run-closeout:<task>:<result>` geschrieben. Generische
TaskSpec-Mutationen dürfen diesen Namensraum nicht belegen; beim Replay authentifiziert
sein unveränderlicher Mutation-Receipt die ursprüngliche Closeout-Revision samt
vollständiger Acceptance-Kapsel. Ein frei gesetztes `source`-Label ist dafür ausdrücklich
keine Autorität.

Ein Runtime-Refresh kann als Bootstrap stattfinden, bevor die neue Runtime einen normalen
Bureau-Claim bilden kann. Nur für eine solche bereits erfolgreiche Single-Use-Autorität
existiert `closeout-authority`. Der Befehl erzeugt keinen nachträglichen Claim, keine
Reservation und keinen synthetischen Run. Sobald irgendein Bureau-Run für die Task
existiert, verweigert er den No-Run-Pfad zugunsten des normalen Run-Closeouts.

```bash
bureau-runtime-refresh --state-root ~/.local/state/bureau/runtime-refresh \
  closeout-authority \
  --approval-task-id '<exact task id>' \
  --target-sha256 '<exact target digest>' \
  --intent-sha256 '<persisted intent digest>' \
  --result-sha256 '<terminal deployed result digest>'
```

Vor der einzigen TaskSpec-Wirkung werden konsistent geprüft:

- aktuelle autoritative TaskSpec und strukturierter Single-Use-Vertrag;
- exakte Task-, ursprüngliche Revision-/Digest-, Target-, Intent- und Consumption-Bindung;
- persistierter digestgültiger Intent und dessen exakte Task-, Source- und Target-Bindung;
- kanonisches `deployed`-Result mit `effect_started=true` und exaktem Result-Digest;
- bounded, digestverifizierte Intent-/Result-Historie derselben `approval_task_id`: der
  angeforderte Effekt muss genau einmal vorkommen und **jede weitere** historische
  `effect_started=true`-Wirkung blockiert als `authority-closeout-historical-multi-use`;
- erneuter immutable Manifest-, Launcher-, Paket-, Registry-, `check`- und
  `runtime-identity`-Readback, bytegleich zur Result-Evidenz;
- `StateStore.integrity()` und vollständiger Event-/TaskSpec-Replay gegen die aktuelle Projektion;
- Abwesenheit jedes Bureau-Runs für diese Task;
- Freigabe aller exakt im Resultreceipt gebundenen Grabowski-Leases aus demselben
  Lease-Store und unverändertem Lease-Vertrag;
- vollständige Abdeckung der eingefrorenen TaskSpec-Acceptance durch den strukturierten
  `metadata.runtime_refresh_authority.no_run_closeout_acceptance`-Vertrag. Dieser muss
  exakt dieselben Criterion-IDs führen. Jedes Kriterium benennt unter dem spezialisierten
  Verifier `runtime-refresh-no-run-evidence-v1` die dafür erforderlichen bereits geprüften
  Evidenzklassen. Ein erfolgreicher Deploy ist daher kein Ersatz für ein zusätzliches
  fachliches Sicherheitskriterium.

Bei einer Authority mit `source_precondition` muss mindestens ein Acceptance-Kriterium
explizit die Evidenzklasse `source-precondition` verlangen. Die geschützten Registry-
Bootstrap-Authorities führen deshalb für jedes eingefrorene Kriterium ein explizites
`no_run_closeout_acceptance`-Mapping. Außerdem müssen historischer
Intent und Result genau diese Source-Precondition samt Observation-/Ancestry-/Runtime-
Identity-Evidenz tatsächlich gebunden haben. Fehlt das im historischen Runnervertrag,
blockiert der Closeout als `authority-closeout-source-precondition-unproven`; die später
beobachtete physische Runtime-Konvergenz wird nicht rückwirkend zur Gate-Evidenz erklärt.

### Automatischer Standby-Nachfolger nach verifiziertem Closeout

Der CLI-Befehl `closeout-authority` registriert nach einem erfolgreichen, verifizierten
Closeout genau **einen** Standby-Nachfolger (`create_successor_standby=True`; die
Python-Funktion ist standardmäßig opt-in, historische Aufrufer bleiben unverändert). Das
ersetzt den bisherigen One-File-Protected-Git-PR samt manueller Intake-/Adoption-/Aktivierung
pro Release; die Single-Use-Zielbindung bleibt unverändert erhalten.

- Nur für Authorities mit `source_precondition`, nur nach `verified`-Closeout derselben
  Result-/Lease-Bindung, erneutem Readback und Lease-Release. Fehlgeschlagene, unklare,
  unverbrauchte oder nicht passende Ergebnisse erzeugen keinen Nachfolger; Incident-Closeouts
  ebenfalls nicht.
- Der frisch gelesene Deployment-Manifest-Digest, `source_commit` und die kanonische
  Registry-Identität müssen exakt zum Closeout passen
  (`authority-successor-identity-mismatch`).
- Der Nachfolger ist `ready`, ungebunden und unverbraucht, trägt eine deterministische ID
  `BUREAU-RUNTIME-REFRESH-STANDBY-<deployed-commit[:12]>`, die frische
  Source-Precondition (Commit, Manifest-Digest, Registry-Commit), den unveränderten
  No-Run-Acceptance-Vertrag und den reservierten Executor-Vertrag. Weder `operator_intake`
  noch frühere `runtime_closeout`-/Consumption-/Binding-Evidenz werden kopiert; die
  Metadaten enthalten nur den Authority-Vertrag, den Executor-Kontext und eine knappe
  Provenienz. `metadata.runtime_execution_context` wird exakt und unverändert vom Vorgänger
  übernommen, nie erzeugt oder umgeschrieben; fehlt er (oder ist er kein nichtleeres Objekt),
  wird kein Standby angelegt (`successor_standby={status: not_applicable, reason:
  missing-execution-context}`, verifizierter Closeout bleibt bestehen), da ein solcher
  Nachfolger vom reservierten Grabowski-Start abgelehnt würde und keine Nutzbarkeit zusichern darf.
- Registrierung über `StateStore.put_task_spec()` (CAS `expected_revision=None`,
  Idempotenzschlüssel pro Nachfolger-ID) mit Readback. Ein Replay des bereits verifizierten
  Vorgängers stellt einen fehlenden Nachfolger (Crash zwischen Closeout und Registrierung)
  idempotent wieder her. Existiert der Nachfolger, muss seine Revision 1 exakt dem
  deterministischen Spec entsprechen (sonst `authority-successor-drift`); spätere legitime
  Fortschreibung ist kein Drift.
- Keine neue Runtime-Wirkung, kein Timer, keine Queue, kein Daemon. Beobachtung, Intent
  und Executor bleiben beim bestehenden Grabowski-/ChatGPT-Operator; der lokale read-only
  systemd-Operator erhält keine Effektautorität. Ein erzeugter Standby beweist keinen
  vollständig unbeaufsichtigten End-to-End-Betrieb.

Die Acceptance-Klassen `protected-publication-adoption` und `registry-resource-intake` werden nicht pauschal aus erfolgreichem Runtime-Readback abgeleitet. Erstere revalidiert den exakten historischen Protected-PR-Merge und den unverwechselbaren `legacy-seed-exact`-Receipt der Missing-only-Adoption. Letztere liest den resultgebundenen kanonischen Registry-Snapshot, bindet die erwartete Repository-Resource feldgenau und fuehrt die typisierte Candidate-Intake-Klassifikation gegen genau diesen Snapshot aus.

Nur dann setzt ein einziger `StateStore.put_task_spec()`-CAS den Zustand auf `verified` und
persistiert `metadata.runtime_closeout` mit Task-ID, ursprünglicher Autoritätsrevision und
-digest, Target, Intent, Runtime-Result, Source-Commit, Manifest-/Readback- sowie
Lease-Binding-/Release-Digests. Neue Closeouts enthalten zusätzlich eine digestgebundene
`acceptance_evidence`-Kapsel mit TaskSpec-, Acceptance-Vertrags-, Result-, Readback-,
Lease-, Effekt-Historien-, StateStore- und Run-/No-Run-Bindung. Beim Readback wird die
Kapsel nicht nur gegen ihren eigenen Digest geprüft, sondern auch gegen Task-ID,
Runtime-Result, immutable Readback und Lease-Release des umschließenden Closeouts. Eine
formal gültige, aber aus einem anderen Closeout transplantierte Kapsel ist damit ungültig.
Bei einem idempotenten Replay wird zusätzlich der aktuelle normalisierte
Acceptance-Vertrag erneut berechnet: `contract_sha256` und `criterion_ids` müssen weiter
mit der gespeicherten Kapsel übereinstimmen. Deren `task_spec_sha256` muss außerdem über
den typisierten StateStore-Lesepfad auf eine digestgültige historische Revision derselben
Task auflösen, deren normalisierter Acceptance-Vertrag ebenfalls exakt zur Kapsel passt.
Eine spätere TaskSpec-Revision kann daher weder neue Kriterien noch einen geänderten
No-Run-Vertrag mit alter Acceptance-Evidenz weiterverwenden.
Der anschließende TaskSpec-Readback und ein erneuter StateStore-Replay müssen passen. Ein
identischer Replay ist wirkungsfrei; fremde, fehlende, nicht deployte, driftende oder
manipulierte Evidenz blockiert. Terminalität wird nie aus
Notizen, Goal- oder Acceptance-Prosa abgeleitet, und es gibt weder Direct-SQL auf Bureau
StateStore noch Queue-/Claim-/Dispatch-Wirkung.

## Unverbrauchte Authority nach äquivalentem Erfolg superseden

Eine andere Klasse ist eine Single-Use-Authority, die zwar einen oder mehrere abgelaufene
Intents erzeugt hat, aber **nie** gebunden oder konsumiert wurde und keinen eigenen
Attempt-Start, kein eigenes Terminal-Result und keinen No-Effect-Result besitzt. Wenn eine
andere, revisionsgebundene Authority exakt denselben `target_sha256` und denselben
`main_commit` erfolgreich deployt und konsumiert hat, darf die ungenutzte Authority nicht
als „erfolgreich benutzt“ verifiziert werden. Dafür existiert der getrennte typisierte
Python-Pfad `closeout_unused_runtime_refresh_authority()`.

Vor dem einzigen StateStore-CAS werden fail-closed geprüft:

- exakte aktuelle Revision und Digest der noch `ready`en, ungebundenen und unconsumed
  Authority;
- die vollständige bounded Intent-Historie dieser Task: alle Intents sind abgelaufen und
  besitzen weder einen eigenen Attempt-Start noch ein eigenes Result; shared Target-Ledger
  anderer Intents werden nur über deren `intent_sha256` zugerechnet; mehrere nie gestartete
  Zielgenerationen sind zulässig, aber die jüngste Intent-Generation ist der alleinige
  Closeout-Target und jede ältere `main_commit`-Generation muss als Git-Vorfahr dieser
  jüngsten Generation bewiesen sein; Divergenz blockiert;
- Abwesenheit aktiver Grabowski-Leases auf allen Runtime-Ressourcen der ungenutzten
  Authority und Abwesenheit eines fremden aktiven Bureau-Runs mit
  `component.bureau.runtime`-Reservation;
- die Ersatz-Authority ist eine **andere** Task, `verified`, historisch über Revision und
  TaskSpec-Digest auflösbar, exakt an denselben Target-/Main-Zustand gebunden und besitzt
  ein passendes `consumption`-Receipt für das angegebene erfolgreiche `deployed`-Result;
- Install-Receipt und Result-Readback der Ersatz-Authority werden erneut über den
  unveränderlichen historischen Release, Paketbaum, Launcher und kanonischen
  Registry-Snapshot authentifiziert;
- die aktuelle Runtime und kanonische Registry sind identity-valid. Sie dürfen bereits auf
  einem späteren legitimen Stand liegen, aber nur wenn der ursprüngliche erfüllte
  `main_commit` als Git-Vorfahr des aktuellen Runtime-Source-Commits bewiesen ist. Ein
  Rollback, eine Divergenz oder fehlende Ancestry-Evidenz blockiert;
- `StateStore.integrity()` und vollständiger Projection-Replay stimmen vor und nach dem
  CAS mit der aktuellen Projektion überein.

Der reservierte Idempotency-Namensraum lautet
`runtime-refresh-unused-authority-closeout:<unused-task>:<equivalent-result>`. Der CAS setzt
ausschließlich die ungenutzte Task auf `superseded` und persistiert
`metadata.runtime_unused_authority_closeout` mit ursprünglicher Authority-Revision/-Digest,
kompletter Intent-Historie, exakter Ersatz-Authority-/Consumption-/Result-/Historical-Readback-
Provenienz und dem beim Closeout beobachteten Runtime-/Registry-Stand.
`runtime_refresh_authority.target_binding_receipt` und `consumption` der ungenutzten
Authority bleiben `null`: Es wird kein Erfolg erfunden. Es entstehen kein Runtime-Effekt,
kein neuer Intent, kein synthetisches Result, kein Claim/Run und keine Lease-Freigabe.

Ein späterer idempotenter Replay authentifiziert erneut die unveränderte Intent-Historie und
die historische Ersatz-Provenienz. Der aktuelle Runtime-Stand darf weiter voranschreiten,
muss aber weiterhin als Nachfolger des erfüllten Zielstands beweisbar sein.

Der normale `closeout-authority` bleibt bei historischer Mehrfachnutzung bewusst
fail-closed. Ein einzelner erfolgreicher Effekt darf eine deklarierte Single-Use-Authority
niemals als `verified` erscheinen lassen, wenn weitere `effect_started=true`-Effekte zur
selben Task existieren.

Für genau diese belegte Vertragsverletzung existiert getrennt
`closeout-authority-incident`. Der Pfad akzeptiert nur einen bereits `deployed`en,
effektgestarteten Result-Beleg, verlangt mindestens einen weiteren abweichenden historischen
Effekt und führt dieselben harten Intent-/Result-, immutable Readback-, StateStore-, Run-
und Lease-Release-Prüfungen wie der normale Closeout aus. Er startet keinen Runtime-Effekt
und erzeugt keinen Claim oder Fake-Run. Sein einziger TaskSpec-CAS setzt den Lifecycle auf
`superseded` und persistiert `metadata.runtime_incident_closeout` mit dem Digest der
vollständigen Effekt-Historie sowie Effekt- und Konfliktanzahl. Auch ein späterer
idempotenter Replay liest die vollständige Historie erneut und vergleicht Digest und
Zähler mit dem gespeicherten Incident-Closeout. Nachträglich wiederentdeckte oder
wiederhergestellte Effekte führen deshalb zu `authority-incident-closeout-history-drift`
statt zu einem veralteten Erfolgsreplay. Die Receipt-Aussage ist explizit **nicht**
`legitimate_single_use_verification` und legitimiert keinen historischen Effekt rückwirkend.

```bash
bureau-runtime-refresh --state-root ~/.local/state/bureau/runtime-refresh \
  closeout-authority-incident \
  --approval-task-id '<exact task id>' \
  --target-sha256 '<authoritatively consumed target digest>' \
  --intent-sha256 '<authoritatively consumed intent digest>' \
  --result-sha256 '<authoritatively consumed deployed result digest>'
```

Der historische Browser-Control-Bootstrap
`BUREAU-CONTROL-PLANE-V3-FB-RUNTIME-REFRESH-BROWSER-CONTROL-RESOURCE-20260811` ist der
Negativfall: Mehrere unterschiedliche Targets wurden bereits mit Wirkung ausgeführt. Ein
normaler Closeout bleibt deshalb verboten; nur die Incident-/Supersession-Semantik darf den
fehlerhaften Authority-Lifecycle terminalisieren. `BUREAU-TRUTH-MODEL-V2-T029` ist bereits
mit seinem älteren `runtime_closeout` terminal und dient ausschließlich als Präzedenzfall,
nicht als erneut zu schließende Autorität.

## Historische Provenienzgrenze `affe99f…`

Der am 2026-08-11 bereits ausgeführte Refresh auf
`affe99f27d482c75ca4ae61735e7d2d69f911c8d` bleibt physisch durch seinen immutable
Readback integritätsgültig. Seine Autoritätsprovenienz ist jedoch fehlerhaft: als
`approval_task_id` wurde die im installierten Snapshot noch plausibel wirkende, aber
autoritätlich stale Task
`BUREAU-TRUTH-MODEL-V2-FB-TASKSPEC-SEED-DRIFT-20260809` verwendet. Die relevante
Single-Use-Nachfolgersemantik lag in `BUREAU-TRUTH-MODEL-V2-T029`; zusätzlich existierte
`BUREAU-CONTROL-PLANE-V3-FB-RUNTIME-REFRESH-AUTHORITY-20260810`. Das terminale
Runtime-Result ist an
`dea2fa1d51a865b1884ad652c43fd6aaf98f10c00c81df6c5ca2cc576088292b` gebunden.

Diese Feststellung autorisiert weder Deployment-Replay noch rückwirkende Gültigkeit der
stale Task-ID, reaktiviert keine terminale Task und schreibt keinen historischen Status
künstlich um. Sie ist die dokumentierte Provenienzgrenze, die der neue StateStore-Preflight
für künftige Refreshes vor jeder Wirkung schließt.

## Automationsmodell

Die regelmäßige Automation gehört zur Operator-Ebene, nicht zu einem Bureau-systemd-Timer:

1. stündlich `observe` ausführen;
2. bei `already_current` oder `blocked` ohne Wirkung enden;
3. bei `candidate` oder `alert` einen kurzlebigen, exakt gebundenen Intent erzeugen;
4. die im Intent genannten Ressourcen über Grabowski erwerben;
5. `apply` als einen Grabowski-Durable-Task ausführen;
6. Ergebnis und Readback prüfen;
7. Leases freigeben;
8. bei `unclear` benachrichtigen und nicht wiederholen.

Damit bleibt die eigentliche Mutationsautorität bei Grabowski. Ein Timer oder fremder
lokaler Prozess kann keine Wirkung allein durch Aufruf des Bureau-Runners erlangen: Sowohl
die autoritative TaskSpec/Intent-Bindung als auch die erforderlichen Live-Leases müssen vorliegen.
Auch der Installer selbst ist fail-closed: Direkte Aufrufe ohne Approval-Intent oder mit
einem Intent für einen anderen Source-Commit enden vor der ersten Dateiwirkung.

## Inspektion

```bash
bureau-runtime-refresh status
```

`status` zeigt den installierten Commit, das aktuelle Manifest, die letzte Beobachtung und
höchstens 20 terminale oder ungeklärte Zielversuche. Der Befehl verleiht keine
Deploy-Autorität.

## Test- und Livebeweis

Die fokussierten Tests decken unter anderem ab:

- aktueller Stand und exakter Merge-PR;
- fehlgeschlagene, fehlende und übersprungene Pflicht-CI;
- Drift von `main` während der Beobachtung;
- manipulierte Kandidaten, abgelaufene Intents und unzureichende Runtime-Freigaben;
- stale Registry-Snapshot gegen neuere/supersedete autoritative StateStore-TaskSpec;
- TaskSpec-Revision zwischen Prepare und Apply sowie terminale, fremde und falsch
  targetgebundene Autorität vor Wirkung;
- revisions-/target-/resultgebundene Single-Use-Consumption, Post-Binding-TaskSpec-CAS,
  wirkungsfreien Replay und manipulierte Result-/Consumption-Readbacks;
- fehlende, fremde, zu kurze oder öffentlich lesbare Lease-Datenbanken;
- sauberer detached Clone und Origin-Drift;
- intentübergreifende Deduplizierung desselben Zielhashes;
- unklarer Installer-Ausgang ohne Retry;
- Erhaltung eines fremden Dirty-Checkouts;
- beide Launcher, Rollbackkopien und vollständiger Runtime-Readback;
- direkten Installeraufruf ohne Approval-Intent ohne Dateiwirkung;
- Browser-Control- und T029-artigen No-Run-Closeout, historische Mehrfachnutzung einer
  deklarierten Single-Use-Autorität, fehlende Lease-Freigabe, falsche Task/Target-Bindung,
  manipuliertes Result und widersprüchlichen terminalen Zustand;
- echten synthetischen Installerlauf mit exakt source-gebundener TaskSpec-/Intent-Autorität in temporären Git-Repositories.

Der Livebeweis muss nach Merge auf einem exakten neuen Bureau-`main`-Commit erfolgen: ein
Kandidat wird beobachtet, ein Intent erzeugt, reale Grabowski-Leases werden erworben und
genau ein Apply-Lauf deployt den Commit. Der zweite Lauf muss ohne Installerwirkung das
vorhandene Ergebnis beziehungsweise `already_current` zurückgeben.

## Automatische Beobachtung im bestehenden Operator-Zyklus

Der stündliche `bureau-operator-control` ruft den manifestgebundenen
`bureau-runtime-refresh observe` mit einem Zeitlimit von 60 Sekunden auf.
Die hashgebundene Beobachtung wird unter
`~/.local/state/bureau-operator/runtime-refresh` archiviert und in das terminale
Operator-Receipt übernommen. Es gibt keinen zusätzlichen Timer. Bei laufendem
Zyklus wird Drift spätestens beim nächsten stündlichen Aufruf beobachtet;
`alert` (bestehendes 5.400-Sekunden-SLO), `blocked` und fehlgeschlagene Beobachtungen
markieren das Receipt als degradiert. Ein fehlgeschlagener Aufruf verwendet keine
alte Beobachtung als aktuelle Evidenz. Ein bereits kritisches Health-Gate bleibt erhalten.

Dies ist eine Teilimplementierung: Sie automatisiert die Erkennung, nicht die
Installation. Die Unit erhält nur Netzwerkzugriff und schreibt weiterhin ausschließlich
ihre eigenen Receipts. Sie erzeugt keine TaskSpec, keinen Intent und keine Leases.
Der reservierte Grabowski-Executor mit dedupliziertem Effekt, Rollback und Readback
bleibt der Installationspfad. CI-grünes protected main allein ersetzt diesen Vertrag
nicht. Das Deployment-SLO wird dadurch noch nicht erfüllt.

### Dispatch-Schnittstelle zum reservierten Grabowski-Executor

Der `GrabowskiTaskAdapter` kann den reservierten Befehl
`grabowski-bureau-runtime-refresh-apply` jetzt in der Form absetzen, die Grabowskis
`grabowski_task_start` akzeptiert: ohne `resource_keys` (auch nicht als leere Liste) und
ohne `operation_identity`, mit Standard-`resume_policy=never`. Beides leitet der Executor
serverseitig aus dem hashgebundenen Intent ab und lehnt Aufrufer-Werte ab; vorher scheiterte
jeder Bureau-seitige Dispatch dieses Befehls daran. Aufrufer-`resource_keys` für den
reservierten Befehl werden vor dem Grabowski-Aufruf abgewiesen. Ein explizit anderes
`resume_policy` wird unverändert durchgereicht und von Grabowski abgelehnt; es gibt keine
stille Korrektur. Das ist ausschließlich die Transportform; es erzeugt weder Intent noch
Autorität und startet nichts von selbst.

### Offene externe Verbindung (nicht implementiert)

Der Bureau-Operator-Zyklus kann die Installation nicht selbst auslösen:

1. Der reservierte Start verlangt Grabowski-Operator-Mutationsautorität
   (`_require_operator_mutation("durable_job", …)`) im Grabowski-Prozess. Der Bureau-
   Operator-Lauf (systemd-Unit, nur Netzwerk, schreibt nur eigene Receipts) besitzt sie nicht.
2. Ein kompatibler Grabowski-Executor akzeptiert den Routine-Intent ohne TaskSpec.
   Die tatsächliche Operator-Mutationsautorität bleibt erforderlich; ein eigener
   unbeaufsichtigter Auslöser ist nicht Bestandteil dieser Migration.
3. Die reale E2E-Abnahme auf einem neuen `main`-Commit steht aus.

Bis dahin darf weder eine Beobachtung noch ein Queue-Marker als automatische
Installation dargestellt werden.
