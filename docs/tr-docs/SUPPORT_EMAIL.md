# Email a Trade Republic Support — borrador

**Destinatario:** service@traderepublic.com
**Asunto sugerido (DE):** API-Daten unvollständig — fehlende ISINs und Felder bei Anleihe-Events
**Asunto sugerido (EN):** API data incomplete — missing ISINs and fields on bond events

---

## Versión en español (para tu referencia)

Hola equipo de soporte,

Soy cliente (Depot XXXXXXXXXX) y uso la API/WebSocket de Trade Republic (vía la
librería `tr-api`, basada en el patrón `pytr`) para llevar un dashboard personal
de mi portafolio.

Al comparar los **PDFs oficiales** que ustedes generan con los **datos crudos**
que devuelven los topics `timelineTransactions` y `timelineActivityLog` del
WebSocket, he encontrado **inconsistencias en el payload** que hacen difícil
reconciliar pagos. Quería reportarlas:

### 1. Eventos completamente ausentes en el WebSocket

El 17.02.2026 a las 13:06 recibí una **Zinszahlung** del bono US Treasury
**US912810SQ22 (Aug. 2040)** por €17.18. El PDF correspondiente está disponible
en mis Documentos (`Dokumente - Aug. 2040 - Zinszahlung`), pero el evento NO
aparece en ningún topic del timeline cuando lo descargo via WebSocket. ¿Es un
bug del backend o estoy filtrando algo mal?

### 2. ISIN ausente en eventos `SSP_CORPORATE_ACTION_CASH`

Cuatro eventos de Feb. 2025 (Endgültige Fälligkeit + Zinszahlung de las anleihen
XS0213101073 y DE000A14J587) vienen con el campo ISIN **vacío** o con el
placeholder genérico `DE0007500001` (DAX index). El ISIN real del bono **solo
aparece en el PDF**, no en el payload del evento. Esto rompe cualquier
herramienta que intente categorizar por instrumento.

**Ejemplos concretos:**

| Fecha | Evento | ISIN en evento | ISIN real (PDF) | Monto |
|---|---|---|---|---|
| 2025-02-24 15:13 | Zinszahlung | (vacío) | XS0213101073 | €19.28 |
| 2025-02-24 15:25 | Endgültige Fälligkeit | (vacío) | XS0213101073 | €476.19 |
| 2025-02-25 16:11 | Zinszahlung | `DE0007500001` | DE000A14J587 | €9.02 |
| 2025-02-25 16:16 | Endgültige Fälligkeit | `DE0007500001` | DE000A14J587 | €489.42 |

### 3. Note/Title genérico — falta el nombre del instrumento

El campo `title` en los eventos del WebSocket dice solamente `"Feb. 2025"` (o
similar) para los pagos de bonos, en vez del nombre del emisor o el descriptor
del instrumento. El descriptor sí aparece en el PDF (ej. "Anleihe Feb. 2025
XS0213101073"). ¿Podrían exponer ese nombre en el payload del evento?

### 4. Falta el desglose de impuestos en el payload

El PDF de Zinszahlung muestra claramente:
- Bruto (Zwischensumme)
- Kapitalertragsteuer
- Solidaritätszuschlag
- Neto

Pero el evento del WebSocket solo trae el monto **neto**. Para llevar contabilidad
fiscal exacta (Steuerbescheinigung) necesito el bruto y las retenciones. ¿Es
posible exponer esos campos?

### 5. Discriminación entre tipos de corporate action

Múltiples conceptos distintos comparten el mismo `eventType`
`SSP_CORPORATE_ACTION_CASH`:
- Dividendo de acción (Bardividende)
- Cupón de bono (Zinszahlung)
- Vencimiento de bono / devolución del principal (Endgültige Fälligkeit)

Sin un `eventSubType` o `documentType` discriminatorio, una herramienta external
no puede categorizarlos correctamente (un Vencimiento NO es income, es retorno
de capital). ¿Podrían añadir un sub-type o exponer el `documentType` en el
payload?

---

Entiendo que la API/WebSocket no es un producto oficial expuesto a clientes
finales, pero ya hay varias herramientas comunitarias maduras (pytr, tr-api,
varios dashboards open-source) que dependen de estos topics. Cualquier mejora
en la consistencia de los campos beneficia a un grupo creciente de usuarios
power que prefieren mantener su propia contabilidad.

Gracias por considerarlo. Quedo atento.

Saludos cordiales,
Carlos Damken
Depot XXXXXXXXXX

---

## English version (recommended to send)

Hello support team,

I am a customer (Depot XXXXXXXXXX) and use the Trade Republic API/WebSocket
(via the community `tr-api` library, based on the `pytr` pattern) to maintain
a personal portfolio dashboard.

Comparing the **official PDF documents** you generate with the **raw data**
returned by the `timelineTransactions` and `timelineActivityLog` WebSocket
topics, I have found several **payload inconsistencies** that make it difficult
to reconcile payments. I'd like to report them:

### 1. Events completely missing from the WebSocket

On 17.02.2026 at 13:06 I received a **Zinszahlung** for the US Treasury bond
**US912810SQ22 (Aug. 2040)** for €17.18. The corresponding PDF is available
in my Documents (`Dokumente - Aug. 2040 - Zinszahlung`), but the event does
NOT appear in any timeline topic when I fetch via WebSocket. Is this a backend
bug or am I filtering something incorrectly?

### 2. Missing ISIN on `SSP_CORPORATE_ACTION_CASH` events

Four events from Feb. 2025 (final maturity + interest payment of bonds
XS0213101073 and DE000A14J587) come with the ISIN field **empty** or with the
generic placeholder `DE0007500001` (DAX index). The real bond ISIN **only
appears in the PDF**, not in the event payload. This breaks any tool that tries
to categorize by instrument.

**Concrete examples:**

| Date | Event | ISIN in event | Real ISIN (PDF) | Amount |
|---|---|---|---|---|
| 2025-02-24 15:13 | Zinszahlung | (empty) | XS0213101073 | €19.28 |
| 2025-02-24 15:25 | Endgültige Fälligkeit | (empty) | XS0213101073 | €476.19 |
| 2025-02-25 16:11 | Zinszahlung | `DE0007500001` | DE000A14J587 | €9.02 |
| 2025-02-25 16:16 | Endgültige Fälligkeit | `DE0007500001` | DE000A14J587 | €489.42 |

### 3. Generic Note/Title — instrument name missing

The `title` field on bond payment events reads only `"Feb. 2025"` (or similar)
rather than the issuer name or instrument descriptor. The descriptor IS in the
PDF (e.g. "Anleihe Feb. 2025 XS0213101073"). Could you expose that name in the
event payload?

### 4. Missing tax breakdown in the payload

The Zinszahlung PDF clearly shows:
- Gross amount (Zwischensumme)
- Capital gains tax (Kapitalertragsteuer)
- Solidarity surcharge (Solidaritätszuschlag)
- Net amount

But the WebSocket event only carries the **net** amount. For accurate tax
accounting (Steuerbescheinigung reconciliation) I need the gross and withholding
fields. Could those be exposed?

### 5. No discrimination between corporate action types

Multiple distinct concepts share the same `eventType`
`SSP_CORPORATE_ACTION_CASH`:
- Stock cash dividend (Bardividende)
- Bond coupon (Zinszahlung)
- Bond final maturity / principal return (Endgültige Fälligkeit)

Without an `eventSubType` or `documentType` discriminator, external tools
cannot categorize these correctly (a maturity is NOT income — it's a return of
capital). Could you add a sub-type field or expose `documentType` in the
payload?

---

I understand the API/WebSocket isn't an officially supported customer-facing
product, but several mature community tools (pytr, tr-api, multiple
open-source dashboards) already rely on these topics. Any improvement in
field consistency benefits a growing group of power users who maintain their
own accounting.

Thank you for considering this. Looking forward to your reply.

Best regards,
Carlos Damken
Depot XXXXXXXXXX

---

## Notas para el envío

1. **Recomendado**: envía la versión en inglés — el equipo backend de TR es
   internacional y va a llegar más rápido a la persona adecuada.
2. **Adjunta capturas o PDFs** de uno de los Zinszahlung events como prueba
   (ej. `2026-02-17 13:06 Dokumente - Aug. 2040 - Zinszahlung.pdf`).
3. Si TR responde con un ticket ID, agrégalo a este archivo para tracking.
4. La sección #1 (eventos completamente ausentes) es la más urgente —
   es un bug claro del backend, los demás son requests de feature.

## Respuesta esperada (realista)

- **Best case**: tu reporte llega a alguien técnico, lo escalan a backend, y
  arreglan los campos en 1-3 meses. Tu ticket queda en su tracker.
- **Most likely**: te responden "no soporta uso programático de la API, use la
  app móvil oficial". Útil tener el ticket aunque sea para escalar después.
- **Worst case**: no responden. No pasa nada, el fix de nuestro lado ya
  cubre el ~95% de los casos.

Mientras esperas, el código local + ownCloud queda preparado para capturar
los eventos completos (incluso los de eventType desconocido) — así si TR
arregla algo, lo recogemos automático en el siguiente Update.
