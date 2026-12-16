# Despliegue y rollback del resource guard

Procedimiento para aplicar una versión nueva del guard. **Nada de esto se ejecuta solo**: lo lanza una
persona, instancia por instancia. Hoy existen tres modelos de despliegue:

| Modelo | Quién lo usa | Cómo cambia la imagen |
| --- | --- | --- |
| Stack desde Git con digest | `lbcdev-tool-runner-guard` (`lbcdev-ops/tool-runner/guard`) | se cambia el digest en el compose, se fusiona y se redespliega el stack |
| Stack de editor con `resource-guard:latest` local | `mcp-grafana-guard`, `freshrss-mcp-with-guard`, `rabbitmq-mcp-with-guard`, `play-console-mcp-with-guard`, `portainer-mcp-with-guard` | se etiqueta la imagen nueva como `resource-guard:latest` en el host y se recrea cada stack sin tocar su compose |
| Instancia nueva | cualquier recurso protegido nuevo | se parte del compose de referencia de más abajo con el digest |

Reconstruir o reetiquetar `resource-guard:latest` **no actualiza los contenedores en marcha**: cada stack hay
que recrearlo.

## Qué cambia en cada versión

Cada versión se describe en su PR y en los commits de `main`. Antes de desplegar, lee los cambios de
`app/main.py` y del `Dockerfile` entre el commit desplegado y el nuevo, y busca variables de entorno
nuevas, cambiadas o eliminadas. Si no hay, el compose de cada stack no hace falta cambiarlo.

## Antes de empezar

1. El PR está fusionado y el CI en verde en `main`: `tests`, `lock`, `audit`, `docker` y **`publish`**.
2. Localiza el digest publicado. Sale del resumen del run (`Published guard image: ...@sha256:...`) y de
   la línea `sha-COMMIT: digest: sha256:... size: ...` del log del job `publish`. La imagen está en
   `ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy`, con etiqueta `sha-COMMIT`; el paquete es
   privado, así que consultarlo exige un token con `read:packages`.
3. Anota el estado actual de cada stack que usa la imagen:
   `docker ps --filter ancestor=resource-guard:latest --format '{{.Names}}\t{{.Image}}\t{{.Status}}'`
4. **Conserva la imagen actual con una etiqueta fija.** Esto es lo único que hace posible el rollback de los
   stacks con `resource-guard:latest` local:
   ```bash
   docker tag resource-guard:latest resource-guard:previo-$(date +%Y%m%d)
   docker image ls resource-guard
   ```
   **No la borres hasta haber verificado todos los guards.** Si se borra, no queda vuelta atrás local (habría
   que reconstruir el commit anterior o usar un digest anterior de GHCR).
5. Comprueba que los tokens reales traen lo que es obligatorio. Con un token de tu cliente (sin pegarlo en
   ningún sitio compartido): decodifica la cabecera y el payload con
   `cut -d. -f1,2 | tr '.' '\n' | base64 -d` y mira que hay `alg: RS256`, `kid`, `exp`, `iss` y `aud`.
   Los emite `lbcdev-oauth-server`, que siempre los pone.

## Obtener la imagen en el host

La imagen llega al host cuando se despliega por digest (por ejemplo, el stack desde Git de `tool-runner`) o
con `docker pull` si el host tiene sesión en GHCR:

```bash
docker pull ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST
docker image inspect ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST \
  --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}'   # debe ser el commit esperado
```

Para los stacks con `resource-guard:latest` local, etiqueta la imagen descargada con el commit y como `latest`
(el digest no cambia: la imagen sigue siendo la que probó el CI):

```bash
docker tag ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST resource-guard:COMMIT7
docker tag ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST resource-guard:latest
```

No se construye la imagen en el VPS: así lo que corre es exactamente lo que probó el CI.

## Compose de referencia (servicio `guard`)

Perfil endurecido que usan todos los guards. Añádelo al servicio `guard` y no al upstream, que puede escribir
en disco o necesitar permisos propios:

```yaml
  guard:
    image: ghcr.io/lbcdev-core/lbcdev-oauth-resource-guard-proxy@sha256:DIGEST   # o resource-guard:latest en stacks de editor
    restart: unless-stopped
    user: "10001:10001"
    read_only: true
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    mem_limit: 256m
    memswap_limit: 256m
    cpus: 0.5
    pids_limit: 64
```

Con la imagen actual, cada guard consume unos 55 MiB y 6 procesos: los límites dejan un margen amplio. Si un
guard con mucho tráfico se acerca a 256 MiB, sube `mem_limit` y `memswap_limit` juntos.

## Desplegar

1. Empieza por **un solo stack**, el de menos impacto (p. ej. `mcp-grafana-guard`).
2. **Stack de editor:** en Portainer, Stacks → el stack → *Update the stack* **sin marcar la descarga de la
   imagen**. Así recrea el contenedor con `resource-guard:latest`, que ya apunta a la imagen nueva.
3. **Stack desde Git:** cambia el digest en su compose, fusiona el PR y redespliega el stack. Por API,
   `StackGitRedeploy` necesita el campo `endpointId` y, en la práctica, un cuerpo con `Prune: false`.
4. Verifica ese stack (ver más abajo). Si está bien, repite con los demás, uno a uno.
5. Deja `portainer-mcp-with-guard` el último: protege el MCP de Portainer, que es lo que se usa para
   verificar.

### Reglas para no romper nada

- **Variables a nivel de stack.** Actualizar un stack de Portainer **por API sin reenviar el campo `Env` las
  vacía**: el contenedor se recrea con las variables en blanco. Edita siempre desde el editor de Portainer.
  Antes de pulsar *Update the stack*, comprueba que las variables del stack (por ejemplo la API key del
  upstream) siguen en la sección de variables, con valor.
- **No imprimir valores.** Los stacks de Portainer y Play Console llevan cabeceras y claves hacia el upstream.
  Para auditar usa solo nombres (`Env[].name`) y `docker inspect` con una selección que no incluya `Config.Env`.
- **El upstream no debe recrearse.** Solo cambia el servicio `guard`: tras actualizar, el contenedor del
  upstream tiene que seguir con el mismo tiempo de actividad. Si se recrea, algo ha cambiado en el compose o
  en las variables.

## Verificar (por instancia)

```bash
docker inspect <contenedor> --format '{{ .State.Health.Status }}'                                        # healthy
docker inspect <contenedor> --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}'   # commit desplegado
docker inspect <contenedor> --format '{{ .Config.User }}'                                                # 10001:10001
docker inspect <contenedor> --format '{{ .HostConfig.ReadonlyRootfs }} {{ .HostConfig.CapDrop }} {{ .HostConfig.SecurityOpt }}'
docker inspect <contenedor> --format '{{ .HostConfig.Memory }} {{ .HostConfig.MemorySwap }} {{ .HostConfig.NanoCpus }} {{ .HostConfig.PidsLimit }}'
curl -si https://<recurso>/mcp -X POST -H 'content-type: application/json' -d '{}' | head -6          # 401 + www-authenticate
curl -s -o /dev/null -w '%{http_code}\n' https://<recurso>/.well-known/oauth-protected-resource        # 200
docker logs --since 10m <contenedor> | grep -c ' 500 '                                                  # 0
```

Después, **una llamada real** desde el cliente (conector en Claude.ai o ChatGPT, con una consulta de solo
lectura): es la única comprobación de que un token válido pasa y de que el guard alcanza el upstream. En el
log debe aparecer un `POST /mcp ... 200 OK`.

Durante la negociación inicial del cliente MCP pueden verse un `404` y, a veces, un `400` antes del primer
`200`: se ha observado en todos los guards y no es un fallo. Sí lo son los `500`.

Señales de problema: `unhealthy`, `401` con tokens que antes valían (comprobar `exp`/`kid`/`aud` del token y
la política de recursos del cliente en `lbcdev-oauth-server`), `503` persistentes (el guard no llega a
`AUTH_ISSUER`; comprobar DNS y red del contenedor), o una llamada real que falla por credenciales del upstream
(señal de que se vaciaron las variables del stack).

## Rollback

Criterio: cualquier `401` inesperado a clientes reales, `unhealthy` o errores 5xx que no existían antes.

- **Stack de editor con `resource-guard:latest`:**
  ```bash
  docker tag resource-guard:previo-AAAAMMDD resource-guard:latest
  # Recrear cada stack afectado desde Portainer (Update the stack, sin descargar la imagen).
  docker inspect <contenedor> --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}'   # vuelve al commit anterior
  ```
- **Stack desde Git:** revierte el commit que cambió el digest y redespliega el stack. El digest anterior
  sigue en el historial de Git.
- **Si falla el endurecimiento y no la imagen:** quita del servicio `guard` las líneas añadidas del perfil
  de referencia y vuelve a actualizar el stack.

No hay datos ni migraciones: el rollback es solo volver a la imagen o al compose anteriores. Al terminar,
abre una incidencia con el motivo antes de volver a intentarlo.

## Cuando ya no hace falta la etiqueta de vuelta atrás

Cuando todos los guards estén verificados con la imagen nueva, borra las etiquetas `previo-...`:
`docker rmi resource-guard:previo-AAAAMMDD`. Hazlo solo entonces y comprueba antes que ningún contenedor usa
esa imagen.
