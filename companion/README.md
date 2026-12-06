# NAS companion

Lets the NAS Photos app reach your photo server from anywhere, with no port forwarding and
nothing made public.

1. On your NAS, create a Docker Compose project and paste in [`compose.yml`](compose.yml).
   It expects Immich on the same NAS at port 2283; change `TARGET` if yours differs. It runs on
   Intel and AMD NAS models and on ARM ones (it picks the right build of dumbpipe for the NAS).
2. Start it, then open the container's log. It shows your connect code twice: as a square code
   to scan with the app, and as the line that starts with `endpoint`, to copy.
3. In the app: Get Started, then Yes, I Have a Connect Code, then scan the code or paste the
   line.

The code identifies your NAS and leads to your Immich sign-in page, so keep it to yourself.
The key behind it is kept in `./state` on your NAS; delete that folder to get a new code.
