//+------------------------------------------------------------------+
//|                                          DonchianBreakoutATR.mq5 |
//|  Donchian channel breakout with an EMA trend filter, ATR-based    |
//|  stop loss, fixed reward:risk take profit and fixed-fractional    |
//|  position sizing. All decisions are taken once per bar on the     |
//|  last CLOSED bar (no repainting, no intrabar signals).            |
//+------------------------------------------------------------------+
#property copyright "Minh Hung Nguyen"
#property version   "1.01"
#property description "N-bar breakout + EMA trend filter, ATR stop, RR take profit, % risk sizing."
#include <Trade\Trade.mqh>

//--- inputs
input int    InpBreakout   = 20;     // Breakout lookback, bars (highest high / lowest low)
input int    InpEmaPeriod  = 200;    // Trend filter EMA period (0 = filter off)
input int    InpAtrPeriod  = 14;     // ATR period
input double InpSlAtr      = 2.0;    // Stop loss distance = SlAtr * ATR
input double InpRR         = 3.0;    // Take profit = RR * stop distance
input double InpRiskPct    = 1.0;    // Risk per trade, % of balance
input int    InpMaxSpread  = 0;      // Max spread in points (0 = no filter)
input int    InpStartHour  = 0;      // Trading window start (server hour)
input int    InpEndHour    = 24;     // Trading window end (server hour, exclusive)
input long   InpMagic      = 770011; // Magic number

CTrade   trade;
int      hAtr = INVALID_HANDLE, hEma = INVALID_HANDLE;
datetime lastBar = 0;

//+------------------------------------------------------------------+
int OnInit()
  {
   hAtr = iATR(_Symbol, _Period, InpAtrPeriod);
   if(InpEmaPeriod > 0)
      hEma = iMA(_Symbol, _Period, InpEmaPeriod, 0, MODE_EMA, PRICE_CLOSE);
   if(hAtr == INVALID_HANDLE || (InpEmaPeriod > 0 && hEma == INVALID_HANDLE))
      return INIT_FAILED;
   trade.SetExpertMagicNumber(InpMagic);
   return INIT_SUCCEEDED;
  }
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   IndicatorRelease(hAtr);
   if(hEma != INVALID_HANDLE)
      IndicatorRelease(hEma);
  }
//+------------------------------------------------------------------+
//| true if this EA already holds a position on this symbol          |
//+------------------------------------------------------------------+
bool HasPosition()
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(PositionSelectByTicket(t) && PositionGetInteger(POSITION_MAGIC) == InpMagic
         && PositionGetString(POSITION_SYMBOL) == _Symbol)
         return true;
     }
   return false;
  }
//+------------------------------------------------------------------+
//| true if free margin covers the volume (no "not enough money")    |
//+------------------------------------------------------------------+
bool MarginOk(const ENUM_ORDER_TYPE type, const double lot, const double price)
  {
   double margin = 0;
   if(!OrderCalcMargin(type, _Symbol, lot, price, margin))
      return false;
   return margin < AccountInfoDouble(ACCOUNT_MARGIN_FREE);
  }
//+------------------------------------------------------------------+
//| lot size so that a stop-out loses InpRiskPct % of balance        |
//+------------------------------------------------------------------+
double LotsForRisk(const double slDist)
  {
   double risk = AccountInfoDouble(ACCOUNT_BALANCE) * InpRiskPct / 100.0;
   double tv = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(tv <= 0 || ts <= 0 || slDist <= 0)
      return 0;
   double lot = risk / (slDist / ts * tv);
   double st = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double mn = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double mx = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   lot = MathFloor(lot / st) * st;
   return MathMax(mn, MathMin(mx, lot));
  }
//+------------------------------------------------------------------+
void OnTick()
  {
//--- work once per new bar
   datetime bt = iTime(_Symbol, _Period, 0);
   if(bt == lastBar)
      return;
   lastBar = bt;
   if(HasPosition())
      return;                                  // one position at a time; SL/TP manage the exit
//--- filters
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   if(dt.hour < InpStartHour || dt.hour >= InpEndHour)
      return;
   if(InpMaxSpread > 0 && SymbolInfoInteger(_Symbol, SYMBOL_SPREAD) > InpMaxSpread)
      return;
   double atr[1];
   if(CopyBuffer(hAtr, 0, 1, 1, atr) != 1)
      return;
//--- channel of the InpBreakout bars BEFORE the signal bar (bars 2..N+1)
   double hi = -DBL_MAX, lo = DBL_MAX;
   for(int i = 2; i <= InpBreakout + 1; i++)
     {
      hi = MathMax(hi, iHigh(_Symbol, _Period, i));
      lo = MathMin(lo, iLow(_Symbol, _Period, i));
     }
   double c1 = iClose(_Symbol, _Period, 1);      // signal bar close
   bool longOk = true, shortOk = true;
   if(hEma != INVALID_HANDLE)
     {
      double e[1];
      if(CopyBuffer(hEma, 0, 1, 1, e) != 1)
         return;
      longOk  = c1 > e[0];
      shortOk = c1 < e[0];
     }
//--- orders
   double slD = InpSlAtr * atr[0];
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK), bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   int    dg  = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
//--- broker minimum distance: a buy's stops are checked against bid, a sell's against ask
   double minD = (SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) + 1) * _Point;
   double lot = LotsForRisk(slD);
   if(lot <= 0)
      return;
   if(c1 > hi && longOk)
     {
      double sl = MathMin(ask - slD, bid - minD);
      double tp = MathMax(ask + slD * InpRR, bid + minD);
      if(MarginOk(ORDER_TYPE_BUY, lot, ask))
         trade.Buy(lot, _Symbol, ask, NormalizeDouble(sl, dg), NormalizeDouble(tp, dg), "Donchian long");
     }
   else
      if(c1 < lo && shortOk)
        {
         double sl = MathMax(bid + slD, ask + minD);
         double tp = MathMin(bid - slD * InpRR, ask - minD);
         if(MarginOk(ORDER_TYPE_SELL, lot, bid))
            trade.Sell(lot, _Symbol, bid, NormalizeDouble(sl, dg), NormalizeDouble(tp, dg), "Donchian short");
        }
  }
//+------------------------------------------------------------------+
