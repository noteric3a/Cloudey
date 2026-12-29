<?php

declare(strict_types=1);

namespace OCA\EeNasStatus\Settings;

use OCA\EeNasStatus\Snapshot;
use OCP\AppFramework\Http\TemplateResponse;
use OCP\IGroupManager;
use OCP\IUserSession;
use OCP\Settings\ISettings;
use OCP\Util;

final class Admin implements ISettings {
    public function __construct(
        private Snapshot $snapshot,
        private IUserSession $userSession,
        private IGroupManager $groups,
    ) {
    }

    public function getForm(): TemplateResponse {
        Util::addStyle(AdminSection::ID, 'admin');
        $user = $this->userSession->getUser();
        $snapshot = $user !== null && $this->groups->isAdmin($user->getUID())
            ? $this->snapshot->read()
            : ['state' => 'restricted'];

        return new TemplateResponse(AdminSection::ID, 'admin', ['snapshot' => $snapshot]);
    }

    public function getSection(): string {
        return AdminSection::ID;
    }

    public function getPriority(): int {
        return 0;
    }
}
