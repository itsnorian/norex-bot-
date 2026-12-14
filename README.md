# Nerox SMP Ticket-Bot

Ein deutscher Discord-Ticket-Bot mit persistenten Buttons. Offene Tickets und die
Panel-Nachricht werden in SQLite gespeichert, sodass sie nach einem Neustart weiter
funktionieren.

## Einrichtung

1. Installiere Python 3.10 oder neuer.
2. Erstelle im Discord Developer Portal einen Bot und aktiviere ihn mit den
   Berechtigungen **Manage Channels**, **View Channels**, **Send Messages**,
   **Read Message History**, **Manage Messages** und **Embed Links**. Der
   **Server Members Intent** ist standardmäßig ausgeschaltet, damit der Bot auch
   ohne Freischaltung im Developer Portal startet. Ohne ihn kann die Teamliste
   nur bereits gecachte Mitglieder anzeigen. Für die vollständige Teamliste
   aktiviere ihn unter **Bot → Privileged Gateway Intents** und setze danach
   `DISCORD_MEMBERS_INTENT=true` in Railway. Aktiviere die Variable nicht, bevor
   der Intent im Portal eingeschaltet ist. Der privilegierte **Message Content
   Intent** muss nicht aktiviert werden: Bewerbungsantworten werden ausschließlich
   per DM verarbeitet. Aktiviere beim Einladen die Scopes `bot` und
   `applications.commands`.
3. Benenne den Bot im Developer Portal `nerox | bot` und lade ihn auf den Nerox-SMP-Server ein.
4. Erstelle eine `.env`-Datei neben `bot.py` und trage dort
   `DISCORD_TOKEN=DEIN_NEUER_TOKEN` ein. Die vorhandene Token-Datei wird nicht
   versioniert; rotiere den Token, der zuvor im Editor sichtbar war.
5. Installiere die Abhängigkeiten und starte den Bot:

   ```powershell
   py -m pip install -r requirements.txt
   py bot.py
   ```

Beim Hosting (z. B. Railway, Render oder einer VM) muss `DISCORD_TOKEN` in den
Umgebungsvariablen des Bot-Services gesetzt werden. Die lokale `.env` wird
absichtlich nicht zu GitHub hochgeladen. Nach dem Setzen der Variable den
Service neu starten oder neu deployen. Fehlt sie, meldet der Bot dies ausdrücklich
im Startprotokoll. Slash-Befehle werden beim Start mit Discord synchronisiert.
Der Bot wiederholt fehlgeschlagene Synchronisierungen und Panel-Erstellungen alle
30 Sekunden und schreibt den jeweiligen Fehler in die Railway-Logs. Dafür muss
der Bot mit dem `applications.commands`-Scope eingeladen sein.
`railway.json` legt den Startbefehl auf `python bot.py` fest, aktiviert Neustarts
und verwendet `/healthz` als Healthcheck. Der Healthcheck wird erst erfolgreich,
wenn der Discord-Gateway verbunden ist.

## Slash-Befehle

- `/panels-aktualisieren` - aktualisiert Ticket-, Bewerbungs-, Verify- und
  Teamlisten-Panel.
- `/teamlist-panel` - sendet das Teamlisten-Panel im Kanal
  `1580277832142299186` neu und entfernt das vorherige.
- Das Teamlisten-Panel listet die Mitglieder der konfigurierten Team-Rollen und
  aktualisiert dieselbe Nachricht jede Minute.
- `/ticket-panel` - aktualisiert das Ticket-Panel.
- `/bewerbungs-panel` - aktualisiert das Bewerbungs-Panel im Bewerbungs-Kanal.
- `/verify-panel` - aktualisiert das Verify-Panel im Verify-Kanal.
- `/bewerbungen-senden` - stellt gespeicherte Bewerbungen erneut zu.
- `/clear` - löscht bis zu 1000 aktuelle Nachrichten.
- `/pull` - holt ein verifiziertes Mitglied zurück (nur für die Besitzer-ID).
- `/data-save` - erstellt ein privates Backup aller Bot-Datenbanken (nur für die
  Besitzer-ID).
- `/data-restore backup:...` - stellt ein Backup wieder her (nur für die
  Besitzer-ID).
- `/befehle-sync` - synchronisiert Slash-Befehle erneut (nur für die Besitzer-ID).
- `/wartungsarbeit on` und `/wartungsarbeit off` - schalten den Wartungsmodus
  (nur für die Besitzer-ID). Befehle, Button-Aktionen und laufende Bewerbungen
  werden pausiert; der Verify-Website-Link wird währenddessen deaktiviert.

`/data-save` sendet dem Bot-Besitzer als private Discord-Antwort eine ZIP-Datei
mit der Ticket-/Bewerbungsdatenbank und der Verify-Datenbank. Lade sie herunter
und speichere sie außerhalb von Railway, zum Beispiel auf deinem eigenen Gerät.
Wenn ein Railway-Service oder Volume gelöscht wurde, kannst du den Bot mit
denselben Datenbankpfaden neu starten und danach die Datei mit
`/data-restore backup:<Datei>` hochladen. Die Wiederherstellung ersetzt den
aktuellen Inhalt beider Datenbanken. Das Archiv enthält private Bewerbungsdaten
und verschlüsselte OAuth-Tokens und muss vertraulich aufbewahrt werden. Damit
`/pull` nach einer Wiederherstellung funktioniert, muss in Railway derselbe
`DISCORD_OAUTH_ENCRYPTION_KEY` wie beim Erstellen des Backups gesetzt sein.
`/data-save` regelmäßig auszuführen ersetzt kein Railway-Volume für den normalen
Betrieb; es ist eine zusätzliche externe Sicherung.

Der Slash-Sync kopiert die registrierten globalen Befehle vor dem Guild-Sync.
Bei Sync-Fehlern wiederholt der Bot den Vorgang alle 30 Sekunden und protokolliert
die Ursache. Wenn Discord-Befehle trotz erfolgreichem Sync in einem Client nicht
erscheinen, kann der Besitzer `/befehle-sync` ausführen; zusätzlich Discord auf
dem betroffenen Gerät vollständig schließen und erneut öffnen.

## Discord-OAuth2-Verifizierung und Railway-Website

Der Bot startet den Webserver zusammen mit dem Discord-Bot und lauscht auf dem
von Railway bereitgestellten `PORT`. Die öffentliche Website ist standardmäßig
`https://norex-bot-production.up.railway.app`. Die interne Railway-Adresse
`*.railway.internal` ist von Discord und normalen Browsern nicht erreichbar.

1. Öffne `https://norex-bot-production.up.railway.app/healthz`. Der Status sollte
   `ok`, `discord_connected: true` und `oauth_configured: true` anzeigen. Ein
   Railway-Fehler `Application not found` bedeutet, dass die Domain in Railway
   nicht mit dem Bot-Service bzw. einem aktiven Deployment verbunden ist.
2. Im Discord Developer Portal unter **OAuth2 → General** die **Client ID** und
   das **Client Secret** ablesen. Unter **Redirects** exakt
   `https://norex-bot-production.up.railway.app/oauth/callback` eintragen. Diese
   URL muss exakt zur Railway-Variablen passen.
3. Der Bot muss bereits im Nerox-SMP-Server sein und die Berechtigungen
   **Create Instant Invite** und **Manage Roles** haben. Die Verify-Rolle
   `1580212943415672832` muss in der Server-Rollenliste unterhalb der Bot-Rolle
   liegen. Für diesen OAuth-Ablauf muss kein privilegierter Gateway-Intent
   aktiviert werden. Vergib dem Bot keine Administrator-Berechtigung nur für Verify.
4. Im Railway-Service unter **Variables** diese Werte setzen:

   | Variable | Wert |
   | --- | --- |
   | `DISCORD_TOKEN` | Bestehendes Bot-Token (geheim halten) |
   | `DISCORD_CLIENT_ID` | Client ID der Discord-App |
   | `DISCORD_CLIENT_SECRET` | Client Secret der Discord-App (geheim halten) |
   | `DISCORD_OAUTH_REDIRECT_URI` | `https://norex-bot-production.up.railway.app/oauth/callback` |
   | `VERIFICATION_PUBLIC_URL` | `https://norex-bot-production.up.railway.app` |
   | `DISCORD_GUILD_ID` | Server-ID des Nerox-SMP-Servers |
   | `VERIFIED_ROLE_ID` | `1580212943415672832` |
   | `DISCORD_OAUTH_STATE_SECRET` | Zufälliger geheimer Wert, mindestens 32 Zeichen |
   | `DISCORD_OAUTH_ENCRYPTION_KEY` | Fernet-Schlüssel zum Verschlüsseln von OAuth-Refresh-Tokens |
   | `DATABASE_PATH` | `/data/tickets.sqlite3` wenn das Railway-Volume unter `/data` gemountet ist |
   | `VERIFICATION_DATABASE_PATH` | `/data/verification.sqlite3` für die separate Verify-Datenbank |
   | `DISCORD_MEMBERS_INTENT` | Optional: `true` nur wenn der Server Members Intent im Developer Portal aktiviert ist; sonst weglassen |

   Erzeuge die beiden geheimen Werte lokal (nicht in GitHub committen):

   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   `/data` ist kein Befehl und keine Railway-Variable, sondern nur ein Beispielpfad
   im Container. Damit SQLite-Daten Deployments überleben, gehe in Railway auf
   **New → Volume**, verbinde das Volume mit dem Bot-Service und trage in den
   Volume-Einstellungen als **Mount Path** `/data` ein. Setze dann beide
   Datenbankpfade wie oben gezeigt. Ohne Volume darfst du diese Pfade ebenfalls
   verwenden, aber Railway garantiert dann nicht, dass die Dateien einen neuen
   Container oder ein neues Deployment überstehen.

   Mit dem Volume unter `/data` bleiben Tickets, Bewerbungen und verschlüsselte
   OAuth-Zustimmungen bei Deployments erhalten.
   Die Verify-Datenbank ist separat und wird nach erfolgreicher Zustimmung
   automatisch aktualisiert. Beim ersten Start werden vorhandene OAuth-Tokens aus
   der alten Ticket-Datenbank übernommen. Ändere `DISCORD_OAUTH_ENCRYPTION_KEY`
   danach nicht, sonst kann der Bot gespeicherte Refresh-Tokens nicht entschlüsseln.
5. Redeployen und Railway-Logs auf `Verifizierungs-Website hört auf 0.0.0.0`
   sowie `Verify-Panel in Kanal 1580258325134573599` prüfen. Der Bot erstellt
   oder aktualisiert das Verifizierungs-Panel in diesem Kanal bei jedem Start.
   Auf der Website melden sich Nutzer bei Discord an und stimmen den
   OAuth-Berechtigungen `identify` und `guilds.join` zu. Erst nach dieser
   ausdrücklichen Zustimmung fügt Discord sie dem Server hinzu; danach vergibt
   der Bot die Verify-Rolle.

Verwende den Button im Verify-Panel beziehungsweise die Website-Adresse oben.
Ein selbst gespeicherter, statischer Discord-OAuth-Link ohne `state`-Wert wird
aus Sicherheitsgründen vom Callback abgelehnt; die Website erzeugt diesen Wert
pro Anmeldeversuch automatisch.

`/pull user_id:...` kann ausschließlich der Discord-Nutzer mit der ID
`1276893794188656661` ausführen. Die Zielperson muss sich zuvor auf der Website
verifiziert und der `guilds.join`-Berechtigung zugestimmt haben. Dafür speichert
der Bot ein verschlüsseltes Refresh-Token in SQLite. Die Person kann die
Zustimmung jederzeit in Discord unter **Nutzereinstellungen → Autorisierte Apps**
widerrufen; danach muss sie sich erneut verifizieren. Discord-Passwörter werden
niemals vom Bot abgefragt.

Der Bot ersetzt beim Start das alte Ticket-Panel in Kanal `1575942894982922560`
durch ein neues Panel. Bei Auswahl eines Bereichs wird sofort ein privater
Ticket-Kanal mit Kategorie und Benutzername in Kategorie `1580254770948743339`
erstellt. Die erste Nachricht zeigt Ersteller, Erstellungszeit, Anliegen und
Bereich; der Nutzer beschreibt sein Anliegen direkt im Kanal. Die Rolle
`1580250287354937515` erhält beim Öffnen und bei einem zulässigen Team-Ruf eine
Benachrichtigung. Zum automatischen Entfernen des alten Panels benötigt der Bot
im Ticket-Panel-Kanal zusätzlich **Manage Messages**.

Das Bewerbungs-Panel wird in Kanal `1575943639799046144` veröffentlicht.
Bewerbungen werden per DM aufgenommen und in `1580291011723395212` zur Prüfung
gepostet. Der Bot benötigt zum Posten keine konfigurierte Team-Rolle oder
Rollenfreigabe für den Kanal. Bewerbungsantworten enthalten private Daten:
`@everyone` darf den Kanal nicht sehen; Personen, die prüfen sollen, benötigen
in Discord trotzdem Leserechte. Für dauerhafte Bewerbungsdaten auf Railway ein Volume
mounten (z. B. `/data`) und `DATABASE_PATH=/data/tickets.sqlite3` als Variable
setzen; ohne persistentes Volume kann die SQLite-Datei bei Deployments verloren
gehen.
Das Team kann mit `/bewerbungs-panel` das Bewerbungs-Panel auch direkt im
aktuellen Textkanal erstellen oder dort aktualisieren.

## Funktionen

- Kategorien: Support, Entbannung, Hilfe, Spieler melden und Bug melden
- Ticket-Kanäle sind nur für den Ersteller, das Team und den Bot sichtbar.
- Die Kanäle werden direkt beim Auswählen eines Bereichs ohne Formular erstellt.
- Die Startnachricht enthält Ersteller, Kategorie, Erstellungszeit und einen Hinweis zum Anliegen.
- Team-Buttons: Ticket schließen, Ticket löschen (mit Bestätigung), claimen und Claim aufheben.
- Der Ersteller kann das Team erst nach einer Stunde und anschließend höchstens
  einmal pro Stunde rufen.
- `/ticket-panel` aktualisiert das Panel; der Befehl ist auf die Team-Rolle beschränkt.
- `/bewerbungs-panel` erstellt oder aktualisiert das Bewerbungs-Panel im
  aktuellen Textkanal und ist auf die Team-Rolle beschränkt.
- `/panels-aktualisieren` erstellt oder aktualisiert alle drei Panels; nur
  Administratoren können den Befehl verwenden.
- `/bewerbungen-senden` stellt gespeicherte, noch nicht zugestellte Bewerbungen
  erneut zu. Der Befehl ist auf die Team-Rolle beschränkt.
- Die Discord-OAuth2-Website fügt Nutzer nach ihrer Zustimmung zum Server hinzu
  und vergibt die Verify-Rolle. `/pull user_id:...` kann ausschließlich die
  konfigurierte Besitzer-ID zum erneuten Hinzufügen bereits verifizierter
  Nutzer verwenden. Das aktualisierte Verify-Panel wird automatisch in Kanal
  `1580258325134573599` veröffentlicht und verweist auf die öffentliche Website.
- Das Bewerbungs-Panel startet ein DM-Gespräch mit 18 Fragen. Der Bewerber kann
  erst nach der Begrüßung und Bestätigung der Bereitschaft loslegen.
- Die Antworten, die Zeit pro Frage und die Gesamtantwortzeit werden im
  geschützten Bewerbungs-Kanal angezeigt. Teammitglieder können mit Begründung
  annehmen oder ablehnen; die Entscheidung wird dem Bewerber per DM mitgeteilt.
- Für Bewerbungen können Teammitglieder ein privates
  Gesprächs-Ticket bereits vor einer Entscheidung erstellen. Sichtbar ist es
  für den Bewerber und den erstellenden Teammitarbeiter; Administratoren können
  es ebenfalls sehen und entscheiden dort mit Begründung über Annahme oder
  Ablehnung. Die Entscheidung im Gesprächs-Ticket ist direkt final und benötigt
  keine vorherige Annahme.
- Nicht abgeschlossene Bewerbungen werden nach fünf Minuten ohne Antwort
  automatisch abgebrochen.
- `/clear amount:100` löscht für Administratoren bis zu 1.000 Nachrichten aus
  dem aktuellen Textkanal. Es werden höchstens 100 Nachrichten in jedem
  20-Sekunden-Zeitraum gelöscht. Discord erlaubt Massenlöschungen nur für
  Nachrichten der letzten 14 Tage; ältere bleiben bestehen.
- Panel-Nachrichten, Ticketstatus, Bewerbungsfortschritt und Ruf-Cooldown bleiben
  bei Neustarts erhalten.
- Beim Bot-Start wird eine neue Teamlisten-Nachricht erstellt und die vorherige
  Bot-Nachricht entfernt. Die Panel-ID ist persistent gespeichert; danach wird
  dieselbe Nachricht jede Minute bearbeitet. Wartungsmodus wird im Panel angezeigt
  und bei `/wartungsarbeit on` bzw. `off` sofort aktualisiert.

Die Bot-Rolle muss in der Server-Rollenliste über der Team-Rolle stehen, wenn
der Bot auf Team-Tickets zugreifen soll. Die in `bot.py` eingetragenen Kanal-,
Kategorie- und Rollen-IDs müssen auf demselben Server liegen.
