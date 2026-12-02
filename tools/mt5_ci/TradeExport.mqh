//+------------------------------------------------------------------+
//| TradeExport.mqh — closed-deal CSV export + optional trace        |
//|                                                                  |
//| Included into a converted .mq5 by tools/mt5_ci/inject_trade_export.py.|
//| Writes one CSV row per closed position (deals grouped by          |
//| DEAL_POSITION_ID) at the end of the test, and per-call signal     |
//| rows when the EA calls TE_Trace().                                |
//|                                                                  |
//| Output lands in the tester agent's MQL5\Files sandbox:           |
//|   <terminal>\Tester\Agent-<ip>-<port>\MQL5\Files\<prefix>_trades.csv|
//|   <terminal>\Tester\Agent-<ip>-<port>\MQL5\Files\<prefix>_trace.csv |
//|                                                                  |
//| Timestamps are server time. On the CI custom symbol built from   |
//| UTC bars that IS UTC — see docs/mt5_trade_export.md.              |
//+------------------------------------------------------------------+
#ifndef __TRADE_EXPORT_MQH__
#define __TRADE_EXPORT_MQH__

// File name prefix; override before the include if a run needs it.
#ifndef TE_FILE_PREFIX
#define TE_FILE_PREFIX "te"
#endif

//--- TE_OnDeinit() is injected into the EA's OnDeinit (added if absent).
//--- It closes the trace file and writes the trades CSV exactly once.

int      TE_trace_handle = INVALID_HANDLE;
int      TE_trace_rows   = 0;
bool     TE_trades_done  = false;

//+------------------------------------------------------------------+
//| CSV field sanitiser: comments can carry commas/newlines.         |
//+------------------------------------------------------------------+
string TE_Clean(const string value)
{
   string out = value;
   StringReplace(out, ",", ";");
   StringReplace(out, "\"", "'");
   StringReplace(out, "\r", " ");
   StringReplace(out, "\n", " ");
   return out;
}

//+------------------------------------------------------------------+
//| Lazily open the trace CSV for writing; writes the header once.   |
//| FILE_WRITE recreates the file at zero size, so a run never       |
//| appends to rows a previous run left on a reused tester agent.    |
//+------------------------------------------------------------------+
void TE_TraceOpen()
{
   if(TE_trace_handle != INVALID_HANDLE)
      return;
   string name = TE_FILE_PREFIX "_trace.csv";
   int h = FileOpen(name, FILE_WRITE|FILE_TXT|FILE_ANSI);
   if(h == INVALID_HANDLE)
   {
      Print("TE_Trace: cannot create ", name, " err=", GetLastError());
      return;
   }
   FileWriteString(h, "time,name,value\r\n");
   TE_trace_handle = h;
}

//+------------------------------------------------------------------+
//| Per-call signal row: time,name,value. Call once per bar.          |
//+------------------------------------------------------------------+
void TE_Trace(const string name, const double value)
{
   TE_TraceOpen();
   if(TE_trace_handle == INVALID_HANDLE)
      return;
   FileWriteString(TE_trace_handle,
                   TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS));
   FileWriteString(TE_trace_handle, ",");
   FileWriteString(TE_trace_handle, TE_Clean(name));
   FileWriteString(TE_trace_handle, ",");
   FileWriteString(TE_trace_handle, StringFormat("%.10g", value));
   FileWriteString(TE_trace_handle, "\r\n");
   // Flush in batches: FileFlush every row would dominate tester time.
   if((++TE_trace_rows & 0x1FF) == 0)
      FileFlush(TE_trace_handle);
}

void TE_Trace(const string name, const string value)
{
   TE_TraceOpen();
   if(TE_trace_handle == INVALID_HANDLE)
      return;
   FileWriteString(TE_trace_handle,
                   TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS));
   FileWriteString(TE_trace_handle, ",");
   FileWriteString(TE_trace_handle, TE_Clean(name));
   FileWriteString(TE_trace_handle, ",");
   FileWriteString(TE_trace_handle, TE_Clean(value));
   FileWriteString(TE_trace_handle, "\r\n");
   if((++TE_trace_rows & 0x1FF) == 0)
      FileFlush(TE_trace_handle);
}

//+------------------------------------------------------------------+
//| Aggregated per-position record while scanning deal history.       |
//+------------------------------------------------------------------+
struct TE_Position
{
   ulong     position_id;
   string    symbol;
   bool      is_long;
   bool      has_entry;
   datetime  open_time;
   double    open_price;
   double    volume;        // summed entry volume (lots)
   int       entry_count;
   datetime  close_time;
   double    close_price;     // last exit deal price (fallback only)
   double    exit_volume;     // summed exit-deal volume (lots)
   double    exit_value;      // summed exit price * volume
   double    contract_size;   // SYMBOL_TRADE_CONTRACT_SIZE of `symbol`
   int       exit_count;
   double    profit;        // DEAL_PROFIT, summed over all deals
   double    commission;    // DEAL_COMMISSION, summed
   double    swap;          // DEAL_SWAP, summed
   long      magic;
   string    comment;       // comment of the last exit deal
   int       reason;        // DEAL_REASON of the last exit deal
};

void TE_PositionReset(TE_Position &p)
{
   p.position_id = 0;
   p.symbol      = "";
   p.is_long     = false;
   p.has_entry   = false;
   p.open_time   = 0;
   p.open_price  = 0.0;
   p.volume      = 0.0;
   p.entry_count = 0;
   p.close_time  = 0;
   p.close_price = 0.0;
   p.exit_volume = 0.0;
   p.exit_value  = 0.0;
   p.contract_size = 0.0;
   p.exit_count  = 0;
   p.profit      = 0.0;
   p.commission  = 0.0;
   p.swap        = 0.0;
   p.magic       = 0;
   p.comment     = "";
   p.reason      = -1;
}

//+------------------------------------------------------------------+
//| Add one history deal to its position aggregate.                   |
//+------------------------------------------------------------------+
void TE_PositionAdd(TE_Position &positions[], const ulong ticket)
{
   long entry = HistoryDealGetInteger(ticket, DEAL_ENTRY);
   long dtype = HistoryDealGetInteger(ticket, DEAL_TYPE);
   if(dtype != DEAL_TYPE_BUY && dtype != DEAL_TYPE_SELL)
      return; // balance/credit operations carry no position

   ulong pos_id = (ulong)HistoryDealGetInteger(ticket, DEAL_POSITION_ID);
   datetime t   = (datetime)HistoryDealGetInteger(ticket, DEAL_TIME);
   double  price= HistoryDealGetDouble(ticket, DEAL_PRICE);
   double  vol  = HistoryDealGetDouble(ticket, DEAL_VOLUME);

   int idx = -1;
   for(int i = 0; i < ArraySize(positions); i++)
      if(positions[i].position_id == pos_id) { idx = i; break; }
   if(idx < 0)
   {
      idx = ArraySize(positions);
      ArrayResize(positions, idx + 1);
      TE_PositionReset(positions[idx]);
      positions[idx].position_id = pos_id;
      positions[idx].symbol = HistoryDealGetString(ticket, DEAL_SYMBOL);
      // Contract size converts the CSV's lot volume into the platform's
      // unit quantity; the reader refuses a non-positive value.
      positions[idx].contract_size = SymbolInfoDouble(
         positions[idx].symbol, SYMBOL_TRADE_CONTRACT_SIZE);
   }
   // NB: MQL5 has no local reference variables — index the array directly.

   positions[idx].profit     += HistoryDealGetDouble(ticket, DEAL_PROFIT);
   positions[idx].commission += HistoryDealGetDouble(ticket, DEAL_COMMISSION);
   positions[idx].swap       += HistoryDealGetDouble(ticket, DEAL_SWAP);

   bool is_entry = (entry == DEAL_ENTRY_IN || entry == DEAL_ENTRY_INOUT);
   bool is_exit  = (entry == DEAL_ENTRY_OUT || entry == DEAL_ENTRY_OUT_BY
                    || entry == DEAL_ENTRY_INOUT);
   if(is_entry)
   {
      // First entry deal fixes direction/open; later entries add volume
      // (position averaging — flagged in docs as lossy).
      if(!positions[idx].has_entry)
      {
         positions[idx].has_entry = true;
         positions[idx].is_long   = (dtype == DEAL_TYPE_BUY);
         positions[idx].open_time = t;
         positions[idx].open_price= price;
         positions[idx].magic     = (long)HistoryDealGetInteger(ticket, DEAL_MAGIC);
      }
      positions[idx].volume      += vol;
      positions[idx].entry_count += 1;
   }
   if(is_exit)
   {
      positions[idx].close_time  = t;   // last exit wins
      positions[idx].close_price = price;
      // Quantity-weighted exit price, the same basis runner.job uses for
      // trades.parquet (partial TP ladders must not show the last leg).
      positions[idx].exit_volume += vol;
      positions[idx].exit_value  += price * vol;
      positions[idx].exit_count  += 1;
      positions[idx].reason      = (int)HistoryDealGetInteger(ticket, DEAL_REASON);
      string c = HistoryDealGetString(ticket, DEAL_COMMENT);
      if(c != "")
         positions[idx].comment = c;
   }
}

//+------------------------------------------------------------------+
//| DEAL_REASON -> platform-ish exit_reason vocabulary.              |
//+------------------------------------------------------------------+
string TE_ReasonName(const int reason)
{
   switch(reason)
   {
      case DEAL_REASON_SL:     return "stop_loss";
      case DEAL_REASON_TP:     return "take_profit";
      case DEAL_REASON_EXPERT: return "signal";
      default:                 return "deal";
   }
}

//+------------------------------------------------------------------+
//| Write one closed-position row. ``p`` arrives by reference — the    |
//| only place MQL5 allows ``&``.                                    |
//+------------------------------------------------------------------+
void TE_WriteTradeRow(const int handle, TE_Position &p)
{
   if(!p.has_entry || p.exit_count == 0 || p.volume <= 0.0)
      return; // open positions and empty shells are not closed trades
   // Same basis as runner.job's trades.parquet: exit_price is the
   // volume-weighted mean of the exit legs, not the last leg's price.
   double exit_price = p.close_price;
   if(p.exit_volume > 0.0)
      exit_price = p.exit_value / p.exit_volume;
   FileWriteString(handle, StringFormat("%I64u", p.position_id));
   FileWriteString(handle, ",");
   FileWriteString(handle, TE_Clean(p.symbol));
   FileWriteString(handle, ",");
   FileWriteString(handle, p.is_long ? "LONG" : "SHORT");
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.volume));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.contract_size));
   FileWriteString(handle, ",");
   FileWriteString(handle, TimeToString(p.open_time, TIME_DATE|TIME_SECONDS));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.open_price));
   FileWriteString(handle, ",");
   FileWriteString(handle, TimeToString(p.close_time, TIME_DATE|TIME_SECONDS));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", exit_price));
   FileWriteString(handle, ",");
   // SL/TP are not recoverable from deal history; kept as empty columns
   // so the schema stays stable. See docs/mt5_trade_export.md.
   FileWriteString(handle, ",");
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.commission));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.swap));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%.10g", p.profit));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%I64d", p.magic));
   FileWriteString(handle, ",");
   FileWriteString(handle, StringFormat("%d", p.exit_count));
   FileWriteString(handle, ",");
   FileWriteString(handle, TE_Clean(p.comment));
   FileWriteString(handle, ",");
   FileWriteString(handle, TE_ReasonName(p.reason));
   FileWriteString(handle, "\r\n");
}

//+------------------------------------------------------------------+
//| Write the closed-position CSV once. Called from TE_OnDeinit().    |
//+------------------------------------------------------------------+
void TE_ExportTrades()
{
   if(TE_trades_done)
      return;
   TE_trades_done = true;

   HistorySelect(0, TimeCurrent());
   TE_Position positions[];
   int deals = HistoryDealsTotal();
   for(int i = 0; i < deals; i++)
   {
      ulong ticket = HistoryDealGetTicket(i);
      if(ticket == 0)
         continue;
      TE_PositionAdd(positions, ticket);
   }

   string name = TE_FILE_PREFIX "_trades.csv";
   int h = FileOpen(name, FILE_WRITE|FILE_TXT|FILE_ANSI);
   if(h == INVALID_HANDLE)
   {
      Print("TE_ExportTrades: cannot write ", name, " err=", GetLastError());
      return;
   }
   FileWriteString(h,
      "position_id,symbol,direction,volume,contract_size,open_time,"
      "open_price,close_time,close_price,sl,tp,commission,swap,profit,"
      "magic,exit_count,comment,reason\r\n");

   for(int i = 0; i < ArraySize(positions); i++)
      TE_WriteTradeRow(h, positions[i]);
   FileFlush(h);
   FileClose(h);
}

//+------------------------------------------------------------------+
//| Injected into OnDeinit (appended when the EA has none).           |
//+------------------------------------------------------------------+
void TE_OnDeinit()
{
   if(TE_trace_handle != INVALID_HANDLE)
   {
      FileFlush(TE_trace_handle);
      FileClose(TE_trace_handle);
      TE_trace_handle = INVALID_HANDLE;
   }
   TE_ExportTrades();
}

#endif // __TRADE_EXPORT_MQH__
