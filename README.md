# Shoebox

Shoebox is a self-hosted photo and video library. It stores uploaded originals in `/data`, can index selected folders from a read-only `/library`, and keeps each account's library separate.

## Run with Docker Compose

1. Copy `.env.example` to `.env`. Set `SHOEBOX_DATA_DIR` to a persistent directory and `SHOEBOX_LIBRARY_DIR` to the optional photo folder.
2. Create the data directory and grant the configured container user access. On Linux, with the example UID/GID:

   ```sh
   mkdir -p data library
   sudo chown -R 10001:10001 data
   ```

   Keep the data directory private and backed up; it contains the database, uploaded files, and session-signing key. The image runs as UID/GID `10001` by default; change `SHOEBOX_UID`/`SHOEBOX_GID` to match your host if needed. The photo folder is mounted read-only.
3. Start the service:

   ```sh
   docker compose up -d
   docker compose logs -f shoebox
   ```

4. Open `http://127.0.0.1:8095` on the Docker host. The port is bound to loopback by default. Put Shoebox behind an HTTPS reverse proxy for remote access.
5. Create the first account. It becomes the administrator. The administrator can add named users and optionally enable public account creation from the Admin panel.

The administrator can also change the photo-storage folder from the Admin panel without changing environment variables. Enter a folder relative to Shoebox's writable `/data` volume (for example, `photos`); Shoebox verifies a copy of uploaded originals and generated previews before switching over. Keep enough free space for the temporary copy. Folders indexed from the read-only `/library` mount remain in place. This setting cannot select arbitrary host paths that Docker has not mounted into `/data`.

You can change the host bind address and port with `SHOEBOX_BIND` and `SHOEBOX_PORT`. Binding to `0.0.0.0` exposes the app to the network; only do so on a trusted network, and use HTTPS for credentials and session cookies.

## Run the Docker image directly

The published image is `ghcr.io/anirudhkarthikofficial/shoebox:latest`. A basic local run is:

```sh
docker run -d --name shoebox --restart unless-stopped \
  -p 127.0.0.1:8095:8000 \
  -e DATA_DIR=/data \
  -e SESSION_COOKIE_SECURE=0 \
  -v "$PWD/data:/data" \
  -v "$PWD/library:/library:ro" \
  --user "$(id -u):$(id -g)" \
  ghcr.io/anirudhkarthikofficial/shoebox:latest
```

Ensure the host's data directory is writable by the UID/GID passed to `--user`; use `10001:10001` if you do not override the image's default user. Keep `/data` on persistent storage. For an HTTPS reverse proxy, set `SESSION_COOKIE_SECURE=1`, configure `TRUSTED_PROXY_HOPS` to match the trusted proxy chain, and set `TRUSTED_HOSTS` to the hostnames served by the proxy. Do not trust forwarding headers from clients that can reach the app directly.

## Production deployment checklist

- Terminate TLS at a trusted reverse proxy. Set `SESSION_COOKIE_SECURE=1`; configure proxy hops and host allowlisting accurately.
- Keep the Shoebox port private behind the proxy. The supplied Compose file binds to loopback and drops Linux capabilities, disables privilege escalation, and makes the container root filesystem read-only.
- Keep `/data` private and persistent. Back it up consistently, and verify that you can restore both the database and photo files. For a simple filesystem backup, stop Shoebox before copying `/data`, then start it again.
- When upgrading an existing deployment, point `SHOEBOX_DATA_DIR` at the existing data directory; do not start against an empty directory if you want to keep the current database and uploads. The container now runs as UID/GID `10001` by default. On Linux, stop the old container and grant that UID/GID ownership of the existing data directory before starting the new image (for example, `sudo chown -R 10001:10001 /path/to/shoebox-data`).
- Restrict access to the Docker host, its backups, and the optional photo-library mount. Do not expose `/library` as writable.
- Keep the image and host patched. Direct Python dependencies are pinned; review dependency and image updates before deploying.
- Configure and monitor your reverse proxy's request-size and rate limits. The app also limits uploads to 512 MB by default, login attempts to 20 per client IP per 15 minutes, and registrations to 5 per client IP per hour. App rate limits are persisted in SQLite; configure the trusted proxy hop count correctly so client IPs cannot be spoofed through forwarding headers.
- Do not enable public account creation unless intended. The first account is the administrator.
- Shoebox uses SQLite and an in-process folder scanner. Run a single application container against a given `/data` directory; do not share that SQLite directory between replicas.

The app's `/healthz` endpoint checks database availability and is also used by the container health check. Application access and error logs are written to container output.

## Upload and image limits

Set `UPLOAD_LIMIT_MB` to adjust the maximum request size and `MAX_IMAGE_PIXELS` to adjust the decompression limit for uploaded images. The defaults are 512 MB and 60 million pixels. Choose limits appropriate to the host's available storage and memory.

## Updates

GitHub Actions publishes the `latest` image after changes are pushed to `main`. While signed in, Shoebox checks the latest successful image-build workflow on GitHub and displays update instructions when a newer build is available. It does not update the running container automatically.

For Compose, run:

```sh
docker compose pull shoebox
docker compose up -d shoebox
```

For a standalone container, pull the image and recreate the container with its original ports, environment, and persistent volumes. Back up `/data` before updating. The update check requires outbound access to the GitHub API; check errors do not prevent normal photo-library use.

## Security scope

Production security depends on the network, proxy, host, volume permissions, and backup practices around the app. This checklist hardens the app and supplied container configuration, but is not a guarantee of security or a substitute for review in your deployment environment.
