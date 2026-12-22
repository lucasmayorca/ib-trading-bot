"""El guardado del store del cloud no congela el loop de gevent.

Se extraen las funciones de cloud/server.py con `ast` (importarlo necesita
Postgres y gevent). Ver `_store_json_chunked` y `_do_persist`.
"""
import ast
import json
import math
import pathlib

SRC = pathlib.Path(__file__).resolve().parent.parent / "cloud" / "server.py"
NOMBRES = {"_clean", "_store_json_chunked", "schedule_persist", "_do_persist",
           "_PERSIST_CHUNK_MIN", "_PERSIST_DEBOUNCE"}


def _ns(**extra):
    mod = ast.parse(SRC.read_text())
    keep = [n for n in mod.body
            if (isinstance(n, ast.FunctionDef) and n.name in NOMBRES)
            or (isinstance(n, ast.Assign) and any(
                getattr(t, "id", None) in NOMBRES for t in n.targets))]
    ns = {"json": json, "math": math, "print": lambda *a, **k: None}
    ns.update(extra)
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(SRC), "exec"), ns)
    return ns


def _store():
    bars = [{"time": f"2024-01-{i % 28 + 1:02d}", "open": 1.5, "high": float("nan"),
             "low": 1.0, "close": float("inf")} for i in range(30)]
    return {
        "analysis": {f"S{i}": {"price": 10.0 + i, "chart": {"ohlc": bars},
                               "backtest": None} for i in range(45)},
        "etf_analysis": {"SPY": {"price": 1.0}},
        "stocks": ["S1", "S2"],
        "bars_S1_1Y": [1, 2, 3],
        "connected": True,
        "last_update_ts": 123.4,
        7: "clave no-str",
    }


def test_chunked_es_identico_a_to_json():
    ns = _ns()
    st = _store()
    snap = {k: v for k, v in st.items() if not str(k).startswith("bars_")}
    esperado = json.dumps(ns["_clean"](snap))
    assert ns["_store_json_chunked"](st) == esperado
    back = json.loads(esperado)
    assert "bars_S1_1Y" not in back
    assert back["analysis"]["S3"]["chart"]["ohlc"][0]["high"] is None


def test_chunked_cede_el_loop_entre_entradas():
    ns = _ns()
    cedidas = []
    ns["_store_json_chunked"](_store(), yield_fn=lambda: cedidas.append(1))
    # 45 analisis de a uno + las claves chicas: nunca un bloque unico
    assert len(cedidas) >= 45


class _Timer:
    def __init__(self, fn, args):
        self.fn, self.args, self.killed = fn, args, False

    def kill(self, block=False):
        self.killed = True


class _Gevent:
    def __init__(self):
        self.timers = []

    def spawn_later(self, secs, fn, *args):
        t = _Timer(fn, args)
        self.timers.append(t)
        return t

    def sleep(self, s=0):
        pass


def test_no_mata_un_guardado_en_curso_y_lo_reprograma():
    gv = _Gevent()
    escrituras = []
    ns = _ns(gevent=gv, user_data={1: _store()},
             _persist_timers={}, _persist_running=set(), _persist_dirty=set())

    class _Db:
        @staticmethod
        def save_user_store(uid, payload):
            # llega un lote del bridge MIENTRAS se escribe
            ns["schedule_persist"](uid)
            escrituras.append(uid)

    class _Off:
        @staticmethod
        def run(fn, *a, wait=True):
            return fn(*a)

    ns.update(db=_Db, offhub=_Off)
    ns["schedule_persist"](1)
    assert len(gv.timers) == 1
    t = gv.timers[0]
    t.fn(*t.args)                      # corre el guardado
    assert escrituras == [1]
    assert not t.killed                # no se mato el que estaba corriendo
    assert len(gv.timers) == 2         # y quedo reprogramado al terminar
    assert ns["_persist_running"] == set() and ns["_persist_dirty"] == set()


def test_debounce_normal_sigue_matando_el_timer_pendiente():
    gv = _Gevent()
    ns = _ns(gevent=gv, user_data={}, _persist_timers={},
             _persist_running=set(), _persist_dirty=set())
    ns["schedule_persist"](1)
    ns["schedule_persist"](1)
    assert gv.timers[0].killed and not gv.timers[1].killed
