<?php

declare(strict_types=1);
?>
<main class="ee-transfers" id="ee-transfers" aria-labelledby="ee-transfer-title">
    <header class="ee-transfer-header">
        <div>
            <h1 id="ee-transfer-title">Transfers</h1>
            <p>Upload files and folders to your CloudDrive.</p>
        </div>
        <a class="ee-transfer-files" href="<?php p($_['filesUrl']); ?>">Open Files</a>
    </header>

    <p class="ee-transfer-storage">
        <strong>My files</strong>
        <span id="ee-transfer-storage-status" role="status">Quota information unavailable</span>
    </p>

    <div class="ee-transfer-drop" id="ee-transfer-drop">
        <div class="ee-transfer-destination">
            <label for="ee-transfer-directory">Destination folder</label>
            <input id="ee-transfer-directory" type="text" placeholder="My files" aria-describedby="ee-transfer-directory-help" autocomplete="off" maxlength="2000" disabled>
            <p id="ee-transfer-directory-help">Enter a path to create a folder, or leave blank for My files.</p>
            <button id="ee-transfer-browse" type="button" aria-haspopup="dialog" hidden>Browse folders</button>
        </div>
        <div class="ee-transfer-pickers">
            <p>Drop files or folders here</p>
            <div class="ee-transfer-buttons">
                <button id="ee-transfer-select-files" type="button" disabled>Choose files</button>
                <button id="ee-transfer-select-folders" type="button" disabled>Choose a folder</button>
            </div>
        </div>
        <input id="ee-transfer-files-input" type="file" multiple hidden>
        <input id="ee-transfer-folders-input" type="file" multiple webkitdirectory hidden>
        <input id="ee-transfer-resume-input" type="file" hidden>
        <input id="ee-transfer-resume-folder-input" type="file" multiple webkitdirectory hidden>
    </div>

    <dialog class="ee-transfer-folder-picker" id="ee-transfer-folder-picker" aria-labelledby="ee-transfer-folder-title">
        <h2 id="ee-transfer-folder-title" tabindex="-1">Choose a destination</h2>
        <nav aria-label="Destination path"><ol id="ee-transfer-folder-path"></ol></nav>
        <div class="ee-transfer-folder-content">
            <p id="ee-transfer-folder-status" role="status"></p>
            <ul id="ee-transfer-folder-list" aria-label="Subfolders"></ul>
            <button id="ee-transfer-folder-retry" type="button" hidden>Try again</button>
        </div>
        <div class="ee-transfer-buttons ee-transfer-folder-actions">
            <button id="ee-transfer-folder-close" type="button">Cancel</button>
            <button id="ee-transfer-folder-use" class="primary" type="button" disabled>Use this folder</button>
        </div>
    </dialog>

    <p class="ee-transfer-notice" id="ee-transfer-error" role="alert" hidden></p>

    <section class="ee-transfer-queue" aria-labelledby="ee-transfer-queue-title">
        <div class="ee-transfer-queue-header">
            <div>
                <h2 id="ee-transfer-queue-title" tabindex="-1">Upload queue</h2>
                <p id="ee-transfer-summary" aria-live="polite">Loading your queue…</p>
            </div>
            <div class="ee-transfer-buttons">
                <button id="ee-transfer-attach-folder" type="button" hidden>Choose original folder</button>
                <button id="ee-transfer-start" class="primary" type="button" disabled>Start uploads</button>
            </div>
        </div>
        <p class="ee-transfer-resume-help" id="ee-transfer-folder-resume-status" role="status"></p>

        <div class="ee-transfer-empty" id="ee-transfer-empty" hidden>
            <h3>No uploads queued</h3>
            <p>Choose files or a folder to get started.</p>
        </div>
        <ul id="ee-transfer-items" class="ee-transfer-items" aria-label="Queued uploads"></ul>
        <p class="ee-transfer-resume-help">Resuming after closing this page may require you to choose the original file again.</p>
    </section>

    <template id="ee-transfer-item-template">
        <li class="ee-transfer-item" tabindex="-1">
            <div class="ee-transfer-item-header">
                <div class="ee-transfer-file-name">
                    <h3 data-part="name" dir="auto"></h3>
                    <p data-part="path" dir="auto"></p>
                </div>
                <span data-part="state" class="ee-transfer-item-state"></span>
            </div>
            <progress data-part="progress" max="1" value="0"></progress>
            <p data-part="details" class="ee-transfer-item-detail"></p>
            <p data-part="error" class="ee-transfer-item-error" hidden></p>
            <p data-part="duplicate-result" class="ee-transfer-item-error" role="status" hidden>
                <span data-part="duplicate-text"></span>
                <a data-part="duplicate-link" hidden></a>
            </p>
            <div class="ee-transfer-buttons ee-transfer-item-actions" data-part="actions">
                <button data-action="attach" type="button" hidden>Choose original</button>
                <button data-action="duplicate" type="button" hidden>Check duplicates</button>
                <button data-action="pause" type="button" hidden>Pause</button>
                <button data-action="retry" type="button" hidden>Retry</button>
                <button data-action="cancel" type="button" hidden>Cancel</button>
            </div>
        </li>
    </template>

    <noscript><p>The upload queue requires JavaScript. Open Files to use the standard uploader.</p></noscript>
</main>
