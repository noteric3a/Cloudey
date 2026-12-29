# Develop CloudDrive

Start each change from `main` on a branch. Commit the change and its relevant checks, then open a pull request against `main`. Include the workflow you exercised, the expected result and any real-device or production checks still pending. Land changes through pull requests. Keep deployment credentials, certificate keys, recovery archives, logs and personal media outside Git.

## Verify a pull request locally

Run these checks from a Git checkout with Python 3.11 or newer, Bash and Node.js. They check tracked source syntax and exercise NAS alert logic with simulated readings. They run without a deployment or repository secrets.

```sh
python3 -IB tests/check_source.py
python3 -IB tests/root_pressure_alerts.py
```

The same checks run on GitHub's hosted Ubuntu runner on pull requests. Use the isolated stage for browser, device, storage and recovery tests. [GitHub Actions runner software](https://github.com/actions/runner-images/blob/main/images/ubuntu/Ubuntu2404-Readme.md)

## Run a local stage

Install Docker with Compose and Python 3.11 or newer. Check the pinned image references in [deploy/images.env](deploy/images.env). From the checkout, run `python3 -B deploy/init_state.py stage` once and `deploy/cloud stage up -d`. The stage app binds to loopback on port 18880. Use dedicated synthetic accounts and fixtures for tests. The [acceptance matrix](docs/feature-validation.md) documents isolated review profiles and the checks needed for release.

## Configure a private NAS

Choose distinct addresses on two Docker networks. The frontend subnet connects Nextcloud and Nginx. The sidecar network connects Nginx and the Tailscale sidecar. Export these values in your private shell before running `python3 -B deploy/init_state.py production` for the first time.

| Setting | Value to supply |
| --- | --- |
| `CLOUD_TAILNET_HOST` | The deployment’s Tailscale MagicDNS hostname, without a scheme or port |
| `CLOUD_FRONT_SUBNET` | An unused IPv4 subnet for the frontend network |
| `CLOUD_APP_IP` and `CLOUD_PROXY_IP` | Distinct IPv4 addresses within that frontend subnet |
| `CLOUD_TAILSCALE_PEER_IP` and `CLOUD_EDGE_IP` | The sidecar’s address and the address to assign Nginx on the separate sidecar network |
| `CLOUD_NAS_NETWORK` | The existing Docker network shared with the sidecar |

The initializer writes runtime secrets and the rendered Nginx configuration under `~/.local/share/ee-clouddrive/production`. Run `deploy/init_tls` to create the private CA and server certificate. Configure the sidecar to forward TCP 9445 with PROXY protocol within the tailnet, using the address you assigned to Nginx. Leave public Funnel access disabled. Prepare the external `ee-nvme` volume and its `CloudDrive/html`, `CloudDrive/files`, `CloudDrive/database` and `CloudDrive/edge-body` subpaths before starting production. Create `edge-body` as a separate directory with mode `0700`. The Nginx master sets the worker ownership when it starts. See [operations and recovery](docs/operations.md) for the recovery layout and preflight checks.

For backup and NVMe restore tools, create `~/.local/share/ee-clouddrive/production/operator.env` with mode 0600. Set `CLOUD_NAS_HOSTNAME` to the verified local short hostname, `CLOUD_BACKUP_UUID` to the filesystem UUID of the `ee-ssd` recovery volume, and `CLOUD_NVME_UUID` to that of the primary `ee-nvme` volume. The scripts compare these values to the selected disks. Backup and restore also require the documented independent storage and private recovery credentials. Production network smoke tests use `CLOUD_TAILNET_HOST` and, for the local test bridge, `CLOUD_TAILSCALE_CONTAINER`. The media smoke test takes `--url` with the private HTTPS endpoint.
