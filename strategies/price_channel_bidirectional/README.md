# Price Channel Bidirectional

## Quelle
- Original: MQL5 (MetaTrader 5), `strategies/price_channel_bidirectional/mt5/Price_Channel_Strategy_Bidirectional.mq5`
- Version: EA ohne Versions-Header (Copyright 2025)
- Konvertiert: 2026-12-17

## Ziel
Bidirektionale Mean-Reversion-Strategie um einen Preis-Kanal (gleitendes
Highest-High / Lowest-Low über `InpChannelPeriod` Bars, ohne den
aktuell laufenden Bar). Beim Verlassen des Kanals in eine Richtung wird
entgegengesetzt auf den Kanal zurück gehandelt, mit Trend- und
Konfluenz-Filtern (EMA 200, SMA 9) und ATR-basierter Risikosteuerung
(1 % des Kontostands pro Trade).

## Kernlogik

### Entry
Pro Tick (`OnTick`, nicht new-bar-only):
1. **Kanal:** `upper = max(high, channel_period)` und
   `lower = min(low, channel_period)` über die letzten `channel_period`
   *abgeschlossenen* Bars (`CopyHigh/Low` shift 0, `ArrayMaximum/Minimum`
   ab Element 1).
2. **Long (nur flat, `prevClose >= lower`, `bid < lower`):**
   Market-BUY, danach `IsLongEntryAllowed()`:
   - `SYMBOL_ASK > EMA(close, ema_period)`
   - `SMA(close, sma_period)` des laufenden Bars > vorheriger SMA
   - `InpTradeDirection != SHORT_ONLY`
3. **Short (nur flat, `prevClose <= upper`, `ask > upper`):**
   Market-SELL, danach `IsShortEntryAllowed()`:
   - `SYMBOL_BID < EMA`
   - laufende SMA < vorherige SMA
   - `InpTradeDirection != LONG_ONLY`
4. `prevClose` liegt per Konstruktion immer im Kanal (der Kanal enthält
   den gerade geschlossenen Bar), daher sind die Ausbruch-Bedingungen
   `prevClose >= lower` / `<= upper` immer wahr — Entry/Exit sind reine
   Kanal-Berührungen.

### Exit
Ohne SL/TP (`PositionClose` zum Markt):
- **Long:** `prevClose <= upper` und `ask > upper` → Close.
- **Short:** `prevClose >= lower` und `bid < lower` → Close.

### Stop-Loss
Keiner im EA — der nativen Port gibt `stop_distance` nur als
*sizing-only* Stop mit, der keinen echten Schutz-Stop setzt.

### Trailing Stop / Partial Exits
Nicht vorhanden.

## Indikator-Einstellungen
| Indikator | Parameter | Wert | Quelle (MQL5) |
|-----------|-----------|------|---------------|
| EMA | Periode / applied price | 200 / close (iMA) | `iMA(_Symbol, PERIOD_CURRENT, InpEMAPeriod, 0, MODE_EMA, PRICE_CLOSE)` |
| SMA | Periode | 9 / close | `iMA(..., MODE_SMA, PRICE_CLOSE)` |
| ATR | Periode / timeframe | 14 / `PERIOD_D1` | `iATR(_Symbol, PERIOD_D1, InpATRPeriod)` |
| Kanal | Periode | 20 | `CopyHigh/CopyLow` + `ArrayMaximum/Minimum` |

## Input-Parameter (MQL5)
| Parameter | Typ | Default | Beschreibung |
|-----------|-----|---------|--------------|
| `InpChannelPeriod` | int | 20 | Kanal-Länge in Bars |
| `InpTradeDirection` | enum | BOTH (2) | LONG_ONLY=0 / SHORT_ONLY=1 / BOTH=2 |
| `InpEMAPeriod` | int | 200 | EMA-Periode für Trendfilter |
| `InpRequireEMAFilter` | bool | true | EMA-Filter aktivieren |
| `InpSMAPeriod` | int | 9 | SMA-Periode für Konfluenz |
| `InpRequireSMAFilter` | bool | true | SMA-Konfluenz aktivieren |
| `InpUseMoneyManagement` | bool | true | ATR-Risikosizing an/aus |
| `InpRiskPercent` | double | 1.0 | Risiko % des Kontostands |
| `InpATRPeriod` | int | 14 | ATR-Periode (Daily) |
| `InpATRMultiplier` | double | 1.0 | ATR-Multiplikator für Stop-Distanz |
| `InpLotSize` | double | 0.1 | Fallback-Lot wenn MM aus/ATR ungültig |
| `InpMagicNumber` | int | 13579 | Order-Magic |

## Positionen / Engine-Mapping
- **Entry:** `entry_order_type="limit"` mit `entry_price` = Kanalgrenze
  (`lower + spread` für Long, `upper - spread` für Short),
  `entry_expiry_bars=1` — die EA prüft jeden Tick neu, die Plattform
  kann nur eine Richtung pro Bar mit einem Order rested.
- **Exit:** `exit_order_type="level"` mit `exit_price` = gegenüberliegende
  Kanalgrenze (`upper - spread` Long, `lower + spread` Short), nur auf dem
  ersten Bar emittiert, dessen Range die Ebene erreicht (sonst würde der
  Engine-Fallback zum Markt-Exit die Position zu früh schließen).
- **Sizing:** `stop_distance` = `ATR(D1, completed) * InpATRMultiplier`
  (Fallback: Kanalhöhe) plus `sizing_sl_price` als sizing-only Stop;
  `fixed_risk_amount`-Parameter = 1000 (= 1 % des 100 000er Parity-
  Deposits) steuert die Fixed-Risk-Branch der Engine.

## Bekannte Abweichungen
1. **Tick → Bar:** Der EA feuert intra-bar bei jeder Tick-Berührung; der
   Port legt eine Limit-Order für genau einen Bar (`entry_expiry_bars=1`)
   und signalisiert neu, solange flat. Fill-Preis ≈ Limit (Gap → Open),
   Zeitraster und Fill-Genauigkeit weichen ab.
2. **Eine Richtung pro Bar:** `direction` ist ein Wert pro Bar — beide
   Kanalseiten können nicht gleichzeitig als Pending-Orders liegen. Die
   Wahl sagt den ersten Touch voraus (nächster Bar per Range, Gleichstand
   per Abstand zum Open, Fallback per Abstand zum Signal-Close — live
   immer letzter Fall).
3. **Exit nur bei vorhergesagtem Trigger:** Level-Exits fallen im Engine
   bei unerreichbarer Ebene auf einen Markt-Exit zurück — daher wird das
   Exit nur auf dem ersten Bar emittiert, dessen Range die Ebene erreicht.
   Weicht die vorhergesagte Position vom Engine-Stand ab (z. B. verpasster
   Fill), kann die Position bis `end_of_data` laufen.
4. **`prevClose`-Guards entfallen:** bewiesen immer wahr (Kanal enthält
   den geschlossenen Bar) — im Port nicht nachgebildet.
5. **Filter auf Signal-Bar:** EMA/SMA werden mit dem Trigger-Preis als
   Tick-Proxy auf dem *laufenden* Bar i+1 rekonstruiert (Seed = EMA des
   abgeschlossenen Bars i). MT5 liest den echten Tick-Preis; hier ist es
   die Kanalgrenze.
6. **ATR(D1) ohne Look-ahead:** MT5 `iATR(PERIOD_D1)` liest den
   *laufenden* Tages-Bar (shift 0) — im Port wird das ATR des letzten
   *abgeschlossenen* Tages benutzt (shift 1), weil der Tages-ATR sonst
   das Tagesende vorwegnähme. UTC-Tagesgrenzen.
7. **Risk % → fixer Betrag:** `InpRiskPercent`% von `ACCOUNT_BALANCE`
   (kompoundierend) wird zu `fixed_risk_amount=1000` auf dem
   100 000er Deposit (konstant). Für anderes `initial_capital`:
   `capital * risk% / 100` setzen.
8. **`InpUseMoneyManagement=false` / ungültiges ATR:** EA fällt auf
   `InpLotSize` zurück; der Port fällt auf die Kanalhöhe als
   `stop_distance` zurück (gleiche Fixed-Risk-Mechanik, anderer Betrag).
9. **Kein Spread im One-Sided-Frame:** Ohne `ask_*`-Spalten sind
   `spread=0` und Ask≈Bid — auf dem Parity-Feed (bid/ask-Modell) sind
   `ask_*`-Spalten vorhanden und werden benutzt.
10. **`InpLotSize`/`InpMagicNumber` nicht portiert:** Magic ist
   plattform-intern; Min/Max-Lot-Grid der Engine ersetzt die
   MQL5-Normalisierung.
