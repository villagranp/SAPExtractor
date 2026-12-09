# Architecture Decision Records (ADR)

Cada decisión técnica relevante se documenta en un archivo `NNNN-titulo.md` con: contexto, decisión, alternativas y consecuencias. Un ADR aceptado no se edita: si cambia la decisión, se crea uno nuevo que lo **reemplaza**.

| ADR | Título | Estado |
|---|---|---|
| [0001](0001-monolito-modular-fastapi-react.md) | Monolito modular Python/FastAPI + SPA React | Aceptado |
| [0002](0002-extraccion-sap-odp-odata.md) | Extracción SAP vía ODP/OData (spike) | **Propuesto — pendiente del spike en SAP real** |
| [0003](0003-postgresql-metadatos-y-cola.md) | PostgreSQL como base de metadatos y cola de trabajos | Aceptado (pendiente D3) |
| [0004](0004-sesiones-servidor-bff.md) | Sesiones de servidor con cookie httpOnly (BFF) | Aceptado |
| [0005](0005-cifrado-envelope-secretos.md) | Cifrado *envelope* de secretos | Aceptado |
| [0006](0006-contratos-del-motor.md) | Contratos del motor: esquema, lote, spool, run y puertos | **Propuesto — revisión de ambos desarrolladores** |
| [0007](0007-estilo-visual-tactil.md) | Estilo visual «táctil» propio (It1b) | Aceptado |
| [0008](0008-carga-inicial-por-tramos.md) | Carga inicial por tramos | **Propuesto — pendiente de H9 y H19–H22 en QAS** |
