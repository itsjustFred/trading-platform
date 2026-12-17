//+------------------------------------------------------------------+
//| Price_Channel_Strategy_Bidirectional.mq5                        |
//+------------------------------------------------------------------+
#property copyright "Copyright 2025"
#property version "1.00"
#property description "Price Channel Mean Reversion Strategy with EMA & SMA Filters for Long/Short Trading"

// Include Trade class
#include <Trade\Trade.mqh>

// Trading direction options
enum ENUM_TRADE_DIRECTION
{
   TRADE_DIRECTION_LONG_ONLY,    // Long Only
   TRADE_DIRECTION_SHORT_ONLY,   // Short Only
   TRADE_DIRECTION_BOTH          // Both Long and Short
};

// Price Channel Strategy parameters
input int InpChannelPeriod = 20; // Price Channel period

// Direction and Trend Filter settings
input ENUM_TRADE_DIRECTION InpTradeDirection = TRADE_DIRECTION_BOTH; // Trading direction
input int InpEMAPeriod = 200; // EMA period for trend filter
input bool InpRequireEMAFilter = true; // Enable/disable EMA trend filter
input int InpSMAPeriod = 9; // SMA period for confluence
input bool InpRequireSMAFilter = true; // Enable/disable SMA confluence filter

// Global Strategy settings
input double InpLotSize = 0.1; // Position size (lots)
input int InpMagicNumber = 13579; // Magic number
input bool InpUseMoneyManagement = true; // Use ATR-based money management
input double InpRiskPercent = 1.0; // Risk percent
input int InpATRPeriod = 14; // ATR period for risk calculation
input double InpATRMultiplier = 1.0; // ATR multiplier
input int InpSlippage = 50; // Allowed slippage in points
input bool InpDebugMode = false; // Debug mode (DISABLE for faster backtesting)

// Global variables
int g_ema_handle = INVALID_HANDLE; // Persistent EMA handle
int g_sma_handle = INVALID_HANDLE; // Persistent SMA handle
int g_atr_handle = INVALID_HANDLE; // Persistent ATR handle
double g_ema_buffer[];
double g_sma_buffer[];
double g_atr_buffer[];
double g_high_buffer[];
double g_low_buffer[];
bool g_in_long = false;
bool g_in_short = false;
CTrade g_trade;
bool g_is_backtest = false; // Detect if we're in backtest mode
datetime g_last_trace_bar = 0; // Last bar the signal trace stamped (CI parity debugging)

//+------------------------------------------------------------------+
//| Expert initialization function                                    |
//+------------------------------------------------------------------+
int OnInit()
{
   // Detect if we're running in backtest mode
   g_is_backtest = MQLInfoInteger(MQL_TESTER);
   
   if(!g_is_backtest || InpDebugMode)
      Print("Initializing Bidirectional Price Channel Strategy for ", _Symbol);
   
   // Set up trade object
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpSlippage);
   g_trade.SetTypeFilling(ORDER_FILLING_FOK);
   
   // Initialize EMA indicator once (persistent)
   g_ema_handle = iMA(_Symbol, PERIOD_CURRENT, InpEMAPeriod, 0, MODE_EMA, PRICE_CLOSE);
   if(g_ema_handle == INVALID_HANDLE)
   {
      Print("Failed to create EMA indicator handle");
      return INIT_FAILED;
   }
   
   // Initialize SMA indicator once (persistent)
   g_sma_handle = iMA(_Symbol, PERIOD_CURRENT, InpSMAPeriod, 0, MODE_SMA, PRICE_CLOSE);
   if(g_sma_handle == INVALID_HANDLE)
   {
      Print("Failed to create SMA indicator handle");
      return INIT_FAILED;
   }
   
   // Initialize ATR indicator once (persistent)
   g_atr_handle = iATR(_Symbol, PERIOD_D1, InpATRPeriod);
   if(g_atr_handle == INVALID_HANDLE)
   {
      Print("Failed to create ATR indicator handle");
      return INIT_FAILED;
   }
   
   // Set up indicator buffers
   ArraySetAsSeries(g_ema_buffer, true);
   ArraySetAsSeries(g_sma_buffer, true);
   ArraySetAsSeries(g_atr_buffer, true);
   ArraySetAsSeries(g_high_buffer, true);
   ArraySetAsSeries(g_low_buffer, true);
   
   // Check for existing positions
   CheckForExistingPositions();

   // Display strategy information if not in backtest or debug mode is on
   if(!g_is_backtest || InpDebugMode)
   {
      Print("==================================================");
      Print("BIDIRECTIONAL PRICE CHANNEL MEAN REVERSION STRATEGY INITIALIZED");
      Print("==================================================");
      Print("Symbol: ", _Symbol);
      Print("Trading Direction: ", 
            InpTradeDirection == TRADE_DIRECTION_LONG_ONLY ? "LONG ONLY" : 
            InpTradeDirection == TRADE_DIRECTION_SHORT_ONLY ? "SHORT ONLY" : "BOTH");
      Print("Price Channel Period: ", InpChannelPeriod);
      Print("EMA Period: ", InpEMAPeriod, ", Filter Enabled: ", InpRequireEMAFilter ? "YES" : "NO");
      Print("SMA Period: ", InpSMAPeriod, ", Filter Enabled: ", InpRequireSMAFilter ? "YES" : "NO");
      Print("Using ATR-based position sizing with ", DoubleToString(InpRiskPercent, 1), "% risk");
      Print("Debug mode: ", InpDebugMode ? "ON" : "OFF");
      Print("==================================================");
   }

   return INIT_SUCCEEDED;
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                  |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   // Release indicator handles
   if(g_ema_handle != INVALID_HANDLE)
   {
      IndicatorRelease(g_ema_handle);
      g_ema_handle = INVALID_HANDLE;
   }
   
   if(g_sma_handle != INVALID_HANDLE)
   {
      IndicatorRelease(g_sma_handle);
      g_sma_handle = INVALID_HANDLE;
   }
   
   if(g_atr_handle != INVALID_HANDLE)
   {
      IndicatorRelease(g_atr_handle);
      g_atr_handle = INVALID_HANDLE;
   }
   
   Comment("");
   
   if(!g_is_backtest || InpDebugMode)
      Print("Bidirectional Price Channel Strategy removed. Reason: ", reason);
}

//+------------------------------------------------------------------+
//| Calculate Price Channel values                                   |
//+------------------------------------------------------------------+
bool GetPriceChannelValues(double &upperBound, double &lowerBound)
{
   // Get high and low price data
   if(CopyHigh(_Symbol, PERIOD_CURRENT, 0, InpChannelPeriod + 1, g_high_buffer) < InpChannelPeriod + 1 ||
      CopyLow(_Symbol, PERIOD_CURRENT, 0, InpChannelPeriod + 1, g_low_buffer) < InpChannelPeriod + 1)
   {
      if(InpDebugMode) Print("Error copying price data: ", GetLastError());
      return false;
   }
   
   // Calculate highest high and lowest low for the channel period
   // Note: We exclude current bar (index 0) to match TradingView's behavior
   upperBound = g_high_buffer[ArrayMaximum(g_high_buffer, 1, InpChannelPeriod)];
   lowerBound = g_low_buffer[ArrayMinimum(g_low_buffer, 1, InpChannelPeriod)];
   
   // Only log in debug mode
   if(InpDebugMode && !g_is_backtest)
   {
      Print(_Symbol, " Price Channel: Upper=", DoubleToString(upperBound, _Digits), 
            ", Lower=", DoubleToString(lowerBound, _Digits));
   }

   return true;
}

//+------------------------------------------------------------------+
//| Check trend conditions for long entry                            |
//+------------------------------------------------------------------+
bool IsLongEntryAllowed()
{
   // If not trading long, always return false
   if(InpTradeDirection == TRADE_DIRECTION_SHORT_ONLY)
      return false;
      
   // Check if we're already in a long position
   if(g_in_long)
      return false;
   
   // Get current prices and indicators
   double current_price = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   
   bool ema_condition = true; // Default if filter is disabled
   bool sma_condition = true; // Default if filter is disabled
   
   // Check EMA condition if required
   if(InpRequireEMAFilter)
   {
      if(CopyBuffer(g_ema_handle, 0, 0, 1, g_ema_buffer) < 1)
      {
         if(InpDebugMode) Print("Error copying EMA values: ", GetLastError());
         return false;
      }
      
      double ema_value = g_ema_buffer[0];
      // For long trades, price should be above EMA (uptrend)
      ema_condition = (current_price > ema_value);
      TE_Trace("ema_value", ema_value);
      TE_Trace("ema_ok_long", ema_condition ? 1.0 : 0.0);
      
      if(InpDebugMode && !g_is_backtest)
      {
         Print(_Symbol, " Price=", DoubleToString(current_price, _Digits), 
               ", EMA(", InpEMAPeriod, ")=", DoubleToString(ema_value, _Digits),
               ", Long EMA Condition: ", (ema_condition ? "PASS" : "FAIL"));
      }
   }
   
   // Check SMA condition if required
   if(InpRequireSMAFilter)
   {
      if(CopyBuffer(g_sma_handle, 0, 0, 2, g_sma_buffer) < 2)
      {
         if(InpDebugMode) Print("Error copying SMA values: ", GetLastError());
         return false;
      }
      
      // For long trades, current SMA should be above previous SMA (uptrend confirmation)
      sma_condition = (g_sma_buffer[0] > g_sma_buffer[1]);
      TE_Trace("sma_current", g_sma_buffer[0]);
      TE_Trace("sma_previous", g_sma_buffer[1]);
      TE_Trace("sma_ok_long", sma_condition ? 1.0 : 0.0);
      
      if(InpDebugMode && !g_is_backtest)
      {
         Print(_Symbol, " SMA Current=", DoubleToString(g_sma_buffer[0], _Digits), 
               ", SMA Previous=", DoubleToString(g_sma_buffer[1], _Digits),
               ", Long SMA Condition: ", (sma_condition ? "PASS" : "FAIL"));
      }
   }
   
   // Both conditions must be met for long trades
   return ema_condition && sma_condition;
}

//+------------------------------------------------------------------+
//| Check trend conditions for short entry                           |
//+------------------------------------------------------------------+
bool IsShortEntryAllowed()
{
   // If not trading short, always return false
   if(InpTradeDirection == TRADE_DIRECTION_LONG_ONLY)
      return false;
      
   // Check if we're already in a short position
   if(g_in_short)
      return false;
   
   // Get current prices and indicators
   double current_price = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   
   bool ema_condition = true; // Default if filter is disabled
   bool sma_condition = true; // Default if filter is disabled
   
   // Check EMA condition if required
   if(InpRequireEMAFilter)
   {
      if(CopyBuffer(g_ema_handle, 0, 0, 1, g_ema_buffer) < 1)
      {
         if(InpDebugMode) Print("Error copying EMA values: ", GetLastError());
         return false;
      }
      
      double ema_value = g_ema_buffer[0];
      // For short trades, price should be below EMA (downtrend)
      ema_condition = (current_price < ema_value);
      TE_Trace("ema_value", ema_value);
      TE_Trace("ema_ok_short", ema_condition ? 1.0 : 0.0);
      
      if(InpDebugMode && !g_is_backtest)
      {
         Print(_Symbol, " Price=", DoubleToString(current_price, _Digits), 
               ", EMA(", InpEMAPeriod, ")=", DoubleToString(ema_value, _Digits),
               ", Short EMA Condition: ", (ema_condition ? "PASS" : "FAIL"));
      }
   }
   
   // Check SMA condition if required
   if(InpRequireSMAFilter)
   {
      if(CopyBuffer(g_sma_handle, 0, 0, 2, g_sma_buffer) < 2)
      {
         if(InpDebugMode) Print("Error copying SMA values: ", GetLastError());
         return false;
      }
      
      // For short trades, current SMA should be below previous SMA (downtrend confirmation)
      sma_condition = (g_sma_buffer[0] < g_sma_buffer[1]);
      TE_Trace("sma_current", g_sma_buffer[0]);
      TE_Trace("sma_previous", g_sma_buffer[1]);
      TE_Trace("sma_ok_short", sma_condition ? 1.0 : 0.0);
      
      if(InpDebugMode && !g_is_backtest)
      {
         Print(_Symbol, " SMA Current=", DoubleToString(g_sma_buffer[0], _Digits), 
               ", SMA Previous=", DoubleToString(g_sma_buffer[1], _Digits),
               ", Short SMA Condition: ", (sma_condition ? "PASS" : "FAIL"));
      }
   }
   
   // Both conditions must be met for short trades
   return ema_condition && sma_condition;
}

//+------------------------------------------------------------------+
//| Calculate position size based on risk percentage                  |
//+------------------------------------------------------------------+
double CalculateLotSize()
{
   // If money management is disabled, just return fixed lot size
   if(!InpUseMoneyManagement)
      return InpLotSize;

   // Get ATR value for risk calculation (just once per tick using persistent handle)
   if(CopyBuffer(g_atr_handle, 0, 0, 1, g_atr_buffer) != 1)
   {
      if(InpDebugMode) Print("Error copying ATR values: ", GetLastError());
      return InpLotSize; // Return default lot size on error
   }

   double atr_value = g_atr_buffer[0];
   TE_Trace("atr_d1", atr_value);
   if(atr_value <= 0)
   {
      if(InpDebugMode) Print("Invalid ATR value: ", atr_value, ", using default lot size");
      return InpLotSize; // Return default lot size if ATR is zero or negative
   }

   // Apply ATR multiplier
   double adjusted_atr = atr_value * InpATRMultiplier;

   // Calculate risk amount based on fixed risk percentage
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double risk_amount = balance * (InpRiskPercent / 100.0);

   // Get symbol properties for accurate calculation
   double point = SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   double tick_value = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double tick_size = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);

   // Calculate value of 1 point in the account currency
   double point_value = tick_value * (point / tick_size);

   // Calculate number of points in the adjusted ATR
   double atr_points = adjusted_atr / point;

   // Calculate amount at risk per lot for an ATR-sized move
   double risk_per_lot = atr_points * point_value;

   if(risk_per_lot <= 0)
   {
      if(InpDebugMode) Print("Error calculating risk per lot");
      return InpLotSize;
   }

   // Calculate lot size to risk exactly the specified percentage of account
   double lot_size = risk_amount / risk_per_lot;

   // Apply lot size limits
   double min_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double max_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double lot_step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);

   lot_size = MathMax(min_lot, MathMin(max_lot, lot_size));
   lot_size = NormalizeDouble(lot_size / lot_step, 0) * lot_step;

   // If lot size is still zero, use minimum allowed
   if(lot_size <= 0)
      lot_size = min_lot;

   // Only log in debug mode and not in backtesting
   if(InpDebugMode && !g_is_backtest)
   {
      Print("Lot size calculation: ", DoubleToString(lot_size, 2), 
            " (Balance: ", DoubleToString(balance, 2),
            ", Risk: ", DoubleToString(risk_amount, 2),
            ", ATR Points: ", DoubleToString(atr_points, 1), ")");
   }

   return lot_size;
}

//+------------------------------------------------------------------+
//| Check for existing positions with our magic number               |
//+------------------------------------------------------------------+
void CheckForExistingPositions()
{
   g_in_long = false;
   g_in_short = false;
   
   // Optimized position checking using select by magic and symbol
   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(PositionSelectByTicket(ticket))
      {
         if(PositionGetString(POSITION_SYMBOL) == _Symbol &&
            PositionGetInteger(POSITION_MAGIC) == InpMagicNumber)
         {
            if(PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY)
               g_in_long = true;
            else if(PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_SELL)
               g_in_short = true;
               
            if(InpDebugMode && !g_is_backtest)
               Print("Found existing position with ticket: ", ticket, 
                     ", Type: ", (g_in_long ? "LONG" : "SHORT"));
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Expert tick function                                             |
//+------------------------------------------------------------------+
void OnTick()
{
   // Update position status - optimized for speed
   CheckForExistingPositions();

   // Get price channel values
   double upperBound, lowerBound;
   if(!GetPriceChannelValues(upperBound, lowerBound))
   {
      if(InpDebugMode) Print("Error getting Price Channel values");
      return;
   }
   
   // Get current prices
   double currentPrice = SymbolInfoDouble(_Symbol, SYMBOL_LAST);
   double askPrice = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bidPrice = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   
   // Get previous bar data to check for breakouts
   double prevClose = 0;
   MqlRates prev_rate[];
   if(CopyRates(_Symbol, PERIOD_CURRENT, 1, 1, prev_rate) > 0)
   {
      prevClose = prev_rate[0].close;
   }
   else
   {
      if(InpDebugMode) Print("Error getting previous bar data");
      return;
   }
   
   // Signal trace (CI parity debugging). tools/mt5_ci/TradeExport.mqh is injected
   // into a COPY of this EA by .github/workflows/backtest-mt5.yml and provides
   // TE_Trace(name, value); the source alone does not compile without that
   // injection. One row per new bar for the values that drive the decisions.
   if(g_last_trace_bar != iTime(_Symbol, PERIOD_CURRENT, 0))
   {
      g_last_trace_bar = iTime(_Symbol, PERIOD_CURRENT, 0);
      TE_Trace("channel_upper", upperBound);
      TE_Trace("channel_lower", lowerBound);
      TE_Trace("prev_close", prevClose);
      TE_Trace("bid", bidPrice);
      TE_Trace("ask", askPrice);
   }

   // Only display status in real trading or if debug is on
   if(!g_is_backtest || InpDebugMode)
   {
      string statusMessage = "=== Bidirectional Price Channel Mean Reversion Strategy ===\n";
      statusMessage += "Price: " + DoubleToString(currentPrice, _Digits) + "\n";
      statusMessage += "Channel: Upper=" + DoubleToString(upperBound, _Digits) + 
                       " / Lower=" + DoubleToString(lowerBound, _Digits) + "\n";
      
      // Check and display trend conditions
      bool longAllowed = IsLongEntryAllowed();
      bool shortAllowed = IsShortEntryAllowed();
      
      statusMessage += "EMA Filter: " + (InpRequireEMAFilter ? "ON" : "OFF") + "\n";
      statusMessage += "SMA Filter: " + (InpRequireSMAFilter ? "ON" : "OFF") + "\n";
      statusMessage += "Long allowed: " + (longAllowed ? "YES" : "NO") + "\n";
      statusMessage += "Short allowed: " + (shortAllowed ? "YES" : "NO") + "\n";
      statusMessage += "Position: " + (g_in_long ? "LONG" : (g_in_short ? "SHORT" : "NONE"));
      
      Comment(statusMessage);
   }

   // LONG TRADING LOGIC
   if(InpTradeDirection != TRADE_DIRECTION_SHORT_ONLY)
   {
      // Long entry signal - Price falls below lower channel (mean reversion buy)
      if(!g_in_long && !g_in_short && prevClose >= lowerBound && bidPrice < lowerBound)
      {
         // Check if trend conditions allow for long entry
         if(IsLongEntryAllowed())
         {
            double lot_size = CalculateLotSize();
            
            // Ensure we have a valid lot size
            double min_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
            if(lot_size < min_lot)
            {
               lot_size = min_lot;
               if(InpDebugMode) Print("Adjusted lot size to minimum: ", DoubleToString(lot_size, 2));
            }

            if(InpDebugMode || !g_is_backtest)
            {
               Print("LONG ENTRY SIGNAL - Price fell below lower channel at ", 
                     DoubleToString(lowerBound, _Digits));
               Print("Mean reversion conditions met for LONG entry");
               Print("Attempting to BUY ", DoubleToString(lot_size, 2), " lots of ", _Symbol);
            }

            if(g_trade.Buy(lot_size, _Symbol, 0, 0, 0, "PChMR_L"))
            {
               if(InpDebugMode || !g_is_backtest)
                  Print("BUY ORDER EXECUTED: ", g_trade.ResultDeal(), 
                        ", Lot size: ", DoubleToString(lot_size, 2));
               g_in_long = true;
            }
            else if(InpDebugMode)
            {
               Print("ERROR executing buy order: ", g_trade.ResultRetcode(),
                     ", ", g_trade.ResultRetcodeDescription());
            }
         }
         else if(InpDebugMode || !g_is_backtest)
         {
            Print("LONG ENTRY SIGNAL IGNORED - Trend conditions not met");
         }
      }
      
      // Long exit signal - Price rises above upper channel (profit taking)
      else if(g_in_long && prevClose <= upperBound && askPrice > upperBound)
      {
         if(InpDebugMode || !g_is_backtest)
         {
            Print("LONG EXIT SIGNAL - Price rose above upper channel at ", 
                  DoubleToString(upperBound, _Digits));
         }

         // Close the long position
         if(g_trade.PositionClose(_Symbol, InpSlippage))
         {
            if(InpDebugMode || !g_is_backtest)
               Print("LONG POSITION CLOSED SUCCESSFULLY");
            g_in_long = false;
         }
         else if(InpDebugMode)
         {
            Print("ERROR closing long position: ", g_trade.ResultRetcode(),
                  ", ", g_trade.ResultRetcodeDescription());
         }
      }
   }
   
   // SHORT TRADING LOGIC
   if(InpTradeDirection != TRADE_DIRECTION_LONG_ONLY)
   {
      // Short entry signal - Price rises above upper channel (mean reversion sell)
      if(!g_in_short && !g_in_long && prevClose <= upperBound && askPrice > upperBound)
      {
         // Check if trend conditions allow for short entry
         if(IsShortEntryAllowed())
         {
            double lot_size = CalculateLotSize();
            
            // Ensure we have a valid lot size
            double min_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
            if(lot_size < min_lot)
            {
               lot_size = min_lot;
               if(InpDebugMode) Print("Adjusted lot size to minimum: ", DoubleToString(lot_size, 2));
            }

            if(InpDebugMode || !g_is_backtest)
            {
               Print("SHORT ENTRY SIGNAL - Price rose above upper channel at ", 
                     DoubleToString(upperBound, _Digits));
               Print("Mean reversion conditions met for SHORT entry");
               Print("Attempting to SELL ", DoubleToString(lot_size, 2), " lots of ", _Symbol);
            }

            if(g_trade.Sell(lot_size, _Symbol, 0, 0, 0, "PChMR_S"))
            {
               if(InpDebugMode || !g_is_backtest)
                  Print("SELL ORDER EXECUTED: ", g_trade.ResultDeal(), 
                        ", Lot size: ", DoubleToString(lot_size, 2));
               g_in_short = true;
            }
            else if(InpDebugMode)
            {
               Print("ERROR executing sell order: ", g_trade.ResultRetcode(),
                     ", ", g_trade.ResultRetcodeDescription());
            }
         }
         else if(InpDebugMode || !g_is_backtest)
         {
            Print("SHORT ENTRY SIGNAL IGNORED - Trend conditions not met");
         }
      }
      
      // Short exit signal - Price falls below lower channel (profit taking)
      else if(g_in_short && prevClose >= lowerBound && bidPrice < lowerBound)
      {
         if(InpDebugMode || !g_is_backtest)
         {
            Print("SHORT EXIT SIGNAL - Price fell below lower channel at ", 
                  DoubleToString(lowerBound, _Digits));
         }

         // Close the short position
         if(g_trade.PositionClose(_Symbol, InpSlippage))
         {
            if(InpDebugMode || !g_is_backtest)
               Print("SHORT POSITION CLOSED SUCCESSFULLY");
            g_in_short = false;
         }
         else if(InpDebugMode)
         {
            Print("ERROR closing short position: ", g_trade.ResultRetcode(),
                  ", ", g_trade.ResultRetcodeDescription());
         }
      }
   }
}