<img src="icon.png" width="128" alt="NAS Photos icon">

# NAS Photos

NAS Photos is an iPhone app for the photo server on your NAS: your iPhone's pictures and your NAS
library in one timeline, backed up automatically. It works with [Immich](https://immich.app).
Your photos stay on your NAS.

- App Store: <https://apps.apple.com/app/id6842552764>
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
  passes each one straight through to your NAS. Nothing is stored: the file is streamed
  through as it arrives. Tickets and sign-ins are never logged.
  A file is skipped as "already there" only when one of your own folders on the NAS holds a file
  with the same name, moment and exact size; anything less certain is sent.
- [`companion/`](companion): the small helper you can run on your NAS so the app can reach it
  from anywhere with a connect code, without opening a port or making anything public. It uses
  [dumbpipe](https://github.com/n0-computer/dumbpipe) (iroh).
- [`site/`](site): the website at nasphotos.app.
- [`server/`](server): the script that installs the current relay and website on the server.

## How changes reach the server

Every push runs the [checks](.github/workflows/checks.yml): the relay's tests, the deploy
script's tests, and checks of the site and server files. A release is a tag like `v1.2.3`,
signed with the release key whose public half is [`server/allowed-signers`](server/allowed-signers)
(made with [`scripts/publish-release.sh`](scripts/publish-release.sh)). Once the checks pass on a
tag, it becomes a GitHub release.

The server pulls; nothing logs in to it. Every five minutes
[`server/deploy.sh`](server/deploy.sh) looks for a newer release, and installs it only if its
tag is signed by the release key and the checks passed on its commit, using that commit's
`update.sh` (which rolls the relay back if it fails its health check). What it last did is at
<https://nasphotos.app/deploy.json>, and an [hourly check](.github/workflows/watch.yml) fails,
and so sends an email, if the site or relay is down or the server falls behind.

On the server (typed into the Hetzner console, which loses the Shift key, so these use none):

- Set up once: `curl -fsSL --proto-default https -o /root/setup-deploy.sh raw.githubusercontent.com/nasphotos/nas-photos/COMMIT/server/setup-deploy.sh`
  then `sh /root/setup-deploy.sh COMMIT SIGNERS-SHA256`, with the commit to install from and the
  SHA-256 of that commit's `server/allowed-signers`.
- Go back to an earlier release, and stay there until a newer one is published:
  `nasphotos-deploy --rollback v1.2.3`
- Try again a release that failed three times: `nasphotos-deploy --retry`
- See what it did: `journalctl -u nasphotos-deploy -n 50`

A server rebuilt from `relay/cloud-init.yaml` has no deploy timer until the setup line above is
run on it. A release whose tag is unsigned (say from a stolen account) is refused three times,
then skipped; delete it on GitHub. If the release key is lost (a new Mac), make a new one with
`scripts/publish-release.sh init`, push `server/allowed-signers`, and run the setup line again
with that commit and the new SHA-256: the server only trusts a key put there from its console.
Releases signed with the old key can no longer be rolled back to.

GitHub keeps checks runs for 90 days. A release the server has deployed before can always be
rolled back to; a release it never ran and whose checks run has expired (a rebuilt server, say)
is not installed: publish a new patch release instead. Do not run `update.sh` by hand while the
timer is on: the timer does not know about it and puts the newest release back. Use `--rollback`.

## Licence

The code in `relay/`, `companion/` and `server/` is under the [MIT licence](LICENSE). The
website's text and pictures and the NAS Photos name and icon are not.

NAS Photos is not made by, or affiliated with, Immich or any NAS maker.
