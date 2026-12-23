# Upload relay

`relay.py` is the service at `https://upload.nasphotos.app`. It is Python standard library
plus the [dumbpipe](https://github.com/n0-computer/dumbpipe) binary, and runs behind Caddy,
which provides HTTPS.

## Why it exists

iOS 27 can upload photos in the background with no app running, but only to one fixed address
written into the app, and only as a plain file upload. Your photo server is your NAS, so
the relay sits at that fixed address and forwards each upload to your NAS through its connect
code, rewriting it into the form Immich expects.

## What it does with your photos

- The body is **streamed** to your NAS as it arrives. No file is written; nothing is kept.
- It only sends to the NAS named by the connect code in the request, and only to Immich's
  upload, search and checksum-check endpoints. It cannot be used to reach any other address.
- Your Immich sign-in is passed through to your NAS; Immich decides whether the upload is
  allowed. The relay holds no accounts.
- Logs never contain a connect code or a sign-in; a NAS appears as a short hash.
- Before uploading, it asks your NAS whether one of your own folders already holds the same file
  (same name, moment and exact size), and skips it if so. If anything about that is not certain,
  the file is sent: two copies are better than losing one.

The full description of the request and every refusal is at the top of `relay.py`.

## Tests

```
python3 test_relay.py
python3 test_pipes.py
```

run it against a stand-in Immich (no NAS needed).
