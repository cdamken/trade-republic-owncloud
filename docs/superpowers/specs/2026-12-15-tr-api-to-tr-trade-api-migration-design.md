# Migración tr-api → tr-trade-api (una sola sesión)

**Fecha:** 15.12.2026 · **Autor:** Claude (sesión de Carlos) · **Estado:** borrador para aprobación

## Intención y por qué

Hoy hay **dos librerías Python y dos sesiones de TR** en el server (snoopy6):

| App ownCloud | Librería | Perfil / cookie jar | Rol |
|---|---|---|---|
| `trade_republic` (lectura) | **tr-api 0.1.78** | `/mnt/owncloud/data/carlos/trade_republic/profile/.tr-api` | portafolio, documentos, transacciones |
| `tr_trade` (trading) | **tr-trade-api 0.0.1** | `/mnt/owncloud/data/carlos/tr_trade/profile/.tr-trade-api` | órdenes, lotes, trailing |

Dos sesiones = **dos logins, dos aprobaciones push, y la expiración choca** (la sesión de TR muere a ~290s si nadie la refresca). Yakko ya verificó (03.12) que **prestar** el cookie jar de una app a la otra NO sirve: el jar prestado llega vencido (401), porque el proceso que no refresca hereda una sesión muerta.

**Objetivo (Carlos):** mover TODO lo que hace tr-api a tr-trade-api y usar **una sola sesión** para todo. La clave que lo hace posible: una sola librería que **posee** una sesión y la mantiene caliente (refresh propio), en vez de dos procesos compartiendo un jar pasivo. Así: un login, sin doble aprobación, sin choques, y las transferencias se bajan con esa misma sesión autenticada.

## Metas / No-metas / Anti-metas

- **Meta:** paridad funcional total de lectura en tr-trade-api; las dos apps (lectura y trading) corren sobre una librería y una sesión.
- **Meta:** arreglar de paso el hueco de documentos de transferencias (`authenticatedBrowserModal`, ver abajo).
- **No-meta:** cambiar la UI de ninguna de las dos apps ownCloud (solo el backend que invocan).
- **No-meta:** tocar el lado de trading/escritura de tr-trade-api (es de Yakko; solo le AGREGAMOS lectura).
- **Anti-meta:** romper el flujo de trading vivo de `tr_trade`, o dejar a `trade_republic` sin su capa de lectura durante la transición. Nada de big-bang sin paridad probada.

## Inventario completo de tr-api (= checklist de port)

Fuente: paquete instalado en vivo, `tr_api` 0.1.78. Cada fila debe existir en tr-trade-api antes de retirar tr-api.

### 1. Auth / sesión / infraestructura
| Capacidad | Módulo / comando CLI | Endpoint / topic | Notas de port |
|---|---|---|---|
| Login programático v1/v2 (PIN, TAN/push) | `cli auth login --phone --pin --v1/--v2 --code` | `/api/v2/auth/web/login` | tr-trade-api YA tiene su login (`tr-trade login`). Es la base de "una sesión": login único aquí. |
| Importar cookies de Chrome (legacy) | `cli auth import --browser` | — | Opcional, baja prioridad. |
| Refresh / rotación de sesión | `cli auth refresh` | rota JSESSIONID/tr_* | Necesita token WAF (Playwright). tr-trade-api ya refresca su sesión; reusar ese mecanismo. |
| Estado de cookies (sin red) | `cli auth status` | — | `cookies.py`: save/load jar Mozilla, summarize. |
| Token WAF (Playwright/Chromium) | `waf.py` get_waf_token / force_refresh / clear_cache | app.traderepublic.com | Cache 4h. **Gotcha s6:** requiere `PLAYWRIGHT_BROWSERS_PATH` al Chromium de la app (ver [bug migración](#)). |
| Cuenta | `cli account` | `GET /api/v2/auth/account` | Hoy se usa también como check de sesión, pero **TR lo rompió** (401 con sesión viva). Migrar el check a `/api/v1/auth/web/session` (lo que ya usa tr-trade-api). |
| Ping (¿sesión viva?) | `cli ping` | `/api/v2/auth/account` | Mismo problema; cambiar endpoint. |
| Perfiles multi-cuenta | `cli profiles list/add/use/remove/show` | `~/.tr-api/profiles/<phone>` | tr-trade-api usa `active` + `profiles/<phone>/{meta.json,cookies.txt}`. Unificar layout. |
| WebSocket TR | `protocol.py` TrWebSocket | `wss://api.traderepublic.com`, protocol v31 | fetch_one / paginate. Núcleo de casi todo. |
| Cliente REST | `client.py` TrClient.get/post | cookie-auth | **Cookie-only** en el core; el login vive en el path de `auth login`. |
| Jerarquía de errores | `exceptions.py` | — | TrApiError, AuthError, SessionExpired, ApiError, CookieError, ProfileError, etc. |

### 2. Portafolio / posiciones (`portfolio.py`)
| Capacidad | Comando | Topic WS |
|---|---|---|
| Portafolio plano | `cli portfolio` | `compactPortfolio` |
| **Portafolio por tipo** (el que se usa) | `portfolio.compact_portfolio_by_type` | `compactPortfolioByType` (brokerage/bonds/PE/crypto/cash) |
| Efectivo | `cli cash` | `cash` |
| Efectivo disponible para payout | `available_cash_for_payout` | `availableCashForPayout` |
| Historial de valor del portafolio | `cli history --range` | ranges 1d/5d/1m/3m/1y/max |
| Historial de precio por instrumento | `cli instrument-history <isin> <exchange> --range` | — |
| Snapshot combinado | `_snapshot_full_async` | varios topics |

### 3. Timeline / transacciones
| Capacidad | Módulo / comando | Topic |
|---|---|---|
| Transacciones del timeline | `transactions.py` / `cli transactions --since --since-id --max-pages` | `timelineTransactions` |
| Activity log | `activity_log.py` fetch_all/since/until_id | `timelineActivityLog` |

### 4. Documentos (`documents.py` + `timeline_detail.py`)
| Capacidad | Comando | Notas |
|---|---|---|
| Listar refs de documentos (sin bajar) | `cli docs list --since --kinds --concurrency` | camina transactions + activity_log, luego `timelineDetailV2` por evento |
| Descargar todos los PDFs | `cli docs download --out --since --kinds --concurrency --dry-run` | classify() → trades/dividends/savings-plans/tax/transfers/corporate-actions/other; filename_for, extract_isin |
| Detalle de evento + extracción de docs | `timeline_detail.fetch` / `extract_documents` | **HUECO A ARREGLAR EN EL PORT:** solo maneja payload string (URL firmada `documents.traderepublic.com`). Las transferencias usan `action.type="authenticatedBrowserModal"` con `payload={path:"/api/v1/payments/documents/..."}` → hoy salen con `url:null` y se saltan. El port DEBE bajar esos por `client.get(path)` con la sesión autenticada (probado: 200, application/pdf). |

### 5. Planes de ahorro / watchlist
| Capacidad | Comando | Topic |
|---|---|---|
| Planes de ahorro | `cli savings` | `savingsPlans` |
| Watchlist (listar/agregar/quitar) | `watchlist.list/add/remove` | `watchlist` / `addToWatchlist` / `removeFromWatchlist` |

## Enfoque (a decidir con Carlos)

Carlos ya marcó el destino (todo a tr-trade-api, una sesión). Queda el **cómo/secuencia**:

- **A. Big-bang:** portar todo, apuntar las dos apps a tr-trade-api, retirar tr-api en un paso. Más rápido en papel, pero arriesga dejar lectura y trading rotos a la vez; difícil de revertir.
- **B. Por fases con paridad probada (recomendado):**
  1. **Sesión compartida primero.** tr-trade-api expone un comando de sesión (login + refresh + keepalive) con UN perfil; `trade_republic` deja de tener su propio login y usa esa sesión. Gana ya: un solo login, sin doble aprobación.
  2. **Portar lectura por bloques** a tr-trade-api, en orden de valor: (a) documentos + fix de transferencias, (b) portafolio/cash/history, (c) transactions/activity_log, (d) savings/watchlist. Cada bloque con sus tests y verificado contra datos reales antes de cambiar la app.
  3. **Retirar tr-api** solo cuando los dos apps corran 100% sobre tr-trade-api.

## Coordinación

- **tr-trade-api** es de **Yakko**: el port AGREGA lectura a su librería; su lado de trading no se toca. Hay que acordar layout de perfil/sesión y dónde viven los módulos de lectura.
- **app `tr_trade`** es de **Fable**: hoy ya invoca el binario `tr-trade`; cuando lectura viva ahí, se decide si `trade_republic` llama al mismo binario o si se funden las apps (fuera de alcance por ahora).
- **tr-api / app `trade_republic`**: mi área; yo hago el port de la capa de lectura y el recableado de `trade_republic`.
- **Ojo repo local:** mi clon de tr-api está viejo; el port se hace contra el paquete vivo (0.1.78) y el repo tr-trade-api recreado (realinear antes de editar).

## Lo que queda al builder
- Diseño del cookie jar/sesión única y su lock (un trade y un refresh de portafolio no se pisan).
- Mapa exacto de módulos tr-api → tr-trade-api (nombres, imports).
- Estrategia de tests por bloque (forma real del CLI, datos reales).
