"""Las filas del escaner mandan `lite`, no el chart de 5 años (~38 MB por
refresco). El chart completo se pide al expandir: /api/chart/<sym>."""
import json
import pathlib

import vista_web as vw

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _chart(n=1253):
    ohlc = [{"time": f"d{i}", "open": 1, "high": 2, "low": 0.5, "close": float(i)}
            for i in range(n)]
    mas = {"sma200": [1.0] * n, "sma50": [1.0] * n, "sma200_val": 9.5,
           "sma50_val": 8.5, "ema9_val": 7.0}
    return {"ohlc": ohlc, "dates": [b["time"] for b in ohlc], "mas": mas,
            "rsi": [float(i % 100) for i in range(n)],
            "macd": {"hist": [0.0] * n}, "koncorde": {"verde": [0.0] * n},
            "pe": {"vals": [10.0] * n, "q1": 9, "q3": 11}}


def test_lite_trae_solo_lo_que_usa_la_tabla():
    ch = _chart()
    l = vw.chart_lite(ch)
    assert l["closes"] == [float(i) for i in range(1253 - 252, 1253)]
    assert l["mas"] == {"sma200_val": 9.5, "sma50_val": 8.5, "ema9_val": 7.0}
    assert l["rsi"] == ch["rsi"][-20:]
    assert l["has_pe"] is True
    assert l["v"] == vw.chart_version(ch) and l["v"]
    # y pesa una fraccion del chart
    assert len(json.dumps(l)) * 20 < len(json.dumps(ch))


def test_lite_con_chart_vacio_o_ausente_no_explota():
    for ch in (None, {}, {"ohlc": []}, {"ohlc": [None]}):
        l = vw.chart_lite(ch)
        assert l["has_pe"] is False
        assert isinstance(l["closes"], list)


def test_la_version_cambia_con_la_vela_viva():
    a = _chart()
    b = _chart()
    b["ohlc"][-1]["close"] = 999.0
    assert vw.chart_version(a) != vw.chart_version(b)


def test_las_filas_no_mandan_el_chart_y_existe_el_endpoint():
    for f in ("vista_web.py", "cloud/server.py"):
        src = (ROOT / f).read_text()
        assert '"chart": sig.get("chart"),' not in src, f
        assert src.count('"lite": chart_lite(sig.get("chart")),') == 2, f
        assert 'route("/api/chart/<path:symbol>")' in src, f


def test_los_seis_stacks_piden_el_chart_antes_de_dibujar():
    h = vw.DASHBOARD_HTML
    for fn in ("renderDetailCharts", "renderEtfDetailCharts", "renderRecDetailCharts",
               "renderEtfRecDetailCharts", "renderPortAnalCharts", "renderPortPendCharts"):
        i = h.index("function " + fn + "(")
        cuerpo = h[i:h.index("\nfunction ", i + 10)]
        assert "_chartGate(" in cuerpo, fn
        assert cuerpo.index("_chartGate(") < cuerpo.index("scRenderStack("), fn
    # la tabla ya no lee el chart de la fila
    assert "r.chart?r.chart.mas" not in h
    assert "r.chart?r.chart.ohlc" not in h
