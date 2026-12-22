#!/usr/bin/env python3
"""
IB Bridge — Connects your local TWS to the cloud dashboard.

Usage:
    ib-bridge --server https://your-app.railway.app --token YOUR_TOKEN
    ib-bridge --server https://your-app.railway.app --token YOUR_TOKEN --ib-port 7496
"""

import argparse
import json
import math
import sys
import threading
import time
from datetime import datetime

import certifi
import numpy as np
import pandas as pd
import requests
import socketio
from ibapi.client import EClient
from ibapi.wrapper import EWrapper
from ibapi.contract import Contract
from ibapi.execution import ExecutionFilter

from bridge.indicators import calculate_macd, calculate_rsi, calculate_koncorde, sma, ema
from bridge.signals import generate_signal
from bridge.backtester import run_backtest

MA_PERIODS = [200, 100, 50, 20]
EMA_PERIOD = 9

# ══════════════════════════════════════════════════════════════
#  CONFIG
# ══════════════════════════════════════════════════════════════

SCAN_INTERVAL = 300
PORTFOLIO_INTERVAL = 30
IB_CLIENT_ID = 50
# Espejo de config.SIGNALS_INTRADAY_REFRESH_MINUTES (el bridge es self-contained
# y no importa config.py). Cada cuantos minutos se re-evalua la señal durante la
# rueda; 0 = solo cierres confirmados. MANTENER EN PARIDAD con config.py.
SIGNALS_INTRADAY_REFRESH_MINUTES = 60

# ══════════════════════════════════════════════════════════════
#  ANSI COLORS
# ══════════════════════════════════════════════════════════════

G = "\033[92m"
R = "\033[91m"
Y = "\033[93m"
C = "\033[96m"
W = "\033[0m"


def log(msg, color=W):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"{color}[{ts}] {msg}{W}")


# ══════════════════════════════════════════════════════════════
#  JSON HELPER
# ══════════════════════════════════════════════════════════════

def clean(obj):
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, np.ndarray):
        return clean(obj.tolist())
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


# ══════════════════════════════════════════════════════════════
#  IB CONNECTION
# ══════════════════════════════════════════════════════════════

class BridgeIB(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.connected_event = threading.Event()
        self.historical_data = {}
        self.hist_done = {}
        self.hist_error = {}          # req_id -> errorCode de IB (162/200), si hubo
        # Momento de nuestra ultima baja de datos de cuenta. IB contesta con un
        # 2100 que NO es una falla; ver error() para por que se silencia por
        # ventana de tiempo y no metiendolo en la lista de ignorados.
        self.account_unsub_at = 0.0
        self.market_data = {}
        self.portfolio_positions = []
        self.portfolio_done = False
        self.account_values = {}
        self.account_done = False
        self.open_orders = []
        self.open_orders_done = False
        self.pending_execs = {}       # exec_id -> partial fill dict (awaiting commission report)
        self.new_fills = []           # completed fills (exec + commission), ready to send
        self.executions_done = False
        self.sent_order_ids = set()   # order_ids already emitted to the server this run
        # Last COMPLETE scan snapshot — re-emitted verbatim after every
        # (re)connect so a restarted server (which lost its in-memory store)
        # repopulates in seconds instead of waiting for the next full scan.
        self.last_analysis = {}       # {symbol: result} from the last stock scan
        self.last_stock_list = []     # symbols in that scan (order matters)
        self.last_etf_analysis = {}   # {symbol: result} from the last ETF scan
        self.last_etf_list = []       # ETF symbols in that scan

    def nextValidId(self, orderId):
        self.connected_event.set()

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        ignored = [2104, 2106, 2158, 2119, 2108, 2103, 2105, 2174, 2176]
        if errorCode in ignored:
            return
        if errorCode == 2100 and time.time() - self.account_unsub_at < 5:
            # IB acusando NUESTRA propia reqAccountUpdates(False, "") de recien.
            # No va a la lista de ignorados a proposito: el mismo 2100 llega
            # cuando otro cliente API nos pisa la suscripcion de cuenta, y ahi
            # la cartera deja de actualizarse en silencio. Silenciarlo siempre
            # taparia justo el caso que hay que ver.
            return
        if errorCode in [162, 200]:
            self.hist_done[reqId] = True
            self.hist_error[reqId] = errorCode
        log(f"IB Error {errorCode}: {errorString}", Y)

    def unsubscribe_account(self):
        """Baja de los datos de cuenta, anotando cuando — para distinguir el
        2100 que contesta IB de uno que mande otro cliente API."""
        self.account_unsub_at = time.time()
        self.reqAccountUpdates(False, "")

    def historicalData(self, reqId, bar):
        if reqId not in self.historical_data:
            self.historical_data[reqId] = []
        self.historical_data[reqId].append({
            "date": bar.date, "open": bar.open, "high": bar.high,
            "low": bar.low, "close": bar.close, "volume": float(bar.volume),
        })

    def historicalDataEnd(self, reqId, start, end):
        self.hist_done[reqId] = True

    def updatePortfolio(self, contract, position, marketPrice, marketValue,
                        averageCost, unrealizedPNL, realizedPNL, accountName):
        if position != 0:
            self.portfolio_positions.append({
                "symbol": contract.symbol, "secType": contract.secType,
                "position": float(position), "marketPrice": marketPrice,
                "marketValue": marketValue, "averageCost": averageCost,
                "unrealizedPNL": unrealizedPNL, "realizedPNL": realizedPNL,
                # Datos del CONTRATO. Para una opcion `contract.symbol` es el
                # SUBYACENTE: sin right/strike/expiry el server no puede saber
                # si la tenencia gana cuando el subyacente sube o baja, y Mi
                # Cartera terminaba narrando un PUT como una tenencia larga.
                "localSymbol": getattr(contract, "localSymbol", "") or "",
                "right": getattr(contract, "right", "") or "",
                "strike": float(getattr(contract, "strike", 0) or 0) or None,
                "expiry": getattr(contract, "lastTradeDateOrContractMonth", "") or "",
                "multiplier": getattr(contract, "multiplier", "") or "",
            })

    def updateAccountValue(self, key, val, currency, accountName):
        if currency == "USD":
            self.account_values[key] = val

    def accountDownloadEnd(self, accountName):
        self.account_done = True

    def openOrder(self, orderId, contract, order, orderState):
        self.open_orders.append({
            "orderId": orderId, "symbol": contract.symbol,
            "action": order.action, "qty": float(order.totalQuantity),
            "quantity": float(order.totalQuantity),
            "orderType": order.orderType, "order_type": order.orderType,
            "lmtPrice": order.lmtPrice, "lmt_price": order.lmtPrice,
            "auxPrice": order.auxPrice, "aux_price": order.auxPrice,
            "parent_id": int(getattr(order, "parentId", 0) or 0),
            "status": orderState.status,
        })

    def openOrderEnd(self):
        self.open_orders_done = True

    def tickPrice(self, reqId, tickType, price, attrib):
        if reqId not in self.market_data:
            self.market_data[reqId] = {}
        types = {1: "bid", 2: "ask", 4: "last",
                 66: "delayed_bid", 67: "delayed_ask", 68: "delayed_last"}
        if tickType in types:
            self.market_data[reqId][types[tickType]] = price

    # --- Executions (fills, for Trades Historicos) ---
    def execDetails(self, reqId, contract, execution):
        try:
            raw_time = str(execution.time or "").strip()
            date_part = raw_time.split()[0] if raw_time else ""
            date_str = _format_bar_date(date_part) if date_part else ""
            try:
                weekday = datetime.strptime(date_str, "%Y-%m-%d").strftime("%A") if date_str else ""
            except ValueError:
                weekday = ""

            is_option = contract.secType == "OPT"
            symbol = contract.localSymbol if is_option and contract.localSymbol else contract.symbol

            self.pending_execs[execution.execId] = {
                "symbol": symbol,
                "action": "BUY" if execution.side == "BOT" else "SELL",
                "filled_qty": float(execution.shares),
                "avg_fill_price": float(execution.price),
                "lmt_price": float(execution.price),
                "order_type": "",
                "exchange": execution.exchange,
                "parent_id": 0,
                "order_id": execution.orderId,
                "perm_id": str(execution.permId),
                "date": date_str,
                "datetime": date_str,
                "weekday": weekday,
                "hour": None,
                "sec_type": contract.secType,
                "currency": contract.currency,
                "realized_pnl": 0.0,
                "commission": 0.0,
            }
        except Exception as e:
            log(f"execDetails error: {e}", Y)

    def execDetailsEnd(self, reqId):
        self.executions_done = True

    def commissionReport(self, commissionReport):
        pending = self.pending_execs.get(commissionReport.execId)
        if pending is None:
            return
        pending["commission"] = float(commissionReport.commission or 0)
        rpnl = commissionReport.realizedPNL
        if rpnl is not None and rpnl < 1e15:  # IB sends a sentinel huge value when N/A
            pending["realized_pnl"] = float(rpnl)
        self.new_fills.append(pending)
        del self.pending_execs[commissionReport.execId]


def make_contract(symbol):
    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.currency = "USD"
    return c


def count_signals(*pools):
    """BUY/SELL del ciclo COMPLETO (acciones + ETFs, incluido lo que se reuso
    del cache horario). Se contaba sobre el buffer del ultimo lote, que se
    vacia cada 10 simbolos: el resumen describia los ultimos <10 simbolos de
    acciones, y daba 0 BUY / 0 SELL fijo en cuanto la hora ya estaba
    analizada. Es el unico numero que se mira de un vistazo para saber si el
    sistema encontro algo."""
    rows = [r for pool in pools for r in (pool or {}).values()]
    buys = sum(1 for r in rows if r.get("signal") == "BUY")
    sells = sum(1 for r in rows if r.get("signal") == "SELL")
    return buys, sells, len(rows)


def no_bars_reason(app, req_id, timeout):
    """Por que no hay barras. Decir "timeout" para cualquier lista vacia
    mandaba a buscar un problema de red que no existia: con el error 200 el
    handler marca hist_done al instante y el loop sale en menos de un segundo
    — el sintoma es un simbolo que IB no conoce, no una demora."""
    err = app.hist_error.get(req_id)
    if err == 200:
        return "IB no reconoce el contrato (error 200) — revisar el simbolo"
    if err == 162:
        return "IB no devolvio datos historicos (error 162)"
    if app.hist_done.get(req_id):
        return "IB respondio sin barras"
    return f"timeout after {timeout}s"


def fetch_historical(app, symbol, req_id, duration="1 Y"):
    app.historical_data[req_id] = []
    app.hist_done[req_id] = False
    app.hist_error.pop(req_id, None)
    app.reqHistoricalData(
        req_id, make_contract(symbol), "",
        duration, "1 day", "TRADES", 1, 1, False, [],
    )
    start = time.time()
    timeout = 25 if duration == "5 Y" else 15
    while not app.hist_done.get(req_id, False) and time.time() - start < timeout:
        time.sleep(0.1)  # More responsive polling
    bars = app.historical_data.get(req_id, [])
    if not bars:
        log(f"  No bars for {symbol} ({no_bars_reason(app, req_id, timeout)})", Y)
    elif len(bars) < 50:
        log(f"  {symbol}: only {len(bars)} bars (need 50)", Y)
    return bars


def fetch_new_fills(app, req_id):
    """Pull executions IB reports since the bridge connected (reqExecutions
    typically only surfaces recent/current-session fills), pair each with
    its commission report, and return the ones not yet sent."""
    app.executions_done = False
    app.reqExecutions(req_id, ExecutionFilter())

    start = time.time()
    while not app.executions_done and time.time() - start < 10:
        time.sleep(0.1)
    time.sleep(1.5)  # commissionReport callbacks trail execDetails slightly

    fills = app.new_fills
    app.new_fills = []

    new_fills = [f for f in fills if f["order_id"] not in app.sent_order_ids]
    for f in new_fills:
        app.sent_order_ids.add(f["order_id"])
    return new_fills


# ══════════════════════════════════════════════════════════════
#  STOCK LIST
# ══════════════════════════════════════════════════════════════

FALLBACK_STOCKS = [
    "AAPL", "MSFT", "AMZN", "NVDA", "GOOGL", "META", "TSLA", "BRK B",
    "JPM", "V", "UNH", "XOM", "JNJ", "MA", "PG", "AVGO", "HD", "CVX",
    "MRK", "ABBV", "LLY", "KO", "PEP", "BAC", "COST", "TMO", "MCD",
    "WMT", "CSCO", "CRM", "ACN", "ABT", "ADBE", "AMD", "NFLX", "DHR",
    "ORCL", "TXN", "INTC", "QCOM", "UBER", "MS", "GS", "SCHW", "MELI",
    "DIS", "NKE", "PYPL", "XYZ", "COIN",   # XYZ = Block (ex SQ, renombrado 2025)
    # 51-100
    "NOW", "ISRG", "BKNG", "AMGN", "AMAT", "AXP", "IBM", "GE", "CAT",
    "LRCX", "MDLZ", "ADI", "GILD", "REGN", "VRTX", "PANW", "SYK", "SNPS",
    "CDNS", "KLAC", "BSX", "MRSH", "CME", "CB", "PGR", "ABNB", "SHOP",
    # MRSH = Marsh & McLennan (ex MMC). Con el ticker viejo IB tiraba
    # "Error 200: no se encuentra definicion del activo" todos los ciclos
    # y yfinance devolvia 0 filas: el simbolo quedaba fuera del universo.
    "ICE", "MCO", "APH", "CRWD", "WDAY", "MAR", "HLT", "FTNT", "MRVL",
    "DASH", "ROP", "MNST", "MSCI", "DXCM", "CPRT", "IDXX", "TTD", "ON",
    "MCHP", "TEAM", "GEN", "FSLR", "ENPH",
]


FALLBACK_ETFS = [
    "SPY", "QQQ", "IWM", "DIA", "VOO", "VTI", "EFA", "EEM",
    "VWO", "VEA", "IEMG", "AGG", "BND", "TLT", "IEF", "SHY",
    "LQD", "HYG", "TIP", "VCIT", "VNQ", "XLRE", "IYR", "VNQI",
    "XLF", "XLK", "XLV", "XLE", "XLI", "XLY", "XLP", "XLU",
    "XLB", "XLC", "ARKK", "ARKW", "ARKG", "ARKF",
    "GLD", "SLV", "GDX", "IAU", "USO", "UNG",
    "SMH", "SOXX", "XBI", "IBB", "ITB", "XHB",
    "KRE", "XME", "XRT", "HACK", "BOTZ", "ROBO",
    "VIG", "SCHD", "DVY", "HDV", "VYM", "DGRO",
    "MTUM", "VLUE", "QUAL", "SIZE", "USMV",
    "RSP", "SPHD", "SPLV", "MOAT", "COWZ",
    "TQQQ", "SQQQ", "SPXL", "SPXS", "UVXY",
    # 78-110: broad/estilo, internacionales, bonos, sectoriales/tematicos
    "IVV", "QQQM", "VT", "ACWI", "IWF", "IWD", "IWB", "VUG", "VTV",
    "IJH", "IJR", "MDY", "VXUS",
    "BNDX", "EMB", "MUB", "JNK", "BKLN",
    "EWJ", "EWZ", "FXI", "INDA", "KWEB", "EWT", "EWY",
    "JETS", "XOP", "OIH", "IGV", "VGT", "GDXJ", "ICLN", "TAN", "LIT",
    "DBC", "DBA",
]


_ETF_SET = set(FALLBACK_ETFS)


def get_stock_list():
    return FALLBACK_STOCKS[:100]


def get_etf_list():
    return FALLBACK_ETFS[:100]


def split_held(positions):
    """Separa las tenencias en (acciones, ETFs) para no mezclar universos.

    IB reporta los ETFs con secType "STK" (para IB un ETF ES una accion), asi
    que filtrar por secType=="STK" metia un ETF en cartera (USO, SQQQ...) en la
    lista del escaner de ACCIONES cuando ese mismo simbolo ya estaba en la de
    ETFs. El simbolo se analizaba DOS veces por ciclo, en momentos distintos de
    la pasada, y cada tab mostraba un score distinto para el mismo activo.

    Un ETF conocido se manda al universo de ETFs; uno que no esta en la lista
    curada sigue yendo a acciones para que igual tenga historicos/chart en Mi
    Cartera (ese era el motivo original del merge de tenencias).

    OPCIONES: `contract.symbol` de un contrato ES el subyacente, asi que la
    tenencia tambien tiene que mergearse — si no, Mi Cartera no tiene analisis
    de la accion y la ficha del contrato sale sin grafico ni veredicto (el
    mismo agujero que tenia IBIT antes del merge)."""
    held = {p["symbol"] for p in positions
            if p.get("secType") in ("STK", "OPT") and p.get("symbol")}
    etfs = {s for s in held if s in _ETF_SET}
    return held - etfs, etfs


# ══════════════════════════════════════════════════════════════
#  ANALYSIS
# ══════════════════════════════════════════════════════════════

def _format_bar_date(raw_date):
    """Convert IB bar date to YYYY-MM-DD format."""
    s = str(raw_date).strip()
    # IB formats: "20240315" (8 digits) or "2024-03-15" or "20240315  00:00:00" etc.
    s = s.split()[0]  # drop any time component
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s  # already YYYY-MM-DD or similar


_MKT_OPEN_MIN = 9 * 60 + 30
_MKT_CLOSE_MIN = 16 * 60


def _now_et():
    """Hora actual en America/New_York."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        from datetime import timedelta, timezone
        _utc = datetime.now(timezone.utc)
        return _utc - timedelta(hours=4 if 3 <= _utc.month <= 11 else 5)


def _last_session_day(now_et):
    """Fecha de la ultima rueda CERRADA (espejo de vista_web._last_session_day)."""
    from datetime import timedelta
    d = now_et.date()
    if not (now_et.weekday() < 5
            and (now_et.hour * 60 + now_et.minute) >= _MKT_CLOSE_MIN):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def signal_epoch(now_et=None):
    """Sello del ciclo de analisis — espejo de vista_web.signal_epoch, MANTENER
    PARIDAD. Con la rueda abierta avanza cada SIGNALS_INTRADAY_REFRESH_MINUTES
    alineado al reloj; fuera del horario, una sola epoca por rueda cerrada."""
    minutes = max(0, int(SIGNALS_INTRADAY_REFRESH_MINUTES or 0))
    if minutes <= 0:
        return ""
    now_et = now_et or _now_et()
    mins = now_et.hour * 60 + now_et.minute
    if now_et.weekday() < 5 and _MKT_OPEN_MIN <= mins < _MKT_CLOSE_MIN:
        return f"{now_et.date().isoformat()}#{mins // minutes:03d}"
    return f"{_last_session_day(now_et)}#cierre"


def _analysis_is_fresh(sig, epoch):
    """True si ese analisis ya se calculo en esta epoca (no recalcular)."""
    return bool(epoch) and bool(sig) and sig.get("epoch") == epoch


def _drop_partial_bar(df):
    """Decide si la barra del dia EN CURSO entra al analisis — espejo de
    vista_web._drop_partial_bar, MANTENER PARIDAD.

    Con SIGNALS_INTRADAY_REFRESH_MINUTES > 0 la barra viva se mantiene (el
    analisis mira el precio de hoy); lo que evita el parpadeo es la epoca de
    `signal_epoch`, que congela el resultado hasta el proximo salto de hora.
    Con 0 vuelve el modo viejo: se descarta la vela de hoy hasta las 16:00 ET.
    En ambos modos se descarta una ultima barra con cierre NaN."""
    if df is None or len(df) < 2:
        return df
    try:
        last_close = df["close"].iloc[-1]
        if last_close is None or last_close != last_close:   # NaN
            return df.iloc[:-1]
    except Exception:
        pass
    if max(0, int(SIGNALS_INTRADAY_REFRESH_MINUTES or 0)) > 0:
        return df
    try:
        now_et = _now_et()
        if now_et.hour >= 16:
            return df
        last_raw = str(df["date"].iloc[-1]).strip().split()[0].replace("-", "")[:8]
        if last_raw == now_et.strftime("%Y%m%d"):
            return df.iloc[:-1]
    except Exception:
        pass
    return df


def analyze_stock(ib_app, symbol, req_id):
    bars = fetch_historical(ib_app, symbol, req_id, duration="5 Y")
    if not bars:
        log(f"  {symbol}: No bars returned", Y)
        return None
    if len(bars) < 50:
        log(f"  {symbol}: Insufficient bars ({len(bars)} < 50), skipping", Y)
        return None

    try:
        df = pd.DataFrame(bars)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = _drop_partial_bar(df)
        if len(df) < 50:
            return None

        macd_df = calculate_macd(df)
        rsi_df = calculate_rsi(df)
        koncorde_df = calculate_koncorde(df)

        indicators = {"macd": macd_df, "rsi": rsi_df, "koncorde": koncorde_df}
        signal_result = generate_signal(indicators)
        backtest_result = run_backtest(df, indicators_dict=indicators)

        price = float(df["close"].iloc[-1])
        close = df["close"]
        # Sello temporal del analisis: `as_of` es la fecha de la ultima barra
        # usada, `epoch` la ventana horaria (el loop la usa para no recalcular)
        # y `live_bar` avisa que esa vela todavia se esta formando.
        _now = _now_et()
        _as_of = _format_bar_date(df["date"].iloc[-1])
        _live = bool(_as_of == _now.date().isoformat() and _now.weekday() < 5
                     and (_now.hour * 60 + _now.minute) < _MKT_CLOSE_MIN)

        avg_vol = df["volume"].iloc[-20:].mean()
        dv = float(price * avg_vol)
        dollar_vol = dv if not (math.isnan(dv) or math.isinf(dv)) else 0.0

        ohlc = []
        dates = []
        for _, row in df.iterrows():
            d = _format_bar_date(row.get("date", ""))
            dates.append(d)
            ohlc.append({
                "time": d,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            })

        mas = {}
        for p in MA_PERIODS:
            if len(close) >= p:
                ma_series = sma(close, p)
                mas[f"sma{p}"] = [round(float(x), 2) if not pd.isna(x) else None for x in ma_series]
                mas[f"sma{p}_val"] = round(float(ma_series.iloc[-1]), 2)
            else:
                mas[f"sma{p}"] = []
                mas[f"sma{p}_val"] = None

        if len(close) >= EMA_PERIOD:
            ema_series = ema(close, EMA_PERIOD)
            mas["ema9"] = [round(float(x), 2) if not pd.isna(x) else None for x in ema_series]
            mas["ema9_val"] = round(float(ema_series.iloc[-1]), 2)
        else:
            mas["ema9"] = []
            mas["ema9_val"] = None

        chart_data = {
            "ohlc": ohlc,
            "dates": dates,
            "mas": mas,
            "macd": {
                "hist": [float(v) if not pd.isna(v) else None for v in macd_df["hist"]],
                "macd": [float(v) if not pd.isna(v) else None for v in macd_df["macd"]],
                "signal": [float(v) if not pd.isna(v) else None for v in macd_df["signal"]],
            },
            "rsi": [float(v) if not pd.isna(v) else None for v in rsi_df["rsi"]],
            "koncorde": {
                "verde": [float(v) if not pd.isna(v) else None for v in koncorde_df["verde"]],
                "marron": [float(v) if not pd.isna(v) else None for v in koncorde_df["marron"]],
                "azul": [float(v) if not pd.isna(v) else None for v in koncorde_df["azul"]],
                "media": [float(v) if not pd.isna(v) else None for v in koncorde_df["media"]],
            },
        }

        return clean({
            "symbol": symbol,
            "price": price,
            "dollar_vol": dollar_vol,
            "as_of": _as_of,
            "epoch": signal_epoch(_now),
            "live_bar": _live,
            "signal": signal_result.get("signal", "NEUTRAL"),
            "signal_label": signal_result.get("signal_label", "NEUTRAL"),
            "strength": signal_result.get("strength", 0),
            "conditions_met": signal_result.get("conditions_met", 0),
            "macd_ok": signal_result.get("macd_ok", False),
            "rsi_ok": signal_result.get("rsi_ok", False),
            "konc_ok": signal_result.get("konc_ok", False),
            "macd_detail": signal_result.get("macd_detail", ""),
            "rsi_detail": signal_result.get("rsi_detail", ""),
            "konc_detail": signal_result.get("konc_detail", ""),
            "values": signal_result.get("values", {}),
            "backtest": backtest_result,
            "chart": chart_data,
        })
    except Exception as e:
        log(f"Analysis error for {symbol}: {e}", R)
        return None


# ══════════════════════════════════════════════════════════════
#  MAIN BRIDGE LOOP
# ══════════════════════════════════════════════════════════════

def _refresh_portfolio(ib_app, log, timeout=15):
    """Pull current positions/account values/open orders from TWS.
    Leaves reqAccountUpdates subscribed on return -- the caller unsubscribes
    (reqAccountUpdates(False, "")) after it has sent the data, matching the
    original single-use-per-cycle flow."""
    ib_app.portfolio_positions = []
    ib_app.account_values = {}
    ib_app.account_done = False
    ib_app.open_orders = []
    ib_app.open_orders_done = False
    ib_app.reqAccountUpdates(True, "")
    ib_app.reqAllOpenOrders()

    # A fixed sleep here is fragile — right after a big stock scan TWS can
    # be slow to flush the account download, and a short wait would ship
    # an empty portfolio. Poll accountDownloadEnd instead.
    wait_start = time.time()
    while not ib_app.account_done and time.time() - wait_start < timeout:
        time.sleep(0.2)
    if not ib_app.account_done:
        log(f"  Timeout esperando datos de cartera de TWS ({timeout}s), usando lo que haya", Y)


def safe_emit(sio, event, data, server_url=None, authenticated=None, retries=8, retry_delay=4):
    """Emit that survives a mid-scan WebSocket drop instead of crashing the
    whole bridge. Just waits for python-socketio's own background
    reconnection (reconnection=True) to restore the transport and for the
    'connect' handler's re-auth handshake to finish, then sends.

    Important: this must NOT also trigger a manual sio.connect()/disconnect()
    here. Doing that raced with the library's own auto-reconnect thread and
    produced two simultaneous connections fighting each other — the server
    logs showed a fresh connection authenticate successfully and then get
    closed within milliseconds, on a loop, every ~20s (exactly pingTimeout).
    Let the library own reconnection; we only wait for it."""
    for attempt in range(retries):
        try:
            if not sio.connected:
                log(f"  Conexion caida, esperando reconexion... (intento {attempt + 1}/{retries})", Y)
                for _ in range(retry_delay * 10):
                    if sio.connected:
                        break
                    time.sleep(0.1)
            if sio.connected and authenticated is not None and not authenticated.is_set():
                authenticated.wait(timeout=10)
            if not sio.connected:
                raise RuntimeError("aun desconectado tras esperar")
            sio.emit(event, data)
            return True
        except Exception as e:
            log(f"  No se pudo enviar '{event}' (intento {attempt + 1}/{retries}): {e}", Y)
            time.sleep(retry_delay)
    log(f"  Se descarto el envio de '{event}' tras {retries} intentos", R)
    return False


CONNECT_BACKOFF_S = (5, 10, 20, 30, 60)


def connect_with_retry(sio, server_url, sleep=time.sleep, max_attempts=None):
    """Conexion INICIAL al servidor, reintentando hasta que responda.

    La reconexion automatica de socketio.Client solo actua sobre una conexion
    que ya existio: si el primer connect() falla, lanza y listo. Y el caso
    normal de ese fallo no es una URL mal escrita sino el servidor
    redeployando (Railway devuelve 502 unos segundos mientras arranca la
    version nueva): cortar el proceso ahi obligaba a relanzarlo a mano cada
    vez que un deploy coincidia con el arranque. Espera creciente hasta 60s;
    Ctrl+C lo corta. Devuelve la cantidad de intentos.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            sio.connect(server_url)
            if attempt > 1:
                log(f"Conectado al servidor tras {attempt} intentos", G)
            return attempt
        except Exception as e:
            if max_attempts is not None and attempt >= max_attempts:
                raise
            wait = CONNECT_BACKOFF_S[min(attempt - 1, len(CONNECT_BACKOFF_S) - 1)]
            log(f"No se pudo conectar al servidor (intento {attempt}): {e}", R)
            log(f"Reintentando en {wait}s — si persiste, verifica la URL del servidor "
                "(Ctrl+C para cancelar)", Y)
            sleep(wait)


def run_bridge(server_url, bridge_token, ib_host="127.0.0.1", ib_port=7497):
    log(f"Conectando a TWS en {ib_host}:{ib_port}...", C)
    ib_app = BridgeIB()
    ib_app.connect(ib_host, ib_port, IB_CLIENT_ID)
    ib_thread = threading.Thread(target=ib_app.run, daemon=True)
    ib_thread.start()

    if not ib_app.connected_event.wait(timeout=15):
        log("No se pudo conectar a TWS. Asegurate de tener TWS/IB Gateway abierto con la API habilitada.", R)
        sys.exit(1)

    log("Conectado a TWS", G)

    # engineio's polling transport uses `requests`, which bundles its own
    # trust store and just works. But the WebSocket upgrade goes through
    # websocket-client instead, which falls back to the *platform* default
    # trust store unless explicitly told otherwise — and on plenty of
    # machines (this one included) that store doesn't have the right chain,
    # so every WS upgrade fails with a swallowed SSLCertVerificationError,
    # falls back to long-polling, and that then dies to its own too-short
    # read timeout in a loop. Passing a Session with .verify pointed at
    # certifi's bundle makes engineio thread the same CA path into the
    # WebSocket handshake too.
    http_session = requests.Session()
    http_session.verify = certifi.where()

    sio = socketio.Client(
        reconnection=True, reconnection_delay=5, reconnection_delay_max=15,
        http_session=http_session,
    )
    authenticated = threading.Event()
    # Se setea True tras el primer envio exitoso del snapshot completo. En
    # reconexiones subsiguientes solo reenviamos la cartera (chica); el
    # scanner+ETFs quedan cacheados en el store persistido del server, y
    # reenviarlos en cada mini-disconnect causaba un TCP write-storm de
    # varios MB que saturaba el socket TLS y disparaba otra desconexion,
    # cascadeando en un loop de reconexion cada 30-60s.
    full_snapshot_sent = {"done": False}

    @sio.on("auth_result")
    def on_auth(data):
        if data.get("ok"):
            log("Autenticado con el servidor cloud", G)
            authenticated.set()
            try:
                if ib_app.portfolio_positions:
                    sio.emit("portfolio_data", clean({
                        "positions": ib_app.portfolio_positions,
                        "account_values": ib_app.account_values,
                        "open_orders": ib_app.open_orders,
                        "executions": [],
                    }))
                    log(f"  Cartera reenviada tras auth ({len(ib_app.portfolio_positions)} posiciones)", C)

                # Scanner + ETFs solo en el PRIMER auth (server restart). En
                # reconexiones por ping timeout o link flap el server ya los
                # tiene persistidos y no hace falta pagar el costo del re-emit.
                if not full_snapshot_sent["done"]:
                    if ib_app.last_stock_list and ib_app.last_analysis:
                        sio.emit("stock_list", {"symbols": ib_app.last_stock_list})
                        sio.emit("analysis_batch", clean({"results": ib_app.last_analysis}))
                        log(f"  Scanner reenviado tras auth ({len(ib_app.last_analysis)} acciones)", C)
                    if ib_app.last_etf_list and ib_app.last_etf_analysis:
                        sio.emit("etf_stock_list", {"symbols": ib_app.last_etf_list})
                        sio.emit("etf_analysis_batch", clean({"results": ib_app.last_etf_analysis}))
                        log(f"  ETFs reenviados tras auth ({len(ib_app.last_etf_analysis)} ETFs)", C)
                    full_snapshot_sent["done"] = True
            except Exception as e:
                log(f"  No se pudo reenviar snapshot post-auth: {e}", Y)
        else:
            log(f"Auth failed: {data.get('error')}", R)
            sys.exit(1)

    @sio.event
    def connect():
        # Fires on the *first* connect and on every automatic/manual
        # reconnect. python-socketio only restores the transport — it has
        # no idea about our app-level "bridge_auth" handshake, so we have
        # to redo it here every time or the server will just ignore us
        # (bridge_sessions won't have this new socket id mapped to a user).
        log("Conectado al servidor (socket)", G)
        authenticated.clear()
        sio.emit("bridge_auth", {"bridge_token": bridge_token})

    @sio.event
    def disconnect():
        log("Desconectado del servidor cloud", Y)

    @sio.on("request_bars")
    def on_request_bars(data):
        symbol = data.get("symbol")
        period = data.get("period", "1Y")
        duration_map = {"1M": "1 M", "3M": "3 M", "6M": "6 M", "1Y": "1 Y", "2Y": "2 Y", "5Y": "5 Y"}
        dur = duration_map.get(period, "1 Y")
        log(f"Fetching bars for {symbol} ({period})", C)
        bars = fetch_historical(ib_app, symbol, 8000, duration=dur)
        safe_emit(sio, "bars_data", clean({"symbol": symbol, "period": period, "bars": bars}), server_url, authenticated)

    log(f"Conectando al servidor: {server_url}", C)
    try:
        connect_with_retry(sio, server_url)
    except KeyboardInterrupt:
        log("Cancelado", Y)
        ib_app.disconnect()
        sys.exit(1)

    if not authenticated.wait(timeout=10):
        log("Timeout esperando autenticacion", R)
        ib_app.disconnect()
        sys.exit(1)

    log("Bridge activo — escaneando mercado cada 5 minutos", G)
    log("Presiona Ctrl+C para detener\n", W)

    initial_fills = fetch_new_fills(ib_app, 6999)
    if initial_fills:
        log(f"  {len(initial_fills)} fills recientes encontrados, enviando al servidor...", C)
        safe_emit(sio, "trades_data", clean({"fills": initial_fills}), server_url, authenticated)

    # Seed ib_app.portfolio_positions before the very first scan cycle so
    # held stocks get merged into the watchlist from cycle 1 (otherwise
    # they'd only show up starting cycle 2, once a portfolio_data refresh
    # has actually run once).
    _refresh_portfolio(ib_app, log)
    ib_app.unsubscribe_account()

    # Emit inmediato al servidor: sin esto el usuario ve Mi Cartera vacia
    # hasta que termine el primer scan de stocks+ETFs (~2-3 min).
    log(f"  Enviando snapshot inicial de cartera: {len(ib_app.portfolio_positions)} posiciones", C)
    safe_emit(sio, "portfolio_data", clean({
        "positions": ib_app.portfolio_positions,
        "account_values": ib_app.account_values,
        "open_orders": ib_app.open_orders,
        "executions": [],
    }), server_url, authenticated)

    try:
        while True:
            try:
                stocks = get_stock_list()
                # The scan watchlist is a fixed list of well-known large
                # caps -- it has no idea what the user actually holds. Mi
                # Cartera's chart reuses the Scanner's cached analysis for
                # each symbol, so a held stock that isn't on that fixed
                # list (e.g. IBIT) would never get analyzed and its chart
                # would show "Sin datos historicos disponibles" forever.
                # Merge current holdings in so every position gets a chart.
                # OJO: un ETF en cartera va al universo de ETFs, no aca --
                # ver split_held() (IB marca los ETFs como secType "STK").
                held_stocks, held_etfs = split_held(ib_app.portfolio_positions)
                for sym in held_stocks:
                    if sym not in stocks:
                        stocks.append(sym)

                safe_emit(sio, "stock_list", {"symbols": stocks}, server_url, authenticated)
                log(f"Escaneando {len(stocks)} acciones...", C)

                results = {}
                full_results = {}
                # Simbolos que se INTENTARON y fallaron. Omitirlos en silencio
                # (el viejo `if result:` a secas) le hacia creer al servidor que
                # nunca se pidieron: dejaba el ultimo analisis bueno en el store
                # y lo seguia rankeando como si fuera de hoy. "Fallo este ciclo"
                # y "ya no esta en el universo" son cosas distintas y el
                # servidor necesita poder distinguirlas.
                failed = []
                failed_all = []
                success_count = 0
                epoch = signal_epoch()
                prev = ib_app.last_analysis or {}
                reused = 0
                for i, symbol in enumerate(stocks):
                    # Gate por epoca: dentro de la misma hora (o fuera del
                    # horario de mercado) el analisis anterior sigue vigente.
                    # No se re-emite — el server ya lo tiene — pero se conserva
                    # en full_results para que last_analysis siga completo de
                    # cara al re-emit por reconexion.
                    if _analysis_is_fresh(prev.get(symbol), epoch):
                        full_results[symbol] = prev[symbol]
                        success_count += 1
                        reused += 1
                        continue
                    req_id = 1000 + i
                    result = analyze_stock(ib_app, symbol, req_id)
                    if result:
                        results[symbol] = result
                        full_results[symbol] = result
                        success_count += 1
                        log(f"  ✓ {symbol}: {result.get('signal', 'NEUTRAL')} (strength={result.get('strength', 0):.1f})", G)
                    else:
                        failed.append(symbol)
                        failed_all.append(symbol)
                    time.sleep(0.5)

                    if (i + 1) % 10 == 0:
                        if results or failed:
                            log(f"  Enviando {len(results)} análisis al servidor"
                                + (f" ({len(failed)} fallidos)" if failed else "") + "...", C)
                            safe_emit(sio, "analysis_batch",
                                      clean({"results": results, "failed": failed}),
                                      server_url, authenticated)
                        results = {}
                        failed = []

                if results or failed:
                    log(f"  Enviando {len(results)} análisis finales al servidor...", C)
                    safe_emit(sio, "analysis_batch",
                              clean({"results": results, "failed": failed}),
                              server_url, authenticated)
                if failed_all:
                    log(f"  {len(failed_all)} acciones sin analisis este ciclo: "
                        f"{', '.join(failed_all[:10])}", Y)

                # Retain the complete cycle for re-emit on reconnect.
                ib_app.last_analysis = full_results
                ib_app.last_stock_list = list(stocks)

                log(f"Escaneo completado: {success_count}/{len(stocks)} acciones"
                    + (f" ({reused} ya vigentes en esta hora)" if reused else " analizadas"),
                    G if success_count > 0 else Y)

                # --- ETF scan ---
                etfs = get_etf_list()
                for sym in held_etfs:
                    if sym not in etfs:
                        etfs.append(sym)
                safe_emit(sio, "etf_stock_list", {"symbols": etfs}, server_url, authenticated)
                log(f"Escaneando {len(etfs)} ETFs...", C)

                etf_results = {}
                etf_full = {}
                etf_failed = []        # ver `failed` del scan de acciones
                etf_failed_all = []
                etf_success = 0
                etf_prev = ib_app.last_etf_analysis or {}
                etf_reused = 0
                for i, symbol in enumerate(etfs):
                    if _analysis_is_fresh(etf_prev.get(symbol), epoch):
                        etf_full[symbol] = etf_prev[symbol]   # ver gate de acciones
                        etf_success += 1
                        etf_reused += 1
                        continue
                    req_id = 3000 + i
                    result = analyze_stock(ib_app, symbol, req_id)
                    if result:
                        etf_results[symbol] = result
                        etf_full[symbol] = result
                        etf_success += 1
                    else:
                        etf_failed.append(symbol)
                        etf_failed_all.append(symbol)
                    time.sleep(0.5)

                    if (i + 1) % 10 == 0:
                        if etf_results or etf_failed:
                            log(f"  Enviando {len(etf_results)} análisis ETF al servidor"
                                + (f" ({len(etf_failed)} fallidos)" if etf_failed else "") + "...", C)
                            safe_emit(sio, "etf_analysis_batch",
                                      clean({"results": etf_results, "failed": etf_failed}),
                                      server_url, authenticated)
                        etf_results = {}
                        etf_failed = []

                if etf_results or etf_failed:
                    log(f"  Enviando {len(etf_results)} análisis ETF finales al servidor...", C)
                    safe_emit(sio, "etf_analysis_batch",
                              clean({"results": etf_results, "failed": etf_failed}),
                              server_url, authenticated)
                if etf_failed_all:
                    log(f"  {len(etf_failed_all)} ETFs sin analisis este ciclo: "
                        f"{', '.join(etf_failed_all[:10])}", Y)

                # Retain the complete cycle for re-emit on reconnect.
                ib_app.last_etf_analysis = etf_full
                ib_app.last_etf_list = list(etfs)

                log(f"ETF scan completado: {etf_success}/{len(etfs)} ETFs"
                    + (f" ({etf_reused} ya vigentes en esta hora)" if etf_reused else " analizados"),
                    G if etf_success > 0 else Y)

                _refresh_portfolio(ib_app, log)

                log(f"  Enviando cartera: {len(ib_app.portfolio_positions)} posiciones, {len(ib_app.open_orders)} ordenes abiertas...", C)
                safe_emit(sio, "portfolio_data", clean({
                    "positions": ib_app.portfolio_positions,
                    "account_values": ib_app.account_values,
                    "open_orders": ib_app.open_orders,
                    "executions": [],
                }), server_url, authenticated)
                ib_app.unsubscribe_account()

                new_fills = fetch_new_fills(ib_app, 7000)
                if new_fills:
                    log(f"  {len(new_fills)} fills nuevos detectados, enviando al servidor...", C)
                    safe_emit(sio, "trades_data", clean({"fills": new_fills}), server_url, authenticated)

                buy_count, sell_count, scanned = count_signals(full_results, etf_full)
                log(f"Scan completo — {buy_count} BUY, {sell_count} SELL senales "
                    f"sobre {scanned} activos", G)
                log(f"Proximo scan en {SCAN_INTERVAL // 60} minutos...", W)
                time.sleep(SCAN_INTERVAL)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as e:
                log(f"Error durante el ciclo de escaneo: {e}", R)
                log(f"Reintentando en {SCAN_INTERVAL // 60} minutos...", Y)
                time.sleep(SCAN_INTERVAL)

    except KeyboardInterrupt:
        log("\nDeteniendo bridge...", Y)
    finally:
        ib_app.disconnect()
        sio.disconnect()
        log("Bridge desconectado", W)


# ══════════════════════════════════════════════════════════════
#  CLI ENTRY POINT
# ══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="IB Bridge — Conecta tu TWS al dashboard cloud",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ejemplos:
  ib-bridge --server https://my-app.railway.app --token abc123
  ib-bridge --server https://my-app.railway.app --token abc123 --ib-port 7496
        """,
    )
    parser.add_argument("--server", required=True, help="URL del servidor cloud")
    parser.add_argument("--token", required=True, help="Tu bridge token (ver dashboard)")
    parser.add_argument("--ib-host", default="127.0.0.1", help="TWS host (default: 127.0.0.1)")
    parser.add_argument("--ib-port", type=int, default=7497, help="TWS port (default: 7497 paper, 7496 live)")
    args = parser.parse_args()

    print("""
+==========================================+
|       IB Trading Bridge v1.1.0           |
|  Conecta tu TWS al dashboard cloud       |
+==========================================+
""")
    run_bridge(args.server, args.token, args.ib_host, args.ib_port)


if __name__ == "__main__":
    main()
