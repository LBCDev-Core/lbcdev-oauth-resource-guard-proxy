# lbcdev-oauth-resource-guard-proxy

Proxy validador de tokens OAuth, reutilizable: la misma imagen protege
cualquier recurso propio verificando un JWT emitido por
[`lbcdev-oauth-server`](https://github.com/LBCDev-Core/lbcdev-oauth-server)
(o cualquier authorization server compatible con OAuth 2.1 + JWKS público).
La configuración por recurso (qué protege, contra qué upstream y en qué ruta
se expone) entra por variables de entorno.

Cada recurso protegido es una instancia distinta de esta misma imagen, con
sus propias variables de entorno. No hay límite de cuántas instancias puedes
correr en el mismo servidor — normalmente, una por recurso.

## Stack

- FastAPI + `httpx` (proxy streaming, cliente async)
- `authlib` (verificación JWT contra JWKS; Authlib 1.9 marca `authlib.jose` como obsoleto, hay migración pendiente a `joserfc`)

## Cómo funciona

1. Descarga y cachea el JWKS del `AUTH_ISSUER` (una hora). Si llega un token cuya
   clave no está en caché, hace **un** refresco, como máximo uno cada 30 s
2. Valida el token con la política de abajo
3. Si es válido, reenvía la petición a `UPSTREAM_URL` (aplicando
   `UPSTREAM_EXTRA_HEADERS` si está definida), incluyendo streaming/SSE
4. Si no hay token o es inválido, responde `401` con `WWW-Authenticate`
   apuntando a su propio `/.well-known/oauth-protected-resource`. Si el servidor
   OAuth no responde y no hay JWKS en caché, responde `503` con `Retry-After`

### Política de validación del token

| Regla | Detalle |
|---|---|
| Algoritmo | Solo `RS256`. `none`, `HS*` y cualquier otro se rechazan antes de mirar la firma |
| Clave | La cabecera debe traer `kid`; la firma se comprueba con esa clave del JWKS |
| `exp` | Obligatorio y vigente |
| `iss` | Obligatorio; igual a `AUTH_ISSUER` |
| `aud` | Obligatorio; igual a `RESOURCE_URL` (o una lista que lo contenga) |
| Cabecera | `Authorization: Bearer <token>`; el nombre del esquema no distingue mayúsculas (RFC 7235). Máx. 8 KiB |
| Cualquier otro fallo | `401`, nunca `500` |

Los tokens que emite `lbcdev-oauth-server` ya cumplen todo esto (RS256, `kid`, `exp`, `iss`, `aud`).
Tras validar el token del cliente, el guard reenvía su cabecera `Authorization` intacta al
upstream. Esto permite que servicios como `rabbitmq-mcp` validen el mismo token. Si el upstream
requiere otra `Authorization`, puedes sobrescribirla con `UPSTREAM_EXTRA_HEADERS` o
`UPSTREAM_EXTRA_HEADERS_FILE`. El guard no comprueba `scope`.

## Variables de entorno

| Variable | Obligatoria | Ejemplo |
|---|---|---|
| `RESOURCE_URL` | sí | `https://mcp.example.com/mcp` |
| `AUTH_ISSUER` | sí | `https://auth.example.com` |
| `UPSTREAM_URL` | sí | `http://host.docker.internal:8000/mcp` (upstream en el host o en otro stack) o `http://nombre-del-servicio:8000/mcp` (upstream en la misma red Docker interna) |
| `RESOURCE_PATH` | no | `/sse` — ruta pública en la que escucha el proxy. Por defecto `/mcp` (ver "Ruta pública" más abajo) |
| `UPSTREAM_HOST_HEADER` | no | `127.0.0.1:8000` — fuerza la cabecera `Host` hacia el upstream, necesario si este valida por `Host` (protección anti DNS-rebinding) |
| `UPSTREAM_EXTRA_HEADERS` | no | Cabeceras fijas a inyectar/sobreescribir hacia el upstream, una por línea (`Cabecera:valor`). Sobreescribe cualquier cabecera entrante con el mismo nombre — útil para upstreams que exigen credenciales propias además del JWT que ya valida `guard` |
| `UPSTREAM_CONNECT_TIMEOUT` | no | Segundos para conectar al upstream. Por defecto `5` |
| `UPSTREAM_WRITE_TIMEOUT` | no | Segundos de espera por operación de escritura al upstream. Por defecto `30` |
| `UPSTREAM_POOL_TIMEOUT` | no | Segundos de espera para obtener una conexión del pool. Por defecto `5` |
| `UPSTREAM_READ_TIMEOUT` | no | Segundos de espera por operación de lectura del upstream. Por defecto `0` (sin límite, permite SSE con pausas largas) |
| `MAX_REQUEST_BODY_BYTES` | no | Máximo de bytes del cuerpo entrante. Por defecto `10485760` (10 MiB) |

Los timeouts admiten segundos fraccionarios positivos. Solo el de lectura admite `0`.
Un timeout antes de iniciar la respuesta devuelve `504`. Si vence durante el streaming,
se interrumpe la respuesta en curso. El límite de cuerpo debe ser un entero positivo y
se comprueba tanto con `Content-Length` como durante la lectura. Si se supera, el proxy
responde `413` sin enviar la petición al upstream.

### Cabeceras privadas desde archivo

Alternativa a `UPSTREAM_EXTRA_HEADERS`: definir `UPSTREAM_EXTRA_HEADERS_FILE=/run/secrets/upstream_headers` y montar un archivo de solo lectura, legible por UID 10001. Contenido ASCII, una cabecera por línea, máximo 8 KiB. No incluir valores reales en Git ni variables de entorno. El archivo se lee al arrancar; para rotarlo, sustituirlo de forma segura y recrear el contenedor. Las dos fuentes son mutuamente excluyentes. Archivo ausente, vacío, inválido, cabeceras duplicadas o de transporte prohibidas impiden arrancar sin mostrar los valores.

## Endpoints

| Método | Ruta | Función |
|---|---|---|
| GET | `/healthz` | Comprobación de salud |
| GET | `/.well-known/oauth-protected-resource` | Metadata RFC 9728 |
| GET/POST/DELETE | `RESOURCE_PATH` (por defecto `/mcp`) | Proxy real hacia `UPSTREAM_URL`, streaming transparente |

## Ruta pública (`RESOURCE_PATH`)

La ruta en la que el proxy acepta peticiones es configurable por instancia
con `RESOURCE_PATH`. Si no se define (o se deja vacía), es `/mcp`, así que
las instancias que ya usan `/mcp` no necesitan ningún cambio.

Los métodos aceptados siguen siendo fijos: `GET`, `POST` y `DELETE`.

Ejemplo para un recurso que expone su endpoint en `/sse`:

```yaml
    environment:
      - RESOURCE_PATH=/sse
      - RESOURCE_URL=https://TU-DOMINIO/sse
      - AUTH_ISSUER=https://auth.example.com
      - UPSTREAM_URL=http://host.docker.internal:PUERTO_DEL_RECURSO/sse
```

A tener en cuenta:

- `RESOURCE_PATH` solo decide dónde escucha el proxy. `RESOURCE_URL` y
  `UPSTREAM_URL` son independientes y hay que ajustarlas a mano: el token
  debe llevar como `aud` exactamente el `RESOURCE_URL` de esa instancia.
- `/healthz` y `/.well-known/oauth-protected-resource` no cambian de sitio.
- Una ruta inválida impide arrancar el contenedor, con un mensaje
  `RESOURCE_PATH ...` en el log. Debe empezar por `/`, no puede contener
  `?`, `#`, `{`, `}` ni espacios, y no puede coincidir con `/healthz` ni con
  `/.well-known/oauth-protected-resource`.

## Despliegue de una instancia nueva (proteger un recurso adicional)

La imagen no se construye en el servidor: se usa la publicada en GHCR, fijada
por digest (ver "Publicación reproducible en GHCR" y
[`docs/despliegue-y-rollback.md`](docs/despliegue-y-rollback.md)). Solo hace
falta un stack nuevo con variables distintas. No requiere clonar el repo.

El servicio `guard` del ejemplo es el mínimo; añade además el perfil
endurecido de "Compose de referencia" en `docs/despliegue-y-rollback.md`
(`user`, `read_only`, `cap_drop`, límites de memoria, CPU y procesos).

```yaml
services:
  guard:
    image: ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST
    restart: unless-stopped
    ports:
      - "127.0.0.1:PUERTO_LIBRE:8000"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    environment:
      - RESOURCE_URL=https://TU-DOMINIO/mcp
      - AUTH_ISSUER=https://auth.example.com
      - UPSTREAM_URL=http://host.docker.internal:PUERTO_DEL_MCP_REAL/mcp
      # - RESOURCE_PATH=/mcp                                   # solo si el recurso no se expone en /mcp
      # - UPSTREAM_HOST_HEADER=127.0.0.1:PUERTO_DEL_MCP_REAL  # solo si el upstream valida Host
      # - UPSTREAM_EXTRA_HEADERS=Cabecera-Fija:valor           # una entrada por línea, ver tabla arriba
```

Si el recurso a proteger vive en la misma red Docker interna que `guard`
(en vez de en el host o en otro stack), omite `extra_hosts` y usa
`UPSTREAM_URL=http://nombre-del-servicio:PUERTO/mcp` directamente.

Luego, vhost Nginx del recurso apuntando al proxy en vez de al MCP directo.

## Despliegue en un servidor nuevo, desde cero

No hace falta clonar el repo ni construir la imagen en el servidor: el repo es
público y la imagen la publica el CI en GHCR. Lo que corre es exactamente lo que
probó el CI. El procedimiento completo (digest, perfil endurecido, verificación
y rollback) está en [`docs/despliegue-y-rollback.md`](docs/despliegue-y-rollback.md).

### 1. Obtener la imagen

Usa la imagen publicada por digest (el digest sale del resumen del run de CI en
`main`; ver "Publicación reproducible en GHCR"):

```bash
docker pull ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST
```

Si el paquete es privado, el host necesita sesión en GHCR con un token con
`read:packages`. La antigua deploy key de solo lectura para clonar el repo ya no
aplica.

Una sola imagen sirve para todas las instancias/recursos que quieras proteger
en ese servidor.

### 2. Desplegar la primera instancia

Ver plantilla de compose en "Despliegue de una instancia nueva" arriba, con el
perfil endurecido de `docs/despliegue-y-rollback.md`.

### 3. Vhost Nginx real, plantilla probada (streaming + anti DNS-rebinding)

```nginx
server {
    server_name TU-DOMINIO;

    location / {
        proxy_pass http://127.0.0.1:PUERTO_DEL_GUARD;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Authorization $http_authorization;

        # Streamable HTTP mantiene conexiones abiertas — necesario para MCP
        proxy_read_timeout 3600;
        proxy_send_timeout 3600;
        proxy_buffering off;
    }

    listen [::]:443 ssl;
    listen 443 ssl;
    ssl_certificate /etc/letsencrypt/live/TU-DOMINIO/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/TU-DOMINIO/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
}

server {
    if ($host = TU-DOMINIO) {
        return 301 https://$host$request_uri;
    }
    listen 80;
    listen [::]:80;
    server_name TU-DOMINIO;
    return 404;
}
```

*`proxy_set_header Authorization` es crítico — sin él, el token nunca llega
al proxy. `proxy_buffering off` evita que Nginx acumule el streaming antes de
enviarlo.*

```bash
sudo ln -s /etc/nginx/sites-available/TU-DOMINIO /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d TU-DOMINIO
```

### 4. Verificar

```bash
# (sustituye /mcp por tu RESOURCE_PATH si la has cambiado)
# Sin token — debe dar 401 con www-authenticate
curl -si https://TU-DOMINIO/mcp

# Con token válido para ese resource — debe dar 200, content-type: text/event-stream
curl -si --max-time 5 https://TU-DOMINIO/mcp -H "Authorization: Bearer TOKEN"
```

## Actualizar el código en un despliegue existente

No se construye la imagen en el servidor. Cada versión nueva se publica en GHCR
al fusionar en `main`; luego hay que redesplegar **cada** stack que use la
imagen: actualizar uno no actualiza los demás. Pasos, etiqueta de vuelta atrás,
verificación y rollback: [`docs/despliegue-y-rollback.md`](docs/despliegue-y-rollback.md).

## Dependencias

Las versiones están **fijadas con hashes** en `requirements.txt` y `requirements-dev.txt`, generados desde
`requirements.in` y `requirements-dev.in`. No se editan a mano. Para actualizar (con Docker, mismo Python que la imagen):

```bash
docker run --rm -v "$PWD":/w -w /w python:3.15-slim bash -c '
  pip install -q pip-tools==7.7.0
  pip-compile --upgrade --generate-hashes --no-strip-extras --no-header --annotation-style=line -o requirements.txt requirements.in
  pip-compile --generate-hashes --no-strip-extras --no-header --annotation-style=line -o requirements-dev.txt requirements-dev.in'
```

El CI comprueba que el lock coincide con los `.in` y ejecuta `pip-audit` (job `audit`, también cada lunes).
Un falso positivo que no aplique se acepta solo con `--ignore-vuln ID` en `.github/workflows/ci.yml`,
con motivo y fecha de revisión. Dependabot abre las PR de actualización (pip, Docker y Actions).

## Tests

Sin red ni Docker: el JWKS y el upstream están simulados. Con las mismas versiones que la imagen:

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest
```

`tests/test_jwt_security.py` es la regresión de seguridad de la validación del token.

## Despliegue y rollback

Ver [`docs/despliegue-y-rollback.md`](docs/despliegue-y-rollback.md).


## Publicación reproducible en GHCR

- Los pushes a `main` publican la imagen exacta probada por CI, después de
  superar tests, lock, audit y docker.
- El job `publish` tiene permiso `packages:write`; los demás conservan
  `contents:read`.
- La imagen se transfiere como artefacto temporal de un día y se publica en
  `ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy` con etiqueta
  `sha-COMMIT`.
- Usa el digest del resumen de CI en el Compose de cada instancia.
- No se publica `latest` ni se redespliegan servicios automáticamente.
- Las instancias con `resource-guard:latest` local usan esa misma imagen
  publicada, etiquetada en el host y recreada instancia por instancia (ver
  [`docs/despliegue-y-rollback.md`](docs/despliegue-y-rollback.md)).
