## Overview
Automated trading bot connected to Interactive Brokers TWS. Scans top ~75 NYSE/NASDAQ stocks by volume, calculates MACD + RSI + Koncorde indicators, and executes bracket orders when all three align.

## Tech Stack
- **Language**: Python 3.14.0
- **Broker API**: ibapi 9.81.1.post1 (Interactive Brokers)
- **Web Dashboard**: Flask 3.1.3
- **Data**: pandas, numpy, yfinance, scipy
- **Virtual env**: `/venv/`

## Entry Points
| Command | What it runs |
|---------|-------------|
| `python vista_web.py` | Web dashboard on http://localhost:5050 |
| `python bot.py` | Terminal bot with manual order confirmation |
| `python vista_analisis.py` | Terminal watchlist dashboard |

## IB Connection
- Host: 127.0.0.1
- Port 7497 (paper trading) / 7496 (live)
- TWS/IB Gateway must be running with API enabled
- Client IDs: bot=3, scanner=13, vista=4

## Key Files
| File | Purpose |
|------|---------|
| `bot.py` | Main orchestrator - scan, calculate, execute |
| `indicators.py` | MACD, RSI, Koncorde calculation (pure math) |
| `signals.py` | BUY/SELL signal generation (pure logic) |
| `scanner.py` | Market scanner (top N stocks by volume) |
| `config.py` | All parameters centralized |
| `portfolio.py` | Portfolio tracking & history |
| `vista_web.py` | Flask dashboard (5500+ lines) |
| `trades_imported.json` | Imported trade history from IB (BUY/SELL fills) |
| `backtester.py` | Historical backtest engine |
| `patterns.py` | Motor compartido de figuras técnicas + Fibonacci (chartista, por reglas) |
| `options_lab.py` | Options strategy engine (Black-Scholes, Greeks, IV analysis) |
| `position_thesis.py` | Tesis de entrada de una posicion: que decia el sistema el dia que compraste vs. hoy |
| `option_position.py` | Una tenencia de OPCIONES normalizada: direccion (call/put x largo/corto), DTE, breakeven, moneyness |
| `option_strategy.py` | Agrupa patas en la estrategia que son (spread, collar, straddle) y lee su payoff |

## Signal Logic

### VENTANA DEL GIRO: `config.SIGNAL_TURN_LAG = 3` (2026-10, cambia el gatillo)
Las condiciones de **giro** (histograma MACD subiendo/cayendo, marrón del Koncorde girando) se
comparan contra la barra de **hace 3 ruedas**, no contra la anterior. Las condiciones de **zona**
(hist <0/>0, RSI, marrón vs media) no cambiaron.
- **Por qué**: con lag=1 el giro era casi un volado. Medido sobre 110 símbolos × 250 ruedas, el
  marrón del Koncorde cambiaba de "subiendo" a "bajando" el **43.3%** de los días y el histograma
  el **27.7%** (las de zona: RSI<30 el 2.3%, hist<0 el 8.3%, marrón<media el 14.2%). Efecto sobre
  el producto: el `signal_label` cambiaba una **mediana de 30 veces en 60 ruedas**, solo ~7 de 110
  símbolos calificaban por día, el **70% de las rachas de elegibilidad duraba 1 solo día** y el Top
  Recomendaciones compartía **1.15 de 5** símbolos con el del día anterior (70 símbolos distintos
  pasaron por el top-5 en 60 ruedas). Eso era lo que se veía como "el score cambia muchísimo de un
  día al otro": no era el score moviéndose — era el **universo elegible renovándose entero**.
- **Evidencia del gatillo** (217 símbolos × 10 años, mismo motor de ejecución intradía, cooldown y
  costes del backtest; `scratchpad` → `lag.py`/`lag2.py`). COMPRA:

  | lag | trades | win% | exp/trade | PF | t-stat |
  |---|---|---|---|---|---|
  | **1 (viejo)** | 1248 | 34.8 | **−0.172%** | 0.92 | −1.20 |
  | 2 | 1141 | 37.9 | +0.319% | 1.16 | 2.11 |
  | **3 (actual)** | 991 | 40.0 | **+0.621%** | 1.32 | **3.80** |
  | 5 | 850 | 42.5 | +0.824% | 1.44 | 4.63 |
  | 7 | 786 | 38.8 | +0.371% | 1.19 | 2.06 |
  | 10 | 692 | 42.1 | +0.639% | 1.36 | 3.45 |

  El lag=1 era **el peor de todos los probados** y tenía expectancy negativa. lag=3 es positivo y
  significativo en las **dos mitades** de la década (+0.973% t=3.29 en 2016-21, +0.470% t=2.40 en
  2021-26) y en los dos regímenes (con y contra SMA200). No es el pico de una curva ruidosa: 2, 3,
  5, 7 y 10 son todos mejores que 1.
- **El lado VENDEDOR: medido a fondo (2026-10). Leer esto antes de "arreglarlo".**
  1. **`bot.py` NUNCA abre cortos.** La señal SELL solo se vuelve accionable `if pos_info and
     pos_info["pos"] > 0` (bot.py:357): únicamente **cierra un largo existente**. No hay path de
     venta en corto en ningún lado del bot. Pero `backtester._simulate_short` sí simula cortos
     desnudos ⇒ **`sell_expectancy`/`sell_win_rate`/`sell_profit_factor` describen una estrategia
     que el bot no ejecuta**, y son los números que `_score_stock` usa para rankear las
     recomendaciones de VENTA.
  2. **Como entrada en corto pierde en términos absolutos, pero la SEÑAL tiene edge.** Contra su
     propio baseline (entrada aleatoria, mismo bracket, 217 símbolos × 10 años):

     | | exp/trade | n |
     |---|---|---|
     | VENTA del sistema (3/3) | −0.293% | 2.738 |
     | Baseline: RSI>70 sin giro | −0.444% | 8.824 |
     | Baseline: entrada aleatoria | −0.518% | 158.346 |

     Diferencia sistema − aleatorio: **+0.225 pp, IC95 [+0.050, +0.399], p=0.0116**. O sea: la
     señal informa de verdad; lo que pierde plata es **shortear**. El short aleatorio da −0.518% y
     el largo aleatorio +0.347%: esa brecha de 0.87 pp es la deriva alcista de la década.
  3. **OJO con el lado COMPRADOR, misma vara**: +0.623% contra un largo aleatorio de +0.347% es
     **+0.276 pp, p=0.0922 — NO significativo**. El t=3.80 que figura arriba testea "expectancy >
     0", no "mejor que entrar al azar". La comparación lag 1 vs lag 3 **no se ve afectada** (los
     dos lados se midieron en términos idénticos), pero no hay que leer el +0.621% como edge
     demostrado contra el mercado.
  4. **Ningún bracket lo rescata**: 9 combinaciones de SL/TP (3/8, 3/3, 3/5, 5/8, 2/8, 5/5, 8/3,
     4/6, 3/12) sobre las MISMAS señales — todas negativas. La mejor (3/3) da −0.185%. El bracket
     no es el problema. El 8/3 da 60% de aciertos y **igual pierde** (−0.270%): win rate alto no es
     expectancy.
  5. **Ningún filtro de tendencia lo rescata.** `precio < SMA200` solo ocurre en **78 de 2.738**
     señales (2.8%) — por construcción: el setup pide RSI>70, que casi nunca coexiste con un
     precio bajo su media (`precio < SMA50`: **0** señales). Ese subconjunto da +0.760% PF 1.43
     pero con t=1.36, no significativo. Relajando: pendiente de SMA200 bajando (n=481) +0.020%;
     precio <+10% sobre SMA200 (n=819) −0.046%. El único efecto fuerte es el **inverso**:
     shortear lo más extendido (>+20% sobre SMA200, n=1.013) da **−0.654%, t=−4.15**.
  6. **El edge relativo se desvanece**: +1.23 pp sobre el baseline en 2016-18 (sistema +1.036%,
     t=3.72), +0.34 pp en 2019-21, **−0.07 pp en 2022-26**. En el régimen actual no queda nada.
  7. **Como SALIDA de un largo (lo único que el bot hace con SELL) es inservible, por timing**:
     entre una señal de COMPRA y la siguiente de VENTA pasan **157 ruedas de mediana** (p10 = 41),
     y cae dentro del tope de 20 ruedas de hold solo el **1.2%** de las veces (incluso el RSI>70
     solo tarda 80 ruedas de mediana). Medido sobre las 992 entradas BUY de 10 años: aplicar la
     salida por señal bajista cambia **0 de 992 trades**. Los largos salen por bracket, siempre.
  8. **`EXECUTE_SELL_SIGNALS = False` (config.py, 2026-10)**: el bot ya no ejecuta la señal SELL.
     La señal se sigue calculando y mostrando — lo que se apaga es la ORDEN; las posiciones salen
     por el bracket (STP/LMT ya vivos en TWS). Los símbolos salteados se listan en el resumen del
     ciclo (`skipped_sells`): una salida ignorada en silencio es invisible y parece que el sistema
     no la vio. **Medido sin el tope de 20 ruedas del backtest** (en vivo el bracket no caduca, así
     que el "0 de 992" del punto 7 no se traslada): la señal SELL llega antes que el bracket en
     **21 de 971 trades (2.2%)** y en esos sale **PEOR** (+4.32% por señal vs +5.31% aguantando el
     bracket, −0.99 pp); efecto global −0.021 pp/trade, p=0.39. La duración mediana de un trade con
     bracket sin tope es de **6 ruedas** (p90 34), así que apagar la salida discrecional no deja
     posiciones colgadas: el bracket resuelve rápido. Tests: §13.
  **Conclusión**: no hay bug que arreglar en el bot. Lo que queda abierto es de PRESENTACIÓN: el
  dashboard rankea setups de VENTA con un score cuyos componentes de expectancy/PF/win rate salen
  de una simulación de corto desnudo que pierde plata y que nadie en este sistema ejecuta. Quien
  actúe sobre una recomendación de VENTA (shorteando, o con las estrategias bajistas de Options
  Lab) pelea contra una deriva de −0.52%/trade que el score nunca le muestra.
  Scripts de la medición: `scratchpad/sell.py`, `sell2.py`, `exit.py`, `gap.py`.
- **CUATRO copias del gatillo** (`config.SIGNAL_TURN_LAG` → `signals.TURN_LAG`, `backtester.py`
  `turn_lag` en `run_backtest` Y en `run_calibration_trades`, `bridge/signals.py` y
  `bridge/backtester.py` hardcodean 3). Si el backtest usa otra ventana que `signals.py`, **sus
  estadísticas describen una estrategia que nadie opera** y el score rankea con números de otro
  sistema. Tests: `tests/test_invariantes.py` §11 (paridad de las cuatro + el backtest dispara en
  las MISMAS barras que `generate_signal` sobre una serie sintética + el ruido de una barra ya no
  cuenta como giro).
- **Espejos de display alineados a la misma ventana** (`signals.TURN_LAG`): los factores del
  veredicto de Mi Cartera (MACD/RSI/Koncorde en `_compute_position_verdict`), `macd_hist_prev` del
  deep analysis (local y `cloud/server.py`) y `market_pulse._condition_items`/`_build_pulse`. Si
  leen otra ventana, el veredicto contradice al label de la misma tarjeta.
- ⚠ **Requiere reinstalar el bridge** (`rm -rf ~/.ib-bridge && curl -sL .../install-bridge.sh | bash`);
  hasta entonces el cloud sigue con el giro de 1 barra y muestra señales distintas del local.
- **Lo que esto NO arregla**: la rotación del Top baja poco (1.15 → 1.39 de 5 coincidencias; los
  cambios de label caen de 29 a 23 por 60 ruedas). La rotación es **estructural**: el sistema
  rankea un EVENTO (un giro, que dura 1-2 días), no un ESTADO. Medido: rankear por estado puro
  (niveles de sobreventa, sin condición de giro) da un Top estable (3.24/5) pero **sin edge**
  (−0.08% a 10 días, 42% de aciertos); y sostener las recomendaciones N días (persistencia) sube
  la coincidencia a 4.0/5 pero **diluye el retorno** (+1.46% → +0.52%). La frescura es parte de la
  señal: no se puede comprar consistencia gratis.

### BUY (all must align):
1. MACD histogram negative but rising (turning up)
2. RSI < 30 (oversold)
3. Koncorde marron below media but rising

### SELL (all must align):
1. MACD histogram positive but falling (turning down)
2. RSI > 70 (overbought)
3. Koncorde marron above media but falling

### Score: base 1pt/indicator + bonuses for extreme conditions

### Signal Labels (granular trend detection)
`generate_signal()` returns `signal` (BUY/SELL/HOLD for order logic) and `signal_label` (descriptive trend):
- **COMPRA / COMPRA FUERTE**: 3/3 buy conditions (fuerte = strength >= 4)
- **VENTA / VENTA FUERTE**: 3/3 sell conditions (fuerte = strength >= 4)
- **COMPRA INMINENTE**: 2/3 buy conditions met **+ zonas coherentes** (`_zones_coherent_buy`:
  hist MACD ≤ 0, RSI < 45, marrón < media — el cuadro debe verse sobrevendido, patrón "SNPS").
  2/3 sin coherencia de zona se degrada a VIRANDO A COMPRA (evita "compra" con MACD/RSI por
  las nubes y un solo giro técnico acompañando).
- **VENTA INMINENTE**: 2/3 sell conditions met **+ zonas coherentes** (`_zones_coherent_sell`:
  hist ≥ 0, RSI > 55, marrón > media). Espejo en `bridge/signals.py` — mantener paridad.
- **Top Recomendaciones solo lista** señales completas (BUY/SELL 3/3) o INMINENTE coherente;
  VIRANDO/ZONA/NEUTRAL no se recomiendan (gate en `_score_stock` y en el fallback de
  `compute_top3`) — calidad antes que cantidad: si no hay 5 setups reales, se muestran menos.
- **VIRANDO A COMPRA / A VENTA**: ya **no** es "1/3 condiciones de ese lado". Por debajo de
  INMINENTE el titular lo decide el **balance de evidencia** (`_trend_balance`, signals.py):
  cada indicador vota por ZONA (en qué mitad del rango estamos: qué setup está en juego) y por
  GIRO (si nos acercamos a ese setup o nos alejamos), y hace falta `bull >= TREND_MIN_LEAN` (2.5)
  con `bull - bear >= TREND_MIN_MARGIN` (1.0) — o el espejo — para etiquetar VIRANDO. Pesos: RSI
  2.0/1.5/1.0 según <30/<35/<45 (espejo >70/>65/>55); MACD 1.5 si el histograma está del lado del
  setup y gira a favor, **1.2 si el cruce ya se completó pero la línea sigue del otro lado de
  cero**, 0.5 si solo acompaña el momentum; Koncorde 1.5 girando desde el lado correcto de su
  media, 0.5 si ya está del otro lado.
- **BUG QUE ORIGINÓ ESTO (2026-10, caso BAC — "esto es inaceptable")**: con RSI 32, MACD recién
  cruzado al alza (hist +1.70 subiendo, **línea en −29.87**) y el Koncorde pinchando desde arriba
  de su media, el dashboard mostraba **VIRANDO A VENTA**. Dos defectos encadenados:
  (1) `sell_met == 1` devolvía el label sin mirar nada más — una condición suelta del lado
  contrario se llevaba el titular contra los otros dos indicadores; (2) la ZONA del MACD se
  juzgaba por el **signo del histograma**, que solo dice MACD vs señal: con la línea bien bajo
  cero un histograma positivo no es sobrecompra sino un cruce alcista recién hecho — o sea que la
  lectura se daba vuelta **justo cuando el giro alcista se completaba**. Medido sobre 109 símbolos
  del universo: 4 tenían etiqueta bajista con RSI < 40 (BAC 31, MS 30, HYG 30, IWM 35) → ahora 0.
  Tests: `tests/test_invariantes.py` §10 (caso + espejo + paridad con el bridge).
- **El detalle mostrado sigue la DIRECCIÓN del titular**, no "el lado con más condiciones":
  `generate_signal` elige `details` (las filas MACD/RSI/Koncorde, el x/3 y la fuerza) por la
  dirección que devuelve `_classify_trend` — por eso el label ahora viaja como `(label, direccion)`
  y nadie re-parsea substrings. Antes se colaba un "TECHO CONFIRMADO" de Koncorde debajo de una
  lectura alcista: la mitad visible del mismo bug.
- **ZONA DE SOBREVENTA**: RSI < 35 sin giro suficiente para VIRANDO (sobrevendido pero todavía cayendo)
- **ZONA DE SOBRECOMPRA**: RSI > 65 sin giro suficiente
- **NEUTRAL**: no clear direction. Una tendencia sana (todo subiendo, RSI 58) cae acá a propósito:
  es una tendencia, no un giro — inflar VIRANDO vacía la etiqueta de significado.
- `signals.py` **no cambió el gatillo**: las 3 condiciones BUY/SELL, la fuerza y el backtest son
  idénticos. Lo que cambió es display-only, así que el bot y las estadísticas no se mueven.

`signal_label` is display-only; `signal` (BUY/SELL/HOLD) drives order execution in `bot.py`.
The thesis (`_generate_thesis`) and rationale (`_generate_rationale`) use `signal_label` for direction consistency.
`_label_is_bearish(label)` (vista_web.py) is the shared bearish/bullish check used by `_compute_price_levels`
(entry/target/stop), `_score_stock` (win_rate/avg_return component), `_generate_rationale` (qué lado del backtest
se narra) y the recommendation/portfolio deep-analysis win_rate/avg_return fields — always branch on `signal_label`
here, not raw `signal`, since INMINENTE/VIRANDO/ZONA labels can be directional while `signal` is still HOLD.
- **TRAMPA DE SUBCADENAS (2026-09, costó un bug en los dos espejos)**: `"SOBREVENTA"` contiene `"VENTA"` y
  `"SOBRECOMPRA"` contiene `"COMPRA"`. Testear la subcadena suelta hacía que **ZONA DE SOBREVENTA** (RSI<35,
  lectura ALCISTA) se clasificara como bajista — target por debajo del precio, stats del lado sell, UI en rojo —
  y que `fstr()` pintara de **verde alcista** una ZONA DE SOBRECOMPRA. La regla correcta excluye el prefijo:
  `("VENTA" in label and "SOBREVENTA" not in label) or "SOBRECOMPRA" in label`. El espejo JS `_labelIsBearish`
  hace lo mismo con indexOf — **mantener paridad**; cualquier chequeo direccional nuevo debe llamar a estas dos
  funciones, nunca reimplementar el test con substrings.

## Configuration (config.py)
- `SCAN_COUNT = 100` acciones y ETFs. El scanner de IB devuelve máx ~50 filas por
  suscripción, así que `scanner._merge_to_count()` fusiona el top-volumen en vivo (≤50)
  con la lista curada de respaldo hasta completar 100 únicos (con/sin TWS). Fallbacks:
  `FALLBACK_STOCKS`=100, `FALLBACK_ETFS`=113. El bridge (`bridge/main.py`) tiene sus
  propias copias (self-contained) también a 100 — `get_stock_list()[:100]`, `get_etf_list()[:100]`
- **Universos acciones/ETF DISJUNTOS (2026-09)**: para IB un ETF **es** `secType="STK"`, así que
  se colaban por dos vías y el mismo símbolo (p.ej. USO) aparecía en los DOS escáneres, analizado
  dos veces por ciclo en momentos distintos → **dos scores distintos para el mismo activo**
  (cada pasada ve un snapshot propio: barra parcial, fuente IB/yfinance, o un fallo que deja
  el store con el valor del ciclo anterior). Vías tapadas: (1) `scanner.get_top_volume_stocks()`
  usa `instrument="STK"` y el `MOST_ACTIVE` de IB devuelve ETFs mezclados → `_strip_etfs()`
  (basado en `is_etf_symbol` / `FALLBACK_ETFS`) filtra el vivo **y el cache en disco**;
  (2) el bridge mergea las tenencias en la watchlist de acciones filtrando `secType=="STK"` →
  `split_held(positions)` manda los ETFs conocidos al universo de ETFs y deja en acciones sólo
  los que NO están en `FALLBACK_ETFS` (p.ej. IBIT, que el bridge no cubre) para que igual tengan
  chart en Mi Cartera — ese era el motivo original del merge; (3) red de seguridad en
  `vista_web.main()`: se restan de `stock_list` los símbolos que están en `etf_list`.
  **`_IB_HIST_FAILS` es POR LOOP** (`_IB_HIST_FAILS` acciones / `_IB_HIST_FAILS_ETF` ETFs,
  `fetch_historical(..., breaker=)`): era un global compartido entre dos threads paralelos, así
  que el corte de circuito de un loop arrastraba al otro a yfinance a mitad de pasada (o se lo
  reseteaba) → un símbolo podía analizarse con barras de IB en un tab y de yfinance en el otro.
- `SCAN_INTERVAL_SECONDS = 300` (5 min)
- **`SIGNALS_INTRADAY_REFRESH_MINUTES = 60` (2026-09, reemplaza a `SIGNALS_CONFIRMED_CLOSE_ONLY`)**:
  el análisis mira la vela de HOY y se recalcula **una vez por hora**, no en cada ciclo de 5 min.
  Historia: primero se evaluaba con la barra viva en cada pasada → las condiciones de giro son
  comparaciones de última barra (`hist[-1] > hist[-2]`, marrón vs media, RSI) y sobre una vela a
  medio formar parpadeaban (las recomendaciones entraban y salían del Top varias veces por hora).
  El parche de 2026-08 fue descartar la barra viva, pero eso dejó el análisis clavado en el cierre
  de AYER durante toda la jornada: una rueda muy volátil no movía nada hasta el día siguiente.
  Solución actual: **barra viva + época**. `signal_epoch()` (vista_web, espejo en `bridge/main.py`
  — mantener paridad, hay test) devuelve `YYYY-MM-DD#HHH` alineado al RELOJ mientras la rueda está
  abierta (10:00, 11:00, … ET) y `YYYY-MM-DD#cierre` fuera del horario. Los loops (`run_analysis`,
  `run_etf_analysis` y los dos del bridge) saltean el símbolo cuyo análisis cacheado ya tiene la
  época vigente, así que dentro de la hora nada se recalcula y el resultado no puede parpadear;
  además ahorra ~200 pedidos históricos por pasada. Fuera del horario (pre-market, post-cierre, fin
  de semana) todas las horas comparten la época de la última rueda cerrada: se re-analiza **una
  sola vez** después de las 16:00 ET para tomar el cierre definitivo y después nada hasta la
  apertura. Un análisis fallido (`None`) nunca es "fresco" → se reintenta en la pasada siguiente,
  no en una hora. `SIGNALS_INTRADAY_REFRESH_MINUTES = 0` restaura el modo viejo (solo cierres
  confirmados, sin gate). Cada análisis viaja con `epoch`, `as_of` (fecha de la barra usada) y
  **`live_bar`** (la vela todavía se está formando).
  **Contrapartida asumida y documentada**: el backtest solo ve barras CERRADAS, así que durante la
  rueda la señal en vivo corre sobre una barra que sus estadísticas nunca midieron — la vela puede
  revertir antes del cierre. Medido: las stats del backtest salen **idénticas** en los dos modos
  (la última barra no puede abrir un trade que resuelva), lo que cambia es la señal de hoy. Ejemplo
  real 2026-09-23 11:00 ET: AMD "VIRANDO A VENTA" (cierre de ayer) vs **VENTA FUERTE** (rueda en
  curso); SPY y NVDA NEUTRAL vs VIRANDO A VENTA.
  `_drop_partial_bar` ahora solo descarta la vela de hoy cuando el refresco está en 0 — pero en
  **los dos modos** descarta una última barra con cierre NaN (yfinance la devuelve antes de la
  apertura y envenena indicadores y precio).
  El footer dice "Señales: rueda en curso, 11:00 ET" o "Señales: cierre del <fecha>"
  (`signals_label` en `/api/data` y `/api/etf-data`; **`signals_as_of` sigue siendo la FECHA** —
  es la referencia que compara `_asOfBadge`, no tocarla).
  **OJO: `bot.py` (el bot que ejecuta órdenes) siempre usó la barra viva** — ahora el dashboard y
  el bot miran lo mismo, pero el bot no tiene gate horario.
  ⚠ El gate y la barra viva están también en `bridge/main.py` ⇒ **requiere reinstalar el bridge**
  (`rm -rf ~/.ib-bridge && curl -sL .../install-bridge.sh | bash`); hasta entonces el cloud sigue
  mostrando el cierre confirmado del día anterior.
- `MAX_PER_TRADE = 5000` USD
- `STOP_LOSS_PCT = 3.0`, `TAKE_PROFIT_PCT = 8.0`
- `MAX_OPEN_POSITIONS = 10`
- `EXECUTE_SELL_SIGNALS = False` — el bot no ejecuta la señal SELL (ver el punto 8 del bloque
  "lado VENDEDOR" en Signal Logic). No apaga ningún corto: `bot.py` nunca los abrió; apaga el
  cierre discrecional de un largo, que medido sale peor que aguantar el bracket.
- MACD: 12/26/9, RSI: 14/21, Koncorde EMA: 255
- `SIGNAL_TURN_LAG = 3` — ventana del giro (ver "VENTANA DEL GIRO" en Signal Logic). Tocarlo
  obliga a tocar las 4 copias; con 1 el gatillo de compra tiene expectancy negativa.
- Backtest: `BACKTEST_COST_PCT=0.10` (round-trip), `BACKTEST_COOLDOWN=True`,
  `BACKTEST_ROBUST_TRADES=12` (muestra para confianza plena), `BACKTEST_TREND_SMA=200`,
  `BACKTEST_BASELINE_STRIDE=5` (cada cuántas ruedas se toma una entrada incondicional para medir
  el baseline del símbolo — la vara del edge; ver "EDGE SOBRE BASELINE" en Backtest & Calibración)

## Web Dashboard (vista_web.py)
- Default chart period: 1Y (scanner, top recommendations, portfolio)
- **Stack de gráficos sincronizados (`scRenderStack`/`scBuild`, 2026-07)**: velas + MACD + RSI +
  Koncorde son 4 paneles **Lightweight Charts** apilados que comparten eje de tiempo, rango visible
  (`subscribeVisibleLogicalRangeChange`) y crosshair (`subscribeCrosshairMove`+`setCrosshairPosition`).
  Al pasar el cursor por cualquier panel se marca el mismo instante en los otros y cada header muestra
  la lectura de valores (`fmt(i)` → O/H/L/C, Hist/MACD/Señal, RSI, Verde/Marrón/Azul/Media). **Chart.js
  se eliminó** (los indicadores ya no son canvas): un único motor reutilizable sirve a los 6 sitios
  (`scStackHTML(key,legend)` para el markup, `_scReg[key]` para el registro): escáner acciones
  (`scan_<idx>`), rec acciones (`rec_<idx>`), escáner ETF (`etf_<idx>`), rec ETF (`etfrec_<idx>`),
  Mi Cartera (`port_<sym>`) y Trades Históricos (`th_<idx>`). Alineación: todos los paneles usan las
  MISMAS marcas de tiempo (índice-paralelo a `ohlc`; nulls → whitespace para no desalinear el rango
  lógico) y se igualan los anchos de escala (`rightPriceScale.minimumWidth`).
  **Gotchas del stack (costaron debugging)**: (1) una vela con OHLC null (NaN del server —
  `_clean` de `to_json` mapea NaN→null; típico: barra parcial del día en curso de yfinance) NO es
  whitespace para LW (null ≠ undefined) y rompe la serie en silencio → panel de precio vacío y eje
  sin ticks mientras MACD/RSI pintan (sus arrays limpian NaN→0). `scBuild` mapea velas inválidas a
  `{time}` (whitespace, mantiene alineación) y `_fetch_trade_chart_data` hace dropna del OHLC.
  (2) si el stack se construye con el contenedor oculto/ancho 0, `fitContent` se pierde y queda el
  barSpacing default anclado a la derecha (80% del panel vacío a la izquierda) — `_scRefitIfDegenerate`
  (llamado desde `_scEqualize`) lo detecta y re-encuadra sin tocar zoom/pan legítimos.
- **La fila del escáner NO trae el chart (2026-12, `chart_lite` + `/api/chart/<sym>`)**. Cada fila de
  `/api/data`/`/api/etf-data` mandaba el chart entero (~350 KB: 1.253 barras de OHLC+MACD+RSI+Koncorde+5
  medias), **~38 MB por refresco por pestaña**, armados y serializados dentro del loop de gevent del cloud.
  Ahora la fila lleva `lite` (`vista_web.chart_lite`, compartida por local y cloud): últimos 252 cierres
  (sparklines 30D/1A, Δ vs cierre previo), solo los `*_val` de las medias (columnas MA, sort, resumen), cola
  de 20 RSI, `has_pe` y una firma `v` (`chart_version`: largo|última fecha|último cierre). El chart completo
  se pide al expandir: `_chartGate(sym, rerender)` → `_ensureChart` (GET `/api/chart/<sym>?v=`, cache JS por
  firma, se invalida sola cuando cambia la vela viva) y `_chartFor` lo lee **primero**. Pasan por el gate los
  **6** stacks (escáner acciones/ETF, recs acciones/ETF, cartera, pendientes): las tarjetas también dibujaban
  desde el chart de la fila — su payload propio trae solo 90 velas pre-sliceadas. Medido en producción:
  `/api/data` 38 MB / 4,2 s → **584 KB / 0,56 s**; `/api/chart/AAPL` 369 KB / 0,3 s. Regla: **ningún
  consumidor JS nuevo puede leer `r.chart` de una fila** — si necesita algo de la serie, o va a `lite` (y se
  agrega a `chart_lite`) o pasa por `_chartFor` tras el gate. Tests: `tests/test_chart_lite.py`.
- **Frecuencia de velas por ventana** (`SC_INTRADAY`/`SC_DAILY_BARS` en el JS): ALL/5Y/1Y/3M → **diario**
  (ya no semanal — `toWeekly` se retiró; con LW el detalle renderiza ~1300 velas diarias sin problema),
  1M → 1h, 1W → 30min, 1D → 15min. Intradía vía `/api/bars/<sym>/<1h|30m|15m>` ("4h" legado): IB si está
  conectado, **fallback yfinance** (`_bars_payload_yf`). **El endpoint ahora devuelve indicadores**
  (`{ohlc, macd, rsi, koncorde}`) calculados sobre las mismas barras intradía con calentamiento amplio
  (`_attach_bar_indicators` + `indicators.calculate_all`, redondeo NaN-safe vía `_safe_round`) — así los
  4 paneles siguen sincronizados también en intradía (antes intradía solo tenía velas). El cloud usa el
  mismo `_bars_payload_yf` (importado de `vista_web`) para paridad.
- `compute_top3()` muestra `config.TOP_RECOMMENDATIONS` (5) recomendaciones en cada scanner
  (acciones y ETFs, local y cloud). El nombre `top3`/`renderTop3` se conserva por historia;
  el render itera sobre la longitud del array, no asume 3.
- **Mi Cartera — veredicto y narrativa coherentes (2026-07)**: `_compute_position_verdict` pondera,
  además del sistema, la **estructura del gráfico** (techos/pisos reales vía `_find_sr_levels`,
  canal de regresión ±2σ, asimetría de aguantar una lectura bajista: caída proyectada vs. distancia
  a la invalidación) y expone `verdict["tech"]` para que `_generate_position_recommendation` cite
  LOS MISMOS niveles (no recomputa). VENTA INMINENTE con `bear > bull` ⇒ headline "HOLD — ALERTA DE
  VENTA" y los factores dominantes del reason salen del lado bajista (no citar factores alcistas
  contradiciendo la tesis). La narrativa habla desde la óptica del TENEDOR largo: con label bajista
  el target de abajo es "caída proyectada" y el stop de arriba es el techo que ANULA la lectura
  (nunca "piso de invalidación"); el stop de protección del largo se calcula aparte (piso fuerte
  cercano −0.5·ATR, o 2·ATR bajo el precio) porque el `stop_sug` bajista queda ARRIBA del precio y
  no sirve como stop de la posición. Usa `position["precio_actual"]` (vivo de IB) para "hoy cotiza"
  y P&L, no `data["price"]` (cierre del análisis) — antes mezclaba y los % no cuadraban. La
  tendencia de fondo lee JUNTOS precio-vs-SMA200 y el cross ("alcista... aunque death cross"), no
  "alcista (death cross)". **JS**: todo signo/etiqueta/color de objetivo sale de
  `_labelIsBearish(signal_label)` (espejo del Python, incluye SOBRECOMPRA) — NUNCA de
  `signal==='SELL'`, que mostraba "+12%" verde en una VENTA INMINENTE (signal HOLD). El P&L en $
  lleva signo explícito (antes `Math.abs` sin '-'). El panel de posición rotula "Riesgo a la baja"
  / "Invalidación (techo)" cuando el label es bajista (misma corrección aplicada en Top
  Recomendaciones y ETF Top Recomendaciones: "Stop Loss" plano por "Invalidación (techo)" cuando
  `_labelIsBearish` da bajista).
- **Órdenes pendientes en IBKR (2026-07)**: `reqAllOpenOrders` ya se pedía (`portfolio.fetch_open_orders`)
  pero solo se leía para extraer SL/TP de posiciones YA existentes (`extract_sl_tp_by_symbol`) — una
  orden de ENTRADA cargada en IB sin fill (sin posición todavía, p.ej. un LMT de compra que no llegó
  al precio) se pedía y parseaba pero se descartaba en silencio (el campo `entry_limit` quedaba
  calculado y sin usar). `extract_pending_entries(open_orders, held_symbols)` (`portfolio.py`) cierra
  ese hueco: toma las órdenes con `parent_id==0` (no son hijas SL/TP de un bracket, ver
  `bot.py create_bracket_order` — el parent nace con `parentId=0`, los hijos con `parentId=<id del
  parent>`) para símbolos SIN posición. `analyze_portfolio()` pide `open_orders` **antes** del early
  return de "sin posiciones" (antes solo se pedía dentro del branch con posiciones activas, así que
  una cartera vacía con una orden cargada nunca la mostraba) y arma `pending_orders` reusando
  `build_position_analysis_fn` sobre un stub de posición (`cantidad=0`, `costo_promedio=0`) — el
  pipeline de veredicto/narrativa ya tolera esos campos en 0/None con gracia. `cloud/server.py`
  duplica el wiring (mismo `extract_pending_entries` importado de `portfolio.py`, no hace falta
  duplicar la función) usando `_build_cloud_position_analysis` + `analysis.get(sym)` del store
  alimentado por el bridge — el bridge ya reenvía `open_orders` completo en `portfolio_data`, cero
  cambios ahí. **UI**: sección nueva "Órdenes pendientes en IBKR" en Mi Cartera (`renderPendingOrdersList`,
  oculta si `pending_orders` está vacío), un accordion por orden con el MISMO stack de charts
  sincronizado (`scRenderStack` key `pend_<sym>`) que las posiciones reales — sin veredicto/CTA
  (mostrar `verdict_reason`/`_generate_position_recommendation` sería engañoso: esa narrativa asume
  que ya se entró, dice "Entraste en X" — para pendientes solo se usa `rec.thesis`, el racional
  técnico neutro del escáner). `_portAnalDecorate` dibuja además la línea de la orden pendiente
  (ámbar, `pos.is_pending && pos.pending_order.price`) y, para posiciones reales, el SL/TP **real**
  activo en IB (`pos.stop_loss`/`pos.take_profit`, punteado) — antes esos dos niveles solo se
  mostraban como texto en el panel lateral, nunca en el gráfico (el Target/Stop sólido del chart es
  la sugerencia del sistema, no la orden real cargada).
- **Tabla del scanner (rediseño 2026-07)**: header en dos niveles — fila de grupos (`.lh-groups`:
  Activo · Precio vs media móvil · Momentum · Backtest 5A · Tend., con `grid-column:span N`) sobre
  la fila de columnas (`.lh-cols`). El grid de 18 columnas vive en `.lh-groups,.lh-cols,.stock-row`
  (min-width 1020px); el sort sigue anclado a `#list-header [data-col=...]` (spans anidados OK).
  Celdas compuestas: `fsym` (ticker + $vol 20d), `fpx` (precio + Δ vs cierre anterior), `fstr`
  (fuerza + micro-barra coloreada por dirección del label), `frsi` (píldora por zona `.rsi-os/osl/
  obl/ob`), `fv` (valor + `.okdot` si la condición de giro se cumple, tooltip = detail), `fcond`
  (3 puntos `.cond-dot`), `fconf` (número + micro-barra). Todos con tooltips `title`. Los headers
  están duplicados para acciones (`sortListBy`) y ETFs (`sortEtfListBy`) — cambiar ambos.
- Columnas "30D" y "1A" (grupo Tend.) en ambos scanners: mini sparklines SVG (`trendSparkCell(r,
  nDays,label)`, default 30) de los cierres de `chart.ohlc`, verde/roja según el cambio; sortables
  por `_trendPct(r,nDays)` (`data-col="trend"` / `"trend1y"`). El 1A usa 252 cierres con downsample
  a ~60 puntos (252 pts × 200 filas inflan el DOM). Las filas "sin datos" llevan celdas vacías
  extra para cuadrar el grid.
- **Enriquecimiento (grupos "Mercado" y "Wall Street", 2026-07)**: módulo `enrichment.py` compartido
  por local y cloud (server-side; el bridge NO se toca — cero reinstalls). Bloque `ext` por símbolo
  en `/api/data` y `/api/etf-data`. Mercado (beta propio 12m diario vs SPY vía cov/var + RS 30d +
  RVOL con proyección de sesión): UNA descarga batcheada `yf.download` del universo + SPY, refresco
  15 min (`refresh_market_metrics`). Wall Street (consenso analistas `recommendationMean` + precio
  objetivo, insiders 90d, `shortPercentOfFloat`): fetch por símbolo TTL 24h, thread de fondo con
  rate-limit 0.6s, persistido en `enrichment_cache.json` (local; cloud sin disco — Railway efímero).
  Celdas JS: `fbeta/frvol/fanalyst/fins/fshort` (tooltips explicativos); sort cols `beta/rvol/
  analyst/insiders/short_int`. ETFs muestran `---` en Wall Street (sin cobertura). Arranque:
  `enrichment.start_background(symbols_getter, persist_path)` en `main()` local y a nivel módulo en
  `cloud/server.py`.
- **Top Recomendaciones colapsable**: arranca comprimida (`_top3Collapsed=true`) mostrando solo la
  barra de título + chips `#N SYM ±obj%` (`_t3Chips`); clic en el título expande/colapsa
  (`toggleTop3Sec`/`toggleEtfTop3Sec` re-renderizan desde `_top3Data`/`_etfTop3Data`). El resumen
  de cada tarjeta muestra **Objetivo** (ganancia esperada, `recObjetivo`: `target_pct` con signo
  según dirección del label) antes de Score/Fuerza/WR/R/R.
- **Empty states**: los headers de tabla (`#list-header`/`#etf-list-header`) nacen con
  `display:none` y `update()`/`updateEtf()` los muestran solo cuando `total>0` — sin header
  flotando sobre el spinner. `.tab-loading` es una tarjeta (surface + borde + min-height) usada
  por todos los tabs.
- **La barra de contadores por signal_label ya NO existe** (se retiró del DOM). Su cálculo quedó vivo como
  código muerto en `_renderStockList`/`_renderEtfList` hasta 2026-09; de esos contadores solo sobrevive `total`,
  que decide si se muestra el header de la tabla.
- Thesis includes: signal label + direction, indicator status (MACD hist, RSI level, Koncorde vs media), moving averages (SMA200/50/20 + golden/death cross), institutional flow (Koncorde azul), target with consistent direction, fundamentals
- Portfolio "Composicion por Tipo" and "Distribucion por Sector" sections removed
- **Theme: "Cobalto Suizo" (light)** — white surfaces on warm-grey bg (#f4f4f1), cobalt accent (#2456e6),
  buy green #0b7a4b, sell red #c22436, hold amber #b45309. Tokens live in the `:root{...}` block of
  `DASHBOARD_HTML`; chart colors (Lightweight Charts / canvas payoff) are passed via JS literals,
  NOT CSS — when changing palette, sweep both. Dark-theme colors must not be reintroduced (user explicitly
  chose light background for readability).

## Mi Cartera — la ficha de posición (`position_thesis.py`, revamp 2026-11)
Feedback que lo originó: *"la información está toda dispersa"*, *"necesito entender si cuando la
compré los indicadores estaban dando una señal"*, *"si hoy estamos en la misma tesis o hubo muchas
invalidaciones"*, *"el costo promedio no está marcado"*, y recomendaciones que *"no se sabe"*.

- **Una sola ficha por posición.** El tablero `#port-verdicts` dejó de ser una segunda tarjeta
  (tenía su propio veredicto, métricas y narrativa, distintas de las del acordeón de abajo: la
  misma posición contada dos veces es el origen literal de "está todo disperso") y pasó a ser un
  **índice** de chips (`.port-idx-chip`: ticker, P&L, veredicto, ⚠ si `urgency==='high'`, y un
  punto con el color del estado de la tesis) que abre y scrollea la ficha. Todo el contenido vive
  en `renderPortAnalysisList`, con **orden fijo**: `_posFacts` (tu posición) → `_thesisBlock` (la
  tesis de entrada + qué pasó en el medio) → el cuadro técnico de hoy (con las 3 condiciones y su
  lectura) → qué hacer (narrativa + `_verdictFactors`).
- **`position_thesis.py` reconstruye el pasado con el MISMO motor del presente.** Módulo puro (sin
  IO; el caller pasa el DataFrame), así que local y cloud narran idéntico y **el bridge no se
  toca**. Tres identidades que lo hacen válido, y que hay que preservar:
  1. `indicators.py` es **causal** ⇒ los indicadores se calculan UNA vez sobre los 5 años y para
     una fecha pasada se **cortan las series ya calculadas** (`_slice_ind`). Test: cortar ==
     recalcular desde cero en esa barra.
  2. `signals.generate_signal` es **puro** (no importa `datetime`, lee todo de la última fila):
     cortar la serie ES evaluar esa fecha. **No reimplementar las condiciones** — `backtester.py`
     ya es una copia y CLAUDE.md advierte sobre las cuatro copias del gatillo; una quinta
     desincronizada haría que la ficha narre una entrada que el sistema nunca habría disparado.
  3. `patterns.detect(highs[:i+1], ...)` ancla todo en `closes[-1]`: cortar es la API del módulo,
     es lo que ya hace `validate_history`.
- **La serie sale SIEMPRE de yfinance a 5 años** (`_thesis_history`, cache por día), nunca de IB y
  nunca de una ventana corta: con menos de ~90 barras de calentamiento el Koncorde devuelve
  `verde`/`azul` en NaN y el MACD/RSI de la fecha de entrada salen sesgados (medido: rsi 56.70 vs
  56.21, hist −1.294 vs −0.951). Una ficha con esos números describe una entrada que no existió.
- **La fecha de entrada es la del EPISODIO vigente** (flat→flat), no el fill más viejo del símbolo:
  `_entry_since_map` la toma de `build_trades_history()["open_positions"][].since`. Si compraste,
  vendiste todo y volviste a entrar, la tesis es la de la segunda entrada. Respaldo:
  `min(entry_fills.time)`. Sin ninguna de las dos ⇒ `status="sin_historial"` y la ficha **lo dice**
  (con el CTA de Flex) en vez de inventar una entrada. En el cloud el mapa sale del mismo armado
  flex+seed+live del tab de Trades, cacheado 10 min aparte (`_entry_since_for`) porque
  `/api/portfolio` se refresca cada 15s.
- **Estados de la tesis**: `sin_senal` (la compra no salió de una señal del sistema — es la
  respuesta literal a la pregunta del usuario, y es el caso más frecuente en esta cartera),
  `intacta` (con sufijo "aunque más floja" si cayeron condiciones o fuerza: mismo lado ≠ misma
  convicción), `debilitada`, `invalidada` (la figura de la entrada perdió su nivel de anulación) y
  `dada_vuelta`. Los hitos (`_walk`) registran giros de lado, señales 3/3, cruces de SMA200 y el
  cumplimiento/ruptura de la figura de entrada. "Sin convicción" exige `flips>=3` **y** `held>=60`:
  3 giros en 40 ruedas puede ser un mercado nervioso.
- **`label_direction` duplica la regla de `_label_is_bearish`** (no puede importar `vista_web`:
  ciclo). Ojo con la TRAMPA DE SUBCADENAS — hay test de paridad sobre los 11 labels.

### Bugs que este revamp cerró (no reintroducir)
1. **Los 4 párrafos del veredicto salían pegados en un bloque.** `DASHBOARD_HTML` es un raw string,
   así que `split('\\n\\n')` llegaba al JS como backslash+n literal: el split **nunca partía**, no
   había `white-space:pre-wrap` y el resaltado del bloque `Recomendacion:` nunca se disparaba.
   Era la causa mecánica de "se lee raro". Test: §14c.
2. **La rama que decía "no sé".** `"Recomendacion: MANTENER. Sin condiciones tecnicas cerca de
   activarse; revisar en el proximo ciclo."` — y como `verdict_summary` es el ÚLTIMO párrafo, esa
   frase era justo lo que se veía colapsado en la tarjeta. Ahora se dice con números cuánto falta
   (RSI a sus dos umbrales, distancia a la SMA200 en ATR, techo/piso más cercano con sus toques) y
   se cita el estado de la tesis de entrada. Hay test de que ninguna rama difiere la respuesta.
3. **El veredicto calculaba el porqué y lo tiraba.** `_compute_position_verdict` pondera ~19
   factores y el payload exportaba solo el string: la ficha mostraba una acción que no podía
   explicar. Ahora viajan `verdict_factors`, `bull_score`, `bear_score` y `verdict_tech`.
4. **La línea de costo promedio quedaba FUERA de la ventana visible.** Las `priceLine` de
   Lightweight Charts **no participan del autoescalado**: en una posición bastante por debajo de su
   costo la línea existía y no se veía — medido en vivo, rango 36.44–40.35 con el costo en 58.
   Las priceLines marcadas `scale:true` ahora fuerzan el rango (`autoscaleInfoProvider` sobre la
   serie de velas), con guarda contra unidades mezcladas (±10× el precio) para que una prima de
   opción no aplaste el eje. El flag se borra antes de `createPriceLine` (LW lo rechaza).
5. **`costo_promedio == 0` emitía "breakeven $0.00"** y `"Entraste en X"` sobre una orden pendiente
   que nunca se ejecutó. Ahora `be_ref` degrada y la rama de pendiente le gana a la de entrada.
6. **Cloud: no filtraba `secType`** (el local sí, `portfolio.py`), así que una posición de opciones
   entraba con `averageCost` **por contrato (×100)** y con símbolo OCC que `analysis` nunca tiene
   ⇒ línea de costo 100× fuera de escala y ficha sin gráfico.
7. **Cloud: `win_rate`/`avg_return` ramificaban por `sig == "SELL"`** en vez de
   `_label_is_bearish(signal_label)`. Con "VENTA INMINENTE" (signal = HOLD) el cloud mostraba los
   números del lado contrario al local.
8. **DOS CACHÉS DEL MISMO TTL SE TRENZAN Y CONGELAN EL MAPA (2026-11, cazado en producción).**
   `_entry_since_for` (cloud, 600s) llamaba a `_entry_since_map`, que tenía *su propia* caché de
   600s con el mismo path como clave. Cuando la externa expira y llama a la interna, a la interna
   le faltan centésimas para vencer ⇒ devuelve el mapa viejo ⇒ la externa lo re-cachea otro ciclo.
   **Nunca se refresca.** Síntoma real: NVDA faltaba en el mapa del arranque en frío (Flex todavía
   sin responder) y la ficha decía "SIN HISTORIAL DE ENTRADA" para siempre, mientras
   `/api/trades-history` ya listaba `NVDA LONG 75 desde 2026-10-30`. Las otras 6 posiciones
   andaban, que es lo que hacía parecer que el problema era del símbolo. Regla: **si el caller
   cachea, la función no cachea** — `_entry_since_map` solo cachea el caso local (sin `trades_file`).
   Además, un mapa VACÍO se cachea 60s y no 600: casi siempre es un arranque en frío, no un usuario
   sin historial. Test: §14.
9. **El P&L de la tesis sale de la POSICIÓN (vivo de IB), no del cierre de yfinance.** El resumen
   decía "-11.3%" al lado de un header que decía "-11.2%" — la misma mezcla que esta sección ya
   documenta para la narrativa. Como el P&L cambia con cada tick y el resto de la tesis se cachea
   por día, la frase del P&L vive FUERA del resumen cacheado (`_pnl_bit` + `_with_pnl`).
10. **Sin entrada reconstruida no se dibuja la columna "CUANDO COMPRASTE" vacía**: una caja que
   dice "sin datos" al lado de otra llena parece un render roto. Se muestra solo el cuadro de hoy.

Tests: `tests/test_invariantes.py` §14 (paridad de dirección, causalidad del corte, el snapshot de
hoy == `generate_signal` sobre la serie completa, sin fecha no se inventa, y los 4 invariantes de
presentación). ⚠ **No requiere reinstalar el bridge**: todo el cálculo nuevo es server-side.

## Opciones en Mi Cartera (`option_position.py`, 2026-11)
Feedback que lo originó: *"algunas de mis tenencias son opciones, tanto calls como puts, y las
estás analizando en cartera como si fuesen acciones. Tengo un put de ROP y me decís vender, cuando
en realidad estoy dentro de la estrategia definida: esperamos que la acción caiga y el put se
revalorice"*.

- **El defecto de fondo**: para IB, `contract.symbol` de un contrato **ES el subyacente**. Mi
  Cartera tomaba ese símbolo, corría el análisis técnico de la acción y escribía el veredicto desde
  la óptica de un **tenedor largo de esa acción**. Con un PUT comprado eso sale del revés: "VENTA
  3/3", "perdió la SMA200", "death cross" — la tesis del tenedor **cumpliéndose** — producían
  `verdict="SELL"`, headline "VENDER" y una alerta "VENDER ROP" en el banner.
- **Una opción es una apuesta DIRECCIONAL sobre el subyacente + un reloj.** `option_position.py`
  (puro: sin IO, sin ibapi, sin pandas — por eso local y cloud narran idéntico) traduce la tenencia
  a esos términos: `exposure` (call comprado / put vendido ⇒ **alcista**; put comprado / call
  vendido ⇒ **bajista**), DTE, breakeven, moneyness, intrínseco/extrínseco, y la vara honesta:
  cuánto tiene que moverse el subyacente hasta el breakeven **contra cuánto suele moverse** en los
  días que quedan (`breakeven_in_moves` = necesario / (ATR·√DTE)).
- **`fav`/`adv`, no `bull`/`bear`.** `_compute_position_verdict` sigue puntuando el SUBYACENTE
  igual que antes, y recién al final mapea cada factor a `for_holder` ('fav'/'adv'/'neutral') según
  la exposición. **Para una acción larga `fav==bull` y `adv==bear`**, así que el camino de siempre
  no se mueve ni un punto (hay test). El JS agrupa por `for_holder`, nunca por `side`.
- **Factores que una acción no tiene** (se suman a fav/adv, `side="option"`): *Reloj del contrato*
  (DTE ≤7 / ≤21 / ≤45 → 12/8/4 pts; **en contra del comprador y A FAVOR del vendedor**),
  *Breakeven* (en movimientos típicos: ya pasado ⇒ +10 fav … >2 movimientos ⇒ 10 adv) y
  *Moneyness*. Sin esto el consejo es incompleto: una tesis que se cumple tarde, con la opción
  vencida, no sirve de nada.
- **Cadena de decisión propia** (el chain de acciones dice "SUMAR", "promediar", "subir el stop":
  nada de eso aplica): vencimiento ≤5 días ⇒ CERRAR/ROLAR; ≤15 días con ganancia ⇒ tomar;
  `adv` dominante ⇒ cerrar o reducir; +80% ⇒ tomar ganancias; `fav` dominante ⇒ **"HOLD — LA TESIS
  SE ESTÁ CUMPLIENDO"**.
- **Unidades (la trampa de siempre)**: IB manda `averageCost` de una opción **POR CONTRATO**
  (prima × multiplicador) y `marketPrice` **POR ACCIÓN**. El total en dólares usa el de contrato;
  todo lo que se muestra o se compara contra el strike es la prima **por acción**. Y el precio de
  referencia del veredicto y de la narrativa es el del **SUBYACENTE** — `precio_actual` de un
  contrato es su prima, y compararla contra la SMA200 de la acción era el bug en su forma más
  literal ("hoy cotiza $14.10" sobre una acción de $480).
- **Identidad**: `pos["key"]` (`ROP_20270115P00500000`) para el DOM y los charts, `pos["underlying"]`
  para los datos, `pos["display_symbol"]` para leer. Sin eso, dos contratos del mismo activo — o la
  acción y una opción sobre ella — compartían id de acordeón y key de chart, y `_findPortPosition`
  devolvía siempre el primero.
- **Lo que NO se dibuja**: la línea "TU COSTO" (es una prima: con `scale:true` aplastaba el panel
  entero, mismo bug que el costo promedio fuera de escala) y los fills como precio. En su lugar van
  **Strike** y **BREAKEVEN**, que sí viven en la escala de la acción; los fills de un contrato
  marcan la FECHA (LW ubica los markers por tiempo, no por precio) y se etiquetan "prima $X".
  Los fills llegan mezclados porque IB los reporta con el símbolo del subyacente: `sec_type` los
  separa (`get_executions_for_symbol` ahora lo expone).
- **La fecha de entrada sale de SU pata**, no del ticker: `build_trades_history().open_positions`
  emite `leg` estructurada ({root, expiry, right, strike}) y `_entry_since_map` la indexa con
  `option_position.since_key`. Con el subyacente se tomaría la entrada de la ACCIÓN.
- **Las alertas de una opción salen del VEREDICTO, no de `signal`**: `_generate_portfolio_alerts`
  ramificaba por `signal == "SELL" and cantidad > 0` — el mismo bug en otra superficie.
- **Degradado explícito**: si llega `secType="OPT"` sin right/strike/expiry ni localSymbol (bridge
  viejo), `option_unresolved=True` y la ficha **dice que no puede leer el contrato** y pide
  reinstalar el bridge, en vez de narrarlo como una tenencia larga. Decir "no sé" es la única
  respuesta honesta cuando no se sabe si es call o put.
- **Lo que queda fuera a propósito**: `signal_counts` del header sigue contando la señal del
  SUBYACENTE (describe la lectura técnica de la tenencia, no la acción recomendada), y el `WR`/`Ret.
  Prom.` de la tarjeta siguen siendo los del label del escáner — cambiarlos sería una afirmación
  nueva, no una corrección.
- ⚠ **Requiere reinstalar el bridge** (`rm -rf ~/.ib-bridge && curl -sL .../install-bridge.sh | bash`):
  `updatePortfolio` ahora reporta right/strike/expiry/multiplier/localSymbol y `split_held` mergea
  el subyacente de una opción en la watchlist (sin eso la ficha sale sin gráfico). Hasta entonces el
  cloud muestra el estado degradado de arriba.

Tests: `tests/test_invariantes.py` §16 (exposición de cada pata, unidades de la prima, breakeven de
call y put, reconstrucción desde el OCC, claves distintas, el caso ROP del usuario y su espejo, el
reloj, la acción larga sin cambios, la alerta por veredicto y el degradado).

## Estrategias de opciones: varias patas = UNA apuesta (`option_strategy.py`, 2026-11)
`option_position.py` arregló la lectura de **una** pata. Pero una pata rara vez es la apuesta: con
un bull call spread (CAT **+C750 / −C850**) la ficha mostraba **dos tarjetas que se contradecían** —
"gana si CAT SUBE" y "gana si CAT CAE" — cuando son una sola posición alcista con techo. El mismo
descalce que el bug original, un nivel más arriba.

- **La lectura sale del PAYOFF, no de un catálogo de spreads.** `analyze_payoff` evalúa
  `Σ qty_i · mult_i · (intrínseco_i(S) − prima_i)` con `qty` **con signo**, y de ahí derivan sin
  casos especiales: breakevens, ganancia y pérdida máximas, si alguna es ilimitada, y la
  **dirección** (pendiente del payoff a cada lado del precio). El nombre ("Bull call spread",
  "Collar", "Strangle") se reconoce aparte y es **solo una etiqueta**: si no se reconoce, la
  lectura sigue siendo correcta.
- **Nada de grilla uniforme: el payoff es lineal a trozos con quiebres EXACTAMENTE en los
  strikes.** Se evalúa en `0`, en cada strike y en un punto lejano; máximos, mínimos y breakevens
  caen todos ahí y la interpolación entre quiebres es exacta. La grilla uniforme daba **dos
  lecturas falsas**: "pérdida ILIMITADA" en 15 calls comprados (el tramo plano de abajo tocaba el
  borde) y "ganancia ILIMITADA" en un put comprado (la grilla cortaba antes de S=0). **Hacia abajo
  el precio tiene piso (cero); el único lado realmente abierto es el alza**, y lo dice la pendiente
  del último tramo.
- **Una estrategia ES, para el motor, lo mismo que una pata**: una dirección, un reloj y un
  breakeven. `as_option()` la devuelve con la forma de `option_position.describe` (con
  `strike`/`right` en `None`, que `enrich` ahora saltea) ⇒ **el veredicto y la narrativa no tienen
  un camino nuevo**. `collapse()` reemplaza las patas por una posición fusionada; la usan el local
  y el cloud, misma función.
- **El riesgo abierto es lo más importante y NO se ve mirando las patas de a una.** Un call vendido
  con acciones que lo cubran es una covered call; sin ellas, pérdida **ILIMITADA**. Pesa como factor
  del veredicto (−10), sale en rojo en la ficha y se dice en la narrativa. Caso real medido: WMT
  +P116/−C127 **sin acciones de WMT** no es un collar, es un short sintético desnudo.
- **La acción NO se absorbe en el grupo**: sigue siendo su propia ficha (es una tenencia real con
  su propia tesis) y el grupo solo la **usa como contexto** para distinguir collar de short
  sintético y covered call de call desnudo. Una pata sola tampoco se fusiona, pero igual lleva
  `strategy` adjunta: ahí vive esa advertencia.
- **Contratos**: en un spread cada pata es un lado del MISMO contrato (3×750/850 = 3 spreads); en
  varios tramos de la misma apuesta se SUMAN (3+12 calls = 15). `max` vs `sum` según si todas las
  patas van para el mismo lado.
- **Totales de la cartera**: se acumulaban pata por pata y en un spread las patas se compensan —
  sumar sus valores absolutos inflaba la cartera. `total_value`/`total_cost` se recalculan después
  del `collapse`.
- **Estrategia NO direccional** (straddle, strangle, cóndor): el sistema lee DIRECCIÓN y la apuesta
  es sobre AMPLITUD, así que puntuar bull vs bear sería inventar. El veredicto dice
  "HOLD — NO DIRECCIONAL" y explica que su lectura no decide nada ahí.
- **Límites asumidos**: se agrupa por **(subyacente, vencimiento)**, así que un calendar/diagonal
  queda en patas sueltas en vez de mal clasificado (hay test); y la detección de mariposa/cóndor
  por strikes no está afinada (caen en "Estructura de N patas", con el payoff igual de correcto).

### Posiciones CORTAS en acciones (mismo bug, sin opciones de por medio)
`bot.py` nunca abre cortos, pero la cuenta puede tenerlos (caso real: **BRK B −160**). El veredicto
asumía un tenedor LARGO, así que una lectura alcista contaba como favorable y el chain decía
"VENDER" — que sobre un corto es la tesis cumpliéndose, y además es ambiguo (¿vender más, o
cerrar?). Ahora `cantidad < 0` en una acción da `exposure="bajista"`, fav/adv se dan vuelta igual
que con un put, y hay una rama propia de decisión con el vocabulario correcto (**CUBRIR**, que es
comprar). Una acción larga sigue **sin** `exposure` y su camino no cambió (hay test).

Tests: `tests/test_invariantes.py` §17 (fusión del spread, payoff exacto del vertical, el call
comprado sin pérdida ilimitada, el put con ganancia acotada, el call vendido desnudo vs collar vs
covered call, el factor de riesgo abierto, la narrativa del paquete, el corto en acciones y el
calendar que no se inventa). ⚠ **No requiere reinstalar el bridge**: todo es server-side.

## Figuras Técnicas (`patterns.py`, 2026-08)
- **Motor compartido** de figuras chartistas por reglas, extraído del detector que nació en
  `market_pulse.py` (que ahora es un wrapper fino sobre `patterns.detect`) y generalizado a TODOS
  los análisis: escáner acciones/ETF, Top Recomendaciones, Mi Cartera y el pulso. Server-side puro
  (numpy, sin IO) sobre el `chart` que ya viaja en cada análisis — **el bridge NO se toca**: el
  cloud computa `attach_to_analysis` al recibir cada `analysis_batch`/`etf_analysis_batch`.
- **ANCLAJE UNIFICADO por zigzag (2026-08, crítico — feedback "no entiendo el anclaje")**: TODOS
  los detectores se construyen sobre los MISMOS pivotes mayores (`_zigzag`, window 5, swing mínimo
  max(2.5·ATR, 4% del precio)) sobre el histórico completo — antes usaban `_pivots_arr(window=3,
  lookback=252)`, extremos locales de ±3 barras que en un gráfico de 5 años son ruido y anclaban
  figuras en cualquier wiggle. Consecuencias: "N toques" = N swings mayores al mismo precio (no
  pivotes menores agrupados), y las ventanas de recencia se ampliaron (dobles/HCH n−70, triángulo
  n−160, divergencia n−90) porque los pivotes mayores son más espaciados. El fib usa el MISMO
  zigzag con umbral más grueso (`0.20·rango` del gráfico) para que un impulso dominante no se parta
  en pedazos por rebotes intermedios. **Escala por ventana**: cada figura lleva `scale`
  (`major`=estructura del gráfico global; `short`=banderas/divergencias/velas). `_scScaleFilter` en
  `scRenderStack` dibuja SOLO `major` en ALL/5Y (3 velas en 5Y son 3px — ilegible y sin sentido) y
  todo en 3M/1Y; nada en intradía. El recuadro de velas tiene ancho mínimo 14px para ser visible.
- **Ventana de análisis = 5 AÑOS para TODOS los detectores (2026-08, "para todos los patrones")**:
  la estructura se busca sobre el histórico completo y solo el elemento que CIERRA la figura debe
  ser reciente (así sigue siendo accionable). Cambios: doble/triple techo-suelo ya no compara los
  últimos 2-3 pivotes de la lista sino que agrupa TODOS los pivotes mayores de 5Y que estén al
  mismo nivel (tol max(0.6·ATR, 1.5%), toques separados ≥20 ruedas, span ≤250 ruedas, último toque
  ≤70 ruedas) — antes un doble techo H1+H3 con un H2 más bajo en medio no se veía; HCH de 220 →
  histórico completo (span ≤400, hombro derecho ≤70 ruedas); triángulos/cuñas de 160 → 400 ruedas;
  divergencia RSI de 90 → 250 ruedas. Con ventanas más amplias aparecen más figuras, así que se
  subieron los umbrales: profundidad doble/triple ≥ max(3·ATR, 5%), altura inicial de triángulo
  ≥ max(5·ATR, 8%), palo de bandera ≥ max(6·ATR, 10%). Barrido de 18 large caps: 13 con figura
  (11 `major`), con anclas datadas a meses de distancia (MSFT doble suelo 02/26→07/26, XOM HCH inv
  05/26→06/26→08/26). Las cuñas rotas siguen siendo el eslabón débil según `validate_universe`
  (~26% hit-rate) — su peso en score/veredicto queda chico a propósito hasta tener más evidencia.
- **Detectores**: ruptura de nivel (3+ toques), doble/TRIPLE techo-suelo, hombro-cabeza-hombro
  (+ invertido), triángulos/cuñas (incluye "rota" ≤8 ruedas), banderas de continuación (palo
  ≥3.5·ATR + consolidación ≤55% del palo), cruce dorado/muerte (`include_cross`, solo pulso),
  divergencia RSI/precio, canal/estructura fallback (`include_fallback`, solo pulso). Cada figura:
  `{name, direction, status (en formacion/por confirmar/confirmada/vigente), key_level, breakout,
  invalidation, target (objetivo MEDIDO), priority, text}`. **Fibonacci por SWING SIN QUIEBRES sobre 5 años (2026-08, cuarta
  iteración — feedback "es correcto que el fibo de CPRT esté puesto ahí?" / "agranda la ventana a
  las ruedas de 5 años")**: (1) **terminal** = el máximo o el mínimo de las últimas 250 ruedas, el
  que cierre el swing más grande (así el retroceso está VIVO; debe estar a ≤150 ruedas). (2)
  **origen** = desde el terminal se camina hacia atrás sobre **TODO el histórico (5Y, sin tope)**
  hasta que el precio operó más allá de ese nivel; el origen es el extremo opuesto de ese tramo.
  Resultado: el ancla superior es un techo estructural real — en un barrido de 12 símbolos, 12/12
  anclaron en el máximo de 5 años. Descartes: swing < max(4·ATR, 8% del precio), retr fuera de
  [−35%, 105%]. **Historia de bugs — no volver atrás**: (1) ventana fija 180r → anclaba en el borde
  a mitad de la caída (TEAM $242); (2) zigzag de pivotes mayores → fragmentaba el impulso y elegía
  un tramo interno (USO $102→$142 ignorando $154.08; SLV $80.86 ignorando el pico $109.83); (3)
  ventana auto-expansiva de 250r → el extremo no quedaba "pegado al borde" (índice 6, no ≤2) y no
  expandía: CPRT ancló $50.11 a mitad de la caída en vez de su techo real $64.38 de 433 ruedas
  atrás; (4) tope de 500r en la búsqueda del origen → TEAM anclaba $326 en vez de $483.13.
  `at`/`relevant`/`retr_pct`/`start_off`/`end_off` como antes; el texto nombra los anclajes con
  fecha ("del techo $64.38 (27-11-2024) al piso $26.81 (23-07-2026)").
  **Convicción
  (2026-08, feedback: "patrones muy fuertes del gráfico global, no cualquier cosa")**: doble/triple
  profundidad ≥ max(2.5·ATR, 3.5%), HCH ≥ max(3·ATR, 5%) con cabeza ≥1.2·ATR, triángulo altura
  inicial ≥ max(4·ATR, 6%), bandera palo ≥ max(5·ATR, 8%), ruptura solo niveles de 3+ toques,
  divergencia RSI ≥5 pts. Velas: deriva previa ≥1.2·ATR, rango ≥0.8·ATR, marubozu ≥1.6·ATR,
  doji ≥1.2·ATR, envolvente previa ≥0.5·ATR, harami madre ≥1.4·ATR, máx 2 reportadas — en un
  barrido de 10 large caps: velas 1/10 (antes 3/10), figuras 6/10 prominentes.
- **Dónde pega cada cosa**: `analyze_symbol` adjunta `sig["pattern"]/sig["fib"]` (payload de
  `/api/data`, `/api/etf-data`, top3, deep analysis de cartera). `_compute_price_levels` suma el
  objetivo medido de la figura (prio 0, solo si su dirección coincide con el label) y los niveles
  fib (prio 1) como candidatos NOMBRADOS de target/entrada vía `_pick_directional_target(extra=)` —
  la ventana [0.6,1.8]·mov_esperado sigue mandando. Tesis línea "Figura tecnica:", racional bullets
  "Figura:"/"Fibonacci:", veredicto factores 9e (figura ±8/5/4/3 según status) y 9f (fib retroceso
  profundo ±3), `_score_stock` bonus acotado (+5 confirmada alineada, +2.5 en formación, −3
  confirmada en contra). **UI**: chips violeta `.rec-thesis-fig` (tooltip = texto), línea en
  `buildTechSummary`, y `_patternPriceLines` dibuja ruptura/anulación/objetivo (violeta) + fib
  38.2/50/61.8 (gris punteado) en TODOS los stacks (scan/etf/rec/etfrec/port/pend).
- **Geometría dibujada (2026-08)**: cada figura lleva `draw` — `segments` [{x0,y0,x1,y1,dash,w}]
  y `points` [{x,y,label,pos}] con **x = offset desde la última barra** (0 = hoy). El JS los
  convierte con `_figDrawLines` (interpola el segmento a un array right-aligned → `decorate.lines`,
  el mismo mecanismo del canal del pulso: solo vistas diarias, `!timeVis`, scBuild paddea por la
  izquierda) y `_figDrawMarkers` (offset→time vía ohlc; círculos violeta "T"/"H"/"C"). Geometrías:
  doble/triple = nivel tocado (dash) + neckline + puntos T; HCH = neckline + puntos H/C/H;
  triángulo/cuña = las 2 rectas del fit, **cada una desde SU primer pivote** (extrapolar al pivote
  más viejo del otro lado la dibuja lejos de las velas); bandera = palo (w2) + canal (dash);
  divergencia = recta entre los 2 pivotes de precio. Ruptura/cruce/canal-fallback NO llevan draw
  (la priceLine horizontal ya es la figura). Conectado en los 6 decorates + `_mpDecorate` (pulso);
  `_recDecorate` y `_portAnalDecorate` ahora reciben `ch` para mapear offsets a times de markers.
- **Relevancia + hover (2026-08, feedback del usuario)**: las figuras solo se adjuntan/dibujan
  cuando están en su **punto de decisión** (`patterns._is_critical`: confirmada/por confirmar/
  vigente siempre — los detectores ya descartan figuras viejas —, en formación solo si el precio
  está a ≤1.5·ATR de la ruptura o anulación). `attach_to_analysis` filtra por `critical` (el pulso
  NO filtra: su main sigue siendo el de mayor prioridad, muestra contexto siempre). Fibonacci lleva
  `relevant` (precio apoyado en un nivel o a ≤1.2·ATR de alguno): gatea el dibujo de las líneas fib
  (ámbar `#a16207`, la del `at` dashed + axis label) y la mención en tesis/racional; los niveles
  fib SIEMPRE siguen siendo candidatos de target en `_compute_price_levels` (targets son a dónde
  VA el precio, no dónde está). **Hover en scBuild**: cada priceLine/línea superpuesta lleva `tip`
  (y las superpuestas `label`, del `lbl` por segmento del server); al pasar el cursor la línea se
  engrosa +1px (`applyOptions`) y aparece `.sc-figtip` (tooltip violeta absoluto en `.sc-pane-body`)
  con el detalle. Detección: `coordinateToPrice` con umbral ~7px; para series superpuestas se
  compara el valor interpolado en el índice del crosshair. La ruptura se renombró
  "Ruptura de techo"/"Perdida de piso" y su texto dice QUÉ nivel rompe (antes "Ruptura alcista"
  no explicaba nada).
- **Dibujo estilo investing.com (2026-08)**: primitive `_scTextLabels` (clon del patrón
  `_scZoneBands`, canvas con `logicalToCoordinate`+`priceToCoordinate`, zOrder top, halo blanco)
  rotula texto SOBRE el chart: el nombre de la figura al inicio de su primer trazo y cada nivel
  fib como "61.8% · 689.11". **Fibonacci ya no es priceLine full-width**: `_fibDrawLines` dibuja
  los 7 niveles (0-100%, ámbar; el `at` sólido y más grueso) como segmentos DESDE el inicio del
  impulso (`fib.start_off`/`end_off`, offsets del server) hasta hoy — solo el nivel apoyado
  conserva etiqueta en el eje. La neckline del HCH une los DOS VALLES reales (recta inclinada
  extrapolada a hoy, índices `i_v1/i_v2`), no un promedio horizontal. `decorate.labels`
  ([{off,price,text,color,bold}]) viaja por los 6 decorates + `_mpDecorate`; scBuild convierte
  off→índice lógico y ancla al borde izquierdo si el inicio quedó fuera de la vista. Detección
  SIEMPRE sobre el histórico diario completo (5Y); el dibujo aparece en todas las vistas diarias
  (ALL/5Y/1Y/3M, los arrays son sufijos del mismo eje) y el preset de período sigue en 1Y.
  **En las vistas intradía (1M/1W/1D) las figuras NO se consideran en absoluto** (decisión del
  usuario: figuras de menor plazo no son fiables): los trazos/labels ya se omitían por `timeVis`
  y las priceLines de figura/fib llevan `fig:true` para que scBuild también las saltee ahí —
  solo Entrada/Target/Stop del sistema persisten en intradía.
- **Validación y POLÍTICA DE EDGE** (metodología; la evidencia vigente está en el ítem siguiente):
  `patterns.validate_universe` recorre la historia detectando figuras confirmadas con target y mide
  si el precio alcanzó el objetivo **antes** que la invalidación en ≤40 ruedas. Clave metodológica:
  el hit-rate NO se compara contra 50% sino contra el **baseline aleatorio** de cada figura
  (`d_inval/(d_target+d_inval)`, ruina del jugador — el target casi siempre está más lejos que la
  invalidación); ambos se promedian solo sobre eventos **resueltos**. `edge = hit_rate − baseline`.
  El tie-break intrabar es **conservador**: si target e invalidación se tocan en la MISMA barra manda
  la invalidación (misma regla que el backtest usa para SL vs TP). En la práctica no mueve nada —
  **0 colisiones en 6.935 eventos** —, pero queda como seguro estructural.
- **MEDICIÓN VIGENTE — universo completo, 2026-09-18**: 217 símbolos (100 acciones + 118 ETFs de las
  listas del scanner; solo falta MMC, que yfinance no sirve) × **10 años** → **6.935 eventos, 4.742
  resueltos**. Detectores actuales y modo crudo `detect(apply_policy=False)` (la medición original
  corría sobre la detección ya filtrada, así que las figuras suprimidas no podían re-medirse nunca).

  | Figura | edge | res | IC95 | sig |
  |---|---|---|---|---|
  | Bandera alcista | **+17.0** | 195 | [+9.9, +24.0] | **SÍ** |
  | Triple suelo | **+14.4** | 162 | [+8.0, +20.9] | **SÍ** |
  | Doble suelo | **+9.8** | 653 | [+6.4, +13.1] | **SÍ** |
  | Triángulo asc roto / HCH inv / Triple techo / Cuña desc rota | +2.6 / +1.4 / +1.0 / +0.3 | | | no |
  | Triángulo sim roto / Cuña asc rota / Doble techo / Triángulo desc roto | −1.2 / −2.1 / −3.0 / −4.5 | | | solo cuña asc |
  | Bandera bajista | **−14.6** | 100 | [−22.1, −7.1] | **SÍ** |
  | Hombro-cabeza-hombro | **−17.6** | 178 | [−24.4, −10.9] | **SÍ** |

  **LEER `res`, NO `n`**: hit-rate y baseline se promedian solo sobre eventos RESUELTOS (los que
  tocaron target o invalidación dentro de las 40 ruedas), y esa muestra es bastante menor que `n`.

  ### ⚠ POTENCIA: el IC de esta tabla está SUBESTIMADO (2026-11, `tools/medir_figuras.py`)
  El `sig` de arriba sale de `|edge| ≥ 1.96 · EE_binomial`, que **supone eventos independientes**.
  No lo son: muchos son del mismo símbolo, y sobre todo **muchos caen en la misma fecha en
  símbolos distintos** — una figura que se resuelve en el desplome de marzo 2020 en 50 papeles no
  son 50 observaciones, es una. Re-medido con **bootstrap de clusters** (remuestreando símbolos
  enteros y trimestres enteros, y quedándose con el más conservador):

  | Figura | res | edge | EE binomial | EE clusters | IC95 clusters | MDE |
  |---|---|---|---|---|---|---|
  | Bandera alcista | 198 | +15.3 | 3.6 | **8.5** | **[−1.4, +32.0]** | 23.8 |
  | Triple suelo | 174 | +13.7 | 3.2 | 4.2 | [+5.4, +21.9] | 11.8 |
  | Doble suelo | 635 | +10.1 | 1.7 | **4.0** | [+2.2, +18.0] | 11.3 |
  | Cuña ascendente rota | 1668 | −2.5 | 0.8 | 1.4 | [−5.3, +0.2] | 3.9 |
  | Hombro-cabeza-hombro | 195 | −12.1 | 3.4 | 5.3 | [−22.5, −1.8] | 14.8 |
  | Bandera bajista | 88 | −12.7 | 4.2 | 4.9 | [−22.3, −3.1] | 13.7 |

  - **La unidad de cluster está elegida, no supuesta**: el EE **se estabiliza a partir del mes**
    (Bandera alcista: binomial 3.6 → mes 7.1 → trimestre 8.4 → semestre 8.8 → año 8.6). Que deje
    de crecer es la señal de que la dependencia quedó capturada; el trimestre no es conservador,
    es donde el EE hace meseta. **El grueso de la dependencia es TEMPORAL, no por símbolo**
    (EE por símbolo ≈ EE binomial; el salto lo da el tiempo).
  - **LO QUE ESTO CAMBIA, Y HAY QUE DECIDIRLO**: **Bandera alcista —la figura con el edge más
    alto, hoy `validada` y pesando en el score— tiene un IC que INCLUYE EL CERO** ([−1.4, +32.0]).
    O sea que mueve el ranking sobre un número que no se distingue de "no sirve". **Triple suelo**
    es la única que queda claramente por encima de +5. **Doble suelo** excluye el cero (+2.2) pero
    cruza el umbral de +5.
  - **Las dos descartadas se sostienen en dirección, no en el umbral exacto**: HCH y Bandera
    bajista tienen IC que excluyen el cero (son malas de verdad), pero el `≤ −12` específico queda
    en el borde.
  - **El grupo `contexto` no es homogéneo**: `Cuña ascendente rota` (MDE **3.9**) y
    `Cuña descendente rota` (5.4) son nulos BIEN POTENCIADOS — ahí sí se puede decir "no tiene
    edge". Pero `Triple techo` y `HCH invertido` tienen **MDE 17.4**: con esa muestra nunca se
    habría podido detectar un edge de +5, así que su `contexto` es un **default, no un hallazgo**.
  - **Los puntos estimados se movieron solos con un refresco de datos** (Bandera alcista 17.0 →
    15.3, HCH −17.6 → −12.1, Bandera bajista −14.6 → −12.7, mismo universo y mismo código). Esa
    inestabilidad es coherente con los IC anchos de arriba: si el número se mueve 2-5 pp al bajar
    los precios de nuevo, un umbral fijo de +5 sobre el punto estimado es frágil.
  - **APLICADO (2026-11, decisión del usuario)**: el gate de `validada` pasó a ser **el IC95 de
    clusters excluyendo el cero**, en vez del punto estimado contra +5. Ver "Política
    `_apply_edge_policy`" abajo: `Bandera alcista` bajó a contexto y los símbolos con figura
    validada pasaron de 48 a 25.
  **Ya no es "un único régimen"**: los 10 años cubren la corrección de 2018, el desplome de 2020 y el
  bear market de 2022. Control sobre los últimos 5 años (3.676 eventos): las 5 figuras significativas
  lo son en **ambas** ventanas y con magnitudes estables (Bandera alcista +17.0/+22.1, Triple suelo
  +14.4/+13.9, Doble suelo +9.8/+11.0, Bandera bajista −14.6/−15.1, HCH −17.6/−15.9). Las no
  significativas oscilan alrededor de cero entre ventanas — Cuña desc rota da +0.3 en 10Y y −5.3 en
  5Y: es ruido, no una señal.
  **La política quedó respaldada por evidencia**: las 3 figuras `validada` y las 2 descartadas tienen
  todas edge significativo. Con la muestra chica previa (60 símbolos) ninguna de las positivas lo era
  y Doble suelo había caído a `contexto` por un artefacto de muestra — con el universo completo vuelve
  a `validada` con IC [+6.4, +13.1]. En vivo: de 217 símbolos, 48 tienen figura `validada` con
  objetivo medido y 109 `contexto`.
  Para re-medir: `scratchpad/medir_universo.py` (paralelizado, ~6 min) sobre el pickle del universo.
  **Política `_apply_edge_policy` (patterns.py) — el gate es el IC, NO el punto estimado
  (2026-11)**: una figura es tier **"validada"** (conserva objetivo medido y pesa en
  score/veredicto) sólo si su **IC95 de clusters EXCLUYE EL CERO** por arriba. Todo lo demás con
  edge medido queda **"contexto"** (se muestra por sus niveles de ruptura/anulación, pero
  `target=None` y prioridad −25, y **no** mueve score ni veredicto); `edge ≤ −12` ⇒ **no se
  emite** (HCH y Bandera bajista, cuyos IC además excluyen el cero: son malas de verdad).
  - **Qué cambió y por qué**: antes se comparaba el **punto estimado** contra `+5`, y eso dejaba a
    **Bandera alcista** —la figura con el edge más alto de la tabla, +15.3— moviendo el ranking con
    un IC de **[−1.4, +32.0]**, o sea sobre un número que no se distingue de "no sirve". Además los
    puntos estimados **se mueven solos con un refresco de datos** (Bandera alcista 17.0 → 15.3, HCH
    −17.6 → −12.1, mismo código y mismo universo), así que un umbral fijo sobre el punto estimado
    es frágil; el IC absorbe esa inestabilidad.
  - **Efecto real, medido en vivo**: las `validada` pasan de **{Bandera alcista, Triple suelo,
    Doble suelo}** a **{Triple suelo, Doble suelo}**, y sobre el universo los símbolos con figura
    validada (con objetivo medido y peso en el score) bajan de **48 a 25**. Es un cambio grande a
    propósito: 23 símbolos dejan de tener un objetivo que la evidencia no sostenía.
  - **`_EDGE_MIN_TARGET` (+5) ya NO gatea**: queda como referencia de magnitud. El dato vivo es
    `_EDGE_CI`, que trae `(edge, (lo, hi))` por figura, y el IC viaja en la figura (`edge_ci`) para
    que la tarjeta pueda mostrar su incertidumbre — mismo criterio que el desglose del score, que
    muestra sus insumos.
  - **"Contexto" NO quiere decir "mala"**: varias llegan ahí por falta de potencia, no por falta de
    edge. `Cuña ascendente rota` (MDE 3.9) y `Cuña descendente rota` (5.4) son nulos **bien
    potenciados**; `Triple techo` y `HCH invertido` tienen **MDE 17.4**, con lo cual un edge de +5
    nunca habría sido detectable con esa muestra.
  - Los triángulos/cuñas *en formación* heredan la medición (y el IC) de su propia variante "rota"
    vía `_edge_info`. El umbral de descarte sigue en −12 y no −5 a propósito: el límite de 40
    ruedas del test castiga más a las figuras de objetivo lejano, así que un edge levemente
    negativo degrada a contexto pero no borra la figura. Tests: §22.
  **Gates en vista_web.py**: `_score_stock` y el factor 9e del veredicto exigen
  `pattern["tier"] == "validada"`; el chip de la tesis explica en su tooltip si la figura es
  validada (con su edge) o solo contexto. `_compute_price_levels` se autorregula: las de contexto
  llegan con `target=None` y no compiten como objetivo.
- **Velas japonesas (2026-08, timing de entrada de corto)**: `patterns.detect_candles(opens,highs,
  lows,closes)` — reversion (martillo, envolvente, estrella mañana/tarde, penetrante/nube oscura,
  pinzas, harami), continuacion (3 soldados/cuervos, marubozu) e indecision (doji), sobre las
  ultimas ~10 ruedas DIARIAS con contexto de tendencia previa (drift 5 ruedas vs 0.8·ATR).
  **Confirmacion**: el cierre SIGUIENTE valida ("confirmada"), niega (se descarta) o deja
  "sin confirmacion" (caduca a las 2 ruedas); la vela de hoy queda "por confirmar"; dedup por
  nombre (un 3-velas se re-detecta en ruedas consecutivas); max 3, mas recientes primero. Es capa
  de TIMING: NO pesa en score/veredicto. Payload `candles` en analisis/top3/deep/pulso (attach_
  to_analysis lo adjunta; cloud hereda). UI: markers flecha verde/roja en la vela (`_candleMarkers`,
  "Envolvente ✓" / "? por confirmar"), chip `Vela: <nombre>` verde/rojo (`figChips`), linea
  "Velas (timing corto):" en tesis y "Vela:" en racional. Solo vistas diarias (los markers van
  con fechas diarias; en intradia no matchean y no se dibujan). **Resaltado + encuadre (2026-08)**:
  cada patron lleva `span` (1-3 velas) y `meaning` (explicacion en castellano); `_candleBoxes` +
  primitive `_scBoxOverlay` dibujan un recuadro PUNTEADO translucido verde/rojo sobre las velas que
  FORMAN el patron — SOLO el recuadro: el nombre, el significado y el encuadre vs tesis van en el
  TOOLTIP del hover (texto dibujado sobre el chart resultaba ilegible encima de lineas/markers —
  feedback del usuario 2026-08). El tooltip del hover muestra titulo en negrita + detalle y toma
  el color de la linea/recuadro en su borde (`tipColor`). **GOTCHA LW 4.1 (costo debugging)**:
  `timeScale().logicalToCoordinate()` NO acepta logicos FRACCIONARIOS (devuelve 0, el recuadro
  colapsaba invisible en x=0) y dentro del `draw()` del render pass tampoco es confiable — las
  coordenadas se calculan en `updateAllViews()` con logicos ENTEROS + medio ancho de barra en px,
  y `draw()` solo pinta lo cacheado. Verificado por pixeles del canvas en el dashboard real. El ENCUADRE compara la
  direccion de la vela con `_label_is_bearish(label)`: alineada = "a favor de la tesis: afina el
  timing"; opuesta = "OJO: va CONTRA la tesis; esperar confirmacion antes de ejecutar" — en tesis,
  racional, tooltip del recuadro y chip (⚠). Una vela contra-tesis NO es un bug: es una advertencia
  de timing (ej. vela alcista con tesis bajista = no ejecutar la venta todavia).
- Gotcha: `signals.py` NO se toca — las figuras son contexto/niveles, nunca gatillo de orden.
  Los tests sintéticos exigen techos separados ≥12 ruedas (dobles) y ciclos ~12 ruedas (triples).

## Backtest & Calibración (calidad de la estimación)
- **Ejecución INTRADÍA (2026-09)**: SL y TP se evalúan contra el `high`/`low` de cada barra, no contra el
  cierre, porque el bracket real de `bot.py` es un STP + un LMT vivos toda la rueda. Tres reglas en
  `_simulate_long`/`_simulate_short` (espejo en `bridge/backtester.py`): (1) si la barra **abre** pasada del
  nivel, el fill es en la **apertura** (un STP es market una vez tocado: gap de −5% con stop en −3% sale en
  −5%); (2) si SL y TP se tocan en la **misma barra** se asume el **stop** (con barras diarias no se conoce el
  orden intrabar, y suponer el TP sería contarse una ganancia que pudo no ocurrir); (3) tocado intrabar sin gap,
  el fill es **en el nivel**, no al cierre. Sin `high`/`low` cae al modo por cierres.
  **Impacto medido** (461 trades, 20 large caps, 5Y): 4,1% de los trades cambian de WIN/LOSS, 9,8% salen por
  gap, y el retorno por trade sube en mediana +0,28 pp. Sube porque el modelo viejo **exageraba las pérdidas**:
  dejaba correr al perdedor hasta el cierre (−11%, −12%) en vez de cortarlo en el stop. `avg_loss` pasó de
  −4,82% a −3,43% y `avg_win` de 6,58% a 6,23% (el TP ahora llena en +8% exacto, no en un cierre que se pasó).
- **`backtester.py` — confianza calibrada, no win-rate crudo**: el backtest usa
  **cooldown** (no abre un nuevo trade hasta cerrar el anterior → sin solapes que inflen
  la muestra), resta **coste round-trip** por trade (`BACKTEST_COST_PCT`), y calcula la
  `confidence` como `Φ(t-stat de expectancy>0) · shrinkage(n)` reescalada 0.5→0..100
  (antes era `win_rate·volumen`, que premiaba edges no significativos). Reporta además
  `buy/sell_expectancy`, `avg_win/avg_loss`, `profit_factor`, y stats con-tendencia
  (`*_win_rate_trend`, tag `with_trend` vía SMA200). `bridge/backtester.py` es el duplicado
  standalone — mantener en paridad (numpy disponible en el bridge).
- **`_score_stock` (vista_web.py)** rankea por **edge esperado**: componentes strength (25),
  expectancy (30, con shrinkage por muestra), profit_factor (15), confidence (15), win_rate
  (10), señal activa (5), menos **penalización contra-tendencia** (hasta −15 si el precio va
  contra su SMA200), más **confluencia con una media mayor** (hasta +6) y ±5 por figura técnica
  con edge medido. El fallback relajado en `compute_top3` usa la misma escala. Este 0-100 es
  el "Score" de las tarjetas de recomendación (con tooltip explicativo en el chip).
- **CONFLUENCIA CON LA SMA200/SMA100 (2026-11, pedido del usuario: "es una media muy
  significativa para entrar")**: `_major_ma_proximity(mas, price, atr)` mide la distancia del
  precio a las **dos medias mayores** en ATR y devuelve un crédito por media — **1.0 hasta
  `MA_NEAR_FULL_ATR`=1.0 ATR, rampa lineal a 0 en `MA_NEAR_ZERO_ATR`=2.0 ATR**. El bonus es
  `MA_CONFLUENCE_PTS`=4 por la media más cercana + `MA_CONFLUENCE_EXTRA_PTS`=2 si la OTRA
  también confluye (la 100 y la 200 pegadas son UNA zona, no dos niveles sueltos).
  - **Soporte y techo pesan IGUAL** (pedido explícito: "ya sea como soporte o techo"): la media
    importa como NIVEL, de los dos lados. Lo que cambia es el `role` que se nombra en el `why`,
    en la tesis y en el racional — el usuario necesita saber si la media está abajo sosteniendo
    o arriba tapando. Hay test de simetría.
  - **Es bonus, nunca castigo**: estar lejos de las medias es el caso NORMAL (el 81% de las
    señales de compra medidas), no un defecto.
  - **Evidencia** (217 símbolos × 10 años, mismo motor de ejecución intradía, cooldown y costes
    del backtest; `tools/medir_ma.py`): entradas de señal a **<1 ATR** de la 200 o la 100
    rinden **+0.90%/trade** (n=94) contra **+0.63%** del total comprando; ponderando cada trade
    por el crédito de la rampa queda **+1.06% vs +0.63%** (p=0.136 por permutación, **NO
    significativo**) comprando y **+0.38% vs −0.31%** vendiendo (p=0.022). Dentro de la rampa
    entera (<2 ATR): +0.23 pp comprando (t=0.56) y **+0.79 pp vendiendo (t=2.13)**. Por bandas
    del lado comprador:
    [0.5,1.5) ATR da +1.90% (n=96, t=3.65) y [1.5,2) da −0.49% (n=45) — la no-monotonía con
    n≈45 por bucket es la razón de que el bonus esté **acotado a 6 puntos** y no sea un
    componente de peso completo. A 2.5 ATR el efecto comprador se diluye a +0.07 pp: por eso la
    rampa muere en 2.0.
  - **NO es una propiedad de la media, es una interacción con la señal**: sobre entradas
    **incondicionales** (95.107 por lado, cada 5 ruedas) la cercanía no aporta nada (−0.03 pp
    comprando, t=−0.95; +0.08 pp vendiendo). Comprar cerca de la 200 porque sí no tiene edge.
  - **No duplica la penalización contra-tendencia** aunque las dos miren la SMA200: aquella dice
    "pegado a la media el régimen no está definido, no castigues"; ésta dice "pegado a la media
    hay un nivel de referencia, suma". De hecho el bucket que mejor rindió comprando (−1.5 a
    −0.5 ATR de la SMA200: **+2.13%/trade, n=63**) es justo el que la pena golpeaba casi entero.
  - **El mismo cálculo alimenta la narrativa** (`_generate_thesis` línea "Confluencia:" y
    `_generate_rationale` bullet "Media mayor:"): si el score premia la media, la tarjeta tiene
    que poder explicarlo — y sale de una sola función, no de una segunda implementación.
  - Tests: `tests/test_invariantes.py` §15. ⚠ **No requiere reinstalar el bridge**: `sma100_val`
    y `sma200_val` ya viajan en `chart.mas` (`MA_PERIODS` del bridge incluye 100) y el cálculo
    es server-side; el cloud importa `_score_stock` de `vista_web` tal cual.
- **RAMPAS, NO ESCALONES (2026-10)**: dos componentes saltaban enteros al cruzar un borde, y
  producían diferencias grandes de score entre dos días en que no había cambiado nada real.
  1. **Penalización contra-tendencia**: los hasta 15 puntos (el 15% de la escala) se cobraban en
     cuanto el precio cruzaba la SMA200 por un centavo — y ahí es justo donde la etiqueta de
     régimen es más dudosa. Ahora la pena se multiplica por `min(1, |precio − SMA200| / ATR)`:
     pegado a la media ~0, a 1 ATR o más la pena completa. El `_why` dice a cuántos ATR está y
     qué porcentaje de la pena se cobró. El `with_trend` del **backtest sigue siendo binario a
     propósito**: ahí se clasifica un trade consumado; acá se pondera un prior sobre el presente.
     Medido sobre 110 símbolos × 60 ruedas: el salto diario máximo de este componente pasó de
     10.5 a 4.4 puntos.
  2. **Bonus de señal activa**: eran 5 puntos secos al pasar de 2/3 a 3/3. Ahora un 2/3 cobra
     crédito parcial (hasta 3 pts) **solo si lo que falta es el RSI**, proporcional a su distancia
     al umbral (1.0 pegado a 30/70, 0 a 15 puntos de distancia). La asimetría no es arbitraria:
     el RSI es la condición ESTABLE (cambia de estado el 2.3% de los días, contra 27.7% del giro
     del MACD y 43.3% del Koncorde). Premiar la cercanía de un **giro** volvería a meter en el
     score el ruido de una barra que `SIGNAL_TURN_LAG` acaba de sacar. Queda un escalón residual
     de 2 puntos al cruzar el umbral y es irreducible: ahí el setup pasa a ser ejecutable.
  Efecto conjunto sobre el |Δ| diario del score: mediana 2.02 → 1.68, p90 11.63 → 10.65. Los
  saltos grandes que quedan son cambios REALES de label (ej. BAC: COMPRA FUERTE 3/3 fuerza 4.6 →
  COMPRA INMINENTE 2/3 fuerza 2.0, −22.8 puntos, de los cuales −12.7 son la fuerza).
- **EDGE SOBRE BASELINE, NO EXPECTANCY CRUDA (2026-10)**: los tres componentes que miden
  rendimiento histórico (expectancy 30, profit factor 15, win rate 10) se puntúan **relativos al
  baseline del propio símbolo**: qué habría rendido entrar SIN condición, en el mismo activo, el
  mismo período y el mismo bracket. `run_backtest` lo calcula simulando entradas incondicionales
  cada `config.BACKTEST_BASELINE_STRIDE` (5) ruedas, largo y corto, y lo exporta como
  `buy/sell_baseline_expectancy`, `..._profit_factor`, `..._win_rate` y `baseline_count`.
  - **Por qué**: la expectancy cruda mide la señal MÁS la deriva del activo. El corto aleatorio da
    −0.518%/trade y el largo aleatorio +0.347% — 0.87 pp que no son mérito ni culpa del sistema.
    Puntuar crudo premiaba comprar lo que sube solo y castigaba toda lectura bajista aunque la
    señal informara. Es el mismo criterio que `patterns.py` ya aplica a las figuras (edge =
    hit_rate − baseline aleatorio, nunca el hit-rate crudo).
  - **El baseline NO es constante entre símbolos** (rango intercuartil de 0.68 pp entre los 217
    del universo), así que se mide por símbolo. No reemplazarlo por una constante global.
  - **Escalas**: expectancy capeada a **±4 pp** de edge (cubre de p10 a p90 del edge medido por
    símbolo: −2.57 a +3.55; con el crudo era ±6%); profit factor **relativo** (PF del setup / PF
    del baseline, 1.0 = no aporta, 2.5+ = máximo); win rate como diferencia capeada a ±15 pp.
    Los tres conservan su neutral: edge 0 ⇒ 15/30, PF_rel 1.0 ⇒ 0/15, WR igual al baseline ⇒ 5/10.
  - **Fallback obligatorio**: si falta el baseline (backtest viejo, o **bridge sin reinstalar**) se
    cae a la expectancy cruda con la escala vieja. Sin eso, el cloud rankearía todo con 15/30 fijo
    hasta que el usuario actualice el bridge. Hay test.
  - **Lo que el score significa CAMBIÓ**: ahora mide *calidad de la señal* (¿le gana a entrar al
    azar en este activo?), no *ganancia esperada*. Un setup bajista puede puntuar bien y aun así
    perder plata ejecutado como corto desnudo — por eso el `why` de cada componente muestra **los
    dos números** ("+0.29 pp sobre entrar al azar (−0.29% del setup vs −0.59% del baseline)").
    Efecto medido sobre los símbolos elegibles: los bajistas suben ~1.5 pts de media y los
    alcistas bajan ~2.6. No volver a leer el Score como retorno esperado.
  - Tests: `tests/test_invariantes.py` §12 (misma expectancy con distinto baseline puntúa distinto,
    edge 0 cae en el neutral, el fallback sin baseline no rompe, paridad de campos con el bridge,
    y el baseline se mide de verdad — largo > corto sobre una serie con deriva alcista).
  ⚠ Cambia `bridge/backtester.py` ⇒ **requiere reinstalar el bridge**.
- **El shrinkage tira al NEUTRAL de cada escala, no a cero (2026-09)**: `sample_w` multiplicaba
  el componente ENTERO, así que un símbolo sin ninguna señal histórica (`n=0`) sacaba 0 de
  expectancy y 0 de win_rate, **20 puntos menos** que uno con 12 trades y edge medido
  exactamente nulo — el docstring prometía "shrunk toward neutral" y el código shrinkeaba hacia
  lo peor. Ahora `s2 = 15 + (raw−15)·w` y `s5 = 5 + (raw−5)·w`; `s3` (profit factor) queda
  multiplicativo **a propósito**: PF 1.0 ya ES 0 puntos, el neutral de esa escala coincide con
  el cero. Consecuencia buscada: "no hay evidencia" ≠ "hay evidencia de que es malo" — un edge
  medido negativo ahora rankea POR DEBAJO de uno desconocido, antes colapsaban juntos cerca de 0.
  Con `sample_w=1` el score no cambia en nada.
- **`win_rate_trend = None` NO es "no hay evidencia" (2026-09)**: si `n_side > 0` significa que
  NINGÚN trade histórico de ese lado fue con-tendencia, o sea que el **100% de la muestra es
  justo el caso que la penalización castiga** — y el código le daba la pena MÁS SUAVE (−10, sin
  el +5 de profundización) al peor escenario. Caso real: CRWD con 15 ventas históricas, las 15
  contra-tendencia. El reverso también es cierto: si la expectancy que ya sumó puntos se midió
  ENTERA en este régimen, cobrar la pena completa es contar dos veces lo mismo. Resuelto con
  `sell/buy_count_trend` (el backtester ya los exportaba, nadie los leía): la pena es un PRIOR
  sobre lo no observado y se descuenta en la proporción en que la muestra ya cubre el régimen
  (`pen *= 1 − 0.6·frac_counter·sample_w`), con **piso del 40%** — que el edge se haya medido
  acá no borra que operar contra la SMA200 es estructuralmente más frágil. Barrido de 60 large
  caps: los 9 elegibles suben (CRWD 48.1 → 54.1; los de muestra 100% contra-tendencia +6).
- **El desglose se EXPLICA, no solo se muestra (2026-11)**: cada fila de `score_parts` viaja
  ahora con `key` (id estable), `what` (qué mide el componente), `inputs` (los números crudos de
  los que sale) y `caveat` (qué NO es), llenados **dentro** de `_score_stock` junto al cálculo por
  el mismo motivo que el desglose: un texto escrito en otro lado se desincroniza con la fórmula.
  El `why` dejó de vivir en un `title` (invisible en táctil) y se muestra al desplegar la fila —
  patrón `classList.toggle('open')` de `toggleThTrade`, sin re-render, porque re-renderizar
  destruiría los charts de la tarjeta padre.
  - **Enrutar por `key`, NUNCA por `lab`**: matchear la etiqueta en castellano es la trampa de
    subcadenas que ya costó un bug ("SOBREVENTA" contiene "VENTA").
  - **Los bullets del racional son los INSUMOS del componente que alimentan.** `_ratRoute` (JS,
    tabla `_RAT_ROUTE`) los enruta por prefijo literal: MACD/RSI/Koncorde → fuerza, "Backtest 5Y:"
    → edge, "Tendencia:" → penalización, "Media mayor:" → confluencia, "Figura:"/"Fibonacci:" →
    figura. Lo que no puntúa (objetivo, stop, volatilidad, liquidez, fundamentales, analistas)
    queda en una fila aparte rotulada **"Contexto que no puntúa"** — se muestra, pero no se
    confunde con un insumo del ranking. El ruteo va en JS a propósito: el HTML es compartido con
    el cloud, así que el espejo sale gratis y `cloud/server.py` no se toca.
  - **El bloque suelto "Detalle del Análisis" se retiró** de las tres tarjetas que tienen panel de
    score (era la tercera copia de los mismos datos). Sobrevive solo en **órdenes pendientes**,
    que no muestra score. Hay test de que no vuelva a duplicarse.
  - **El "/ 100" era mentira**: los seis componentes con techo suman 100, pero la confluencia
    (+6), la figura (−3..+5) y la penalización son ajustes fuera de esa escala, así que el crudo
    se pasaba y `max(0, min(100, score))` lo recortaba **en silencio**. Ahora hay un separador
    "Ajustes — fuera de la escala de 100" y el `why` del TOTAL dice el crudo cuando hubo recorte.
  - **El fallback relajado dice que es relajado**: su techo real es 46 (solo fuerza + confianza +
    confluencia), así que un 40 relajado no es comparable con un 40 del ranking completo.
  - Se empezaron a leer tres campos del backtest que ya se exportaban y nadie usaba: `avg_win`,
    `avg_loss` y `baseline_count` (el n del baseline). Siguen SIN exponerse `t_stat`, `std` y
    `edge_conf` por lado — viven como locales en `backtester._side_stats` y se descartan, así que
    la confianza llega como un escalar sin trazabilidad: se explica el mecanismo y la muestra,
    no el t exacto. Exponerlos obligaría a tocar `bridge/backtester.py` (reinstalación).
  - Tests: §15.
- **Desglose del score en cada análisis (2026-09)**: `_score_stock(..., parts=[])` llena la lista
  con `{lab, pts, max, why}` por componente **dentro del cálculo**, no afuera — un desglose
  reconstruido en otro lado se desincroniza con la fórmula en el primer cambio de pesos y la
  tarjeta pasa a explicar un número que ya no muestra (hay test: la suma de las filas == score).
  Viaja como `score_parts` en `compute_top3` (acciones y ETFs) y en el deep analysis de Mi Cartera
  (local + espejo `cloud/server.py`); si el símbolo es inelegible el desglose se descarta entero,
  nunca se manda a medias. UI: panel `.sco-*` ("Cómo se compone el Score") arriba de Niveles de
  Precio en los 3 acordeones, una fila por componente con micro-barra pts/max y el `why` en el
  tooltip. El fallback relajado de `compute_top3` arma su propio desglose de 2 filas y lo dice.
  Los chips del header (Score/Fuerza/Conf/WR/R/R) y las filas del panel expandido llevan tooltips
  que aclaran **qué NO es** cada métrica (el score no es probabilidad ni retorno esperado; la
  confianza no es probabilidad de ganar; el R/R es geometría de niveles, no probabilidad).
- **La figura que contradice la tesis se DICE, no solo se penaliza (2026-09)**: `_score_stock`
  ya restaba −3 por una figura confirmada en contra, pero `_generate_thesis`/`_generate_rationale`
  imprimían su texto en seco — "Doble suelo confirmado, objetivo medido $277.31" dentro de una
  VENTA INMINENTE con objetivo $202.44, sin explicar la contradicción. `_fig_frame(direction,
  is_bearish)` (espejo de lo que la capa de VELAS ya hacía) devuelve el sufijo "a favor de la
  tesis" / "OJO: va CONTRA la tesis". Espejo JS en `figChips` (⚠ en el chip + tooltip) —
  mantener paridad.
- **Confianza: "---" ≠ 0.** Con la confianza calibrada, **0 es un resultado real** (hubo señales
  históricas pero su edge no es estadísticamente significativo o es negativo) y se muestra como
  0 en rojo. `fconf(val, nSignals)` reserva "---" SOLO para `nSignals<=0` (ningún setup histórico
  en 5A — nada que backtestear). No volver a colapsar ambos casos en "---": hace parecer que el
  backtest no corrió cuando sí corrió. El resumen de cada recomendación muestra el chip Conf.
- **Pisos y techos horizontales (`_find_sr_levels`)**: pivotes fractales (ventana ±3) del último
  año, agrupados por tolerancia max(0.5·ATR, 0.5%); 2+ toques = nivel fuerte. Se COMBINAN con
  MAs/ATR/swing en `_compute_price_levels`: el objetivo prioriza techos/pisos fuertes dentro de
  la ventana de movimiento esperado (via `_pick_directional_target(sr_levels=...)`), la entrada
  se ancla al piso/techo fuerte más cercano, y el **stop va bajo el piso / sobre el techo fuerte**
  (±0.5·ATR) si está a ≤3·ATR — si no, fórmula ATR/swing con tope de riesgo 3.5·ATR. Se expone
  `stop_basis` y el racional lo muestra ("Stop: $X — bajo piso $Y (n toques)").
- **Transparencia del sistema en tesis y racional**: `_system_status(data, is_bearish)` evalúa
  las 3 condiciones en la dirección del label y devuelve (cumplidas, faltantes) con umbral,
  valor actual y detección de "ACERCANDOSE" (pendiente de las **últimas 5 ruedas** — 1 semana,
  acorde al horizonte swing mensual del usuario; era 3 y leía ruido de un par de días — ej.
  "RSI 36 ACERCANDOSE a <30"). **Ventanas por capa (decisión deliberada, 2026-08)**: las
  condiciones de giro de `signals.py` (hist[-1] vs [-2], marrón vs media) quedan en 1 barra —
  son el GATILLO de entrada que el backtest calibra y suavizarlas cambia el sistema y rompe
  paridad con `bridge/signals.py`; los factores del veredicto de Mi Cartera espejan esas mismas
  condiciones (misma ventana, para no contradecir el label); solo las capas de COMENTARIO
  (ACERCANDOSE) leen 5 ruedas. `_compute_position_trend` se eliminó (dead code sin callers; el
  `trend` del veredicto sale de los scores bull/bear). La **tesis** (`_generate_thesis`) lo usa en la línea 1 para estados
  pre-señal ("ya cumple MACD girando al alza y Koncorde girando desde piso. Para confirmar la
  senal de compra falta: RSI 43 (necesita <30)") y el **racional** (`_generate_rationale`)
  muestra lo mismo en bullets. Importante: COMPRA/VENTA INMINENTE = 2/3 condiciones (el RSI
  puede estar lejos del extremo si es la faltante); la señal ejecutable del bot sigue siendo
  estrictamente 3/3 (`signal` BUY/SELL).
- **Canal de tendencia (`_regression_channel`)**: regresión lineal ±2σ sobre ~120 cierres;
  el techo/piso del canal entra como candidato de objetivo ("Canal superior de tendencia en
  $X") y como ancla de zona de entrada, junto a pisos/techos horizontales y MAs.
- **Objetivo de precio por acción (`_compute_price_levels`)**: NO usa un piso fijo del 10%
  (eso hacía que casi todo mostrara "objetivo 10%"). El **movimiento esperado** se estima por
  acción vía `_estimate_expected_move`: volatilidad (ATR·√días_de_hold) combinada con el
  retorno medio ganador histórico del setup (`buy/sell_avg_win`). `_pick_directional_target`
  elige el primer nivel técnico (MA/swing) dentro de `[0.6, 1.8]·movimiento_esperado`; si no
  hay, usa el movimiento esperado directo. El horizonte usa la relación difusiva `(dist/ATR)²`
  días (antes lineal → daba ~1-2 semanas para todo). Se expone `expected_move_pct`.
- **Filtro de objetivo mínimo**: `config.MIN_OPPORTUNITY_TARGET_PCT` (8.0 acciones) y
  `MIN_OPPORTUNITY_TARGET_PCT_ETF` (7.0 ETFs). `_meets_min_target(data, min_pct)` descarta (no
  recorta) oportunidades cuyo `target_pct` < umbral, en la elegibilidad de `_score_stock` y en el
  fallback relajado de `compute_top3`. El umbral se propaga vía `compute_top3(cache, min_target_pct)`
  → `_score_stock(sym, data, min_target_pct)`; los callers ETF (local y cloud) pasan el 7%.
- **Calibración (`calibration.py` + `/api/calibration`)**: cierra el lazo predicho-vs-real.
  Corre `backtester.run_calibration_trades` sobre 5Y (yfinance) del universo (WATCHLIST +
  escaneados, cap 20, cache 1h) y agrupa por **fuerza de señal** → win-rate/retorno reales,
  más monotonicidad y splits por régimen/dirección. **Solo API** — el panel de UI se quitó
  a pedido del usuario (2026-07); el endpoint local y su espejo cloud siguen vivos.

## Patterns
- IB API wrapper pattern (EWrapper + EClient inheritance)
- Req ID ranges: 1000-1999 historical, 9000-9999 portfolio, 10000+ backtest
- Threading with daemon threads + events for sync
- Spanish variable names (marron, verde, azul for Koncorde)
- ANSI color codes for terminal output
- Fallback stock list (100 liquid stocks) if scanner fails; last successful scan cached in `scanner_cache.json`
- Historical data fallback: `fetch_historical()` falls back to yfinance (circuit breaker: 3 consecutive empty
  IB responses → yfinance for the rest of the cycle). Dashboard boots and analyzes even with TWS down/wedged;
  `EClient.connect()` blocks forever against a wedged TWS, so all connects run in daemon threads with timeouts
- Rate limiting: 0.5s between API calls

## Options Lab (`options_lab.py`)
- Auto-loads top 10 opportunities on tab switch (no manual input needed)
- Pre-screens ALL scanner stocks with quick IV check, then runs full lab on top 10 candidates
- Ranking independent from signal score: considers signal strength + IV regime + HV rank + backtest confidence + liquidity
- **IV y precios REALES de mercado (yfinance)**: `get_option_market(symbol, dtes)` descarga la
  cadena real (bid/ask/IV por strike, cache 10min, `OptionMarket`) y se pasa como `option_market`
  a `generate_options_lab`. Con cadena disponible: la IV ATM alimenta `iv_analysis` (antes muerto —
  `market_iv` nunca se pasaba, `estimated_iv` caía siempre en HV30), y `_apply_market_pricing`
  revalúa cada pata al **mid real** (snapeando strike y DTE a los reales) cobrando medio spread
  bid/ask; recalcula payoff/PoP/EV. Si falta liquidez en alguna pata o no hay cadena → pricing
  teórico Black-Scholes (fallback, comportamiento previo). Flags: `market_priced`, `iv_source`.
- **Scoring por EV**: `_score_strategy` incluye **valor esperado sobre capital** (15pts, EV = media
  del Monte Carlo neto de spread) — corrige el sesgo de premiar PoP alto con EV negativo (vender
  prima barata). Pesos: señal 25, EV 15, PoP 20, R/R 15, régimen IV 15, backtest 10; menos
  penalización por complejidad y por spread ancho. UI muestra "Valor Esp." y badge PRECIO REAL/TEORICO.
- Black-Scholes pricing + Newton-Raphson IV estimation (fallback teórico)
- 15 strategy types: Long Call/Put, Bull/Bear Call/Put Spreads, Iron Condor/Butterfly, Straddle/Strangle (long & short), Calendar Spread, Covered Call, Protective Put, Butterfly, Ratio Put Spread
- Strategy scoring (0-100): signal alignment (30pts), prob of profit (25pts), risk/reward (20pts), IV regime alignment (15pts), backtest support (10pts)
- IV misalignment detection: compares estimated IV vs HV (10d/30d/60d), HV rank percentile, flags when IV/HV ratio > 1.3 (sell premium) or < 0.75 (buy premium)
- HV term structure: HV10 vs HV30 divergence flags calendar spread opportunities
- Historical backtesting: finds similar indicator conditions in 5Y data, measures outcomes at 5/10/20/30/45 day horizons with distribution histograms and percentiles
- Monte Carlo (10K sims, log-normal) for probability of profit per strategy
- Per-strategy detail: payoff diagram (canvas), Greeks table, breakevens, max profit/loss, capital required, net premium, leg details
- **Vencimiento concreto por estrategia y por pata (2026-07)**: `Strategy.expiry`/`expiry_estimated` +
  `OptionLeg.dte/expiry/bid/ask/iv`. Con cadena real, `_apply_market_pricing` resuelve fecha y precio por
  PATA en la cadena de SU vencimiento (antes el calendar valuaba la pata larga en el expiry corto → net ~0)
  y `_mixed_expiry_metrics` recalcula payoff/PoP/EV para vencimientos mixtos. Sin cadena, `_estimate_expiry`
  aproxima al viernes mas cercano a hoy+DTE y marca `expiry_estimated` (UI antepone "≈"). UI: chip
  "Vence <fecha> · Nd" en el header, columna Vencimiento (+ Bid/Ask e IV si hay precios reales) en Patas,
  y bloque "Orden para tu broker" con cada pata en texto operable (COMPRAR/VENDER n× SYM CALL/PUT $strike ·
  vence Vie DD Mes YYYY · límite ≈ mid). No usar `_n(strike,0)` para strikes (redondea 187.5→188): `olabStrike()`.
- **Evolución del precio del paquete (`price_history`, 2026-07)**: `_strategy_price_history` valúa
  las patas COMPLETAS (Σ compras − ventas) con BS día a día sobre los últimos 90 cierres, con el T
  que cada pata tenía ese día; serie anclada (shift paralelo) para que HOY == −net_premium (coincide
  con la prima de la tarjeta). Positivo = débito, negativo = crédito (obligación). UI: canvas
  `stratpx-canvas-<idx>` (`drawStratHistory`, se dibuja junto al payoff al expandir la tarjeta).
- Each stock in scanner has an "OPTIONS LAB" button to jump to deep single-symbol analysis
- API: `/api/options-lab/<symbol>` (single), `/api/options-lab-top` (auto top 10)
- Config: `OPTIONS_RISK_FREE_RATE`, `OPTIONS_DTE_TARGETS`, `OPTIONS_TOP_STRATEGIES`, `OPTIONS_BACKTEST_HORIZONS`
- JS state: `_olabData`, `_olabLoaded`
- CSS classes prefixed `.olab-`

## Trades Históricos (tab)
- **Emparejado por EPISODIO de posición (flat → flat), 2026-09** — `build_trades_history`
  (`vista_web.py`, el cloud la importa tal cual). Cuatro bugs que costaron plata mal reportada:
  1. **El `realized_pnl` de IB viaja en el fill que CIERRA**: en un largo es el SELL, pero en un
     **corto** y en **la pata vendida de todo spread** es el BUY. El código sumaba solo los SELL →
     los shorts salían en $0.00 y cada spread perdía la pata corta entera (COST −310.70 en vez de
     −186.41, ADBE −1001.16 en vez de −693.32, TSLA −1248.67 en vez de −857.97). Ahora
     `_ep_totals` suma el `realized_pnl` de TODOS los fills del episodio, prorrateado por qty
     cuando un fill se parte entre episodios. **Chequeo de regresión**: Σ `pnl` de los trades
     construidos debe dar exactamente Σ `realized_pnl` del `trades_imported.json`.
  2. **Quién decide si un fill ABRE o CIERRA es IB, no el contador de posición.** Reconstruir la
     posición sumando qty y clasificar por el signo NO sirve: la ventana importada casi nunca
     arranca en flat, así que el contador queda corrido para siempre. En ARKK quedaban 649
     acciones fantasma de un largo, y la venta en corto de 700 @86.63 (`realized_pnl=0`, o sea
     **apertura pura** para IB) se usaba para "cerrar" ese largo → solo 51 acciones entraban al
     short, monto invertido **$4.418 en vez de $60.641** y P&L **+$208.76 en vez de +$2.875,61**
     (el resto se perdía por el prorrateo de `_fill_share`). Regla: `realized_pnl != 0` ⇒ cierre;
     `== 0` ⇒ apertura. Si un cierre excede la posición trackeada, el excedente va a un episodio
     `estimated` (apertura previa a la ventana). `pnl_known` cae al criterio de posición solo si
     NINGÚN fill del archivo trae `realized_pnl` (formato viejo).
  3. **Una posición que nunca volvió a flat y no realizó nada NO es un trade cerrado** (un short
     vivo, un spread abierto). Antes salían como filas "+$0.00 / +0.0% / LOSS / 0d". Pero
     descartarlas en silencio hacía parecer que **"faltan trades"**: ahora `build_trades_history`
     devuelve `open_positions` (símbolo/pata, dirección, qty, precio medio, desde cuándo) y el tab
     las lista en un panel aparte bajo el listado (`renderThOpen`). (El bloque que leía
     `portfolio_history.json` para `open_symbols` era **dead code** — nunca se usaba — y se borró:
     el flat→flat lo cubre.)
  4. **Opciones**: se agrupaban por (subyacente, expiry), fusionando spreads distintos abiertos en
     fechas distintas, y el "invertido" se calculaba neteando aperturas CONTRA cierres → retornos
     de −1018% o +266%. Ahora el episodio se arma **por pata** (root, expiry, tipo, strike) y las
     patas se agrupan por **fecha de apertura** (las patas de un spread se abren el mismo día).
     `invested` = |coste neto de apertura| (débito pagado o crédito cobrado, flag `direction`
     DEBITO/CREDITO). Nota: el `realized_pnl` de IB **ya viene neto de comisiones**, así que un
     débito puede perder >100% (AAPL C305/320: $400 de débito, −538.36 con $138 de comisiones).
  5. **`_option_root`**: tras un ajuste/split IB renombra el contrato agregando un dígito al root
     ('SQQQ' → 'SQQQ2'), así que la apertura y el cierre quedaban en símbolos distintos y el
     spread se listaba partido en dos filas (una en $0.00, otra con media pata).
- **FUSIONAR LOS FILLS, NUNCA PISARLOS (`merge_fills`, 2026-11)**. Salió al sincronizar Flex de
  verdad, y eran **dos bugs del camino del dinero**, los dos con un total que se veía bien:
  1. **El refresh SOBRESCRIBÍA `trades_imported.json`** con lo que devolviera la query. La Flex
     Query es una **ventana móvil de 365 días**, así que un click en "Actualizar desde IB" borraba
     lo anterior — medido sobre el archivo real: **55 fills, 4 meses**. Y no es sólo "ver menos
     trades": el emparejado es por EPISODIO (flat→flat) y la ventana importada **casi nunca
     arranca en flat**, así que perder los fills más viejos cambia **cuál ABRE y cuál CIERRA**, y
     el P&L de las posiciones que cruzan el borde se reporta mal.
  2. **El cloud deduplicaba por `order_id` SOLO** en `_merged_trades_file_path`, y **una orden
     tiene varios fills** (AMD: 5 + 245 acciones con el mismo `order_id`). Medido sobre los mismos
     419 fills: descartaba **200**, el **35% de la cantidad operada** y **$39.259,81 de P&L
     realizado** — el **24% del total**. **Y el contador de trades sube, no baja**: 78 contra 59
     reales. Perder fills PARTE un episodio flat→flat en pedazos, así que aparecían **22 trades
     que no existieron**, faltaban **3 reales**, y 30 quedaban con P&L distinto (PBR mostraba
     $2.063,59 de sus $14.557,95 — el 14%). También inventaba **5 posiciones abiertas** (ARKK,
     ENPH, MS, PBR, USO) que en realidad estaban cerradas. Es el patrón de siempre: el síntoma
     visible (menos plata) no apunta a la causa (menos fills), y el número que delataba el
     problema —el conteo— se movía para el lado contrario al que uno buscaría.
  `merge_fills(*fuentes)` (en `vista_web`, la usan el local y el cloud — una sola implementación)
  agrupa por **ORDEN**, que es la unidad de verdad: cada descarga trae el set COMPLETO de fills de
  las órdenes de su ventana, así que se conserva o se reemplaza el **grupo entero**, nunca fill por
  fill. Gana la primera fuente (cloud: flex > seed > live). Los fills sin `order_id` se indexan por
  contenido **más su número de aparición dentro de esa fuente**: dos fills realmente idénticos
  sobreviven los dos, y la misma fuente dos veces no duplica. El refresh además **no escribe** si
  la fusión diera menos fills que los que ya había.
- **EL INVARIANTE DE LA PLATA, SOLO, NO ALCANZA** (y por eso el test que ya existía no cazó nada).
  `Σ pnl == Σ realized_pnl` (§4) corría sobre el **archivo ya armado** y se salteaba si no estaba,
  así que miraba el último tramo del camino: cuando `build_trades_history` leía, ya faltaban 200
  de 419 fills y **la suma cuadraba igual** — contra un archivo mutilado. Peor: una **apertura
  lleva `realized_pnl` 0**, así que perder fills de apertura **no mueve el total ni un centavo**.
  Verificado con un fixture: con el dedup viejo la suma sigue dando exacta y aun así un trade de
  200 acciones aparece partido en dos, de 150 y 50. Hacen falta **tres** invariantes sobre el
  camino COMPLETO (fuentes → `merge_fills` → `build_trades_history`):
  1. **la plata**: `Σ pnl == Σ realized_pnl`;
  2. **la cantidad**: cada acción comprada termina en un trade cerrado o en una posición abierta;
  3. **`estimated_entry`**: sobre un set que arranca en flat, **ninguna** entrada puede ser
     estimada. Ese flag es la huella exacta de un fill de apertura perdido, y es el único de los
     tres que suena fuerte. (En el archivo real sí hay estimadas legítimas: la ventana importada
     casi nunca arranca en flat — por eso el invariante se fija sobre un fixture sintético.)
  Y explica el síntoma raro de producción: **menos fills ⇒ MÁS trades** (59 → 78), porque el
  pedazo que queda sin apertura se cuenta como un trade propio. Tests: §25, incluido uno que
  verifica que el guard TIENE dientes — con el dedup viejo la plata sigue cuadrando y los otros
  dos fallan.
- Shorts de acciones soportados de punta a punta: `direction` LONG/SHORT en el payload, badge
  SHORT, filtro "Shorts", etiquetas "Precio Venta (entrada)" / "Precio Compra (salida)", flechas
  del gráfico invertidas (SELL abre / BUY cierra) y `_generate_trade_thesis(..., direction)` que
  no dice "posible giro al alza" en la entrada de un corto (el endpoint recibe `?dir=`).
- `result` es WIN / LOSS / **BE** (antes `pnl > 0 else LOSS` marcaba perdedor a todo lo que diera
  exactamente 0); el win rate se calcula sobre WIN+LOSS, sin los BE.
- **Retorno del panel = ponderado por capital** (`weighted_return_pct` = Σpnl / Σinvertido). El
  promedio simple de `pnl_pct` mostraba **−40.5% al lado de un P&L de +$184k**: una opción de $300
  que expira vale −100% y pesaba igual que una acción de $80k haciendo +10%. `avg_return_pct`
  sigue en el payload y se muestra en el tooltip de la tarjeta.
- **Signos en el JS**: `pnlSign` salía de `pnl>=0?'+':''` y el valor iba con `Math.abs` → una
  pérdida se mostraba como "$5,428.84" sin el menos. El signo se deriva del valor (`>0` / `<0`),
  y el **`pnl_pct` NO lleva prefijo de signo** (ya trae el suyo: prefijarlo daba "- -40.3%").
- Pairs BUY/SELL fills from `trades_imported.json` into completed round-trip trades
- Supports stocks (STK), options (OPT), and spreads (multiple strikes same expiry grouped)
- Option symbol format: `AAPL  260417C00305000` → ticker, expiry, type (C/P), strike
- Trades without recorded BUY: entry price estimated from `realized_pnl / qty`
- Open positions (cross-referenced with `portfolio_history.json`) excluded
- Chart data lazy-loaded per trade via `/api/trades-history/chart/<trade_id>`
- Uses yfinance for OHLC (60d before entry → 30d after exit) + SPY context
- Stack sincronizado (`scRenderStack`, key `th_<idx>`, período fijo `ALL`): velas (BUY/SELL markers,
  líneas de entrada/salida, SMA20/50) + MACD + RSI (zonas 30/70) + Koncorde, todos con eje y crosshair
  comunes; los fills BUY/SELL se marcan también en los paneles de indicadores (`decorate.events`).
  **Líneas Entrada/Salida SOLO para STK/ETF**: en trades OPT/SPREAD esos precios son PRIMAS del
  contrato, no precios del subyacente — dibujarlas estira la escala de velas hasta lo ilegible.
  Los markers sí quedan, etiquetados "BUY/SELL prima $X".
- Auto-generated thesis in Spanish from indicator values at entry/exit dates
- API: `/api/trades-history` (cached 1hr), `/api/trades-history/chart/<trade_id>`
- CSS classes prefixed `.th-`
- JS state: `_thData`, `_thLoaded`, `_thFilter`, `_thCharts`

## Pulso del Mercado — SPY (`market_pulse.py`, tarjeta en el tab ETFs)
- Tarjeta colapsable arriba del ETF Scanner: análisis técnico conciso del SPY con veredicto
  (score -9..+9 con factores explicables), condiciones del sistema en AMBAS direcciones
  (chips `Compra x/3` / `Venta x/3` con tooltip de qué falta), momentum (MACD/RSI/Koncorde),
  soportes/resistencias por pivotes fractales, figura técnica detectada por reglas y lectura
  de la sesión en curso (gap, rango, RVOL proyectado).
- **Figuras**: desde 2026-08 vienen del motor compartido `patterns.py` (`_detect_patterns` es un
  wrapper sobre `patterns.detect` con `include_cross` + `include_fallback` — el pulso siempre tiene
  algo que decir). El payload suma `fibonacci` (aún sin render en el JS del pulso).
- Patrón `enrichment.py`: server-side puro vía yfinance (5y diario + 15m sesión), cache TTL
  10 min, cero dependencia de TWS/bridge → local y cloud idénticos. Reutiliza
  `indicators.calculate_all` + `signals.check_buy/sell_conditions` (paridad total de lecturas).
- **Dos relojes: sesión cada 10 min, análisis cada hora (2026-08, ajustado 2026-09)**:
  `_build_pulse` separa `df_full` (barra viva, se re-descarga con el TTL de 10 min) de
  `df, _ = _analysis_frame(df_full)`, el frame del ANÁLISIS **congelado por época**: indicadores,
  señal, momentum, condiciones x/3, veredicto, figuras, S/R y chart corren sobre ese frame y no se
  mueven dentro de la misma hora (sin eso parpadeaban cada 10 min con la barra a medio formar).
  Con `SIGNALS_INTRADAY_REFRESH_MINUTES > 0` ese frame incluye la vela de hoy; con 0 la descarta.
  El precio/Δ% del header, `_session_read(df_full, ...)` (gap/RVOL proyectado) y el máximo 52w usan
  la barra viva A PROPÓSITO y sí laten cada 10 min (leen la sesión, no son señal). El payload
  expone `analysis_as_of` + `analysis_live`, mostrados en `.mp-upd` ("analisis de la rueda en
  curso" vs "analisis al cierre del <fecha>").
- **CONCENTRACION cap-weighted vs equal-weight (2026-11, pedido: "el P/E tiene que estar en el
  gráfico... como termómetro de mercado")**. Lo que se pidió fue reproducir el gráfico de Goldman
  (*US equity index NTM P/E vs. 20-year distribution*). **No se puede, y conviene saber por qué
  antes de volver a intentarlo** — los tres hechos están medidos:
  1. **No hay forward P/E gratis**: `forwardPE` viene `None` en yfinance para SPY, QQQ, IWM, RSP
     y MDY. El gráfico es NTM (ganancias estimadas a 12 meses) y eso es dato pago.
  2. **El `trailingPE` que sí da NO es comparable: ordena al revés.** Goldman: Russell 2000 21x
     (el más CARO) › Nasdaq 20x › S&P 18x › EW 16x › Midcap 14x. yfinance trailing: Nasdaq 27.9 ›
     S&P 23.9 › EW 20.1 ≈ Midcap 20.0 › **Russell 16.4 (el más BARATO)**. No es un desfasaje de
     nivel: Goldman agrega ganancias a nivel índice (los small caps tienen muchos que pierden
     plata) y yfinance pondera los ratios de las tenencias. Ponerlo al lado de esa imagen haría
     que el dashboard se contradiga con su propia fuente.
  3. **Y es un ESCALAR**: `trailingPE` no tiene serie. Sin distribución no hay percentil, y el
     percentil es lo único que convierte "18x" en "caro". Las cajas SON el gráfico.
  **Lo que se implementó en su lugar**: el ratio **SPY/RSP** — cuánto paga el índice ponderado por
  capitalización sobre el mismo índice con pesos iguales. Es el primo EN PRECIO de ese premio de
  valuación y tiene la virtud que al P/E le falta: sale de dos series que ya bajamos, así que
  **tiene distribución propia medible hoy** (1.255 ruedas comunes).
  - **ALINEA POR FECHA, no por posición** (`pd.merge` on `date`): son dos descargas independientes
    y un feriado o una fila faltante en UNA sola desplazaría toda la serie, comparando el SPY de
    hoy contra el RSP de ayer sin avisar. Hay test con huecos.
  - **ES UN PANEL DEL STACK, no un dibujo al costado (2026-11)**. Dos iteraciones falladas antes
    de llegar acá, y las dos vale la pena no repetirlas:
    1. **Chips con el número** (`1A p12 · 3A p60 · 5A p76`) + un párrafo. Feedback: *"no se
       entiende la situación, tiene que haber un gráfico o algo, fijate como te lo compartí, o
       una línea de alguna manera, para tener un sense"*. Un percentil suelto no dice entre qué
       dos valores cae ese porcentaje ni por dónde se venía viniendo.
    2. **Caja con el rango y un punto adentro** (tres ventanas sobre un eje común, más una
       sparkline). Feedback: *"no entiendo bien cómo se lee eso, y me ensucia un poco la parte"*.
       Era correcto y seguía siendo un widget ad-hoc: un idioma visual nuevo, en una fila de
       texto, que hay que aprender a leer.
    3. **Lo que quedó**: *"¿no se puede armar algo parecido a esto?"* — con el stack
       MACD/RSI/Koncorde a la vista. Y era el pedido original (*"como tenemos el MACD, el RSI y
       el Koncorde"*). La concentración es ahora el **quinto panel** de `scRenderStack`: línea
       ámbar del ratio sobre el MISMO eje de tiempo, crosshair compartido, valor de la barra bajo
       el cursor en el header. **Nada que aprender a leer**: se lee como el RSI.
    - **Bandas = cuartiles de la ventana de 5 años** (q1/q3 con etiqueta en el eje, mediana
      punteada), el análogo del 30/70 del RSI. Pero las **dos bandas van del MISMO color**: el
      30/70 del RSI afirma dirección y esto no — dicen "fuera de la mitad central", no un lado.
      Hay test de que no aparezca ningún token verde/rojo y de que los dos colores sean iguales.
    - **El panel lo pide SOLO el pulso** (`scStackHTML('mp', …, {conc:true})`): el ratio es del
      MERCADO, no del símbolo, así que debajo del gráfico de una acción sería el mismo dibujo
      repetido 100 veces sin decir nada de ella. Hay test de que el flag aparezca una sola vez.
    - **LA SERIE SE RECORTA CON LA VENTANA, como todas las demás** (`scWindowDaily`). `_scLine`
      zipea por **índice** contra las fechas visibles: sin recortar, 1.255 puntos contra un eje de
      252 barras dibujan **2021 sobre fechas de 2026** — un gráfico plausible y completamente
      falso, la peor clase de error según el criterio de este proyecto. Los cuartiles **no** se
      recortan (son los de 5 años, que es contra lo que se mide el percentil). Hay test.
    - **Los tres percentiles van en el header y rotulados "hoy"**, porque NO siguen al crosshair:
      el ratio de arriba es el de la barra bajo el cursor y ellos son los de la última rueda. Sin
      esa palabra parecen el percentil de la barra que se está mirando. La `zona` (cuarto alto /
      rango habitual / cuarto bajo) sí es de la barra señalada.
    - **En intradía el panel lo dice** (`/api/bars` no manda `conc` porque el ratio es una serie
      diaria), mismo trato que el Koncorde cuando no llega a sus 255 barras: una nota, no un
      panel vacío.
    - El payload alinea la serie **por fecha contra el frame del análisis** (`df_spy` es el mismo
      del que sale `ohlc`), así que llega índice-paralela a las velas; las fechas sin par quedan
      en `None` = whitespace para LW. Viaja **solo** dentro de `chart.conc` (son 1.255 floats:
      mandarla dos veces en el mismo payload es peso puro).
  - **Cada percentil viaja con SU ventana.** Medido el 2026-11-09: ratio 3.41 ⇒ percentil **11 a
    1 año, 60 a 3 años, 76 a 5 años**, con el ratio cayendo 4.8% en 12 meses. El mismo número da
    11 o 76 según contra qué se lo mida: **un percentil sin su ventana al lado no informa, miente**.
    Por eso el chip muestra las tres y el tooltip dice cuántas ruedas tiene cada una.
  - **Congelada por ÉPOCA**, como `_analysis_frame`: es una lectura de RÉGIMEN, no de sesión. Con
    el TTL de 10 min el percentil parpadearía dentro de la misma hora, igual que parpadeaban las
    condiciones x/3 antes del gate horario.
  - **Es CONTEXTO: no entra en el veredicto ni en el score**, y el texto lo dice. Eso ya **no es
    una precaución, es un resultado MEDIDO** (`tools/medir_conc.py`, 218 símbolos × 10 años,
    194.868 entradas: señal 3/3 y baseline incondicional cada 5 ruedas, mismo motor de ejecución
    intradía del backtest). Ver "La trampa del n" abajo — el método es lo más importante de esta
    medición.
    - **Sobre las entradas de SEÑAL, que son las que el score rankea, no se detectó nada.**
      Compra: alto (p≥80) vs bajo (p≤20) da **+0.45 pp, p(rotación)=0.50, MDE 1.92 pp**; venta
      **−0.27 pp, p=0.66, MDE 1.70 pp**. Y los buckets no son monótonos (compra: p[20,40) +1.01%,
      p[60,80) **+0.07%**, p[80,101) +0.83%): ruido con forma de gradiente, no un gradiente.
    - **La INTERACCIÓN con la señal —la única que justificaría tocar el score— da ~0, pero el
      test NO ESTABA POTENCIADO para verla.** La diferencia-en-diferencias (edge sobre baseline
      en régimen alto menos en régimen bajo) da **+0.08 pp comprando (p=0.91)** y **+0.06 pp
      vendiendo (p=0.93)** — con una **MDE de 1.77 y 1.41 pp**. O sea: el punto estimado es
      prácticamente cero, pero **efectos de hasta ~1.5 pp no se pueden descartar**.
      **Para dimensionarlo**: `_major_ma_proximity` cobra 6 puntos del score sobre un efecto
      medido de **+0.43 pp** — cuatro veces más chico que lo que este test podía detectar. Así
      que esta medición **nunca estuvo en condiciones de responder la pregunta a la escala en la
      que el sistema ya actúa**. La decisión no cambia (nada entra al score sin edge demostrado,
      y acá no hay ninguno), pero **decir "es cero" sería afirmar más de lo que el test puede**.
    - **LA MDE VA AL LADO DE CADA NULO, Y SE CALCULA SOBRE EL MISMO NULL QUE EL p-VALOR
      (2026-11).** Un `p=0.91` sin la MDE no distingue "no hay efecto" de "no se podía ver", y
      esas dos cosas llevan a decisiones distintas. Y la MDE **no** puede salir de la fórmula de
      dos muestras: esa supone observaciones independientes, que es exactamente lo que la trampa
      del n niega. Medido: en el baseline largo la MDE ingenua da **0.13 pp** y la de rotación
      **0.93 pp** — **7.1× optimista**. La correcta sale de la distribución nula que ya decide el
      p-valor (valor crítico a dos colas + el margen para superarlo el 80% de las veces),
      **centrada** antes de medir su dispersión: si el null queda corrido, una MDE que lo asume
      en cero sale absurdamente chica. Para la rotación el centrado no mueve nada (1.930 → 1.922:
      el null de rotación sí está centrado), lo que confirma de paso que el test era sano.
    - **Lo único que sí se ve es del MERCADO, no de la señal, y va al revés de la intuición**: en
      régimen de concentración alta el baseline LARGO rinde mejor (+0.37 pp) y el CORTO peor
      (−0.33 pp). O sea que "concentración alta = caro = cuidado" no aparece: lo que aparece es
      que los años de concentración alta fueron años de suba. Un efecto direccional de mercado no
      va en un score por símbolo.
    - **Como termómetro directo del SPY tampoco**: percentil vs retorno forward del SPY (4.661
      fechas, 2008-2026) da **+0.10 pp a 20 ruedas (p=0.88)** y **−0.24 a 60 (p=0.91)** con el
      percentil de 1 año. A 252 ruedas aparece +6.0 pp (p=0.04) con el de 5 años — pero es el
      horizonte equivocado (el hold mediano del sistema es de 6 ruedas) y está confundido con el
      punto siguiente.
    - **El percentil de 5 AÑOS es un proxy de TENDENCIA, no de régimen.** La concentración subió
      en forma casi monótona: sus fechas de percentil alto son 2018-2026 y las de percentil bajo
      2009-2015 (contra 17 y 15 años distintos del percentil de 1 año). Comparar "alto vs bajo"
      con esa ventana es comparar dos décadas, no dos regímenes — y sobre la ventana de trades
      (2017-2026) el bucket bajo tiene **18 entradas de compra**: ni siquiera es testeable. El
      percentil de **1 año es el único que mide régimen de verdad**, y es el que no predice nada.
    - **LA TRAMPA DEL n (lo que hay que recordar de todo esto).** El percentil de concentración es
      **uno solo para todo el mercado en cada fecha**: los trades del mismo día comparten su valor
      Y comparten el movimiento del mercado, así que no son observaciones independientes. El n
      efectivo es la cantidad de **regímenes**, no de trades. Medido: el baseline largo da
      **t=+7.89** (p1a) y **t=+9.75** (p3a) sobre 95.568 trades — evidencia aplastante si uno se la
      cree — y el test de rotación los deja en **p=0.30 y p=0.032**. Por eso la inferencia va por
      **rotación circular** de la serie de percentiles contra el calendario (preserva exactamente
      su autocorrelación y destruye solo su alineación temporal), nunca por un t sobre trades.
      Cualquier variable MACRO que se quiera agregar al score (VIX, breadth, tasas, el P/E del
      punto siguiente) cae en la misma trampa y se mide igual.
  - Si falta el par (`RSP` no baja, o hay menos de 260 ruedas comunes) devuelve `None` y la fila
    no se dibuja: no se inventa un percentil de adorno. Hay test.
  - **Lo que queda pendiente y por qué**: el percentil de P/E PROPIO exige acumular (grabar el P/E
    diario, patrón `save_daily_snapshot`); a los 6 meses hay percentil usable. Hoy no sirve, pero
    sin arrancar nunca se tiene. Tests: §19.
- **LAS 3 CONDICIONES SE VEN, no viven en un tooltip (2026-11)**. Reporte: *"¿por qué todas
  estas señales de compras y ventas están en cero cuando realmente no lo están?"* sobre un header
  que decía `Compra 0/3 · Venta 0/3`. **El 0/3 era correcto** — SPY con RSI 31 (el setup pide
  <30), MACD hist −5.28 negativo pero **todavía cayendo** (sin giro contra la barra de hace 3
  ruedas) y el marrón del Koncorde bajo su media pero sin girar; del lado vendedor, las tres
  claramente lejos. Lo que fallaba era la **presentación**: el porqué vivía sólo en el `title` del
  chip — invisible en táctil, igual que el `why` del score antes de 2026-11 — y el cuerpo de la
  tarjeta nunca lo mostró (sólo Momentum/Niveles/Figura/Sesión/Lectura). **Un contador sin su
  motivo al lado se lee como un contador roto**, y encima `ZONA DE SOBREVENTA` al lado de
  `Compra 0/3` parece una contradicción cuando no lo es (la zona es RSI<35, la condición es <30).
  Ahora hay una fila **Sistema** con los dos lados y sus 3 renglones, y cuando los dos dan 0 se
  dice con palabras que el sistema pide **3 de 3** y que 0/3 es el estado normal casi siempre.
- **LA MARCA DE TIEMPO VIAJA COMO EPOCH** (`last_update_ts` en `/api/data` y `/api/etf-data`,
  `updated_ts` en el pulso; `_fmtUpd`/`_fmtAge` en el JS, compartidos por el pie y por el pulso).
  Pedido: *"agregar en algún lado del reporte la fecha de la última actualización para saber que
  estoy viendo algo en tiempo real y no que quedó viejo"*. Lo que había era `"HH:MM:SS"` de
  `datetime.now()`, y **no contesta esa pregunta por dos motivos independientes**:
  1. **Sin fecha**, una pestaña abierta hace tres días se ve **idéntica** a una de recién.
  2. Es la hora **local del servidor**: en el cloud el contenedor corre en **UTC**, así que el
     número no es la hora de nadie que lo lea (para Buenos Aires, 3 h de desfasaje).
  Con el epoch el navegador lo pasa a SU huso y muestra **la EDAD**, que es lo único que responde
  "¿esto está vivo?": `11:56 (recien)`, `11:49 (hace 7 min)`, y en ámbar con ⚠ a partir de 15 min
  — `17/11 11:56 (hace 3 d) ⚠`. **La fecha aparece sólo cuando no es hoy**: en el caso normal
  estorba, y en el anormal —que es el que importa— está. Si falta el epoch se cae al string viejo.
  **`.mp-upd` dejó de estar en `display:none` bajo 700px**: era justo el dato que contesta "¿estoy
  viendo algo viejo?" y desaparecía en el teléfono.
  **La misma marca va en Mi Cartera y en Trades** (`portfolio_ts`, `flex_last_update_ts`), por la
  misma función: una sola pregunta, un solo formateador. Dos cosas que NO son iguales entre
  superficies y hay que preservar:
  1. **En Trades la marca es la SINCRONIZACIÓN, no el recálculo.** La lista se rearma cada hora,
     pero los fills pueden ser de hace meses — medido en el archivo local: lista construida hace
     segundos, operaciones de hace **122 días**. Mostrar la fecha del recálculo sería un número
     fresco describiendo un dato viejo.
  2. **Trades no se pinta en ámbar** (`viejoS = Infinity`): sincronizar es manual, que haga 3 días
     no es un síntoma si no operaste. Un ámbar que salta sin problema deja de querer decir algo —
     es el error opuesto al que se está arreglando.
- **EL JS SE VALIDA CON `node --check`** (test §24). `ast.parse` valida el **Python** y no ve una
  sola línea de los ~280k caracteres de JS que viven dentro del raw string: una comilla de más
  deja el dashboard **entero en blanco** con los 1.748 tests en verde. Ya pasó editando
  `_mpHeadInner`. El test se saltea si no hay `node`.
- **Endpoint `/api/spy-pulse`** (local y espejo cloud con `@login_required`). ¡OJO!:
  `/api/market-pulse` YA EXISTE y es OTRA cosa (quotes + sentimiento miedo/codicia del ticker
  del header/briefing) — no reutilizar ese nombre.
- Gráfico: stack sincronizado estándar (`scRenderStack` key `mp`, períodos ALL→1D) con los
  S/R del análisis como `decorate.priceLines` (labels "Sop/Res Nt", también en intradía) y el
  canal ±2σ vía `decorate.lines` — extensión de `scBuild`: series en eje DIARIO alineadas al
  final del ohlc (right-align/left-pad según ventana), solo se dibujan si `!data.timeVis`.
- JS: `_mpData/_mpLoaded/_mpCollapsed/_mpPeriod`, `updateMarketPulse()` (lazy al entrar al
  tab + REFRESH_MS; expandida refresca solo el texto `#mp-head` si cambió `updated` — no
  re-monta el stack para no romper el zoom del usuario). **Arranca contraída**
  (`_mpCollapsed=true`): barra de título + chips precio/Δ%/veredicto; clic expande y monta
  el gráfico. CSS `.mp-*`.

## P/E histórico por acción (`valuation.py`, 2026-11)
Pedido: *"el price-earnings ratio en las acciones también, además de los ETFs, para poder tomar
decisiones. Lo podés poner igual que como lo pusiste en el SPY, con un gráfico adicional que
marque cuándo está por las nubes y cuándo no a lo largo del tiempo."*

**Por qué esto SÍ se puede y el P/E del índice NO** (ver el bloque CONCENTRACION en Pulso del
Mercado, que documenta los tres hechos medidos): una **acción reporta EPS**, así que su P/E
**tiene serie propia** — y sin serie no hay percentil, y sin percentil "27x" no dice si está caro.
Un ETF de índice no publica EPS en yfinance y su `trailingPE` es un escalar.

### De dónde sale el EPS (2026-11, pedido: *"revisá cómo podés obtener los pasados, tal como hiciste con los ETF y el SPY"*)
La primera versión se conformó con lo que daba yfinance (4-5 ejercicios ⇒ ~3.5 años de P/E). La
pregunta correcta no era *"qué me da yfinance"* sino *"de dónde sale el dato"* — igual que con
SPY/RSP, donde la historia estaba en la serie de precios y no en el campo que yfinance exponía.

**Fuente primaria: SEC EDGAR XBRL** (`data.sec.gov`, gratis, sin API key). Da **~16-18 años** de
EPS trimestral y, mejor aún, la **fecha de presentación real** (`filed`) — el lag deja de ser un
supuesto. Medido: AAPL/NVDA/JPM pasan de ~6 puntos TTM a **64-67, arrancando en 2010**, con 0.0%
de error contra el `trailingEps` de yfinance. **Tres cosas que hay que hacerle y no son
opcionales** (cada una tiene test en §21):
1. **Dedup por PRIMERA publicación.** El mismo trimestre aparece muchas veces (el 10-K repite los
   del año; una reexpresión lo vuelve a publicar): AAPL trae **341 registros para 73 trimestres**.
   Se toma el `filed` más viejo — es cuando el número se supo. Con el más nuevo se usarían cifras
   reexpresadas años después: lookahead puro.
2. **Q4 DERIVADO.** Nadie presenta un 10-Q del cuarto trimestre: va dentro del 10-K como anual.
   Sin derivarlo (`anual − los 3 trimestres`) el TTM queda corrido un trimestre — medido, **6-9%
   bajo** (AAPL 8.44 contra un trailing real de 8.98).
3. **AJUSTE POR SPLIT, A MANO.** EDGAR publica el EPS **en acciones de la época**; los cierres del
   chart vienen ajustados. El Q3-2008 de AAPL figura en **1.19** y hoy equivale a **0.0425** —
   **28×**, por el 7:1 de 2014 y el 4:1 de 2020. Es justo la trampa que yfinance tapaba (su EPS ya
   viene ajustado) y que esta fuente deja al descubierto.

**Respaldo: yfinance** (el camino viejo) para los emisores sin historia en XBRL — medido: **XOM
publica 4 trimestres y ningún anual** bajo cualquier tag de EPS, y tampoco tiene `NetIncomeLoss`
histórico. No se persiguen tags por empresa: si SEC trae menos de `SEC_MIN_TRIM` trimestres, se
cae a yfinance.

**GUARDA EN LOS DOS CAMINOS** (`_valida`): el TTM reconstruido se compara contra el `trailingEps`
de yfinance y, si no cierra dentro de `VALID_TOL_PCT`, **la serie no se publica**. La validación
que al principio se hizo a mano corre ahora en runtime, y **ya se ganó el lugar**: por SEC,
**BRK B** da un TTM de **11.849** contra un `trailingEps` de 35.73 — es el EPS de la **clase A**,
que vale ~1500× la B. Sin la guarda el panel habría dibujado un P/E de **0.05** en silencio. Como
yfinance tampoco valida ahí (13% de desvío), BRK B queda sin panel: es la respuesta correcta.
Sin referencia (yfinance no informa `trailingEps` con EPS negativo) no se puede validar ni
invalidar ⇒ se acepta, y el panel ya trata el EPS negativo como hueco.

- **Reconstrucción**: `TTM EPS` = suma de los 4 trimestres (con el Q4 derivado), ajustada por
  split. El P/E es `cierre / TTM EPS` sobre el mismo array de cierres que ya viaja en el chart.
- **Validación**: medido contra el `trailingPE` del propio yfinance sobre 20 acciones, **17
  cierran con 0.0–1.1% de error**. Los 3 que no (MRNA, INTC, F) tienen **EPS negativo** y por lo
  tanto no tienen P/E — yfinance tampoco reporta uno. Es la vara de que la reconstrucción es
  correcta, y es el test que cazaría un cambio de base en la fuente.
- **El refinamiento trimestral NO es opcional.** Con una empresa que crece rápido el anual queda
  viejo: en **NVDA**, cuyo ejercicio cerró en enero, sólo con el anual el P/E daba **33.5 contra
  un trailing real de 20.7 — 60% de error**. Un número equivocado con cara de dato.
- **El EPS de yfinance YA viene ajustado por split** (verificado: NVDA FY2024 = 1.19, posterior al
  10:1 de junio 2024; WMT FY2024 = 1.913, posterior al 3:1), o sea que está en la misma base que
  los cierres ajustados del chart. Si dejara de estarlo, el P/E saltaría 10× en la fecha del split
  sin motivo visible — el test de paridad contra `trailingPE` es lo que lo delataría.
- **LAG DE REPORTE**: un EPS no se conoce el día que cierra el ejercicio. Cada punto rige desde el
  cierre del período **+60 días** (anual) o **+45** (trimestral) — la misma disciplina
  point-in-time que el percentil de concentración. Sin eso la serie muestra un P/E que nadie podía
  calcular ese día.
- **EPS ≤ 0 ⇒ el P/E NO EXISTE**: hueco (whitespace), ni 0 ni un número grande.
  **Y el P/E de HOY es el de la ÚLTIMA barra, no el último valor válido** — bug cazado con INTC,
  que mostraba *"59.32, p74"* con EPS negativo hoy porque tomaba el último no-nulo, que podía ser
  de hace meses. La historia se sigue dibujando (es real) pero el header dice
  **"sin P/E (pérdidas)"** y no se publica percentil.
- **Alcance**: la historia llega hasta donde llega el anual, **~3-4 años**, no 5. En la vista de 5A
  el tramo viejo queda vacío a propósito.
- **ESCALA LOG**, sólo en este panel: la distribución de un P/E es muy asimétrica (NVDA va de
  **20 a 546** en la misma ventana) y en lineal el pico aplasta todo. Además es la lectura
  correcta: de 50 a 100 es el mismo salto que de 100 a 200. La concentración se queda lineal
  (va de 2.6 a 3.7).
- **MISMO panel que la concentración.** `pe_panel` devuelve **la misma forma** que `chart.conc`, y
  `scBuild` los dibuja con **un solo bloque** (`p.n==='conc'||p.n==='pe'`): línea + bandas de
  cuartiles de su propia historia, las dos del mismo color (marcan "fuera de la mitad central", no
  un lado). Un arreglo ahí vale para los dos y no hay una segunda copia que se desincronice.
- **El panel sólo se arma si el símbolo TIENE serie** (`_hasPE(sym, rec)` en los 4 stacks de
  acciones: escáner, Top Recomendaciones, Mi Cartera y órdenes pendientes). Un ETF no reporta EPS,
  una empresa en pérdidas no tiene P/E y el caché puede estar frío: en los tres casos no se estrena
  un recuadro vacío. Los stacks de ETF no lo piden. **Se recorta con la ventana** como todo lo
  demás (`scWindowDaily`) — `_scLine` zipea por índice.
- **PEDIR EL PANEL Y DIBUJARLO SALEN DE LA MISMA FUNCIÓN** (`_chartFor(sym, rec)`, 2026-11).
  Cazado mirando la pantalla: el panel aparecía **sólo en el Escáner**. `_hasPE` preguntaba por
  `rec.chart` mientras el stack dibujaba desde `_data.results[sym].chart` — y los payloads de
  `compute_top3` y de la ficha de cartera **no llevan `chart`** (mandan `chart_ohlc`,
  `chart_macd`, … ya sliceados), así que daba SIEMPRE `false` en Top Recomendaciones, Mi Cartera y
  Órdenes pendientes, **con el dato ahí al lado**. Es el mismo defecto que `universe_items`
  documenta del lado del server: dos lectores del mismo estado que no coinciden sobre la fuente de
  verdad. `_chartFor` es ahora esa fuente única (escáner → ETF → `rec.chart` → el chart
  pre-sliceado) y las 5 reconstrucciones a mano del chart se borraron. El test que existía no lo
  cazó porque comprobaba que la función existiera y que se la llamara 4 veces, no **de dónde
  leía**.
- **Y el panel viaja en esos payloads** (`chart_pe`), recortado con `valuation.slice_panel` al
  mismo `start` que el `chart_ohlc`: `vals` es índice-paralelo al ohlc, y mandarlo entero contra un
  ohlc recortado dibuja fechas viejas sobre fechas nuevas. Las bandas y los percentiles **no** se
  recortan: describen la historia completa, que es contra lo que se mide "caro" (misma regla que
  los cuartiles de la concentración).
- **EL CACHÉ DE EPS SE PERSISTE EN POSTGRES, no en disco** (`app_cache`, clave `valuation_eps`;
  `valuation.export_cache`/`import_cache` + `on_save` del warmer). Railway no tiene disco, así que
  sin esto se rehacía entero **en cada deploy**. Medido contra `/health` en producción: el warmer
  avanza a **~3 s por símbolo** (varias requests a SEC y a yfinance por cada uno; local 2-8 s), o
  sea **~5 minutos** para el universo — en ese rato el panel no está, y un panel que no aparece es
  indistinguible de uno roto, que fue exactamente como se reportó. Cada entrada guardada lleva su
  `ts`, así que el TTL de 7 días sigue valiendo y lo vencido se re-baja solo.
  **Y se guarda DE A POCO, cada `PERSIST_CADA`=10 símbolos**: guardar sólo al terminar la pasada
  no servía, porque la pasada son esos ~5 minutos y el contenedor se reinicia justo ahí (un
  deploy), así que el guardado final casi nunca ocurría. Medido: después de dos deploys seguidos
  el restore trajo **0 símbolos** y el panel arrancó frío igual — el síntoma que se quería
  eliminar, intacto. Es la misma forma del bug que esta sección ya documenta: la defensa existía
  y no llegaba a correr nunca.
  **Y el restore fallaba por el LADO DE LA LECTURA**: `get_conn` usa
  `cursor_factory=RealDictCursor`, así que cada fila es un **dict** y `row[0]` no es "la primera
  columna" sino `KeyError: 0`. `get_app_cache` era la única lectura del archivo que indexaba por
  número. El `try/except` del restore lo tragaba en un log que nadie mira, y desde afuera se veía
  `restaurados: 0` — **idéntico a "no había nada guardado"**, así que se persiguió dos veces el
  lado de la escritura antes de mirar el de la lectura. Hay test que recorre `cloud/db.py` con
  `ast` y prohíbe cualquier índice entero sobre una fila.
  **OJO con medir esto**: las primeras lecturas después de un deploy dan ~20 s/símbolo y **no son
  el ritmo real** — son el arranque (la descarga del mapa de CIK de SEC) y, si se está pusheando
  seguido, reinicios de contenedor en el medio. Hay que tomar dos muestras separadas con el MISMO
  `commit` en `/health`.
- **El warmer reintenta a los 15 s mientras el universo esté vacío** (`SLEEP_VACIO_S`). En el
  cloud el thread arranca al **importar** el módulo, antes de que `_restore_stores` llene
  `user_data`: la primera pasada ve la lista vacía, y con una sola espera de 10 minutos el panel
  no se estrenaba hasta pasado ese rato **después de cada deploy** — y un panel que no aparece es
  indistinguible de uno roto. `enrichment.py` ya tenía este reintento corto ("universo todavía
  vacío (boot)"); este módulo no lo había copiado. `/health` publica `valuation:
  {simbolos, con_eps}` **sin login**, para poder contestar desde afuera "¿está frío el caché o
  está roto?" — la pregunta que ya costó tiempo dos veces.
- **El adjunto se REINTENTA al servir** (`valuation.ensure_pe` en `universe_items`). `attach_pe`
  corre al INGERIR, que es un instante: si ahí el EPS no estaba bajado, ese análisis se queda sin
  panel hasta el próximo lote del bridge — una hora por el gate horario, o **nunca** si el bridge
  está caído. En el cloud ese caso es la REGLA, no la excepción: sin disco, **cada deploy arranca
  con el caché de EPS vacío** mientras el store se restaura de Postgres tal como se guardó, sin
  `pe`. Es idempotente y no toca la red (`eps_points` lee caché), así que cuesta un lookup por
  símbolo y se paga una sola vez.
- **El scan NUNCA espera una descarga de fundamentals**: `attach_pe` lee un caché en memoria y, si
  el EPS del símbolo todavía no se bajó, devuelve el análisis intacto. Un thread de fondo
  (`start_background`, rate-limit 0.6s, **TTL 7 días** porque el EPS sólo cambia con el balance)
  lo va llenando y persiste en `valuation_cache.json` (local; el cloud lo rehace en cada arranque,
  igual que los datos de Wall Street). En el cloud sólo se piden **acciones**
  (`_valuation_symbols`): pedir EPS de 113 ETFs es gastar requests por nada.
- **Alcance**: con SEC son **~15 años** de historia de P/E (mediana del universo: 15.2 años, 88 de
  100 acciones por SEC, 10 por yfinance, 2 sin panel). Antes eran 3.5.
- **DOS VENTANAS en el header** (`pcts`), por la misma razón que la concentración muestra tres:
  un percentil contra 15 años mide en parte *"en qué año estamos"* — las valuaciones subieron, así
  que casi todo cae en el cuarto alto contra 2010-2015. La de **5A** dice si está caro para el
  régimen de hoy. Caso real que lo justifica: **KO = 5A p95 / 10A p65** — cerca de su techo del
  último lustro, apenas sobre su mediana de la década. Las **bandas dibujadas salen de la historia
  completa** (es la que se dibuja); con historia corta se muestra una sola ventana, no dos iguales.
- **NO entra en el score ni en el veredicto**, y con la historia larga eso pasó de *"no se puede
  medir"* a **un nulo con potencia real** (`tools/medir_pe.py`, 97 acciones, **74.407 entradas**,
  ventana **2017-11 → 2026-11**; antes 35.013 entradas y 2.5 años):
  - **EL TEST SEPARA "QUÉ DÍA" DE "QUÉ ACCIÓN", y hay que leer las dos partes.** Barajar el
    percentil **dentro de cada fecha** mantiene fijo de qué días salen los trades baratos y caros
    — en un desplome casi todo el universo queda barato para sí mismo, y eso es un efecto de
    **fecha**, no de la valuación del símbolo. Por eso el null **no se centra en cero** sino en la
    parte de fecha (verificado: barajando **global** sí centra, en +0.007). Entonces:
    `observado = parte de FECHA + parte PROPIA`, y lo que el panel muestra —y lo único que podría
    entrar al score— es la parte PROPIA. Sin esta descomposición, un "+0.77 pp con p=0.13" parece
    un efecto grande que no llegó a significar, cuando en realidad **+0.54 de esos 0.77 son el
    día, no la acción**.
  - **Baseline largo: n=35.775 ⇒ observado +0.070 pp = fecha +0.121 + PROPIA −0.051, con MDE
    0.162 pp (p=0.807).** Los cinco buckets son planos (0.446 / 0.359 / 0.424 / 0.386 / 0.357).
    Esto **no** es "no lo vimos": con esa muestra un efecto propio mayor a ~0.16 pp se habría
    visto. El percentil propio de P/E **no predice el retorno incondicional**.
  - **Señal de compra (n=394, antes 205)**: observado −0.46 pp = fecha +0.28 + **propia −0.74**,
    p=0.364, **MDE 1.17 pp**. **Señal de venta (n=1.200)**: observado +0.77 = fecha +0.54 +
    **propia +0.23**, p=0.131, **MDE 0.56 pp**. Ninguna detectable: en las dos la parte propia
    queda por debajo de la MDE. Los buckets tampoco son monótonos.
  - **La interacción** (lo único que justificaría tocar el score) da **−0.53 pp comprando y +0.80
    vendiendo**: signos opuestos, ninguno significativo. Ruido.
  - **UNA LECCIÓN DE LA RE-MEDICIÓN**: con la muestra corta, el *value tilt* transversal daba
    **+0.18 pp (p=0.065)** y parecía estar al borde de significar algo. Con 3× los datos quedó en
    **−0.04 pp (p=0.546)**. Era ruido. Es el mismo final que tuvo el t=+7.89 de la concentración
    bajo el test de rotación: **un borderline con muestra chica no es una señal incipiente**.
  - **El P/E sigue siendo parcialmente redundante con el RSI** que el sistema ya usa: la señal de
    compra se concentra en el lado barato (55% en p≤30) y la de venta en el caro, porque el setup
    pide RSI<30 / RSI>70 y un precio que ya se movió arrastra al P/E. Con la historia larga el
    contraste **sí** es testeable (59 compras en el tercio caro, antes 20) — y no muestra nada.
  - **Inferencia**: el P/E es por símbolo, así que **no** cae en "la trampa del n" de las variables
    macro. Pero los trades del mismo día comparten el movimiento del mercado, así que además del t
    se permuta **el percentil ENTRE SÍMBOLOS dentro de cada fecha**: preserva la estructura
    temporal y la distribución marginal, y destruye sólo el vínculo símbolo-valuación.
- ⚠ **No requiere reinstalar el bridge**: todo es server-side sobre el chart que ya viaja
  (`attach_pe` se llama en `analyze_symbol` local y en los 3 puntos del cloud donde ya se adjuntan
  las figuras). Tests: `tests/test_invariantes.py` §20 y §23.

## Dashboard Tabs
1. **Escáner** — real-time stock scanner with signals
2. **Mi Cartera** — portfolio positions with analysis
3. **Options Lab** — options strategy engine
4. **Trades Históricos** — closed trade analysis with charts

## Cloud / Multi-Tenant Deployment (Railway)
A second, separate deployment lets any user run the dashboard without installing Python locally:
their TWS stays on their machine, a small **bridge** process reads it and streams data over
WebSocket to a shared **cloud server**, which serves the *same* dashboard UI to their browser.

### Architecture
```
User's machine                          Railway (shared)
┌─────────────────┐                     ┌──────────────────────────┐
│ TWS/IB Gateway   │◄── ibapi (local)──►│                          │
│                  │                     │  cloud/server.py         │
│ bridge/main.py   │── WebSocket ───────►│  (Flask + Flask-SocketIO │
│ (pip package)    │   (analysis_batch,  │   + gevent)              │
│                  │    portfolio_data,  │                          │
│                  │    trades_data)     │  Browser ◄── HTTP ───────┤
└──────────────────┘                     └──────────────────────────┘
```
- **`cloud/server.py`** — Flask + Flask-SocketIO server (`async_mode="gevent"`). Per-user in-memory
  store (`user_data[user_id]`) holds live scan results, portfolio, and trades. `bridge_sessions`
  maps a WebSocket `sid` to a `user_id`. **The store is wiped on every container restart/redeploy**
  — two recovery paths keep the dashboard from going blank (ETF Scanner → Total 0, Mi Cartera → $0):
  (1) the bridge re-emits its last COMPLETE stock/ETF/portfolio snapshot on every (re)auth
  (`on_auth` in `bridge/main.py`, cached on `BridgeIB.last_analysis/last_etf_analysis/...`), and
  (2) the server snapshots the store to Postgres (`schedule_persist`, debounced 20s via
  `gevent.spawn_later`, `bars_*` chart cache excluded) and restores it on boot (`_restore_stores`).
  Path (1) is the fast path when the bridge is live; (2) covers restarts while the bridge is offline.
- **`cloud/db.py`** — Postgres: `users` table (email, password, `bridge_token`, `flex_token`,
  `flex_query_id`) + `user_store` table (`user_id` PK, `data` JSONB, `updated_at`) for the store
  snapshot above. The bridge token is what `bridge/main.py --token` authenticates with.
- **`bridge/`** — a **standalone pip package** (`pip install git+https://github.com/.../ib-trading-bot.git`,
  entry point `ib-bridge = bridge.main:main`). Installed into `~/.ib-bridge/venv` on the user's machine
  via `install-bridge.sh` / `/install.sh` (server-generated, so the URL/token are pre-filled).
  **Critical gotcha**: `setup.py` only packages the `bridge/` directory — root-level `indicators.py`,
  `signals.py`, `backtester.py`, `config.py` are NOT included. `bridge/indicators.py`,
  `bridge/signals.py`, `bridge/backtester.py` are therefore deliberate self-contained duplicates
  (same math, no `config.py` import, hardcoded defaults) — not doubled-up dead code.
- The dashboard HTML is `vista_web.py`'s real `DASHBOARD_HTML` (imported as-is for exact parity),
  then `cloud/server.py`'s `_inject_cloud_setup_tab()` splices in a 5th "Conectar TWS" tab + bridge
  status header via targeted string `.replace()` — the local template has no concept of "connect a
  bridge" since the local bot already IS the TWS connection. Never edit `vista_web.py` to add
  cloud-only UI; add it via that injection function instead so local stays untouched.
- **Feedback tab ("Tu Opinion", cloud-only)**: injected right after "Conectar TWS" by the same
  `_inject_cloud_setup_tab()`. Star rating (1-5) + category + comentario → `POST /api/feedback`,
  stored in the `feedback` table (`cloud/db.py`: `save_feedback`/`get_all_feedback`). `GET /api/feedback`
  is **owner-only** (email == `ADMIN_EMAIL`, default lucas.mayorca@gmail.com, env-overridable) and
  powers the "Comentarios recibidos" review panel that stays hidden (403) for everyone else.

### Known gotchas (each cost real debugging time — don't reintroduce)
- **`max_http_buffer_size`**: default is 1MB. A single `analysis_batch` of 10 stocks × 5 years of
  daily OHLC+MACD+RSI+Koncorde series is several MB — without raising this
  (`SocketIO(..., max_http_buffer_size=25*1024*1024)`), the connection dies with "packet is too
  large" the instant the first real batch goes out, and every reconnect repeats the same failure.
- **Reconnection**: rely solely on `socketio.Client(reconnection=True)`'s own background reconnect.
  A manual `sio.connect()`/`sio.disconnect()` fallback on top of it races with the library's own
  thread and produces duplicate connections that fight each other (symptom: auth succeeds then the
  socket closes within milliseconds, repeating every ~20s = `pingTimeout`). The `connect` event
  handler must re-run `bridge_auth` on every (re)connect — the library restores the transport but
  has no idea about that app-level handshake.
- **`safe_emit()`** (`bridge/main.py`) wraps every `sio.emit()` during the scan loop: waits for
  `sio.connected` + the `authenticated` `threading.Event`, retries a few times, and — critically —
  never lets an emit failure crash the whole process (the per-cycle `while True` body also has a
  broad `except Exception` that logs and retries next cycle rather than exiting).
- **Repo must be public** (or the pip-install/curl-install URLs need auth) — `install-bridge.sh` /
  `raw.githubusercontent.com` 404 silently on a private repo.
- **Portfolio holdings vs. scan watchlist**: the bridge's stock list is a fixed ~49 large-cap
  fallback list, not a live top-volume scan like local's `get_top_volume_stocks()`. Mi Cartera's
  position chart reuses the Scanner's cached analysis per symbol — so on every cycle the bridge
  merges current STK holdings (`ib_app.portfolio_positions`) into the scan list, or any held symbol
  outside that list (e.g. IBIT) shows "Sin datos históricos" forever. `_refresh_portfolio()` also
  seeds positions once before the very first cycle so holdings are present from cycle 1.
- **Trades Históricos in the cloud**: `reqExecutions` only ever returns the *current TWS session's*
  fills, not historical trades — there is no live IB API call that backfills months of history.
  Full history requires the user's own **IB Flex Web Service** (`cloud/flex.py`): a one-time Flex
  Query (Account Management → Performance & Reports → Flex Queries, "Trades" section, XML format)
  + a Flex token, both stored per-user (`users.flex_token`/`flex_query_id`) and pasted into
  Conectar TWS → "Ver historial completo de trades". When the trade list is empty, the dashboard
  shows a CTA pointing here instead of a bare "no trades" message (empty ≠ no history — it usually
  just means Flex isn't connected yet).
- **El log del bridge mentia en tres lugares (2026-11)** — ninguno movia un numero del
  dashboard, pero la consola es lo unico que se mira para saber si el sistema esta vivo:
  (1) **"Scan completo — N BUY, M SELL"** contaba sobre `results`, el buffer del lote, que se
  vacia cada 10 simbolos: con 103 acciones describia las ultimas 3, nunca los ETFs, y daba
  **0 BUY / 0 SELL fijo** en cuanto el gate horario ya tenia todo vigente. Ahora
  `count_signals(full_results, etf_full)` cuenta el ciclo completo e informa el total de activos.
  (2) **`IB Error 2100`** en amarillo cada ciclo era IB acusando NUESTRA propia
  `reqAccountUpdates(False)` (todos los call sites pasan ahora por `unsubscribe_account()`, que
  anota el momento). **No se mete en la lista de `ignored`**: el mismo 2100 llega cuando otro
  cliente API pisa la suscripcion de cuenta — p.ej. levantar `vista_web.py` local contra la
  misma TWS — y ahi la cartera deja de actualizarse en silencio. Se silencia por ventana de 5s.
  (3) **"No bars for X (timeout after 25s)"** se imprimia para cualquier lista vacia: con el
  error 200 el handler marca `hist_done` al instante y el loop sale en <1s, asi que el mensaje
  mandaba a buscar un problema de red inexistente. `no_bars_reason()` distingue contrato no
  reconocido (200), sin datos (162), respuesta vacia y timeout real.
  **El caso que lo destapo: MMC ya no existe** — Marsh & McLennan cotiza **MRSH**, asi que IB
  tiraba error 200 todos los ciclos y yfinance devolvia 0 filas (el "yfinance no sirve" anotado
  en `patterns.py` era un diagnostico equivocado). Barrido de las 218 entradas de
  `FALLBACK_STOCKS`+`FALLBACK_ETFS`: era el unico ticker muerto. Las listas de acciones del
  local y del bridge tienen que seguir siendo identicas (hay test); los ETFs difieren a
  proposito (el bridge no cubre los de cripto). Tests: §18.
  ⚠ Cambia `bridge/main.py` ⇒ **requiere reinstalar el bridge**.
- **Bridge reinstall**: `run-bridge.sh` only *launches* the already-installed `ib-bridge` CLI — it
  does not pull new code. After any `bridge/` change, the fix requires `rm -rf ~/.ib-bridge &&
  curl -sL .../install-bridge.sh | bash` (a fresh `pip install --upgrade`), not just relaunching.

## QA exhaustivo 2026-11 — "estoy operando con dinero real"
El disparador: un `float(None)` en un insumo del desglose tiraba `_score_stock`, y como
`cloud/server.py` envuelve `compute_top3` en un `try/except` que devuelve `[]`, **Top
Recomendaciones quedaba EN BLANCO con 99 análisis sanos en el cache**. No lo cazó nadie leyendo
código: lo cazó el usuario mirando la pantalla.

**La lección, y el criterio de todo lo que sigue**: una pantalla en blanco molesta pero es segura
— **lo que cuesta plata es un número equivocado que se ve bien**. El QA se ordenó por eso, no por
visibilidad.

### `tests/test_degradado.py` — el arnés que caza esta clase sola
1.689 casos, ~2s. Alimenta cada función que produce texto o números con datos incompletos
(backtest ausente/vacío/todo-None, chart sin OHLC o sin medias, figura con campos en None,
posición corta/pendiente/costo 0, patas de opción sin right ni strike, 7 estrategias) y exige dos
invariantes: **ninguna lanza** y **ninguna filtra un centinela** ("None", "nan", "undefined").
Un `"Backtest 5Y: None señales"` es una mentira con cara de dato. Si agregás un componente al
score, una línea al racional o un factor al veredicto, el arnés lo cubre solo.

### Bugs de NÚMERO EQUIVOCADO que encontró y cerró (no reintroducir)
1. **La amplitud del mercado estaba INVERTIDA en las dos etiquetas ZONA.** `_breadth_from_results`
   contaba por substring: `"SOBRECOMPRA"` contiene `"COMPRA"` (y es BAJISTA), `"SOBREVENTA"`
   contiene `"VENTA"` (y es ALCISTA). Es la TRAMPA DE SUBCADENAS documentada arriba, reintroducida.
   Se daba vuelta **justo en los extremos**: en un selloff medio universo queda en SOBREVENTA y el
   gauge marcaba pánico máximo al revés. Afectaba el chip de amplitud y `_pulse_sentiment`, local
   y cloud.
2. **Un CORTO se sumaba al Valor Total en vez de restarse.** IB manda `marketValue` negativo y
   `abs()` lo convertía en activo. Medido sobre un caso de dos posiciones: **$358k de error**.
   `valor_mercado` sigue siendo la MAGNITUD (pesos, orden, composición la quieren) y se agregó
   `valor_neto` para el total. ⚠ Cambia un número de portada.
3. **La prima de una opción salía ×100 cuando IB no mandaba precio.** El fallback hacía
   `precio_actual = costo_prom`, y `averageCost` viene POR CONTRATO mientras `marketPrice` es POR
   ACCIÓN: "Prima $14.10 / Prima hoy $1410.00". El multiplicador ahora se resuelve ANTES del
   fallback, en los dos lados.
4. **El P&L que DECIDE no puede degenerar.** `pnl_pct` se divide por el costo NETO, que en una
   estrategia a crédito tiende a cero: el collar WMT real marcaba **+142%** y disparaba la rama
   `>= 80` → "TOMAR GANANCIAS". Ahora la decisión usa `pnl_vs_risk_pct` (P&L contra el capital en
   riesgo); con pérdida NO acotada vale `None` y la rama se neutraliza, dejando decidir al balance
   fav/adv y al factor de riesgo abierto. El `pnl_pct` se sigue MOSTRANDO igual (es la convención).
   **Ojo con las unidades**: `max_loss` sale del payoff en acción-equivalente y `pnl` en dólares —
   sin el multiplicador el cociente da 100× (un spread con +$600 sobre $3.600 marcaba 1666%).
5. **El signo del stop estaba hardcodeado en `-`.** Con lectura bajista el stop va ARRIBA del
   precio: la tarjeta decía "-4.2%" sobre un nivel 4.2% más alto, con BAJISTA escrito al lado.
6. **`recObjetivo` reimplementaba el test direccional con subcadenas** (`indexOf('VENTA')`). Hoy
   no se disparaba sólo porque el gate de `_score_stock` excluye ZONA: estaba a un gate de
   distancia. Llama a `_labelIsBearish`.
7. **`premium_now` nunca se resolvía en el local**: `describe` buscaba `marketPrice` y la fila
   cruda de `updatePortfolio` guarda `precio_mercado`. Rompía "local y cloud narran idéntico".
8. **`.get(clave, 0)` NO usa el default cuando la clave existe con `None`** — y el backtest manda
   `None`, no ausencia, en 18 de sus 27 claves. De ahí salía `"Backtest 5Y: None señales"`.
   Barridas y guardadas las 20 ocurrencias sobre claves anulables.
9. **`compute_top3` aísla cada símbolo**: uno que explota se saltea y se loguea. Sin eso, el
   `try/except` del cloud convierte un fallo puntual en una sección vacía.

### Lo que se VERIFICÓ y resultó NO ser un bug
- Los `levels` en cero del fallback **no corrompen el veredicto**: `_compute_position_verdict`
  calcula su propio ATR del chart. Mismo veredicto, mismo bull/bear; lo único que se pierde es el
  párrafo de niveles de la narrativa.
- `"Score 0"` **no se muestra** en la ficha de posición (el header no lleva chip de Score) ni en
  Top Recomendaciones (un símbolo sólo entra si `_score_stock` devolvió algo).

## Invariantes de la revisión 2026-09 (no reintroducir)
Cada uno costó debugging real. **Los que son verificables viven en `tests/test_invariantes.py`** —
`./venv/bin/python -m pytest tests/ -q`, corre en ~2s. Antes eran prosa acá y por eso nadie los corría:
USO estuvo rankeando #1 con una foto del 2026-09-11 durante días. Si agregás un invariante, agregá el test.
- **El cache de análisis NO se purga solo — Top Recomendaciones recorre el CACHE, no la watchlist.**
  `/api/data` y `/api/etf-data` arman la tabla iterando la lista de símbolos escaneados, pero
  `compute_top3(cache)` itera el dict entero. Un símbolo que sale del universo (un ETF en cartera que
  `split_held` mandó al escáner de ETFs, una tenencia cerrada que dejó de mergearse en la watchlist) o
  cuyo análisis falla — el bridge hace `if result:` y **omite en silencio** los fallidos, el cloud mergea
  por símbolo y nunca desaloja — se queda con su ÚLTIMO snapshot bueno para siempre: seguía saliendo #1
  en Top Recomendaciones, sin aparecer en la tabla, con el mismo precio, la misma señal y el **mismo score
  inmóvil durante días** (caso real: USO congelado en el cierre del 2026-09-11 — $154.90, VENTA FUERTE,
  fuerza 4.3, score 55.6 — parecía hardcodeado y era una foto vieja). Dos defensas:
  (1) `compute_top3` descarta los análisis anteriores a `_stale_as_of_cutoff(cache)` (el cierre más
  reciente del cache menos `config.MAX_ANALYSIS_STALENESS_DAYS`=5; la tolerancia **no puede ser 0**: una
  pasada que cruza las 16:00 ET deja medio universo con el cierre de ayer y medio con el de hoy, y un
  corte estricto vaciaría el Top). `_analysis_as_of` deriva la fecha de `chart.ohlc[-1].time` cuando falta
  `as_of` — **el bridge no manda `as_of`**. (2) El cloud purga `analysis`/`etf_analysis` contra la lista de
  símbolos de cada ciclo (`_prune_analysis`, no purga si la lista viene vacía).
  Corolario: **Mi Cartera del cloud busca en los DOS universos** (`etf_analysis` y `analysis`) — desde
  `split_held` un ETF en cartera vive en el de ETFs, y buscar solo en `analysis` lo dejaba sin chart
  (hasta ahora lo tapaba, justamente, la entrada congelada).
- **Las 4 defensas contra la foto congelada (2026-09, "cómo prevenimos esto a futuro")**. El defecto de
  fondo no era "el cache no se purga" sino que **dos lectores del mismo estado no coincidían sobre la
  fuente de verdad**, y que el sistema **nunca dijo que el número era viejo** — lo cazó el usuario a ojo
  después de días. Cada defensa se mide por si habría mostrado la staleness el día 1:
  1. **`universe_items(cache, universe)` es la fuente de verdad ÚNICA** sobre qué símbolos están
     vigentes: la tabla del escáner y `compute_top3` iteran lo mismo (local pasa `stock_list`/`etf_list`,
     cloud `store["stocks"]`/`["etf_stocks"]`). Mientras coincidan nadie nota nada; en cuanto divergen,
     una de las dos muestra fantasmas. Devuelve `(sym, data, stale_as_of)`: `data=None` si la foto está
     vencida y `stale_as_of` con SU fecha, para poder decirlo en vez de callarlo. Salta los símbolos del
     universo que aún no están en el cache (si no, el header de la tabla aparece sobre el spinner).
  2. **Decir la fecha, no solo filtrarla.** Descartar en silencio tapa el caso de hoy pero deja invisible
     la próxima foto congelada que caiga DENTRO de la tolerancia de 5 días. Cada recomendación viaja con
     `as_of` y el JS (`_asOfBadge`) pinta un badge ámbar cuando difiere de `signals_as_of` del lote (más
     un ⚠ en el chip colapsado); la fila "sin datos" dice "Último análisis: cierre del &lt;fecha&gt;".
     El mapa `stale` viaja aparte de `results` A PROPÓSITO: `results[sym]` debe seguir siendo fila-o-null
     o el `if(!r)` del render cae en la rama equivocada y explota.
  3. **El bridge distingue "falló" de "salió del universo".** El viejo `if result:` las mezclaba y el
     server no podía saber cuál era: en los dos casos se quedaba con el último análisis bueno. Ahora cada
     `analysis_batch`/`etf_analysis_batch` lleva `failed: [syms]`; `_record_failures` los registra en
     `store["failed"]` y los loguea. **No se borra su análisis**: un tropiezo puntual de IB no debe dejar
     la fila en blanco — el filtro por antigüedad lo saca solo cuando su fecha se atrasa. ⚠ Esto es un
     cambio en `bridge/` ⇒ **requiere reinstalar el bridge** (`rm -rf ~/.ib-bridge && curl -sL .../install-bridge.sh | bash`);
     hasta entonces el server sigue funcionando, solo que sin el campo `failed`.
  4. **`audit_universe(cache, universe, label)` evalúa los invariantes en runtime** y loguea `[AUDIT:...]`
     cuando se violan (huérfanos en el cache, análisis anteriores al cierre de referencia). Se llama en
     los 4 endpoints de scanner y se expone en `/api/debug` como `invariant_violations`/`invariants_ok`
     + `failed_last_cycle`. El `/api/debug` viejo mostraba `len(stocks)` y `len(analysis)` por separado,
     que es justo el dato que NO delata un huérfano: los dos números se ven sanos.
- **Unidades de Options Lab**: `payoff_points[].pnl`, `max_profit`, `max_loss`, `capital_required` y
  `expected_value` van TODOS **por posición** (×100). `_compute_payoff` calcula por acción y `_per_position()`
  convierte al exportar — mezclarlas hacía que el gráfico dibujara la curva por acción bajo etiquetas por
  posición ("Max +$305" sobre una curva cuyo máximo es 3.05). Chequeo: `max(payoff_points.pnl) == max_profit`.
- **Covered Call y Protective Put llevan la pata de 100 acciones** (`covered=True`): sin ella la covered call
  mostraba pérdida ilimitada AL ALZA y la protective put (bullish) rendía su máximo si el subyacente colapsaba.
- **Trades Históricos**: Σ`pnl` de los trades construidos == Σ`realized_pnl` de `trades_imported.json` (exacto).
  Un cierre PARCIAL además emite la posición remanente en `open_positions` (si no, "faltan trades").
  `_is_option_symbol` debe coincidir con `_parse_option_symbol`: un fill que pase el primero y falle el segundo
  tumbaba el endpoint entero.
- **reqIds on-demand**: `/api/bars` y el deep analysis de cartera usan `next_ondemand_req_id()` (contador bajo
  lock, 11000-12999) y `portfolio.fetch_chart_data` su propio contador — NO `hash(symbol) % rango`: los rangos
  viejos se solapaban y una colisión servía las barras de otro símbolo sin error visible. La lectura de
  `historical_data[req_id]` va DENTRO del lock.
- **Circuit breakers por consumidor**: `_IB_HIST_FAILS` (loop acciones), `_IB_HIST_FAILS_ETF` (loop ETFs) y
  `_IB_HIST_FAILS_UI` (endpoints on-demand). Compartirlos cortaba un loop a mitad de pasada y mezclaba barras
  de IB y de yfinance dentro del mismo ciclo.
- **`fetch_historical` exige `hist_done`**: con datos parciales (timeout mientras IB streamea) devolvía las
  barras MÁS VIEJAS y publicaba una señal de hace meses como si fuera de hoy.
- **`/api/data` y `/api/etf-data` toman el lock SOLO para el snapshot**; `compute_top3` (que dispara requests
  HTTP de fundamentals) y la serialización van fuera, o el loop de análisis queda frenado decenas de segundos.
- **Inyección del cloud**: los 5 splices de `_inject_cloud_setup_tab` pasan por `_replace_once`, que lanza si el
  ancla no aparece exactamente una vez. Un ancla obsoleta era un `.replace()` no-op SILENCIOSO (ya pasó: el
  commit del Pulso movió una línea de `switchTab` y el tab "Conectar TWS" dejó de inicializarse).
- **`enrichment.py` traduce el símbolo a yfinance** (`_yf_symbol`: "BRK B" → "BRK-B") pero indexa por el de IB.
- **ddof**: las Bollinger del Koncorde usan `std(ddof=0)` (el `stdev()` de Pine es poblacional) y el beta de
  enrichment `np.var(ddof=1)` (para igualar el denominador de `np.cov`).
- **`patterns.detect(apply_policy=False)`** es el modo CRUDO que usa `validate_history`: medir el edge sobre el
  resultado ya filtrado por la política es circular y congela los edges para siempre.

## Reference
- Original Pine Script: `MACD+RSI+KONCORDE YAMIL.txt`
