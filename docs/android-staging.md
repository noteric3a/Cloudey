# Android staging acceptance

The native Android test uses the official Nextcloud 35.1.1 app, build 350010190, on an isolated Android 16 (API 36) emulator. The test guest uses KVM, a read-only Android SDK, and its own private build and test storage under the `CloudDrive` directory on the NVMe volume. Its container has no network interface beyond loopback and publishes no ports. A private Unix socket connects emulator loopback port 18880 to the existing NAS staging listener. Android Debug Bridge reverse forwarding exposes the same port inside the test phone. [Official Android release](https://github.com/nextcloud/android/releases/tag/35.1.1) · [Android local-server forwarding](https://developer.android.com/develop/ui/views/layout/webapps/access-local-server)

## Verified on the NAS

- Verified the official APK's SHA-256 and signing certificate before installation. Android reported version 35.1.1 after installing the APK.
- Started sign-in from the native app, signed in with a fresh synthetic staging account, granted access in Android Chrome, and returned to the native file list.
- Downloaded a staging text fixture and verified its SHA-256. Disconnected its only staging route, enabled airplane mode and opened the downloaded copy from the native app.
- Opened Android's system share sheet from the cached file. The sheet showed one file with the expected name. The run ended this action at the chooser.
- Selected two generated PNGs in Android Files and chose Nextcloud from the system share sheet. The official client received the multi-file share and uploaded both files to the chosen `/Mobile QA/Inbound Shares` staging folder. The folder contained exactly the two original filenames. Both uploaded files and both sources still matched their SHA-256 checksums. [Android Sharesheet](https://developer.android.com/develop/ui/compose/sharing/send)
- Used the native upload picker to upload a generated PNG while keeping its source. Retrieved the uploaded file from `/Mobile QA` and verified its SHA-256.
- Configured Android's **Only upload on unmetered Wi-Fi** for the camera folder and added a synthetic PNG through Android's media scanner. Staging stayed reachable on validated metered Wi-Fi and the app left the fixture off the server. After unmetered Wi-Fi returned, two automatic attempts reported no HTTP response. The exact PNG later appeared under `/InstantUpload/Camera` after the app was reopened.

Android's normal Internet check cannot leave this isolated guest. The run used the guest's captive-portal testing setting to validate its simulated Wi-Fi while the container stayed disconnected from the Internet. Metering and validation were verified through Android's reported network capabilities.

## Camera-folder upload in the background

A separate run used validated unmetered Wi-Fi with Nextcloud allowed to run in the background. After the Android launcher came to the foreground, a fresh 31,969-byte PNG was added to `DCIM/Camera` and indexed by Android MediaStore. At 0.3 and 4.5 seconds into the observation, the staged file was absent. The file appeared under `/InstantUpload/Camera` and matched its SHA-256 at 8.8 seconds. Android recorded HTTP 201 and an upload completion. Its launcher stayed foreground throughout the check, and the Android event log showed no Nextcloud foreground resume after the fixture was added.

### Automatic retry after a transfer failure

On the same validated unmetered Wi-Fi, Android indexed a new 37,822-byte Camera-folder PNG while the launcher was foreground. The private relay interrupted the fixture's first upload after forwarding 16,384 request-body bytes. At 8.8 seconds into observation, Nextcloud had logged a native upload failure and staging still returned HTTP 404 for the final name. The relay then restored the route for that fixture.

Android logged the scheduled rescan at 823.17 seconds after fixture injection began and HTTP 201 at 823.93 seconds. The staged file matched the original SHA-256 at 825.8 seconds into observation, 817.0 seconds after the fault was released. The original file remained intact. The launcher stayed in the foreground, and Android recorded zero Nextcloud foreground resumes during the test. The run used the app's natural periodic rescan through Android WorkManager. [Nextcloud Android auto-upload scheduling](https://github.com/nextcloud/android/blob/35.1.1/app/src/main/java/com/nextcloud/client/jobs/BackgroundJobManagerImpl.kt#L516-L524) · [Android periodic work scheduling](https://developer.android.com/reference/androidx/work/PeriodicWorkRequest)

## App lock and interrupted native upload

- Enrolled an emulator-generated fingerprint and used it to unlock Android's device lock. The Nextcloud app's **Device credentials** setting separately prompted for verification after relaunch. The downloaded text preview stayed hidden until the simulated fingerprint was accepted, then opened in airplane mode with the staging route disconnected. This covers the Android and Nextcloud lock integration under emulation. [Android emulator fingerprint controls](https://developer.android.com/studio/run/emulator-console)
- Interrupted the official Android app's upload of a 262,144-byte fixture after 16,384 bytes of the request body reached staging. The final filename returned HTTP 404, and the app listed the transfer under **Failed/pending restart**. After restoring the same route, tapping the failed row retried the upload. The app listed it under **Completed**. SHA-256 matched at the server and on the original local file. Byte-level resume remains unverified.

## Keep both files after an Android upload conflict

An independent WebDAV session created a text file in a new staging folder. The official Android app tried to upload a different local file under the same name while online. The server original still matched its SHA-256, and the app posted **File upload conflict**. In **Resolve conflict**, both **Local file** and **Server file** were selected before confirming. Android uploaded a numbered copy. The original on staging and the local source on Android still matched their initial SHA-256 checksums, and the numbered copy matched the local source. The private test relay was configured to refuse writes to the generated original. It saw no such write attempt. [Nextcloud Android conflict controls](https://nextcloud.com/blog/nextcloud-for-android-3-11-0-brings-better-auto-upload-and-over-160-other-improvements/)

### Conflict after an offline upload

A second file showed **Pending operation** with airplane mode enabled and the staging route disconnected. While it waited, the separate WebDAV session created a different file at the same path. After Wi-Fi and the staging route returned, Android’s WorkManager deferred an early test invocation until its scheduled run. The app had reported the conflict by 11 minutes and 49 seconds after creation of the competing server file. Selecting both versions produced the numbered copy 12 minutes and 15 seconds after that creation, including time to confirm the dialog. The staging original, phone source and numbered copy all matched their respective hashes. The relay saw no attempt to write to the original. [Nextcloud Android offline worker scheduling](https://github.com/nextcloud/android/blob/35.1.1/app/src/main/java/com/nextcloud/client/jobs/BackgroundJobManagerImpl.kt#L425-L442)

## Folder cache and reconnect

The folder row’s **Sync all** action cached three files at the root and at two nested depths. Each cache file matched the staged SHA-256. With airplane mode enabled and the private staging route disconnected, the app preserved the folder hierarchy and opened all three text previews. [Android client’s nested sync operation](https://github.com/nextcloud/android/blob/35.1.1/app/src/main/java/com/owncloud/android/ui/helpers/FileOperationsHelper.java#L905-L929)

A fourth file was added to the nested staging folder while Android was offline. The open folder listed it automatically after reconnection. Its contents became available offline after a second **Sync all**. The four staged and Android cache hashes matched, and the new file opened during a second offline check.

## Direct user sharing with view-only access

From the official Android client, a synthetic folder owner opened the folder’s **Sharing** tab, searched for a second staging account under **Add users and teams**, and selected the matching person. The sender chose **View only**, enabled **Allow download and sync**, and tapped **Send share**. Use the **View only** preset for this workflow. In this build, the **Custom permissions** form refused to continue with only **Read** selected.

The server’s OCS Sharing API recorded one direct share with permission bitmask `1` (read). The recipient’s authenticated OCS listing showed that same share, and a WebDAV download from the recipient’s mounted folder matched the SHA-256 of the original. A WebDAV upload to a fresh name in the shared folder returned HTTP 403. The name remained absent when checked as the owner, whose original still matched its SHA-256. This run used a native sender and an independent protocol client for the recipient. The share, fixture and synthetic accounts remain on staging. [Nextcloud OCS Sharing API](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/OCS/ocs-share-api.html)

## User CA and native HTTPS sign-in

The isolated emulator connected to `https://localhost:18880` through a private QA relay. A one-day QA root and leaf covered localhost. The guest received the public root certificate and the signing keys stayed outside its mounts. The relay forwarded requests to the existing loopback staging service and normalized staging's absolute login and grant URLs to the QA HTTPS origin. [Android network security configuration](https://developer.android.com/privacy-and-security/security-config)

1. The official client reported an untrusted certificate. The test declined the app's certificate exception.
2. Android listed the QA root under **Trusted credentials → User** after system installation. The official client then started Login Flow v2 through HTTPS, and Android Chrome marked the approval page secure. [Nextcloud Login Flow v2](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/LoginFlow/index.html)
3. A separate synthetic staging account signed in and explicitly granted device access. The browser grant returned HTTP 200 and the native app obtained its device credential through HTTPS polling.
4. The native app listed the account's private folder. The downloaded fixture matched the source SHA-256.

## Retained test evidence

The setup helper, Android guest and local relay are stopped. The test account, guest storage and diagnostics remain private. The QA directories are separate from the live site's application, files and database paths. The Android APK was verified with the SDK signer utility against the published asset SHA-256 and signer certificate below.

| Verification | SHA-256 |
| --- | --- |
| Android release asset | `a0cce016bb5dde8e0973cc30a1a3d5702c121e09d88eeaa654e5bf79347cca5c` |
| Android APK signer certificate | `fb009522f65e25802261b67b10a45fd70e610031976f40b28a649e152ded0373` |
| Downloaded test text | `4537e174123bdd23dea4e0c1ab44a9c9ab65f73038d353f9126b32321f8f3aee` |
| Manually uploaded test PNG | `707e39cbbd4320e5baba66599088a2e683d1898c3949c406e574c9a79a1a267b` |
| Camera-folder test PNG | `0fdf3c18c0685d48ec27ea04ac3f8cc9f979e0887dacec8889030f49f2b589ec` |
| Camera-folder PNG uploaded in the background | `ce167b231149d427a98d689e9c74942e08cff3321b66216ece02d60f4a851ae1` |
| Camera-folder PNG retried automatically in the background | `1413bad35a121a852755fdb58436ad2b2b4c72de9b177b6d7f4fc8cd8c86d988` |
| Interrupted and retried native upload | `7a3262fdb4f0df6989b00260c7bdbac43f347ef981ccf8a545557231ab638d12` |
| Remote original preserved after an Android upload conflict | `1587e594a8ad58e9b8e6d6e2e63ede28955b2e57f14e13f0c55bd1dceb87c32a` |
| Android source and numbered upload after the conflict | `cd8a10d28f6ddf4c0e7db84acf5ef15d5a1aac501c6a8344b6603c4ff6bfc7da` |
| Remote original preserved after a queued Android upload conflict | `b61e8b57f8294d39b63ad52cd63f3e0f0fdbfe1a6e4b792e8f6324341c28cfbe` |
| Android source and numbered copy after the queued conflict | `53eebd47264500a5e8795fcfa25edb34f42682a17081c839d22731f72377a495` |
| Root folder note cached offline | `3cb462f8b66093d075a3e508cf3d3b3fe75fb95a84a07f6ea84f93112b9e8486` |
| First-level nested note cached offline | `0654e5e9321cd96024ee28304547c5bec3b8d3ae05260de36bab439cd2183770` |
| Second-level nested note cached offline | `67de46804fc20b069d7c987cc6f7bb3d9d48ce05cfa132ac508d6469174c41ea` |
| New nested note cached after reconnect | `f2258385b9624b30a0bd96e9e39b1405d1a1f5ff71cdaef931d489618a0bacf2` |
| Native HTTPS downloaded text | `62ae07b150c9886a317690c90e60f4890aba117c5b2ca02ddb620a644f31de81` |
| First PNG shared from Android Files | `090c31c89d91ff39b5af4f6b11bb51a666c8c195f24eeae6ab57324c88cd08f5` |
| Second PNG shared from Android Files | `566f8db96ae07679d2fea2c671bb94eac6a39c72a2572b8840406ec51786aa70` |
| Text downloaded by the view-only folder recipient | `05208f22053aafbde6e6dee115584542e6dae08f39ae83c3f189f092250c9959` |

For device acceptance, verify the NAS certificate on the Android phone, connect through Tailscale away from home and repeat the sign-in, biometric and media workflows. Physical camera behavior and background scheduling vary by device and Android power settings. [Cloudey client setup](clients.md)
