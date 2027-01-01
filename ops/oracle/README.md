# HazardLiska backend on Oracle

The full host runs one Node gateway and one private Python engine. This replaces
the separate inference experiment. No worker key, Railway service or Oracle
worker service is needed. The RENDER flag selects the existing production
startup and authentication rules. It does not connect to Render.

## Staging

Check the home region, remaining Always Free allowance and actual capacity.
Use one eligible Ubuntu 24.04 ARM VM.Standard.A1.Flex with 2 OCPUs, 12 GB
memory and a 50 GB boot disk. No paid shapes, load balancer, reserved capacity,
trial-only resources or automatic upgrades. Restrict key-only SSH to the
operator IP /32. Allow TCP 80 and 443 for Caddy. Do not expose databases or
the Python and Node ports. Allow outbound HTTPS and database connections.
Use Docker Engine with Compose v2.30 or later.

From a clean checkout run `bash ops/oracle/check.sh`. This uses isolated
temporary databases and loopback port 18105. It never uses production secrets.
For a TLS rehearsal start the test stack with the production edge service
only, using the test backend and databases. Verify DNS and certificate before
routing any production traffic. The proposed free IP hostname relies on
third-party DNS. Recheck it if the address changes.

## Switch during a quiet window

1. Confirm current Render and Vercel release IDs. Keep both deployments.
   Check MongoDB Atlas and Neon access from the new IP. Keep the existing
   databases and secrets. Never paste secrets into chat or commit them.
2. On the host create a root-only file /etc/hazard/backend.env with one raw
   assignment per line for MONGO_URI, DATABASE_URL and JWT_SECRET. Use the same
   values as Render, including TLS options. Preserve INITIAL_PLAY_CHIPS if set.
3. After approval, finish open rounds and battles, drain all game activity
   and suspend the Render service. Never allow two live settlement processes.
   Stop the temporary stack. Run from ops/oracle with the verified hostname
   exported as API_HOST.

```sh
docker compose -p hl-live -f backend.yml -f production.yml up --build -d --wait
curl -fsS "https://$API_HOST/health"
curl -fsS "https://$API_HOST/api/v1/ready"
```

4. Verify database and MODEL_AVAILABLE. Run
   `node route-client.mjs CLIENT_CHECKOUT VM_IPV4 --write`, check the diff,
   build the Vercel client and publish it. Verify sign-in, wallet read, live
   WebSockets, camera pairing, AI timings and card intake before reopening.
   The image downloads only the public checksum-verified model. Existing
   private training data stays local.

## Rollback

Drain activity, stop Oracle with
`docker compose -p hl-live -f backend.yml -f production.yml down` and confirm
the process has stopped. Resume Render and verify health and readiness.
Restore the previous Vercel deployment or run
`node route-client.mjs CLIENT_CHECKOUT render --write` and redeploy.
This is manual standby. Never use automatic failover without leader fencing.
