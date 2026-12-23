# Volatility-Regime Long (single instrument) — slug `risk_parity`

> **Naming-Integrity (Cleanup #35 / Settlement S15):** Diese Strategie ist
> KEINE Multi-Asset-Risk-Parity. Implementiert ist ein single-instrument
> long/flat-System mit Volatilitaets-Regime- und SMA-Trendfilter. Der
> Verzeichnis-/Slug-Name `risk_parity` bleibt aus Kompatibilitaetsgruenden
> mit bestehenden Backtest-Artefakten erhalten. Die echte Multi-Asset-
> Risk-Parity-Gewichtung liegt in `scripts/run_risk_parity_backtest.py`
> (QuantConnect-Reimplementierung) und `runner/risk_parity_optimizer.py`.

## Quelle
- Original: Python-Strategie im Repository, inspiriert durch `desenyon/RiskParityAlpha`
- Version: 1.2.1 (ein Entry aus dem Warm-up vor dem Trading-Start oeffnet keine simulierte Position mehr, #849)
- Konvertiert: 2026-03-08
- Umbenannt/umetikettiert: 2026-09-02 (Cleanup #35)

## Kernlogik

### Entry
Long-Entry auf dem Single-Symbol-Proxy nur in ruhigen Marktphasen und ueber dem Trendfilter.
Signal: annualisierte `Rolling_Vol(60)` liegt unter `Vol_Median(252) * 1.5` und `close > SMA(100)`.
Neue Entries werden nur auf Rebalance-Bars (`rebalance_period = 21`) zugelassen.

### Exit
Vollausstieg bei einem von drei Events:
1. Stop-Loss-Hit auf dem ATR-Schutzstop.
2. Regimebruch: Volatilitaet steigt ueber die Calm-Regime-Schwelle.
3. Trendbruch: `close < SMA(100)`.

**Fill-Konvention (Version 1.2.0):** Marktausstiege auf Close-Basis (Regime- und Trendbruch) tragen kein `exit_price` mehr (kein Close-Fill) und fuellen am naechsten Bar-Open (`signal_exit_fill="next_open"`). Das ATR-Stop-Level reist in `sl_price` (der protective Stop fuellt es); das `exit_price` der Exit-Bar ist nur mit `exit_order_type="level"` ein Level (wird hier nicht gesetzt).

### Stop-Loss
Retrofit fuer den Agent-Standard: ATR-basierter Schutzstop beim Entry.
Formel: `sl_price = entry_close - ATR(14) * 2.0`.

### Trailing Stop (falls vorhanden)
Kein Trailing Stop implementiert.

### Partial Exits (falls vorhanden)
Keine Partial Exits implementiert.

## Indikator-Einstellungen
| Indikator | Parameter | Wert |
|-----------|-----------|------|
| Rolling Volatility | Period | 60 |
| Volatility Median | Period | 252 |
| Calm-Regime Multiplier | Threshold | 1.5 |
| Trendfilter | SMA | 100 |
| Rebalance | Bars | 21 |
| ATR Stop | Period | 14 |
| ATR Stop | Multiplier | 2.0 |

## Risk-Management
- Stop-Distanz: ATR-basiert
- Position Sizing: Runner berechnet die Positionsgroesse ueber `--risk-pct` und `sl_price`
- Empfohlenes `--risk-pct`: 0.01 (1 % pro Trade)

## Hinweis zur Vereinfachung
Das Original ist ein Multi-Asset-Risk-Parity-Modell. Diese Python-Version validiert die implementierte Single-Symbol-Proxy-Logik, nicht eine echte Portfolio-Gewichtung ueber mehrere Beine.

## Framework-Empfehlung
vectorbt — die Strategie ist ein regelbasierter Zeitreihenfilter ohne echte Multi-Asset-Rebalancing-Engine im aktuellen Codepfad.
