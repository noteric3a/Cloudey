# Browser inactivity verification

Nextcloud checks its server-side session lifetime when a request arrives. Its Web UI heartbeat can renew that session while a tab is open. The independent `auto_logout` option measures inactivity in the browser and issues a normal logout request, including when recent background requests have kept the server session valid. A remembered login can transparently establish a new session after expiry. [Nextcloud session settings](https://docs.nextcloud.com/server/stable/admin_manual/configuration_server/config_sample_php_parameters.html#session-lifetime) · [Browser heartbeat and idle timer](https://github.com/nextcloud/server/blob/v35.0.4/core/src/session-heartbeat.ts)

## Reproduce on the isolated review profile

Start the existing transfer-review app, database, and cache on loopback port 18883, then run `tests/session_expiry_review.py` using the CloudDrive Playwright environment and a private credential file for a dedicated `qa-session-review-` account. The test accepts only the transfer-review container and its expected loopback binding. It temporarily sets the timeout and browser flags in that profile, creates one synthetic private file, and restores the exact original configuration bytes. It uses Nextcloud's strict session check with `session_relaxed_expiry=false` and disables remembered login for the experiment.

The first phase disables the heartbeat and waits past a short server idle limit. It checks that the old session cannot read the private file and that opening Files again shows sign-in. The second phase leaves the heartbeat enabled, waits beyond the configured server lifetime, and verifies a real heartbeat response and a still-authenticated file read. Nextcloud 35.0.4 enforces a minimum 60-second heartbeat interval, so this phase uses a 65-second session. The last phase enables browser auto-logout, confirms a background read partway through the idle period, and then checks the browser's transition to sign-in and loss of private-file access. The test allows the authentication traffic under test and blocks other background tab requests during the idle interval.

## Observed on Nextcloud 35.0.4

| Setting | Result |
| --- | --- |
| 10-second lifetime with heartbeat and browser auto-logout disabled | The private file returned HTTP 401 after 12.0 seconds of inactivity. Navigating to Files displayed sign-in. |
| 65-second lifetime with heartbeat enabled and browser auto-logout disabled | The heartbeat returned HTTP 200 at 58.9 seconds after the idle measurement began. At 69.0 seconds the private file still returned HTTP 200 with the original bytes. |
| 12-second lifetime with heartbeat and browser auto-logout enabled | A background read returned the original bytes at 7 seconds. The browser displayed sign-in at 12.1 seconds, and the old session's private read returned HTTP 401. |

The review services were stopped after the saved baseline configurations matched the restored bytes.
