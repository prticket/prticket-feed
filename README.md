# prticket-feed

Feed automático de eventos para la portada de PRticket.com.

Cada hora, GitHub lee https://boletos.prticket.com/events/es/frontpage y cada página de evento, y actualiza `events.json`. La portada lo lee desde:

    https://raw.githubusercontent.com/prticket/prticket-feed/main/events.json

## Archivos

- `events.json`: la lista de eventos que usa la portada (la escribe la tarea automática; no hace falta editarla).
- `feed/build_events.py`: el lector de eventos (Python, sin dependencias).
- `feed/overrides.json`: ajustes por evento: categoría, destacado, ocultar, fechas, etiquetas.
- `feed/last-run.log`: reporte de la última corrida que cambió algo o que falló.
- `.github/workflows/update-events.yml`: la tarea que corre cada hora.

## Tareas comunes

- **Cambiar la categoría de un evento:** en `feed/overrides.json`, busca el slug del evento (la última parte de su dirección en boletos.prticket.com) y cambia `category` a `conciertos`, `teatro`, `deportes`, `festivales`, `comedia`, `gastronomia` o `familia`. Si no está, añade una línea igual a las demás.
- **Ocultar un evento:** `"slug": {"hidden": true}`.
- **Actualizar ya, sin esperar la hora:** pestaña **Actions** → **Update events feed** → **Run workflow**.
- **Ver qué pasó en la última corrida:** abre `feed/last-run.log`.

Si palco4 no responde o cambia mucho su página, la tarea no borra nada: la portada sigue mostrando la última lista buena.
