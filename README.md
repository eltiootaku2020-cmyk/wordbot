# Proyectos de bots de SpicyChat y herramientas de continuidad

Este repositorio organiza mundos, bots e historias con sus propias carpetas, configuración, Lorebooks y registros. No mezclar el canon ni el estado de proyectos diferentes.

## Herramienta en desarrollo

- [Gestor local de canon, Lorebooks y continuidad](proyecto/README.md) — motor narrativo local en desarrollo. La cadena más reciente (#64–#66) aprueba 248 pruebas Python y sintaxis JavaScript ([CI](https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/50140704948)); incluye mapa, reloj, agendas y conocimiento individual de NPC, procedencia de rumores, restauración con vista previa y búsqueda de historial. Las PR siguen en borrador y sin fusionar; `main` permanece intacta. Aún faltan la auditoría de privacidad histórica y prioridades del Lorebook, exportación portable, medición de tokens por proveedor, instalación/prueba manual en Windows/Chromium y una campaña real de 50–100 turnos con chats web. Consulta el [roadmap actualizado](proyecto/ROADMAP_IMPLEMENTACION.md), la [arquitectura](proyecto/ARQUITECTURA.md) y el [estado de cierre](proyecto/ROADMAP_IMPLEMENTACION.md#auditoria-de-cierre--17-12-2026).

## Historias

- [Isekai sin Destino](proyectos/isekai-sin-destino/README.md) — fantasía abierta, supervivencia, Eco, cronología regional y continuidad de partida.
- [DanMachi](proyectos/danmachi/README.md) — aventura en Orario, Familias, Falna y Dungeon; varias decisiones iniciales siguen pendientes.

## Regla de organización

La rama `docs/historias-organizadas` es la vista organizada de trabajo: aquí están las carpetas de los mundos y las Lorebooks, y aquí deben añadirse los cambios para mantener una única versión organizada. La rama literal `main` aún no contiene estas carpetas (solo conserva `.gitignore`); no se ha sincronizado ni reemplazado en esta tarea.
