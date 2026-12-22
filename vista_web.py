"""
Vista Web - Dashboard local para usar junto a TWS
Escanea top 100 acciones por volumen, calcula MACD+RSI+Koncorde,
muestra graficos de velas con medias móviles.

Uso:
    python vista_web.py
"""

import json
import math
import numpy as np
from flask import Flask, Response, jsonify
from ibapi.client import EClient
from ibapi.wrapper import EWrapper
from ibapi.contract import Contract
import threading
import time
from datetime import datetime, timedelta

import pandas as pd

import config
import indicators
import signals
from scanner import get_top_volume_stocks, get_top_volume_etfs
import backtester
import yfinance as yf
import portfolio
import options_lab
import enrichment
import offhub
import patterns
import valuation
import market_pulse
import position_thesis
import option_position

CHART_BARS = 252  # ~1 year of trading days
MA_PERIODS = [200, 100, 50, 20]  # SMA periods
EMA_PERIOD = 9


# ══════════════════════════════════════════════════════════════
#  JSON HELPER
# ══════════════════════════════════════════════════════════════

def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, np.ndarray):
        return _clean(obj.tolist())
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


def to_json(obj):
    return json.dumps(_clean(obj))


# ══════════════════════════════════════════════════════════════
#  IB CONNECTION
# ══════════════════════════════════════════════════════════════

class VistaIB(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.connected_event = threading.Event()
        self.historical_data = {}
        self.hist_done = {}
        self.market_data = {}
        # Portfolio tracking state (reqAccountUpdates)
        self.portfolio_positions = []
        self.portfolio_positions_done = False
        self.account_values = {}
        self.account_values_done = False
        self.account_summary_data = {}
        self.account_summary_done = False
        # Open orders (para SL / TP)
        self.open_orders = []
        self.open_orders_done = False
        # Executions (fills historicos - para marcadores de entrada)
        self.executions = []
        self.executions_done = False

    def nextValidId(self, orderId):
        self.connected_event.set()

    def managedAccounts(self, accountsList):
        """
        IB manda esto solo al conectar, sin pedirlo: es la via mas barata de
        saber si la cuenta es real o de practica (el puerto no lo dice).
        """
        portfolio.remember_account(accountsList)

    # --- Portfolio callbacks (reqAccountUpdates) ---
    def updatePortfolio(self, contract, position, marketPrice, marketValue,
                        averageCost, unrealizedPNL, realizedPNL, accountName):
        portfolio.PortfolioMixin.updatePortfolio(
            self, contract, position, marketPrice, marketValue,
            averageCost, unrealizedPNL, realizedPNL, accountName)

    def updateAccountValue(self, key, val, currency, accountName):
        portfolio.PortfolioMixin.updateAccountValue(self, key, val, currency, accountName)

    def accountDownloadEnd(self, accountName):
        portfolio.PortfolioMixin.accountDownloadEnd(self, accountName)

    def accountSummary(self, reqId, account, tag, value, currency):
        portfolio.PortfolioMixin.accountSummary(self, reqId, account, tag, value, currency)

    def accountSummaryEnd(self, reqId):
        portfolio.PortfolioMixin.accountSummaryEnd(self, reqId)

    def openOrder(self, orderId, contract, order, orderState):
        portfolio.PortfolioMixin.openOrder(self, orderId, contract, order, orderState)

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice,
                    permId, parentId, lastFillPrice, clientId, whyHeld, mktCapPrice):
        portfolio.PortfolioMixin.orderStatus(
            self, orderId, status, filled, remaining, avgFillPrice,
            permId, parentId, lastFillPrice, clientId, whyHeld, mktCapPrice)

    def openOrderEnd(self):
        portfolio.PortfolioMixin.openOrderEnd(self)

    def execDetails(self, reqId, contract, execution):
        portfolio.PortfolioMixin.execDetails(self, reqId, contract, execution)

    def execDetailsEnd(self, reqId):
        portfolio.PortfolioMixin.execDetailsEnd(self, reqId)

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        ignored = [2104, 2106, 2158, 2119, 2108, 2103, 2105, 2174, 2176]
        if errorCode in ignored:
            return
        if errorCode in [162, 200]:
            self.hist_done[reqId] = True

    def historicalData(self, reqId, bar):
        if reqId not in self.historical_data:
            self.historical_data[reqId] = []
        self.historical_data[reqId].append({
            "date": bar.date, "open": bar.open, "high": bar.high,
            "low": bar.low, "close": bar.close, "volume": float(bar.volume),
        })

    def historicalDataEnd(self, reqId, start, end):
        self.hist_done[reqId] = True

    def tickPrice(self, reqId, tickType, price, attrib):
        if reqId not in self.market_data:
            self.market_data[reqId] = {}
        types = {1: "bid", 2: "ask", 4: "last",
                 66: "delayed_bid", 67: "delayed_ask", 68: "delayed_last"}
        if tickType in types:
            self.market_data[reqId][types[tickType]] = price

    def tickSize(self, reqId, tickType, size):
        if reqId not in self.market_data:
            self.market_data[reqId] = {}
        types = {8: "volume", 72: "delayed_volume"}
        if tickType in types:
            self.market_data[reqId][types[tickType]] = size


def make_contract(symbol):
    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.currency = "USD"
    return c


# ══════════════════════════════════════════════════════════════
#  DATA + ANALYSIS
# ══════════════════════════════════════════════════════════════

ib_app = None
stock_list = []            # list of symbol strings
analysis_cache = {}        # {symbol: result_dict}
fundamentals_cache = {}    # {symbol: {"data": {...}, "ts": timestamp}}
last_update_time = ""
# Epoch UTC del ultimo analisis. `last_update_time` es solo "HH:MM:SS" en la
# hora LOCAL DEL SERVIDOR, y eso no sirve para contestar "¿esto esta vivo?":
# (1) sin fecha, una pagina de hace tres dias se ve igual que una de recien, y
# (2) en el cloud el contenedor corre en UTC, asi que el numero que se muestra
# no es la hora del que mira. Con el epoch el navegador lo pasa a SU huso y
# puede decir cuanto hace — que es la pregunta real.
last_update_ts = 0.0
update_lock = threading.Lock()

etf_list = []              # list of ETF symbol strings
etf_analysis_cache = {}    # {symbol: result_dict}
etf_last_update_time = ""
etf_last_update_ts = 0.0
etf_update_lock = threading.Lock()


# Circuit breaker: si IB no responde N historicos seguidos (TWS caida/colgada),
# saltear IB por el resto del ciclo y usar yfinance directo. Se resetea por ciclo.
#
# Es POR LOOP a proposito: el loop de acciones y el de ETFs corren en threads
# paralelos, y con un contador compartido el corte de uno arrastraba al otro a
# mitad de pasada (o se lo reseteaba). Resultado: un mismo simbolo podia salir
# analizado con barras de IB en un tab y con barras de yfinance en el otro
# (cierres distintos -> MACD/RSI/backtest/score distintos para el mismo activo).
_IB_HIST_FAILS = {"n": 0}          # loop de acciones
_IB_HIST_FAILS_ETF = {"n": 0}      # loop de ETFs
# Pedidos on-demand desde endpoints (Mi Cartera, charts de posicion): tenian el
# MISMO problema que acciones/ETFs pero con un tercer consumidor. Al usar el
# breaker del loop de acciones, abrir Mi Cartera con TWS colgada lo cortaba a
# mitad de pasada (mitad del ciclo con barras de IB, mitad con yfinance), y el
# reset por ciclo de run_analysis borraba el corte recien decidido por el endpoint.
_IB_HIST_FAILS_UI = {"n": 0}
_IB_HIST_FAILS_MAX = 3


# reqIds on-demand: un contador bajo lock en vez de hash(symbol) % rango. Los
# rangos 8000-8998 (/api/bars) y 8500-8999 (deep analysis de cartera) se
# solapaban en 499 ids, y como ambos corren en threads de Flask distintos y
# escriben ib_app.historical_data[req_id], una colision servia las barras del
# otro simbolo sin ningun error visible.
_ondemand_req_lock = threading.Lock()
_ondemand_req_id = {"n": 11000}
_ONDEMAND_REQ_MIN = 11000
_ONDEMAND_REQ_MAX = 12999


def next_ondemand_req_id():
    with _ondemand_req_lock:
        _ondemand_req_id["n"] += 1
        if _ondemand_req_id["n"] > _ONDEMAND_REQ_MAX:
            _ondemand_req_id["n"] = _ONDEMAND_REQ_MIN
        return _ondemand_req_id["n"]


def _fetch_historical_yf(symbol, duration):
    """Fallback de historicos via yfinance (mismo shape que el path de IB)."""
    try:
        import yfinance as yf
        period = {"5 Y": "5y", "2 Y": "2y", "1 Y": "1y", "6 M": "6mo"}.get(duration, "5y")
        h = yf.Ticker(symbol.replace(" ", "-")).history(period=period, interval="1d", auto_adjust=False)
        if h is None or h.empty:
            return None
        return pd.DataFrame({
            "date": [d.strftime("%Y%m%d") for d in h.index],
            "open": h["Open"].values, "high": h["High"].values,
            "low": h["Low"].values, "close": h["Close"].values,
            "volume": h["Volume"].astype(float).values,
        })
    except Exception as e:
        print(f"  yfinance fallback fallo para {symbol}: {e}")
        return None


def fetch_historical(app, symbol, req_id, duration=None, breaker=None):
    dur = duration or config.HIST_DURATION
    fails = breaker if breaker is not None else _IB_HIST_FAILS
    if app is not None and app.isConnected() and fails["n"] < _IB_HIST_FAILS_MAX:
        contract = make_contract(symbol)
        app.historical_data[req_id] = []
        app.hist_done[req_id] = False
        app.reqHistoricalData(
            req_id, contract, "",
            dur, config.HIST_BAR_SIZE,
            config.HIST_WHAT_TO_SHOW, 1, 1, False, []
        )
        timeout = 60 if "5" in dur else 30
        start = time.time()
        while not app.hist_done.get(req_id, False) and time.time() - start < timeout:
            time.sleep(0.2)
        done = app.hist_done.get(req_id, False)
        data = app.historical_data.get(req_id, [])
        # Exigir hist_done: al vencer el timeout con IB todavia streameando,
        # historical_data tiene solo las barras MAS VIEJAS (llegan en orden
        # cronologico). Devolverlas igual publicaba una señal calculada sobre un
        # historico truncado meses atras como si fuera de hoy.
        if data and done:
            fails["n"] = 0
            return pd.DataFrame(data)
        if data and not done:
            print(f"  {symbol}: respuesta de IB incompleta ({len(data)} barras) — se descarta")
        fails["n"] += 1
        if fails["n"] == _IB_HIST_FAILS_MAX:
            print(f"  IB sin responder historicos ({_IB_HIST_FAILS_MAX} seguidos) — "
                  "usando yfinance para el resto del ciclo")
    df = _fetch_historical_yf(symbol, dur)
    if df is not None and fails["n"] < _IB_HIST_FAILS_MAX:
        print(f"  {symbol}: IB sin datos — usando yfinance")
    return df


def _now_et(now_et=None):
    """Hora actual en America/New_York (inyectable para tests)."""
    if now_et is not None:
        return now_et
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        # Sin zoneinfo: EDT (UTC-4) de marzo a noviembre, EST (UTC-5) el resto.
        # Con el -5 fijo el reloj corria 1h atrasado en verano y entre las 16:00
        # y 17:00 ET descartaba un cierre YA confirmado.
        from datetime import timedelta, timezone
        _utc = datetime.now(timezone.utc)
        return _utc - timedelta(hours=4 if 3 <= _utc.month <= 11 else 5)


def _intraday_minutes():
    """Cada cuantos minutos se re-evalua la señal intradia (0 = solo cierres)."""
    try:
        return max(0, int(getattr(config, "SIGNALS_INTRADAY_REFRESH_MINUTES", 0)))
    except (TypeError, ValueError):
        return 0


_MKT_OPEN_MIN = 9 * 60 + 30
_MKT_CLOSE_MIN = 16 * 60


def _last_session_day(now_et):
    """Fecha (YYYY-MM-DD) de la ultima rueda CERRADA. Fuera del horario de
    mercado el analisis no tiene datos nuevos que mirar, asi que todas esas
    horas comparten epoca y no re-disparan nada."""
    from datetime import timedelta
    d = now_et.date()
    if not (now_et.weekday() < 5
            and (now_et.hour * 60 + now_et.minute) >= _MKT_CLOSE_MIN):
        d -= timedelta(days=1)          # la rueda de hoy no cerro (o no hubo)
    while d.weekday() >= 5:             # sabado/domingo -> viernes
        d -= timedelta(days=1)
    return d.isoformat()


def signal_epoch(now_et=None, minutes=None):
    """Sello del ciclo de analisis. Mientras no cambia, el analisis cacheado
    de un simbolo sigue vigente y el loop NO lo recalcula.

    Con la rueda abierta la epoca avanza cada `minutes` alineada al RELOJ
    (10:00, 11:00, ... ET) — asi "se actualiza cada hora" es literal y
    predecible. Fuera del horario (pre-market, post-cierre, fin de semana)
    todas las horas comparten la epoca de la ultima rueda cerrada: se
    re-analiza UNA vez despues de las 16:00 (para tomar el cierre definitivo)
    y despues nada hasta la apertura siguiente.

    Devuelve "" cuando el refresco intradia esta apagado: sin epoca no hay
    gate y el loop se comporta como antes (recalcula en cada pasada).
    """
    minutes = _intraday_minutes() if minutes is None else minutes
    if minutes <= 0:
        return ""
    now_et = _now_et(now_et)
    mins = now_et.hour * 60 + now_et.minute
    if now_et.weekday() < 5 and _MKT_OPEN_MIN <= mins < _MKT_CLOSE_MIN:
        return f"{now_et.date().isoformat()}#{mins // minutes:03d}"
    return f"{_last_session_day(now_et)}#cierre"


def _analysis_is_fresh(sig, epoch):
    """True si `sig` ya se calculo en esta epoca (no hay que recalcularlo).

    Un analisis fallido (None) nunca es fresco: se reintenta en la pasada
    siguiente en vez de esperar una hora."""
    return bool(epoch) and bool(sig) and sig.get("epoch") == epoch


def _drop_partial_bar(df, now_et=None):
    """Decide si la barra del dia EN CURSO entra al analisis.

    Con `SIGNALS_INTRADAY_REFRESH_MINUTES > 0` la barra viva SE MANTIENE: el
    analisis mira el precio de hoy para poder aprovechar ruedas volatiles. Lo
    que evita el parpadeo no es descartar la barra sino la epoca de
    `signal_epoch()`, que congela el resultado hasta el proximo salto de hora.

    Con el refresco en 0 vuelve el modo viejo: si la ultima barra es de HOY
    (America/New_York) y la sesion aun no cerro (antes de las 16:00 ET), se
    descarta y las señales corren solo sobre cierres confirmados.

    En ambos modos se descarta una ultima barra con cierre invalido (NaN): es
    lo que devuelve yfinance a veces antes de la apertura, y dejarla adentro
    envenena indicadores y precio con NaN.

    `now_et` es inyectable solo para tests."""
    if df is None or len(df) < 2:
        return df
    try:
        last_close = df["close"].iloc[-1]
        if last_close is None or last_close != last_close:   # NaN
            return df.iloc[:-1]
    except Exception:
        pass
    if _intraday_minutes() > 0:
        return df
    try:
        now_et = _now_et(now_et)
        if now_et.hour >= 16:
            return df
        last_raw = str(df["date"].iloc[-1]).strip().split()[0].replace("-", "")[:8]
        if last_raw == now_et.strftime("%Y%m%d"):
            return df.iloc[:-1]
    except Exception:
        pass
    return df


def analyze_symbol(df, symbol=None):
    df = _drop_partial_bar(df)
    if df is None or len(df) < 50:
        return None
    try:
        ind = indicators.calculate_all(df)
        sig = signals.generate_signal(ind)
        sig["price"] = float(df["close"].iloc[-1])
        # Fecha de la ultima barra sobre la que se calculo la señal (cierre
        # confirmado, o la rueda en curso si el refresco intradia esta activo)
        _d = str(df["date"].iloc[-1]).strip().split()[0].replace("-", "")[:8]
        sig["as_of"] = f"{_d[:4]}-{_d[4:6]}-{_d[6:8]}" if len(_d) == 8 and _d.isdigit() else str(df["date"].iloc[-1])
        # Epoca del analisis: el loop la usa para no recalcular dentro de la
        # misma hora. `live_bar` avisa que la ultima vela todavia se esta
        # formando — la señal puede revertir antes del cierre y el backtest
        # (que solo ve barras cerradas) nunca midio ese estado.
        _now = _now_et()
        sig["epoch"] = signal_epoch(_now)
        sig["live_bar"] = bool(
            sig["as_of"] == _now.date().isoformat()
            and _now.weekday() < 5
            and (_now.hour * 60 + _now.minute) < _MKT_CLOSE_MIN)

        # Backtesting (usa indicadores pre-computados sobre todo el DataFrame)
        bt = backtester.run_backtest(df, indicators_dict=ind)
        sig["backtest"] = bt

        n = len(df)  # enviar TODOS los datos (5Y) para selector de periodo
        close = df["close"]

        # Dollar volume (proxy for market cap sorting)
        avg_vol = df["volume"].iloc[-20:].mean()
        dv = float(df["close"].iloc[-1] * avg_vol)
        sig["dollar_vol"] = dv if not (math.isnan(dv) or math.isinf(dv)) else 0.0

        # Moving averages (full series, then slice last N)
        mas = {}
        for p in MA_PERIODS:
            if len(close) >= p:
                ma_series = indicators.sma(close, p)
                mas[f"sma{p}"] = [round(float(x), 2) for x in ma_series.iloc[-n:].tolist()]
                mas[f"sma{p}_val"] = round(float(ma_series.iloc[-1]), 2)
            else:
                mas[f"sma{p}"] = []
                mas[f"sma{p}_val"] = None

        if len(close) >= EMA_PERIOD:
            ema_series = indicators.ema(close, EMA_PERIOD)
            mas["ema9"] = [round(float(x), 2) for x in ema_series.iloc[-n:].tolist()]
            mas["ema9_val"] = round(float(ema_series.iloc[-1]), 2)
        else:
            mas["ema9"] = []
            mas["ema9_val"] = None

        # OHLC for candlestick
        ohlc = []
        for _, row in df.iloc[-n:].iterrows():
            d = str(row["date"]).replace(" ", "").replace("-", "")
            if len(d) >= 8:
                ts = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            else:
                ts = str(row["date"])
            ohlc.append({
                "time": ts,
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
            })

        dates = df["date"].iloc[-n:].tolist()
        macd_df = ind["macd"].iloc[-n:]
        rsi_df = ind["rsi"].iloc[-n:]
        konc_df = ind["koncorde"].iloc[-n:]

        sig["chart"] = {
            "dates": dates,
            "ohlc": ohlc,
            "mas": mas,
            "macd": {
                "macd": [round(float(x), 2) for x in macd_df["macd"].tolist()],
                "signal": [round(float(x), 2) for x in macd_df["signal"].tolist()],
                "hist": [round(float(x), 2) for x in macd_df["hist"].tolist()],
            },
            "rsi": [round(float(x), 1) for x in rsi_df["rsi"].tolist()],
            "koncorde": {
                "verde": [round(float(x), 1) for x in konc_df["verde"].tolist()],
                "marron": [round(float(x), 1) for x in konc_df["marron"].tolist()],
                "azul": [round(float(x), 1) for x in konc_df["azul"].tolist()],
                "media": [round(float(x), 1) for x in konc_df["media"].tolist()],
            },
        }
        # Figuras tecnicas + contexto Fibonacci (motor compartido patterns.py)
        patterns.attach_to_analysis(sig)
        # Serie historica de P/E (valuation.py). Lee el cache en memoria: si el
        # EPS del simbolo todavia no se bajo, no adjunta nada y el panel no
        # aparece — el scan NUNCA espera una descarga de fundamentals.
        if symbol:
            valuation.attach_pe(sig, symbol)
        return sig
    except Exception as e:
        print(f"  Error analizando: {e}")
        return None


def get_rt_price(symbol):
    idx = None
    for i, s in enumerate(stock_list):
        if s == symbol:
            idx = i
            break
    if idx is None or ib_app is None:
        return None, {}
    mkt = ib_app.market_data.get(5000 + idx, {})
    rt = mkt.get("delayed_last") or mkt.get("last")
    return rt if rt and rt > 0 else None, mkt


def run_analysis():
    global analysis_cache, last_update_time, last_update_ts
    _IB_HIST_FAILS["n"] = 0  # reintentar IB al inicio de cada ciclo
    epoch = signal_epoch()
    total = len(stock_list)
    fresh = 0
    for i, symbol in enumerate(stock_list):
        # Gate por epoca: dentro de la misma hora (o fuera del horario de
        # mercado) el analisis cacheado sigue siendo el vigente. Sin esto la
        # barra viva se re-evaluaria cada 5 min y las recomendaciones volverian
        # a parpadear — ademas de gastar ~200 pedidos historicos por pasada.
        with update_lock:
            cached = analysis_cache.get(symbol)
        if _analysis_is_fresh(cached, epoch):
            fresh += 1
            continue
        req_id = 2000 + i
        print(f"  Analizando {symbol}... ({i + 1}/{total})")
        df = fetch_historical(ib_app, symbol, req_id,
                              duration=config.BACKTEST_DURATION)
        result = analyze_symbol(df, symbol)
        # Incremental update: each stock available as soon as analyzed
        with update_lock:
            analysis_cache[symbol] = result
            last_update_time = datetime.now().strftime("%H:%M:%S")
            last_update_ts = time.time()
        time.sleep(1)

    if fresh == total and total:
        print(f"  Sin cambios: los {total} análisis siguen vigentes ({epoch})")
    else:
        print(f"  Análisis completo: {last_update_time}"
              + (f" ({fresh} ya vigentes)" if fresh else ""))


def analysis_loop():
    while True:
        try:
            run_analysis()
        except Exception as e:
            print(f"  Error en análisis: {e}")
        time.sleep(config.VISTA_REFRESH_SECONDS)


# ══════════════════════════════════════════════════════════════
#  ETF ANALYSIS (parallel to stock scanner)
# ══════════════════════════════════════════════════════════════

def get_etf_rt_price(symbol):
    idx = None
    for i, s in enumerate(etf_list):
        if s == symbol:
            idx = i
            break
    if idx is None or ib_app is None:
        return None, {}
    mkt = ib_app.market_data.get(7000 + idx, {})
    rt = mkt.get("delayed_last") or mkt.get("last")
    return rt if rt and rt > 0 else None, mkt


def run_etf_analysis():
    global etf_analysis_cache, etf_last_update_time, etf_last_update_ts
    _IB_HIST_FAILS_ETF["n"] = 0  # reintentar IB al inicio de cada ciclo
    epoch = signal_epoch()
    total = len(etf_list)
    fresh = 0
    for i, symbol in enumerate(etf_list):
        with etf_update_lock:          # ver gate por epoca en run_analysis()
            cached = etf_analysis_cache.get(symbol)
        if _analysis_is_fresh(cached, epoch):
            fresh += 1
            continue
        req_id = 3000 + i
        print(f"  [ETF] Analizando {symbol}... ({i + 1}/{total})")
        df = fetch_historical(ib_app, symbol, req_id,
                              duration=config.BACKTEST_DURATION,
                              breaker=_IB_HIST_FAILS_ETF)
        result = analyze_symbol(df, symbol)
        with etf_update_lock:
            etf_analysis_cache[symbol] = result
            etf_last_update_time = datetime.now().strftime("%H:%M:%S")
            etf_last_update_ts = time.time()
        time.sleep(1)

    if fresh == total and total:
        print(f"  [ETF] Sin cambios: los {total} análisis siguen vigentes ({epoch})")
    else:
        print(f"  [ETF] Análisis completo: {etf_last_update_time}"
              + (f" ({fresh} ya vigentes)" if fresh else ""))


def etf_analysis_loop():
    while True:
        try:
            run_etf_analysis()
        except Exception as e:
            print(f"  [ETF] Error en análisis: {e}")
        time.sleep(config.VISTA_REFRESH_SECONDS)


# ══════════════════════════════════════════════════════════════
#  TOP 3 RECOMMENDATIONS ENGINE
# ══════════════════════════════════════════════════════════════

FUNDAMENTALS_TTL_S = 3600
_fund_inflight = set()   # simbolos con una descarga en curso (no duplicarla)


def _off_hub(fn, *args, wait=True):
    """yfinance fuera del loop de gevent (cloud) — ver `offhub.py` por que."""
    return offhub.run(fn, *args, wait=wait)


def _stale_fundamentals(symbols, now=None):
    now = time.time() if now is None else now
    return [s for s in symbols
            if now - (fundamentals_cache.get(s) or {}).get("ts", 0) >= FUNDAMENTALS_TTL_S]


def _fetch_fundamentals(symbols):
    """Baja fundamentals (yfinance) de los simbolos vencidos y ESPERA.

    Cache con TTL de 1 hora. Bajo gevent la descarga corre en un hilo nativo
    (`_off_hub`): el request que espera se bloquea, el servidor no.
    """
    stale = _stale_fundamentals(symbols)
    if stale:
        _off_hub(_fetch_fundamentals_now, stale)


def _refresh_fundamentals_async(symbols):
    """Pide en segundo plano los fundamentals vencidos y vuelve YA.

    Para `compute_top3`, que corre en cada `/api/data`: bajar 4 endpoints de
    yfinance por candidato DENTRO del request hacia que la primera carga
    despues de un deploy (cache vacio), la de cada hora y la que trae un
    simbolo nuevo al top tardaran ~30 s con el escaner en "Analizando...".
    Mientras tanto se usa lo que haya en cache (aunque este vencido) y la
    tesis sale sin la linea de fundamentals: el siguiente refresco la trae.
    """
    pend = [s for s in _stale_fundamentals(symbols) if s not in _fund_inflight]
    if not pend:
        return
    _fund_inflight.update(pend)

    def _job():
        try:
            _fetch_fundamentals_now(pend)
        finally:
            _fund_inflight.difference_update(pend)

    _off_hub(_job, wait=False)


def _fetch_fundamentals_now(symbols):
    """La descarga en si, sin chequeo de TTL ni manejo de hilos."""
    global fundamentals_cache
    now = time.time()
    for sym in symbols:
        try:
            ticker = yf.Ticker(sym)
            info = ticker.info or {}
            fund_data = {
                "name": info.get("longName") or info.get("shortName"),
                "market_cap": info.get("marketCap"),
                "trailing_pe": info.get("trailingPE"),
                "forward_pe": info.get("forwardPE"),
                "eps": info.get("trailingEps"),
                "dividend_yield": info.get("dividendYield"),
                "beta": info.get("beta"),
                "fifty_two_week_high": info.get("fiftyTwoWeekHigh"),
                "fifty_two_week_low": info.get("fiftyTwoWeekLow"),
                "sector": info.get("sector"),
                "industry": info.get("industry"),
                # Additional ratios
                "roe": info.get("returnOnEquity"),
                "debt_to_equity": info.get("debtToEquity"),
                "current_ratio": info.get("currentRatio"),
                "revenue_growth": info.get("revenueGrowth"),
                "profit_margin": info.get("profitMargins"),
                "operating_margin": info.get("operatingMargins"),
            }
            # Analyst price targets (returns dict)
            try:
                apt = ticker.analyst_price_targets
                if apt and isinstance(apt, dict) and apt.get("mean") is not None:
                    fund_data["analyst_targets"] = {
                        "current": float(apt["current"]) if apt.get("current") is not None else None,
                        "low": float(apt["low"]) if apt.get("low") is not None else None,
                        "mean": float(apt["mean"]) if apt.get("mean") is not None else None,
                        "median": float(apt["median"]) if apt.get("median") is not None else None,
                        "high": float(apt["high"]) if apt.get("high") is not None else None,
                    }
            except Exception:
                pass
            # Insider transactions (last 90 days)
            try:
                ins = ticker.insider_transactions
                if ins is not None and not ins.empty:
                    from datetime import timedelta
                    cutoff = datetime.now() - timedelta(days=90)
                    if "Start Date" in ins.columns:
                        ins["Start Date"] = pd.to_datetime(ins["Start Date"], errors="coerce")
                        recent = ins[ins["Start Date"] >= cutoff]
                    else:
                        recent = ins.head(10)
                    buys = 0
                    sells = 0
                    if "Text" in recent.columns:
                        buys = int(recent["Text"].str.contains("Purchase|Buy|Acquisition", case=False, na=False).sum())
                        sells = int(recent["Text"].str.contains("Sale|Sell|Disposition", case=False, na=False).sum())
                    sentiment = "bullish" if buys > sells else ("bearish" if sells > buys else "neutral")
                    transactions = []
                    for _, row in recent.head(5).iterrows():
                        shares_val = row.get("Shares", 0)
                        value_val = row.get("Value", 0)
                        transactions.append({
                            "insider": str(row.get("Insider", "")),
                            "text": str(row.get("Text", "")),
                            "shares": int(shares_val) if shares_val and not (isinstance(shares_val, float) and shares_val != shares_val) else 0,
                            "value": float(value_val) if value_val and not (isinstance(value_val, float) and value_val != value_val) else 0,
                        })
                    fund_data["insider_trades"] = {
                        "buys": buys, "sells": sells,
                        "sentiment": sentiment,
                        "transactions": transactions,
                    }
            except Exception:
                pass
            # Earnings dates (next future date)
            try:
                ed = ticker.get_earnings_dates(limit=4)
                if ed is not None and not ed.empty:
                    now_dt = datetime.now()
                    future = [d for d in ed.index if d.to_pydatetime().replace(tzinfo=None) > now_dt]
                    if future:
                        nxt = min(future)
                        days_until = (nxt.to_pydatetime().replace(tzinfo=None) - now_dt).days
                        eps_est = ed.loc[nxt].get("EPS Estimate") if nxt in ed.index else None
                        fund_data["earnings"] = {
                            "next_date": nxt.strftime("%Y-%m-%d"),
                            "days_until": days_until,
                            "eps_estimate": float(eps_est) if eps_est is not None and not (isinstance(eps_est, float) and eps_est != eps_est) else None,
                        }
            except Exception:
                pass
            fundamentals_cache[sym] = {"data": fund_data, "ts": now}
        except Exception as e:
            print(f"  yfinance error for {sym}: {e}")
            fundamentals_cache[sym] = {"data": {}, "ts": now}


def _is_num(v):
    """True si v es un numero usable (ni None ni NaN).

    Las velas llegan con huecos reales: el bridge limpia NaN->None antes de
    emitir y yfinance deja NaN en la barra parcial. Sin este filtro, _compute_atr
    hacia `h - l` con None (TypeError que en el cloud colapsaba TODO el top3 a []),
    y en local devolvia NaN, que pasaba el chequeo `atr <= 0` y se propagaba a
    entry/stop/rr como null. Las funciones hermanas (_find_sr_levels,
    _regression_channel, _compute_signal_markers) ya se defendian asi.
    """
    return isinstance(v, (int, float)) and not isinstance(v, bool) and not math.isnan(v)


def _bar_ok(b):
    return isinstance(b, dict) and all(_is_num(b.get(k)) for k in ("high", "low", "close"))


def _compute_atr(ohlc, period=14):
    """Average True Range from OHLC list-of-dicts."""
    if len(ohlc) < period + 1:
        return None
    trs = []
    for i in range(-period, 0):
        if not _bar_ok(ohlc[i]) or not _bar_ok(ohlc[i - 1]):
            continue
        h = ohlc[i]["high"]
        l = ohlc[i]["low"]
        pc = ohlc[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
    return sum(trs) / len(trs) if trs else None


def _recent_swing(ohlc, lookback=20):
    """High/low from last N bars."""
    recent = [b for b in ohlc[-lookback:] if _bar_ok(b)]
    if not recent:
        return (None, None)
    return (max(b["high"] for b in recent),
            min(b["low"] for b in recent))


#: Ventana de la confluencia con una media mayor, en ATR. Credito pleno hasta
#: MA_NEAR_FULL_ATR y rampa lineal hasta cero en MA_NEAR_ZERO_ATR.
MA_NEAR_FULL_ATR = 1.0
MA_NEAR_ZERO_ATR = 2.0
#: Puntos de bonus: la media mas cercana + el extra si la otra tambien confluye.
MA_CONFLUENCE_PTS = 4.0
MA_CONFLUENCE_EXTRA_PTS = 2.0


def _major_ma_proximity(mas, price, atr):
    """Cercania del precio a las medias MAYORES (SMA200 y SMA100), en ATR.

    La 200 y la 100 son las referencias que mas gente mira, asi que el precio
    tiende a reaccionar ahi: entrar apoyado en una de ellas (como soporte si el
    precio esta encima, como techo si esta debajo) no es lo mismo que entrar en
    el aire a 6 ATR de toda estructura. El ROL no cambia el credito — la media
    importa como nivel, de los dos lados — pero si se nombra, porque el usuario
    necesita saber si la media esta abajo sosteniendo o arriba tapando.

    Credito por media: 1.0 mientras |precio - media| <= MA_NEAR_FULL_ATR,
    rampa lineal hasta 0 en MA_NEAR_ZERO_ATR. Es una RAMPA y no un escalon por
    el mismo motivo que la penalizacion contra-tendencia: un umbral duro parte
    en dos dias consecutivos que no se distinguen.

    EVIDENCIA (217 simbolos x 10 años, mismo motor de ejecucion que el
    backtest; `tools/medir_ma.py`): las entradas de señal a menos de
    1 ATR de la 200 o la 100 rinden +0.90% por trade (n=94) contra +0.63% del
    total comprando; ponderando por el credito de la rampa, +1.06% vs +0.63%
    (p=0.136 por permutacion, NO significativo) comprando y +0.38% vs -0.31%
    vendiendo (p=0.022). Sobre entradas INCONDICIONALES (95.107 por
    lado) la cercania no aporta nada (-0.03 pp comprando, t=-0.95): no es una
    propiedad de la media, es una interaccion con la señal — y por eso el
    bonus es acotado y no un componente de peso completo.

    Devuelve lista de dicts {key, name, dist_atr, role, credit}, ordenada por
    credito descendente, con solo las medias que aportan algo (credit > 0).
    """
    out = []
    if not price or price <= 0 or not atr or atr <= 0:
        return out
    for key, name in (("sma200_val", "SMA200"), ("sma100_val", "SMA100")):
        v = (mas or {}).get(key)
        if not v or v <= 0:
            continue
        dist = abs(price - v) / atr
        if dist <= MA_NEAR_FULL_ATR:
            credit = 1.0
        elif dist >= MA_NEAR_ZERO_ATR:
            credit = 0.0
        else:
            credit = ((MA_NEAR_ZERO_ATR - dist) /
                      (MA_NEAR_ZERO_ATR - MA_NEAR_FULL_ATR))
        if credit <= 0:
            continue
        out.append({"key": key, "name": name, "level": float(v),
                    "dist_atr": dist, "credit": credit,
                    "role": "soporte" if price > v else "techo"})
    # Por credito y, a igual credito (las dos dentro de la banda plana), por
    # distancia: la que se nombra primero tiene que ser la que el precio esta
    # tocando, no la que figura primero en la lista.
    out.sort(key=lambda d: (-d["credit"], d["dist_atr"]))
    return out


def _label_is_bearish(label):
    """True if a signal_label represents bearish/sell-side positioning.

    Used instead of the raw BUY/SELL/HOLD `signal` field so that partial
    signals (INMINENTE, VIRANDO, ZONA DE...) keep the same directional
    bias as the label shown to the user — a HOLD with signal_label
    "VENTA INMINENTE" must still be treated as bearish for entry/target/
    stop and backtest stat selection, or the numbers contradict the label.

    OJO: "SOBREVENTA" contiene la subcadena "VENTA" pero es la lectura
    ALCISTA (RSI < 35). Sin excluirla, ZONA DE SOBREVENTA salia con target
    por debajo del precio, stats del lado sell y la UI en rojo.
    Espejo en el JS: _labelIsBearish — mantener paridad.
    """
    label = label or ""
    return ("VENTA" in label and "SOBREVENTA" not in label) or "SOBRECOMPRA" in label


def _fig_frame(direction, is_bearish):
    """Encuadre de una figura tecnica contra la direccion de la tesis.

    Espejo de lo que la capa de VELAS ya hacia: una figura cuya direccion
    contradice el label no es un bug, es informacion — pero imprimirla en seco
    dentro de una tesis que apunta al otro lado deja la contradiccion sin
    explicar (caso real: "Doble suelo confirmado, objetivo medido $277.31"
    dentro de una VENTA INMINENTE con objetivo $202.44). El score YA la
    penaliza (-3 en `_score_stock`); la narrativa tambien tiene que decirlo.

    Devuelve el sufijo a pegar al texto de la figura, o "" si no aplica.
    Espejo en el JS: figChips — mantener paridad.
    """
    if direction not in ("alcista", "bajista"):
        return ""
    if (direction == "bajista") == bool(is_bearish):
        return " — a favor de la tesis: refuerza el setup"
    return (" — OJO: va CONTRA la tesis; su objetivo medido apunta al lado "
            "opuesto y resta en el score")


def _analysis_as_of(sig):
    """Fecha (YYYY-MM-DD) del cierre confirmado sobre el que corrio el analisis.

    `analyze_symbol` la deja en `as_of`; el bridge del cloud no manda ese campo,
    asi que se deriva de la ultima barra del chart — que es exactamente el mismo
    cierre confirmado. Devuelve "" si no hay forma de saberlo.
    """
    if not sig:
        return ""
    a = sig.get("as_of")
    if a:
        return str(a)[:10]
    ohlc = ((sig.get("chart") or {}).get("ohlc") or [])
    if ohlc:
        t = ohlc[-1].get("time")
        if t:
            return str(t)[:10]
    return ""


def signals_label(cache):
    """Texto del pie: sobre QUE barra corren las señales del lote.

    Con refresco intradia la respuesta ya no es solo una fecha ("cierre del
    18-09"): durante la rueda el analisis mira la vela de HOY y se recalcula
    cada hora, y eso hay que decirlo — una señal sobre una barra a medio formar
    puede revertir antes del cierre."""
    vals = [d for d in cache.values() if d]
    if not vals:
        return ""
    ref = max((_analysis_as_of(d) for d in vals), default="")
    live = [d for d in vals if d.get("live_bar")]
    if not live:
        return f"cierre del {ref}" if ref else ""
    ep = max((str(d.get("epoch") or "") for d in live), default="")
    bucket = ep.split("#")[-1] if "#" in ep else ""
    mins = _intraday_minutes()
    if bucket.isdigit() and mins > 0:
        t = int(bucket) * mins
        return f"rueda en curso, {t // 60:02d}:{t % 60:02d} ET"
    return "rueda en curso"


def _stale_as_of_cutoff(cache):
    """Fecha limite: los analisis anteriores a esta ya no son comparables.

    El cache esta indexado por simbolo y NO se purga solo: un simbolo que sale
    del universo escaneado (un ETF que dejo de analizarse en el loop de
    acciones, una tenencia cerrada que ya no se mergea en la watchlist) o que
    falla su analisis conserva su ULTIMO snapshot bueno indefinidamente. Como
    compute_top3 recorre el CACHE y no la watchlist que dibuja la tabla, esa
    foto congelada seguia compitiendo en Top Recomendaciones — mismo precio,
    misma señal y el mismo score, dia tras dia, sin aparecer en la tabla.

    Devuelve "" (sin filtro) si ningun analisis trae fecha.
    """
    ref = max((_analysis_as_of(d) for d in cache.values() if d), default="")
    if len(ref) != 10:
        return ""
    try:
        cutoff = datetime.strptime(ref, "%Y-%m-%d") - timedelta(
            days=getattr(config, "MAX_ANALYSIS_STALENESS_DAYS", 5))
    except ValueError:
        return ""
    return cutoff.strftime("%Y-%m-%d")


def _is_stale_analysis(data, cutoff):
    """True si el analisis es anterior al corte (ver _stale_as_of_cutoff)."""
    if not cutoff:
        return False
    a = _analysis_as_of(data)
    return bool(a) and a < cutoff


LITE_CLOSES = 252   # el sparkline 1A usa 252 cierres; 30D y el Δ del precio, los ultimos
LITE_RSI = 20       # drawRsiSpark dibuja los ultimos 20


def chart_version(chart):
    """Firma del chart: cambia cuando cambia la serie (vela nueva o vela viva
    que se movio). El JS cachea el chart completo por esta firma."""
    ohlc = (chart or {}).get("ohlc") or []
    if not ohlc:
        return ""
    last = ohlc[-1] or {}
    return f"{len(ohlc)}|{last.get('time')}|{last.get('close')}"


def chart_lite(chart):
    """Lo que la TABLA del escaner usa del chart, sin los 5 años de series.

    Cada fila de /api/data y /api/etf-data mandaba el chart entero (~350 KB:
    ohlc, MACD, RSI, Koncorde y 5 medias, 1.253 barras cada una), o sea
    ~38 MB por refresco por pestaña, armados y serializados dentro del loop
    de gevent del cloud (~1,7 s de servidor tomado por llamada). La tabla
    solo lee los ultimos cierres (precio y sparklines 30D/1A), el valor
    ACTUAL de cada media (columnas y sort) y una cola de RSI; el chart
    completo se pide al expandir (`/api/chart/<sym>`, `_ensureChart` en JS).
    """
    chart = chart or {}
    ohlc = chart.get("ohlc") or []
    mas = chart.get("mas") or {}
    rsi = chart.get("rsi") or []
    pe = chart.get("pe") or {}
    return {
        "closes": [(b or {}).get("close") for b in ohlc[-LITE_CLOSES:]],
        "mas": {k: v for k, v in mas.items() if str(k).endswith("_val")},
        "rsi": list(rsi[-LITE_RSI:]),
        "has_pe": bool(pe.get("vals")),
        "v": chart_version(chart),
    }


def universe_items(cache, universe=None):
    """Itera `(symbol, analysis, stale_as_of)` — FUENTE DE VERDAD UNICA sobre
    que simbolos estan vigentes, compartida por los dos lectores del cache.

    Que cada lector eligiera su propia fuente es la raiz del bug de USO: la
    tabla del escaner itera la LISTA de simbolos escaneados y `compute_top3`
    iteraba el DICT entero, asi que un simbolo que salia del universo
    desaparecia de la tabla pero seguia rankeando #1 con su ultima foto buena.
    Mientras las dos vistas coincidan nadie nota nada; en cuanto divergen, una
    de las dos muestra fantasmas. Con este helper no pueden divergir.

    `universe` es la watchlist del ciclo (local: `stock_list`; cloud:
    `store["stocks"]`). Si es None se usan las claves del cache.

    Devuelve por simbolo:
      - `analysis` None si no hay dato (o si es una foto vencida), y
      - `stale_as_of` = la fecha de esa foto vencida ("" cuando esta al dia),
        para que quien muestre la fila pueda DECIR que el dato es viejo en vez
        de callarlo. Filtrar en silencio tapa este caso pero deja invisible la
        proxima foto congelada que caiga dentro de la tolerancia.
    """
    cutoff = _stale_as_of_cutoff(cache)
    syms = list(universe) if universe else list(cache.keys())
    seen = set()
    for sym in syms:
        if sym in seen or sym not in cache:
            continue          # aun no analizado en este ciclo: no ocupa fila
        seen.add(sym)
        data = cache.get(sym)
        if data is None:
            yield sym, None, ""
        elif _is_stale_analysis(data, cutoff):
            yield sym, None, _analysis_as_of(data)
        else:
            # Ultima oportunidad de adjuntar el panel de P/E: `attach_pe` corre
            # al INGERIR, y si en ese instante el EPS no estaba bajado el
            # analisis se queda sin panel hasta el proximo lote del bridge (una
            # hora, por el gate; nunca, si el bridge esta caido). Aca, que es el
            # chokepoint de los DOS lectores del cache en local y en cloud, el
            # panel aparece en cuanto el warmer alcanza al simbolo. Idempotente
            # y sin red: con `pe` ya puesto no hace nada.
            yield sym, valuation.ensure_pe(data, sym), ""


def audit_universe(cache, universe, label=""):
    """Chequea los invariantes del cache y devuelve la lista de violaciones.

    Los invariantes de esta zona vivian como prosa en CLAUDE.md ("chequeos que
    conviene correr"), asi que nadie los corria: USO estuvo rankeando con una
    foto del 2026-09-11 durante DIAS sin que el sistema dijera una palabra.
    Esto los vuelve ejecutables y ruidosos:
      1. toda clave del cache esta en el universo escaneado (sin huerfanos);
      2. todo analisis es del mismo cierre de referencia (sin fotos viejas).
    """
    problems = []
    if universe:
        orphans = sorted(set(cache) - set(universe))
        if orphans:
            problems.append(
                f"{len(orphans)} simbolo(s) en el cache fuera del universo "
                f"escaneado: {', '.join(orphans[:10])}")
    # OJO: el corte es el MISMO que usa universe_items, no "distinto del cierre
    # de referencia". Una pasada que cruza las 16:00 ET deja medio universo con
    # el cierre de ayer de forma legitima: auditar contra la referencia exacta
    # haria sonar la alarma todos los dias a la misma hora, y una alarma que
    # grita siempre es una alarma que nadie mira. Se reporta solo lo que de
    # hecho queda fuera del ranking — la ventana blanda la cubre el badge
    # `as_of` de la tarjeta.
    cutoff = _stale_as_of_cutoff(cache)
    if cutoff:
        old_syms = sorted(
            f"{sym}@{_analysis_as_of(d)}"
            for sym, d in cache.items() if _is_stale_analysis(d, cutoff))
        if old_syms:
            problems.append(
                f"{len(old_syms)} analisis vencidos (anteriores al {cutoff}): "
                f"{', '.join(old_syms[:10])}")
    if problems:
        tag = f"[AUDIT{':' + label if label else ''}]"
        for p in problems:
            print(f"{tag} {p}", flush=True)
    return problems


def _score_stock(sym, data, min_target_pct=None, parts=None):
    """Score a stock 0-100 for top-N ranking. Returns None if ineligible.

    Ranks by the *expected quality* of the current signal, leaning on the
    backtest's per-trade expectancy (already net of costs) and profit factor
    rather than raw win rate. Small-sample edges are shrunk toward neutral,
    and signals that fight the SMA200 trend are penalized.

    `parts` (lista opcional) se llena con el DESGLOSE de la formula —
    {lab, pts, max, why} por componente — para que la UI pueda mostrar de
    donde sale el numero en vez de pedirle al usuario que confie en el.
    Se llena aca adentro, junto al calculo, a proposito: un desglose
    reconstruido afuera se desincroniza con la formula en el primer cambio.
    """
    def _part(lab, pts, mx, why, key=None, what=None, inputs=None, caveat=None):
        """Una fila del desglose.

        `key` es un id ESTABLE para que el front enrute texto e insumos sin
        mirar el `lab`: matchear por la etiqueta en castellano es la trampa de
        subcadenas que este repo ya pago una vez ("SOBREVENTA" contiene
        "VENTA"). `what` dice QUE MIDE el componente, `inputs` son los numeros
        crudos de los que sale (para no obligar a parsear el `why`), y
        `caveat` es el "que NO es" — todo junto al calculo, porque un texto
        escrito en otro lado se desincroniza con la formula.
        """
        if parts is not None:
            parts.append({"lab": lab, "pts": round(float(pts), 1),
                          "max": mx, "why": why, "key": key, "what": what,
                          "inputs": [i for i in (inputs or []) if i],
                          "caveat": caveat})

    def _in(lab, val):
        """Un insumo del desglose; None si no hay dato (se filtra solo)."""
        return {"lab": lab, "val": val} if val not in (None, "") else None
    sig = data.get("signal", "HOLD")
    label = data.get("signal_label", sig)
    is_bearish = _label_is_bearish(label)
    strength = data.get("strength", 0) or 0
    conditions = data.get("conditions_met", 0) or 0
    bt = data.get("backtest", {}) or {}
    confidence = bt.get("confidence") or 0 or 0

    # Eligibility: an active order signal, or a coherent INMINENTE setup.
    # Tras la regla de coherencia de zonas (signals._zones_coherent_*), un 2/3
    # con RSI/MACD del lado equivocado queda como VIRANDO y NO se recomienda:
    # las recomendaciones deben verse como el sistema (todo abajo para compra,
    # todo arriba para venta), no como giros tecnicos aislados.
    if sig == "HOLD" and ("INMINENTE" not in label or conditions < 2):
        return None
    ohlc = (data.get("chart") or {}).get("ohlc", [])
    if len(ohlc) < 20:
        return None
    # No listar oportunidades cuyo objetivo esperado es menor al minimo configurado.
    if not _meets_min_target(data, min_target_pct):
        return None

    # Side-specific backtest stats (the direction the label points to)
    if is_bearish:
        wr = bt.get("sell_win_rate", 0) or 0
        expectancy = bt.get("sell_expectancy")
        pf = bt.get("sell_profit_factor")
        n_side = bt.get("sell_count") or 0 or 0
        n_trend = bt.get("sell_count_trend", 0) or 0
        wr_trend = bt.get("sell_win_rate_trend")
        base_exp = bt.get("sell_baseline_expectancy")
        base_pf = bt.get("sell_baseline_profit_factor")
        base_wr = bt.get("sell_baseline_win_rate")
        _avg_w = bt.get("sell_avg_win")
        _avg_l = bt.get("sell_avg_loss")
    else:
        wr = bt.get("buy_win_rate", 0) or 0
        expectancy = bt.get("buy_expectancy")
        pf = bt.get("buy_profit_factor")
        n_side = bt.get("buy_count") or 0 or 0
        n_trend = bt.get("buy_count_trend", 0) or 0
        wr_trend = bt.get("buy_win_rate_trend")
        base_exp = bt.get("buy_baseline_expectancy")
        base_pf = bt.get("buy_baseline_profit_factor")
        base_wr = bt.get("buy_baseline_win_rate")
        _avg_w = bt.get("buy_avg_win")
        _avg_l = bt.get("buy_avg_loss")
    # El backtest ya exportaba el ganador/perdedor medio y el n del baseline;
    # nadie los leia. Son justo lo que hace falta para que el desglose muestre
    # de que muestra sale cada numero en vez de pedir que se confie en el.
    _base_n = bt.get("baseline_count") or 0

    # Small-sample shrinkage: with few historical trades, trust the edge less.
    robust_n = getattr(config, "BACKTEST_ROBUST_TRADES", 12)
    sample_w = min(1.0, n_side / robust_n) if n_side else 0.0

    # Component 1: snapshot conviction (0-25)
    s1 = min(strength / 5.1, 1.0) * 25
    _part("Fuerza de la señal", s1, 25, f"{strength:.1f} de 5.1 — indicadores "
          f"que confirman y con que intensidad", key="fuerza",
          what="Cuantos de los tres indicadores confirman HOY y con que "
               "intensidad. 3.0 = los tres alineados; arriba de 3 cada decima "
               "es un extra (RSI en extremo, piso/techo confirmado, flujo "
               "institucional a favor). El maximo de 5.1 es la suma de todos "
               "esos extras.",
          # Las lecturas de MACD/RSI/Koncorde NO van aca: llegan solas como
          # bullets ruteados del racional (con su ✓/✗, que dice mas). Ponerlas
          # en los dos lados repetia los mismos strings dentro del mismo panel.
          inputs=[_in("Fuerza", f"{strength:.1f} / 5.1"),
                  _in("Condiciones", f"{conditions}/3")],
          caveat="Es la foto de hoy: no tiene nada de historico. Una fuerza "
                 "alta no dice que el setup haya funcionado antes.")

    # Component 2: EDGE contra el baseline del simbolo (0-30), shrunk by sample.
    #
    # EDGE, NO EXPECTANCY CRUDA (2026-10). La expectancy cruda mide la señal MAS
    # la deriva del activo: sobre 217 simbolos x 10 años, entrar en corto al azar
    # da -0.518%/trade y en largo al azar +0.347% — 0.87 pp que no son ni merito
    # ni culpa del sistema. Puntuar la expectancy cruda premiaba comprar un activo
    # que sube solo y castigaba toda lectura bajista aunque la señal informara.
    # Medido: la señal de VENTA da -0.293% (negativa) pero su baseline es -0.518%,
    # o sea un edge de +0.225 pp, IC95 [+0.050, +0.399], p=0.0116 — informa de
    # verdad. Mismo rasero del lado comprador: +0.623% sobre un baseline de
    # +0.347% es +0.276 pp, p=0.0922, NO significativo.
    # Es el mismo criterio que patterns.py ya usa con las figuras (edge =
    # hit_rate - baseline aleatorio, nunca el hit-rate crudo).
    # Si falta el baseline (backtest viejo, o bridge sin actualizar) se cae a la
    # expectancy cruda para no romper el ranking.
    exp_val = float(expectancy) if expectancy is not None else 0.0
    _base = float(base_exp) if base_exp is not None else None
    if _base is not None:
        exp_val = exp_val - _base
    # Cap ±4 pp: cubre de p10 a p90 del edge medido por simbolo (-2.57 a +3.55).
    _cap = 4.0 if _base is not None else 6.0
    exp_capped = max(-_cap, min(_cap, exp_val))
    # El shrinkage tira hacia el NEUTRAL de la escala (15 = edge cero), NO hacia
    # 0: multiplicar el componente entero castigaba al simbolo sin historia 15
    # puntos MAS que a uno con edge medido exactamente nulo, y "sin evidencia"
    # es la media, no lo peor. Con sample_w=1 el resultado es identico al viejo.
    s2 = 15.0 + (((exp_capped + _cap) / (2 * _cap)) * 30 - 15.0) * sample_w
    _muestra = (f"{n_side} trade{'s' if n_side != 1 else ''} historico"
                f"{'s' if n_side != 1 else ''}" if n_side else "sin trades historicos")

    def _ancla(neutral):
        """Cada escala tiene SU neutral: 15 la expectancy, 0 el profit factor
        (PF 1.0 ya es cero puntos) y 5 el win rate. Un texto unico decia
        'neutral de 15' tambien en las otras dos."""
        if sample_w >= 1.0:
            return ""
        if not n_side:
            return (f" — sin muestra se toma el neutral de {neutral:g}"
                    if neutral else " — sin muestra no aporta")
        return (f" — con menos de {robust_n} el valor tira al neutral de {neutral:g}"
                if neutral else f" — con menos de {robust_n} el aporte se reduce")

    if expectancy is None:
        _exp_why = f"sin medir · {_muestra}"
    elif _base is not None:
        _exp_why = (f"{exp_val:+.2f} pp sobre entrar al azar en el mismo activo "
                    f"({float(expectancy):+.2f}% del setup vs {_base:+.2f}% del "
                    f"baseline) · {_muestra}")
    else:
        _exp_why = (f"{exp_val:+.2f}% por trade, neto de costes (sin baseline "
                    f"medido) · {_muestra}")
    _part("Edge sobre el baseline" if _base is not None else "Expectancy historica",
          s2, 30, _exp_why + _ancla(15), key="edge",
          what="Cuanto rindio este setup por trade en 5 años, MENOS lo que "
               "habria rendido entrar sin condicion en el mismo activo y el "
               "mismo periodo. Mide calidad de la señal, no ganancia: el "
               "baseline se mide por simbolo porque la deriva de cada activo "
               "es distinta.",
          # `expectancy` es None cuando el simbolo no tuvo NINGUNA señal
          # historica de este lado — el caso mas comun, no un borde raro.
          inputs=[_in("Del setup", f"{float(expectancy):+.2f}% por trade"
                      if expectancy is not None else None),
                  _in("Entrando al azar", f"{float(_base):+.2f}% por trade" if _base is not None else None),
                  _in("Edge", f"{exp_val:+.2f} pp" if _base is not None else None),
                  _in("Ganador medio", f"{float(_avg_w):+.2f}%" if _avg_w is not None else None),
                  _in("Perdedor medio", f"{float(_avg_l):+.2f}%" if _avg_l is not None else None),
                  _in("Muestra", f"{n_side} trades del setup"),
                  _in("Muestra del baseline", f"{_base_n} entradas al azar" if _base_n else None)],
          caveat="No es el retorno que vas a obtener: es el promedio historico "
                 "de una simulacion con costes, no una posicion tuya.")

    # Component 3: profit factor (0-15), shrunk by sample size
    pf_val = float(pf) if pf is not None else 1.0
    # Relativo al baseline por el mismo motivo que la expectancy: el PF de un
    # corto en una decada alcista es estructuralmente <1 (baseline 0.75) y el de
    # un largo >1. PF_rel = PF del setup / PF de entrar al azar; 1.0 = no aporta.
    _pf_rel = pf_val
    if base_pf:
        _pf_rel = pf_val / float(base_pf)
    pf_norm = max(0.0, min(1.0, (_pf_rel - 1.0) / 1.5))  # 1.0->0, >=2.5->full
    # Aca el shrinkage SI es multiplicativo: PF 1.0 (sin edge) ya ES 0 puntos,
    # o sea el neutral de esta escala coincide con el cero.
    s3 = pf_norm * 15 * sample_w
    _pf_txt = ("sin trades perdedores (no se puede calcular)" if pf_val >= 999
               else f"PF {pf_val:.2f}")
    if base_pf and pf_val < 999:
        _pf_txt += f" vs {float(base_pf):.2f} del baseline (x{_pf_rel:.2f})"
    _part("Profit factor", s3, 15,
          f"{_pf_txt} — dolares ganados por dolar perdido, relativo a entrar al "
          f"azar (1.0 = no aporta, 2.5+ = maximo) · {_muestra}" + _ancla(0),
          key="pf",
          what="Por cada dolar que perdieron los trades perdedores, cuantos "
               "ganaron los ganadores. Se puntua RELATIVO al baseline: un PF "
               "de 1.3 en un activo donde entrar al azar ya da 1.2 casi no "
               "aporta.",
          inputs=[_in("PF del setup", "sin perdedores" if pf_val >= 999 else f"{pf_val:.2f}"),
                  _in("PF del baseline", f"{float(base_pf):.2f}" if base_pf else None),
                  _in("Relativo", f"x{_pf_rel:.2f}" if base_pf and pf_val < 999 else None),
                  _in("Muestra", f"{n_side} trades del setup")],
          caveat="PF 999 significa que NO hubo trades perdedores en la muestra "
                 "— con pocos trades eso es falta de evidencia, no un edge "
                 "enorme.")

    # Component 4: calibrated confidence / statistical robustness (0-15)
    s4 = min(confidence / 100, 1.0) * 15
    _part("Confianza del backtest", s4, 15,
          f"{confidence:.0f}/100 — significancia estadistica del edge x muestra",
          key="conf",
          what="Que tan creible es que el edge medido no sea casualidad. Sale "
               "de la significancia estadistica de que la expectancy sea mayor "
               "que cero, multiplicada por el tamaño de la muestra: pocos "
               "trades empujan el valor hacia el medio aunque el promedio se "
               "vea bien.",
          inputs=[_in("Confianza", f"{confidence:.0f} / 100"),
                  _in("Trades de este lado", f"{n_side}"),
                  _in("Muestra plena a partir de", f"{robust_n} trades"),
                  _in("Peso de la muestra", f"{sample_w * 100:.0f}%")],
          caveat="NO es probabilidad de ganar. Un 0 es un resultado real (hubo "
                 "señales pero sin edge robusto), distinto de no haber tenido "
                 "ninguna señal historica. Ojo: se calcula mezclando los dos "
                 "lados del backtest, no solo el de esta señal.")

    # Component 5: win rate (0-10), relativo al baseline y shrunk al neutral.
    # Un 30% de aciertos shorteando no dice nada si entrar al azar tambien da 30%.
    if base_wr is not None:
        # +-15 pp de diferencia cubre el grueso de la distribucion medida.
        _wr_edge = max(-0.15, min(0.15, min(wr, 1.0) - float(base_wr)))
        _wr_norm = (_wr_edge + 0.15) / 0.30
        _wr_why = (f"{wr * 100:.0f}% vs {float(base_wr) * 100:.0f}% de entrar al "
                   f"azar ({(min(wr, 1.0) - float(base_wr)) * 100:+.0f} pp) · {_muestra}")
    else:
        _wr_norm = min(wr, 1.0)
        _wr_why = f"{wr * 100:.0f}% historico (sin baseline medido) · {_muestra}"
    s5 = 5.0 + (_wr_norm * 10 - 5.0) * sample_w
    _part("Win rate", s5, 10, _wr_why + _ancla(5), key="wr",
          what="Que porcentaje de los trades del setup cerro en ganancia, "
               "comparado con el porcentaje que da entrar al azar en el mismo "
               "activo. Lo que puntua es la diferencia, no el numero suelto.",
          inputs=[_in("Del setup", f"{wr * 100:.0f}%"),
                  _in("Entrando al azar", f"{float(base_wr) * 100:.0f}%" if base_wr is not None else None),
                  _in("Diferencia", f"{(min(wr, 1.0) - float(base_wr)) * 100:+.0f} pp" if base_wr is not None else None),
                  _in("Muestra", f"{n_side} trades del setup")],
          caveat="Un win rate bajo con ganadores grandes puede ser mejor "
                 "negocio que uno alto con ganadores chicos: mirarlo junto al "
                 "ganador y el perdedor medio.")

    # Component 6: how close the setup is to being executable (0-5).
    #
    # RAMPA PARCIAL, NO ESCALON (2026-10). Antes eran 5 puntos secos al pasar
    # de 2/3 a 3/3. El credito parcial del 2/3 se da SOLO cuando lo que falta
    # es el RSI, y proporcional a su distancia al umbral. No es arbitrario: de
    # las tres condiciones, la del RSI es la estable — cambia de estado el 2.3%
    # de los dias, contra el 27.7% del giro del MACD y el 43.3% del Koncorde
    # (medido sobre 110 simbolos x 250 ruedas). Premiar la cercania de un GIRO
    # seria volver a meter en el score el ruido de una barra que config.
    # SIGNAL_TURN_LAG acaba de sacar; premiar la cercania del RSI no.
    # Queda un escalon residual de 2 puntos al cruzar el umbral, y es
    # irreducible: ahi el setup pasa a ser ejecutable de verdad.
    if sig in ("BUY", "SELL"):
        s6 = 5.0
        _s6_why = f"{label} — 3/3 condiciones, ejecutable"
    else:
        rsi_now = (data.get("values", {}) or {}).get("rsi")
        rsi_falta = not data.get("rsi_ok") and rsi_now is not None
        if rsi_falta:
            # 1.0 pegado al umbral (30 comprando / 70 vendiendo), 0 a 15 puntos.
            _prox = ((rsi_now - 55.0) / 15.0 if is_bearish
                     else (45.0 - rsi_now) / 15.0)
            _prox = max(0.0, min(1.0, _prox))
            s6 = 3.0 * _prox
            _s6_why = (f"{label} ({conditions}/3) — falta el RSI ({rsi_now:.0f}, "
                       f"necesita {'>70' if is_bearish else '<30'}): "
                       f"{_prox * 100:.0f}% del credito por cercania")
        else:
            s6 = 0.0
            _s6_why = (f"{label} ({conditions}/3) — lo que falta es un giro "
                       f"(MACD o Koncorde), que cambia de signo demasiado "
                       f"seguido como para puntuar su cercania")
    _part("Señal activa", s6, 5, _s6_why, key="activa",
          what="Si el setup es EJECUTABLE hoy. Las tres condiciones cumplidas "
               "(3/3) cobran los 5 puntos. Un 2/3 cobra credito parcial solo "
               "si lo que falta es el RSI, proporcional a su distancia al "
               "umbral: el RSI cambia de estado el 2.3% de los dias, mientras "
               "el giro del MACD lo hace el 27.7% y el del Koncorde el 43.3%, "
               "asi que premiar la cercania de un giro seria premiar ruido.",
          inputs=[_in("Etiqueta", label),
                  _in("Condiciones", f"{conditions}/3"),
                  _in("Orden ejecutable", "si" if sig in ("BUY", "SELL") else "no")],
          caveat="Mide cercania al gatillo, no calidad: un 3/3 en un activo sin "
                 "edge historico cobra los 5 puntos igual.")

    score = s1 + s2 + s3 + s4 + s5 + s6

    # Penalty: counter-trend. If the current signal fights the SMA200 trend and
    # the trend-aligned history also underperformed, dock up to 15 points.
    #
    # RAMPA, NO ESCALON (2026-10). Antes la pena entera (hasta 15 puntos, el
    # 15% de la escala) se cobraba en cuanto el precio cruzaba la SMA200 por un
    # centavo: dos dias consecutivos con el precio pegado a la media daban
    # scores separados por 15 puntos sin que cambiara nada real. Y ahi es
    # justamente donde la etiqueta de regimen es MAS dudosa — a 0.1 ATR de la
    # media no hay "tendencia en contra", hay un precio indeciso. La pena ahora
    # crece con la distancia pasada la media, medida en ATR, y satura a 1 ATR:
    # pegado a la media ~0, claramente del otro lado la pena completa.
    # El backtest sigue etiquetando `with_trend` de forma binaria a proposito:
    # ahi se clasifica un trade consumado, aca se pondera un prior sobre el
    # presente.
    mas = (data.get("chart") or {}).get("mas", {})
    sma200 = mas.get("sma200_val")
    price = data.get("price", 0) or 0
    _ohlc_sc = (data.get("chart") or {}).get("ohlc", [])
    _atr_sc = _compute_atr(_ohlc_sc) if len(_ohlc_sc) >= 15 else None
    if not _atr_sc or _atr_sc <= 0:
        _atr_sc = price * 0.02          # mismo fallback que _compute_price_levels
    if sma200 and price > 0:
        # Counter-trend = buying below the 200-SMA (downtrend) or selling above it
        # (uptrend). Mirrors the backtest's `with_trend` tagging.
        counter_trend = (is_bearish and price > sma200) or (not is_bearish and price < sma200)
        _ramp = min(1.0, abs(price - sma200) / _atr_sc)
        if counter_trend and _ramp > 0:
            # Base penalty; deepen it when trend-aligned trades won < 50%.
            pen = 10.0
            if wr_trend is not None and wr_trend < 0.5:
                pen += 5.0
            pen *= _ramp
            # `wr_trend is None` con muestra (n_side>0) NO significa "no hay
            # evidencia": significa que NINGUN trade historico del lado fue
            # con-tendencia, o sea que el 100% de la muestra es justo el caso
            # que estamos penalizando. Tomarlo como el caso benigno le daba la
            # pena MAS SUAVE al peor escenario (CRWD: 15 ventas, las 15
            # contra-tendencia, y cobraba el -10 de base).
            # La pena es un PRIOR sobre lo no observado, asi que se descuenta
            # en la proporcion en que la muestra YA cubre este regimen: si toda
            # la historia del lado es contra-tendencia, la expectancy/PF/WR que
            # ya sumaron puntos se midieron EXACTAMENTE aca y cobrar la pena
            # entera es contar dos veces lo mismo. Queda un piso del 40%: que
            # el edge se haya medido en este regimen no borra que operar contra
            # la SMA200 es estructuralmente mas fragil.
            _why = (f"{'vender' if is_bearish else 'comprar'} con el precio "
                    f"{'sobre' if is_bearish else 'bajo'} su SMA200 (${sma200:,.2f}), "
                    f"a {abs(price - sma200) / _atr_sc:.1f} ATR de la media")
            if _ramp < 0.999:
                _why += (f" — pena al {_ramp * 100:.0f}%: pegado a la media el "
                         f"regimen todavia no esta definido")
            if n_side > 0:
                frac_counter = 1.0 - (n_trend / n_side)
                pen *= 1.0 - 0.6 * frac_counter * sample_w
                if frac_counter >= 0.999:
                    _why += (" — descontada: el unico trade medido fue en este "
                             "mismo regimen" if n_side == 1 else
                             f" — descontada: los {n_side} trades medidos fueron "
                             "TODOS en este mismo regimen")
                    _why += ", la pena es un prior sobre lo no observado"
                elif frac_counter > 0:
                    _why += (f" — descontada en parte: {n_side - n_trend} de "
                             f"{n_side} trades medidos fueron contra-tendencia")
            score -= pen
            _part("Penalizacion contra-tendencia", -pen, None, _why, key="trend",
                  what="Resta cuando la señal pelea contra la tendencia de "
                       "fondo (comprar bajo la SMA200 o vender sobre ella). La "
                       "pena crece en rampa con la distancia a la media: "
                       "pegado a ella el regimen todavia no esta definido. Y "
                       "se descuenta en la proporcion en que la muestra "
                       "historica YA se midio en este mismo regimen, porque "
                       "entonces el edge ya lo tiene en cuenta.",
                  inputs=[_in("Precio", f"${price:,.2f}"),
                          _in("SMA200", f"${sma200:,.2f}"),
                          _in("Distancia", f"{abs(price - sma200) / _atr_sc:.1f} ATR"),
                          _in("Pena aplicada", f"{_ramp * 100:.0f}% de la base"),
                          _in("Trades con-tendencia", f"{n_trend} de {n_side}" if n_side else None),
                          _in("Win rate con-tendencia",
                              f"{wr_trend * 100:.0f}%" if wr_trend is not None else
                              ("ningun trade con-tendencia" if n_side else None))],
                  caveat="Es un prior sobre lo NO observado, no una medicion "
                         "de este setup. Queda un piso del 40% aunque toda la "
                         "muestra sea de este regimen: operar contra la SMA200 "
                         "es estructuralmente mas fragil.")

    # Confluencia con una MEDIA MAYOR (SMA200 / SMA100): bonus ACOTADO.
    #
    # Entrar apoyado en la 200 o la 100 — como soporte si el precio esta encima,
    # como techo si esta debajo — no es lo mismo que entrar en el aire a 6 ATR
    # de toda estructura: son las dos referencias que mas gente mira y el precio
    # reacciona ahi. El credito sale de `_major_ma_proximity` (rampa, no
    # escalon) y el bonus es la media mas cercana + un extra si la OTRA tambien
    # confluye (la 100 y la 200 pegadas son una zona, no dos niveles sueltos).
    #
    # Es un BONUS, nunca un castigo: estar lejos de las medias es el caso normal
    # (el 76% de las señales de compra medidas), no un defecto. Y queda acotado
    # a 6 puntos a proposito — la evidencia es de signo consistente pero NO
    # significativa del lado comprador (ver `_major_ma_proximity`): +0.43 pp
    # por trade con p=0.136 comprando, +0.69 pp con p=0.022 vendiendo, y cero
    # efecto sobre entradas incondicionales. Un peso de componente completo
    # (20-30 pts) estaria describiendo una certeza que la muestra no da.
    #
    # Interaccion con la penalizacion contra-tendencia (arriba): las dos miran
    # la distancia a la SMA200 y las dos se suavizan cerca de la media, pero no
    # cuentan lo mismo dos veces — aquella dice "pegado a la media el regimen no
    # esta definido, no castigues el lado"; esta dice "pegado a la media hay un
    # nivel de referencia, suma". De hecho el bucket que mejor rindio comprando
    # (-1.5 a -0.5 ATR de la SMA200: +2.13% por trade, n=63) es justo el que la
    # pena contra-tendencia golpeaba casi entero.
    _ma_near = _major_ma_proximity(mas, price, _atr_sc)
    if _ma_near:
        _ma_bonus = MA_CONFLUENCE_PTS * _ma_near[0]["credit"]
        if len(_ma_near) > 1:
            _ma_bonus += MA_CONFLUENCE_EXTRA_PTS * _ma_near[1]["credit"]
        score += _ma_bonus
        _ma_txt = " y ".join(
            f"{d['name']} ${d['level']:,.2f} a {d['dist_atr']:.1f} ATR "
            f"({d['role']})" for d in _ma_near)
        _part("Confluencia con media mayor", _ma_bonus,
              MA_CONFLUENCE_PTS + MA_CONFLUENCE_EXTRA_PTS,
              f"precio apoyado en {_ma_txt} — las señales dentro de esta banda "
              f"(<2 ATR de la 200 o la 100) rindieron +0.81% vs +0.59% del resto "
              f"comprando (NO significativo, t=0.6) y +0.42% vs -0.37% vendiendo "
              f"(t=2.1), 217 simbolos x 10A; sobre entradas al azar la cercania "
              f"no aporta nada, es una interaccion con la señal",
              key="ma",
              what="Si el precio esta apoyado en la SMA200 o la SMA100, que es "
                   "la referencia que mas se mira para entrar. Suma igual sea "
                   "soporte o techo: lo que importa es que haya un nivel. El "
                   "credito cae en rampa entre 1 y 2 ATR de distancia y es "
                   "bonus puro, nunca castigo.",
              inputs=[_in(d["name"], f"${d['level']:,.2f} a {d['dist_atr']:.1f} ATR "
                                     f"({d['role']}, {d['credit'] * 100:.0f}% del credito)")
                      for d in _ma_near],
              caveat="Es una interaccion con la señal, no una propiedad de la "
                     "media: sobre entradas al azar la cercania no aporta nada. "
                     "Comprando el efecto medido NO es significativo (t=0.6); "
                     "por eso el tope son 6 puntos y no mas.")

    # Confluencia con figura tecnica (patterns.py): bonus/malus ACOTADO — una
    # figura chartista alineada con el label refuerza el setup; una confirmada
    # en contra lo debilita. Los pesos se recalibran con /api/calibration
    # (hit-rate historico por tipo de figura), no se agrandan a ojo.
    # Solo pesan las figuras con edge DEMOSTRADO (tier "validada": su IC95 de
    # clusters excluye el cero, ver patterns._EDGE_CI). Las de tier "contexto"
    # aportan niveles pero no mueven el ranking — y OJO: eso no dice que sean
    # malas. Desde 2026-11 ahi cae tambien Bandera alcista, con edge medido
    # +15.3 y un IC de [-1.4,+32.0]: no es "no sirve", es "no demostrado".
    pat = data.get("pattern") or {}
    pat_dir = pat.get("direction")
    if pat_dir in ("alcista", "bajista") and pat.get("tier") == "validada":
        aligned = (pat_dir == "bajista") == is_bearish
        confirmed = pat.get("status") == "confirmada"
        _d = 0.0
        if aligned:
            _d = 5.0 if confirmed else 2.5
        elif confirmed:
            _d = -3.0
        score += _d
        if _d:
            _part("Figura tecnica", _d, None,
                  f"{pat.get('name') or 'figura'} {pat_dir}"
                  + (f" ({pat['status']})" if pat.get("status") else "") + " — "
                  + ("a favor de la tesis" if aligned else "CONTRA la tesis")
                  + ", edge demostrado (IC95 excluye el cero) sobre 218 simbolos x 10A",
                  key="figura",
                  what="Suma o resta segun la figura chartista detectada. Solo "
                       "pesan las figuras con edge DEMOSTRADO: hit-rate contra "
                       "su propio baseline aleatorio sobre 218 simbolos x 10 "
                       "años, con IC95 de clusters que excluye el cero. Las de "
                       "tier contexto aportan niveles pero no mueven el "
                       "ranking, lo que no quiere decir que sean malas: varias "
                       "llegan ahi por falta de muestra, no de edge. Alineada "
                       "y confirmada +5, alineada en formacion +2.5, "
                       "confirmada en contra -3.",
                  inputs=[_in("Figura", pat.get("name")),
                          _in("Direccion", pat_dir),
                          _in("Estado", pat.get("status")),
                          _in("Encuadre", "a favor de la tesis" if aligned else "CONTRA la tesis"),
                          _in("Objetivo medido", f"${pat['target']:,.2f}" if pat.get("target") else None),
                          _in("Se anula en", f"${pat['invalidation']:,.2f}" if pat.get("invalidation") else None)],
                  caveat="El edge de la figura se midio con un limite de 40 "
                         "ruedas: una figura de objetivo lejano queda "
                         "castigada por el test, no necesariamente por el "
                         "mercado.")

    _raw = score
    score = max(0.0, min(100.0, score))
    if parts is not None:
        # Los seis componentes con techo suman 100; la confluencia (+6), la
        # figura (-3..+5) y la penalizacion contra-tendencia son AJUSTES fuera
        # de esa escala, asi que el crudo puede pasarse de 100 y recortarse.
        # Decirlo: antes el panel mostraba filas que sumaban hasta 106 debajo
        # de un TOTAL que decia "/ 100" sin explicar el recorte.
        _tot_why = "suma de los seis componentes base (100) mas los ajustes"
        if abs(_raw - score) > 0.05:
            _tot_why += f"; el crudo dio {_raw:.1f} y se recorto a 0-100"
        parts.append({"lab": "TOTAL", "pts": round(score, 1), "max": 100,
                      "why": _tot_why, "key": "total",
                      "what": "Ranking 0-100 para ordenar oportunidades entre "
                              "si. Los seis primeros componentes tienen techo "
                              "y suman 100; la confluencia, la figura y la "
                              "penalizacion son ajustes que se suman despues y "
                              "pueden sacar el crudo de esa escala, por eso se "
                              "recorta al final.",
                      "inputs": [], "caveat":
                          "NO es probabilidad de acierto ni retorno esperado. "
                          "Mide calidad de la señal — si le gana a entrar al "
                          "azar en ESTE activo —, asi que un setup bajista "
                          "puede puntuar bien y aun asi perder plata "
                          "ejecutado como corto."})
    return score


def _find_sr_levels(ohlc, atr, price, lookback=252, window=3):
    """Pisos y techos horizontales REALES desde la accion del precio.

    Detecta pivotes fractales (maximo/minimo local en ventana de ±`window`
    barras) sobre el ultimo año y los agrupa en niveles: pivotes a menos de
    max(0.5·ATR, 0.5% del precio) entre si son el mismo nivel, y cada toque
    adicional lo refuerza. Un nivel con 2+ toques es un piso/techo genuino.

    Returns (techos, pisos): listas de {"level": float, "touches": int},
    techos ordenados del mas cercano por encima, pisos del mas cercano por debajo.
    """
    bars = ohlc[-lookback:]
    n = len(bars)
    if n < 2 * window + 5 or price <= 0:
        return [], []
    highs = [b.get("high") for b in bars]
    lows = [b.get("low") for b in bars]

    piv_h, piv_l = [], []
    for i in range(window, n - window):
        seg_h = highs[i - window:i + window + 1]
        seg_l = lows[i - window:i + window + 1]
        if highs[i] is not None and highs[i] == max(x for x in seg_h if x is not None):
            piv_h.append(highs[i])
        if lows[i] is not None and lows[i] == min(x for x in seg_l if x is not None):
            piv_l.append(lows[i])

    tol = max(0.5 * atr, price * 0.005)

    def _cluster(vals):
        out = []
        for v in sorted(vals):
            if out and abs(v - out[-1]["level"]) <= tol:
                c = out[-1]
                c["level"] = (c["level"] * c["touches"] + v) / (c["touches"] + 1)
                c["touches"] += 1
            else:
                out.append({"level": v, "touches": 1})
        return out

    techos = [c for c in _cluster(piv_h) if c["level"] > price]
    pisos = [c for c in _cluster(piv_l) if c["level"] < price]
    techos.sort(key=lambda c: c["level"])            # mas cercano por encima primero
    pisos.sort(key=lambda c: -c["level"])            # mas cercano por debajo primero
    return techos, pisos


def _regression_channel(ohlc, lookback=120):
    """Canal de tendencia por regresión lineal sobre los últimos `lookback` cierres.

    Ajusta una recta por mínimos cuadrados y traza bandas paralelas a ±2σ de los
    residuos. Devuelve (upper, lower, slope_pct_per_day) evaluados en la última
    barra, o (None, None, 0) si no hay datos suficientes. El techo del canal actúa
    como resistencia dinámica y el piso como soporte dinámico."""
    closes = [b.get("close") for b in ohlc[-lookback:] if b.get("close") is not None]
    n = len(closes)
    if n < 30:
        return None, None, 0.0
    xs = list(range(n))
    mx = sum(xs) / n
    my = sum(closes) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 0:
        return None, None, 0.0
    slope = sum((xs[i] - mx) * (closes[i] - my) for i in range(n)) / denom
    intercept = my - slope * mx
    resid = [closes[i] - (intercept + slope * xs[i]) for i in range(n)]
    std = (sum(r * r for r in resid) / n) ** 0.5
    mid_now = intercept + slope * (n - 1)
    upper = mid_now + 2 * std
    lower = mid_now - 2 * std
    slope_pct = (slope / my * 100) if my else 0.0
    return upper, lower, slope_pct


def _estimate_expected_move(price, atr, data, is_bearish):
    """Movimiento anticipado (fracción del precio) para el objetivo, POR ACCIÓN.

    Combina dos señales reales en vez de un piso fijo del 10%:
      1. Volatilidad: ATR escalado al horizonte típico de la estrategia
         (√días de hold) → cuánto suele moverse *esta* acción en ese lapso.
      2. Histórico: el retorno medio de las operaciones GANADORAS de este mismo
         setup en el backtest (`buy/sell_avg_win`) → cuánto capturó la señal
         cuando funcionó.
    Devuelve (expected_pct, basis) con expected_pct acotado a [3%, 30%]."""
    hold_days = getattr(config, "BACKTEST_MAX_HOLD_DAYS", 20)
    atr_pct = (atr / price) if price > 0 else 0.02
    vol_move = atr_pct * math.sqrt(max(1, hold_days))   # movimiento esperado por volatilidad

    bt = data.get("backtest", {}) or {}
    emp = bt.get("sell_avg_win") if is_bearish else bt.get("buy_avg_win")
    if emp is not None and emp > 0:
        # Promedia volatilidad e histórico (el histórico ya es neto de costes)
        expected = 0.5 * vol_move + 0.5 * (emp / 100.0)
        basis = "ATR + histórico"
    else:
        expected = vol_move
        basis = "volatilidad ATR"

    expected = max(0.03, min(0.30, expected))
    return expected, basis


def _pick_directional_target(price, ma_vals, ma_names, swing_h, swing_l,
                             expected_dist, is_bearish, sr_levels=None, channel=None,
                             extra=None):
    """Elige el objetivo: el primer nivel técnico (piso/techo horizontal, MA o
    swing) que esté al menos a `0.6·movimiento_esperado` y no más allá de
    `1.8·movimiento_esperado`. Si el nivel más cercano queda demasiado lejos (o
    no hay), usa el movimiento esperado directo.

    `sr_levels`: lista de {"level","touches"} de _find_sr_levels en la dirección
    del objetivo (techos para alcista, pisos para bajista). Los pisos/techos con
    2+ toques tienen prioridad sobre las MAs a igual distancia (son estructura
    real del precio, no un promedio).

    `extra`: candidatos nombrados adicionales [(prio, nombre, valor)] — niveles
    Fibonacci y objetivos MEDIDOS de figuras técnicas (patterns.py). Se filtran
    automáticamente por dirección; el nombre viaja al `target_basis`."""
    min_dist = 0.6 * expected_dist
    max_dist = 1.8 * expected_dist

    def _candidates(direction_up):
        # (prioridad, nombre, valor): prioridad 0 = piso/techo fuerte, 1 = MA/swing, 2 = S/R débil
        cands = []
        for c in (sr_levels or []):
            name = ("Techo" if direction_up else "Piso") + f" ${c['level']:.2f} ({c['touches']} toques)"
            prio = 0 if c["touches"] >= 2 else 2
            cands.append((prio, name, c["level"]))
        for k, v in ma_vals.items():
            if (v > price) == direction_up and v != price:
                cands.append((1, ma_names.get(k, k), v))
        if direction_up and swing_h > price:
            cands.append((1, "Swing high", swing_h))
        if not direction_up and swing_l < price:
            cands.append((1, "Swing low", swing_l))
        # Canal de tendencia: techo del canal como resistencia dinamica, piso como soporte
        if channel:
            up, lo = channel[0], channel[1]
            if direction_up and up is not None and up > price:
                cands.append((1, "Canal superior de tendencia", up))
            if not direction_up and lo is not None and lo < price:
                cands.append((1, "Canal inferior de tendencia", lo))
        for prio, name, v in (extra or []):
            if v is not None and v != price and (v > price) == direction_up:
                cands.append((prio, name, v))
        return cands

    def _basis_txt(name, v, direction_up):
        if name.startswith(("Piso", "Techo")):
            return name
        if name.startswith("Canal"):
            return f"{name} en ${v:.2f}"
        if name.startswith("Objetivo"):
            return f"{name} en ${v:.2f}"          # "Objetivo medido del Doble techo en $X"
        rol = "Resistencia" if direction_up else "Soporte"
        return f"{rol} {name} en ${v:.2f}"

    if is_bearish:
        cands = _candidates(direction_up=False)
        # En ventana [min,max]: primero por prioridad, después el más cercano (soporte más alto)
        in_window = [(p, n, v) for p, n, v in cands if min_dist <= (price - v) <= max_dist]
        if in_window:
            in_window.sort(key=lambda x: (x[0], -x[2]))
            _, name, v = in_window[0]
            return v, _basis_txt(name, v, False)
        return price - expected_dist, None          # basis lo pone el caller (movimiento esperado)
    else:
        cands = _candidates(direction_up=True)
        in_window = [(p, n, v) for p, n, v in cands if min_dist <= (v - price) <= max_dist]
        if in_window:
            in_window.sort(key=lambda x: (x[0], x[2]))
            _, name, v = in_window[0]
            return v, _basis_txt(name, v, True)
        return price + expected_dist, None


def _compute_price_levels(data):
    """Compute entry zone, target, stop loss from MAs + ATR."""
    price = data.get("price", 0)
    sig = data.get("signal", "HOLD")
    label = data.get("signal_label", sig)
    is_bearish = _label_is_bearish(label)
    mas = (data.get("chart") or {}).get("mas", {})
    ohlc = (data.get("chart") or {}).get("ohlc", [])

    atr = _compute_atr(ohlc) if len(ohlc) >= 15 else None
    # `not (atr > 0)` y no `atr <= 0`: NaN falla toda comparacion, asi que con
    # `<=` se colaba y envenenaba entry/target/stop/rr con nulls
    if atr is None or not (atr > 0):
        atr = price * 0.02  # fallback 2%
    swing_h, swing_l = _recent_swing(ohlc) if len(ohlc) >= 5 else (None, None)
    if swing_h is None or swing_l is None:
        swing_h, swing_l = price * 1.05, price * 0.95

    # Collect MA values
    ma_vals = {}
    for k in ("sma200_val", "sma100_val", "sma50_val", "sma20_val", "ema9_val"):
        v = mas.get(k)
        if v is not None:
            ma_vals[k] = v

    # Map MA keys to readable names
    ma_names = {"sma200_val": "SMA200", "sma100_val": "SMA100", "sma50_val": "SMA50",
                "sma20_val": "SMA20", "ema9_val": "EMA9"}
    # Movimiento anticipado por acción (volatilidad + histórico), NO un piso fijo del 10%
    expected_pct, emove_basis = _estimate_expected_move(price, atr, data, is_bearish)
    expected_dist = price * expected_pct

    # Pisos y techos horizontales reales (pivotes con toques) del último año
    techos, pisos = _find_sr_levels(ohlc, atr, price)
    # Canal de tendencia (regresión ±2σ): resistencia/soporte dinámicos
    chan_up, chan_lo, chan_slope = _regression_channel(ohlc)
    # El piso/techo FUERTE (2+ toques) más cercano, para anclar entrada y stop
    piso_fuerte = next((c for c in pisos if c["touches"] >= 2), None)
    techo_fuerte = next((c for c in techos if c["touches"] >= 2), None)
    stop_basis = ""
    entry_basis = ""

    # Figuras técnicas + Fibonacci (patterns.py) como candidatos NOMBRADOS:
    # el objetivo medido de una figura alineada con el label tiene prioridad de
    # estructura (0); los niveles fib compiten como las MAs (1). El filtro de
    # ventana [0.6, 1.8]·mov_esperado sigue mandando — nada de targets locos.
    pat = data.get("pattern") or {}
    fib = data.get("fib") or {}
    fib_levels = {k: v for k, v in (fib.get("levels") or {}).items() if v}
    fib_ext = {k: v for k, v in (fib.get("ext") or {}).items() if v}
    extra_targets = []
    pat_dir = pat.get("direction")
    if pat.get("target") and pat_dir in ("alcista", "bajista") \
            and (pat_dir == "bajista") == is_bearish:
        extra_targets.append((0, f"Objetivo medido del {(pat.get('name') or 'patron').lower()}",
                              float(pat["target"])))
    for k, v in fib_levels.items():
        extra_targets.append((1, f"Fib {k}% del impulso", float(v)))
    for k, v in fib_ext.items():
        extra_targets.append((1, f"Extension Fib {k}%", float(v)))
    fib_names = {float(v): f"nivel Fib {k}%" for k, v in fib_levels.items()}

    def _entry_desc(anchor, anchors_list, strong, chan, ma_vals, ma_names, kind):
        # kind: "soporte" (bullish) o "resistencia" (bearish)
        if not anchors_list or abs(anchor - anchors_list[0]) > 1e-6:
            side = "bajo" if kind == "soporte" else "sobre"
            return f"banda ~1.5x ATR {side} el precio (sin {kind} cercano)"
        if strong and abs(anchor - strong["level"]) < 1e-6:
            piso_o_techo = "piso" if kind == "soporte" else "techo"
            return f"{piso_o_techo} ${anchor:.2f} ({strong['touches']} toques)"
        if chan is not None and abs(anchor - chan) < 1e-6:
            return f"{'piso' if kind == 'soporte' else 'techo'} del canal de tendencia"
        nm_fib = next((n for v, n in fib_names.items() if abs(v - anchor) < 1e-6), None)
        if nm_fib:
            return f"{nm_fib} como {kind}"
        nm = next((ma_names[k] for k, v in ma_vals.items() if abs(v - anchor) < 1e-6), None)
        return f"{nm} como {kind}" if nm else f"{kind} cercano"

    if is_bearish:
        # Techo por encima como techo de entrada (resistencia horizontal, canal, MA o fib)
        res_above = sorted([v for v in ma_vals.values() if v > price])
        if techo_fuerte:
            res_above = sorted(res_above + [techo_fuerte["level"]])
        if chan_up is not None and chan_up > price:
            res_above = sorted(res_above + [chan_up])
        res_above = sorted(res_above + [v for v in fib_names if v > price])
        entry_high = min(res_above[0], price + 1.5 * atr) if res_above else price + atr
        entry_low = price
        entry_basis = _entry_desc(entry_high, res_above, techo_fuerte, chan_up,
                                  ma_vals, ma_names, "resistencia")

        # Objetivo: pisos (soportes) + MAs + swing + canal + fib/figura
        target, target_basis = _pick_directional_target(
            price, ma_vals, ma_names, swing_h, swing_l, expected_dist,
            is_bearish=True, sr_levels=pisos, channel=(chan_up, chan_lo),
            extra=extra_targets)
        if target_basis is None:
            target_basis = f"Movimiento esperado {expected_pct*100:.1f}% ({emove_basis})"

        # Stop: por ENCIMA del techo fuerte más cercano si existe y está a distancia
        # razonable (la estructura invalida el corto si lo supera); si no, ATR/swing
        if techo_fuerte and (techo_fuerte["level"] - price) <= 3 * atr:
            stop = techo_fuerte["level"] + 0.5 * atr
            stop_basis = f"sobre techo ${techo_fuerte['level']:.2f} ({techo_fuerte['touches']} toques)"
        else:
            stop = max(entry_high + atr, swing_h + 0.5 * atr)
            stop_basis = "ATR sobre zona de entrada / swing high"
        # Tope de riesgo: sin estructura cercana, no alejar el stop mas de 3.5·ATR
        if stop - price > 3.5 * atr:
            stop = price + 3.5 * atr
            stop_basis = "riesgo maximo 3.5x ATR (sin techo cercano)"
        risk = stop - price
        reward = price - target
    else:
        # Piso por debajo como piso de entrada (soporte horizontal, canal, MA o fib)
        sup_below = sorted([v for v in ma_vals.values() if v < price], reverse=True)
        if piso_fuerte:
            sup_below = sorted(sup_below + [piso_fuerte["level"]], reverse=True)
        if chan_lo is not None and chan_lo < price:
            sup_below = sorted(sup_below + [chan_lo], reverse=True)
        sup_below = sorted(sup_below + [v for v in fib_names if v < price], reverse=True)
        entry_low = max(sup_below[0], price - 1.5 * atr) if sup_below else price - atr
        entry_high = price
        entry_basis = _entry_desc(entry_low, sup_below, piso_fuerte, chan_lo,
                                  ma_vals, ma_names, "soporte")

        # Objetivo: techos (resistencias) + MAs + swing + canal + fib/figura
        target, target_basis = _pick_directional_target(
            price, ma_vals, ma_names, swing_h, swing_l, expected_dist,
            is_bearish=False, sr_levels=techos, channel=(chan_up, chan_lo),
            extra=extra_targets)
        if target_basis is None:
            target_basis = f"Movimiento esperado {expected_pct*100:.1f}% ({emove_basis})"

        # Stop: por DEBAJO del piso fuerte más cercano si existe y está a distancia
        # razonable (si el precio pierde el piso, la tesis se invalida); si no, ATR/swing
        if piso_fuerte and (price - piso_fuerte["level"]) <= 3 * atr:
            stop = piso_fuerte["level"] - 0.5 * atr
            stop_basis = f"bajo piso ${piso_fuerte['level']:.2f} ({piso_fuerte['touches']} toques)"
        else:
            stop = min(entry_low - atr, swing_l - 0.5 * atr)
            stop_basis = "ATR bajo zona de entrada / swing low"
        # Tope de riesgo: sin estructura cercana, no alejar el stop mas de 3.5·ATR
        if price - stop > 3.5 * atr:
            stop = price - 3.5 * atr
            stop_basis = "riesgo maximo 3.5x ATR (sin piso cercano)"
        risk = price - stop
        reward = target - price

    rr = round(reward / risk, 2) if risk > 0 else 0.0
    target_pct = reward / price * 100 if price > 0 else 0

    # Horizon estimate: para un movimiento dominado por volatilidad, la distancia
    # crece como ATR·√t (difusión), así que el tiempo esperado para recorrer
    # `distance` es (distance/ATR)² días de trading. Mucho más honesto que el
    # lineal distance/(ATR·k), que daba ~7 días para cualquier objetivo-ATR.
    horizon_weeks = ""
    if atr > 0 and price > 0:
        distance = abs(target - price)
        days_est = min(250.0, (distance / atr) ** 2)
        weeks = max(1, round(days_est / 5))
        if weeks <= 2:
            horizon_weeks = "1-2 semanas"
        elif weeks <= 4:
            horizon_weeks = "2-4 semanas"
        elif weeks <= 8:
            horizon_weeks = "4-8 semanas"
        elif weeks <= 12:
            horizon_weeks = "2-3 meses"
        else:
            m_lo = weeks // 4
            horizon_weeks = f"{m_lo}-{m_lo + 2} meses"

    return {
        "entry_low": round(entry_low, 2),
        "entry_high": round(entry_high, 2),
        "target": round(target, 2),
        "stop_loss": round(stop, 2),
        "atr": round(atr, 2),
        "risk_reward": rr,
        "target_pct": round(target_pct, 1),
        "target_basis": target_basis,
        "stop_basis": stop_basis,
        "entry_basis": entry_basis,
        "horizon_weeks": horizon_weeks,
        "expected_move_pct": round(expected_pct * 100, 1),
    }


def _meets_min_target(data, min_pct=None):
    """True si la oportunidad tiene un objetivo >= umbral mínimo.

    No fuerza ni recorta el objetivo (eso lo estima _compute_price_levels por
    volatilidad + histórico): solo decide si la oportunidad se lista. `min_pct`
    permite un umbral distinto para acciones vs ETFs; si es None usa el de
    acciones. Ante error de cálculo, NO filtra (no ocultar por un bug)."""
    if min_pct is None:
        min_pct = getattr(config, "MIN_OPPORTUNITY_TARGET_PCT", 0.0)
    min_pct = min_pct or 0.0
    if min_pct <= 0:
        return True
    try:
        levels = _compute_price_levels(data)
    except Exception:
        return True
    return (levels.get("target_pct", 0) or 0) >= min_pct


def _generate_rationale(sym, data, levels=None):
    """Build rationale bullet list from existing indicator data."""
    sig = data.get("signal", "HOLD")
    bt = data.get("backtest", {}) or {}
    vals = data.get("values", {}) or {}
    mas = (data.get("chart") or {}).get("mas", {})
    ohlc = (data.get("chart") or {}).get("ohlc", [])
    price = data.get("price", 0)
    parts = []

    # 1. Signal summary (consistent with signal_label)
    label = data.get("signal_label", sig)
    conds = data.get("conditions_met", 0)
    is_bearish = _label_is_bearish(label)
    if sig == "BUY":
        parts.append(f"Señal de {label}: 3/3 indicadores alineados al alza (fuerza {data.get('strength', 0):.1f})")
    elif sig == "SELL":
        parts.append(f"Señal de {label}: 3/3 indicadores alineados a la baja (fuerza {data.get('strength', 0):.1f})")
    else:
        # Estado PRE-señal: decir explicitamente que cumple y que FALTA (con umbral).
        # El sistema completo exige MACD girando + RSI extremo + Koncorde girando;
        # INMINENTE (2/3) y VIRANDO (1/3) son grados de cercania, no señal ejecutable.
        rsi_v = vals.get("rsi")
        rsi_thr = ">70" if is_bearish else "<30"
        missing = []
        if not data.get("macd_ok"):
            missing.append("MACD (histograma girando)")
        if not data.get("rsi_ok"):
            rv_txt = f" — hoy {rsi_v:.0f}" if rsi_v is not None else ""
            missing.append(f"RSI {rsi_thr}{rv_txt}")
        if not data.get("konc_ok"):
            missing.append("Koncorde (marron girando vs media)")
        txt = f"{label} — {conds}/3 condiciones del sistema cumplidas"
        if missing:
            txt += ". FALTA para señal completa: " + " · ".join(missing)
        parts.append(txt)

    # 2. Target justification (from levels)
    if levels:
        tp = levels.get("target_pct", 0)
        tb = levels.get("target_basis", "")
        hz = levels.get("horizon_weeks", "")
        tgt = levels.get("target", 0)
        sign = "-" if is_bearish else "+"
        target_text = f"Objetivo: ${tgt:.2f} ({sign}{abs(tp):.0f}%)"
        if tb:
            target_text += f" — {tb}"
        if hz:
            target_text += f". Horizonte estimado: {hz}"
        parts.append(target_text)
        sb = levels.get("stop_basis", "")
        stp = levels.get("stop_loss")
        if sb and stp:
            parts.append(f"Stop: ${stp:.2f} — {sb}")

    # 2. Indicator details
    md = data.get("macd_detail", "")
    rd = data.get("rsi_detail", "")
    kd = data.get("konc_detail", "")
    if md:
        chk = "✓" if data.get("macd_ok") else "✗"
        parts.append(f"MACD {chk}: {md}")
    if rd:
        chk = "✓" if data.get("rsi_ok") else "✗"
        parts.append(f"RSI {chk}: {rd}")
    if kd:
        chk = "✓" if data.get("konc_ok") else "✗"
        parts.append(f"Koncorde {chk}: {kd}")

    # 2b. Figura tecnica + Fibonacci (patterns.py)
    pat = data.get("pattern")
    if pat and pat.get("text"):
        parts.append("Figura: " + pat["text"]
                     + _fig_frame(pat.get("direction"), is_bearish))
        if pat.get("secondary"):
            parts.append(f"Figura secundaria: {pat['secondary']}")
    fibd = data.get("fib")
    if fibd and fibd.get("text") and fibd.get("relevant", True):
        parts.append(f"Fibonacci: {fibd['text']}")
    for c in (data.get("candles") or [])[:2]:
        t = c["text"]
        if c.get("direction") in ("alcista", "bajista"):
            aligned = (c["direction"] == "bajista") == is_bearish
            t += " (a favor de la tesis)" if aligned else " (CONTRA la tesis — esperar confirmacion)"
        parts.append(f"Vela: {t}")

    # 3. Trend from MAs
    sma200 = mas.get("sma200_val")
    sma50 = mas.get("sma50_val")
    trend = []
    if sma200 and price:
        pct200 = (price - sma200) / sma200 * 100
        trend.append(f"{'sobre' if price > sma200 else 'bajo'} SMA200 ({pct200:+.1f}%)")
    if sma50 and sma200:
        if sma50 > sma200:
            trend.append("golden cross activo")
        else:
            trend.append("death cross activo")
    if trend:
        parts.append("Tendencia: " + ", ".join(trend))

    atr_val = _compute_atr(ohlc) if len(ohlc) >= 15 else None

    # 3b. Confluencia con una media mayor (la misma que suma en _score_stock):
    # si el score la premia, la tesis tiene que decir por que.
    for _m in _major_ma_proximity(mas, price, atr_val)[:1]:
        parts.append(
            f"Media mayor: el precio opera a {_m['dist_atr']:.1f} ATR de su "
            f"{_m['name']} (${_m['level']:,.2f}), que queda como {_m['role']} "
            f"— es la referencia que mas se mira para entrar y suma en el score")

    # 4. Volatility
    if atr_val and price > 0:
        atr_pct = (atr_val / price) * 100
        vlabel = "baja" if atr_pct < 1.5 else ("moderada" if atr_pct < 3.0 else "alta")
        parts.append(f"Volatilidad {vlabel}: ATR ${atr_val:.2f} ({atr_pct:.1f}% del precio)")

    # 5. Institutional flow
    konc = vals.get("koncorde", {})
    azul = konc.get("azul")
    if azul is not None:
        if azul > 5:
            parts.append(f"Flujo institucional: fuerte entrada (azul={azul:.1f})")
        elif azul > 0:
            parts.append(f"Flujo institucional: entrada moderada (azul={azul:.1f})")
        elif azul < -5:
            parts.append(f"Flujo institucional: fuerte salida (azul={azul:.1f})")
        elif azul < 0:
            parts.append(f"Flujo institucional: salida moderada (azul={azul:.1f})")
        else:
            parts.append("Flujo institucional: neutral")

    # 6. Liquidity
    dv = data.get("dollar_vol", 0) or 0
    if dv > 0:
        parts.append(f"Liquidez: ${dv / 1e6:.0f}M volumen diario promedio")

    # 7. Backtest summary — por el LABEL, no por el signal crudo: una VENTA
    # INMINENTE es HOLD y caia en la rama de compra, asi que el racional decia
    # "10 señales de compra, win rate 70%" debajo de una tesis bajista (y de
    # las tarjetas, que sí eligen el lado por el label).
    if not is_bearish:
        cnt = bt.get("buy_count") or 0
        wr = bt.get("buy_win_rate") or 0
        ar = bt.get("buy_avg_return")
        direction = "compra"
    else:
        cnt = bt.get("sell_count") or 0
        wr = bt.get("sell_win_rate") or 0
        ar = bt.get("sell_avg_return")
        direction = "venta"
    bt_text = f"Backtest 5Y: {cnt} señales de {direction}, win rate {wr * 100:.0f}%"
    if ar is not None:
        bt_text += f", retorno promedio {ar:+.1f}%"
    parts.append(bt_text)

    # 8. Fundamentals (from cache)
    fund_entry = fundamentals_cache.get(sym, {})
    fund = fund_entry.get("data", {}) if isinstance(fund_entry, dict) else {}
    if fund:
        fparts = []
        pe = fund.get("trailing_pe")
        if pe is not None:
            pe_label = "baja" if pe < 15 else ("moderada" if pe < 25 else "alta")
            fparts.append(f"P/E {pe:.1f} (valuacion {pe_label})")
        mc = fund.get("market_cap")
        if mc is not None:
            if mc >= 1e12:
                fparts.append(f"Market Cap ${mc/1e12:.1f}T")
            elif mc >= 1e9:
                fparts.append(f"Market Cap ${mc/1e9:.1f}B")
            else:
                fparts.append(f"Market Cap ${mc/1e6:.0f}M")
        dy = fund.get("dividend_yield")
        if dy is not None:
            fparts.append(f"Div Yield {dy:.2f}%")
        beta = fund.get("beta")
        if beta is not None:
            risk = "bajo" if beta < 0.8 else ("moderado" if beta < 1.3 else "alto")
            fparts.append(f"Beta {beta:.2f} (riesgo {risk})")
        if fparts:
            parts.append("Fundamentales: " + ", ".join(fparts))

        # 9. Analyst price targets
        apt = fund.get("analyst_targets")
        if apt and apt.get("mean"):
            upside = ((apt["mean"] - price) / price * 100) if price else 0
            direction = "potencial subida" if upside > 0 else "potencial baja"
            # _fetch_fundamentals SIEMPRE crea low/high (con None si faltan), asi
            # que el default de .get() nunca aplicaba: salia "rango $None — $None"
            lo, hi = apt.get("low"), apt.get("high")
            rango = (f", rango ${lo:.2f} — ${hi:.2f}"
                     if lo is not None and hi is not None else "")
            parts.append(f"Analistas: target promedio ${apt['mean']:.2f} "
                         f"({direction} {abs(upside):.1f}%){rango}")

        # 10. Insider activity (90 days)
        ins = fund.get("insider_trades")
        if ins:
            s = ins["sentiment"]
            emoji = "alcista" if s == "bullish" else ("bajista" if s == "bearish" else "neutral")
            parts.append(f"Insiders (90d): {ins['buys']} compras, {ins['sells']} ventas — sentimiento {emoji}")

        # 11. Earnings proximity
        earn = fund.get("earnings")
        if earn and earn.get("days_until") is not None:
            d = earn["days_until"]
            if d <= 14:
                parts.append(f"ATENCIÓN: Earnings en {d} dias ({earn['next_date']}). Volatilidad esperada alta.")
            elif d <= 30:
                parts.append(f"Earnings proximos: {earn['next_date']} (en {d} dias)")

        # 12. Additional ratios
        rparts = []
        roe = fund.get("roe")
        if roe is not None:
            rparts.append(f"ROE {roe * 100:.1f}%")
        de = fund.get("debt_to_equity")
        if de is not None:
            rparts.append(f"D/E {de:.1f}")
        rg = fund.get("revenue_growth")
        if rg is not None:
            rparts.append(f"Rev Growth {rg * 100:.1f}%")
        pm = fund.get("profit_margin")
        if pm is not None:
            rparts.append(f"Profit Margin {pm * 100:.1f}%")
        if rparts:
            parts.append("Ratios: " + ", ".join(rparts))

    return parts


def _system_status(data, is_bearish):
    """Estado explícito de las 3 condiciones del sistema en la dirección del label.

    Devuelve (cumplidas, faltantes): listas de textos. Cada faltante dice el
    umbral requerido, el valor actual y si se está ACERCANDO (pendiente de la
    última semana de ruedas — 5 barras, acorde al horizonte swing del usuario:
    un drift de una semana, no el ruido de un par de días)."""
    chart = data.get("chart") or {}
    vals = data.get("values", {}) or {}
    rsi_series = chart.get("rsi") or []
    hist_series = (chart.get("macd") or {}).get("hist") or []
    konc_chart = chart.get("koncorde") or {}
    marron_series = konc_chart.get("marron") or []

    def _slope(series):
        pts = [x for x in series[-5:] if x is not None]
        return (pts[-1] - pts[0]) if len(pts) >= 2 else 0.0

    met, missing = [], []

    # --- MACD: histograma del lado correcto Y girando ---
    hist = (vals.get("macd") or {}).get("hist")
    line = (vals.get("macd") or {}).get("macd")
    if data.get("macd_ok"):
        met.append("MACD girando " + ("a la baja" if is_bearish else "al alza"))
    else:
        h_txt = f" (hist {hist:+.2f})" if hist is not None else ""
        if hist is None:
            missing.append("MACD" + h_txt)
        elif is_bearish:
            if hist > 0:
                missing.append(f"MACD positivo{h_txt} pero aun sin girar a la baja")
            elif line is not None and line > 0:
                # El cruce ya paso: la condicion del sistema (hist>0 cayendo)
                # deja de cumplirse justo cuando el giro se completa. Decirlo
                # asi, y no "fuera de zona", que suena a que no paso nada.
                missing.append(f"MACD ya cruzo a la baja{h_txt} — el giro ya ocurrio; "
                               f"la condicion pide hist>0 cayendo")
            else:
                missing.append(f"MACD ya negativo{h_txt} — fuera de zona de venta")
        else:
            if hist < 0:
                missing.append(f"MACD negativo{h_txt} pero aun sin girar al alza")
            elif line is not None and line < 0:
                missing.append(f"MACD ya cruzo al alza{h_txt}, con la linea en "
                               f"{line:.2f} — el giro ya ocurrio; la condicion "
                               f"pide hist<0 girando")
            else:
                missing.append(f"MACD todavia positivo{h_txt} — sin zona de compra")

    # --- RSI: extremo requerido ---
    rsi_v = vals.get("rsi")
    if data.get("rsi_ok"):
        met.append(f"RSI en {'sobrecompra' if is_bearish else 'sobreventa'} ({rsi_v:.0f})" if rsi_v is not None else "RSI en zona")
    else:
        thr = ">70" if is_bearish else "<30"
        if rsi_v is None:
            missing.append(f"RSI {thr}")
        else:
            sl = _slope(rsi_series)
            approaching = (is_bearish and rsi_v > 60 and sl > 0) or ((not is_bearish) and rsi_v < 40 and sl < 0)
            moving = (is_bearish and sl > 0) or ((not is_bearish) and sl < 0)
            if approaching:
                missing.append(f"RSI {rsi_v:.0f} ACERCANDOSE a {thr}")
            elif moving:
                missing.append(f"RSI {rsi_v:.0f} moviendose hacia {thr}, aun lejos")
            else:
                missing.append(f"RSI {rsi_v:.0f} (necesita {thr})")

    # --- Koncorde: marron del lado correcto de la media Y girando ---
    konc = vals.get("koncorde", {}) or {}
    marron, media = konc.get("marron"), konc.get("media")
    if data.get("konc_ok"):
        met.append("Koncorde girando " + ("bajo techo" if is_bearish else "desde piso"))
    else:
        if marron is None or media is None:
            missing.append("Koncorde")
        elif is_bearish:
            if marron > media:
                missing.append("Koncorde sobre la media pero aun sin girar a la baja")
            else:
                missing.append("Koncorde bajo la media — fuera de zona de venta")
        else:
            if marron < media:
                sl = _slope(marron_series)
                if sl > 0:
                    missing.append("Koncorde bajo la media, empezando a girar")
                else:
                    missing.append("Koncorde bajo la media pero aun cayendo")
            else:
                missing.append("Koncorde sobre la media — sin zona de compra")

    return met, missing


def _generate_thesis(sym, data, levels, fund):
    """Generate investment thesis in Spanish, consistent with signal_label."""
    sig = data.get("signal", "HOLD")
    label = data.get("signal_label", sig)
    price = data.get("price", 0)
    strength = data.get("strength", 0) or 0
    conds = data.get("conditions_met", 0)
    mas = (data.get("chart") or {}).get("mas", {})
    vals = data.get("values", {}) or {}
    bt = data.get("backtest", {}) or {}

    lines = []

    # --- Line 1: Signal label + direction (consistent with label) ---
    is_bearish = _label_is_bearish(label)

    if sig == "BUY":
        lines.append(f"{sym} presenta señal de {label} con fuerza {strength:.1f}/5.1 — los 3 indicadores alineados al alza. Señal COMPLETA del sistema MACD+RSI+Koncorde.")
    elif sig == "SELL":
        lines.append(f"{sym} presenta señal de {label} con fuerza {strength:.1f}/5.1 — los 3 indicadores alineados a la baja. Señal COMPLETA del sistema MACD+RSI+Koncorde.")
    else:
        # Estados PRE-señal: la tesis dice exactamente que condiciones del sistema
        # se cumplen, cuales faltan (con umbral y valor actual) y si se acercan.
        met, missing = _system_status(data, is_bearish)
        met_txt = " y ".join(met) if met else "ninguna condicion del sistema"
        miss_txt = "; ".join(missing) if missing else ""
        dir_word = "venta" if is_bearish else "compra"
        if "INMINENTE" in label:
            l1 = f"{sym} en {label} ({conds}/3): ya cumple {met_txt}."
            if miss_txt:
                l1 += f" Para confirmar la señal de {dir_word} del sistema falta: {miss_txt}."
            lines.append(l1)
        elif "VIRANDO" in label:
            l1 = f"{sym} {label.lower()} ({conds}/3): {('cumple ' + met_txt + '.') if met else 'los tecnicos empiezan a girar.'}"
            if miss_txt:
                l1 += f" Aun falta: {miss_txt}."
            l1 += " Estado temprano — no es señal ejecutable."
            lines.append(l1)
        elif "SOBREVENTA" in label or "SOBRECOMPRA" in label:
            zona = "sobreventa" if "SOBREVENTA" in label else "sobrecompra"
            l1 = f"{sym} en zona de {zona} por RSI, pero el sistema no confirma."
            if miss_txt:
                l1 += f" Falta: {miss_txt}."
            lines.append(l1)
        else:
            l1 = f"{sym} NEUTRAL — {conds}/3 condiciones del sistema."
            if miss_txt:
                l1 += f" Estado: {miss_txt}."
            lines.append(l1)

    # --- Line 2: Indicator status (MACD, RSI, Koncorde) ---
    ind_parts = []
    macd_v = vals.get("macd", {})
    rsi_v = vals.get("rsi")
    konc = vals.get("koncorde", {})

    if macd_v:
        hist = macd_v.get("hist")
        if hist is not None:
            macd_ok = data.get("macd_ok", False)
            # El histograma dice MACD vs señal; la ZONA la da la linea respecto
            # de cero. "MACD positivo" con la linea en -29.87 (cruce alcista
            # recien hecho) se leia como sobrecompra con el momentum girando
            # al alza — el mismo error que rompia la etiqueta de señal.
            line = macd_v.get("macd")
            cruce = (line is not None and ((hist > 0 and line < 0) or
                                           (hist < 0 and line > 0)))
            if hist > 0:
                base = (f"MACD cruzado al alza ({hist:+.2f}) con la linea aun "
                        f"bajo cero ({line:.2f})" if cruce
                        else f"MACD positivo ({hist:.2f})")
                ind_parts.append(base + (" pero girando a la baja" if macd_ok else ""))
            else:
                base = (f"MACD cruzado a la baja ({hist:+.2f}) con la linea aun "
                        f"sobre cero ({line:.2f})" if cruce
                        else f"MACD negativo ({hist:.2f})")
                ind_parts.append(base + (" pero recuperando" if macd_ok else ""))

    if rsi_v is not None:
        rsi_ok = data.get("rsi_ok", False)
        if rsi_v < 25:
            ind_parts.append(f"RSI en sobreventa extrema ({rsi_v:.0f})")
        elif rsi_v < 30:
            ind_parts.append(f"RSI en sobreventa ({rsi_v:.0f})")
        elif rsi_v < 40:
            ind_parts.append(f"RSI bajo ({rsi_v:.0f}), cerca de sobreventa")
        elif rsi_v > 80:
            ind_parts.append(f"RSI en sobrecompra extrema ({rsi_v:.0f})")
        elif rsi_v > 70:
            ind_parts.append(f"RSI en sobrecompra ({rsi_v:.0f})")
        elif rsi_v > 60:
            ind_parts.append(f"RSI elevado ({rsi_v:.0f}), cerca de sobrecompra")
        else:
            ind_parts.append(f"RSI neutral ({rsi_v:.0f})")

    marron = konc.get("marron")
    media = konc.get("media")
    azul = konc.get("azul")
    if marron is not None and media is not None:
        konc_ok = data.get("konc_ok", False)
        if marron > media:
            pos_txt = "sobre la media"
            if konc_ok:
                pos_txt += " pero girando a la baja"
        else:
            pos_txt = "bajo la media"
            if konc_ok:
                pos_txt += " pero recuperando"
        ind_parts.append(f"Koncorde {pos_txt} ({marron:.1f} vs {media:.1f})")

    if ind_parts:
        lines.append("Indicadores: " + "; ".join(ind_parts) + ".")

    # --- Line 3: Moving averages position ---
    sma200 = mas.get("sma200_val")
    sma100 = mas.get("sma100_val")
    sma50 = mas.get("sma50_val")
    sma20 = mas.get("sma20_val")
    ma_parts = []
    if sma200 and price:
        pct200 = (price - sma200) / sma200 * 100
        ma_parts.append(f"{'+'if pct200>=0 else ''}{pct200:.0f}% vs SMA200")
    if sma50 and price:
        pct50 = (price - sma50) / sma50 * 100
        ma_parts.append(f"{'+'if pct50>=0 else ''}{pct50:.0f}% vs SMA50")
    if sma20 and price:
        pct20 = (price - sma20) / sma20 * 100
        ma_parts.append(f"{'+'if pct20>=0 else ''}{pct20:.0f}% vs SMA20")
    cross_txt = ""
    if sma50 and sma200:
        if sma50 > sma200:
            cross_txt = " Golden cross activo."
        else:
            cross_txt = " Death cross activo."
    if ma_parts:
        lines.append("Medias móviles: " + ", ".join(ma_parts) + "." + cross_txt)

    # Confluencia con una media mayor: el mismo calculo que suma en
    # `_score_stock` (`_major_ma_proximity`), dicho con palabras. Si el score
    # la premia, la tesis tiene que explicar por que — y de que lado queda la
    # media, que es lo que el usuario necesita para decidir la entrada.
    _near = _major_ma_proximity(mas, price, levels.get("atr") or 0)
    if _near:
        _n0 = _near[0]
        _txt = (f"Confluencia: el precio esta a {_n0['dist_atr']:.1f} ATR de la "
                f"{_n0['name']} (${_n0['level']:,.2f}), que opera como "
                f"{_n0['role']}")
        if len(_near) > 1:
            _txt += (f", con la {_near[1]['name']} (${_near[1]['level']:,.2f}) "
                     f"tambien en zona")
        lines.append(_txt + " — entrar apoyado en una media mayor suma en el score.")

    # --- Line 4: Institutional flow (Koncorde azul) ---
    if azul is not None:
        if azul > 5:
            lines.append(f"Flujo institucional: fuerte entrada (azul={azul:.1f}).")
        elif azul > 0:
            lines.append(f"Flujo institucional: entrada moderada (azul={azul:.1f}).")
        elif azul < -5:
            lines.append(f"Flujo institucional: salida marcada (azul={azul:.1f}) — presion vendedora institucional.")
        elif azul < 0:
            lines.append(f"Flujo institucional: leve salida (azul={azul:.1f}).")

    # --- Line 5: Target (direction consistent with label) ---
    target = levels.get("target", 0)
    target_pct = levels.get("target_pct", 0)
    target_basis = levels.get("target_basis", "")
    horizon = levels.get("horizon_weeks", "")
    atr_val = levels.get("atr", 0)

    if is_bearish:
        dir_word = "baja"
        sign_char = "-"
    else:
        dir_word = "subida"
        sign_char = "+"
    target_line = f"Objetivo en ${target:.2f} ({sign_char}{abs(target_pct):.0f}% de {dir_word})"
    if target_basis:
        target_line += f", basado en {target_basis.lower()}"
    target_line += "."
    if horizon:
        target_line += f" Horizonte estimado: {horizon}."
    lines.append(target_line)

    # --- Line 5b: Figura tecnica + contexto Fibonacci (patterns.py) ---
    pat = data.get("pattern")
    fibd = data.get("fib")
    fig_bits = []
    if pat and pat.get("text"):
        fig_bits.append(pat["text"] + _fig_frame(pat.get("direction"), is_bearish))
    if fibd and fibd.get("text") and fibd.get("relevant", True):
        fig_bits.append("Fibonacci: " + fibd["text"])
    if fig_bits:
        lines.append("Figura tecnica: " + ". ".join(fig_bits) + ".")

    # --- Line 5c: Velas japonesas recientes (timing de entrada de corto).
    # Cada vela se ENCUADRA contra la direccion de la tesis: alineada = afina
    # el timing; en contra = advertencia explicita (no dejar la contradiccion
    # sin explicar) ---
    cnds = data.get("candles") or []
    if cnds:
        bits = []
        for c in cnds[:2]:
            t = c["text"]
            if c.get("direction") in ("alcista", "bajista"):
                aligned = (c["direction"] == "bajista") == is_bearish
                t += (" — a favor de la tesis: afina el timing de entrada" if aligned else
                      " — OJO: va CONTRA la tesis; sugiere esperar confirmacion antes de ejecutar")
            bits.append(t)
        lines.append("Velas (timing corto): " + "; ".join(bits) + ".")

    # --- Line 6 (optional): Fundamental support ---
    if fund:
        fline_parts = []
        apt = fund.get("analyst_targets")
        if apt and apt.get("mean") and price:
            analyst_upside = ((apt["mean"] - price) / price * 100)
            if analyst_upside > 5:
                fline_parts.append(f"Los analistas ven upside de {analyst_upside:.0f}% con target promedio ${apt['mean']:.2f}")
            elif analyst_upside < -5:
                fline_parts.append(f"Los analistas ven downside de {abs(analyst_upside):.0f}%")

        ins = fund.get("insider_trades")
        if ins:
            s = ins.get("sentiment", "neutral")
            if s == "bullish":
                fline_parts.append("insiders comprando recientemente")
            elif s == "bearish":
                fline_parts.append("insider selling reciente es un factor de riesgo")

        earn = fund.get("earnings")
        if earn and earn.get("days_until") is not None:
            d = earn["days_until"]
            if d <= 14:
                fline_parts.append(f"ATENCIÓN: earnings en {d} dias")
            elif d <= 30:
                fline_parts.append(f"earnings proximos en {d} dias")

        if fline_parts:
            fline = fline_parts[0][0].upper() + fline_parts[0][1:]
            if len(fline_parts) > 1:
                fline += ". " + ". ".join(p[0].upper() + p[1:] for p in fline_parts[1:])
            lines.append(fline + ".")

    return " ".join(lines)


def _compute_signal_markers(data, n_bars=90):
    """Scan last n_bars of indicator data for historical BUY/SELL signals.
    Returns list of {time, position, color, shape, text} for LW markers."""
    chart = data.get("chart") or {}
    ohlc = chart.get("ohlc", [])
    macd_hist = (chart.get("macd") or {}).get("hist", [])
    rsi_vals = chart.get("rsi", [])
    konc = chart.get("koncorde") or {}
    marron_vals = konc.get("marron", [])
    media_vals = konc.get("media", [])

    total = len(ohlc)
    if total < 5 or len(macd_hist) < 5 or len(rsi_vals) < 5:
        return []

    start = max(0, total - n_bars)
    markers = []

    for i in range(max(start, 2), total):
        # Need hist, rsi, marron, media at indices i, i-1
        if i >= len(macd_hist) or i - 1 >= len(macd_hist):
            continue
        if i >= len(rsi_vals) or i >= len(marron_vals) or i >= len(media_vals):
            continue
        if i - 1 >= len(marron_vals) or i - 1 >= len(media_vals):
            continue

        h = macd_hist[i]
        h1 = macd_hist[i - 1]
        r = rsi_vals[i]
        m = marron_vals[i]
        m1 = marron_vals[i - 1]
        med = media_vals[i]

        if any(v is None for v in [h, h1, r, m, m1, med]):
            continue

        # BUY signal
        if h < 0 and h > h1 and r < 30 and m < med and m > m1:
            markers.append({
                "time": ohlc[i]["time"],
                "position": "belowBar",
                "color": "#0b7a4b",
                "shape": "arrowUp",
                "text": "BUY",
            })

        # SELL signal
        if h > 0 and h < h1 and r > 70 and m > med and m < m1:
            markers.append({
                "time": ohlc[i]["time"],
                "position": "aboveBar",
                "color": "#c22436",
                "shape": "arrowDown",
                "text": "SELL",
            })

    return markers


def _extract_chart_data(data, n_bars=90):
    """Extract last n_bars of OHLC + MAs for the rec chart."""
    chart = data.get("chart") or {}
    ohlc = chart.get("ohlc", [])
    mas_full = chart.get("mas", {})

    total = len(ohlc)
    ohlc_slice = ohlc[-n_bars:] if total > n_bars else ohlc
    start_idx = total - len(ohlc_slice)

    # Slice MA arrays to align with ohlc_slice
    mas_sliced = {}
    for name in ("sma200", "sma100", "sma50", "sma20", "ema9"):
        arr = mas_full.get(name, [])
        if arr and len(arr) > start_idx:
            mas_sliced[name] = arr[start_idx:]
        else:
            mas_sliced[name] = []

    return ohlc_slice, mas_sliced, start_idx


def compute_top3(cache, min_target_pct=None, universe=None):
    """Compute top N stock recommendations from analysis_cache (N configurable
    via config.TOP_RECOMMENDATIONS; el nombre historico 'top3' se conserva).
    `min_target_pct` permite un piso de objetivo distinto (p.ej. ETFs usan 7%).
    `universe` es la watchlist del ciclo: el ranking recorre EXACTAMENTE los
    mismos simbolos que la tabla (via universe_items) — que cada uno eligiera
    su fuente es como USO llego a ser #1 sin figurar en la tabla."""
    top_n = getattr(config, "TOP_RECOMMENDATIONS", 3)
    vigentes = [(sym, data) for sym, data, _ in universe_items(cache, universe) if data]
    scored = []
    for sym, data in vigentes:
        breakdown = []
        try:
            score = _score_stock(sym, data, min_target_pct, parts=breakdown)
        except Exception as e:
            # Un simbolo que explota NO puede vaciar el ranking entero: el
            # caller del cloud envuelve compute_top3 en un try que devuelve [],
            # asi que una excepcion en UN symbol dejaba Top Recomendaciones en
            # blanco con 99 analisis sanos en el cache. Caso real: un `float()`
            # sobre una expectancy None (simbolo sin trades historicos).
            print(f"[SCORE] {sym}: {e}")
            continue
        if score is not None:
            scored.append((sym, data, score, breakdown))

    scored.sort(key=lambda x: x[2], reverse=True)

    # If fewer than N eligible, relax filter: include best HOLDs with score > 0
    if len(scored) < top_n:
        for sym, data in vigentes:
            if any(s == sym for s, _, _, _ in scored):
                continue  # already scored
            ohlc = (data.get("chart") or {}).get("ohlc", [])
            if len(ohlc) < 20:
                continue
            # El fallback relajado tambien exige un setup coherente (INMINENTE o
            # señal activa) y el objetivo minimo — calidad antes que cantidad:
            # si no hay 5 oportunidades reales, se muestran menos.
            lbl = data.get("signal_label", "") or ""
            if data.get("signal", "HOLD") == "HOLD" and "INMINENTE" not in lbl:
                continue
            if not _meets_min_target(data, min_target_pct):
                continue
            strength = data.get("strength", 0) or 0
            bt = data.get("backtest", {}) or {}
            confidence = bt.get("confidence") or 0 or 0
            # Relaxed score for weak HOLDs: same scale as _score_stock's
            # conviction (25) + robustness (15) components, no edge credit.
            c1 = min(strength / 5.1, 1.0) * 25
            c2 = min(confidence / 100, 1.0) * 15
            # La confluencia con una media mayor tambien va aca: es un hecho
            # ESTRUCTURAL del grafico, no una estimacion de edge, y si cambiara
            # de peso segun que rama armo el Top el mismo setup tendria dos
            # scores distintos sin que cambie nada real.
            _p_px = data.get("price", 0) or 0
            _p_atr = _compute_atr(ohlc) if len(ohlc) >= 15 else None
            _near = _major_ma_proximity((data.get("chart") or {}).get("mas", {}),
                                        _p_px, _p_atr or _p_px * 0.02)
            c3 = 0.0
            if _near:
                c3 = MA_CONFLUENCE_PTS * _near[0]["credit"]
                if len(_near) > 1:
                    c3 += MA_CONFLUENCE_EXTRA_PTS * _near[1]["credit"]
            s = c1 + c2 + c3
            if s > 0:
                # Mismas claves que el desglose completo para que el panel las
                # sepa desplegar. El techo REAL de este score es 46, no 100:
                # decirlo, porque si no un 40 relajado parece comparable con un
                # 40 del ranking completo y no lo es.
                scored.append((sym, data, round(s, 1), [
                    {"lab": "Fuerza de la señal", "pts": round(c1, 1), "max": 25,
                     "why": f"{strength:.1f} de 5.1", "key": "fuerza",
                     "what": "Cuantos indicadores confirman hoy y con que "
                             "intensidad. 3.0 = los tres alineados.",
                     "inputs": [], "caveat": "Es la foto de hoy, sin historia."},
                    {"lab": "Confianza del backtest", "pts": round(c2, 1), "max": 15,
                     "why": f"{confidence:.0f}/100", "key": "conf",
                     "what": "Significancia estadistica del edge historico, "
                             "castigada por el tamaño de la muestra.",
                     "inputs": [], "caveat": "NO es probabilidad de ganar."},
                ] + ([{"lab": "Confluencia con media mayor", "pts": round(c3, 1),
                       "max": MA_CONFLUENCE_PTS + MA_CONFLUENCE_EXTRA_PTS,
                       "key": "ma", "inputs": [],
                       "what": "El precio esta apoyado en la SMA200 o la SMA100.",
                       "caveat": "Es una interaccion con la señal, no una "
                                 "propiedad de la media.",
                       "why": "precio apoyado en " + " y ".join(
                           f"{d['name']} ${d['level']:,.2f} a {d['dist_atr']:.1f} ATR "
                           f"({d['role']})" for d in _near)}] if c3 else []) + [
                    {"lab": "TOTAL", "pts": round(s, 1), "max": 100,
                     "key": "total", "inputs": [],
                     "why": "score relajado: el setup no califica para el ranking "
                            "completo, se puntua conviccion + robustez (+ la "
                            "confluencia con una media mayor si la hay)",
                     "what": "Este simbolo entro al Top por el fallback "
                             "relajado: no califica para el ranking completo, "
                             "asi que no se le midieron edge, profit factor ni "
                             "win rate. Solo puntua conviccion de hoy y "
                             "robustez historica.",
                     "caveat": "El techo real de este score es 46, no 100: no "
                               "es comparable con el de una tarjeta del "
                               "ranking completo."},
                ]))
        scored.sort(key=lambda x: x[2], reverse=True)

    # Fetch fundamentals only for top candidates (not all 100)
    top_syms = [sym for sym, _, _, _ in scored[:top_n + 3]]
    try:
        _refresh_fundamentals_async(top_syms)
    except Exception as e:
        print(f"  Fundamentals fetch error: {e}")

    n_bars = 90
    top3 = []
    for sym, data, score, breakdown in scored[:top_n]:
        levels = _compute_price_levels(data)
        rationale = _generate_rationale(sym, data, levels)
        bt = data.get("backtest", {}) or {}
        sig = data.get("signal", "HOLD")

        # Chart data for recommendation card
        ohlc_slice, mas_sliced, _ = _extract_chart_data(data, n_bars)
        sig_markers = _compute_signal_markers(data, n_bars)

        # Indicator data for MACD/RSI/Koncorde charts
        chart = data.get("chart") or {}
        total = len(chart.get("ohlc", []))
        start = max(0, total - n_bars)

        all_dates = chart.get("dates", [])
        dates_slice = all_dates[start:] if len(all_dates) > start else all_dates

        macd_full = chart.get("macd", {})
        chart_macd = {
            "macd": (macd_full.get("macd") or [])[start:],
            "signal": (macd_full.get("signal") or [])[start:],
            "hist": (macd_full.get("hist") or [])[start:],
        }

        chart_rsi = (chart.get("rsi") or [])[start:]

        konc_full = chart.get("koncorde", {})
        chart_koncorde = {
            "verde": (konc_full.get("verde") or [])[start:],
            "marron": (konc_full.get("marron") or [])[start:],
            "azul": (konc_full.get("azul") or [])[start:],
            "media": (konc_full.get("media") or [])[start:],
        }

        # Fundamentals
        fund_entry = fundamentals_cache.get(sym, {})
        fund = fund_entry.get("data", {}) if isinstance(fund_entry, dict) else {}

        # Generate investment thesis
        thesis = _generate_thesis(sym, data, levels, fund)

        rec = {
            "symbol": sym,
            "signal": sig,
            "signal_label": data.get("signal_label", sig),
            "price": data.get("price", 0),
            "strength": data.get("strength", 0) or 0,
            "conditions_met": data.get("conditions_met", 0) or 0,
            "confidence": bt.get("confidence") or 0 or 0,
            "score": round(score, 1),
            # Desglose de la formula, generado DENTRO de _score_stock para que
            # no se desincronice con el calculo — la UI lo muestra tal cual.
            "score_parts": breakdown,
            "entry_low": levels["entry_low"],
            "entry_high": levels["entry_high"],
            "target": levels["target"],
            "stop_loss": levels["stop_loss"],
            "risk_reward": levels["risk_reward"],
            "atr": levels["atr"],
            "target_pct": levels.get("target_pct", 0),
            "target_basis": levels.get("target_basis", ""),
            "entry_basis": levels.get("entry_basis", ""),
            "stop_basis": levels.get("stop_basis", ""),
            "expected_move_pct": levels.get("expected_move_pct", None),
            "horizon": levels.get("horizon_weeks", ""),
            "thesis": thesis,
            # Cierre confirmado sobre el que corre ESTA recomendacion. El JS
            # muestra un badge solo cuando difiere del cierre de referencia:
            # filtrar en silencio tapa la foto congelada de hoy pero deja
            # invisible la proxima que caiga dentro de la tolerancia.
            "as_of": _analysis_as_of(data),
            "pattern": data.get("pattern"),
            "fib": data.get("fib"),
            "candles": data.get("candles"),
            "win_rate": (bt.get("sell_win_rate", 0) if _label_is_bearish(data.get("signal_label", sig))
                         else bt.get("buy_win_rate", 0)) or 0,
            "avg_return": (bt.get("sell_avg_return") if _label_is_bearish(data.get("signal_label", sig))
                           else bt.get("buy_avg_return")),
            "rationale": rationale,
            "chart_ohlc": ohlc_slice,
            "chart_mas": mas_sliced,
            "chart_markers": sig_markers,
            "chart_dates": dates_slice,
            "chart_macd": chart_macd,
            "chart_rsi": chart_rsi,
            "chart_koncorde": chart_koncorde,
            # Sliceado como todo lo demas: `vals` es indice-paralelo al ohlc.
            "chart_pe": valuation.slice_panel(
                (data.get("chart") or {}).get("pe"), start),
            "fundamentals": fund,
        }
        top3.append(rec)
    return top3


# ══════════════════════════════════════════════════════════════
#  FLASK APP
# ══════════════════════════════════════════════════════════════

flask_app = Flask(__name__)

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vista Análisis - Top 100 Volumen</title>
<script src="https://unpkg.com/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"></script>
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&family=JetBrains+Mono:wght@400;500;600;700&display=swap');
:root{--bg:#f4f4f1;--surface:#ffffff;--card:#fbfbf9;--border:#e3e2dc;--border-subtle:#eeede8;--accent:#2456e6;--accent-glow:#2456e640;--accent-soft:#2456e615;--buy:#0b7a4b;--sell:#c22436;--hold:#b45309;--text:#16181d;--muted:#6d7480;--dim:#9aa0ab;--radius:10px;--radius-lg:14px;--shadow-sm:0 1px 2px rgba(30,33,38,.05);--shadow-md:0 4px 12px rgba(30,33,38,.07);--shadow-lg:0 8px 32px rgba(30,33,38,.10);--glass:rgba(22,24,29,.025);--glass-border:rgba(22,24,29,.07)}
*{margin:0;padding:0;box-sizing:border-box}
html{font-size:14px;-webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale;text-rendering:optimizeLegibility}
body{background:var(--bg);color:var(--text);font-family:'Inter',system-ui,-apple-system,sans-serif;font-size:14px;line-height:1.5;overflow-x:hidden}
::selection{background:var(--accent);color:#fff}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:var(--dim)}

/* === HEADER === */
.header{background:var(--surface);padding:18px 32px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;backdrop-filter:blur(12px)}
.header h1{font-size:17px;color:var(--text);font-weight:800;letter-spacing:-.3px}
.header h1 em{font-style:normal;color:var(--accent);font-weight:800}
.header .sub{color:var(--muted);font-size:12px;text-align:right;font-weight:500}

.tab-loading{display:flex;flex-direction:column;align-items:center;justify-content:center;padding:70px 20px;gap:16px;background:var(--surface);border:1px solid var(--border);border-radius:12px;margin:10px 0;min-height:240px;box-sizing:border-box}
/* Top Recomendaciones colapsable */
.t3-clickable{cursor:pointer;user-select:none}
.t3-clickable:hover{opacity:.85}
.t3-caret{font-size:9px;color:var(--muted);transition:transform .2s;margin-left:2px}
.t3-caret.open{transform:rotate(180deg)}
.t3-count{font-size:10px;color:var(--muted);font-weight:600;letter-spacing:0}
.t3-chips{display:flex;gap:8px;flex-wrap:wrap;margin-left:12px}
.t3-chip{font-size:11px;font-weight:700;font-family:'JetBrains Mono',monospace;padding:3px 10px;border-radius:14px;border:1px solid var(--border);background:var(--surface);color:var(--text);display:inline-flex;gap:6px;align-items:center;text-transform:none;letter-spacing:0}
.t3-chip b{color:var(--accent);font-size:10px}
.t3-chip .obj{font-weight:800}
.tab-loading-spinner{width:36px;height:36px;border:3px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.tab-loading-text{color:var(--muted);font-size:13px;text-align:center;max-width:400px;line-height:1.5}

/* === MARKET PULSE === */
.pulse-bar{display:flex;gap:5px;padding:8px 20px;background:var(--bg);border-bottom:1px solid var(--border);flex-wrap:wrap;align-items:center}
.pulse-chip{display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border-radius:8px;border:1px solid var(--border);background:var(--surface);font-size:11.5px;font-weight:600;color:var(--muted);white-space:nowrap}
.pulse-chip b{color:var(--text);font-weight:700}
.pulse-pct{font-family:'JetBrains Mono',monospace;font-weight:700;font-size:11.5px}
.pulse-up{color:var(--buy)}.pulse-down{color:var(--sell)}
.pulse-dot{width:8px;height:8px;border-radius:50%;display:inline-block;flex:none}
.pulse-note{color:var(--muted);font-weight:500}
.pulse-chip svg{display:block;flex:none}
.pulse-gval{display:block;font-size:15px;font-weight:800;letter-spacing:-.3px;line-height:1}
.pulse-glab{display:block;font-size:9px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted);font-weight:700;line-height:1.4}
@media(max-width:700px){.pulse-bar{padding:8px 12px}}

/* === GRID TABLE === */
.content{padding:0 32px 20px;overflow-x:auto}
.lh-groups,.lh-cols,.stock-row{
  display:grid;
  grid-template-columns:20px 150px 86px 120px 48px 52px 52px 52px 52px 52px 56px 48px 56px 44px 54px 56px 56px 56px 44px 78px 52px 46px 92px 84px;
  gap:4px;align-items:center;
}
.stock-row{padding:9px 14px;min-width:1548px}
/* El fondo blanco de details debe cubrir todo el ancho scrolleable del grid
   (si no, en pantallas angostas las ultimas columnas quedan sobre el gris) */
#stock-list details,#etf-list details{min-width:1548px}
.trend-spark{width:100%;height:20px;display:block}
.tspark-na{color:var(--dim);font-size:10px;text-align:center}
.list-toolbar{padding:10px 14px;min-width:1548px;display:flex;align-items:center;gap:10px}
.ts-input-wrap{position:relative;display:inline-flex;align-items:center}
.ticker-search{background:var(--surface);border:1px solid var(--border);color:var(--text);padding:6px 26px 6px 30px;border-radius:6px;font-size:12px;width:220px;font-family:inherit}
.ticker-search:focus{outline:none;border-color:var(--accent)}
.ticker-search::placeholder{color:var(--dim)}
.ts-input-wrap .ts-icon{position:absolute;left:10px;top:50%;transform:translateY(-50%);color:var(--dim);font-size:12px;pointer-events:none}
.ticker-search-clear{position:absolute;right:4px;top:50%;transform:translateY(-50%);background:none;border:none;color:var(--dim);cursor:pointer;font-size:14px;padding:2px 5px;line-height:1;display:none;border-radius:4px}
.ticker-search-clear:hover{color:var(--text)}
.ticker-search-clear.show{display:block}
.list-toolbar .ts-count{font-size:11px;color:var(--dim);white-space:nowrap}
.list-header{
  background:var(--surface);
  border-bottom:1px solid var(--accent);color:var(--muted);
  position:sticky;top:0;z-index:10;border-radius:8px 8px 0 0;
  padding:0 14px;min-width:1548px;
}
/* Celdas de enriquecimiento (Mercado / Wall Street): dos lineas, mono */
.ext2{display:flex;flex-direction:column;align-items:flex-end;line-height:1.25;font-family:'JetBrains Mono',monospace}
.ext2 b{font-size:11px;font-weight:700}
.ext2 small{font-size:9px;font-weight:700}
.ext2 .wst-rec{font-family:'Inter',system-ui,sans-serif;font-size:9.5px;font-weight:800;letter-spacing:.2px;text-transform:uppercase}
.ext-ins{display:flex;justify-content:flex-end;gap:5px;font-family:'JetBrains Mono',monospace;font-size:10.5px;font-weight:700}
.lh-groups{padding-top:7px;font-size:8.5px;text-transform:uppercase;letter-spacing:1px;font-weight:800;color:var(--dim)}
.lh-groups .lh-g{white-space:nowrap;overflow:hidden}
.lh-groups .sepg{border-left:1px solid var(--border);padding-left:8px}
.lh-cols{padding:4px 0 8px;font-size:10px;text-transform:uppercase;letter-spacing:.6px;font-weight:700}
/* Section separators in header + rows */
.list-header .sep{border-left:1px solid var(--dim);padding-left:8px}
/* Hover de fila */
summary:hover .stock-row{background:rgba(36,86,230,.035)}
/* Ticker con volumen */
.sym-cell{display:flex;flex-direction:column;line-height:1.2;min-width:0}
.sym-cell b{font-weight:800;color:var(--text);font-size:13.5px;letter-spacing:-.3px}
.sym-cell small{font-size:9px;color:var(--dim);font-family:'JetBrains Mono',monospace;font-weight:600}
.sym-cell .sym-name{font-family:'Inter',system-ui,sans-serif;font-size:10px;color:var(--muted);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:142px}
/* Precio con variacion diaria */
.px-cell{display:flex;flex-direction:column;align-items:flex-end;line-height:1.2;font-family:'JetBrains Mono',monospace}
.px-cell b{font-weight:600;color:#3a3f48;font-size:12.5px}
.px-cell small{font-size:9px;font-weight:700}
/* Fuerza: numero + micro-barra */
.str-cell{display:flex;flex-direction:column;align-items:flex-end;gap:3px}
.str-cell b{font-family:'JetBrains Mono',monospace;font-size:11px;font-weight:700}
.str-bar{display:block;width:36px;height:3px;background:var(--border);border-radius:2px;overflow:hidden}
.str-bar u{display:block;height:100%;border-radius:2px}
/* RSI: pildora por zona */
.rsi-pill{padding:2px 6px;border-radius:5px;font-weight:700;justify-self:end;text-align:center;min-width:26px;box-sizing:border-box}
.rsi-os{background:rgba(11,122,75,.14);color:var(--buy)}
.rsi-osl{background:rgba(11,122,75,.07);color:#15803d}
.rsi-ob{background:rgba(194,36,54,.14);color:var(--sell)}
.rsi-obl{background:rgba(194,36,54,.07);color:#b91c30}
.rsi-mid{color:var(--muted)}
/* Punto de condicion cumplida (MACD/Koncorde girando) */
.okdot{display:inline-block;width:4px;height:4px;border-radius:50%;margin-left:3px;vertical-align:2px}
/* Condiciones: 3 puntos */
.cond-dots{display:flex;gap:3px;justify-content:center;align-items:center}
.cond-dot{width:7px;height:7px;border-radius:50%;background:var(--border)}
/* Confianza: numero + micro-barra */
.conf-cell{display:flex;flex-direction:column;align-items:flex-end;gap:3px}
.conf-cell b{font-family:'JetBrains Mono',monospace;font-size:11px;font-weight:700}
.conf-bar{display:block;width:36px;height:3px;background:var(--border);border-radius:2px;overflow:hidden}
.conf-bar u{display:block;height:100%;border-radius:2px}

/* === ACCORDION === */
details{background:var(--surface);border-bottom:1px solid var(--border-subtle);margin:0;transition:all .2s ease}
details:first-child{border-top:1px solid var(--border-subtle)}
details[open]{background:var(--card);border-color:rgba(36,86,230,.15)}
details[open]+details{border-top:1px solid rgba(36,86,230,.15)}
summary{cursor:pointer;list-style:none;transition:background .15s}
summary::-webkit-details-marker{display:none}
summary:hover{background:rgba(36,86,230,.04)}
.arrow{color:var(--dim);font-size:9px;transition:transform .2s ease;text-align:center}
details[open] .arrow{transform:rotate(90deg);color:var(--accent)}

/* === CELLS === */
.sym{font-weight:800;color:var(--text);font-size:14px;letter-spacing:-.3px}
.price{font-family:'JetBrains Mono',monospace;font-weight:600;color:#3a3f48;text-align:right;font-size:13px}
.badge{display:inline-block;padding:3px 6px;border-radius:6px;font-weight:800;font-size:8.5px;text-transform:uppercase;text-align:center;letter-spacing:.2px;white-space:nowrap;min-width:64px;max-width:100%;overflow:hidden;text-overflow:ellipsis;box-sizing:border-box}
.b-buy{background:rgba(11,122,75,.12);color:var(--buy);border:1px solid rgba(11,122,75,.25)}
.b-buy-strong{background:rgba(11,122,75,.18);color:#0b7a4b;border:1px solid rgba(11,122,75,.35);box-shadow:0 0 12px rgba(11,122,75,.15)}
.b-sell{background:rgba(194,36,54,.12);color:var(--sell);border:1px solid rgba(194,36,54,.25)}
.b-sell-strong{background:rgba(194,36,54,.18);color:#c22436;border:1px solid rgba(194,36,54,.35);box-shadow:0 0 12px rgba(194,36,54,.15)}
.b-buy-near{background:rgba(11,122,75,.08);color:#15803d;border:1px solid rgba(11,122,75,.18)}
.b-sell-near{background:rgba(194,36,54,.08);color:#cf3d4e;border:1px solid rgba(194,36,54,.18)}
.b-turning-buy{background:rgba(21,128,61,.06);color:#15803d;border:1px solid rgba(21,128,61,.15)}
.b-turning-sell{background:rgba(207,61,78,.06);color:#cf3d4e;border:1px solid rgba(207,61,78,.15)}
.b-oversold{background:rgba(14,116,144,.06);color:#0e7490;border:1px solid rgba(14,116,144,.15)}
.b-overbought{background:rgba(124,58,237,.06);color:#7c3aed;border:1px solid rgba(124,58,237,.15)}
.b-hold{background:rgba(180,83,9,.1);color:var(--hold);border:1px solid rgba(180,83,9,.22)}
.iv{font-family:'JetBrains Mono',monospace;font-weight:600;font-size:11px;text-align:right}
.v-ok{color:var(--buy)}.v-no{color:var(--sell)}.v-na{color:var(--dim)}.v-warn{color:var(--hold)}
.cond{font-weight:800;text-align:center;font-size:12px}
.cond-3{color:var(--buy)}.cond-2{color:var(--hold)}.cond-1{color:var(--sell)}.cond-0{color:var(--dim)}

/* === DETAIL BODY === */
.detail-body{padding:18px 16px;border-top:1px solid var(--border)}
.cond-line{font-size:13px;display:flex;gap:10px;margin-bottom:6px;font-family:'JetBrains Mono',monospace;align-items:center}
.cond-label{min-width:75px;font-weight:700;font-size:12px}
.bt-line{margin-top:10px;padding:10px 14px;background:var(--glass);border-radius:var(--radius);border:1px solid var(--glass-border);font-size:12px;font-family:'JetBrains Mono',monospace;color:var(--muted)}
.bt-line b{color:#2456e6;font-weight:700}

/* === PERIOD SELECTOR === */
.period-bar{display:flex;gap:2px;margin:10px 0;border-radius:var(--radius);overflow:hidden;border:1px solid var(--border);width:fit-content;padding:3px;background:var(--surface)}
.period-btn{padding:6px 16px;font-size:11px;font-weight:700;font-family:inherit;cursor:pointer;background:transparent;color:var(--muted);border:none;transition:all .15s;letter-spacing:.3px;border-radius:7px}
.period-btn:hover{background:rgba(22,24,29,.05);color:var(--text)}
.period-btn.active{background:var(--accent);color:#fff;box-shadow:0 2px 8px rgba(36,86,230,.3)}

/* === CHARTS === */
.candle-box{width:100%;height:340px;margin:8px 0;border:1px solid var(--border);border-radius:var(--radius);overflow:hidden;background:#ffffff}
.charts-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-top:14px}
.chart-box{background:var(--bg);border:1px solid var(--border);border-radius:var(--radius);padding:12px}
.chart-box h4{font-size:10px;color:var(--muted);text-transform:uppercase;margin-bottom:8px;letter-spacing:.8px;font-weight:700}
.chart-box canvas{width:100%!important;height:150px!important}

/* === MA LEGEND (inside detail) === */
.ma-legend{display:flex;gap:14px;flex-wrap:wrap;margin:8px 0;font-size:12px;font-family:'JetBrains Mono',monospace}
.ma-legend span{display:flex;align-items:center;gap:5px}
.ma-legend .dot{width:8px;height:8px;border-radius:50%;display:inline-block}

/* === FOOTER === */
.footer{padding:12px 32px;background:var(--surface);border-top:1px solid var(--border);color:var(--dim);font-size:12px;display:flex;justify-content:space-between;font-weight:500}

/* === TOP 3 RECOMMENDATIONS — ACCORDION === */
.top3-section{padding:18px 32px;background:var(--bg);border-bottom:1px solid var(--border)}
.top3-title{font-size:13px;font-weight:800;color:#2456e6;text-transform:uppercase;letter-spacing:.8px;margin-bottom:12px;display:flex;align-items:center;gap:8px}
/* Pulso del Mercado (SPY) — tab ETF */
.mp-card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 18px;box-shadow:var(--shadow-sm)}
.mp-price-row{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}
.mp-px{font-size:22px;font-weight:800;letter-spacing:-.5px;color:var(--text)}
.mp-chg{font-size:13px;font-weight:700}
.mp-chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.mp-upd{margin-left:auto;font-size:10px;color:var(--muted);letter-spacing:.3px}
.mp-conds{display:flex;gap:18px;flex-wrap:wrap}
.mp-cond{flex:1 1 260px;min-width:220px}
.mp-cond-h{font-size:11px;font-weight:700;letter-spacing:.4px;color:var(--muted);text-transform:uppercase;margin-bottom:3px}
.mp-cond-h.buy{color:var(--buy)}.mp-cond-h.sell{color:var(--sell)}
.mp-cond-i{font-size:11px;color:var(--dim);line-height:1.5}
.mp-cond-i.ok{color:var(--buy);font-weight:600}
.mp-cond-none{font-size:11px;color:var(--muted);margin-bottom:6px;line-height:1.5}
.mp-chip{display:inline-flex;align-items:center;padding:3px 10px;border-radius:20px;font-size:10.5px;font-weight:800;letter-spacing:.4px;cursor:default;white-space:nowrap}
.mp-chip.buy{background:rgba(11,122,75,.12);color:var(--buy)}
.mp-chip.sell{background:rgba(194,36,54,.10);color:var(--sell)}
.mp-chip.hold{background:rgba(180,83,9,.12);color:var(--hold)}
.mp-chip.ghost{background:rgba(22,24,29,.05);color:var(--muted)}
.mp-chip.buy.ghost{background:rgba(11,122,75,.07);color:var(--buy)}
.mp-chip.sell.ghost{background:rgba(194,36,54,.06);color:var(--sell)}
.mp-body{display:flex;flex-direction:column;gap:7px;margin-bottom:12px}
.mp-row{display:flex;gap:12px;align-items:baseline}
.mp-k{flex:0 0 76px;font-size:10px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.7px}
.mp-v{font-size:12.5px;line-height:1.55;color:var(--text)}
.mp-st{display:inline-block;padding:1px 8px;border-radius:10px;font-size:9.5px;font-weight:800;text-transform:uppercase;letter-spacing:.5px;vertical-align:1px}
.mp-st.buy{background:rgba(11,122,75,.12);color:var(--buy)}
.mp-st.sell{background:rgba(194,36,54,.10);color:var(--sell)}
.mp-st.hold{background:rgba(180,83,9,.12);color:var(--hold)}
.mp-sec{font-size:11.5px;color:var(--muted);margin-top:2px}
.mp-period-bar{display:flex;gap:4px;margin-bottom:8px}
.mp-err{font-size:12px;color:var(--muted);padding:8px 0}
@media(max-width:700px){.mp-k{flex-basis:60px}.mp-upd{margin-left:0;flex-basis:100%;order:9}}
.top3-title::before{content:'';display:inline-block;width:3px;height:16px;background:var(--accent);border-radius:2px}
.top3-empty{color:var(--dim);font-size:12px;font-style:italic;padding:8px 0}
.rec-details{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);margin-bottom:12px;overflow:hidden;transition:all .3s ease}
.rec-details[open]{border-color:rgba(36,86,230,.25);box-shadow:0 4px 24px rgba(36,86,230,.08)}
.rec-details.rec-buy{border-left:3px solid var(--buy)}
.rec-details.rec-sell{border-left:3px solid var(--sell)}
.rec-details.rec-hold{border-left:3px solid var(--hold)}
.rec-details summary{cursor:pointer;padding:16px 20px;display:flex;align-items:center;gap:14px;list-style:none;user-select:none;transition:background .2s}
.rec-details summary:hover{background:rgba(36,86,230,.04)}
.rec-details summary::-webkit-details-marker{display:none}
.rec-details summary::marker{display:none;content:''}
.rec-arrow{font-size:11px;color:var(--muted);transition:transform .2s;flex-shrink:0;width:16px;text-align:center}
.rec-details[open] .rec-arrow{transform:rotate(90deg)}
.rec-rank-badge{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;border-radius:8px;font-weight:900;font-size:14px;background:rgba(36,86,230,.12);color:var(--accent);flex-shrink:0}
.rec-sym{font-size:17px;font-weight:900;color:var(--text);letter-spacing:-.5px}
.rec-stale{font-size:10px;font-weight:800;color:#92400e;background:#fef3c7;border:1px solid #fcd34d;border-radius:4px;padding:1px 5px;margin-left:6px;white-space:nowrap;cursor:help}
.rec-name{font-size:12px;color:var(--muted);font-weight:600;max-width:210px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-left:2px}
@media(max-width:900px){.rec-name{display:none}}
.rec-price{font-family:'JetBrains Mono',monospace;font-size:14px;font-weight:600;color:#3a3f48}
.rec-badge{display:inline-block;padding:3px 12px;border-radius:6px;font-weight:800;font-size:10px;text-transform:uppercase;letter-spacing:.5px}
.rb-buy{background:rgba(11,122,75,.12);color:var(--buy);border:1px solid rgba(11,122,75,.25)}
.rb-sell{background:rgba(194,36,54,.12);color:var(--sell);border:1px solid rgba(194,36,54,.25)}
.rb-hold{background:rgba(180,83,9,.1);color:var(--hold);border:1px solid rgba(180,83,9,.22)}
.rb-buy-near{background:rgba(11,122,75,.08);color:#15803d;border:1px solid rgba(11,122,75,.18)}
.rb-sell-near{background:rgba(194,36,54,.08);color:#cf3d4e;border:1px solid rgba(194,36,54,.18)}
.rec-sum-metrics{display:flex;gap:16px;margin-left:auto;font-size:12px;flex-shrink:0;flex-wrap:wrap}
.rec-sm{display:flex;gap:5px;align-items:center}
.rec-sm .lab{color:var(--muted);font-weight:600}
.rec-sm .val{font-family:'JetBrains Mono',monospace;font-weight:700}
.rec-body{padding:0 22px 22px}
.rec-top-row{display:grid;grid-template-columns:1fr 280px;gap:16px;margin-bottom:16px}
.rec-candle-wrap{border-radius:var(--radius);overflow:hidden;border:1px solid var(--border);background:#ffffff}
.rec-candle-box{width:100%;height:380px}
.rec-candle-legend{display:flex;gap:12px;padding:6px 10px;background:rgba(255,255,255,.75);font-size:10px;flex-wrap:wrap}
.rec-candle-legend span{display:flex;align-items:center;gap:4px;color:var(--muted)}
.rec-candle-legend i{display:inline-block;width:18px;height:2px;border-radius:1px}
.rec-right-panel{display:flex;flex-direction:column;gap:12px}
.rec-metrics{display:grid;grid-template-columns:1fr 1fr;gap:8px 16px}
.rec-m{font-size:13px;display:flex;justify-content:space-between}
.rec-ml{color:var(--muted);font-weight:600}
.rec-mv{font-family:'JetBrains Mono',monospace;font-weight:700}
.rec-levels{background:var(--glass);border:1px solid var(--glass-border);border-radius:var(--radius);padding:14px}
/* Desglose del score: de donde sale cada punto */
.sco{background:var(--glass);border:1px solid var(--glass-border);border-radius:var(--radius);padding:14px;margin-bottom:14px}
.sco-t{font-size:10px;font-weight:700;color:#2456e6;text-transform:uppercase;letter-spacing:.6px;margin-bottom:9px}
.sco-r{display:grid;grid-template-columns:1fr auto;gap:2px 10px;align-items:center;font-size:12px;padding:3px 0 6px}
.sco-r.sco-c{cursor:pointer;border-radius:6px;margin:0 -6px;padding-left:6px;padding-right:6px}
.sco-r.sco-c:hover{background:rgba(36,86,230,.05)}
.sco-hint{font-weight:500;text-transform:none;letter-spacing:0;color:var(--dim);font-size:9px;margin-left:6px}
.sco-ar{display:inline-block;font-style:normal;color:var(--dim);margin-right:5px;transition:transform .12s ease;font-size:9px}
.sco-r.open>.sco-l>.sco-ar{transform:rotate(90deg);color:var(--accent)}
.sco-sep{grid-column:1/-1;font-size:9px;font-weight:700;letter-spacing:.5px;text-transform:uppercase;color:var(--dim);margin:8px 0 4px;border-top:1px dashed var(--glass-border);padding-top:7px}
.sco-sep span{font-weight:500;text-transform:none;letter-spacing:0}
/* Detalle desplegable: oculto por defecto para que el recuadro no crezca */
.sco-d{grid-column:1/-1;display:none;margin:4px 0 8px;padding:10px 11px;background:var(--surface);border:1px solid var(--border-subtle);border-radius:8px;cursor:default}
.sco-r.open>.sco-d{display:block}
.sco-d-s{font-size:11px;line-height:1.5;color:var(--text);margin-bottom:7px}
.sco-d-s b{color:var(--accent);font-weight:700}
.sco-d-h{font-size:9px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;color:var(--muted);margin:9px 0 4px}
.sco-in{display:flex;justify-content:space-between;gap:12px;font-size:11px;padding:2px 0;border-bottom:1px dotted var(--border-subtle)}
.sco-in span{color:var(--muted)}
.sco-in b{color:var(--text);font-variant-numeric:tabular-nums;text-align:right}
.sco-rb{font-size:11px;line-height:1.45;color:var(--muted);padding:2px 0 2px 10px;border-left:2px solid var(--border);margin:3px 0}
.sco-d-w{font-size:11px;line-height:1.45;color:var(--text);margin-top:9px;padding:7px 9px;background:rgba(180,83,9,.07);border-radius:6px}
.sco-d-w b{color:var(--hold);font-weight:700}
.sco-ctx .sco-l{color:var(--dim)}
.sco-l{color:var(--muted);font-weight:600}
.sco-v{font-family:'JetBrains Mono',monospace;font-weight:700;color:var(--text);white-space:nowrap}
.sco-v.neg{color:var(--sell)}
.sco-max{color:var(--dim);font-weight:500}
.sco-bar{grid-column:1/-1;height:3px;margin-top:1px;border-radius:2px;background:rgba(22,24,29,.07);overflow:hidden}
.sco-bar>i{display:block;height:100%;background:var(--accent);border-radius:2px}
.sco-bar.neg>i{background:var(--sell)}
.sco-tot{border-top:1px solid var(--glass-border);margin-top:7px;padding-top:7px}
.sco-tot .sco-l{color:var(--text);font-weight:800;text-transform:uppercase;font-size:11px;letter-spacing:.4px}
.sco-tot .sco-v{color:var(--accent);font-size:15px}
.rec-lt{font-size:10px;font-weight:700;color:#2456e6;text-transform:uppercase;letter-spacing:.6px;margin-bottom:8px}
.rec-lr{display:flex;justify-content:space-between;align-items:center;font-size:13px;padding:4px 0}
.rec-ll{color:var(--muted);font-weight:600}
.rec-lv{font-family:'JetBrains Mono',monospace;font-weight:700}
.lv-entry{color:#2563eb}.lv-target{color:var(--buy)}.lv-stop{color:var(--sell)}.lv-rr{color:var(--accent)}
/* Thesis - prominent summary */
.rec-thesis{background:linear-gradient(135deg,rgba(36,86,230,.06),rgba(36,86,230,.02));border:1px solid rgba(36,86,230,.15);border-radius:var(--radius);padding:18px 20px;margin-bottom:16px;line-height:1.6}
.rec-thesis-title{font-size:11px;font-weight:800;color:#2456e6;text-transform:uppercase;letter-spacing:.8px;margin-bottom:10px}
.rec-thesis-text{font-size:14px;color:var(--text);font-weight:500}
.rec-thesis-meta{display:flex;gap:10px;margin-top:12px;flex-wrap:wrap}
.rec-thesis-horizon{display:inline-block;padding:4px 12px;border-radius:6px;font-size:11px;font-weight:700;background:rgba(36,86,230,.12);color:var(--accent)}
.rec-thesis-target{display:inline-block;padding:4px 12px;border-radius:6px;font-size:11px;font-weight:700;background:rgba(11,122,75,.12);color:var(--buy)}
.rec-sell .rec-thesis-target,.rec-thesis-target.neg{background:rgba(194,36,54,.12);color:var(--sell)}
.rec-thesis-fig{display:inline-block;padding:4px 12px;border-radius:6px;font-size:11px;font-weight:700;background:rgba(124,58,237,.12);color:#7c3aed;cursor:help}
.rec-thesis-vela.vela-up{background:rgba(11,122,75,.12);color:var(--buy)}
.rec-thesis-vela.vela-dn{background:rgba(194,36,54,.12);color:var(--sell)}
/* Research row (below chart) */
.rec-research-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin-bottom:16px}
.rec-research-panel{background:var(--glass);border:1px solid var(--glass-border);border-radius:var(--radius);padding:16px;min-height:80px}
/* Fundamentals in research row */
.rec-fund{background:var(--glass);border:1px solid var(--glass-border);border-radius:var(--radius);padding:16px}
.rec-fund-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:5px 18px}
.rec-fl{font-size:13px;display:flex;justify-content:space-between;padding:2px 0}
.rec-fll{color:var(--muted);font-weight:600}
.rec-flv{font-family:'JetBrains Mono',monospace;font-weight:700;color:var(--text)}
.rec-period-bar{display:flex;gap:2px;margin-bottom:12px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:3px;width:fit-content}
.rec-period-btn{padding:6px 16px;font-size:11px;font-weight:700;font-family:inherit;cursor:pointer;background:transparent;color:var(--muted);border:none;border-radius:7px;transition:all .15s;letter-spacing:.3px}
.rec-period-btn:hover{background:rgba(22,24,29,.05);color:var(--text)}
.rec-period-btn.active{background:var(--accent);color:#fff;box-shadow:0 2px 8px rgba(36,86,230,.3)}
.rec-ind-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:14px}
.rec-ind-wrap{border-radius:var(--radius);overflow:hidden;border:1px solid var(--border);background:var(--card)}
.rec-ind-title{font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;padding:6px 10px;background:var(--glass)}
.rec-ind-canvas{width:100%;height:190px;display:block}
/* ===== Synced chart stack (candle + MACD + RSI + Koncorde) ===== */
.sc-stack{display:flex;flex-direction:column;width:100%;border:1px solid var(--border);border-radius:var(--radius);overflow:hidden;background:var(--card);margin-bottom:14px}
.sc-pane+.sc-pane,.sc-legend+.sc-pane{border-top:1px solid var(--border)}
.sc-pane-hd{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:4px 10px;background:var(--glass);min-height:22px}
.sc-pane-tt{font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;white-space:nowrap}
.sc-ro{font-size:10.5px;color:var(--muted);font-variant-numeric:tabular-nums;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sc-ro .sc-ri{margin-left:9px}
.sc-ro .sc-ri b{font-weight:700}
.sc-pane-body{width:100%;position:relative}
.sc-figtip{position:absolute;z-index:30;pointer-events:none;display:none;max-width:340px;background:#fff;border:1px solid var(--border);border-left:3px solid #7c3aed;border-radius:8px;padding:7px 10px;font-size:11px;line-height:1.45;color:var(--text);box-shadow:0 6px 18px rgba(17,17,17,.12)}
.sc-nodata{display:flex;align-items:center;justify-content:center;min-height:80px;color:var(--muted);font-size:12px;padding:8px;text-align:center}
.sc-legend{display:flex;flex-wrap:wrap;gap:4px 12px;padding:5px 10px;font-size:10px;color:var(--muted);background:var(--card);align-items:center}
.sc-legend span{display:inline-flex;align-items:center;white-space:nowrap}
.sc-legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px}
.sc-info-row{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start;margin-bottom:14px}
/* Layout 2 columnas: gráficos (3/4) a la izquierda, paneles (1/4) a la derecha */
.rec-2col{display:grid;grid-template-columns:minmax(0,3fr) minmax(340px,1fr);gap:16px;align-items:start;margin-bottom:14px}
.rec-2col-left{min-width:0}
.rec-2col-left .sc-stack{margin-bottom:0}
.rec-2col-right{display:flex;flex-direction:column;gap:12px;min-width:0}
.rec-2col-right .rec-research-row{grid-template-columns:1fr;margin-bottom:0}
.rec-2col-right .rec-metrics,.rec-2col-right .rec-levels{margin:0}
/* Métricas como tarjeta consistente con el resto de la columna derecha */
.rec-2col-right .rec-metrics{background:var(--glass);border:1px solid var(--glass-border);border-radius:var(--radius);padding:12px 14px;gap:8px 14px}
/* Fundamentales: en columna angosta, label arriba / valor abajo (evita colisión) */
.rec-2col-right .rec-fund-grid{grid-template-columns:1fr 1fr;gap:9px 16px}
.rec-2col-right .rec-fl{flex-direction:column;align-items:flex-start;gap:1px;padding:0}
.rec-2col-right .rec-fll{font-size:10px;text-transform:uppercase;letter-spacing:.3px;line-height:1.2}
.rec-2col-right .rec-flv{font-size:12.5px}
.rec-why{font-size:10px;color:var(--muted);line-height:1.35;margin:-1px 0 7px;padding-left:1px}
.rec-rat{border-top:1px solid var(--border);padding-top:12px;margin-top:6px}
.rec-rt{font-size:10px;font-weight:700;color:#2456e6;text-transform:uppercase;letter-spacing:.7px;margin-bottom:8px}
.rec-ri{font-size:13px;color:var(--text);padding:4px 0;line-height:1.5}
.rec-ri::before{content:'';display:inline-block;width:4px;height:4px;border-radius:50%;background:var(--accent);margin-right:8px;vertical-align:middle}
.rec-sb{height:4px;border-radius:2px;background:var(--border);margin-top:14px;overflow:hidden}
.rec-sf{height:100%;border-radius:2px;background:linear-gradient(90deg,var(--accent),#4262d9)}

/* Analyst Targets */
.rec-analyst{margin-bottom:8px}
.rec-analyst-bar{height:8px;border-radius:4px;background:var(--border);position:relative;margin:10px 0 6px}
.rec-analyst-fill{position:absolute;top:0;height:100%;border-radius:4px;background:linear-gradient(90deg,var(--sell),var(--hold),var(--buy))}
.rec-analyst-marker{position:absolute;top:-5px;width:4px;height:18px;border-radius:2px;background:#16181d;box-shadow:0 0 6px #16181d55}
.rec-analyst-labels{display:flex;justify-content:space-between;font-size:10px;color:var(--muted);font-family:'JetBrains Mono',monospace}
.rec-upside{font-size:16px;font-weight:900;text-align:center;margin:6px 0 2px}
/* Insider Trades */
.rec-insider-header{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.rec-sent-badge{display:inline-block;padding:3px 10px;border-radius:6px;font-weight:800;font-size:10px;text-transform:uppercase;letter-spacing:.5px}
.sent-bullish{background:#0b7a4b28;color:var(--buy);border:1px solid #0b7a4b50}
.sent-bearish{background:#c2243628;color:var(--sell);border:1px solid #c2243650}
.sent-neutral{background:#b4530922;color:var(--hold);border:1px solid #b4530940}
.rec-ins-summary{display:flex;gap:14px;font-size:12px;margin-bottom:6px;font-weight:600}
.rec-ins-tx{font-size:11px;color:#4b5158;padding:3px 0;border-top:1px solid #00000010;line-height:1.4}
/* Earnings */
.rec-earnings{display:flex;align-items:center;gap:12px}
.rec-earn-badge{display:inline-flex;align-items:center;justify-content:center;min-width:42px;height:42px;border-radius:10px;font-weight:900;font-size:15px;background:#4262d928;color:var(--accent)}
.rec-earn-info{font-size:12px}
.rec-earn-warn{color:var(--sell);font-weight:700}
/* Ratio divider */
.rec-ratio-divider{border:none;border-top:1px solid var(--border);margin:8px 0}
/* List header sorting */
.list-header span[data-col]{cursor:pointer;user-select:none;transition:color .15s}
.list-header span[data-col]:hover{color:var(--text)}
.sort-arrow{font-size:8px;margin-left:2px;opacity:.7}

/* === NAV TABS === */
.nav-tabs{display:flex;gap:0;padding:0 32px;background:var(--surface);border-bottom:1px solid var(--border)}
.nav-tab{padding:12px 24px;font-size:13px;font-weight:700;color:var(--muted);cursor:pointer;border:none;background:none;border-bottom:2px solid transparent;margin-bottom:-1px;transition:all .2s;letter-spacing:.3px;position:relative}
.nav-tab:hover{color:var(--text);background:rgba(22,24,29,.025)}
.nav-tab.active{color:var(--accent);border-bottom-color:var(--accent)}
.tab-content{display:none}.tab-content.active{display:block}

/* === PORTFOLIO SECTION === */
.portfolio-section{padding:18px 32px}
.port-title{font-size:17px;font-weight:800;color:var(--text);margin-bottom:16px;letter-spacing:-.3px}
.port-title em{font-style:normal;color:var(--accent)}

/* Summary cards */
.port-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:20px}
.port-card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px 18px;transition:border-color .2s}
.port-card:hover{border-color:rgba(36,86,230,.2)}
.port-card-label{font-size:10px;text-transform:uppercase;letter-spacing:.7px;color:var(--muted);margin-bottom:6px;font-weight:600}
.port-card-value{font-size:22px;font-weight:800;letter-spacing:-.5px}
.port-card-sub{font-size:12px;color:var(--muted);margin-top:3px}

/* Alerts / Calls-to-action */
.port-alerts{margin-bottom:24px;display:flex;flex-direction:column;gap:10px}
.port-alerts:empty{display:none}
.port-alert{display:flex;align-items:center;gap:16px;padding:16px 20px;border-radius:var(--radius-lg);font-size:13px;border-left:4px solid;background:var(--card)}
.port-alert-cta{display:flex;flex-direction:column;flex:1;gap:3px}
.port-alert-head{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.port-alert-action-badge{font-size:11px;font-weight:800;padding:4px 12px;border-radius:6px;letter-spacing:.6px;text-transform:uppercase}
.port-alert-symbol{font-size:17px;font-weight:800;color:var(--text);letter-spacing:-.3px}
.port-alert-price{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}
.port-alert-reason{font-size:13px;color:var(--muted);line-height:1.6}
.port-alert-danger{background:rgba(194,36,54,.04);border-color:#c22436}
.port-alert-danger .port-alert-action-badge{background:#c22436;color:#fff}
.port-alert-warning{background:rgba(180,83,9,.04);border-color:#b45309}
.port-alert-warning .port-alert-action-badge{background:#b45309;color:#fff}
.port-alert-success{background:rgba(11,122,75,.04);border-color:#0b7a4b}
.port-alert-success .port-alert-action-badge{background:#0b7a4b;color:#fff}
.port-alert-info{background:rgba(36,86,230,.04);border-color:#2456e6}
.port-alert-info .port-alert-action-badge{background:#2456e6;color:#fff}
.port-alert-jump{background:transparent;border:1px solid var(--border);color:var(--text);font-size:11px;font-weight:700;padding:7px 14px;border-radius:8px;cursor:pointer;letter-spacing:.4px;text-transform:uppercase;transition:all .2s}
.port-alert-jump:hover{background:var(--accent);border-color:var(--accent);color:#fff}
.port-alerts-empty{color:var(--muted);font-size:13px;padding:14px 18px;background:var(--card);border:1px dashed var(--border);border-radius:var(--radius);text-align:center}

/* Metricas agregadas de cartera (fila informativa) */
.port-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-bottom:24px}
.port-metrics:empty{display:none}
.port-metric{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);padding:10px 14px;display:flex;flex-direction:column;gap:2px}
.port-metric-lab{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;font-weight:700}
.port-metric-val{font-size:17px;font-weight:800;color:var(--text);font-variant-numeric:tabular-nums;letter-spacing:-.3px}
.port-metric-sub{font-size:10px;color:var(--muted);margin-top:1px}
.port-metric-val.pos{color:#0b7a4b}
.port-metric-val.neg{color:#c22436}
.port-metric-val.warn{color:#b45309}
.port-metric-signals{display:flex;gap:6px;margin-top:3px}
.port-metric-sig{font-size:11px;font-weight:800;padding:2px 8px;border-radius:5px;letter-spacing:.4px}
.port-metric-sig.buy{background:#0b7a4b20;color:#0b7a4b}
.port-metric-sig.sell{background:#c2243620;color:#c22436}
.port-metric-sig.hold{background:#b4530920;color:#b45309}

/* Verdict dashboard grid */
.port-verdicts{margin-bottom:28px}
.port-verdicts-title{font-size:14px;font-weight:700;color:var(--text);margin-bottom:12px;letter-spacing:-.2px}
.port-verdicts-grid{display:flex;flex-wrap:wrap;gap:8px}
/* Indice de posiciones: chips para ELEGIR cual abrir, no una segunda ficha */
.port-idx-chip{display:inline-flex;align-items:center;gap:8px;background:var(--surface);border:1px solid var(--border);border-left:4px solid var(--border);border-radius:var(--radius);padding:7px 12px;cursor:pointer;font-family:inherit;transition:all .15s ease}
.port-idx-chip:hover{border-color:rgba(36,86,230,.35);box-shadow:var(--shadow-sm);transform:translateY(-1px)}
.port-idx-chip.v-sell{border-left-color:#c22436}
.port-idx-chip.v-add{border-left-color:#0b7a4b}
.port-idx-chip.v-hold{border-left-color:#2456e6}
.port-idx-chip.v-reduce{border-left-color:#b45309}
.pi-sym{font-weight:700;font-size:13px;color:var(--text);letter-spacing:-.2px}
.pi-pnl{font-size:12px;font-weight:600;font-variant-numeric:tabular-nums}
.pi-act{font-size:10px;font-weight:700;letter-spacing:.3px;padding:2px 6px;border-radius:4px;background:var(--glass);color:var(--muted)}
.pi-act.v-none,.rec-rank-badge.v-none{color:var(--muted);background:var(--glass)}
.pi-act.v-sell{color:#c22436}.pi-act.v-add{color:#0b7a4b}.pi-act.v-reduce{color:#b45309}.pi-act.v-hold{color:#2456e6}
.pi-dot{width:7px;height:7px;border-radius:50%;display:inline-block}
.pi-urg{font-size:12px;color:#b45309}

/* Deep per-position analysis (accordions estilo Top 3 Pick) */
/* Ficha de posicion: datos duros, tesis de entrada, condiciones y factores */
.pfacts{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}
.pf{display:flex;flex-direction:column;gap:2px;background:var(--card);border:1px solid var(--border-subtle);border-radius:8px;padding:7px 11px;min-width:92px}
.pf-l{font-size:9px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;color:var(--muted)}
.pf-v{font-size:13px;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums}
.pth-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
.pth-col{background:var(--card);border:1px solid var(--border-subtle);border-radius:8px;padding:10px 12px}
.pth-col-h{font-size:9px;font-weight:700;letter-spacing:.5px;color:var(--muted);margin-bottom:6px}
.pth-col-sub{font-weight:500;letter-spacing:0;color:var(--dim);text-transform:none}
.pth-lab{font-size:12px;font-weight:700;margin-bottom:6px}
.pth-row{display:flex;justify-content:space-between;gap:10px;font-size:11px;color:var(--muted);padding:1px 0}
.pth-row b{color:var(--text);font-variant-numeric:tabular-nums;font-weight:600}
.pth-fig{margin-top:6px;padding-top:6px;border-top:1px solid var(--border-subtle);font-size:10px;color:var(--muted);line-height:1.35}
.pth-na{font-size:11px;color:var(--dim);font-style:italic}
.pth-mile{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-subtle)}
.pth-mile-h{font-size:9px;font-weight:700;letter-spacing:.5px;color:var(--muted);margin-bottom:6px;text-transform:uppercase}
.pth-mi{display:flex;align-items:baseline;gap:8px;font-size:11px;padding:2px 0}
.pth-mi-d{color:var(--dim);font-variant-numeric:tabular-nums;min-width:74px}
.pth-mi-b{width:6px;height:6px;border-radius:50%;flex-shrink:0;align-self:center}
.pth-mi-t{color:var(--text);line-height:1.4}
.pth-conds{margin-top:10px;display:flex;flex-direction:column;gap:3px}
.pth-cond{display:flex;align-items:baseline;gap:8px;font-size:11px}
.pth-cond-s{font-weight:700;width:12px;flex-shrink:0}
.pth-cond-s.ok{color:var(--buy)}.pth-cond-s.no{color:var(--dim)}
.pth-cond-n{font-weight:600;color:var(--text);min-width:64px}
.pth-cond-d{color:var(--muted);line-height:1.35}
.vfacts{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-subtle)}
.vf-title{font-size:9px;font-weight:700;letter-spacing:.5px;color:var(--muted);text-transform:uppercase;margin-bottom:8px}
.vf-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.vf-h{font-size:9px;font-weight:700;letter-spacing:.4px;margin-bottom:4px}
.vf-r{display:grid;grid-template-columns:1fr 52px 22px;align-items:center;gap:6px;font-size:10px;padding:1px 0}
.vf-n{color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.vf-bar{height:4px;background:var(--glass);border-radius:2px;overflow:hidden}
.vf-bar i{display:block;height:100%;border-radius:2px}
.vf-w{text-align:right;color:var(--muted);font-variant-numeric:tabular-nums}
.pth-grid.pth-solo{grid-template-columns:1fr}
@media(max-width:700px){.pth-grid,.vf-grid{grid-template-columns:1fr}}
.port-analysis{margin-top:12px}
.port-analysis-title{font-size:14px;font-weight:700;color:var(--text);margin-bottom:12px;letter-spacing:-.2px}
.port-analysis-list-empty{font-size:13px;color:var(--muted);padding:24px;text-align:center;background:var(--card);border:1px dashed var(--border);border-radius:var(--radius)}
.port-pending-hint{font-size:11px;font-weight:600;color:var(--muted);text-transform:none;letter-spacing:0;margin-left:8px}
.port-pending-badge{background:rgba(180,83,9,.14);color:#b45309;border:1px solid rgba(180,83,9,.3)}

/* Holdings table */
.port-holdings{margin-bottom:24px}
.port-h-title{font-size:14px;font-weight:700;color:var(--text);margin-bottom:10px}
.port-table{width:100%;border-collapse:collapse;font-size:13px}
.port-table th{text-align:left;padding:10px 12px;color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.6px;border-bottom:1px solid var(--border);background:var(--surface);position:sticky;top:0;font-weight:700}
.port-table td{padding:9px 12px;border-bottom:1px solid rgba(30,39,54,.5)}
.port-table tr:hover{background:rgba(22,24,29,.025)}
.port-table .sym-col{font-weight:700;color:var(--text)}
.port-table .num-col{text-align:right;font-variant-numeric:tabular-nums}
.port-etf-badge{font-size:9px;padding:1px 5px;border-radius:4px;background:#4262d925;color:#2456e6;margin-left:4px;font-weight:600}
.port-signal-badge{font-size:9px;padding:1px 6px;border-radius:4px;font-weight:700}
.port-signal-buy{background:#0b7a4b20;color:#0b7a4b}
.port-signal-sell{background:#c2243620;color:#c22436}
.port-signal-hold{background:#b4530920;color:#b45309}

/* Expandable row (chart per asset) */
.port-row-main{cursor:pointer;transition:background .15s}
.port-row-main:hover{background:rgba(22,24,29,.04)}
.port-row-main.expanded{background:rgba(36,86,230,.08)}
.port-expand-arrow{display:inline-block;width:12px;color:var(--muted);font-size:10px;margin-right:4px;transition:transform .2s}
.port-row-main.expanded .port-expand-arrow{transform:rotate(90deg);color:var(--accent)}
.port-row-chart td{padding:0!important;border-bottom:1px solid var(--border-subtle);background:var(--surface)}
.port-chart-wrap{padding:14px 18px;display:flex;flex-direction:column;gap:10px}
.port-chart-top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}
.port-chart-periods{display:flex;gap:4px}
.port-chart-period-btn{background:var(--card);color:var(--muted);border:1px solid var(--border);padding:4px 10px;border-radius:6px;font-size:10px;font-weight:600;cursor:pointer;letter-spacing:.5px;transition:all .15s}
.port-chart-period-btn:hover{color:var(--text);border-color:var(--accent)}
.port-chart-period-btn.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.port-chart-levels{display:flex;gap:14px;font-size:11px;flex-wrap:wrap}
.port-chart-level{display:flex;align-items:center;gap:4px}
.port-chart-level-dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.port-chart-container{height:300px;background:var(--card);border-radius:var(--radius);border:1px solid var(--border)}
.port-chart-loading{color:var(--muted);font-size:12px;text-align:center;padding:40px}
.port-chart-err{color:#c22436;font-size:12px;text-align:center;padding:20px}
.port-sltp-inline{font-size:10px;color:var(--muted);display:block;margin-top:2px}
.port-sltp-sl{color:#c22436}
.port-sltp-tp{color:#0b7a4b}

/* Composition charts */
.port-comp-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:24px}
.port-comp-card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px}
.port-comp-title{font-size:12px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:12px}
.port-bar{display:flex;height:28px;border-radius:6px;overflow:hidden;margin-bottom:8px}
.port-bar-seg{display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:700;color:#fff;min-width:30px;transition:width .3s}
.port-sector-row{display:flex;align-items:center;margin-bottom:5px;font-size:12px}
.port-sector-bar{height:6px;border-radius:3px;margin-right:8px;min-width:4px;transition:width .3s}
.port-sector-label{flex:1;color:var(--muted)}
.port-sector-pct{font-weight:700;font-variant-numeric:tabular-nums;min-width:45px;text-align:right}

/* History chart */
.port-history{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px;margin-bottom:24px}
.port-hist-title{font-size:12px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:12px}
.port-hist-chart{height:280px}

/* Concentration */
.port-conc-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:10px}
.port-conc-item{text-align:center;padding:10px;background:var(--surface);border-radius:var(--radius)}
.port-conc-val{font-size:18px;font-weight:800;color:var(--accent)}
.port-conc-lab{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;margin-top:3px}

/* Patterns */
.port-patterns{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px;margin-bottom:24px}
.port-pat-title{font-size:12px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:12px}
.port-pat-summary{font-size:14px;color:var(--text);line-height:1.6;margin-bottom:14px}
.port-pat-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.port-pat-card{background:var(--surface);border-radius:var(--radius);padding:12px 16px}
.port-pat-label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;margin-bottom:5px}
.port-pat-stat{font-size:15px;font-weight:700}

/* Drawdowns */
.port-dd-table{width:100%;border-collapse:collapse;font-size:11px;margin-top:8px}
.port-dd-table th{text-align:left;padding:6px 8px;color:var(--muted);font-size:9px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.port-dd-table td{padding:5px 8px;border-bottom:1px solid var(--border-subtle)}

/* === PORTFOLIO SUB-TABS === */
.port-subtabs{display:flex;gap:0;margin-bottom:20px;border-bottom:1px solid var(--border);flex-wrap:wrap}
.port-subtab{padding:10px 18px;font-size:11px;font-weight:700;color:var(--muted);cursor:pointer;border:none;background:none;border-bottom:2px solid transparent;margin-bottom:-1px;transition:all .2s;letter-spacing:.4px;text-transform:uppercase}
.port-subtab:hover{color:var(--text);background:rgba(22,24,29,.025)}
.port-subtab.active{color:var(--accent);border-bottom-color:var(--accent)}
.port-subcontent{display:none}.port-subcontent.active{display:block}

/* Benchmark */
.bench-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:20px}
.bench-card{background:var(--surface);border-radius:var(--radius);padding:12px 16px;text-align:center}
.bench-card-label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;margin-bottom:5px;font-weight:600}
.bench-card-value{font-size:20px;font-weight:800}
.bench-chart{height:300px;background:var(--card);border-radius:var(--radius);border:1px solid var(--border)}

/* News */
.news-list{max-height:500px;overflow-y:auto}
.news-item{padding:10px 14px;border-bottom:1px solid var(--border-subtle);display:flex;gap:10px;align-items:flex-start}
.news-item:hover{background:rgba(22,24,29,.025)}
.news-sym{font-size:11px;font-weight:700;color:var(--accent);min-width:50px;flex-shrink:0}
.news-title{font-size:12px;color:var(--text);flex:1}
.news-title a{color:var(--text);text-decoration:none}.news-title a:hover{color:var(--accent)}
.news-meta{font-size:10px;color:var(--muted);margin-top:2px}
.news-earn{background:#c2243615;border:1px solid #c2243630;border-radius:8px;padding:10px 14px;margin-bottom:14px;font-size:12px;color:#cf3d4e}

/* Returns heatmap */
.ret-heatmap{display:grid;grid-template-columns:repeat(auto-fill,minmax(28px,1fr));gap:2px;margin-bottom:16px}
.ret-cell{width:100%;aspect-ratio:1;border-radius:3px;display:flex;align-items:center;justify-content:center;font-size:8px;font-weight:600;color:var(--text);cursor:default}
.ret-month-table{width:100%;border-collapse:collapse;font-size:12px;margin-bottom:16px}
.ret-month-table th{text-align:left;padding:6px 10px;color:var(--muted);font-size:10px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.ret-month-table td{padding:5px 10px;border-bottom:1px solid var(--border-subtle)}
.ret-stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:20px}
.ret-stat{background:var(--surface);border-radius:var(--radius);padding:12px 16px;text-align:center}
.ret-stat-val{font-size:18px;font-weight:800}
.ret-stat-lab{font-size:10px;color:var(--muted);text-transform:uppercase;margin-top:3px;letter-spacing:.4px}

/* Correlation */
.corr-table-wrap{overflow-x:auto;margin-bottom:16px}
.corr-table{border-collapse:collapse;font-size:11px}
.corr-table th{padding:6px 8px;color:var(--muted);font-size:10px;text-transform:uppercase;background:var(--surface);position:sticky;top:0}
.corr-table td{padding:5px 8px;text-align:center;font-weight:600;min-width:50px}
.corr-score{background:var(--surface);border-radius:8px;padding:12px 16px;margin-bottom:16px;display:flex;align-items:center;gap:16px}
.corr-score-val{font-size:28px;font-weight:900}

/* Rebalancing */
.rebal-alloc{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:20px}
.rebal-card{background:var(--surface);border-radius:var(--radius);padding:16px}
.rebal-bar-wrap{height:8px;border-radius:4px;background:var(--border);margin:10px 0;position:relative;overflow:visible}
.rebal-bar-actual{height:100%;border-radius:4px;transition:width .3s}
.rebal-bar-target{position:absolute;top:-3px;width:2px;height:14px;background:#16181d;border-radius:1px}
.rebal-sug{background:rgba(36,86,230,.06);border:1px solid rgba(36,86,230,.15);border-radius:var(--radius);padding:12px 16px;margin-bottom:10px;font-size:13px;color:#2456e6}

/* Trades Analysis */
.trades-stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:20px}
.trades-stat{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px;text-align:center;transition:border-color .2s}
.trades-stat:hover{border-color:rgba(36,86,230,.2)}
.trades-stat-val{font-size:22px;font-weight:700;margin-bottom:3px}
.trades-stat-lab{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.trades-equity-chart{height:320px;margin-bottom:12px}
.trades-table{width:100%;border-collapse:collapse;font-size:11px}
.trades-table th{text-align:left;padding:6px 10px;font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;border-bottom:1px solid var(--border)}
.trades-table td{padding:6px 10px;border-bottom:1px solid var(--border-subtle)}
.trades-table tr:hover{background:rgba(22,24,29,.025)}
.trades-win{color:#0b7a4b}
.trades-loss{color:#c22436}
.trades-neutral{color:var(--muted)}
.trades-badge{display:inline-block;padding:2px 8px;border-radius:4px;font-size:10px;font-weight:700}
.trades-badge-win{background:#0b7a4b20;color:#0b7a4b}
.trades-badge-loss{background:#c2243620;color:#c22436}
.trades-badge-neutral{background:#6d748020;color:#6d7480}
.trades-pnl-bar{height:6px;border-radius:3px;margin-top:2px}
.trades-note{margin-top:4px}
.trades-note textarea{width:100%;background:var(--surface);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 10px;font-size:11px;resize:vertical;min-height:28px;font-family:inherit}
.trades-note textarea:focus{outline:none;border-color:var(--accent)}

/* Journal */
.journal-list{max-height:500px;overflow-y:auto}
.journal-item{padding:10px 14px;border-bottom:1px solid var(--border-subtle);font-size:12px}
.journal-item:hover{background:rgba(22,24,29,.025)}
.journal-header{display:flex;align-items:center;gap:10px;margin-bottom:4px}
.journal-sym{font-weight:700;color:var(--text);min-width:50px}
.journal-side-buy{color:#0b7a4b;font-weight:700;font-size:10px}
.journal-side-sell{color:#c22436;font-weight:700;font-size:10px}
.journal-note{margin-top:6px}
.journal-note textarea{width:100%;background:var(--surface);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 10px;font-size:11px;resize:vertical;min-height:32px;font-family:inherit}
.journal-note textarea:focus{outline:none;border-color:var(--accent)}
.journal-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin-bottom:16px}

/* VaR */
.var-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:20px}
.var-card{background:var(--surface);border-radius:var(--radius-lg);padding:16px;text-align:center}
.var-value{font-size:24px;font-weight:900}
.var-label{font-size:10px;color:var(--muted);text-transform:uppercase;margin-top:5px;letter-spacing:.5px}
.var-desc{font-size:12px;color:var(--muted);margin-top:8px}
.stress-table{width:100%;border-collapse:collapse;font-size:12px}
.stress-table th{text-align:left;padding:8px 10px;color:var(--muted);font-size:10px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.stress-table td{padding:7px 10px;border-bottom:1px solid var(--border-subtle)}

/* Telegram */
.tg-config{background:var(--surface);border-radius:var(--radius-lg);padding:18px;margin-bottom:20px}
.tg-input{width:100%;background:var(--card);border:1px solid var(--border);border-radius:8px;color:var(--text);padding:10px 14px;font-size:13px;margin-bottom:10px;font-family:inherit;transition:border-color .2s}
.tg-input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(36,86,230,.1)}
.tg-btn{padding:10px 20px;border:none;border-radius:8px;font-size:13px;font-weight:700;cursor:pointer;transition:all .2s}
.tg-btn-primary{background:var(--accent);color:#fff}.tg-btn-primary:hover{opacity:.9;box-shadow:0 2px 8px rgba(36,86,230,.3)}
.tg-btn-secondary{background:var(--border);color:var(--text)}.tg-btn-secondary:hover{background:var(--muted)}
.tg-status{font-size:13px;margin-top:10px;padding:10px 14px;border-radius:8px}

/* === RESPONSIVE === */
@media(max-width:1100px){.charts-grid{grid-template-columns:1fr}.content{padding:0 12px 12px}.rec-top-row{grid-template-columns:1fr}.rec-2col{grid-template-columns:1fr}.rec-ind-grid{grid-template-columns:1fr}.rec-research-row{grid-template-columns:1fr}.rec-fund-grid{grid-template-columns:1fr 1fr}.port-comp-grid{grid-template-columns:1fr}.port-conc-grid{grid-template-columns:repeat(2,1fr)}.var-grid{grid-template-columns:1fr}.rebal-alloc{grid-template-columns:1fr}}
/* === TECHNICAL OBSERVATIONS (inline in table) === */
.obs-row{display:flex;gap:8px;padding:3px 14px 5px 32px;flex-wrap:wrap;align-items:center}
.obs-tag{display:inline-flex;align-items:center;gap:4px;padding:3px 10px;border-radius:5px;font-size:9px;font-weight:700;letter-spacing:.4px;border:1px solid;flex-shrink:0}
.obs-text{font-size:11px;color:var(--muted);line-height:1.4}
.obs-spark{width:60px;height:18px;vertical-align:middle;border-radius:3px}

@media(max-width:700px){.header{flex-direction:column;gap:4px}.header .sub{text-align:left}.top3-section{padding:12px}.rec-sum-metrics{display:none}.portfolio-section{padding:12px}.port-summary{grid-template-columns:1fr 1fr}.port-pat-grid{grid-template-columns:1fr}.nav-tabs{padding:0 12px}.nav-tab{padding:8px 14px;font-size:12px}}

/* === OPTIONS LAB === */
.olab-summary{padding:18px 22px;background:linear-gradient(135deg,rgba(36,86,230,.06),rgba(36,86,230,.06));border:1px solid rgba(36,86,230,.15);border-radius:var(--radius-lg);margin:14px 22px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.olab-summary-icon{font-size:28px;width:52px;height:52px;display:flex;align-items:center;justify-content:center;border-radius:var(--radius);background:rgba(36,86,230,.1)}
.olab-summary-text{flex:1;min-width:200px}
.olab-summary-text h3{margin:0 0 6px;font-size:16px;color:var(--text)}
.olab-summary-text p{margin:0;font-size:13px;color:var(--muted);line-height:1.6}
.olab-section{margin:14px 22px}
.olab-section-title{font-size:15px;font-weight:800;color:var(--text);margin-bottom:14px;letter-spacing:.3px;display:flex;align-items:center;gap:10px}
.olab-section-title .olab-badge{font-size:10px;padding:3px 10px;border-radius:5px;font-weight:700}

/* IV Cards */
.olab-iv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.olab-iv-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px 16px;transition:border-color .2s}
.olab-iv-card:hover{border-color:rgba(36,86,230,.2)}
.olab-iv-card .label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:5px;font-weight:600}
.olab-iv-card .value{font-size:22px;font-weight:800;color:var(--text);font-variant-numeric:tabular-nums}
.olab-iv-card .sub{font-size:11px;color:var(--muted);margin-top:3px}

/* IV Opportunity alert */
.olab-iv-alert{background:rgba(180,83,9,.08);border:1px solid rgba(180,83,9,.25);border-radius:8px;padding:12px 16px;margin-bottom:10px;font-size:12px;color:var(--text);line-height:1.5}
.olab-iv-alert strong{color:#b45309}

/* Strategy cards */
.olab-strat-list{display:flex;flex-direction:column;gap:12px}
.olab-strat-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);overflow:hidden;transition:all .2s ease}
.olab-strat-card:hover{border-color:rgba(36,86,230,.25)}
.olab-strat-header{padding:16px 18px;display:flex;align-items:center;gap:14px;cursor:pointer}
.olab-strat-rank{width:34px;height:34px;border-radius:8px;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:15px;flex-shrink:0}
.olab-strat-rank.gold{background:linear-gradient(135deg,#b45309,#d97706);color:#fff}
.olab-strat-rank.silver{background:linear-gradient(135deg,#6d7480,#64748b);color:#fff}
.olab-strat-rank.bronze{background:linear-gradient(135deg,#d97706,#92400e);color:#fff}
.olab-strat-rank.normal{background:var(--border);color:var(--text)}
.olab-strat-info{flex:1;min-width:0}
.olab-strat-name{font-size:15px;font-weight:800;color:var(--text)}
.olab-strat-name-es{font-size:12px;color:var(--muted);margin-top:2px}
.olab-strat-desc{font-size:12px;color:var(--muted);margin-top:4px;line-height:1.5}
.olab-strat-metrics{display:flex;gap:18px;flex-wrap:wrap;align-items:center}
.olab-strat-metric{text-align:center}
.olab-strat-metric .val{font-size:17px;font-weight:800;font-variant-numeric:tabular-nums}
.olab-strat-metric .lbl{font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
.olab-strat-score{width:50px;height:50px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:16px;flex-shrink:0}
.olab-strat-expand{font-size:18px;color:var(--muted);flex-shrink:0;transition:transform .2s}
.olab-strat-card.open .olab-strat-expand{transform:rotate(180deg)}
.olab-strat-body{display:none;padding:0 18px 18px;border-top:1px solid var(--border)}
.olab-strat-card.open .olab-strat-body{display:block}

/* Calibracion del modelo */

/* Strategy detail grid */
.olab-detail-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:14px}
@media(max-width:900px){.olab-detail-grid{grid-template-columns:1fr}}
.olab-payoff-chart{background:var(--bg);border-radius:8px;border:1px solid var(--border);padding:12px;min-height:200px}
.olab-payoff-canvas{width:100%;height:200px}
.olab-greeks-table{width:100%;border-collapse:collapse;font-size:12px}
.olab-greeks-table th{text-align:left;padding:6px 10px;color:var(--muted);font-size:10px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.olab-greeks-table td{padding:6px 10px;border-bottom:1px solid var(--border-subtle);font-variant-numeric:tabular-nums}
.olab-legs-table{width:100%;border-collapse:collapse;font-size:11px;margin-top:10px}
.olab-legs-table th{text-align:left;padding:5px 8px;color:var(--muted);font-size:9px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.olab-legs-table td{padding:5px 8px;border-bottom:1px solid var(--border-subtle)}

/* Backtest section */
.olab-bt-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.olab-bt-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:12px 14px;text-align:center;transition:border-color .2s}
.olab-bt-card:hover{border-color:rgba(36,86,230,.2)}
.olab-bt-card .days{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:7px;font-weight:600}
.olab-bt-card .ret{font-size:20px;font-weight:800;font-variant-numeric:tabular-nums}
.olab-bt-card .wr{font-size:12px;margin-top:3px}
.olab-bt-card .range{font-size:11px;color:var(--muted);margin-top:5px}
.olab-bt-hist{margin-top:10px;height:44px;display:flex;align-items:flex-end;gap:1px}
.olab-bt-bar{flex:1;border-radius:1px 1px 0 0;min-width:2px}
.olab-bt-context{font-size:13px;color:var(--muted);line-height:1.6;padding:12px 0}

/* Bias tags */
.olab-bias{display:inline-block;padding:2px 8px;border-radius:4px;font-size:10px;font-weight:700;letter-spacing:.3px}
.olab-bias.bullish{background:rgba(11,122,75,.15);color:#0b7a4b;border:1px solid rgba(11,122,75,.3)}
.olab-bias.bearish{background:rgba(194,36,54,.15);color:#c22436;border:1px solid rgba(194,36,54,.3)}
.olab-bias.neutral{background:rgba(36,86,230,.15);color:#4262d9;border:1px solid rgba(36,86,230,.3)}

/* Stock forecast */
.olab-forecast-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px}
.olab-forecast-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:14px 16px}
.olab-forecast-card.target{border-left:3px solid #0b7a4b}
.olab-fc-label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;font-weight:600;margin-bottom:6px}
.olab-fc-value{font-size:22px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.2}
.olab-fc-sub{font-size:11px;color:var(--muted);margin-top:4px}
.olab-fc-basis{font-size:10px;color:var(--muted);margin-top:4px;font-style:italic}
.olab-forecast-bar-wrap{margin:12px 0 4px;padding:0 4px}
.olab-forecast-bar{position:relative;height:28px;background:var(--border);border-radius:14px;overflow:visible}
.olab-fb-zone{position:absolute;top:0;height:100%;border-radius:14px}
.olab-fb-zone.entry{background:rgba(36,86,230,.12);border:1px dashed rgba(36,86,230,.35)}
.olab-fb-marker{position:absolute;top:-6px;transform:translateX(-50%);text-align:center}
.olab-fb-marker .dot{width:10px;height:10px;border-radius:50%;margin:0 auto 3px;border:2px solid #fff}
.olab-fb-marker .lbl{font-size:8px;font-weight:700;white-space:nowrap}
.olab-fb-marker.stop .dot{background:#c22436}
.olab-fb-marker.stop .lbl{color:#c22436}
.olab-fb-marker.current .dot{background:#2456e6}
.olab-fb-marker.current .lbl{color:#2456e6}
.olab-fb-marker.target .dot{background:#0b7a4b}
.olab-fb-marker.target .lbl{color:#0b7a4b}

/* Multi-symbol cards */
.olab-multi-card{background:var(--surface);border:1px solid var(--border);border-radius:10px;margin-bottom:16px;overflow:hidden}
.olab-multi-header{padding:14px 16px;display:flex;align-items:center;gap:12px;cursor:pointer;border-bottom:1px solid var(--border)}
.olab-multi-header h3{margin:0;font-size:15px;font-weight:800;color:var(--text)}
.olab-multi-header .signal-tag{margin-left:auto}
.olab-multi-body{padding:16px;display:none}
.olab-multi-card.open .olab-multi-body{display:block}

/* === TRADES HISTORY === */
.th-section{padding:18px 32px}
.th-title{font-size:17px;font-weight:800;color:var(--text);margin-bottom:16px;letter-spacing:-.3px}
.th-title em{font-style:normal;color:var(--accent)}
.th-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:20px}
.th-card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:14px 16px}
.th-card .label{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-bottom:4px;font-weight:600}
.th-card .value{font-size:22px;font-weight:800;color:var(--text);font-variant-numeric:tabular-nums}
.th-card .sub{font-size:11px;color:var(--muted);margin-top:3px}
.th-filters{display:flex;gap:8px;margin-bottom:18px;flex-wrap:wrap}
.th-filter-btn{padding:7px 16px;font-size:11px;font-weight:700;color:var(--muted);cursor:pointer;border:1px solid var(--border);background:var(--surface);border-radius:6px;transition:all .2s;letter-spacing:.3px;text-transform:uppercase}
.th-filter-btn:hover{color:var(--text);border-color:var(--accent)}
.th-filter-btn.active{color:var(--accent);border-color:var(--accent);background:rgba(36,86,230,.08)}
.th-list{display:flex;flex-direction:column;gap:10px}
.th-trade{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);overflow:hidden;transition:all .2s}
.th-trade:hover{border-color:rgba(36,86,230,.2)}
.th-trade-header{padding:14px 18px;display:flex;align-items:center;gap:14px;cursor:pointer}
.th-trade-sym{font-size:16px;font-weight:900;color:var(--text);min-width:60px}
.th-trade-name{font-size:11px;color:var(--muted);font-weight:600;max-width:190px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.olab-name{font-size:11px;color:var(--muted);font-weight:600;max-width:200px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:inline-block;vertical-align:middle}
@media(max-width:900px){.th-trade-name,.olab-name{display:none}}
.th-trade-badge{padding:3px 10px;border-radius:5px;font-size:10px;font-weight:700;letter-spacing:.3px}
.th-trade-badge.win{background:rgba(11,122,75,.15);color:#0b7a4b;border:1px solid rgba(11,122,75,.3)}
.th-trade-badge.loss{background:rgba(194,36,54,.15);color:#c22436;border:1px solid rgba(194,36,54,.3)}
.th-trade-badge.stk{background:rgba(36,86,230,.12);color:var(--accent);border:1px solid rgba(36,86,230,.25)}
.th-trade-badge.etf{background:rgba(6,148,162,.12);color:#0694a2;border:1px solid rgba(6,148,162,.25)}
.th-trade-badge.opt{background:rgba(180,83,9,.12);color:#b45309;border:1px solid rgba(180,83,9,.25)}
.th-trade-badge.spread{background:rgba(124,58,237,.12);color:#7c3aed;border:1px solid rgba(124,58,237,.25)}
.th-trade-badge.estimated{background:rgba(180,83,9,.12);color:#b45309;border:1px solid rgba(180,83,9,.25);font-size:9px}
.th-trade-badge.be{background:rgba(100,116,139,.12);color:#64748b;border:1px solid rgba(100,116,139,.3)}
.th-open{margin-top:18px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:14px 18px}
.th-open h4{margin:0 0 4px;font-size:12px;font-weight:800;letter-spacing:.4px;text-transform:uppercase;color:var(--accent)}
.th-open p{margin:0 0 10px;font-size:12px;color:var(--muted)}
.th-open table{width:100%;border-collapse:collapse;font-size:12px}
.th-open td{padding:5px 8px;border-bottom:1px solid var(--border)}
.th-open tr:last-child td{border-bottom:none}
.th-trade-badge.short{background:rgba(194,36,54,.10);color:#c22436;border:1px solid rgba(194,36,54,.25);font-size:9px}
.th-trade-badge.credito{background:rgba(124,58,237,.10);color:#7c3aed;border:1px solid rgba(124,58,237,.25);font-size:9px}
.th-trade-dates{font-size:12px;color:var(--muted);flex:1;min-width:0}
.th-trade-metrics{display:flex;gap:18px;align-items:center}
.th-trade-metric{text-align:right}
.th-trade-metric .val{font-size:15px;font-weight:800;font-variant-numeric:tabular-nums}
.th-trade-metric .lbl{font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
.th-trade-expand{font-size:18px;color:var(--muted);flex-shrink:0;transition:transform .2s}
.th-trade.open .th-trade-expand{transform:rotate(180deg)}
.th-trade-body{display:none;padding:0 18px 18px;border-top:1px solid var(--border)}
.th-trade.open .th-trade-body{display:block}
.th-detail-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:14px}
@media(max-width:900px){.th-detail-grid{grid-template-columns:1fr}}
.th-detail-section{margin-bottom:14px}
.th-detail-title{font-size:12px;font-weight:800;color:var(--accent);text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px;display:flex;align-items:center;gap:6px}
.th-detail-text{font-size:13px;color:#4b5158;line-height:1.7}
.th-fills-table{width:100%;border-collapse:collapse;font-size:11px;margin-top:6px}
.th-fills-table th{text-align:left;padding:5px 8px;color:var(--muted);font-size:9px;text-transform:uppercase;border-bottom:1px solid var(--border)}
.th-fills-table td{padding:5px 8px;border-bottom:1px solid var(--border-subtle);font-variant-numeric:tabular-nums}
.th-chart-container{background:var(--bg);border-radius:8px;border:1px solid var(--border);min-height:300px;margin-bottom:12px}
.th-chart-row{display:grid;grid-template-columns:1fr;gap:8px}
.th-ind-charts{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px}
.th-ind-chart{background:var(--bg);border-radius:6px;border:1px solid var(--border);padding:6px;min-height:140px}
.th-ind-chart canvas{width:100%!important;height:130px!important}
.th-context-box{background:rgba(36,86,230,.04);border:1px solid rgba(36,86,230,.12);border-radius:8px;padding:12px 16px;margin-top:8px}
.th-context-box .th-ctx-label{font-size:10px;color:var(--accent);text-transform:uppercase;letter-spacing:.5px;font-weight:700;margin-bottom:4px}
.th-context-box .th-ctx-text{font-size:12px;color:var(--muted);line-height:1.6}
.th-lessons-box{background:rgba(180,83,9,.04);border:1px solid rgba(180,83,9,.12);border-radius:8px;padding:12px 16px;margin-top:8px}
.th-lessons-box .th-les-label{font-size:10px;color:#b45309;text-transform:uppercase;letter-spacing:.5px;font-weight:700;margin-bottom:4px}
.th-lessons-box .th-les-text{font-size:12px;color:var(--muted);line-height:1.6}
.th-trade-pnl-bar{height:4px;border-radius:2px;margin-top:6px;background:var(--border)}
.th-trade-pnl-fill{height:100%;border-radius:2px}
@media(max-width:700px){.th-section{padding:12px}.th-summary{grid-template-columns:1fr 1fr}.th-trade-metrics{gap:10px}.th-ind-charts{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="header">
  <h1><em>VISTA</em> ANÁLISIS &mdash; TOP 100 VOLUMEN</h1>
  <div class="sub">Esc&aacute;ner &middot; Se&ntilde;ales &middot; Cartera &middot; Opciones &nbsp;&bull;&nbsp; <span id="port-info"></span></div>
</div>
<div class="pulse-bar" id="pulse-bar" style="display:none"></div>
<div class="nav-tabs">
  <button class="nav-tab active" onclick="switchTab('scanner')">Scanner</button>
  <button class="nav-tab" onclick="switchTab('etf')">ETF Scanner</button>
  <button class="nav-tab" onclick="switchTab('portfolio')">Mi Cartera</button>
  <button class="nav-tab" onclick="switchTab('optionslab')">Options Lab</button>
  <button class="nav-tab" onclick="switchTab('trades')">Trades Históricos</button>
</div>

<!-- TAB: SCANNER -->
<div id="tab-scanner" class="tab-content active">
<div id="top3-section" class="top3-section" style="display:none"></div>
<div class="content">
  <div class="list-toolbar" id="stock-search-wrap" style="display:none">
    <div class="ts-input-wrap">
      <span class="ts-icon">&#128269;</span>
      <input type="text" class="ticker-search" id="stock-search" placeholder="Buscar ticker o compania..." oninput="filterStockList(this.value)">
      <button class="ticker-search-clear" id="stock-search-clear" onclick="document.getElementById('stock-search').value='';filterStockList('')" title="Limpiar">&times;</button>
    </div>
    <span class="ts-count" id="stock-search-count"></span>
  </div>
  <div class="list-header" id="list-header" style="display:none">
    <div class="lh-groups">
      <span class="lh-g" style="grid-column:span 5">Activo</span>
      <span class="lh-g sepg" style="grid-column:span 5">Precio vs media movil</span>
      <span class="lh-g sepg" style="grid-column:span 4">Momentum</span>
      <span class="lh-g sepg" style="grid-column:span 3">Backtest 5A</span>
      <span class="lh-g sepg" style="grid-column:span 2">Mercado</span>
      <span class="lh-g sepg" style="grid-column:span 3">Wall Street</span>
      <span class="lh-g sepg" style="grid-column:span 2">Tend.</span>
    </div>
    <div class="lh-cols">
    <span></span><span data-col="sym" title="Simbolo · debajo, volumen promedio en dolares (20d)" onclick="sortListBy('sym')">Ticker</span><span data-col="price" style="text-align:right" title="Ultimo precio · debajo, variacion vs cierre anterior" onclick="sortListBy('price')">Precio</span>
    <span data-col="signal" title="Etiqueta de señal segun MACD + RSI + Koncorde" onclick="sortListBy('signal')">Señal</span><span data-col="strength" style="text-align:right" title="Fuerza de la señal (0-5.1): indicadores que confirman + bonus por intensidad" onclick="sortListBy('strength')">Fuerza</span>
    <span class="sep" data-col="sma200" style="text-align:right" title="Distancia del precio a la SMA de 200 ruedas" onclick="sortListBy('sma200')">MA200</span><span data-col="sma100" style="text-align:right" title="Distancia del precio a la SMA de 100 ruedas" onclick="sortListBy('sma100')">MA100</span>
    <span data-col="sma50" style="text-align:right" title="Distancia del precio a la SMA de 50 ruedas" onclick="sortListBy('sma50')">MA50</span><span data-col="sma20" style="text-align:right" title="Distancia del precio a la SMA de 20 ruedas" onclick="sortListBy('sma20')">MA20</span>
    <span data-col="ema9" style="text-align:right" title="Distancia del precio a la EMA de 9 ruedas" onclick="sortListBy('ema9')">EMA9</span>
    <span class="sep" data-col="macd" style="text-align:right" title="Histograma MACD (12,26,9) · punto = condicion de giro cumplida" onclick="sortListBy('macd')">MACD</span><span data-col="rsi" style="text-align:right" title="RSI 14 · verde <30 sobreventa, rojo >70 sobrecompra" onclick="sortListBy('rsi')">RSI</span>
    <span data-col="konc" style="text-align:right" title="Koncorde marron (manos fuertes) · punto = giro vs media cumplido" onclick="sortListBy('konc')">Konc.</span><span data-col="cond" style="text-align:center" title="Condiciones alineadas de 3 (MACD, RSI, Koncorde)" onclick="sortListBy('cond')">Cond</span>
    <span class="sep" data-col="conf" style="text-align:right" title="Confianza calibrada del backtest 5A (0-100): significancia del edge x muestra" onclick="sortListBy('conf')">Conf</span>
    <span data-col="buy_ret" style="text-align:right" title="Retorno promedio por señal de COMPRA (backtest 5A, neto de costes)" onclick="sortListBy('buy_ret')">Ret.C</span><span data-col="sell_ret" style="text-align:right" title="Retorno promedio por señal de VENTA (backtest 5A, neto de costes)" onclick="sortListBy('sell_ret')">Ret.V</span>
    <span class="sep" data-col="beta" style="text-align:right" title="Beta propio (12 meses, retornos diarios vs SPY): cuanto amplifica los movimientos del mercado. 1 = se mueve igual que el SPY, 2 = el doble, 0.5 = la mitad, negativo = inverso. Debajo: fuerza relativa 30d (retorno del activo menos el del SPY, en puntos)" onclick="sortListBy('beta')">Beta/RS</span>
    <span data-col="rvol" style="text-align:right" title="Volumen relativo: volumen de la ultima rueda vs su promedio de 20 ruedas (el dia en curso se proyecta por la fraccion de sesion transcurrida). 1x = normal, >1.5x = actividad inusual, >2.5x = movimiento con conviccion" onclick="sortListBy('rvol')">RVOL</span>
    <span class="sep" data-col="analyst" style="text-align:right" title="Consenso de analistas de Wall Street: recomendacion promedio (escala 1 = compra fuerte a 5 = venta). Debajo: % de distancia al precio objetivo medio del consenso. Ordena por ese upside" onclick="sortListBy('analyst')">Analistas</span>
    <span data-col="insiders" style="text-align:right" title="Transacciones de directivos de la empresa reportadas a la SEC (ultimos 90 dias): compras vs ventas. Compras con plata propia = confianza; las ventas pueden ser por diversificacion o impuestos" onclick="sortListBy('insiders')">Insiders</span>
    <span data-col="short_int" style="text-align:right" title="Interes corto: % del float vendido en corto. >15% = apuesta bajista fuerte del mercado... y combustible para un short squeeze si aparece señal de compra" onclick="sortListBy('short_int')">Short</span>
    <span class="sep" data-col="trend" style="text-align:center" title="Tendencia de precio, ultimos 30 dias (ordena por % de cambio)" onclick="sortListBy('trend')">30D</span>
    <span data-col="trend1y" style="text-align:center" title="Tendencia de precio, ultimos 12 meses (ordena por % de cambio). Es el contexto de fondo del 30D: distingue un rebote dentro de una caida larga de una suba sostenida" onclick="sortListBy('trend1y')">1A</span>
    </div>
  </div>
  <div id="stock-list"><div id="scanner-loading" class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando acciones... los datos se cargan incrementalmente.</div></div></div>
</div>
</div>

<!-- TAB: ETF SCANNER -->
<div id="tab-etf" class="tab-content">
<div id="market-pulse-section" class="top3-section" style="display:none"></div>
<div id="etf-top3-section" class="top3-section" style="display:none"></div>
<div class="content">
  <div class="list-toolbar" id="etf-search-wrap" style="display:none">
    <div class="ts-input-wrap">
      <span class="ts-icon">&#128269;</span>
      <input type="text" class="ticker-search" id="etf-search" placeholder="Buscar ticker o nombre..." oninput="filterEtfList(this.value)">
      <button class="ticker-search-clear" id="etf-search-clear" onclick="document.getElementById('etf-search').value='';filterEtfList('')" title="Limpiar">&times;</button>
    </div>
    <span class="ts-count" id="etf-search-count"></span>
  </div>
  <div class="list-header" id="etf-list-header" style="display:none">
    <div class="lh-groups">
      <span class="lh-g" style="grid-column:span 5">Activo</span>
      <span class="lh-g sepg" style="grid-column:span 5">Precio vs media movil</span>
      <span class="lh-g sepg" style="grid-column:span 4">Momentum</span>
      <span class="lh-g sepg" style="grid-column:span 3">Backtest 5A</span>
      <span class="lh-g sepg" style="grid-column:span 2">Mercado</span>
      <span class="lh-g sepg" style="grid-column:span 3">Wall Street</span>
      <span class="lh-g sepg" style="grid-column:span 2">Tend.</span>
    </div>
    <div class="lh-cols">
    <span></span><span data-col="sym" title="Simbolo · debajo, volumen promedio en dolares (20d)" onclick="sortEtfListBy('sym')">Ticker</span><span data-col="price" style="text-align:right" title="Ultimo precio · debajo, variacion vs cierre anterior" onclick="sortEtfListBy('price')">Precio</span>
    <span data-col="signal" title="Etiqueta de señal segun MACD + RSI + Koncorde" onclick="sortEtfListBy('signal')">Señal</span><span data-col="strength" style="text-align:right" title="Fuerza de la señal (0-5.1): indicadores que confirman + bonus por intensidad" onclick="sortEtfListBy('strength')">Fuerza</span>
    <span class="sep" data-col="sma200" style="text-align:right" title="Distancia del precio a la SMA de 200 ruedas" onclick="sortEtfListBy('sma200')">MA200</span><span data-col="sma100" style="text-align:right" title="Distancia del precio a la SMA de 100 ruedas" onclick="sortEtfListBy('sma100')">MA100</span>
    <span data-col="sma50" style="text-align:right" title="Distancia del precio a la SMA de 50 ruedas" onclick="sortEtfListBy('sma50')">MA50</span><span data-col="sma20" style="text-align:right" title="Distancia del precio a la SMA de 20 ruedas" onclick="sortEtfListBy('sma20')">MA20</span>
    <span data-col="ema9" style="text-align:right" title="Distancia del precio a la EMA de 9 ruedas" onclick="sortEtfListBy('ema9')">EMA9</span>
    <span class="sep" data-col="macd" style="text-align:right" title="Histograma MACD (12,26,9) · punto = condicion de giro cumplida" onclick="sortEtfListBy('macd')">MACD</span><span data-col="rsi" style="text-align:right" title="RSI 14 · verde <30 sobreventa, rojo >70 sobrecompra" onclick="sortEtfListBy('rsi')">RSI</span>
    <span data-col="konc" style="text-align:right" title="Koncorde marron (manos fuertes) · punto = giro vs media cumplido" onclick="sortEtfListBy('konc')">Konc.</span><span data-col="cond" style="text-align:center" title="Condiciones alineadas de 3 (MACD, RSI, Koncorde)" onclick="sortEtfListBy('cond')">Cond</span>
    <span class="sep" data-col="conf" style="text-align:right" title="Confianza calibrada del backtest 5A (0-100): significancia del edge x muestra" onclick="sortEtfListBy('conf')">Conf</span>
    <span data-col="buy_ret" style="text-align:right" title="Retorno promedio por señal de COMPRA (backtest 5A, neto de costes)" onclick="sortEtfListBy('buy_ret')">Ret.C</span><span data-col="sell_ret" style="text-align:right" title="Retorno promedio por señal de VENTA (backtest 5A, neto de costes)" onclick="sortEtfListBy('sell_ret')">Ret.V</span>
    <span class="sep" data-col="beta" style="text-align:right" title="Beta propio (12 meses, retornos diarios vs SPY): cuanto amplifica los movimientos del mercado. 1 = igual que el SPY, ~3 = apalancado x3, negativo = inverso. Clave en ETFs apalancados e inversos. Debajo: fuerza relativa 30d vs SPY" onclick="sortEtfListBy('beta')">Beta/RS</span>
    <span data-col="rvol" style="text-align:right" title="Volumen relativo: volumen de la ultima rueda vs su promedio de 20 ruedas (el dia en curso se proyecta por la fraccion de sesion transcurrida). 1x = normal, >1.5x = actividad inusual, >2.5x = movimiento con conviccion" onclick="sortEtfListBy('rvol')">RVOL</span>
    <span class="sep" data-col="analyst" style="text-align:right" title="Consenso de analistas de Wall Street (los ETFs no suelen tener cobertura y muestran ---)" onclick="sortEtfListBy('analyst')">Analistas</span>
    <span data-col="insiders" style="text-align:right" title="Transacciones de directivos (no aplica a ETFs: muestran ---)" onclick="sortEtfListBy('insiders')">Insiders</span>
    <span data-col="short_int" style="text-align:right" title="Interes corto: % del float vendido en corto (en ETFs suele no reportarse)" onclick="sortEtfListBy('short_int')">Short</span>
    <span class="sep" data-col="trend" style="text-align:center" title="Tendencia de precio, ultimos 30 dias (ordena por % de cambio)" onclick="sortEtfListBy('trend')">30D</span>
    <span data-col="trend1y" style="text-align:center" title="Tendencia de precio, ultimos 12 meses (ordena por % de cambio). Es el contexto de fondo del 30D: distingue un rebote dentro de una caida larga de una suba sostenida" onclick="sortEtfListBy('trend1y')">1A</span>
    </div>
  </div>
  <div id="etf-list"><div id="etf-loading" class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando ETFs... los datos se cargan incrementalmente.</div></div></div>
</div>
</div>

<!-- TAB: MI CARTERA -->
<div id="tab-portfolio" class="tab-content">
<div class="portfolio-section" id="portfolio-section">
  <div class="port-title" style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap"><span><em>MI CARTERA</em> &mdash; Posiciones & Análisis</span><span id="port-upd" style="font-size:11px;font-weight:500;color:var(--muted);letter-spacing:.3px"></span></div>
  <div id="port-loading" class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Cargando cartera... los datos se actualizan con el escaner.</div></div>
  <div id="port-content" style="display:none">
    <!-- Summary cards -->
    <div class="port-summary" id="port-summary"></div>
    <!-- Alerts -->
    <div class="port-alerts" id="port-alerts"></div>

    <!-- Metricas agregadas de la cartera -->
    <div class="port-metrics" id="port-metrics"></div>

    <!-- Tablero de veredictos por posicion -->
    <div class="port-verdicts">
      <div class="port-verdicts-title">Tus posiciones <span class="port-pending-hint">clic para abrir la ficha</span></div>
      <div class="port-verdicts-grid" id="port-verdicts"></div>
    </div>

    <!-- Análisis profundo por posicion (accordions estilo Top 3 Pick) -->
    <div class="port-analysis">
      <div class="port-analysis-title">Ficha de cada posici&oacute;n <span class="port-pending-hint">tu posici&oacute;n &middot; la tesis de entrada &middot; el cuadro de hoy &middot; qu&eacute; hacer</span></div>
      <div id="port-analysis-list"></div>
    </div>

    <!-- Ordenes cargadas en IBKR que aun no se ejecutaron (sin posicion) -->
    <div class="port-analysis" id="port-pending-section" style="display:none">
      <div class="port-analysis-title">Órdenes pendientes en IBKR <span class="port-pending-hint">cargadas, aún sin ejecutar</span></div>
      <div id="port-pending-list"></div>
    </div>

  </div>
</div>
</div>

<!-- TAB: OPTIONS LAB -->
<div id="tab-optionslab" class="tab-content">
<div class="portfolio-section" id="optionslab-section">
  <div class="port-title"><em>OPTIONS LAB</em> &mdash; Estrategias de Opciones</div>
  <div id="olab-loading" class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando mejores oportunidades de opciones...</div></div>

  <!-- Controles (secundario, para buscar un simbolo especifico) -->
  <div id="olab-controls" style="padding:8px 20px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <input type="text" id="olab-symbol-input" placeholder="Analizar otro ticker..." style="background:var(--surface);border:1px solid var(--border);color:var(--text);padding:6px 12px;border-radius:6px;font-size:12px;width:160px;font-family:inherit" onkeydown="if(event.key==='Enter')loadOptionsLab()">
    <button onclick="loadOptionsLab()" style="background:var(--accent);color:#fff;border:none;padding:6px 14px;border-radius:6px;font-weight:700;font-size:12px;cursor:pointer">Analizar</button>
    <button onclick="loadOptionsLabTop()" style="background:var(--surface);color:var(--text);border:1px solid var(--border);padding:6px 14px;border-radius:6px;font-weight:700;font-size:12px;cursor:pointer">&#x21BB; Recargar Top</button>
    <span id="olab-status" style="color:var(--muted);font-size:11px"></span>
  </div>

  <div id="olab-content" style="display:none">
    <!-- Summary banner -->
    <div id="olab-summary" class="olab-summary"></div>

    <!-- IV Analysis -->
    <div id="olab-iv-section" class="olab-section"></div>

    <!-- IV Opportunities (misalignments) -->
    <div id="olab-iv-opps" class="olab-section"></div>

    <!-- Backtest historico -->
    <div id="olab-backtest" class="olab-section"></div>

    <!-- Top 10 strategies -->
    <div id="olab-strategies" class="olab-section"></div>
  </div>

  <!-- Multi-symbol view -->
  <div id="olab-multi" style="display:none"></div>
</div>
</div>

<!-- TAB: TRADES HISTORICOS -->
<div id="tab-trades" class="tab-content">
<div class="th-section" id="trades-section">
  <div class="th-title" style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><span><em>TRADES HISTORICOS</em> &mdash; Análisis de Operaciones Cerradas</span><button id="th-refresh-btn" onclick="refreshTradesFromFlex()" style="font-size:12px;padding:4px 14px;border-radius:6px;border:1px solid var(--border);background:var(--surface);color:var(--text);cursor:pointer;display:flex;align-items:center;gap:5px" title="Actualizar desde IB Flex Query">&#x21bb; Actualizar desde IB</button><span id="th-refresh-status" style="font-size:11px;color:var(--muted)"></span></div>
  <div id="th-loading" class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Cargando trades historicos...</div></div>
  <div id="th-content" style="display:none">
    <div class="th-summary" id="th-summary"></div>
    <div class="th-filters" id="th-filters">
      <button class="th-filter-btn active" onclick="filterTrades('all')">Todos</button>
      <button class="th-filter-btn" onclick="filterTrades('stk')">Acciones</button>
      <button class="th-filter-btn" onclick="filterTrades('etf')">ETFs</button>
      <button class="th-filter-btn" onclick="filterTrades('opt')">Opciones</button>
      <span style="width:1px;background:var(--border);margin:0 4px"></span>
      <button class="th-filter-btn" onclick="filterTrades('win')">Ganadores</button>
      <button class="th-filter-btn" onclick="filterTrades('loss')">Perdedores</button>
      <button class="th-filter-btn" onclick="filterTrades('short')">Shorts</button>
    </div>
    <div class="th-list" id="th-list"></div>
    <div id="th-open"></div>
  </div>
</div>
</div>

<div class="footer">
  <span>Actualizado: <span id="last-update">--</span> &bull; Proximo: <span id="next-update">--</span><span id="signals-asof-wrap" style="display:none" title="Durante la rueda el analisis mira la vela de HOY y se recalcula cada hora en punto (no con cada tick): capta jornadas volatiles sin que las recomendaciones parpadeen. Fuera del horario corre sobre el ultimo cierre confirmado."> &bull; Señales: <span id="signals-asof">--</span></span></span>
  <span id="footer-port"></span>
</div>
<script>
// Estado del mercado NYSE (9:30-16:00 ET, L-V). No contempla feriados.
function marketStatusText(){
  const et=new Date(new Date().toLocaleString('en-US',{timeZone:'America/New_York'}));
  const d=et.getDay(), m=et.getHours()*60+et.getMinutes();
  const open=d>=1&&d<=5&&m>=570&&m<960;
  return open?'Mercado abierto':'Mercado cerrado \u2014 precios al cierre';
}
const REFRESH_MS=300000;
// Ventanas de tiempo: ALL/5Y/1Y/3M -> velas diarias (recortadas), 1M -> 1h,
// 1W -> 30min, 1D -> 15min (intradía via /api/bars, con indicadores). El mapeo
// vive en el motor del stack sincronizado (SC_DAILY_BARS / SC_INTRADAY).
let _data=null,_charts={},_periods={};
let _activeTab='scanner';
let _portData=null;
let _portHistChart=null;
let _portLoaded=false;
let _thData=null;
let _thLoaded=false;
let _thFilter='all';
let _thCharts={};
let _olabLoaded=false;
let _etfData=null,_etfCharts={},_etfPeriods={};
let _etfLoaded=false;
let _etfSortCol='vol',_etfSortDir='desc';
let _etfSearch='';
function filterEtfList(val){
  _etfSearch=(val||'').trim().toLowerCase();
  document.getElementById('etf-search-clear').classList.toggle('show',!!_etfSearch);
  if(_etfData)_renderEtfList(_etfData);
}

function switchTab(tab){
  _activeTab=tab;
  document.querySelectorAll('.nav-tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(t=>t.classList.remove('active'));
  document.querySelector('.nav-tab[onclick*="\''+tab+'\'"]').classList.add('active');
  document.getElementById('tab-'+tab).classList.add('active');
  if(tab==='portfolio'&&!_portLoaded){_portLoaded=true;loadPortfolio();}
  if(tab==='trades'&&!_thLoaded){_thLoaded=true;loadTradesHistory();}
  if(tab==='optionslab'&&!_olabLoaded){_olabLoaded=true;loadOptionsLabTop();}
  if(tab==='etf'&&!_etfLoaded){_etfLoaded=true;updateEtf();}
  if(tab==='etf'&&!_mpLoaded){_mpLoaded=true;updateMarketPulse();}
}

function loadPortfolio(){
  document.getElementById('port-loading').style.display='';
  document.getElementById('port-content').style.display='none';
  fetch('/api/portfolio').then(r=>r.json()).then(data=>{
    _portData=data;
    if(data.error){
      document.getElementById('port-loading').innerHTML='<div class="tab-loading-text" style="color:var(--sell)">Error: '+data.error+'</div>';
      return;
    }
    document.getElementById('port-loading').style.display='none';
    document.getElementById('port-content').style.display='';
    renderPortfolio(data);
  }).catch(err=>{
    document.getElementById('port-loading').innerHTML='<div class="tab-loading-text" style="color:var(--sell)">Error cargando cartera: '+err.message+'</div>';
  });
}

// Una posicion cuyo simbolo no esta en el universo escaneado llega SIN
// analisis. El default `||'HOLD'` la mostraba con badge HOLD: se lee como "el
// sistema lo evaluo y dice mantener", cuando no lo miro nunca. Caso real:
// GOOG, SPCX e IBIT, 3 de 12 posiciones con dinero puesto.
// El % de P&L se divide por el COSTO NETO: en una estrategia a credito tiende
// a cero y el cociente explota. Caso real en pantalla: el collar de WMT marcaba
// -6690.9%, que se lee como catastrofe y no significa nada. Cuando hay riesgo
// acotado se prefiere el P&L contra el capital en riesgo; si no lo hay y el
// porcentaje degenero, se muestran los dolares, que siempre son verdad.
function _pnlPctTxt(p){
  let vr=p.pnl_vs_risk_pct;
  if(vr!=null)return {txt:(vr>=0?'+':'')+vr.toFixed(1)+'%',
    tip:'P&L sobre el capital en riesgo de la estrategia ($'+Math.abs(p.pnl||0).toFixed(2)+')'};
  let pct=p.pnl_pct||0;
  if(Math.abs(pct)>500)return {txt:(p.pnl>=0?'+':'-')+'$'+Math.abs(p.pnl||0).toFixed(0),
    tip:'El % no se muestra porque el costo neto de esta posicion es casi cero y el cociente '+
        'no significa nada (daba '+pct.toFixed(0)+'%). El P&L en dolares si es exacto.'};
  return {txt:(pct>=0?'+':'')+pct.toFixed(1)+'%', tip:''};
}

function _sinAnalisis(a){return !a||Object.keys(a).length===0||!a.signal_label;}

// Map de accion a class CSS del verdict card
function _portVerdictClass(v){
  if(v==='SELL')return 'v-sell';
  if(v==='ADD'||v==='BUY')return 'v-add';
  if(v==='REDUCE')return 'v-reduce';
  return 'v-hold';
}
function _portVerdictLabel(v){
  if(v==='SELL')return 'VENDER';
  if(v==='ADD')return 'SUMAR';
  if(v==='BUY')return 'COMPRAR';
  if(v==='REDUCE')return 'REDUCIR';
  return 'HOLD';
}

// ===== Tesis de entrada: que decia el sistema el dia que compraste =====
// El payload lo calcula position_thesis.py (server-side, local y cloud).
const _TH_COLOR={intacta:'var(--buy)',debilitada:'var(--hold)',invalidada:'var(--sell)',
                 dada_vuelta:'var(--sell)',sin_senal:'var(--muted)',
                 recien_abierta:'var(--muted)',sin_historial:'var(--muted)'};

function _thColor(et){return (et&&_TH_COLOR[et.status])||'var(--muted)';}

function _thDot(et){
  if(!et)return '';
  return '<span class="pi-dot" style="background:'+_thColor(et)+'" title="Tesis de entrada: '+
         (et.status_label||'').replace(/"/g,'&quot;')+'"></span>';
}

// Una columna del cuadro entrada-vs-hoy. `snap` es el snapshot del sistema en
// esa fecha: mismos campos que el analisis de hoy, calculados sobre la serie
// cortada a esa barra.
function _thCol(title, snap, sub){
  if(!snap)return '<div class="pth-col"><div class="pth-col-h">'+title+'</div>'+
                  '<div class="pth-na">sin datos</div></div>';
  let v=snap.values||{},k=v.koncorde||{},m=v.macd||{};
  let h='<div class="pth-col"><div class="pth-col-h">'+title+
        (sub?' <span class="pth-col-sub">'+sub+'</span>':'')+'</div>';
  h+='<div class="pth-lab" style="color:'+_sigColor(snap.signal_label)+'">'+(snap.signal_label||'—')+'</div>';
  h+='<div class="pth-row"><span>Condiciones</span><b>'+(snap.conditions_met||0)+'/3</b></div>';
  h+='<div class="pth-row"><span>Fuerza</span><b>'+(snap.strength||0).toFixed(1)+'</b></div>';
  if(v.rsi!=null)h+='<div class="pth-row"><span>RSI</span><b>'+v.rsi.toFixed(1)+'</b></div>';
  if(m.hist!=null)h+='<div class="pth-row"><span>MACD hist</span><b>'+m.hist.toFixed(2)+'</b></div>';
  if(k.marron!=null&&k.media!=null)
    h+='<div class="pth-row"><span>Koncorde</span><b>'+k.marron.toFixed(1)+' vs '+k.media.toFixed(1)+'</b></div>';
  let fg=snap.pattern;
  h+='<div class="pth-fig"'+(fg&&fg.text?' title="'+fg.text.replace(/"/g,'&quot;')+'"':'')+'>'+
     (fg?('Figura: '+fg.name+(fg.status?' ('+fg.status+')':'')):'Sin figura en punto de decision')+'</div>';
  return h+'</div>';
}

function _sigColor(lab){
  if(!lab)return 'var(--text)';
  return _labelIsBearish(lab)?'var(--sell)':
         ((lab.indexOf('COMPRA')>=0||lab.indexOf('SOBREVENTA')>=0)?'var(--buy)':'var(--muted)');
}

function _thesisBlock(et){
  if(!et)return '';
  let col=_thColor(et);
  let h='<div class="rec-thesis pth" style="border-left:4px solid '+col+'">';
  h+='<div class="rec-thesis-title">La tesis de entrada &mdash; <span style="color:'+col+'">'+
     (et.status_label||'')+'</span></div>';
  h+='<div class="rec-thesis-text">'+(et.summary||'')+'</div>';
  // Sin entrada reconstruida no se dibuja una columna vacia que dice "sin
  // datos": el mensaje de arriba ya explica por que falta, y una caja hueca al
  // lado de otra llena parece un render roto.
  if(et.entry){
    h+='<div class="pth-grid">';
    h+=_thCol('CUANDO COMPRASTE', et.entry, et.entry_date||'');
    h+=_thCol('HOY', et.now, (et.bars_held!=null?(et.bars_held+' ruedas despues'):''));
    h+='</div>';
  }else if(et.now){
    h+='<div class="pth-grid pth-solo">'+_thCol('EL CUADRO DE HOY', et.now, '')+'</div>';
  }
  let ms=et.milestones||[];
  if(ms.length){
    h+='<div class="pth-mile"><div class="pth-mile-h">Que paso en el medio'+
       (et.milestones_total>ms.length?(' <span class="pth-col-sub">('+ms.length+' de '+
        et.milestones_total+' hitos)</span>'):'')+'</div>';
    for(let m of ms){
      let mc=m.side==='bull'?'var(--buy)':(m.side==='bear'?'var(--sell)':'var(--muted)');
      h+='<div class="pth-mi"><span class="pth-mi-d">'+m.date+'</span>'+
         '<span class="pth-mi-b" style="background:'+mc+'"></span>'+
         '<span class="pth-mi-t">'+m.text+'</span></div>';
    }
    h+='</div>';
  }
  return h+'</div>';
}

// Los datos duros de la posicion, juntos y arriba de todo. Estaban repartidos
// entre el summary del acordeon, el panel de metricas y la tabla de niveles:
// para saber cuantas acciones tenes y a cuanto habia que mirar tres lugares.
// El contrato, en una linea: "PUT · $500 · 16-01-2027 · 73d".
function _optBadge(o,st){
  if(!o)return '';
  let dir=(st&&st.direction)||o.exposure;
  let c=dir==='bajista'?'var(--sell)':(dir==='alcista'?'var(--buy)':'var(--hold)');
  let dte=(o.dte!=null)?(' · '+o.dte+'d'):'';
  let gana=dir==='bajista'?'CAE':(dir==='alcista'?'SUBE':
           (dir==='volatilidad'?'se mueve FUERTE':'se queda quieto'));
  let tip=(o.side_label||'')+' — gana si '+(o.underlying||'')+' '+gana+
          (o.dte!=null?('. Vence en '+o.dte+' dias.'):'');
  // Una ESTRATEGIA no tiene un strike: lleva su nombre y los strikes de las patas.
  let txt=o.is_strategy
    ?((st&&st.name)||'ESTRATEGIA')+((st&&st.legs)?(' '+st.legs.map(l=>'$'+_n(l.strike,0)).join('/')):'')
    :((o.right_label||'OPT')+' $'+o.strike.toFixed(0));
  return '<span class="rec-badge" style="background:'+c+'18;color:'+c+';border:1px solid '+c+'44" title="'+
         tip.replace(/"/g,'&quot;')+'">'+txt+dte+'</span>';
}

// Las patas del paquete, para que se vea DE QUE esta hecho. Es el detalle que
// antes estaba repartido en varias tarjetas contradiciendose.
function _legsTable(st){
  if(!st||!st.legs||st.legs.length<2)return '';
  let h='<div class="rec-levels" style="margin-top:8px"><div class="rec-lt">Las patas de la estrategia</div>';
  for(let l of st.legs){
    let long=(l.contracts||0)>0;
    let c=long?'var(--buy)':'var(--sell)';
    h+='<div class="rec-lr"><span class="rec-ll" style="color:'+c+'">'+
       (long?'COMPRADA':'VENDIDA')+' '+Math.abs(l.contracts||0)+'x '+l.right_label+' $'+_n(l.strike,2)+
       '</span><span class="rec-lv">'+
       (l.premium!=null?('prima $'+_n(l.premium,2)):'')+
       (l.moneyness?(' <span style="color:var(--muted)">'+l.moneyness+'</span>'):'')+
       '</span></div>';
  }
  if(st.note)h+='<div class="rec-why">'+st.note+'</div>';
  return h+'</div>';
}

function _posFacts(pos,rec){
  if(!pos)return '';
  let f=(v,n)=>(v==null?'—':'$'+v.toFixed(n==null?2:n));
  let qty=pos.cantidad||0, cost=pos.costo_promedio||0;
  let px=(pos.precio_actual||rec.price||0), pnl=pos.pnl||0, pnlPct=pos.pnl_pct||0;
  let col=pnlPct>=0?'var(--buy)':'var(--sell)';
  let et=rec.entry_thesis||null;
  let opt=pos.option||rec.option||null;
  let st=pos.strategy||rec.strategy||null;
  let h='<div class="pfacts">';
  let add=(lab,val,style,tip)=>{h+='<div class="pf"'+(tip?' title="'+tip.replace(/"/g,'&quot;')+'"':'')+
    '><span class="pf-l">'+lab+'</span><span class="pf-v"'+(style?' style="'+style+'"':'')+'>'+val+'</span></div>';};
  if(opt&&opt.is_strategy&&st){
    // VARIAS PATAS = UNA APUESTA. Primero el nombre de la estructura y su
    // direccion; las patas van abajo, como detalle.
    let dirc=st.direction==='bajista'?'var(--sell)':(st.direction==='alcista'?'var(--buy)':'var(--hold)');
    let gana=st.direction==='bajista'?' CAE':(st.direction==='alcista'?' SUBE':
             (st.direction==='volatilidad'?' se mueve FUERTE':' se queda quieto'));
    add('Estrategia',st.name+' &middot; '+st.contracts+'x','color:'+dirc,st.note||'');
    add('Gana si',(st.underlying||pos.symbol)+gana,'color:'+dirc,
        'Direccion del paquete completo, no de una pata. Todo el analisis tecnico de la ficha es de la ACCION.');
    if(st.expiry)add('Vence',st.expiry+(st.dte!=null?(' &middot; '+st.dte+'d'):''),
        (st.dte!=null&&st.dte<=21)?'color:var(--sell)':null);
    add(st.is_debit?'Pagaste (neto)':'Cobraste (neto)','$'+fmtN(Math.abs(st.net_cost||0)),null,
        st.is_debit?'Debito neto del paquete':'Credito neto cobrado al armarlo');
    let bes=st.breakevens||[];
    if(bes.length)add('Breakeven'+(bes.length>1?'s':''),bes.map(b=>'$'+_n(b,2)).join(' / '),null,
        'Precio(s) del subyacente donde el paquete no gana ni pierde al vencimiento');
    add('Ganancia max.',st.profit_unbounded?'sin techo':('$'+fmtN(st.max_profit||0)),
        st.profit_unbounded?'color:var(--buy)':null);
    // La perdida sin tope es lo mas importante de la ficha y no se ve mirando
    // las patas de a una: va en rojo y con aviso.
    add('Perdida max.',st.loss_unbounded?'SIN TOPE &#9888;':('$'+fmtN(Math.abs(st.max_loss||0))),
        st.loss_unbounded?'color:var(--sell);font-weight:700':null,
        st.loss_unbounded?'Hay una pata vendida sin acciones que la cubran: un salto en contra no tiene piso':'');
    if(opt.underlying_price)add((st.underlying||'Subyacente')+' hoy','$'+_n(opt.underlying_price,2));
  }else if(opt){
    // Un contrato se describe por lo que es: cuantos, de que tipo, a que
    // strike, hasta cuando y cuanto se pago de prima. "Costo promedio" y
    // "precio hoy" sin mas son la prima, y leidos al lado de un grafico de
    // la accion parecen el precio de la accion.
    let dirc=opt.exposure==='bajista'?'var(--sell)':'var(--buy)';
    add('Contrato',Math.abs(qty).toFixed(0)+'x '+(opt.right_label||'OPT')+' $'+opt.strike.toFixed(2)+
        ' '+(opt.side_label||''),'color:'+dirc,'Posicion en opciones sobre '+(opt.underlying||''));
    add('Gana si',(opt.underlying||'')+(opt.exposure==='bajista'?' CAE':' SUBE'),'color:'+dirc,
        'La direccion del subyacente que necesita tu posicion. Todo el analisis tecnico de la ficha es de la ACCION.');
    if(opt.expiry)add('Vence',opt.expiry+(opt.dte!=null?(' · '+opt.dte+'d'):''),
        (opt.dte!=null&&opt.dte<=21)?'color:var(--sell)':null,
        'Dias al vencimiento. En una opcion el tiempo juega: el valor temporal se consume solo.');
    add('Prima',cost>0?f(cost):'—',null,'Lo que pagaste por accion (IB informa el costo POR CONTRATO: aca ya esta dividido por '+(opt.multiplier||100)+')');
    add('Prima hoy',f(px));
    if(opt.breakeven!=null)add('Breakeven',f(opt.breakeven),null,
        'Precio del subyacente al que no ganas ni perdes al vencimiento');
    if(opt.underlying_price)add((opt.underlying||'Subyacente')+' hoy',f(opt.underlying_price),null,
        'Precio de la ACCION — es contra este que se leen el strike, el breakeven y todos los niveles del grafico');
    if(opt.moneyness)add('Moneyness',opt.moneyness+(opt.pct_to_strike!=null?(' · strike '+(opt.pct_to_strike>0?'+':'')+opt.pct_to_strike.toFixed(1)+'%'):''),
        null,'ITM = tiene valor intrinseco. OTM = toda la prima es valor temporal.');
  }else if(pos.option_unresolved){
    // Bridge viejo: sabemos que es una opcion y nada mas. Decirlo es mejor
    // que mostrar "2 acciones a $12.40" al lado de un grafico de $480.
    add('Contrato',qty.toFixed(0)+' contratos de opciones','color:var(--hold)',
        'No llegaron los datos del contrato (tipo, strike, vencimiento): reinstalar el bridge');
    add('Prima',cost>0?f(cost):'—');
    add('Prima hoy',f(px));
  }else{
  add('Cantidad',qty.toFixed(0)+(pos.es_etf?' cuotas':' acciones'));
  add('Costo prom.',cost>0?f(cost):'—',null,'Lo que te costo cada accion, segun IB');
  add('Precio hoy',f(px));
  }
  let _pf=_pnlPctTxt(pos);
  add('P&L',(pnl>=0?'+':'-')+'$'+Math.abs(pnl).toFixed(2)+(_pf.txt.indexOf('$')<0?(' ('+_pf.txt+')'):''),'color:'+col,
      opt?'Sobre la prima pagada, no sobre el precio del subyacente':null);
  if(pos.valor_mercado!=null)add('Valor',f(pos.valor_mercado));
  if(pos.peso_portafolio!=null)add('Peso',(pos.peso_portafolio*100).toFixed(1)+'%',null,'Cuanto pesa en tu cartera');
  if(et&&et.entry_date)add('Entrada',et.entry_date+(et.bars_held!=null?(' · '+et.bars_held+'r'):''),null,
                           'Fecha de apertura del episodio vigente (primer fill tras estar flat)');
  if(pos.stop_loss)add('Stop en IB',f(pos.stop_loss),'color:var(--sell)','Orden de stop REAL activa en tu cuenta');
  if(pos.take_profit)add('TP en IB',f(pos.take_profit),'color:var(--buy)','Orden de take-profit REAL activa en tu cuenta');
  return h+'</div>';
}

// Una condicion del sistema con su lectura, no solo el si/no.
function _condLine(name,ok,detail){
  return '<div class="pth-cond"><span class="pth-cond-s '+(ok?'ok':'no')+'">'+(ok?'&#10003;':'&#215;')+
         '</span><span class="pth-cond-n">'+name+'</span>'+
         '<span class="pth-cond-d">'+(detail||'sin lectura')+'</span></div>';
}

// El PORQUE del veredicto. `_compute_position_verdict` ya pondera ~19 factores
// y devolvia solo la palabra final: la ficha mostraba una accion que no podia
// explicar. Se listan los que mas pesan de cada lado.
function _verdictFactors(rec){
  let fs=rec.verdict_factors||[];
  if(!fs.length)return '';
  // `for_holder` ya viene resuelto del server: para una accion larga es
  // bull->fav / bear->adv, y para un PUT comprado esta dado vuelta. Agrupar
  // por bull/bear mostraba los factores bajistas bajo "EN CONTRA" cuando son
  // exactamente la tesis del tenedor cumpliendose.
  let _h=f=>f.for_holder||(f.side==='bull'?'fav':(f.side==='bear'?'adv':'neutral'));
  let bull=fs.filter(f=>_h(f)==='fav').sort((a,b)=>b.weight-a.weight).slice(0,5);
  let bear=fs.filter(f=>_h(f)==='adv').sort((a,b)=>b.weight-a.weight).slice(0,5);
  if(!bull.length&&!bear.length)return '';
  let mx=Math.max(1,...fs.map(f=>f.weight||0));
  let colHtml=(arr,lab,color)=>{
    let h='<div class="vf-col"><div class="vf-h" style="color:'+color+'">'+lab+'</div>';
    if(!arr.length)h+='<div class="pth-na">nada de este lado</div>';
    for(let f of arr){
      h+='<div class="vf-r" title="'+(f.detail||'').replace(/"/g,'&quot;')+'">'+
         '<span class="vf-n">'+f.name+'</span>'+
         '<span class="vf-bar"><i style="width:'+Math.round((f.weight/mx)*100)+'%;background:'+color+'"></i></span>'+
         '<span class="vf-w">'+(f.weight||0).toFixed(0)+'</span></div>';
    }
    return h+'</div>';
  };
  let _fav=(rec.fav_score!=null?rec.fav_score:(rec.bull_score||0));
  let _adv=(rec.adv_score!=null?rec.adv_score:(rec.bear_score||0));
  let h='<div class="vfacts"><div class="vf-title">Por que este veredicto'+
        '<span class="pth-col-sub"> &middot; a favor '+_fav.toFixed(0)+
        ' vs en contra '+_adv.toFixed(0)+'</span></div><div class="vf-grid">';
  h+=colHtml(bull,(rec.exposure?'A FAVOR DE TU POSICION':'A FAVOR DE AGUANTAR'),'var(--buy)');
  h+=colHtml(bear,'EN CONTRA','var(--sell)');
  return h+'</div></div>';
}

// Estado de espera de datos del bridge (solo aplica al modo cloud —
// en local `bridge_connected` no viene y este check es siempre false).
function _isPortfolioWaiting(d){
  if(d.bridge_connected===undefined)return false;
  if((d.positions||[]).length>0)return false;
  return d.bridge_connected===true && d.portfolio_received!==true;
}
function _isBridgeDisconnected(d){
  return d.bridge_connected===false;
}

let _portWaitingTimer=null;
function _clearPortWaitingRetry(){
  if(_portWaitingTimer){clearTimeout(_portWaitingTimer);_portWaitingTimer=null;}
}
function _schedulePortWaitingRetry(delayMs){
  _clearPortWaitingRetry();
  _portWaitingTimer=setTimeout(function(){
    if(_activeTab==='portfolio')loadPortfolio();
  },delayMs);
}

function _renderPortWaitingState(d){
  // Limpia todos los slots que mostrarian ceros o vacio
  document.getElementById('port-summary').innerHTML='';
  document.getElementById('port-alerts').innerHTML='';
  document.getElementById('port-metrics').innerHTML='';
  document.getElementById('port-verdicts').innerHTML='';
  let html='';
  // Si el header ya reporta bridge conectado (fetchStatus set _bridgeConnected)
  // pero /api/portfolio devolvio bridge_connected=false por race de reconexion,
  // preferimos el spinner de "recibiendo datos" al CTA de "sin bridge".
  let disconnected=_isBridgeDisconnected(d);
  if(disconnected && (typeof _bridgeConnected!=='undefined' && _bridgeConnected)){
    disconnected=false;
  }
  // El CTA de "instala el bridge" es para quien NUNCA conectó uno. Si el
  // servidor ya tiene datos de esta cuenta (has_data), el bridge existe y
  // esto es un microcorte del socket — que flapea de verdad: se vieron
  // sockets reconectando cada pocos minutos. Mostrar ahi el instalador
  // hacia parecer que el sistema se habia desconfigurado solo.
  let reconnecting=disconnected && d.has_data===true;
  if(reconnecting)disconnected=false;
  if(disconnected){
    html='<div class="tab-loading" style="padding:60px 20px">'+
      '<div class="tab-loading-text" style="color:var(--text);max-width:520px;line-height:1.5">'+
        '<div style="font-size:16px;font-weight:700;margin-bottom:8px">Tu bridge no esta conectado</div>'+
        '<div style="color:var(--muted);font-size:12px;margin-bottom:14px">Para ver tu cartera necesitas instalar el bridge que lee TWS/IB Gateway en tu maquina y lo transmite al servidor.</div>'+
        '<button onclick="switchTab(\'setup\')" style="background:var(--accent);color:#fff;border:none;padding:8px 18px;border-radius:6px;font-weight:700;font-size:12px;cursor:pointer">Ir a Conectar TWS</button>'+
      '</div>'+
      '</div>';
    _schedulePortWaitingRetry(15000);
  }else if(reconnecting){
    html='<div class="tab-loading" style="padding:60px 20px">'+
      '<div class="tab-loading-spinner"></div>'+
      '<div class="tab-loading-text" style="max-width:480px">Reconectando con tu bridge...<br>'+
      '<span style="color:var(--muted);font-size:11px">El enlace con el servidor se corto un momento. '+
      'Tu bridge sigue instalado y los datos vuelven solos en cuanto se restablezca.</span></div>'+
      '</div>';
    _schedulePortWaitingRetry(5000);
  }else{
    html='<div class="tab-loading" style="padding:60px 20px">'+
      '<div class="tab-loading-spinner"></div>'+
      '<div class="tab-loading-text" style="max-width:480px">Recibiendo datos de tu cuenta desde TWS...<br>'+
      '<span style="color:var(--muted);font-size:11px">Puede tardar hasta 3 minutos si el bridge esta arrancando</span></div>'+
      '</div>';
    _schedulePortWaitingRetry(10000);
  }
  document.getElementById('port-analysis-list').innerHTML=html;
}

function renderPortfolio(d){
  // Antes de renderizar $0.00, chequear si es "esperando datos del bridge"
  if(_isPortfolioWaiting(d)||_isBridgeDisconnected(d)){
    _renderPortWaitingState(d);
    return;
  }
  _clearPortWaitingRetry();

  // Summary cards
  let pnlCol=d.total_pnl>=0?'var(--buy)':'var(--sell)';
  // El signo sale del VALOR: con '+' solo para positivos, una perdida se
  // mostraba como "$5,428.84" (sin menos) porque el monto va con Math.abs.
  let pnlSign=d.total_pnl>0?'+':(d.total_pnl<0?'-':'');
  let sumHtml='';
  sumHtml+='<div class="port-card"><div class="port-card-label">Valor Total</div><div class="port-card-value" style="color:var(--accent)">$'+fmtN(d.total_value)+'</div></div>';
  sumHtml+='<div class="port-card"><div class="port-card-label">Costo Total</div><div class="port-card-value" style="color:var(--muted)">$'+fmtN(d.total_cost)+'</div></div>';
  sumHtml+='<div class="port-card"><div class="port-card-label">P&L No Realizado</div><div class="port-card-value" style="color:'+pnlCol+'">'+pnlSign+'$'+fmtN(Math.abs(d.total_pnl))+'</div><div class="port-card-sub" style="color:'+pnlCol+'">'+(d.total_pnl_pct>0?'+':'')+d.total_pnl_pct.toFixed(2)+'%</div></div>';
  sumHtml+='<div class="port-card"><div class="port-card-label">Posiciones</div><div class="port-card-value" style="color:var(--text)">'+d.num_positions+'</div></div>';
  if(d.pending_orders&&d.pending_orders.length>0){
    sumHtml+='<div class="port-card"><div class="port-card-label">Ordenes Pendientes</div><div class="port-card-value" style="color:#b45309">'+d.pending_orders.length+'</div><div class="port-card-sub" style="color:var(--muted)">Cargadas en IB, sin ejecutar</div></div>';
  }
  let acct=d.account||{};
  if(acct.NetLiquidation){
    sumHtml+='<div class="port-card"><div class="port-card-label">Liquidacion Neta</div><div class="port-card-value" style="color:var(--text)">$'+fmtN(acct.NetLiquidation.value)+'</div></div>';
  }
  if(acct.TotalCashValue){
    sumHtml+='<div class="port-card"><div class="port-card-label">Efectivo</div><div class="port-card-value" style="color:var(--text)">$'+fmtN(acct.TotalCashValue.value)+'</div></div>';
  }
  if(acct.BuyingPower){
    sumHtml+='<div class="port-card"><div class="port-card-label">Poder de Compra</div><div class="port-card-value" style="color:var(--text)">$'+fmtN(acct.BuyingPower.value)+'</div></div>';
  }
  document.getElementById('port-summary').innerHTML=sumHtml;
  // Edad de la foto: local se arma en vivo por request, en el cloud sale del
  // ultimo envio del bridge — con el bridge caido la pagina responde igual y
  // los numeros envejecen sin que nada lo diga.
  let pu=document.getElementById('port-upd');
  if(pu)pu.innerHTML=d.portfolio_ts?('Posiciones al '+_fmtUpd(d.portfolio_ts,null,900)):'';

  // Prominent CTA banner (accionable) — solo BUY/SELL/REDUCE/WATCH
  let alertsHtml='';
  if(d.alerts&&d.alerts.length>0){
    for(let a of d.alerts){
      let jump='';
      if(a.symbol){
        jump='<button class="port-alert-jump" onclick="scrollToPortPosition(\''+a.symbol+'\')">Ver análisis</button>';
      }
      let priceHtml=(a.price!=null&&a.price>0)?'<span class="port-alert-price">$'+a.price.toFixed(2)+'</span>':'';
      let action=a.action||a.level||'';
      let head=a.headline||'';
      let reason=a.reason||a.message||'';
      alertsHtml+='<div class="port-alert port-alert-'+a.level+'">';
      alertsHtml+='  <div class="port-alert-cta">';
      alertsHtml+='    <div class="port-alert-head">';
      if(action)alertsHtml+='      <span class="port-alert-action-badge">'+action+'</span>';
      if(head)alertsHtml+='      <span class="port-alert-symbol">'+head+'</span>';
      alertsHtml+='      '+priceHtml;
      alertsHtml+='    </div>';
      alertsHtml+='    <div class="port-alert-reason">'+reason+'</div>';
      alertsHtml+='  </div>';
      alertsHtml+='  '+jump;
      alertsHtml+='</div>';
    }
  }else{
    alertsHtml='<div class="port-alerts-empty">No hay acciones pendientes. Todas las posiciones dentro de parametros.</div>';
  }
  document.getElementById('port-alerts').innerHTML=alertsHtml;

  // Metricas agregadas de la cartera
  renderPortMetrics(d.metrics||{},d.positions||[]);

  // INDICE de posiciones (no una segunda ficha): la misma posicion contada
  // dos veces, con metricas distintas en cada lugar, era el origen del "esta
  // todo disperso". Aca solo queda lo que sirve para ELEGIR cual abrir; todo
  // el contenido vive en la ficha de abajo.
  let vHtml='';
  let positions=d.positions||[];
  if(positions.length===0){
    vHtml='<div class="port-analysis-list-empty">Sin posiciones abiertas.</div>';
  }else{
    for(let p of positions){
      let deep=p.analysis||{};
      let nd=_sinAnalisis(deep);
      let cls=nd?'v-none':_portVerdictClass(deep.verdict||'HOLD');
      let label=nd?'SIN ANÁLISIS':_portVerdictLabel(deep.verdict||'HOLD');
      let pnlPct=(p.pnl_pct||0);
      let et=deep.entry_thesis||null;
      let dot=_thDot(et);
      let _k=p.key||p.symbol;
      let _o=p.option||deep.option||null;
      vHtml+='<button class="port-idx-chip '+cls+'" onclick="scrollToPortPosition(\''+_k+'\')"'+
             ' title="'+((_o?(_o.label_full+' — '):'')+(deep.headline||label)).replace(/"/g,'&quot;')+'">';
      if(deep.urgency==='high')vHtml+='<span class="pi-urg" title="Requiere decision">&#9888;</span>';
      // El chip de una opcion tiene que decir QUE contrato es: dos puts del
      // mismo activo se veian como dos chips "ROP" identicos.
      let _st=p.strategy||null;
      vHtml+='<span class="pi-sym">'+(_o?(_o.is_strategy
                ?(p.symbol+' '+((_st&&_st.name)||'estrategia'))
                :(p.symbol+' '+_o.right_label+' '+_o.strike.toFixed(0))):p.symbol)+'</span>';
      let _pp=_pnlPctTxt(p);
      vHtml+='<span class="pi-pnl" style="color:'+(pnlPct>=0?'var(--buy)':'var(--sell)')+'"'+
             (_pp.tip?' title="'+_pp.tip.replace(/"/g,'&quot;')+'"':'')+'>'+_pp.txt+'</span>';
      vHtml+='<span class="pi-act '+cls+'">'+label+'</span>';
      if(dot)vHtml+=dot;
      vHtml+='</button>';
    }
  }
  document.getElementById('port-verdicts').innerHTML=vHtml;

  // Análisis profundo por posicion (accordions estilo Top 3 Pick)
  renderPortAnalysisList(positions);

  // Ordenes cargadas en IBKR sin ejecutar todavia (sin posicion)
  renderPendingOrdersList(d.pending_orders||[]);
}

function _betaClass(b){
  // Beta > 1.3 = alto, < 0.7 = defensivo, medio = neutro
  if(b==null)return '';
  if(b>=1.3)return 'warn';
  if(b<=0.7)return 'pos';
  return '';
}
function _betaLabel(b){
  if(b==null)return '';
  if(b>=1.3)return 'Alta volatilidad vs SPX';
  if(b<=0.7)return 'Defensiva';
  return 'Similar al mercado';
}
function _peLabel(pe){
  if(pe==null)return '';
  if(pe<15)return 'Barata';
  if(pe>25)return 'Cara';
  return 'Neutro';
}

function renderPortMetrics(m,positions){
  let el=document.getElementById('port-metrics');
  if(!el)return;
  if(!m||Object.keys(m).length===0){el.innerHTML='';return;}
  let cov=m.coverage||{};
  let sc=m.signal_counts||{buy:0,sell:0,hold:0,actionable:0};
  let ne=m.next_earnings;
  let n=positions.length;

  let html='';

  // Beta ponderado
  if(m.beta!=null){
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">Beta cartera</span>';
    html+='<span class="port-metric-val '+_betaClass(m.beta)+'">'+m.beta.toFixed(2)+'</span>';
    html+='<span class="port-metric-sub">'+_betaLabel(m.beta)+(cov.beta_pct<95?' &middot; '+cov.beta_pct+'% cobertura':'')+'</span>';
    html+='</div>';
  }
  // Dividend yield
  if(m.dividend_yield_pct!=null){
    let cls=m.dividend_yield_pct>=2?'pos':'';
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">Div Yield</span>';
    html+='<span class="port-metric-val '+cls+'">'+m.dividend_yield_pct.toFixed(2)+'%</span>';
    html+='<span class="port-metric-sub">Promedio ponderado</span>';
    html+='</div>';
  }
  // P/E
  if(m.pe!=null){
    let cls=m.pe>30?'warn':(m.pe<15?'pos':'');
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">P/E promedio</span>';
    html+='<span class="port-metric-val '+cls+'">'+m.pe.toFixed(1)+'</span>';
    html+='<span class="port-metric-sub">'+_peLabel(m.pe)+(cov.pe_pct<95?' &middot; '+cov.pe_pct+'% cob.':'')+'</span>';
    html+='</div>';
  }
  // Fuerza tecnica
  if(m.strength!=null){
    let cls=m.strength>=3?'pos':(m.strength<1?'neg':'');
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">Fuerza tecnica</span>';
    html+='<span class="port-metric-val '+cls+'">'+m.strength.toFixed(1)+' / 5.1</span>';
    html+='<span class="port-metric-sub">Promedio ponderado</span>';
    html+='</div>';
  }
  // R/R promedio (solo si hay señales activas)
  if(m.risk_reward!=null){
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">R/R señales</span>';
    html+='<span class="port-metric-val">'+m.risk_reward.toFixed(1)+':1</span>';
    html+='<span class="port-metric-sub">Solo posiciones con BUY/SELL</span>';
    html+='</div>';
  }
  // Distribucion de señales
  html+='<div class="port-metric">';
  html+='<span class="port-metric-lab">Señales activas</span>';
  html+='<div class="port-metric-signals">';
  if(sc.buy>0)html+='<span class="port-metric-sig buy">'+sc.buy+' BUY</span>';
  if(sc.sell>0)html+='<span class="port-metric-sig sell">'+sc.sell+' SELL</span>';
  if(sc.hold>0)html+='<span class="port-metric-sig hold">'+sc.hold+' HOLD</span>';
  html+='</div>';
  html+='<span class="port-metric-sub">'+n+' posicion'+(n===1?'':'es')+' total'+(n===1?'':'es')+'</span>';
  html+='</div>';
  // Proximo earnings
  if(ne){
    let cls=ne.days_until<=7?'warn':(ne.days_until<=21?'':'pos');
    html+='<div class="port-metric">';
    html+='<span class="port-metric-lab">Prox. earnings</span>';
    html+='<span class="port-metric-val '+cls+'">'+ne.symbol+' en '+ne.days_until+'d</span>';
    html+='<span class="port-metric-sub">'+(ne.date||'')+'</span>';
    html+='</div>';
  }

  el.innerHTML=html;
}

function scrollToPortPosition(sym){
  let el=document.getElementById('port-anal-'+sym);
  if(!el)return;
  if(!el.open)el.open=true;
  // El stack de graficos se monta 50ms despues de abrir el <details> y cambia
  // el alto de la ficha: un scroll suave lanzado antes queda a mitad de camino.
  el.scrollIntoView({behavior:'smooth',block:'start'});
  setTimeout(()=>{try{el.scrollIntoView({behavior:'smooth',block:'start'});}catch(e){}},280);
}

// ===== Per-position deep analysis (Top3-style accordions) =====
let _portAnalCharts={};
let _portAnalPeriods={};

function _portAnalDecorate(rec,pos,ch){
  // Devuelve {priceLines, markers} para el panel de velas (Costo/Target/Stop
  // del sistema + SL/TP REALES activos en IB + orden pendiente + fills)
  let priceLines=[],markers=[];
  try{
    let _opt=(pos&&pos.option)||(rec&&rec.option)||null;
    let avgCost=pos?pos.costo_promedio:null;
    let _str=(pos&&pos.strategy)||(rec&&rec.strategy)||null;
    if(_opt&&_opt.is_strategy&&_str){
      // Un paquete tiene varios strikes y puede tener dos breakevens. Todos
      // viven en la escala de la ACCION, que es lo que muestra el grafico.
      for(let l of (_str.legs||[])){
        let lg=(l.contracts||0)>0;
        priceLines.push({price:l.strike,color:'#7c3aed',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,
          title:(lg?'+':'-')+l.right_label+' '+_n(l.strike,0),
          tip:(lg?'COMPRADA ':'VENDIDA ')+Math.abs(l.contracts||0)+'x '+l.right_label+' $'+_n(l.strike,2)});
      }
      for(let b of (_str.breakevens||[]))
        priceLines.push({price:b,color:'#2563eb',lineWidth:3,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'BREAKEVEN',
          tip:'Al vencimiento el paquete no gana ni pierde con '+(_str.underlying||'el subyacente')+' en $'+_n(b,2)});
    }else if(_opt){
      // El grafico es del SUBYACENTE: la linea de "costo" de un contrato es
      // su PRIMA ($12 sobre una accion de $480) y, como las priceLine con
      // scale:true fuerzan el autoescalado, aplastaba el panel entero. Lo que
      // SI vive en la escala de la accion es el strike y el breakeven.
      if(_opt.strike)priceLines.push({price:_opt.strike,color:'#7c3aed',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'Strike',
        tip:'Strike de tu '+(_opt.right_label||'opcion')+': $'+_opt.strike.toFixed(2)});
      if(_opt.breakeven!=null)priceLines.push({price:_opt.breakeven,color:'#2563eb',lineWidth:3,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'BREAKEVEN',
        tip:'Al vencimiento no ganas ni perdes si '+(_opt.underlying||'el subyacente')+' esta en $'+_opt.breakeven.toFixed(2)+
            ' (strike '+(_opt.right_label==='CALL'?'+':'-')+' prima $'+(_opt.premium!=null?_opt.premium.toFixed(2):'?')+')'});
    }else if(avgCost!=null&&avgCost>0)priceLines.push({price:avgCost,color:'#2563eb',lineWidth:3,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'TU COSTO',scale:true,
      tip:'Tu costo promedio de compra: $'+avgCost.toFixed(2)});
    if(rec.target)priceLines.push({price:rec.target,color:'#0b7a4b',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Solid,axisLabelVisible:true,title:'Target',tip:'Objetivo del sistema'+(rec.target_basis?(' — '+rec.target_basis):'')});
    if(rec.stop_loss)priceLines.push({price:rec.stop_loss,color:'#c22436',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Solid,axisLabelVisible:true,title:'Stop',tip:'Invalidación del análisis'+(rec.stop_basis?(' — ubicado '+rec.stop_basis):'')});
    // SL/TP REALES cargados en IB (bracket order) — distintos de Target/Stop
    // del sistema arriba, que son solo la sugerencia del analisis tecnico
    if(pos&&pos.stop_loss)priceLines.push({price:pos.stop_loss,color:'#c22436',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dotted,axisLabelVisible:true,title:'SL IB',tip:'Stop-loss REAL activo en tu cuenta de IB'});
    if(pos&&pos.take_profit)priceLines.push({price:pos.take_profit,color:'#0b7a4b',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dotted,axisLabelVisible:true,title:'TP IB',tip:'Take-profit REAL activo en tu cuenta de IB'});
    // Orden de ENTRADA pendiente (cargada en IB, sin posicion todavia)
    if(pos&&pos.is_pending&&pos.pending_order&&pos.pending_order.price){
      let po=pos.pending_order;
      let isSell=(po.action||'').toUpperCase()==='SELL';
      priceLines.push({price:po.price,color:'#b45309',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'Orden '+(isSell?'VENDER':'COMPRAR')+' pend.',tip:'Orden '+(po.order_type||'')+' cargada en IB, aun sin ejecutar ('+(po.status||'')+')'});
    }
    // Figura tecnica + niveles Fibonacci (patterns.py)
    priceLines=priceLines.concat(_patternPriceLines(rec));
  }catch(e){}
  try{
    let fills=(rec&&rec.entry_fills)||[];
    let byDay={};
    for(let f of fills){
      // En un contrato el fill viaja con `premium` y sin `price`: el marcador
      // marca la FECHA de entrada (LW los ubica por tiempo, no por precio).
      if(!f||!f.time)continue;
      if(f.price==null&&f.premium==null)continue;
      let d=f.time;
      let v=(f.price!=null?f.price:f.premium);
      if(!byDay[d]){byDay[d]={time:d,price:v,qty:f.qty||0,n:1,prem:f.price==null};}
      else{let g=byDay[d];let tot=g.qty+(f.qty||0);g.price=tot>0?((g.price*g.qty)+(v*(f.qty||0)))/tot:v;g.qty=tot;g.n++;}
    }
    for(let d in byDay){let g=byDay[d];markers.push({time:g.time,position:'belowBar',color:'#2563eb',shape:'arrowUp',
      text:'C '+g.qty.toFixed(0)+' @ '+(g.prem?'prima ':'')+'$'+g.price.toFixed(2)+(g.n>1?' ('+g.n+')':'')});}
  }catch(e){}
  try{markers=markers.concat(_figDrawMarkers(rec&&rec.pattern,ch&&ch.ohlc));}catch(e){}
  try{markers=markers.concat(_candleMarkers(rec&&rec.candles,ch&&ch.ohlc));}catch(e){}
  markers.sort((a,b)=>a.time<b.time?-1:1);
  return {priceLines:priceLines,markers:markers,
    lines:_figDrawLines(rec&&rec.pattern).concat(_fibDrawLines(rec&&rec.fib)),
    labels:_figLabels(rec&&rec.pattern).concat(_fibLabels(rec&&rec.fib)),
    candleBoxes:_candleBoxes(rec&&rec.candles,ch&&ch.ohlc,rec&&rec.signal_label)};
}

function _portAnalDestroy(sym){scDestroy(_scReg['port_'+sym]);_scReg['port_'+sym]=null;delete _portAnalCharts[sym];}

function renderPortAnalCharts(sym,rec,pos,period){
  if(!rec)return;
  // `sym` es la CLAVE de la tenencia (para una opcion, no es un ticker). El
  // grafico y los datos son siempre del SUBYACENTE.
  let key=(pos&&pos.key)||sym, usym=(pos&&pos.underlying)||sym;
  if(!period)period=_portAnalPeriods[key]||'1Y';
  _portAnalPeriods[key]=period;
  let bar=document.getElementById('portanal_pb_'+key);
  if(bar)bar.querySelectorAll('.rec-period-btn').forEach(b=>b.classList.toggle('active',b.dataset.p===period));

  if(_chartGate(usym,()=>renderPortAnalCharts(sym,rec,pos,_portAnalPeriods[key]||period)))return;
  let ch=_chartFor(usym,rec);

  scRenderStack({key:'port_'+key,symbol:usym,chart:ch,period:period,
    decorate:_portAnalDecorate(rec,pos,ch),heights:{candle:380,ind:124},
    getPeriod:()=>_portAnalPeriods[key]});
  _portAnalCharts[key]=1;
}

function setPortAnalPeriod(sym,period){
  _portAnalPeriods[sym]=period;
  let pos=_findPortPosition(sym);
  if(!pos)return;
  renderPortAnalCharts(sym,pos.analysis||{},pos,period);
}

function _findPortPosition(sym){
  if(!_portData||!_portData.positions)return null;
  // `symbol` de una opcion es el SUBYACENTE: dos contratos del mismo activo
  // (o la accion y una opcion sobre ella) devolvian siempre el primero.
  for(let p of _portData.positions){if((p.key||p.symbol)===sym)return p;}
  for(let p of _portData.positions){if(p.symbol===sym)return p;}
  return null;
}

function renderPortAnalysisList(positions){
  // Cleanup previous charts
  for(let s in _portAnalCharts)_portAnalDestroy(s);
  let container=document.getElementById('port-analysis-list');
  if(!positions||positions.length===0){
    container.innerHTML='<div class="port-analysis-list-empty">Sin posiciones para analizar.</div>';
    return;
  }
  let periods=['ALL','5Y','1Y','3M','1M','1W','1D'];
  let html='';
  for(let p of positions){
    // La CLAVE de la tenencia manda en el DOM y en los charts; el subyacente
    // manda en los datos; `display_symbol` es lo que se lee.
    let sym=p.key||p.symbol;
    let usym=p.underlying||p.symbol;
    let disp=p.display_symbol||p.symbol;
    let opt=p.option||(p.analysis&&p.analysis.option)||null;
    let rec=p.analysis||{};
    let sig=rec.signal||'HOLD';
    let noAnal=_sinAnalisis(rec);
    let verdict=rec.verdict||'HOLD';
    let vc=noAnal?'v-none':_portVerdictClass(verdict);
    let vlabel=noAnal?'SIN ANÁLISIS':_portVerdictLabel(verdict);
    let sc=sig==='BUY'?'rec-buy':(sig==='SELL'?'rec-sell':'rec-hold');
    let curP=_portAnalPeriods[sym]||'1Y';
    let wr=((rec.win_rate||0)*100).toFixed(0);
    let ar=rec.avg_return!=null?(rec.avg_return>=0?'+':'')+rec.avg_return.toFixed(1)+'%':'N/A';
    let arCol=rec.avg_return!=null&&rec.avg_return>=0?'var(--buy)':'var(--sell)';
    let pnlPct=p.pnl_pct||0;
    let pnlCol=pnlPct>=0?'var(--buy)':'var(--sell)';
    let curPrice=(p.precio_actual||rec.price||0);
    let avgCost=p.costo_promedio||0;

    html+='<details class="rec-details '+sc+'" id="port-anal-'+sym+'" data-sym="'+sym+'">';
    html+='<summary>';
    html+='<span class="rec-arrow">&#9654;</span>';
    html+='<span class="rec-rank-badge '+vc+'" style="min-width:70px;text-align:center">'+vlabel+'</span>';
    html+='<span class="rec-sym">'+disp+'</span>';
    if(opt)html+=_optBadge(opt,p.strategy);
    else if(p.option_unresolved)html+='<span class="rec-badge rb-hold" title="No llegaron los datos del contrato: reinstalar el bridge">OPCION &#9888;</span>';
    let _coName=(rec.fundamentals&&rec.fundamentals.name)?rec.fundamentals.name:'';
    if(_coName)html+='<span class="rec-name" title="'+_coName.replace(/"/g,'&quot;')+'">'+_coName+'</span>';
    // En una opcion `curPrice` es la PRIMA del contrato: el precio del
    // subyacente, que es contra el que se leen todos los niveles, va aparte.
    html+='<span class="rec-price"'+(opt?' title="Prima del contrato"':'')+'>$'+curPrice.toFixed(2)+'</span>';
    if(opt&&opt.underlying_price)html+='<span class="rec-name" title="Precio del subyacente">'+usym+' $'+opt.underlying_price.toFixed(2)+'</span>';
    let sl2=rec.signal_label||sig;
    let bc2=sig==='BUY'?'rb-buy':(sig==='SELL'?'rb-sell':(sl2.includes('INMINENTE')&&sl2.includes('COMPRA')?'rb-buy-near':(sl2.includes('INMINENTE')&&sl2.includes('VENTA')?'rb-sell-near':'rb-hold')));
    html+='<span class="rec-badge '+bc2+'">'+sl2+'</span>';
    // Foto vieja: el mismo badge ambar que ya usa Top Recomendaciones.
    html+=_asOfBadge(rec.as_of,(typeof _data!=='undefined'&&_data)?_data.signals_as_of:'');
    html+='<span class="rec-sum-metrics">';
    html+='<span class="rec-sm"><span class="lab">P&L</span><span class="val" style="color:'+pnlCol+'">'+(pnlPct>=0?'+':'')+pnlPct.toFixed(1)+'%</span></span>';
    html+='<span class="rec-sm"><span class="lab">Fuerza</span><span class="val">'+(rec.strength||0).toFixed(1)+'</span></span>';
    html+='<span class="rec-sm"><span class="lab">Indi</span><span class="val">'+(rec.conditions_met||0)+'/3</span></span>';
    html+='<span class="rec-sm"><span class="lab">WR</span><span class="val">'+wr+'%</span></span>';
    if(rec.risk_reward)html+='<span class="rec-sm"><span class="lab">R/R</span><span class="val">'+rec.risk_reward.toFixed(1)+':1</span></span>';
    html+='</span>';
    html+='</summary>';
    html+='<div class="rec-body">';

    // ORDEN FIJO DE LA FICHA: tu posicion -> la tesis de entrada -> el cuadro
    // de hoy -> que hacer. Es la secuencia en que se lee una posicion ("¿sigue
    // siendo la idea que me hizo comprarla?"), no el orden en que el server
    // calcula las cosas.

    // 1. TU POSICION
    html+=_posFacts(p,rec);

    // Sin analisis no hay tesis, ni veredicto, ni niveles: decirlo. Dejar la
    // ficha muda con un badge HOLD es afirmar algo que el sistema no calculo.
    if(noAnal){
      html+='<div class="rec-thesis" style="border-left:4px solid var(--muted)">'+
        '<div class="rec-thesis-title">Sin análisis para esta posición</div>'+
        '<div class="rec-thesis-text">Este símbolo no está en el universo que escanea tu bridge, '+
        'así que no hay señal, tesis, niveles ni veredicto para él. Los datos de arriba '+
        '(cantidad, costo y P&amp;L) vienen de IB y son correctos; lo que falta es el análisis '+
        'técnico. <b>El badge no dice HOLD porque el sistema recomiende mantener: dice que no '+
        'lo evaluó.</b></div></div>';
    }
    html+=_legsTable(p.strategy);

    // 2. LA TESIS DE ENTRADA (+ que paso en el medio)
    html+=_thesisBlock(rec.entry_thesis);

    // 3. EL CUADRO TECNICO HOY
    if(rec.thesis){
      html+='<div class="rec-thesis">';
      html+='<div class="rec-thesis-title">El cuadro tecnico hoy</div>';
      html+='<div class="rec-thesis-text">'+rec.thesis+'</div>';
      // Las tres condiciones con su lectura: el payload ya las traia
      // (macd_detail/rsi_detail/konc_detail) y la ficha solo mostraba chips
      // binarios, que dicen "no" sin decir cuanto falta.
      html+='<div class="pth-conds">';
      html+=_condLine('MACD',rec.macd_ok,rec.macd_detail);
      html+=_condLine('RSI',rec.rsi_ok,rec.rsi_detail);
      html+=_condLine('Koncorde',rec.konc_ok,rec.konc_detail);
      html+='</div>';
      html+='<div class="rec-thesis-meta">';
      if(rec.horizon)html+='<span class="rec-thesis-horizon">Horizonte: '+rec.horizon+'</span>';
      if(rec.target_pct){let bearT=_labelIsBearish(rec.signal_label||sig);html+='<span class="rec-thesis-target'+(bearT?' neg':'')+'">Objetivo: '+(bearT?'-':'+')+Math.abs(rec.target_pct).toFixed(0)+'%</span>';}
      html+=figChips(rec);
      html+='</div></div>';
    }

    // 4. QUE HACER — la accion, con los factores que la sostienen
    if(rec.verdict_reason){
      let vColor=(verdict==='SELL'?'#c22436':(verdict==='ADD'||verdict==='BUY'?'#0b7a4b':(verdict==='REDUCE'?'#b45309':'#4262d9')));
      html+='<div class="rec-thesis" style="border-left:4px solid '+vColor+'">';
      html+='<div class="rec-thesis-title">Que hacer con esta posicion &mdash; <span style="color:'+vColor+'">'+vlabel+'</span></div>';
      let paras=rec.verdict_reason.split('\n\n');
      for(let i2=0;i2<paras.length;i2++){
        let pTxt=paras[i2];
        if(!pTxt)continue;
        let isReco=pTxt.indexOf('Recomendacion:')===0;
        if(isReco){
          html+='<div class="rec-thesis-text" style="margin-top:10px;padding:10px 12px;background:'+vColor+'12;border-radius:8px;font-weight:600">'+pTxt+'</div>';
        }else{
          html+='<div class="rec-thesis-text"'+(i2>0?' style="margin-top:8px"':'')+'>'+pTxt+'</div>';
        }
      }
      html+=_verdictFactors(rec);
      html+='</div>';
    }

    // Period buttons
    html+='<div class="rec-period-bar" id="portanal_pb_'+sym+'">';
    for(let per of periods){
      html+='<button class="rec-period-btn'+(per===curP?' active':'')+'" data-p="'+per+'" onclick="setPortAnalPeriod(\''+sym+'\',\''+per+'\')">'+per+'</button>';
    }
    html+='</div>';

    // Dos columnas: gráficos (izq, 3/4) + paneles (der, 1/4)
    html+='<div class="rec-2col">';
    html+='<div class="rec-2col-left">'+scStackHTML('port_'+sym,SC_LEGEND_FULL,{pe:_hasPE(p.underlying||p.symbol,rec)})+'</div>';
    html+='<div class="rec-2col-right">';
    html+='<div class="rec-metrics">';
    html+='<div class="rec-m"><span class="rec-ml">Cantidad</span><span class="rec-mv">'+(p.cantidad||0).toFixed(0)+'</span></div>';
    html+='<div class="rec-m"><span class="rec-ml">Valor</span><span class="rec-mv">$'+fmtN(p.valor_mercado||0)+'</span></div>';
    html+='<div class="rec-m"><span class="rec-ml">P&L</span><span class="rec-mv" style="color:'+pnlCol+'">'+((p.pnl||0)>=0?'+':'-')+'$'+fmtN(Math.abs(p.pnl||0))+'</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Retorno promedio historico de este setup en el backtest 5A — no es el retorno de tu posicion">Ret. Prom.</span><span class="rec-mv" style="color:'+arCol+'">'+ar+'</span></div>';
    html+='</div>';
    let bearPos=_labelIsBearish(rec.signal_label||sig);
    html+=scoreBreakdownHTML(rec.score_parts,rec.rationale);
    html+='<div class="rec-levels"><div class="rec-lt">Niveles de Precio'+(opt?(' &middot; '+usym):'')+'</div>';
    if(opt&&opt.is_strategy){
      // Un paquete no tiene strike ni prima unica: lo que lo define son los
      // breakevens y los topes del payoff.
      let _st2=p.strategy||{};
      let _bes=_st2.breakevens||[];
      for(let i2=0;i2<_bes.length;i2++)
        html+='<div class="rec-lr"><span class="rec-ll" title="Precio del subyacente donde el paquete no gana ni pierde al vencimiento">Breakeven'+(_bes.length>1?(' '+(i2+1)):'')+'</span><span class="rec-lv">$'+_n(_bes[i2],2)+'</span></div>';
      html+='<div class="rec-lr"><span class="rec-ll">Ganancia max.</span><span class="rec-lv" style="color:var(--buy)">'+(_st2.profit_unbounded?'sin techo':('$'+fmtN(_st2.max_profit||0)))+'</span></div>';
      html+='<div class="rec-lr"><span class="rec-ll">Perdida max.</span><span class="rec-lv" style="color:var(--sell)">'+(_st2.loss_unbounded?'SIN TOPE':('$'+fmtN(Math.abs(_st2.max_loss||0))))+'</span></div>';
      if(opt.underlying_price)html+='<div class="rec-lr"><span class="rec-ll">'+usym+' hoy</span><span class="rec-lv">$'+opt.underlying_price.toFixed(2)+'</span></div>';
    }else if(opt){
      // Target/Stop/techos/pisos son del SUBYACENTE. Mezclarlos en la misma
      // lista con la prima del contrato (unidades distintas, ordenes de
      // magnitud distintos) es justo lo que hacia ilegible la ficha.
      html+='<div class="rec-lr"><span class="rec-ll">Prima pagada</span><span class="rec-lv lv-entry">$'+avgCost.toFixed(2)+'</span></div>';
      html+='<div class="rec-lr"><span class="rec-ll">Prima hoy</span><span class="rec-lv">$'+curPrice.toFixed(2)+'</span></div>';
      html+='<div class="rec-lr"><span class="rec-ll">Strike</span><span class="rec-lv">$'+opt.strike.toFixed(2)+(opt.moneyness?(' <span style="color:var(--muted)">'+opt.moneyness+'</span>'):'')+'</span></div>';
      if(opt.breakeven!=null)html+='<div class="rec-lr"><span class="rec-ll" title="Precio del subyacente al que la posicion no gana ni pierde al vencimiento">Breakeven</span><span class="rec-lv">$'+opt.breakeven.toFixed(2)+'</span></div>';
      if(opt.underlying_price)html+='<div class="rec-lr"><span class="rec-ll">'+usym+' hoy</span><span class="rec-lv">$'+opt.underlying_price.toFixed(2)+'</span></div>';
    }else{
      html+='<div class="rec-lr"><span class="rec-ll">Costo Prom.</span><span class="rec-lv lv-entry">$'+avgCost.toFixed(2)+'</span></div>';
      html+='<div class="rec-lr"><span class="rec-ll">Precio Actual</span><span class="rec-lv">$'+curPrice.toFixed(2)+'</span></div>';
    }
    if(rec.target){
      let tSign=bearPos?'-':'+';
      let tPct=rec.target_pct?(' ('+tSign+Math.abs(rec.target_pct).toFixed(0)+'%)'):'';
      html+='<div class="rec-lr"><span class="rec-ll">'+(bearPos?'Riesgo a la baja':'Objetivo (alza)')+'</span><span class="rec-lv" style="color:'+(bearPos?'var(--sell)':'var(--buy)')+'">$'+rec.target.toFixed(2)+tPct+'</span></div>';
      html+=recWhy(_objWhy(rec));
    }
    if(rec.stop_loss){html+='<div class="rec-lr"><span class="rec-ll">'+(bearPos?'Invalidación (techo)':'Stop Loss sug.')+'</span><span class="rec-lv'+(bearPos?'':' lv-stop')+'">$'+rec.stop_loss.toFixed(2)+'</span></div>';
      html+=recWhy(rec.stop_basis?('Ubicado '+rec.stop_basis+(bearPos?' — si el precio lo supera, la lectura bajista se anula':' — si se pierde, la tesis se invalida')):'');}
    if(p.stop_loss)html+='<div class="rec-lr"><span class="rec-ll">Stop IB activo</span><span class="rec-lv" style="color:#c22436">$'+p.stop_loss.toFixed(2)+'</span></div>';
    if(p.take_profit)html+='<div class="rec-lr"><span class="rec-ll">Take-Profit IB</span><span class="rec-lv" style="color:#0b7a4b">$'+p.take_profit.toFixed(2)+'</span></div>';
    if(rec.risk_reward){html+='<div class="rec-lr"><span class="rec-ll">R/R</span><span class="rec-lv lv-rr">'+rec.risk_reward.toFixed(1)+':1</span></div>';
      if(bearPos)html+=recWhy('R/R del setup de venta del sistema (recorrido a la baja vs. distancia a la invalidación), no de tu posición larga');}
    html+='</div>';
    // Research: analistas/insiders/fundamentales (apilados en la columna derecha)
    html+=researchRow(rec.fundamentals||{},curPrice);
    html+='</div>'; // end right
    html+='</div>'; // end 2col

    // El "Detalle del Analisis" suelto se retiro: sus bullets ahora viven
    // DENTRO del componente del score que alimentan (ver _ratRoute), y los que
    // no puntuan quedan en la fila "Contexto que no puntua". Repetirlos abajo
    // era la tercera copia de los mismos datos en la misma tarjeta.

    html+='</div></details>';
  }
  container.innerHTML=html;

  // Hook toggle to render charts lazily
  container.querySelectorAll('.rec-details').forEach(det=>{
    let sym=det.dataset.sym;
    let pos=_findPortPosition(sym);
    if(!pos)return;
    det.addEventListener('toggle',function(){
      if(det.open){setTimeout(()=>renderPortAnalCharts(sym,pos.analysis||{},pos),50);}
      else{_portAnalDestroy(sym);}
    });
  });
}

// ===== Ordenes pendientes en IBKR (cargadas, sin posicion todavia) =====
let _portPendCharts={};
let _portPendPeriods={};

function _findPortPending(sym){
  if(!_portData||!_portData.pending_orders)return null;
  for(let p of _portData.pending_orders){if(p.symbol===sym)return p;}
  return null;
}

function _portPendDestroy(sym){scDestroy(_scReg['pend_'+sym]);_scReg['pend_'+sym]=null;delete _portPendCharts[sym];}

function renderPortPendCharts(sym,rec,p,period){
  if(!rec)return;
  if(!period)period=_portPendPeriods[sym]||'1Y';
  _portPendPeriods[sym]=period;
  let bar=document.getElementById('portpend_pb_'+sym);
  if(bar)bar.querySelectorAll('.rec-period-btn').forEach(b=>b.classList.toggle('active',b.dataset.p===period));
  if(_chartGate(sym,()=>renderPortPendCharts(sym,rec,p,_portPendPeriods[sym]||period)))return;
  let ch=_chartFor(sym,rec);
  scRenderStack({key:'pend_'+sym,symbol:sym,chart:ch,period:period,
    decorate:_portAnalDecorate(rec,p,ch),heights:{candle:380,ind:124},
    getPeriod:()=>_portPendPeriods[sym]});
  _portPendCharts[sym]=1;
}

function setPortPendPeriod(sym,period){
  _portPendPeriods[sym]=period;
  let p=_findPortPending(sym);
  if(!p)return;
  renderPortPendCharts(sym,p.analysis||{},p,period);
}

function renderPendingOrdersList(pending){
  let section=document.getElementById('port-pending-section');
  let container=document.getElementById('port-pending-list');
  for(let s in _portPendCharts)_portPendDestroy(s);
  _portPendCharts={};
  if(!pending||pending.length===0){
    section.style.display='none';
    container.innerHTML='';
    return;
  }
  section.style.display='';
  let periods=['ALL','5Y','1Y','3M','1M','1W','1D'];
  let html='';
  for(let p of pending){
    let sym=p.symbol;
    let rec=p.analysis||{};
    let po=p.pending_order||{};
    let sig=rec.signal||'HOLD';
    let sc=sig==='BUY'?'rec-buy':(sig==='SELL'?'rec-sell':'rec-hold');
    let curP=_portPendPeriods[sym]||'1Y';
    let curPrice=(p.precio_actual||rec.price||0);
    let isSell=(po.action||'').toUpperCase()==='SELL';
    let actionCls=isSell?'rb-sell':'rb-buy';
    let priceTxt=po.price?('$'+po.price.toFixed(2)):'a mercado';

    html+='<details class="rec-details '+sc+'" id="port-pend-'+sym+'" data-sym="'+sym+'">';
    html+='<summary>';
    html+='<span class="rec-arrow">&#9654;</span>';
    html+='<span class="rec-rank-badge port-pending-badge" style="min-width:70px;text-align:center">PENDIENTE</span>';
    html+='<span class="rec-sym">'+sym+'</span>';
    let _coName=(rec.fundamentals&&rec.fundamentals.name)?rec.fundamentals.name:'';
    if(_coName)html+='<span class="rec-name" title="'+_coName.replace(/"/g,'&quot;')+'">'+_coName+'</span>';
    if(curPrice)html+='<span class="rec-price">$'+curPrice.toFixed(2)+'</span>';
    html+='<span class="rec-badge '+actionCls+'">'+(po.action||'')+' '+(po.order_type||'')+'</span>';
    html+='<span class="rec-sum-metrics">';
    html+='<span class="rec-sm"><span class="lab">Orden</span><span class="val">'+priceTxt+'</span></span>';
    html+='<span class="rec-sm"><span class="lab">Cantidad</span><span class="val">'+(po.quantity||0).toFixed(0)+'</span></span>';
    html+='<span class="rec-sm"><span class="lab">Estado IB</span><span class="val">'+(po.status||'')+'</span></span>';
    if(rec.strength!=null)html+='<span class="rec-sm"><span class="lab">Fuerza</span><span class="val">'+(rec.strength||0).toFixed(1)+'</span></span>';
    html+='</span>';
    html+='</summary>';
    html+='<div class="rec-body">';

    html+='<div class="rec-thesis" style="border-left:4px solid #b45309">';
    html+='<div class="rec-thesis-title">Orden cargada en IBKR &mdash; <span style="color:#b45309">sin ejecutar</span></div>';
    html+='<div class="rec-thesis-text">'+(isSell?'VENDER':'COMPRAR')+' '+(po.quantity||0).toFixed(0)+' '+sym+' '+(po.order_type||'')+
      (po.price?(' a $'+po.price.toFixed(2)):' a mercado')+'. Estado en IB: '+(po.status||'desconocido')+
      '. Mientras no se llene, no es una posicion — el precio actual y la distancia al limite definen cuando podria ejecutarse.</div>';
    html+='</div>';

    if(rec.thesis){
      html+='<div class="rec-thesis">';
      html+='<div class="rec-thesis-title">Tesis Tecnica (motivo de la orden)</div>';
      html+='<div class="rec-thesis-text">'+rec.thesis+'</div>';
      html+='</div>';
    }

    html+='<div class="rec-period-bar" id="portpend_pb_'+sym+'">';
    for(let per of periods){
      html+='<button class="rec-period-btn'+(per===curP?' active':'')+'" data-p="'+per+'" onclick="setPortPendPeriod(\''+sym+'\',\''+per+'\')">'+per+'</button>';
    }
    html+='</div>';

    html+='<div class="rec-2col">';
    html+='<div class="rec-2col-left">'+scStackHTML('pend_'+sym,SC_LEGEND_FULL,{pe:_hasPE(sym,rec)})+'</div>';
    html+='<div class="rec-2col-right">';
    html+='<div class="rec-levels"><div class="rec-lt">Niveles</div>';
    html+='<div class="rec-lr"><span class="rec-ll">Orden '+(po.action||'')+'</span><span class="rec-lv" style="color:#b45309">'+priceTxt+'</span></div>';
    if(rec.target)html+='<div class="rec-lr"><span class="rec-ll">Target sistema</span><span class="rec-lv lv-target">$'+rec.target.toFixed(2)+'</span></div>';
    if(rec.stop_loss)html+='<div class="rec-lr"><span class="rec-ll">Stop sistema</span><span class="rec-lv lv-stop">$'+rec.stop_loss.toFixed(2)+'</span></div>';
    html+='</div>';
    html+=researchRow(rec.fundamentals||{},curPrice);
    html+='</div>'; // end right
    html+='</div>'; // end 2col

    if(rec.rationale&&rec.rationale.length>0){
      html+='<div class="rec-rat"><div class="rec-rt">Detalle del Análisis</div>';
      for(let l of rec.rationale)html+='<div class="rec-ri">'+l+'</div>';
      html+='</div>';
    }

    html+='</div></details>';
  }
  container.innerHTML=html;

  container.querySelectorAll('.rec-details').forEach(det=>{
    let sym=det.dataset.sym;
    let p=_findPortPending(sym);
    if(!p)return;
    det.addEventListener('toggle',function(){
      if(det.open){setTimeout(()=>renderPortPendCharts(sym,p.analysis||{},p),50);}
      else{_portPendDestroy(sym);}
    });
  });
}

// Bloque de charts historicos y sub-tabs de cartera removidos (redesign).


function fmtN(n){
  if(n==null)return'---';
  return Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
}

function badge(s,label){
  let text=label||s;
  let cls='b-hold';
  if(s==="BUY")cls=text.includes('FUERTE')?'b-buy-strong':'b-buy';
  else if(s==="SELL")cls=text.includes('FUERTE')?'b-sell-strong':'b-sell';
  else if(!label||label==='HOLD')text='NEUTRAL';
  else if(label.includes('INMINENTE')&&label.includes('COMPRA'))cls='b-buy-near';
  else if(label.includes('INMINENTE')&&label.includes('VENTA'))cls='b-sell-near';
  else if(label.includes('VIRANDO')&&label.includes('COMPRA'))cls='b-turning-buy';
  else if(label.includes('VIRANDO')&&label.includes('VENTA'))cls='b-turning-sell';
  else if(label.includes('SOBREVENTA'))cls='b-oversold';
  else if(label.includes('SOBRECOMPRA'))cls='b-overbought';
  // "ZONA DE SOBRECOMPRA/SOBREVENTA" no entra en la columna: version compacta
  // en el badge, label completo en el tooltip.
  let disp=text.replace('ZONA DE ','');
  return'<span class="badge '+cls+'" title="'+text+'">'+disp+'</span>';
}
function fp(p){return p!=null?"$"+p.toFixed(2):"---";}
function fdv(v){
  if(!v||v<=0)return'';
  if(v>=1e9)return'$'+(v/1e9).toFixed(1)+'B';
  if(v>=1e6)return'$'+(v/1e6).toFixed(0)+'M';
  return'';
}
// Nombre de empresa para un ticker, buscando en los caches ya cargados:
// escáner acciones / ETF (ext.name via enrichment) y Mi Cartera (fundamentals).
function symName(sym){
  try{
    let r=_data&&_data.results?_data.results[sym]:null;
    if(r&&r.ext&&r.ext.name)return r.ext.name;
    let e=_etfData&&_etfData.results?_etfData.results[sym]:null;
    if(e&&e.ext&&e.ext.name)return e.ext.name;
    if(_portData&&_portData.positions){
      for(let p of _portData.positions){
        if(p.symbol===sym&&p.analysis&&p.analysis.fundamentals&&p.analysis.fundamentals.name)return p.analysis.fundamentals.name;
      }
    }
  }catch(err){}
  return'';
}

// Completa los spans de nombre vacíos (Trades Históricos / Options Lab) cuando
// el nombre llega DESPUÉS de renderizar esas listas (se renderizan una sola vez;
// re-renderizarlas colapsaría tarjetas abiertas). Se llama tras cada update().
function _syncNames(){
  document.querySelectorAll('.th-trade-name[data-sym],.olab-name[data-sym]').forEach(el=>{
    if(el.textContent)return;
    let n=symName(el.dataset.sym);
    if(n){el.textContent=n;el.title=n;}
  });
}

function fsym(sym,r){
  let dv=fdv(r?r.dollar_vol:null);
  let nm=(r&&r.ext&&r.ext.name)?r.ext.name:'';
  let tip=(nm?nm+' — ':'')+(dv?'Volumen promedio en dólares (20d): '+dv:'');
  let t=tip?' title="'+tip.replace(/"/g,'&quot;')+'"':'';
  // 2ª línea: nombre de la empresa (si enrichment ya lo trajo); sino el $vol como antes
  let sub=nm?('<small class="sym-name">'+_mpEsc(nm)+'</small>'):(dv?'<small>'+dv+' vol</small>':'');
  return'<span class="sym-cell"'+t+'><b>'+sym+'</b>'+sub+'</span>';
}
function fpx(r){
  if(!r||r.price==null)return'<span class="px-cell"><b>---</b></span>';
  let sub='',t='Ultimo precio';
  let o=_liteOhlc(r);
  if(o&&o.length>=2){
    let prev=o[o.length-2].close,last=o[o.length-1].close;
    // El precio grande puede ser la cotizacion EN VIVO (get_rt_price pisa
    // sig["price"] con TWS conectada), mientras que ohlc solo tiene cierres
    // confirmados (_drop_partial_bar saca la vela de hoy). Comparar los dos
    // ultimos cierres mostraba la variacion COMPLETA DE AYER al lado de un
    // precio de ahora: dos numeros de dias distintos en la misma celda.
    let live=(last!=null&&Math.abs(r.price-last)>1e-9);
    let base=live?last:prev;
    let ref=live?r.price:last;
    if(base){
      let d=(ref-base)/base*100;
      let col=d>=0?'var(--buy)':'var(--sell)';
      sub='<small style="color:'+col+'">'+(d>=0?'+':'')+d.toFixed(2)+'%</small>';
      t+=' · '+(d>=0?'+':'')+d.toFixed(2)+'% vs '+(live?'ultimo cierre confirmado':'cierre anterior');
    }
  }
  return'<span class="px-cell" title="'+t+'"><b>$'+r.price.toFixed(2)+'</b>'+sub+'</span>';
}
function fv(val,ok,tip){
  if(val==null||(typeof val==='number'&&isNaN(val)))return'<span class="iv v-na">---</span>';
  let t=tip?' title="'+String(tip).replace(/"/g,'&quot;')+'"':'';
  let dot=ok?'<i class="okdot" style="background:currentColor"></i>':'';
  return'<span class="iv '+(ok?'v-ok':'v-no')+'"'+t+'>'+val.toFixed(1)+dot+'</span>';
}
function frsi(v,ok,detail){
  if(v==null||(typeof v==='number'&&isNaN(v)))return'<span class="iv v-na">---</span>';
  let cls='rsi-mid',zone='zona neutral';
  if(v<30){cls='rsi-os';zone='SOBREVENTA (<30)';}
  else if(v<40){cls='rsi-osl';zone='acercandose a sobreventa';}
  else if(v>70){cls='rsi-ob';zone='SOBRECOMPRA (>70)';}
  else if(v>60){cls='rsi-obl';zone='acercandose a sobrecompra';}
  let t='RSI(14): '+v.toFixed(1)+' — '+zone+(detail?'\n'+detail:'');
  return'<span class="iv rsi-pill '+cls+'" title="'+t.replace(/"/g,'&quot;')+'">'+v.toFixed(0)+'</span>';
}
function fcond(n,r){
  n=n||0;
  let cols=['var(--dim)','var(--sell)','var(--hold)','var(--buy)'];
  let col=cols[Math.max(0,Math.min(3,n))];
  let t='Condiciones alineadas: '+n+'/3\nMACD: '+(r&&r.macd_ok?'cumple':'no')+'\nRSI: '+(r&&r.rsi_ok?'cumple':'no')+'\nKoncorde: '+(r&&r.konc_ok?'cumple':'no');
  let dots='';
  for(let i=0;i<3;i++)dots+='<i class="cond-dot"'+(i<n?' style="background:'+col+'"':'')+'></i>';
  return'<span class="cond-dots" title="'+t+'">'+dots+'</span>';
}
function cc(n){return"cond cond-"+n;}
function fconf(val,nSignals){
  // "---" SOLO cuando no hubo señales historicas que backtestear.
  // Confianza 0 es un resultado real (edge no significativo) y se muestra como 0.
  if(nSignals!=null&&nSignals<=0)return'<span class="iv v-na" title="Sin señales historicas de este setup en 5A — nada que backtestear">---</span>';
  if(val==null)return'<span class="iv v-na" title="Backtest no disponible">---</span>';
  let col=val>=60?'var(--buy)':(val>=30?'var(--hold)':'var(--sell)');
  let t='Confianza calibrada del backtest 5A: '+val.toFixed(0)+'/100\n(significancia estadística del edge x tamaño de muestra)';
  if(val<=0)t='Confianza 0/100 — hubo señales historicas'+(nSignals?' ('+nSignals+')':'')+' pero su edge no es estadisticamente significativo (o es negativo)';
  return'<span class="conf-cell" title="'+t+'"><b style="color:'+col+'">'+val.toFixed(0)+'</b><i class="conf-bar"><u style="width:'+Math.max(2,Math.min(100,val))+'%;background:'+col+'"></u></i></span>';
}
function fret(val,tip){
  if(val==null)return'<span class="iv v-na">---</span>';
  let cls=val>=0?'v-ok':'v-no';let s=val>=0?'+':'';
  let t=tip?' title="'+tip+'"':'';
  return'<span class="iv '+cls+'"'+t+'>'+s+val.toFixed(1)+'%</span>';
}
/* === Enriquecimiento: Mercado (beta/RS/RVOL) + Wall Street (analistas/insiders/short) === */
function _extNA(tip){return'<span class="iv v-na" title="'+tip.replace(/"/g,'&quot;')+'">---</span>';}
function fbeta(r){
  let e=r&&r.ext?r.ext:null;
  if(!e||e.beta==null)return _extNA('Beta en calculo o sin datos suficientes (minimo 60 ruedas superpuestas con SPY). Se actualiza en segundo plano cada 15 min');
  let b=e.beta;
  let col='var(--muted)',regime='acompaña al mercado';
  if(b<0){col='var(--sell)';regime='INVERSO: se mueve al reves del mercado';}
  else if(b<0.5){col='#2563eb';regime='defensivo: amortigua los movimientos del mercado';}
  else if(b>=2){col='var(--sell)';regime='muy agresivo / apalancado: amplifica fuerte los movimientos';}
  else if(b>=1.3){col='var(--hold)';regime='amplifica los movimientos del mercado';}
  let t='BETA '+b.toFixed(2)+' — '+regime+'.\nPor cada 1% que se mueve el SPY, este activo se mueve ~'+Math.abs(b).toFixed(1)+'% '+(b<0?'en direccion contraria':'en la misma direccion')+' (12 meses, retornos diarios).';
  let sub='';
  if(e.rs30!=null){
    let rc=e.rs30>=0?'var(--buy)':'var(--sell)';
    sub='<small style="color:'+rc+'">'+(e.rs30>=0?'+':'')+e.rs30.toFixed(1)+'</small>';
    t+='\n\nFUERZA RELATIVA 30d: '+(e.rs30>=0?'+':'')+e.rs30.toFixed(1)+' pts — le esta '+(e.rs30>=0?'GANANDO':'PERDIENDO')+' al SPY en el ultimo mes.';
  }
  return'<span class="ext2" title="'+t.replace(/"/g,'&quot;')+'"><b style="color:'+col+'">'+b.toFixed(2)+'</b>'+sub+'</span>';
}
function frvol(r){
  let e=r&&r.ext?r.ext:null;
  if(!e||e.rvol==null)return _extNA('Volumen relativo en calculo. Se actualiza en segundo plano cada 15 min');
  let v=e.rvol;
  let col='var(--dim)',read='volumen bajo: poca participacion, movimientos menos confiables';
  if(v>=2.5){col='var(--sell)';read='MUY ALTO: movimiento con conviccion (participacion institucional)';}
  else if(v>=1.5){col='var(--hold)';read='actividad inusual: mas participacion que lo normal';}
  else if(v>=0.8){col='var(--muted)';read='volumen normal';}
  let t='VOLUMEN RELATIVO: '+v.toFixed(1)+'x su promedio de 20 ruedas.\n'+read+'.\nEl dia en curso se proyecta por la fraccion de sesion transcurrida.';
  return'<span class="iv" style="color:'+col+';font-weight:700" title="'+t.replace(/"/g,'&quot;')+'">'+v.toFixed(1)+'x</span>';
}
function fanalyst(r){
  let e=r&&r.ext?r.ext:null;
  if(!e||(e.an_mean==null&&e.an_target==null))return _extNA('Sin cobertura de analistas (tipico en ETFs) o dato en carga (se completa en segundo plano, 1 vez al dia)');
  let rec='',recCol='var(--muted)';
  if(e.an_mean!=null){
    if(e.an_mean<=1.5){rec='C.Fuerte';recCol='var(--buy)';}
    else if(e.an_mean<=2.5){rec='Compra';recCol='var(--buy)';}
    else if(e.an_mean<=3.5){rec='Neutral';recCol='var(--hold)';}
    else{rec='Venta';recCol='var(--sell)';}
  }
  let sub='',up=null;
  if(e.an_target!=null&&r.price){
    up=(e.an_target/r.price-1)*100;
    let uc=up>=0?'var(--buy)':'var(--sell)';
    sub='<small style="color:'+uc+'">'+(up>=0?'+':'')+up.toFixed(0)+'%</small>';
  }
  let t='CONSENSO DE ANALISTAS'+(e.an_n?' ('+e.an_n+' analistas)':'')+(e.an_mean!=null?': promedio '+e.an_mean.toFixed(1)+' en escala 1 (compra fuerte) a 5 (venta)':'')+'.';
  if(e.an_target!=null){
    t+='\nPrecio objetivo medio: $'+e.an_target.toFixed(2);
    if(e.an_low!=null&&e.an_high!=null)t+=' (rango $'+e.an_low.toFixed(0)+' - $'+e.an_high.toFixed(0)+')';
    if(up!=null)t+=' — '+(up>=0?'+':'')+up.toFixed(0)+'% desde el precio actual';
    t+='.';
  }
  t+='\nOjo: los objetivos de analistas suelen ajustarse DESPUES de los movimientos, no antes. Usalo como contrapunto de la señal tecnica, no como confirmacion.';
  return'<span class="ext2" title="'+t.replace(/"/g,'&quot;')+'">'+(rec?'<b class="wst-rec" style="color:'+recCol+'">'+rec+'</b>':'<b>--</b>')+sub+'</span>';
}
function fins(r){
  let e=r&&r.ext?r.ext:null;
  if(!e||(e.ins_buys==null&&e.ins_sells==null))return _extNA('Sin transacciones de insiders en 90 dias, no aplica (ETFs) o dato en carga (1 vez al dia)');
  let b=e.ins_buys||0,s=e.ins_sells||0,net=b-s;
  let read=net>0?'los directivos estan COMPRANDO su propia accion con plata propia: señal de confianza en el negocio':(net<0?'los directivos estan VENDIENDO: una venta aislada puede ser diversificacion o impuestos, pero muchas juntas es señal de cautela':'sin sesgo claro entre compras y ventas');
  let t='INSIDERS (90 dias): '+b+' compras / '+s+' ventas reportadas a la SEC.\n'+read+'.';
  if(e.ins_last&&e.ins_last.length){t+='\n\nUltimas:\n- '+e.ins_last.join('\n- ');}
  return'<span class="ext-ins" title="'+t.replace(/"/g,'&quot;')+'"><span style="color:var(--buy)">&#8593;'+b+'</span><span style="color:var(--sell)">&#8595;'+s+'</span></span>';
}
function fshort(r){
  let e=r&&r.ext?r.ext:null;
  if(!e||e.short_pct==null)return _extNA('Short interest no reportado (tipico en ETFs) o dato en carga (1 vez al dia)');
  let v=e.short_pct;
  let col=v>15?'var(--sell)':(v>=5?'var(--hold)':'var(--muted)');
  let read=v>15?'MUY ALTO: apuesta bajista fuerte del mercado profesional... pero tambien combustible para un short squeeze si el precio sube':(v>=5?'moderado: hay escepticismo profesional sobre la accion':'bajo: poca apuesta en contra');
  let t='INTERES CORTO: '+v.toFixed(1)+'% del float esta vendido en corto.\n'+read+'.';
  return'<span class="iv" style="color:'+col+';font-weight:700" title="'+t.replace(/"/g,'&quot;')+'">'+v.toFixed(1)+'%</span>';
}
function fstr(val,sig,r){
  if(val==null||val===0)return'<span class="iv v-na">---</span>';
  let label=(r&&r.signal_label)||sig||'';
  // Direccion por la regla unica: "SOBRECOMPRA" contiene "COMPRA" y
  // "SOBREVENTA" contiene "VENTA", asi que testear substrings sueltas
  // pintaba de verde una ZONA DE SOBRECOMPRA.
  let col='var(--hold)';
  let U=label.toUpperCase();
  if(_labelIsBearish(U))col='var(--sell)';
  else if(U.indexOf('COMPRA')>=0||U.indexOf('SOBREVENTA')>=0)col='var(--buy)';
  let t='FUERZA DE SENAL: '+val.toFixed(2)+' / 5.1\n';
  t+='Mide cuantos indicadores confirman y con que intensidad.\n\n';
  if(r){
    t+='MACD: '+(r.macd_ok?'SI':'NO')+' (+1 base'+(r.macd_detail&&r.macd_detail.includes('CONFIRMADO')?', +0.5 piso/techo confirmado':'')+')';
    t+='\n  '+((r.macd_detail||'').replace(/ /g,' '))+'\n';
    let rsi=r.values&&r.values.rsi?r.values.rsi:null;
    t+='RSI: '+(r.rsi_ok?'SI':'NO')+' (+1 base';
    if(rsi!=null&&rsi<20)t+=', +0.5 muy sobrevendido';
    else if(rsi!=null&&rsi>80)t+=', +0.5 muy sobrecomprado';
    if(r.rsi_detail&&(r.rsi_detail.includes('rebotando')||r.rsi_detail.includes('cayendo')))t+=', +0.3 girando';
    t+=')';
    t+='\n  '+((r.rsi_detail||'').replace(/ /g,' '))+'\n';
    t+='KONC: '+(r.konc_ok?'SI':'NO')+' (+1 base'+(r.konc_detail&&r.konc_detail.includes('CONFIRMADO')?', +0.5 piso/techo confirmado':'');
    if(r.konc_detail&&r.konc_detail.includes('institucional'))t+=', +0.3 institucional a favor';
    t+=')';
    t+='\n  '+((r.konc_detail||'').replace(/ /g,' '));
  }
  let pct=Math.max(4,Math.min(100,val/5.1*100));
  return'<span class="str-cell" title="'+t.replace(/"/g,'&quot;')+'"><b style="color:'+col+'">'+val.toFixed(1)+'</b><i class="str-bar"><u style="width:'+pct+'%;background:'+col+'"></u></i></span>';
}
function fma(mas,key,price){
  if(!mas||price==null)return'<span class="iv v-na">---</span>';
  let v=mas[key];
  if(v==null)return'<span class="iv v-na">---</span>';
  let names={sma200_val:'SMA200',sma100_val:'SMA100',sma50_val:'SMA50',sma20_val:'SMA20',ema9_val:'EMA9'};
  let pct=(price-v)/v*100;
  let s=pct>=0?'+':'';
  let cls=pct>=0?'v-ok':'v-no';
  let t=(names[key]||key)+': $'+v.toFixed(2)+' — precio '+s+pct.toFixed(1)+'% '+(pct>=0?'por encima':'por debajo');
  return'<span class="iv '+cls+'" title="'+t+'">'+s+pct.toFixed(1)+'%</span>';
}
// Mini linea de tendencia (sparkline SVG) de los ultimos N cierres.
function _trendCloses(r,n){
  let o=_liteOhlc(r);
  if(!o||o.length<2)return null;
  let k=Math.min(n||30,o.length);
  return o.slice(-k).map(b=>b.close).filter(v=>v!=null&&!isNaN(v));
}
function trendSparkCell(r,nDays,label){
  nDays=nDays||30;label=label||nDays+' dias';
  let cl=_trendCloses(r,nDays);
  if(!cl||cl.length<2)return '<span class="tspark-na">--</span>';
  // Downsample: 252 cierres x 200 filas inflan el DOM; ~60 puntos dibujan igual
  if(cl.length>60){
    let ds=[],m=60;
    for(let i=0;i<m;i++)ds.push(cl[Math.round(i*(cl.length-1)/(m-1))]);
    cl=ds;
  }
  let min=Math.min(...cl),max=Math.max(...cl),rng=(max-min)||1;
  let W=80,H=20,pad=2,n=cl.length;
  let pts=cl.map((v,i)=>{
    let x=pad+i*(W-2*pad)/(n-1);
    let y=pad+(1-(v-min)/rng)*(H-2*pad);
    return x.toFixed(1)+','+y.toFixed(1);
  });
  let up=cl[n-1]>=cl[0];
  let col=up?'#0b7a4b':'#c22436';
  let pct=((cl[n-1]-cl[0])/cl[0]*100);
  let area='2,'+H+' '+pts.join(' ')+' '+(W-2)+','+H;
  // title NO es atributo valido en SVG (requiere un hijo <title>): como atributo
  // del <svg> el tooltip no aparecia en ningun navegador.
  let tip=(pct>=0?'+':'')+pct.toFixed(1)+'% en '+label;
  return '<svg class="trend-spark" viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none">'+
    '<title>'+_mpEsc(tip)+'</title>'+
    '<polygon points="'+area+'" fill="'+col+'" opacity="0.08"/>'+
    '<polyline points="'+pts.join(' ')+'" fill="none" stroke="'+col+'" stroke-width="1.5" vector-effect="non-scaling-stroke"/>'+
    '</svg>';
}
function _trendPct(r,nDays){
  let cl=_trendCloses(r,nDays||30);
  if(!cl||cl.length<2)return null;
  return (cl[cl.length-1]-cl[0])/cl[0];
}
let _sortCol='vol'; // default sort by dollar volume
let _sortDir='desc';
let _stockSearch='';
function filterStockList(val){
  _stockSearch=(val||'').trim().toLowerCase();
  document.getElementById('stock-search-clear').classList.toggle('show',!!_stockSearch);
  if(_data)_renderStockList(_data);
}
function _matchesSearch(sym,r,q){
  if(!q)return true;
  if(sym.toLowerCase().includes(q))return true;
  let nm=r&&r.ext&&r.ext.name?r.ext.name.toLowerCase():'';
  return nm.includes(q);
}

function _getSortVal(r,col){
  if(!r)return null;
  let mas=(_liteMas(r)||{});
  let vals=r.values||{};
  let konc=vals.koncorde||{};
  switch(col){
    case 'sym':return r.symbol||'';
    case 'price':return r.price||0;
    case 'signal':{let l=r.signal_label||'';if(r.signal==='BUY')return l.includes('FUERTE')?7:6;if(r.signal==='SELL')return l.includes('FUERTE')?5:4;if(l.includes('INMINENTE'))return 3;if(l.includes('VIRANDO'))return 2;return 1;}
    case 'strength':return r.strength||0;
    case 'sma200':return mas.sma200_val!=null&&r.price?((r.price-mas.sma200_val)/mas.sma200_val*100):null;
    case 'sma100':return mas.sma100_val!=null&&r.price?((r.price-mas.sma100_val)/mas.sma100_val*100):null;
    case 'sma50':return mas.sma50_val!=null&&r.price?((r.price-mas.sma50_val)/mas.sma50_val*100):null;
    case 'sma20':return mas.sma20_val!=null&&r.price?((r.price-mas.sma20_val)/mas.sma20_val*100):null;
    case 'ema9':return mas.ema9_val!=null&&r.price?((r.price-mas.ema9_val)/mas.ema9_val*100):null;
    case 'macd':return vals.macd?vals.macd.hist:null;
    case 'rsi':return vals.rsi!=null?vals.rsi:null;
    case 'konc':return konc.marron!=null?konc.marron:null;
    case 'cond':return r.conditions_met||0;
    case 'conf':return r.confidence!=null?r.confidence:null;
    case 'buy_ret':return r.buy_avg_return!=null?r.buy_avg_return:null;
    case 'sell_ret':return r.sell_avg_return!=null?r.sell_avg_return:null;
    case 'trend':return _trendPct(r);
    case 'trend1y':return _trendPct(r,252);
    case 'beta':return r.ext&&r.ext.beta!=null?r.ext.beta:null;
    case 'rvol':return r.ext&&r.ext.rvol!=null?r.ext.rvol:null;
    case 'analyst':return r.ext&&r.ext.an_target!=null&&r.price?(r.ext.an_target/r.price-1)*100:null;
    case 'insiders':return r.ext&&(r.ext.ins_buys!=null||r.ext.ins_sells!=null)?(r.ext.ins_buys||0)-(r.ext.ins_sells||0):null;
    case 'short_int':return r.ext&&r.ext.short_pct!=null?r.ext.short_pct:null;
    case 'vol':return r.dollar_vol||0;
    default:return 0;
  }
}

function sortEntries(entries){
  return Object.keys(entries).sort((a,b)=>{
    // El ticker es la CLAVE del dict: los entries de /api/data no traen campo
    // "symbol", asi que _getSortVal devolvia '' para todos y el sort no hacia nada.
    if(_sortCol==='sym')return _sortDir==='asc'?a.localeCompare(b):-a.localeCompare(b);
    let ra=entries[a],rb=entries[b];
    if(!ra&&!rb)return 0;if(!ra)return 1;if(!rb)return-1;
    let va=_getSortVal(ra,_sortCol);
    let vb=_getSortVal(rb,_sortCol);
    if(va==null&&vb==null)return 0;if(va==null)return 1;if(vb==null)return-1;
    return _sortDir==='asc'?(va-vb):-(va-vb);
  });
}

function sortListBy(col){
  if(_sortCol===col){_sortDir=_sortDir==='asc'?'desc':'asc';}
  else{_sortCol=col;_sortDir=(col==='sym'?'asc':'desc');}
  // Update header arrows
  document.querySelectorAll('#list-header .sort-arrow').forEach(e=>e.remove());
  let span=document.querySelector('#list-header [data-col="'+col+'"]');
  if(span){
    let arrow=document.createElement('span');
    arrow.className='sort-arrow';
    arrow.textContent=_sortDir==='asc'?'\u25B2':'\u25BC';
    span.appendChild(arrow);
  }
  if(_data)update();
}
function sl(arr,n){if(!arr||arr.length<=n)return arr;return arr.slice(-n);}

/* === CHART MANAGEMENT === */
function destroyDetailCharts(idx){scDestroy(_scReg['scan_'+idx]);_scReg['scan_'+idx]=null;delete _charts[idx];}

/* ========================================================================
   SYNCED CHART STACK  (candle + MACD + RSI + Koncorde, Lightweight Charts)
   Un solo motor reutilizable: 4 paneles apilados que comparten eje de tiempo,
   rango visible y crosshair. Al mover el cursor sobre cualquier panel se
   marcan los otros y se muestran los valores de cada indicador en ese instante.
   ------------------------------------------------------------------------
   Contrato de datos (todo index-parallel a ohlc):
     data = {ohlc:[{time,open,high,low,close}], mas:{sma200:[],...}|null,
             macd:{hist:[],macd:[],signal:[]}|null, rsi:[]|null,
             koncorde:{verde:[],marron:[],azul:[],media:[]}|null, timeVis:bool}
   ======================================================================== */
const SC_MA_COLORS={sma200:'#c22436',sma100:'#c2570b',sma50:'#d4a017',sma20:'#2563eb',ema9:'#7c3aed'};
const SC_MA_LEGEND='<span><i style="background:#c22436"></i>SMA200</span><span><i style="background:#c2570b"></i>SMA100</span><span><i style="background:#d4a017"></i>SMA50</span><span><i style="background:#2563eb"></i>SMA20</span><span><i style="background:#7c3aed"></i>EMA9</span>';
const SC_LEGEND_FULL='<span><i style="background:#2563eb"></i>Tu costo</span><span style="color:#2563eb;font-weight:700">&#9650; Compra</span><span><i style="background:#0b7a4b"></i>Target</span><span><i style="background:#c22436"></i>Stop</span>'+SC_MA_LEGEND;
const SC_LEGEND_REC='<span><i style="background:#2563eb"></i>Entrada</span><span><i style="background:#0b7a4b"></i>Target</span><span><i style="background:#c22436"></i>Stop</span>'+SC_MA_LEGEND;
const SC_LEGEND_TRADE='<span style="color:#0b7a4b;font-weight:700">&#9650; BUY</span><span style="color:#c22436;font-weight:700">&#9660; SELL</span><span><i style="background:#2563eb"></i>Entrada</span><span><i style="background:#d4a017"></i>SMA50</span><span><i style="background:#2563eb"></i>SMA20</span>';
const SC_INTRADAY={'1M':'1h','1W':'30m','1D':'15m'};
const SC_DAILY_BARS={'ALL':99999,'5Y':1300,'1Y':252,'3M':63};
let _scReg={};     // key -> group
let _scIntra={};   // sym_apiP -> payload {ohlc,macd,rsi,koncorde}

function _scN(x){return (x==null||isNaN(x))?'–':(+x).toFixed(2);}
function _scRi(lab,v,col){return '<span class="sc-ri"><b style="color:'+col+'">'+lab+'</b> '+_scN(v)+'</span>';}

function _scLine(times,arr){
  let out=[];
  for(let i=0;i<times.length;i++){let v=arr?arr[i]:null;out.push((v==null||isNaN(v))?{time:times[i]}:{time:times[i],value:v});}
  return out;
}
function _scHist(times,arr,posC,negC){
  let out=[];
  for(let i=0;i<times.length;i++){let v=arr?arr[i]:null;
    if(v==null||isNaN(v)){out.push({time:times[i]});}
    else{out.push({time:times[i],value:v,color:v>=0?posC:negC});}}
  return out;
}

/* Primitive: bandas horizontales sombreadas (zonas de sobrecompra/sobreventa).
   LW no soporta bandas nativas; se dibujan sobre el canvas del panel, detrás de
   la serie. bands = [{from, to, color}] en precio. */
// Recuadros PUNTEADOS que resaltan las velas que FORMAN un patron de velas
// japonesas. SOLO el recuadro — el nombre y el significado van en el tooltip
// del hover (texto dibujado encima del chart resultaba ilegible).
// boxes=[{i0,i1,lo,hi,fill,stroke}] con i = indices logicos ENTEROS.
// GOTCHA LW 4.1: logicalToCoordinate NO acepta fraccionarios (devuelve 0) y
// dentro del draw() del render pass tampoco es confiable — las coordenadas se
// calculan en updateAllViews() con logicos enteros y medio-ancho de barra en
// pixeles, y draw() solo pinta lo cacheado.
function _scBoxOverlay(boxes){
  let _series=null,_chart=null,_px=[];
  function _recalc(){
    _px=[];
    if(!_series||!_chart)return;
    for(let b of boxes){
      try{
        let ts=_chart.timeScale();
        let xa=ts.logicalToCoordinate(b.i0);
        let xb=ts.logicalToCoordinate(b.i1);
        let xn=ts.logicalToCoordinate(b.i1+1);
        let y0=_series.priceToCoordinate(b.hi);
        let y1=_series.priceToCoordinate(b.lo);
        if(xa==null||xb==null||y0==null||y1==null)continue;
        let half=(xn!=null&&xn>xb)?(xn-xb)/2:3;
        let x0=xa-half,x1=xb+half;
        // Ancho minimo: 1-3 velas en 1Y son pocos px — el recuadro debe verse
        let MINW=14;
        if(x1-x0<MINW){let c=(x0+x1)/2;x0=c-MINW/2;x1=c+MINW/2;}
        _px.push({x0:x0,x1:x1,y0:y0,y1:y1,fill:b.fill,stroke:b.stroke});
      }catch(e){}
    }
  }
  return {
    attached(p){_series=p.series;_chart=p.chart;},
    detached(){_series=null;_chart=null;},
    updateAllViews(){_recalc();},
    paneViews(){
      return [{
        zOrder(){return 'bottom';},
        renderer(){
          return {draw(target){
            target.useMediaCoordinateSpace(function(scope){
              let ctx=scope.context;
              for(let p of _px){
                if(p.x1<0||p.x0>scope.mediaSize.width)continue;
                ctx.fillStyle=p.fill;ctx.strokeStyle=p.stroke;ctx.lineWidth=1.5;
                ctx.setLineDash([4,3]);
                ctx.beginPath();
                if(ctx.roundRect)ctx.roundRect(p.x0,p.y0,p.x1-p.x0,p.y1-p.y0,3);
                else ctx.rect(p.x0,p.y0,p.x1-p.x0,p.y1-p.y0);
                ctx.fill();ctx.stroke();
                ctx.setLineDash([]);
              }
            });
          }};
        }
      }];
    }
  };
}

// Etiquetas de texto dibujadas sobre el panel de velas (estilo investing.com:
// el nombre de la figura y los % de Fibonacci se leen directo en el grafico).
// labels=[{idx,price,text,color,bold}] con idx = indice logico de barra; si la
// barra quedo fuera de la vista por la izquierda, la etiqueta se ancla al borde.
function _scTextLabels(labels){
  let _series=null,_chart=null;
  return {
    attached(p){_series=p.series;_chart=p.chart;},
    detached(){_series=null;_chart=null;},
    updateAllViews(){},
    paneViews(){
      return [{
        zOrder(){return 'top';},
        renderer(){
          return {draw(target){
            if(!_series||!_chart)return;
            target.useMediaCoordinateSpace(function(scope){
              let ctx=scope.context;
              ctx.textBaseline='bottom';
              for(let L of labels){
                let y=_series.priceToCoordinate(L.price);
                if(y==null||y<10||y>scope.mediaSize.height-2)continue;
                let x=null;
                try{x=_chart.timeScale().logicalToCoordinate(L.idx);}catch(e){}
                if(x==null||x<4)x=4;
                if(x>scope.mediaSize.width-80)x=scope.mediaSize.width-80;
                ctx.font=(L.bold?'700 11px':'600 10px')+' -apple-system,system-ui,sans-serif';
                ctx.strokeStyle='rgba(255,255,255,0.88)';ctx.lineWidth=3;ctx.lineJoin='round';
                ctx.strokeText(L.text,x,y-2);
                ctx.fillStyle=L.color||'#7c3aed';
                ctx.fillText(L.text,x,y-2);
              }
            });
          }};
        }
      }];
    }
  };
}

function _scZoneBands(bands){
  let _series=null;
  return {
    attached(p){_series=p.series;},
    detached(){_series=null;},
    updateAllViews(){},
    paneViews(){
      return [{
        zOrder(){return 'bottom';},
        renderer(){
          return {draw(target){
            if(!_series)return;
            target.useBitmapCoordinateSpace(function(scope){
              let ctx=scope.context;
              for(let b of bands){
                let y1=_series.priceToCoordinate(b.from);
                let y2=_series.priceToCoordinate(b.to);
                if(y1==null||y2==null)continue;
                let top=Math.min(y1,y2)*scope.verticalPixelRatio;
                let h=Math.abs(y2-y1)*scope.verticalPixelRatio;
                ctx.fillStyle=b.color;
                ctx.fillRect(0,top,scope.bitmapSize.width,h);
              }
            });
          }};
        }
      }];
    }
  };
}

function _scChart(el,h,timeVis,isBottom){
  return LightweightCharts.createChart(el,{
    width:el.clientWidth||600,height:h,
    layout:{background:{color:'#ffffff'},textColor:'#6d7480',fontSize:10,fontFamily:"'Inter',system-ui,sans-serif"},
    grid:{vertLines:{color:'#f0efe9'},horzLines:{color:'#f0efe9'}},
    crosshair:{mode:0,
      vertLine:{color:'#4262d977',width:1,labelBackgroundColor:'#4262d9',labelVisible:!!isBottom},
      horzLine:{color:'#4262d977',labelBackgroundColor:'#4262d9'}},
    timeScale:{borderColor:'#dcdad3',timeVisible:!!timeVis,visible:!!isBottom},
    rightPriceScale:{borderColor:'#dcdad3',minimumWidth:60},
    handleScroll:true,handleScale:true,
  });
}

function scDestroy(g){
  if(!g)return;
  try{if(g._ro)g._ro.disconnect();}catch(e){}
  (g.charts||[]).forEach(c=>{try{c.chart.remove();}catch(e){}});
  g.charts=[];
}

function scWindowDaily(chart,period){
  let bars=SC_DAILY_BARS[period]||252;
  let mas={};
  if(chart.mas){for(let k in chart.mas){let a=chart.mas[k];mas[k]=Array.isArray(a)?sl(a,bars):a;}}
  return {
    ohlc:sl(chart.ohlc,bars),
    mas:mas,
    macd:chart.macd?{hist:sl(chart.macd.hist,bars),macd:sl(chart.macd.macd,bars),signal:sl(chart.macd.signal,bars)}:null,
    rsi:chart.rsi?sl(chart.rsi,bars):null,
    koncorde:chart.koncorde?{verde:sl(chart.koncorde.verde,bars),marron:sl(chart.koncorde.marron,bars),azul:sl(chart.koncorde.azul,bars),media:sl(chart.koncorde.media,bars)}:null,
    // La serie se RECORTA igual que las demas. Sin esto quedaba con los 1.255
    // puntos completos contra un eje de 252 barras y `_scLine` zipea por
    // INDICE: la linea dibujaba 2021 sobre fechas de 2026 — un grafico
    // plausible y completamente falso. Los cuartiles NO se recortan: son los de
    // la ventana de 5 años (lo que mide el percentil) y no los de lo visible.
    conc:chart.conc?Object.assign({},chart.conc,{vals:sl(chart.conc.vals,bars)}):null,
    pe:chart.pe?Object.assign({},chart.pe,{vals:sl(chart.pe.vals,bars)}):null,
    timeVis:false,
  };
}

function _scRefitIfDegenerate(g){
  // Autocura: si el stack se construyo con el contenedor oculto/ancho 0 (ej.
  // tarjeta de Trades Históricos colapsada durante el fetch), fitContent se
  // pierde y queda el barSpacing default anclado a la derecha: la mayor parte
  // del panel vacia a la izquierda y las velas aplastadas en el borde. Se
  // detecta (>20% de slots vacios a la izquierda con el final visible) y se
  // re-encuadra cuando el ancho ya es real. No toca zoom/pan legitimos.
  try{
    let n=(g.times||[]).length;if(!n)return;
    let c0=g.charts[0];if(!c0||!c0.el||c0.el.clientWidth<=0)return;
    let r=c0.chart.timeScale().getVisibleLogicalRange();if(!r)return;
    if(r.from<-(n*0.2+5)&&r.to>=n-1.5){
      g.charts.forEach(c=>{try{if(c.el.clientWidth>0)c.chart.applyOptions({width:c.el.clientWidth});c.chart.timeScale().fitContent();}catch(e){}});
    }
  }catch(e){}
}

function _scEqualize(g){
  let apply=()=>{
    let mw=0;
    g.charts.forEach(c=>{try{let w=c.chart.priceScale('right').width();if(w>mw)mw=w;}catch(e){}});
    if(mw>0)g.charts.forEach(c=>{try{c.chart.applyOptions({rightPriceScale:{minimumWidth:Math.ceil(mw)}});}catch(e){}});
    _scRefitIfDegenerate(g);
  };
  setTimeout(apply,60);setTimeout(apply,300);
  let host=document.getElementById('sc_stack_'+g.key);
  if(host&&window.ResizeObserver){
    let ro=new ResizeObserver(()=>{
      g.charts.forEach(c=>{let el=c.el;if(el&&el.clientWidth>0){try{c.chart.applyOptions({width:el.clientWidth});}catch(e){}}});
      setTimeout(apply,30);
    });
    ro.observe(host);g._ro=ro;
  }
}

function _scLink(g){
  g._syncing=false;g._xs=false;
  g.charts.forEach(src=>{
    src.chart.timeScale().subscribeVisibleLogicalRangeChange(range=>{
      if(g._syncing||!range)return;g._syncing=true;
      g.charts.forEach(t=>{if(t!==src){try{t.chart.timeScale().setVisibleLogicalRange(range);}catch(e){}}});
      g._syncing=false;
    });
    src.chart.subscribeCrosshairMove(param=>{
      if(g._xs)return;g._xs=true;
      let t=param.time;
      let i=(t!=null&&g.timeIndex.has(t))?g.timeIndex.get(t):null;
      g.charts.forEach(c=>{if(c.roEl&&c.fmt)c.roEl.innerHTML=c.fmt(i);});
      g.charts.forEach(c=>{
        if(c===src){g._xs=g._xs;return;}
        if(t==null){try{c.chart.clearCrosshairPosition();}catch(e){}return;}
        let v=c.valAt?c.valAt(i):null;if(v==null||isNaN(v))v=0;
        try{c.chart.setCrosshairPosition(v,t,c.primary);}catch(e){}
      });
      g._xs=false;
    });
  });
}

function scBuild(key,data,decorate,heights){
  decorate=decorate||{};heights=heights||{};
  let hC=heights.candle||300,hI=heights.ind||108;
  let ohlc=data.ohlc||[];
  if(!ohlc.length){let cEl=document.getElementById('sc_candle_'+key);if(cEl)cEl.innerHTML='<div class="sc-nodata">Sin datos históricos disponibles.</div>';return null;}
  let times=ohlc.map(b=>b.time);
  let timeIndex=new Map();times.forEach((t,i)=>timeIndex.set(t,i));

  // Determinar paneles presentes (orden vertical) segun datos disponibles
  let hasM=data.macd&&data.macd.hist&&data.macd.hist.some(v=>v!=null);
  let hasR=data.rsi&&data.rsi.some(v=>v!=null);
  let hasK=data.koncorde&&data.koncorde.marron&&data.koncorde.marron.some(v=>v!=null);
  let specs=[{n:'candle',el:document.getElementById('sc_candle_'+key),ok:true}];
  specs.push({n:'macd',el:document.getElementById('sc_macd_'+key),ok:hasM});
  specs.push({n:'rsi',el:document.getElementById('sc_rsi_'+key),ok:hasR});
  specs.push({n:'konc',el:document.getElementById('sc_konc_'+key),ok:hasK});
  let hasC=data.conc&&data.conc.vals&&data.conc.vals.some(v=>v!=null);
  specs.push({n:'conc',el:document.getElementById('sc_conc_'+key),ok:hasC});
  let hasPE=data.pe&&data.pe.vals&&data.pe.vals.some(v=>v!=null);
  specs.push({n:'pe',el:document.getElementById('sc_pe_'+key),ok:hasPE});
  // Notas para paneles sin datos (intradía: Koncorde necesita ~255 barras)
  specs.forEach(s=>{if(s.el&&!s.ok){s.el.innerHTML=(s.n==='konc')?'<div class="sc-nodata">Koncorde requiere ~255 barras — no disponible en intradía.</div>':((s.n==='conc')?'<div class="sc-nodata">El ratio es una serie DIARIA — no se dibuja en intradía.</div>':((s.n==='pe')?'<div class="sc-nodata">El P/E es una serie DIARIA (y un ETF no reporta EPS) — no se dibuja acá.</div>':''));}});
  let panes=specs.filter(s=>s.el&&s.ok);
  let lastIdx=panes.length-1;

  let group={key:key,charts:[],timeIndex:timeIndex,times:times,_ro:null};

  panes.forEach((p,pi)=>{
    p.el.innerHTML='';
    let isBottom=(pi===lastIdx);
    let h=(p.n==='candle')?hC:hI;
    let chart=_scChart(p.el,h,!!data.timeVis,isBottom);
    let primary=null,valAt=null,fmt=null;

    if(p.n==='candle'){
      let cs=chart.addCandlestickSeries({upColor:'#0b7a4b',downColor:'#c22436',borderUpColor:'#0b7a4b',borderDownColor:'#c22436',wickUpColor:'#0b7a4b99',wickDownColor:'#c2243699'});
      // Velas con OHLC invalido (NaN del server llega como null, p.ej. la barra
      // parcial del dia en curso de yfinance) van como whitespace: conservan el
      // slot temporal (paneles alineados) sin envenenar el autoscale — una sola
      // vela null en LW deja el panel vacio y el eje sin ticks.
      let _vb=b=>b&&Number.isFinite(b.open)&&Number.isFinite(b.high)&&Number.isFinite(b.low)&&Number.isFinite(b.close);
      cs.setData(ohlc.map(b=>_vb(b)?b:{time:b.time}));
      if(data.mas){for(let name of['sma200','sma100','sma50','sma20','ema9']){let vals=data.mas[name];if(!vals||!vals.length)continue;
        let line=chart.addLineSeries({color:SC_MA_COLORS[name],lineWidth:1,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
        line.setData(_scLine(times,vals));}}
      // Se capturan referencias de cada linea (priceLine o serie superpuesta)
      // para el hover: resaltar la linea bajo el cursor + tooltip descriptivo.
      let hoverables=[];
      // Las priceLines de LW NO participan del autoescalado: en una posicion
      // bastante por debajo de su costo (p.ej. costo $42.62 con el precio en
      // $36.35) la linea "Costo Prom." quedaba FUERA del rango visible y
      // simplemente no se veia — parecia que no estaba dibujada. Las marcadas
      // `scale` fuerzan el rango para que siempre entren en la ventana.
      let _mustSee=(decorate.priceLines||[]).filter(pl=>{
        if(!pl||!pl.scale||pl.price==null||!(pl.price>0))return false;
        // Guarda contra unidades mezcladas (una prima de opcion viene x100):
        // estirar el eje 100x dejaria las velas aplastadas en una linea.
        let ref=(ohlc.length&&ohlc[ohlc.length-1]&&ohlc[ohlc.length-1].close)||0;
        return !ref||(pl.price<ref*10&&pl.price>ref*0.1);
      }).map(pl=>pl.price);
      if(_mustSee.length){
        try{cs.applyOptions({autoscaleInfoProvider:orig=>{
          let r=orig();
          if(!r||!r.priceRange)return r;
          let mn=r.priceRange.minValue,mx=r.priceRange.maxValue;
          for(let v of _mustSee){if(v<mn)mn=v;if(v>mx)mx=v;}
          return Object.assign({},r,{priceRange:{minValue:mn,maxValue:mx}});
        }});}catch(e){}
      }
      (decorate.priceLines||[]).forEach(pl=>{try{
        // Figuras/fib se forman en el grafico DIARIO (5y): en las vistas
        // intradia (1M/1W/1D) no se consideran — menos fiables en ese plazo
        if(data.timeVis&&pl.fig)return;
        let opts=Object.assign({},pl);delete opts.tip;delete opts.fig;delete opts.scale;
        let ref=cs.createPriceLine(opts);
        hoverables.push({kind:'pl',ref:ref,price:pl.price,w:pl.lineWidth||1,label:pl.title||'',tip:pl.tip||'',tipColor:pl.color});
      }catch(e){}});
      // Lineas superpuestas (canal de regresion, geometria de figuras):
      // decorate.lines=[{values,color,width,style,label,tip}] con values en el
      // eje DIARIO, alineadas al final del ohlc (right-align: son un sufijo del
      // mismo eje temporal; se recortan o paddean por la izquierda segun la
      // ventana del periodo). Solo en vistas diarias — en intradia el eje es otro.
      if(!data.timeVis)(decorate.lines||[]).forEach(ln=>{try{
        let vals=ln.values||[];
        if(vals.length>times.length)vals=vals.slice(vals.length-times.length);
        else if(vals.length<times.length)vals=new Array(times.length-vals.length).fill(null).concat(vals);
        let s=chart.addLineSeries({color:ln.color||'#88888866',lineWidth:ln.width||1,lineStyle:(ln.style!=null?ln.style:LightweightCharts.LineStyle.Dashed),priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
        s.setData(_scLine(times,vals));
        if(ln.label||ln.tip)hoverables.push({kind:'ln',ref:s,vals:vals,w:ln.width||1,label:ln.label||'',tip:ln.tip||'',tipColor:ln.color});
      }catch(e){}});
      if(decorate.markers&&decorate.markers.length){try{cs.setMarkers(decorate.markers);}catch(e){}}
      // Etiquetas de texto sobre el chart (nombre de figura, % de fib) —
      // decorate.labels=[{off,price,text,color,bold}] con off = barras desde hoy
      if(!data.timeVis&&decorate.labels&&decorate.labels.length){
        try{cs.attachPrimitive(_scTextLabels(decorate.labels.map(function(L){
          return {idx:times.length-1-(L.off||0),price:L.price,text:L.text,color:L.color,bold:L.bold};
        })));}catch(e){}
      }
      // Recuadros de patrones de velas: resaltan las 1-3 velas que forman el
      // patron; al pasar el cursor por el recuadro, el tooltip explica que
      // significa y si va a favor o en contra de la tesis
      let candleBoxes=[];
      if(!data.timeVis&&decorate.candleBoxes&&decorate.candleBoxes.length){
        candleBoxes=decorate.candleBoxes.map(function(b){
          return {i0:times.length-1-(b.off0||0),i1:times.length-1-(b.off1||0),
                  lo:b.lo,hi:b.hi,fill:b.fill,stroke:b.stroke,
                  kind:'box',ref:null,w:1,label:b.label||'',tip:b.tip||'',tipColor:b.stroke};
        });
        try{cs.attachPrimitive(_scBoxOverlay(candleBoxes));}catch(e){}
      }
      // Hover: al pararse sobre una linea se engrosa apenas y aparece un
      // tooltip con que es (nivel de figura, fib, target del sistema, etc.)
      if(hoverables.length||candleBoxes.length){
        let tipEl=document.createElement('div');tipEl.className='sc-figtip';p.el.appendChild(tipEl);
        let hovered=null;
        chart.subscribeCrosshairMove(function(param){
          let hit=null;
          try{
            if(param&&param.point&&param.point.y!=null){
              let pr=cs.coordinateToPrice(param.point.y);
              let pr2=cs.coordinateToPrice(param.point.y-6);
              if(pr!=null&&pr2!=null){
                let eps=Math.abs(pr2-pr);
                let idx=(param.time!=null&&timeIndex.has(param.time))?timeIndex.get(param.time):null;
                let bestD=1e18;
                for(let hv of hoverables){
                  let v=null;
                  if(hv.kind==='pl')v=hv.price;
                  else if(idx!=null){let off=times.length-hv.vals.length;let k=idx-off;if(k>=0&&k<hv.vals.length)v=hv.vals[k];}
                  if(v==null)continue;
                  let d=Math.abs(v-pr);
                  if(d<=eps*1.2&&d<bestD){bestD=d;hit=hv;}
                }
                if(!hit&&idx!=null){
                  for(let bx of candleBoxes){
                    if(idx>=bx.i0&&idx<=bx.i1&&pr>=bx.lo&&pr<=bx.hi){hit=bx;break;}
                  }
                }
              }
            }
          }catch(e){hit=null;}
          if(hit!==hovered){
            if(hovered&&hovered.ref){try{hovered.ref.applyOptions({lineWidth:hovered.w});}catch(e){}}
            hovered=hit;
            if(hovered&&hovered.ref){try{hovered.ref.applyOptions({lineWidth:hovered.w+1});}catch(e){}}
          }
          if(hovered&&param&&param.point){
            let _tt=(hovered.label?'<b>'+hovered.label+'</b>':'');
            if(hovered.tip&&hovered.tip!==hovered.label)_tt+=(hovered.label?'<br>':'')+hovered.tip;
            tipEl.innerHTML=_tt;
            tipEl.style.borderLeftColor=hovered.tipColor||'#7c3aed';
            tipEl.style.display='block';
            let x=param.point.x+14,y=param.point.y+12;
            if(x+tipEl.offsetWidth>p.el.clientWidth-8)x=Math.max(8,param.point.x-tipEl.offsetWidth-14);
            if(y+tipEl.offsetHeight>p.el.clientHeight-8)y=Math.max(8,param.point.y-tipEl.offsetHeight-12);
            tipEl.style.left=x+'px';tipEl.style.top=y+'px';
          }else{
            tipEl.style.display='none';
          }
        });
      }
      primary=cs;valAt=i=>{let b=ohlc[i];return b?b.close:null;};
      fmt=i=>{let b=(i!=null)?ohlc[i]:null;if(!b){for(let j=ohlc.length-1;j>=0;j--){if(_vb(ohlc[j])){b=ohlc[j];break;}}}if(!b)return '';return _scRi('O',b.open,'#6d7480')+_scRi('H',b.high,'#0b7a4b')+_scRi('L',b.low,'#c22436')+_scRi('C',b.close,'#111');};
    } else if(p.n==='macd'){
      let hist=chart.addHistogramSeries({priceLineVisible:false,lastValueVisible:false});
      hist.setData(_scHist(times,data.macd.hist,'#0b7a4bcc','#c22436cc'));
      hist.createPriceLine({price:0,color:'#00000033',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:false});
      let lM=chart.addLineSeries({color:'#0e7490',lineWidth:1.5,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});lM.setData(_scLine(times,data.macd.macd));
      let lS=chart.addLineSeries({color:'#c2570b',lineWidth:1.5,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});lS.setData(_scLine(times,data.macd.signal));
      primary=hist;valAt=i=>data.macd.hist[i];
      fmt=i=>{let j=(i!=null)?i:times.length-1;let hh=data.macd.hist[j];return _scRi('Hist',hh,(hh>=0?'#0b7a4b':'#c22436'))+_scRi('MACD',data.macd.macd[j],'#0e7490')+_scRi('Señal',data.macd.signal[j],'#c2570b');};
    } else if(p.n==='rsi'){
      let anchor=chart.addLineSeries({color:'rgba(0,0,0,0)',lineWidth:1,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
      anchor.setData([{time:times[0],value:0},{time:times[times.length-1],value:100}]);
      let l=chart.addLineSeries({color:'#7c3aed',lineWidth:2,priceLineVisible:false,lastValueVisible:false});
      // Zonas sombreadas: sobreventa (<30, verde) y sobrecompra (>70, roja)
      try{l.attachPrimitive(_scZoneBands([{from:0,to:30,color:'rgba(11,122,75,0.11)'},{from:70,to:100,color:'rgba(194,36,54,0.11)'}]));}catch(e){}
      l.setData(_scLine(times,data.rsi));
      l.createPriceLine({price:70,color:'#c2243677',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'70'});
      l.createPriceLine({price:30,color:'#0b7a4b77',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'30'});
      primary=l;valAt=i=>data.rsi[i];
      fmt=i=>{let j=(i!=null)?i:times.length-1;let v=data.rsi[j];let col=(v==null)?'#888':(v>=70?'#c22436':(v<=30?'#0b7a4b':'#7c3aed'));return _scRi('RSI',v,col);};
    } else if(p.n==='conc'||p.n==='pe'){
      // UN SOLO panel para los dos indicadores de VALUACION/REGIMEN:
      //   conc = SPY/RSP (pulso): cuanto paga el indice ponderado por
      //          capitalizacion sobre el mismo indice con pesos iguales.
      //   pe   = P/E de la accion (escaner/recomendaciones/cartera).
      // Comparten forma de payload A PROPOSITO, asi que comparten dibujo: un
      // arreglo aca vale para los dos y no hay una segunda copia que se
      // desincronice. Se leen como el RSI — linea + bandas — pero las DOS
      // bandas van del MISMO color: marcan "fuera de la mitad central de su
      // propia historia", NO un lado. Que un P/E alto o una concentracion alta
      // sean bajistas no esta medido (para la concentracion esta medido que
      // NO predice nada a semanas, tools/medir_conc.py): son contexto.
      let cd=(p.n==='pe')?data.pe:data.conc;
      // El P/E va en LOG: su distribucion es muy asimetrica (NVDA va de 20 a
      // 546 en la misma ventana) y en lineal el pico aplasta todo el resto.
      // Ademas es la lectura correcta: de 50 a 100 es el mismo salto que de
      // 100 a 200. La concentracion se queda lineal (va de 2.6 a 3.7).
      if(p.n==='pe'){try{chart.priceScale('right').applyOptions({mode:LightweightCharts.PriceScaleMode.Logarithmic});}catch(e){}}
      let l=chart.addLineSeries({color:'#b45309',lineWidth:2,priceLineVisible:false,lastValueVisible:false});
      let _v=cd.vals.filter(v=>v!=null);
      let lo=Math.min.apply(null,_v),hi=Math.max.apply(null,_v),pad=(hi-lo)||1;
      // Las bandas se extienden MAS ALLA del rango de datos: el autoescalado de
      // LW agrega margen y una banda que termina en el maximo deja una franja
      // blanca arriba que parece un corte del sombreado. En log el borde de
      // abajo no puede ser <=0.
      let bandLo=(p.n==='pe')?Math.max(0.01,lo/2):(lo-pad);
      try{l.attachPrimitive(_scZoneBands([
        {from:cd.q3,to:(p.n==='pe')?hi*2:(hi+pad),color:'rgba(180,83,9,0.10)'},
        {from:bandLo,to:cd.q1,color:'rgba(180,83,9,0.10)'}]));}catch(e){}
      l.setData(_scLine(times,cd.vals));
      l.createPriceLine({price:cd.q3,color:'#b4530977',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'q3'});
      l.createPriceLine({price:cd.med,color:'#00000033',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dotted,axisLabelVisible:true,title:'med'});
      l.createPriceLine({price:cd.q1,color:'#b4530977',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'q1'});
      primary=l;valAt=i=>cd.vals[i];
      fmt=i=>{let j=(i!=null)?i:times.length-1;let v=cd.vals[j];
        let zona=(v==null)?'':(v>=cd.q3?'por las nubes':(v<=cd.q1?'barato para su historia':'rango habitual'));
        // Los percentiles van rotulados "hoy" porque NO siguen al crosshair: el
        // valor de arriba es el de la barra bajo el cursor y estos son los de la
        // ultima rueda. Sin la palabra, parecen el percentil de la barra que se
        // esta mirando. En la concentracion son TRES ventanas: un percentil
        // solo miente (el mismo ratio da p9 contra 1 año y p76 contra 5).
        let pz=(cd.pcts&&cd.pcts.length)
          ?('<span class="sc-ri"><b style="color:#6d7480">hoy</b></span>'+
            cd.pcts.map(q=>'<span class="sc-ri" title="Percentil de HOY contra las ultimas '+
              q.ruedas+' ruedas ('+q.ventana+')"><b style="color:#6d7480">'+q.ventana+
              '</b> p'+q.pct+'</span>').join(''))
          // Sin P/E hoy: la empresa esta en perdidas. Decirlo es la unica
          // respuesta honesta — el ultimo P/E valido puede ser de hace meses.
          :(cd.sin_pe_hoy?'<span class="sc-ri"><b style="color:#6d7480">hoy</b> sin P/E (perdidas)</span>':'');
        return _scRi(cd.pair,v,'#b45309')+pz
          +(zona?('<span class="sc-ri"><b style="color:#6d7480">zona</b> '+zona+'</span>'):'');};
    } else { // koncorde
      let kd=data.koncorde;
      let hMar=chart.addHistogramSeries({priceLineVisible:false,lastValueVisible:false});
      hMar.setData(_scHist(times,kd.marron,'rgba(180,83,9,0.55)','rgba(180,83,9,0.38)'));
      hMar.createPriceLine({price:0,color:'#00000033',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:false});
      let hVer=chart.addHistogramSeries({priceLineVisible:false,lastValueVisible:false});
      hVer.setData(_scHist(times,kd.verde,'rgba(11,122,75,0.60)','rgba(11,122,75,0.42)'));
      let lA=chart.addLineSeries({color:'#2563eb',lineWidth:2,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});lA.setData(_scLine(times,kd.azul));
      let lMed=chart.addLineSeries({color:'#c22436',lineWidth:1.5,lineStyle:LightweightCharts.LineStyle.Dashed,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});lMed.setData(_scLine(times,kd.media));
      primary=hMar;valAt=i=>kd.marron[i];
      fmt=i=>{let j=(i!=null)?i:times.length-1;return _scRi('Verde',kd.verde[j],'#0b7a4b')+_scRi('Marrón',kd.marron[j],'#b45309')+_scRi('Azul',kd.azul[j],'#2563eb')+_scRi('Media',kd.media[j],'#c22436');};
    }
    // Eventos (BUY/SELL) en paneles de indicadores (el candle usa decorate.markers)
    if(decorate.events&&decorate.events.length&&p.n!=='candle'&&primary&&primary.setMarkers){try{primary.setMarkers(decorate.events);}catch(e){}}

    chart.timeScale().fitContent();
    let roEl=document.getElementById('sc_ro_'+p.n+'_'+key);
    group.charts.push({name:p.n,chart:chart,primary:primary,valAt:valAt,fmt:fmt,roEl:roEl,el:p.el});
  });

  _scLink(group);
  group.charts.forEach(c=>{if(c.roEl&&c.fmt)c.roEl.innerHTML=c.fmt(null);});
  _scEqualize(group);
  return group;
}

/* Alto nivel: resuelve datos diarios/intradía (fetch on-demand) y construye el stack. */
// Los patrones de CORTO plazo (velas japonesas, banderas, divergencias) son
// ilegibles y poco significativos en vistas largas: 3 velas en 5Y son 3px.
// En ALL/5Y se dibuja SOLO la estructura mayor (dobles/triples, HCH, rupturas,
// fib); en 3M/1Y se dibuja todo. En intradia no se dibuja nada (ver scBuild).
const SC_LONG_VIEWS={'ALL':1,'5Y':1};
function _scScaleFilter(dec,period){
  if(!dec||!SC_LONG_VIEWS[period])return dec||{};
  let keep=a=>(a||[]).filter(x=>!x||!x.short);
  return {priceLines:keep(dec.priceLines),lines:keep(dec.lines),
          labels:keep(dec.labels),markers:keep(dec.markers),
          candleBoxes:[],events:dec.events};
}

function scRenderStack(cfg){
  scDestroy(_scReg[cfg.key]);_scReg[cfg.key]=null;
  let period=cfg.period;
  if(SC_INTRADAY[period]){
    let apiP=SC_INTRADAY[period],ck=cfg.symbol+'_'+apiP;
    let hit=_scIntra[ck];
    // TTL: sin el, las barras intradia quedaban congeladas en el primer fetch
    // aunque la pestaña siguiera abierta todo el dia.
    if(hit&&(Date.now()-hit.ts)>REFRESH_MS){hit=null;delete _scIntra[ck];}
    if(hit){
      let d=hit.data;
      _scReg[cfg.key]=scBuild(cfg.key,{ohlc:d.ohlc||[],mas:null,macd:d.macd||null,rsi:d.rsi||null,koncorde:d.koncorde||null,timeVis:true},cfg.decorate,cfg.heights);
    } else {
      let cEl=document.getElementById('sc_candle_'+cfg.key);if(cEl)cEl.innerHTML='<div class="sc-nodata">Cargando '+apiP+'…</div>';
      fetch('/api/bars/'+cfg.symbol+'/'+apiP).then(r=>r.json()).then(d=>{
        // no cachear respuestas sin velas (un fallo transitorio de /api/bars
        // dejaba ese simbolo vacio de forma permanente hasta recargar)
        if(d&&d.ohlc&&d.ohlc.length)_scIntra[ck]={ts:Date.now(),data:d};
        if(!cfg.getPeriod||cfg.getPeriod()===period){
          if(d&&d.ohlc&&d.ohlc.length)scRenderStack(cfg);
          else if(cEl)cEl.innerHTML='<div class="sc-nodata">Sin datos intradia disponibles.</div>';
        }
      }).catch(e=>{
        console.error('sc intraday',e);
        if(cEl)cEl.innerHTML='<div class="sc-nodata">Error cargando barras intradia.</div>';
      });
    }
  } else {
    let ch=cfg.chart;
    if(ch&&ch.ohlc&&ch.ohlc.length>=5){
      _scReg[cfg.key]=scBuild(cfg.key,scWindowDaily(ch,period),_scScaleFilter(cfg.decorate,period),cfg.heights);
    } else {
      let cEl=document.getElementById('sc_candle_'+cfg.key);if(cEl)cEl.innerHTML='<div class="sc-nodata">Sin datos históricos disponibles.</div>';
    }
  }
}

/* Markup del stack (compartido por los 6 sitios). */
function scPaneHTML(title,elId,roId,tall){
  return '<div class="sc-pane'+(tall?' sc-pane-candle':'')+'">'
    +'<div class="sc-pane-hd"><span class="sc-pane-tt">'+title+'</span><span class="sc-ro" id="'+roId+'"></span></div>'
    +'<div class="sc-pane-body" id="'+elId+'"></div></div>';
}
// `opts.conc` agrega el panel de CONCENTRACION. Lo pide SOLO el pulso: el
// ratio SPY/RSP es del MERCADO, no del simbolo, asi que debajo del grafico de
// una accion seria el mismo dibujo repetido 100 veces sin decir nada de ella.
// El panel de P/E solo se dibuja si el simbolo TIENE serie: un ETF no reporta
// EPS, una empresa en perdidas no tiene P/E, y el cache del EPS puede estar
// todavia frio. En cualquiera de los tres casos el panel no se arma, en vez de
// estrenar un recuadro vacio.
// El chart de una tarjeta, de UNA sola fuente. Las tarjetas de recomendacion
// y las fichas de cartera prefieren el chart del escaner (5Y completo) y solo
// caen a su propio chart pre-sliceado si el simbolo no esta ahi.
//
// BUG QUE ORIGINO ESTO (2026-11): `_hasPE` preguntaba por `r.chart` mientras
// el stack dibujaba desde `_data.results[sym].chart`. Los payloads de
// `compute_top3` y de la ficha de cartera NO llevan `chart` (mandan
// `chart_ohlc`, `chart_macd`, ... pre-sliceados), asi que `_hasPE` daba
// SIEMPRE false y el panel de P/E no se estrenaba nunca en Top
// Recomendaciones, Mi Cartera ni Ordenes pendientes — con el dato ahi al
// lado. Solo andaba en el escaner, donde la fila ES el analisis. Es el mismo
// defecto que `universe_items` ya documenta del lado del server: dos lectores
// del mismo estado que no coinciden sobre la fuente de verdad. Preguntar y
// dibujar salen ahora de la misma funcion y no pueden divergir.
function _chartFor(sym,rec){
  try{
    let f=(_data&&_data.results)?_data.results[sym]:null;
    if(!f&&_etfData&&_etfData.results)f=_etfData.results[sym];
    let cc=_cachedChart(sym);if(cc)return cc;
    if(f&&f.chart)return f.chart;
    if(rec&&rec.chart)return rec.chart;
    if(rec&&rec.chart_ohlc)return {ohlc:rec.chart_ohlc,mas:rec.chart_mas||{},
      macd:rec.chart_macd,rsi:rec.chart_rsi,koncorde:rec.chart_koncorde,
      pe:rec.chart_pe||null};
  }catch(e){}
  return null;
}
function _hasPE(sym,rec){try{let c=_chartFor(sym,rec);if(c&&c.pe&&c.pe.vals&&c.pe.vals.length)return true;
  let l=_liteOf(_rowFor(sym));return !!(l&&l.has_pe);}catch(e){return false;}}

// === CHART BAJO DEMANDA (2026-12) ===
// Las filas de /api/data y /api/etf-data ya NO traen el chart: mandarlo eran
// ~350 KB por simbolo, ~38 MB por refresco por pestaña, armados dentro del
// loop de gevent del cloud (~1,7 s de servidor tomado por llamada). La fila
// trae `lite` (ultimos cierres, valor actual de las medias, cola de RSI, si
// tiene P/E y una firma `v`) y el chart completo se pide al expandir, se
// cachea por firma y alimenta a `_chartFor` — los 6 stacks lo leen de ahi.
let _chartCache={},_chartReq={},_chartTried={};
function _rowFor(sym){
  let f=(_data&&_data.results)?_data.results[sym]:null;
  if(!f&&_etfData&&_etfData.results)f=_etfData.results[sym];
  return f||null;
}
function _rowVer(sym){let f=_rowFor(sym);return f&&f.lite?(f.lite.v||''):null;}
function _cachedChart(sym){
  let c=_chartCache[sym];if(!c)return null;
  let v=_rowVer(sym);if(v&&c.v!==v)return null;   // la serie cambio: refetch
  return c.chart;
}
function _ensureChart(sym){
  let c=_cachedChart(sym);if(c)return Promise.resolve(c);
  if(_chartReq[sym])return _chartReq[sym];
  let v=_rowVer(sym)||'';
  let pr=fetch('/api/chart/'+encodeURIComponent(sym)+'?v='+encodeURIComponent(v))
    .then(r=>r.ok?r.json():null)
    .then(j=>{if(j&&j.chart){_chartCache[sym]={chart:j.chart,v:j.v||v};return j.chart;}return null;})
    .catch(()=>null)
    .finally(()=>{delete _chartReq[sym];});
  _chartReq[sym]=pr;return pr;
}
// true = el chart se esta pidiendo y `again` re-dibuja cuando llegue. Si el
// simbolo no tiene fila en el escaner (no hay de donde pedirlo) o ya se
// intento para esta firma y fallo, deja seguir con lo que haya (el payload
// propio de la tarjeta), en vez de quedar en blanco o reintentar en loop.
function _chartGate(sym,again){
  if(_cachedChart(sym)||!_rowFor(sym))return false;
  let v=_rowVer(sym);
  if(_chartTried[sym]===v)return false;
  _ensureChart(sym).then(()=>{_chartTried[sym]=v;again();});
  return true;
}
function _liteOf(r){
  if(!r)return null;
  if(r.lite)return r.lite;
  let ch=r.chart;if(!ch)return null;   // server viejo: deriva lo mismo del chart
  return {closes:(ch.ohlc||[]).slice(-252).map(b=>b?b.close:null),mas:ch.mas||{},
    rsi:(ch.rsi||[]).slice(-20),has_pe:!!(ch.pe&&ch.pe.vals&&ch.pe.vals.length),v:''};
}
function _liteOhlc(r){let l=_liteOf(r);return l&&l.closes?l.closes.map(c=>({close:c})):null;}
function _liteMas(r){let l=_liteOf(r);return l?(l.mas||null):null;}
function _liteRsi(r){let l=_liteOf(r);return l&&l.rsi&&l.rsi.length?l.rsi:null;}

function scStackHTML(key,legendHTML,opts){
  opts=opts||{};
  return '<div class="sc-stack" id="sc_stack_'+key+'">'
    +scPaneHTML('Precio','sc_candle_'+key,'sc_ro_candle_'+key,true)
    +(legendHTML?('<div class="sc-legend">'+legendHTML+'</div>'):'')
    +scPaneHTML('MACD (12,26,9)','sc_macd_'+key,'sc_ro_macd_'+key,false)
    +scPaneHTML('RSI (14)','sc_rsi_'+key,'sc_ro_rsi_'+key,false)
    +scPaneHTML('Koncorde','sc_konc_'+key,'sc_ro_konc_'+key,false)
    +(opts.conc?scPaneHTML('Concentración (SPY/RSP)','sc_conc_'+key,'sc_ro_conc_'+key,false):'')
    +(opts.pe?scPaneHTML('P/E histórico','sc_pe_'+key,'sc_ro_pe_'+key,false):'')
    +'</div>';
}

/* === RENDER CHARTS FOR A DETAIL === */
function renderDetailCharts(idx,sym,period){
  if(!_data)return;let r=_data.results[sym];if(!r)return;
  if(_chartGate(sym,()=>renderDetailCharts(idx,sym,_periods[idx]||period)))return;
  let ch=_chartFor(sym,r);if(!ch||!ch.ohlc)return;
  scRenderStack({key:'scan_'+idx,symbol:sym,chart:ch,period:period,
    decorate:{priceLines:_patternPriceLines(r),lines:_figDrawLines(r.pattern).concat(_fibDrawLines(r.fib)),markers:_figDrawMarkers(r.pattern,ch.ohlc).concat(_candleMarkers(r.candles,ch.ohlc)).sort((a,b)=>a.time<b.time?-1:1),labels:_figLabels(r.pattern).concat(_fibLabels(r.fib)),candleBoxes:_candleBoxes(r.candles,ch.ohlc,r.signal_label)},heights:{candle:300,ind:106},getPeriod:()=>_periods[idx]});
  _charts[idx]=1;
}

function setPeriod(idx,sym,period){
  _periods[idx]=period;
  let btns=document.querySelectorAll('#pb_'+idx+' .period-btn');
  btns.forEach(b=>{b.classList.toggle('active',b.dataset.p===period);});
  renderDetailCharts(idx,sym,period);
}

// ─── TOP 3 ACCORDION — Chart Management ───
let _recDetailCharts={};
let _top3Data=[];
let _top3AsOfRef='';
let _recPeriods={};   // {idx: '3M'}

function destroyRecDetailCharts(idx){
  scDestroy(_scReg['rec_'+idx]);_scReg['rec_'+idx]=null;
  delete _recDetailCharts[idx];
}

function destroyAllRecCharts(){
  for(let idx in _recDetailCharts)destroyRecDetailCharts(idx);
  _recDetailCharts={};
}

function fmtMktCap(v){if(v==null)return'N/A';if(v>=1e12)return'$'+(v/1e12).toFixed(1)+'T';if(v>=1e9)return'$'+(v/1e9).toFixed(1)+'B';return'$'+(v/1e6).toFixed(0)+'M';}

// Arma la fila de research (analistas+earnings | insiders | fundamentales)
// omitiendo los paneles vacios. Los ETFs no traen analistas/insiders, asi que
// esos recuadros ya no quedan grises y vacios; la grilla auto-fit se reacomoda.
function recWhy(t){return t?'<div class="rec-why">'+t+'</div>':'';}
// Chips de figura tecnica + Fibonacci para la meta de tesis (tooltip = detalle)
function figChips(r){
  let h='';
  if(r&&r.pattern){
    let p=r.pattern;
    let _ctx=(p.tier==='contexto');
    let _contra=(p.direction==='alcista'||p.direction==='bajista')&&((p.direction==='bajista')!==_labelIsBearish(r.signal_label||r.signal||''));
    // CONTEXTO ya NO quiere decir "no sirve": desde que el gate es el IC y no el
    // punto estimado, aca cae tambien Bandera alcista, con un edge medido de
    // +15.3 y un IC que toca el cero. Afirmar que su objetivo es puro azar
    // seria falso — lo correcto es "no DEMOSTRADO". El IC viaja en la figura
    // justamente para poder decirlo con el numero al lado.
    let _ci=p.edge_ci, _ciTxt=(_ci&&_ci.length===2)?(' (IC95 '+_n(_ci[0],1)+' a '+_n(_ci[1],1)+')'):'';
    let _eTxt=(p.edge!=null?((p.edge>0?'+':'')+p.edge):'s/d');
    let _tt=String(p.text||'')+(_contra?' · CONTRA la tesis actual: su objetivo medido apunta al lado opuesto y resta en el score.':'')+(_ctx?(' · Figura de CONTEXTO: no pesa en el score ni en el veredicto porque su edge NO esta demostrado — edge medido '+_eTxt+_ciTxt+' sobre 218 simbolos x 10 años. Un IC que toca el cero no dice que la figura sea mala: dice que con esta muestra no se distingue de cero. Sus niveles de ruptura y anulacion siguen sirviendo de referencia.'):(' · Figura VALIDADA: edge '+_eTxt+' puntos sobre el baseline aleatorio'+_ciTxt+', con IC95 de clusters que EXCLUYE el cero (218 simbolos x 10 años).'));
    h+='<span class="rec-thesis-fig" title="'+_tt.replace(/"/g,'&quot;')+'">'+p.name+' ('+p.status+(_ctx?', contexto':'')+')'+(_contra?' ⚠':'')+'</span>';
  }
  if(r&&r.fib&&r.fib.at){
    h+='<span class="rec-thesis-fig" title="'+String(r.fib.text||'').replace(/"/g,'&quot;')+'">Fib '+r.fib.at+'%</span>';
  }
  // Vela japonesa mas reciente (timing de entrada de corto); ⚠ si contradice la tesis
  if(r&&r.candles&&r.candles.length){
    let c=r.candles[0];
    let cls=c.direction==='alcista'?'vela-up':(c.direction==='bajista'?'vela-dn':'');
    let contra=(c.direction==='alcista'||c.direction==='bajista')&&((c.direction==='bajista')!==_labelIsBearish(r.signal_label||r.signal||''));
    let ttl=String(c.text||'')+(c.meaning?(' · '+c.meaning):'')+(contra?' · CONTRA la tesis actual: esperar confirmacion antes de ejecutar':'');
    h+='<span class="rec-thesis-fig rec-thesis-vela '+cls+'" title="'+ttl.replace(/"/g,'&quot;')+'">Vela: '+c.name+(c.status==='confirmada'?' ✓':(c.status==='por confirmar'?' ?':''))+(contra?' ⚠':'')+'</span>';
  }
  return h;
}
// Enruta los bullets del racional al componente del score que ALIMENTAN.
// El ruteo va por PREFIJO literal (los emite _generate_rationale) y en JS a
// proposito: el HTML es compartido con el cloud, asi que de este lado el
// espejo sale gratis. Hay test de que ningun bullet queda huerfano: si alguien
// cambia un prefijo, el bullet cae en 'contexto' y el test lo caza.
const _RAT_ROUTE=[
  [/^MACD /,'fuerza'], [/^RSI /,'fuerza'], [/^Koncorde /,'fuerza'],
  [/^Señal de /,'activa'], [/condiciones del sistema/,'activa'],
  [/^Backtest 5Y:/,'edge'],
  [/^Tendencia:/,'trend'],
  [/^Media mayor:/,'ma'],
  [/^Figura:/,'figura'], [/^Figura secundaria:/,'figura'], [/^Fibonacci:/,'figura'],
];
function _ratRoute(rat){
  let out={contexto:[]};
  for(let b of (rat||[])){
    let hit=_RAT_ROUTE.find(([re])=>re.test(b));
    let k=hit?hit[1]:'contexto';
    (out[k]=out[k]||[]).push(b);
  }
  return out;
}

let _scoSeq=0;
function toggleSco(id){
  // Mismo patron liviano que toggleThTrade/toggleOlabStrat: classList.toggle,
  // sin re-render. Re-renderizar aca destruiria los charts de la tarjeta padre.
  let r=document.getElementById(id);
  if(r)r.classList.toggle('open');
}

function scoreBreakdownHTML(sp,rationale){
  // Desglose de la formula del score. Las filas vienen del SERVIDOR
  // (_score_stock las llena junto al calculo) — reconstruirlas aca se
  // desincronizaria con la formula en el primer cambio de pesos.
  if(!sp||!sp.length)return '';
  let rat=_ratRoute(rationale);
  let esc=t=>String(t==null?'':t).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  let gid='sco'+(++_scoSeq);
  let h='<div class="sco"><div class="sco-t">Cómo se compone el Score '+
        '<span class="sco-hint">tocá cada fila para ver de dónde sale</span></div>';
  let ajustesAbierto=false;
  for(let i=0;i<sp.length;i++){
    let p=sp[i];
    let tot=(p.lab==='TOTAL'), neg=(p.pts<0);
    let base=(p.max!=null&&p.max>0&&!tot);
    // Separador entre los componentes con techo (suman 100) y los ajustes que
    // quedan fuera de esa escala. Sin esto, las filas sumaban hasta 106 debajo
    // de un TOTAL que decia "/ 100".
    if(!tot&&!base&&!ajustesAbierto){
      ajustesAbierto=true;
      h+='<div class="sco-sep">Ajustes <span>fuera de la escala de 100</span></div>';
    }
    let val=(p.pts>0&&!tot?'+':'')+p.pts.toFixed(1);
    let rid=gid+'_'+i;
    let bullets=(p.key&&rat[p.key])||[];
    let tieneDetalle=!!(p.what||p.why||bullets.length||(p.inputs||[]).length||p.caveat);
    h+='<div class="sco-r'+(tot?' sco-tot':'')+(tieneDetalle?' sco-c':'')+'" id="'+rid+'"'+
       (tieneDetalle?' onclick="toggleSco(\''+rid+'\')"':'')+'>';
    h+='<span class="sco-l">'+(tieneDetalle?'<i class="sco-ar">&#9656;</i>':'')+esc(p.lab)+'</span>';
    h+='<span class="sco-v'+(neg?' neg':'')+'">'+val+(p.max!=null?'<span class="sco-max"> / '+p.max+'</span>':'')+'</span>';
    if(base){
      h+='<span class="sco-bar"><i style="width:'+Math.max(0,Math.min(100,p.pts/p.max*100)).toFixed(0)+'%"></i></span>';
    }else if(!tot){
      // Ajuste sin techo: la barra es relativa a +-15, que es el rango que
      // pueden mover entre todos. Se dice, en vez de dejar una barra muda.
      h+='<span class="sco-bar'+(neg?' neg':'')+'" title="proporcion sobre los ±15 puntos que los ajustes pueden mover"><i style="width:'+Math.min(100,Math.abs(p.pts)/15*100).toFixed(0)+'%"></i></span>';
    }
    if(tieneDetalle){
      h+='<div class="sco-d">';
      if(p.what)h+='<div class="sco-d-s"><b>Qué mide.</b> '+esc(p.what)+'</div>';
      if(p.why)h+='<div class="sco-d-s"><b>En este caso.</b> '+esc(p.why)+'</div>';
      if((p.inputs||[]).length){
        h+='<div class="sco-d-h">De dónde sale</div>';
        for(let x of p.inputs)h+='<div class="sco-in"><span>'+esc(x.lab)+'</span><b>'+esc(x.val)+'</b></div>';
      }
      if(bullets.length){
        h+='<div class="sco-d-h">Lo que el análisis vio</div>';
        for(let b of bullets)h+='<div class="sco-rb">'+esc(b)+'</div>';
      }
      if(p.caveat)h+='<div class="sco-d-w"><b>Ojo.</b> '+esc(p.caveat)+'</div>';
      h+='</div>';
    }
    h+='</div>';
  }
  // Lo que el racional dice y NO entra en el score: no se esconde, pero se
  // rotula para que no se confunda con un insumo del ranking.
  if((rat.contexto||[]).length){
    let cid=gid+'_ctx';
    h+='<div class="sco-r sco-c sco-ctx" id="'+cid+'" onclick="toggleSco(\''+cid+'\')">';
    h+='<span class="sco-l"><i class="sco-ar">&#9656;</i>Contexto que no puntúa</span>';
    h+='<span class="sco-v"><span class="sco-max">'+rat.contexto.length+'</span></span>';
    h+='<div class="sco-d"><div class="sco-d-s">Niveles, fundamentales y datos de mercado: informan la decisión pero no mueven el Score.</div>';
    for(let b of rat.contexto)h+='<div class="sco-rb">'+esc(b)+'</div>';
    h+='</div></div>';
  }
  return h+'</div>';
}
function _objWhy(r){
  let parts=[];
  if(r.target_basis)parts.push(r.target_basis);
  if(r.expected_move_pct!=null)parts.push('mov. esperado ~'+r.expected_move_pct+'%');
  return parts.join(' · ');
}
function researchRow(fund,price){
  let c1=renderRecAnalystTargets(fund,price)+renderRecEarnings(fund);
  let c2=renderRecInsiderTrades(fund);
  let c3=renderRecFundamentals(fund);
  if(!c1&&!c2&&!c3)return'';
  let h='<div class="rec-research-row">';
  if(c1)h+='<div class="rec-research-panel">'+c1+'</div>';
  if(c2)h+='<div class="rec-research-panel">'+c2+'</div>';
  if(c3)h+=c3;   // rec-fund es su propia caja
  h+='</div>';
  return h;
}
function renderRecFundamentals(fund){
  if(!fund||Object.keys(fund).length===0)return'';
  let h='<div class="rec-fund"><div class="rec-lt">Datos Fundamentales</div><div class="rec-fund-grid">';
  let sector=fund.sector||'N/A';
  let industry=fund.industry||'N/A';
  h+='<div class="rec-fl"><span class="rec-fll">Sector</span><span class="rec-flv">'+sector+'</span></div>';
  h+='<div class="rec-fl"><span class="rec-fll">Industria</span><span class="rec-flv" style="font-size:10px">'+industry+'</span></div>';
  let pe=fund.trailing_pe;h+='<div class="rec-fl"><span class="rec-fll">P/E TTM</span><span class="rec-flv">'+(pe!=null?pe.toFixed(1):'N/A')+'</span></div>';
  let fpe=fund.forward_pe;h+='<div class="rec-fl"><span class="rec-fll">P/E Fwd</span><span class="rec-flv">'+(fpe!=null?fpe.toFixed(1):'N/A')+'</span></div>';
  let eps=fund.eps;h+='<div class="rec-fl"><span class="rec-fll">EPS</span><span class="rec-flv">'+(eps!=null?'$'+eps.toFixed(2):'N/A')+'</span></div>';
  h+='<div class="rec-fl"><span class="rec-fll">Mkt Cap</span><span class="rec-flv">'+fmtMktCap(fund.market_cap)+'</span></div>';
  let dy=fund.dividend_yield;h+='<div class="rec-fl"><span class="rec-fll">Div Yield</span><span class="rec-flv">'+(dy!=null?dy.toFixed(2)+'%':'N/A')+'</span></div>';
  let beta=fund.beta;h+='<div class="rec-fl"><span class="rec-fll">Beta</span><span class="rec-flv">'+(beta!=null?beta.toFixed(2):'N/A')+'</span></div>';
  let hi=fund.fifty_two_week_high;h+='<div class="rec-fl"><span class="rec-fll">52W Hi</span><span class="rec-flv" style="color:var(--buy)">'+(hi!=null?'$'+hi.toFixed(2):'N/A')+'</span></div>';
  let lo=fund.fifty_two_week_low;h+='<div class="rec-fl"><span class="rec-fll">52W Lo</span><span class="rec-flv" style="color:var(--sell)">'+(lo!=null?'$'+lo.toFixed(2):'N/A')+'</span></div>';
  // Additional ratios
  h+='</div><hr class="rec-ratio-divider"><div class="rec-fund-grid">';
  let roe=fund.roe;
  let roeCol=roe!=null?(roe>0.15?'var(--buy)':(roe>0?'var(--text)':'var(--sell)')):'';
  h+='<div class="rec-fl"><span class="rec-fll">ROE</span><span class="rec-flv"'+(roeCol?' style="color:'+roeCol+'"':'')+'>'+(roe!=null?(roe*100).toFixed(1)+'%':'N/A')+'</span></div>';
  let de=fund.debt_to_equity;
  let deCol=de!=null?(de<1?'var(--buy)':(de<2?'var(--text)':'var(--sell)')):'';
  h+='<div class="rec-fl"><span class="rec-fll">D/E</span><span class="rec-flv"'+(deCol?' style="color:'+deCol+'"':'')+'>'+(de!=null?de.toFixed(1):'N/A')+'</span></div>';
  let cr=fund.current_ratio;h+='<div class="rec-fl"><span class="rec-fll">Current R.</span><span class="rec-flv">'+(cr!=null?cr.toFixed(2):'N/A')+'</span></div>';
  let rg=fund.revenue_growth;
  let rgCol=rg!=null?(rg>0?'var(--buy)':'var(--sell)'):'';
  h+='<div class="rec-fl"><span class="rec-fll">Rev Growth</span><span class="rec-flv"'+(rgCol?' style="color:'+rgCol+'"':'')+'>'+(rg!=null?(rg*100).toFixed(1)+'%':'N/A')+'</span></div>';
  let pm=fund.profit_margin;
  let pmCol=pm!=null?(pm>0?'var(--buy)':'var(--sell)'):'';
  h+='<div class="rec-fl"><span class="rec-fll">Profit Mrg</span><span class="rec-flv"'+(pmCol?' style="color:'+pmCol+'"':'')+'>'+(pm!=null?(pm*100).toFixed(1)+'%':'N/A')+'</span></div>';
  let om=fund.operating_margin;
  let omCol=om!=null?(om>0?'var(--buy)':'var(--sell)'):'';
  h+='<div class="rec-fl"><span class="rec-fll">Op. Margin</span><span class="rec-flv"'+(omCol?' style="color:'+omCol+'"':'')+'>'+(om!=null?(om*100).toFixed(1)+'%':'N/A')+'</span></div>';
  h+='</div></div>';
  return h;
}

function renderRecAnalystTargets(fund,price){
  if(!fund||!fund.analyst_targets)return'';
  let at=fund.analyst_targets;
  if(!at.mean)return'';
  let upside=price?((at.mean-price)/price*100):0;
  let upCol=upside>=0?'var(--buy)':'var(--sell)';
  let upSign=upside>=0?'+':'';
  let h='<div class="rec-analyst"><div class="rec-lt">Analistas — Price Target</div>';
  h+='<div class="rec-upside" style="color:'+upCol+'">'+upSign+upside.toFixed(1)+'% vs target</div>';
  // Range bar: low...mean...high with current price marker
  let lo=at.low||at.mean;let hi=at.high||at.mean;
  let range=hi-lo;
  if(range>0){
    let meanPct=((at.mean-lo)/range*100);
    let pricePct=price?Math.max(0,Math.min(100,((price-lo)/range*100))):meanPct;
    h+='<div class="rec-analyst-bar"><div class="rec-analyst-fill" style="width:100%"></div>';
    h+='<div class="rec-analyst-marker" style="left:'+pricePct+'%" title="Precio actual $'+price.toFixed(2)+'"></div>';
    h+='</div>';
    h+='<div class="rec-analyst-labels"><span>$'+lo.toFixed(0)+'</span><span style="color:var(--accent)">Mean $'+at.mean.toFixed(0)+'</span><span>$'+hi.toFixed(0)+'</span></div>';
  }
  h+='</div>';
  return h;
}

function renderRecInsiderTrades(fund){
  if(!fund||!fund.insider_trades)return'';
  let ins=fund.insider_trades;
  let sentClass=ins.sentiment==='bullish'?'sent-bullish':(ins.sentiment==='bearish'?'sent-bearish':'sent-neutral');
  let sentLabel=ins.sentiment==='bullish'?'Alcista':(ins.sentiment==='bearish'?'Bajista':'Neutral');
  let h='<div class="rec-insider">';
  h+='<div class="rec-insider-header"><span class="rec-lt" style="margin:0">Insiders (90d)</span>';
  h+='<span class="rec-sent-badge '+sentClass+'">'+sentLabel+'</span></div>';
  h+='<div class="rec-ins-summary">';
  h+='<span style="color:var(--buy)">'+ins.buys+' compras</span>';
  h+='<span style="color:var(--sell)">'+ins.sells+' ventas</span>';
  h+='</div>';
  if(ins.transactions&&ins.transactions.length>0){
    for(let t of ins.transactions.slice(0,3)){
      let valStr=t.value>0?'$'+(t.value/1e6).toFixed(1)+'M':'';
      let sharesStr=t.shares>0?t.shares.toLocaleString()+' shares':'';
      h+='<div class="rec-ins-tx">'+t.insider.substring(0,25)+(t.text?' — '+t.text.substring(0,30):'')+' '+(sharesStr?sharesStr+' ':'')+valStr+'</div>';
    }
  }
  h+='</div>';
  return h;
}

function renderRecEarnings(fund){
  if(!fund||!fund.earnings)return'';
  let e=fund.earnings;
  if(e.days_until==null)return'';
  let warn=e.days_until<=14;
  let badgeCol=warn?'background:#c2243628;color:var(--sell)':'background:#4262d928;color:var(--accent)';
  let h='<div class="rec-earnings">';
  h+='<div class="rec-earn-badge" style="'+badgeCol+'">'+e.days_until+'d</div>';
  h+='<div class="rec-earn-info">';
  h+='<div style="font-weight:700;'+(warn?'color:var(--sell)':'color:var(--text)')+'">Earnings: '+e.next_date+'</div>';
  if(warn)h+='<div class="rec-earn-warn">Volatilidad alta esperada</div>';
  if(e.eps_estimate!=null)h+='<div style="color:var(--muted)">EPS Est: $'+e.eps_estimate.toFixed(2)+'</div>';
  h+='</div></div>';
  return h;
}

function _patternPriceLines(rec){
  // Lineas de figura tecnica (ruptura/anulacion/objetivo medido, violeta) +
  // retrocesos Fibonacci (ambar punteado, SOLO si el precio esta en zona de
  // decision — fib.relevant) para el panel de velas. Cada linea lleva `tip`
  // (tooltip al pasar el cursor, ver hover de scBuild).
  let out=[];if(!rec)return out;
  let p=rec.pattern;
  if(p){
    let tag=p.name||'Figura';
    let _sh=(p.scale==='short');
    if(p.breakout!=null)out.push({fig:true,short:_sh,price:p.breakout,color:'#7c3aed',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:tag,tip:p.text||tag});
    if(p.invalidation!=null&&p.invalidation!==p.breakout)out.push({fig:true,short:_sh,price:p.invalidation,color:'#7c3aed',lineWidth:1,lineStyle:LightweightCharts.LineStyle.SparseDotted,axisLabelVisible:false,title:'anula '+tag.toLowerCase(),tip:'Si el precio cruza este nivel, la figura se ANULA — '+(p.text||tag)});
    if(p.target!=null)out.push({fig:true,short:_sh,price:p.target,color:'#7c3aed',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dotted,axisLabelVisible:true,title:'obj. medido',tip:'Objetivo MEDIDO de la figura (altura proyectada desde la ruptura) — '+(p.text||tag)});
  }
  // Fibonacci ya NO va como priceLine de ancho completo: se dibuja estilo
  // investing.com (segmentos desde el inicio del impulso + etiquetas) via
  // _fibDrawLines/_fibLabels. Solo el nivel donde el precio esta APOYADO
  // conserva su etiqueta en el eje de precios.
  let f=rec.fib;
  if(f&&f.levels&&f.relevant!==false&&f.at&&f.levels[f.at]!=null){
    out.push({fig:true,price:f.levels[f.at],color:'#a16207',lineWidth:1,
      lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,
      title:'Fib '+f.at+'%',
      tip:'El precio esta apoyado en el nivel Fibonacci '+f.at+'% — '+(f.text||'')});
  }
  return out;
}

// ── Fibonacci estilo investing.com: TODOS los niveles (0-100%) dibujados
// desde el inicio del impulso hasta hoy, cada uno con su etiqueta "% · precio"
// legible en el grafico (via _scTextLabels) ──
function _fibLevelsList(f){
  if(!f||!f.levels)return [];
  let p0=(f.dir==='bajista')?f.low:f.high;    // 0% = extremo final del impulso
  let p100=(f.dir==='bajista')?f.high:f.low;  // 100% = origen del impulso
  let out=[['0',p0]];
  for(let k of ['23.6','38.2','50','61.8','78.6']){if(f.levels[k]!=null)out.push([k,f.levels[k]]);}
  out.push(['100',p100]);
  return out;
}
function _fibDrawLines(f){
  let out=[];
  if(!f||f.relevant===false||f.start_off==null)return out;
  let len=(f.start_off||0)+1;
  let base='Fibonacci del impulso '+(f.dir||'')+' $'+_n(f.low,2)+'→$'+_n(f.high,2)+'. '+(f.text||'');
  for(let kv of _fibLevelsList(f)){
    let k=kv[0],v=kv[1];
    if(v==null)continue;
    let isAt=(f.at===k),isEdge=(k==='0'||k==='100');
    out.push({values:new Array(len).fill(v),
      color:isAt?'#a16207':(isEdge?'#a1620766':'#a1620799'),
      width:isAt?2:1,
      style:isAt?LightweightCharts.LineStyle.Solid:LightweightCharts.LineStyle.Dotted,
      label:'Fib '+k+'%',
      tip:'Nivel Fib '+k+'% ($'+_n(v,2)+')'+(isAt?' — EL PRECIO ESTA APOYADO ACA. ':'. ')+base});
  }
  return out;
}
function _fibLabels(f){
  let out=[];
  if(!f||f.relevant===false||f.start_off==null)return out;
  for(let kv of _fibLevelsList(f)){
    if(kv[1]==null)continue;
    out.push({off:f.start_off,price:kv[1],text:kv[0]+'% · '+_n(kv[1],2),
      color:(f.at===kv[0])?'#a16207':'#a16207bb',bold:(f.at===kv[0])});
  }
  return out;
}
// Nombre de la figura rotulado sobre el chart, al inicio de su primer trazo
function _figLabels(p){
  if(!p||!p.draw||!p.draw.segments||!p.draw.segments.length)return [];
  let sg=p.draw.segments[0];
  return [{off:sg.x0,price:sg.y0,text:p.name||'Figura',color:'#7c3aed',bold:true,
           short:(p.scale==='short')}];
}

// Geometria DIBUJADA de la figura (rectas del triangulo, neckline, palo y canal
// de la bandera): pattern.draw.segments (x = offset desde la ultima barra) ->
// decorate.lines (series en eje diario, alineadas al final del ohlc; scBuild
// las paddea por la izquierda). Solo se ven en vistas diarias (!timeVis).
function _figDrawLines(p){
  let out=[];
  if(!p||!p.draw||!p.draw.segments)return out;
  for(let sg of p.draw.segments){
    try{
      if(sg.x0==null||sg.x1==null||sg.y0==null||sg.y1==null)continue;
      let x0=Math.max(sg.x0,sg.x1),x1=Math.min(sg.x0,sg.x1);
      if(x0===x1)continue;
      let y0=(sg.x0>=sg.x1)?sg.y0:sg.y1,y1=(sg.x0>=sg.x1)?sg.y1:sg.y0;
      let len=x0+1,span=x0-x1;
      let vals=new Array(len).fill(null);
      for(let k=0;k<=span;k++){
        let off=x0-k;
        vals[len-1-off]=y0+(y1-y0)*(k/span);
      }
      out.push({values:vals,color:'#7c3aedb8',width:sg.w||2,short:(p.scale==='short'),
        style:sg.dash?LightweightCharts.LineStyle.Dashed:LightweightCharts.LineStyle.Solid,
        label:sg.lbl||(p.name||'Figura'),tip:(sg.lbl?sg.lbl+' — ':'')+(p.text||p.name||'')});
    }catch(e){}
  }
  return out;
}
// Marcadores de los pivotes de la figura (T = techo/piso tocado, H/C/H del HCH)
function _figDrawMarkers(p,ohlc){
  let out=[];
  if(!p||!p.draw||!p.draw.points||!ohlc||!ohlc.length)return out;
  for(let pt of p.draw.points){
    try{
      let i=ohlc.length-1-pt.x;
      if(i<0||i>=ohlc.length||!ohlc[i]||!ohlc[i].time)continue;
      out.push({time:ohlc[i].time,position:(pt.pos==='below')?'belowBar':'aboveBar',
        color:'#7c3aed',shape:'circle',text:pt.label||''});
    }catch(e){}
  }
  return out;
}

// Recuadro + tooltip sobre las velas que FORMAN cada patron de velas: que
// patron es, que significa, y si va a favor o en contra de la tesis actual
function _candleBoxes(cnds,ohlc,label){
  let out=[];
  if(!cnds||!cnds.length||!ohlc||!ohlc.length)return out;
  let bearT=_labelIsBearish(label||'');
  for(let c of cnds){
    try{
      let i1=ohlc.length-1-(c.off||0);
      let i0=i1-((c.span||1)-1);
      if(i0<0||i1>=ohlc.length)continue;
      let lo=Infinity,hi=-Infinity;
      for(let k=i0;k<=i1;k++){let b=ohlc[k];if(!b)continue;if(b.low!=null&&b.low<lo)lo=b.low;if(b.high!=null&&b.high>hi)hi=b.high;}
      if(!(hi>lo))continue;
      let pad=(hi-lo)*0.08;
      let isBull=c.direction==='alcista';
      let col=isBull?'11,122,75':(c.direction==='bajista'?'194,36,54':'109,116,128');
      let align='';
      if(c.direction==='alcista'||c.direction==='bajista'){
        align=((c.direction==='bajista')===bearT)
          ?' · A FAVOR de la tesis: afina el timing de entrada'
          :' · ⚠ CONTRA la tesis actual — esperar confirmacion antes de ejecutar';
      }
      out.push({short:true,off0:ohlc.length-1-i0,off1:c.off||0,lo:lo-pad,hi:hi+pad,
        fill:'rgba('+col+',0.10)',stroke:'rgba('+col+',0.65)',
        label:c.name+(c.status==='confirmada'?' ✓ (confirmada)':(c.status==='por confirmar'?' ? (por confirmar)':'')),
        tip:(c.text||'')+(c.meaning?(' · Que significa: '+c.meaning):'')+align});
    }catch(e){}
  }
  return out;
}

// Marcadores de patrones de VELAS japonesas (timing corto): flecha verde/roja
// en la vela del patron, con nombre corto y estado (✓ confirmada, ? por confirmar)
function _candleMarkers(cnds,ohlc){
  let out=[];
  if(!cnds||!cnds.length||!ohlc||!ohlc.length)return out;
  for(let c of cnds){
    try{
      let i=ohlc.length-1-(c.off||0);
      if(i<0||i>=ohlc.length||!ohlc[i]||!ohlc[i].time)continue;
      let isBull=c.direction==='alcista';
      let col=isBull?'#0b7a4b':(c.direction==='bajista'?'#c22436':'#6d7480');
      out.push({short:true,time:ohlc[i].time,position:isBull?'belowBar':'aboveBar',color:col,
        shape:isBull?'arrowUp':(c.direction==='bajista'?'arrowDown':'circle'),
        text:''});
    }catch(e){}
  }
  return out;
}

function _recDecorate(rec,ch){
  // {priceLines, markers, lines} para tarjetas de recomendación (acciones y ETF)
  let priceLines=[],markers=[];
  if(rec.entry_low!=null)priceLines.push({price:rec.entry_low,color:'#2563eb',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'Entrada',tip:'Zona de entrada sugerida'+(rec.entry_basis?(' — apoyada en '+rec.entry_basis):'')});
  if(rec.entry_high!=null&&rec.entry_low!=null&&Math.abs(rec.entry_high-rec.entry_low)>0.01)
    priceLines.push({price:rec.entry_high,color:'#2563eb',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:false,title:'',tip:'Techo de la zona de entrada sugerida'});
  if(rec.target!=null)priceLines.push({price:rec.target,color:'#0b7a4b',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Solid,axisLabelVisible:true,title:'Target',tip:'Objetivo del sistema'+(rec.target_basis?(' — '+rec.target_basis):'')});
  if(rec.stop_loss!=null)priceLines.push({price:rec.stop_loss,color:'#c22436',lineWidth:2,lineStyle:LightweightCharts.LineStyle.Solid,axisLabelVisible:true,title:'Stop',tip:'Invalidación del análisis'+(rec.stop_basis?(' — ubicado '+rec.stop_basis):'')});
  priceLines=priceLines.concat(_patternPriceLines(rec));
  if(rec.chart_markers&&rec.chart_markers.length>0)markers=rec.chart_markers.slice();
  markers=markers.concat(_figDrawMarkers(rec.pattern,ch&&ch.ohlc));
  markers=markers.concat(_candleMarkers(rec.candles,ch&&ch.ohlc));
  markers.sort((a,b)=>a.time<b.time?-1:1);
  return {priceLines:priceLines,markers:markers,
    lines:_figDrawLines(rec.pattern).concat(_fibDrawLines(rec.fib)),
    labels:_figLabels(rec.pattern).concat(_fibLabels(rec.fib)),
    candleBoxes:_candleBoxes(rec.candles,ch&&ch.ohlc,rec.signal_label)};
}

function renderRecDetailCharts(idx,rec,period){
  if(!rec)return;
  let sym=rec.symbol;
  if(!period)period=_recPeriods[idx]||'1Y';
  _recPeriods[idx]=period;
  let bar=document.getElementById('rec_pb_'+idx);
  if(bar){bar.querySelectorAll('.rec-period-btn').forEach(b=>{b.classList.toggle('active',b.dataset.p===period);});}

  if(_chartGate(sym,()=>renderRecDetailCharts(idx,rec,_recPeriods[idx]||period)))return;
  let ch=_chartFor(sym,rec);

  scRenderStack({key:'rec_'+idx,symbol:sym,chart:ch,period:period,
    decorate:_recDecorate(rec,ch),heights:{candle:380,ind:124},
    getPeriod:()=>_recPeriods[idx]});
  _recDetailCharts[idx]=1;
}

function setRecPeriod(idx,period){
  _recPeriods[idx]=period;
  let rec=_top3Data[idx];
  if(!rec)return;
  renderRecDetailCharts(idx,rec,period);
}

let _recFirstRender=true;
// Seccion Top Recomendaciones colapsable (arranca comprimida para dar espacio a la tabla)
let _top3Collapsed=true;
let _etfTop3Collapsed=true;
function toggleTop3Sec(){_top3Collapsed=!_top3Collapsed;renderTop3(_top3Data);}
function toggleEtfTop3Sec(){_etfTop3Collapsed=!_etfTop3Collapsed;renderEtfTop3(_etfTop3Data);}
// Ganancia esperada de una recomendacion: target_pct con signo segun direccion del label
function recObjetivo(r){
  if(!r||r.target_pct==null)return null;
  let sl=(r.signal_label||r.signal||'');
  // Nunca reimplementar el test direccional con subcadenas: _labelIsBearish
  // ya excluye el prefijo SOBRE- (esta en este mismo archivo).
  let bear=_labelIsBearish(sl);
  return {txt:(bear?'-':'+')+Math.abs(r.target_pct).toFixed(0)+'%',col:bear?'var(--sell)':'var(--buy)'};
}
// Badge "datos del <fecha>" en una recomendacion cuyo cierre NO es el de
// referencia del lote. Filtrar en silencio las fotos vencidas tapa el caso de
// hoy pero deja invisible la proxima que caiga dentro de la tolerancia: si un
// numero es viejo, la tarjeta tiene que DECIRLO. Vacio cuando esta al dia.
function _asOfBadge(recAsOf,ref){
  if(!recAsOf||!ref||recAsOf===ref)return '';
  let d=recAsOf.split('-');
  let txt=d.length===3?(d[2]+'-'+d[1]):recAsOf;
  return '<span class="rec-stale" title="Este analisis es del cierre del '+recAsOf+
    ', no del '+ref+' que mide el resto del lote. Puede ser una foto vieja: revisar antes de operar.">&#9888; '+txt+'</span>';
}
function _t3Chips(top3,asOfRef){
  let chips='';
  for(let i=0;i<top3.length;i++){
    let r=top3[i];let o=recObjetivo(r);
    let stale=_asOfBadge(r.as_of,asOfRef)?' &#9888;':'';
    chips+='<span class="t3-chip"><b>#'+(i+1)+'</b>'+r.symbol+stale+(o?'<span class="obj" style="color:'+o.col+'">'+o.txt+'</span>':'')+'</span>';
  }
  return chips;
}
function renderTop3(top3,asOfRef){
  if(asOfRef!==undefined)_top3AsOfRef=asOfRef||'';
  // Save which rec accordions are open before destroying
  let recOpenSet=new Set();
  // Acotado a #top3-section (igual que renderEtfTop3): sin el scope, la
  // recomendacion ETF #N abierta auto-abria la de acciones #N.
  document.querySelectorAll('#top3-section .rec-details[open]').forEach(d=>{let idx=d.dataset.idx;if(idx!=null)recOpenSet.add(parseInt(idx));});
  destroyAllRecCharts();
  _top3Data=top3||[];
  let sec=document.getElementById('top3-section');
  if(!sec)return;
  if(!top3||top3.length===0){sec.style.display='none';return;}
  sec.style.display='';

  let periods=['ALL','5Y','1Y','3M','1M','1W','1D'];
  let caret='<span class="t3-caret'+(_top3Collapsed?'':' open')+'">&#9660;</span>';
  let html='<div class="top3-title t3-clickable" onclick="toggleTop3Sec()" title="Mostrar/ocultar recomendaciones">Top Recomendaciones <span class="t3-count">('+top3.length+')</span>'+caret+
    (_top3Collapsed?'<span class="t3-chips">'+_t3Chips(top3,_top3AsOfRef)+'</span>':'')+'</div>';
  // Comprimida: solo la barra con chips (mas espacio para la tabla)
  if(_top3Collapsed){sec.innerHTML=html;_recFirstRender=false;return;}
  for(let i=0;i<top3.length;i++){
    let r=top3[i];
    let sc=r.signal==='BUY'?'rec-buy':(r.signal==='SELL'?'rec-sell':'rec-hold');
    let sl=r.signal_label||r.signal;
    let bc=r.signal==='BUY'?'rb-buy':(r.signal==='SELL'?'rb-sell':(sl.includes('INMINENTE')&&sl.includes('COMPRA')?'rb-buy-near':(sl.includes('INMINENTE')&&sl.includes('VENTA')?'rb-sell-near':'rb-hold')));
    let wr=((r.win_rate||0)*100).toFixed(0);
    let ar=r.avg_return!=null?(r.avg_return>=0?'+':'')+r.avg_return.toFixed(1)+'%':'N/A';
    let arCol=r.avg_return!=null&&r.avg_return>=0?'var(--buy)':'var(--sell)';
    let curP=_recPeriods[i]||'1Y';

    // Arrancar todas contraidas; el usuario elige cual desplegar. En re-renders
    // se preserva lo que el usuario tenia abierto.
    let shouldOpen=recOpenSet.has(i);
    html+='<details class="rec-details '+sc+'"'+(shouldOpen?' open':'')+' data-idx="'+i+'">';
    // ── Summary row ──
    html+='<summary>';
    html+='<span class="rec-arrow">&#9654;</span>';
    html+='<span class="rec-rank-badge">#'+(i+1)+'</span>';
    html+='<span class="rec-sym">'+r.symbol+'</span>';
    html+=_asOfBadge(r.as_of,_top3AsOfRef);
    let _coName=(r.fundamentals&&r.fundamentals.name)?r.fundamentals.name:'';
    if(_coName)html+='<span class="rec-name" title="'+_coName.replace(/"/g,'&quot;')+'">'+_coName+'</span>';
    html+='<span class="rec-price">$'+r.price.toFixed(2)+'</span>';
    html+='<span class="rec-badge '+bc+'">'+sl+'</span>';
    html+='<span class="rec-sum-metrics">';
    let obj=recObjetivo(r);
    if(obj)html+='<span class="rec-sm" title="Movimiento esperado al objetivo'+(r.horizon?' · horizonte '+r.horizon:'')+'"><span class="lab">Objetivo</span><span class="val" style="color:'+obj.col+'">'+obj.txt+'</span></span>';
    html+='<span class="rec-sm" title="Ranking 0-100 para ordenar oportunidades entre si — NO es probabilidad de acierto ni retorno esperado. Suma: fuerza de la señal (25) + expectancy historica del setup (30) + profit factor (15) + confianza del backtest (15) + win rate (10) + señal activa 3/3 (5); menos penalizacion si opera contra la SMA200, mas hasta 6 por confluencia con la SMA200/SMA100 (soporte o techo), mas/menos la figura tecnica si tiene edge medido. Con pocos trades historicos los componentes de backtest se acercan a su valor NEUTRAL (sin evidencia no es lo mismo que evidencia de que es malo). El desglose completo esta al abrir la tarjeta."><span class="lab">Score</span><span class="val" style="color:var(--accent)">'+r.score+'</span></span>';
    html+='<span class="rec-sm" title="Fuerza de la señal (0-5.1): 1 punto por cada indicador que confirma (MACD, RSI, Koncorde) mas bonus por condiciones extremas. 3.0 = los tres alineados; arriba de 3 = ademas intensos. Es la foto de HOY, no tiene nada de historico."><span class="lab">Fuerza</span><span class="val" style="color:'+(r.strength>=3?'var(--buy)':'var(--hold)')+'">'+r.strength.toFixed(1)+'</span></span>';
    let cf=r.confidence!=null?r.confidence:null;
    let cfCol=cf!=null?(cf>=60?'var(--buy)':(cf>=30?'var(--hold)':'var(--sell)')):'var(--muted)';
    html+='<span class="rec-sm" title="Confianza calibrada del backtest 5A (0-100): que tan estadisticamente solido es el edge de este setup = significancia de que la expectancy sea &gt;0, castigada por muestra chica. NO es probabilidad de ganar. 0 es un resultado real (hubo señales pero sin edge robusto); &quot;---&quot; seria no haber tenido ninguna señal historica."><span class="lab">Conf</span><span class="val" style="color:'+cfCol+'">'+(cf!=null?cf.toFixed(0):'--')+'</span></span>';
    html+='<span class="rec-sm" title="Win rate historico: de todas las veces que este mismo setup aparecio en 5 años para este simbolo, que porcentaje cerro en ganancia (neto de costes). Ojo: un WR bajo con ganadores grandes puede ser mejor negocio que uno alto con ganadores chicos — mirar tambien R/R y Ret. Prom."><span class="lab">WR</span><span class="val" style="color:'+(r.win_rate>=0.6?'var(--buy)':'var(--muted)')+'">'+wr+'%</span></span>';
    html+='<span class="rec-sm" title="Riesgo/Beneficio: cuantos dolares se ganan al objetivo por cada dolar arriesgado al stop. 2:1 = el objetivo esta al doble de distancia que la invalidacion. Es geometria de los niveles, no probabilidad: un R/R alto con win rate bajo puede no tener edge."><span class="lab">R/R</span><span class="val" style="color:var(--accent)">'+r.risk_reward.toFixed(1)+':1</span></span>';
    html+='</span>';
    html+='</summary>';

    // ── Body ──
    html+='<div class="rec-body">';

    // Thesis (prominent, first thing in body)
    if(r.thesis){
      html+='<div class="rec-thesis">';
      html+='<div class="rec-thesis-title">Tesis de Inversión</div>';
      html+='<div class="rec-thesis-text">'+r.thesis+'</div>';
      html+='<div class="rec-thesis-meta">';
      if(r.horizon){
        html+='<span class="rec-thesis-horizon">Horizonte: '+r.horizon+'</span>';
      }
      if(r.target_pct){
        let bearT=_labelIsBearish(r.signal_label||r.signal);
        html+='<span class="rec-thesis-target'+(bearT?' neg':'')+'">Objetivo: '+(bearT?'-':'+')+Math.abs(r.target_pct).toFixed(0)+'%</span>';
      }
      html+=figChips(r);
      html+='</div>';
      html+='</div>';
    }

    // Period buttons
    html+='<div class="rec-period-bar" id="rec_pb_'+i+'">';
    for(let p of periods){
      html+='<button class="rec-period-btn'+(p===curP?' active':'')+'" data-p="'+p+'" onclick="setRecPeriod('+i+',\''+p+'\')">'+p+'</button>';
    }
    html+='</div>';

    // Dos columnas: gráficos (izq, 3/4) + paneles (der, 1/4)
    html+='<div class="rec-2col">';
    html+='<div class="rec-2col-left">'+scStackHTML('rec_'+i,SC_LEGEND_REC,{pe:_hasPE(r.symbol,r)})+'</div>';
    html+='<div class="rec-2col-right">';
    html+='<div class="rec-metrics">';
    html+='<div class="rec-m"><span class="rec-ml" title="Fuerza de la señal (0-5.1): 1 punto por indicador que confirma (MACD, RSI, Koncorde) + bonus por condiciones extremas. Es la lectura de hoy, sin componente historico.">Fuerza</span><span class="rec-mv" style="color:'+(r.strength>=3?'var(--buy)':'var(--hold)')+'">'+r.strength.toFixed(1)+'/5.1</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Confianza calibrada del backtest 5A: significancia estadistica de que este setup tenga expectancy positiva, castigada por muestra chica. No es probabilidad de ganar.">Confianza</span><span class="rec-mv" style="color:'+(r.confidence>=60?'var(--buy)':(r.confidence>=30?'var(--hold)':'var(--sell)'))+'">'+r.confidence.toFixed(0)+'%</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Porcentaje de veces que este mismo setup cerro en ganancia en 5A (neto de costes). Leerlo junto al R/R: un WR bajo con ganadores grandes puede ser mejor negocio.">Win Rate</span><span class="rec-mv" style="color:'+(r.win_rate>=0.6?'var(--buy)':'var(--muted)')+'">'+wr+'%</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Retorno promedio por trade de este setup en el backtest 5A, neto de costes — no es el retorno de una posicion tuya.">Ret. Prom.</span><span class="rec-mv" style="color:'+arCol+'">'+ar+'</span></div>';
    html+='</div>';
    html+=scoreBreakdownHTML(r.score_parts,r.rationale);
    html+='<div class="rec-levels"><div class="rec-lt">Niveles de Precio</div>';
    html+='<div class="rec-lr"><span class="rec-ll">Entrada</span><span class="rec-lv lv-entry">$'+r.entry_low.toFixed(2)+' — $'+r.entry_high.toFixed(2)+'</span></div>';
    html+=recWhy(r.entry_basis?('Zona apoyada en '+r.entry_basis):'');
    let bearT2=_labelIsBearish(r.signal_label||r.signal);
    let tSign=bearT2?'-':'+';
    let tPct=r.target_pct?(' ('+tSign+Math.abs(r.target_pct).toFixed(0)+'%)'):'';
    html+='<div class="rec-lr"><span class="rec-ll">'+(bearT2?'Obj. (baja)':'Objetivo')+'</span><span class="rec-lv '+(bearT2?'lv-stop':'lv-target')+'">$'+r.target.toFixed(2)+tPct+'</span></div>';
    html+=recWhy(_objWhy(r));
    html+='<div class="rec-lr"><span class="rec-ll">'+(bearT2?'Invalidación (techo)':'Stop Loss')+'</span><span class="rec-lv'+(bearT2?'':' lv-stop')+'">$'+r.stop_loss.toFixed(2)+'</span></div>';
    html+=recWhy(r.stop_basis?('Ubicado '+r.stop_basis+(bearT2?' — si el precio lo supera, la lectura bajista se anula':' — si se pierde, la tesis se invalida')):'');
    html+='<div class="rec-lr"><span class="rec-ll" title="Cuantos dolares se ganan al objetivo por cada dolar arriesgado al stop. Geometria de los niveles, no probabilidad.">R/R Ratio</span><span class="rec-lv lv-rr">'+r.risk_reward.toFixed(1)+':1</span></div>';
    if(r.horizon){html+='<div class="rec-lr"><span class="rec-ll">Horizonte</span><span class="rec-lv" style="color:var(--accent)">'+r.horizon+'</span></div>';
      html+=recWhy('Estimado por volatilidad (ATR·√t) para recorrer la distancia al objetivo');}
    html+='</div>';
    // Research: analistas/insiders/fundamentales (apilados en la columna derecha)
    html+=researchRow(r.fundamentals||{},r.price);
    html+='</div>'; // end right
    html+='</div>'; // end 2col

    // El "Detalle del Analisis" suelto se retiro: sus bullets ahora viven
    // DENTRO del componente del score que alimentan (ver _ratRoute), y los que
    // no puntuan quedan en la fila "Contexto que no puntua". Repetirlos abajo
    // era la tercera copia de los mismos datos en la misma tarjeta.
    // Score bar
    html+='<div class="rec-sb"><div class="rec-sf" style="width:'+r.score+'%"></div></div>';

    html+='</div>'; // end rec-body
    html+='</details>';
  }

  sec.innerHTML=html;

  // Lazy rendering: create charts only when <details> opens
  sec.querySelectorAll('.rec-details').forEach(det=>{
    let idx=parseInt(det.dataset.idx);
    det.addEventListener('toggle',function(){
      if(det.open){
        setTimeout(()=>renderRecDetailCharts(idx,_top3Data[idx]),50);
      }else{
        destroyRecDetailCharts(idx);
      }
    });
    // Render first opened item
    if(det.open){
      setTimeout(()=>renderRecDetailCharts(idx,_top3Data[idx]),80);
    }
  });
  _recFirstRender=false;
}

function buildTechSummary(r){
  // Returns {text: "readable summary", alerts: [{label,color}], hasAlert: bool}
  if(!r)return {text:'',alerts:[],hasAlert:false};
  let parts=[];
  let alerts=[];
  let rsi=r.values?r.values.rsi:null;
  let mas=_liteMas(r);
  let mh=r.values&&r.values.macd?r.values.macd.hist:null;
  let ml=r.values&&r.values.macd?r.values.macd.macd:null;
  let price=r.price||0;

  // 1. Señal principal (usa signal_label descriptivo)
  let sl=r.signal_label||r.signal;
  if(r.signal==='BUY'){
    let extra=sl.includes('FUERTE')?' con alta conviccion':'';
    parts.push('<span style="color:var(--buy);font-weight:700">'+sl+'</span> — Los 3 indicadores alineados al alza'+extra);
  }else if(r.signal==='SELL'){
    let extra=sl.includes('FUERTE')?' con alta conviccion':'';
    parts.push('<span style="color:var(--sell);font-weight:700">'+sl+'</span> — Los 3 indicadores alineados a la baja'+extra);
  }else{
    let c=r.conditions_met||0;
    if(sl.includes('INMINENTE')&&sl.includes('COMPRA')) parts.push('<span style="color:#15803d;font-weight:700">'+sl+'</span> — 2/3 indicadores alineados al alza, falta 1 para confirmar');
    else if(sl.includes('INMINENTE')&&sl.includes('VENTA')) parts.push('<span style="color:#cf3d4e;font-weight:700">'+sl+'</span> — 2/3 indicadores alineados a la baja, falta 1 para confirmar');
    else if(sl.includes('VIRANDO')&&sl.includes('COMPRA')) parts.push('<span style="color:#15803d;font-weight:700">'+sl+'</span> — Indicadores comenzando a girar al alza');
    else if(sl.includes('VIRANDO')&&sl.includes('VENTA')) parts.push('<span style="color:#cf3d4e;font-weight:700">'+sl+'</span> — Indicadores comenzando a girar a la baja');
    else if(sl.includes('SOBREVENTA')) parts.push('<span style="color:#0e7490;font-weight:700">'+sl+'</span> — Accion en zona de sobreventa, posible rebote');
    else if(sl.includes('SOBRECOMPRA')) parts.push('<span style="color:#7c3aed;font-weight:700">'+sl+'</span> — Accion en zona de sobrecompra, posible correccion');
    else if(c===0) parts.push('<span style="color:var(--dim)">NEUTRAL</span> — Ningun indicador activo');
    else parts.push('<span style="color:var(--hold)">'+sl+'</span> — '+c+'/3 indicadores activos, sin tendencia clara');
  }

  // 1b. Figura tecnica + Fibonacci (patterns.py)
  if(r.pattern)parts.push('<span style="color:#7c3aed;font-weight:600" title="'+String(r.pattern.text||'').replace(/"/g,'&quot;')+'">'+r.pattern.name+'</span> ('+r.pattern.status+')');
  if(r.fib&&r.fib.at)parts.push('precio en nivel Fib '+r.fib.at+'%');

  // 2. RSI
  if(rsi!=null&&!isNaN(rsi)){
    if(rsi<25){parts.push('RSI '+rsi.toFixed(0)+' <span style="color:var(--buy)">sobreventa extrema</span>');alerts.push({label:'SOBREVENTA',color:'#0b7a4b'});}
    else if(rsi<30){parts.push('RSI '+rsi.toFixed(0)+' <span style="color:var(--buy)">en sobreventa</span>');alerts.push({label:'SOBREVENTA',color:'#0b7a4b'});}
    else if(rsi<35) parts.push('RSI '+rsi.toFixed(0)+' cerca de sobreventa');
    else if(rsi>80){parts.push('RSI '+rsi.toFixed(0)+' <span style="color:var(--sell)">sobrecompra extrema</span>');alerts.push({label:'SOBRECOMPRA',color:'#c22436'});}
    else if(rsi>70){parts.push('RSI '+rsi.toFixed(0)+' <span style="color:var(--sell)">en sobrecompra</span>');alerts.push({label:'SOBRECOMPRA',color:'#c22436'});}
    else if(rsi>65) parts.push('RSI '+rsi.toFixed(0)+' cerca de sobrecompra');
    else parts.push('RSI '+rsi.toFixed(0)+' neutral');
  }

  // 3. Posicion vs SMA200
  if(mas&&mas.sma200_val&&price>0){
    let pct=(price-mas.sma200_val)/mas.sma200_val*100;
    if(Math.abs(pct)<3){
      let txt=pct>=0?pct.toFixed(1)+'% sobre':Math.abs(pct).toFixed(1)+'% bajo';
      parts.push('<span style="color:var(--accent)">Cerca de SMA200</span> ('+txt+')');
      alerts.push({label:'SMA200',color:'#4262d9'});
    } else if(pct>0) parts.push(pct.toFixed(0)+'% sobre SMA200');
    else parts.push(Math.abs(pct).toFixed(0)+'% bajo SMA200');
  }

  // 4. Death/Golden Cross
  if(mas&&mas.sma50_val&&mas.sma200_val&&mas.sma200_val>0){
    let gap=Math.abs(mas.sma50_val-mas.sma200_val)/mas.sma200_val*100;
    if(gap<2){
      if(mas.sma50_val>mas.sma200_val){
        parts.push('<span style="color:var(--sell)">Death cross inminente</span> (gap '+gap.toFixed(1)+'%)');
        alerts.push({label:'DEATH CROSS',color:'#c22436'});
      } else {
        parts.push('<span style="color:var(--buy)">Golden cross inminente</span> (gap '+gap.toFixed(1)+'%)');
        alerts.push({label:'GOLDEN CROSS',color:'#0b7a4b'});
      }
    }
  }

  // 5. MACD momentum. El histograma solo dice MACD vs señal: decir "MACD
  // positivo" con la linea en -29.87 (cruce alcista recien hecho, bien bajo
  // cero) leia como sobrecompra justo cuando el momentum estaba girando al alza.
  if(mh!=null&&!isNaN(mh)){
    if(mh>0) parts.push((ml!=null&&ml<0)?'MACD cruzado al alza (linea aun bajo cero)':'MACD positivo');
    else parts.push((ml!=null&&ml>0)?'MACD cruzado a la baja (linea aun sobre cero)':'MACD negativo');
  }

  return {text:parts.join(' &bull; '),alerts:alerts,hasAlert:alerts.length>0};
}

function drawRsiSpark(canvasId,rsiArr,currentRsi){
  let c=document.getElementById(canvasId);
  if(!c||!rsiArr||rsiArr.length<5)return;
  let ctx=c.getContext('2d');
  let w=c.width=60*2,h=c.height=18*2;
  c.style.width='60px';c.style.height='18px';
  ctx.clearRect(0,0,w,h);
  let vals=rsiArr.slice(-20);
  let n=vals.length;
  ctx.strokeStyle='#00000012';ctx.lineWidth=1;ctx.setLineDash([3,3]);
  let y30=h-(30/100)*h,y70=h-(70/100)*h;
  ctx.beginPath();ctx.moveTo(0,y30);ctx.lineTo(w,y30);ctx.stroke();
  ctx.beginPath();ctx.moveTo(0,y70);ctx.lineTo(w,y70);ctx.stroke();
  ctx.setLineDash([]);
  let color=currentRsi<30?'#0b7a4b':(currentRsi>70?'#c22436':'#6d7480');
  ctx.strokeStyle=color;ctx.lineWidth=2;
  ctx.beginPath();
  for(let i=0;i<n;i++){
    let x=(i/(n-1))*w;
    let y=h-(vals[i]/100)*h;
    if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
  }
  ctx.stroke();
  let lastY=h-(vals[n-1]/100)*h;
  ctx.fillStyle=color;ctx.beginPath();ctx.arc(w-1,lastY,3,0,Math.PI*2);ctx.fill();
}

function update(){
  fetch("/api/data").then(r=>r.json()).then(data=>{
    _data=data;
    _renderStockList(data);
  }).catch(err=>console.error("Error:",err));
}
function _renderStockList(data){
  // Save scroll position before update
  let scrollY=window.scrollY;
  {
    if(data.port){
      // El tipo de cuenta sale del AccountCode, NUNCA del puerto: en TWS el puerto
      // de la API es configurable, asi que 7497 puede estar sirviendo la cuenta real.
      // Sin cuenta conocida (TWS caido, o el cloud) no se afirma nada.
      let _acc=data.account||{},_mode=_acc.mode;
      document.getElementById("port-info").textContent=
        "Puerto: "+data.port+(_mode?(" \u00b7 "+_mode+" "+(_acc.code||"")).trimEnd():"");
    }
    document.getElementById("footer-port").textContent="Puerto: "+data.port;
    document.getElementById("last-update").innerHTML=_fmtUpd(data.last_update_ts,data.last_update);
    let _sigTxt=data.signals_label||(data.signals_as_of?('cierre del '+data.signals_as_of):'');
    if(_sigTxt){
      document.getElementById("signals-asof").textContent=_sigTxt;
      document.getElementById("signals-asof-wrap").style.display='';
    }
    let next=new Date(Date.now()+REFRESH_MS);
    document.getElementById("next-update").textContent=next.toLocaleTimeString("es-AR",{hour:"2-digit",minute:"2-digit",second:"2-digit"});

    let entries=data.results;
    // (la barra de contadores por label se retiro del DOM; solo queda `total`,
    // que decide si se muestra el header de la tabla)
    let total=Object.keys(entries).length;

    renderTop3(data.top3,data.signals_as_of);

    let sorted=sortEntries(entries);
    if(_stockSearch)sorted=sorted.filter(sym=>_matchesSearch(sym,entries[sym],_stockSearch));
    let openSet=new Set();
    // Solo los abiertos de ESTA tabla: sin el scope, un simbolo expandido en
    // Mi Cartera o en el escaner de ETFs auto-expandia su fila aca.
    document.querySelectorAll('#stock-list details[open]').forEach(d=>{if(d.dataset.sym)openSet.add(d.dataset.sym);});
    for(let k in _charts)destroyDetailCharts(k);

    let html="";
    let idx=0;
    for(let sym of sorted){
      let r=entries[sym];
      if(!r){
        let na='<span class="iv v-na">---</span>';
        html+='<details data-sym="'+sym+'" data-idx="'+idx+'"><summary>'+
          '<div class="stock-row">'+
          '<span class="arrow">&#9654;</span><span class="sym">'+sym+'</span>'+
          '<span class="price" style="color:var(--dim)">---</span><span></span>'+na+
          na+na+na+na+na+na+na+na+
          '<span class="cond cond-0">--</span>'+na+na+na+na+na+na+na+na+na+na+
          '</div></summary>'+
          '<div class="detail-body" style="color:var(--dim)">'+
          ((data.stale&&data.stale[sym])?('Ultimo analisis: cierre del '+data.stale[sym]+
            ' — descartado por vencido, no se usa para señales ni recomendaciones.'):'Sin datos historicos')+
          '</div></details>';
        idx++;continue;
      }

      let cond=r.conditions_met||0;
      let isOpen=openSet.has(sym);
      let mh=r.values&&r.values.macd?r.values.macd.hist:null;
      let rv=r.values?r.values.rsi:null;
      let km=r.values&&r.values.koncorde?r.values.koncorde.marron:null;
      let mas=_liteMas(r);

      let ts=buildTechSummary(r);

      html+='<details data-sym="'+sym+'" data-idx="'+idx+'"'+(isOpen?' open':'')+'>';
      html+='<summary><div class="stock-row">'+
        '<span class="arrow">&#9654;</span>'+
        fsym(sym,r)+
        fpx(r)+
        badge(r.signal,r.signal_label)+fstr(r.strength,r.signal,r)+
        fma(mas,'sma200_val',r.price)+fma(mas,'sma100_val',r.price)+
        fma(mas,'sma50_val',r.price)+fma(mas,'sma20_val',r.price)+
        fma(mas,'ema9_val',r.price)+
        fv(mh,r.macd_ok,'Histograma MACD (12,26,9)\n'+(r.macd_detail||''))+
        frsi(rv,r.rsi_ok,r.rsi_detail)+
        fv(km,r.konc_ok,'Koncorde marron (manos fuertes) vs su media\n'+(r.konc_detail||''))+
        fcond(cond,r)+
        fconf(r.confidence,(r.buy_count||0)+(r.sell_count||0))+
        fret(r.buy_avg_return,'Retorno promedio por señal de COMPRA (backtest 5A, neto de costes)')+
        fret(r.sell_avg_return,'Retorno promedio por señal de VENTA (backtest 5A, neto de costes)')+
        fbeta(r)+frvol(r)+
        fanalyst(r)+fins(r)+fshort(r)+
        trendSparkCell(r)+
        trendSparkCell(r,252,'12 meses')+
        '</div>';
      html+='</summary>';

      let curPeriod=_periods[idx]||'1Y';
      html+='<div class="detail-body">';
      // Technical summary line (inside expanded detail only)
      if(ts.text){
        html+='<div class="obs-row" style="margin-bottom:10px">';
        for(let a of ts.alerts){
          html+='<span class="obs-tag" style="background:'+a.color+'18;border-color:'+a.color+'40;color:'+a.color+'">'+a.label;
          if(a.label==='SOBREVENTA'||a.label==='SOBRECOMPRA') html+=' <canvas class="obs-spark" id="spark_'+idx+'"></canvas>';
          html+='</span>';
        }
        html+='<span class="obs-text">'+ts.text+'</span>';
        html+='</div>';
      }
      html+=''+
        '<div class="cond-line"><span class="cond-label" style="color:#0e7490">MACD</span><span class="'+(r.macd_ok?'v-ok':'v-no')+'">'+(r.macd_detail||"")+'</span></div>'+
        '<div class="cond-line"><span class="cond-label" style="color:#7c3aed">RSI</span><span class="'+(r.rsi_ok?'v-ok':'v-no')+'">'+(r.rsi_detail||"")+'</span></div>'+
        '<div class="cond-line"><span class="cond-label" style="color:#b45309">Koncorde</span><span class="'+(r.konc_ok?'v-ok':'v-no')+'">'+(r.konc_detail||"")+'</span></div>'+
        '<div class="bt-line">'+
        '<b>Backtest 5Y</b> &nbsp; Confianza: '+(r.confidence!=null?'<span class="'+(r.confidence>=60?'v-ok':r.confidence>=30?'v-warn':'v-no')+'">'+r.confidence.toFixed(0)+'%</span>':'N/A')+
        ' &nbsp;&bull;&nbsp; Señales: '+(r.buy_count||0)+'B / '+(r.sell_count||0)+'S'+
        ' &nbsp;&bull;&nbsp; Ret.Buy: '+(r.buy_avg_return!=null?'<span class="'+(r.buy_avg_return>=0?'v-ok':'v-no')+'">'+(r.buy_avg_return>=0?'+':'')+r.buy_avg_return.toFixed(1)+'%</span>':'N/A')+
        ' &nbsp;&bull;&nbsp; Ret.Sell: '+(r.sell_avg_return!=null?'<span class="'+(r.sell_avg_return>=0?'v-ok':'v-no')+'">'+(r.sell_avg_return>=0?'+':'')+r.sell_avg_return.toFixed(1)+'%</span>':'N/A')+
        '</div>'+
        '<div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 4px">'+
        '<div class="ma-legend">'+
        '<span><span class="dot" style="background:#c22436"></span>SMA200</span>'+
        '<span><span class="dot" style="background:#c2570b"></span>SMA100</span>'+
        '<span><span class="dot" style="background:#d4a017"></span>SMA50</span>'+
        '<span><span class="dot" style="background:#2563eb"></span>SMA20</span>'+
        '<span><span class="dot" style="background:#7c3aed"></span>EMA9</span></div>'+
        '<div class="period-bar" id="pb_'+idx+'">'+
        '<button class="period-btn'+(curPeriod==='ALL'?' active':'')+'" data-p="ALL" onclick="setPeriod('+idx+',\''+sym+'\',\'ALL\')">ALL</button>'+
        '<button class="period-btn'+(curPeriod==='5Y'?' active':'')+'" data-p="5Y" onclick="setPeriod('+idx+',\''+sym+'\',\'5Y\')">5Y</button>'+
        '<button class="period-btn'+(curPeriod==='1Y'?' active':'')+'" data-p="1Y" onclick="setPeriod('+idx+',\''+sym+'\',\'1Y\')">1Y</button>'+
        '<button class="period-btn'+(curPeriod==='3M'?' active':'')+'" data-p="3M" onclick="setPeriod('+idx+',\''+sym+'\',\'3M\')">3M</button>'+
        '<button class="period-btn'+(curPeriod==='1M'?' active':'')+'" data-p="1M" onclick="setPeriod('+idx+',\''+sym+'\',\'1M\')">1M</button>'+
        '<button class="period-btn'+(curPeriod==='1W'?' active':'')+'" data-p="1W" onclick="setPeriod('+idx+',\''+sym+'\',\'1W\')">1W</button>'+
        '<button class="period-btn'+(curPeriod==='1D'?' active':'')+'" data-p="1D" onclick="setPeriod('+idx+',\''+sym+'\',\'1D\')">1D</button>'+
        '</div></div>'+
        scStackHTML('scan_'+idx,null,{pe:_hasPE(sym,r)})+
        '<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--border)"><button onclick="event.stopPropagation();openInOptionsLab(\''+sym+'\')" style="background:rgba(36,86,230,.15);color:#4262d9;border:1px solid rgba(36,86,230,.3);padding:5px 14px;border-radius:5px;font-weight:700;font-size:11px;cursor:pointer;letter-spacing:.3px">&#x2697; OPTIONS LAB</button></div>'+
        '</div></details>';
      idx++;
    }
    if(!html&&total===0){
      html='<div class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando acciones... los datos se cargan incrementalmente.</div></div>';
    }else if(!html&&_stockSearch){
      html='<div class="tab-loading"><div class="tab-loading-text">Sin resultados para "'+_mpEsc(_stockSearch)+'"</div></div>';
    }
    // Header visible solo cuando hay filas (evita el header flotando sobre el spinner)
    let _lh=document.getElementById('list-header');
    if(_lh)_lh.style.display=total>0?'':'none';
    let _sw=document.getElementById('stock-search-wrap');
    if(_sw)_sw.style.display=total>0?'flex':'none';
    let _sc=document.getElementById('stock-search-count');
    if(_sc)_sc.textContent=_stockSearch?(sorted.length+' de '+total):'';
    document.getElementById("stock-list").innerHTML=html;

    // Draw RSI sparklines for stocks with observations
    let sparkIdx=0;
    for(let sym of sorted){
      let r=entries[sym];
      let _lr=_liteRsi(r);
      if(_lr){
        let rsi=r.values?r.values.rsi:null;
        if(rsi!=null)drawRsiSpark('spark_'+sparkIdx,_lr,rsi);
      }
      sparkIdx++;
    }

    // Acotado a #stock-list: sin el scope, el listener se enganchaba tambien a
    // los <details> de ETFs, Mi Cartera y Top Recomendaciones, y cerrar una
    // tarjeta de ahi con el mismo data-idx destruia el stack de esta tabla.
    document.querySelectorAll('#stock-list details[open]').forEach(d=>{
      let i=parseInt(d.dataset.idx);
      renderDetailCharts(i,d.dataset.sym,_periods[i]||'1Y');
    });
    document.querySelectorAll('#stock-list details').forEach(d=>{
      d.addEventListener('toggle',function(){
        let i=parseInt(this.dataset.idx),s=this.dataset.sym;
        if(this.open)renderDetailCharts(i,s,_periods[i]||'1Y');else destroyDetailCharts(i);
      });
    });
    // Restore scroll position after DOM update
    requestAnimationFrame(()=>{window.scrollTo(0,scrollY);});
    _syncNames();
  }
}

// Velocimetro semicircular 0-100 con aguja (rojo -> ambar -> verde)
function gaugeSvg(score,col){
  const a=(180-score*1.8)*Math.PI/180;
  const nx=(21+13*Math.cos(a)).toFixed(1), ny=(21-13*Math.sin(a)).toFixed(1);
  return '<svg width="42" height="24" viewBox="0 0 42 24">'
    +'<defs><linearGradient id="pg" x1="0" y1="0" x2="1" y2="0">'
    +'<stop offset="0" stop-color="#c22436"/><stop offset=".5" stop-color="#d97706"/><stop offset="1" stop-color="#0b7a4b"/>'
    +'</linearGradient></defs>'
    +'<path d="M 4 21 A 17 17 0 0 1 38 21" fill="none" stroke="url(#pg)" stroke-width="5" stroke-linecap="round" opacity=".9"/>'
    +'<line x1="21" y1="21" x2="'+nx+'" y2="'+ny+'" stroke="var(--text)" stroke-width="2" stroke-linecap="round"/>'
    +'<circle cx="21" cy="21" r="2.5" fill="var(--text)"/></svg>';
}
function vixSvg(v){
  const x=3+Math.max(0,Math.min(1,(v-10)/35))*54;
  return '<svg width="60" height="14" viewBox="0 0 60 14">'
    +'<rect x="3" y="5" width="8"  height="4" rx="2" fill="#0b7a4b" opacity=".75"/>'
    +'<rect x="11" y="5" width="8"  height="4" fill="#84a94d" opacity=".75"/>'
    +'<rect x="19" y="5" width="15" height="4" fill="#d97706" opacity=".75"/>'
    +'<rect x="34" y="5" width="23" height="4" rx="2" fill="#c22436" opacity=".75"/>'
    +'<circle cx="'+x.toFixed(1)+'" cy="7" r="4.5" fill="var(--text)" stroke="var(--surface)" stroke-width="2"/></svg>';
}
// Barra cargada de amplitud: % alcista en verde vs bajista en rojo
function breadthSvg(pct){
  const w=Math.round(54*pct/100);
  return '<svg width="60" height="12" viewBox="0 0 60 12">'
    +'<rect x="3" y="4" width="54" height="5" rx="2.5" fill="#c22436" opacity=".55"/>'
    +'<rect x="3" y="4" width="'+w+'" height="5" rx="2.5" fill="#0b7a4b"/></svg>';
}
// Tooltips explicativos de cada chip del pulso de mercado (\n = salto de linea en el tooltip)
const PULSE_TIPS={
  SPY:'S&P 500 (ETF SPY)\nLas 500 mayores empresas de EE.UU. — el termometro general del mercado.\nEl % es la variacion contra el cierre anterior.',
  QQQ:'Nasdaq-100 (ETF QQQ)\nLas 100 mayores tecnologicas. Mide el apetito por growth/tech.\nSi sube mas que SPY, el mercado esta en modo riesgo.',
  IWM:'Russell 2000 (ETF IWM)\nEmpresas de baja capitalizacion, mas sensibles al ciclo economico\ny a las tasas. Suele liderar los rallies de apetito por riesgo.',
  BTC:'Bitcoin (USD)\nProxy de apetito por riesgo fuera del mercado accionario.\nSuele moverse junto al Nasdaq en episodios de risk-on/risk-off.'
};
async function loadPulse(){
  try{
    const r=await fetch('/api/market-pulse'); if(!r.ok)return;
    const d=await r.json();
    const el=document.getElementById('pulse-bar'); if(!el)return;
    const open=marketStatusText().startsWith('Mercado abierto');
    let h='<span class="pulse-chip" title="'+marketStatusText()+'\nHorario NYSE/NASDAQ: 9:30–16:00 ET (lun–vie).\nCon mercado cerrado se muestran los precios del ultimo cierre."><span class="pulse-dot" style="background:'+(open?'var(--buy)':'var(--dim)')+'"></span>'+(open?'Mercado abierto':'Mercado cerrado')+'</span>';
    for(const q of (d.quotes||[])){
      const cls=q.pct>=0?'pulse-up':'pulse-down', sign=q.pct>=0?'+':'';
      if(q.name==='VIX'){
        h+='<span class="pulse-chip" title="VIX '+q.last.toFixed(1)+' — zona '+q.label
          +'\nVolatilidad implicita a 30 dias del S&P 500 («indice del miedo»):\nmide cuanta turbulencia espera el mercado de opciones.'
          +'\n<15 calma · 15–20 normal · 20–30 nervioso · >30 panico.'
          +'\nVIX alto suele coincidir con caidas y primas de opciones caras."><b>VIX</b> '+q.last.toFixed(1)
          +vixSvg(q.last)+'</span>';
      }else{
        h+='<span class="pulse-chip"'+(PULSE_TIPS[q.name]?' title="'+PULSE_TIPS[q.name]+'"':'')+'><b>'+q.name+'</b> '+(q.name==='BTC'?Math.round(q.last).toLocaleString():q.last.toFixed(1))
          +' <span class="pulse-pct '+cls+'">'+sign+q.pct.toFixed(2)+'%</span></span>';
      }
    }
    if(d.breadth!=null){
      h+='<span class="pulse-chip" title="Amplitud de mercado: '+d.breadth+'% alcista'
        +'\nDe los simbolos analizados por el scanner (acciones + ETFs),\nel '+d.breadth+'% tiene señal o sesgo de compra y el '+(100-d.breadth)+'% de venta.'
        +'\n>50% = mas oportunidades alcistas que bajistas. Los extremos\n(>80% o <20%) suelen marcar euforia o capitulacion.">Amplitud'
        +breadthSvg(d.breadth)+'<b>'+d.breadth+'%</b></span>';
    }
    if(d.sentiment!=null){
      const s=d.sentiment, col=s>=55?'var(--buy)':(s>=45?'var(--hold)':'var(--sell)');
      h+='<span class="pulse-chip" title="Indice miedo/codicia: '+s+' ('+d.sentiment_label+')'
        +'\nPromedio de 4 componentes: nivel del VIX, variacion del dia del SPY,\ntendencia del SPY (precio vs SMA50/SMA200) y amplitud del scanner.'
        +'\n0 = miedo extremo · 50 = neutral · 100 = codicia extrema.'
        +'\nContrarian: miedo extremo suele ser oportunidad de compra;\ncodicia extrema invita a la cautela.">'
        +gaugeSvg(s,col)
        +'<b style="color:'+col+'">'+s+'</b><span class="pulse-note">'+d.sentiment_label.toLowerCase()+'</span></span>';
    }
    el.innerHTML=h; el.style.display='flex';
  }catch(e){}
}

update();
setInterval(update,REFRESH_MS);
loadPulse();
setInterval(loadPulse,REFRESH_MS);

// ══════════════════════════════════════════════════════════════
//  ETF SCANNER
// ══════════════════════════════════════════════════════════════

function _getEtfSortVal(r,col){
  if(!r)return null;
  let mas=(_liteMas(r)||{});
  let vals=r.values||{};
  let konc=vals.koncorde||{};
  switch(col){
    case 'sym':return r.symbol||'';
    case 'price':return r.price||0;
    // Mismos 7 niveles que _getSortVal: con BUY/SELL/otro, INMINENTE, VIRANDO
    // y NEUTRAL caian todos en el mismo bucket y ordenar por Señal no separaba nada
    case 'signal':{let l=r.signal_label||'';if(r.signal==='BUY')return l.includes('FUERTE')?7:6;if(r.signal==='SELL')return l.includes('FUERTE')?5:4;if(l.includes('INMINENTE'))return 3;if(l.includes('VIRANDO'))return 2;return 1;}
    case 'strength':return r.strength||0;
    case 'sma200':return mas.sma200_val!=null&&r.price?((r.price-mas.sma200_val)/mas.sma200_val*100):null;
    case 'sma100':return mas.sma100_val!=null&&r.price?((r.price-mas.sma100_val)/mas.sma100_val*100):null;
    case 'sma50':return mas.sma50_val!=null&&r.price?((r.price-mas.sma50_val)/mas.sma50_val*100):null;
    case 'sma20':return mas.sma20_val!=null&&r.price?((r.price-mas.sma20_val)/mas.sma20_val*100):null;
    case 'ema9':return mas.ema9_val!=null&&r.price?((r.price-mas.ema9_val)/mas.ema9_val*100):null;
    case 'macd':return vals.macd?vals.macd.hist:null;
    case 'rsi':return vals.rsi!=null?vals.rsi:null;
    case 'konc':return konc.marron!=null?konc.marron:null;
    case 'cond':return r.conditions_met||0;
    case 'conf':return r.confidence!=null?r.confidence:null;
    case 'buy_ret':return r.buy_avg_return!=null?r.buy_avg_return:null;
    case 'sell_ret':return r.sell_avg_return!=null?r.sell_avg_return:null;
    case 'trend':return _trendPct(r);
    case 'trend1y':return _trendPct(r,252);
    case 'beta':return r.ext&&r.ext.beta!=null?r.ext.beta:null;
    case 'rvol':return r.ext&&r.ext.rvol!=null?r.ext.rvol:null;
    case 'analyst':return r.ext&&r.ext.an_target!=null&&r.price?(r.ext.an_target/r.price-1)*100:null;
    case 'insiders':return r.ext&&(r.ext.ins_buys!=null||r.ext.ins_sells!=null)?(r.ext.ins_buys||0)-(r.ext.ins_sells||0):null;
    case 'short_int':return r.ext&&r.ext.short_pct!=null?r.ext.short_pct:null;
    case 'vol':return r.dollar_vol||0;
    default:return 0;
  }
}

function sortEtfEntries(entries){
  return Object.keys(entries).sort((a,b)=>{
    // idem sortEntries: el ticker es la clave, no un campo del entry
    if(_etfSortCol==='sym')return _etfSortDir==='asc'?a.localeCompare(b):-a.localeCompare(b);
    let ra=entries[a],rb=entries[b];
    if(!ra&&!rb)return 0;if(!ra)return 1;if(!rb)return-1;
    let va=_getEtfSortVal(ra,_etfSortCol);
    let vb=_getEtfSortVal(rb,_etfSortCol);
    if(va==null&&vb==null)return 0;if(va==null)return 1;if(vb==null)return-1;
    return _etfSortDir==='asc'?(va-vb):-(va-vb);
  });
}

function sortEtfListBy(col){
  if(_etfSortCol===col){_etfSortDir=_etfSortDir==='asc'?'desc':'asc';}
  else{_etfSortCol=col;_etfSortDir=(col==='sym'?'asc':'desc');}
  document.querySelectorAll('#etf-list-header .sort-arrow').forEach(e=>e.remove());
  let span=document.querySelector('#etf-list-header [data-col="'+col+'"]');
  if(span){
    let arrow=document.createElement('span');
    arrow.className='sort-arrow';
    arrow.textContent=_etfSortDir==='asc'?'▲':'▼';
    span.appendChild(arrow);
  }
  if(_etfData)updateEtf();
}

function setEtfPeriod(idx,sym,p){
  _etfPeriods[idx]=p;
  let bar=document.getElementById('etf_pb_'+idx);
  if(bar)bar.querySelectorAll('.period-btn').forEach(b=>{b.classList.toggle('active',b.dataset.p===p);});
  renderEtfDetailCharts(idx,sym,p);
}

function destroyEtfDetailCharts(idx){scDestroy(_scReg['etf_'+idx]);_scReg['etf_'+idx]=null;delete _etfCharts[idx];}

function renderEtfDetailCharts(idx,sym,period){
  if(!_etfData)return;let r=_etfData.results[sym];if(!r)return;
  if(_chartGate(sym,()=>renderEtfDetailCharts(idx,sym,_etfPeriods[idx]||period)))return;
  let ch=_chartFor(sym,r);if(!ch||!ch.ohlc)return;
  scRenderStack({key:'etf_'+idx,symbol:sym,chart:ch,period:period,
    decorate:{priceLines:_patternPriceLines(r),lines:_figDrawLines(r.pattern).concat(_fibDrawLines(r.fib)),markers:_figDrawMarkers(r.pattern,ch.ohlc).concat(_candleMarkers(r.candles,ch.ohlc)).sort((a,b)=>a.time<b.time?-1:1),labels:_figLabels(r.pattern).concat(_fibLabels(r.fib)),candleBoxes:_candleBoxes(r.candles,ch.ohlc,r.signal_label)},heights:{candle:300,ind:106},getPeriod:()=>_etfPeriods[idx]});
  _etfCharts[idx]=1;
}

/* === PULSO DEL MERCADO (SPY) — cabecera del tab ETF === */
let _mpData=null,_mpLoaded=false,_mpCollapsed=true,_mpUpdated=null,_mpPeriod='1Y';
const SC_LEGEND_MP='<span><i style="background:#0b7a4b"></i>Soporte</span><span><i style="background:#c22436"></i>Resistencia</span><span><i style="background:#2456e6;opacity:.4"></i>Canal &plusmn;2&sigma;</span><span><i style="background:#c22436"></i>SMA200</span><span><i style="background:#d4a017"></i>SMA50</span><span><i style="background:#2563eb"></i>SMA20</span>';

function _mpEsc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');}
function _mpChip(txt,cls,tooltip){return '<span class="mp-chip '+cls+'"'+(tooltip?' title="'+_mpEsc(tooltip)+'"':'')+'>'+txt+'</span>';}
function _mpDirCls(d){return d==='alcista'?'buy':(d==='bajista'?'sell':'hold');}

function updateMarketPulse(){
  fetch('/api/spy-pulse').then(r=>r.json()).then(d=>{
    let sec=document.getElementById('market-pulse-section');if(!sec)return;
    if(!d||d.error){
      if(!_mpData){sec.style.display='';sec.innerHTML='<div class="top3-title">Pulso del Mercado &middot; SPY</div><div class="mp-err">Analisis no disponible: '+_mpEsc((d&&d.error)||'sin datos')+'</div>';}
      return;
    }
    let first=!_mpData;_mpData=d;
    if(first){renderMarketPulse();}
    else if(_mpUpdated!==d.updated){
      // Contraida: re-render completo (solo titulo+chips, no hay chart que perder).
      // Expandida: refrescar solo el texto para no desmontar el stack (zoom del usuario).
      if(_mpCollapsed){renderMarketPulse();}
      else{let h=document.getElementById('mp-head');if(h)h.innerHTML=_mpHeadInner();}
    }
    _mpUpdated=d.updated;
  }).catch(e=>console.error('spy-pulse',e));
}

// Marca de tiempo legible desde el huso DEL QUE MIRA, con la antiguedad.
//
// Por que el epoch y no el string: el server manda "HH:MM:SS" en SU hora
// local — en el cloud eso es UTC, asi que el numero no es la hora de nadie
// que lo lea — y SIN FECHA, con lo cual una pagina de hace tres dias se ve
// exactamente igual que una de recien. La pregunta que hay que contestar no
// es "a que hora se calculo" sino "¿esto esta vivo?", y eso es la EDAD.
// `viejoS` marca a partir de cuando se pinta en ambar.
function _updAge(ts){return ts?Math.max(0,Date.now()/1000-ts):null;}
function _fmtAge(sec){
  if(sec==null)return '';
  if(sec<90)return 'recien';
  if(sec<5400)return 'hace '+Math.round(sec/60)+' min';
  if(sec<172800)return 'hace '+Math.round(sec/3600)+' h';
  return 'hace '+Math.round(sec/86400)+' d';
}
function _fmtUpd(ts,fallback,viejoS){
  let age=_updAge(ts);
  if(age==null)return _mpEsc(fallback||'--');
  let d=new Date(ts*1000),hoy=new Date();
  let hh=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
  let mismoDia=d.toDateString()===hoy.toDateString();
  // La FECHA solo cuando no es hoy: en el caso normal no estorba, y en el
  // anormal — que es el que importa — esta.
  let cuando=mismoDia?hh:(String(d.getDate()).padStart(2,'0')+'/'+
                          String(d.getMonth()+1).padStart(2,'0')+' '+hh);
  // Infinity = nunca alarmar. La sync de Flex es manual y ocasional: que
  // haga 3 dias no es un sintoma, es lo normal si no operaste. Pintar eso en
  // ambar seria el error opuesto al que se esta arreglando — ruido donde no
  // hay problema, y entonces el ambar deja de querer decir nada.
  let viejo=age>(viejoS==null?900:viejoS);
  return '<span'+(viejo?' style="color:var(--hold);font-weight:700"':'')+
    ' title="'+(viejo?'El dato no se refresca hace rato: puede que el analisis no este corriendo.':'Hora de tu equipo, no la del servidor.')+
    '">'+cuando+' <span style="opacity:.75">('+_fmtAge(age)+')</span>'+(viejo?' &#9888;':'')+'</span>';
}

function _mpChipsHTML(d){
  let chips=_mpChip(d.verdict.label,_mpDirCls(d.verdict.bias),'Score '+(d.verdict.score>=0?'+':'')+d.verdict.score+'\n'+(d.verdict.factors||[]).join('\n'));
  let sysLbl=d.system&&d.system.label;
  if(sysLbl&&sysLbl!=='NEUTRAL'){
    let sCls=/COMPRA/.test(sysLbl)?'buy':(/VENTA/.test(sysLbl)?'sell':'hold');
    chips+=_mpChip('Sistema: '+sysLbl,sCls+' ghost','Etiqueta del sistema MACD+RSI+Koncorde sobre SPY (misma logica que el escaner)');
  }
  let b=d.conditions&&d.conditions.buy,s=d.conditions&&d.conditions.sell;
  if(b)chips+=_mpChip('Compra '+b.met+'/3',(b.met>=3?'buy':'ghost'),'Condiciones de COMPRA del sistema:\n'+b.items.map(i=>(i.ok?'[OK] ':'[ - ] ')+i.text).join('\n'));
  if(s)chips+=_mpChip('Venta '+s.met+'/3',(s.met>=3?'sell':'ghost'),'Condiciones de VENTA del sistema:\n'+s.items.map(i=>(i.ok?'[OK] ':'[ - ] ')+i.text).join('\n'));
  return chips;
}

// Las 3 condiciones de cada lado, VISIBLES. Vivian solo en el `title` de los
// chips: en el header se leia "Compra 0/3 · Venta 0/3" y nada mas, que parece
// un contador roto — "estan en cero cuando realmente no lo estan". Dos cosas
// las hacian invisibles: el tooltip no existe en tactil, y el cuerpo de la
// tarjeta nunca las mostro (solo Momentum/Niveles/Figura/Sesion/Lectura).
// Y 0/3 de los dos lados es un ESTADO legitimo — el sistema pide 3 de 3 —,
// asi que lo que faltaba no era el numero sino el porque.
function _mpCondLado(c,titulo,cls){
  if(!c)return '';
  let h='<div class="mp-cond"><div class="mp-cond-h '+(c.met>=3?cls:'')+'">'+
        titulo+' <b>'+c.met+'/3</b></div>';
  for(let it of (c.items||[])){
    h+='<div class="mp-cond-i'+(it.ok?' ok':'')+'">'+
       (it.ok?'&#10003;':'&middot;')+' '+_mpEsc(it.text)+'</div>';
  }
  return h+'</div>';
}
function _mpCondsHTML(d){
  let b=d.conditions&&d.conditions.buy,s2=d.conditions&&d.conditions.sell;
  if(!b&&!s2)return null;
  let h='';
  if(b&&s2&&!b.met&&!s2.met){
    h+='<div class="mp-cond-none">El sistema no tiene se&ntilde;al en SPY: ninguna de '+
       'las 3 condiciones se cumple, ni de compra ni de venta. Pide las <b>3 de 3</b> '+
       'para disparar, as&iacute; que 0/3 es el estado normal la mayor parte del tiempo.</div>';
  }
  h+='<div class="mp-conds">'+_mpCondLado(b,'Compra','buy')+_mpCondLado(s2,'Venta','sell')+'</div>';
  return h;
}

function _mpFiguraHTML(p){
  if(!p)return null;
  let h=_mpEsc(p.text)+' <span class="mp-st '+_mpDirCls(p.direction)+'">'+_mpEsc(p.direction)+(p.status&&p.status!=='vigente'?' &middot; '+_mpEsc(p.status):'')+'</span>';
  if(p.secondary)h+='<div class="mp-sec">Ademas: '+_mpEsc(p.secondary)+'</div>';
  return h;
}

function _mpHeadInner(){
  let d=_mpData;if(!d)return '';
  let ch=d.change_pct,chCol=(ch!=null&&ch<0)?'var(--sell)':'var(--buy)';
  let live=d.session&&d.session.is_live;
  let when=live?'hoy':(d.session?('ult. rueda '+d.session.label):'');
  let h='<div class="mp-price-row">'+
    '<span class="mp-px">$'+_n(d.price,2)+'</span>'+
    '<span class="mp-chg" style="color:'+chCol+'">'+(ch>=0?'+':'')+_n(ch,2)+'% <span style="font-weight:600;color:var(--muted)">'+when+'</span></span>'+
    '<span class="mp-chips">'+_mpChipsHTML(d)+'</span>'+
    '<span class="mp-upd"'+(d.analysis_as_of?' title="'+(d.analysis_live?'Precio y sesion en vivo; el analisis (momentum, condiciones, veredicto, figuras) mira la vela de HOY y se recalcula cada hora en punto':'Precio y sesion en vivo; el analisis (momentum, condiciones, veredicto, figuras) se calcula sobre el ultimo cierre confirmado')+'"':'')+'>'+(live?'&#9679; sesion en vivo':'al cierre')+' &middot; act. '+_fmtUpd(d.updated_ts,(d.updated||'').slice(11,16),900)+(d.analysis_as_of?(d.analysis_live?' &middot; analisis de la rueda en curso':' &middot; analisis al cierre del '+_mpEsc(d.analysis_as_of)):'')+'</span>'+
  '</div>';
  let rows=[
    ['Momentum',d.momentum?_mpEsc(d.momentum.text):null],
    ['Sistema',_mpCondsHTML(d)],
    ['Niveles',d.levels?_mpEsc(d.levels.text):null],
    ['Figura',_mpFiguraHTML(d.pattern)],
    ['Sesion',d.session?_mpEsc(d.session.text):null],
    ['Lectura',d.reading?('<b>'+_mpEsc(d.reading)+'</b>'):null],
  ];
  h+='<div class="mp-body">';
  for(let r of rows){if(!r[1])continue;h+='<div class="mp-row"><span class="mp-k">'+r[0]+'</span><span class="mp-v">'+r[1]+'</span></div>';}
  h+='</div>';
  return h;
}

function renderMarketPulse(){
  let sec=document.getElementById('market-pulse-section');if(!sec||!_mpData)return;
  sec.style.display='';
  let d=_mpData;
  let caret='<span class="t3-caret'+(_mpCollapsed?'':' open')+'">&#9660;</span>';
  let sum='';
  if(_mpCollapsed){
    let ch=d.change_pct;
    sum='<span class="t3-chips">'+_mpChip('$'+_n(d.price,2)+' '+(ch>=0?'+':'')+_n(ch,2)+'%',(ch!=null&&ch<0)?'sell ghost':'buy ghost')+_mpChip(d.verdict.label,_mpDirCls(d.verdict.bias))+'</span>';
  }
  let html='<div class="top3-title t3-clickable" onclick="toggleMarketPulse()" title="Mostrar/ocultar el pulso del mercado">Pulso del Mercado &middot; SPY <span class="t3-count">(S&amp;P 500)</span>'+caret+sum+'</div>';
  if(!_mpCollapsed){
    let btns=['ALL','5Y','1Y','3M','1M','1W','1D'].map(p=>'<button class="rec-period-btn'+(p===_mpPeriod?' active':'')+'" data-p="'+p+'" onclick="setMpPeriod(\''+p+'\')">'+p+'</button>').join('');
    html+='<div class="mp-card">'+
      '<div id="mp-head">'+_mpHeadInner()+'</div>'+
      '<div class="mp-chart-wrap">'+
        '<div class="mp-period-bar" id="mp-period-bar">'+btns+'</div>'+
        scStackHTML('mp',SC_LEGEND_MP,{conc:true})+
      '</div>'+
    '</div>';
  }
  sec.innerHTML=html;
  if(!_mpCollapsed)_mpMountChart();
  else{scDestroy(_scReg['mp']);_scReg['mp']=null;}
}

function _mpDecorate(){
  let ex=(_mpData&&_mpData.chart_extras)||{};
  let pls=(ex.sr_lines||[]).map(s=>({price:s.level,color:(s.kind==='sup'?'#0b7a4baa':'#c22436aa'),lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:(s.kind==='sup'?'Sop':'Res')+' '+s.touches+'t'}));
  let lines=[],chn=ex.channel;
  if(chn&&chn.top&&chn.top.length){
    lines.push({values:chn.top,color:'#2456e655',width:1});
    lines.push({values:chn.bot,color:'#2456e655',width:1});
  }
  // Geometria de la figura tecnica detectada (rectas/neckline/bandera) + fib
  let pat=_mpData&&_mpData.pattern;
  let fb=_mpData&&_mpData.fibonacci;
  lines=lines.concat(_figDrawLines(pat)).concat(_fibDrawLines(fb));
  let _mpOhlc=_mpData&&_mpData.chart?_mpData.chart.ohlc:null;
  let markers=_figDrawMarkers(pat,_mpOhlc)
    .concat(_candleMarkers(_mpData&&_mpData.candles,_mpOhlc))
    .sort((a,b)=>a.time<b.time?-1:1);
  let labels=_figLabels(pat).concat(_fibLabels(fb));
  let candleBoxes=_candleBoxes(_mpData&&_mpData.candles,_mpOhlc,
    _mpData&&_mpData.system?_mpData.system.label:'');
  return {priceLines:pls,lines:lines,markers:markers,labels:labels,candleBoxes:candleBoxes};
}
function _mpMountChart(){
  if(!_mpData||!_mpData.chart)return;
  scRenderStack({key:'mp',symbol:'SPY',chart:_mpData.chart,period:_mpPeriod,decorate:_mpDecorate(),heights:{candle:280,ind:96},getPeriod:()=>_mpPeriod});
}
function toggleMarketPulse(){_mpCollapsed=!_mpCollapsed;renderMarketPulse();}
function setMpPeriod(p){
  _mpPeriod=p;
  let bar=document.getElementById('mp-period-bar');
  if(bar)bar.querySelectorAll('.rec-period-btn').forEach(b=>b.classList.toggle('active',b.dataset.p===p));
  _mpMountChart();
}

function updateEtf(){
  fetch("/api/etf-data").then(r=>r.json()).then(data=>{
    _etfData=data;
    _renderEtfList(data);
  }).catch(err=>console.error("ETF Error:",err));
}
function _renderEtfList(data){
  {
    // preservar el scroll como hace _renderStockList: sin esto la tabla de ETFs
    // saltaba al tope en cada refresco de 5 min
    let scrollY=window.scrollY;
    let entries=data.results;
    // (la barra de contadores por label se retiro del DOM; solo queda `total`,
    // que decide si se muestra el header de la tabla)
    let total=Object.keys(entries).length;

    // Top 3 ETF recommendations
    renderEtfTop3(data.top3,data.signals_as_of);

    let sorted=sortEtfEntries(entries);
    if(_etfSearch)sorted=sorted.filter(sym=>_matchesSearch(sym,entries[sym],_etfSearch));
    let openSet=new Set();
    document.querySelectorAll('#tab-etf details[open]').forEach(d=>{if(d.dataset.sym)openSet.add(d.dataset.sym);});
    for(let k in _etfCharts)destroyEtfDetailCharts(k);

    let html="";
    let idx=0;
    for(let sym of sorted){
      let r=entries[sym];
      if(!r){
        let na='<span class="iv v-na">---</span>';
        html+='<details data-sym="'+sym+'" data-idx="'+idx+'"><summary>'+
          '<div class="stock-row">'+
          '<span class="arrow">&#9654;</span><span class="sym">'+sym+'</span>'+
          '<span class="price" style="color:var(--dim)">---</span><span></span>'+na+
          na+na+na+na+na+na+na+na+
          '<span class="cond cond-0">--</span>'+na+na+na+na+na+na+na+na+na+na+
          '</div></summary>'+
          '<div class="detail-body" style="color:var(--dim)">'+
          ((data.stale&&data.stale[sym])?('Ultimo analisis: cierre del '+data.stale[sym]+
            ' — descartado por vencido, no se usa para señales ni recomendaciones.'):'Sin datos historicos')+
          '</div></details>';
        idx++;continue;
      }

      let cond=r.conditions_met||0;
      let isOpen=openSet.has(sym);
      let mh=r.values&&r.values.macd?r.values.macd.hist:null;
      let rv=r.values?r.values.rsi:null;
      let km=r.values&&r.values.koncorde?r.values.koncorde.marron:null;
      let mas=_liteMas(r);

      let ts=buildTechSummary(r);

      html+='<details data-sym="'+sym+'" data-idx="'+idx+'"'+(isOpen?' open':'')+'>';
      html+='<summary><div class="stock-row">'+
        '<span class="arrow">&#9654;</span>'+
        fsym(sym,r)+
        fpx(r)+
        badge(r.signal,r.signal_label)+fstr(r.strength,r.signal,r)+
        fma(mas,'sma200_val',r.price)+fma(mas,'sma100_val',r.price)+
        fma(mas,'sma50_val',r.price)+fma(mas,'sma20_val',r.price)+
        fma(mas,'ema9_val',r.price)+
        fv(mh,r.macd_ok,'Histograma MACD (12,26,9)\n'+(r.macd_detail||''))+
        frsi(rv,r.rsi_ok,r.rsi_detail)+
        fv(km,r.konc_ok,'Koncorde marron (manos fuertes) vs su media\n'+(r.konc_detail||''))+
        fcond(cond,r)+
        fconf(r.confidence,(r.buy_count||0)+(r.sell_count||0))+
        fret(r.buy_avg_return,'Retorno promedio por señal de COMPRA (backtest 5A, neto de costes)')+
        fret(r.sell_avg_return,'Retorno promedio por señal de VENTA (backtest 5A, neto de costes)')+
        fbeta(r)+frvol(r)+
        fanalyst(r)+fins(r)+fshort(r)+
        trendSparkCell(r)+
        trendSparkCell(r,252,'12 meses')+
        '</div>';
      html+='</summary>';

      let curPeriod=_etfPeriods[idx]||'1Y';
      html+='<div class="detail-body">';
      if(ts.text){
        html+='<div class="obs-row" style="margin-bottom:10px">';
        for(let a of ts.alerts){
          html+='<span class="obs-tag" style="background:'+a.color+'18;border-color:'+a.color+'40;color:'+a.color+'">'+a.label+'</span>';
        }
        html+='<span class="obs-text">'+ts.text+'</span>';
        html+='</div>';
      }
      html+=
        '<div class="cond-line"><span class="cond-label" style="color:#0e7490">MACD</span><span class="'+(r.macd_ok?'v-ok':'v-no')+'">'+(r.macd_detail||"")+'</span></div>'+
        '<div class="cond-line"><span class="cond-label" style="color:#7c3aed">RSI</span><span class="'+(r.rsi_ok?'v-ok':'v-no')+'">'+(r.rsi_detail||"")+'</span></div>'+
        '<div class="cond-line"><span class="cond-label" style="color:#b45309">Koncorde</span><span class="'+(r.konc_ok?'v-ok':'v-no')+'">'+(r.konc_detail||"")+'</span></div>'+
        '<div class="bt-line">'+
        '<b>Backtest 5Y</b> &nbsp; Confianza: '+(r.confidence!=null?'<span class="'+(r.confidence>=60?'v-ok':r.confidence>=30?'v-warn':'v-no')+'">'+r.confidence.toFixed(0)+'%</span>':'N/A')+
        ' &nbsp;&bull;&nbsp; Señales: '+(r.buy_count||0)+'B / '+(r.sell_count||0)+'S'+
        ' &nbsp;&bull;&nbsp; Ret.Buy: '+(r.buy_avg_return!=null?'<span class="'+(r.buy_avg_return>=0?'v-ok':'v-no')+'">'+(r.buy_avg_return>=0?'+':'')+r.buy_avg_return.toFixed(1)+'%</span>':'N/A')+
        ' &nbsp;&bull;&nbsp; Ret.Sell: '+(r.sell_avg_return!=null?'<span class="'+(r.sell_avg_return>=0?'v-ok':'v-no')+'">'+(r.sell_avg_return>=0?'+':'')+r.sell_avg_return.toFixed(1)+'%</span>':'N/A')+
        '</div>'+
        '<div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 4px">'+
        '<div class="ma-legend">'+
        '<span><span class="dot" style="background:#c22436"></span>SMA200</span>'+
        '<span><span class="dot" style="background:#c2570b"></span>SMA100</span>'+
        '<span><span class="dot" style="background:#d4a017"></span>SMA50</span>'+
        '<span><span class="dot" style="background:#2563eb"></span>SMA20</span>'+
        '<span><span class="dot" style="background:#7c3aed"></span>EMA9</span></div>'+
        '<div class="period-bar" id="etf_pb_'+idx+'">'+
        '<button class="period-btn'+(curPeriod==='ALL'?' active':'')+'" data-p="ALL" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'ALL\')">ALL</button>'+
        '<button class="period-btn'+(curPeriod==='5Y'?' active':'')+'" data-p="5Y" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'5Y\')">5Y</button>'+
        '<button class="period-btn'+(curPeriod==='1Y'?' active':'')+'" data-p="1Y" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'1Y\')">1Y</button>'+
        '<button class="period-btn'+(curPeriod==='3M'?' active':'')+'" data-p="3M" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'3M\')">3M</button>'+
        '<button class="period-btn'+(curPeriod==='1M'?' active':'')+'" data-p="1M" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'1M\')">1M</button>'+
        '<button class="period-btn'+(curPeriod==='1W'?' active':'')+'" data-p="1W" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'1W\')">1W</button>'+
        '<button class="period-btn'+(curPeriod==='1D'?' active':'')+'" data-p="1D" onclick="setEtfPeriod('+idx+',\''+sym+'\',\'1D\')">1D</button>'+
        '</div></div>'+
        scStackHTML('etf_'+idx)+
        '</div></details>';
      idx++;
    }
    if(!html&&total===0){
      html='<div class="tab-loading"><div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando ETFs... los datos se cargan incrementalmente.</div></div>';
    }else if(!html&&_etfSearch){
      html='<div class="tab-loading"><div class="tab-loading-text">Sin resultados para "'+_mpEsc(_etfSearch)+'"</div></div>';
    }
    // Header visible solo cuando hay filas (evita el header flotando sobre el spinner)
    let _elh=document.getElementById('etf-list-header');
    if(_elh)_elh.style.display=total>0?'':'none';
    let _ew=document.getElementById('etf-search-wrap');
    if(_ew)_ew.style.display=total>0?'flex':'none';
    let _ec=document.getElementById('etf-search-count');
    if(_ec)_ec.textContent=_etfSearch?(sorted.length+' de '+total):'';
    document.getElementById("etf-list").innerHTML=html;

    document.querySelectorAll('#tab-etf details[open]').forEach(d=>{
      let i=parseInt(d.dataset.idx);
      renderEtfDetailCharts(i,d.dataset.sym,_etfPeriods[i]||'1Y');
    });
    document.querySelectorAll('#tab-etf details').forEach(d=>{
      d.addEventListener('toggle',function(){
        let i=parseInt(this.dataset.idx),s=this.dataset.sym;
        if(this.open)renderEtfDetailCharts(i,s,_etfPeriods[i]||'1Y');else destroyEtfDetailCharts(i);
      });
    });
    requestAnimationFrame(()=>{window.scrollTo(0,scrollY);});
    _syncNames();
  }
}

let _etfTop3Data=[];
let _etfTop3AsOfRef='';
let _etfRecPeriods={};
let _etfRecDetailCharts={};
let _etfRecFirstRender=true;

function destroyEtfRecDetailCharts(idx){scDestroy(_scReg['etfrec_'+idx]);_scReg['etfrec_'+idx]=null;delete _etfRecDetailCharts[idx];}
function destroyAllEtfRecCharts(){for(let idx in _etfRecDetailCharts)destroyEtfRecDetailCharts(idx);}

function renderEtfRecDetailCharts(idx,rec,period){
  if(!rec)return;
  let sym=rec.symbol;
  if(!period)period=_etfRecPeriods[idx]||'1Y';
  _etfRecPeriods[idx]=period;
  let bar=document.getElementById('etf_rec_pb_'+idx);
  if(bar){bar.querySelectorAll('.rec-period-btn').forEach(b=>{b.classList.toggle('active',b.dataset.p===period);});}

  if(_chartGate(sym,()=>renderEtfRecDetailCharts(idx,rec,_etfRecPeriods[idx]||period)))return;
  let ch=_chartFor(sym,rec);

  scRenderStack({key:'etfrec_'+idx,symbol:sym,chart:ch,period:period,
    decorate:_recDecorate(rec,ch),heights:{candle:380,ind:124},
    getPeriod:()=>_etfRecPeriods[idx]});
  _etfRecDetailCharts[idx]=1;
}

function setEtfRecPeriod(idx,period){
  _etfRecPeriods[idx]=period;
  let rec=_etfTop3Data[idx];
  document.querySelectorAll('#etf_rec_pb_'+idx+' .rec-period-btn').forEach(b=>{b.classList.toggle('active',b.dataset.p===period);});
  renderEtfRecDetailCharts(idx,rec,period);
}

function renderEtfTop3(top3,asOfRef){
  if(asOfRef!==undefined)_etfTop3AsOfRef=asOfRef||'';
  let recOpenSet=new Set();
  document.querySelectorAll('#etf-top3-section .rec-details[open]').forEach(d=>{let idx=d.dataset.idx;if(idx!=null)recOpenSet.add(parseInt(idx));});
  destroyAllEtfRecCharts();
  _etfTop3Data=top3||[];
  let sec=document.getElementById('etf-top3-section');
  if(!sec)return;
  if(!top3||top3.length===0){sec.style.display='none';return;}
  sec.style.display='';

  let periods=['ALL','5Y','1Y','3M','1M','1W','1D'];
  let caret='<span class="t3-caret'+(_etfTop3Collapsed?'':' open')+'">&#9660;</span>';
  let html='<div class="top3-title t3-clickable" onclick="toggleEtfTop3Sec()" title="Mostrar/ocultar recomendaciones">Top ETF Recomendaciones <span class="t3-count">('+top3.length+')</span>'+caret+
    (_etfTop3Collapsed?'<span class="t3-chips">'+_t3Chips(top3,_etfTop3AsOfRef)+'</span>':'')+'</div>';
  if(_etfTop3Collapsed){sec.innerHTML=html;return;}
  for(let i=0;i<top3.length;i++){
    let r=top3[i];
    let sc=r.signal==='BUY'?'rec-buy':(r.signal==='SELL'?'rec-sell':'rec-hold');
    let sl=r.signal_label||r.signal;
    let bc=r.signal==='BUY'?'rb-buy':(r.signal==='SELL'?'rb-sell':(sl.includes('INMINENTE')&&sl.includes('COMPRA')?'rb-buy-near':(sl.includes('INMINENTE')&&sl.includes('VENTA')?'rb-sell-near':'rb-hold')));
    let wr=((r.win_rate||0)*100).toFixed(0);
    let ar=r.avg_return!=null?(r.avg_return>=0?'+':'')+r.avg_return.toFixed(1)+'%':'N/A';
    let arCol=r.avg_return!=null&&r.avg_return>=0?'var(--buy)':'var(--sell)';
    let curP=_etfRecPeriods[i]||'1Y';

    // Arrancar todas contraidas; el usuario elige cual desplegar.
    let shouldOpen=recOpenSet.has(i);
    html+='<details class="rec-details '+sc+'"'+(shouldOpen?' open':'')+' data-idx="'+i+'">';
    html+='<summary>';
    html+='<span class="rec-arrow">&#9654;</span>';
    html+='<span class="rec-rank-badge">#'+(i+1)+'</span>';
    html+='<span class="rec-sym">'+r.symbol+'</span>';
    html+=_asOfBadge(r.as_of,_etfTop3AsOfRef);
    let _coName=(r.fundamentals&&r.fundamentals.name)?r.fundamentals.name:'';
    if(_coName)html+='<span class="rec-name" title="'+_coName.replace(/"/g,'&quot;')+'">'+_coName+'</span>';
    html+='<span class="rec-price">$'+r.price.toFixed(2)+'</span>';
    html+='<span class="rec-badge '+bc+'">'+sl+'</span>';
    html+='<span class="rec-sum-metrics">';
    let obj=recObjetivo(r);
    if(obj)html+='<span class="rec-sm" title="Movimiento esperado al objetivo'+(r.horizon?' · horizonte '+r.horizon:'')+'"><span class="lab">Objetivo</span><span class="val" style="color:'+obj.col+'">'+obj.txt+'</span></span>';
    html+='<span class="rec-sm" title="Ranking 0-100 para ordenar oportunidades entre si — NO es probabilidad de acierto ni retorno esperado. Suma: fuerza de la señal (25) + expectancy historica del setup (30) + profit factor (15) + confianza del backtest (15) + win rate (10) + señal activa 3/3 (5); menos penalizacion si opera contra la SMA200, mas hasta 6 por confluencia con la SMA200/SMA100 (soporte o techo), mas/menos la figura tecnica si tiene edge medido. Con pocos trades historicos los componentes de backtest se acercan a su valor NEUTRAL (sin evidencia no es lo mismo que evidencia de que es malo). El desglose completo esta al abrir la tarjeta."><span class="lab">Score</span><span class="val" style="color:var(--accent)">'+r.score+'</span></span>';
    html+='<span class="rec-sm" title="Fuerza de la señal (0-5.1): 1 punto por cada indicador que confirma (MACD, RSI, Koncorde) mas bonus por condiciones extremas. 3.0 = los tres alineados; arriba de 3 = ademas intensos. Es la foto de HOY, no tiene nada de historico."><span class="lab">Fuerza</span><span class="val" style="color:'+(r.strength>=3?'var(--buy)':'var(--hold)')+'">'+r.strength.toFixed(1)+'</span></span>';
    let cf=r.confidence!=null?r.confidence:null;
    let cfCol=cf!=null?(cf>=60?'var(--buy)':(cf>=30?'var(--hold)':'var(--sell)')):'var(--muted)';
    html+='<span class="rec-sm" title="Confianza calibrada del backtest 5A (0-100): que tan estadisticamente solido es el edge de este setup = significancia de que la expectancy sea &gt;0, castigada por muestra chica. NO es probabilidad de ganar. 0 es un resultado real (hubo señales pero sin edge robusto); &quot;---&quot; seria no haber tenido ninguna señal historica."><span class="lab">Conf</span><span class="val" style="color:'+cfCol+'">'+(cf!=null?cf.toFixed(0):'--')+'</span></span>';
    html+='<span class="rec-sm" title="Win rate historico: de todas las veces que este mismo setup aparecio en 5 años para este simbolo, que porcentaje cerro en ganancia (neto de costes). Ojo: un WR bajo con ganadores grandes puede ser mejor negocio que uno alto con ganadores chicos — mirar tambien R/R y Ret. Prom."><span class="lab">WR</span><span class="val" style="color:'+(r.win_rate>=0.6?'var(--buy)':'var(--muted)')+'">'+wr+'%</span></span>';
    html+='<span class="rec-sm" title="Riesgo/Beneficio: cuantos dolares se ganan al objetivo por cada dolar arriesgado al stop. 2:1 = el objetivo esta al doble de distancia que la invalidacion. Es geometria de los niveles, no probabilidad: un R/R alto con win rate bajo puede no tener edge."><span class="lab">R/R</span><span class="val" style="color:var(--accent)">'+r.risk_reward.toFixed(1)+':1</span></span>';
    html+='</span>';
    html+='</summary>';

    html+='<div class="rec-body">';
    if(r.thesis){
      html+='<div class="rec-thesis">';
      html+='<div class="rec-thesis-title">Tesis de Inversión</div>';
      html+='<div class="rec-thesis-text">'+r.thesis+'</div>';
      html+='<div class="rec-thesis-meta">';
      if(r.horizon)html+='<span class="rec-thesis-horizon">Horizonte: '+r.horizon+'</span>';
      if(r.target_pct){let bearT=_labelIsBearish(sl);html+='<span class="rec-thesis-target'+(bearT?' neg':'')+'">Objetivo: '+(bearT?'-':'+')+Math.abs(r.target_pct).toFixed(0)+'%</span>';}
      html+=figChips(r);
      html+='</div></div>';
    }

    html+='<div class="rec-period-bar" id="etf_rec_pb_'+i+'">';
    for(let p of periods){html+='<button class="rec-period-btn'+(p===curP?' active':'')+'" data-p="'+p+'" onclick="setEtfRecPeriod('+i+',\''+p+'\')">'+p+'</button>';}
    html+='</div>';

    // Dos columnas: gráficos (izq, 3/4) + paneles (der, 1/4)
    html+='<div class="rec-2col">';
    html+='<div class="rec-2col-left">'+scStackHTML('etfrec_'+i,SC_LEGEND_REC)+'</div>';
    html+='<div class="rec-2col-right">';
    html+='<div class="rec-metrics">';
    html+='<div class="rec-m"><span class="rec-ml" title="Fuerza de la señal (0-5.1): 1 punto por indicador que confirma (MACD, RSI, Koncorde) + bonus por condiciones extremas. Es la lectura de hoy, sin componente historico.">Fuerza</span><span class="rec-mv" style="color:'+(r.strength>=3?'var(--buy)':'var(--hold)')+'">'+r.strength.toFixed(1)+'/5.1</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Confianza calibrada del backtest 5A: significancia estadistica de que este setup tenga expectancy positiva, castigada por muestra chica. No es probabilidad de ganar.">Confianza</span><span class="rec-mv" style="color:'+(r.confidence>=60?'var(--buy)':(r.confidence>=30?'var(--hold)':'var(--sell)'))+'">'+r.confidence.toFixed(0)+'%</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Porcentaje de veces que este mismo setup cerro en ganancia en 5A (neto de costes). Leerlo junto al R/R: un WR bajo con ganadores grandes puede ser mejor negocio.">Win Rate</span><span class="rec-mv" style="color:'+(r.win_rate>=0.6?'var(--buy)':'var(--muted)')+'">'+wr+'%</span></div>';
    html+='<div class="rec-m"><span class="rec-ml" title="Retorno promedio por trade de este setup en el backtest 5A, neto de costes — no es el retorno de una posicion tuya.">Ret. Prom.</span><span class="rec-mv" style="color:'+arCol+'">'+ar+'</span></div>';
    html+='</div>';
    html+=scoreBreakdownHTML(r.score_parts,r.rationale);
    html+='<div class="rec-levels"><div class="rec-lt">Niveles de Precio</div>';
    html+='<div class="rec-lr"><span class="rec-ll">Entrada</span><span class="rec-lv lv-entry">$'+r.entry_low.toFixed(2)+' — $'+r.entry_high.toFixed(2)+'</span></div>';
    html+=recWhy(r.entry_basis?('Zona apoyada en '+r.entry_basis):'');
    let bearT2=_labelIsBearish(sl);
    let tSign=bearT2?'-':'+';
    let tPct=r.target_pct?(' ('+tSign+Math.abs(r.target_pct).toFixed(0)+'%)'):'';
    html+='<div class="rec-lr"><span class="rec-ll">'+(bearT2?'Obj. (baja)':'Objetivo')+'</span><span class="rec-lv '+(bearT2?'lv-stop':'lv-target')+'">$'+r.target.toFixed(2)+tPct+'</span></div>';
    html+=recWhy(_objWhy(r));
    html+='<div class="rec-lr"><span class="rec-ll">'+(bearT2?'Invalidación (techo)':'Stop Loss')+'</span><span class="rec-lv'+(bearT2?'':' lv-stop')+'">$'+r.stop_loss.toFixed(2)+'</span></div>';
    html+=recWhy(r.stop_basis?('Ubicado '+r.stop_basis+(bearT2?' — si el precio lo supera, la lectura bajista se anula':' — si se pierde, la tesis se invalida')):'');
    html+='<div class="rec-lr"><span class="rec-ll" title="Cuantos dolares se ganan al objetivo por cada dolar arriesgado al stop. Geometria de los niveles, no probabilidad.">R/R Ratio</span><span class="rec-lv lv-rr">'+r.risk_reward.toFixed(1)+':1</span></div>';
    if(r.horizon){html+='<div class="rec-lr"><span class="rec-ll">Horizonte</span><span class="rec-lv" style="color:var(--accent)">'+r.horizon+'</span></div>';
      html+=recWhy('Estimado por volatilidad (ATR·√t) para recorrer la distancia al objetivo');}
    html+='</div>';
    // Research: analistas/insiders/fundamentales (apilados en la columna derecha)
    html+=researchRow(r.fundamentals||{},r.price);
    html+='</div>'; // end right
    html+='</div>'; // end 2col

    // El "Detalle del Analisis" suelto se retiro: sus bullets ahora viven
    // DENTRO del componente del score que alimentan (ver _ratRoute), y los que
    // no puntuan quedan en la fila "Contexto que no puntua". Repetirlos abajo
    // era la tercera copia de los mismos datos en la misma tarjeta.
    html+='<div class="rec-sb"><div class="rec-sf" style="width:'+r.score+'%"></div></div>';

    html+='</div>';
    html+='</details>';
  }
  sec.innerHTML=html;

  sec.querySelectorAll('.rec-details').forEach(det=>{
    let idx=parseInt(det.dataset.idx);
    det.addEventListener('toggle',function(){
      if(det.open)setTimeout(()=>renderEtfRecDetailCharts(idx,_etfTop3Data[idx]),50);
      else destroyEtfRecDetailCharts(idx);
    });
    if(det.open)setTimeout(()=>renderEtfRecDetailCharts(idx,_etfTop3Data[idx]),80);
  });
  _etfRecFirstRender=false;
}

// Auto-refresh ETF scanner every 5 min if active
setInterval(function(){if(_activeTab==='etf'&&_etfLoaded)updateEtf();if(_activeTab==='etf'&&_mpLoaded)updateMarketPulse();},REFRESH_MS);

// Auto-refresh portfolio every 5 min if active
// Sin tocar _portLoaded: ponerlo en false hacia que la condicion no volviera a
// cumplirse nunca (solo switchTab lo restaura, y ahi esta gateado por !_portLoaded),
// asi que quedandose en la pestaña la cartera se actualizaba una sola vez.
setInterval(function(){if(_activeTab==='portfolio'&&_portLoaded){loadPortfolio();}},REFRESH_MS);

// ══════════════════════════════════════════════════════════════
//  OPTIONS LAB
// ══════════════════════════════════════════════════════════════

let _olabData=null;
function _n(v,d){return(v!=null&&isFinite(v))?v.toFixed(d):'--';}

function loadOptionsLab(sym){
  sym=sym||(document.getElementById('olab-symbol-input').value||'').trim().toUpperCase();
  if(!sym){document.getElementById('olab-status').textContent='Ingresa un ticker';return;}
  document.getElementById('olab-symbol-input').value=sym;
  document.getElementById('olab-loading').style.display='';
  document.getElementById('olab-loading').innerHTML='<div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando opciones para '+sym+'...</div>';
  document.getElementById('olab-status').textContent='';
  document.getElementById('olab-content').style.display='none';
  document.getElementById('olab-multi').style.display='none';

  fetch('/api/options-lab/'+sym)
    .then(r=>r.json())
    .then(d=>{
      document.getElementById('olab-loading').style.display='none';
      if(d.error){document.getElementById('olab-status').textContent=d.error;return;}
      _olabData=d;
      document.getElementById('olab-status').textContent='Análisis de '+sym;
      renderOptionsLab(d);
    })
    .catch(e=>{
      document.getElementById('olab-loading').style.display='';
      document.getElementById('olab-loading').innerHTML='<div class="tab-loading-text" style="color:var(--sell)">Error: '+e+'</div>';
    });
}

function loadOptionsLabTop(){
  document.getElementById('olab-loading').style.display='';
  document.getElementById('olab-loading').innerHTML='<div class="tab-loading-spinner"></div><div class="tab-loading-text">Analizando mejores oportunidades de opciones...</div>';
  document.getElementById('olab-status').textContent='';
  document.getElementById('olab-content').style.display='none';
  document.getElementById('olab-multi').style.display='none';

  fetch('/api/options-lab-top')
    .then(r=>r.json())
    .then(d=>{
      document.getElementById('olab-loading').style.display='none';
      if(!d.opportunities||!d.opportunities.length){
        document.getElementById('olab-loading').style.display='';
        document.getElementById('olab-loading').innerHTML='<div class="tab-loading-text">No hay oportunidades disponibles aun. El scanner necesita completar al menos un ciclo de análisis.</div>';
        return;
      }
      document.getElementById('olab-status').textContent=d.opportunities.length+' oportunidades encontradas';
      renderOptionsLabMulti(d.opportunities);
    })
    .catch(e=>{
      document.getElementById('olab-loading').style.display='';
      document.getElementById('olab-loading').innerHTML='<div class="tab-loading-text" style="color:var(--sell)">Error cargando oportunidades: '+e+'</div>';
    });
}

function renderOptionsLab(d){
  let el=document.getElementById('olab-content');
  el.style.display='block';

  // Summary
  let sigColor=d.signal==='BUY'?'#0b7a4b':(d.signal==='SELL'?'#c22436':'#4262d9');
  let sigIcon=d.signal==='BUY'?'&#x25B2;':(d.signal==='SELL'?'&#x25BC;':'&#x25C6;');
  let _onm=symName(d.symbol);
  document.getElementById('olab-summary').innerHTML=
    '<div class="olab-summary-icon" style="color:'+sigColor+'">'+sigIcon+'</div>'+
    '<div class="olab-summary-text">'+
      '<h3>'+d.symbol+(_onm?' <span class="olab-name">'+_onm+'</span>':'')+' &mdash; '+d.signal_label+' (fuerza '+(d.strength||0).toFixed(1)+')</h3>'+
      '<p>'+d.summary+'</p>'+
    '</div>';

  // Stock Forecast
  renderStockForecast(d);

  // IV Analysis
  renderIVSection(d);

  // Backtest
  renderBacktest(d);

  // Strategies
  renderStrategies(d);
}

function renderStockForecast(d){
  let pl=d.price_levels;
  if(!pl) return;
  let price=d.price||0;
  let isBear=_labelIsBearish(d.signal_label||'');
  let dirColor=isBear?'#c22436':'#0b7a4b';
  let dirIcon=isBear?'&#x25BC;':'&#x25B2;';
  let dirLabel=isBear?'BAJISTA':'ALCISTA';

  let targetPct=pl.target_pct||0;
  let rr=pl.risk_reward||0;
  // Con lectura bajista el stop va ARRIBA del precio: el signo se deriva,
  // no se hardcodea (decia '-4.2%' sobre un nivel 4.2% mas alto).
  let stopDist=price>0?(pl.stop_loss-price)/price*100:0;

  // Backtest expected move (median 30d if available)
  let bt=d.backtest||{};
  let outcomes=bt.outcomes||{};
  let bt30=outcomes['30']||outcomes['20']||{};
  let btAvg=bt30.avg_return;
  let btWr=bt30.win_rate;
  let btP10=bt30.percentiles?bt30.percentiles.p10:null;
  let btP90=bt30.percentiles?bt30.percentiles.p90:null;

  let html='<div class="olab-section-title">Pronostico del Activo'+
    '<span class="olab-badge" style="background:'+dirColor+'18;color:'+dirColor+'">'+dirIcon+' '+dirLabel+'</span>'+
    (pl.horizon_weeks?'<span class="olab-badge" style="background:rgba(36,86,230,.12);color:#4262d9">&#x23F1; '+pl.horizon_weeks+'</span>':'')+
    '</div>';

  html+='<div class="olab-forecast-grid">';

  // Price target card
  html+='<div class="olab-forecast-card target">'+
    '<div class="olab-fc-label">Precio Objetivo</div>'+
    '<div class="olab-fc-value" style="color:'+dirColor+'">$'+_n(pl.target,2)+'</div>'+
    '<div class="olab-fc-sub">'+(isBear?'-':'+')+_n(targetPct,1)+'% desde actual</div>'+
    '<div class="olab-fc-basis">'+(pl.target_basis||'')+'</div>'+
  '</div>';

  // Entry zone card
  html+='<div class="olab-forecast-card">'+
    '<div class="olab-fc-label">Zona de Entrada</div>'+
    '<div class="olab-fc-value">$'+_n(pl.entry_low,2)+' &ndash; $'+_n(pl.entry_high,2)+'</div>'+
    '<div class="olab-fc-sub">Precio actual: $'+_n(price,2)+'</div>'+
  '</div>';

  // Stop loss card
  html+='<div class="olab-forecast-card">'+
    '<div class="olab-fc-label">Stop Loss</div>'+
    '<div class="olab-fc-value" style="color:#c22436">$'+_n(pl.stop_loss,2)+'</div>'+
    '<div class="olab-fc-sub">'+(stopDist>=0?'+':'')+_n(stopDist,1)+'% | R/R: '+_n(rr,1)+'x</div>'+
  '</div>';

  // Backtest expected card
  if(btAvg!=null){
    let btColor=btAvg>=0?'#0b7a4b':'#c22436';
    html+='<div class="olab-forecast-card">'+
      '<div class="olab-fc-label">Movimiento Esperado (hist.)</div>'+
      '<div class="olab-fc-value" style="color:'+btColor+'">'+(btAvg>=0?'+':'')+_n(btAvg,1)+'%</div>'+
      '<div class="olab-fc-sub">Win rate: '+_n(btWr||0,0)+'%'+
        (btP10!=null?' | P10: '+btP10+'% P90: '+btP90+'%':'')+
      '</div>'+
    '</div>';
  }

  html+='</div>';

  // Visual bar: stop — entry — current — target
  html+=renderForecastBar(price,pl,isBear);

  let existFc=document.getElementById('olab-forecast');
  if(existFc) existFc.remove();
  document.getElementById('olab-summary').insertAdjacentHTML('afterend',
    '<div id="olab-forecast">'+html+'</div>');
}

function renderForecastBar(price,pl,isBear){
  let pts=[pl.stop_loss,pl.entry_low,pl.entry_high,price,pl.target];
  let lo=Math.min(...pts)*0.995;
  let hi=Math.max(...pts)*1.005;
  let range=hi-lo;
  if(range<=0) return '';
  function pct(v){return ((v-lo)/range*100).toFixed(1);}

  let html='<div class="olab-forecast-bar-wrap">';
  html+='<div class="olab-forecast-bar">';

  // Entry zone band
  html+='<div class="olab-fb-zone entry" style="left:'+pct(pl.entry_low)+'%;width:'+_n((pl.entry_high-pl.entry_low)/range*100,1)+'%"></div>';

  // Stop marker
  html+='<div class="olab-fb-marker stop" style="left:'+pct(pl.stop_loss)+'%"><div class="dot"></div><div class="lbl">Stop $'+_n(pl.stop_loss,0)+'</div></div>';

  // Current price marker
  html+='<div class="olab-fb-marker current" style="left:'+pct(price)+'%"><div class="dot"></div><div class="lbl">Actual $'+_n(price,0)+'</div></div>';

  // Target marker
  html+='<div class="olab-fb-marker target" style="left:'+pct(pl.target)+'%"><div class="dot"></div><div class="lbl">Obj $'+_n(pl.target,0)+'</div></div>';

  html+='</div></div>';
  return html;
}

// Moneda con el signo ANTES del simbolo: '$'+_n(-450) daba "$-450"
function _money(v,dec){v=v||0;return (v<0?'-$':'$')+_n(Math.abs(v),dec===undefined?0:dec);}
function _labelIsBearish(label){
  // Espejo de _label_is_bearish (Python): VENTA* y SOBRECOMPRA son lecturas bajistas.
  // OJO: "SOBREVENTA" contiene "VENTA" pero es la lectura ALCISTA (RSI < 35).
  var L=(label||'').toUpperCase();
  return (L.indexOf('VENTA')>=0&&L.indexOf('SOBREVENTA')<0)||L.indexOf('SOBRECOMPRA')>=0
         ||L.indexOf('BAJISTA')>=0||L.indexOf('BEARISH')>=0;
}

function renderIVSection(d){
  let iv=d.iv_analysis||{};
  let html='<div class="olab-section-title">Análisis de Volatilidad'+
    '<span class="olab-badge" style="background:'+(iv.iv_regime==='high'?'rgba(194,36,54,.15);color:#c22436':(iv.iv_regime==='low'?'rgba(11,122,75,.15);color:#0b7a4b':'rgba(36,86,230,.15);color:#4262d9'))+'">'+
    'IV '+(iv.iv_regime==='high'?'ALTA':(iv.iv_regime==='low'?'BAJA':'NORMAL'))+'</span></div>';

  html+='<div class="olab-iv-grid">';
  let cards=[
    {label:'IV Estimada',value:iv.estimated_iv?((iv.estimated_iv*100).toFixed(1)+'%'):'--',sub:'Volatilidad implicita'},
    {label:'HV 30d',value:iv.hv_30?((iv.hv_30*100).toFixed(1)+'%'):'--',sub:'Volatilidad historica'},
    {label:'HV 10d',value:iv.hv_10?((iv.hv_10*100).toFixed(1)+'%'):'--',sub:'Vol. corto plazo'},
    {label:'HV 60d',value:iv.hv_60?((iv.hv_60*100).toFixed(1)+'%'):'--',sub:'Vol. largo plazo'},
    {label:'HV Rank',value:iv.hv_rank!=null?(iv.hv_rank.toFixed(0)+'%'):'--',sub:'Percentil vs 1 año'},
    {label:'IV/HV Ratio',value:iv.iv_vs_hv?(iv.iv_vs_hv.toFixed(2)+'x'):'--',sub:iv.iv_premium!=null?('Prima '+(iv.iv_premium>0?'+':'')+iv.iv_premium.toFixed(0)+'%'):''},
  ];
  for(let c of cards){
    html+='<div class="olab-iv-card"><div class="label">'+c.label+'</div><div class="value">'+c.value+'</div><div class="sub">'+c.sub+'</div></div>';
  }
  html+='</div>';

  document.getElementById('olab-iv-section').innerHTML=html;

  // IV Opportunities
  let opps=d.iv_opportunities||[];
  let oppHtml='';
  if(opps.length){
    oppHtml='<div class="olab-section-title">Oportunidades de Desalineacion IV <span class="olab-badge" style="background:rgba(180,83,9,.15);color:#b45309">ALERTA</span></div>';
    for(let o of opps){
      oppHtml+='<div class="olab-iv-alert"><strong>&#x26A0; Desalineacion detectada:</strong> '+o+'</div>';
    }
  }
  document.getElementById('olab-iv-opps').innerHTML=oppHtml;
}

function renderBacktest(d){
  let bt=d.backtest||{};
  let outcomes=bt.outcomes||{};
  let html='<div class="olab-section-title">Backtesting Histórico <span class="olab-badge" style="background:rgba(36,86,230,.15);color:#4262d9">'+
    (bt.similar_count||0)+' situaciones similares</span></div>';

  if(bt.current_vs_history){
    html+='<div class="olab-bt-context">'+bt.current_vs_history+'</div>';
  }

  let days=Object.keys(outcomes).sort((a,b)=>+a-+b);
  if(days.length){
    html+='<div class="olab-bt-grid">';
    for(let day of days){
      let o=outcomes[day];
      let retColor=o.avg_return>=0?'#0b7a4b':'#c22436';
      let wrColor=o.win_rate>=60?'#0b7a4b':(o.win_rate>=45?'#b45309':'#c22436');

      html+='<div class="olab-bt-card">'+
        '<div class="days">'+day+' dias</div>'+
        '<div class="ret" style="color:'+retColor+'">'+(o.avg_return>=0?'+':'')+o.avg_return.toFixed(1)+'%</div>'+
        '<div class="wr" style="color:'+wrColor+'">Win rate: '+o.win_rate.toFixed(0)+'%</div>'+
        '<div class="range">Rango: '+o.worst.toFixed(1)+'% a +'+o.best.toFixed(1)+'%</div>';

      // Mini distribution histogram
      if(o.distribution&&o.distribution.counts){
        let counts=o.distribution.counts;
        let maxC=Math.max(...counts,1);
        html+='<div class="olab-bt-hist">';
        let edges=o.distribution.edges;
        for(let i=0;i<counts.length;i++){
          let h=Math.max(2,counts[i]/maxC*36);
          let midVal=(edges[i]+edges[i+1])/2;
          let barColor=midVal>=0?'#0b7a4b':'#c22436';
          html+='<div class="olab-bt-bar" style="height:'+h+'px;background:'+barColor+'"></div>';
        }
        html+='</div>';
      }

      // Percentiles
      if(o.percentiles){
        let p=o.percentiles;
        html+='<div style="font-size:9px;color:var(--muted);margin-top:6px">P10:'+p.p10+'% P50:'+p.p50+'% P90:'+p.p90+'%</div>';
      }

      html+='</div>';
    }
    html+='</div>';
  } else {
    html+='<div style="color:var(--muted);font-size:12px;padding:10px 0">No se encontraron suficientes situaciones historicas similares.</div>';
  }

  document.getElementById('olab-backtest').innerHTML=html;
}

function olabFmtExp(iso){ // '2026-08-14' -> '14 Ago 2026'
  if(!iso) return '';
  let p=iso.split('-'); if(p.length!==3) return iso;
  let M=['Ene','Feb','Mar','Abr','May','Jun','Jul','Ago','Sep','Oct','Nov','Dic'];
  return parseInt(p[2],10)+' '+(M[parseInt(p[1],10)-1]||p[1])+' '+p[0];
}
function olabFmtExpDay(iso){ // '2026-08-14' -> 'Vie 14 Ago 2026'
  if(!iso) return '';
  let D=['Dom','Lun','Mar','Mie','Jue','Vie','Sab'];
  let d=new Date(iso+'T12:00:00');
  return (isNaN(d)?'':D[d.getDay()]+' ')+olabFmtExp(iso);
}
function olabStrike(k){ // strike sin redondear: 187.5 -> "187.50" seria feo, 188 seria ERROR
  return (k!=null&&isFinite(k))?String(parseFloat(k.toFixed(2))):'--';
}
function olabExpChip(s){ // chip de vencimiento del header de cada estrategia
  if(!s.expiry) return s.dte?' <span style="font-size:10px;color:var(--muted);font-weight:400">'+s.dte+'d</span>':'';
  let est=!!s.expiry_estimated;
  let tip=est
    ?'Vencimiento ESTIMADO (viernes mas cercano a '+s.dte+' dias; no habia cadena de opciones disponible). Usa el vencimiento listado mas cercano en tu broker.'
    :'Vencimiento real del contrato, tomado de la cadena de opciones del mercado.';
  return ' <span title="'+tip+'" style="font-size:10px;font-weight:700;color:var(--accent);background:rgba(36,86,230,.08);border:1px solid rgba(36,86,230,.18);padding:1px 7px;border-radius:4px;white-space:nowrap">Vence '+(est?'&asymp;':'')+olabFmtExp(s.expiry)+' &middot; '+s.dte+'d</span>';
}

function renderStrategies(d){
  let strats=d.strategies||[];
  let html='<div class="olab-section-title">Top 10 Estrategias Recomendadas</div>';
  html+='<div class="olab-strat-list">';

  for(let i=0;i<strats.length;i++){
    let s=strats[i];
    let rank=s.rank||i+1;
    let rankCls=rank===1?'gold':(rank===2?'silver':(rank===3?'bronze':'normal'));

    let sc=s.score||0;
    let scoreColor=sc>=70?'#0b7a4b':(sc>=50?'#b45309':(sc>=30?'#4262d9':'#c22436'));
    let biasCls=s.bias==='bullish'?'bullish':(s.bias==='bearish'?'bearish':'neutral');
    let biasLabel=s.bias==='bullish'?'ALCISTA':(s.bias==='bearish'?'BAJISTA':'NEUTRAL');

    let mpColor=s.max_profit>=0?'#0b7a4b':'#c22436';
    let mlColor='#c22436';
    let ev=(s.expected_value!=null)?s.expected_value:null;
    let evColor=ev!=null&&ev>=0?'#0b7a4b':'#c22436';
    let priceBadge=s.market_priced
      ? ' <span title="Valuado con precios reales bid/ask del mercado" style="font-size:9px;font-weight:700;color:#0b7a4b;background:rgba(11,122,75,.1);padding:1px 5px;border-radius:4px">PRECIO REAL</span>'
      : ' <span title="Pricing teorico Black-Scholes (cadena de mercado no disponible)" style="font-size:9px;font-weight:700;color:var(--muted);background:var(--border);padding:1px 5px;border-radius:4px">TEORICO</span>';

    html+='<div class="olab-strat-card" id="olab-strat-'+i+'">'+
      '<div class="olab-strat-header" onclick="toggleOlabStrat('+i+')">'+
        '<div class="olab-strat-rank '+rankCls+'">'+rank+'</div>'+
        '<div class="olab-strat-info">'+
          '<div class="olab-strat-name">'+s.name+' <span class="olab-bias '+biasCls+'">'+biasLabel+'</span>'+
            olabExpChip(s)+priceBadge+
          '</div>'+
          '<div class="olab-strat-desc">'+s.description+'</div>'+
        '</div>'+
        '<div class="olab-strat-metrics">'+
          '<div class="olab-strat-metric"><div class="val" style="color:'+mpColor+'">$'+((s.max_profit||0)>=0?'+':'')+_n(s.max_profit,0)+'</div><div class="lbl">Max Profit</div></div>'+
          '<div class="olab-strat-metric"><div class="val" style="color:'+mlColor+'">'+_money(s.max_loss)+'</div><div class="lbl">Max Loss</div></div>'+
          '<div class="olab-strat-metric"><div class="val">'+_n(s.prob_profit,0)+'%</div><div class="lbl">Prob. Profit</div></div>'+
          (ev!=null?'<div class="olab-strat-metric"><div class="val" style="color:'+evColor+'">$'+(ev>=0?'+':'')+_n(ev,0)+'</div><div class="lbl">Valor Esp.</div></div>':'')+
          '<div class="olab-strat-metric"><div class="val">'+_n(s.risk_reward,1)+'x</div><div class="lbl">R/R</div></div>'+
        '</div>'+
        '<div class="olab-strat-score" style="background:'+scoreColor+'22;color:'+scoreColor+';border:2px solid '+scoreColor+'">'+_n(s.score,0)+'</div>'+
        '<div class="olab-strat-expand">&#x25BC;</div>'+
      '</div>'+
      '<div class="olab-strat-body">'+renderStrategyDetail(s,i)+'</div>'+
    '</div>';
  }
  html+='</div>';
  document.getElementById('olab-strategies').innerHTML=html;
}

function renderStrategyDetail(s,idx){
  let html='<div class="olab-detail-grid">';

  // Left: Payoff chart
  html+='<div>'+
    '<div style="font-size:11px;font-weight:700;color:var(--text);margin-bottom:8px">Diagrama P&L al Vencimiento'+(s.expiry?' <span style="color:var(--muted);font-weight:600">('+(s.expiry_estimated?'&asymp;':'')+olabFmtExp(s.expiry)+')</span>':'')+'</div>'+
    '<div class="olab-payoff-chart"><canvas id="payoff-canvas-'+idx+'" class="olab-payoff-canvas"></canvas></div>'+
    '<div style="display:flex;gap:16px;margin-top:8px;flex-wrap:wrap">';
  if(s.breakevens&&s.breakevens.length){
    html+='<div style="font-size:10px;color:var(--muted)">Breakeven: '+s.breakevens.map(b=>'$'+_n(b,2)).join(', ')+'</div>';
  }
  html+='<div style="font-size:10px;color:var(--muted)">Capital: $'+_n(s.capital_required,0)+'</div>';
  html+='<div style="font-size:10px;color:var(--muted)">Prima neta: $'+((s.net_premium||0)>=0?'+':'')+_n(s.net_premium,0)+'</div>';
  html+='</div>';

  if(s.iv_edge){
    html+='<div style="font-size:10px;color:#b45309;margin-top:6px">&#x26A0; '+s.iv_edge+'</div>';
  }

  // P&L at target price from stock forecast
  let plDetail=(_olabData||{}).price_levels;
  if(plDetail&&plDetail.target&&s.payoff_points&&s.payoff_points.length){
    let tgt=plDetail.target;
    let closest=s.payoff_points[0];
    for(let pt of s.payoff_points){
      if(Math.abs(pt.price-tgt)<Math.abs(closest.price-tgt)) closest=pt;
    }
    let pnlColor=closest.pnl>=0?'#0b7a4b':'#c22436';
    let capReq=s.capital_required||1;
    let retPct=capReq>0?(closest.pnl/capReq*100):0;
    html+='<div style="margin-top:8px;padding:6px 10px;border-radius:6px;background:'+(closest.pnl>=0?'rgba(11,122,75,.08)':'rgba(194,36,54,.08)')+';font-size:11px">'+
      '<strong style="color:'+pnlColor+'">Si el activo llega al objetivo ($'+_n(tgt,0)+'):</strong> '+
      '<span style="color:'+pnlColor+';font-weight:800">'+(closest.pnl>=0?'+':'')+_n(closest.pnl,0)+' USD</span>'+
      ' <span style="color:var(--muted)">('+(retPct>=0?'+':'')+_n(retPct,1)+'% sobre capital)</span>'+
    '</div>';
  }

  // Evolucion historica del precio del paquete completo (todas las patas juntas)
  if(s.price_history&&s.price_history.length>=2){
    html+='<div style="font-size:11px;font-weight:700;color:var(--text);margin:14px 0 8px">Evoluci&oacute;n del Precio de la Estrategia <span style="color:var(--muted);font-weight:600">(90d &middot; paquete completo)</span></div>';
    html+='<div class="olab-payoff-chart" style="min-height:150px;padding:12px"><canvas id="stratpx-canvas-'+idx+'" style="width:100%;height:150px"></canvas></div>';
    let extra=(s.name==='Covered Call'||s.name==='Protective Put')?' Incluye solo la pata de opciones (sin las acciones).':'';
    html+='<div style="font-size:10px;color:var(--muted);margin-top:6px">C&oacute;mo cotizaba el paquete (&Sigma; patas compradas &minus; vendidas, estos mismos strikes y vencimientos) cada d&iacute;a'+
      (s.market_priced?', anclado al mid real de hoy':' seg&uacute;n Black-Scholes con IV constante')+
      '. Positivo = d&eacute;bito (pagas), negativo = cr&eacute;dito (cobras).'+extra+'</div>';
  }

  html+='</div>';

  // Right: Greeks + Legs
  html+='<div>';
  html+='<div style="font-size:11px;font-weight:700;color:var(--text);margin-bottom:8px">Griegas Agregadas</div>';
  let g=s.greeks_agg||{};
  html+='<table class="olab-greeks-table"><thead><tr><th>Griega</th><th>Valor</th><th>Significado</th></tr></thead><tbody>';
  html+='<tr><td style="font-weight:700">Delta</td><td>'+_n(g.delta||0,3)+'</td><td style="color:var(--muted)">'+deltaExplain(g.delta)+'</td></tr>';
  html+='<tr><td style="font-weight:700">Gamma</td><td>'+_n(g.gamma||0,4)+'</td><td style="color:var(--muted)">Aceleracion del delta</td></tr>';
  html+='<tr><td style="font-weight:700">Theta</td><td style="color:'+((g.theta||0)>=0?'#0b7a4b':'#c22436')+'">'+_n(g.theta||0,3)+'</td><td style="color:var(--muted)">'+((g.theta||0)>=0?'Gana':'Pierde')+' $'+Math.abs((g.theta||0)*100).toFixed(0)+'/dia</td></tr>';
  html+='<tr><td style="font-weight:700">Vega</td><td>'+_n(g.vega||0,3)+'</td><td style="color:var(--muted)">'+((g.vega||0)>=0?'Beneficia':'Perjudica')+' si IV sube</td></tr>';
  html+='<tr><td style="font-weight:700">Rho</td><td>'+_n(g.rho||0,3)+'</td><td style="color:var(--muted)">Sensibilidad a tasa</td></tr>';
  html+='</tbody></table>';

  // Legs table
  if(s.legs&&s.legs.length){
    let hasMkt=s.legs.some(l=>l.bid!=null&&l.ask!=null);
    html+='<div style="font-size:11px;font-weight:700;color:var(--text);margin:12px 0 6px">Patas de la Estrategia</div>';
    html+='<table class="olab-legs-table"><thead><tr><th>Accion</th><th>Tipo</th><th>Strike</th><th>Vencimiento</th>'+
      '<th title="'+(hasMkt?'Mid real del bid/ask de mercado':'Prima teorica Black-Scholes')+'">Prima</th>'+
      (hasMkt?'<th>Bid / Ask</th><th title="Volatilidad implicita del contrato real">IV</th>':'')+
      '<th>Delta</th><th>Qty</th></tr></thead><tbody>';
    for(let leg of s.legs){
      let ac=leg.action==='BUY'?'<span style="color:#0b7a4b">COMPRA</span>':'<span style="color:#c22436">VENTA</span>';
      let tipo=leg.right==='C'?'Call':'Put';
      let ven=leg.expiry
        ?(s.expiry_estimated?'&asymp;':'')+olabFmtExp(leg.expiry)+' <span style="color:var(--muted)">('+leg.dte+'d)</span>'
        :(s.dte?s.dte+'d':'---');
      html+='<tr><td>'+ac+'</td><td>'+tipo+'</td><td>$'+olabStrike(leg.strike)+'</td><td style="white-space:nowrap">'+ven+'</td>'+
        '<td>$'+_n(leg.premium,2)+'</td>'+
        (hasMkt?'<td style="color:var(--muted);white-space:nowrap">'+(leg.bid!=null?'$'+_n(leg.bid,2)+' / $'+_n(leg.ask,2):'---')+'</td>'+
          '<td>'+(leg.iv!=null?_n(leg.iv*100,0)+'%':'---')+'</td>':'')+
        '<td>'+_n((leg.greeks_data||{}).delta||0,3)+'</td><td>'+leg.qty+'</td></tr>';
    }
    html+='</tbody></table>';

    // Orden lista para el broker: el contrato EXACTO a operar, pata por pata
    let sym=(_olabData||{}).symbol||'';
    html+='<div style="font-size:11px;font-weight:700;color:var(--text);margin:12px 0 6px">Orden para tu broker</div>';
    html+='<div style="background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:11px;line-height:1.9">';
    for(let leg of s.legs){
      let verb=leg.action==='BUY'?'COMPRAR':'VENDER';
      let vc=leg.action==='BUY'?'#0b7a4b':'#c22436';
      let px=(leg.bid!=null&&leg.ask!=null)
        ?'limite &asymp; <strong>$'+_n(leg.premium,2)+'</strong> <span style="color:var(--muted)">(mid del bid $'+_n(leg.bid,2)+' / ask $'+_n(leg.ask,2)+')</span>'
        :'prima teorica &asymp; $'+_n(leg.premium,2)+' <span style="color:var(--muted)">(confirma el precio en la cadena de tu broker)</span>';
      html+='<div><strong style="color:'+vc+'">'+verb+' '+leg.qty+'&times;</strong> <strong>'+sym+' '+(leg.right==='C'?'CALL':'PUT')+' $'+olabStrike(leg.strike)+'</strong>'+
        ' &middot; vence <strong>'+(s.expiry_estimated?'&asymp;':'')+olabFmtExpDay(leg.expiry)+'</strong>'+(leg.dte?' <span style="color:var(--muted)">('+leg.dte+'d)</span>':'')+
        ' &middot; '+px+'</div>';
    }
    if(s.name==='Covered Call') html+='<div style="color:var(--muted)">+ Requiere tener '+(100*((s.legs[0]||{}).qty||1))+' acciones de '+sym+' (cubren el call vendido).</div>';
    if(s.name==='Protective Put') html+='<div style="color:var(--muted)">+ Asegura '+(100*((s.legs[0]||{}).qty||1))+' acciones de '+sym+' que ya tengas en cartera.</div>';
    if(s.expiry_estimated) html+='<div style="color:#b45309;margin-top:4px">&#x26A0; Vencimientos estimados (sin cadena real disponible): usa el vencimiento listado mas cercano a esa fecha.</div>';
    html+='</div>';
  }
  html+='</div></div>';

  return html;
}

function deltaExplain(d){
  if(d==null) return '';
  let abs=Math.abs(d);
  if(abs>0.7) return 'Muy direccional';
  if(abs>0.3) return 'Direccional moderado';
  return 'Baja direccionalidad';
}

function toggleOlabStrat(idx){
  let card=document.getElementById('olab-strat-'+idx);
  let wasOpen=card.classList.contains('open');
  card.classList.toggle('open');
  if(!wasOpen){
    setTimeout(()=>{drawPayoffChart(idx);drawStratHistory(idx);},50);
  }
}

function drawPayoffChart(idx){
  let s=(_olabData||{}).strategies||[];
  if(idx>=s.length) return;
  let strat=s[idx];
  let points=strat.payoff_points||[];
  if(!points.length) return;

  let canvas=document.getElementById('payoff-canvas-'+idx);
  if(!canvas) return;
  let ctx=canvas.getContext('2d');
  let W=canvas.parentElement.clientWidth-24;
  let H=200;
  canvas.width=W*2;canvas.height=H*2;
  canvas.style.width=W+'px';canvas.style.height=H+'px';
  ctx.scale(2,2);

  let prices=points.map(p=>p.price);
  let pnls=points.map(p=>p.pnl);
  let minP=Math.min(...pnls);
  let maxP=Math.max(...pnls);
  let range=Math.max(maxP-minP,1);
  let pad=range*0.1;
  minP-=pad;maxP+=pad;

  let minX=Math.min(...prices);
  let maxX=Math.max(...prices);

  function x(v){return (v-minX)/(maxX-minX)*W;}
  function y(v){return H-(v-minP)/(maxP-minP)*H;}

  // Grid
  ctx.strokeStyle='rgba(22,24,29,0.08)';
  ctx.lineWidth=0.5;
  for(let i=0;i<=4;i++){
    let yy=H*i/4;
    ctx.beginPath();ctx.moveTo(0,yy);ctx.lineTo(W,yy);ctx.stroke();
  }

  // Zero line
  let y0=y(0);
  ctx.strokeStyle='rgba(22,24,29,0.25)';
  ctx.setLineDash([4,4]);
  ctx.beginPath();ctx.moveTo(0,y0);ctx.lineTo(W,y0);ctx.stroke();
  ctx.setLineDash([]);

  // Current price line
  let cp=(_olabData||{}).price||0;
  if(cp>minX&&cp<maxX){
    ctx.strokeStyle='rgba(36,86,230,0.4)';
    ctx.setLineDash([3,3]);
    ctx.beginPath();ctx.moveTo(x(cp),0);ctx.lineTo(x(cp),H);ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle='rgba(36,86,230,0.6)';
    ctx.font='9px sans-serif';
    ctx.fillText('Precio actual',x(cp)+3,12);
  }

  // Profit area (green) and loss area (red)
  // Fill profit
  ctx.beginPath();
  ctx.moveTo(x(prices[0]),y0);
  for(let i=0;i<points.length;i++){
    let px=x(prices[i]),py=y(Math.max(pnls[i],0));
    if(i===0) ctx.lineTo(px,py);
    else ctx.lineTo(px,py);
  }
  ctx.lineTo(x(prices[prices.length-1]),y0);
  ctx.closePath();
  ctx.fillStyle='rgba(11,122,75,0.12)';
  ctx.fill();

  // Fill loss
  ctx.beginPath();
  ctx.moveTo(x(prices[0]),y0);
  for(let i=0;i<points.length;i++){
    let px=x(prices[i]),py=y(Math.min(pnls[i],0));
    if(i===0) ctx.lineTo(px,py);
    else ctx.lineTo(px,py);
  }
  ctx.lineTo(x(prices[prices.length-1]),y0);
  ctx.closePath();
  ctx.fillStyle='rgba(194,36,54,0.12)';
  ctx.fill();

  // P&L line
  ctx.beginPath();
  for(let i=0;i<points.length;i++){
    let px=x(prices[i]),py=y(pnls[i]);
    if(i===0) ctx.moveTo(px,py);
    else ctx.lineTo(px,py);
  }
  ctx.strokeStyle='#3a3f48';
  ctx.lineWidth=2;
  ctx.stroke();

  // Target price and stop loss from stock forecast
  let pl=(_olabData||{}).price_levels;
  if(pl){
    let tgt=pl.target;
    let sl=pl.stop_loss;

    // Expected move shaded zone (entry_low to target)
    let eLow=pl.entry_low, eHigh=pl.entry_high;
    let zoneLeft=Math.max(Math.min(isBearTarget(pl)?tgt:eLow, maxX), minX);
    let zoneRight=Math.min(Math.max(isBearTarget(pl)?eHigh:tgt, minX), maxX);
    if(zoneRight>zoneLeft){
      ctx.fillStyle='rgba(36,86,230,0.06)';
      ctx.fillRect(x(zoneLeft),0,x(zoneRight)-x(zoneLeft),H);
    }

    // Target price line (green dashed)
    if(tgt>minX&&tgt<maxX){
      ctx.strokeStyle='rgba(11,122,75,0.5)';
      ctx.setLineDash([5,3]);
      ctx.lineWidth=1.5;
      ctx.beginPath();ctx.moveTo(x(tgt),0);ctx.lineTo(x(tgt),H);ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle='#0b7a4b';
      ctx.font='bold 9px sans-serif';
      let tgtLbl='Objetivo $'+tgt.toFixed(0);
      let tgtPct=cp>0?((tgt-cp)/cp*100).toFixed(1):'';
      if(tgtPct) tgtLbl+=' ('+(tgt>cp?'+':'')+tgtPct+'%)';
      ctx.fillText(tgtLbl,x(tgt)+3,26);
    }

    // Stop loss line (red dashed)
    if(sl>minX&&sl<maxX){
      ctx.strokeStyle='rgba(194,36,54,0.4)';
      ctx.setLineDash([5,3]);
      ctx.lineWidth=1.5;
      ctx.beginPath();ctx.moveTo(x(sl),0);ctx.lineTo(x(sl),H);ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle='#c22436';
      ctx.font='bold 9px sans-serif';
      ctx.fillText('Stop $'+sl.toFixed(0),x(sl)+3,H-16);
    }
  }
  function isBearTarget(p){return p.target<((_olabData||{}).price||0);}

  // Breakevens
  if(strat.breakevens){
    for(let bk of strat.breakevens){
      if(bk>=minX&&bk<=maxX){
        ctx.fillStyle='#b45309';
        ctx.beginPath();ctx.arc(x(bk),y0,4,0,Math.PI*2);ctx.fill();
        ctx.font='9px sans-serif';
        ctx.fillText('BE $'+bk.toFixed(0),x(bk)-12,y0-8);
      }
    }
  }

  // P&L at target price
  if(pl&&pl.target>minX&&pl.target<maxX){
    let tgtIdx=0;
    let tgtPrice=pl.target;
    for(let i=1;i<prices.length;i++){
      if(Math.abs(prices[i]-tgtPrice)<Math.abs(prices[tgtIdx]-tgtPrice)) tgtIdx=i;
    }
    let pnlAtTarget=pnls[tgtIdx];
    let dotColor=pnlAtTarget>=0?'#0b7a4b':'#c22436';
    ctx.fillStyle=dotColor;
    ctx.beginPath();ctx.arc(x(prices[tgtIdx]),y(pnlAtTarget),5,0,Math.PI*2);ctx.fill();
    ctx.strokeStyle='#fff';ctx.lineWidth=1.5;
    ctx.beginPath();ctx.arc(x(prices[tgtIdx]),y(pnlAtTarget),5,0,Math.PI*2);ctx.stroke();
    ctx.fillStyle=dotColor;
    ctx.font='bold 10px sans-serif';
    ctx.fillText((pnlAtTarget>=0?'+':'')+pnlAtTarget.toFixed(0)+' si objetivo',x(prices[tgtIdx])+8,y(pnlAtTarget)-4);
  }

  // Labels
  ctx.fillStyle='rgba(22,24,29,0.55)';
  ctx.font='9px sans-serif';
  ctx.textAlign='left';
  ctx.fillText('$'+minX.toFixed(0),2,H-4);
  ctx.textAlign='right';
  ctx.fillText('$'+maxX.toFixed(0),W-2,H-4);
  ctx.textAlign='left';

  // Max profit label
  ctx.fillStyle='#0b7a4b';
  ctx.fillText('Max +$'+_n(strat.max_profit,0),4,y(maxP)+12);
  ctx.fillStyle='#c22436';
  ctx.fillText('Max '+_money(strat.max_loss),4,y(minP)-4);
}

// Evolucion historica del precio del paquete (todas las patas juntas, ver
// _strategy_price_history en options_lab.py). Linea temporal -90d -> hoy.
function drawStratHistory(idx){
  let arr=((_olabData||{}).strategies||[]);
  if(idx>=arr.length) return;
  let pts=(arr[idx].price_history)||[];
  if(pts.length<2) return;
  let canvas=document.getElementById('stratpx-canvas-'+idx);
  if(!canvas) return;
  let ctx=canvas.getContext('2d');
  let W=canvas.parentElement.clientWidth-24;
  let H=150;
  canvas.width=W*2;canvas.height=H*2;
  canvas.style.width=W+'px';canvas.style.height=H+'px';
  ctx.scale(2,2);

  let xs=pts.map(p=>p.d),ys=pts.map(p=>p.v);
  let minX=Math.min(...xs),maxX=Math.max(...xs);
  let minV=Math.min(...ys),maxV=Math.max(...ys);
  let rng=Math.max(maxV-minV,1e-6),padV=rng*0.15;
  let minY=minV-padV,maxY=maxV+padV;
  let L=8,R=56,T=10,B=16;
  function x(v){return L+(v-minX)/Math.max(maxX-minX,1)*(W-L-R);}
  function y(v){return T+(1-(v-minY)/(maxY-minY))*(H-T-B);}

  // Grid horizontal
  ctx.strokeStyle='rgba(22,24,29,0.08)';ctx.lineWidth=0.5;
  for(let i=0;i<=3;i++){let yy=T+(H-T-B)*i/3;ctx.beginPath();ctx.moveTo(L,yy);ctx.lineTo(W-R,yy);ctx.stroke();}
  // Ticks de tiempo cada 30 dias
  ctx.font='9px sans-serif';
  for(let d=Math.ceil(minX/30)*30;d<=0;d+=30){
    let xx=x(d);
    ctx.strokeStyle='rgba(22,24,29,0.06)';
    ctx.beginPath();ctx.moveTo(xx,T);ctx.lineTo(xx,H-B);ctx.stroke();
    ctx.fillStyle='rgba(22,24,29,0.45)';
    ctx.fillText(d===0?'hoy':(d+'d'),d===0?xx-16:xx-9,H-4);
  }
  // Linea cero (cruce debito/credito)
  if(minY<0&&maxY>0){
    let y0=y(0);
    ctx.strokeStyle='rgba(22,24,29,0.25)';ctx.setLineDash([4,4]);
    ctx.beginPath();ctx.moveTo(L,y0);ctx.lineTo(W-R,y0);ctx.stroke();ctx.setLineDash([]);
  }
  // Area bajo la curva + linea
  let grad=ctx.createLinearGradient(0,T,0,H-B);
  grad.addColorStop(0,'rgba(36,86,230,0.16)');grad.addColorStop(1,'rgba(36,86,230,0.02)');
  ctx.beginPath();ctx.moveTo(x(xs[0]),y(ys[0]));
  for(let i=1;i<pts.length;i++)ctx.lineTo(x(xs[i]),y(ys[i]));
  ctx.lineTo(x(xs[xs.length-1]),H-B);ctx.lineTo(x(xs[0]),H-B);ctx.closePath();
  ctx.fillStyle=grad;ctx.fill();
  ctx.beginPath();ctx.moveTo(x(xs[0]),y(ys[0]));
  for(let i=1;i<pts.length;i++)ctx.lineTo(x(xs[i]),y(ys[i]));
  ctx.strokeStyle='#2456e6';ctx.lineWidth=1.6;ctx.stroke();
  // Punto de hoy + valor
  let lx=x(xs[xs.length-1]),ly=y(ys[ys.length-1]);
  ctx.fillStyle='#2456e6';
  ctx.beginPath();ctx.arc(lx,ly,3.2,0,Math.PI*2);ctx.fill();
  ctx.font='bold 10px sans-serif';
  ctx.fillText('$'+ys[ys.length-1].toFixed(0),Math.min(lx+6,W-R+4),ly+3);
  // Escala vertical (max/min del rango)
  ctx.fillStyle='rgba(22,24,29,0.5)';ctx.font='9px sans-serif';
  ctx.fillText('$'+maxV.toFixed(0),L+2,y(maxV)-4);
  ctx.fillText('$'+minV.toFixed(0),L+2,y(minV)+11);
}

// Multi-symbol rendering
function renderOptionsLabMulti(opportunities){
  let el=document.getElementById('olab-multi');
  el.style.display='block';
  document.getElementById('olab-content').style.display='none';

  let html='';
  for(let i=0;i<opportunities.length;i++){
    let d=opportunities[i];
    let sigColor=d.signal==='BUY'?'#0b7a4b':(d.signal==='SELL'?'#c22436':'#4262d9');
    let iv=d.iv_analysis||{};
    let topStrat=(d.strategies||[])[0];
    let biasCls=topStrat?(topStrat.bias==='bullish'?'bullish':(topStrat.bias==='bearish'?'bearish':'neutral')):'neutral';

    let pl=d.price_levels||{};
    let tgtPct=pl.target_pct||0;
    // target_pct viene SIEMPRE como magnitud positiva (ver _compute_price_levels),
    // asi que sin el '-' un objetivo bajista se leia como ganancia del 12%.
    let tgtDir=pl.target<(d.price||0)?'-':'+';
    let tgtColor=pl.target>(d.price||0)?'#0b7a4b':'#c22436';

    html+='<div class="olab-multi-card" id="olab-multi-'+i+'">'+
      '<div class="olab-multi-header" onclick="toggleOlabMulti('+i+',\''+d.symbol+'\')">'+
        '<span style="font-size:18px;font-weight:900;color:'+sigColor+'">'+d.symbol+'</span>'+
        '<span class="olab-name" data-sym="'+d.symbol+'">'+symName(d.symbol)+'</span>'+
        '<span style="font-size:12px;color:var(--muted)">$'+(d.price||0).toFixed(2)+'</span>'+
        '<span class="olab-bias '+biasCls+'" style="font-size:9px">'+(d.signal_label||d.signal)+'</span>'+
        (pl.target?'<span style="font-size:11px;font-weight:700;color:'+tgtColor+'">&#x2192; $'+pl.target.toFixed(0)+' ('+tgtDir+tgtPct.toFixed(1)+'%)'+(pl.horizon_weeks?' '+pl.horizon_weeks:'')+'</span>':'')+
        '<span style="font-size:11px;color:var(--muted);margin-left:auto">'+
          'IV: '+(iv.estimated_iv?((iv.estimated_iv*100).toFixed(0)+'%'):'--')+
          ' | Top: '+(topStrat?topStrat.name:'--')+
          ' ('+((topStrat||{}).prob_profit||0).toFixed(0)+'% prob)'+
        '</span>'+
        '<span style="color:var(--muted);font-size:16px">&#x25BC;</span>'+
      '</div>'+
      '<div class="olab-multi-body" id="olab-multi-body-'+i+'"></div>'+
    '</div>';
  }
  el.innerHTML=html;

  // Store for lazy rendering
  el._opportunities=opportunities;
}

function toggleOlabMulti(idx,sym){
  let card=document.getElementById('olab-multi-'+idx);
  let wasOpen=card.classList.contains('open');
  card.classList.toggle('open');
  if(!wasOpen){
    let body=document.getElementById('olab-multi-body-'+idx);
    let el=document.getElementById('olab-multi');
    let d=el._opportunities[idx];
    _olabData=d;

    // Build scoped content directly
    let html='';

    // Stock forecast inline
    let plm=d.price_levels||{};
    if(plm.target){
      let isBear=plm.target<(d.price||0);
      let dirC=isBear?'#c22436':'#0b7a4b';
      let stopDist=(d.price||1)>0?(plm.stop_loss-(d.price||0))/(d.price||1)*100:0;
      html+='<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:14px;padding:10px 14px;background:var(--bg);border-radius:8px;border:1px solid var(--border)">';
      html+='<div style="flex:1;min-width:120px"><div style="font-size:9px;color:var(--muted);text-transform:uppercase;font-weight:600">Objetivo</div><div style="font-size:16px;font-weight:800;color:'+dirC+'">$'+_n(plm.target,2)+' <span style="font-size:11px">'+(isBear?'-':'+')+_n(plm.target_pct,1)+'%</span></div></div>';
      html+='<div style="flex:1;min-width:120px"><div style="font-size:9px;color:var(--muted);text-transform:uppercase;font-weight:600">Entrada</div><div style="font-size:14px;font-weight:700;color:var(--text)">$'+_n(plm.entry_low,2)+' &ndash; $'+_n(plm.entry_high,2)+'</div></div>';
      html+='<div style="flex:1;min-width:100px"><div style="font-size:9px;color:var(--muted);text-transform:uppercase;font-weight:600">Stop Loss</div><div style="font-size:14px;font-weight:700;color:#c22436">$'+_n(plm.stop_loss,2)+' <span style="font-size:10px">('+(stopDist>=0?'+':'')+_n(stopDist,1)+'%)</span></div></div>';
      html+='<div style="flex:1;min-width:80px"><div style="font-size:9px;color:var(--muted);text-transform:uppercase;font-weight:600">R/R</div><div style="font-size:14px;font-weight:700;color:var(--text)">'+_n(plm.risk_reward||0,1)+'x</div></div>';
      if(plm.horizon_weeks) html+='<div style="flex:1;min-width:80px"><div style="font-size:9px;color:var(--muted);text-transform:uppercase;font-weight:600">Horizonte</div><div style="font-size:14px;font-weight:700;color:#4262d9">'+plm.horizon_weeks+'</div></div>';
      html+='</div>';
    }

    // IV section
    let iv=d.iv_analysis||{};
    html+='<div class="olab-section"><div class="olab-section-title">Volatilidad'+
      '<span class="olab-badge" style="background:'+(iv.iv_regime==='high'?'rgba(194,36,54,.15);color:#c22436':(iv.iv_regime==='low'?'rgba(11,122,75,.15);color:#0b7a4b':'rgba(36,86,230,.15);color:#4262d9'))+'">'+
      'IV '+(iv.iv_regime==='high'?'ALTA':(iv.iv_regime==='low'?'BAJA':'NORMAL'))+'</span></div>';
    html+='<div class="olab-iv-grid">';
    let cards=[
      {label:'IV Est.',value:iv.estimated_iv?((iv.estimated_iv*100).toFixed(1)+'%'):'--'},
      {label:'HV 30d',value:iv.hv_30?((iv.hv_30*100).toFixed(1)+'%'):'--'},
      {label:'HV Rank',value:iv.hv_rank!=null?(iv.hv_rank.toFixed(0)+'%'):'--'},
    ];
    for(let c of cards) html+='<div class="olab-iv-card"><div class="label">'+c.label+'</div><div class="value">'+c.value+'</div></div>';
    html+='</div></div>';

    // IV opps
    let opps=d.iv_opportunities||[];
    if(opps.length){
      html+='<div class="olab-section">';
      for(let o of opps) html+='<div class="olab-iv-alert"><strong>&#x26A0;</strong> '+o+'</div>';
      html+='</div>';
    }

    // Top 5 strategies inline
    let strats=(d.strategies||[]).slice(0,5);
    html+='<div class="olab-section"><div class="olab-section-title">Top 5 Estrategias</div>';
    html+='<table style="width:100%;border-collapse:collapse;font-size:11px"><thead><tr>'+
      '<th style="text-align:left;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">#</th>'+
      '<th style="text-align:left;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Estrategia</th>'+
      '<th style="text-align:center;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Sesgo</th>'+
      '<th style="text-align:right;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Max Profit</th>'+
      '<th style="text-align:right;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Max Loss</th>'+
      '<th style="text-align:right;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Prob.</th>'+
      '<th style="text-align:right;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">R/R</th>'+
      '<th style="text-align:right;padding:6px 8px;color:var(--muted);border-bottom:1px solid var(--border)">Score</th>'+
      '</tr></thead><tbody>';
    for(let s of strats){
      let biasCls=s.bias==='bullish'?'bullish':(s.bias==='bearish'?'bearish':'neutral');
      let biasLbl=s.bias==='bullish'?'ALC':(s.bias==='bearish'?'BAJ':'NEU');
      html+='<tr>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);font-weight:700">'+(s.rank||'')+'</td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle)">'+s.name+' <span style="color:var(--muted)">'+(s.expiry?(s.expiry_estimated?'&asymp;':'')+olabFmtExp(s.expiry)+' &middot; ':'')+s.dte+'d</span></td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:center"><span class="olab-bias '+biasCls+'">'+biasLbl+'</span></td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:right;color:#0b7a4b">$'+_n(s.max_profit,0)+'</td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:right;color:#c22436">'+_money(s.max_loss)+'</td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:right">'+_n(s.prob_profit,0)+'%</td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:right">'+_n(s.risk_reward,1)+'x</td>'+
        '<td style="padding:5px 8px;border-bottom:1px solid var(--border-subtle);text-align:right;font-weight:700">'+_n(s.score,0)+'</td>'+
      '</tr>';
    }
    html+='</tbody></table>';
    html+='<div style="margin-top:8px"><button onclick="switchTab(\'optionslab\');loadOptionsLab(\''+d.symbol+'\')" style="background:var(--accent);color:#fff;border:none;padding:6px 14px;border-radius:5px;font-weight:700;font-size:11px;cursor:pointer">Ver análisis completo</button></div>';
    html+='</div>';

    body.innerHTML=html;
  }
}

// Hook: clicking a symbol in the scanner opens it in Options Lab
function openInOptionsLab(sym){
  switchTab('optionslab');
  loadOptionsLab(sym);
}

/* ═══════════════════════════════════════════════════════════
   TRADES HISTORY
   ═══════════════════════════════════════════════════════════ */
function loadTradesHistory(){
  document.getElementById('th-loading').style.display='';
  document.getElementById('th-content').style.display='none';
  _thFilter='all';
  document.querySelectorAll('.th-filter-btn').forEach(b=>b.classList.remove('active'));
  let allBtn=document.querySelector('.th-filter-btn[onclick*="\'all\'"]');
  if(allBtn)allBtn.classList.add('active');
  fetch('/api/trades-history').then(r=>r.json()).then(data=>{
    _thData=data;
    if(data.error){
      document.getElementById('th-loading').innerHTML='<span style="color:var(--sell)">'+_mpEsc(data.error)+'</span>';
      return;
    }
    document.getElementById('th-loading').style.display='none';
    document.getElementById('th-content').style.display='';
    renderThSummary(data.summary);
    renderThList(data.trades);
    renderThOpen(data.open_positions);
    _thUpdateFilterCounts(data.trades);
    let st=document.getElementById('th-refresh-status');
    // Dice de cuando son los FILLS, no de cuando se recalculo la lista: un
    // "hace 2 min" sobre operaciones de hace un mes seria un numero fresco
    // describiendo un dato viejo. Sin alarma: sincronizar es manual.
    if(data.flex_last_update_ts)st.innerHTML='Operaciones sincronizadas: '+_fmtUpd(data.flex_last_update_ts,null,Infinity);
    else if(data.flex_last_update)st.textContent='Ultima sync: '+data.flex_last_update;
    else if(data.flex_configured===false)st.textContent='Flex no configurado';
  }).catch(e=>{
    document.getElementById('th-loading').innerHTML='<span style="color:var(--sell)">Error cargando trades: '+e.message+'</span>';
  });
}
// Posiciones todavia abiertas: NO son trades cerrados (no tienen P&L realizado
// ni retorno), pero si no se muestran parece que "faltan trades" en el listado.
function renderThOpen(list){
  let el=document.getElementById('th-open');
  if(!el)return;
  if(!list||!list.length){el.innerHTML='';return;}
  let h='<div class="th-open"><h4>Posiciones abiertas ('+list.length+')</h4>';
  h+='<p>No figuran arriba porque siguen vivas: todavia no tienen P&L realizado. Apareceran como trade cuando se cierren.</p>';
  h+='<table><tbody>';
  list.forEach(p=>{
    let dirTxt=p.direction==='SHORT'?'<span style="color:var(--sell);font-weight:700">SHORT</span>':'<span style="color:var(--buy);font-weight:700">LONG</span>';
    h+='<tr><td style="font-weight:700">'+p.symbol+'</td><td>'+dirTxt+'</td><td>'+p.quantity+(p.kind==='OPT'?' contratos':' acciones')+'</td><td>$'+p.avg_price.toFixed(2)+'</td><td style="color:var(--muted)">desde '+(p.since||'---')+'</td></tr>';
  });
  h+='</tbody></table></div>';
  el.innerHTML=h;
}

function _thUpdateFilterCounts(trades){
  let counts={all:trades.length,stk:0,etf:0,opt:0,win:0,loss:0,short:0};
  trades.forEach(t=>{
    if(t.type==='STK')counts.stk++;
    else if(t.type==='ETF')counts.etf++;
    else counts.opt++;
    if(t.result==='WIN')counts.win++;else if(t.result==='LOSS')counts.loss++;
    if(t.direction==='SHORT')counts.short++;
  });
  let labels={all:'Todos',stk:'Acciones',etf:'ETFs',opt:'Opciones',win:'Ganadores',loss:'Perdedores',short:'Shorts'};
  Object.keys(labels).forEach(k=>{
    let btn=document.querySelector('.th-filter-btn[onclick*="\''+k+'\'"]');
    if(btn)btn.textContent=labels[k]+' ('+counts[k]+')';
  });
}

function refreshTradesFromFlex(){
  let btn=document.getElementById('th-refresh-btn');
  let st=document.getElementById('th-refresh-status');
  btn.disabled=true;btn.style.opacity='0.5';
  st.textContent='Conectando con IB Flex...';st.style.color='var(--accent)';
  fetch('/api/trades-history/refresh',{method:'POST'}).then(r=>r.json()).then(data=>{
    btn.disabled=false;btn.style.opacity='1';
    if(data.error){st.textContent=data.error;st.style.color='var(--sell)';return;}
    st.textContent='Actualizado: '+data.trades_count+' fills importados';st.style.color='var(--buy)';
    _thCharts={};_thLoaded=false;_thData=null;
    loadTradesHistory();
  }).catch(e=>{
    btn.disabled=false;btn.style.opacity='1';
    st.textContent='Error: '+e.message;st.style.color='var(--sell)';
  });
}

function _thComputeSummary(trades){
  // con 0 resultados hay que devolver un resumen en cero: devolver null dejaba
  // las tarjetas con los numeros del filtro anterior (ej. "Shorts (0)" -> 18 trades)
  if(!trades||!trades.length)return {total_trades:0,wins:0,losses:0,breakeven:0,win_rate:0,
    total_pnl:0,best_trade:null,worst_trade:null,avg_duration_days:0,avg_return_pct:0,
    weighted_return_pct:0,total_commissions:0,stocks_count:0,etfs_count:0,options_count:0};
  let wins=trades.filter(t=>t.result==='WIN');
  let losses=trades.filter(t=>t.result==='LOSS');
  let durs=trades.filter(t=>t.duration_days>0).map(t=>t.duration_days);
  let pnl=trades.reduce((a,t)=>a+t.pnl,0);
  let comm=trades.reduce((a,t)=>a+t.commissions,0);
  let cap=trades.reduce((a,t)=>a+(t.invested>0?t.invested:0),0);
  let best=trades.reduce((a,t)=>t.pnl>a.pnl?t:a,trades[0]);
  let worst=trades.reduce((a,t)=>t.pnl<a.pnl?t:a,trades[0]);
  return {
    total_trades:trades.length, wins:wins.length, losses:losses.length,
    breakeven:trades.length-wins.length-losses.length,
    weighted_return_pct:cap>0?+(pnl/cap*100).toFixed(2):0,
    win_rate:(wins.length+losses.length)?+(wins.length/(wins.length+losses.length)*100).toFixed(1):0,
    total_pnl:+pnl.toFixed(2),
    best_trade:{symbol:best.symbol,pnl:best.pnl,pnl_pct:best.pnl_pct},
    worst_trade:{symbol:worst.symbol,pnl:worst.pnl,pnl_pct:worst.pnl_pct},
    avg_duration_days:durs.length?Math.round(durs.reduce((a,d)=>a+d,0)/durs.length):0,
    avg_return_pct:+(trades.reduce((a,t)=>a+t.pnl_pct,0)/trades.length).toFixed(2),
    total_commissions:+comm.toFixed(2),
    stocks_count:trades.filter(t=>t.type==='STK').length,
    etfs_count:trades.filter(t=>t.type==='ETF').length,
    options_count:trades.filter(t=>t.type==='OPT'||t.type==='SPREAD').length,
  };
}

function renderThSummary(s,filterLabel){
  // {} es truthy: sin total_trades el render explotaba en s.weighted_return_pct
  // .toFixed y, como el throw cae despues de ocultar el loading, el tab quedaba
  // completamente en blanco (sin error ni CTA).
  if(!s||s.total_trades===undefined)s=_thComputeSummary([]);
  if(!s)return;
  let el=document.getElementById('th-summary');
  let wrColor=s.win_rate>=60?'color:var(--buy)':s.win_rate>=40?'color:var(--hold)':'color:var(--sell)';
  let pnlColor=s.total_pnl>=0?'color:var(--buy)':'color:var(--sell)';
  let h='';
  let sub0=filterLabel||((s.stocks_count||0)+' acciones, '+(s.etfs_count||0)+' ETFs, '+(s.options_count||0)+' opciones');
  h+='<div class="th-card"><div class="label">Total Trades</div><div class="value">'+s.total_trades+'</div><div class="sub">'+sub0+'</div></div>';
  let wrSub=s.wins+'W / '+s.losses+'L'+(s.breakeven?' / '+s.breakeven+' sin P&L':'');
  h+='<div class="th-card"><div class="label">Win Rate</div><div class="value" style="'+wrColor+'">'+s.win_rate+'%</div><div class="sub">'+wrSub+'</div></div>';
  h+='<div class="th-card"><div class="label">P&L Total</div><div class="value" style="'+pnlColor+'">'+(s.total_pnl<0?'-':'+')+'$'+fmtN(Math.abs(s.total_pnl))+'</div><div class="sub">Comisiones: $'+fmtN(s.total_commissions)+'</div></div>';
  // ponderado por capital: el promedio simple de % daba -40% junto a un P&L
  // de +$184k (una opcion de $300 que expira pesaba igual que una accion de $80k)
  let wr2=(s.weighted_return_pct!==undefined&&s.weighted_return_pct!==null)?s.weighted_return_pct:s.avg_return_pct;
  h+='<div class="th-card" title="P&L total sobre el capital invertido en los trades cerrados. Promedio simple de retornos: '+(s.avg_return_pct||0).toFixed(1)+'%"><div class="label">Retorno s/ Capital</div><div class="value" style="'+(wr2>=0?'color:var(--buy)':'color:var(--sell)')+'">'+(wr2>=0?'+':'')+wr2.toFixed(1)+'%</div><div class="sub">Duracion prom: '+s.avg_duration_days+'d</div></div>';
  if(s.best_trade){
    let _bs=s.best_trade.pnl<0?'-':'+';
    h+='<div class="th-card"><div class="label">Mejor Trade</div><div class="value" style="color:var(--buy)">'+s.best_trade.symbol+'</div><div class="sub">'+_bs+'$'+fmtN(Math.abs(s.best_trade.pnl))+' ('+(s.best_trade.pnl_pct<0?'':'+')+s.best_trade.pnl_pct.toFixed(1)+'%)</div></div>';
  }
  if(s.worst_trade){
    let _ws=s.worst_trade.pnl<0?'-':'+';
    h+='<div class="th-card"><div class="label">Peor Trade</div><div class="value" style="color:var(--sell)">'+s.worst_trade.symbol+'</div><div class="sub">'+_ws+'$'+fmtN(Math.abs(s.worst_trade.pnl))+' ('+s.worst_trade.pnl_pct.toFixed(1)+'%)</div></div>';
  }
  el.innerHTML=h;
}

function filterTrades(f){
  _thFilter=f;
  document.querySelectorAll('.th-filter-btn').forEach(b=>b.classList.remove('active'));
  document.querySelector('.th-filter-btn[onclick*="\''+f+'\'"]').classList.add('active');
  if(!_thData)return;
  let filtered=_thData.trades.filter(t=>_thFilterMatch(t,f));
  let labels={all:null,stk:'Solo acciones',etf:'Solo ETFs',opt:'Solo opciones',win:'Solo ganadores',loss:'Solo perdedores',short:'Solo shorts'};
  if(f==='all'){renderThSummary(_thData.summary);}
  else{let cs=_thComputeSummary(filtered);if(cs)renderThSummary(cs,labels[f]);}
  renderThList(_thData.trades);
}

function _thFilterMatch(t,f){
  if(f==='all')return true;
  if(f==='stk')return t.type==='STK';
  if(f==='etf')return t.type==='ETF';
  if(f==='opt')return t.type==='OPT'||t.type==='SPREAD';
  if(f==='win')return t.result==='WIN';
  if(f==='loss')return t.result==='LOSS';
  if(f==='short')return t.direction==='SHORT';
  return true;
}

function renderThList(trades){
  let el=document.getElementById('th-list');
  // Destroy old charts
  Object.keys(_thCharts).forEach(k=>{scDestroy(_scReg['th_'+k]);_scReg['th_'+k]=null;});
  _thCharts={};

  let filtered=trades.filter(t=>_thFilterMatch(t,_thFilter));
  if(filtered.length===0){
    el.innerHTML='<div style="text-align:center;color:var(--muted);padding:40px">No hay trades que coincidan con el filtro.</div>';
    return;
  }

  let h='';
  filtered.forEach((t,i)=>{
    // el signo sale del valor, no de '>=0': antes los negativos quedaban
    // sin '-' y con Math.abs se mostraba una perdida como "$5,428.84"
    let pnlColor=t.pnl>0?'var(--buy)':(t.pnl<0?'var(--sell)':'var(--hold)');
    let pnlSign=t.pnl>0?'+':(t.pnl<0?'-':'');
    let typeBadge=t.type==='STK'?'stk':t.type==='ETF'?'etf':t.type==='SPREAD'?'spread':'opt';
    let optDetail=t.option_detail?'<span class="th-trade-badge '+typeBadge+'" style="font-size:9px;padding:2px 7px">'+t.option_detail+'</span>':'';

    h+='<div class="th-trade" id="th-trade-'+i+'">';
    h+='<div class="th-trade-header" onclick="toggleThTrade('+i+')">';
    h+='<span class="th-trade-sym">'+t.symbol+'</span>';
    let _tnm=symName(t.symbol);
    // span siempre presente (data-sym): _syncNames() lo completa cuando el
    // nombre llega después (el escáner puede seguir llenándose tras render)
    h+='<span class="th-trade-name" data-sym="'+t.symbol+'"'+(_tnm?' title="'+_tnm.replace(/"/g,'&quot;')+'"':'')+'>'+_tnm+'</span>';
    h+='<span class="th-trade-badge '+typeBadge+'">'+t.type+'</span>';
    if(t.estimated_entry)h+='<span class="th-trade-badge estimated">ENTRADA EST.</span>';
    h+=optDetail;
    let _rescls=t.result==='WIN'?'win':(t.result==='LOSS'?'loss':'be');
    h+='<span class="th-trade-badge '+_rescls+'">'+(t.result==='BE'?'SIN P&L':t.result)+'</span>';
    if(t.direction==='SHORT')h+='<span class="th-trade-badge short" title="Venta en corto: se abrio vendiendo y se cerro comprando">SHORT</span>';
    else if(t.direction==='CREDITO')h+='<span class="th-trade-badge credito" title="Se abrio cobrando prima neta">CREDITO</span>';
    if(t.partial_exit)h+='<span class="th-trade-badge estimated" title="Cierre parcial: queda posicion abierta. El P&L mostrado es solo el realizado.">PARCIAL</span>';
    h+='<span class="th-trade-dates">'+t.entry_date+' &rarr; '+t.exit_date+' ('+t.duration_days+'d)</span>';
    h+='<div class="th-trade-metrics">';
    h+='<div class="th-trade-metric"><div class="val" style="color:'+pnlColor+'">'+pnlSign+'$'+fmtN(Math.abs(t.pnl))+'</div><div class="lbl">P&L</div></div>';
    // el % ya trae su propio signo: prefijar pnlSign daba "- -40.3%"
    h+='<div class="th-trade-metric"><div class="val" style="color:'+pnlColor+'">'+(t.pnl_pct>0?'+':'')+t.pnl_pct.toFixed(1)+'%</div><div class="lbl">Retorno</div></div>';
    h+='</div>';
    h+='<span class="th-trade-expand">&#9662;</span>';
    h+='</div>';

    // Body (hidden until toggled)
    h+='<div class="th-trade-body" id="th-body-'+i+'">';

    // Trade summary row
    h+='<div class="th-detail-grid" style="margin-top:14px">';

    // Left: trade details
    h+='<div>';
    h+='<div class="th-detail-section">';
    h+='<div class="th-detail-title">Detalle del Trade</div>';
    h+='<table class="th-fills-table"><tbody>';
    // las etiquetas siguen a la direccion: en un short se entra VENDIENDO, y
    // en un spread por credito lo que se arriesga no es un "monto invertido"
    let _isOpt=(t.type==='OPT'||t.type==='SPREAD');
    let _lblIn=t.direction==='SHORT'?'Precio Venta (entrada)':(_isOpt?'Prima neta apertura':'Precio Entrada');
    let _lblOut=t.direction==='SHORT'?'Precio Compra (salida)':(_isOpt?'Prima neta cierre':'Precio Salida');
    let _lblCap=t.direction==='CREDITO'?'Prima cobrada':(_isOpt?'Prima pagada':'Monto Invertido');
    h+='<tr><td style="color:var(--muted)">'+_lblIn+'</td><td style="font-weight:700">$'+Math.abs(t.entry_price).toFixed(2)+(t.estimated_entry?' (est.)':'')+(_isOpt?' /contrato':'')+'</td></tr>';
    h+='<tr><td style="color:var(--muted)">'+_lblOut+'</td><td style="font-weight:700">$'+Math.abs(t.exit_price).toFixed(2)+(_isOpt?' /contrato':'')+'</td></tr>';
    h+='<tr><td style="color:var(--muted)">Cantidad</td><td>'+t.quantity+(t.type!=='STK'&&t.type!=='ETF'?' contratos':' acciones')+'</td></tr>';
    h+='<tr><td style="color:var(--muted)">'+_lblCap+'</td><td>$'+fmtN(t.invested)+'</td></tr>';
    h+='<tr><td style="color:var(--muted)">Comisiones</td><td>$'+t.commissions.toFixed(2)+'</td></tr>';
    h+='<tr><td style="color:var(--muted)">P&L Neto</td><td style="color:'+pnlColor+';font-weight:700">'+pnlSign+'$'+fmtN(Math.abs(t.pnl))+'</td></tr>';
    h+='</tbody></table>';
    h+='</div>';

    // Fills breakdown
    if(t.buy_fills&&t.buy_fills.length>0){
      h+='<div class="th-detail-section">';
      h+='<div class="th-detail-title">Compras</div>';
      h+='<table class="th-fills-table"><thead><tr><th>Fecha</th><th>Qty</th><th>Precio</th></tr></thead><tbody>';
      t.buy_fills.forEach(f=>{
        h+='<tr><td>'+f.date+'</td><td>'+f.qty+'</td><td>$'+f.price.toFixed(2)+'</td></tr>';
      });
      h+='</tbody></table></div>';
    }
    if(t.sell_fills&&t.sell_fills.length>0){
      h+='<div class="th-detail-section">';
      h+='<div class="th-detail-title">Ventas</div>';
      h+='<table class="th-fills-table"><thead><tr><th>Fecha</th><th>Qty</th><th>Precio</th></tr></thead><tbody>';
      t.sell_fills.forEach(f=>{
        h+='<tr><td>'+f.date+'</td><td>'+f.qty+'</td><td>$'+f.price.toFixed(2)+'</td></tr>';
      });
      h+='</tbody></table></div>';
    }
    h+='</div>';

    // Right: thesis + context (loaded on demand)
    h+='<div>';
    h+='<div class="th-detail-section" id="th-thesis-'+i+'">';
    h+='<div class="th-detail-title">Tesis de Entrada</div>';
    h+='<div class="th-detail-text" id="th-entry-thesis-'+i+'" style="color:var(--muted);font-style:italic">Se cargara al expandir...</div>';
    h+='</div>';
    h+='<div class="th-detail-section">';
    h+='<div class="th-detail-title">Tesis de Salida</div>';
    h+='<div class="th-detail-text" id="th-exit-thesis-'+i+'" style="color:var(--muted);font-style:italic">Se cargara al expandir...</div>';
    h+='</div>';
    h+='<div id="th-context-'+i+'"></div>';
    h+='<div id="th-lessons-'+i+'"></div>';
    h+='</div>';

    h+='</div>';

    // Stack sincronizado (velas + MACD + RSI + Koncorde), se carga al expandir
    h+=scStackHTML('th_'+i,SC_LEGEND_TRADE);

    h+='</div>';  // th-trade-body
    h+='</div>';  // th-trade
  });
  el.innerHTML=h;
}

function toggleThTrade(idx){
  let card=document.getElementById('th-trade-'+idx);
  if(!card)return;
  let wasOpen=card.classList.contains('open');
  card.classList.toggle('open');

  if(!wasOpen&&!_thCharts[idx]){
    // Load chart data on first expand
    let filtered=(_thData?_thData.trades:[]).filter(t=>_thFilterMatch(t,_thFilter));
    let trade=filtered[idx];
    if(!trade)return;
    _thCharts[idx]={loading:true};
    let candleEl=document.getElementById('th-candle-'+idx);
    if(candleEl)candleEl.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:13px;padding:40px">Cargando grafico y análisis...</div>';

    fetch('/api/trades-history/chart/'+encodeURIComponent(trade.id)+'?symbol='+trade.symbol+'&entry='+trade.entry_date+'&exit='+trade.exit_date+'&dir='+encodeURIComponent(trade.direction||'LONG'))
      .then(r=>r.json())
      .then(chart=>{
        if(chart.error){
          // liberar el slot: con {loading:true} pegado, el guard de arriba
          // impedia reintentar al colapsar y volver a expandir
          delete _thCharts[idx];
          if(candleEl)candleEl.innerHTML='<div style="padding:20px;color:var(--muted);text-align:center">'+_mpEsc(chart.error)+'</div>';
          return;
        }
        _renderThTradeChart(idx,trade,chart);
      }).catch(e=>{
        delete _thCharts[idx];
        if(candleEl)candleEl.innerHTML='<div style="padding:20px;color:var(--sell);text-align:center">Error: '+_mpEsc(e.message)+'</div>';
      });
  }
}

function _renderThTradeChart(idx,trade,chart){
  // Decoraciones: líneas de entrada/salida + flechas BUY/SELL en velas y
  // marcadores del mismo instante en los paneles de indicadores.
  let markers=[],events=[],priceLines=[];
  // En opciones los precios de los fills son PRIMAS del contrato, no precios
  // del subyacente — etiquetarlas como tales sobre las velas del subyacente.
  let sameScale=(trade.type==='STK'||trade.type==='ETF');
  let pxLbl=sameScale?'$':'prima $';
  // En un SHORT la entrada es la VENTA y la salida la COMPRA: dibujar siempre
  // "BUY = entrada" ponia la flecha verde de apertura sobre el cierre.
  let isShort=(trade.direction==='SHORT');
  let openFills=(isShort?trade.sell_fills:trade.buy_fills)||[];
  let closeFills=(isShort?trade.buy_fills:trade.sell_fills)||[];
  let openAct=isShort?'SELL':'BUY', closeAct=isShort?'BUY':'SELL';
  let openColor=isShort?'#c22436':'#0b7a4b', closeColor=isShort?'#0b7a4b':'#c22436';
  if(trade.entry_date){
    markers.push({time:trade.entry_date,position:isShort?'aboveBar':'belowBar',color:openColor,shape:isShort?'arrowDown':'arrowUp',text:openAct+' '+pxLbl+Math.abs(trade.entry_price).toFixed(2)+(trade.estimated_entry?' (est.)':'')});
    events.push({time:trade.entry_date,position:'aboveBar',color:openColor,shape:'circle',text:openAct[0]});
  }
  closeFills.forEach(cf=>{
    markers.push({time:cf.date,position:isShort?'belowBar':'aboveBar',color:closeColor,shape:isShort?'arrowUp':'arrowDown',text:closeAct+' '+pxLbl+cf.price.toFixed(2)});
    events.push({time:cf.date,position:'aboveBar',color:closeColor,shape:'circle',text:closeAct[0]});
  });
  markers.sort((a,b)=>a.time<b.time?-1:1);
  events.sort((a,b)=>a.time<b.time?-1:1);
  // Lineas de entrada/salida SOLO para acciones/ETFs: en opciones dibujarlas
  // estira la escala del panel de velas hasta hacerlas ilegibles (prima $0.20
  // vs accion $300). Los marcadores (flechas con la prima) sí se mantienen.
  if(sameScale&&trade.entry_price!=null)priceLines.push({price:trade.entry_price,color:'#2563eb',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'Entrada'});
  if(sameScale&&closeFills.length>0){
    let lastClose=closeFills[closeFills.length-1];
    priceLines.push({price:lastClose.price,color:trade.pnl>=0?'#0b7a4b':'#c22436',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,title:'Salida'});
  }

  scRenderStack({key:'th_'+idx,symbol:trade.symbol||'',period:'ALL',
    chart:{ohlc:chart.ohlc,mas:chart.mas,macd:chart.macd,rsi:chart.rsi,koncorde:chart.koncorde},
    decorate:{priceLines:priceLines,markers:markers,events:events},
    heights:{candle:300,ind:104}});
  _thCharts[idx]=1;

  // Fill in thesis text
  let entryThEl=document.getElementById('th-entry-thesis-'+idx);
  let exitThEl=document.getElementById('th-exit-thesis-'+idx);
  if(entryThEl&&chart.entry_thesis){
    entryThEl.style.fontStyle='normal';
    entryThEl.innerHTML=chart.entry_thesis;
  }
  if(exitThEl&&chart.exit_thesis){
    exitThEl.style.fontStyle='normal';
    exitThEl.innerHTML=chart.exit_thesis;
  }

  // Market context
  let ctxEl=document.getElementById('th-context-'+idx);
  if(ctxEl&&chart.market_context){
    ctxEl.innerHTML='<div class="th-context-box"><div class="th-ctx-label">Contexto de Mercado</div><div class="th-ctx-text">'+chart.market_context+'</div></div>';
  }

  // Lessons
  let lesEl=document.getElementById('th-lessons-'+idx);
  if(lesEl){
    let pnl_pct=trade.pnl_pct;
    let dur=trade.duration_days;
    let lessons=[];
    if(trade.result==='WIN'){
      if(pnl_pct>15)lessons.push('Excelente trade con +'+pnl_pct.toFixed(1)+'% de retorno.');
      else if(pnl_pct>5)lessons.push('Buen trade con +'+pnl_pct.toFixed(1)+'% de retorno.');
      else lessons.push('Trade positivo pero modesto (+'+pnl_pct.toFixed(1)+'%).');
      if(dur<5)lessons.push('Trade muy rapido — buen timing de entrada y salida.');
      else if(dur>60)lessons.push('Posicion mantenida '+dur+' dias — paciencia recompensada.');
    }else if(trade.result==='LOSS'){
      if(pnl_pct<-20)lessons.push('Perdida significativa ('+pnl_pct.toFixed(1)+'%). Revisar si el stop loss fue respetado.');
      else if(pnl_pct<-10)lessons.push('Perdida considerable ('+pnl_pct.toFixed(1)+'%). Evaluar si las señales de salida se activaron a tiempo.');
      else lessons.push('Perdida controlada ('+pnl_pct.toFixed(1)+'%).');
      if(trade.type!=='STK'&&pnl_pct<=-90)lessons.push('Opcion expiro sin valor — riesgo inherente de opciones.');
    }else{
      // BE: P&L exactamente 0. Narrarlo como "Perdida controlada (0.0%)"
      // contradecia el badge "SIN P&L" de la misma tarjeta.
      lessons.push('Trade cerrado sin P&L: salio plano, ni ganancia ni perdida.');
    }
    if(lessons.length>0){
      lesEl.innerHTML='<div class="th-lessons-box"><div class="th-les-label">Análisis del Trade</div><div class="th-les-text">'+lessons.join(' ')+'</div></div>';
    }
  }
}
</script>
</body>
</html>"""


@flask_app.route("/")
def index():
    return Response(DASHBOARD_HTML, mimetype="text/html")


@flask_app.route("/api/data")
def api_data():
    # El lock cubre SOLO el snapshot del cache. Antes envolvia tambien
    # compute_top3 (que dispara _fetch_fundamentals: varias requests HTTP
    # por simbolo al vencer el TTL) y la serializacion de ~100 simbolos con
    # 5 años de series: run_analysis, que necesita el lock milisegundos por
    # simbolo, quedaba frenado decenas de segundos en cada request.
    with update_lock:
        snapshot = dict(analysis_cache)
        lu, lu_ts = last_update_time, last_update_ts
    results, stale_map = {}, {}
    # Misma fuente de verdad que compute_top3 (universe_items): la tabla y el
    # ranking no pueden discrepar sobre que simbolos estan vigentes.
    for sym, sig, stale in universe_items(snapshot, stock_list):
        if sig is None:
            results[sym] = None
            if stale:
                stale_map[sym] = stale
            continue

        rt_price, mkt = get_rt_price(sym)
        price = rt_price if rt_price else sig.get("price", 0)

        entry = {
            "signal": sig["signal"],
            "signal_label": sig.get("signal_label", sig["signal"]),
            "strength": float(sig.get("strength", 0)),
            "conditions_met": int(sig.get("conditions_met", 0)),
            "macd_ok": bool(sig.get("macd_ok", False)),
            "rsi_ok": bool(sig.get("rsi_ok", False)),
            "konc_ok": bool(sig.get("konc_ok", False)),
            "macd_detail": sig.get("macd_detail", ""),
            "rsi_detail": sig.get("rsi_detail", ""),
            "konc_detail": sig.get("konc_detail", ""),
            "price": float(price),
            "dollar_vol": float(sig.get("dollar_vol", 0)),
            "values": sig.get("values", {}),
            "lite": chart_lite(sig.get("chart")),
            "pattern": sig.get("pattern"),
            "fib": sig.get("fib"),
            "candles": sig.get("candles"),
        }

        # Backtest metrics
        bt = sig.get("backtest", {})
        entry["confidence"] = bt.get("confidence") or 0
        entry["buy_avg_return"] = bt.get("buy_avg_return")
        entry["sell_avg_return"] = bt.get("sell_avg_return")
        entry["buy_count"] = bt.get("buy_count") or 0
        entry["sell_count"] = bt.get("sell_count") or 0

        # Enriquecimiento (beta/RS/RVOL + analistas/insiders/short)
        entry["ext"] = enrichment.get_ext(sym)

        bid = mkt.get("delayed_bid") or mkt.get("bid")
        ask = mkt.get("delayed_ask") or mkt.get("ask")
        vol = mkt.get("delayed_volume") or mkt.get("volume")
        if bid: entry["bid"] = float(bid)
        if ask: entry["ask"] = float(ask)
        if vol: entry["volume"] = float(vol)

        results[sym] = entry

    top3 = compute_top3(snapshot, universe=stock_list)
    audit_universe(snapshot, stock_list, "acciones")

    return Response(to_json({
        "results": results,
        "stale": stale_map,
        "last_update": lu,
        "last_update_ts": lu_ts,
        "signals_as_of": max((_analysis_as_of(s) for s in snapshot.values() if s),
                             default=""),
        "signals_label": signals_label(snapshot),
        "port": config.IB_PORT,
        "account": portfolio.account_mode(),
        "top3": top3,
    }), mimetype="application/json")


@flask_app.route("/api/etf-data")
def api_etf_data():
    # idem api_data: el lock cubre solo el snapshot, no la red ni la serializacion
    with etf_update_lock:
        snapshot = dict(etf_analysis_cache)
        lu, lu_ts = etf_last_update_time, etf_last_update_ts
    results, stale_map = {}, {}
    # Misma fuente de verdad que compute_top3 — ver universe_items.
    for sym, sig, stale in universe_items(snapshot, etf_list):
        if sig is None:
            results[sym] = None
            if stale:
                stale_map[sym] = stale
            continue

        rt_price, mkt = get_etf_rt_price(sym)
        price = rt_price if rt_price else sig.get("price", 0)

        entry = {
            "signal": sig["signal"],
            "signal_label": sig.get("signal_label", sig["signal"]),
            "strength": float(sig.get("strength", 0)),
            "conditions_met": int(sig.get("conditions_met", 0)),
            "macd_ok": bool(sig.get("macd_ok", False)),
            "rsi_ok": bool(sig.get("rsi_ok", False)),
            "konc_ok": bool(sig.get("konc_ok", False)),
            "macd_detail": sig.get("macd_detail", ""),
            "rsi_detail": sig.get("rsi_detail", ""),
            "konc_detail": sig.get("konc_detail", ""),
            "price": float(price),
            "dollar_vol": float(sig.get("dollar_vol", 0)),
            "values": sig.get("values", {}),
            "lite": chart_lite(sig.get("chart")),
            "pattern": sig.get("pattern"),
            "fib": sig.get("fib"),
            "candles": sig.get("candles"),
        }

        bt = sig.get("backtest", {})
        entry["confidence"] = bt.get("confidence") or 0
        entry["buy_avg_return"] = bt.get("buy_avg_return")
        entry["sell_avg_return"] = bt.get("sell_avg_return")
        entry["buy_count"] = bt.get("buy_count") or 0
        entry["sell_count"] = bt.get("sell_count") or 0

        # Enriquecimiento (beta/RS/RVOL + analistas/insiders/short)
        entry["ext"] = enrichment.get_ext(sym)

        bid = mkt.get("delayed_bid") or mkt.get("bid")
        ask = mkt.get("delayed_ask") or mkt.get("ask")
        vol = mkt.get("delayed_volume") or mkt.get("volume")
        if bid: entry["bid"] = float(bid)
        if ask: entry["ask"] = float(ask)
        if vol: entry["volume"] = float(vol)

        results[sym] = entry

    etf_top3 = compute_top3(snapshot,
                            min_target_pct=getattr(config, "MIN_OPPORTUNITY_TARGET_PCT_ETF", None),
                            universe=etf_list)
    audit_universe(snapshot, etf_list, "etfs")

    return Response(to_json({
        "results": results,
        "stale": stale_map,
        "last_update": lu,
        "last_update_ts": lu_ts,
        "signals_as_of": max((_analysis_as_of(s) for s in snapshot.values() if s),
                             default=""),
        "signals_label": signals_label(snapshot),
        "port": config.IB_PORT,
        "account": portfolio.account_mode(),
        "top3": etf_top3,
    }), mimetype="application/json")


intraday_lock = threading.Lock()
intraday_cache = {}  # {(symbol, period): {"data": ..., "ts": float}}
_INTRADAY_CACHE_MAX = 400


def _purge_intraday_cache(ttl):
    """Descarta entradas vencidas y acota el tamaño del cache.

    /api/bars/<symbol>/<period> acepta cualquier simbolo, y cada entrada guarda
    OHLC + 4 series de indicadores: sin purga, un cliente puede hacerlo crecer
    sin techo pidiendo tickers arbitrarios.
    """
    now = time.time()
    for k in [k for k, v in intraday_cache.items() if now - v.get("ts", 0) > ttl]:
        intraday_cache.pop(k, None)
    if len(intraday_cache) > _INTRADAY_CACHE_MAX:
        for k in sorted(intraday_cache, key=lambda k: intraday_cache[k].get("ts", 0)
                        )[:len(intraday_cache) - _INTRADAY_CACHE_MAX]:
            intraday_cache.pop(k, None)


def _build_ohlc(df):
    """Convierte DataFrame de barras IB a lista OHLC para charts."""
    ohlc = []
    for _, row in df.iterrows():
        d = str(row["date"]).strip()
        # IB intraday: "20240315  14:30:00" → unix timestamp
        if ":" in d:
            parts = d.split()
            ds = parts[0].replace("-", "")
            ts_str = parts[1] if len(parts) > 1 else "00:00:00"
            try:
                dt_obj = datetime.strptime(ds + ts_str, "%Y%m%d%H:%M:%S")
                ts = int(dt_obj.timestamp())
            except ValueError:
                continue
            ohlc.append({
                "time": ts,
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
            })
        else:
            # Daily: "YYYY-MM-DD" o "YYYYMMDD"
            ds = d.replace("-", "").replace(" ", "")
            if len(ds) >= 8:
                ts = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
            else:
                ts = d
            ohlc.append({
                "time": ts,
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
            })
    return ohlc


def _safe_round(x, nd):
    """round() que mapea NaN/inf -> None (para series de indicadores intradia
    donde Koncorde/MACD pueden no tener suficiente calentamiento)."""
    try:
        xf = float(x)
        if math.isnan(xf) or math.isinf(xf):
            return None
        return round(xf, nd)
    except (ValueError, TypeError):
        return None


def _attach_bar_indicators(payload, ind_df, k):
    """Calcula MACD/RSI/Koncorde sobre ind_df (con calentamiento) y agrega al
    payload SOLO las ultimas k filas (la ventana visible), index-parallel a
    payload['ohlc']. Compartido por local y cloud (mismo contrato)."""
    if ind_df is None or len(ind_df) < 30 or k <= 0:
        return payload
    try:
        ind = indicators.calculate_all(ind_df)
        m, r, kc = ind["macd"], ind["rsi"], ind["koncorde"]

        def tail(series, nd):
            return [_safe_round(x, nd) for x in series.iloc[-k:].tolist()]

        payload["macd"] = {
            "macd": tail(m["macd"], 3),
            "signal": tail(m["signal"], 3),
            "hist": tail(m["hist"], 3),
        }
        payload["rsi"] = tail(r["rsi"], 1)
        payload["koncorde"] = {
            "verde": tail(kc["verde"], 1),
            "marron": tail(kc["marron"], 1),
            "azul": tail(kc["azul"], 1),
            "media": tail(kc["media"], 1),
        }
    except Exception as e:
        print(f"  Error calculando indicadores intradia: {e}")
    return payload


def _bars_payload_yf(symbol, period):
    """Payload intradia completo {ohlc, macd, rsi, koncorde} via yfinance.

    Descarga una ventana AMPLIA (calentamiento para MACD/RSI/Koncorde), calcula
    los indicadores sobre toda la serie y luego recorta ohlc + indicadores a la
    ventana visible (index-parallel). Timestamps unix para Lightweight Charts.

    period: '1h' (muestra ~1 mes), '30m' (~1 semana), '15m' (~2 dias),
    '4h' (~1 mes, resampleado de 1h; legado)."""
    import yfinance as yf
    # (yf_period, interval, dias_visibles, resample)
    cfg = {
        "4h": ("3mo", "1h", 30, "4h"),
        "1h": ("3mo", "1h", 30, None),
        "30m": ("1mo", "30m", 7, None),
        "15m": ("60d", "15m", 2, None),
    }
    if period not in cfg:
        return {"ohlc": []}
    yf_period, interval, disp_days, resample = cfg[period]
    h = yf.Ticker(symbol.replace(" ", "-")).history(
        period=yf_period, interval=interval, auto_adjust=False)
    if h is None or h.empty:
        return {"ohlc": []}
    if resample:
        h = h.resample(resample).agg({
            "Open": "first", "High": "max", "Low": "min",
            "Close": "last", "Volume": "sum"}).dropna()

    # Ventana visible = ultimos disp_days dias de trading
    all_days = sorted(set(h.index.date))
    keep_days = set(all_days[-disp_days:])
    disp_flags = [d in keep_days for d in h.index.date]
    k = sum(1 for f in disp_flags if f)
    if k <= 0:
        return {"ohlc": []}

    # DataFrame para indicadores (toda la serie calentada)
    ind_df = pd.DataFrame({
        "open": h["Open"].astype(float).values,
        "high": h["High"].astype(float).values,
        "low": h["Low"].astype(float).values,
        "close": h["Close"].astype(float).values,
        "volume": h["Volume"].astype(float).fillna(0).values,
    })

    payload = {"ohlc": []}
    idxs = h.index.tolist()
    for i in range(len(h)):
        if not disp_flags[i]:
            continue
        try:
            payload["ohlc"].append({
                "time": int(idxs[i].timestamp()),
                "open": round(float(h["Open"].iloc[i]), 2),
                "high": round(float(h["High"].iloc[i]), 2),
                "low": round(float(h["Low"].iloc[i]), 2),
                "close": round(float(h["Close"].iloc[i]), 2),
            })
        except (ValueError, TypeError):
            continue
    # Recortar indicadores a la misma cantidad de filas visibles realmente emitidas
    _attach_bar_indicators(payload, ind_df, len(payload["ohlc"]))
    return payload


def _fetch_bars_yf(symbol, period):
    """Compat: devuelve solo la lista OHLC (usado por callers legados)."""
    return _bars_payload_yf(symbol, period).get("ohlc", [])


@flask_app.route("/api/spy-pulse")
def api_spy_pulse():
    """Pulso del Mercado (tarjeta del tab ETF): analisis tecnico del SPY via
    market_pulse.py, cache 10 min. Server-side puro (yfinance), con o sin TWS.
    No confundir con /api/market-pulse (quotes + sentimiento del briefing)."""
    return Response(to_json(market_pulse.get_market_pulse()),
                    mimetype="application/json")


@flask_app.route("/api/chart/<path:symbol>")
def api_chart(symbol):
    """El chart COMPLETO de un simbolo del escaner (acciones o ETFs), bajo
    demanda: las filas de /api/data solo traen `lite` (ver chart_lite)."""
    with update_lock:
        sig = analysis_cache.get(symbol) or etf_analysis_cache.get(symbol)
    chart = (sig or {}).get("chart")
    if not chart:
        return jsonify({"error": "sin analisis", "symbol": symbol}), 404
    return Response(to_json({"symbol": symbol, "chart": chart,
                             "v": chart_version(chart)}),
                    mimetype="application/json")


@flask_app.route("/api/bars/<symbol>/<period>")
def api_bars(symbol, period):
    """Endpoint on-demand para barras intraday (4h, 1h, 15min).
    IB primero si esta conectado; fallback a yfinance (TWS caida/ausente)."""
    configs = {
        "4h": ("1 M", "4 hours"),
        "1h": ("1 M", "1 hour"),
        "30m": ("1 W", "30 mins"),
        "15m": ("2 D", "15 mins"),
    }
    if period not in configs:
        return Response('{"error":"invalid"}', status=400, mimetype="application/json")

    cache_key = (symbol, period)
    cached = intraday_cache.get(cache_key)
    if cached and time.time() - cached["ts"] < 300:
        return Response(to_json(cached["data"]), mimetype="application/json")

    dur, bar_size = configs[period]
    result = {"ohlc": []}

    # 1. IB (solo si hay conexion viva)
    if ib_app is not None and ib_app.isConnected():
        try:
            with intraday_lock:
                req_id = next_ondemand_req_id()
                contract = make_contract(symbol)
                ib_app.historical_data[req_id] = []
                ib_app.hist_done[req_id] = False
                ib_app.reqHistoricalData(
                    req_id, contract, "", dur, bar_size,
                    config.HIST_WHAT_TO_SHOW, 1, 1, False, []
                )
                start = time.time()
                while not ib_app.hist_done.get(req_id, False) and time.time() - start < 30:
                    time.sleep(0.2)
                # leer DENTRO del lock: afuera, otro request podia reiniciar el
                # buffer de este req_id antes de que lo consumieramos
                data = ib_app.historical_data.pop(req_id, [])
                ib_app.hist_done.pop(req_id, None)

            if data:
                df = pd.DataFrame(data)
                result["ohlc"] = _build_ohlc(df)
                # Indicadores sobre las mismas barras (sin calentamiento extra:
                # Koncorde puede quedar en null si hay <255 barras; MACD/RSI ok).
                if "volume" in df.columns:
                    ind_df = df[["open", "high", "low", "close", "volume"]].astype(float)
                    _attach_bar_indicators(result, ind_df, len(result["ohlc"]))
        except Exception as e:
            print(f"  Error fetching {period} bars for {symbol} via IB: {e}")

    # 2. Fallback yfinance: TWS caida, desconectada o respuesta vacia
    if not result["ohlc"]:
        try:
            result = _bars_payload_yf(symbol, period)
        except Exception as e:
            print(f"  Error fetching {period} bars for {symbol} via yfinance: {e}")

    # Solo cachear exitos: guardar un {"ohlc": []} de un fallo transitorio
    # dejaba ese simbolo sin panel intradia los 5 minutos del TTL aunque la
    # fuente se recuperara al instante siguiente.
    if result.get("ohlc"):
        intraday_cache[cache_key] = {"data": result, "ts": time.time()}
        _purge_intraday_cache(300)
    return Response(to_json(result), mimetype="application/json")


# ══════════════════════════════════════════════════════════════
#  PORTFOLIO ENDPOINTS
# ══════════════════════════════════════════════════════════════

def _compute_position_verdict(data, position, levels=None):
    """Veredicto multi-factor que replica los mismos indicadores del escaner:
    MACD (histograma + slope), RSI (nivel + slope), Koncorde (marron vs media,
    flujo institucional azul), medias móviles (precio vs SMA200/50/20, golden/
    death cross), y backtest 5Y — MAS la estructura tecnica del grafico:
    pisos/techos horizontales reales (_find_sr_levels), canal de regresion
    ±2σ (_regression_channel) y la asimetria de aguantar una lectura bajista
    (caida proyectada vs. distancia a la invalidacion). Cada factor aporta a
    un puntaje bull o bear ponderado; el veredicto se combina con la situacion
    de la posicion (costo, P&L, distancia al stop IB y al target sugerido).

    Returns dict:
      verdict: 'SELL' | 'REDUCE' | 'HOLD' | 'ADD'
      urgency: 'high' | 'medium' | 'low'
      headline: texto corto para el card
      reason: 1-2 frases resumidas basadas en los factores dominantes
      trend: 'up' | 'down' | 'flat'
      bull_score / bear_score: 0-100 (nivel de convergencia)
      factors: lista de dicts {name, detail, side: 'bull'|'bear'|'neutral', weight}
    """
    sig = data.get("signal", "HOLD")
    sig_label = data.get("signal_label", sig) or sig
    strength = data.get("strength", 0) or 0
    conds = data.get("conditions_met", 0) or 0
    price = data.get("price") or 0
    vals = data.get("values") or {}
    chart = data.get("chart") or {}
    mas = chart.get("mas") or {}
    bt = data.get("backtest") or {}

    pos = position or {}
    pnl_pct = pos.get("pnl_pct", 0) or 0
    avg_cost = pos.get("costo_promedio") or 0
    sl_ib = pos.get("stop_loss")   # SL activo en IB
    tp_ib = pos.get("take_profit")  # TP activo en IB
    # Precio vivo de IB para todo lo que se compara con el P&L de la posicion
    # (data["price"] es el cierre del analisis y puede diferir intradia)
    px_live = pos.get("precio_actual") or price
    # OPCIONES: todo lo que sigue mide el SUBYACENTE, asi que el precio de
    # referencia es el del subyacente — `precio_actual` de un contrato es su
    # PRIMA, y compararla contra la SMA200 de la accion es el bug que hacia
    # que la ficha narrara un PUT como si fuera una tenencia larga.
    opt = pos.get("option") or None
    if opt:
        px_live = opt.get("underlying_price") or price
    elif pos.get("option_unresolved"):
        # Opcion de la que no se pudo resolver el contrato (bridge viejo, sin
        # right/strike/expiry). Sin saber si es call o put no hay direccion, y
        # correr el motor igual es volver al bug: decia VENDER sobre un put
        # cuya tesis se estaba cumpliendo. Mejor decir que no se puede leer.
        return {
            "verdict": "HOLD", "urgency": "low",
            "headline": "SIN DATOS DEL CONTRATO",
            "reason": ("Esta tenencia es una opcion, pero no llegaron los datos del "
                       "contrato (tipo, strike, vencimiento), asi que no se sabe si "
                       "gana cuando el subyacente sube o cuando baja — y sin eso "
                       "cualquier veredicto seria un volado. El grafico de abajo es "
                       "de la ACCION. Para que la ficha funcione hay que reinstalar "
                       "el bridge."),
            "trend": "flat", "bull_score": 0, "bear_score": 0,
            "fav_score": 0, "adv_score": 0, "exposure": None,
            "factors": [], "tech": {},
        }

    lv = levels or {}
    target_sug = lv.get("target") or 0
    stop_sug = lv.get("stop_loss") or 0

    factors = []   # list of dicts {name, detail, side, weight}
    bull = 0.0
    bear = 0.0

    def _f(name, detail, side, w):
        factors.append({"name": name, "detail": detail, "side": side, "weight": w})
        return w

    # 1) Señal principal (peso 25) — mismo criterio que el escaner
    if sig == "BUY":
        bull += _f("Señal tecnica", f"COMPRA activa 3/3 (fuerza {strength:.1f})", "bull", 25)
    elif sig == "SELL":
        bear += _f("Señal tecnica", f"VENTA activa 3/3 (fuerza {strength:.1f})", "bear", 25)
    else:
        # HOLD: parcial segun signal_label
        label = sig_label.upper()
        if "VENTA INMINENTE" in label:
            bear += _f("Señal tecnica", f"VENTA INMINENTE 2/3 (fuerza {strength:.1f})", "bear", 18)
        elif "COMPRA INMINENTE" in label:
            bull += _f("Señal tecnica", f"COMPRA INMINENTE 2/3 (fuerza {strength:.1f})", "bull", 18)
        elif "VIRANDO A COMPRA" in label:
            bull += _f("Señal tecnica", f"virando a COMPRA ({conds}/3)", "bull", 8)
        elif "VIRANDO A VENTA" in label:
            bear += _f("Señal tecnica", f"virando a VENTA ({conds}/3)", "bear", 8)
        elif "SOBREVENTA" in label:
            bull += _f("Señal tecnica", "zona de sobreventa", "bull", 5)
        elif "SOBRECOMPRA" in label:
            bear += _f("Señal tecnica", "zona de sobrecompra", "bear", 5)
        else:
            _f("Señal tecnica", "neutral, sin señales", "neutral", 0)

    # 2) MACD histograma + slope (peso 12)
    macd_series = (chart.get("macd") or {}).get("hist") or []
    # La ventana del giro es la MISMA que la de signals.py (signals.TURN_LAG):
    # estos factores espejan las condiciones del sistema, y leerlas con otra
    # ventana hace que el veredicto contradiga al label que muestra la tarjeta.
    _lag = signals.TURN_LAG
    if len(macd_series) >= 2 * _lag + 1:
        h0, h1, h2 = (macd_series[-1], macd_series[-1 - _lag],
                      macd_series[-1 - 2 * _lag])
        if h0 is not None and h1 is not None and h2 is not None:
            if h0 < 0 and h0 > h1:
                bull += _f("MACD", f"histograma negativo ({h0:.2f}) pero girando al alza", "bull", 12)
            elif h0 > 0 and h0 < h1:
                bear += _f("MACD", f"histograma positivo ({h0:.2f}) pero girando a la baja", "bear", 12)
            elif h0 > 0 and h0 > h1:
                bull += _f("MACD", f"histograma positivo {h0:.2f} y subiendo", "bull", 6)
            elif h0 < 0 and h0 < h1:
                bear += _f("MACD", f"histograma negativo {h0:.2f} y bajando", "bear", 6)
            else:
                _f("MACD", f"histograma {h0:.2f}, sin direccion clara", "neutral", 0)

    # 3) RSI nivel + slope (peso 10)
    rsi_val = vals.get("rsi")
    rsi_series = chart.get("rsi") or []
    if rsi_val is not None:
        rsi_prev = (rsi_series[-1 - _lag] if len(rsi_series) >= _lag + 1
                    else rsi_val)
        if rsi_val < 30:
            bull += _f("RSI", f"{rsi_val:.0f} SOBREVENTA {'rebotando' if rsi_val > rsi_prev else 'aun cayendo'}",
                       "bull" if rsi_val > rsi_prev else "neutral", 10 if rsi_val > rsi_prev else 5)
        elif rsi_val > 70:
            bear += _f("RSI", f"{rsi_val:.0f} SOBRECOMPRA {'cayendo' if rsi_val < rsi_prev else 'extendiendo'}",
                       "bear" if rsi_val < rsi_prev else "neutral", 10 if rsi_val < rsi_prev else 5)
        elif rsi_val < 40:
            bull += _f("RSI", f"{rsi_val:.0f} zona baja, cerca de sobreventa", "bull", 3)
        elif rsi_val > 60:
            bear += _f("RSI", f"{rsi_val:.0f} zona alta, cerca de sobrecompra", "bear", 3)
        else:
            _f("RSI", f"{rsi_val:.0f} neutral", "neutral", 0)

    # 4) Koncorde marron vs media + slope (peso 10)
    konc = vals.get("koncorde") or {}
    marron = konc.get("marron")
    media = konc.get("media")
    marron_series = (chart.get("koncorde") or {}).get("marron") or []
    if marron is not None and media is not None:
        marron_prev = (marron_series[-1 - _lag] if len(marron_series) >= _lag + 1
                       else marron)
        if marron < media and marron > marron_prev:
            bull += _f("Koncorde", f"marron {marron:.1f} bajo media {media:.1f} pero girando arriba", "bull", 10)
        elif marron > media and marron < marron_prev:
            bear += _f("Koncorde", f"marron {marron:.1f} sobre media {media:.1f} pero girando abajo", "bear", 10)
        elif marron > media:
            bull += _f("Koncorde", f"marron {marron:.1f} sobre media {media:.1f} (fuerza)", "bull", 4)
        else:
            bear += _f("Koncorde", f"marron {marron:.1f} bajo media {media:.1f} (debilidad)", "bear", 3)

    # 5) Flujo institucional (azul) (peso 8)
    azul = konc.get("azul") if isinstance(konc, dict) else None
    if azul is not None:
        if azul > 5:
            bull += _f("Flujo institucional", f"fuerte entrada (azul={azul:.1f})", "bull", 8)
        elif azul > 0:
            bull += _f("Flujo institucional", f"entrada moderada (azul={azul:.1f})", "bull", 3)
        elif azul < -5:
            bear += _f("Flujo institucional", f"fuerte salida (azul={azul:.1f})", "bear", 8)
        elif azul < 0:
            bear += _f("Flujo institucional", f"salida moderada (azul={azul:.1f})", "bear", 3)
        else:
            _f("Flujo institucional", "neutro", "neutral", 0)

    # 6) Precio vs SMA200 - tendencia mayor (peso 10)
    sma200 = mas.get("sma200_val")
    if sma200 and price > 0:
        pct = (price - sma200) / sma200 * 100
        if pct > 5:
            bull += _f("Tendencia mayor", f"precio {pct:+.1f}% sobre SMA200 (alcista clara)", "bull", 10)
        elif pct > 0:
            bull += _f("Tendencia mayor", f"precio {pct:+.1f}% sobre SMA200 (alcista)", "bull", 5)
        elif pct > -5:
            bear += _f("Tendencia mayor", f"precio {pct:.1f}% bajo SMA200 (perdiendo tendencia)", "bear", 3)
        else:
            bear += _f("Tendencia mayor", f"precio {pct:.1f}% bajo SMA200 (bear market)", "bear", 8)

    # 7) Golden/Death Cross SMA50 vs SMA200 (peso 6)
    sma50 = mas.get("sma50_val")
    if sma50 and sma200:
        if sma50 > sma200:
            bull += _f("Cross MA", "golden cross activo (SMA50 > SMA200)", "bull", 6)
        else:
            bear += _f("Cross MA", "death cross activo (SMA50 < SMA200)", "bear", 6)

    # 8) Precio vs SMA20/SMA50 - corto plazo (peso 5)
    sma20 = mas.get("sma20_val")
    if sma20 and price > 0:
        pct = (price - sma20) / sma20 * 100
        if pct > 3:
            bull += _f("Corto plazo", f"precio {pct:+.1f}% sobre SMA20", "bull", 3)
        elif pct < -3:
            bear += _f("Corto plazo", f"precio {pct:.1f}% bajo SMA20", "bear", 3)
    if sma50 and price > 0:
        pct = (price - sma50) / sma50 * 100
        if pct > 3:
            bull += _f("Precio vs SMA50", f"precio {pct:+.1f}% sobre SMA50", "bull", 2)
        elif pct < -3:
            bear += _f("Precio vs SMA50", f"precio {pct:.1f}% bajo SMA50", "bear", 2)

    # 9) Estructura tecnica del grafico (analisis "de chartista", complementa
    #    al sistema MACD/RSI/Koncorde): pisos/techos horizontales REALES
    #    (_find_sr_levels), canal de regresion ±2σ, y asimetria de AGUANTAR
    #    (caida proyectada vs. distancia a invalidar la lectura bajista).
    is_bearish = _label_is_bearish(sig_label)
    ohlc = chart.get("ohlc") or []
    atr = _compute_atr(ohlc) if len(ohlc) >= 15 else None
    if (atr is None or atr <= 0) and price:
        atr = price * 0.02
    techo_f = piso_f = None
    chan_up = chan_lo = None
    chan_slope = 0.0
    if price and atr and len(ohlc) >= 30:
        try:
            techos, pisos = _find_sr_levels(ohlc, atr, price)
            techo_f = next((c for c in techos if c["touches"] >= 2), None)
            piso_f = next((c for c in pisos if c["touches"] >= 2), None)
            chan_up, chan_lo, chan_slope = _regression_channel(ohlc)
        except Exception:
            pass
        atr_pct = atr / price * 100
        # 9a) Techo fuerte pegado por arriba = freno tecnico (riesgo para el largo)
        if techo_f:
            d_pct = (techo_f["level"] - price) / price * 100
            if d_pct <= 2 * atr_pct:
                bear += _f("Techo cercano", f"precio a {d_pct:.1f}% del techo ${techo_f['level']:.2f} ({techo_f['touches']} toques)", "bear", 6)
        # 9b) Piso fuerte cercano por abajo = colchon de soporte
        if piso_f:
            d_pct = (price - piso_f["level"]) / price * 100
            if d_pct <= 2 * atr_pct:
                bull += _f("Piso cercano", f"piso ${piso_f['level']:.2f} ({piso_f['touches']} toques) a {d_pct:.1f}% da soporte", "bull", 5)
        # 9c) Posicion dentro del canal de regresion + su pendiente
        if chan_up is not None and chan_lo is not None and chan_up > chan_lo:
            pos_in = (price - chan_lo) / (chan_up - chan_lo)
            if pos_in >= 1.0:
                bear += _f("Canal de tendencia", "precio por ENCIMA del canal ±2σ (sobre-extendido)", "bear", 5)
            elif pos_in >= 0.8:
                bear += _f("Canal de tendencia", "precio en el techo del canal de tendencia", "bear", 3)
            elif pos_in <= 0.0:
                bull += _f("Canal de tendencia", "precio por DEBAJO del canal ±2σ (castigado)", "bull", 5)
            elif pos_in <= 0.2:
                bull += _f("Canal de tendencia", "precio en el piso del canal de tendencia", "bull", 3)
            if chan_slope > 0.08:
                bull += _f("Pendiente del canal", f"canal ascendente ({chan_slope:+.2f}%/dia)", "bull", 3)
            elif chan_slope < -0.08:
                bear += _f("Pendiente del canal", f"canal descendente ({chan_slope:+.2f}%/dia)", "bear", 3)
    # 9d) Asimetria de aguantar con lectura bajista: cuanto puede caer hasta el
    #     proximo nivel vs. cuanto falta para que la lectura se anule por arriba
    if is_bearish and price and target_sug and stop_sug and target_sug < price < stop_sug:
        downside = (price - target_sug) / price * 100
        to_invalid = (stop_sug - price) / price * 100
        if to_invalid > 0 and downside / to_invalid >= 1.3:
            bear += _f("Asimetria de aguantar",
                       f"caida proyectada -{downside:.0f}% hasta ${target_sug:.2f} contra +{to_invalid:.0f}% para anular la lectura",
                       "bear", 6)

    # 9e) Figura tecnica chartista (patterns.py): confirmada pesa mas que en
    #     formacion. Peso acotado hasta que la calibracion demuestre mas edge.
    pat_v = data.get("pattern") or {}
    pat_dir = pat_v.get("direction")
    # Igual que en _score_stock: solo las figuras de edge medido pesan
    if pat_dir in ("alcista", "bajista") and pat_v.get("tier") == "validada":
        w_pat = {"confirmada": 8, "por confirmar": 5,
                 "en formacion": 4, "vigente": 3}.get(pat_v.get("status"), 3)
        detail = f"{pat_v.get('name', 'figura')} {pat_v.get('status', '')}".strip()
        if pat_v.get("target"):
            detail += f" (objetivo medido ${pat_v['target']:.2f})"
        if pat_dir == "alcista":
            bull += _f("Figura tecnica", detail, "bull", w_pat)
        else:
            bear += _f("Figura tecnica", detail, "bear", w_pat)
    # 9f) Fibonacci: precio apoyado/frenado en un retroceso profundo del impulso
    fib_v = data.get("fib") or {}
    if fib_v.get("at") in ("50", "61.8", "78.6"):
        if fib_v.get("dir") == "alcista":
            bull += _f("Fibonacci", f"precio apoyado en el retroceso {fib_v['at']}% "
                       f"del impulso alcista", "bull", 3)
        elif fib_v.get("dir") == "bajista":
            bear += _f("Fibonacci", f"precio frenado en el retroceso {fib_v['at']}% "
                       f"del impulso bajista", "bear", 3)

    # 10) Backtest 5Y (peso 10)
    if is_bearish:
        wr = bt.get("sell_win_rate") or 0
        exp = bt.get("sell_expectancy") or 0
        cnt = bt.get("sell_count") or 0
    else:
        wr = bt.get("buy_win_rate") or 0
        exp = bt.get("buy_expectancy") or 0
        cnt = bt.get("buy_count") or 0
    conf = bt.get("confidence") or 0
    if conf >= 60 and wr >= 0.55 and cnt >= 5:
        if is_bearish:
            bear += _f("Backtest 5Y", f"WR {wr*100:.0f}% con confianza {conf:.0f}% ({cnt} señales bajistas)", "bear", 10)
        else:
            bull += _f("Backtest 5Y", f"WR {wr*100:.0f}% con confianza {conf:.0f}% ({cnt} señales alcistas)", "bull", 10)
    elif conf >= 30:
        _f("Backtest 5Y", f"WR {wr*100:.0f}%, confianza {conf:.0f}% (modesta, {cnt} señales)", "neutral", 3)
    elif cnt > 0:
        _f("Backtest 5Y", f"muestra chica ({cnt} señales), confianza baja", "neutral", 0)

    # === A FAVOR / EN CONTRA DEL TENEDOR ===
    # bull/bear describen al SUBYACENTE. Lo que decide que hacer con la
    # tenencia es si el subyacente va hacia donde al TENEDOR le conviene, y
    # eso no es lo mismo: con un PUT comprado (exposure bajista) cada factor
    # bajista juega A FAVOR. Para una accion larga fav==bull y adv==bear, asi
    # que el camino de siempre no se mueve ni un punto.
    # Una posicion CORTA en acciones tiene exposicion bajista igual que un put
    # comprado: el mismo bug, sin opciones de por medio. `bot.py` nunca abre
    # cortos, pero la cuenta puede tenerlos (BRK B -160).
    _short_stock = (not opt) and (pos.get("cantidad") or 0) < 0
    _inv = (opt.get("exposure") == "bajista") if opt else _short_stock
    for _fac in factors:
        _fac["for_holder"] = ("neutral" if _fac["side"] == "neutral"
                              else (("adv" if _fac["side"] == "bull" else "fav") if _inv
                                    else ("fav" if _fac["side"] == "bull" else "adv")))
    fav = bear if _inv else bull
    adv = bull if _inv else bear

    # === FACTORES PROPIOS DEL CONTRATO (reloj y distancia al breakeven) ===
    # Un analisis de la accion no los ve, y son la mitad de la decision: una
    # tesis que se cumple tarde, con la opcion vencida, no sirve de nada.
    if opt:
        def _of(name, detail, holder_side, w):
            factors.append({"name": name, "detail": detail, "side": "option",
                            "for_holder": holder_side, "weight": w})
            return w

        _dte = opt.get("dte")
        _long = opt.get("is_long", True)
        if _dte is not None:
            # El tiempo corre en contra del comprador y a favor del vendedor
            _decay_side = "adv" if _long else "fav"
            _ext = opt.get("extrinsic_pct")
            _ext_txt = f", {_ext:.0f}% de la prima es valor temporal" if _ext else ""
            if _dte <= 7:
                w = 12
            elif _dte <= 21:
                w = 8
            elif _dte <= 45:
                w = 4
            else:
                w = 0
            if w:
                _t = (f"vence en {_dte} dias{_ext_txt}" if _long
                      else f"vence en {_dte} dias{_ext_txt}: el tiempo corre a tu favor")
                if _decay_side == "fav":
                    fav += _of("Reloj del contrato", _t, "fav", w)
                else:
                    adv += _of("Reloj del contrato", _t, "adv", w)
            else:
                _of("Reloj del contrato", f"faltan {_dte} dias: hay tiempo de sobra", "neutral", 0)

        _bim = opt.get("breakeven_in_moves")
        _be = opt.get("breakeven")
        _em = opt.get("expected_move_pct")
        if _bim is not None and _be:
            _need = abs(opt.get("pct_to_breakeven") or 0)
            _vs = f" (movimiento tipico a {_dte} dias: {_em:.1f}%)" if _em else ""
            if _bim <= 0:
                fav += _of("Breakeven", f"el subyacente ya paso tu breakeven ${_be:.2f}", "fav", 10)
            elif _bim <= 0.5:
                fav += _of("Breakeven", f"faltan {_need:.1f}% hasta ${_be:.2f}: medio movimiento tipico{_vs}", "fav", 6)
            elif _bim <= 1.0:
                _of("Breakeven", f"faltan {_need:.1f}% hasta ${_be:.2f}: un movimiento tipico{_vs}", "neutral", 3)
            elif _bim <= 2.0:
                adv += _of("Breakeven", f"faltan {_need:.1f}% hasta ${_be:.2f}: {_bim:.1f} movimientos tipicos{_vs}", "adv", 6)
            else:
                adv += _of("Breakeven", f"faltan {_need:.1f}% hasta ${_be:.2f}: {_bim:.1f} movimientos tipicos — lejos{_vs}", "adv", 10)

        # Forma del payoff. En una estrategia de varias patas es lo primero
        # que hay que saber: un call vendido sin acciones que lo cubran tiene
        # perdida ILIMITADA, y eso no se ve mirando las patas de a una.
        _st = pos.get("strategy") or {}
        if _st.get("loss_unbounded"):
            adv += _of("Riesgo abierto",
                       "la perdida no tiene tope: hay una pata vendida sin cobertura",
                       "adv", 10)
        elif _st.get("max_loss") is not None and _st.get("capped"):
            _mp = _st.get("max_profit")
            fav += _of("Riesgo acotado",
                       f"perdida maxima ${abs(_st['max_loss']):,.0f}"
                       + (f" y ganancia maxima ${_mp:,.0f}" if _mp is not None else "")
                       + ": el paquete ya esta topeado de los dos lados", "fav", 4)

        _mny = opt.get("moneyness")
        _pts = opt.get("pct_to_strike")
        if _mny and _pts is not None:
            _d = abs(_pts)
            if _mny == "ITM":
                fav += _of("Moneyness", f"{_mny}: el strike ${opt['strike']:.2f} quedo {_d:.1f}% "
                           f"{'abajo' if _pts < 0 else 'arriba'} — la opcion tiene valor intrinseco", "fav", 5)
            elif _mny == "ATM":
                _of("Moneyness", f"ATM: el subyacente esta pegado al strike ${opt['strike']:.2f}", "neutral", 0)
            else:
                adv += _of("Moneyness", f"OTM: el strike ${opt['strike']:.2f} esta {_d:.1f}% "
                           f"{'arriba' if _pts > 0 else 'abajo'}, toda la prima es valor temporal",
                           "adv", 6 if _d > 10 else 3)

    # === Derivar trend del score ===
    if bull > bear + 12:
        trend = "up"
    elif bear > bull + 12:
        trend = "down"
    else:
        trend = "flat"

    # Distancia al target/stop (contexto para el mensaje) — contra precio vivo
    dist_to_target_pct = ((target_sug - px_live) / px_live * 100) if (target_sug and px_live) else None
    dist_to_stop_ib_pct = ((px_live - sl_ib) / px_live * 100) if (sl_ib and px_live and sl_ib > 0) else None

    def _pnl_text():
        if opt:
            # La prima y el precio del subyacente son unidades distintas:
            # ponerlas en la misma frase era parte del "lo analiza como accion"
            _pm = opt.get("premium")
            _pn = opt.get("premium_now")
            if _pm and _pn:
                return f"Prima ${_pm:.2f} -> ${_pn:.2f} ({pnl_pct:+.1f}%)"
            return f"P&L {pnl_pct:+.1f}% sobre la prima"
        if avg_cost > 0:
            return f"Costo ${avg_cost:.2f}, precio ${px_live:.2f} ({pnl_pct:+.1f}%)"
        return f"P&L {pnl_pct:+.1f}%"

    # === DETERMINAR VEREDICTO ===
    override_reason = None
    _decided = False

    # ── OPCIONES ──────────────────────────────────────────────────────────
    # Un contrato no se decide con el chain de abajo: ahi "señal SELL 3/3"
    # equivale a vender, y con un PUT comprado eso es la tesis cumpliendose.
    # Se decide con fav/adv (que ya incorporan la direccion del tenedor) mas
    # el reloj, que para una accion no existe.
    if opt:
        _decided = True
        _dte = opt.get("dte")
        _long = opt.get("is_long", True)
        _what = opt.get("right_label", "OPCION")
        if opt.get("is_strategy"):
            _what = "EL PAQUETE"
        _fav_dom = fav >= 50 and fav >= adv + 10
        _adv_dom = adv >= 50 and adv >= fav + 10
        # Vara de DECISION: pnl_pct se divide por el costo NETO, que en una
        # estrategia a credito tiende a cero y hace explotar el cociente (un
        # collar de $30 de credito con +$300 marca +1000% y disparaba "TOMAR
        # GANANCIAS"). Cuando hay riesgo acotado se decide contra el capital
        # en riesgo, que no degenera; el pnl_pct se sigue MOSTRANDO igual.
        _pnl_dec = pos.get("pnl_vs_risk_pct")
        if _pnl_dec is None:
            # Perdida NO acotada (p.ej. un short sintetico sin las acciones):
            # no hay capital en riesgo contra el cual medir, y el pnl_pct sobre
            # el credito neto es justo el que explota. Se neutraliza para que
            # no dispare "TOMAR GANANCIAS" ni "CERRAR": la decision la toma el
            # balance fav/adv y el factor de riesgo abierto, que ya existen.
            _unb = ((pos.get("strategy") or {}).get("loss_unbounded")
                    or (opt.get("loss_unbounded") if isinstance(opt, dict) else False))
            _pnl_dec = 0.0 if _unb else pnl_pct
        _nodir = opt.get("is_strategy") and not opt.get("exposure")
        if _nodir:
            # Straddle/strangle/condor: el sistema lee DIRECCION y esta apuesta
            # es sobre AMPLITUD. Puntuar bull vs bear aca seria inventar.
            _sh = (pos.get("strategy") or {}).get("direction")
            verdict = "HOLD"
            urgency = "high" if (_dte is not None and _dte <= 7) else "low"
            headline = ("VENCE YA" if (_dte is not None and _dte <= 5)
                        else "HOLD — NO DIRECCIONAL")
            override_reason = (
                f"Este paquete gana por {'amplitud' if _sh == 'volatilidad' else 'quietud'}, "
                f"no por direccion: el sistema (MACD/RSI/Koncorde) lee hacia donde va el "
                f"precio, no cuanto se mueve, asi que su lectura no decide nada aca. "
                f"{_pnl_text()}." +
                (f" Quedan {_dte} dias." if _dte is not None else ""))
        elif _long and _dte is not None and _dte <= 5:
            verdict = "SELL"; urgency = "high"
            headline = f"CERRAR — VENCE EN {_dte}D" if _dte > 0 else "VENCE HOY"
            override_reason = (
                f"El contrato vence en {_dte} dias. {_pnl_text()}. Lo que quede de valor "
                f"temporal se va a cero en esta semana: cerrar o rolar, pero no dejarlo correr.")
        elif _long and _dte is not None and _dte <= 15 and _pnl_dec > 10:
            verdict = "REDUCE"; urgency = "high"
            headline = "TOMAR GANANCIAS — POCO TIEMPO"
        elif _adv_dom:
            verdict = "SELL" if _pnl_dec <= -40 else "REDUCE"
            urgency = "high" if _pnl_dec <= -40 else "medium"
            headline = ("CERRAR — TESIS DADA VUELTA" if _pnl_dec <= -40
                        else f"REDUCIR — {_what.upper()} JUEGA EN CONTRA")
        elif _pnl_dec >= 80:
            verdict = "REDUCE"; urgency = "medium"
            headline = "TOMAR GANANCIAS"
        elif _fav_dom:
            verdict = "HOLD"; urgency = "low"
            headline = "HOLD — LA TESIS SE ESTA CUMPLIENDO"
        elif _pnl_dec <= -60 and fav < 30:
            verdict = "REDUCE"; urgency = "medium"
            headline = "REVISAR — PERDIDA GRANDE"
        else:
            verdict = "HOLD"; urgency = "low"
            headline = "HOLD"

    # ── ACCION EN CORTO ────────────────────────────────────────────────────
    # El chain de abajo dice "VENDER" cuando la señal es SELL: sobre un corto
    # eso es la tesis cumpliendose, y ademas "vender" es ambiguo (¿vender mas,
    # o cerrar?). Lo que se cierra un corto es COMPRANDO.
    elif _short_stock:
        _decided = True
        if adv >= 55 and adv >= fav + 12:
            verdict = "SELL"; urgency = "high"
            headline = ("CUBRIR — TOMAR GANANCIAS" if pnl_pct >= 10
                        else "CUBRIR — LA TESIS SE DIO VUELTA")
        elif fav >= 55 and fav >= adv + 12:
            verdict = "HOLD"; urgency = "low"
            headline = "HOLD — EL CORTO VA A FAVOR"
        elif pnl_pct <= -15 and fav < 30:
            verdict = "REDUCE"; urgency = "medium"
            headline = "REVISAR — PERDIDA EN EL CORTO"
            override_reason = (
                f"El corto pierde {abs(pnl_pct):.1f}% y el cuadro no lo respalda "
                f"(a favor {fav:.0f} vs en contra {adv:.0f}). En un corto la perdida "
                f"no tiene techo: definir hasta donde se aguanta. {_pnl_text()}.")
        else:
            verdict = "HOLD"; urgency = "low"
            headline = "HOLD (corto)"

    if _decided:
        pass
    # Signal fuerte manda (BUY/SELL 3/3)
    elif sig == "SELL":
        verdict = "SELL"; urgency = "high"
        if pnl_pct >= 20:
            headline = "VENDER — TOMAR GANANCIAS"
        elif pnl_pct >= 5:
            headline = "VENDER"
        elif pnl_pct >= -3:
            headline = "VENDER — SALIR PLANO"
        else:
            headline = "VENDER — CORTAR"
    elif sig == "BUY":
        verdict = "ADD"; urgency = "high"
        if pnl_pct < -8:
            headline = "SUMAR — PROMEDIAR"
        elif pnl_pct < 5:
            headline = "SUMAR"
        else:
            headline = "SUMAR — MOMENTUM"
    # Stop IB critico manda sobre HOLD
    elif dist_to_stop_ib_pct is not None and 0 < dist_to_stop_ib_pct < 3:
        verdict = "REDUCE"; urgency = "high"
        headline = "STOP CERCA — DECIDIR"
        override_reason = (f"Precio ${px_live:.2f} a {dist_to_stop_ib_pct:.1f}% del stop-loss activo en IB "
                          f"(${sl_ib:.2f}). {_pnl_text()}. Decidi si aguantas o cerras a mano.")
    # Cerca del target con ganancia grande
    elif pnl_pct >= 15 and dist_to_target_pct is not None and 0 < dist_to_target_pct < 5:
        verdict = "REDUCE"; urgency = "medium"
        headline = "TOMAR GANANCIAS"
        override_reason = (f"Estas +{pnl_pct:.0f}% y el precio a {dist_to_target_pct:.1f}% del target "
                          f"${target_sug:.2f}. {_pnl_text()}. Considerar recoger parte o mover stop.")
    # Score bull/bear domina
    elif bear >= 55 and bear >= bull + 12:
        verdict = "REDUCE"; urgency = "medium"
        if pnl_pct >= 10:
            headline = "REDUCIR — PROTEGER GANANCIA"
        elif pnl_pct >= -5:
            headline = "REDUCIR"
        else:
            headline = "CORTAR PERDIDA"
    elif bull >= 55 and bull >= bear + 12:
        verdict = "HOLD"; urgency = "low"
        if pnl_pct < -5:
            headline = "HOLD — RECUPERANDO"
        else:
            headline = "HOLD (alcista)"
    # Cuadro de venta armandose (2/3) con los factores tecnicos del lado bajista:
    # HOLD pero en alerta — el usuario debe saber que la salida puede activarse
    elif "VENTA INMINENTE" in sig_label.upper() and bear > bull:
        verdict = "HOLD"; urgency = "medium"
        headline = "HOLD — ALERTA DE VENTA"
    # Perdida grande sin señal que la respalde
    elif pnl_pct <= -15 and bull < 30:
        verdict = "REDUCE"; urgency = "medium"
        headline = "REVISAR — PERDIDA GRANDE"
        override_reason = (f"Perdida acumulada {pnl_pct:.1f}% ({_pnl_text()}) sin score alcista que la respalde "
                          f"(bull {bull:.0f} vs bear {bear:.0f}). Revisar tesis y ajustar stop.")
    # Ganancia grande sin señal fresca
    elif pnl_pct >= 20 and trend == "flat":
        verdict = "HOLD"; urgency = "low"
        headline = "HOLD — SUBIR STOP"
        override_reason = (f"Estas +{pnl_pct:.0f}% ({_pnl_text()}) sin señal fresca. "
                          f"Considerar mover el stop al breakeven o trailing stop.")
    else:
        verdict = "HOLD"; urgency = "low"
        headline = "HOLD"

    # === RAZoN — top factores dominantes ===
    if override_reason:
        reason = override_reason
    else:
        # Elegir los 3 factores mas relevantes en la direccion del veredicto.
        # Un HOLD con el peso tecnico del lado bajista debe explicar los
        # factores bajistas (no citar los alcistas y contradecir la tesis).
        # Se eligen por el lado DEL TENEDOR (fav/adv), no por bull/bear: en una
        # opcion bajista los factores que sostienen el veredicto son los
        # bajistas del subyacente, mas los del propio contrato.
        target_side = "adv" if (verdict in ("SELL", "REDUCE") or adv > fav) else "fav"
        rel = [f for f in factors if f.get("for_holder") == target_side and f["weight"] > 0]
        rel.sort(key=lambda f: f["weight"], reverse=True)
        top3 = rel[:3]
        if top3:
            fac_text = "; ".join(f"{f['detail']}" for f in top3)
        else:
            # sin factores dominantes en la direccion — usar los mas fuertes cualesquiera
            top3 = sorted(factors, key=lambda f: f["weight"], reverse=True)[:3]
            fac_text = "; ".join(f"{f['detail']}" for f in top3) if top3 else "sin factores tecnicos claros"
        reason = f"Factores dominantes: {fac_text}. {_pnl_text()}."

    return {
        "verdict": verdict,
        "urgency": urgency,
        "headline": headline,
        "reason": reason,
        "trend": trend,
        "bull_score": round(bull, 1),
        "bear_score": round(bear, 1),
        # Lo mismo visto desde la tenencia. Para una accion larga coinciden con
        # bull/bear; para un PUT comprado estan dados vuelta, y es lo unico que
        # la ficha deberia mostrar (el usuario no tiene la accion, tiene el put).
        "fav_score": round(fav, 1),
        "adv_score": round(adv, 1),
        # Una accion LARGA no lleva exposure (la UI mantiene su texto de
        # siempre); un corto y una opcion si.
        "exposure": ((opt or {}).get("exposure")
                     or ("bajista" if _short_stock else None)),
        "factors": factors,
        # Estructura tecnica del grafico — la narrativa la reutiliza para no
        # recomputar S/R y canal (mismos numeros en veredicto y recomendacion)
        "tech": {
            "techo": techo_f,
            "piso": piso_f,
            "chan_up": chan_up,
            "chan_lo": chan_lo,
            "chan_slope": chan_slope,
            "atr": atr,
        },
    }


def _generate_position_recommendation(sym, data, position, levels, entry_fills,
                                      verdict, entry_thesis=None):
    """Narrativa integral de la posicion, estilo Tesis de Inversión del escaner.

    4 partes en un solo texto coherente (separadas por \n\n):
      1. Tu posicion — cuando compraste (del episodio flat->flat si lo hay,
         si no del primer fill conocido), a que precio, cuanto tiempo llevas
         y como viene.
      2. El cuadro tecnico HOY — signal_label + que cumple / que falta
         (via _system_status, el mismo motor de la tesis del escaner) +
         tendencia de fondo coherente (precio vs SMA200 Y el cross juntos) +
         estructura del grafico (techos/pisos con toques, canal de tendencia).
      3. Niveles y ventana — SIEMPRE desde la optica del TENEDOR: con lectura
         bajista el target de abajo es riesgo de caida y el "stop" de arriba es
         el techo que ANULA la lectura (no un piso que se "pierde").
      4. Recomendacion condicionada — la accion, atada a los mismos niveles.
    """
    sig_label = (data.get("signal_label") or data.get("signal") or "NEUTRAL")
    sig = data.get("signal", "HOLD")
    is_bearish = _label_is_bearish(sig_label)
    pos = position or {}
    # Precio vivo de IB: "hoy cotiza" debe coincidir con el pnl_pct de la
    # posicion (data["price"] es el cierre del analisis y puede diferir)
    price = pos.get("precio_actual") or data.get("price") or 0
    pnl_pct = pos.get("pnl_pct", 0) or 0
    avg_cost = pos.get("costo_promedio") or 0
    cantidad = pos.get("cantidad", 0) or 0
    # OPCIONES: `precio_actual` es la PRIMA del contrato. Todo lo que sigue
    # (niveles, SMA200, techos/pisos) habla del SUBYACENTE, asi que el precio
    # de la narrativa tiene que ser el del subyacente o las frases mezclan
    # unidades ("hoy cotiza $14.10" sobre una accion de $480).
    opt = pos.get("option") or None
    if opt:
        price = opt.get("underlying_price") or data.get("price") or 0
    elif pos.get("option_unresolved"):
        # Ver _compute_position_verdict: sin los datos del contrato no hay
        # narrativa posible que no sea una invencion.
        return (verdict or {}).get("reason", "")
    sl_ib = pos.get("stop_loss")
    lv = levels or {}
    target = lv.get("target") or 0
    stop_sug = lv.get("stop_loss") or 0
    target_pct = lv.get("target_pct") or 0
    horizon = lv.get("horizon_weeks") or ""
    mas = (data.get("chart") or {}).get("mas") or {}
    tech = (verdict or {}).get("tech") or {}
    techo_f = tech.get("techo")
    piso_f = tech.get("piso")
    atr_v = tech.get("atr") or lv.get("atr") or 0

    action = verdict.get("verdict", "HOLD")
    # Puntajes desde la optica del TENEDOR (para una accion larga == bull/bear)
    fav_sc = (verdict or {}).get("fav_score", (verdict or {}).get("bull_score", 0)) or 0
    adv_sc = (verdict or {}).get("adv_score", (verdict or {}).get("bear_score", 0)) or 0
    parts = []
    # Sin costo conocido no hay breakeven que citar: "$0.00" es peor que
    # omitirlo (pasaba en toda orden pendiente, costo_promedio=0).
    be_ref = f"breakeven ${avg_cost:.2f}" if avg_cost > 0 else ""

    # ── 1. TU POSICION ──
    tenure_txt = ""
    n_fills = len(entry_fills or [])
    # La fecha del episodio vigente (flat->flat) le gana al fill mas viejo: si
    # compraste, vendiste todo y volviste a entrar, la posicion de hoy nacio en
    # la segunda entrada. `entry_thesis` ya la resolvio.
    first_known = (entry_thesis or {}).get("entry_date")
    if not first_known and entry_fills:
        _t = [f.get("time") for f in entry_fills if f.get("time")]
        first_known = min(_t) if _t else None
    if first_known:
        try:
            first = first_known
            d0 = datetime.strptime(first, "%Y-%m-%d")
            days = (datetime.now() - d0).days
            if days >= 60:
                tenure_txt = f"hace ~{days // 30} meses ({first})"
            elif days >= 14:
                tenure_txt = f"hace {days // 7} semanas ({first})"
            elif days >= 0:
                tenure_txt = f"hace {days} dias ({first})"
        except Exception:
            tenure_txt = ""
    # Una orden cargada sin fill no es una entrada: decir "Entraste en X" sobre
    # un LMT que nunca se ejecuto es, directamente, falso.
    strat = pos.get("strategy") if opt and opt.get("is_strategy") else None
    if strat:
        # Varias patas = UNA apuesta. Narrar cada pata por separado era mostrar
        # "gana si CAT SUBE" y "gana si CAT CAE" en dos tarjetas del mismo
        # spread. Lo que se describe es el paquete.
        _u = strat.get("underlying") or sym
        _nc = strat.get("contracts") or 0
        _nm = strat.get("name", "paquete de opciones")
        # "Tenes un 15 CALLs comprados" no se dice: el nombre ya trae el numero.
        _art = "" if _nm[:1].isdigit() else "un "
        p1 = f"Tenes {_art}{_nm} de {_u} "
        p1 += "/".join(f"${l['strike']:g}" for l in strat.get("legs", []))
        if _nc and not _art == "":
            p1 += f", {_nc:.0f} contrato{'s' if _nc != 1 else ''}"
        if strat.get("expiry"):
            p1 += f", vencimiento {option_position._fmt_date(strat['expiry'])}"
            if strat.get("dte") is not None:
                p1 += f" (faltan {strat['dte']} dias)"
        _net = strat.get("net_cost") or 0
        if _net:
            p1 += (f". Lo armaste a {'debito' if _net > 0 else 'credito'}: "
                   f"${abs(_net):,.0f} {'pagados' if _net > 0 else 'cobrados'} en neto")
        p1 += "."
        _d = strat.get("direction")
        if _d in ("alcista", "bajista"):
            p1 += (f" El paquete gana si {_u} "
                   f"{'SUBE' if _d == 'alcista' else 'CAE'}: todo el analisis tecnico "
                   f"de abajo es de la ACCION, y hay que leerlo con ese signo.")
        elif _d == "volatilidad":
            p1 += (f" El paquete gana si {_u} se mueve FUERTE, para cualquier lado: "
                   f"la direccion del analisis importa menos que la amplitud.")
        elif _d == "rango":
            p1 += (f" El paquete gana si {_u} NO se mueve: cualquier movimiento "
                   f"grande, para cualquier lado, juega en contra.")
        if strat.get("note"):
            p1 += f" ({strat['note']})."
        if pnl_pct:
            p1 += f" Vas {pnl_pct:+.1f}% sobre lo que pusiste."
        parts.append(p1)
        p1 = None
    elif opt:
        # "Entraste en ROP a $480" sobre un PUT es falso dos veces: ni el
        # precio es el de la accion ni la tenencia es alcista. Lo primero que
        # tiene que quedar claro es QUE contrato es y EN QUE DIRECCION gana.
        _n = abs(opt.get("contracts") or 0)
        _verbo = "Compraste" if opt.get("is_long") else "Vendiste"
        p1 = (f"{_verbo} {_n:.0f} {opt.get('right_label', 'OPCION')}"
              f"{'S' if _n != 1 else ''} de {opt.get('underlying', sym)} "
              f"strike ${opt['strike']:.2f}")
        if opt.get("expiry"):
            p1 += f" con vencimiento {option_position._fmt_date(opt['expiry'])}"
            if opt.get("dte") is not None:
                p1 += f" (faltan {opt['dte']} dias)"
        if tenure_txt:
            p1 += f", {tenure_txt}"
        if opt.get("premium"):
            p1 += (f", {'pagando' if opt.get('is_long') else 'cobrando'} "
                   f"${opt['premium']:.2f} de prima")
            _tot = opt["premium"] * _n * (opt.get("multiplier") or 100)
            if _tot:
                p1 += f" (${_tot:,.0f} en total)"
        p1 += "."
        _dirw = "CAE" if opt.get("exposure") == "bajista" else "SUBE"
        p1 += (f" Esta posicion gana si {opt.get('underlying', sym)} {_dirw}: "
               f"todo el analisis tecnico de abajo es de la ACCION, y hay que "
               f"leerlo con ese signo.")
        if opt.get("premium_now"):
            p1 += (f" La prima hoy vale ${opt['premium_now']:.2f} "
                   f"({pnl_pct:+.1f}% sobre lo que pagaste)")
            if opt.get("breakeven") and price:
                p1 += (f"; el breakeven al vencimiento esta en "
                       f"${opt['breakeven']:.2f} y la accion cotiza ${price:.2f}")
            p1 += "."
        parts.append(p1)
        p1 = None
    elif (not opt) and cantidad < 0:
        # "Entraste en BRK B ... hoy cotiza mas caro, +X% sobre tu entrada" es
        # exactamente al reves en un corto: subir te hace perder.
        p1 = f"Estas CORTO {abs(cantidad):.0f} acciones de {sym}"
        if tenure_txt:
            p1 += f", desde {tenure_txt}"
        if avg_cost > 0:
            p1 += f", vendidas a un promedio de ${avg_cost:.2f}"
        if price > 0:
            p1 += f"; hoy cotiza ${price:.2f}"
            if avg_cost > 0:
                p1 += (f", o sea {pnl_pct:+.1f}% "
                       f"{'a tu favor' if pnl_pct >= 0 else 'en contra'}")
        p1 += (f". Esta posicion gana si {sym} CAE: todo el analisis de abajo hay "
               f"que leerlo con ese signo, y la perdida de un corto no tiene techo.")
        parts.append(p1)
        p1 = None
    elif pos.get("is_pending"):
        po = pos.get("pending_order") or {}
        _acc = "COMPRA" if (po.get("action") or "BUY").upper() == "BUY" else "VENTA"
        p1 = f"Todavia no entraste en {sym}: tenes una orden de {_acc} cargada en IB"
        if po.get("price"):
            p1 += f" a ${float(po['price']):.2f}"
        if po.get("quantity"):
            p1 += f" por {float(po['quantity']):.0f} acciones"
        if price > 0:
            _d = (price / float(po["price"]) - 1) * 100 if po.get("price") else None
            p1 += f"; hoy cotiza ${price:.2f}"
            if _d is not None:
                p1 += f" ({_d:+.1f}% respecto de tu limite)"
        parts.append(p1 + ".")
        p1 = None
    else:
        p1 = f"Entraste en {sym}"
    if p1 is not None and tenure_txt:
        p1 += f" {tenure_txt}"
        if n_fills > 1:
            p1 += f", en {n_fills} compras,"
    if p1 is not None:
        if avg_cost > 0:
            p1 += f" a un costo promedio de ${avg_cost:.2f}"
        if price > 0:
            p1 += f"; hoy cotiza ${price:.2f}"
            if avg_cost > 0:
                p1 += f", es decir {pnl_pct:+.1f}% sobre tu entrada"
        p1 += "."
        if pnl_pct <= -12 and tenure_txt:
            p1 += " La posicion viene golpeada desde el inicio."
        elif pnl_pct >= 15:
            p1 += " Buen recorrido acumulado."
        parts.append(p1)

    # ── 2. EL CUADRO TECNICO HOY (integrado) ──
    try:
        met, missing = _system_status(data, is_bearish)
    except Exception:
        met, missing = [], []
    dir_word = "venta" if is_bearish else "compra"
    if sig in ("BUY", "SELL"):
        p2 = (f"El sistema marca señal COMPLETA de {dir_word} ({sig_label}, "
              f"fuerza {data.get('strength', 0):.1f}/5.1): " + "; ".join(met) + ".")
    elif met:
        p2 = f"El cuadro esta en {sig_label}: ya cumple " + " y ".join(met)
        if missing:
            p2 += f". Para confirmar la señal de {dir_word} falta: " + "; ".join(missing)
        p2 += "."
    else:
        p2 = f"El cuadro tecnico esta {sig_label.lower()}, sin condiciones del sistema activas en ninguna direccion."
    # Tendencia de fondo en la misma lectura — coherente: precio vs SMA200 y el
    # cross se leen JUNTOS (antes "alcista (death cross)" se contradecia solo)
    sma200 = mas.get("sma200_val")
    sma50 = mas.get("sma50_val")
    trend_bits = []
    pct200 = None
    if sma200 and price:
        pct200 = (price - sma200) / sma200 * 100
        trend_bits.append(f"precio {pct200:+.0f}% vs SMA200")
    golden = (sma50 > sma200) if (sma50 and sma200) else None
    if golden is not None:
        trend_bits.append("golden cross" if golden else "death cross")
    if trend_bits:
        if pct200 is not None and golden is not None:
            if pct200 > 0 and golden:
                fondo = "alcista"
            elif pct200 > 0 and not golden:
                fondo = ("alcista en el corto plazo, aunque el death cross "
                         "(SMA50 bajo SMA200) muestra que la recuperacion es reciente")
            elif pct200 <= 0 and golden:
                fondo = "fragil: el golden cross sigue activo pero el precio perdio la SMA200"
            else:
                fondo = "bajista"
        else:
            fondo = "alcista" if (pct200 is not None and pct200 > 0) else "bajista"
        paren = ", ".join(trend_bits)
        if pct200 is not None and golden is not None and (pct200 > 0) != golden:
            paren = trend_bits[0]  # el cross ya esta narrado en el texto del fondo
        p2 += f" La tendencia de fondo es {fondo} ({paren})."
    # Estructura del grafico: techos/pisos con historia y canal de tendencia
    # (el mismo analisis tecnico que pondera el veredicto)
    struct_bits = []
    if techo_f and price:
        d_t = (techo_f["level"] - price) / price * 100
        struct_bits.append(f"un techo con historia en ${techo_f['level']:.2f} "
                           f"({techo_f['touches']} toques, {d_t:+.1f}% arriba)")
    if piso_f and price:
        d_p = (price - piso_f["level"]) / price * 100
        struct_bits.append(f"el piso relevante mas cercano en ${piso_f['level']:.2f} "
                           f"({piso_f['touches']} toques, {d_p:.1f}% abajo)")
    slope = tech.get("chan_slope") or 0
    if abs(slope) >= 0.03:
        struct_bits.append("canal de tendencia " + ("ascendente" if slope > 0 else "descendente"))
    # Figura tecnica + Fibonacci (patterns.py) — la misma que pondera el veredicto
    pat_n = data.get("pattern") or {}
    if pat_n.get("text"):
        struct_bits.insert(0, pat_n["text"])
    fib_n = data.get("fib") or {}
    if fib_n.get("at") and fib_n.get("text"):
        struct_bits.append("Fibonacci: " + fib_n["text"])
    if struct_bits:
        p2 += " En el grafico: " + "; ".join(struct_bits) + "."
    # Para una opcion, la lectura del subyacente no se lee sola: hay que decir
    # de que lado cae. Es exactamente la confusion que origino este bloque —
    # un cuadro bajista con un PUT comprado es la tesis funcionando.
    if opt:
        _mine = opt.get("exposure")
        _reading = "bajista" if is_bearish else "alcista"
        if _mine and sig_label.upper() not in ("NEUTRAL", ""):
            if _mine == _reading:
                p2 += (f" Esa lectura {_reading} juega A FAVOR de tu "
                       f"{opt.get('right_label', 'opcion').lower()}: es la direccion "
                       f"que necesitas.")
            else:
                p2 += (f" OJO: esa lectura {_reading} va EN CONTRA de tu "
                       f"{opt.get('right_label', 'opcion').lower()}, que necesita que "
                       f"{opt.get('underlying', sym)} "
                       f"{'caiga' if _mine == 'bajista' else 'suba'}.")
    parts.append(p2)

    # ── 3. NIVELES Y VENTANA (optica del tenedor) ──
    p3_bits = []
    if target and price:
        basis_txt = f", {lv.get('target_basis')}" if lv.get("target_basis") else ""
        if is_bearish and target < price:
            p3_bits.append(f"si el giro bajista se confirma, la caida proyectada es hacia "
                           f"${target:.2f} (-{abs(target_pct):.0f}%{basis_txt})")
        elif (not is_bearish) and target > price:
            p3_bits.append(f"el objetivo al alza esta en ${target:.2f} "
                           f"(+{abs(target_pct):.0f}%{basis_txt})")
        else:
            tdir = "abajo" if target < price else "arriba"
            p3_bits.append(f"el proximo nivel tecnico relevante esta en ${target:.2f} "
                           f"({abs(target_pct):.0f}% {tdir}{basis_txt})")
    if stop_sug:
        sb_txt = f" ({lv.get('stop_basis')})" if lv.get("stop_basis") else ""
        if is_bearish and stop_sug > price:
            p3_bits.append(f"la lectura bajista se ANULA si el precio supera ${stop_sug:.2f}{sb_txt} "
                           f"— por encima de ese techo, via libre para la posicion")
        else:
            p3_bits.append(f"la tesis se invalida si el precio pierde ${stop_sug:.2f}{sb_txt}")
    if sl_ib:
        p3_bits.append(f"tu stop activo en IB esta en ${sl_ib:.2f}")
    if strat:
        # Lo que decide un paquete: hasta donde puede ganar, hasta donde puede
        # perder, y donde estan los breakevens.
        _sb = []
        _bes = strat.get("breakevens") or []
        if _bes and price:
            _txt = " y ".join(f"${b:,.2f}" for b in _bes)
            _dd = [f"{(b / price - 1) * 100:+.1f}%" for b in _bes]
            _sb.append(f"el breakeven al vencimiento esta en {_txt} "
                       f"({', '.join(_dd)} desde ${price:,.2f})")
        if strat.get("loss_unbounded"):
            _sb.append("OJO: la perdida NO tiene tope — hay una pata vendida sin "
                       "acciones que la cubran, asi que un salto fuerte en contra "
                       "no tiene piso")
        elif strat.get("max_loss") is not None:
            _sb.append(f"la perdida maxima es ${abs(strat['max_loss']):,.0f}")
        if strat.get("profit_unbounded"):
            _sb.append("la ganancia no tiene techo")
        elif strat.get("max_profit") is not None:
            _sb.append(f"la ganancia maxima es ${strat['max_profit']:,.0f}")
        if opt.get("expected_move_pct"):
            _sb.append(f"el movimiento tipico de {sym} en los {strat.get('dte')} dias "
                       f"que quedan es {opt['expected_move_pct']:.1f}%")
        if _sb:
            parts.append("Del paquete: " + "; ".join(_sb) + ".")
    elif opt:
        # Los niveles que deciden un contrato no son el target del sistema
        # sino el breakeven y el strike, medidos contra lo que el subyacente
        # suele moverse en los dias que quedan.
        _ob = []
        if opt.get("breakeven") and opt.get("pct_to_breakeven") is not None:
            _nd = abs(opt["pct_to_breakeven"])
            _dirn = "caer" if opt.get("exposure") == "bajista" else "subir"
            _past = ((opt["pct_to_breakeven"] < 0) if opt.get("exposure") == "bajista"
                     else (opt["pct_to_breakeven"] > 0))
            if _nd < 0.1 or not _past:
                _ob.append(f"ya estas del lado bueno del breakeven ${opt['breakeven']:.2f}")
            else:
                _t = (f"para no perder plata al vencimiento, {opt.get('underlying', sym)} "
                      f"tiene que {_dirn} {_nd:.1f}% hasta ${opt['breakeven']:.2f}")
                if opt.get("expected_move_pct"):
                    _t += (f", contra un movimiento tipico de {opt['expected_move_pct']:.1f}% "
                           f"en los {opt.get('dte')} dias que quedan")
                _ob.append(_t)
        if opt.get("moneyness") and opt.get("pct_to_strike") is not None:
            _ob.append(f"el strike ${opt['strike']:.2f} esta {abs(opt['pct_to_strike']):.1f}% "
                       f"{'arriba' if opt['pct_to_strike'] > 0 else 'abajo'} ({opt['moneyness']})")
        if opt.get("extrinsic_pct") is not None and opt.get("premium_now"):
            _ob.append(f"de los ${opt['premium_now']:.2f} de prima, "
                       f"{opt['extrinsic_pct']:.0f}% es valor temporal que se consume solo")
        if _ob:
            parts.append("Para el contrato, " + "; ".join(_ob) + ".")
    if p3_bits:
        p3 = "En cuanto a niveles, " + "; ".join(p3_bits) + "."
        if horizon:
            p3 += f" La ventana estimada para este movimiento es de {horizon}."
        parts.append(p3)

    # Nivel de proteccion POR DEBAJO del precio para el tenedor largo. OJO: el
    # stop_sug de una lectura bajista queda ARRIBA del precio (invalida el
    # setup de venta) y NO sirve como stop de la posicion — usar piso fuerte
    # cercano o 2·ATR bajo el precio.
    protect = None
    protect_txt = ""
    if (not is_bearish) and stop_sug and price and stop_sug < price:
        protect = stop_sug
        protect_txt = lv.get("stop_basis") or "stop sugerido del analisis"
    elif piso_f and atr_v and price and (price - piso_f["level"]) <= 3 * atr_v:
        protect = piso_f["level"] - 0.5 * atr_v
        protect_txt = f"bajo el piso de ${piso_f['level']:.2f} ({piso_f['touches']} toques)"
    elif atr_v and price:
        protect = price - 2 * atr_v
        protect_txt = "2 ATR bajo el precio actual"

    # ── 4. RECOMENDACION CONDICIONADA ──
    if opt:
        # El chain de abajo esta escrito para un tenedor largo de la ACCION
        # ("SUMAR", "promediar el costo", "subir el stop"): nada de eso aplica
        # a un contrato con vencimiento, y "VENDER" dicho sobre la señal del
        # subyacente era literalmente el reves de lo que corresponde.
        _u = opt.get("underlying", sym)
        _rl = (opt.get("right_label") or "opcion").lower()
        _dte = opt.get("dte")
        _mine = opt.get("exposure")
        _dirw = "caiga" if _mine == "bajista" else "suba"
        _aligned = (_mine == ("bajista" if is_bearish else "alcista"))
        _bim = opt.get("breakeven_in_moves")
        if strat and not _mine:
            _sh = strat.get("direction")
            p4 = (f"Recomendacion: SEGUIR POR AMPLITUD, NO POR SEÑAL. Este paquete gana si "
                  f"{_u} {'se mueve fuerte' if _sh == 'volatilidad' else 'se queda quieto'}, "
                  f"asi que la señal del sistema no es la vara: lo que importa es el rango "
                  f"recorrido contra los breakevens")
            if _dte is not None:
                p4 += f" y los {_dte} dias que quedan"
            p4 += "."
        elif action == "SELL":
            if _dte is not None and _dte <= 5:
                p4 = (f"Recomendacion: CERRAR O ROLAR. Faltan {_dte} dias: el valor temporal "
                      f"que quede se va a cero esta semana, y a esta altura solo paga el "
                      f"intrinseco. Si seguis creyendo que {_u} va a "
                      f"{'caer' if _mine == 'bajista' else 'subir'}, rolar a un "
                      f"vencimiento mas largo; si no, cerrar y liberar el capital.")
            else:
                p4 = (f"Recomendacion: CERRAR. El cuadro de {_u} se dio vuelta en contra de tu "
                      f"{_rl} y la perdida ya es {pnl_pct:.0f}%. En una opcion el tiempo no "
                      f"perdona un error de direccion: no hay 'esperar a que vuelva'.")
        elif action == "REDUCE":
            if pnl_pct >= 50:
                p4 = (f"Recomendacion: TOMAR GANANCIAS. Llevas {pnl_pct:+.0f}% sobre la prima")
                if _dte is not None and _dte <= 15:
                    p4 += f" y quedan solo {_dte} dias"
                p4 += (f". Cerrar al menos la mitad asegura el recorrido; lo que dejes corriendo "
                       f"ya es una apuesta con plata de la casa.")
            else:
                p4 = (f"Recomendacion: REDUCIR. El peso de la evidencia esta en contra de tu "
                      f"{_rl} (a favor {fav_sc:.0f} vs en contra {adv_sc:.0f})")
                if _bim is not None and _bim > 1.5:
                    p4 += (f" y el breakeven queda a {_bim:.1f} movimientos tipicos: hace falta "
                           f"bastante mas que un movimiento normal para llegar")
                p4 += ". Achicar el tamaño y reevaluar."
        else:  # HOLD
            if _aligned:
                p4 = (f"Recomendacion: MANTENER. La lectura de {_u} va en la direccion que tu "
                      f"{_rl} necesita, asi que la tesis con la que entraste sigue en pie")
                if _bim is not None and _bim <= 0:
                    p4 += " y el subyacente ya paso el breakeven"
                elif _dte is not None:
                    p4 += f" y todavia quedan {_dte} dias para que se desarrolle"
                p4 += "."
            else:
                p4 = (f"Recomendacion: MANTENER CON PLAN. Tu {_rl} necesita que {_u} {_dirw} y hoy "
                      f"el cuadro no acompaña")
                if _dte is not None and _dte > 45:
                    p4 += (f", pero quedan {_dte} dias: hay tiempo para que la lectura cambie "
                           f"antes de que el valor temporal apriete")
                elif _dte is not None:
                    p4 += (f" y quedan {_dte} dias: es poco margen, el valor temporal empieza a "
                           f"pesar mas que la direccion")
                p4 += ". Definir ahora a que perdida de prima se corta, en vez de decidirlo contra el vencimiento."
            if pnl_pct <= -40:
                p4 += (f" La posicion ya perdio {abs(pnl_pct):.0f}% de la prima: una opcion no "
                       f"'vuelve' como una accion, el reloj corre en una sola direccion.")
    elif (not opt) and cantidad < 0:
        _al = is_bearish
        if action == "SELL":
            p4 = (f"Recomendacion: CUBRIR. " +
                  (f"El corto acumula {pnl_pct:+.0f}% y el cuadro de {sym} se dio vuelta al alza: "
                   f"recomprar las acciones cierra la posicion con la ganancia hecha."
                   if pnl_pct >= 10 else
                   f"El cuadro de {sym} juega en contra del corto y la perdida de un corto no "
                   f"tiene techo: recomprar y salir."))
        elif action == "REDUCE":
            p4 = (f"Recomendacion: ACHICAR EL CORTO. El peso de la evidencia dejo de acompañar "
                  f"(a favor {fav_sc:.0f} vs en contra {adv_sc:.0f}); recomprar una parte baja la "
                  f"exposicion sin cerrar la idea.")
        elif _al:
            p4 = (f"Recomendacion: MANTENER EL CORTO. La lectura de {sym} sigue bajista, que es "
                  f"la direccion que el corto necesita")
            if stop_sug and price and stop_sug > price:
                p4 += f"; si el precio supera ${stop_sug:.2f} la lectura se anula y conviene cubrir"
            p4 += "."
        else:
            p4 = (f"Recomendacion: MANTENER CON PLAN. El cuadro de {sym} no acompaña al corto hoy. "
                  f"Definir a que precio se recompra: en un corto la perdida no tiene techo, "
                  f"asi que el limite se fija ANTES, no cuando duele.")
    elif action == "SELL":
        if pnl_pct >= 15:
            p4 = (f"Recomendacion: VENDER. El mismo sistema que uso el escaner para detectar la entrada "
                  f"ahora marca venta completa, y estas {pnl_pct:+.0f}% arriba — asegurar la ganancia aca "
                  f"es coherente con la estrategia.")
        elif pnl_pct <= -5:
            p4 = (f"Recomendacion: VENDER. La señal de venta esta completa y la posicion ya pierde "
                  f"{pnl_pct:.1f}%; sostenerla va contra el sistema. Cortar y esperar el proximo setup.")
        else:
            p4 = (f"Recomendacion: VENDER. Señal completa de venta con la posicion casi plana "
                  f"({pnl_pct:+.1f}%) — salir ahora evita que un retroceso la convierta en perdida.")
    elif action == "ADD":
        p4 = (f"Recomendacion: SUMAR. Tu posicion tiene activo hoy el mismo setup 3/3 que el escaner "
              f"exige para una compra nueva")
        if pnl_pct < -5:
            p4 += f", y al estar {pnl_pct:.1f}% abajo permite promediar el costo con señal a favor"
        p4 += (f". Target ${target:.2f}" if target else ".") + (f", stop sugerido ${stop_sug:.2f}." if stop_sug else ".")
    elif action == "REDUCE":
        if pnl_pct >= 10:
            cond = f"tomar parcial cerca de ${target:.2f}" if (target and target > price) else "tomar una parte ahora"
            p4 = (f"Recomendacion: PROTEGER. El cuadro se esta dando vuelta con la posicion {pnl_pct:+.0f}% arriba: "
                  f"{cond} y subir el stop" + (f" a tu {be_ref}" if be_ref else "") +
                  f" mantiene la ganancia si el giro se confirma.")
        else:
            floor_ref = protect or sl_ib
            p4 = (f"Recomendacion: REDUCIR. El peso de los indicadores esta del lado bajista y no hay "
                  f"señal de compra que respalde aguantar")
            if floor_ref:
                p4 += f"; si el precio pierde ${floor_ref:.2f}, cerrar el resto"
            p4 += "."
    else:  # HOLD
        if pnl_pct <= -12:
            p4 = (f"Recomendacion: MANTENER CON PLAN. La perdida es {pnl_pct:.1f}% pero el cuadro "
                  f"tecnico no da señal de venta")
            if not is_bearish and missing:
                p4 += f" y hay condiciones de compra formandose ({missing[0]})"
            floor_ref = protect or sl_ib
            if floor_ref:
                p4 += f". Definir el limite: si pierde ${floor_ref:.2f} se corta; mientras lo sostenga, se aguanta"
            p4 += "."
        elif pnl_pct >= 15:
            if is_bearish and missing:
                # Cuadro de venta ARMANDOSE sobre posicion ganadora — el matiz importa
                p4 = (f"Recomendacion: PREPARAR LA SALIDA. Llevas {pnl_pct:+.0f}% y el cuadro de venta "
                      f"se esta armando — solo falta {missing[0]}. Subir el stop ya"
                      + (" (" + "; ".join(x for x in [be_ref, (f"${protect:.2f}, {protect_txt}" if protect else "")] if x) + ")"
                         if (be_ref or protect) else "") +
                      " y si la señal se completa, tomar la ganancia sin dudar.")
            elif protect:
                p4 = (f"Recomendacion: MANTENER Y PROTEGER. Llevas {pnl_pct:+.0f}% y el cuadro no marca venta; "
                      "subir el stop (" + "; ".join(x for x in [be_ref, f"${protect:.2f}, {protect_txt}"] if x) +
                      ") deja correr la ganancia sin regalarla.")
            else:
                p4 = (f"Recomendacion: MANTENER Y PROTEGER. Llevas {pnl_pct:+.0f}% y el cuadro no marca venta; "
                      + (f"considerar un stop en {be_ref}." if be_ref
                         else "considerar un stop de proteccion bajo el ultimo piso."))
        else:
            p4 = "Recomendacion: MANTENER. "
            if missing and not is_bearish:
                p4 += f"El proximo evento a vigilar es {missing[0]}"
                if target and price and target > price:
                    p4 += (f". El recorrido al alza apunta a ${target:.2f} "
                           f"(+{abs(target_pct):.0f}%); cerca de ese nivel, reevaluar tomar ganancias")
                p4 += "."
            elif missing and is_bearish:
                p4 += (f"Ojo: se esta armando un cuadro de venta — falta {missing[0]}. "
                       f"Si se completa, el sistema va a recomendar salir.")
                # Plan atado a los MISMOS niveles del panel: que anula la lectura,
                # hacia donde apunta la caida y donde protegerse mientras tanto
                plan_bits = []
                if stop_sug and price and stop_sug > price:
                    plan_bits.append(f"si el precio supera ${stop_sug:.2f} el cuadro de venta queda anulado "
                                     f"y se sigue manteniendo con normalidad")
                if target and price and target < price:
                    plan_bits.append(f"si el giro se confirma, la caida proyectada es hacia ${target:.2f} "
                                     f"(-{abs(target_pct):.0f}%)")
                if protect:
                    plan_bits.append(f"para no depender del timing, un stop propio en ${protect:.2f} "
                                     f"({protect_txt}) limita el golpe")
                if plan_bits:
                    p4 += " Plan: " + "; ".join(plan_bits) + "."
            else:
                # "Sin condiciones cerca; revisar en el proximo ciclo" era la
                # frase mas vacia del modulo — y como verdict_summary es el
                # ULTIMO parrafo, era justo lo que se veia colapsado en la
                # tarjeta. Que no haya nada por activarse es un ESTADO, no una
                # falta de informacion: se dice con numeros cuanto falta y
                # contra que niveles se esta midiendo.
                quiet = []
                _rsi_v = ((data.get("values") or {}).get("rsi"))
                if _rsi_v is not None:
                    quiet.append(f"el RSI esta en {_rsi_v:.0f} (necesita <30 para compra "
                                 f"o >70 para venta: faltan {abs(_rsi_v - 30):.0f} y "
                                 f"{abs(70 - _rsi_v):.0f} puntos)")
                _s200 = mas.get("sma200_val")
                if _s200 and price and atr_v:
                    _dist = (price - _s200) / atr_v
                    quiet.append(f"el precio esta a {abs(_dist):.1f} ATR "
                                 f"{'sobre' if _dist >= 0 else 'bajo'} su SMA200 (${_s200:.2f})")
                if techo_f and techo_f.get("level", 0) > price:
                    quiet.append(f"el techo mas cercano es ${techo_f['level']:.2f} "
                                 f"({techo_f.get('touches', 0)} toques)")
                elif piso_f and piso_f.get("level", 0) < price:
                    quiet.append(f"el piso mas cercano es ${piso_f['level']:.2f} "
                                 f"({piso_f.get('touches', 0)} toques)")
                p4 += ("No hay ninguna condicion del sistema cerca de activarse: "
                       + ("; ".join(quiet[:3]) if quiet else
                          "los tres indicadores estan en zona media") + ". ")
                _st = (entry_thesis or {}).get("status")
                if _st == "intacta":
                    p4 += "La lectura con la que entraste sigue vigente, asi que no hay nada que decidir hoy."
                elif _st in ("debilitada", "invalidada", "dada_vuelta"):
                    p4 += (f"Lo que si cambio es la tesis de entrada: "
                           f"{(entry_thesis or {}).get('status_label', '').lower()}. "
                           f"Revisar si la razon por la que compraste sigue en pie.")
                else:
                    p4 += "Es una posicion en compas de espera, no una señal sin resolver."
    parts.append(p4)

    return "\n\n".join(parts)


# ══════════════════════════════════════════════════════════════
#  TESIS DE ENTRADA (que decia el sistema el dia que compraste)
# ══════════════════════════════════════════════════════════════
# El motor vive en position_thesis.py (puro, sin IO). Aca va el pegamento:
# de donde sale la serie historica y de donde sale la fecha de entrada.
#
# La serie se pide SIEMPRE a yfinance, no a IB: es una reconstruccion del
# pasado, y asi el local y el cloud (que no tiene IB) narran exactamente lo
# mismo. 5 años, no una ventana corta: con menos de ~90 barras de calentamiento
# el Koncorde devuelve verde/azul en NaN y el MACD/RSI de la fecha de entrada
# salen sesgados — o sea que la ficha mostraria una entrada que nunca existio.

_THESIS_HIST = {}        # sym -> (dia, df)
_THESIS_SINCE = {}       # trades_file -> (ts, {sym: since})
_THESIS_SINCE_TTL = 600  # 10 min: las fechas de entrada no cambian seguido


def _thesis_history(sym):
    """DF diario de 5Y para reconstruir la tesis. Cacheado por dia."""
    today = datetime.now().strftime("%Y-%m-%d")
    hit = _THESIS_HIST.get(sym)
    if hit and hit[0] == today:
        return hit[1]
    df = _fetch_historical_yf(sym, "5 Y")
    if df is not None and len(df) >= 60:
        if len(_THESIS_HIST) > 200:
            _THESIS_HIST.clear()
        _THESIS_HIST[sym] = (today, df)
        return df
    return None


def _entry_since_map(trades_file=None):
    """{symbol: fecha de apertura del episodio vigente} desde el historial.

    Usa `build_trades_history().open_positions`, que arma los episodios
    flat->flat: esa fecha es el PRIMER fill de apertura de la posicion que
    tenes hoy, no el fill mas viejo que exista del simbolo (si compraste,
    vendiste todo y volviste a comprar, la tesis es la de la segunda entrada).

    CACHEA SOLO EL CASO LOCAL (sin `trades_file`). Con un path explicito el
    caller ya tiene su propia cache, y encadenar dos caches del mismo TTL
    las TRENZA: cuando la externa expira y llama a esta, esta todavia esta
    "fresca" por centesimas, devuelve el mapa viejo y la externa lo re-cachea
    otro ciclo — para siempre. Sintoma real: NVDA faltaba en el mapa del
    arranque en frio (Flex todavia sin responder) y nunca se recuperaba,
    mientras /api/trades-history ya lo mostraba.
    """
    key = trades_file or "_local_"
    if trades_file is None:
        hit = _THESIS_SINCE.get(key)
        if hit and time.time() - hit[0] < _THESIS_SINCE_TTL:
            return hit[1]
    out = {}
    try:
        for op in (build_trades_history(trades_file) or {}).get("open_positions", []):
            if not op.get("since"):
                continue
            if op.get("kind") == "OPT":
                # El symbol es una etiqueta humana, no un ticker: la tenencia
                # se cruza por PATA (subyacente/vencimiento/tipo/strike).
                lg = op.get("leg") or {}
                k = option_position.since_key(lg.get("root"), lg.get("expiry"),
                                              lg.get("right"), lg.get("strike"))
                if k:
                    out[k] = op["since"]
                continue
            out[op["symbol"]] = op["since"]
    except Exception as e:
        print(f"[ENTRY_SINCE] no se pudo leer el historial: {e}")
    if trades_file is None:
        _THESIS_SINCE[key] = (time.time(), out)
    return out


def build_entry_thesis(sym, position, entry_fills, since_map=None):
    """Tesis de entrada vs. hoy para una posicion. None si no aplica."""
    _opt = (position or {}).get("option")
    if (position or {}).get("tipo", "STK") not in ("STK", "OPT"):
        return None
    if (position or {}).get("tipo") == "OPT" and not _opt:
        return None   # contrato sin resolver: no hay direccion que reconstruir
    if (position or {}).get("is_pending"):
        return None   # todavia no entraste: no hay nada que reconstruir
    try:
        # Para una opcion la fecha sale del episodio de SU pata, no del
        # ticker: con el subyacente se tomaria la entrada de la accion.
        _lk = option_position.since_key_of(_opt) if _opt else None
        since = (since_map or {}).get(_lk or sym)
        if not since and entry_fills:
            # Respaldo: el fill mas viejo que conozcamos del simbolo. Menos
            # preciso que el episodio (no distingue una reentrada), pero es
            # mejor que no mostrar nada.
            times = [f.get("time") for f in entry_fills if f.get("time")]
            since = min(times) if times else None
        df = _thesis_history(sym)
        if df is None:
            return None
        # El P&L lo manda la POSICION (vivo de IB), no se recalcula del cierre
        # de yfinance: si no, el resumen de la tesis dice -11.3% al lado de un
        # header que dice -11.2%. CLAUDE.md ya documenta esa mezcla como bug.
        return position_thesis.build(
            # En una opcion el "costo promedio" es la PRIMA del contrato, no un
            # precio del subyacente: pasarlo dibujaria un breakeven de $12 sobre
            # una accion de $480. La serie y los niveles son del subyacente.
            sym, since, df,
            avg_cost=(None if _opt else (position or {}).get("costo_promedio")),
            pnl_pct=(position or {}).get("pnl_pct"))
    except Exception as e:
        print(f"[ENTRY_THESIS] {sym}: {e}")
        return None


def _build_position_deep_analysis(sym, position, n_bars=90):
    """Enriquece una posicion abierta con el análisis completo estilo escaner
    (charts, MACD/RSI/Koncorde, tesis, targets, fundamentales, veredicto).

    Retorna el dict que el frontend renderiza como card expandible.
    """
    # 1. Fetch full analysis (cache first, fresh if needed)
    data = analysis_cache.get(sym)
    if data is None or (data.get("chart") or {}).get("ohlc") is None:
        try:
            df = fetch_historical(ib_app, sym, next_ondemand_req_id(),
                                   duration=config.BACKTEST_DURATION,
                                   breaker=_IB_HIST_FAILS_UI)
            data = analyze_symbol(df, sym)
        except Exception as e:
            print(f"  [Portfolio deep] Error analizando {sym}: {e}")
            return None
    if data is None:
        return None

    # 2. Fetch fundamentals (cached, 1h TTL)
    try:
        _fetch_fundamentals([sym])
    except Exception as e:
        print(f"  [Portfolio deep] Fundamentals error para {sym}: {e}")
    fund_entry = fundamentals_cache.get(sym, {})
    fund = fund_entry.get("data", {}) if isinstance(fund_entry, dict) else {}

    # 3. Compute levels, rationale, thesis (misma logica que top3)
    try:
        levels = _compute_price_levels(data)
    except Exception:
        levels = {"entry_low": 0, "entry_high": 0, "target": 0, "stop_loss": 0,
                  "atr": 0, "risk_reward": 0, "target_pct": 0,
                  "target_basis": "", "horizon_weeks": ""}
    try:
        rationale = _generate_rationale(sym, data, levels)
    except Exception:
        rationale = []
    try:
        thesis = _generate_thesis(sym, data, levels, fund)
    except Exception:
        thesis = ""

    # 4. Slice chart data (idem top3)
    try:
        ohlc_slice, mas_sliced, _ = _extract_chart_data(data, n_bars)
    except Exception:
        ohlc_slice, mas_sliced = [], {}
    try:
        sig_markers = _compute_signal_markers(data, n_bars)
    except Exception:
        sig_markers = []

    chart = data.get("chart") or {}
    total = len(chart.get("ohlc", []))
    start = max(0, total - n_bars)
    all_dates = chart.get("dates", [])
    dates_slice = all_dates[start:] if len(all_dates) > start else all_dates

    macd_full = chart.get("macd", {})
    chart_macd = {
        "macd": (macd_full.get("macd") or [])[start:],
        "signal": (macd_full.get("signal") or [])[start:],
        "hist": (macd_full.get("hist") or [])[start:],
    }
    chart_rsi = (chart.get("rsi") or [])[start:]
    konc_full = chart.get("koncorde", {})
    chart_koncorde = {
        "verde": (konc_full.get("verde") or [])[start:],
        "marron": (konc_full.get("marron") or [])[start:],
        "azul": (konc_full.get("azul") or [])[start:],
        "media": (konc_full.get("media") or [])[start:],
    }

    # 5. Entry fills (BUY) — para el chart Y para la narrativa (cuando compro)
    entry_fills = []
    try:
        from portfolio import get_executions_for_symbol
        # IB reporta las opciones con el symbol del subyacente, asi que los
        # fills llegan mezclados. En la ficha de una ACCION hay que quedarse
        # con los de la accion (un fill de opcion trae la PRIMA, y dibujarla
        # sobre el grafico del subyacente aplasta la escala); en la de un
        # CONTRATO se guarda la fecha pero no el precio, por lo mismo.
        _want_opt = bool((position or {}).get("option"))
        for e in get_executions_for_symbol(sym):
            _is_opt = (e.get("sec_type") or "STK").upper() in ("OPT", "FOP")
            if _is_opt != _want_opt:
                continue
            if (e.get("side") or "").upper() == "BOT" and e.get("price") and e.get("time"):
                entry_fills.append({
                    "time": e["time"],
                    "price": None if _want_opt else round(float(e["price"]), 2),
                    "premium": round(float(e["price"]), 2) if _want_opt else None,
                    "qty": float(e.get("qty", 0) or 0),
                })
    except Exception as e:
        print(f"  [Portfolio deep] Fills error para {sym}: {e}")

    # 5c. Tesis de entrada: que decia el sistema el dia que compraste y que
    # paso con esa lectura hasta hoy. Se calcula ANTES de la narrativa para que
    # la recomendacion pueda citarla en vez de hablar solo del presente.
    entry_thesis = build_entry_thesis(sym, position, entry_fills, _entry_since_map())

    # 5d. OPCIONES: el contrato se completa recien aca, con el precio del
    # subyacente y su ATR (moneyness, distancia al breakeven, movimiento
    # tipico a vencimiento). Sin esto el veredicto no tiene con que comparar.
    if (position or {}).get("option"):
        try:
            # In place: la MISMA posicion viaja al payload que renderiza la
            # ficha, y tiene que llevar el contrato ya completo (si no, la UI
            # muestra strike y vencimiento pero no moneyness ni breakeven).
            position["option"] = option_position.enrich(
                position["option"], underlying_price=data.get("price"),
                atr=levels.get("atr"))
        except Exception as e:
            print(f"  [Portfolio deep] Option enrich {sym}: {e}")

    # 5b. Verdict (scoring multi-factor decide la ACCION) + narrativa integral
    verdict = _compute_position_verdict(data, position, levels)
    try:
        narrative = _generate_position_recommendation(
            sym, data, position, levels, entry_fills, verdict, entry_thesis)
    except Exception as e:
        print(f"  [Portfolio deep] Narrative error para {sym}: {e}")
        narrative = verdict.get("reason", "")

    bt = data.get("backtest", {}) or {}
    sig = data.get("signal", "HOLD")

    # 6. Score for consistency with top3 (no eligibility filter)
    score = 0
    score_parts = []
    try:
        s = _score_stock(sym, data, parts=score_parts)
        if s is not None:
            score = round(s, 1)
        else:
            score_parts = []      # inelegible: el desglose quedaria a medias
    except Exception:
        score_parts = []

    return {
        "signal": sig,
        "signal_label": data.get("signal_label", sig),
        "strength": data.get("strength", 0) or 0,
        "conditions_met": data.get("conditions_met", 0) or 0,
        "confidence": bt.get("confidence") or 0 or 0,
        "score": score,
        "score_parts": score_parts,
        "price": data.get("price", 0),
        "entry_low": levels.get("entry_low", 0),
        "entry_high": levels.get("entry_high", 0),
        "target": levels.get("target", 0),
        "stop_loss": levels.get("stop_loss", 0),
        "risk_reward": levels.get("risk_reward", 0),
        "atr": levels.get("atr", 0),
        "target_pct": levels.get("target_pct", 0),
        "target_basis": levels.get("target_basis", ""),
        "entry_basis": levels.get("entry_basis", ""),
        "stop_basis": levels.get("stop_basis", ""),
        "expected_move_pct": levels.get("expected_move_pct", None),
        "horizon": levels.get("horizon_weeks", ""),
        "thesis": thesis,
        "pattern": data.get("pattern"),
        "fib": data.get("fib"),
        "candles": data.get("candles"),
        "win_rate": (bt.get("sell_win_rate", 0) if _label_is_bearish(data.get("signal_label", sig))
                     else bt.get("buy_win_rate", 0)) or 0,
        "avg_return": (bt.get("sell_avg_return") if _label_is_bearish(data.get("signal_label", sig))
                       else bt.get("buy_avg_return")),
        "rationale": rationale,
        "chart_ohlc": ohlc_slice,
        "chart_mas": mas_sliced,
        "chart_markers": sig_markers,
        "chart_dates": dates_slice,
        "chart_macd": chart_macd,
        "chart_rsi": chart_rsi,
        "chart_koncorde": chart_koncorde,
        "chart_pe": valuation.slice_panel(
            (data.get("chart") or {}).get("pe"), start),
        # Fecha del cierre sobre el que corrio ESTE analisis: sin esto la ficha
        # no puede avisar que esta mirando una foto vieja (ver "foto congelada").
        "as_of": _analysis_as_of(data),
        "entry_fills": entry_fills,
        "entry_thesis": entry_thesis,
        "fundamentals": fund,
        "verdict": verdict.get("verdict", "HOLD"),
        "urgency": verdict.get("urgency", "low"),
        "headline": verdict.get("headline", "HOLD"),
        "verdict_reason": narrative,
        "verdict_summary": (narrative.split("\n\n")[-1] if narrative else verdict.get("reason", "")),
        "trend": verdict.get("trend", "flat"),
        # El PORQUE del veredicto. Se calculaba y se tiraba: sin esto la ficha
        # muestra una accion (HOLD/VENDER) que no puede explicar.
        "verdict_factors": verdict.get("factors", []),
        "bull_score": verdict.get("bull_score", 0),
        "bear_score": verdict.get("bear_score", 0),
        "fav_score": verdict.get("fav_score", verdict.get("bull_score", 0)),
        "adv_score": verdict.get("adv_score", verdict.get("bear_score", 0)),
        "exposure": verdict.get("exposure"),
        # El contrato ya enriquecido (moneyness, breakeven, DTE) para la ficha
        "option": (position or {}).get("option"),
        "verdict_tech": verdict.get("tech", {}),
        "macd_ok": data.get("macd_ok", False),
        "rsi_ok": data.get("rsi_ok", False),
        "konc_ok": data.get("konc_ok", False),
        "macd_detail": data.get("macd_detail", ""),
        "rsi_detail": data.get("rsi_detail", ""),
        "konc_detail": data.get("konc_detail", ""),
        "values": data.get("values", {}),
    }


def _fetch_historical_ui(app, symbol, req_id, duration=None):
    """fetch_historical para pedidos de UI, con breaker PROPIO.

    Sin esto, Mi Cartera compartia el contador de cortes del loop de acciones:
    abrirla con TWS colgada cortaba el loop a mitad de pasada (mitad del ciclo
    con barras de IB, mitad con yfinance) y el reset por ciclo de run_analysis
    borraba el corte que el endpoint acababa de decidir.
    """
    kwargs = {"breaker": _IB_HIST_FAILS_UI}
    if duration is not None:
        kwargs["duration"] = duration
    return fetch_historical(app, symbol, req_id, **kwargs)


portfolio.register_portfolio_endpoint(
    flask_app,
    ib_app_ref=lambda: ib_app,
    analyze_symbol_fn=analyze_symbol,
    fetch_historical_fn=_fetch_historical_ui,
    to_json_fn=to_json,
    build_position_analysis_fn=_build_position_deep_analysis,
)


# ══════════════════════════════════════════════════════════════
#  OPTIONS LAB ENDPOINT
# ══════════════════════════════════════════════════════════════

options_lab_cache = {}  # {symbol: {"data": ..., "ts": float}}
options_lab_lock = threading.Lock()


@flask_app.route("/api/options-lab/<symbol>")
def api_options_lab(symbol):
    """Genera análisis completo del Options Lab para un simbolo."""
    symbol = symbol.upper()

    # Check cache (5 min TTL)
    with options_lab_lock:
        cached = options_lab_cache.get(symbol)
        if cached and time.time() - cached["ts"] < 300:
            return Response(to_json(cached["data"]), mimetype="application/json")

    # Get analysis data
    data = analysis_cache.get(symbol)
    if data is None:
        return Response(to_json({"error": f"No hay datos para {symbol}"}),
                        status=404, mimetype="application/json")

    price = data.get("price", 0)
    if price <= 0:
        return Response(to_json({"error": f"Precio no disponible para {symbol}"}),
                        status=400, mimetype="application/json")

    # Build signal_data for the lab
    vals = data.get("values", {}) or {}
    macd_vals = vals.get("macd", {})
    chart = data.get("chart", {}) or {}
    macd_chart = chart.get("macd", {}) or {}
    hist_arr = macd_chart.get("hist", [])

    signal_data = {
        "signal": data.get("signal", "HOLD"),
        "signal_label": data.get("signal_label", "NEUTRAL"),
        "strength": data.get("strength", 0),
        "rsi": vals.get("rsi"),
        "macd_hist": macd_vals.get("hist"),
        "macd_hist_prev": (hist_arr[-1 - signals.TURN_LAG]
                           if len(hist_arr) >= signals.TURN_LAG + 1 else None),
        "conditions_met": data.get("conditions_met", 0),
    }

    # Extract closes, highs, lows from OHLC data
    ohlc = chart.get("ohlc", [])
    if len(ohlc) < 100:
        return Response(to_json({"error": f"Datos historicos insuficientes para {symbol}"}),
                        status=400, mimetype="application/json")

    closes = np.array([b["close"] for b in ohlc], dtype=float)
    highs = np.array([b["high"] for b in ohlc], dtype=float)
    lows = np.array([b["low"] for b in ohlc], dtype=float)

    # Cadena de opciones real (IV + bid/ask) para pricing de mercado; None si falla
    option_market = options_lab.get_option_market(
        symbol, config.OPTIONS_DTE_TARGETS, spot=price)

    try:
        result = options_lab.generate_options_lab(
            symbol=symbol,
            price=price,
            signal_data=signal_data,
            closes=closes,
            highs=highs,
            lows=lows,
            risk_free_rate=config.OPTIONS_RISK_FREE_RATE,
            dte_options=config.OPTIONS_DTE_TARGETS,
            option_market=option_market,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response(to_json({"error": f"Error generando Options Lab: {str(e)}"}),
                        status=500, mimetype="application/json")

    result["price_levels"] = _compute_price_levels(data)

    with options_lab_lock:
        options_lab_cache[symbol] = {"data": result, "ts": time.time()}

    return Response(to_json(result), mimetype="application/json")


@flask_app.route("/api/options-lab-top")
def api_options_lab_top():
    """Analiza TODAS las acciones del scanner para encontrar las mejores
    oportunidades de opciones. Rankea por una combinacion de:
    - Fuerza de señal tecnica (del scanner)
    - Desalineacion de IV (opciones caras o baratas)
    - Calidad del mejor strategy score
    Devuelve las top 10 oportunidades con análisis completo."""

    # 1. Pre-screen: score all stocks quickly for options potential
    candidates = []
    for sym, data in list(analysis_cache.items()):
        if data is None:
            continue
        price = data.get("price", 0)
        if price <= 0:
            continue
        chart = data.get("chart", {}) or {}
        ohlc = chart.get("ohlc", [])
        if len(ohlc) < 100:
            continue

        # Quick options-opportunity score (no full lab yet)
        signal = data.get("signal", "HOLD")
        strength = data.get("strength", 0) or 0
        conditions = data.get("conditions_met", 0) or 0
        bt = data.get("backtest", {}) or {}
        confidence = bt.get("confidence") or 0 or 0

        # IV pre-check (fast)
        closes = [b["close"] for b in ohlc]
        iv_data = options_lab.iv_analysis(closes)
        hv_rank = iv_data.get("hv_rank") or 50
        iv_regime = iv_data.get("iv_regime", "normal")

        # Options opportunity score (different from stock signal score)
        opt_score = 0.0

        # Active signals are the best candidates
        if signal in ("BUY", "SELL"):
            opt_score += 40 + strength * 5
        elif conditions >= 2:
            opt_score += 25 + strength * 3
        elif conditions >= 1:
            opt_score += 10

        # IV extremes create opportunities regardless of signal
        if iv_regime == "high":
            opt_score += 20  # sell premium
        elif iv_regime == "low":
            opt_score += 15  # buy premium cheap

        # HV rank extremes
        if hv_rank > 80 or hv_rank < 20:
            opt_score += 10

        # Backtest confidence
        opt_score += min(confidence / 100, 1.0) * 15

        # Liquidity bonus (more liquid = better fills)
        dv = data.get("dollar_vol", 0) or 0
        if dv > 500e6:
            opt_score += 5
        elif dv > 100e6:
            opt_score += 3

        candidates.append((sym, data, opt_score, iv_data))

    candidates.sort(key=lambda x: x[2], reverse=True)

    # 2. Full analysis on top candidates
    results = []
    for sym, data, opt_score, iv_pre in candidates[:10]:
        price = data.get("price", 0)
        vals = data.get("values", {}) or {}
        macd_vals = vals.get("macd", {})
        chart = data.get("chart", {}) or {}
        macd_chart = chart.get("macd", {}) or {}
        hist_arr = macd_chart.get("hist", [])

        signal_data = {
            "signal": data.get("signal", "HOLD"),
            "signal_label": data.get("signal_label", "NEUTRAL"),
            "strength": data.get("strength", 0),
            "rsi": vals.get("rsi"),
            "macd_hist": macd_vals.get("hist"),
            "macd_hist_prev": (hist_arr[-1 - signals.TURN_LAG]
                           if len(hist_arr) >= signals.TURN_LAG + 1 else None),
            "conditions_met": data.get("conditions_met", 0),
        }

        ohlc = chart.get("ohlc", [])
        closes = np.array([b["close"] for b in ohlc], dtype=float)
        highs_arr = np.array([b["high"] for b in ohlc], dtype=float)
        lows_arr = np.array([b["low"] for b in ohlc], dtype=float)

        option_market = options_lab.get_option_market(
            sym, config.OPTIONS_DTE_TARGETS, spot=price)
        try:
            lab = options_lab.generate_options_lab(
                symbol=sym, price=price, signal_data=signal_data,
                closes=closes, highs=highs_arr, lows=lows_arr,
                risk_free_rate=config.OPTIONS_RISK_FREE_RATE,
                dte_options=config.OPTIONS_DTE_TARGETS,
                option_market=option_market,
            )
            lab["stock_score"] = round(opt_score, 1)
            lab["price_levels"] = _compute_price_levels(data)
            results.append(lab)
        except Exception as e:
            print(f"  Options Lab error for {sym}: {e}")

    # 3. Re-sort by best strategy score within each result
    results.sort(key=lambda r: (
        r.get("strategies", [{}])[0].get("score", 0) if r.get("strategies") else 0
    ) + r.get("stock_score", 0), reverse=True)

    return Response(to_json({"opportunities": results}), mimetype="application/json")


# ══════════════════════════════════════════════════════════════
#  TRADES HISTORY ENDPOINT
# ══════════════════════════════════════════════════════════════

trades_history_cache = {"data": None, "ts": 0}
trades_history_lock = threading.Lock()
TRADES_HISTORY_TTL = 3600  # 1 hour


def _parse_option_symbol(raw_sym):
    """Parse 'AAPL  260417C00305000' → (ticker, expiry, type, strike)."""
    parts = raw_sym.split()
    ticker = parts[0]
    if len(parts) < 2:
        return ticker, None, None, None
    detail = parts[-1]
    try:
        exp_raw = detail[:6]
        opt_type = detail[6]  # C or P
        strike_raw = detail[7:]
        strike = int(strike_raw) / 1000.0
        expiry = f"20{exp_raw[:2]}-{exp_raw[2:4]}-{exp_raw[4:6]}"
        return ticker, expiry, opt_type, strike
    except (ValueError, IndexError):
        return ticker, None, None, None


def _option_root(ticker):
    """Normaliza el root de un contrato ajustado de IB ('SQQQ2' -> 'SQQQ').

    Tras un split/ajuste IB renombra el contrato agregando un digito al root,
    asi que la apertura queda bajo 'SQQQ' y el cierre bajo 'SQQQ2': sin
    normalizar, el episodio nunca cerraba y el spread se listaba partido en
    dos filas (una en $0.00 y otra con el P&L de media pata).
    """
    if not ticker:
        return ticker
    base = ticker[:-1]
    if ticker[-1].isdigit() and len(base) >= 2 and base.isalpha():
        return base
    return ticker


def _is_option_symbol(sym):
    """True solo si ademas PARSEA como opcion.

    Antes bastaba con `len>10 and ("C0" or "P0")`, criterio mas laxo que el de
    _parse_option_symbol: un fill como 'AAPL260417C00305000' (sin los espacios
    separadores) entraba por aca, salia del parser con expiry/strike en None y
    reventaba al formatear (`f"{strike:g}"` sobre None). Como el endpoint no
    tiene try/except, UN fill malformado tumbaba el historial completo.
    """
    if len(sym.strip()) <= 10 or ("C0" not in sym and "P0" not in sym):
        return False
    _, expiry, opt_type, strike = _parse_option_symbol(sym)
    return expiry is not None and opt_type in ("C", "P") and strike is not None


def _group_spread_legs(trades_list):
    """Group option trades executed on the same date into spreads."""
    from collections import defaultdict
    by_date = defaultdict(list)
    for t in trades_list:
        by_date[t["date"]].append(t)

    spreads = []
    standalone = []
    for date, day_trades in by_date.items():
        buys = [t for t in day_trades if t["action"] == "BUY"]
        sells = [t for t in day_trades if t["action"] == "SELL"]
        if buys and sells:
            spreads.append({"date": date, "legs": day_trades})
        else:
            standalone.extend(day_trades)
    return spreads, standalone


def _generate_trade_thesis(sym, entry_date, exit_date, indicators_at_entry,
                           indicators_at_exit, direction="LONG"):
    """Generate entry/exit thesis from indicator values.

    `direction` importa: en un SHORT se entra VENDIENDO, asi que un MACD
    negativo al entrar no es "posible giro al alza" sino inercia a favor.
    """
    entry_parts = []
    exit_parts = []
    is_short = str(direction).upper() == "SHORT"

    if indicators_at_entry:
        rsi_e = indicators_at_entry.get("rsi")
        macd_h_e = indicators_at_entry.get("macd_hist")
        konc_e = indicators_at_entry.get("koncorde", {})

        if rsi_e is not None:
            if rsi_e < 30:
                entry_parts.append(f"RSI en sobreventa ({rsi_e:.0f})")
            elif rsi_e < 40:
                entry_parts.append(f"RSI bajo ({rsi_e:.0f}), acercandose a sobreventa")
            elif rsi_e > 70:
                entry_parts.append(f"RSI en sobrecompra ({rsi_e:.0f})")
            else:
                entry_parts.append(f"RSI en {rsi_e:.0f}")

        if macd_h_e is not None:
            if macd_h_e < 0:
                entry_parts.append(f"MACD histograma negativo ({macd_h_e:.2f})"
                                   + ("" if is_short else ", posible giro al alza"))
            else:
                entry_parts.append(f"MACD histograma positivo ({macd_h_e:.2f})"
                                   + (", posible giro a la baja" if is_short else ""))

        marron_e = konc_e.get("marron")
        media_e = konc_e.get("media")
        if marron_e is not None and media_e is not None:
            if marron_e < media_e:
                entry_parts.append("Koncorde marron por debajo de media (presion vendedora)")
            else:
                entry_parts.append("Koncorde marron por encima de media (presion compradora)")

    if indicators_at_exit:
        rsi_x = indicators_at_exit.get("rsi")
        macd_h_x = indicators_at_exit.get("macd_hist")
        konc_x = indicators_at_exit.get("koncorde", {})

        if rsi_x is not None:
            if rsi_x > 70:
                exit_parts.append(f"RSI alcanzo sobrecompra ({rsi_x:.0f})")
            elif rsi_x > 60:
                exit_parts.append(f"RSI elevado ({rsi_x:.0f})")
            elif rsi_x < 30:
                exit_parts.append(f"RSI cayo a sobreventa ({rsi_x:.0f})")
            else:
                exit_parts.append(f"RSI en {rsi_x:.0f}")

        if macd_h_x is not None:
            if macd_h_x > 0:
                exit_parts.append(f"MACD histograma positivo ({macd_h_x:.2f})"
                                  + ("" if is_short else ", girando a la baja"))
            else:
                exit_parts.append(f"MACD histograma negativo ({macd_h_x:.2f})")

        marron_x = konc_x.get("marron")
        media_x = konc_x.get("media")
        if marron_x is not None and media_x is not None:
            if marron_x > media_x:
                exit_parts.append("Koncorde marron por encima de media")
            else:
                exit_parts.append("Koncorde marron cayo por debajo de media")

    _in, _out = ("la venta en corto", "la recompra") if is_short else ("la compra", "la venta")
    entry_thesis = ". ".join(entry_parts) + "." if entry_parts else f"Sin datos de indicadores al momento de {_in}."
    exit_thesis = ". ".join(exit_parts) + "." if exit_parts else f"Sin datos de indicadores al momento de {_out}."
    return entry_thesis, exit_thesis


def _get_indicator_values_at_date(df_indicators, target_date, dates):
    """Get indicator values at or near a specific date."""
    target_str = str(target_date).replace("-", "")[:8]
    best_idx = None
    for i, d in enumerate(dates):
        d_str = str(d).replace("-", "").replace(" ", "")[:8]
        if d_str <= target_str:
            best_idx = i
    if best_idx is None:
        return None

    result = {}
    macd_data = df_indicators.get("macd")
    rsi_data = df_indicators.get("rsi")
    konc_data = df_indicators.get("koncorde")

    if macd_data is not None and best_idx < len(macd_data):
        try:
            result["macd_hist"] = float(macd_data.iloc[best_idx]["hist"])
            result["macd_line"] = float(macd_data.iloc[best_idx]["macd"])
            result["macd_signal"] = float(macd_data.iloc[best_idx]["signal"])
        except (KeyError, IndexError):
            pass

    if rsi_data is not None and best_idx < len(rsi_data):
        try:
            result["rsi"] = float(rsi_data.iloc[best_idx]["rsi"])
        except (KeyError, IndexError):
            pass

    if konc_data is not None and best_idx < len(konc_data):
        try:
            def _safe_float(v):
                fv = float(v)
                return fv if not (math.isnan(fv) or math.isinf(fv)) else None
            result["koncorde"] = {
                "marron": _safe_float(konc_data.iloc[best_idx]["marron"]),
                "verde": _safe_float(konc_data.iloc[best_idx]["verde"]),
                "azul": _safe_float(konc_data.iloc[best_idx]["azul"]),
                "media": _safe_float(konc_data.iloc[best_idx]["media"]),
            }
        except (KeyError, IndexError):
            pass

    return result if result else None


def _generate_post_trade_analysis(trade):
    """Generate lessons learned for a trade."""
    lessons = []
    pnl_pct = trade.get("pnl_pct", 0)
    duration = trade.get("duration_days", 0)

    if trade["result"] == "WIN":
        if pnl_pct > 15:
            lessons.append(f"Excelente trade con {pnl_pct:.1f}% de retorno.")
        elif pnl_pct > 5:
            lessons.append(f"Buen trade con {pnl_pct:.1f}% de retorno.")
        else:
            lessons.append(f"Trade positivo pero modesto ({pnl_pct:.1f}%).")

        if duration < 5:
            lessons.append("Trade muy rapido — buen timing de entrada y salida.")
        elif duration > 60:
            lessons.append(f"Posicion mantenida {duration} dias — paciencia recompensada.")
    else:
        if pnl_pct < -20:
            lessons.append(f"Perdida significativa ({pnl_pct:.1f}%). Revisar si el stop loss fue respetado.")
        elif pnl_pct < -10:
            lessons.append(f"Perdida considerable ({pnl_pct:.1f}%). Evaluar si las señales de salida se activaron a tiempo.")
        else:
            lessons.append(f"Perdida controlada ({pnl_pct:.1f}%).")

        if trade.get("type") == "OPT":
            if pnl_pct <= -90:
                lessons.append("Opcion expiro sin valor o con perdida casi total — riesgo inherente de opciones.")

    return " ".join(lessons)


def build_trades_history(trades_file=None):
    """Build full trades history from trades_imported.json."""
    import os
    from collections import defaultdict
    from datetime import datetime as dt, timedelta

    try:
        from scanner import FALLBACK_ETFS
        _etf_set = set(FALLBACK_ETFS)
    except Exception:
        _etf_set = {
            "SPY","QQQ","IWM","DIA","VOO","VTI","EFA","EEM","VWO","VEA","IEMG",
            "AGG","BND","TLT","IEF","SHY","LQD","HYG","TIP","VCIT","VNQ","XLRE",
            "IYR","XLF","XLK","XLV","XLE","XLI","XLY","XLP","XLU","XLB","XLC",
            "ARKK","ARKW","ARKG","ARKF","GLD","SLV","GDX","IAU","USO","UNG",
            "SMH","SOXX","XBI","IBB","ITB","XHB","KRE","XME","XRT","HACK","BOTZ",
            "VIG","SCHD","DVY","HDV","VYM","DGRO","MTUM","VLUE","QUAL","USMV",
            "RSP","SPHD","SPLV","MOAT","COWZ","TQQQ","SQQQ","SPXL","SPXS","UVXY",
            "IVV","QQQM","VT","ACWI","IWF","IWD","IWB","VUG","VTV","IJH","IJR",
            "MDY","VXUS","BNDX","EMB","MUB","JNK","BKLN","EWJ","EWZ","FXI","INDA",
            "KWEB","EWT","EWY","JETS","XOP","OIH","IGV","VGT","GDXJ","ICLN","TAN",
            "LIT","DBC","DBA","IBIT","BITO","BITB","FBTC","ETHE",
        }

    if trades_file is None:
        trades_file = os.path.join(os.path.dirname(__file__), "trades_imported.json")
    if not os.path.exists(trades_file):
        return {"trades": [], "summary": {}}

    with open(trades_file) as f:
        raw = json.load(f)
    all_trades = raw.get("trades", [])
    if not all_trades:
        return {"trades": [], "summary": {}}

    # Separate stock trades from option trades
    stock_trades = defaultdict(list)
    option_trades = defaultdict(list)

    for t in all_trades:
        sym = t["symbol"]
        if _is_option_symbol(sym):
            ticker = _parse_option_symbol(sym)[0]
            option_trades[sym].append(t)
        else:
            stock_trades[sym].append(t)

    # ------------------------------------------------------------------
    # Emparejado por EPISODIO de posicion (flat -> flat).
    #
    # Reglas que costaron debugging real (no volver atras):
    #  1. El realized_pnl de IB viaja en el fill que CIERRA. En un largo eso
    #     es el SELL, pero en un CORTO -- y en la pata vendida de todo spread
    #     -- es el BUY. Sumar solo los SELL dejaba los shorts en $0.00 y se
    #     comia la pata corta entera de cada spread (COST -310.70 en vez de
    #     -186.41, ADBE -1001.16 en vez de -693.32...).
    #  2. Una posicion que nunca volvio a flat y no realizo nada NO es un
    #     trade cerrado (short abierto, spread vivo) -> no se lista. Antes
    #     salian como filas "+$0.00 / +0.0% / LOSS / 0d".
    #  3. Los fills de apertura previos a la ventana importada no existen:
    #     si un cierre llega sin posicion previa, la entrada se estima desde
    #     el realized_pnl (flag estimated_entry).
    #  4. Las opciones se agrupan por PATA y episodio, no por (subyacente,
    #     expiry): agrupar por expiry fusionaba spreads distintos abiertos en
    #     fechas distintas y calculaba "invertido" netando aperturas contra
    #     cierres (de ahi retornos de -1018% o +266%).
    # ------------------------------------------------------------------

    def _fill_share(fill, qty, field):
        """Parte proporcional de un campo del fill segun la qty usada."""
        total = float(fill.get("filled_qty") or 0)
        val = float(fill.get(field) or 0)
        if total <= 0:
            return 0.0
        return val * (qty / total)

    def _episodes(fills, pnl_known=True):
        """Parte fills ordenados en episodios flat->flat.

        Quien decide si un fill ABRE o CIERRA es el propio IB: un fill con
        `realized_pnl` cerro posicion, uno en 0 la abrio. Reconstruir la
        posicion sumando qty y clasificar por el signo NO sirve, porque la
        ventana importada casi nunca arranca en flat y el contador queda
        corrido para siempre: en ARKK quedaban 649 acciones fantasma de un
        largo, asi que la venta en corto de 700 @86.63 (realized_pnl=0, o sea
        APERTURA pura para IB) se usaba para "cerrar" ese largo y solo 51
        acciones entraban al short -> monto invertido $4.418 en vez de $60.641
        y P&L +$208.76 en vez de los +$2.875,61 que reporta IB.
        """
        def _new(direction, estimated=False):
            return {"opens": [], "closes": [], "dir": direction,
                    "estimated": estimated, "closed": False}

        eps = []
        pos = 0.0
        cur = None   # episodio con apertura trackeada
        est = None   # cierres cuya apertura quedo fuera de la ventana

        def _flush(ep):
            # los episodios sin fills de cierre no son trades cerrados (son
            # posicion viva), pero se devuelven igual para poder informarlos:
            # descartarlos en silencio hacia parecer que "faltan trades"
            if ep is not None and (ep["opens"] or ep["closes"]):
                eps.append(ep)

        for f in fills:
            side = 1 if f["action"] == "BUY" else -1
            qty = float(f.get("filled_qty") or 0)
            if qty <= 0:
                continue
            if pnl_known:
                is_close = bool(f.get("realized_pnl"))
            else:
                # import viejo sin realized_pnl: unico criterio posible
                is_close = pos != 0 and (1 if pos > 0 else -1) != side

            if not is_close:
                # --- APERTURA ---
                if cur is not None and cur["dir"] != side:
                    # el episodio anterior nunca cerro (posicion previa a la
                    # ventana, o drift): se corta aca y se arranca limpio
                    _flush(cur)
                    cur = None
                    pos = 0.0
                if est is not None:
                    _flush(est)
                    est = None
                if cur is None:
                    cur = _new(side)
                cur["opens"].append((qty, f))
                pos += side * qty
                continue

            # --- CIERRE ---
            rem = qty
            if cur is not None and pos != 0 and cur["dir"] == -side:
                cq = min(rem, abs(pos))
                cur["closes"].append((cq, f))
                pos += side * cq
                rem -= cq
                if pos == 0:
                    cur["closed"] = True
                    _flush(cur)
                    cur = None
            if rem > 0:
                # cierra posicion abierta ANTES de la ventana importada:
                # la entrada se estima despues desde el realized_pnl
                if est is not None and est["dir"] != -side:
                    _flush(est)
                    est = None
                if est is None:
                    est = _new(-side, estimated=True)  # SELL que cierra => era largo
                    est["closed"] = True
                est["closes"].append((rem, f))

        _flush(est)
        _flush(cur)   # cierre parcial: el P&L realizado es real
        return eps

    def _ep_totals(ep):
        """Agrega cantidades, importes, P&L y comisiones de un episodio."""
        o_qty = sum(q for q, _ in ep["opens"])
        o_amt = sum(q * float(f["avg_fill_price"]) for q, f in ep["opens"])
        c_qty = sum(q for q, _ in ep["closes"])
        c_amt = sum(q * float(f["avg_fill_price"]) for q, f in ep["closes"])
        pnl = sum(_fill_share(f, q, "realized_pnl")
                  for q, f in ep["opens"] + ep["closes"])
        comm = sum(_fill_share(f, q, "commission")
                   for q, f in ep["opens"] + ep["closes"])
        dates = [f["date"] for _, f in ep["opens"]] + [f["date"] for _, f in ep["closes"]]
        return {
            "open_qty": o_qty, "open_amt": o_amt,
            "close_qty": c_qty, "close_amt": c_amt,
            "pnl": pnl, "commissions": comm,
            "open_date": min((f["date"] for _, f in ep["opens"]), default=None),
            "close_date": max((f["date"] for _, f in ep["closes"]), default=None),
            "first_date": min(dates) if dates else None,
        }

    def _duration(d1, d2):
        try:
            return max((dt.strptime(d2, "%Y-%m-%d") - dt.strptime(d1, "%Y-%m-%d")).days, 0)
        except (ValueError, TypeError):
            return 0

    def _result(pnl):
        return "WIN" if pnl > 0.005 else ("LOSS" if pnl < -0.005 else "BE")

    completed_trades = []

    # un import sin ningun realized_pnl (formato viejo) no permite usarlo como
    # senal de apertura/cierre: ahi se cae al criterio de posicion
    _pnl_known = any(t.get("realized_pnl") for t in all_trades)

    open_positions = []   # posiciones vivas: no son trades, pero se informan

    def _note_open(label, ep, tt, kind, leg=None):
        qty = tt["open_qty"] - tt["close_qty"]
        if qty <= 0:
            return
        row = {
            "symbol": label, "kind": kind,
            "direction": "SHORT" if ep["dir"] < 0 else "LONG",
            "quantity": qty,
            "avg_price": round(tt["open_amt"] / tt["open_qty"], 2) if tt["open_qty"] else 0,
            "since": tt["open_date"],
        }
        if leg:
            # La pata, estructurada. El `symbol` de una opcion es una etiqueta
            # humana ("ROP P$500 exp 2027-01-15"): sin esto, Mi Cartera no
            # puede cruzar la tenencia con su episodio y la ficha de un
            # contrato se queda sin fecha de entrada (y sin tesis).
            row["leg"] = {"root": leg[0], "expiry": leg[1],
                          "right": leg[2], "strike": leg[3]}
        open_positions.append(row)

    # --- ACCIONES / ETFs -------------------------------------------------
    for sym, fills in sorted(stock_trades.items()):
        fills.sort(key=lambda x: x["date"])
        for ep in _episodes(fills, _pnl_known):
            tt = _ep_totals(ep)
            if not ep["closes"]:
                _note_open(sym, ep, tt, "ETF" if sym in _etf_set else "STK")
                continue
            is_short = ep["dir"] < 0
            avg_exit = tt["close_amt"] / tt["close_qty"] if tt["close_qty"] else 0.0

            if ep["estimated"]:
                closed_qty = tt["close_qty"]
                # pnl = (salida - entrada)*q en largo; (entrada - salida)*q en corto
                if closed_qty:
                    avg_entry = avg_exit - tt["pnl"] / closed_qty if not is_short \
                        else avg_exit + tt["pnl"] / closed_qty
                else:
                    avg_entry = 0.0
                # sin apertura importada la fecha real se desconoce: se usa el
                # PRIMER cierre como proxy (usar el ultimo dejaba duracion 0)
                entry_date = min(f["date"] for _, f in ep["closes"])
            else:
                closed_qty = min(tt["open_qty"], tt["close_qty"])
                avg_entry = tt["open_amt"] / tt["open_qty"] if tt["open_qty"] else 0.0
                entry_date = tt["open_date"]

            exit_date = tt["close_date"]
            invested = abs(avg_entry) * closed_qty
            pnl_pct = (tt["pnl"] / invested * 100) if invested > 0 else 0.0
            asset_class = "ETF" if sym in _etf_set else "STK"
            idx = sum(1 for t in completed_trades
                      if t["symbol"] == sym and t["type"] == asset_class) + 1
            completed_trades.append({
                "id": f"{sym}_{entry_date}_{idx}",
                "symbol": sym, "type": asset_class, "option_detail": None,
                "direction": "SHORT" if is_short else "LONG",
                "entry_date": entry_date, "exit_date": exit_date,
                "entry_price": round(avg_entry, 2), "exit_price": round(avg_exit, 2),
                "quantity": closed_qty, "invested": round(invested, 2),
                "pnl": round(tt["pnl"], 2), "pnl_pct": round(pnl_pct, 2),
                "duration_days": _duration(entry_date, exit_date),
                "commissions": round(tt["commissions"], 2),
                "result": _result(tt["pnl"]),
                "estimated_entry": ep["estimated"],
                "partial_exit": not ep["closed"],
                "buy_fills": [{"date": f["date"], "qty": q, "price": f["avg_fill_price"]}
                              for q, f in (ep["opens"] if not is_short else ep["closes"])],
                "sell_fills": [{"date": f["date"], "qty": q, "price": f["avg_fill_price"]}
                               for q, f in (ep["closes"] if not is_short else ep["opens"])],
            })
            # Un cierre PARCIAL deja posicion viva: sin esto, el remanente no
            # figuraba en ningun lado (ni como trade ni como abierta) y volvia
            # la sensacion de "faltan trades" que el panel vino a resolver.
            if not ep["closed"]:
                _note_open(sym, ep, tt, asset_class)

    # --- OPCIONES --------------------------------------------------------
    # Episodio por PATA (root, expiry, tipo, strike); luego se agrupan las
    # patas abiertas el mismo dia sobre el mismo vencimiento = un spread.
    leg_fills = defaultdict(list)
    for sym, trades in option_trades.items():
        ticker, expiry, opt_type, strike = _parse_option_symbol(sym)
        root = _option_root(ticker)
        for t in trades:
            leg_fills[(root, expiry, opt_type, strike)].append(t)

    groups = defaultdict(list)  # (root, expiry, fecha_apertura) -> [(leg, ep, tot)]
    for leg, fills in leg_fills.items():
        fills.sort(key=lambda x: x["date"])
        for ep in _episodes(fills, _pnl_known):
            tt = _ep_totals(ep)
            if not ep["closes"]:
                # pata todavia abierta: no es un trade cerrado, pero se informa
                _lbl = f"{leg[0]} {leg[2]}${leg[3]:g} exp {leg[1]}"
                _note_open(_lbl, ep, tt, "OPT", leg=leg)
                continue
            anchor = tt["open_date"] or tt["close_date"]
            groups[(leg[0], leg[1], anchor)].append((leg, ep, tt))

    for (root, expiry, anchor), legs in sorted(groups.items(), key=lambda kv: kv[0][2] or ""):
        contracts = max((tt["open_qty"] or tt["close_qty"]) for _, _, tt in legs)
        open_cost = 0.0     # + debito pagado, - credito cobrado
        close_proceeds = 0.0
        pnl = comm = 0.0
        estimated = False
        strikes, types = [], set()
        buy_fills, sell_fills = [], []
        for leg, ep, tt in legs:
            if not ep["opens"]:
                estimated = True
            for q, f in ep["opens"]:
                sign = 1 if f["action"] == "BUY" else -1
                open_cost += sign * q * float(f["avg_fill_price"]) * 100
            for q, f in ep["closes"]:
                sign = 1 if f["action"] == "SELL" else -1
                close_proceeds += sign * q * float(f["avg_fill_price"]) * 100
            pnl += tt["pnl"]
            comm += tt["commissions"]
            strikes.append(leg[3])
            types.add(leg[2])
            for q, f in ep["opens"] + ep["closes"]:
                row = {"date": f["date"], "qty": q, "price": f["avg_fill_price"]}
                (buy_fills if f["action"] == "BUY" else sell_fills).append(row)

        if estimated or open_cost == 0:
            # apertura fuera de la ventana importada: se deduce del P&L
            open_cost = close_proceeds - pnl
            estimated = True

        entry_date = anchor
        exit_date = max(tt["close_date"] for _, _, tt in legs)
        per = 100.0 * contracts if contracts else 100.0
        invested = abs(open_cost) or (abs(pnl) + comm) or 1.0
        pnl_pct = pnl / invested * 100

        strikes_str = "/".join(f"${s:g}" for s in sorted(set(strikes)))
        type_label = "SPREAD" if len(legs) > 1 else "OPT"
        detail = f"{'/'.join(sorted(types))} {strikes_str} exp {expiry}"

        completed_trades.append({
            "id": f"{root}_{type_label}_{entry_date}_{expiry}",
            "symbol": root, "type": type_label, "option_detail": detail,
            "direction": "CREDITO" if open_cost < 0 else "DEBITO",
            "entry_date": entry_date, "exit_date": exit_date,
            "entry_price": round(open_cost / per, 2),
            "exit_price": round(close_proceeds / per, 2),
            "quantity": contracts, "invested": round(invested, 2),
            "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2),
            "duration_days": _duration(entry_date, exit_date),
            "commissions": round(comm, 2),
            "result": _result(pnl),
            "estimated_entry": estimated,
            "partial_exit": False,
            "buy_fills": sorted(buy_fills, key=lambda r: r["date"]),
            "sell_fills": sorted(sell_fills, key=lambda r: r["date"]),
        })
    # Sort by exit_date descending (most recent first)
    completed_trades.sort(key=lambda x: x["exit_date"], reverse=True)

    # Summary
    wins = [t for t in completed_trades if t["result"] == "WIN"]
    losses = [t for t in completed_trades if t["result"] == "LOSS"]
    breakeven = [t for t in completed_trades if t["result"] == "BE"]

    def _weighted_return(subset):
        """Retorno sobre el capital realmente puesto (Sum P&L / Sum invertido).

        El promedio simple de pnl_pct no sirve como titular: una opcion que
        expira sin valor pesa -100% igual que una accion de $80k que hace
        +10%, y el panel mostraba "-40.5%" al lado de un P&L de +$184k.
        """
        # Numerador y denominador sobre EL MISMO subconjunto: sumar el P&L de
        # todos pero el capital solo de los que tienen invested>0 mezclaba
        # trades sin base de capital (posible en el path `estimated`) en el
        # numerador y no en el divisor.
        con_capital = [t for t in subset if t["invested"] > 0]
        cap = sum(t["invested"] for t in con_capital)
        if cap <= 0:
            return 0.0
        return round(sum(t["pnl"] for t in con_capital) / cap * 100, 2)
    total_pnl = sum(t["pnl"] for t in completed_trades)
    best = max(completed_trades, key=lambda x: x["pnl"]) if completed_trades else None
    worst = min(completed_trades, key=lambda x: x["pnl"]) if completed_trades else None
    durations = [t["duration_days"] for t in completed_trades if t["duration_days"] > 0]

    def _class_summary(subset):
        if not subset:
            return None
        sw = [t for t in subset if t["result"] == "WIN"]
        # Los BE van aparte: contarlos como LOSS y dejarlos en el denominador
        # daba dos win rates distintos del mismo set (el general sí los excluye)
        sl = [t for t in subset if t["result"] == "LOSS"]
        sd = [t["duration_days"] for t in subset if t["duration_days"] > 0]
        sp = sum(t["pnl"] for t in subset)
        sb = max(subset, key=lambda x: x["pnl"])
        sw2 = min(subset, key=lambda x: x["pnl"])
        decided = len(sw) + len(sl)
        return {
            "total_trades": len(subset),
            "wins": len(sw),
            "losses": len(sl),
            "win_rate": round(len(sw) / decided * 100, 1) if decided else 0.0,
            "breakeven": sum(1 for t in subset if t["result"] == "BE"),
            "total_pnl": round(sp, 2),
            "best_trade": {"symbol": sb["symbol"], "pnl": sb["pnl"], "pnl_pct": sb["pnl_pct"]},
            "worst_trade": {"symbol": sw2["symbol"], "pnl": sw2["pnl"], "pnl_pct": sw2["pnl_pct"]},
            "avg_duration_days": round(sum(sd) / len(sd), 0) if sd else 0,
            "avg_return_pct": round(sum(t["pnl_pct"] for t in subset) / len(subset), 2),
            "weighted_return_pct": _weighted_return(subset),
            "total_commissions": round(sum(t["commissions"] for t in subset), 2),
        }

    stk_list = [t for t in completed_trades if t["type"] == "STK"]
    etf_list = [t for t in completed_trades if t["type"] == "ETF"]
    opt_list = [t for t in completed_trades if t["type"] in ("OPT", "SPREAD")]

    summary = {
        "total_trades": len(completed_trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(breakeven),
        "win_rate": round(len(wins) / (len(wins) + len(losses)) * 100, 1) if (wins or losses) else 0,
        "total_pnl": round(total_pnl, 2),
        "best_trade": {"symbol": best["symbol"], "pnl": best["pnl"], "pnl_pct": best["pnl_pct"]} if best else None,
        "worst_trade": {"symbol": worst["symbol"], "pnl": worst["pnl"], "pnl_pct": worst["pnl_pct"]} if worst else None,
        "avg_duration_days": round(sum(durations) / len(durations), 0) if durations else 0,
        "avg_return_pct": round(sum(t["pnl_pct"] for t in completed_trades) / len(completed_trades), 2) if completed_trades else 0,
        "weighted_return_pct": _weighted_return(completed_trades),
        "total_commissions": round(sum(t["commissions"] for t in completed_trades), 2),
        "stocks_count": len(stk_list),
        "etfs_count": len(etf_list),
        "options_count": len(opt_list),
        "by_class": {
            "STK": _class_summary(stk_list),
            "ETF": _class_summary(etf_list),
            "OPT": _class_summary(opt_list),
        },
    }

    open_positions.sort(key=lambda p: p["since"] or "")
    return {"trades": completed_trades, "summary": summary,
            "open_positions": open_positions}


def _fetch_trade_chart_data(symbol, entry_date, exit_date):
    """Fetch OHLC + indicators for a trade's time period via yfinance."""
    from datetime import datetime as dt, timedelta

    try:
        d1 = dt.strptime(entry_date, "%Y-%m-%d") - timedelta(days=60)
        d2 = dt.strptime(exit_date, "%Y-%m-%d") + timedelta(days=30)
        today = dt.now()
        if d2 > today:
            d2 = today
    except ValueError:
        return None

    try:
        ticker = yf.Ticker(symbol)
        df = ticker.history(start=d1.strftime("%Y-%m-%d"), end=d2.strftime("%Y-%m-%d"), interval="1d")
        if df is None or len(df) < 20:
            return None

        df = df.reset_index()
        df.columns = [c.lower() for c in df.columns]
        if "date" not in df.columns and "datetime" in df.columns:
            df["date"] = df["datetime"]
        df["date"] = df["date"].dt.strftime("%Y-%m-%d")

        # yfinance puede incluir la barra parcial del dia en curso con NaN:
        # un solo OHLC nulo rompe la serie de velas en Lightweight Charts
        # (panel vacio, eje sin ticks). Fuera antes de calcular indicadores.
        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        if len(df) < 20:
            return None

        # Calculate indicators
        ind = indicators.calculate_all(df)

        # Build OHLC for lightweight charts
        ohlc = []
        for _, row in df.iterrows():
            ohlc.append({
                "time": str(row["date"]),
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
            })

        dates = df["date"].tolist()

        # MACD, RSI, Koncorde
        macd_df = ind["macd"]
        rsi_df = ind["rsi"]
        konc_df = ind["koncorde"]

        def _clean_list(vals, decimals=2):
            out = []
            for x in vals:
                v = float(x)
                out.append(round(v, decimals) if not (math.isnan(v) or math.isinf(v)) else 0)
            return out

        chart = {
            "ohlc": ohlc,
            "dates": dates,
            "macd": {
                "macd": _clean_list(macd_df["macd"].tolist()),
                "signal": _clean_list(macd_df["signal"].tolist()),
                "hist": _clean_list(macd_df["hist"].tolist()),
            },
            "rsi": _clean_list(rsi_df["rsi"].tolist(), 1),
            "koncorde": {
                "verde": _clean_list(konc_df["verde"].tolist(), 1),
                "marron": _clean_list(konc_df["marron"].tolist(), 1),
                "azul": _clean_list(konc_df["azul"].tolist(), 1),
                "media": _clean_list(konc_df["media"].tolist(), 1),
            },
        }

        # Moving averages
        close = df["close"]
        mas = {}
        for p in [20, 50]:
            if len(close) >= p:
                ma_series = indicators.sma(close, p)
                mas[f"sma{p}"] = [round(float(x), 2) for x in ma_series.tolist()]
        chart["mas"] = mas

        # Indicator values at entry/exit
        ind_at_entry = _get_indicator_values_at_date(ind, entry_date, dates)
        ind_at_exit = _get_indicator_values_at_date(ind, exit_date, dates)

        chart["indicators_at_entry"] = ind_at_entry
        chart["indicators_at_exit"] = ind_at_exit

        # SPY context
        try:
            spy = yf.Ticker("SPY")
            spy_df = spy.history(start=d1.strftime("%Y-%m-%d"), end=d2.strftime("%Y-%m-%d"), interval="1d")
            if spy_df is not None and len(spy_df) >= 2:
                spy_start = float(spy_df["Close"].iloc[0])
                spy_entry_idx = None
                spy_exit_idx = None
                spy_dates = spy_df.index.strftime("%Y-%m-%d").tolist()
                for i, sd in enumerate(spy_dates):
                    if sd <= entry_date:
                        spy_entry_idx = i
                    if sd <= exit_date:
                        spy_exit_idx = i
                spy_at_entry = float(spy_df["Close"].iloc[spy_entry_idx]) if spy_entry_idx is not None else spy_start
                spy_at_exit = float(spy_df["Close"].iloc[spy_exit_idx]) if spy_exit_idx is not None else float(spy_df["Close"].iloc[-1])
                spy_change = (spy_at_exit - spy_at_entry) / spy_at_entry * 100
                if spy_change > 3:
                    chart["market_context"] = f"Mercado alcista durante el trade (S&P500 +{spy_change:.1f}%)."
                elif spy_change < -3:
                    chart["market_context"] = f"Mercado bajista durante el trade (S&P500 {spy_change:.1f}%)."
                else:
                    chart["market_context"] = f"Mercado lateral durante el trade (S&P500 {spy_change:+.1f}%)."
        except Exception:
            chart["market_context"] = ""

        return chart
    except Exception as e:
        print(f"  [TradesHistory] Error fetching chart for {symbol}: {e}")
        return None


_calibration_cache = {"data": None, "ts": 0}
_CALIBRATION_TTL = 3600         # 1h
_CALIBRATION_MAX_SYMBOLS = 20   # acota latencia del fetch 5Y por yfinance


def build_calibration_report():
    """Colecta 5Y de historia para el universo (watchlist + escaneados) y mide
    la calibracion del modelo: win-rate y retorno realizados por fuerza de señal."""
    import calibration as _calib

    syms = list(dict.fromkeys(list(getattr(config, "WATCHLIST", [])) +
                              list(analysis_cache.keys())))[:_CALIBRATION_MAX_SYMBOLS]
    ohlc_by_symbol = {}
    for s in syms:
        df = _fetch_historical_yf(s, "5 Y")
        if df is not None and len(df) > 300:
            ohlc_by_symbol[s] = df

    if not ohlc_by_symbol:
        return {"error": "Sin datos historicos suficientes para calibrar", "overall": {"n": 0}}

    report = _calib.calibrate_universe(ohlc_by_symbol)
    report["symbols_requested"] = len(syms)
    # Validacion de figuras tecnicas: hit-rate real vs baseline aleatorio por
    # tipo (la evidencia que gobierna patterns._EDGE)
    try:
        import patterns as _pat
        report["patterns"] = _pat.validate_universe(ohlc_by_symbol)
        report["patterns_policy"] = {
            "edge_min_target": _pat._EDGE_MIN_TARGET,
            "edge_min_show": _pat._EDGE_MIN_SHOW,
            "edge_table": _pat._EDGE,
        }
    except Exception as e:
        report["patterns_error"] = str(e)
    return report



# ══════════════════════════════════════════════════════════════
#  MARKET PULSE (mini monitor de sentimiento en el header)
# ══════════════════════════════════════════════════════════════

_pulse_cache = {"ts": 0.0, "base": None}
_PULSE_TICKERS = [("SPY", "SPY"), ("QQQ", "QQQ"), ("IWM", "IWM"), ("^VIX", "VIX"), ("BTC-USD", "BTC")]


def _pulse_base(cache_secs=300):
    """Cotizaciones (indices + VIX + BTC) y score tecnico del SPY via yfinance.

    Cache global (el pulso de mercado es igual para todos los usuarios)."""
    now = time.time()
    if _pulse_cache["base"] and now - _pulse_cache["ts"] < cache_secs:
        return _pulse_cache["base"]
    import yfinance as yf
    quotes, vix, sma_score = [], None, None
    for tk, name in _PULSE_TICKERS:
        try:
            t = yf.Ticker(tk)
            fi = t.fast_info
            last = float(fi.last_price)
            prev = float(fi.previous_close)
            pct = (last / prev - 1.0) * 100.0 if prev else 0.0
            q = {"name": name, "last": round(last, 2), "pct": round(pct, 2)}
            if name == "VIX":
                vix = last
                q["label"] = ("calma" if last < 15 else "normal" if last < 20
                              else "nervioso" if last < 30 else "panico")
            quotes.append(q)
            if name == "SPY":
                h = t.history(period="1y", interval="1d")
                if h is not None and len(h) > 200:
                    close = h["Close"]
                    px = float(close.iloc[-1])
                    above200 = px > float(close.rolling(200).mean().iloc[-1])
                    above50 = px > float(close.rolling(50).mean().iloc[-1])
                    sma_score = 50 + (25 if above200 else -25) + (15 if above50 else -15)
        except Exception as e:
            print(f"  [pulse] {tk}: {e}")
    base = {"quotes": quotes, "vix": vix, "sma_score": sma_score}
    if quotes:
        _pulse_cache["base"] = base
        _pulse_cache["ts"] = now
    return base


def _breadth_from_results(*result_dicts):
    """% de simbolos analizados con sesgo alcista. None si la muestra es chica."""
    bull = bear = 0
    for results in result_dicts:
        for r in (results or {}).values():
            if not isinstance(r, dict):
                continue
            label = r.get("signal_label") or ""
            if not label or label.upper() == "NEUTRAL":
                continue
            # TRAMPA DE SUBCADENAS, reintroducida aca y medida: "SOBRECOMPRA"
            # contiene "COMPRA" (y es BAJISTA) y "SOBREVENTA" contiene "VENTA"
            # (y es ALCISTA). Contarlas por substring daba vuelta el gauge
            # justo en los extremos: en un selloff medio universo queda en
            # SOBREVENTA y la amplitud marcaba panico maximo al reves.
            if _label_is_bearish(label):
                bear += 1
            else:
                bull += 1
    total = bull + bear
    if total < 5:
        return None
    return round(bull * 100.0 / total)


def _pulse_sentiment(base, breadth):
    """Composite 0-100 (miedo -> codicia): VIX + dia del SPY + tendencia SPY + amplitud."""
    comp = []
    if base.get("vix") is not None:
        comp.append(max(5.0, min(95.0, 90.0 - (base["vix"] - 12.0) * 3.5)))
    spy = next((q for q in base.get("quotes", []) if q["name"] == "SPY"), None)
    if spy:
        comp.append(max(5.0, min(95.0, 50.0 + spy["pct"] * 12.0)))
    if base.get("sma_score") is not None:
        comp.append(float(base["sma_score"]))
    if breadth is not None:
        comp.append(float(breadth))
    if not comp:
        return None, ""
    score = round(sum(comp) / len(comp))
    label = ("Codicia" if score >= 65 else "Optimista" if score >= 55 else
             "Neutral" if score >= 45 else "Cauteloso" if score >= 35 else "Miedo")
    return score, label


@flask_app.route("/api/market-pulse")
def api_market_pulse():
    base = _pulse_base()
    with update_lock:
        stocks = dict(analysis_cache)
    with etf_update_lock:
        etfs = dict(etf_analysis_cache)
    breadth = _breadth_from_results(stocks, etfs)
    score, label = _pulse_sentiment(base, breadth)
    return Response(json.dumps({
        "quotes": base.get("quotes", []),
        "sentiment": score, "sentiment_label": label, "breadth": breadth,
    }), mimetype="application/json")


@flask_app.route("/api/calibration")
def api_calibration():
    """Diagrama de calibracion: contrasta la fuerza de señal predicha contra el
    win-rate y retorno realmente observados en 5 años de historia del universo."""
    if _calibration_cache["data"] and time.time() - _calibration_cache["ts"] < _CALIBRATION_TTL:
        return Response(to_json(_calibration_cache["data"]), mimetype="application/json")
    try:
        result = build_calibration_report()
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response(to_json({"error": f"Error de calibracion: {e}", "overall": {"n": 0}}),
                        mimetype="application/json", status=500)
    _calibration_cache["data"] = result
    _calibration_cache["ts"] = time.time()
    return Response(to_json(result), mimetype="application/json")


@flask_app.route("/api/trades-history")
def api_trades_history():
    """Returns all completed trades with summary stats."""
    with trades_history_lock:
        if trades_history_cache["data"] and time.time() - trades_history_cache["ts"] < TRADES_HISTORY_TTL:
            return Response(to_json(trades_history_cache["data"]), mimetype="application/json")

    result = build_trades_history()
    import os as _os
    result["flex_configured"] = bool(config.FLEX_TOKEN and config.FLEX_QUERY_ID)
    trades_file = _os.path.join(_os.path.dirname(__file__), "trades_imported.json")
    if _os.path.exists(trades_file):
        # OJO: la marca que importa aca es cuando se BAJARON los fills, no
        # cuando se recalculo la lista. El cache se rearma cada hora, asi que
        # mostrar esa otra fecha diria "hace 2 min" sobre operaciones de hace
        # un mes — un numero fresco describiendo un dato viejo.
        _mt = _os.path.getmtime(trades_file)
        result["flex_last_update"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(_mt))
        result["flex_last_update_ts"] = _mt

    with trades_history_lock:
        trades_history_cache["data"] = result
        trades_history_cache["ts"] = time.time()

    return Response(to_json(result), mimetype="application/json")


def _fill_grupos(fills):
    """Agrupa fills por ORDEN, que es la unidad de verdad: cada descarga de IB
    trae el set COMPLETO de fills de las ordenes que caen en su ventana.

    Los fills sin `order_id` se indexan por contenido MAS su numero de
    aparicion dentro de esta misma fuente: asi dos fills realmente identicos
    (misma orden, fecha, cantidad y precio) sobreviven los dos dentro de una
    fuente, y siguen deduplicandose contra otra fuente que traiga los mismos.
    """
    g = {}
    vistos = {}
    for t in (fills or []):
        oid = t.get("order_id") or t.get("perm_id")
        if oid:
            k = ("oid", oid)
        else:
            c = (t.get("symbol"), t.get("date"), t.get("action"),
                 t.get("filled_qty"), t.get("avg_fill_price"))
            vistos[c] = vistos.get(c, 0) + 1
            k = ("c", c, vistos[c])
        g.setdefault(k, []).append(t)
    return g


def merge_fills(*fuentes):
    """Une listas de fills sin perder ninguno y sin duplicar. Gana la PRIMERA
    fuente que tenga la orden (pasar primero la mas confiable/reciente).

    DOS BUGS REALES QUE ESTO CIERRA (2026-11, medidos sobre el archivo del
    usuario: 419 fills, $163.476,62 de P&L realizado):
    1. **El refresh de Flex SOBRESCRIBIA el archivo entero** con lo que
       devolviera la query. La Flex Query es una ventana movil de 365 dias, asi
       que un click en "Actualizar desde IB" borraba **55 fills** (4 meses) de
       historia anterior a esa ventana. Y no es solo "ver menos trades": el
       emparejado es por EPISODIO (flat->flat) y la ventana importada casi
       nunca arranca en flat, asi que perder los fills mas viejos cambia que
       fill ABRE y cual CIERRA — el P&L de las posiciones que cruzan el borde
       se reporta mal.
    2. **El cloud deduplicaba por `order_id` SOLO**, y una orden tiene varios
       fills (AMD: 5 + 245 acciones con el mismo order_id). Resultado medido
       sobre esos mismos datos: se descartaban **200 de 419 fills**, el 35% de
       la cantidad operada y **$39.259,81 de P&L realizado** — un total que se
       ve perfectamente bien y esta 24% abajo.
    """
    out = {}
    for f in fuentes:
        for k, v in _fill_grupos(f).items():
            out.setdefault(k, v)
    fills = [t for v in out.values() for t in v]
    fills.sort(key=lambda t: (str(t.get("date") or ""), str(t.get("order_id") or "")))
    return fills


@flask_app.route("/api/trades-history/refresh", methods=["POST"])
def api_trades_refresh():
    """Fetch latest trades from IB Flex Web Service and update trades_imported.json."""
    if not config.FLEX_TOKEN or not config.FLEX_QUERY_ID:
        return Response(to_json({"error": "FLEX_TOKEN y FLEX_QUERY_ID no configurados en config.py"}),
                        mimetype="application/json")
    try:
        from cloud.flex import fetch_flex_trades, FlexError
    except ImportError:
        return Response(to_json({"error": "Modulo cloud/flex.py no encontrado"}),
                        mimetype="application/json")
    try:
        new_trades = fetch_flex_trades(config.FLEX_TOKEN, config.FLEX_QUERY_ID)
    except FlexError as e:
        return Response(to_json({"error": str(e)}), mimetype="application/json")
    except Exception as e:
        return Response(to_json({"error": f"Error de conexion: {e}"}), mimetype="application/json")

    import os as _os
    trades_file = _os.path.join(_os.path.dirname(__file__), "trades_imported.json")
    # FUSIONAR, no pisar: la Flex Query es una ventana movil (365 dias), asi
    # que sobrescribir borra la historia anterior a esa ventana. Ver merge_fills.
    previos = []
    if _os.path.exists(trades_file):
        try:
            with open(trades_file) as f:
                previos = json.load(f).get("trades", [])
        except Exception as e:
            print(f"  [TRADES] no se pudo leer el archivo previo: {e}")
    fusion = merge_fills(new_trades, previos)
    if previos and len(fusion) < len(previos):
        return Response(to_json({"error": "La fusion perderia fills; no se escribio nada."}),
                        mimetype="application/json")
    with open(trades_file, "w") as f:
        json.dump({"trades": fusion}, f, indent=2)

    with trades_history_lock:
        trades_history_cache["data"] = None
        trades_history_cache["ts"] = 0

    return Response(to_json({"ok": True, "trades_count": len(fusion),
                             "nuevos": len(fusion) - len(previos)}),
                    mimetype="application/json")


@flask_app.route("/api/trades-history/chart/<trade_id>")
def api_trade_chart(trade_id):
    """Fetch chart data for a specific trade on demand."""
    from flask import request as flask_req

    symbol = flask_req.args.get("symbol", "")
    entry_date = flask_req.args.get("entry", "")
    exit_date = flask_req.args.get("exit", "")

    if not symbol or not entry_date or not exit_date:
        return Response(to_json({"error": "Faltan parametros"}), status=400, mimetype="application/json")

    chart = _fetch_trade_chart_data(symbol.upper(), entry_date, exit_date)
    if chart is None:
        return Response(to_json({"error": f"No se pudieron obtener datos para {symbol}"}),
                        status=404, mimetype="application/json")

    # Generate thesis
    ind_entry = chart.get("indicators_at_entry")
    ind_exit = chart.get("indicators_at_exit")
    entry_thesis, exit_thesis = _generate_trade_thesis(
        symbol, entry_date, exit_date, ind_entry, ind_exit,
        flask_req.args.get("dir", "LONG"))
    chart["entry_thesis"] = entry_thesis
    chart["exit_thesis"] = exit_thesis

    return Response(to_json(chart), mimetype="application/json")


# ══════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════

def main():
    global ib_app, stock_list, etf_list

    print("VISTA WEB - TOP 100 VOLUMEN - MACD + RSI + KONCORDE")
    print(f"Conectando a TWS ({config.IB_HOST}:{config.IB_PORT})...\n")

    # 1. Get top volume stocks via scanner
    print(f"Escaneando top {config.SCAN_COUNT} acciones por volumen...")
    stocks = get_top_volume_stocks()
    if not stocks:
        from scanner import get_fallback_stocks
        stocks = get_fallback_stocks()[:config.SCAN_COUNT]
        print("  Scanner vacio y sin cache — usando lista fallback.")

    stock_list = [s["symbol"] for s in stocks] if stocks else []

    # 1b. Get top volume ETFs
    print(f"Escaneando top {config.SCAN_COUNT} ETFs por volumen...")
    etfs = get_top_volume_etfs()
    etf_list = [s["symbol"] for s in etfs] if etfs else []

    # Universos DISJUNTOS: un ETF vive en el escaner de ETFs, nunca en el de
    # acciones. Para IB un ETF es secType "STK", asi que el scanner de acciones
    # (instrument="STK") los devuelve mezclados; scanner._strip_etfs ya los saca
    # del top-volumen, y esto cubre lo que quede (cache viejo, lista fallback).
    # Sin esto el mismo simbolo se analiza en los DOS loops, en momentos
    # distintos, y cada tab muestra un score distinto para el mismo activo.
    if etf_list and stock_list:
        _etf_set = set(etf_list)
        dup = [s for s in stock_list if s in _etf_set]
        if dup:
            stock_list = [s for s in stock_list if s not in _etf_set]
            print(f"  {len(dup)} ETFs fuera del universo de acciones: {', '.join(dup)}")

    if etf_list:
        print(f"Obtenidos {len(etf_list)} ETFs: {', '.join(etf_list[:10])}...\n")

    ib_app = None

    if stock_list or etf_list:
        all_count = len(stock_list) + len(etf_list)
        print(f"Obtenidas {len(stock_list)} acciones + {len(etf_list)} ETFs = {all_count} simbolos\n")

        # 2. Connect IB for historical data + market data.
        # connect() es bloqueante (lee el handshake de forma sincrona): si TWS esta
        # colgada se cuelga para siempre, asi que va DENTRO del thread y aca solo
        # esperamos el connected_event con timeout.
        ib_app = VistaIB()

        def _ib_connect_and_run(app=ib_app):
            try:
                app.connect(config.IB_HOST, config.IB_PORT, config.VISTA_CLIENT_ID)
                app.run()
            except Exception as e:
                print(f"  Conexion IB termino: {e}")

        ib_thread = threading.Thread(target=_ib_connect_and_run, daemon=True)
        ib_thread.start()

        if not ib_app.connected_event.wait(timeout=10):
            print("ERROR: No se pudo conectar a TWS. Dashboard arranca con datos de yfinance.")
            ib_app = None
        else:
            print("Conectado a TWS!\n")
            # 4 = delayed-frozen: fuera de horario IB entrega el ultimo precio
            # del cierre en vez de no mandar ticks (3 = delayed queda mudo off-hours)
            ib_app.reqMarketDataType(4)
            time.sleep(0.5)

            # Subscribe stock market data (reqId 5000+)
            print(f"Suscribiendo market data para {len(stock_list)} acciones...")
            for i, symbol in enumerate(stock_list):
                ib_app.reqMktData(5000 + i, make_contract(symbol), "", False, False, [])
                time.sleep(0.2)

            # Subscribe ETF market data (reqId 7000+)
            print(f"Suscribiendo market data para {len(etf_list)} ETFs...")
            for i, symbol in enumerate(etf_list):
                ib_app.reqMktData(7000 + i, make_contract(symbol), "", False, False, [])
                time.sleep(0.2)

    else:
        print("Iniciando dashboard sin conexion a TWS (solo trades importados)...\n")

    # Los loops de análisis corren siempre: con TWS usan sus historicos,
    # sin TWS (o con TWS colgada) caen a yfinance via fetch_historical().
    if stock_list:
        analysis_thread = threading.Thread(target=analysis_loop, daemon=True)
        analysis_thread.start()
    if etf_list:
        etf_thread = threading.Thread(target=etf_analysis_loop, daemon=True)
        etf_thread.start()

    # Enriquecimiento del escaner (beta/RS/RVOL + analistas/insiders/short):
    # threads propios, universo = acciones + ETFs escaneados.
    import os
    enrichment.start_background(
        lambda: list(stock_list) + list(etf_list),
        persist_path=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "enrichment_cache.json"),
    )
    # EPS para el panel de P/E. Solo ACCIONES: un ETF no reporta EPS, y pedirlo
    # seria gastar 113 requests por nada.
    valuation.start_background(
        lambda: list(stock_list),
        persist_path=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  valuation.CACHE_FILE),
    )

    port = int(os.environ.get("PORT", 5050))
    print(f"\nDashboard en: http://localhost:{port}")
    print("Ctrl+C para detener\n")

    try:
        flask_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nDeteniendo...")
        if ib_app:
            for i in range(len(stock_list)):
                ib_app.cancelMktData(5000 + i)
            for i in range(len(etf_list)):
                ib_app.cancelMktData(7000 + i)
            ib_app.disconnect()
        print("Desconectado.")


if __name__ == "__main__":
    main()
