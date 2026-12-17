# Gestor local de canon — prototipo en desarrollo

**Estado de validación de la cadena actual (17-12-2026):** GitHub Actions aprobó **248 pruebas Python y la comprobación sintáctica JavaScript** en la rama `feat/session-history-search`: [ver resultados](https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/50140704948). La cadena incluye las mejoras de búsqueda del historial (PR #66), vista previa de restauración (PR #65) y comparación estricta de testimonios (PR #64). Las tres siguen en PRs borrador y no están fusionadas; este resultado no debe confundirse con una versión ya integrada en `main`.

La validación automatizada usa el proveedor simulado y no implica que se haya completado la instalación manual en Windows, el intercambio real con ChatGPT/Gemini web ni una campaña narrativa externa de 50–100 turnos.

Esta carpeta contiene un primer prototipo ejecutable del flujo local: interfaz de chat en Chromium, base SQLite y narrador simulado por defecto. El proveedor simulado permite probar la persistencia sin clave ni coste. OpenAI y Gemini son opciones externas configurables.

## Requisitos

- Python 3.11 o posterior.
- Chromium o cualquier navegador moderno.
- No necesitas una clave API si usas ChatGPT/Gemini web en modo manual.
- Las claves API solo son necesarias para seleccionar explícitamente un proveedor API.

## Ejecutar en Windows

Abre PowerShell en esta carpeta y ejecuta cada comando por separado:

1. Crea el entorno: python -m venv .venv
2. Actívalo: .venv\Scripts\activate
3. Instala dependencias: pip install -r requirements.txt
4. Copia .env.example a .env.
5. Deja APP_PROVIDER=mock para la primera prueba.
6. Inicia: uvicorn canon_manager.main:app --app-dir src --host 127.0.0.1 --port 8000
7. Abre http://127.0.0.1:8000 en Chromium.

La base predeterminada se guarda en data/canon_manager.sqlite3 dentro de esta carpeta. Los datos locales y el archivo .env están excluidos de Git. La interfaz puede crear mundos desde cero o cargar «Isekai sin Destino v1.19» con un solo botón: importa el JSON real del repositorio con 77 entradas, crea el reparto inicial y los cinco objetos, abre una sesión nueva y registra 0 monedas iniciales.

## Primera prueba

Pulsa «Cargar mundo de prueba» y selecciona Maelis como destinataria. Envía «Hola, linda». La respuesta simulada muestra una reacción posible de Maelis y una reacción del grupo. El programa guarda ambos mensajes y sus eventos. La confianza propuesta queda pendiente si no hay una puntuación inicial conocida; no inventa la base. Esta reacción de ejemplo no es canon obligatorio.

Después de reiniciar el servidor, carga el mismo mundo de prueba: los mensajes y el estado deben seguir presentes. El panel también permite importar un Lorebook JSON de formato SpicyChat, inspeccionar el contexto seleccionado sin llamar al modelo, consultar objetos por portador y ver los recursos locales. En mundos personalizados pueden definirse recursos iniciales. Para Isekai, la moneda comienza en 0: las compras solo se aplican si el evento lo confirma, el coste es positivo y el saldo alcanza.

## Usar ChatGPT o Gemini desde el chat web normal

No necesitas activar una API para utilizar el chat web normal de tu cuenta. En el selector superior elige **ChatGPT web (mi cuenta, manual)** o **Gemini web (mi cuenta, manual)**.

1. Escribe la acción o diálogo en la aplicación y pulsa **Preparar prompt**.
2. Pulsa **Copiar prompt** y abre el enlace del sitio elegido.
3. Pega el prompt en tu conversación normal de ChatGPT o Gemini y envíalo.
4. Copia la respuesta completa que devolvió el chat y pégala en **Respuesta completa del chat (JSON)**.
5. Pulsa **Validar y guardar turno**. El programa valida el contrato y las reglas de la partida antes de aplicar cambios.

Si el chat agrega explicaciones o devuelve un JSON incompleto, pídele que responda solo con el objeto JSON completo. El parser admite un bloque JSON entre triple comilla invertida, pero no acepta texto externo al objeto.

**Privacidad:** el prompt puede incluir estado, mensajes recientes, personajes y entradas Lorebook. Revísalo antes de copiarlo. La aplicación no inicia sesión por ti, no lee tu pestaña ni extrae la respuesta automáticamente. No pegues contraseñas ni claves API en el chat.

Este modo no realiza llamadas de red a OpenAI/Gemini desde el programa, por lo que no necesita claves API ni tiene contador propio de tokens o cupos del chat web. Puedes seguir conversando en esa misma sesión para pedir aclaraciones o corregir el JSON; Wordbot no cuenta esos mensajes ni impone un máximo artificial de intercambios. El proveedor web conserva sus límites propios. Wordbot solo valida y guarda la respuesta que pegues como turno.

## Proveedor API


- OpenAI API: configura APP_PROVIDER=openai, OPENAI_API_KEY y OPENAI_MODEL en .env.
- Gemini API: configura APP_PROVIDER=gemini, GEMINI_API_KEY y GEMINI_MODEL en .env.

Estas opciones son distintas de ChatGPT/Gemini web. La suscripción de chat no equivale a crédito API; usa estas opciones solo si quieres usar sus endpoints API.

Ambos adaptadores usan APIs oficiales y una respuesta estructurada. La aplicación valida la estructura y después verifica los cambios con su propio estado. El uso de API puede facturarse por separado de la suscripción de chat.

No pegues claves API en una conversación, en GitHub ni en una exportación de Lorebook.

## Alcance y limitaciones

Implementado en la cadena actual de desarrollo: interfaz local, SQLite, importación de Lorebook JSON, contexto con presupuesto configurable en caracteres e inspector, modo manual de ChatGPT/Gemini web, adaptadores API iniciales, eventos y cambios con aprobación, reloj, inventario, relaciones, poderes, mapa geométrico, desplazamientos, agendas autónomas de NPC, observaciones ambientales con aprobación, conocimiento individual, procedencia de testimonios/rumores, correcciones, comparaciones, copias/restauración con vista previa y búsqueda de mensajes/eventos antiguos.

Todavía incompleto o sin validación final: resolución exhaustiva de conflictos entre prioridades del Lorebook, revisión de todos los registros históricos sin audiencia, exportación portable de mundos/partidas/logs, medición real de tokens/costes por proveedor, prueba manual de instalación/interfaz en Windows/Chromium y campaña real de 50–100 intercambios con ChatGPT/Gemini web. La selección semántica avanzada de Lorebook y RAG no se consideran requisitos hasta que una prueba demuestre su necesidad. Las mejoras de la cadena actual siguen en PRs borrador y no constituyen una versión integrada.

Este es un prototipo de desarrollo, no una aplicación final endurecida para producción. Ejecuta solo en tu propio PC y no expongas el servidor a Internet.


## Validación automática

Nota histórica: las ejecuciones de 15, 38, 73, 79, 81 y 82 pruebas pertenecen a revisiones anteriores. La más reciente aprobó 83 pruebas Python y sintaxis JavaScript: https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/40939319271. Ninguna sustituye la prueba manual en Windows.

## Hallazgos importantes antes de una campaña larga

- **Privacidad básica implementada y probada en CI:** el selector permite escena/grupo o privado con destinatario; mensajes y eventos se filtran por audiencia/testigos. La comprobación actual aún necesita una prueba manual en Windows para los flujos visuales.
- Las operaciones de inventario y movimiento se validan localmente; las compras requieren acción afirmativa, coste y saldo suficiente. En datos heredados, los mensajes dirigidos conservan el límite por destinatario y los eventos sin fuente ni testigos no se incluyen en el prompt.
- Faltan prueba manual de edición/undo e intercambio copiar/pegar en Windows, restauración visual con vista previa, revisión de otras variantes históricas y campaña narrativa real de 50–100 turnos. CI comprueba el aislamiento privado durante undo/regeneración con proveedor simulado; no sustituye la campaña real.

No expongas el servidor a Internet: el prototipo está pensado para ejecutarse solo en el PC.


## Qué valida la CI actual

La CI posterior al merge de PR #14 aprobó 89 pruebas Python y sintaxis JavaScript: https://github.com/eltiootaku2020-cmyk/wordbot/actions/runs/40947007582. Incluye el preset de 77 entradas, JSON truncado, restauración tras 100 turnos simulados, compatibilidad de presencia/audiencia histórica, privacidad, reintentos/undo protegidos, concordancia de versión UI/JSON, bloqueo de revisiones durante generación y recuperación al cancelar el proveedor. La CI usa proveedor simulado; no usa respuestas reales de chats web, no demuestra el intercambio manual en Windows ni mide tokens/coste de API.

Limitaciones conocidas:
- Las compras se cobran dentro de `InventoryOperation acquire`; no debe emitirse además un `ResourceOperation spend` duplicado para ese evento.
- La idempotencia de compra tiene prueba API: un reintento del mismo request_id no vuelve a invocar al proveedor simulado ni duplica la compra. Falta ensayar la pérdida de respuesta a nivel de red y proveedores reales.
- El inspector explica disparadores Lorebook y motivos de inclusión/exclusión de mensajes/eventos. El presupuesto es configurable desde la UI y queda guardado en SQLite; falta conteo exacto de tokens por proveedor.
- El botón «Deshacer último turno» restaura reloj, ubicación, presencia, inventario, recursos, relaciones y usos de poderes desde el snapshot preturno; marca las versiones anuladas para auditoría. CI comprueba compra/monedas/reloj, una relación, un uso de Eco, regeneración y rechazo de undo fuera de orden. Falta ensayo manual de Windows y campaña larga.
