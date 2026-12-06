<img src="icon.png" width="128" alt="NAS Photos icon">

# NAS Photos

NAS Photos is an iPhone app for your own photo server: your iPhone's pictures and your NAS
library in one timeline, backed up automatically. It works with [Immich](https://immich.app)
running on your NAS. Your photos stay on your own drive.

- Website and help: <https://nasphotos.app>
- Privacy policy: <https://nasphotos.app/privacy>
- Email: support@nasphotos.app

## Report a problem or ask for a feature

Open an issue: <https://github.com/nasphotos/nas-photos/issues/new/choose>

Please don't post your server's address, connect code, email or password in an issue. Issues
are public.

## What is in this repository

The app itself is not here. This repository holds the parts that touch your photos outside
the app, so anyone can read exactly what they do:

- [`relay/`](relay): the upload relay at `upload.nasphotos.app`. iOS can only back up in the
  background to one fixed web address, so the app sends background uploads there, and the relay
  passes each one straight through to your own NAS. Nothing is stored: the file is streamed
  through as it arrives. Tickets and sign-ins are never logged.
- [`companion/`](companion): the small helper you can run on your NAS so the app can reach it
  from anywhere with a connect code, without opening a port or making anything public. It uses
  [dumbpipe](https://github.com/n0-computer/dumbpipe) (iroh).
- [`site/`](site): the website at nasphotos.app.
- [`server/`](server): the script that installs the current relay and website on the server.

## Licence

The code in `relay/`, `companion/` and `server/` is under the [MIT licence](LICENSE). The
website's text and pictures and the NAS Photos name and icon are not.

NAS Photos is not made by, or affiliated with, Immich or any NAS maker.
