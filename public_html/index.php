<?php

declare(strict_types=1);

const VIEWS = [
    'day' => ['name' => 'Daily', 'step' => 100, 'resolution' => '100-second intervals'],
    'week' => ['name' => 'Weekly', 'step' => 900, 'resolution' => '15-minute intervals'],
    'month' => ['name' => 'Monthly', 'step' => 3600, 'resolution' => 'Hourly intervals'],
];

function h(string $text): string
{
    return htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function queryText(string $key): ?string
{
    $value = $_GET[$key] ?? null;
    if ($value !== null && !is_string($value)) {
        throw new InvalidArgumentException('Invalid dashboard selection.');
    }

    return $value;
}

function dashboardUrl(array $parameters): string
{
    return '?' . http_build_query($parameters, '', '&', PHP_QUERY_RFC3986);
}

function loadConfig(): array
{
    $path = getenv('BQM_DASHBOARD_CONFIG');
    if ($path === false || $path === '') {
        $root = $_SERVER['DOCUMENT_ROOT'] ?? '';
        if ($root === '') {
            throw new RuntimeException('Set BQM_DASHBOARD_CONFIG to the dashboard configuration file.');
        }
        $path = dirname($root) . '/bqm-dashboard-config.php';
    }
    if (!is_file($path) || !is_readable($path)) {
        throw new RuntimeException('Cannot read the dashboard config at ' . $path);
    }

    $config = require $path;
    if (!is_array($config) || !is_array($config['database'] ?? null)) {
        throw new RuntimeException('Invalid dashboard configuration.');
    }
    return $config;
}

function connectDatabase(array $config): PDO
{
    foreach (['name', 'user', 'password'] as $field) {
        if (!is_string($config[$field] ?? null)) {
            throw new RuntimeException('Missing dashboard database setting: ' . $field);
        }
    }
    $address = isset($config['socket'])
        ? 'unix_socket=' . $config['socket']
        : 'host=' . ($config['host'] ?? 'localhost') . ';port=' . ($config['port'] ?? 3306);
    $dsn = 'mysql:' . $address . ';dbname=' . $config['name'] . ';charset=utf8mb4';

    return new PDO($dsn, $config['user'], $config['password'], [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        PDO::ATTR_EMULATE_PREPARES => false,
        PDO::ATTR_TIMEOUT => 5,
    ]);
}

function selectedDate(?string $value, DateTimeImmutable $fallback): DateTimeImmutable
{
    if ($value === null || $value === '') {
        return $fallback->setTime(0, 0);
    }

    if (!preg_match('/\A[0-9]{4}-[0-9]{2}-[0-9]{2}\z/', $value)) {
        throw new InvalidArgumentException('Choose a valid calendar date.');
    }
    $date = DateTimeImmutable::createFromFormat('!Y-m-d', $value, $fallback->getTimezone());
    if ($date === false || $date->format('Y-m-d') !== $value) {
        throw new InvalidArgumentException('Choose a valid calendar date.');
    }

    return $date;
}

function dateRange(DateTimeImmutable $anchor, string $view): array
{
    [$start, $duration] = match ($view) {
        'day' => [$anchor, new DateInterval('P1D')],
        'week' => [$anchor->modify('monday this week'), new DateInterval('P1W')],
        'month' => [$anchor->modify('first day of this month'), new DateInterval('P1M')],
    };
    return [$start, $start->add($duration), $start->sub($duration)];
}

function rangeTitle(DateTimeImmutable $start, DateTimeImmutable $end, string $view): string
{
    if ($view === 'day') {
        return $start->format('j F Y');
    }
    if ($view === 'month') {
        return $start->format('F Y');
    }

    $last = $end->modify('-1 day');
    $startFormat = $start->format('Y') !== $last->format('Y') ? 'j M Y'
        : ($start->format('m') === $last->format('m') ? 'j' : 'j M');
    return $start->format($startFormat) . ' – ' . $last->format('j M Y');
}

function utcSqlDate(DateTimeImmutable $date): string
{
    return $date->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d H:i:s');
}

function readingsForRange(PDO $db, string $id, DateTimeImmutable $start, DateTimeImmutable $end): PDOStatement
{
    $query = $db->prepare(
        'SELECT sampled_at_utc, sent_polls, lost_polls,
                min_latency_ns, avg_latency_ns, max_latency_ns
         FROM bqm_readings
         WHERE bqm_id = :id AND sampled_at_utc >= :start AND sampled_at_utc < :end
         ORDER BY sampled_at_utc'
    );
    $query->execute(['id' => $id, 'start' => utcSqlDate($start), 'end' => utcSqlDate($end)]);
    return $query;
}

function emptyStats(): array
{
    return [
        'count' => 0, 'sent' => 0, 'lost' => 0, 'peakLoss' => null,
        'latencySum' => 0.0, 'latencyCount' => 0, 'min' => null, 'max' => null,
    ];
}

function addReading(array &$stats, array $row): void
{
    $sent = (int) $row['sent_polls'];
    $lost = (int) $row['lost_polls'];
    $stats['count']++;
    $stats['sent'] += $sent;
    $stats['lost'] += $lost;
    if ($sent > 0) {
        $stats['peakLoss'] = max($stats['peakLoss'] ?? 0, 100 * $lost / $sent);
    }

    // An interval with no successful replies has no measured latency.
    if ($sent <= $lost) {
        return;
    }
    if ($row['avg_latency_ns'] !== null) {
        $stats['latencySum'] += (float) $row['avg_latency_ns'];
        $stats['latencyCount']++;
    }
    if ($row['min_latency_ns'] !== null) {
        $minimum = (float) $row['min_latency_ns'];
        $stats['min'] = min($stats['min'] ?? $minimum, $minimum);
    }
    if ($row['max_latency_ns'] !== null) {
        $maximum = (float) $row['max_latency_ns'];
        $stats['max'] = max($stats['max'] ?? $maximum, $maximum);
    }
}

function metrics(array $stats): array
{
    return [
        'count' => $stats['count'],
        'min' => $stats['min'] === null ? null : $stats['min'] / 1_000_000,
        'avg' => $stats['latencyCount'] ? $stats['latencySum'] / $stats['latencyCount'] / 1_000_000 : null,
        'max' => $stats['max'] === null ? null : $stats['max'] / 1_000_000,
        'loss' => $stats['sent'] ? 100 * $stats['lost'] / $stats['sent'] : null,
        'peakLoss' => $stats['peakLoss'],
    ];
}

function makeSeries(PDOStatement $rows, DateTimeImmutable $start, DateTimeImmutable $end, int $step): array
{
    $first = $start->getTimestamp();
    $endTime = $end->getTimestamp();
    $utc = new DateTimeZone('UTC');
    $slots = [];
    $total = emptyStats();

    while ($row = $rows->fetch()) {
        $time = (new DateTimeImmutable($row['sampled_at_utc'], $utc))->getTimestamp();
        $slot = intdiv($time - $first, $step);
        if (!isset($slots[$slot])) {
            $slots[$slot] = [
                'time' => $step === 100 ? $time : $first + $slot * $step,
                'stats' => emptyStats(),
            ];
        }
        addReading($slots[$slot]['stats'], $row);
        addReading($total, $row);
    }

    $points = [];
    $empty = metrics(emptyStats());
    for ($offset = 0, $time = $first; $time < $endTime; $offset++, $time += $step) {
        $point = $slots[$offset] ?? null;
        $points[] = $point === null
            ? ['x' => $time * 1000, ...$empty]
            : ['x' => $point['time'] * 1000, ...metrics($point['stats'])];
    }

    return [$points, metrics($total)];
}

function chartTicks(DateTimeImmutable $start, DateTimeImmutable $end, string $view): array
{
    $increment = match ($view) {
        'day' => '+4 hours',
        'week' => '+1 day',
        'month' => '+5 days',
    };
    $ticks = [];
    for ($date = $start; $date < $end; $date = $date->modify($increment)) {
        $ticks[] = $date->getTimestamp() * 1000;
    }
    return $ticks;
}

function formatMetric(?float $value, int $precision = 2): string
{
    return $value === null ? '—' : number_format($value, $precision);
}

ini_set('display_errors', '0');
header('Cache-Control: private, no-store');
header('X-Content-Type-Options: nosniff');
header("Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; "
    . "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'");

$error = null;
$monitor = null;
$chart = null;
$summary = null;
$latest = null;
$title = 'Broadband Quality';
try {
    $view = queryText('view') ?? 'day';
    $id = queryText('bqm');
    $dateInput = queryText('date');
    if (!isset(VIEWS[$view])) {
        throw new InvalidArgumentException('Choose a daily, weekly, or monthly view.');
    }
    if ($id !== null && !preg_match('/\A[0-7][0-9A-HJKMNP-TV-Z]{25}\z/i', $id)) {
        throw new InvalidArgumentException('Choose a valid monitor.');
    }
    $id = $id === null ? null : strtoupper($id);

    $config = loadConfig();
    $zone = new DateTimeZone($config['display_timezone'] ?? 'Europe/London');
    $today = new DateTimeImmutable('today', $zone);
    $db = connectDatabase($config['database']);
    $monitors = $db->query('SELECT id, name FROM bqms ORDER BY name, id')->fetchAll();
    if ($id === null) {
        $monitor = $monitors[0] ?? null;
    } else {
        foreach ($monitors as $candidate) {
            if ($candidate['id'] === $id) {
                $monitor = $candidate;
                break;
            }
        }
        if ($monitor === null) {
            http_response_code(404);
            $error = 'This monitor was not found.';
        }
    }

    if ($monitor !== null) {
        $id = $monitor['id'];
        $title = $monitor['name'];
        $query = $db->prepare(
            'SELECT sampled_at_utc FROM bqm_readings WHERE bqm_id = :id ORDER BY sampled_at_utc DESC LIMIT 1'
        );
        $query->execute(['id' => $id]);
        $lastSample = $query->fetchColumn();
        if ($lastSample !== false) {
            $latest = (new DateTimeImmutable($lastSample, new DateTimeZone('UTC')))->setTimezone($zone);
        }

        $anchor = selectedDate($dateInput, $latest ?? $today);
        [$start, $end, $previous] = dateRange($anchor, $view);
        $period = rangeTitle($start, $end, $view);
        $parameters = ['bqm' => $id, 'view' => $view, 'date' => $anchor->format('Y-m-d')];
        $rows = readingsForRange($db, $id, $start, $end);
        [$points, $summary] = makeSeries($rows, $start, $end, VIEWS[$view]['step']);
        if ($summary['count'] > 0) {
            $chart = json_encode([
                'view' => $view, 'timezone' => $zone->getName(), 'points' => $points,
                'start' => $start->getTimestamp() * 1000,
                'end' => $end->getTimestamp() * 1000,
                'ticks' => chartTicks($start, $end, $view),
            ], JSON_THROW_ON_ERROR | JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT);
        }
    }
} catch (InvalidArgumentException $exception) {
    http_response_code(400);
    $error = $exception->getMessage();
} catch (Throwable $exception) {
    http_response_code(500);
    error_log('BQM dashboard: ' . $exception->getMessage());
    $error = 'The dashboard could not load. Check the PHP error log or try again later.';
}
?>
<!doctype html>
<html lang="en-GB">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title><?= h($title) ?> · Broadband Quality</title>
    <link rel="stylesheet" href="dashboard.css">
<?php if ($chart !== null && $error === null): ?>
    <script defer src="chart.umd.min.js"></script>
    <script defer src="dashboard.js"></script>
<?php endif; ?>
</head>
<body>
<header class="topbar">
    <div class="shell topbar-inner">
        <a class="brand" href="?" aria-label="Broadband Quality home">
            <span class="brand-icon" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
            <span>Broadband Quality</span>
        </a>
<?php if ($latest !== null && $error === null): ?>
        <div class="last-reading"><span class="status-dot" aria-hidden="true"></span>
            Latest reading <strong><?= h($latest->format('j M, H:i T')) ?></strong>
        </div>
<?php endif; ?>
    </div>
</header>
<main class="shell main">
<?php if ($error !== null): ?>
    <section class="notice" role="alert">
        <h1>Unable to load dashboard</h1>
        <p><?= h($error) ?></p>
        <a class="button" href="?">Back to dashboard</a>
    </section>
<?php elseif ($monitor === null): ?>
    <section class="notice">
        <h1>No monitors configured</h1>
        <p>Add a monitor to the <code>bqms</code> table to start viewing its readings.</p>
    </section>
<?php else: ?>
    <div class="page-heading">
        <h1><?= h($title) ?></h1>
        <p class="period"><?= h($period) ?><span class="period-divider" aria-hidden="true"></span><?= h($zone->getName()) ?></p>
    </div>

    <section class="controls" aria-label="Dashboard filters">
        <form class="monitor-form" method="get">
            <input type="hidden" name="view" value="<?= h($view) ?>">
            <label for="bqm-select">Monitor</label>
            <div class="control-row">
                <select id="bqm-select" name="bqm">
<?php foreach ($monitors as $option): ?>
                    <option value="<?= h($option['id']) ?>"<?= $option['id'] === $id ? ' selected' : '' ?>><?= h($option['name']) ?></option>
<?php endforeach; ?>
                </select>
                <button class="button button-compact" type="submit">View</button>
            </div>
        </form>

        <nav class="view-controls" aria-label="Chart range">
<?php foreach (VIEWS as $key => $option): ?>
            <a class="range-tab<?= $key === $view ? ' selected' : '' ?>"
               href="<?= h(dashboardUrl([...$parameters, 'view' => $key])) ?>"
               <?= $key === $view ? 'aria-current="page"' : '' ?>><?= h($option['name']) ?></a>
<?php endforeach; ?>
        </nav>

        <form class="date-form" method="get">
            <input type="hidden" name="bqm" value="<?= h($id) ?>">
            <input type="hidden" name="view" value="<?= h($view) ?>">
            <label for="date-select">Date</label>
            <div class="control-row">
                <a class="button arrow-button" href="<?= h(dashboardUrl([...$parameters, 'date' => $previous->format('Y-m-d')])) ?>"
                   aria-label="Previous period" title="Previous period">‹</a>
                <input type="date" id="date-select" name="date" value="<?= h($anchor->format('Y-m-d')) ?>" required>
                <button class="button button-compact" type="submit">Go</button>
                <a class="button arrow-button" href="<?= h(dashboardUrl([...$parameters, 'date' => $end->format('Y-m-d')])) ?>"
                   aria-label="Next period" title="Next period">›</a>
            </div>
        </form>
    </section>

<?php if ($chart === null): ?>
    <section class="notice empty-period">
        <h2>No readings for this period</h2>
        <p>Select another date<?= $latest === null ? ' after the collector has imported readings.' : ', or jump to the latest readings.' ?></p>
<?php if ($latest !== null): ?>
        <a class="button" href="<?= h(dashboardUrl(['bqm' => $id, 'view' => $view])) ?>">View latest</a>
<?php endif; ?>
    </section>
<?php else: ?>
    <dl class="summary" aria-label="Selected period summary">
        <div class="stat">
            <dt>Average latency</dt>
            <dd><?= h(formatMetric($summary['avg'])) ?><?= $summary['avg'] !== null ? ' <span>ms</span>' : '' ?></dd>
        </div>
        <div class="stat">
            <dt>Peak latency</dt>
            <dd><?= h(formatMetric($summary['max'])) ?><?= $summary['max'] !== null ? ' <span>ms</span>' : '' ?></dd>
        </div>
        <div class="stat stat-loss">
            <dt>Packet loss</dt>
            <dd><?= h(formatMetric($summary['loss'])) ?><?= $summary['loss'] !== null ? ' <span>%</span>' : '' ?></dd>
        </div>
        <div class="stat">
            <dt>Intervals recorded</dt>
            <dd><?= number_format($summary['count']) ?></dd>
        </div>
    </dl>

    <section class="chart-card" aria-labelledby="latency-heading">
        <div class="chart-heading">
            <div>
                <h2 id="latency-heading">Latency</h2>
                <p><?= h(VIEWS[$view]['resolution']) ?> · Round-trip time in ms</p>
            </div>
            <ul class="legend" aria-label="Latency series">
                <li><span class="legend-key latency-average"></span>Average</li>
                <li><span class="legend-key latency-range"></span>Min–max</li>
            </ul>
        </div>
        <div class="chart-area">
            <canvas id="latency-chart" role="img" aria-label="Average latency with minimum and maximum range"></canvas>
        </div>
    </section>

    <section class="chart-card" aria-labelledby="loss-heading">
        <div class="chart-heading">
            <div>
                <h2 id="loss-heading">Packet loss</h2>
                <p><?= h(VIEWS[$view]['resolution']) ?> · Share of polls lost</p>
            </div>
            <ul class="legend" aria-label="Packet-loss series">
                <li><span class="legend-key loss-average"></span>Packet loss</li>
<?php if ($view !== 'day'): ?>
                <li><span class="legend-key loss-peak"></span>Worst interval</li>
<?php endif; ?>
            </ul>
        </div>
        <div class="chart-area loss-area">
            <canvas id="loss-chart" role="img" aria-label="Packet loss over the selected period"></canvas>
        </div>
    </section>
    <noscript><p class="notice">Enable JavaScript to view the graphs.</p></noscript>
    <script type="application/json" id="chart-data"><?= $chart ?></script>
<?php endif; ?>
<?php endif; ?>
</main>
</body>
</html>
