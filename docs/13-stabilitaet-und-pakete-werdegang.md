# Werdegang: Stabilität und Pakete (2026-12-23)

## Ergebnis

BUG-01 bis BUG-04 und der Paketauftrag APP-ABACUS-CHAT-BACKUP-006 sind erledigt. Offen bleibt
APP-ABACUS-CHAT-BACKUP-005 (mittel, DNS-Rebinding/Herkunft).

## Ausgangslage am SDK

`abacusai` 1.4.127 im Container untersucht:

- `list_deployment_conversations` kennt nur `limit` (Vorgabe 600), keine Fortsetzung.
- `list_projects` kennt `limit` und `start_after_id`.
- `list_deployments` und `list_external_applications` liefern alles auf einmal.
- `list_chat_sessions`, `get_chat_session`, `export_chat_session` **gibt es nicht**.

## Aufträge

| Auftrag | Ursache | Lösung |
|---|---|---|
| BUG-01 | Nackte Liste ohne Seitenmarke beendete die Schleife; nur 100 Projekte | Blättern über `start_after_id`, sonst `limit` vervierfachen bis die Antwort nicht mehr voll ist; verbleibende Grenzen melden |
| BUG-02 | Fehler nur in `last_warnings` | `list_all_chats(problems=…)`; Job „failed“, `listing_incomplete` im Manifest |
| BUG-03 | `create_client` registrierte jeden Wert | Registrierung erst nach Verbindungstest, Mindestlänge 20; Fehlermeldung des Versuchs ohne Schlüssel |
| BUG-04 | Parameter-Filter strich die ID, jeder Fehler führte zur nächsten Variante | ID ist Pflicht; nächste Variante nur bei `TypeError`, HTTP 400/422; Antwort-ID wird geprüft |
| 006 | vite 5.4, keine festen Python-Versionen | vite 6.4.6, `npm audit fix`, `requirements.lock` |

## Entscheidungen

- Jobstatus „failed“ statt eines neuen Status: kein Umbau an Modellen und Oberfläche; der
  Download-Knopf erscheint deshalb auch bei „failed“.
- Fehlende SDK-Methoden sind eine Warnung. Als Fehler gewertet, wäre mit dem aktuellen SDK jeder
  Standard-Export „failed“.
- HTTP 400/422 zählt wie ein Signaturfehler, damit ein abgelehntes `limit` noch ohne diese Option
  versucht wird (die ID bleibt dabei immer erhalten).
- Schlüssel unter 20 Zeichen werden nicht mehr geschwärzt (Vorgabe aus dem Auftrag).

## Irrwege

- Der erste Startversuch des fertigen Images hat mit dem Testwert `er` `POST /api/connect`
  aufgerufen, ohne das Netz des Containers abzuschalten. Die Anfrage erreichte die echte
  Abacus.AI-API und wurde mit 403 „Invalid API Key“ abgelehnt. Kein echter Schlüssel war beteiligt.
  Rauchtests künftig mit `--network none`.

## Prüfungen

| Prüfung | vorher | nachher |
|---|---|---|
| `python -m compileall app` | ok | ok |
| `pytest tests` (neu, 18 Fälle) | 14 rot, 4 grün | 18 grün |
| `npm run build` (mit `tsc`) | ok | ok |
| `npm audit` | 10 (1 kritisch, 4 hoch) | 0 |
| `pip-audit` auf `requirements.lock` | – | keine bekannten Lücken |
| Docker-Image bauen, `/api/health`, `/`, `/api/status` | ok (Build) | ok |

## Nachbauen

```bash
docker run --rm -v <repo>:/repo:ro python:3.11-slim sh -c \
  'cp -r /repo /tmp/r && cd /tmp/r/backend && pip install -r requirements.lock pytest && python -m pytest -p no:cacheprovider tests'
docker run --rm -v <repo>/frontend:/src:ro node:20-bookworm-slim sh -c \
  'cp -r /src /tmp/f && cd /tmp/f && rm -rf node_modules && npm ci && npm run build && npm audit'
docker build -t abacus-backup .
```

## Offen und nicht geprüft

- Kein Lauf gegen die echte API: ob `limit` über 600 angenommen wird, ob die API still deckelt
  (ein Deckel über 600, aber unter dem angefragten Wert, bliebe unbemerkt) und welche
  Konversationstypen Fehler liefern. Ohne konfigurierte Deployments fragt die App alle Typen ab;
  lehnt die API einen davon ab, endet der Job jetzt als „failed“.
- Organisationen mit exakt 600 Konversationen je Bereich werden als unvollständig gemeldet, wenn
  auch ein größeres `limit` genau 600 liefert.
- `docs/01` bis `12`, `DOKUMENTATION.md` und `openapi.yaml` beschreiben den Stand vor diesen
  Änderungen (Zeilennummern, „kein Lockfile“, „keine Tests“).
- `requirements.lock` gilt für Linux (`uvloop`); lokal unter Windows `requirements.txt` verwenden.

## Ausrollen

`docker compose up --build`. Vorhandene Daten, gespeicherter Schlüssel und alte Backups bleiben
gültig; keine neuen Variablen. Backups, die nach einem fehlgeschlagenen Verbindungsversuch mit
`[REDACTED_SECRET]` verfälscht wurden, bitte neu erstellen.
