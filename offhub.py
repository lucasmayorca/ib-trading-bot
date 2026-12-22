"""Correr trabajo bloqueante FUERA del loop de gevent (cloud), sin cambiar nada en local.

El cloud corre con `gevent.monkey.patch_all()`: `threading.Thread` pasa a ser un
greenlet y `threading.Lock` un lock de gevent. Eso sirve para I/O que gevent
sabe intercalar (sockets de Python), pero yfinance >= 1.x habla HTTP por
`curl_cffi`, una extension en C que gevent NO puede volver cooperativa: llamada
desde un greenlet congela el servidor ENTERO hasta que vuelve. Medido: durante
3 `Ticker.info` desde un greenlet el loop no corrio ni una vez; desde un hilo
nativo, pausa maxima de 55 ms. Con los fundamentals y los workers de fondo
(enrichment, valuation) en frio despues de un deploy, eso eran decenas de
segundos de cloud tomado: todos los usuarios, todos los endpoints y la ingesta
del bridge.

Reglas para lo que corre en un hilo nativo:
- Locks compartidos con el loop: `native_lock()` (lock del SO). Un lock de
  gevent no es para coordinar hilos del SO. Las secciones criticas tienen que
  ser cortas (copiar/actualizar un dict): el loop que espera ese lock tambien
  se bloquea, asi que nunca I/O adentro.
- Esperas: `sleep()` (el `time.sleep` original).

Sin gevent (local, tests) todo es el `threading`/`time` de siempre.
"""
import threading
import time


def gevent_patched():
    """True si el proceso corre bajo gevent con `threading` parcheado."""
    try:
        from gevent import monkey
        return monkey.is_module_patched("threading")
    except ImportError:
        return False


def _original(module, name, default):
    if gevent_patched():
        from gevent import monkey
        return monkey.get_original(module, name)
    return default


def native_lock():
    """Lock del SO, valido entre el loop de gevent y los hilos nativos."""
    return _original("_thread", "allocate_lock", threading.Lock)()


def sleep(seconds):
    """`time.sleep` original: duerme el hilo nativo, no un greenlet."""
    _original("time", "sleep", time.sleep)(seconds)


def start_thread(fn, *args):
    """Lanza `fn` en un hilo del SO (daemon). Para loops de fondo permanentes."""
    if gevent_patched():
        _original("_thread", "start_new_thread", None)(fn, args)
    else:
        threading.Thread(target=fn, args=args, daemon=True).start()


def run(fn, *args, wait=True):
    """Corre `fn` fuera del loop. `wait=True` espera el resultado sin bloquear
    el servidor (bajo gevent la espera es cooperativa); `wait=False` vuelve ya.

    Usa el threadpool de gevent (acotado) y no un hilo nuevo por llamada: es
    para trabajos cortos que se piden desde un request.
    """
    if gevent_patched():
        import gevent
        res = gevent.get_hub().threadpool.spawn(fn, *args)
        return res.get() if wait else None
    if wait:
        return fn(*args)
    threading.Thread(target=fn, args=args, daemon=True).start()
    return None
