"""compute_top3 no espera a yfinance, y yfinance no corre en el loop de gevent.

Ver vista_web._off_hub / _refresh_fundamentals_async: con el cache frio la
primera carga del escaner del cloud tardaba ~30 s y congelaba el servidor.
"""
import threading
import time

import vista_web as vw


def _reset(monkeypatch):
    monkeypatch.setattr(vw, "fundamentals_cache", {})
    monkeypatch.setattr(vw, "_fund_inflight", set())


def test_refresh_async_no_bloquea_y_llena_el_cache(monkeypatch):
    _reset(monkeypatch)
    started, release = threading.Event(), threading.Event()

    def lento(syms):
        started.set()
        release.wait(5)
        for s in syms:
            vw.fundamentals_cache[s] = {"data": {"name": s}, "ts": time.time()}

    monkeypatch.setattr(vw, "_fetch_fundamentals_now", lento)
    t0 = time.time()
    vw._refresh_fundamentals_async(["AAA", "BBB"])
    assert time.time() - t0 < 0.5          # volvio sin esperar la descarga
    assert started.wait(2)
    assert vw._fund_inflight == {"AAA", "BBB"}
    # una segunda llamada mientras baja no la duplica
    llamadas = []
    monkeypatch.setattr(vw, "_fetch_fundamentals_now", lambda s: llamadas.append(s))
    vw._refresh_fundamentals_async(["AAA", "BBB"])
    assert llamadas == []
    release.set()
    for _ in range(50):
        if not vw._fund_inflight:
            break
        time.sleep(0.05)
    assert vw._fund_inflight == set()
    assert set(vw.fundamentals_cache) == {"AAA", "BBB"}


def test_refresh_async_saltea_los_frescos(monkeypatch):
    _reset(monkeypatch)
    vw.fundamentals_cache["AAA"] = {"data": {}, "ts": time.time()}
    llamadas = []
    monkeypatch.setattr(vw, "_off_hub", lambda fn, *a, wait=True: llamadas.append(a))
    vw._refresh_fundamentals_async(["AAA"])
    assert llamadas == []


def test_inflight_se_libera_aunque_la_descarga_explote(monkeypatch):
    _reset(monkeypatch)

    def explota(syms):
        raise RuntimeError("yfinance caido")

    monkeypatch.setattr(vw, "_fetch_fundamentals_now", explota)
    monkeypatch.setattr(vw, "_off_hub", lambda fn, *a, wait=True: _safe(fn))
    vw._refresh_fundamentals_async(["AAA"])
    assert vw._fund_inflight == set()


def _safe(fn):
    try:
        fn()
    except RuntimeError:
        pass


def test_fetch_sincrono_sigue_esperando(monkeypatch):
    _reset(monkeypatch)

    def baja(syms):
        for s in syms:
            vw.fundamentals_cache[s] = {"data": {"name": s}, "ts": time.time()}

    monkeypatch.setattr(vw, "_fetch_fundamentals_now", baja)
    vw._fetch_fundamentals(["AAA"])
    assert vw.fundamentals_cache["AAA"]["data"]["name"] == "AAA"


def test_compute_top3_no_llama_a_yfinance_en_el_request():
    src = vw.compute_top3.__code__.co_names
    assert "_fetch_fundamentals" not in src
    assert "_refresh_fundamentals_async" in src


# ── offhub: los workers de fondo corren en hilos del SO ─────────────────────

def test_offhub_sin_gevent_es_threading_de_siempre():
    import offhub
    assert not offhub.gevent_patched()
    hecho = threading.Event()
    offhub.start_thread(hecho.set)
    assert hecho.wait(2)
    lock = offhub.native_lock()
    with lock:
        assert lock.locked()
    assert offhub.run(lambda a, b: a + b, 2, 3) == 5


def test_workers_de_fondo_no_lanzan_greenlets():
    """Con gevent, threading.Thread es un greenlet: yfinance adentro congela el
    servidor entero. enrichment y valuation tienen que usar offhub."""
    import inspect
    import enrichment
    import valuation
    for mod in (enrichment, valuation):
        src = inspect.getsource(mod.start_background)
        assert "threading.Thread" not in src, mod.__name__
        assert "offhub.start_thread" in src, mod.__name__
        assert "time.sleep(" not in src, mod.__name__
    assert "time.sleep(" not in inspect.getsource(enrichment._market_loop)
    assert "time.sleep(" not in inspect.getsource(enrichment._wallst_loop)
