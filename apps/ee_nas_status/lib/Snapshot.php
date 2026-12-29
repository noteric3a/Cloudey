<?php

declare(strict_types=1);

namespace OCA\EeNasStatus;

use DateTimeImmutable;
use JsonException;

final class Snapshot {
    private const FILE = '/run/clouddrive-status/host-snapshot.json';
    private const MAX_BYTES = 32_768;
    private const MAX_AGE_SECONDS = 180;
    private const STALE_SMART_MINUTES = 180;
    private const BACKUP_HISTORY_LIMIT = 8;
    private const BACKUP_OUTCOMES = ['verified' => 'Verified', 'failed' => 'Check failed', 'deferred' => 'Deferred'];
    private const DRIVES = ['Seagate 12 TB', 'Samsung 870 4 TB', 'TEAM 4.10 TB', 'Samsung 990 4 TB'];
    private const SHARES = [
        'Ubuntu' => 'Operating system, Docker and staging',
        'NAS' => 'NAS share',
        'SSD' => 'SSD share and CloudDrive backups',
        'NVMe' => 'NVMe share and primary CloudDrive data',
    ];

    public function read(): array {
        if (is_link(self::FILE) || !is_file(self::FILE)) {
            return ['state' => 'unavailable'];
        }
        $raw = @file_get_contents(self::FILE, false, null, 0, self::MAX_BYTES + 1);
        return is_string($raw) ? self::decode($raw, time()) : ['state' => 'unavailable'];
    }

    /** Return only the fields needed by the settings template. */
    public static function decode(string $raw, int $now): array {
        if (strlen($raw) > self::MAX_BYTES) {
            return ['state' => 'unavailable'];
        }
        try {
            $data = json_decode($raw, true, 16, JSON_THROW_ON_ERROR);
        } catch (JsonException) {
            return ['state' => 'unavailable'];
        }
        if (!is_array($data) || ($data['schema'] ?? null) !== 1) {
            return ['state' => 'unavailable'];
        }
        $generated = self::timestamp($data['generated_at'] ?? null);
        if ($generated === null || $generated > $now + 5) {
            return ['state' => 'unavailable'];
        }
        if ($now - $generated > self::MAX_AGE_SECONDS) {
            return ['state' => 'stale', 'generated' => $generated];
        }
        $system = self::system($data['system'] ?? null, $now);
        $nas = self::nas($data['nas'] ?? null, $now);
        $transferStatus = $data['transfers'] ?? null;
        $pendingUploads = is_array($transferStatus) && ($transferStatus['status'] ?? null) === 'observed'
            ? self::integer($transferStatus['pending_collections'] ?? null, 1_000_000)
            : null;
        $backup = self::backup($data['backup'] ?? null, $now);
        return [
            'state' => $system === null || $nas === null || $nas['partial'] ? 'partial' : 'observed',
            'generated' => $generated,
            'system' => $system,
            'nas' => $nas,
            'pending_uploads' => $pendingUploads,
            'backup' => $backup,
            'backup_history' => self::backupHistory($data['backup_history'] ?? null, $now),
        ];
    }

    private static function backup(mixed $value, int $now): ?array {
        if (!is_array($value) || !in_array($value['status'] ?? null, ['verified', 'failed', 'deferred', 'scheduled', 'running'], true)) {
            return null;
        }
        $checked = self::timestamp($value['checked_at'] ?? null);
        if ($checked === null || $checked > $now + 5) {
            return null;
        }
        $state = match ($value['status']) {
            'verified' => $now - $checked <= 36 * 3600 ? 'Verified' : 'Overdue',
            'failed' => 'Check failed',
            'deferred' => 'Deferred',
            'scheduled' => 'Scheduled',
            'running' => 'Running',
        };
        $lastVerified = self::timestamp($value['last_verified_at'] ?? null);
        if ($lastVerified !== null && $lastVerified > $now + 5) {
            $lastVerified = null;
        }
        return ['state' => $state, 'checked' => $checked, 'last_verified' => $lastVerified];
    }

    private static function backupHistory(mixed $value, int $now): array {
        if (!is_array($value) || !array_is_list($value) || count($value) > self::BACKUP_HISTORY_LIMIT) {
            return [];
        }
        $history = [];
        foreach ($value as $event) {
            if (!is_array($event) || !is_string($event['status'] ?? null) || !isset(self::BACKUP_OUTCOMES[$event['status']])) {
                continue;
            }
            $checked = self::timestamp($event['checked_at'] ?? null);
            if ($checked !== null && $checked <= $now + 5) {
                $history[$event['status'] . ':' . $checked] = ['state' => self::BACKUP_OUTCOMES[$event['status']], 'checked' => $checked];
            }
        }
        usort($history, static fn (array $left, array $right): int => $right['checked'] <=> $left['checked']);
        return $history;
    }

    private static function timestamp(mixed $value): ?int {
        if (!is_string($value) || !preg_match('/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$/D', $value)) {
            return null;
        }
        $stamp = DateTimeImmutable::createFromFormat(DATE_ATOM, $value);
        return $stamp !== false && $stamp->format(DATE_ATOM) === $value ? $stamp->getTimestamp() : null;
    }

    private static function current(array $section, int $now): ?int {
        $stamp = self::timestamp($section['sampled_at'] ?? null);
        return $stamp !== null && $stamp <= $now + 5 && $now - $stamp <= self::MAX_AGE_SECONDS ? $stamp : null;
    }

    private static function integer(mixed $value, int $max): ?int {
        return is_int($value) && $value >= 0 && $value <= $max ? $value : null;
    }

    private static function percent(mixed $value): ?float {
        return (is_int($value) || is_float($value)) && $value >= 0 && $value <= 100 ? (float)$value : null;
    }

    private static function system(mixed $section, int $now): ?array {
        if (!is_array($section) || ($section['status'] ?? null) !== 'observed' || self::current($section, $now) === null) {
            return null;
        }
        $ram = $section['ram'] ?? null;
        $cpu = self::percent($section['cpu_busy_percent'] ?? null);
        $total = is_array($ram) ? self::integer($ram['total_bytes'] ?? null, PHP_INT_MAX) : null;
        $used = is_array($ram) && $total !== null ? self::integer($ram['used_bytes'] ?? null, $total) : null;
        if ($cpu === null || $total === null || $total === 0 || $used === null) {
            return null;
        }
        $network = $section['network'] ?? null;
        $physical = is_array($network) && ($network['scope'] ?? null) === 'host_physical_interfaces';
        $observed = $physical && ($network['rate_status'] ?? null) === 'observed';
        return [
            'cpu' => $cpu,
            'ram_total' => $total,
            'ram_used' => $used,
            'download' => $observed ? self::integer($network['receive_bytes_per_second'] ?? null, PHP_INT_MAX) : null,
            'upload' => $observed ? self::integer($network['transmit_bytes_per_second'] ?? null, PHP_INT_MAX) : null,
            'tcp' => $physical ? self::integer($network['tcp_established_or_close_wait'] ?? null, 10**9) : null,
        ];
    }

    private static function nas(mixed $section, int $now): ?array {
        if (!is_array($section) || !in_array($section['status'] ?? null, ['observed', 'partial'], true)
            || ($stamp = self::current($section, $now)) === null) {
            return null;
        }
        return [
            'partial' => $section['status'] === 'partial',
            'warnings' => self::integer($section['warnings'] ?? null, 10_000),
            'drives' => self::drives($section['drives'] ?? null, max(0, intdiv($now - $stamp, 60))),
            'storage' => self::storage($section['storage'] ?? null),
        ];
    }

    /** Keep named rows in a stable order. An ambiguous row remains unavailable. */
    private static function rows(mixed $records, array $labels): array {
        $rows = array_fill_keys($labels, null);
        $seen = [];
        foreach (is_array($records) ? $records : [] as $row) {
            if (!is_array($row) || !is_string($row['name'] ?? null) || !array_key_exists($row['name'], $rows)) {
                continue;
            }
            $label = $row['name'];
            $rows[$label] = isset($seen[$label]) ? null : $row;
            $seen[$label] = true;
        }
        return $rows;
    }

    private static function drives(mixed $records, int $elapsedMinutes): array {
        $drives = [];
        foreach (self::rows($records, self::DRIVES) as $label => $row) {
            $details = $row['smart_details'] ?? null;
            $age = self::integer($row['smart_age_minutes'] ?? null, 10**9);
            $temperature = $row['temperature_c'] ?? null;
            $hasTemperature = is_int($temperature) && $temperature >= -10 && $temperature <= 120;
            $status = 'Unavailable';
            if (in_array($details, ['partial', 'reported'], true) && $age !== null) {
                $age += $elapsedMinutes;
                $status = match (true) {
                    ($row['smart_fresh'] ?? null) === false || $age >= self::STALE_SMART_MINUTES => 'Stale sample',
                    $details === 'partial' || ($row['smart_fresh'] ?? null) !== true => 'Limited detail',
                    default => 'Current sample',
                };
            }
            $attention = ($row['attention'] ?? null) === true || ($row['smart_failure'] ?? null) === true;
            $drives[] = [
                'name' => $label,
                'temperature' => $hasTemperature ? $temperature : null,
                'age_minutes' => $age,
                'sample_status' => $status,
                'attention' => $attention,
            ];
        }
        return $drives;
    }

    private static function storage(mixed $records): array {
        $storage = [];
        foreach (self::rows($records, array_keys(self::SHARES)) as $label => $row) {
            $exact = self::integer($row['available_bytes'] ?? null, PHP_INT_MAX);
            $storage[] = [
                'name' => $label,
                'use' => self::SHARES[$label],
                'available' => $exact ?? self::integer($row['available_bytes_approx'] ?? null, PHP_INT_MAX),
                'used' => self::percent($row['used_percent'] ?? null),
                'critical' => $label === 'Ubuntu' && $exact !== null && ($row['critical'] ?? null) === true,
            ];
        }
        return $storage;
    }
}
