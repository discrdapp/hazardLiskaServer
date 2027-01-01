# Optional Oracle inference worker

One Ubuntu 24.04 ARM64 host, no inbound application ports. Keep the existing
Render app as the only authority for turns, accepted cards and the wallet.
Use an Always Free eligible A1 shape within the tenancy's remaining allowance.
Restrict administrative access to the operator. Allow outbound HTTPS and WSS.

From a trusted checkout of the matching server revision run
`sudo bash livefelt/oracle/install.sh`. The service starts at boot and
reconnects automatically. The installer generates a dedicated random key once in
`/etc/hazard-vision.env` (root only). Transfer its value directly to the Render
secret environment variable VISION_WORKER_KEY via a secure channel, then deploy
the matching Render revision. Never commit or log this file.

Check `systemctl status hazard-vision` and `journalctl -u hazard-vision`.
On Render look for "Remote vision worker online". During active dealing check
the phone's server time and the table AI frame rate. The worker logs only
aggregate timing every 30 scans. It receives live JPEGs plus the focus polygon
and a random request ID. It returns boxes, labels and scores. No frames saved.

Rollback with `sudo systemctl disable --now hazard-vision`. Render immediately
uses its local detector when disconnected. Remove VISION_WORKER_KEY from
Render and redeploy to disable reconnection. Rotate by replacing the key
on both hosts and restarting the service.
