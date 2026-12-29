<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="apple-mobile-web-app-title" content="Cloudey">
    <link rel="manifest" href="<?php p($_['manifestUrl']); ?>">
    <link rel="apple-touch-icon" href="<?php p($_['iconUrl']); ?>">
    <link rel="stylesheet" href="<?php p($_['styleUrl']); ?>">
    <title>Install Cloudey</title>
</head>
<body>
    <main>
        <img src="<?php p($_['iconUrl']); ?>" alt="" width="72" height="72">
        <h1>Install Cloudey</h1>
        <p>Open Cloudey from your device’s Home Screen.</p>
        <ol>
            <li>In Safari, open <strong>Share</strong>.</li>
            <li>Choose <strong>Add to Home Screen</strong>.</li>
            <li>Turn on <strong>Open as Web App</strong> if shown, then tap <strong>Add</strong>.</li>
        </ol>
        <a href="<?php p($_['homeUrl']); ?>">Open Cloudey</a>
    </main>
</body>
</html>
