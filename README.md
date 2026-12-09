# Nerox SMP Ticket-Bot

Ein deutscher Discord-Ticket-Bot mit persistenten Buttons. Offene Tickets und die
Panel-Nachricht werden in SQLite gespeichert, sodass sie nach einem Neustart weiter
funktionieren.

## Einrichtung

1. Installiere Python 3.10 oder neuer.
2. Erstelle im Discord Developer Portal einen Bot und aktiviere ihn mit den
   Berechtigungen **Manage Channels**, **View Channels**, **Send Messages**,
   **Read Message History**, **Manage Messages**, **Embed Links** und **Mention
   @everyone, @here, and All Roles**. Aktiviere den `bot`- und
   `applications.commands`-Scope beim Einladen.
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
im Startprotokoll.

Der Bot veröffentlicht beim Start automatisch das Ticket-Panel in Kanal
`1575942894982922560`. Bei Auswahl eines Bereichs wird sofort ein privater
Ticket-Kanal mit Kategorie und Benutzername in Kategorie `1580254770948743339`
erstellt. Die erste Nachricht zeigt Ersteller, Erstellungszeit, Anliegen und
Bereich; der Nutzer beschreibt sein Anliegen direkt im Kanal. Die Rolle
`1580250287354937515` erhält beim Öffnen und bei einem zulässigen Team-Ruf eine
Benachrichtigung.

## Funktionen

- Kategorien: Support, Entbannung, Hilfe, Spieler melden und Bug melden
- Ticket-Kanäle sind nur für den Ersteller, das Team und den Bot sichtbar.
- Die Kanäle werden direkt beim Auswählen eines Bereichs ohne Formular erstellt.
- Die Startnachricht enthält Ersteller, Kategorie, Erstellungszeit und einen Hinweis zum Anliegen.
- Team-Buttons: Ticket schließen, Ticket löschen (mit Bestätigung), claimen und Claim aufheben.
- Der Ersteller kann das Team erst nach einer Stunde und anschließend höchstens
  einmal pro Stunde rufen.
- `/ticket-panel` aktualisiert das Panel; der Befehl ist auf die Team-Rolle beschränkt.
- `/clear amount:100` löscht für Administratoren bis zu 1.000 Nachrichten aus
  dem aktuellen Textkanal. Es werden höchstens 100 Nachrichten in jedem
  20-Sekunden-Zeitraum gelöscht. Discord erlaubt Massenlöschungen nur für
  Nachrichten der letzten 14 Tage; ältere bleiben bestehen.
- Panel-Nachricht, Ticketstatus und Ruf-Cooldown bleiben bei Neustarts erhalten.

Die Bot-Rolle muss in der Server-Rollenliste über der Team-Rolle stehen, wenn
der Bot auf Team-Tickets zugreifen soll. Die in `bot.py` eingetragenen Kanal-,
Kategorie- und Rollen-IDs müssen auf demselben Server liegen.
