# Proyectos de bots de SpicyChat y herramientas de continuidad

Este repositorio organiza mundos, bots e historias con sus propias carpetas, configuración, Lorebooks y registros. No mezclar el canon ni el estado de proyectos diferentes.

## Herramienta en desarrollo

- [Gestor local de canon, Lorebooks y continuidad](proyecto/README.md) — motor narrativo local en desarrollo. La PR #71 aprobó 257 pruebas Python y sintaxis JavaScript ([CI](https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/50143664718)); la PR #72 añade matriz Linux/Windows ([CI](https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/50144191973)). La cadena #64–#72 añade comparación de testimonios, búsqueda histórica, restauración segura, backup de las 21 tablas de sesión, exportación/importación portable, aislamiento de privacidad y reglas de Lorebook. Todas las PR siguen en borrador y sin fusionar; `main` permanece intacta. Aún falta la validación manual en el PC con Chromium y chats web, la campaña real de 50–100 turnos, telemetría API cuando esté disponible y el detector semántico de contradicciones Lorebook. Consulta el [roadmap actualizado](proyecto/ROADMAP_IMPLEMENTACION.md) y la [arquitectura](proyecto/ARQUITECTURA.md).

## Historias

- [Isekai sin Destino](proyectos/isekai-sin-destino/README.md) — fantasía abierta, supervivencia, Eco, cronología regional y continuidad de partida.
- [DanMachi](proyectos/danmachi/README.md) — aventura en Orario, Familias, Falna y Dungeon; varias decisiones iniciales siguen pendientes.

## Regla de organización

La rama `docs/historias-organizadas` es la vista organizada de trabajo: aquí están las carpetas de los mundos y las Lorebooks, y aquí deben añadirse los cambios para mantener una única versión organizada. La rama literal `main` aún no contiene estas carpetas (solo conserva `.gitignore`); no se ha sincronizado ni reemplazado en esta tarea.
