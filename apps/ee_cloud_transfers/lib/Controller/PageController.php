<?php

declare(strict_types=1);

namespace OCA\EeCloudTransfers\Controller;

use OCP\AppFramework\Controller;
use OCP\AppFramework\Http\Attribute\NoAdminRequired;
use OCP\AppFramework\Http\Attribute\NoCSRFRequired;
use OCP\AppFramework\Http\Attribute\PublicPage;
use OCP\AppFramework\Http\RedirectResponse;
use OCP\AppFramework\Http\TemplateResponse;
use OCP\AppFramework\Services\IInitialState;
use OCP\IRequest;
use OCP\IURLGenerator;
use OCP\IUserSession;
use OCP\Util;

final class PageController extends Controller {
    public function __construct(
        string $appName,
        IRequest $request,
        private IUserSession $userSession,
        private IInitialState $initialState,
        private IURLGenerator $url,
    ) {
        parent::__construct($appName, $request);
    }

    #[PublicPage]
    #[NoCSRFRequired]
    public function install(): TemplateResponse {
        return new TemplateResponse('ee_cloud_transfers', 'install', [
            'homeUrl' => $this->url->getWebroot() . '/',
            'manifestUrl' => $this->url->linkToRoute('theming.theming.getManifest', ['app' => 'core']),
            'iconUrl' => $this->url->linkToRoute('theming.icon.getTouchIcon', ['app' => 'core']),
            'styleUrl' => $this->url->linkTo('ee_cloud_transfers', 'css/install.css'),
        ], TemplateResponse::RENDER_AS_BLANK);
    }

    #[NoAdminRequired]
    #[NoCSRFRequired]
    public function index(): TemplateResponse|RedirectResponse {
        $user = $this->userSession->getUser();
        if ($user === null) {
            return new RedirectResponse($this->url->linkToRoute('core.login.showLoginForm'));
        }
        $this->initialState->provideInitialState('session', [
            'userId' => $user->getUID(),
            'baseUrl' => $this->url->getWebroot(),
            'compareUrl' => $this->url->linkToRoute('ee_cloud_transfers.duplicates.compare'),
            'verifyUploadUrl' => $this->url->linkToRoute('ee_cloud_transfers.duplicates.verifyUpload'),
        ]);
        Util::addStyle('ee_cloud_transfers', 'transfers');
        Util::addScript('ee_cloud_transfers', 'entry');

        return new TemplateResponse('ee_cloud_transfers', 'index', [
            'filesUrl' => $this->url->linkToRoute('files.view.index'),
        ]);
    }
}
