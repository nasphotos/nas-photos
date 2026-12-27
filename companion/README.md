# NAS companion

Lets the NAS Photos app reach your photo server from anywhere, with no port forwarding and nothing made public. It keeps one key in `./state` so your connect code never changes, and checks daily for signed updates.

## First-time setup

1. On your NAS, create a Docker Compose project named `nasphotos-connect` and paste in [`compose.yml`](compose.yml).
   It expects Immich on the same NAS at port 2283; change `TARGET` if yours differs. It runs on Intel/AMD (`x86_64`) and ARM (`aarch64`) NAS models.
2. Start it, then open the container's log. It shows your connect code twice: as a square code to scan with the app, and as the line that starts with `endpoint`, to copy.
3. In the app: Get Started, then Yes, I Have a Code, then scan the code or paste the line.

The code identifies your NAS and leads to your Immich sign-in page, so keep it to yourself.
The key behind it is kept in `./state` on your NAS; delete that folder only if you want a new code on every device.

## Updating an older companion (one-time)

Older versions of `compose.yml` (including the copy built into NAS Photos 1.0–1.2) keep working, but do not update themselves. To switch once to the self-updating file **without changing your connect code**:

> Keep the same project name (`nasphotos-connect`), container name (`nasphotos-connect`), and folder — **do not delete `./state`**. If you changed `TARGET` before, set it to the same value again.

- **UGREEN (UGOS Docker)**: Open **Docker › Project**, choose `nasphotos-connect`, stop the project, open **Compose configuration**, replace the text with the new [`compose.yml`](compose.yml), and choose **Deploy** / **Start**.
- **Synology (Container Manager)**: Open **Container Manager › Project**, select `nasphotos-connect`, choose **Action › Stop**, open **YAML Configuration**, replace the text with the new [`compose.yml`](compose.yml), save, and choose **Action › Build** / **Start**.
- **QNAP (Container Station)**: Open **Container Station › Applications**, select `nasphotos-connect`, choose **Recreate** (or edit the YAML), replace the text with the new [`compose.yml`](compose.yml) while keeping the same `./state` volume path, and apply.
- **Docker CLI / other NAS**: Replace `compose.yml` in the existing project directory (keeping `./state`), then run `docker compose up -d`.

## Replacing your connect code

Your connect code is derived from `./state/secret`. If you shared your connect code with someone who should no longer reach your NAS's sign-in page, or lost a device:

1. Stop the `nasphotos-connect` container on your NAS.
2. Delete `./state/secret` (leave the rest of `./state` in place).
3. Start the container again. It creates a new key and prints a new connect code in the log. The old code stops working immediately.
4. On each of your devices, sign out and sign back in with the new connect code (or scan a fresh sign-in code from one device you signed back in). Nothing on your NAS or in your Photos library is deleted, and your backup records stay intact.

## Turning automatic updates off

Set `AUTO_UPDATE: "off"` under `environment:` in `compose.yml`. With automatic updates off, the starter still installs the initial signed release on first start and then stays on that version until you turn updates back on.
