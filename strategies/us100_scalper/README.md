# US100 Intraday Scalper

## Quelle
- Original: MQL5-EA `us100 intrayday scalper single-symbol mql5.txt` (+ `infos.txt`)
  aus `discord-zenomtrader-forum-strategies / US100 INTRADAY SCALPER`
  (`https://discord.com/channels/1230977283888648315/1453162378509418657/1453162378509418657`)
- Version: 1.3.1 (1.3.1: ein Entry aus dem Warm-up vor dem Trading-Start oeffnet keine simulierte Position mehr, #849; 1.3.0: native Pending-Stop-Entries, #525)
- Konvertiert: 2026-09-09

## Kernlogik

### Entry
Long-only NQ-Scalper mit Mitternachts-Referenz (H1-Close in die NY-Mitternacht):
1. **Referenz (00:00 ET):** `midnight_close` = Close des H1-Balkens in die Mitternacht.
2. **Breakout-Detect (00:00-08:00 ET):** sobald ein High ueber
   `midnight_close + BreakoutBuffer` liegt, ist der Tag scharf (`armed`).
   Mit Code-Defaults: `25000 * 0.12 % = 30 Punkte`.
3. **Buy-Stop-Fenster (08:00-16:00 ET):** die Strategie signalisiert in jeder
   Window-Bar erneut einen Buy-Stop auf `prev-H1-Close + EntryOffset`
   (Default `30 Punkte`), SL auf `prev-H1-Close - StopLoss` (Default
   `25 Punkte`). Der native Engine (#525) haelt den Stop als Pending-Order:
   er fuellt auf der ersten Bar NACH dem Signal, deren High das Niveau
   erreicht (Gap durch den Stop fuellt am Open), und laeuft hoechstens bis
   16:00 ET (`entry_expiry_time`). Genau **ein Fill pro ET-Tag** — die
   Strategie prognostiziert den Fill mit derselben Bar-High-Regel, damit
   `entries` jetzt die Order-Platzierungen (eine pro Window-Bar bis zum
   Fill) traegt und nicht mehr nur die Touch-Bar.

Serverzeit-Mapping: Die MQL5-Stunden (GMT+3) 07:00 / 07-15h / 15-23h / 23:00
entsprechen NY-Mitternacht / 00:00-08:00 ET / 08:00-16:00 ET / 16:00 ET. Alle
Session-Zeiten werden aus den Bar-Timestamps in `America/New_York` abgeleitet.

### Exit
- Stop-Loss-Exit am SL-Preis, sobald das Bar-Low den Stop beruehrt.
- Time-Exit (EOD-Flatten) zum **16:00-ET-Open**: Signal-Exits fuellen am naechsten
  Bar-Open (`signal_exit_fill="next_open"`), daher geht das Signal (`time_exit_eod`)
  auf der ersten Bar raus, deren Ende 16:00 ET erreicht (1m: 15:59, 1h: 15:00;
  Bar-Laenge = haeufigster Bar-Abstand, kein Blick auf spaetere Bars). Seit v1.1.0
  ohne expliziten `exit_price` (der Market-Close-Preis kollidierte mit dem
  Next-Open-Fill). Fehlt auch die Bar davor (Datenluecke), bucht
  `day_reset_flatten` auf der letzten Bar des Tages.

### Engine + Daten
- Buy-Stop-Fills laufen ueber die nativen Pending-Entry-Signale (#525,
  `entry_stop` → Stop-Order, `entry_expiry_time` = 16:00 ET): Fill am Stop
  bei Touch ab der naechsten Bar, Gap-Through am Open, keine Fill auf der
  Signal-Bar selbst. Die Strategie ersetzt die ruhende Order jede
  Window-Bar (Cancel/Replace, eine Pending-Order pro Seite).
- Bekannte Naeherung: die Fill-Prognose der Strategie nutzt das Bar-High;
  auf einem Two-Sided-Frame triggert die Engine auf der Ask-Seite — die
  koennen auseinanderlaufen (dann stoppt die Strategie Signale, obwohl die
  Order noch offen ist, oder umgekehrt).
- Feed-Anforderung: konsistenter Single-Feed mit Stundenbalken
  (`dukascopy/indices/USTEC/1h.parquet` ist defekt — interleavte Plain-
  und Bid-Serien mit ~2000 Punkten Offset — und darf nicht verwendet
  werden; validiert auf US500/1h bid-only).

### Parameter-Konflikt (infos.txt vs Code)
`infos.txt` nennt Entry 0.5 / SL 0.1 / Buffer 0.12, der `.txt`-CODE nutzt
`EntryOffsetPercent = 0.12` / `StopLossPercent = 0.10` /
`BreakoutBufferPercent = 0.12` bei `ReferencePrice = 25000.0`.
**Implementiert sind die CODE-Werte** (Entry 30pt / SL 25pt / Buffer 30pt);
der Konflikt ist in `STRATEGY_META.notes` dokumentiert.

### Stop-Loss
`sl_price = prev-H1-Close - 25 Punkte` pro Entry-Bar; dient zusaetzlich dem
Runner Risk-Sizing (`--risk-pct`).

### Trailing Stop (falls vorhanden)
Kein Trailing Stop implementiert (der EA nutzt einen fixen SL + EOD-Flatten).

### Partial Exits (falls vorhanden)
Keine Partial Exits implementiert.

## Indikator-Einstellungen
| Indikator | Parameter | Wert |
|-----------|-----------|------|
| Referenzpreis | Fix (Code) | 25000.0 |
| Entry-Offset | % der Referenz | 0.12 (= 30 pt) |
| Stop-Loss | % der Referenz | 0.10 (= 25 pt) |
| Breakout-Buffer | % der Referenz | 0.12 (= 30 pt) |
| Session | Referenz / Detect / Entry / Flatten (ET) | 00:00 / 00:00-08:00 / 08:00-16:00 / 16:00 |

## Risk-Management
- Stop-Distanz: fix 25 Punkte pro Entry-Bar
- Position Sizing: Runner berechnet die Positionsgroesse ueber `--risk-pct` und `sl_price`
- Empfohlenes `--risk-pct`: 0.01 (1 % pro Trade)

## Framework-Empfehlung
native — der Buy-Stop ist seit #525 ein nativer Pending-Entry
(`entry_order_type="stop"` via `entry_stop`-Alias): Fill am Level ab der
naechsten Bar, Gap-Through am Open, Expiry zum 16:00-ET-Flatten. Die
Session-Logik bleibt als deterministische OHLCV-Regel auf 1h-/1m-Bars
abbildbar; der Live-Runner unterstuetzt Stop/Limit-Entries noch nicht
(separater Folge-Issue).
