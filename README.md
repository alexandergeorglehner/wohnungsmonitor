# Wohnungsmonitor Wien

Durchsucht willhaben, ImmoScout24, weekend.at, derStandard, wohnnet, immowelt und ohne-makler
nach Mietwohnungen (bis 550 €, ab 30 m², max. 2 Zimmer, Bezirke 1-9 und 15-18) und schickt neue
Treffer per Telegram. Sortiert nach Nähe zur Linie Grundsteingasse - Felberstraße 24.

## Einrichtung
1. Python 3.10+ und `pip install -r requirements.txt`
2. Telegram: `@BotFather` -> `/newbot` -> Token kopieren. Deinem Bot eine Nachricht schreiben.
3. Terminal:
   export TELEGRAM_BOT_TOKEN="dein-token"
   python monitor.py --get-chat-id          # zeigt deine Chat-ID
   export TELEGRAM_CHAT_ID="deine-id"
   python monitor.py --test-telegram        # Testnachricht
4. Quellen testen: `python monitor.py --check`  (Tabelle + HTML-Dateien in ./debug/)
5. Dauerbetrieb: `python monitor.py --loop 600`  (alle ~10 Minuten)
   oder per cron / GitHub Actions (.github/workflows/monitor.yml, Secrets setzen).

## Einstellungen
Preis, Fläche, Zimmer, Radius und Ausschlusswörter stehen oben in monitor.py.
Quellen mit `verified: False` sind noch nicht gegen die echte Seite getestet.
