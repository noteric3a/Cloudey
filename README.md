# Cloudey

Cloudey is a private Nextcloud deployment with an isolated filesystem on the NAS NVMe volume. Connect Tailscale and trust the private CA before opening the site. Use the hostname configured for your deployment. Links here use `cloud.example.invalid` as an example.

- [Local setup and contributions](CONTRIBUTING.md)
- [Development log](DEVELOPMENT.md)
- [Phone and desktop clients](docs/clients.md)
- [Operations and recovery](docs/operations.md)
- [Acceptance matrix](docs/feature-validation.md)

On an iPhone or iPad, use Safari to add Cloudey to your Home Screen. [Install Cloudey](https://cloud.example.invalid:9445/apps/ee_cloud_transfers/install)

Create a separate Nextcloud account for everyday use and set its quota for the available storage. The generated owner password can be read in a private NAS terminal when provisioning that account.

```sh
cat ~/.local/share/ee-clouddrive/production/owner-password
```

Use the account menu’s security settings to set a new password and enrol a two-factor authenticator.

The `clouddrive-admin` account manages Cloudey and its NAS dashboard. Its initial password is stored in `~/.local/share/ee-clouddrive/production/admin-bootstrap`.

## Files, photos and transfers

- Open [Files](https://cloud.example.invalid:9445/apps/files/) to organize your folders, recover deleted files and manage sharing.
- Put photos under `Photos`, then open [Memories](https://cloud.example.invalid:9445/apps/memories/) to browse them by capture date.
- Use [Transfers](https://cloud.example.invalid:9445/apps/ee_cloud_transfers/) to upload files or folders with progress and pause controls. Select **Browse folders** to pick an existing destination, or type a path to create a new one. After closing the page, open it in the same browser profile and choose the original file when prompted. The browser keeps queue details and confirmed chunk information between visits.
- Keep the Transfers tab open when an upload shows **Waiting to reconnect**. Cloudey retries a connection failure and reuses the chunks it already confirmed. Choose **Pause** to stop automatic retries or **Retry now** to try the route immediately.
- When several uploads from the same original folder need their files again, use **Choose original folder** in the upload queue. Select the same folder and start the uploads. Cloudey matches relative paths so files with the same name in different subfolders stay separate.
- **My files** in Transfers shows how much of your account quota is available and refreshes after uploads. Shared folders can have their own storage limits.
- If the connection drops while cancelling an upload, reopen **Transfers** in the same browser and choose **Finish cancellation** on the pending item.
- If Transfers asks you to **Confirm upload** after a disconnect, choose **Verify upload**. Cloudey checks the destination contents on the NAS. A matching file shows **Verified contents**. If the file differs or the browser is missing its upload checksums, inspect the destination in **Files** before trying a new upload.
- Before starting an upload, use **Check duplicates** to look for identical contents in files you own. A match links to the existing file. You can cancel the queued copy or upload it to the new destination. A filename claimed while an upload is in progress gets a numbered copy on the NAS.
- The administrator can check drives, storage, active transfers, the last verified recovery point and recent backup attempts under [NAS status](https://cloud.example.invalid:9445/settings/admin/ee_nas_status).

## Operator commands

Run from this checkout after provisioning the profile.

```sh
deploy/cloud production ps
deploy/cloud production exec -T -u www-data app php occ status
deploy/cloud stage ps
```

Use the staging profile for installation and recovery drills. It listens on the NAS loopback address at port 18880 with separate credentials and disposable storage. Production uses an external Docker volume with explicit subpaths. Docker refuses a missing subpath. App state, secrets and certificates live outside the repository in the operator’s private state directory.

See [Nextcloud’s Docker documentation](https://github.com/nextcloud/docker) and the [Nextcloud administration manual](https://docs.nextcloud.com/server/stable/admin_manual/).
