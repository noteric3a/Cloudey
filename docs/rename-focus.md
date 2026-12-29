# Files rename focus

Nextcloud 35.0.4 can select a filename's basename and then take focus away from the rename editor when the user clicks Rename in the context menu or presses Enter on it. F2 on an active file row and keyboard navigation through its Actions button both kept focus and completed the rename in Chromium. [Files rename implementation](https://github.com/nextcloud/server/blob/v35.0.4/apps/files/src/components/FileEntry/FileEntryName.vue#L214-L227)

The focus trace shows `FileEntryName` focusing its editor, followed by an `NcActions` rerender focusing the first menu item while the context menu is still open. The shipped `core-common.js` source map contains the exact `NcActions` module from the published **legacy** `@nextcloud/vue` 8.42.0 package. The `stable35` lock now selects legacy 8.42.1, whose corresponding component source still has the original rerender callback. [35.0.4 legacy lock](https://github.com/nextcloud/server/blob/v35.0.4/build/frontend-legacy/package-lock.json) · [8.42.0 callback](https://github.com/nextcloud-libraries/nextcloud-vue/blob/v8.42.0/src/components/NcActions/NcActions.vue#L2015-L2026) · [Stable35 legacy lock](https://github.com/nextcloud/server/blob/stable35/build/frontend-legacy/package-lock.json) · [8.42.1 component](https://github.com/nextcloud-libraries/nextcloud-vue/blob/v8.42.1/src/components/NcActions/NcActions.vue)

## Source candidate

[The source patch](../tests/fixtures/ncactions-rerender-focus.patch) keeps popover resizing and recovers menu focus only if the currently focused element is in the menu, on its trigger or the document body. An action can then hand focus to its editor. Initial menu focus, arrow navigation and Escape dismissal continue to use the existing code.

Build in a scratch directory with Node 24, the official [v8.42.0 source archive](https://github.com/nextcloud-libraries/nextcloud-vue/tree/a2646724a1e4ca1dce9146540741d3e7f373437b) extracted, and `stock-core-common.js` copied from a clean 35.0.4 review container. For example, after inspecting the isolated profile's loopback address and volumes, use `docker cp ee-clouddrive-folder-picker-jeavnfn0-app-1:/var/www/html/dist/core-common.js stock-core-common.js`. Set `QA_REPO` to the absolute path of the Cloudey checkout and stay in the scratch directory for these commands.

```bash
git -C nextcloud-vue-8.42.0 apply --check "$QA_REPO/tests/fixtures/ncactions-rerender-focus.patch"
git -C nextcloud-vue-8.42.0 apply "$QA_REPO/tests/fixtures/ncactions-rerender-focus.patch"
npm --prefix nextcloud-vue-8.42.0 ci --ignore-scripts --no-audit --no-fund
npm --prefix nextcloud-vue-8.42.0 run build
python3 -B "$QA_REPO/tests/build_rename_focus_candidate.py" \
  stock-core-common.js nextcloud-vue-8.42.0/dist/chunks/NcActions-*.mjs candidate-core-common.js
```

The test assembler pins the stock bundle's SHA-256 and the original callback, then inserts the freshly compiled replacement from the legacy Vue package into a new browser-only asset. The tested candidate SHA-256 was `14ea8738771d40cbeb067162eae32ddd16a480d1dca0a920b81a6b8e7b1d88a2`.

## Browser and release verification

Run from the Cloudey checkout with the same Playwright environment as the media tests and a private JSON credential file for a dedicated `qa-rename-focus-` account on the isolated profile. Set `QA_CREDENTIALS` and `QA_CANDIDATE_JS` to absolute paths. The review flag validates the Docker project, loopback binding and test-files volume before writing four small fixtures. It retains each fixture and the local screenshots and results.

```bash
python3 -B tests/rename_focus_stage.py "$QA_CREDENTIALS" --folder-picker-review
python3 -B tests/rename_focus_stage.py "$QA_CREDENTIALS" --folder-picker-review \
  --candidate "$QA_CANDIDATE_JS" --strict
```

On stock 35.0.4 the pointer and Enter context-menu activations selected the basename and lost focus. The candidate kept focus for all four activations, and the actual WebDAV rename and download preserved all four file contents. Opening the Actions menu and dismissing it with Escape returned focus to its trigger on both builds. The candidate ran only in the test browser, and the review server's `occ integrity:check-core` succeeded afterward.

Keep the stock signed application deployed. For a supported release, run the isolated browser check with `--strict` and omit `--candidate`. Confirm `occ integrity:check-core` in that isolated instance before scheduling the application upgrade. The passing candidate is suitable for an upstream code review. [Nextcloud release schedule](https://github.com/nextcloud/server/wiki/Maintenance-and-Release-Schedule)
