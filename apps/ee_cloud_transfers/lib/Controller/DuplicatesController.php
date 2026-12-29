<?php

declare(strict_types=1);

namespace OCA\EeCloudTransfers\Controller;

use OCP\AppFramework\Controller;
use OCP\AppFramework\Http;
use OCP\AppFramework\Http\Attribute\NoAdminRequired;
use OCP\AppFramework\Http\Attribute\UserRateLimit;
use OCP\AppFramework\Http\JSONResponse;
use OCP\Files\File;
use OCP\Files\Folder;
use OCP\Files\IRootFolder;
use OCP\Files\NotFoundException;
use OCP\Files\NotPermittedException;
use OCP\IRequest;
use OCP\IUserSession;
use OCP\Lock\ILockingProvider;
use OCP\Lock\LockedException;

final class DuplicatesController extends Controller {
    private const MAX_RANGE_BYTES = 32 * 1024 * 1024;
    private const UPLOAD_CHUNK_BYTES = 16 * 1024 * 1024;
    private const MAX_UPLOAD_BYTES = 10_000 * self::UPLOAD_CHUNK_BYTES;
    private const MAX_VERIFY_CHUNKS = 4;

    public function __construct(
        string $appName,
        IRequest $request,
        private IRootFolder $root,
        private IUserSession $session,
    ) {
        parent::__construct($appName, $request);
    }

    #[NoAdminRequired]
    public function compare(string $path, string $etag, int $size, int $offset, int $length, string $digest): JSONResponse {
        if (!self::validPath($path)
            || $etag === '' || strlen($etag) > 128 || !preg_match('/^[a-f0-9]{64}$/D', $digest)
            || $offset < 0 || $length < 0 || $length > self::MAX_RANGE_BYTES || $offset > $size || $length > $size - $offset
            || ($length === 0 && $size !== 0)) {
            return new JSONResponse([], Http::STATUS_BAD_REQUEST);
        }

        $user = $this->session->getUser();
        if ($user === null) {
            return new JSONResponse([], Http::STATUS_UNAUTHORIZED);
        }

        try {
            $uid = $user->getUID();
            $folder = $this->root->getUserFolder($uid);
            $file = $this->getOwnedFile($folder, $uid, $path);
            if ($file->getSize() !== $size || $file->getEtag() !== $etag) {
                return new JSONResponse([], Http::STATUS_CONFLICT);
            }

            $stream = $file->fopen('rb');
            if (!is_resource($stream)) {
                return new JSONResponse([], Http::STATUS_CONFLICT);
            }
            try {
                $hash = hash_init('sha256');
                if (($offset !== 0 && fseek($stream, $offset) !== 0)
                    || ($length !== 0 && hash_update_stream($hash, $stream, $length) !== $length)) {
                    return new JSONResponse([], Http::STATUS_CONFLICT);
                }
            } finally {
                fclose($stream);
            }

            $current = $this->root->getUserFolder($user->getUID())->get($path);
            if ($current->getId() !== $file->getId() || $current->getEtag() !== $etag) {
                return new JSONResponse([], Http::STATUS_CONFLICT);
            }

            return new JSONResponse(['match' => hash_equals($digest, hash_final($hash))]);
        } catch (NotFoundException | NotPermittedException) {
            return new JSONResponse([], Http::STATUS_NOT_FOUND);
        } catch (LockedException) {
            return new JSONResponse([], Http::STATUS_LOCKED);
        }
    }

    #[NoAdminRequired]
    #[UserRateLimit(limit: 1200, period: 60)]
    public function verifyUpload(string $path, int $size, int $offset, array $digests, string $fileId = '', string $etag = ''): JSONResponse {
        $first = $offset === 0 && $fileId === '' && $etag === '';
        if (!self::validPath($path) || $size < 0 || $size > self::MAX_UPLOAD_BYTES || $offset < 0
            || $offset > $size || ($size !== 0 && $offset === $size) || $offset % self::UPLOAD_CHUNK_BYTES !== 0
            || !array_is_list($digests) || count($digests) < 1 || count($digests) > self::MAX_VERIFY_CHUNKS
            || count($digests) > max(1, (int)ceil(($size - $offset) / self::UPLOAD_CHUNK_BYTES))
            || (!$first && (!preg_match('/^[1-9][0-9]{0,18}$/D', $fileId) || $etag === '' || strlen($etag) > 128))) {
            return new JSONResponse([], Http::STATUS_BAD_REQUEST);
        }
        foreach ($digests as $digest) {
            if (!is_string($digest) || !preg_match('/^[a-f0-9]{64}$/D', $digest)) {
                return new JSONResponse([], Http::STATUS_BAD_REQUEST);
            }
        }

        $user = $this->session->getUser();
        if ($user === null) {
            return new JSONResponse([], Http::STATUS_UNAUTHORIZED);
        }

        try {
            $uid = $user->getUID();
            $folder = $this->root->getUserFolder($uid);
            $lockedFile = $this->getOwnedFile($folder, $uid, $path);
            $lockedFile->lock(ILockingProvider::LOCK_SHARED);
            try {
                $file = $this->getOwnedFile($folder, $uid, $path);
                $revision = self::revision($file);
                if (!$file->getStorage()->isLocal()) {
                    return new JSONResponse(['reason' => 'unsupported-storage'], Http::STATUS_CONFLICT);
                }
                if ($revision['size'] !== $size || $revision['etag'] === '' || strlen($revision['etag']) > 128
                    || (!$first && ($revision['fileId'] !== $fileId || $revision['etag'] !== $etag))) {
                    return new JSONResponse([], Http::STATUS_CONFLICT);
                }
                $stream = $file->fopen('rb');
                if (!is_resource($stream)) {
                    return new JSONResponse([], Http::STATUS_CONFLICT);
                }
                try {
                    $match = self::matchChunks($stream, $size, $offset, $digests);
                } finally {
                    fclose($stream);
                }
                if (self::revision($this->getOwnedFile($folder, $uid, $path)) !== $revision) {
                    return new JSONResponse([], Http::STATUS_CONFLICT);
                }
                return new JSONResponse(['match' => $match] + $revision);
            } finally {
                $lockedFile->unlock(ILockingProvider::LOCK_SHARED);
            }
        } catch (NotFoundException | NotPermittedException) {
            return new JSONResponse([], Http::STATUS_NOT_FOUND);
        } catch (LockedException) {
            return new JSONResponse([], Http::STATUS_LOCKED);
        }
    }

    private static function validPath(string $path): bool {
        return $path !== '' && strlen($path) <= 4096
            && !preg_match('~[\\x00-\\x1f\\x7f\\\\]|(?:^|/)(?:\\.\\.?|)(?:/|$)~', $path);
    }

    private function getOwnedFile(Folder $folder, string $uid, string $path): File {
        $file = $folder->get($path);
        // Shared files can have download restrictions. Check only owned files.
        if (!$file instanceof File || !$file->isReadable() || $file->getOwner()?->getUID() !== $uid) {
            throw new NotFoundException();
        }
        return $file;
    }

    private static function revision(File $file): array {
        return ['fileId' => (string)$file->getId(), 'etag' => (string)$file->getEtag(), 'size' => $file->getSize()];
    }

    /** @param resource $stream */
    private static function matchChunks($stream, int $size, int $offset, array $digests): bool {
        if ($offset !== 0 && fseek($stream, $offset) !== 0) {
            return false;
        }
        foreach ($digests as $digest) {
            $length = min(self::UPLOAD_CHUNK_BYTES, $size - $offset);
            $hash = hash_init('sha256');
            if ($length > 0 && hash_update_stream($hash, $stream, $length) !== $length) {
                return false;
            }
            if (!hash_equals($digest, hash_final($hash))) {
                return false;
            }
            $offset += $length;
        }
        // Check the actual end of the stream even if file metadata is stale.
        return $offset < $size || (fread($stream, 1) === '' && feof($stream));
    }
}
