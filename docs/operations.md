# Operate and recover Cloudey

Run operator commands from the Cloudey checkout on the NAS. Use the [deployment overview](../README.md) for startup and the [client guide](clients.md) for device setup.

## Private access and storage

Cloudey uses [HTTPS on port 9445](https://cloud.example.invalid:9445/) over Tailscale. Use that exact hostname and port. The certificate covers the hostname and the proxy checks the HTTP host. The existing Samba shares, upload inbox, VM Bot and SSH have their own routes.

The existing Tailscale sidecar forwards this port to Nginx on the operator-configured sidecar Docker network with PROXY protocol. Nginx accepts that header from the sidecar and forwards requests to Nextcloud on a separate network. MariaDB and Redis also use an internal backend network. None of the production services publish a host port. Keep this route private to the tailnet and leave Funnel disabled. [Tailscale Serve reference](https://tailscale.com/docs/reference/tailscale-cli/serve)

| Item | Location |
| --- | --- |
| Production Compose project | `ee-clouddrive-production` |
| Nextcloud installation, configuration, custom apps and themes | `ee-nvme` volume, `CloudDrive/html` |
| File data, versions and app data | `ee-nvme` volume, `CloudDrive/files` |
| MariaDB data | `ee-nvme` volume, `CloudDrive/database` |
| Temporary direct WebDAV request bodies | `ee-nvme` volume, private `CloudDrive/edge-body` subpath |
| Credentials, runtime configuration and TLS material | `~/.local/share/ee-clouddrive/production` |
| Service definitions and pinned image digests | `compose.yaml`, `compose.production.yaml` and `deploy/images.env` |
| Staging | Separate project, credentials and volumes on NAS loopback port 18880 |

The `CloudDrive` directory is outside the existing Samba `Files` export. Use the web app or WebDAV to modify Nextcloud files. Direct filesystem writes would bypass its database, locks and history. Redis keeps its cache and locks in memory. The persistent recovery set is the installation, data, database and private configuration.

## Check service health

These checks are suitable during normal operation. Use `ps` for service and container health, `occ status` for application state, and the NAS health command for disk usage and SMART sample age. Treat access from an actual tailnet device as a separate check.

```sh
deploy/cloud production ps
deploy/cloud production exec -T -u www-data app php occ status
deploy/cloud production logs --since 30m --tail 100 app cron edge db cache
docker exec "$CLOUD_TAILSCALE_CONTAINER" tailscale serve status
nas-health
```

From a trusted device connected to Tailscale, check the status endpoint with normal certificate verification. Expect the installation flag to be enabled and maintenance to be off during normal operation. Then sign in and open a small existing test file.

```sh
curl --fail --silent --show-error https://cloud.example.invalid:9445/status.php
```

The services use Docker's `unless-stopped` restart policy. Use `deploy/cloud production stop` in an approved maintenance window and `deploy/cloud production up -d` when ready to resume. Keep all volume data. Never use `down -v`, volume pruning or a directory wipe as part of routine maintenance. Treat logs and status reports as private.

NAS status shows the latest backup attempt, the last successful recovery point and up to eight recent completed or deferred attempts. The timeline displays outcomes and UTC timestamps. It starts with the existing latest outcome and pinned verification, then grows as backups run. NAS status sends an in-app notification to `clouddrive-admin` when a drive check needs attention, a volume reaches 90% usage, or the backup fails or becomes overdue. Ubuntu's free-space sample remains available when the drive checks fail. An additional advisory notification marks Ubuntu critical below 8 GiB free because Linux, Docker and staging share that filesystem. A condition alerts again after it clears and recurs.

### Check root storage headroom

`df -h /` measures space currently available in the mounted filesystem. Unallocated LVM extents are measured separately. For a root LV backed by a single physical volume, identify that specific volume from the mounted root device. Have an administrator capture an owner-only report from `pvs` using `--readonly`, `--nohints`, `--devices` restricted to that volume, and `--reportformat json --units b --nosuffix`. Include `pv_name,pv_free,pv_pe_count,pv_pe_alloc_count,vg_name,vg_free,vg_extent_size,vg_extent_count,vg_free_count` in the report. [LVM physical volume reporting](https://man7.org/linux/man-pages/man8/pvs.8.html)

```sh
python3 -B deploy/root_headroom.py --lvm-report "$private_report" --target-gib 16
```

The check reconciles the report with the live root device and shows an extent budget for the target. Its projection is an upper bound before filesystem overhead and reserve. Use a freshly captured report for decisions. The check reads the supplied report and current filesystem counters without changing storage.

For a later, separately approved move, inventory the named volumes and bind mounts of running and stopped containers. Include rollback guests and shared runtime images. Keep the original paths and data intact while copying each approved path to separately identified storage. Verify file checksums, permissions and access from the affected guest before changing its mount. Copies and retained rollback data continue to consume storage until the owner authorizes what to discard.

### Direct WebDAV request buffer

After an interrupted or capacity-constrained direct WebDAV overwrite, verify the destination against the original before syncing the change to other devices. The signed 35.0.4 capacity test returned HTTP 204 on a streamed replacement even though the active bytes changed. **Versions** and the verified backup provide recovery points. The isolated test recovered the exact prior version into a separate file. Live Cloudey uses the signed DAV implementation, and the local overwrite candidate runs only in isolated review. [Signed release gate](feature-validation.md#signed-release-gate) · [Local overwrite candidate](feature-validation.md#local-overwrite-candidate) · [Nextcloud issue](https://github.com/nextcloud/server/issues/62853)

The reviewed edge configuration buffers complete direct file PUT bodies, including File Drop, before sending them to Nextcloud. It finishes forwarding a fully received body if the client disconnects during publication. Keep the request limit at 1 GiB per direct PUT and the edge limit at 16 active direct PUTs. Excess requests return HTTP 429. Nextcloud's chunk upload endpoint continues to stream, so large chunked uploads keep their existing path. Edge failures on these direct paths log status, upstream status and byte count without filenames or share tokens. [Nginx request buffering](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_request_buffering)

Test with `python3 -B tests/dav_upload_buffer_review.py` using the stopped, isolated transfer-review project. The rehearsal uses a 1 MiB temporary filesystem to test spill failure. Production's `CloudDrive/edge-body` directory must be dedicated to this buffer and outside the app files, backup input and Samba shares. Buffering protects against incomplete client bodies and capacity failures at the edge. A Nextcloud storage failure after admission still requires the separate signed-release gate.

An existing deployment needs a private render of the updated `deploy/nginx.conf` and a replacement edge container to attach the new volume subpath. Reuse the current network and TLS settings when rendering. Keep the previous rendered config and Compose definition for rollback. Apply the edge change in an authorized maintenance window with idle uploads and verify the HTTPS route, ordinary direct PUT, File Drop and chunked uploads before reopening normal use.

## Renew the HTTPS certificate

The NAS keeps the signing key under `production/ca`. Distribute only the public root certificate, which was copied to `~/downloads/CloudDrive-CA.crt`. Verify its SHA-256 fingerprint through a trusted channel before installation. The reverse proxy mounts `production/tls` read-only. Keep its leaf key private. [Client certificate setup](clients.md#trust-the-server-certificate)

```sh
state="$HOME/.local/share/ee-clouddrive/production"
openssl x509 -in "$state/ca/root.crt" -noout -enddate -fingerprint -sha256
openssl x509 -in "$state/tls/server.crt" -noout -enddate -checkend 2592000
```

1. If the leaf expires within 30 days, issue a new leaf and key in a new private directory using the existing CA. Preserve the DNS name and server authentication extensions from `deploy/init_tls`. That script creates first-use directories and a new signing CA. Reserve it for first setup.
2. Verify the candidate using `openssl verify -verify_hostname cloud.example.invalid -purpose sslserver -CAfile` with the public root and candidate certificate. Compare the candidate certificate and key's public keys and check the new expiration date.
3. During a quiet window, keep a private copy of the working pair and install the new certificate and key as `production/tls/server.crt` and `production/tls/server.key`. Keep the key owner-readable only. Run `deploy/cloud production exec -T edge nginx -t` and then `deploy/cloud production exec -T edge nginx -s reload`. Complete a certificate-verified connection from another tailnet device. If the check fails, restore the working pair and reload the proxy. [Nginx reload behavior](https://nginx.org/en/docs/control.html)

If the CA itself is expiring, prepare a separate replacement and verify its fingerprint with device owners. Install the replacement trust certificate on the clients before switching the server leaf to the new CA.

## Encrypted backups

Restic keeps the private production repository under `CloudDriveBackup/repository` on the TEAM SSD. The backup runner has no network and mounts the app filesystem read-only. The SSD is independent of the application NVMe. The portable copy workflow is ready for an owner-approved drive. Record the repository password from `~/.local/share/ee-clouddrive/production/backup-repository-password` in an owner-controlled password manager. Keep a separate encrypted copy of the CA signing key.

The user timer starts daily at **4:15 AM Eastern**. It requires healthy services and a recent status sample with zero open upload collections. After Nginx drains admitted requests, the backup counts uploads again directly. If a collection appeared, the backup reopens the site and defers without disturbing the upload. Otherwise it pauses new cron scheduling, lets existing cron workers finish, and stops the writers before capturing the database and app data. Systemd attempts recovery as soon as the backup exits. The periodic status service also handles recovery after a host failure. Both check that the backup has released its lock before interpreting the last recorded phase.

Run the preflight after updating backup tools or investigating a deferred window. It takes the shared backup lock, checks the running services and idle sample, verifies the deployment tar in a private scratch directory, and opens the encrypted vault read-only. It exits before stopping any service, changing the backup journal or creating snapshots.

```sh
deploy/backup_production --preflight
```

```sh
systemctl --user list-timers ee-clouddrive-backup.timer
journalctl --user -u ee-clouddrive-backup.service -n 40
docker exec ee-clouddrive-backup /usr/bin/restic snapshots
```

Each new recovery set uses one run tag and three data snapshots, marked `database`, `files` and `deployment`. The deployment snapshot contains the active Compose and app source files, their Git base, the precise application image ID and the digest-pinned MariaDB and Redis references observed on the running containers. The backup confirms those containers still match before dumping the database. The backup job retains the custom application image in its own snapshot tagged `app-image-<sha256>`, which lets a restore load it without rebuilding it. Once verification passes, the job stores a separate `verified` receipt in the same encrypted repository, listing the exact three snapshot IDs, the runtime image ID, and the kind of repository check performed. The private `last-verified-backup.json` file also records the latest successful run. Automatic pruning is disabled.

The backup checks the DAV code in the running app and worker. For a guarded deployment, it reads both reviewed read-only binds, records `guard-runtime.tar` inside the deployment archive, and adds `dav_guard_sha256` to the receipt. It checks the active runtime again after reopening the site and reads back the archived guard before publishing that receipt. A mixed runtime or mismatched archive fails the backup and leaves the prior verified recovery point available. Stock recovery receipts omit the guard field and keep the same snapshot layout. [Restic backup](https://restic.readthedocs.io/en/stable/040_backup.html)

Use the SSD receipt when the system disk or its local status file is unavailable. Pick a receipt and use its exact snapshot IDs. A `structure` receipt records a successful metadata check. `all-data` records a full pack read. Older snapshots predate repository receipts. Compare their tags with the verified recovery sets in the development log before using them. [Restic backup and verification](https://restic.readthedocs.io/en/stable/040_backup.html)

```sh
docker exec ee-clouddrive-backup /usr/bin/restic snapshots --tag verified
docker exec ee-clouddrive-backup /usr/bin/restic dump RECEIPT_SNAPSHOT_ID /verified-recovery-set.json
```

To check every stored pack while Cloudey stays online, take the same lock as the backup job. If the lock is busy, wait for the active backup window to end before retrying. The stored receipt continues to record the check performed during its original run.

```sh
flock -n "$HOME/.local/share/ee-clouddrive/production/backup.lock" \
  docker exec ee-clouddrive-backup /usr/bin/restic check --read-data
```

To create a fresh recovery set with an `all-data` receipt, use the scheduled runner's full-read mode during an authorized quiet window with zero open upload collections. The web service reopens before the full repository read.

```sh
deploy/backup_production --verify-read
```

## Portable recovery copy

Use an approved removable drive with an existing writable filesystem that supports Unix permissions. Mount it directly on the NAS, note its exact mount path and filesystem UUID, and choose the verified run tag to copy. Create a separate local password file with mode 600 and keep its password in an owner-controlled password manager away from the removable drive. For a new repository, run the following from the project directory.

```sh
deploy/copy_production_recovery "$MOUNTPOINT" "$FILESYSTEM_UUID" "$PORTABLE_PASSWORD_FILE" "$RECOVERY_REFERENCE" --initialize
```

The copy checks the drive identity before writing, then uses a networkless Restic runner with a read-only mount of the primary repository. It locks out overlapping primary backup jobs and overlapping writes to the portable repository. Cloudey continues serving files. After an interruption or for the next recovery set, use the same command without `--initialize` once the repository exists. Wait for a successful exit and an `all-data` report before unmounting the disk and moving it off-site. The report follows a full read of the destination. Restic retains earlier recovery sets and the original encrypted receipt. For a guarded recovery set, the report also includes `dav_guard_sha256` after checking the archived guard against the receipt. [Restic copying and integrity checks](https://restic.readthedocs.io/en/v0.20.0/045_working_with_repos.html)

Use clean recovery media with Restic 0.20.0 and Python 3. Keep `portable_recovery.py`, `recovery_manifest.py` and `recovery_guard.py` together with the trusted recovery tools. Open the portable repository from an account with access to its private files. The NAS runner writes repository contents as root, so on a fresh machine the rescue administrator may need to run the verification from an administrator shell.

```sh
python3 -IB deploy/portable_recovery.py verify \
  --repository "$MOUNTPOINT/CloudDrivePortable/repository" \
  --password-file "$PORTABLE_PASSWORD_FILE" --reference "$RECOVERY_REFERENCE"
```

The report lists destination-local snapshot IDs for the database, files, deployment, runtime image and original receipt. Use each role’s `id` from the report when restoring on the portable repository. The `original` field matches the snapshot identity recorded by the primary repository. Use `restic dump` for `/database.sql`, `/deployment.tar` and `/app-image.tar`, and `restic restore` for the files snapshot into a new private directory. Proceed with the isolated restore instructions below. The verification requires only the portable drive and its password.

## Restore into an isolated project

Run [the production restore drill](../tests/production_restore_drill) from the repository to rehearse the newest verified receipt on this NAS. Pass `--initial` to use the first verified recovery pair. The drill matches the application image and verifies the expected NVMe device and available space before starting. It takes the backup lock while streaming the encrypted database and file archives into new subdirectories under `CloudDriveRecoveryDrills` on the NVMe volume. The clone uses an internal Docker network and a temporary loopback connection on port 18881. It verifies the synthetic Sony RAW through WebDAV and tests browser sign-in with the cloned QA account. The private result records archive revision and share counts so the absence of a test fixture is visible. The clone, its directories, and the small private evidence record remain after the drill stops.

If the receipt records a DAV guard, the drill verifies its archive and the reviewed file hashes against the recorded image before creating the clone. It seeds the base image and restores application data first, then mounts the recovered files read-only into the clone's web service and an isolated worker with scheduling paused. Both running roles must reproduce the archived guard before the loopback probe starts. The private result includes the verified guard digest. A receipt without a guard uses the stock image and must have no guard member in its deployment archive.

A separate [history and sharing recovery drill](../tests/history_share_recovery_drill) creates its own synthetic Nextcloud source and restores an encrypted database, data, configuration and deployment archive into a second internal stack. Run it with the images in `deploy/images.env` already cached, Compose and Restic installed, and 2.5 GiB free in `/dev/shm`. You can set `CLOUDDRIVE_COMPOSE` and `CLOUD_RESTIC_BIN` to the installed executables. The archive deliberately carries conflicting checkout image pins. The restore must select the recorded MariaDB and Redis pins, confirm the exact container image IDs and preserve authenticated access. The fixture service credentials stay in private scratch so both stacks can use them. The projects stop after the check and keep their files and evidence in memory until reboot.

The drill passed with the signed Nextcloud 35.0.4 image, MariaDB 11.4 and Redis 7.4 Alpine. Restic verified every encrypted pack and all four recovered artifacts. The clone recovered 139 database tables and served both synthetic revisions via authenticated DAV. It also restored the older revision with exact bytes, retained the displaced revision and enforced the original read-only share and password-protected link. The retained fixtures used 2.27 GiB in `/dev/shm`.

The [backend image recovery drill](../tests/recovery_runtime_drill.py) checks that a restore still uses the recorded MariaDB and Redis images when the checkout already contains different release pins. Run `python3 -IB tests/recovery_runtime_drill.py --restic /path/to/restic` with the reviewed backend images already available to the local Docker daemon. The test creates its own networkless, memory-backed services. It reads every pack in its encrypted repository, compares the decrypted SQL to the original dump, verifies the restored row, and checks that Redis starts empty and accepts a write. The services are stopped afterward and the owner-private scratch files remain in `/dev/shm`. This test covers the backend images and SQL recovery. The history and sharing drill covers the Nextcloud application and files.

Validated with MariaDB 11.4, Redis 7.4 Alpine and Restic 0.20.0. Both restored Docker image IDs matched the source containers despite conflicting checkout pins in the archive. The full encrypted repository check passed and the decrypted dump matched the source byte for byte.

On this NAS, the [backup interruption rehearsal](../tests/backup_recovery_stage.py) uses the existing `transfer-review` project and starts a dedicated loopback proxy on port 18884. It measures the final upload check, drains a worker, deliberately interrupts the synthetic backup, and verifies the restored site. It keeps the test data private and stops the test containers afterward.

1. Choose one consistent backup and verify its checksums. Create a new Compose project, fresh volumes and a private state directory with the matching image digests. Verify that every write target belongs to the drill. Use an internal test network and leave the tailnet route, production mounts and cron disconnected from the clone. The existing staging project can continue serving its own tests.
2. Restore `var/www/html` and `srv/clouddrive` to the new app volumes with their numeric ownership and modes. Start a fresh MariaDB instance in the drill and import the checked SQL dump into its local `clouddrive` database. Use the copied service credentials privately. Redis starts with an empty cache.
3. Set the clone's trusted host and overwrite URLs to the drill address. Keep third-party integrations, outbound notifications and automatic jobs inactive until the drill is configured. Start the app with the matching version. Check `occ status`, then open the clone for an isolated account check. Verify representative file sizes and hashes, versions, tags and shares. Record the restore duration, backup date and sample results. [Nextcloud restore procedure](https://docs.nextcloud.com/server/stable/admin_manual/maintenance/restore.html)
4. For a real incident, keep the affected volumes available for recovery. Reattach clients only after the owner approves the recovered endpoint and accounts. If the restored server is older than client data, preserve unsynchronized files and evaluate `maintenance:data-fingerprint` before reconnection. It can change conflict handling. Discarding copies or test volumes requires separate approval.

The files snapshot restores `/source/files`, `/source/html/config`, `/source/html/custom_apps`, `/source/html/themes` and `/recovery`. Reinstall the base web files from the matching application image, then restore those app subdirectories. For newer sets, find the custom image snapshot using the image ID from `deployment-info` in the deployment archive. Load it with `restic dump <image-snapshot> /app-image.tar | docker image load` from a trusted recovery environment. Verify the loaded image ID and use the MariaDB and Redis references in `deployment-info` when present. Legacy recovery sets rely on the archived `deploy/images.env`. For a legacy set taken during release preparation, confirm independently that those pins matched the live service when the backup ran before using it for rollback.

## Upgrade and roll back

1. Review release notes, supported upgrade paths and compatibility of enabled apps. Pin reviewed image digests in `deploy/images.env`. Rehearse the change on a verified isolated restore. Include client login, permission boundaries, background jobs, transfers and downloaded hashes in the rehearsal.
2. Take a fresh consistent backup before applying the production upgrade. Wait for transfers, stop the production edge and cron, and let the matching Nextcloud image handle its upgrade during container start. Review application logs and check `occ status` for completed migration. Follow the latest point release of the current major before each consecutive major upgrade. [Nextcloud Docker upgrade guidance](https://github.com/nextcloud/docker#update-to-a-newer-version) · [Upgrade sequence](https://docs.nextcloud.com/server/stable/admin_manual/maintenance/upgrade.html)
3. Recheck the private HTTPS route, real client sign-in, background jobs and a round-trip hash before reopening normal use. Record the previous and new digests with the results. If migration failed, retain those volumes and restore the pre-upgrade recovery point to fresh storage with its original image. Starting an old image against a database that already migrated risks corruption.

For a source-only Transfers release, test the app in a separate loopback project before updating the production checkout. The Apache image caches versioned JavaScript as immutable. After updating the source, increment Nextcloud’s existing `theming cachebuster` integer so browsers fetch the new JavaScript and CSS on their next visit. Verify production with the authenticated queue recovery test and the private HTTPS certificate. [Release check](../tests/queue_browser.py)

The production container reads the Git checkout for Transfers and NAS status. After each update, use the container's `www-data` account to confirm it can read the changed PHP, JavaScript and CSS files. Set mode 0644 on changed app source files that inherited a private shell umask. Credentials and host-only state belong outside the app source directories.

For the quota readout, the [isolated browser check](../tests/transfer_quota_stage.py) verifies separate user quotas, shared destinations, and unavailable or delayed requests. The [live release check](../tests/transfer_quota_live.py) expects a dedicated 64 MiB QA account, room alongside the starter files, and the existing private loopback bridge. It checks the served source hashes and retains its synthetic file and evidence.

For folder reattachment, run the [folder resume check](../tests/transfer_folder_resume.py) against the isolated folder-picker project with a dedicated `qa-folder-resume-` account. It interrupts a transfer after confirming part one, rejects a modified original and verifies that the exact folder resumes only the missing part. The `--live` check uses a dedicated `qa-folder-resume-live-` account and the private loopback bridge. It verifies the deployed modules and checksums after a normal two-file upload from a reattached folder.

The [parallel upload check](../tests/transfer_parallel_stage.py) uses a dedicated `qa-parallel-` account on that profile. It holds two uploads open, pauses one, resumes it into a name conflict and verifies the downloaded bytes. For a source-only release, run it with `--live`, a dedicated `qa-parallel-live-` account and the private loopback bridge. It verifies the private certificate, compares the JavaScript served by the NAS with the reviewed checkout, and retains four small fixtures in the test account. Disable the QA account after the check.

The [connection retry check](../tests/transfer_network_retry_stage.py) uses a dedicated `qa-reconnect-` account in the same profile. It drops the second chunk after the server confirms the first, restores the browser connection and checks which chunks are sent. A second fixture verifies that an explicit pause survives reconnection. A third verifies timed backoff when the browser appears online. The `--live` check expects a `qa-reconnect-live-` account and the private loopback bridge. It verifies the served modules and downloaded SHA-256 checksums and retains three synthetic files. Disable the test account afterward.

When adding a PHP route, use an idle window to reload the Apache workers after publication. Nextcloud can retain compiled routes in the web workers' APCu cache for an hour. Use `python3 -IB deploy/publish_status.py --require-idle-uploads` and verify the backup job is inactive. Then run `docker exec --user 0 ee-clouddrive-production-app-1 apache2ctl -k graceful` and verify the new route on the private HTTPS endpoint. [Nextcloud route cache](https://github.com/nextcloud/server/blob/v35.0.4/lib/private/Route/CachingRouter.php)

For folder-picker changes, verify destination permissions and the chosen upload path in the [isolated browser regression](../tests/folder_picker_stage.py). It expects a loopback-only Cloudey fixture on port 18885 with the Transfers app enabled and the first-run wizard disabled, matching the live interface. The [live smoke test](../tests/folder_picker_live.py) uses a dedicated `qa-picker-live-` account, private QA evidence and the [loopback Tailscale bridge](../tests/tailnet_bridge.py). The smoke test retains its small synthetic file and checks the NAS certificate before opening the browser.

The [cancellation regression](../tests/queue_cancel_recovery_stage.py) runs only on the isolated port 18885 fixture with a `qa-cancel-` account. In that fixture's Apache virtual host, deny every DELETE before it reaches Nextcloud. The test verifies the guard against an absent path before queueing a file. It simulates cleanup responses in the browser and checks through DAV that the actual staged chunk survives.

```apache
RewriteEngine On
RewriteCond %{REQUEST_METHOD} ^DELETE$ [NC]
RewriteRule ^ - [F,L]
Header always set X-CloudDrive-QA-Delete "blocked"
```

[The final acknowledgement regression](../tests/queue_verify_assembly_stage.py) uses the same guarded fixture with a dedicated `qa-verify-` account. It discards the final response after Nextcloud writes the file. Verification hashes up to 64 MiB per request on the server and matches the browser's stored chunk checksums against an owned, readable local file. It verifies the exact file ID, ETag, and byte count across requests. A missing file, mismatching bytes, incomplete journal, or unsupported storage leaves the item in review. Verification does not write to the destination or resend an upload. The live Transfers smoke test also discards a synthetic upload's acknowledgement and verifies the result over private HTTPS. [Nextcloud Files API](https://docs.nextcloud.com/server/stable/developer_manual/basics/storage/filesystem.html)
