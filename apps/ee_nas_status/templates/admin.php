<?php

declare(strict_types=1);

$snapshot = $_['snapshot'];
$system = $snapshot['system'] ?? [];
$nas = $snapshot['nas'] ?? [];
$backup = $snapshot['backup'] ?? null;
$backupHistory = $snapshot['backup_history'] ?? [];
$notice = match ($snapshot['state']) {
    'restricted' => 'Only full administrators can view NAS readings.',
    'stale' => 'The last snapshot is over three minutes old. Current readings are unavailable.',
    'partial' => 'Some readings are unavailable. Check the host collector.',
    'unavailable' => 'Waiting for a valid host snapshot.',
    default => null,
};
$formatPercent = static fn (float $value): string => number_format($value, 1) . '%';
$formatRam = static fn (int $bytes): string => number_format($bytes / 2 ** 30, 1) . ' GiB';
$formatRate = static fn (int $bytes): string => number_format($bytes / 2 ** 20, 2) . ' MiB/s';
$backupDate = isset($backup['last_verified'])
    ? 'Last verified ' . gmdate('Y-m-d H:i', $backup['last_verified']) . ' UTC'
    : 'A production recovery point has yet to be verified.';
$metrics = [
    ['CPU', isset($system['cpu']) ? $formatPercent($system['cpu']) : null, 'Host activity during the sample'],
    ['Memory', isset($system['ram_used']) ? $formatRam($system['ram_used']) . ' / ' . $formatRam($system['ram_total']) : null, 'Used / total'],
    ['Network receive', isset($system['download']) ? $formatRate($system['download']) : null, 'Physical interfaces'],
    ['Network transmit', isset($system['upload']) ? $formatRate($system['upload']) : null, 'Physical interfaces'],
    ['TCP connections', isset($system['tcp']) ? number_format($system['tcp']) : null, 'Established or waiting to close'],
    ['Upload collections', isset($snapshot['pending_uploads']) ? number_format($snapshot['pending_uploads']) : null, 'Open collections include paused uploads.'],
    ['Backups', $backup['state'] ?? null, $backupDate],
];
?>

<div class="section ee-nas-status" aria-labelledby="ee-nas-title">
    <header class="ee-nas-header">
        <div>
            <h2 id="ee-nas-title">NAS status</h2>
            <p>Host resources, disk space and cached drive health.</p>
        </div>
        <?php if (isset($snapshot['generated'])) { ?>
            <p class="ee-nas-snapshot-time">
                Snapshot <time datetime="<?php p(gmdate(DATE_ATOM, $snapshot['generated'])); ?>"><?php p(gmdate('Y-m-d H:i:s', $snapshot['generated']) . ' UTC'); ?></time>
            </p>
        <?php } ?>
    </header>

    <?php if ($notice !== null) { ?><p class="ee-nas-notice" role="status"><?php p($notice); ?></p><?php } ?>

    <?php if ($snapshot['state'] !== 'restricted') { ?>
    <div class="ee-nas-metrics">
        <?php foreach ($metrics as [$title, $value, $detail]) { ?>
            <article class="ee-nas-card">
                <h3><?php p($title); ?></h3>
                <p class="ee-nas-metric-value<?php if ($value === null) { ?> ee-nas-unavailable<?php } ?>"><?php p($value ?? 'Unavailable'); ?></p>
                <p class="ee-nas-detail"><?php p($detail); ?></p>
            </article>
        <?php } ?>
    </div>

    <?php if ($backupHistory !== []) { ?>
        <section class="ee-nas-table-section" aria-labelledby="ee-nas-backup-history">
            <h3 id="ee-nas-backup-history">Recent backup attempts</h3>
            <ul class="ee-nas-backup-history" role="list">
                <?php foreach ($backupHistory as $event) { ?>
                    <li>
                        <strong><?php p($event['state']); ?></strong>
                        <time datetime="<?php p(gmdate(DATE_ATOM, $event['checked'])); ?>"><?php p(gmdate('Y-m-d H:i', $event['checked']) . ' UTC'); ?></time>
                    </li>
                <?php } ?>
            </ul>
        </section>
    <?php } ?>

    <section class="ee-nas-table-section" aria-labelledby="ee-nas-drives">
        <h3 id="ee-nas-drives">Drive health</h3>
        <p>SMART samples may be older than the host snapshot.</p>
        <?php if (isset($nas['warnings']) && $nas['warnings'] > 0) { ?>
            <p class="ee-nas-notice"><?php p(number_format($nas['warnings']) . ($nas['warnings'] === 1 ? ' NAS check reported a warning.' : ' NAS checks reported warnings.')); ?></p>
        <?php } ?>
        <?php if (!empty($nas['drives'])) { ?>
            <div class="ee-nas-table-scroll" role="region" aria-labelledby="ee-nas-drives" tabindex="0">
                <table aria-labelledby="ee-nas-drives">
                    <thead><tr><th scope="col">Drive</th><th scope="col">Temperature</th><th scope="col">SMART sample</th><th scope="col">Age</th></tr></thead>
                    <tbody>
                        <?php foreach ($nas['drives'] as $drive) { ?>
                            <tr>
                                <th scope="row"><?php p($drive['name']); ?></th>
                                <td><?php p($drive['temperature'] === null ? 'Unavailable' : $drive['temperature'] . ' °C'); ?></td>
                                <td>
                                    <span><?php p($drive['sample_status']); ?></span>
                                    <?php if ($drive['attention']) { ?><span class="ee-nas-flag">Review</span><?php } ?>
                                </td>
                                <td><?php p($drive['age_minutes'] === null ? 'Unavailable' : number_format($drive['age_minutes']) . ' min'); ?></td>
                            </tr>
                        <?php } ?>
                    </tbody>
                </table>
            </div>
        <?php } else { ?><p class="ee-nas-detail">Drive readings are unavailable.</p><?php } ?>
    </section>

    <section class="ee-nas-table-section" aria-labelledby="ee-nas-storage">
        <h3 id="ee-nas-storage">Storage capacity</h3>
        <p>Approximate free space on the verified NAS mounts.</p>
        <?php if (!empty($nas['storage'])) { ?>
            <div class="ee-nas-table-scroll" role="region" aria-labelledby="ee-nas-storage" tabindex="0">
                <table aria-labelledby="ee-nas-storage">
                    <thead><tr><th scope="col">Volume</th><th scope="col">Available</th><th scope="col">Used</th></tr></thead>
                    <tbody>
                        <?php foreach ($nas['storage'] as $volume) { ?>
                            <tr>
                                <th scope="row">
                                    <?php p($volume['name']); ?>
                                    <p class="ee-nas-detail"><?php p($volume['use']); ?></p>
                                </th>
                                <td><?php p($volume['available'] === null ? 'Unavailable' : number_format($volume['available'] / 10 ** 9, 1) . ' GB'); ?></td>
                                <td>
                                    <?php p($volume['used'] === null ? 'Unavailable' : $formatPercent($volume['used'])); ?>
                                    <?php if ($volume['critical']) { ?><span class="ee-nas-flag">Critical</span>
                                    <?php } elseif ($volume['used'] !== null && $volume['used'] >= 90) { ?><span class="ee-nas-flag">High usage</span><?php } ?>
                                </td>
                            </tr>
                        <?php } ?>
                    </tbody>
                </table>
            </div>
        <?php } else { ?><p class="ee-nas-detail">Storage readings are unavailable.</p><?php } ?>
    </section>
    <?php } ?>
</div>
