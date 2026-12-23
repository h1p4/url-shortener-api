# url-shortener-api

Acortador de URLs mínimo: una API HTTP y una CLI sobre una base de datos SQLite, escrito solo con la librería estándar de Python.

- Códigos aleatorios de 6 caracteres o alias personalizados.
- Caducidad opcional y contador de clics por enlace.
- Clave de API opcional para proteger la gestión de enlaces.
- Solo acepta destinos `http://` y `https://`.

## Instalación

Requiere Python 3.8 o superior. No hay dependencias que instalar.

```bash
git clone https://github.com/h1p4/url-shortener-api.git
cd url-shortener-api
```

## Uso de la API

Arranca el servidor (por defecto en `http://127.0.0.1:8000`, accesible solo desde tu equipo):

```bash
python url_shortener.py serve
```

Crea un enlace:

```bash
curl -X POST http://127.0.0.1:8000/api/links \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/una/ruta/larga", "alias": "docs", "expires_in_days": 30}'
```

```json
{
  "code": "docs",
  "url": "https://example.com/una/ruta/larga",
  "created_at": 1767225600,
  "expires_at": 1769817600,
  "clicks": 0,
  "short_url": "http://127.0.0.1:8000/docs"
}
```

`alias` y `expires_in_days` son opcionales. Las fechas son timestamps Unix.

| Método | Ruta | Descripción |
| --- | --- | --- |
| `POST` | `/api/links` | Crea un enlace |
| `GET` | `/api/links` | Lista los 100 enlaces más recientes |
| `GET` | `/api/links/<código>` | Muestra un enlace y sus clics |
| `DELETE` | `/api/links/<código>` | Borra un enlace |
| `GET` | `/<código>` | Redirige (302) a la URL original |
| `GET` | `/health` | Comprueba que el servidor responde |

Los errores se devuelven como `{"error": "mensaje"}` con estos códigos: `400` datos no válidos, `401` clave incorrecta, `404` no existe, `405` método no permitido, `409` alias en uso y `410` enlace caducado.

### Clave de API

Si defines `SHORTENER_API_KEY` antes de arrancar, las rutas `/api/links` exigen la cabecera `X-API-Key` con ese valor. Las redirecciones siguen siendo públicas. La clave es obligatoria para escuchar en una dirección que no sea local:

```bash
export SHORTENER_API_KEY="TU_CLAVE"      # PowerShell: $env:SHORTENER_API_KEY = "TU_CLAVE"
python url_shortener.py serve --host 0.0.0.0 --base-url https://example.com
```

El servidor no incluye HTTPS ni límite de peticiones: si lo expones a Internet, ponlo detrás de un proxy inverso que los aporte.

## Uso de la CLI

La CLI trabaja directamente sobre la base de datos, sin necesidad de arrancar el servidor:

```bash
python url_shortener.py add https://example.com --alias docs --expires 7
python url_shortener.py list --limit 20
python url_shortener.py show docs
python url_shortener.py delete docs
```

Los datos se guardan en `shortener.db`, en la carpeta actual. Usa `--db` antes del comando para elegir otro archivo:

```bash
python url_shortener.py --db otra.db list
```

## Tests

```bash
python -m unittest -v
```

Usan bases de datos temporales y un servidor local en un puerto libre; no acceden a Internet.

## Licencia

[MIT](LICENSE)
