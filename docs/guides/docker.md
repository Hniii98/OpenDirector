# Docker on Linux (amd64 and arm64)

Install Docker Engine 28+ and Compose v2+ on a trusted single-user Linux host (`amd64` or `arm64`). Download `docker-compose.yml` from a GitHub Release with a completed Docker publication into an empty directory. Run the following command there. First startup needs network access to GHCR. No registry login, checkout, manual volume creation or .env is required. Local `docker build` from source supports both `linux/amd64` and `linux/arm64`; GHCR multi-arch manifests (`linux/amd64` and `linux/arm64`) are published starting with the next official release after `v0.1.10` (earlier tags provide `linux/amd64` only).

```sh
docker compose up -d
```

Check health with `docker compose ps`. Open http://127.0.0.1:8000 in Chrome or Edge on the host. For a remote host use `ssh -N -L 8000:127.0.0.1:8000 user@host`. Keep the browser open during MP4 export. Keep the service off public and untrusted container networks. Set `OPENDIRECTOR_PORT` to resolve port conflicts. For older templates or custom ports, run `docker compose port opendirector 8000` to find the host address and use that port in your browser and SSH tunnel.

Release assets pin a version tag and trust the registry to keep it unchanged. For content pinning, set `OPENDIRECTOR_IMAGE=ghcr.io/thinkflowlab/opendirector@sha256:<digest>` in .env using the hexadecimal digest from the release notes. The repository template follows the latest stable release. Set OPENDIRECTOR_IMAGE to select an image or digest. Developers can run `docker build -t opendirector:local .` in the checkout and then `OPENDIRECTOR_IMAGE=opendirector:local docker compose up -d`. For offline installs use docker save and docker load and specify the local tag.

UID 10001 stores projects and credentials in the dedicated opendirector-workspace volume (/data). Never mount your original library. The guard volume records workspace identity. Allow enough space on the scratch volume (/tmp) for inputs, outputs and concurrent jobs. Stop with `docker compose down` to retain volumes. Never use `down -v` or bulk volume cleanup as this can destroy data.

### Upgrade and restore

Start with the old template in the original directory and back up even before creating a project. Substitute custom volume names below. Use fresh archive names, rollback tags and restore volumes. Keep the matching backup and image together, protect credentials in the archive and allow space for both copies.

```sh
set -eu
umask 077
test ! -e workspace.tar
docker volume inspect opendirector-workspace >/dev/null
if docker image inspect opendirector:before-upgrade >/dev/null 2>&1; then exit 1; fi
container=$(docker compose ps -q opendirector)
image=$(docker inspect --format '{{.Image}}' "$container")
docker compose stop
docker run --rm --network none --volumes-from "$container:ro" "$image" \
  sh -ec 'test -f /data/.opendirector/catalog.sqlite3 && tar -C /data -cf - .' > workspace.tar
tar -tf workspace.tar | grep -x './.opendirector/catalog.sqlite3'
docker image tag "$image" opendirector:before-upgrade
docker compose down
```

Keep the directory, project name, port and volume name. Move the old compose.yaml to a backup location so it cannot take precedence over docker-compose.yml. Download the new template, retain custom .env settings and set `OPENDIRECTOR_EXTERNAL=true` in .env so missing volumes fail on upgrade. Keep the original OPENDIRECTOR_VOLUME for custom storage. Update any OPENDIRECTOR_IMAGE override to the target version. Do not upgrade as a clean install in an empty directory. Before first enrollment a missing volume cannot be distinguished from a fresh install.

```sh
docker compose pull
docker compose up -d --wait
```

For missing, mismatched or unwritable storage, check volume names, UID 10001 permissions, disk space and `docker compose logs --tail 40`. Never create a blank replacement. To roll back, retain the upgraded volume and directory, stop the service there and restore in a separate new directory with the matching old template and backup. Check the project before resuming work.

```sh
set -eu
docker image inspect opendirector:before-upgrade >/dev/null
tar -tf workspace.tar | grep -x './.opendirector/catalog.sqlite3'
if docker volume inspect opendirector-restored >/dev/null 2>&1; then exit 1; fi
docker volume create opendirector-restored
docker run --rm -i --network none -v opendirector-restored:/data opendirector:before-upgrade tar -C /data -xf - < workspace.tar
export OPENDIRECTOR_EXTERNAL=true OPENDIRECTOR_IMAGE=opendirector:before-upgrade OPENDIRECTOR_VOLUME=opendirector-restored
docker compose up -d --no-build --wait
```

Persist the exported settings in the restore directory’s .env.
