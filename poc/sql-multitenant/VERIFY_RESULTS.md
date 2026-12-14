# Resultados de verify (A, B y C)
 
Entorno: Windows 11, Docker Desktop, Git Bash

## Comandos ejecutados

```bash
cd poc/sql-multitenant
POC_STACK=full python scripts/register_tenants.py --repeat
POC_STACK=full python scripts/register_storage_tenants.py --repeat
POC_STACK=full python scripts/register_realtime_tenants.py --repeat
POC_STACK=full python scripts/prepare_test_fixtures.py
POC_STACK=full python scripts/ensure_storage_access.py
POC_STACK=full python scripts/verify.py
node scripts/verify_services.mjs --phase all
docker compose \
  --project-name supabase-multitenant-dev \
  --env-file .env.dev \
  --file compose.yaml \
  --file compose.full.yaml \
  --file compose.tenants.yaml \
  restart --timeout 30 postgres-a postgres-b postgres-c
docker compose \
  --project-name supabase-multitenant-dev \
  --env-file .env.dev \
  --file compose.yaml \
  --file compose.full.yaml \
  --file compose.tenants.yaml \
  up -d --wait postgres-a postgres-b postgres-c
node scripts/verify_services.mjs --phase persistence
```

## Resultados

- `scripts/verify.py`: `VERIFY_PY_EXIT=0`, sin líneas FAIL.
- `node scripts/verify_services.mjs --phase all`: `VERIFY_SERVICES_EXIT=0`, sin líneas FAIL.
- `node scripts/verify_services.mjs --phase persistence`: `VERIFY_SERVICES_PERSISTENCE_EXIT=0`, sin líneas FAIL.

## Puntos validados

### 1. Permisos del archivo de configuración de Envoy

`scripts/render_envoy.py` ahora restringe `envoy/rendered/multitenant.yaml` y su carpeta al usuario actual tanto en POSIX (modo `0600`/`0700`) como en Windows (usando `icacls` para quitar permisos heredados y denegar acceso a `Everyone` / `BUILTIN\Users`). `verify.py` confirma dentro del contenedor `api-gw` que `/etc/envoy-config/envoy.yaml` tiene modo `600` y dueño `envoy`.

### 2. Archivos públicos sin claves

`verifyStorageAndFunctions()` ahora prueba:

- Objeto público `GET` sin `apikey` ni `Authorization`.
- Transformación de imagen pública `GET` sin claves.
- `HEAD` sobre objeto público sin claves.
- `HEAD` sobre transformación pública sin claves.
- Objeto privado por la ruta pública: denegado y sin leak del cuerpo.
- Objetos públicos exclusivos por proyecto; un host no sirve el objeto público de otro proyecto.

### 3. Permisos de Storage generalizados

Las pruebas de roles de Storage (`viewer`, `editor`, `admin`), URLs firmadas, JWT expirado, outsider, anon y cross-project ahora recorren todos los proyectos definidos en `tenants.json`. El proyecto C (y cualquier nuevo proyecto) recibe la misma configuración automáticamente a través de `scripts/ensure_storage_access.py`, que lee `tenants.json`.

## Notas

- C usa el init genérico `init/full-stack-tenant.sh`.
- `compose.tenants.yaml`, `.env.dev` y `envoy/rendered/` no se versionan (contienen secretos o son generados).
- `poc-c.localhost` debe resolverse en el archivo `hosts` de Windows para las pruebas desde el host.
