"""El primer connect del bridge reintenta: un redeploy del servidor (502 unos
segundos) no puede matar el proceso. Ver bridge.main.connect_with_retry."""
import pytest

from bridge import main as bm


class _Sio:
    def __init__(self, fails):
        self.n, self.fails = 0, fails

    def connect(self, url):
        self.n += 1
        if self.n <= self.fails:
            raise ConnectionError("Unexpected connection error")


def test_reintenta_hasta_conectar_con_espera_creciente():
    waits = []
    assert bm.connect_with_retry(_Sio(3), "u", sleep=waits.append) == 4
    assert waits == [5, 10, 20]


def test_espera_topeada():
    waits = []
    bm.connect_with_retry(_Sio(8), "u", sleep=waits.append)
    assert max(waits) == 60 and waits[-1] == 60


def test_conecta_al_primer_intento_sin_esperar():
    waits = []
    assert bm.connect_with_retry(_Sio(0), "u", sleep=waits.append) == 1
    assert waits == []


def test_max_attempts_relanza():
    with pytest.raises(ConnectionError):
        bm.connect_with_retry(_Sio(9), "u", sleep=lambda s: None, max_attempts=2)
