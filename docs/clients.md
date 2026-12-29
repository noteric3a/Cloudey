# Cloudey on your devices

Connect Tailscale on the device you want to use. Open [Cloudey](https://cloud.example.invalid:9445/) in a browser before adding it to an app. Use the full address, including port 9445, and sign in with your Cloudey account. Complete two-factor authentication if prompted. The apps can connect from home, another Wi-Fi network or cellular data over Tailscale.

## Trust the server certificate

Cloudey uses the [NAS’s private CA certificate](../../CloudDrive-CA.crt). Connect Tailscale, then copy the certificate from the NAS in a trusted SSH session.

```sh
scp cloud-owner@nas.example.invalid:downloads/CloudDrive-CA.crt .
openssl x509 -in CloudDrive-CA.crt -noout -sha256 -fingerprint
```

The December 28 certificate has SHA-256 fingerprint `4F:FD:2C:DD:0B:6C:DB:C8:EF:B0:74:2E:B4:19:BC:CE:45:2E:C6:79:6E:34:34:F6:65:F1:8B:E4:1B:BC:10:3A`. Import the certificate after verifying the fingerprint. Use the full Cloudey address after installation. If a certificate warning persists, ask the NAS owner to verify the certificate and date.

- **iPhone and iPad** · Install the verified certificate profile. Open **Settings → General → About → Certificate Trust Settings** and enable full trust for the verified CA. [Apple’s certificate instructions](https://support.apple.com/en-us/102390)
- **Mac and Windows** · Import the verified CA into the computer’s trusted certificate store. On a managed computer, have its administrator install it.
- **Android** · Install the verified CA through the device’s security and credentials settings. Certificate handling varies by app and Android version. Check the browser and the Nextcloud app before enabling uploads.

## Add Cloudey to your Home Screen

On an iPhone or iPad, connect Tailscale and open your deployment’s install page in Safari. Use **Share → Add to Home Screen**, enable **Open as Web App** if offered, and tap **Add**. Open Cloudey from the new icon and sign in with your existing account. [Cloudey install page](https://cloud.example.invalid:9445/apps/ee_cloud_transfers/install) · [Apple’s Safari guide](https://support.apple.com/guide/iphone/bookmark-a-website-iph42ab2f3a7/ios)

Linux WebKit verified the signed-out install page at 390 and 320 CSS pixels, the standalone manifest and touch icon, and the launch path to normal sign-in. Home Screen installation and launch still need a physical iPhone or iPad check. The native app below provides automatic camera uploads and offline files. [Browser regression](../tests/web_app_entry_browser.py)

## iPhone and iPad

1. Install the official app, add your server and approve the sign-in. [Nextcloud for iPhone and iPad](https://apps.apple.com/us/app/nextcloud/id1125420102)
2. Open **Auto upload** in Nextcloud. Choose a folder such as `Photos/Camera Uploads/iPhone`, allow Photos access and enable automatic upload for the media you want. Use full Photos access for the entire camera roll. Turn on **Wi-Fi only** and leave any option to remove originals from the phone switched off. Start with a small set of files and confirm they open on the server. [Nextcloud iOS release notes](https://github.com/nextcloud/ios/releases)
3. Open the menu beside a file or folder and make it available offline. Open it once offline within Nextcloud to confirm. Enable **Touch ID or Face ID** in the app’s passcode settings if desired. Test the Apple Files location separately if you use the app passcode, since it can restrict Files integration. [Nextcloud app features](https://apps.apple.com/us/app/nextcloud/id1125420102)
4. Send a file from **Photos → Share → Nextcloud**, or open a stored file’s **Share** menu to grant access. A link on this server needs a recipient with Tailscale access. Give recipients only the permissions they need.

Keep the app open for the first large upload and check **Transfers** before relying on the backup. iOS schedules later background work based on network, power and activity. A file can wait after a disconnect or while background work is deferred. Reconnect Tailscale, check **Transfers** and retry an item if it stays paused. [Background upload behavior](https://github.com/nextcloud/ios/issues/3838)

## Android

Install the official app and sign in. Open **Auto upload**, select the camera folder and choose a destination such as `Photos/Camera Uploads/Android`. Enable **Only upload on unmetered Wi-Fi** for that folder. Allow the requested media access. Android battery restrictions can delay the background worker. Check **Uploads** after switching networks or after a failed upload. [Nextcloud for Android](https://play.google.com/store/apps/details?id=com.nextcloud.client) · [Android upload behavior](https://github.com/nextcloud/android/issues/17828)

Use a file’s menu to download it for offline use. For a complete folder, open the menu beside its name, choose **Sync all**, and confirm the download. A folder can list new files after reconnecting. Run **Sync all** again to cache the latest contents before going offline. To import files from Android Files, select one or more files, tap **Share → Nextcloud**, choose the destination folder, and tap **Upload**. For continuous two-way folder sync, use the desktop client. [Nextcloud sync guide](https://docs.nextcloud.com/server/stable/user_manual/en/files/desktop_mobile_sync.html)

To give someone read-only access to a folder, open its **Sharing** tab, tap **Add users and teams** and select their Nextcloud account. Choose **View only**, enable **Allow download and sync** if they should be able to save a copy, and tap **Send share**. Ask the recipient to sign in through Tailscale and open the shared folder in their file list. [Nextcloud sharing guide](https://docs.nextcloud.com/server/stable/user_manual/en/files/sharing.html)

If Android reports an upload conflict, open **Resolve conflict** and select both **Local file** and **Server file** to keep the two versions. The Android client gives the incoming copy a numbered name. A file queued offline can wait for Android’s scheduled upload check after reconnecting. [Android staging results](android-staging.md#keep-both-files-after-an-android-upload-conflict)

The native staging client on Android 16 passed sign-in, checksum-verified uploads and offline preview. Android Files shared two images into a chosen Nextcloud folder, and both uploads retained their names and exact bytes. One camera upload waited through the metered interval. The background worker uploaded a new photo on unmetered Wi-Fi and, in a separate trial, automatically retried an interrupted upload about 14 minutes after the interruption ended. Both ran with Android's home screen visible. In an isolated HTTPS test, the app rejected the untrusted certificate, then accepted the public CA installed in Android and downloaded the exact test file. Repeat the camera, power management, biometric and production Tailscale checks on a physical phone. [Android staging results](android-staging.md)

## Mac and Windows

- **Mac** · Install the current macOS client, add your server and open the Nextcloud location under **Finder → Locations**. Open a cloud item to fetch it on demand. Choose **Keep Downloaded** for files or folders you need offline. Look for the File Provider setting under your account if the location is missing. [Installer](https://nextcloud.com/install/#install-clients) · [Finder integration](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/macosfileprovider.html)
- **Windows** · Install the desktop client, add your server and select **Use virtual files instead of downloading content immediately** when the setup wizard offers it. Open a cloud item in File Explorer to fetch it. Use the availability controls to keep selected items available locally. [Installer](https://nextcloud.com/install/#install-clients) · [Desktop client controls](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/usage.html)
- **Selective sync** · For a classic sync folder, use the account menu’s **Choose What to Sync** control to select folders. Start with one small folder and give Nextcloud its own local directory. [Folder selection](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/usage.html)
- **Conflicts** · When the client flags a conflict, compare the server version and the local file with **conflicted copy** in its name. Save any combined edits as a separately named file, confirm it syncs and keep both originals until you have verified the contents. [Conflict recovery](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/conflicts.html)

## Verify on your devices

Use a small test folder and generated photos or files. Keep the originals while checking uploads. Record the device OS, app version and result for each test.

| Device | Check | Pass condition |
| --- | --- | --- |
| Physical iPhone or iPad | Lock the screen after taking a test photo with Wi-Fi-only enabled. Switch between cellular and Wi-Fi. | Upload waits for Wi-Fi and appears once after the app is allowed to run. Face ID prompts when enabled, an offline file opens, and a share reaches the intended account. |
| Android phone | Auto-upload a test photo, interrupt connectivity and reconnect on unmetered Wi-Fi. | Transfer completes with one readable copy. A file synced for offline access opens in airplane mode. |
| Mac | Open a cloud-only file from Finder, pin it and test it with Tailscale disconnected. | Opening fetched the file. The pinned copy opens offline and edits appear on the server after reconnection. |
| Windows | Fetch a virtual file and make different edits from a disconnected client and the web. | The client flags a conflict and both edits remain available for comparison. |

## Linux desktop staging check

The official Nextcloud 35.0.7 command-line client passed two-way file sync, selective sync and conflict recovery on the isolated Nextcloud 35.0.4 staging service. SHA-256 checks verified the uploaded and downloaded files and both independently edited versions after the conflict. Each run retains a synthetic staging account and its local fixtures. The command-line workflow covers the desktop sync engine. Use the device matrix above to check Finder File Provider, Windows virtual files and mobile behavior. [Nextcloud command-line client](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/commandline.html)

From this repository on the NAS, run the check with a compatible `nextcloudcmd` and its exclusion list. Use a new owner-only workspace outside the repository. [Staging regression](../tests/desktop_sync_stage.py)

```sh
python3 tests/desktop_sync_stage.py \
  --nextcloudcmd /usr/bin/nextcloudcmd \
  --exclude-list /etc/Nextcloud/sync-exclude.lst \
  --workspace "$HOME/.local/share/ee-clouddrive/stage/qa-desktop-$(date +%Y%m%d%H%M%S)"
```

For an unpacked Ubuntu 24.04 client, point `LD_LIBRARY_PATH` and `QT_PLUGIN_PATH` at the private extracted library and Qt plugin directories. The NAS staging run used [the signed Nextcloud developers PPA](https://launchpad.net/~nextcloud-devs/+archive/ubuntu/client) and matching Ubuntu dependencies extracted with `dpkg-deb -x`.

### Linux HTTPS and reconnect acceptance

A separate Nextcloud 35.0.7 command-line run used a synthetic account on Nextcloud 35.0.4 staging. A temporary relay on loopback presented a one-day certificate for `localhost`. Only the sync client saw the QA root certificate, mapped read-only into its CA directory through a private Linux mount namespace. The host trust store stayed unchanged. [Qt TLS verification](https://doc.qt.io/qt-6/qsslsocket.html)

| Check | Observed result |
| --- | --- |
| Connect without the QA root | The client rejected the issuer before the relay received any HTTP requests. |
| Trust the root and connect by IP | The client rejected the name mismatch before any HTTP requests. |
| Trust the root and connect as `localhost` | An upload and a download both matched their original SHA-256 checksums. |
| Stop the relay and run sync | The client reported connection refused. Local files stayed intact, and the new local file remained absent on staging. |
| Start the relay again and run sync with the same profile | The file created on the desktop during the outage reached staging, and the new staging file reached the desktop. Both matched their original SHA-256 checksums. |

`nextcloudcmd` runs once per invocation. This check verified recovery on the next run. The desktop GUI’s automatic retry, macOS Finder, Windows virtual files and iOS still require their own acceptance checks. The temporary relay is stopped and the staging fixtures were retained. [Nextcloud command-line client](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/commandline.html)

### Resolve a conflict in a shared folder

Two independent Linux Nextcloud 35.0.7 command-line profiles synced the same folder on Nextcloud 35.0.4 staging. One account owned the folder. A direct share let the other account read, edit and create files. Each client changed the same starting revision between sync runs. The owner synced first, then the collaborator synced and received the owner’s revision at the original filename. The collaborator’s edit stayed intact in a local **conflicted copy**. [Nextcloud conflict handling](https://docs.nextcloud.com/server/stable/user_manual/en/desktop/conflicts.html)

The collaborator saved both edits together under a new filename and synced it. The owner received the exact combined file. SHA-256 checks verified both original edits and the combined copy. For a real conflict, keep both revisions available until the other person confirms that the separately named resolution has arrived. This test covers the shared-folder sync engine on Linux. It leaves Finder, Windows Explorer and iOS behavior to their device checks.

Run the [staging collaboration check](../tests/desktop_collaboration_stage.py) with the same client and exclusion-list options as the single-client test. Use a fresh workspace. The check creates two synthetic staging accounts and retains their fixtures.

```sh
scratch=$(mktemp -d /dev/shm/cloudey-desktop.XXXXXXXX)
python3 tests/desktop_collaboration_stage.py \
  --nextcloudcmd /usr/bin/nextcloudcmd \
  --exclude-list /etc/Nextcloud/sync-exclude.lst \
  --workspace "$scratch/collaboration"
```
