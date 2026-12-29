# Nextcloud Music sidebar compatibility

The Music 3.3.1 Files player can play WAVs on Nextcloud 35.0.4. Its playlist sidebar fails during initialization. Nextcloud 33 removed the old Files sidebar API, and Nextcloud 35.0.1 restored the `OCA.Files.Sidebar` namespace for shared state. Music 3.3.1 interprets that namespace as the legacy API and attempts to use its absent `Tab` constructor and `open` method. [Nextcloud 33 developer notes](https://docs.nextcloud.com/server/stable/developer_manual/release_notes/previous/upgrade_to_33.html) · [Music issue 204](https://github.com/nc-music/music/issues/204)

Music's maintainers fixed both calls in commit `294b1cc2c26e8342ff1bd5de6e3a9c6592487069`. The fix uses the Files v4 sidebar where available and initializes the legacy tab only for servers below version 33. The app store currently lists 3.3.1 as its latest signed release for Nextcloud 35. Once a signed release includes this commit, update staging through the Nextcloud app updater, verify the installed version and `occ integrity:check-app music`, and run `tests/music_sidebar_stage.py` without `--candidate`. Promote the same signed release after those checks pass. [Upstream fix](https://github.com/nc-music/music/commit/294b1cc2c26e8342ff1bd5de6e3a9c6592487069) · [Music App Store releases](https://apps.nextcloud.com/apps/music)

## Staging comparison

Use a dedicated stage QA account and the existing CloudDrive Playwright environment. The test uploads two generated silent WAVs and a local M3U8 playlist. It checks inline playback, opening the playlist sidebar from the player, playback of the second selected track, JavaScript errors, and preservation of all three originals.

To compare with the prerelease fix, build in a fresh directory using the v3.3.1 source at `ca7f8426bd4ee879aa051e8110d477e3fc9ae614`, its npm lockfile, and Node 24. Apply only the embedded player changes from the official commit. [Music v3.3.1 release](https://github.com/nc-music/music/releases/tag/v3.3.1) · [Fix patch](https://github.com/nc-music/music/commit/294b1cc2c26e8342ff1bd5de6e3a9c6592487069.patch)

```sh
git apply --check --include='js/embedded/*' /path/to/sidebar-fix.patch
git apply --include='js/embedded/*' /path/to/sidebar-fix.patch
npm ci --ignore-scripts --no-fund --no-audit
npm run build
```

Pass the resulting `dist/webpack.files_music_player.*.js` to `tests/music_sidebar_stage.py --candidate` along with the private stage QA account JSON. The comparison substitutes one response in a single loopback browser context. The stage server keeps the signed Music application, and other sessions use its original assets.

On Nextcloud 35.0.4, the signed release played the first WAV and emitted two JavaScript errors before the playlist could open. The rebuilt asset played the first WAV, opened the playlist, and played the second track selected in the sidebar with zero page JavaScript errors. All three original fixtures matched byte for byte, and the installed Music 3.3.1 app passed its integrity check.
