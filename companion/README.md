# NAS companion

Lets the NAS Photos app reach your photo server from anywhere, with no port forwarding and
nothing made public.

1. On your NAS, create a Docker Compose project and paste in [`compose.yml`](compose.yml).
   It expects Immich on the same NAS at port 2283; change `TARGET` if yours differs.
2. Start it, then open the container's log. The line that starts with `endpoint` is your
   connect code.
3. In the app, enter the connect code instead of an address.

The code identifies your NAS and leads to your Immich sign-in page, so keep it to yourself.
The key behind it is kept in `./state` on your NAS; delete that folder to get a new code.
