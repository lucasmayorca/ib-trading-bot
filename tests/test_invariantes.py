"""Los invariantes que ya costaron debugging, ejecutables.

Vivian como prosa en CLAUDE.md ("chequeos que conviene correr"), asi que nadie
los corria: USO estuvo rankeando #1 con una foto del 2026-09-11 durante dias.
Correr con:  ./venv/bin/python -m pytest tests/ -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import vista_web as vw


# ── helpers ──────────────────────────────────────────────────────────

def mk_analysis(as_of, price=100.0, label="VENTA FUERTE", signal="SELL",
                strength=4.3, n=300):
    """Analisis sintetico con la forma que produce analyze_symbol."""
    ohlc = [{"time": f"2026-01-{(i % 28) + 1:02d}", "open": price,
             "high": price * 1.01, "low": price * 0.99, "close": price}
            for i in range(n)]
    ohlc[-1]["time"] = as_of
    return {
        "signal": signal, "signal_label": label, "strength": strength,
        "conditions_met": 3, "price": price, "as_of": as_of,
        "backtest": {"confidence": 61, "sell_win_rate": .44,
                     "sell_expectancy": 2.5, "sell_profit_factor": 1.8,
                     "sell_count": 10, "sell_avg_win": 8.0, "sell_avg_loss": -3.0},
        "chart": {"ohlc": ohlc, "mas": {"sma200_val": 70.0}},
    }


# ── 1. Snapshots congelados fuera del ranking ────────────────────────

def test_foto_vieja_no_rankea():
    """Caso USO: analisis del 11-09 compitiendo contra los del 18-09."""
    cache = {"USO": mk_analysis("2026-09-11"),
             "SPY": mk_analysis("2026-09-18"),
             "QQQ": mk_analysis("2026-09-18")}
    cutoff = vw._stale_as_of_cutoff(cache)
    assert vw._is_stale_analysis(cache["USO"], cutoff)
    assert not vw._is_stale_analysis(cache["SPY"], cutoff)


def test_tolerancia_absorbe_la_pasada_que_cruza_el_cierre():
    """Una pasada que cruza las 16:00 ET deja medio universo con el cierre de
    ayer: un corte estricto vaciaria el Top. La tolerancia NO puede ser 0."""
    cache = {"A": mk_analysis("2026-09-18"), "B": mk_analysis("2026-09-17"),
             "C": mk_analysis("2026-09-16")}   # viernes previo
    cutoff = vw._stale_as_of_cutoff(cache)
    assert not any(vw._is_stale_analysis(cache[s], cutoff) for s in ("B", "C"))


def test_sin_fechas_no_filtra_nada():
    """Un cache sin fechas (formato viejo) no debe quedar vacio."""
    d = mk_analysis("2026-09-11")
    d.pop("as_of")
    d["chart"]["ohlc"] = []
    cache = {"A": d}
    assert vw._stale_as_of_cutoff(cache) == ""
    assert not vw._is_stale_analysis(d, "")


# ── 2. Tabla y ranking sobre el MISMO universo ───────────────────────

def test_universe_items_descarta_huerfanos():
    """Un simbolo en el cache pero fuera del universo no se sirve."""
    cache = {"SPY": mk_analysis("2026-09-18"), "USO": mk_analysis("2026-09-18")}
    vistos = [s for s, d, _ in vw.universe_items(cache, ["SPY"]) if d]
    assert vistos == ["SPY"]


def test_universe_items_reporta_la_fecha_de_la_foto_vieja():
    """No basta con filtrar: hay que poder DECIR de cuando es el dato."""
    cache = {"SPY": mk_analysis("2026-09-18"), "USO": mk_analysis("2026-09-01")}
    stale = {s: st for s, d, st in vw.universe_items(cache, ["SPY", "USO"]) if st}
    assert stale == {"USO": "2026-09-01"}


def test_universe_items_ignora_los_aun_no_analizados():
    """Un simbolo del universo sin entrada en el cache no ocupa fila (si no,
    el header de la tabla aparece sobre el spinner al arrancar)."""
    cache = {"SPY": mk_analysis("2026-09-18")}
    assert [s for s, _, _ in vw.universe_items(cache, ["SPY", "NVDA"])] == ["SPY"]


def test_audit_detecta_huerfano_y_foto_vieja():
    cache = {"SPY": mk_analysis("2026-09-18"), "USO": mk_analysis("2026-09-11")}
    problemas = vw.audit_universe(cache, ["SPY"])
    assert len(problemas) == 2                       # huerfano + fecha vencida
    assert "USO" in problemas[0] and "USO" in problemas[1]
    assert vw.audit_universe({"SPY": mk_analysis("2026-09-18")}, ["SPY"]) == []


def test_audit_no_grita_por_la_pasada_que_cruza_el_cierre():
    """Una alarma que suena todos los dias a las 16:00 ET es una alarma que
    nadie mira: el corte de la auditoria es el mismo que el del ranking."""
    cache = {"A": mk_analysis("2026-09-18"), "B": mk_analysis("2026-09-17")}
    assert vw.audit_universe(cache, ["A", "B"]) == []


# ── 3. Direccion del label (trampa de subcadenas) ────────────────────

def test_sobreventa_no_es_bajista():
    """'SOBREVENTA' contiene 'VENTA' y 'SOBRECOMPRA' contiene 'COMPRA'."""
    assert not vw._label_is_bearish("ZONA DE SOBREVENTA")
    assert vw._label_is_bearish("ZONA DE SOBRECOMPRA")
    assert vw._label_is_bearish("VENTA FUERTE")
    assert not vw._label_is_bearish("COMPRA INMINENTE")


# ── 4. Trades Historicos: la plata reportada cuadra con IB ───────────

def test_suma_de_pnl_igual_a_realized_pnl():
    """Sum(pnl de los trades construidos) == Sum(realized_pnl del archivo).

    OJO: este test corre sobre el ARCHIVO YA ARMADO, y se saltea si no esta.
    No alcanzo para cazar el dedup roto del cloud (2026-11) porque ese bug
    vivia ANTES, en el armado de los fills (`_merged_trades_file_path`): para
    cuando `build_trades_history` leia, ya faltaban 200 de 419 fills y la suma
    cuadraba igual — contra un archivo mutilado. El camino completo lo cubre
    `test_el_total_del_tab_cuadra_por_el_camino_COMPLETO`, con datos
    sinteticos, que corre siempre.
    """
    import json
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "trades_imported.json")
    if not os.path.exists(path):
        import pytest
        pytest.skip("trades_imported.json no disponible")
    with open(path) as f:
        raw = json.load(f)
    fills = raw.get("trades", raw) if isinstance(raw, dict) else raw
    esperado = sum(float(t.get("realized_pnl") or 0) for t in fills)
    data = vw.build_trades_history()
    obtenido = sum(float(t.get("pnl") or 0) for t in data.get("trades", []))
    assert abs(obtenido - esperado) < 0.01, (
        f"P&L construido {obtenido:.2f} != realized_pnl de IB {esperado:.2f}")


# ── 5. Options Lab: unidades por posicion ────────────────────────────

def test_payoff_en_las_mismas_unidades_que_max_profit():
    """max(payoff_points.pnl) == max_profit — ambos POR POSICION (x100).

    Mezclarlas dibujaba la curva por accion bajo etiquetas por posicion
    ("Max +$305" sobre una curva cuyo maximo es 3.05).
    """
    import options_lab as ol
    S, T, r, sigma, dte = 100.0, 30 / 365, 0.05, 0.30, 30
    for nombre, fn in (("long_call", ol.long_call),
                       ("bull_call_spread", ol.bull_call_spread),
                       ("iron_condor", ol.iron_condor)):
        st = fn(S, T, r, sigma, dte)
        d = st.to_dict() if hasattr(st, "to_dict") else st
        pts = [p["pnl"] for p in d["payoff_points"]]
        assert abs(max(pts) - d["max_profit"]) < 1.0, (
            f"{nombre}: payoff max {max(pts):.2f} vs max_profit {d['max_profit']:.2f}")
        assert abs(min(pts) - d["max_loss"]) < 1.0, (
            f"{nombre}: payoff min {min(pts):.2f} vs max_loss {d['max_loss']:.2f}")


def test_covered_call_lleva_la_pata_de_acciones():
    """Sin las 100 acciones, la covered call muestra perdida ilimitada AL ALZA
    y la protective put rinde su maximo si el subyacente colapsa."""
    import options_lab as ol
    S, T, r, sigma, dte = 100.0, 30 / 365, 0.05, 0.30, 30
    for fn in (ol.covered_call, ol.protective_put):
        st = fn(S, T, r, sigma, dte)
        d = st.to_dict() if hasattr(st, "to_dict") else st
        tiene_acciones = any((l.get("type") or l.get("right") or "").upper()
                             in ("STOCK", "STK", "ACCIONES")
                             for l in d.get("legs", []))
        assert tiene_acciones or d.get("covered"), (
            f"{d.get('name')}: falta la pata de 100 acciones")


# ── 4. Refresco intradia por EPOCA ───────────────────────────────────
# El analisis corria sobre el cierre de AYER toda la jornada (no captaba ruedas
# volatiles); re-evaluarlo en cada ciclo de 5 min lo hacia parpadear. La epoca
# es el punto medio: barra viva, congelada hasta el proximo salto de hora.

from datetime import datetime  # noqa: E402


def test_epoca_avanza_una_vez_por_hora_durante_la_rueda():
    """Dentro de la misma hora la epoca no cambia (no se recalcula nada);
    al cruzar la hora en punto, si."""
    e1 = vw.signal_epoch(datetime(2026, 9, 23, 10, 5), minutes=60)
    e2 = vw.signal_epoch(datetime(2026, 9, 23, 10, 55), minutes=60)
    e3 = vw.signal_epoch(datetime(2026, 9, 23, 11, 0), minutes=60)
    assert e1 == e2 and e1 != e3


def test_fuera_del_horario_una_sola_epoca():
    """Post-cierre, pre-market del dia siguiente y fin de semana comparten la
    epoca de la ultima rueda cerrada: sin datos nuevos no se re-analiza."""
    post = vw.signal_epoch(datetime(2026, 9, 25, 16, 1), minutes=60)   # viernes
    noche = vw.signal_epoch(datetime(2026, 9, 25, 22, 0), minutes=60)
    sabado = vw.signal_epoch(datetime(2026, 9, 26, 12, 0), minutes=60)
    domingo = vw.signal_epoch(datetime(2026, 9, 27, 12, 0), minutes=60)
    lunes_pre = vw.signal_epoch(datetime(2026, 9, 28, 8, 0), minutes=60)
    assert post == noche == sabado == domingo == lunes_pre == "2026-09-25#cierre"


def test_el_cierre_dispara_un_ultimo_analisis():
    """La epoca post-cierre difiere de la ultima intradia: hay exactamente UNA
    pasada mas despues de las 16:00 para tomar el cierre definitivo."""
    ultima_intra = vw.signal_epoch(datetime(2026, 9, 23, 15, 59), minutes=60)
    post = vw.signal_epoch(datetime(2026, 9, 23, 16, 1), minutes=60)
    assert ultima_intra != post


def test_sin_refresco_intradia_no_hay_gate():
    """Con el refresco en 0 la epoca es vacia y NADA se considera fresco: el
    loop vuelve al comportamiento viejo (recalcula en cada pasada)."""
    assert vw.signal_epoch(datetime(2026, 9, 23, 10, 5), minutes=0) == ""
    assert not vw._analysis_is_fresh({"epoch": ""}, "")


def test_analisis_fallido_se_reintenta_enseguida():
    """Un None (analisis que fallo) nunca es fresco: se reintenta en la pasada
    siguiente en vez de quedar congelado una hora."""
    assert not vw._analysis_is_fresh(None, "2026-09-23#010")
    assert vw._analysis_is_fresh({"epoch": "2026-09-23#010"}, "2026-09-23#010")
    assert not vw._analysis_is_fresh({"epoch": "2026-09-23#009"}, "2026-09-23#010")


def test_barra_viva_entra_al_analisis_y_nan_nunca():
    """Con refresco intradia la vela de hoy SE MANTIENE (sin ella el analisis
    miraba el cierre de ayer). Una ultima barra con cierre NaN se descarta
    siempre: yfinance la devuelve antes de la apertura y envenena todo."""
    import pandas as pd
    hoy = datetime(2026, 9, 23, 11, 0)
    df = pd.DataFrame({"date": ["2026-09-22", "2026-09-23"],
                       "open": [10.0, 11.0], "high": [11.0, 12.0],
                       "low": [9.0, 10.0], "close": [10.5, 11.5],
                       "volume": [1e6, 1e6]})
    assert len(vw._drop_partial_bar(df, now_et=hoy)) == 2      # intradia activo
    df_nan = df.copy()
    df_nan.loc[1, "close"] = float("nan")
    assert len(vw._drop_partial_bar(df_nan, now_et=hoy)) == 1


def test_bridge_en_paridad_con_el_local():
    """El bridge es self-contained y duplica signal_epoch: si las dos copias se
    desincronizan, el cloud re-analiza en momentos distintos que el local."""
    import bridge.main as bm
    assert bm.SIGNALS_INTRADAY_REFRESH_MINUTES == vw._intraday_minutes()
    for t in (datetime(2026, 9, 23, 9, 35), datetime(2026, 9, 23, 10, 55),
              datetime(2026, 9, 23, 16, 1), datetime(2026, 9, 26, 12, 0)):
        assert vw.signal_epoch(t) == bm.signal_epoch(t), t


def test_pie_de_pagina_distingue_rueda_en_curso_de_cierre():
    """El pie decia siempre "cierre del X". Con la barra viva hay que decir que
    la señal corre sobre una vela en formacion, y a que hora se refresco."""
    vivo = {"A": dict(mk_analysis("2026-09-23"), live_bar=True,
                      epoch="2026-09-23#011")}
    cerrado = {"A": dict(mk_analysis("2026-09-22"), live_bar=False)}
    assert vw.signals_label(vivo) == "rueda en curso, 11:00 ET"
    assert vw.signals_label(cerrado) == "cierre del 2026-09-22"


# ── 9. El score: shrinkage, contra-tendencia y figuras contradictorias ──

def _score_of(**over):
    """Analisis sintetico alcista con backtest manipulable, y su score."""
    d = mk_analysis("2026-09-18", price=100.0, label="COMPRA FUERTE",
                    signal="BUY", strength=5.1)
    d["chart"]["mas"]["sma200_val"] = 70.0          # con-tendencia por defecto
    d["backtest"] = {"confidence": 0, "buy_win_rate": 0.0,
                     "buy_expectancy": 0.0, "buy_profit_factor": 1.0,
                     "buy_count": 0, "buy_count_trend": 0,
                     "buy_win_rate_trend": None}
    d["backtest"].update(over.pop("backtest", {}))
    d.update(over)
    return vw._score_stock("TEST", d, min_target_pct=0)


def test_sin_muestra_el_shrinkage_va_al_neutral_no_a_cero():
    """Sin historia: expectancy y win rate valen su NEUTRAL (15 + 5), no 0.

    Multiplicar el componente entero por sample_w castigaba al simbolo sin
    historia 20 puntos mas que a uno con edge medido exactamente nulo. "Sin
    evidencia" es la media, no lo peor.
    """
    sin_muestra = _score_of()                       # n=0 -> sample_w=0
    # 25 (conviccion) + 0 (confianza) + 5 (señal activa) + 15 + 5 de neutral
    assert sin_muestra == 50.0
    # Un edge medido EXACTAMENTE nulo con muestra plena da lo mismo...
    nulo = _score_of(backtest={"buy_count": 12, "buy_count_trend": 12,
                               "buy_win_rate": 0.5, "buy_expectancy": 0.0,
                               "buy_profit_factor": 1.0,
                               "buy_win_rate_trend": 0.5})
    assert nulo == sin_muestra
    # ...y un edge medido NEGATIVO tiene que quedar por DEBAJO del desconocido.
    malo = _score_of(backtest={"buy_count": 12, "buy_count_trend": 12,
                               "buy_win_rate": 0.2, "buy_expectancy": -4.0,
                               "buy_profit_factor": 1.0,
                               "buy_win_rate_trend": 0.2})
    assert malo < sin_muestra


def test_muestra_toda_contra_tendencia_no_cobra_la_pena_entera():
    """`win_rate_trend=None` con muestra NO es "no hay evidencia".

    Caso CRWD: 15 ventas historicas, las 15 contra-tendencia. El codigo viejo
    leia el None como el caso benigno y le daba la pena MAS SUAVE (-10) al peor
    escenario. La expectancy que ya sumo puntos se midio EXACTAMENTE en este
    regimen, asi que la pena (un prior sobre lo no observado) se descuenta.
    """
    bt = {"buy_count": 15, "buy_win_rate": 0.47, "buy_expectancy": 2.17,
          "buy_profit_factor": 2.2}
    def _sc(count_trend, wr_trend):
        d = mk_analysis("2026-09-18", price=100.0, label="COMPRA FUERTE",
                        signal="BUY", strength=5.1)
        d["chart"]["mas"]["sma200_val"] = 130.0     # comprar BAJO la SMA200
        d["backtest"] = dict(bt, confidence=0, buy_count_trend=count_trend,
                             buy_win_rate_trend=wr_trend)
        return vw._score_stock("TEST", d, min_target_pct=0)

    toda_contra = _sc(0, None)                      # 15/15 contra-tendencia
    toda_a_favor = _sc(15, 0.6)                     # el edge NO cubre este caso
    assert toda_contra > toda_a_favor
    # Piso del 40%: que el edge se haya medido aca no borra la pena.
    assert toda_contra - toda_a_favor == 6.0        # pena de 4 vs pena de 10


def test_figura_contra_la_tesis_se_dice_ademas_de_penalizarse():
    """El score ya la penalizaba; la narrativa la imprimia en seco."""
    assert "CONTRA la tesis" in vw._fig_frame("alcista", is_bearish=True)
    assert "CONTRA la tesis" in vw._fig_frame("bajista", is_bearish=False)
    assert "a favor" in vw._fig_frame("bajista", is_bearish=True)
    assert "a favor" in vw._fig_frame("alcista", is_bearish=False)
    assert vw._fig_frame(None, is_bearish=True) == ""


def test_el_desglose_suma_exactamente_el_score():
    """El desglose que ve el usuario tiene que SER la formula, no un relato.

    Se llena dentro de `_score_stock`, junto al calculo: reconstruirlo afuera
    se desincroniza con la formula en el primer cambio de pesos y la tarjeta
    pasa a explicar un numero que ya no es el que muestra.
    """
    d = mk_analysis("2026-09-18", price=100.0, label="VENTA FUERTE",
                    signal="SELL", strength=4.3)
    d["chart"]["mas"]["sma200_val"] = 130.0     # con-tendencia: sin penalizacion
    d["backtest"].update(sell_count_trend=10, sell_win_rate_trend=0.6)
    parts = []
    score = vw._score_stock("TEST", d, min_target_pct=0, parts=parts)
    assert parts and parts[-1]["lab"] == "TOTAL"
    assert parts[-1]["pts"] == round(score, 1)
    suma = sum(p["pts"] for p in parts[:-1])
    assert abs(suma - score) < 0.1, f"{suma} != {score}"
    # Cada componente acotado dice su techo, y ninguno lo pasa.
    for p in parts[:-1]:
        if p["max"] is not None:
            assert -0.01 <= p["pts"] <= p["max"] + 0.01, p


def test_inelegible_no_deja_un_desglose_a_medias():
    """Si el simbolo no califica, el desglose no puede quedar trunco: la UI
    mostraria media formula sumando a un total que no existe."""
    d = mk_analysis("2026-09-18", label="NEUTRAL", signal="HOLD")
    parts = []
    assert vw._score_stock("TEST", d, min_target_pct=0, parts=parts) is None
    assert not any(p["lab"] == "TOTAL" for p in parts)


# ── 10. El titular lo decide el BALANCE, no una condicion suelta ─────
#
# Caso real (BAC, 2026-10): RSI 32, MACD recien cruzado al alza con la linea
# en -29.9, y el Koncorde pinchando desde arriba de su media. Esa UNICA
# condicion de venta se llevaba el titular entero: "VIRANDO A VENTA" con el
# RSI por el piso y el momentum girando al alza.

def _ind(hist, hist_prev, macd_line, rsi, rsi_prev, marron, marron_prev,
         media, azul=0.0):
    """Indicadores sinteticos con la forma que consume generate_signal."""
    import pandas as pd
    import signals
    # Suficientes barras para leer el giro (-1-LAG) y el giro previo
    # (-1-2*LAG) de signals.py con cualquier ventana configurada.
    n = 2 * signals.TURN_LAG + 4
    serie = lambda last, prev: [prev] * (n - 1) + [last]
    return {
        "macd": pd.DataFrame({"macd": [macd_line] * n,
                              "signal": [macd_line - hist] * n,
                              "hist": serie(hist, hist_prev)}),
        "rsi": pd.DataFrame({"rsi": serie(rsi, rsi_prev)}),
        "koncorde": pd.DataFrame({"marron": serie(marron, marron_prev),
                                  "media": [media] * n, "verde": [0.0] * n,
                                  "azul": [azul] * n}),
    }


# El caso denunciado y su espejo exacto, para que el arreglo no sea de un lado.
CASO_BAC = dict(hist=1.70, hist_prev=0.88, macd_line=-29.87, rsi=32.0,
                rsi_prev=31.0, marron=31.04, marron_prev=33.0, media=18.13,
                azul=21.52)
CASO_ESPEJO = dict(hist=-1.70, hist_prev=-0.88, macd_line=29.87, rsi=68.0,
                   rsi_prev=69.0, marron=-31.04, marron_prev=-33.0,
                   media=-18.13)


def test_una_condicion_suelta_no_impone_el_titular():
    """RSI 32 + MACD cruzando al alza NO es 'VIRANDO A VENTA' porque el
    Koncorde pinche: dos indicadores de tres leen al alza."""
    import signals
    sig = signals.generate_signal(_ind(**CASO_BAC))
    assert sig["signal_label"] == "VIRANDO A COMPRA", sig["signal_label"]
    assert not vw._label_is_bearish(sig["signal_label"])


def test_el_balance_es_simetrico():
    """Mismo cuadro dado vuelta: si el de arriba es alcista, este es bajista."""
    import signals
    assert signals.generate_signal(_ind(**CASO_ESPEJO))["signal_label"] == \
        "VIRANDO A VENTA"


def test_el_histograma_no_es_la_zona_del_macd():
    """hist > 0 con la LINEA bien bajo cero es un cruce alcista reciente, no
    sobrecompra. Juzgar la zona por el signo del histograma era lo que daba
    vuelta la lectura justo cuando el cruce se completaba."""
    import signals
    bull, bear = signals._trend_balance(
        rsi=None, macd_hist=1.7, macd_line=-29.9, macd_rising=True,
        marron=None, media=None, marron_rising=None)
    assert bull > bear
    bull2, bear2 = signals._trend_balance(
        rsi=None, macd_hist=1.7, macd_line=29.9, macd_rising=True,
        marron=None, media=None, marron_rising=None)
    assert bull2 < bull  # ya arriba: el mismo giro pesa menos


def test_una_tendencia_sana_no_se_etiqueta_virando():
    """Todo subiendo con RSI 58 es una tendencia, no un giro. Sin un piso de
    evidencia el label se infla y 'VIRANDO A COMPRA' deja de querer decir algo."""
    import signals
    sig = signals.generate_signal(_ind(hist=2.0, hist_prev=1.5, macd_line=5.0,
                                       rsi=58.0, rsi_prev=55.0, marron=30.0,
                                       marron_prev=28.0, media=18.0))
    assert sig["signal_label"] == "NEUTRAL", sig["signal_label"]


def test_sobrevendido_sin_giro_sigue_siendo_zona():
    """RSI 25 pero todo todavia cayendo: zona, no giro."""
    import signals
    sig = signals.generate_signal(_ind(hist=-2.0, hist_prev=-1.5, macd_line=-5.0,
                                       rsi=25.0, rsi_prev=28.0, marron=-30.0,
                                       marron_prev=-28.0, media=-18.0))
    assert sig["signal_label"] == "ZONA DE SOBREVENTA", sig["signal_label"]


def test_inminente_sigue_pidiendo_2_de_3_y_zonas_coherentes():
    """El gate que alimenta Top Recomendaciones no se toca."""
    import signals
    buena = signals.generate_signal(_ind(hist=-2.0, hist_prev=-3.0, macd_line=-5.0,
                                         rsi=28.0, rsi_prev=27.0, marron=-30.0,
                                         marron_prev=-28.0, media=-18.0))
    assert buena["signal_label"] == "COMPRA INMINENTE"
    assert buena["conditions_met"] == 2
    # 2/3 de venta pero con el RSI en 32: no hay coherencia de zona
    floja = signals.generate_signal(_ind(hist=2.0, hist_prev=3.0, macd_line=-20.0,
                                         rsi=32.0, rsi_prev=33.0, marron=30.0,
                                         marron_prev=32.0, media=18.0))
    assert floja["signal_label"] == "VIRANDO A VENTA"


def test_el_detalle_mostrado_sigue_al_titular():
    """Las filas MACD/RSI/Koncorde y el x/3 son del lado del titular: mostrar
    'TECHO CONFIRMADO' del lado vendedor debajo de una lectura alcista era la
    mitad visible del bug."""
    import signals
    sig = signals.generate_signal(_ind(**CASO_BAC))
    assert "TECHO CONFIRMADO" not in sig["konc_detail"], sig["konc_detail"]
    assert sig["conditions_met"] == 0  # ninguna condicion de COMPRA cumplida aun


def test_bridge_clasifica_igual_que_el_local():
    """bridge/signals.py es un duplicado deliberado: si se desincronizan, el
    cloud y el local muestran etiquetas distintas del mismo grafico."""
    import signals
    import bridge.signals as bs
    for caso in (CASO_BAC, CASO_ESPEJO,
                 dict(hist=2.0, hist_prev=3.0, macd_line=5.0, rsi=55.0,
                      rsi_prev=58.0, marron=30.0, marron_prev=35.0, media=18.0),
                 dict(hist=2.0, hist_prev=1.5, macd_line=5.0, rsi=58.0,
                      rsi_prev=55.0, marron=30.0, marron_prev=28.0, media=18.0)):
        a = signals.generate_signal(_ind(**caso))
        b = bs.generate_signal(_ind(**caso))
        assert a["signal_label"] == b["signal_label"], caso
        assert a["signal"] == b["signal"] and a["strength"] == b["strength"]


# ──────────────────────────────────────────────────────────────────────────
# 11. VENTANA DEL GIRO (2026-10) — el gatillo compara contra la barra de hace
#     SIGNAL_TURN_LAG ruedas, no contra la anterior.
#
# Con lag=1 las dos condiciones de giro eran un volado: medido sobre 217
# simbolos x 10 años, el marron del Koncorde cambiaba de "subiendo" a "bajando"
# el 43% de los dias y el histograma el 28%. Consecuencias: el Top de
# recomendaciones se renovaba entero cada dia (1.15 de 5 simbolos en comun con
# el dia anterior, el 70% de las rachas de elegibilidad duraba 1 solo dia) y el
# gatillo de COMPRA tenia expectancy NEGATIVA (-0.172%/trade, PF 0.92). Con
# lag=3: +0.621%/trade, PF 1.32, t=3.80, positivo en las dos mitades de la
# decada. El riesgo ahora es que una de las CUATRO copias se quede atras.
# ──────────────────────────────────────────────────────────────────────────

def test_las_cuatro_copias_usan_la_misma_ventana_de_giro():
    """config, signals, el backtest y los dos duplicados del bridge tienen que
    medir el MISMO gatillo. Si el backtest usa otra ventana, sus estadisticas
    describen una estrategia que nadie opera; si el bridge usa otra, el cloud
    muestra una señal distinta del mismo grafico."""
    import config
    import signals
    import bridge.signals as bs
    import bridge.backtester as bbt
    assert signals.TURN_LAG == config.SIGNAL_TURN_LAG
    assert bs.TURN_LAG == signals.TURN_LAG
    assert bbt.TURN_LAG == signals.TURN_LAG


def test_el_backtest_dispara_en_las_mismas_barras_que_signals():
    """El gatillo del backtest esta reimplementado con numpy (no llama a
    signals.py). Esta es la unica atadura que impide que se separen: sobre una
    serie sintetica, los dias en que el backtest abriria una COMPRA tienen que
    ser exactamente aquellos en que generate_signal devuelve BUY."""
    import numpy as np
    import pandas as pd
    import backtester
    import indicators
    import signals

    rng = np.random.default_rng(7)
    n = 700
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    df = pd.DataFrame({
        "date": pd.bdate_range("2021-01-01", periods=n).astype(str),
        "open": close, "high": close * 1.01, "low": close * 0.99,
        "close": close, "volume": np.full(n, 1e6),
    })
    ind = indicators.calculate_all(df)

    # Dias en los que el SISTEMA (signals.py) ve una compra completa.
    del_sistema = set()
    for i in range(600, n):
        sub = {k: v.iloc[:i + 1] for k, v in ind.items()}
        ok, _ = signals.check_buy_conditions(sub["koncorde"], sub["macd"], sub["rsi"])
        if ok:
            del_sistema.add(i)

    # Dias en los que el BACKTEST abriria (misma condicion, sin cooldown para
    # que no se pierda ninguno por tener una posicion abierta).
    lag = signals.TURN_LAG
    h = ind["macd"]["hist"].values
    r = ind["rsi"]["rsi"].values
    m = ind["koncorde"]["marron"].values
    med = ind["koncorde"]["media"].values
    del_backtest = {
        i for i in range(600, n)
        if h[i] < 0 and h[i] > h[i - lag] and r[i] < 30
        and m[i] < med[i] and m[i] > m[i - lag]
    }
    assert del_sistema == del_backtest, (
        sorted(del_sistema ^ del_backtest))
    # El backtest real lee la misma constante (si alguien la cambia en un solo
    # lado, el conjunto de arriba deja de coincidir).
    assert backtester.config.SIGNAL_TURN_LAG == lag


def test_el_giro_se_mide_contra_la_barra_de_hace_lag_ruedas():
    """Un histograma que sube respecto a AYER pero sigue por debajo del de hace
    LAG ruedas NO es un giro: ese ruido de una barra era el que renovaba el Top
    entero todos los dias."""
    import pandas as pd
    import signals
    lag = signals.TURN_LAG
    if lag < 2:
        return  # con lag=1 no hay nada que distinguir
    n = 2 * lag + 4
    # hist: venia de -1.0, cayo a -3.0 y hoy rebota a -2.0. Sube vs. ayer,
    # pero sigue muy por debajo de la barra de hace `lag` ruedas.
    hist = [-1.0] * (n - lag) + [-3.0] * (lag - 1) + [-2.0]
    ind = {
        "macd": pd.DataFrame({"macd": [-5.0] * n, "signal": [-3.0] * n,
                              "hist": hist}),
        "rsi": pd.DataFrame({"rsi": [25.0] * n}),
        "koncorde": pd.DataFrame({"marron": [-30.0] * n, "media": [-18.0] * n,
                                  "verde": [0.0] * n, "azul": [0.0] * n}),
    }
    ok, det = signals.check_buy_conditions(ind["koncorde"], ind["macd"], ind["rsi"])
    assert hist[-1] > hist[-2]          # sube respecto a ayer...
    assert not det["macd_ok"]           # ...pero el sistema no lo llama giro
    assert not ok


# ──────────────────────────────────────────────────────────────────────────
# 12. EDGE SOBRE BASELINE, NO EXPECTANCY CRUDA (2026-10)
#
# La expectancy cruda mide la señal MAS la deriva del activo. Sobre 217 simbolos
# x 10 años: entrar en corto al azar da -0.518%/trade y en largo al azar +0.347%
# — 0.87 pp que no son merito ni culpa del sistema. Puntuar la expectancy cruda
# premiaba comprar lo que sube solo y castigaba toda lectura bajista aunque la
# señal informara (la de VENTA tiene edge de +0.225 pp sobre el azar, p=0.0116).
# El baseline NO es constante entre simbolos (rango intercuartil 0.68 pp), asi
# que se mide por simbolo en el backtest y no se hardcodea.
# ──────────────────────────────────────────────────────────────────────────

def _bt(**kw):
    """Backtest sintetico con los campos que lee _score_stock."""
    base = {
        "confidence": 50.0, "buy_count": 20, "sell_count": 20,
        "buy_win_rate": 0.5, "sell_win_rate": 0.5,
        "buy_expectancy": 0.0, "sell_expectancy": 0.0,
        "buy_profit_factor": 1.0, "sell_profit_factor": 1.0,
        "buy_win_rate_trend": None, "sell_win_rate_trend": None,
        "buy_count_trend": 20, "sell_count_trend": 20,
        "buy_baseline_expectancy": None, "sell_baseline_expectancy": None,
        "buy_baseline_profit_factor": None, "sell_baseline_profit_factor": None,
        "buy_baseline_win_rate": None, "sell_baseline_win_rate": None,
        "baseline_count": 0,
    }
    base.update(kw)
    return base


def _analysis(label, signal, bt, price=100.0):
    """Analisis minimo que pasa la elegibilidad de _score_stock."""
    n = 300
    ohlc = [{"time": f"2026-01-{(i % 28) + 1:02d}", "open": price, "high": price * 1.01,
             "low": price * 0.99, "close": price} for i in range(n)]
    return {
        "signal": signal, "signal_label": label, "strength": 3.0,
        "conditions_met": 2 if signal == "HOLD" else 3,
        "backtest": bt, "price": price,
        "values": {"rsi": 72.0 if "VENTA" in label else 28.0,
                   "macd": {"hist": 1.0, "macd": 1.0},
                   "koncorde": {"marron": 10.0, "media": 5.0, "azul": 0.0}},
        "rsi_ok": True, "macd_ok": True, "konc_ok": False,
        "chart": {"ohlc": ohlc, "mas": {"sma200_val": None}},
    }


def _comp(parts, *names):
    for p in parts:
        if p["lab"] in names:
            return p["pts"]
    return None


def test_el_score_mide_edge_no_expectancy_cruda():
    """Dos setups con la MISMA expectancy cruda pero distinto baseline tienen que
    puntuar distinto: el que la saca en un activo que cae solo no tiene edge."""
    import vista_web as vw
    # expectancy -0.3% con baseline -0.6% => edge +0.3 pp (la señal aporta)
    buena = []
    vw._score_stock("A", _analysis("VENTA INMINENTE", "HOLD",
                    _bt(sell_expectancy=-0.3, sell_baseline_expectancy=-0.6)),
                    min_target_pct=0, parts=buena)
    # misma expectancy -0.3% pero baseline 0.0 => edge -0.3 pp (la señal resta)
    mala = []
    vw._score_stock("B", _analysis("VENTA INMINENTE", "HOLD",
                    _bt(sell_expectancy=-0.3, sell_baseline_expectancy=0.0)),
                    min_target_pct=0, parts=mala)
    e_buena = _comp(buena, "Edge sobre el baseline")
    e_mala = _comp(mala, "Edge sobre el baseline")
    assert e_buena is not None and e_mala is not None
    assert e_buena > e_mala, (e_buena, e_mala)


def test_edge_cero_puntua_el_neutral_de_la_escala():
    """Una señal que rinde exactamente lo que rinde entrar al azar no aporta
    evidencia: tiene que caer en el neutral (15 de 30), no en 0 ni en el maximo."""
    import vista_web as vw
    parts = []
    vw._score_stock("A", _analysis("VENTA INMINENTE", "HOLD",
                    _bt(sell_expectancy=-0.5, sell_baseline_expectancy=-0.5)),
                    min_target_pct=0, parts=parts)
    assert abs(_comp(parts, "Edge sobre el baseline") - 15.0) < 0.01


def test_sin_baseline_el_score_no_se_rompe():
    """El bridge sin reinstalar manda backtests sin los campos de baseline: el
    ranking tiene que caer a la expectancy cruda, no explotar ni dar 0."""
    import vista_web as vw
    parts = []
    s = vw._score_stock("A", _analysis("COMPRA INMINENTE", "HOLD",
                        _bt(buy_expectancy=2.0)), min_target_pct=0, parts=parts)
    assert s is not None and s > 0
    assert _comp(parts, "Expectancy historica") is not None   # etiqueta del fallback
    assert _comp(parts, "Edge sobre el baseline") is None


def test_el_backtest_exporta_el_baseline_y_el_bridge_tambien():
    """Los campos tienen que existir en las DOS copias (el cloud lee los del
    bridge). Si una no los manda, su ranking usa otra formula que el local."""
    import backtester
    import bridge.backtester as bbt
    campos = ("buy_baseline_expectancy", "sell_baseline_expectancy",
              "buy_baseline_profit_factor", "sell_baseline_profit_factor",
              "buy_baseline_win_rate", "sell_baseline_win_rate", "baseline_count")
    for mod in (backtester, bbt):
        vacio = mod._empty_result()
        for c in campos:
            assert c in vacio, (mod.__name__, c)
    assert bbt.BASELINE_STRIDE == backtester.config.BACKTEST_BASELINE_STRIDE


def test_el_baseline_se_mide_de_verdad_sobre_una_serie():
    """Extremo a extremo: sobre una serie con deriva alcista, el baseline LARGO
    tiene que salir mejor que el CORTO. Si salen iguales, no se esta midiendo."""
    import numpy as np
    import pandas as pd
    import backtester
    rng = np.random.default_rng(11)
    n = 700
    # deriva alcista clara + ruido
    close = 100 * np.exp(np.cumsum(rng.normal(0.0008, 0.015, n)))
    df = pd.DataFrame({
        "date": pd.bdate_range("2021-01-01", periods=n).astype(str),
        "open": close, "high": close * 1.01, "low": close * 0.99,
        "close": close, "volume": np.full(n, 1e6),
    })
    r = backtester.run_backtest(df)
    assert r["baseline_count"] > 50, r["baseline_count"]
    assert r["buy_baseline_expectancy"] > r["sell_baseline_expectancy"], (
        r["buy_baseline_expectancy"], r["sell_baseline_expectancy"])


# ──────────────────────────────────────────────────────────────────────────
# 13. EXECUTE_SELL_SIGNALS (2026-10) — la rama SELL del bot CIERRA LARGOS
#
# `bot.py` nunca abrio cortos: su rama SELL exige `pos_info["pos"] > 0`. El flag
# apaga esa EJECUCION, no la señal. Medido sin el tope temporal del backtest
# (como opera en vivo, donde el bracket no caduca): la señal SELL llega antes
# que el bracket en 21 de 971 trades (2.2%) y en esos sale PEOR (+4.32% vs
# +5.31%, -0.99 pp); el efecto global es -0.021 pp/trade (p=0.39).
# ──────────────────────────────────────────────────────────────────────────

def test_el_bot_nunca_abre_cortos():
    """La rama SELL exige una posicion LARGA previa. Si alguien la afloja, el
    bot empieza a shortear — y shortear con este setup pierde plata en los 10
    años medidos (-0.29%/trade, PF 0.85)."""
    import re
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py")).read()
    # OJO: hay dos ramas SELL en bot.py — la de impresion (position_info) y la
    # de ejecucion dentro de run_scan_cycle (pos_info). Esta es la segunda.
    m = re.search(r'elif sig\["signal"\] == "SELL" and pos_info[^\n]*', src)
    assert m, "no se encontro la rama SELL de run_scan_cycle"
    rama = m.group(0)
    assert 'pos_info["pos"] > 0' in rama, rama


def test_el_flag_de_sell_existe_y_esta_documentado():
    import config
    assert hasattr(config, "EXECUTE_SELL_SIGNALS")
    assert isinstance(config.EXECUTE_SELL_SIGNALS, bool)


def test_con_el_flag_apagado_la_señal_sell_no_genera_orden():
    """La señal se sigue calculando y mostrando; lo que no ocurre es la orden.
    Se verifica sobre el codigo porque run_scan_cycle necesita TWS."""
    import re
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py")).read()
    i = src.index('elif sig["signal"] == "SELL" and pos_info')
    bloque = src[i:i + 700]
    # el append a actionable_signals tiene que estar detras del flag
    assert "EXECUTE_SELL_SIGNALS" in bloque, bloque[:300]
    pos_flag = bloque.index("EXECUTE_SELL_SIGNALS")
    pos_append = bloque.index("actionable_signals.append")
    assert pos_flag < pos_append, "el append no esta gobernado por el flag"
    # y lo salteado se reporta: una salida ignorada en silencio es invisible
    assert "skipped_sells" in bloque
    assert "skipped_sells" in src[src.index("RESULTADOS:"):src.index("RESULTADOS:") + 600]


# ── 14. Mi Cartera: la tesis de entrada ──────────────────────────────
# El motor reconstruye el pasado con el MISMO codigo que evalua el presente
# (indicators -> signals -> patterns, sobre la serie cortada). Si esa identidad
# se rompe, la ficha narra una entrada que el sistema nunca habria disparado.

def _serie_sintetica(n=400, seed=7):
    """OHLCV con la forma que consume indicators.calculate_all."""
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0.05, 1.4, n))
    close = np.maximum(close, 5.0)
    high = close * (1 + abs(rng.normal(0, .008, n)))
    low = close * (1 - abs(rng.normal(0, .008, n)))
    dates = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y%m%d")
    return pd.DataFrame({"date": dates, "open": close, "high": high,
                         "low": low, "close": close,
                         "volume": rng.integers(1e6, 5e6, n).astype(float)})


def test_la_direccion_del_label_espeja_a_label_is_bearish():
    """TRAMPA DE SUBCADENAS: 'SOBREVENTA' contiene 'VENTA'. position_thesis no
    puede importar vista_web (ciclo), asi que duplica la regla — y la copia
    tiene que coincidir exactamente o la ficha pinta de bajista una lectura
    alcista."""
    import position_thesis as pt
    labels = ["COMPRA FUERTE", "COMPRA", "VENTA FUERTE", "VENTA",
              "COMPRA INMINENTE", "VENTA INMINENTE", "VIRANDO A COMPRA",
              "VIRANDO A VENTA", "ZONA DE SOBREVENTA", "ZONA DE SOBRECOMPRA",
              "NEUTRAL"]
    for lab in labels:
        assert (pt.label_direction(lab) == "bear") == vw._label_is_bearish(lab), lab
    # y el caso que origino el bug, explicito en las dos direcciones
    assert pt.label_direction("ZONA DE SOBREVENTA") == "bull"
    assert pt.label_direction("ZONA DE SOBRECOMPRA") == "bear"


def test_cortar_las_series_calculadas_es_igual_que_recalcular():
    """Los indicadores son causales: el valor en la barra i no puede depender
    de barras futuras. Es lo que permite calcular una sola vez y cortar — si
    dejara de valer, los hitos entrada->hoy serian ficcion."""
    import indicators
    import position_thesis as pt
    df = _serie_sintetica()
    i = 300
    entero = pt._slice_ind(indicators.calculate_all(df), i)
    recortado = indicators.calculate_all(df.iloc[:i + 1].reset_index(drop=True))
    for k in ("macd", "rsi", "koncorde"):
        a, b = entero[k].iloc[-1], recortado[k].iloc[-1]
        for col in a.index:
            va, vb = float(a[col]), float(b[col])
            if va != va and vb != vb:
                continue          # NaN en los dos lados: calentamiento
            assert abs(va - vb) < 1e-6, f"{k}.{col}: {va} vs {vb}"


def test_la_senal_reconstruida_en_la_ultima_barra_es_la_de_hoy():
    """El snapshot de 'hoy' que arma position_thesis tiene que coincidir con
    generate_signal sobre la serie completa: si divergen, la columna HOY de la
    ficha contradice al label de su propia tarjeta."""
    import indicators
    import signals
    import position_thesis as pt
    df = _serie_sintetica()
    hoy = signals.generate_signal(indicators.calculate_all(df))
    r = pt.build("TEST", None, df)
    assert r["now"]["signal"] == hoy["signal"]
    assert r["now"]["signal_label"] == hoy["signal_label"]
    assert r["now"]["conditions_met"] == hoy["conditions_met"]


def test_sin_fecha_de_entrada_se_dice_no_se_inventa():
    import position_thesis as pt
    r = pt.build("TEST", None, _serie_sintetica())
    assert r["status"] == "sin_historial"
    assert r["entry"] is None
    assert "no se puede reconstruir" in r["summary"]
    # pero el presente SI se informa: no hay motivo para ocultarlo
    assert r["now"]["signal_label"]


def test_la_tesis_distingue_intacta_de_dada_vuelta():
    import position_thesis as pt
    df = _serie_sintetica()
    fecha = str(df["date"].iloc[150])
    r = pt.build("TEST", fecha, df, avg_cost=float(df["close"].iloc[150]))
    assert r["status"] in ("intacta", "debilitada", "invalidada",
                           "dada_vuelta", "sin_senal")
    assert r["bars_held"] == len(df) - 1 - 150
    assert r["entry"]["as_of"] == pt._norm_date(fecha)
    assert isinstance(r["flips"], int) and r["flips"] >= 0
    # los hitos nunca son anteriores a la entrada
    for m in r["milestones"]:
        assert m["date"] >= r["entry_date"], m


# ── 14b. La narrativa no puede decir "no se" ─────────────────────────

def test_ninguna_rama_difiere_la_respuesta_al_proximo_ciclo():
    """'Sin condiciones cerca de activarse; revisar en el proximo ciclo' era el
    verdict_summary — o sea, justo lo que se veia colapsado en la tarjeta."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def _generate_position_recommendation")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    # solo puede aparecer en el comentario que explica por que se saco
    for linea in cuerpo.splitlines():
        if "revisar en el proximo ciclo" in linea:
            assert linea.strip().startswith("#"), linea


def test_sin_costo_conocido_no_se_inventa_un_breakeven():
    """costo_promedio=0 (toda orden pendiente) emitia 'breakeven ($0.00)'."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def _generate_position_recommendation")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    assert "be_ref" in cuerpo
    # avg_cost solo puede aparecer detras de "breakeven" en UN lugar: la
    # definicion de be_ref, que esta guardada por `if avg_cost > 0`.
    ocurrencias = [l for l in cuerpo.splitlines() if "breakeven ${avg_cost" in l]
    assert len(ocurrencias) == 1, ocurrencias
    assert "if avg_cost > 0 else" in ocurrencias[0], ocurrencias[0]
    assert "breakeven (${avg_cost" not in cuerpo


def test_una_orden_pendiente_no_dice_que_ya_entraste():
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def _generate_position_recommendation")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    assert 'Todavia no entraste en {sym}' in cuerpo
    j = cuerpo.index('if pos.get("is_pending"):')
    k = cuerpo.index('p1 = f"Entraste en {sym}"')
    assert j < k, "la rama de pendiente tiene que ganarle a la de entrada"


# ── 14c. Lo que el dashboard muestra ─────────────────────────────────

def test_los_parrafos_del_veredicto_se_separan_de_verdad():
    """DASHBOARD_HTML es un raw string: '\\\\n\\\\n' llegaba al JS como
    backslash+n literal, el split nunca partia y los 4 parrafos salian pegados
    en un solo <div> (ademas, el resaltado de 'Recomendacion:' nunca corria)."""
    h = vw.DASHBOARD_HTML
    assert "rec.verdict_reason.split('\\n\\n')" in h
    assert "rec.verdict_reason.split('\\\\n\\\\n')" not in h


def test_el_porque_del_veredicto_viaja_al_frontend():
    """_compute_position_verdict pondera ~19 factores y el payload exportaba
    solo la palabra final: la ficha mostraba una accion que no podia explicar."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def _build_position_deep_analysis")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    for campo in ("verdict_factors", "bull_score", "bear_score", "entry_thesis"):
        assert f'"{campo}"' in cuerpo, campo


def test_la_linea_de_costo_entra_en_el_autoescalado():
    """Las priceLines de Lightweight Charts NO escalan el eje: con el precio
    bastante bajo el costo, la linea quedaba fuera de la ventana visible."""
    h = vw.DASHBOARD_HTML
    i = h.index("function _portAnalDecorate")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "scale:true" in cuerpo, "la linea de costo no pide entrar en escala"
    assert "autoscaleInfoProvider" in h
    # y el flag no puede filtrarse a createPriceLine (LW lo rechaza)
    assert "delete opts.scale;" in h


def test_el_cloud_exporta_los_mismos_campos_nuevos():
    """Paridad: el usuario mira el cloud. Si el espejo no manda estos campos,
    la ficha se degrada en silencio justo donde el usuario la usa."""
    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "cloud", "server.py")).read()
    i = src.index("def _build_cloud_position_analysis")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    for campo in ("entry_thesis", "verdict_factors", "bull_score", "bear_score"):
        assert f'"{campo}"' in cuerpo, campo
    # y el lado del backtest lo decide el LABEL, no el signal crudo
    assert "_label_is_bearish(data.get(\"signal_label\", sig))" in cuerpo
    assert 'if sig == "SELL"' not in cuerpo


def test_el_pnl_de_la_tesis_es_el_vivo_no_el_del_cierre():
    """El header de la ficha usa el precio vivo de IB y el motor veia el cierre
    de yfinance: el resumen decia -11.3% al lado de un header que decia -11.2%.
    Es la misma mezcla que CLAUDE.md ya documenta para Mi Cartera."""
    import position_thesis as pt
    df = _serie_sintetica()
    fecha = str(df["date"].iloc[150])
    cost = float(df["close"].iloc[150])
    r = pt.build("TEST", fecha, df, avg_cost=cost, pnl_pct=-11.2)
    assert r["pnl_pct"] == -11.2
    assert "-11.2%" in r["summary"]
    # y el valor vivo NO puede ensuciar el cache: la misma tesis servida con
    # otro P&L cambia solo esa frase
    r2 = pt.build("TEST", fecha, df, avg_cost=cost, pnl_pct=+4.0)
    assert "+4.0%" in r2["summary"] and "-11.2%" not in r2["summary"]
    assert r2["entry"]["as_of"] == r["entry"]["as_of"]
    assert r2["milestones"] == r["milestones"]


def test_el_mapa_de_entradas_no_encadena_dos_caches():
    """Con un path explicito el caller ya cachea. Si esta funcion tambien
    cachea con el MISMO TTL, las dos se trenzan: la externa expira, llama a
    esta, esta responde con el mapa viejo (le faltan centesimas para vencer) y
    la externa lo re-cachea otro ciclo — para siempre. Sintoma real: NVDA
    faltaba en el mapa del arranque en frio y no se recuperaba nunca, mientras
    /api/trades-history ya lo mostraba."""
    import json
    import tempfile
    trades = {"trades": [
        {"symbol": "NVDA", "action": "BUY", "date": "2026-10-30", "filled_qty": 75,
         "avg_fill_price": 200.0, "commission": 1.0, "realized_pnl": 0.0, "order_id": "1"},
    ]}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(trades, f)
        path = f.name
    assert vw._entry_since_map(path).get("NVDA") == "2026-10-30"
    # cambia el archivo: una segunda lectura NO puede servir el mapa viejo
    trades["trades"][0]["symbol"] = "AMD"
    with open(path, "w") as f:
        json.dump(trades, f)
    m2 = vw._entry_since_map(path)
    assert "NVDA" not in m2 and m2.get("AMD") == "2026-10-30", m2
    os.unlink(path)


def test_sin_entrada_no_se_dibuja_una_columna_vacia():
    """Una caja "sin datos" al lado de otra llena parece un render roto."""
    h = vw.DASHBOARD_HTML
    i = h.index("function _thesisBlock")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "if(et.entry){" in cuerpo, "la grilla de 2 columnas no esta gateada por et.entry"
    assert "pth-solo" in cuerpo


# ── 15. Confluencia con una media mayor (SMA200 / SMA100) ────────────
#
# La 200 y la 100 son las referencias que mas gente mira: entrar apoyado en una
# de ellas no es lo mismo que entrar en el aire. Medido sobre 217 simbolos x 10
# años (mismo motor de ejecucion que el backtest, `tools/medir_ma.py`): las
# entradas de señal a menos de 1 ATR de la 200 o la 100 rinden +0.90% por trade
# (n=94) contra +0.63% del total comprando — ponderando por el credito de la
# rampa, +1.06% vs +0.63% (p=0.136, NO significativo) — y +0.38% contra -0.31%
# vendiendo (p=0.022). Sobre entradas INCONDICIONALES (95.107 por lado)
# la cercania no aporta nada (-0.03 pp, t=-0.95): no es una propiedad de la
# media, es una interaccion con la señal — por eso el bonus esta acotado a 6
# puntos y no es un componente de peso completo.

def _score_con_sma(sma200, sma100=None, price=100.0):
    """Score de un setup bajista con el precio BAJO su SMA200 (con-tendencia,
    sin penalizacion) para aislar el efecto de la confluencia."""
    d = mk_analysis("2026-09-18", price=price, label="VENTA FUERTE",
                    signal="SELL", strength=4.3)
    d["chart"]["mas"] = {"sma200_val": sma200, "sma100_val": sma100}
    d["backtest"].update(sell_count_trend=10, sell_win_rate_trend=0.6)
    parts = []
    return vw._score_stock("TEST", d, min_target_pct=0, parts=parts), parts


def _bonus(parts):
    for p in parts:
        if p["lab"] == "Confluencia con media mayor":
            return p["pts"]
    return 0.0


def test_la_cercania_a_la_media_mayor_suma_y_la_lejania_no():
    """ATR = 2.0 en el analisis sintetico, asi que +2 es 1 ATR."""
    cerca, p_cerca = _score_con_sma(102.0)      # 1 ATR por encima: techo cercano
    lejos, p_lejos = _score_con_sma(120.0)      # 10 ATR: la media no juega
    assert _bonus(p_lejos) == 0
    assert _bonus(p_cerca) == vw.MA_CONFLUENCE_PTS
    assert cerca - lejos == vw.MA_CONFLUENCE_PTS


def test_soporte_y_techo_pesan_igual_pero_se_nombran_distinto():
    """El usuario pidio las dos lecturas: la media importa como NIVEL, de los
    dos lados. Lo que cambia es el rol, que la tarjeta tiene que decir."""
    _, arriba = _score_con_sma(102.0)           # media por encima => techo
    _, abajo = _score_con_sma(98.0)             # media por debajo => soporte
    assert _bonus(arriba) == _bonus(abajo) == vw.MA_CONFLUENCE_PTS
    why_arriba = [p["why"] for p in arriba if p["lab"] == "Confluencia con media mayor"][0]
    why_abajo = [p["why"] for p in abajo if p["lab"] == "Confluencia con media mayor"][0]
    assert "techo" in why_arriba and "soporte" not in why_arriba
    assert "soporte" in why_abajo and "techo" not in why_abajo


def test_la_confluencia_es_rampa_no_escalon():
    """Mismo motivo que la penalizacion contra-tendencia: un umbral duro parte
    en dos dias consecutivos que no se distinguen."""
    prev = None
    saltos = []
    for d_atr in [x / 10 for x in range(0, 30)]:
        _, parts = _score_con_sma(100.0 + d_atr * 2.0)
        b = _bonus(parts)
        if prev is not None:
            assert b <= prev + 1e-9, f"el bonus no puede crecer con la distancia ({d_atr})"
            saltos.append(prev - b)
        prev = b
    assert max(saltos) < vw.MA_CONFLUENCE_PTS / 2, "hay un escalon, no una rampa"
    assert _bonus(_score_con_sma(100.0 + vw.MA_NEAR_ZERO_ATR * 2.0)[1]) == 0


def test_las_dos_medias_juntas_suman_mas_pero_acotado():
    """La 100 y la 200 pegadas son UNA zona, no dos niveles sueltos: el extra
    es menor que el primer nivel y el total esta topeado."""
    _, una = _score_con_sma(102.0)
    _, dos = _score_con_sma(102.0, sma100=101.0)
    assert _bonus(dos) > _bonus(una)
    assert _bonus(dos) == vw.MA_CONFLUENCE_PTS + vw.MA_CONFLUENCE_EXTRA_PTS
    assert vw.MA_CONFLUENCE_EXTRA_PTS < vw.MA_CONFLUENCE_PTS
    fila = [p for p in dos if p["lab"] == "Confluencia con media mayor"][0]
    assert fila["pts"] <= fila["max"]


def test_la_confluencia_nunca_castiga():
    """Estar lejos de las medias es el caso NORMAL (el 76% de las señales de
    compra medidas), no un defecto: el componente es bonus o nada."""
    for sma in (100.0, 103.0, 106.0, 140.0, 60.0):
        _, parts = _score_con_sma(sma)
        assert _bonus(parts) >= 0


def test_la_narrativa_dice_la_confluencia_que_el_score_premio():
    """Si el score suma por la media y el texto no la menciona, la tarjeta
    muestra un numero que no puede explicar (el mismo defecto que el veredicto
    de Mi Cartera tenia con sus factores)."""
    d = mk_analysis("2026-09-18", price=100.0, label="VENTA FUERTE", signal="SELL")
    d["chart"]["mas"] = {"sma200_val": 102.0, "sma100_val": None}
    texto = " ".join(vw._generate_rationale("TEST", d))
    assert "SMA200" in texto and "ATR" in texto and "techo" in texto
    d["chart"]["mas"] = {"sma200_val": 140.0, "sma100_val": None}
    assert "Media mayor" not in " ".join(vw._generate_rationale("TEST", d))


# ── 16. OPCIONES EN MI CARTERA ───────────────────────────────────────
# Una tenencia de opciones se analizaba con el motor de una ACCION LARGA: se
# tomaba el `symbol` que manda IB (que para un contrato ES el subyacente), se
# corria el analisis tecnico de esa accion y el veredicto se escribia desde la
# optica de alguien que la tiene comprada. Con un PUT eso sale del reves: una
# lectura bajista — la tesis del tenedor cumpliendose — producia "VENDER".

import option_position as op


def _opt_pos(right="P", strike=500.0, qty=2.0, cost_contract=1240.0,
             premium_now=14.10, expiry="20270115", pnl_pct=13.7):
    return {"symbol": "ROP", "tipo": "OPT", "cantidad": qty,
            "costo_promedio": cost_contract, "precio_actual": premium_now,
            "right": right, "strike": strike, "expiry": expiry,
            "multiplier": "100", "pnl_pct": pnl_pct}


def _ana(price, label, signal, rsi, hist, sma200, sma50, n=300):
    ohlc = [{"time": f"2026-{(i % 12) + 1:02d}-15", "open": price,
             "high": price * 1.02, "low": price * 0.98, "close": price}
            for i in range(n)]
    return {"signal": signal, "signal_label": label, "strength": 4.2,
            "conditions_met": 3, "price": price,
            "values": {"rsi": rsi, "koncorde": {"marron": 2, "media": 6, "azul": 5}},
            "backtest": {"confidence": 60, "buy_win_rate": .6, "sell_win_rate": .56,
                         "buy_count": 9, "sell_count": 9,
                         "buy_avg_win": 8.0, "sell_avg_win": 8.0},
            "chart": {"ohlc": ohlc,
                      "mas": {"sma200_val": sma200, "sma50_val": sma50,
                              "sma20_val": price * 0.99},
                      "macd": {"hist": [hist] * n}, "rsi": [rsi] * n,
                      "koncorde": {"marron": [2] * n, "media": [6] * n}}}


def _verdict_for(raw, data, spot, atr=9.0):
    pos = dict(raw)
    pos["option"] = op.enrich(op.describe(raw), underlying_price=spot, atr=atr)
    pos["costo_promedio"] = pos["option"]["premium"]
    lv = vw._compute_price_levels(data)
    return pos, lv, vw._compute_position_verdict(data, pos, lv)


def test_exposicion_de_cada_pata():
    """call comprado / put vendido ganan al alza; put comprado / call vendido
    a la baja. Es la unica pregunta que importa para leer el analisis."""
    assert op.exposure_of("C", 1) == "alcista"
    assert op.exposure_of("P", -1) == "alcista"
    assert op.exposure_of("P", 1) == "bajista"
    assert op.exposure_of("C", -1) == "bajista"


def test_la_prima_no_se_confunde_con_el_precio_de_la_accion():
    """IB manda `averageCost` POR CONTRATO (x100) y `marketPrice` por accion.
    Sin dividir, el 'costo' sale 100x y cualquier comparacion contra el strike
    o el grafico del subyacente es basura (ya paso con la linea de costo)."""
    o = op.describe(_opt_pos())
    assert o["premium"] == 12.40          # 1240 / 100
    assert o["premium_now"] == 14.10      # ya viene por accion
    assert o["breakeven"] == 487.60       # strike - prima, en la escala de ROP
    assert o["underlying"] == "ROP" and o["right_label"] == "PUT"


def test_breakeven_de_un_call_suma_la_prima():
    o = op.describe(_opt_pos(right="C", strike=460.0, cost_contract=1500.0))
    assert o["breakeven"] == 475.0


def test_el_contrato_se_reconstruye_del_symbol_occ():
    """Un bridge viejo no manda right/strike/expiry: el OCC es el ultimo
    recurso antes de mostrar la opcion como si fuera la accion."""
    o = op.describe({"tipo": "OPT", "cantidad": 1, "costo_promedio": 1240.0,
                     "local_symbol": "ROP   270115P00500000"})
    assert (o["underlying"], o["right"], o["strike"], o["expiry"]) == \
           ("ROP", "P", 500.0, "2027-01-15")


def test_la_clave_distingue_dos_contratos_del_mismo_activo():
    """`symbol` de una opcion es el subyacente: sin clave propia, dos puts de
    ROP (o ROP accion y un put de ROP) compartian id de acordeon y key de
    chart, y la ficha abierta era siempre la primera."""
    k1 = op.position_key(_opt_pos(strike=500.0))
    k2 = op.position_key(_opt_pos(strike=460.0))
    k3 = op.position_key({"symbol": "ROP", "tipo": "STK", "cantidad": 100})
    assert len({k1, k2, k3}) == 3


def test_put_con_lectura_bajista_NO_dice_vender():
    """EL BUG REPORTADO: 'tengo un put de ROP y me decis vender, cuando en
    realidad estoy dentro de la estrategia'. VENTA 3/3 sobre el subyacente es
    la tesis del put CUMPLIENDOSE."""
    data = _ana(480.0, "VENTA FUERTE", "SELL", 74.0, 2.0, 520.0, 500.0)
    pos, lv, v = _verdict_for(_opt_pos(), data, 480.0)
    assert v["verdict"] == "HOLD"
    assert v["fav_score"] > v["adv_score"]
    assert v["exposure"] == "bajista"
    txt = vw._generate_position_recommendation("ROP", data, pos, lv, [], v, None)
    assert "A FAVOR" in txt
    assert "Recomendacion: MANTENER" in txt


def test_put_con_lectura_alcista_si_manda_cerrar():
    """El espejo: si el subyacente se da vuelta al alza, el put esta en
    problemas aunque el escaner grite COMPRA."""
    data = _ana(540.0, "COMPRA FUERTE", "BUY", 26.0, -1.5, 490.0, 510.0)
    _, _, v = _verdict_for(_opt_pos(pnl_pct=-59.7, premium_now=5.0), data, 540.0)
    assert v["verdict"] in ("SELL", "REDUCE")
    assert v["adv_score"] > v["fav_score"]


def test_una_accion_larga_no_cambio_nada():
    """fav/adv == bull/bear sin opcion: el camino de siempre tiene que dar
    exactamente lo mismo que antes de este cambio."""
    data = _ana(480.0, "VENTA FUERTE", "SELL", 74.0, 2.0, 520.0, 500.0)
    pos = {"symbol": "ROP", "tipo": "STK", "cantidad": 100,
           "costo_promedio": 450.0, "precio_actual": 480.0, "pnl_pct": 6.7}
    v = vw._compute_position_verdict(data, pos, vw._compute_price_levels(data))
    assert v["verdict"] == "SELL"
    assert v["fav_score"] == v["bull_score"] and v["adv_score"] == v["bear_score"]
    assert v["exposure"] is None
    assert all(f["for_holder"] == ("fav" if f["side"] == "bull" else
                                   ("adv" if f["side"] == "bear" else "neutral"))
               for f in v["factors"])


def test_el_reloj_pesa_y_manda_cerrar_cerca_del_vencimiento():
    """Un contrato a 3 dias se cierra o se rola aunque la tesis sea perfecta:
    el valor temporal que quede se va a cero. Una accion no tiene esto."""
    data = _ana(480.0, "VENTA FUERTE", "SELL", 74.0, 2.0, 520.0, 500.0)
    pos, lv, v = _verdict_for(_opt_pos(expiry="20261106", pnl_pct=-30.0,
                                       premium_now=8.0), data, 480.0)
    assert v["verdict"] == "SELL" and v["urgency"] == "high"
    assert "VENCE" in v["headline"]
    assert "ROLAR" in vw._generate_position_recommendation(
        "ROP", data, pos, lv, [], v, None)


def test_el_tiempo_corre_a_favor_del_vendedor():
    """El mismo factor, invertido: en una pata VENDIDA el decay suma."""
    data = _ana(540.0, "COMPRA FUERTE", "BUY", 26.0, -1.5, 490.0, 510.0)
    _, _, v = _verdict_for(_opt_pos(qty=-2.0, expiry="20261120", pnl_pct=35.0,
                                    premium_now=7.0), data, 540.0)
    reloj = [f for f in v["factors"] if f["name"] == "Reloj del contrato"]
    assert reloj and reloj[0]["for_holder"] == "fav"


def test_la_narrativa_no_mezcla_prima_con_precio_del_subyacente():
    """'hoy cotiza $14.10' sobre una accion de $480 era literal: la narrativa
    tomaba `precio_actual`, que en un contrato es la PRIMA."""
    data = _ana(480.0, "VENTA FUERTE", "SELL", 74.0, 2.0, 520.0, 500.0)
    pos, lv, v = _verdict_for(_opt_pos(), data, 480.0)
    txt = vw._generate_position_recommendation("ROP", data, pos, lv, [], v, None)
    assert "$12.40 de prima" in txt and "la accion cotiza $480.00" in txt
    assert "breakeven al vencimiento esta en $487.60" in txt
    # y el P&L se narra sobre la PRIMA, no contra el precio de la accion
    assert "Prima $12.40 -> $14.10" in v["reason"]
    assert "Costo $12.40, precio $480" not in v["reason"]


def test_la_tesis_de_entrada_no_usa_la_prima_como_precio(monkeypatch):
    """position_thesis dibuja el breakeven sobre la serie del SUBYACENTE: con
    la prima ($12) sobre una accion de $480 la linea queda fuera de escala —
    el mismo bug que ya se arreglo con la linea de costo promedio."""
    pos = _opt_pos()
    pos["option"] = op.describe(pos)
    visto = {}
    monkeypatch.setattr(vw, "_thesis_history", lambda s: "DF")
    monkeypatch.setattr(vw.position_thesis, "build",
                        lambda *a, **k: visto.update(k) or {"ok": True})
    vw.build_entry_thesis("ROP", pos, [{"time": "2026-05-04", "price": None}], {})
    assert visto["avg_cost"] is None
    # una accion si lleva su costo (no se rompio el camino de siempre)
    visto.clear()
    vw.build_entry_thesis("ROP", {"tipo": "STK", "costo_promedio": 450.0},
                          [{"time": "2026-05-04", "price": 450.0}], {})
    assert visto["avg_cost"] == 450.0


def test_la_fecha_de_entrada_de_una_opcion_sale_de_SU_pata():
    """El episodio flat->flat de una opcion se indexa por pata, no por ticker:
    con el subyacente se tomaria la fecha de entrada de la ACCION."""
    k = op.since_key("ROP", "2027-01-15", "P", 500.0)
    assert k == op.since_key_of(op.describe(_opt_pos()))
    assert k != "ROP"


def test_el_bridge_manda_los_datos_del_contrato():
    """Sin right/strike/expiry el cloud no puede saber si la tenencia gana
    cuando el subyacente sube o baja. El bridge es la UNICA fuente: si esto se
    cae, Mi Cartera vuelve a narrar un PUT como una tenencia larga."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "bridge" / "main.py"
    txt = src.read_text()
    i = txt.index("def updatePortfolio")
    cuerpo = txt[i:i + 1600]
    for campo in ('"right"', '"strike"', '"expiry"', '"multiplier"', '"localSymbol"'):
        assert campo in cuerpo, campo
    # y la tenencia tiene que entrar en la watchlist, o el contrato sale sin chart
    j = txt.index("def split_held")
    assert '"OPT"' in txt[j:j + 1400]


def test_la_alerta_de_una_opcion_sale_del_veredicto_no_de_la_señal():
    """'VENDER ROP' en el banner de alertas, sobre un put, era el mismo bug en
    otra superficie: la alerta miraba `signal == SELL and cantidad > 0`."""
    from portfolio import _generate_portfolio_alerts
    p = {"symbol": "ROP", "key": "ROP_20270115P00500000", "cantidad": 2,
         "pnl_pct": 13.7, "precio_actual": 14.10,
         "display_symbol": "PUT ROP $500 15-01-2027",
         "option": {"exposure": "bajista", "right_label": "PUT"},
         "analysis": {"signal": "SELL", "verdict": "HOLD",
                      "headline": "HOLD — LA TESIS SE ESTA CUMPLIENDO"}}
    assert _generate_portfolio_alerts([p], {}, {}) == []
    p["analysis"] = {"signal": "BUY", "verdict": "SELL", "headline": "CERRAR",
                     "verdict_summary": "x"}
    al = _generate_portfolio_alerts([p], {}, {})
    assert len(al) == 1 and al[0]["symbol"] == "ROP_20270115P00500000"


def test_una_opcion_sin_contrato_dice_que_no_puede_leerla():
    """Bridge viejo: llega secType OPT pero sin right/strike/expiry. Sin saber
    si es call o put no hay direccion — correr el motor igual es volver al bug
    (decia VENDER sobre un put cuya tesis se cumplia)."""
    assert op.describe({"symbol": "ROP", "secType": "OPT", "position": 2,
                        "averageCost": 1240.0}) is None
    assert op.unresolved({"symbol": "ROP", "secType": "OPT", "position": 2})
    assert not op.unresolved({"symbol": "ROP", "secType": "STK"})
    data = _ana(480.0, "VENTA FUERTE", "SELL", 74.0, 2.0, 520.0, 500.0)
    pos = {"symbol": "ROP", "tipo": "OPT", "cantidad": 2, "costo_promedio": 12.4,
           "precio_actual": 14.1, "pnl_pct": 13.7, "option_unresolved": True}
    v = vw._compute_position_verdict(data, pos, vw._compute_price_levels(data))
    assert v["verdict"] == "HOLD" and "CONTRATO" in v["headline"]
    assert "VENDER" not in v["reason"] and "bridge" in v["reason"]
    txt = vw._generate_position_recommendation(
        "ROP", data, pos, vw._compute_price_levels(data), [], v, None)
    assert "Entraste en ROP" not in txt


# ── 17. ESTRATEGIAS DE OPCIONES (varias patas = UNA apuesta) ─────────
# §16 arreglo la lectura de UNA pata. Pero una pata rara vez es la apuesta: un
# bull call spread (CAT +C750 / -C850) salia como DOS tarjetas que se
# contradecian ("gana si CAT SUBE" y "gana si CAT CAE"). El mismo descalce, un
# nivel mas arriba.

import option_strategy as ost


def _leg(right, strike, qty, premium, expiry="20261120", sym="CAT"):
    """Pata ya enriquecida como la deja portfolio.py."""
    raw = {"symbol": sym, "tipo": "OPT", "cantidad": qty,
           "costo_promedio": premium * 100, "precio_actual": premium,
           "right": right, "strike": strike, "expiry": expiry, "multiplier": "100"}
    o = op.describe(raw)
    cost = abs(qty) * premium * 100
    return {"symbol": sym, "tipo": "OPT", "cantidad": qty, "option": o,
            "costo_promedio": premium, "precio_actual": premium,
            "costo_total": cost, "valor_mercado": cost, "pnl": 0.0,
            "pnl_realizado": 0.0, "underlying": sym, "es_etf": False,
            "key": op.position_key(raw)}


def test_las_patas_de_un_spread_son_UNA_posicion():
    """EL BUG: dos fichas del mismo bull call spread, una diciendo 'gana si CAT
    SUBE' y la otra 'gana si CAT CAE'."""
    legs = [_leg("C", 750.0, 3, 10.0), _leg("C", 850.0, -3, 7.09)]
    out = ost.collapse(legs)
    assert len(out) == 1
    st = out[0]["strategy"]
    assert st["name"] == "Bull call spread"
    assert st["direction"] == "alcista"
    assert out[0]["option"]["exposure"] == "alcista"
    assert out[0]["key"].endswith("_STRAT")


def test_el_payoff_de_un_vertical_sale_exacto():
    """3 spreads de ancho 100: maximo (100 - debito) x 3 x 100, perdida = debito."""
    legs = [_leg("C", 750.0, 3, 10.0), _leg("C", 850.0, -3, 7.09)]
    st = ost.collapse(legs)[0]["strategy"]
    debito = (10.0 - 7.09) * 3 * 100
    assert round(st["net_cost"], 2) == round(debito, 2)
    assert round(abs(st["max_loss"]), 2) == round(debito, 2)
    assert round(st["max_profit"], 2) == round(100 * 3 * 100 - debito, 2)
    assert st["capped"] and not st["loss_unbounded"]
    assert len(st["breakevens"]) == 1
    assert abs(st["breakevens"][0] - (750.0 + 2.91)) < 0.05


def test_un_call_comprado_no_tiene_perdida_ilimitada():
    """Bug de la grilla uniforme: el tramo plano de abajo tocaba el borde y se
    reportaba 'perdida ILIMITADA' en 15 calls comprados."""
    legs = [_leg("C", 110.0, 3, 0.20, sym="XLC"), _leg("C", 109.5, 12, 0.14, sym="XLC")]
    st = ost.collapse(legs)[0]["strategy"]
    assert st["profit_unbounded"] is True
    assert st["loss_unbounded"] is False
    assert round(abs(st["max_loss"]), 2) == round(st["net_cost"], 2)
    assert st["contracts"] == 15     # dos tramos SUMAN; un spread no


def test_un_put_comprado_tiene_ganancia_acotada():
    """El otro lado del mismo bug: hacia abajo el precio TIENE piso (cero), asi
    que la ganancia de un put no es ilimitada."""
    legs = [_leg("P", 440.0, 1, 12.0103, sym="ROP")]
    g = ost.build(legs)[0]["strategy"]
    assert g["profit_unbounded"] is False
    assert round(g["max_profit"], 0) == round((440.0 - 12.0103) * 100, 0)
    assert round(abs(g["max_loss"]), 2) == round(12.0103 * 100, 2)


def test_call_vendido_sin_acciones_es_riesgo_ILIMITADO():
    """Lo mas importante que no se ve mirando las patas de a una: con acciones
    es un collar (cubierto); sin ellas, un short sintetico desnudo."""
    legs = [_leg("P", 116.0, 10, 1.9769, sym="WMT"),
            _leg("C", 127.0, -10, 2.0531, sym="WMT")]
    sin = ost.collapse(list(legs))[0]["strategy"]
    assert "sintetico" in sin["name"].lower()
    assert sin["loss_unbounded"] is True
    assert sin["direction"] == "bajista"

    con = ost.build(legs, stock_positions=[{"symbol": "WMT", "cantidad": 1000}])[0]["strategy"]
    assert con["name"] == "Collar"


def test_covered_call_vs_call_desnudo_en_una_pata_sola():
    """Una pata sola no se fusiona, pero igual lleva la advertencia: es lo que
    distingue cobrar prima de tener riesgo abierto."""
    leg = _leg("C", 850.0, -3, 7.09)
    ost.collapse([leg])
    assert "ILIMITADO" in leg["strategy"]["note"]
    leg2 = _leg("C", 850.0, -3, 7.09)
    g = ost.build([leg2], stock_positions=[{"symbol": "CAT", "cantidad": 300}])[0]
    assert g["strategy"]["name"] == "Covered call"


def test_el_veredicto_avisa_cuando_la_perdida_no_tiene_tope():
    data = _ana(124.0, "ZONA DE SOBRECOMPRA", "HOLD", 68.0, 0.5, 110.0, 118.0)
    legs = [_leg("P", 116.0, 10, 1.9769, sym="WMT"),
            _leg("C", 127.0, -10, 2.0531, sym="WMT")]
    pos = ost.collapse(legs)[0]
    pos["option"] = op.enrich(pos["option"], underlying_price=124.0, atr=2.0)
    pos["pnl_pct"] = 0.0
    v = vw._compute_position_verdict(data, pos, vw._compute_price_levels(data))
    riesgo = [f for f in v["factors"] if f["name"] == "Riesgo abierto"]
    assert riesgo and riesgo[0]["for_holder"] == "adv"
    txt = vw._generate_position_recommendation(
        "WMT", data, pos, vw._compute_price_levels(data), [], v, None)
    assert "no tiene tope" in txt.lower() or "NO tiene tope" in txt


def test_la_narrativa_describe_el_paquete_no_la_pata():
    data = _ana(760.0, "COMPRA INMINENTE", "HOLD", 38.0, -1.0, 700.0, 740.0)
    pos = ost.collapse([_leg("C", 750.0, 3, 10.0), _leg("C", 850.0, -3, 7.09)])[0]
    pos["option"] = op.enrich(pos["option"], underlying_price=760.0, atr=15.0)
    pos["pnl_pct"] = 0.0
    lv = vw._compute_price_levels(data)
    v = vw._compute_position_verdict(data, pos, lv)
    txt = vw._generate_position_recommendation("CAT", data, pos, lv, [], v, None)
    assert "Bull call spread" in txt and "gana si CAT SUBE" in txt
    assert "Del paquete" in txt
    # y NO la frase de una pata suelta
    assert "Compraste 3 CALLS" not in txt


def test_una_accion_corta_no_se_narra_como_larga():
    """Mismo bug sin opciones de por medio: BRK B -160 acciones. Una lectura
    alcista es MALA para un corto, y lo que cierra un corto es COMPRAR."""
    data = _ana(545.0, "COMPRA FUERTE", "BUY", 25.0, -1.5, 500.0, 520.0)
    pos = {"symbol": "BRK B", "tipo": "STK", "cantidad": -160,
           "costo_promedio": 545.31, "precio_actual": 545.0, "pnl_pct": 0.0}
    lv = vw._compute_price_levels(data)
    v = vw._compute_position_verdict(data, pos, lv)
    assert v["exposure"] == "bajista"
    assert v["fav_score"] == v["bear_score"] and v["adv_score"] == v["bull_score"]
    assert v["verdict"] != "ADD"            # "SUMAR" sobre un corto es absurdo
    txt = vw._generate_position_recommendation("BRK B", data, pos, lv, [], v, None)
    assert "Estas CORTO 160 acciones" in txt
    assert "Entraste en BRK B" not in txt
    assert "CUBRIR" in txt or "CORTO" in txt


def test_una_accion_larga_sigue_sin_exposure():
    """Red de seguridad: el camino normal no se movio."""
    data = _ana(545.0, "COMPRA FUERTE", "BUY", 25.0, -1.5, 500.0, 520.0)
    pos = {"symbol": "BRK B", "tipo": "STK", "cantidad": 160,
           "costo_promedio": 500.0, "precio_actual": 545.0, "pnl_pct": 9.0}
    v = vw._compute_position_verdict(data, pos, vw._compute_price_levels(data))
    assert v["exposure"] is None
    assert v["fav_score"] == v["bull_score"]
    assert v["verdict"] == "ADD"


def test_un_calendar_no_se_inventa_como_vertical():
    """Limite asumido: se agrupa por (subyacente, vencimiento), asi que patas
    de vencimientos distintos quedan separadas en vez de mal clasificadas."""
    legs = [_leg("C", 750.0, 3, 10.0, expiry="20261120"),
            _leg("C", 750.0, -3, 6.0, expiry="20261218")]
    out = ost.collapse(legs)
    assert len(out) == 2
    assert all(not p.get("option", {}).get("is_strategy") for p in out)


# ── 15. El desglose del score se explica solo ────────────────────────
# El panel mostraba una etiqueta, unos puntos y el "por que" escondido en un
# tooltip (invisible en tactil). Ahora cada componente viaja con lo necesario
# para explicarse: que mide, de que numeros sale y que NO es.

def _analisis_puntuable():
    """Analisis sintetico que pasa la elegibilidad de _score_stock."""
    n = 300
    ohlc = [{"time": f"2026-{(i % 12) + 1:02d}-15", "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0} for i in range(n)]
    return {
        "signal": "BUY", "signal_label": "COMPRA FUERTE", "strength": 4.3,
        "conditions_met": 3, "price": 100.0, "rsi_ok": True,
        "macd_detail": "hist=-1.0 hace3r=-2.0 PISO CONFIRMADO",
        "rsi_detail": "RSI=28.3 SOBREVENTA", "konc_detail": "marron=14 media=47",
        "values": {"rsi": 28.3},
        "backtest": {"confidence": 61, "buy_win_rate": .67, "buy_expectancy": 4.17,
                     "buy_profit_factor": 4.79, "buy_count": 14, "buy_count_trend": 14,
                     "buy_win_rate_trend": .7, "buy_avg_win": 7.9, "buy_avg_loss": -3.3,
                     "buy_baseline_expectancy": -0.17, "buy_baseline_profit_factor": .93,
                     "buy_baseline_win_rate": .36, "baseline_count": 199},
        "chart": {"ohlc": ohlc, "mas": {"sma200_val": 90.0, "sma100_val": 97.0}},
    }


_SCORE_KEYS = {"fuerza", "edge", "pf", "conf", "wr", "activa", "ma", "trend",
               "figura", "total"}


def test_cada_componente_del_score_se_explica():
    """Sin `key` el front tendria que matchear por la etiqueta en castellano,
    que es exactamente la trampa de subcadenas que este repo ya pago."""
    parts = []
    assert vw._score_stock("TEST", _analisis_puntuable(), parts=parts) is not None
    assert parts, "no se lleno el desglose"
    for p in parts:
        assert p.get("key") in _SCORE_KEYS, f"fila sin key reconocible: {p['lab']}"
        assert p.get("what"), f"{p['key']}: no dice QUE MIDE"
        assert p.get("caveat"), f"{p['key']}: no dice que NO es"
        assert isinstance(p.get("inputs"), list)
    # y los insumos no pueden traer huecos
    for p in parts:
        for x in p["inputs"]:
            assert x["val"] not in (None, ""), f"{p['key']}: insumo vacio {x['lab']}"


def test_los_componentes_con_techo_suman_exactamente_100():
    """El panel decia '/ 100' mientras las filas sumaban hasta 106 con la
    confluencia: el score crudo se pasaba y se recortaba en silencio."""
    parts = []
    vw._score_stock("TEST", _analisis_puntuable(), parts=parts)
    base = [p for p in parts if p["key"] in ("fuerza", "edge", "pf", "conf", "wr", "activa")]
    assert sum(p["max"] for p in base) == 100, [(p["key"], p["max"]) for p in base]
    # los ajustes van sin techo, para que no se sumen a esa escala
    for p in parts:
        if p["key"] in ("ma",):
            continue          # la confluencia si tiene techo propio (6)
        if p["key"] in ("trend", "figura"):
            assert p["max"] is None, f"{p['key']} no deberia tener techo"


def test_el_total_avisa_cuando_recorto():
    a = _analisis_puntuable()
    a["strength"] = 5.1
    parts = []
    vw._score_stock("TEST", a, parts=parts)
    tot = [p for p in parts if p["key"] == "total"][0]
    assert tot["max"] == 100
    assert "ajustes" in tot["why"]
    assert tot["pts"] <= 100


def test_el_ruteo_del_racional_cubre_los_prefijos_que_emite():
    """El router vive en JS (el HTML es compartido con el cloud). Si alguien
    renombra un prefijo del racional, el bullet cae en 'contexto' y deja de
    explicar su componente — esto lo caza."""
    h = vw.DASHBOARD_HTML
    assert "_RAT_ROUTE" in h and "function _ratRoute" in h
    tabla = h[h.index("const _RAT_ROUTE"):h.index("function _ratRoute")]
    for prefijo, destino in [("MACD ", "fuerza"), ("RSI ", "fuerza"),
                             ("Koncorde ", "fuerza"), ("Backtest 5Y:", "edge"),
                             ("Tendencia:", "trend"), ("Media mayor:", "ma"),
                             ("Figura:", "figura"), ("Fibonacci:", "figura")]:
        assert prefijo in tabla, f"el router no conoce '{prefijo}'"
        assert destino in tabla
    # y el generador tiene que seguir emitiendo esos prefijos
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def _generate_rationale")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    for prefijo in ("Backtest 5Y:", "Tendencia:", "Media mayor:", "Figura:", "Fibonacci:"):
        assert prefijo in cuerpo, f"_generate_rationale ya no emite '{prefijo}'"


def test_el_racional_no_se_muestra_dos_veces():
    """Sus bullets viven dentro del componente que alimentan. Repetirlos en un
    bloque suelto era la tercera copia de lo mismo en la misma tarjeta; solo
    las ordenes PENDIENTES lo conservan, porque ahi no hay panel de score."""
    h = vw.DASHBOARD_HTML
    assert h.count("Detalle del Análisis") == 1, "quedo un bloque duplicado"
    assert h.count("scoreBreakdownHTML(") == 4   # 1 definicion + 3 usos
    for sitio in ("scoreBreakdownHTML(rec.score_parts,rec.rationale)",
                  "scoreBreakdownHTML(r.score_parts,r.rationale)"):
        assert sitio in h, sitio


def test_el_score_relajado_dice_que_es_relajado():
    """Un 40 relajado no es comparable con un 40 del ranking completo: su
    techo real es 46 porque no se le miden edge, PF ni win rate."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def compute_top3")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    assert "El techo real de este score es 46" in cuerpo
    assert '"key": "fuerza"' in cuerpo and '"key": "total"' in cuerpo


def test_el_desglose_no_puede_romper_el_score():
    """Un simbolo SIN trades historicos tiene expectancy/pf/avg_win en None —
    el caso mas comun, no un borde. Un `float(None)` en los insumos tiraba
    _score_stock, y como el cloud envuelve compute_top3 en un try que devuelve
    [], UNA excepcion dejaba Top Recomendaciones VACIO con 99 analisis sanos
    en el cache. Caso real en produccion."""
    a = _analisis_puntuable()
    a["backtest"] = {"confidence": 0}          # backtest vacio: todo None
    parts = []
    sc = vw._score_stock("TEST", a, parts=parts)   # no debe lanzar
    assert sc is not None and parts
    # y con TODAS las claves explicitamente en None tampoco
    a["backtest"] = {k: None for k in (
        "confidence", "buy_win_rate", "buy_expectancy", "buy_profit_factor",
        "buy_count", "buy_count_trend", "buy_win_rate_trend", "buy_avg_win",
        "buy_avg_loss", "buy_baseline_expectancy", "buy_baseline_profit_factor",
        "buy_baseline_win_rate", "baseline_count")}
    parts2 = []
    assert vw._score_stock("TEST", a, parts=parts2) is not None
    for p in parts2:
        for x in p["inputs"]:
            assert "None" not in str(x["val"]), f"{p['key']}: {x}"


def test_un_simbolo_roto_no_vacia_el_ranking():
    """compute_top3 aisla cada simbolo: el cloud traga la excepcion y devuelve
    [], asi que sin aislamiento un solo symbol defectuoso borra el Top."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index("def compute_top3")
    cuerpo = src[i:src.index("\ndef ", i + 10)]
    j = cuerpo.index("score = _score_stock(sym, data, min_target_pct, parts=breakdown)")
    # la linea inmediatamente anterior tiene que ser el `try:`
    antes = [l for l in cuerpo[:j].splitlines() if l.strip()][-1]
    assert antes.strip() == "try:", f"la llamada no esta aislada: {antes!r}"
    assert "continue" in cuerpo[j:j + 900]


# ── 18. QA exhaustivo 2026-11 (dinero real) ──────────────────────────
# Clase de bug: un numero EQUIVOCADO mostrado como si fuera correcto. Una
# pantalla en blanco molesta; un signo o una unidad dada vuelta cuesta plata.

def test_la_amplitud_no_invierte_las_zonas():
    """`_breadth_from_results` contaba por substring: "SOBRECOMPRA" contiene
    "COMPRA" (y es BAJISTA), "SOBREVENTA" contiene "VENTA" (y es ALCISTA). El
    gauge se daba vuelta justo en los extremos — en un selloff medio universo
    queda en SOBREVENTA y marcaba panico maximo al reves."""
    res = {"a": {"signal_label": "ZONA DE SOBREVENTA"},
           "b": {"signal_label": "ZONA DE SOBRECOMPRA"},
           "c": {"signal_label": "COMPRA FUERTE"},
           "d": {"signal_label": "VENTA FUERTE"},
           "e": {"signal_label": "VIRANDO A COMPRA"},
           "f": {"signal_label": "NEUTRAL"}}
    assert vw._breadth_from_results(res) == 60      # a, c, e alcistas de 5
    solo_sobreventa = {k: {"signal_label": "ZONA DE SOBREVENTA"} for k in "abcde"}
    assert vw._breadth_from_results(solo_sobreventa) == 100
    solo_sobrecompra = {k: {"signal_label": "ZONA DE SOBRECOMPRA"} for k in "abcde"}
    assert vw._breadth_from_results(solo_sobrecompra) == 0


def test_un_corto_resta_del_valor_total():
    """IB manda `marketValue` NEGATIVO en un corto y el abs() lo sumaba como
    si fuera un activo: con el BRK B -320 real eso son ~$350k de error."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "portfolio.py")).read()
    i = src.index("def analyze_portfolio")
    cuerpo = src[i:i + 9000]
    assert "valor_neto = _vm_raw" in cuerpo
    assert "total_value += valor_neto" in cuerpo
    assert "total_value += valor_mercado" not in cuerpo, "el total volvio a sumar la magnitud"
    # y el espejo del cloud
    cs = open(os.path.join(os.path.dirname(__file__), "..", "cloud", "server.py")).read()
    assert "total_value += valor_neto" in cs
    assert "total_value += valor_mercado" not in cs


def test_la_prima_de_una_opcion_no_se_multiplica_por_cien():
    """`averageCost` de una opcion viene POR CONTRATO y `marketPrice` POR
    ACCION: copiar uno en el otro daba "Prima $14.10 / Prima hoy $1410.00"."""
    for f in ("portfolio.py", "cloud/server.py"):
        src = open(os.path.join(os.path.dirname(__file__), "..", f)).read()
        assert "precio_actual = costo_prom\n" not in src, f"{f}: fallback sin multiplicador"
        assert "_mult" in src or "_mult_pre" in src, f


def test_el_pnl_que_decide_no_puede_degenerar():
    """pnl_pct se divide por el costo NETO: en una estrategia a credito tiende
    a cero y explota (+142% en el collar WMT real) disparando "TOMAR
    GANANCIAS". La decision usa el P&L contra el capital en riesgo."""
    import option_position as op
    import option_strategy as os_

    def pata(right, qty, strike, prima, pnl):
        # `costo_promedio` POR CONTRATO: es como lo manda IB (averageCost) y
        # como lo lee option_position.describe, que divide por el multiplicador.
        p = {"symbol": "W", "tipo": "OPT", "cantidad": qty,
             "costo_promedio": prima * 100, "precio_actual": prima,
             "right": right, "strike": strike, "expiry": "20261120",
             "multiplier": "100", "pnl": pnl, "pnl_pct": 0.0,
             "valor_mercado": abs(qty) * prima * 100,
             "costo_total": abs(qty) * prima * 100}
        p["option"] = op.describe(p)
        return p

    # riesgo ACOTADO. La invariante, no un numero magico: en un DEBITO puro el
    # capital en riesgo ES el debito pagado, asi que los dos porcentajes tienen
    # que COINCIDIR. Un test contra una constante no caza un factor 100 si el
    # fixture no es como IB manda los datos — paso exactamente eso: el spread
    # de CAT mostro -0.96% en produccion donde debia decir -96.05%.
    spread = [p for p in os_.collapse([pata("C", 3, 750, 20.0, 900.0),
                                       pata("C", -3, 850, 8.0, -300.0)])
              if p.get("strategy")][0]
    st = spread["strategy"]
    assert st["max_loss"] is not None
    # el capital en riesgo y el costo del paquete son la misma escala
    assert abs(abs(st["max_loss"]) - spread["costo_total"]) < 0.01, (
        st["max_loss"], spread["costo_total"])
    assert abs(spread["pnl_vs_risk_pct"] - spread["pnl_pct"]) < 0.5, (
        spread["pnl_vs_risk_pct"], spread["pnl_pct"])

    # riesgo ABIERTO: no hay capital contra el cual medir -> None, y el
    # veredicto se neutraliza en vez de inventar un porcentaje
    collar = [p for p in os_.collapse([pata("P", 7, 116, 3.10, 200.0),
                                       pata("C", -7, 127, 2.80, 100.0)])
              if p.get("strategy")][0]
    assert collar["strategy"]["loss_unbounded"] is True
    assert collar["pnl_vs_risk_pct"] is None
    assert collar["pnl_pct"] > 80, "el caso peligroso es justo este"
    src = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    i = src.index('_pnl_dec = pos.get("pnl_vs_risk_pct")')
    assert "loss_unbounded" in src[i:i + 700]
    # ninguna rama de decision puede volver a mirar pnl_pct crudo
    j = src.index('headline = "TOMAR GANANCIAS"')
    assert "_pnl_dec >= 80" in src[j - 200:j + 80], src[j - 200:j + 80]


def test_el_signo_del_stop_se_deriva_no_se_escribe():
    """Con lectura bajista el stop va ARRIBA del precio: el '-' hardcodeado
    decia "-4.2%" sobre un nivel 4.2% mas alto, con BAJISTA al lado."""
    h = vw.DASHBOARD_HTML
    assert "Math.abs(pl.stop_loss-price)" not in h
    assert "Math.abs(plm.stop_loss-" not in h
    assert "(stopDist>=0?'+':'')" in h


def test_el_chip_de_objetivo_usa_el_helper_direccional():
    h = vw.DASHBOARD_HTML
    i = h.index("function recObjetivo")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "_labelIsBearish(sl)" in cuerpo
    assert "indexOf('VENTA')" not in cuerpo, "volvio la trampa de subcadenas"


def test_la_prima_viva_se_resuelve_igual_en_local_y_cloud():
    """La fila cruda de updatePortfolio guarda el precio como `precio_mercado`;
    el local lo buscaba como `marketPrice` y premium_now quedaba None siempre."""
    import option_position as op
    base = {"symbol": "T", "tipo": "OPT", "cantidad": 1, "costo_promedio": 500.0,
            "right": "C", "strike": 100.0, "expiry": "20270115", "multiplier": "100"}
    for clave in ("precio_actual", "marketPrice", "precio_mercado"):
        d = op.describe({**base, clave: 5.0})
        assert d and d.get("premium_now") == 5.0, clave


def test_sin_analisis_no_se_muestra_un_veredicto():
    """Una posicion cuyo simbolo no esta en el universo escaneado llega SIN
    analisis, y el default `||'HOLD'` la mostraba con badge HOLD: se lee como
    "el sistema lo evaluo y dice mantener". Caso real cazado en produccion con
    dinero puesto: GOOG ($92.652), SPCX e IBIT, 3 de 12 posiciones."""
    h = vw.DASHBOARD_HTML
    assert "function _sinAnalisis" in h
    # el chip del indice y la ficha tienen que ramificar por ahi
    for ancla in ("let nd=_sinAnalisis(deep);", "let noAnal=_sinAnalisis(rec);"):
        assert ancla in h, ancla
    assert "'SIN ANÁLISIS'" in h
    # y ninguna de las dos puede volver a etiquetar con el default a secas
    assert "let label=_portVerdictLabel(deep.verdict||'HOLD');" not in h
    assert "let vlabel=_portVerdictLabel(verdict);" not in h
    # el cuerpo explica por que, en vez de quedar mudo
    i = h.index("Sin análisis para esta posición")
    # la frase viaja partida entre dos literales JS: se busca el trozo final
    assert "lo evaluó" in h[i:i + 1200]
    assert "no está en el universo" in h[i:i + 1200]


def test_el_porcentaje_de_pnl_no_se_muestra_cuando_degenera():
    """Caso real en pantalla: el collar de WMT marcaba -6690.9% porque su
    costo neto es casi cero. Se lee como catastrofe y no significa nada; los
    dolares si son verdad."""
    h = vw.DASHBOARD_HTML
    assert "function _pnlPctTxt" in h
    i = h.index("function _pnlPctTxt")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "pnl_vs_risk_pct" in cuerpo, "no prefiere el P&L contra el capital en riesgo"
    assert "Math.abs(pct)>500" in cuerpo, "no detecta el cociente degenerado"
    # las dos superficies (chip del indice y ficha) tienen que usarlo
    assert "_pnlPctTxt(p)" in h and "_pnlPctTxt(pos)" in h
    # y ninguna puede volver a imprimir pnl_pct crudo en el chip
    j = h.index('class="pi-pnl"')
    assert "pnlPct.toFixed(1)" not in h[j:j + 400]


# ── 18. EL LOG DEL BRIDGE DICE LO QUE PASO ───────────────────────────
# Los tres defectos de abajo no movian un solo numero del dashboard: mentian
# en la consola del bridge, que es lo unico que se mira para saber si el
# sistema esta vivo. Un resumen que dice "0 BUY" cuando hubo senales, o
# "timeout" cuando el ticker no existe, manda a buscar el problema al lugar
# equivocado — y el ticker muerto SI sacaba un simbolo del universo.

import bridge.main as bmain


def test_las_dos_listas_de_acciones_son_la_misma():
    """scanner.FALLBACK_STOCKS y su copia del bridge son universos paralelos:
    si divergen, el local y el cloud escanean cosas distintas y el usuario ve
    dos tablas que no coinciden sin ninguna explicacion. (Los ETFs si difieren
    a proposito: el bridge no cubre los de cripto — ver IBIT en CLAUDE.md.)"""
    import scanner
    assert scanner.FALLBACK_STOCKS == bmain.FALLBACK_STOCKS
    assert len(set(scanner.FALLBACK_STOCKS)) == len(scanner.FALLBACK_STOCKS), "ticker repetido"


def test_el_ticker_de_marsh_mclennan_esta_vivo():
    """MMC dejo de existir (Marsh & McLennan cotiza MRSH): IB contestaba
    'error 200 - no se encuentra definicion del activo' todos los ciclos y
    yfinance devolvia 0 filas, asi que el simbolo nunca se analizaba."""
    import scanner
    assert "MRSH" in scanner.FALLBACK_STOCKS
    assert "MMC" not in scanner.FALLBACK_STOCKS
    assert "MMC" not in bmain.FALLBACK_STOCKS


def test_el_resumen_cuenta_el_ciclo_entero_no_el_ultimo_lote():
    """Se contaba sobre el buffer del lote, que se vacia cada 10 simbolos: con
    103 acciones el resumen describia las ultimas 3, y daba 0 BUY / 0 SELL
    fijo en cuanto el cache horario ya tenia todo vigente."""
    acciones = {f"S{i}": {"signal": "HOLD"} for i in range(100)}
    acciones["S3"] = {"signal": "BUY"}      # en un lote YA despachado
    acciones["S101"] = {"signal": "SELL"}   # en la cola
    etfs = {"SPY": {"signal": "BUY"}}       # los ETFs nunca entraban en la cuenta

    assert bmain.count_signals(acciones, etfs) == (2, 1, 102)
    # un ciclo enteramente reusado del cache sigue reportando sus senales
    assert bmain.count_signals(acciones, etfs)[0] == 2
    assert bmain.count_signals({}, {}) == (0, 0, 0)
    assert bmain.count_signals(None, {"X": {"signal": "BUY"}}) == (1, 0, 1)


class _FakeIB:
    def __init__(self):
        self.hist_done = {}
        self.hist_error = {}


def test_sin_barras_no_es_siempre_un_timeout():
    """'No bars for MMC (timeout after 25s)' mandaba a buscar un problema de
    red: con el error 200 el handler marca hist_done al instante y el loop
    sale en menos de un segundo. El sintoma real es el simbolo."""
    app = _FakeIB()

    app.hist_done[1], app.hist_error[1] = True, 200
    assert "error 200" in bmain.no_bars_reason(app, 1, 25)
    assert "timeout" not in bmain.no_bars_reason(app, 1, 25)

    app.hist_done[2], app.hist_error[2] = True, 162
    assert "error 162" in bmain.no_bars_reason(app, 2, 25)

    app.hist_done[3] = True                     # respondio, sin barras y sin error
    assert "sin barras" in bmain.no_bars_reason(app, 3, 25)

    assert "timeout after 25s" == bmain.no_bars_reason(app, 99, 25)   # nunca contesto


def test_el_2100_propio_se_calla_pero_el_ajeno_no():
    """IB contesta 2100 a nuestra propia reqAccountUpdates(False) y no es una
    falla. Pero manda el MISMO codigo cuando otro cliente API pisa la
    suscripcion de cuenta, y ahi la cartera deja de actualizarse en silencio:
    meterlo en la lista de ignorados taparia justo el caso que hay que ver."""
    import time as _t
    app = bmain.BridgeIB()
    vistos = []
    orig, bmain.log = bmain.log, lambda msg, *a, **k: vistos.append(msg)
    try:
        app.account_unsub_at = _t.time()        # como si acabaramos de darnos de baja
        app.error(-1, 2100, "El cliente API ha sido dado de baja...")
        assert vistos == [], "silencio el 2100 propio"

        app.account_unsub_at = 0.0              # nadie se dio de baja aca
        app.error(-1, 2100, "El cliente API ha sido dado de baja...")
        assert len(vistos) == 1, "un 2100 ajeno tiene que verse"

        app.error(7, 200, "No se encuentra definicion del activo")
        assert app.hist_done[7] is True and app.hist_error[7] == 200
    finally:
        bmain.log = orig


# ── 19. Concentracion del mercado (cap-weighted vs equal-weight) ─────
# Reemplaza al P/E del grafico de Goldman, que NO se puede reproducir: yfinance
# no da `forwardPE` para ningun ETF de indice, el `trailingPE` que si da ordena
# al REVES (Russell 2000 es el mas caro para Goldman y el mas barato ahi) y es
# un escalar — sin serie no hay percentil, y el percentil es el grafico.

def _serie_par(n=400, seed=3):
    """Dos series de cierres con fechas, como las que se mergean."""
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    fechas = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    a = 100 + np.cumsum(rng.normal(0.08, 1.0, n))
    b = 100 + np.cumsum(rng.normal(0.02, 1.0, n))
    return (pd.DataFrame({"date": fechas, "close": a}),
            pd.DataFrame({"date": fechas, "close": b}))


def _panel_conc():
    """El bloque del panel de valuacion dentro de `scBuild`. Desde que el P/E
    se sumo, CONCENTRACION y P/E comparten ese bloque: misma forma de payload,
    mismo dibujo, una sola copia."""
    h = vw.DASHBOARD_HTML
    i = h.index("} else if(p.n==='conc'||p.n==='pe'){")
    return h[i:h.index("} else { // koncorde", i)]


def test_la_concentracion_alinea_por_fecha_no_por_posicion():
    """Son dos descargas independientes: un feriado o una fila faltante en UNA
    sola desplazaria toda la serie y compararia el SPY de hoy contra el RSP de
    ayer, sin avisar."""
    import market_pulse as mp
    a, b = _serie_par()
    b_hueco = b.drop(index=[10, 150, 300]).reset_index(drop=True)  # faltan 3 ruedas
    orig = mp._download_peer_daily
    try:
        mp._download_peer_daily = lambda symbol=None: b_hueco
        r = mp._concentration(a)
    finally:
        mp._download_peer_daily = orig
    assert r is not None
    # el ratio de hoy tiene que salir de la MISMA fecha en las dos series
    esperado = float(a["close"].iloc[-1]) / float(b_hueco["close"].iloc[-1])
    assert abs(r["ratio"] - round(esperado, 3)) < 0.002, (r["ratio"], esperado)
    assert r["bars"] == len(b_hueco), "no se mergeo por fecha"


def test_cada_percentil_viaja_con_su_ventana():
    """Medido en vivo: el mismo ratio daba percentil 11 contra el ultimo año y
    76 contra cinco. Un percentil sin su ventana al lado no informa."""
    import market_pulse as mp
    a, b = _serie_par()
    orig = mp._download_peer_daily
    try:
        mp._download_peer_daily = lambda symbol=None: b
        r = mp._concentration(a)
    finally:
        mp._download_peer_daily = orig
    assert r and r["percentiles"]
    for p in r["percentiles"]:
        assert p["ventana"] in ("1A", "3A", "5A")
        assert isinstance(p["ruedas"], int) and p["ruedas"] >= 60
        assert 0 <= p["pct"] <= 100
    # y el header del panel las muestra TODAS, no solo una
    cuerpo = _panel_conc()
    assert "cd.pcts" in cuerpo, "el panel tiene que listar las tres ventanas"
    assert "q.ventana" in cuerpo and "q.pct" in cuerpo


def test_cada_ventana_trae_su_rango_para_poder_dibujarla():
    """Feedback que lo origino: "no se entiende la situacion, tiene que haber un
    grafico". Un percentil suelto no se puede dibujar ni leer — hace falta entre
    que dos numeros cae ese porcentaje. El rango ES el eje de las cajas."""
    import market_pulse as mp
    a, b = _serie_par()
    orig = mp._download_peer_daily
    try:
        mp._download_peer_daily = lambda symbol=None: b
        r = mp._concentration(a)
    finally:
        mp._download_peer_daily = orig
    assert r and r["percentiles"]
    for p in r["percentiles"]:
        for k in ("min", "q1", "med", "q3", "max"):
            assert p.get(k) is not None, (p["ventana"], k)
        assert p["min"] <= p["q1"] <= p["med"] <= p["q3"] <= p["max"], p
        # hoy SIEMPRE cae dentro de su propia ventana (es parte de ella)
        assert p["min"] <= r["ratio"] <= p["max"], (p["ventana"], r["ratio"])
    # la serie del panel va INDICE-PARALELA al eje del chart (df_spy es el
    # mismo frame del que sale `ohlc`) y su ultimo valor ES el de hoy
    assert r["serie_chart"] and len(r["serie_chart"]) == len(a)
    assert abs(r["serie_chart"][-1] - r["ratio"]) < 0.002


def test_la_concentracion_es_un_panel_del_stack_no_un_dibujo_al_costado():
    """Feedback que lo origino: "no entiendo bien como se lee eso, y me ensucia
    un poco la parte... no se puede armar algo parecido a esto?" (con el stack
    MACD/RSI/Koncorde a la vista). El recuadro con cajas se retiro: la
    concentracion es un PANEL mas del stack sincronizado, que se lee igual que
    el RSI — misma escala de tiempo, mismo crosshair, valor en el header."""
    h = vw.DASHBOARD_HTML
    # el recuadro ya no existe en ninguna de sus formas
    for muerto in ("_mpConcHTML", "_mpConcSpark", "mp-cbar", "mp-sparkw", "mp-cax"):
        assert muerto not in h, f"quedo vivo el recuadro: {muerto}"
    # el panel se declara en scBuild y se dibuja con la serie del chart
    cuerpo = _panel_conc()
    assert "data.conc" in h and "sc_conc_" in h
    assert "_scLine(times,cd.vals)" in cuerpo, (
        "la serie tiene que ir por el mismo helper que RSI/medias, o no queda "
        "alineada al eje de tiempo")
    assert "n:'conc'" in h, "el panel tiene que ser un spec de scBuild"
    # y SOLO lo pide el pulso: el ratio es del mercado, no del simbolo
    assert h.count("{conc:true}") == 1
    assert "scStackHTML('mp',SC_LEGEND_MP,{conc:true})" in h


def test_la_serie_del_panel_se_recorta_con_la_ventana():
    """`_scLine` zipea por INDICE contra las fechas visibles. Si la serie no se
    recorta como el resto, 1.255 puntos contra un eje de 252 barras dibujan
    2021 sobre fechas de 2026: un grafico plausible y completamente falso — la
    clase de error que este proyecto trata como la peor (un numero equivocado
    que se ve bien). Los cuartiles NO se recortan: son los de la ventana de 5
    años, que es contra lo que se mide el percentil."""
    h = vw.DASHBOARD_HTML
    i = h.index("function scWindowDaily")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "conc:chart.conc" in cuerpo, "el panel quedo fuera del recorte"
    assert "sl(chart.conc.vals,bars)" in cuerpo
    # y los cuartiles se preservan tal cual (Object.assign sobre el original)
    assert "Object.assign({},chart.conc" in cuerpo


def test_el_panel_no_se_dibuja_en_intradia():
    """El ratio es una serie DIARIA. En intradia `/api/bars` no manda `conc`,
    asi que el panel tiene que decirlo en vez de aparecer vacio — mismo trato
    que el Koncorde cuando no llega a sus 255 barras."""
    h = vw.DASHBOARD_HTML
    i = h.index("specs.forEach(s=>{if(s.el&&!s.ok)")
    nota = h[i:i + 500]
    assert "s.n==='conc'" in nota and "DIARIA" in nota


def test_sin_el_par_la_concentracion_se_omite_no_se_inventa():
    import market_pulse as mp
    a, _ = _serie_par()
    orig = mp._download_peer_daily
    try:
        mp._download_peer_daily = lambda symbol=None: None
        assert mp._concentration(a) is None
        # y una serie demasiado corta tampoco produce un percentil de adorno
        import pandas as pd
        corta = pd.DataFrame({"date": ["2026-01-%02d" % (i + 1) for i in range(30)],
                              "close": [100.0] * 30})
        mp._download_peer_daily = lambda symbol=None: corta
        assert mp._concentration(a) is None
    finally:
        mp._download_peer_daily = orig


def test_la_concentracion_es_contexto_no_señal():
    """No puede entrar al veredicto ni al score: no tiene edge medido. Es el
    mismo criterio que la politica de figuras — nada mueve el ranking sin
    evidencia."""
    import market_pulse as mp
    a, b = _serie_par()
    orig = mp._download_peer_daily
    try:
        mp._download_peer_daily = lambda symbol=None: b
        r = mp._concentration(a)
    finally:
        mp._download_peer_daily = orig
    assert "no entra en el veredicto" in r["text"]
    src = open(os.path.join(os.path.dirname(__file__), "..", "market_pulse.py")).read()
    # el veredicto del pulso no puede leer la concentracion
    i = src.index("def _verdict")
    assert "concentration" not in src[i:i + 4000]
    # ni el score del escaner
    vs = open(os.path.join(os.path.dirname(__file__), "..", "vista_web.py")).read()
    j = vs.index("def _score_stock")
    assert "concentration" not in vs[j:vs.index("\ndef ", j + 10)]


def test_la_concentracion_no_se_pinta_como_direccional():
    """Pintar percentil alto en rojo afirma que la concentracion es bajista —
    no esta medido. Ambar = "mirar", no "vender"."""
    cuerpo = _panel_conc()
    for prohibido in ("var(--sell)", "var(--buy)", "#0b7a4b", "#c22436"):
        assert prohibido not in cuerpo, (
            f"la concentracion no puede pintarse verde/rojo sin edge medido "
            f"({prohibido})")
    # las DOS bandas tienen que ser del mismo color: marcan "fuera de la mitad
    # central", no un lado
    import re
    bandas = re.findall(r"color:'(rgba\([^']+\))'", cuerpo)
    assert len(bandas) == 2 and bandas[0] == bandas[1], bandas


# ── 20. P/E historico por accion (valuation.py) ──────────────────────
# Pedido: "el price-earnings ratio en las acciones tambien, ademas de los ETFs,
# para poder tomar decisiones... igual que como lo pusiste en el SPY, con un
# grafico adicional que marque cuando esta por las nubes y cuando no".
# Esto SI se puede y el P/E del indice NO, por una sola razon: una accion
# reporta EPS, asi que su P/E tiene SERIE — y sin serie no hay percentil.

def _pts(*pares):
    return [(f, v) for f, v in pares]


def test_el_pe_sale_de_dividir_precio_por_el_eps_vigente():
    """Y el EPS vigente es el ULTIMO reportado a esa fecha, no el de hoy."""
    import valuation as V
    dates = ["2026-01-05", "2026-03-05", "2026-06-05"]
    closes = [100.0, 120.0, 120.0]
    pts = _pts(("2026-01-01", 10.0), ("2026-04-01", 5.0))
    assert V.pe_series(dates, closes, pts) == [10.0, 12.0, 24.0]


def test_antes_del_primer_reporte_no_hay_pe():
    """Inventar un P/E con un EPS que todavia no existia es lookahead."""
    import valuation as V
    out = V.pe_series(["2025-01-02", "2026-01-02"], [100.0, 100.0],
                      _pts(("2025-06-01", 5.0)))
    assert out[0] is None and out[1] == 20.0


def test_eps_negativo_no_tiene_pe_y_no_se_dibuja_un_numero():
    """Una empresa en perdidas NO tiene P/E. Ni 0, ni un numero grande: hueco."""
    import valuation as V
    out = V.pe_series(["2026-01-02", "2026-06-02"], [50.0, 50.0],
                      _pts(("2025-01-01", 5.0), ("2026-03-01", -2.0)))
    assert out == [10.0, None]


def test_el_pe_de_hoy_es_el_de_la_ultima_barra_no_el_ultimo_valido():
    """Cazado con INTC: mostraba "59.32, p74" con EPS negativo HOY, porque
    tomaba el ultimo valor no-nulo — que podia ser de hace meses. La historia
    se sigue dibujando (es real) pero sin valor ni percentil de hoy."""
    import valuation as V
    dates = [f"2024-{m:02d}-01" for m in range(1, 13)] + \
            [f"2025-{m:02d}-01" for m in range(1, 13)] + \
            [f"2026-{m:02d}-01" for m in range(1, 13)]
    closes = [100.0] * len(dates)
    # EPS positivo hasta 2026, negativo despues
    pts = _pts(("2023-06-01", 5.0), ("2026-02-01", -1.0))
    pan = V.pe_panel(dates, closes, pts)
    if pan is not None:                      # muestra corta: puede no haber panel
        assert pan["vals"][-1] is None
        assert pan["pct"] is None and pan["sin_pe_hoy"] is True
        assert not pan["pcts"], "sin P/E hoy no se publica un percentil de hoy"


def test_el_panel_de_pe_tiene_la_MISMA_forma_que_el_de_concentracion():
    """Comparten dibujo en `scBuild`: si las formas se separan, el panel pasa a
    tener dos implementaciones y una se desincroniza."""
    import valuation as V
    dates = [f"2024-{m:02d}-{d:02d}" for m in range(1, 13) for d in (1, 15)] * 8
    dates = sorted(dates)[:300]
    pan = V.pe_panel(dates, [100.0 + i * 0.1 for i in range(len(dates))],
                     _pts(("2023-01-01", 5.0)))
    assert pan is not None
    for k in ("pair", "vals", "q1", "med", "q3", "pct", "ventana", "ruedas", "pcts"):
        assert k in pan, k
    assert pan["q1"] <= pan["med"] <= pan["q3"]


def test_sin_datos_el_panel_no_se_inventa():
    import valuation as V
    assert V.pe_series([], [], _pts(("2024-01-01", 5.0))) is None
    assert V.pe_series(["2024-01-02"], [10.0], []) is None
    # muestra demasiado corta para que un cuartil signifique algo
    assert V.pe_panel(["2024-01-02"], [10.0], _pts(("2023-01-01", 5.0))) is None


def test_attach_pe_no_rompe_sin_cache_ni_sin_chart():
    """El scan NUNCA espera una descarga de fundamentals: si el EPS todavia no
    esta, `attach_pe` devuelve el analisis intacto y el panel no aparece."""
    import valuation as V
    a = {"chart": {"ohlc": [{"time": "2024-01-02", "close": 10.0}]}}
    assert V.attach_pe(a, "__NO_EXISTE__") is a
    assert "pe" not in a["chart"]
    assert V.attach_pe({}, "AAPL") == {}
    assert V.attach_pe(None, "AAPL") is None


def test_el_panel_de_pe_se_recorta_con_la_ventana():
    """Mismo invariante que la concentracion: `_scLine` zipea por INDICE, asi
    que una serie sin recortar dibuja fechas viejas sobre el eje de hoy."""
    h = vw.DASHBOARD_HTML
    i = h.index("function scWindowDaily")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "pe:chart.pe" in cuerpo and "sl(chart.pe.vals,bars)" in cuerpo


def test_el_pe_va_en_escala_log():
    """Su distribucion es muy asimetrica (NVDA va de 20 a 546 en la misma
    ventana): en lineal el pico aplasta todo. Y en log la lectura es la
    correcta — de 50 a 100 es el mismo salto que de 100 a 200."""
    cuerpo = _panel_conc()
    assert "PriceScaleMode.Logarithmic" in cuerpo
    assert "p.n==='pe'" in cuerpo, "el log tiene que aplicarse SOLO al P/E"


def test_el_panel_solo_se_arma_si_el_simbolo_tiene_serie():
    """Un ETF no reporta EPS y una empresa en perdidas no tiene P/E: en esos
    casos no se estrena un recuadro vacio.

    Este test existia y NO cazo que el panel no apareciera en 3 de las 4
    superficies: comprobaba que la funcion existiera y que se la llamara 4
    veces, no que leyera la misma fuente que el stack que dibuja. Ese segundo
    invariante vive ahora en §23 — el que falta es siempre el que importa.
    """
    h = vw.DASHBOARD_HTML
    assert "function _hasPE(" in h
    assert h.count("{pe:_hasPE(") == 4, "los 4 stacks de acciones"
    # los de ETF no lo piden
    assert "scStackHTML('etf_'+idx,null,{pe:" not in h


def test_analyze_symbol_sigue_devolviendo_analisis_con_y_sin_simbolo():
    """Regresion de un bug propio al sumar el P/E: `analyze_symbol(df)` no
    recibia el simbolo, asi que la linea nueva tiraba NameError DENTRO del
    try/except de la funcion — que loguea y devuelve None. O sea: habria dejado
    TODOS los analisis en None, con el dashboard en blanco y un solo renglon de
    log. El simbolo es opcional a proposito (sin el, el panel no se adjunta),
    para que ningun caller pueda romperse por esto."""
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(5)
    n = 400
    close = 100 + np.cumsum(rng.normal(0.05, 1.0, n))
    df = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d"),
        "open": close + rng.normal(0, .3, n),
        "high": close + abs(rng.normal(0, .8, n)),
        "low": close - abs(rng.normal(0, .8, n)),
        "close": close,
        "volume": rng.integers(1e6, 5e6, n).astype(float),
    })
    for arg in ((), ("__SIN_CACHE__",)):
        out = vw.analyze_symbol(df.copy(), *arg)
        assert isinstance(out, dict) and out.get("signal_label"), (arg, out)


# ── 21. EPS desde SEC EDGAR: tres trampas que no son opcionales ──────
# Pedido: "revisa como podes obtener los pasados, tal como hiciste con los ETF
# y el SPY". La respuesta no estaba en yfinance sino en la fuente: EDGAR
# publica cada EPS reportado con su fecha de presentacion, ~18 años.

def test_dedup_por_PRIMERA_publicacion_no_por_la_ultima():
    """El mismo trimestre aparece muchas veces (el 10-K repite los del año, una
    reexpresion lo vuelve a publicar): AAPL trae 341 registros para 73
    trimestres. Hay que quedarse con el `filed` MAS VIEJO — es cuando el numero
    se SUPO. Con el mas nuevo, la serie usaria cifras reexpresadas años
    despues: lookahead puro."""
    import valuation as V
    rows = [
        {"start": "2024-01-01", "end": "2024-03-31", "val": 1.0, "filed": "2024-05-01"},
        {"start": "2024-01-01", "end": "2024-03-31", "val": 1.1, "filed": "2025-02-01"},
        {"start": "2024-04-01", "end": "2024-06-30", "val": 2.0, "filed": "2024-08-01"},
    ]
    got = V._primera_publicacion(rows, 80, 100)
    assert len(got) == 2
    assert got[("2024-01-01", "2024-03-31")]["val"] == 1.0, "gano la reexpresion"
    assert got[("2024-01-01", "2024-03-31")]["filed"] == "2024-05-01"


def test_solo_entran_periodos_de_la_duracion_pedida():
    """Un anual (365d) colandose entre los trimestres inflaria el TTM."""
    import valuation as V
    rows = [
        {"start": "2024-01-01", "end": "2024-03-31", "val": 1.0, "filed": "2024-05-01"},
        {"start": "2024-01-01", "end": "2024-12-31", "val": 4.0, "filed": "2025-02-01"},
    ]
    assert len(V._primera_publicacion(rows, 80, 100)) == 1
    assert len(V._primera_publicacion(rows, 350, 380)) == 1


def test_el_factor_de_split_solo_cuenta_los_POSTERIORES():
    """EDGAR publica el EPS en acciones DE LA EPOCA y los cierres del chart
    vienen ajustados. El Q3-2008 de AAPL figura en 1.19 y hoy equivale a
    0.0425: 28x, por el 7:1 de 2014 y el 4:1 de 2020. Un split ANTERIOR al
    periodo no corrige nada — ya estaba en el numero reportado."""
    import pandas as pd
    import valuation as V
    sp = pd.Series([7.0, 4.0],
                   index=pd.to_datetime(["2014-06-09", "2020-08-31"]))
    assert V._factor_split(sp, "2008-06-28") == 28.0
    assert V._factor_split(sp, "2016-01-01") == 4.0
    assert V._factor_split(sp, "2025-01-01") == 1.0
    assert V._factor_split(None, "2008-06-28") == 1.0


def test_el_ttm_rige_desde_que_se_publico_el_ultimo_trimestre():
    """La fecha efectiva es el `filed` REAL del cuarto trimestre, no el cierre
    del periodo: por SEC el lag deja de ser un supuesto."""
    import valuation as V
    q = [("2024-03-31", 1.0, "2024-05-01"), ("2024-06-30", 1.0, "2024-08-01"),
         ("2024-09-30", 1.0, "2024-11-01"), ("2024-12-31", 1.0, "2025-02-15")]
    orig = V._sec_quarters
    try:
        V._sec_quarters = lambda s: q
        V.SEC_MIN_TRIM, guardado = 4, V.SEC_MIN_TRIM
        pts = V._eps_from_sec("X", None)
    finally:
        V._sec_quarters = orig
        V.SEC_MIN_TRIM = guardado
    assert pts == [("2025-02-15", 4.0)], pts


def test_la_guarda_rechaza_una_serie_que_no_cierra_contra_la_fuente():
    """Caso REAL: por SEC, BRK B da un TTM de 11.849 contra un trailingEps de
    35.73 — es el EPS de la clase A, que vale ~1500x la B. Sin la guarda el
    panel habria dibujado un P/E de 0.05 en silencio: exactamente "un numero
    equivocado que se ve bien". Sin referencia (yfinance no informa
    trailingEps con EPS negativo) no se puede validar NI invalidar: se acepta,
    y el panel ya trata el EPS negativo como hueco."""
    import valuation as V
    assert V._valida([("2026-01-01", 35.9)], 35.73) is True
    assert V._valida([("2026-01-01", 11849.0)], 35.73) is False
    assert V._valida([("2026-01-01", 8.0)], None) is True      # sin referencia
    assert V._valida([], 10.0) is False                        # sin serie


def test_el_pe_muestra_su_percentil_contra_DOS_ventanas():
    """Con 16 años de historia, un percentil contra todo mide en parte "en que
    año estamos": las valuaciones subieron, asi que casi todo cae en el cuarto
    alto contra 2010-2015. Es el mismo defecto que la concentracion ya
    documenta para su ventana de 5A, y la respuesta es la misma: mostrar mas de
    una. Con historia corta no hay dos ventanas distintas y se muestra una
    sola, no dos iguales."""
    import valuation as V
    n = 2600                                    # ~10 años
    dates = [f"{2016 + i // 252}-{(i % 252) // 21 + 1:02d}-{(i % 21) + 1:02d}"
             for i in range(n)]
    closes = [50.0 + i * 0.05 for i in range(n)]   # precio subiendo => P/E subiendo
    pan = V.pe_panel(dates, closes, [("2015-01-01", 5.0)])
    assert pan is not None
    vent = [q["ventana"] for q in pan["pcts"]]
    assert vent == ["5A", pan["ventana"]], vent
    assert pan["pcts"][0]["ruedas"] == 1260
    # con la serie corta, una sola
    corto = V.pe_panel(dates[:400], closes[:400], [("2015-01-01", 5.0)])
    assert [q["ventana"] for q in corto["pcts"]] == [corto["ventana"]]


# ── 22. El gate de `validada` es el IC, no el punto estimado ─────────
# Decision del usuario (2026-11) despues de medir la potencia: una figura pesa
# en el score solo si su IC95 de CLUSTERS excluye el cero. Antes se comparaba el
# punto estimado contra +5, y eso dejaba a Bandera alcista —la de mayor edge—
# moviendo el ranking con un IC de [-1.4,+32.0].

def _tier(nm):
    import patterns as P
    c = P._apply_edge_policy([{"name": nm, "priority": 50, "target": 100.0}])
    return (c[0]["tier"], c[0].get("target")) if c else ("DESCARTADA", None)


def test_bandera_alcista_dejo_de_pesar_en_el_score():
    """Tenia el edge mas alto de la tabla (+15.3) y un IC que INCLUYE EL CERO.
    Un punto estimado alto con un IC que toca cero no es evidencia: es una
    muestra chica con dependencia temporal. Baja a contexto y pierde el
    objetivo medido."""
    import patterns as P
    e, ic = P._edge_info("Bandera alcista")
    assert e > P._EDGE_MIN_TARGET, "sigue teniendo el punto estimado alto"
    assert ic[0] <= 0 < ic[1], "su IC tiene que seguir tocando el cero"
    assert _tier("Bandera alcista") == ("contexto", None)


def test_solo_pesan_las_figuras_con_IC_que_excluye_el_cero():
    import patterns as P
    for nm, (edge, ic) in P._EDGE_CI.items():
        if edge <= P._EDGE_MIN_SHOW:
            continue                              # descartadas, otro camino
        tier, target = _tier(nm)
        if ic[0] > 0:
            assert tier == "validada", (nm, ic)
            assert target is not None, f"{nm} validada tiene que conservar objetivo"
        else:
            assert tier == "contexto", (nm, ic)
            assert target is None, f"{nm} de contexto no puede publicar objetivo"


def test_el_punto_estimado_solo_ya_no_alcanza():
    """Guarda contra volver atras: una figura inventada con edge +20 pero IC que
    toca el cero NO puede quedar validada."""
    import patterns as P
    P._EDGE_CI["__TEST__"] = (+20.0, (-1.0, +41.0))
    try:
        assert _tier("__TEST__") == ("contexto", None)
        P._EDGE_CI["__TEST__"] = (+2.0, (+0.4, +3.6))   # chico PERO demostrado
        assert _tier("__TEST__")[0] == "validada"
    finally:
        P._EDGE_CI.pop("__TEST__", None)


def test_las_descartadas_no_cambiaron():
    """El gate nuevo es solo para `validada`. HCH y Bandera bajista siguen
    descartadas por su punto estimado <= -12, y ademas sus IC excluyen el cero
    (son malas de verdad, no ruido)."""
    import patterns as P
    for nm in ("Hombro-cabeza-hombro", "Bandera bajista"):
        e, ic = P._edge_info(nm)
        assert e <= P._EDGE_MIN_SHOW and ic[1] < 0, (nm, e, ic)
        assert _tier(nm)[0] == "DESCARTADA"


def test_el_IC_viaja_con_la_figura():
    """Si el score se apoya en el edge, la tarjeta tiene que poder mostrar su
    incertidumbre — igual que el desglose del score muestra sus insumos."""
    import patterns as P
    c = P._apply_edge_policy([{"name": "Triple suelo", "priority": 50, "target": 9.0}])
    assert c[0]["edge_ci"] == (+5.4, +21.9)
    c2 = P._apply_edge_policy([{"name": "Doble techo", "priority": 50, "target": 9.0}])
    assert c2[0]["edge_ci"][0] < 0 < c2[0]["edge_ci"][1]


def test_el_tooltip_no_dice_que_una_figura_de_contexto_sea_mala():
    """Desde que el gate es el IC, en `contexto` cae tambien Bandera alcista,
    con edge medido +15.3. El texto viejo decia "su objetivo medido no se
    alcanza mas que el azar" — sobre eso es FALSO. Lo correcto es "no
    demostrado", y con el IC al lado."""
    h = vw.DASHBOARD_HTML
    i = h.index("function figChips")
    cuerpo = h[i:h.index("\nfunction ", i + 10)]
    assert "no se alcanza mas que el azar" not in cuerpo, (
        "vuelve a afirmar que una figura de contexto es mala")
    assert "NO esta demostrado" in cuerpo
    assert "edge_ci" in cuerpo, "el IC tiene que mostrarse al lado del edge"
    assert "EXCLUYE el cero" in cuerpo, "la validada tiene que decir por que lo es"


def test_el_IC_llega_al_payload_del_analisis():
    """Si la tarjeta lo muestra, el server lo tiene que mandar."""
    import json
    import patterns as P
    c = P._apply_edge_policy([{"name": "Bandera alcista", "priority": 50,
                               "target": 10.0, "text": "x"}])
    assert c and "edge_ci" in c[0]
    json.dumps(c[0])        # serializable tal cual viaja en /api/data


# ── 23. El panel de P/E llega a las 4 superficies ────────────────────
# BUG (2026-11, reportado mirando la pantalla): el panel solo aparecia en el
# Escaner. `_hasPE` preguntaba por `r.chart` mientras el stack dibujaba desde
# `_data.results[sym].chart`; los payloads de `compute_top3` y de la ficha de
# cartera NO llevan `chart` (mandan `chart_ohlc`/`chart_macd`/... ya
# sliceados), asi que daba SIEMPRE false en Top Recomendaciones, Mi Cartera y
# Ordenes pendientes — con el dato ahi al lado. Mismo defecto que
# `universe_items` documenta del lado del server: dos lectores del mismo
# estado que no coinciden sobre la fuente de verdad.

def test_pedir_el_panel_y_dibujarlo_salen_de_la_misma_fuente():
    h = vw.DASHBOARD_HTML
    assert "function _chartFor(" in h
    # `_hasPE` no puede volver a leer `rec.chart` por su cuenta
    linea = [l for l in h.split("\n") if l.startswith("function _hasPE(")]
    assert len(linea) == 1, linea
    assert "_chartFor(" in linea[0], linea[0]
    # y nadie puede reconstruir el chart a mano otra vez
    assert "if(!ch&&rec.chart_ohlc)" not in h
    # los 6 stacks que dibujan (escaner acciones/ETF, recs acciones/ETF,
    # cartera y pendientes) toman el chart del helper — desde 2026-12 tambien
    # los dos escaneres, porque la fila ya no trae el chart (ver chart_lite)
    assert h.count("let ch=_chartFor(") == 6


def test_los_cuatro_stacks_de_accion_piden_el_panel_con_su_simbolo():
    """Con la firma vieja (`_hasPE(rec)`) el panel no se estrenaba. Cada sitio
    tiene que pasar el simbolo del SUBYACENTE — en Mi Cartera `sym` es la
    clave OCC del contrato, que no es un simbolo de chart."""
    h = vw.DASHBOARD_HTML
    esperados = [
        "scStackHTML('scan_'+idx,null,{pe:_hasPE(sym,r)})",
        "scStackHTML('rec_'+i,SC_LEGEND_REC,{pe:_hasPE(r.symbol,r)})",
        "scStackHTML('port_'+sym,SC_LEGEND_FULL,{pe:_hasPE(p.underlying||p.symbol,rec)})",
        "scStackHTML('pend_'+sym,SC_LEGEND_FULL,{pe:_hasPE(sym,rec)})",
    ]
    for e in esperados:
        assert e in h, e
    # los stacks de ETF NO lo piden: un ETF no reporta EPS
    assert "scStackHTML('etf_'+idx)" in h
    assert "scStackHTML('etfrec_'+i,SC_LEGEND_REC)" in h


def test_el_panel_sliceado_queda_indice_paralelo_al_ohlc():
    """`vals` es indice-paralelo al ohlc. Los payloads de rec y de cartera
    mandan el chart recortado a n_bars: mandar el panel entero dibujaria
    fechas viejas sobre fechas nuevas — un grafico plausible y falso."""
    import valuation as V
    pan = {"pair": "P/E", "vals": list(range(100)), "q1": 1.0, "med": 2.0,
           "q3": 3.0, "pct": 50, "ventana": "5A", "ruedas": 100,
           "pcts": [{"ventana": "5A", "pct": 50, "ruedas": 100}]}
    cut = V.slice_panel(pan, 100 - 90)
    assert len(cut["vals"]) == 90
    assert cut["vals"][0] == 10 and cut["vals"][-1] == 99
    # las bandas y los percentiles describen la historia COMPLETA, no la
    # ventana: es contra eso que se mide "caro". Misma regla que la
    # concentracion con sus cuartiles de 5 años.
    for k in ("q1", "med", "q3", "pct", "ruedas", "pcts"):
        assert cut[k] == pan[k], k
    assert pan["vals"] == list(range(100)), "no puede mutar el panel original"
    assert V.slice_panel(pan, 0) is pan
    assert V.slice_panel(None, 10) is None
    assert V.slice_panel(pan, 500) is None


def test_el_adjunto_se_reintenta_al_servir():
    """`attach_pe` corre al INGERIR, que es un instante: con el cache de EPS
    frio ese analisis se queda sin panel hasta el proximo lote del bridge (una
    hora por el gate horario, o nunca si el bridge esta caido). En el cloud es
    la REGLA: sin disco, cada deploy arranca con el cache vacio mientras el
    store se restaura de Postgres sin `pe`."""
    import valuation as V
    ohlc = [{"time": f"2026-01-{i + 1:02d}", "close": 100.0} for i in range(28)]
    an = {"chart": {"ohlc": ohlc}}
    # cache frio: no adjunta nada y no rompe
    assert V.ensure_pe(an, "__NOEXISTE__") is an
    assert "pe" not in an["chart"]
    # con un panel ya puesto no vuelve a calcular
    an["chart"]["pe"] = {"vals": [1.0]}
    marca = an["chart"]["pe"]
    assert V.ensure_pe(an, "__NOEXISTE__")["chart"]["pe"] is marca
    assert V.ensure_pe(None, "X") is None


def test_universe_items_repara_el_analisis_que_llego_sin_panel():
    """Es el chokepoint de los DOS lectores del cache (tabla y compute_top3),
    local y cloud: con el panel reparado aca aparece en el refresco siguiente,
    sin esperar un lote nuevo del bridge."""
    import valuation as V
    ohlc = [{"time": f"2026-02-{i + 1:02d}", "close": 100.0 + i}
            for i in range(28)]
    an = {"as_of": ohlc[-1]["time"], "chart": {"ohlc": ohlc}}
    llamadas = []
    orig = V.ensure_pe
    V.ensure_pe = lambda a, s: (llamadas.append(s), orig(a, s))[1]
    try:
        items = list(vw.universe_items({"ZZZ": an}, ["ZZZ"]))
    finally:
        V.ensure_pe = orig
    assert llamadas == ["ZZZ"], llamadas
    assert items[0][1] is an, "no puede cambiar el analisis que devuelve"


def test_rec_y_cartera_llevan_el_panel_en_su_payload():
    """Cuando el simbolo no esta en el cache del escaner el stack cae al chart
    pre-sliceado del payload. Si el panel no viaja ahi, el fallback dibuja un
    stack sin P/E y `_hasPE` tiene que dar false — nunca un panel vacio."""
    raiz = os.path.join(os.path.dirname(__file__), "..")
    src = open(os.path.join(raiz, "vista_web.py")).read()
    assert src.count('"chart_pe": valuation.slice_panel(') == 2, "top3 + cartera"
    cloud = open(os.path.join(raiz, "cloud", "server.py")).read()
    assert cloud.count('"chart_pe": valuation.slice_panel(') == 1
    # y el fallback del JS lo pasa al stack
    assert "pe:rec.chart_pe||null" in vw.DASHBOARD_HTML


def test_el_warmer_reintenta_rapido_si_el_universo_esta_vacio():
    """En el cloud el thread arranca al IMPORTAR el modulo, antes de que
    `_restore_stores` llene `user_data`: la primera pasada ve el universo
    vacio. Con una sola espera de 10 minutos el panel de P/E no se estrenaba
    hasta pasado ese rato despues de cada deploy — y un panel que no aparece
    es indistinguible de uno roto. `enrichment.py` ya tenia este reintento
    corto; este modulo no lo habia copiado."""
    import threading
    import valuation as V
    assert V.SLEEP_VACIO_S <= 60 < V.SLEEP_OK_S

    class _Reloj:
        def __init__(self):
            self.esperas = []
            self.listo = threading.Event()
            self.parar = threading.Event()

        def sleep(self, v):
            self.esperas.append(v)
            if len(self.esperas) >= 2:
                self.listo.set()
                self.parar.wait(5)      # parkea el thread sin traceback
            # (con el universo vacio no hay pausas de rate-limit: todas las
            #  esperas que llegan aca son las de ENTRE pasadas)

        def time(self):
            return 0.0

    reloj, real = _Reloj(), V.time
    real_sleep = V.offhub.sleep
    V.time = reloj
    V.offhub.sleep = reloj.sleep    # las esperas del warmer pasan por offhub
    try:
        V.start_background(lambda: [], persist_path=None)
        assert reloj.listo.wait(5), "el warmer no completo dos pasadas"
        assert reloj.esperas == [V.SLEEP_VACIO_S] * len(reloj.esperas), reloj.esperas
    finally:
        reloj.parar.set()
        V.time = real
        V.offhub.sleep = real_sleep


def test_el_estado_del_cache_de_EPS_se_puede_ver_desde_afuera():
    """`/health` no pide login, asi que contesta "el panel no aparece: ¿esta
    frio el cache o esta roto?" sin credenciales. Ya costo tiempo dos veces no
    poder distinguirlo."""
    import valuation as V
    st = V.cache_state()
    assert set(st) == {"simbolos", "con_eps"}
    assert isinstance(st["simbolos"], int) and isinstance(st["con_eps"], int)
    assert st["con_eps"] <= st["simbolos"]
    raiz = os.path.join(os.path.dirname(__file__), "..")
    cloud = open(os.path.join(raiz, "cloud", "server.py")).read()
    assert '"valuation": dict(valuation.cache_state(),' in cloud


def test_la_inyeccion_del_cloud_sigue_encontrando_sus_anclas():
    """`_inject_cloud_setup_tab` empalma el tab "Conectar TWS" y el de feedback
    dentro del MISMO `DASHBOARD_HTML` del local, por `.replace()` sobre anclas
    literales. CLAUDE.md ya lo marca como gotcha: un ancla obsoleta es un
    no-op SILENCIOSO (ya pasó una vez — el commit del Pulso movió una línea de
    `switchTab` y el tab dejó de inicializarse). Cada edición del template
    puede romperlo y el local no se entera.

    Corre la inyección de verdad, extrayendo las funciones del archivo sin
    importar `cloud/server.py` (que necesita Postgres)."""
    import ast
    raiz = os.path.join(os.path.dirname(__file__), "..")
    src = open(os.path.join(raiz, "cloud", "server.py")).read()
    mod = ast.parse(src)
    quiero = {"_replace_once", "_inject_cloud_setup_tab"}
    trozos = [ast.get_source_segment(src, n) for n in mod.body
              if isinstance(n, ast.FunctionDef) and n.name in quiero]
    assert trozos, "no se encontro _inject_cloud_setup_tab"
    ns = {}
    exec("\n\n".join(trozos), ns)
    out = ns["_inject_cloud_setup_tab"](vw.DASHBOARD_HTML)   # lanza si un ancla falta
    assert len(out) > len(vw.DASHBOARD_HTML), "la inyeccion no agrego nada"
    assert "Conectar TWS" in out


def test_el_cache_de_EPS_viaja_entero_y_conserva_su_ts():
    """El `ts` tiene que viajar: es lo que hace que el TTL de 7 dias siga
    valiendo despues de restaurar. Sin el, o se re-baja todo (y no sirvio de
    nada) o no se re-baja nunca."""
    import valuation as V
    guardado = dict(V._mem)
    try:
        V._mem.clear()
        V._mem["ZZZ"] = {"ts": 12345.0, "src": "sec", "pts": [["2020-01-01", 2.5]]}
        blob = V.export_cache()
        assert blob["ZZZ"]["ts"] == 12345.0
        V._mem.clear()
        assert V.import_cache(blob) == 1
        assert V._mem["ZZZ"]["ts"] == 12345.0
        # basura: se ignora, no rompe ni entra
        assert V.import_cache({"A": "texto", "B": {"sin": "ts"}}) == 0
        assert V.import_cache(None) == 0
    finally:
        V._mem.clear()
        V._mem.update(guardado)


def test_el_cache_de_EPS_sobrevive_al_deploy():
    """Railway no tiene disco, asi que sin persistir en Postgres el cache se
    rehace entero en cada deploy. Medido contra /health en produccion: el
    warmer avanza a ~3 s por simbolo (varias requests a SEC y a yfinance por
    cada uno), o sea ~5 minutos para el universo — y en ese rato el panel de
    P/E no esta, que desde la pantalla es indistinguible de estar roto."""
    raiz = os.path.join(os.path.dirname(__file__), "..")
    dbsrc = open(os.path.join(raiz, "cloud", "db.py")).read()
    assert "CREATE TABLE IF NOT EXISTS app_cache" in dbsrc
    assert "def save_app_cache" in dbsrc and "def get_app_cache" in dbsrc
    srv = open(os.path.join(raiz, "cloud", "server.py")).read()
    assert "_valuation_restore()" in srv
    assert "on_save=_valuation_persist" in srv
    assert 'db.get_app_cache("valuation_eps")' in srv
    assert 'db.save_app_cache("valuation_eps"' in srv
    # /health dice CUANTOS trajo el restore: sin ese numero la persistencia se
    # puede dar por funcionando sin estarlo, que fue justo lo que paso con la
    # primera version (guardaba solo al terminar la pasada y nunca llegaba).
    assert "restaurados=_valuation_restaurados" in srv
    assert "_valuation_restaurados = valuation.import_cache(" in srv


def test_el_warmer_guarda_DE_A_POCO_no_solo_al_final():
    """Guardar solo al terminar la pasada no sirve: la pasada son ~5 minutos y
    en el cloud el contenedor se reinicia justo ahi (un deploy), asi que el
    guardado final casi nunca ocurria. Medido en produccion: despues de dos
    deploys seguidos el restore trajo 0 simbolos y el panel arranco frio
    igual, que es el sintoma que se queria eliminar."""
    import threading
    import valuation as V
    vistos, bajados = [], []

    class _Reloj:
        def __init__(self):
            self.listo = threading.Event()
            self.parar = threading.Event()

        def sleep(self, v):
            if v >= V.SLEEP_VACIO_S:     # espera ENTRE pasadas, no el rate-limit
                self.listo.set()
                self.parar.wait(5)

        def time(self):
            return 0.0

    reloj = _Reloj()
    # mas simbolos que PERSIST_CADA: tiene que guardar ANTES de terminar
    universo = [f"__T{i}__" for i in range(V.PERSIST_CADA * 2 + 3)]
    cortes = []
    real_time, real_fetch = V.time, V.fetch_into_cache
    real_sleep = V.offhub.sleep
    V.time = reloj
    V.offhub.sleep = reloj.sleep    # las esperas del warmer pasan por offhub
    V.fetch_into_cache = lambda sym: bajados.append(sym)
    try:
        V.start_background(lambda: list(universo), persist_path=None,
                           on_save=lambda d: (vistos.append(d),
                                              cortes.append(len(bajados)))[0])
        assert reloj.listo.wait(5), "el warmer no completo una pasada"
        assert bajados == universo, bajados[:5]
        # dos guardados intermedios + el final, y los intermedios ocurren
        # mientras todavia faltaban simbolos por bajar
        assert cortes == [V.PERSIST_CADA, V.PERSIST_CADA * 2, len(universo)], cortes
        assert all(isinstance(v, dict) for v in vistos)
    finally:
        reloj.parar.set()
        V.time, V.fetch_into_cache = real_time, real_fetch
        V.offhub.sleep = real_sleep


def test_no_guarda_dos_veces_el_ultimo_tramo():
    """Con un universo multiplo exacto de PERSIST_CADA el guardado final ya
    ocurrio dentro del loop: repetirlo es un upsert de mas por pasada."""
    import threading
    import valuation as V
    cortes, bajados = [], []

    class _R:
        def __init__(self):
            self.listo = threading.Event()
            self.parar = threading.Event()

        def sleep(self, v):
            if v >= V.SLEEP_VACIO_S:
                self.listo.set()
                self.parar.wait(5)

        def time(self):
            return 0.0

    r = _R()
    real_time, real_fetch = V.time, V.fetch_into_cache
    real_sleep = V.offhub.sleep
    V.time = r
    V.offhub.sleep = r.sleep    # las esperas del warmer pasan por offhub
    V.fetch_into_cache = lambda sym: bajados.append(sym)
    try:
        V.start_background(lambda: [f"__E{i}__" for i in range(V.PERSIST_CADA)],
                           persist_path=None,
                           on_save=lambda d: cortes.append(len(bajados)))
        assert r.listo.wait(5)
        assert cortes == [V.PERSIST_CADA], cortes
    finally:
        r.parar.set()
        V.time, V.fetch_into_cache = real_time, real_fetch
        V.offhub.sleep = real_sleep


def test_ninguna_lectura_de_la_db_indexa_la_fila_por_numero():
    """`get_conn` usa `cursor_factory=RealDictCursor`: cada fila es un DICT,
    asi que `row[0]` no es "la primera columna" sino `KeyError: 0`.

    Costo real: `get_app_cache` indexaba por numero, el restore del cache de
    EPS lanzaba, el `try/except` lo tragaba en un log que nadie ve, y desde
    afuera se veia `restaurados: 0` — identico a "no habia nada guardado".
    Perseguimos el lado de la ESCRITURA dos veces antes de mirar el de la
    lectura. Todas las demas lecturas del archivo indexan por nombre."""
    import ast
    raiz = os.path.join(os.path.dirname(__file__), "..")
    src = open(os.path.join(raiz, "cloud", "db.py")).read()
    assert "RealDictCursor" in src, "si cambia el cursor, este test deja de aplicar"

    malas = []
    for n in ast.walk(ast.parse(src)):
        # row[0] / cur.fetchone()[0] / fila[1] ... cualquier indice entero
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) \
                and isinstance(n.slice.value, int):
            malas.append(ast.get_source_segment(src, n))
    assert not malas, f"filas indexadas por numero con RealDictCursor: {malas}"


# ── 24. "¿esto esta vivo?" y "¿por que 0/3?" ─────────────────────────
# Dos reportes del usuario sobre la misma tarjeta (Pulso del SPY): las
# condiciones en 0/3 parecian un contador roto, y no habia forma de saber si
# lo que estaba viendo era de recien o de hace tres dias.

def _raiz():
    return os.path.join(os.path.dirname(__file__), "..")


def test_la_marca_de_tiempo_viaja_como_EPOCH_no_solo_como_hora():
    """`last_update`/`updated` son "HH:MM:SS" en la hora LOCAL DEL SERVIDOR, y
    eso no contesta "¿esto esta vivo?": sin fecha, una pagina de hace tres dias
    se ve igual que una de recien, y en el cloud el contenedor corre en UTC,
    asi que el numero no es la hora de nadie que lo lea. Con el epoch el
    navegador lo pasa a SU huso y puede decir la EDAD, que es la pregunta."""
    src = open(os.path.join(_raiz(), "vista_web.py")).read()
    assert src.count('"last_update_ts": lu_ts,') == 2, "acciones + ETFs"
    cloud = open(os.path.join(_raiz(), "cloud", "server.py")).read()
    assert cloud.count('"last_update_ts": store.get("last_update_ts", 0) or 0,') == 4
    # y se setea en TODOS los puntos donde se setea la hora, o queda vieja
    assert (cloud.count('store["last_update"] = datetime.now()')
            == cloud.count('store["last_update_ts"] = time.time()'))
    mp = open(os.path.join(_raiz(), "market_pulse.py")).read()
    assert '"updated_ts": time.time(),' in mp


def test_la_edad_se_muestra_y_lo_viejo_se_marca():
    """`_fmtUpd` es el unico formateador: el pie y el pulso lo comparten, asi
    que no pueden decir cosas distintas sobre la misma pregunta."""
    h = vw.DASHBOARD_HTML
    assert "function _fmtUpd(" in h and "function _fmtAge(" in h
    assert h.count("_fmtUpd(") >= 3, "definicion + pie + pulso"
    assert '_fmtUpd(data.last_update_ts,data.last_update)' in h, "el pie lo usa"
    assert "_fmtUpd(d.updated_ts," in h, "el pulso lo usa"
    # la FECHA solo aparece cuando no es hoy (en el caso normal estorba)
    assert "toDateString()" in h
    # y lo viejo se marca, no se muestra igual que lo fresco
    assert "var(--hold)" in h[h.index("function _fmtUpd("):h.index("function _mpChipsHTML(")]


def test_la_marca_de_tiempo_no_se_esconde_en_pantalla_angosta():
    """Estaba en `display:none` bajo 700px — justo el dato que contesta "¿estoy
    viendo algo viejo?" desaparecia en el telefono."""
    h = vw.DASHBOARD_HTML
    assert ".mp-upd{display:none}" not in h
    assert "@media(max-width:700px)" in h


def test_las_condiciones_del_pulso_se_VEN_no_solo_en_un_tooltip():
    """Reporte del usuario: "¿por que todas estas señales de compras y ventas
    estan en cero cuando realmente no lo estan?". El 0/3 era correcto — SPY con
    RSI 31 (pide <30), MACD negativo pero aun cayendo y Koncorde sin girar —
    pero el porque vivia SOLO en el `title` del chip: invisible en tactil, y el
    cuerpo de la tarjeta nunca lo mostraba. Un contador sin su motivo al lado
    se lee como un contador roto."""
    h = vw.DASHBOARD_HTML
    assert "function _mpCondsHTML(" in h and "function _mpCondLado(" in h
    assert "['Sistema',_mpCondsHTML(d)]" in h, "la fila tiene que estar en el cuerpo"
    # y cuando los dos lados dan 0 se dice con palabras que es un estado normal
    cuerpo = h[h.index("function _mpCondsHTML("):h.index("function _mpFiguraHTML(")]
    assert "!b.met&&!s2.met" in cuerpo
    assert "3 de 3" in cuerpo


def test_el_JS_del_dashboard_parsea():
    """`ast.parse` valida el PYTHON y no ve una sola linea del JS, que son
    ~280k caracteres dentro de un raw string. Una comilla de mas deja el
    dashboard entero en blanco con los tests en verde — ya paso al editar
    `_mpHeadInner`. Se saltea si no hay node."""
    import shutil
    import subprocess
    import re
    import tempfile
    if not shutil.which("node"):
        import pytest
        pytest.skip("node no instalado")
    bloques = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                         vw.DASHBOARD_HTML, re.S)
    assert bloques, "no se encontro el <script> del dashboard"
    for b in bloques:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(b)
            ruta = f.name
        r = subprocess.run(["node", "--check", ruta], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[:2000]


def test_cartera_y_trades_tambien_dicen_su_edad():
    """Misma marca que el pie y el pulso, por `_fmtUpd`: una sola funcion para
    una sola pregunta. En Mi Cartera la foto sale del ultimo envio del bridge
    (con el bridge caido la pagina responde igual y los numeros envejecen sin
    que nada lo diga); en Trades, de la sincronizacion de Flex."""
    port = open(os.path.join(_raiz(), "portfolio.py")).read()
    assert 'result["portfolio_ts"] = time.time()' in port
    cloud = open(os.path.join(_raiz(), "cloud", "server.py")).read()
    assert 'store["portfolio_ts"] = time.time()' in cloud
    assert '"portfolio_ts": store.get("portfolio_ts", 0) or 0,' in cloud
    assert 'result["flex_last_update_ts"] = cached["ts"]' in cloud
    vw_src = open(os.path.join(_raiz(), "vista_web.py")).read()
    assert 'result["flex_last_update_ts"] = _mt' in vw_src
    h = vw.DASHBOARD_HTML
    assert "_fmtUpd(d.portfolio_ts,null,900)" in h
    assert "_fmtUpd(data.flex_last_update_ts,null,Infinity)" in h


def test_la_marca_de_trades_es_la_SINCRONIZACION_no_el_recalculo():
    """La lista se rearma cada hora, pero los fills pueden ser de hace meses
    (medido en el archivo local: lista recien construida, operaciones de hace
    122 dias). Mostrar la fecha del recalculo seria un numero fresco
    describiendo un dato viejo — el error que este proyecto trata como el
    peor. Y NO se pinta en ambar: sincronizar es manual, que haga 3 dias no es
    un sintoma, y un ambar que salta sin problema deja de querer decir algo."""
    h = vw.DASHBOARD_HTML
    i = h.index("data.flex_last_update_ts")
    trozo = h[i - 400:i + 200]
    assert "Operaciones sincronizadas" in trozo
    assert "Infinity" in trozo
    # y el formateador tiene que saber desactivar la alarma
    assert "viejoS==null?900:viejoS" in h


# ── 25. Fusionar fills sin perder ni duplicar ────────────────────────
# Dos bugs encontrados al sincronizar Flex de verdad, los dos sobre el camino
# del DINERO y los dos con un total que se veia perfectamente bien.

MULTI = [  # una orden, DOS fills: el caso que el dedup por order_id se comia
    {"symbol": "AMD", "action": "BUY", "date": "2026-03-13", "filled_qty": 5.0,
     "avg_fill_price": 193.0, "commission": 1.0, "realized_pnl": 0.0,
     "order_id": "4980719907"},
    {"symbol": "AMD", "action": "BUY", "date": "2026-03-13", "filled_qty": 245.0,
     "avg_fill_price": 193.0, "commission": 0.25, "realized_pnl": 0.0,
     "order_id": "4980719907"},
]
VIEJO = [{"symbol": "GOOG", "action": "SELL", "date": "2025-07-21",
          "filled_qty": 150.0, "avg_fill_price": 185.0, "commission": 1.0,
          "realized_pnl": 2500.0, "order_id": "111"}]


def test_una_orden_con_varios_fills_no_se_colapsa():
    """El cloud deduplicaba por `order_id` SOLO, y una orden tiene varios
    fills. Medido sobre el archivo real del usuario (419 fills): se
    descartaban 200, el 35% de la cantidad operada y $39.259,81 de P&L
    realizado — el 24% del total, con un numero que se veia bien."""
    f = vw.merge_fills(MULTI)
    assert len(f) == 2, f
    assert sum(t["filled_qty"] for t in f) == 250.0
    # y no se duplica si la misma orden llega por dos fuentes
    f2 = vw.merge_fills(MULTI, list(MULTI))
    assert len(f2) == 2
    assert sum(t["filled_qty"] for t in f2) == 250.0


def test_la_fusion_no_pierde_lo_que_quedo_fuera_de_la_ventana():
    """La Flex Query es una ventana movil de 365 dias. Sobrescribir con lo que
    devuelve borra lo anterior — medido: 55 fills, 4 meses. Y no es solo "ver
    menos trades": el emparejado es por EPISODIO (flat->flat) y la ventana casi
    nunca arranca en flat, asi que perder los fills mas viejos cambia cual ABRE
    y cual CIERRA, y el P&L de lo que cruza el borde sale mal."""
    f = vw.merge_fills(MULTI, VIEJO)
    assert len(f) == 3
    assert any(t["order_id"] == "111" for t in f), "se perdio el fill viejo"
    # orden cronologico, para que el episodio se arme en secuencia
    fechas = [t["date"] for t in f]
    assert fechas == sorted(fechas), fechas


def test_gana_la_primera_fuente_y_la_fusion_es_idempotente():
    nuevo = [dict(MULTI[0], realized_pnl=99.0)]
    f = vw.merge_fills(nuevo, MULTI)          # la primera fuente manda
    assert len(f) == 1 and f[0]["realized_pnl"] == 99.0
    g = vw.merge_fills(MULTI, nuevo)
    assert len(g) == 2 and sum(t["filled_qty"] for t in g) == 250.0
    assert len(vw.merge_fills(g, g)) == len(g), "fusionar dos veces no agrega"


def test_fills_identicos_sin_order_id_no_se_comen_entre_si():
    """Sin `order_id` hay que distinguir "el mismo fill por dos fuentes" de
    "dos fills realmente iguales": el indice de aparicion DENTRO de la fuente
    hace las dos cosas a la vez."""
    a = {"symbol": "KO", "action": "BUY", "date": "2026-01-05",
         "filled_qty": 10.0, "avg_fill_price": 60.0}
    dos = [dict(a), dict(a)]
    assert len(vw.merge_fills(dos)) == 2, "dos fills iguales son dos"
    assert len(vw.merge_fills(dos, list(dos))) == 2, "la misma fuente dos veces no duplica"


def test_el_refresh_de_flex_fusiona_en_vez_de_pisar():
    src = open(os.path.join(_raiz(), "vista_web.py")).read()
    i = src.index('def api_trades_refresh')
    cuerpo = src[i:i + 2500]
    assert "merge_fills(new_trades, previos)" in cuerpo
    assert 'json.dump({"trades": fusion}' in cuerpo
    assert 'json.dump({"trades": new_trades}' not in src, "volvio el pisado"
    # y si la fusion diera menos que lo que habia, no escribe
    assert "len(fusion) < len(previos)" in cuerpo


def test_el_cloud_usa_la_misma_fusion():
    """Una segunda implementacion se desincroniza en el primer cambio — es la
    leccion que este archivo repite en media docena de lugares."""
    cloud = open(os.path.join(_raiz(), "cloud", "server.py")).read()
    assert "merge_fills(flex_trades, seed_trades, live_trades)" in cloud
    assert "seen_keys" not in cloud, "volvio el dedup por order_id"


# Un set de fills con las formas que rompen cosas, para probar el camino
# entero SIN depender del archivo real (que es personal y esta gitignoreado).
FILLS_MIX = [
    # largo con la apertura PARTIDA EN DOS FILLS de la misma orden: el caso
    # exacto que el dedup por order_id se comia
    {"symbol": "AAPL", "action": "BUY", "date": "2026-01-05", "filled_qty": 50.0,
     "avg_fill_price": 100.0, "commission": 1.0, "realized_pnl": 0.0, "order_id": "1"},
    {"symbol": "AAPL", "action": "BUY", "date": "2026-01-05", "filled_qty": 150.0,
     "avg_fill_price": 100.0, "commission": 1.0, "realized_pnl": 0.0, "order_id": "1"},
    {"symbol": "AAPL", "action": "SELL", "date": "2026-02-10", "filled_qty": 200.0,
     "avg_fill_price": 110.0, "commission": 1.0, "realized_pnl": 1950.0, "order_id": "2"},
    # corto: el realized_pnl viaja en el BUY, no en el SELL
    {"symbol": "TSLA", "action": "SELL", "date": "2026-03-01", "filled_qty": 100.0,
     "avg_fill_price": 200.0, "commission": 1.0, "realized_pnl": 0.0, "order_id": "3"},
    {"symbol": "TSLA", "action": "BUY", "date": "2026-03-20", "filled_qty": 100.0,
     "avg_fill_price": 180.0, "commission": 1.0, "realized_pnl": 1980.0, "order_id": "4"},
    # cierre PARCIAL: deja posicion viva
    {"symbol": "KO", "action": "BUY", "date": "2026-04-01", "filled_qty": 100.0,
     "avg_fill_price": 60.0, "commission": 1.0, "realized_pnl": 0.0, "order_id": "5"},
    {"symbol": "KO", "action": "SELL", "date": "2026-05-01", "filled_qty": 40.0,
     "avg_fill_price": 70.0, "commission": 1.0, "realized_pnl": 395.0, "order_id": "6"},
    # opcion
    {"symbol": "COST  260815C00980000", "action": "BUY", "date": "2026-06-02",
     "filled_qty": 1.0, "avg_fill_price": 5.0, "commission": 1.0,
     "realized_pnl": 0.0, "order_id": "7"},
    {"symbol": "COST  260815C00980000", "action": "SELL", "date": "2026-06-20",
     "filled_qty": 1.0, "avg_fill_price": 8.0, "commission": 1.0,
     "realized_pnl": 295.0, "order_id": "8"},
]


def _historia_de(fills):
    import json
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"trades": fills}, f)
        ruta = f.name
    return vw.build_trades_history(trades_file=ruta)


def _dedup_viejo(fills):
    """La logica que tenia `_merged_trades_file_path` antes del arreglo."""
    seen, out = set(), []
    for t in fills:
        k = (t.get("order_id") or t.get("perm_id") or
             (t.get("symbol"), t.get("date"), t.get("action"),
              t.get("filled_qty"), t.get("avg_fill_price")))
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out


def test_el_total_del_tab_cuadra_por_el_camino_COMPLETO():
    """Lo que muestra Trades Historicos contra los fills, pasando por el MISMO
    armado del cloud (varias fuentes -> `merge_fills` -> `build_trades_history`).
    El test que ya existia miraba solo el ultimo tramo, y por eso el dedup roto
    paso: la suma cuadraba contra un archivo al que ya le faltaba la mitad.

    TRES invariantes, y hace falta el tercero: la plata sola NO alcanza.
    """
    flex = [t for t in FILLS_MIX if t["date"] >= "2026-03-01"]
    seed = list(FILLS_MIX)
    live = [t for t in FILLS_MIX if t["date"] >= "2026-06-01"]
    fusion = vw.merge_fills(flex, seed, live)
    assert len(fusion) == len(FILLS_MIX), "la fusion perdio o duplico fills"

    h = _historia_de(fusion)

    # (1) la plata
    esperado = sum(float(t["realized_pnl"]) for t in FILLS_MIX)
    assert esperado == 4620.0, esperado          # fija el fixture
    obtenido = sum(float(t.get("pnl") or 0) for t in h["trades"])
    assert abs(obtenido - esperado) < 0.01, (
        f"el tab muestra {obtenido:.2f} y los fills suman {esperado:.2f}")

    # (2) la CANTIDAD: cada accion comprada termina en un trade cerrado o en
    #     una posicion abierta. Sin esto, perder una apertura pasa gratis.
    comprado = sum(float(t["filled_qty"]) for t in FILLS_MIX
                   if t["action"] == "BUY" and not float(t["realized_pnl"]))
    cerrado = sum(float(t.get("quantity") or 0) for t in h["trades"]
                  if t.get("direction") != "SHORT")
    abierto = sum(float(p.get("quantity") or 0) for p in h["open_positions"]
                  if p.get("direction") == "LONG")
    assert cerrado + abierto == comprado, (cerrado, abierto, comprado)

    # (3) NINGUNA entrada estimada. El fixture arranca en flat, asi que cada
    #     cierre tiene su apertura: un `estimated_entry` aca significa que se
    #     perdio un fill de apertura — es la huella exacta del bug del cloud,
    #     y es INVISIBLE para (1), porque una apertura lleva realized_pnl 0.
    estimados = [t["symbol"] for t in h["trades"] if t.get("estimated_entry")]
    assert not estimados, f"entradas inventadas: {estimados}"

    assert len(h["trades"]) == 4, [t["symbol"] for t in h["trades"]]
    assert any(str(p.get("symbol")) == "KO" for p in h["open_positions"])


def test_ese_test_HABRIA_cazado_el_dedup_roto():
    """Una guarda sin dientes es peor que ninguna: da confianza sin darla.

    Y hay que saber POR QUE da dientes. Con el dedup viejo la apertura de AAPL
    pierde 150 de sus 200 acciones, y entonces:
      - la SUMA SIGUE CUADRANDO — una apertura lleva `realized_pnl` 0, asi que
        perderla no mueve el total. En produccion el total si bajo porque el
        dedup tambien se comia CIERRES, pero el invariante de plata, solo, no
        es lo que habria sonado.
      - lo que si se rompe es la ESTRUCTURA: un trade se parte en dos y el
        pedazo sin apertura queda con `estimated_entry`. Eso explica el 59 ->
        78 de produccion: menos fills, MAS trades.
    """
    mutilado = _dedup_viejo(FILLS_MIX)
    assert len(mutilado) < len(FILLS_MIX), "el dedup viejo tiene que perder fills"
    h = _historia_de(mutilado)

    esperado = sum(float(t["realized_pnl"]) for t in FILLS_MIX)
    obtenido = sum(float(t.get("pnl") or 0) for t in h["trades"])
    assert abs(obtenido - esperado) < 0.01, (
        "la plata cuadra igual: por eso hacen falta los otros dos invariantes")

    assert any(t.get("estimated_entry") for t in h["trades"]), (
        "sin esta guarda el bug pasa: aparece un trade con la entrada inventada")
    assert len(h["trades"]) > 4, "y el conteo sube, que es el sintoma raro"
