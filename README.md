# Shoebox

A private, self-hosted home for your photos and videos.

## Get started

Use the CasaOS App Store custom install flow to import `docker-compose.yml`, then open `http://SERVER-IP:8095`.

1. Create your first account with a password of at least 8 characters. This first account is the administrator.
2. In the welcome setup, optionally connect a folder inside `/library`. Shoebox scans connected folders read-only; your originals stay in place.
3. Add individual photos and videos with **Add photos**, or organize your library into albums and favorites.

The administrator can add named users from **Admin panel**. Account creation for visitors is off by default and can be enabled there. The setting is stored in the Shoebox database and survives restarts. `ALLOW_SIGNUP=1` only sets the initial value when the setting is first created. Users can change their password from **Change password**.
The gallery supports system, light, and dark themes, and shows per-file upload progress.

Only the administrator can manage watched library folders. You can add or remove folders later from **Library folders**.

## Keep your library safe

Shoebox stores its database and uploaded files in the `/data` volume (`/DATA/AppData/shoebox` in the supplied compose file). Back up that directory to protect your library.

Keep the service on a trusted private network. If you need remote access, put it behind a properly configured HTTPS reverse proxy, set `SESSION_COOKIE_SECURE=1`, and avoid exposing the container port directly to the public internet. The secure-cookie option is off by default so the supplied local HTTP setup can sign in.

This setup is not a substitute for a production security review: configure HTTPS, keep the host and dependencies updated, and test your backup and restore process before storing irreplaceable files.

## Image

`ghcr.io/anirudhkarthikofficial/shoebox:latest` is built by GitHub Actions on pushes to `main`.
