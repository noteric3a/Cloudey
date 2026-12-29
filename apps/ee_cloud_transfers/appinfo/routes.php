<?php

declare(strict_types=1);

return [
    'routes' => [
        ['name' => 'page#index', 'url' => '/', 'verb' => 'GET'],
        ['name' => 'page#install', 'url' => '/install', 'verb' => 'GET'],
        ['name' => 'duplicates#compare', 'url' => '/duplicates/compare', 'verb' => 'POST'],
        ['name' => 'duplicates#verifyUpload', 'url' => '/uploads/verify', 'verb' => 'POST'],
    ],
];
