# 📁 Trade Republic Docs

Archivo local de todos los PDFs y eventos de tu cuenta de Trade Republic, organizados por categoría y mantenidos vía descarga **incremental** (solo lo nuevo).

---

## 🎯 Qué es esto

Trade Republic genera PDFs por cada acción relevante: ejecuciones, dividendos, intereses, ajustes fiscales, juntas generales, savings plans, etc. Tu cuenta acumula **15,000+ eventos** (PDFs + notificaciones) desde la apertura.

Este folder es el **archivo histórico completo** de esa documentación, descargada vía [`pytr dl_docs`](https://github.com/pytr-org/pytr) y organizada por tipo. Sirve para:

- **Auditoría fiscal** — todos los Steuerabrechnung (cierres fiscales), Kosteninformation (costes), Vorabpauschale (tributación anticipada de ETFs).
- **Análisis profundo** — el archivo `all_events.json` (~130 MB) contiene cada evento del timeline en formato JSON.
- **Backup independiente** — si TR pierde tu historial o tu cuenta, tienes copia local.

---

## 🚀 Quick Start

```bash
cd /Users/carlos/damkencloud/Claude/Trade-Republic-Docs

# Smart update — descarga lo nuevo desde la última corrida
./update_docs.sh

# Ver estado actual (cuántos PDFs, último update)
./update_docs.sh status
```

Solo dos comandos para uso normal. El script recuerda la fecha de la última descarga exitosa y le dice a pytr exactamente cuántos días escanear (con un buffer de 7 días de seguridad).

---

## 🔄 Cómo funciona la descarga incremental

`pytr` mantiene un manifest llamado **`pytr_history`** — un archivo de texto con todas las URLs de S3 ya descargadas. Tu archivo actual contiene **15,918 URLs**.

```
pytr_history (ejemplo de contenido):
  https://traderepublic-postbox-platform-production.s3...timeline/postbox/2025/3/28/.../pb1743165189987.pdf
  https://traderepublic-postbox-platform-production.s3...timeline/postbox/2025/6/2/.../pb1748868353329.pdf
  ... (15,918 líneas)
```

**Algoritmo de pytr en cada ejecución:**

```
1. Conecta al WebSocket de TR.
2. Lee el timeline (lista de eventos del rango --last_days).
3. Para cada evento, obtiene la URL del PDF asociado (si tiene).
4. Si la URL está en pytr_history → SKIP (ya descargado).
5. Si no está → descarga el PDF + agrega URL a pytr_history.
6. Regenera all_events.json y account_transactions.csv.
```

> 💡 Por eso `update_docs.sh quick` toma **segundos** en lugar de horas: solo escanea 30 días del timeline, y casi todas las URLs encontradas ya están en `pytr_history`.

---

## 🛠️ Comandos

| Comando | Qué hace | Cuándo usarlo |
| :--- | :--- | :--- |
| `./update_docs.sh` | **Smart update.** Lee `last_update.date`, calcula días transcurridos + buffer de 7, ejecuta pytr. Si es la primera vez o han pasado >365 días, hace fallback automático a `full`. Al terminar exitosamente: guarda la fecha y limpia archivos auxiliares (.DS_Store, *.tmp). | Siempre, sin pensarlo. |
| `./update_docs.sh full` | Re-scan **completo** explícito del historial (`--last_days 0`). Pide confirmación. | Si sospechas docs faltantes o quieres forzar verificación total. |
| `./update_docs.sh status` | Reporta inventario por categoría, última fecha de update, total size. | Para auditar sin tocar nada. |

### Cómo funciona el "smart update"

```
1. ¿Existe last_update.date?
     • NO → primer uso → fallback automático a `full` (escanea TODO el timeline)
     • SÍ → continúa al paso 2

2. Calcula:  days_since = today − last_update_date
   Si days_since > 365 → fallback automático a `full`
   Si no → days_to_scan = days_since + 7 (buffer)

3. Ejecuta:  pytr dl_docs --last_days <days_to_scan>

4. Si la corrida tiene éxito:
     • Sobrescribe last_update.date con HOY.
     • Limpia archivos auxiliares (.DS_Store, *.tmp, *.partial). Los PDFs,
       pytr_history, last_update.date y last_update.log se conservan.

5. Si falla → todo se conserva intacto para diagnóstico.
```

**Por qué el buffer de 7 días:** si TR publica un PDF retrasado (a veces tardan 2-3 días para Steuerabrechnung o Kapitalmaßnahmen), un escaneo exacto desde la última fecha podría perdérselo. El buffer asegura cobertura.

**Por qué fallback automático a `full`** en primer uso o gap >365 días: en esos casos el archivo `pytr_history` te protege igualmente de re-descargas, pero queremos asegurar cobertura **completa**. Pytr leerá todo el timeline y solo bajará lo que falte (rápido si ya tienes pytr_history).

---

## 📂 Estructura del folder

La **raíz** solo contiene archivos del proyecto. Toda la data descargada vive en el subfolder `DATA/`.

```
Trade-Republic-Docs/
├── README.md                       ← este archivo
├── update_docs.sh                  ← orquestador (smart update / full / status)
├── .gitignore                      ← excluye DATA/ y logs del control de versiones
│
└── DATA/                           ← TODO lo descargado y de estado vive aquí
    ├── pytr_history                    ← ⭐ Manifest de URLs ya descargadas (NO BORRAR)
    ├── all_events.json                 ← Volcado completo del timeline (~130 MB)
    ├── account_transactions.csv        ← Transacciones en CSV (export pytr)
    ├── last_update.date                ← Fecha del último update exitoso (YYYY-MM-DD)
    ├── last_update.log                 ← Log del último run (tee del output)
    │
    ├── Abrechnung/                     ← Liquidaciones (Sparplan, custom orders)
    ├── Abrechnung Einzahlung/          ← Confirmación de depósitos
    ├── Auftragsbestätigung/            ← Confirmación de orden (preventa)
    ├── Auszahlung von Cryptowährungen/ ← Retiros de crypto
    ├── Bestätigung eines Ausführungsfehlers/ ← Confirmación de errores de ejecución
    ├── Dividend receipt/               ← Recibos de dividendos
    ├── Dividende Wahlweise/            ← Dividendo opcional (cash o stock)
    ├── Dokumente/                      ← Documentos generales
    ├── Eignungsprüfung/                ← Test de idoneidad MiFID
    ├── Execution Notice/               ← Notas de ejecución
    ├── General meeting/                ← Convocatorias de juntas
    ├── Geschenkgutschein/              ← Vales/regalos
    ├── Geschäftsbedingungen/           ← Términos y condiciones (cambios)
    ├── Hauptversammlung/               ← Juntas generales (alemán)
    ├── Information/                    ← Avisos informativos
    ├── Intermediate securities distribution/ ← Distribuciones intermedias
    ├── Kapitalmaßnahmen/               ← Acciones corporativas (splits, mergers)
    ├── Kosteninformation/              ← Información de costes (MiFID II)
    ├── Misc/                           ← Misceláneos
    ├── Preliminary lump sum/           ← Vorabpauschale (tributación anticipada ETFs)
    ├── Sparplan/                       ← Ejecuciones de plan de ahorro
    ├── Steuerabrechnung/               ← Liquidaciones fiscales anuales
    ├── Trades/                         ← Operaciones de compra/venta
    ├── Vorteil/                        ← Programa de referidos / bonos
    └── Wertpapierabrechnung/           ← Liquidaciones de valores
```

Esta separación mantiene la misma convención que `Trade-Republic-Dashboard/`, donde `DATA/` también contiene todos los archivos generados/descargados.

---

## 📊 Inventario actual

Al momento del setup (mayo 2026):
- **3,110 PDFs** físicos en disco
- **15,918 URLs** en `pytr_history` (la mayoría son eventos sin PDF — transferencias internas, notificaciones, etc.)
- **402 MB** total (PDFs + all_events.json + auxiliary)

Categorías con más volumen:
- `Misc/` — 1,505 docs
- `Trades/` — 749 docs
- `Kosteninformation/` — 250 docs
- `Sparplan/` — 139 docs
- `Information/` — 105 docs
- `Dividende Wahlweise/` — 97 docs

---

## 🔀 Separación con el Dashboard

Los dos folders están **deliberadamente desacoplados**. Cada uno descarga sus propios datos desde TR y no comparte archivos con el otro:

- **`Trade-Republic-Docs/`** (este folder) — archiva **PDFs legales**. Pesado (~400 MB+). Se actualiza poco (semanal/mensual). Útil para auditoría fiscal y backup.
- **`Trade-Republic-Dashboard/`** — solo el **snapshot del portafolio + analytics ligeros**. Pesado <2 MB. Se actualiza diario o cuando quieras checar precios.

Cada folder corre `pytr` por separado. Si los pones en computadoras distintas, ambos funcionan sin saber del otro.

### Flujo recomendado

| Frecuencia | Comando | Propósito |
| :--- | :--- | :--- |
| **Para ver precios** | `cd ../Trade-Republic-Dashboard && ./dashboard.sh start` | Server local, abre el dashboard |
| **Refresh precios + analytics** | `cd ../Trade-Republic-Dashboard && ./update_dashboard.sh` | Descarga portfolio + CSV de transacciones (ligero) |
| **Cuando lo recuerdes** | `./update_docs.sh` | Smart update: descarga solo los PDFs nuevos desde la última fecha |
| **Después de cierre fiscal** | `./update_docs.sh` | Mismo comando — el script ya sabe cuánto escanear |

> Si solo usas el Dashboard, **nunca tienes que ejecutar este script**. Y al revés: si solo te interesan los PDFs legales, no necesitas el Dashboard.

---

## ⚙️ Setup inicial

Si pytr no está instalado, sigue el [README del Dashboard](../Trade-Republic-Dashboard/README.md#-setup-inicial-one-time).

Una vez que tienes pytr funcionando y has hecho login (`pytr login --store_credentials`):

```bash
cd /Users/carlos/damkencloud/Claude/Trade-Republic-Docs
./update_docs.sh status       # ver lo que tienes
./update_docs.sh              # primera ejecución (default: últimos 30 días)
```

> Si nunca antes ejecutaste `pytr dl_docs`, la primera corrida con `full` puede tardar **horas** descargando 3,000+ PDFs. Después solo será incremental y rápida.

---

## 🛡️ Privacidad y backup

- **Tu cuenta TR es la fuente.** Si TR la cierra, este folder es tu única copia.
- **Considera incluirlo en tu backup** (Time Machine, Arq, rclone, etc.).
- **No subir a Git público** — contiene datos fiscales personales y nombres reales.
- **`pytr_history` NO contiene contenido sensible** (solo URLs S3 firmadas, ya expiraron las firmas). Es seguro hacer commit *si* el resto del folder está en `.gitignore`.

---

## 🐛 Troubleshooting

| Síntoma | Solución |
| :--- | :--- |
| `update_docs.sh` no descarga nada nuevo | Normal si no hubo eventos nuevos en TR desde la última corrida |
| El log muestra "Skipping (already in pytr_history)" para todo | ✅ Bien, el incremental está funcionando |
| Error de autenticación | Pytr re-pedirá MFA automáticamente; ingresa el código del banner que aparece |
| Necesito un PDF que no veo en el folder | Borra `last_update.date` y vuelve a correr (escanea desde 30 días); si no aparece, `./update_docs.sh full` |
| `pytr_history` se corrompió o lo borré | `./update_docs.sh full` (re-genera todo, tarda) |
| Archivos `.icloud` en lugar de PDFs | iCloud Drive evictó los PDFs. Considera mover el folder fuera de iCloud o deshabilitar la optimización. |

---

## 📐 Notas técnicas

- `pytr_history` es de **append-only** por diseño. Cada URL que pytr verifica se agrega al final si no estaba. Borrar el archivo provoca re-descarga completa.
- `all_events.json` se regenera **completo** cada corrida (no es incremental). Esto es porque pytr considera más fiable reconstruirlo que parcharlo.
- Los nombres de carpetas están en alemán/inglés según cómo TR los expone en el timeline. El flag `--lang en` no traduce subfolders, solo el contenido interno donde aplique.
- Workers paralelos por default = 8. Para conexiones lentas, reduce con `--workers 2`.
- `--scan-for-duplicates` está deshabilitado (slow); el `pytr_history` ya previene duplicados.

---

## 🗂️ Folders relacionados

- **`/Users/carlos/damkencloud/Claude/Trade-Republic-Dashboard/`** — Dashboard web local (precios en vivo, analytics, tablas)
- **`/Users/carlos/damkencloud/Investments/Trade-Republic/`** — Documentos estratégicos (Portfolio_Actual.md, Plan_de_Cambios.md, Recomendaciones.md, Metodologias.md)

---

*Versión 1.0 — folder creado el 18 de mayo de 2026 desde `Investments/Trade-Republic/DOCS/`.*
