<?php

declare(strict_types=1);

namespace OCA\EeNasStatus\Settings;

use OCP\IURLGenerator;
use OCP\Settings\IIconSection;

final class AdminSection implements IIconSection {
    public const ID = 'ee_nas_status';

    public function __construct(private IURLGenerator $url) {
    }

    public function getID(): string {
        return self::ID;
    }

    public function getName(): string {
        return 'NAS status';
    }

    public function getPriority(): int {
        return 91;
    }

    public function getIcon(): string {
        return $this->url->imagePath('core', 'actions/info.svg');
    }
}
