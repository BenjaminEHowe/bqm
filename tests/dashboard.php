<?php

declare(strict_types=1);

require_once __DIR__ . '/../public_html/series.php';

function check(bool $condition, string $message): void
{
    if (!$condition) {
        throw new RuntimeException($message);
    }
}

function reading(string $timestamp, int $sent, int $lost, int $ms): array
{
    return [
        'sampled_at_utc' => $timestamp, 'sent_polls' => $sent, 'lost_polls' => $lost,
        'min_latency_ns' => ($ms - 1) * 1_000_000, 'avg_latency_ns' => $ms * 1_000_000,
        'max_latency_ns' => ($ms + 1) * 1_000_000,
    ];
}

$london = new DateTimeZone('Europe/London');
$anchor = new DateTimeImmutable('2026-12-31', $london);
[$start, $end] = dateRange($anchor, 'week');
check(rangeTitle($start, $end, 'week') === '28 Dec 2026 – 3 Jan 2027', 'Week across New Year');
$rows = [
    reading('2026-12-28 00:00:00', 10, 10, 500),
    reading('2026-12-28 00:01:40', 90, 0, 5),
    reading('2026-12-28 00:30:00', 100, 0, 7),
];
[$points, $total] = makeSeries($rows, $start, $end, 'week');
check(count($points) === 7 * 96, 'Weekly quarter-hour slots');
check($points[0]['loss'] == 10 && $points[0]['peakLoss'] == 100, 'Weighted loss and worst interval');
check($points[0]['avg'] == 5 && $points[0]['max'] == 6, 'Ignore latency during total loss');
check($points[1]['loss'] === null && $points[1]['avg'] === null, 'Gap between readings');
check($points[2]['loss'] === 0, 'Zero loss is a measurement');
check($total['count'] === 3 && $total['loss'] == 5 && $total['avg'] == 6, 'Period totals');

[$start, $end] = dateRange(selectedDate('2026-03-29', $anchor), 'day');
[$points] = makeSeries([], $start, $end, 'day');
check(count($points) === 828 && utcSqlDate($end) === '2026-03-29 23:00:00', 'Spring clock change');

[$start, $end] = dateRange(selectedDate('2026-10-25', $anchor), 'day');
[$points] = makeSeries([
    reading('2026-10-25 00:00:05', 10, 0, 4),
    reading('2026-10-25 01:00:05', 10, 0, 8),
], $start, $end, 'day');
check(count($points) === 900, 'Autumn clock change');
check($points[36]['avg'] == 4 && $points[72]['avg'] == 8, 'Separate repeated local times');
check($points[36]['x'] === ($start->getTimestamp() + 3605) * 1000, 'Retain actual daily timestamp');

[$start, $end, $previous] = dateRange(selectedDate('2024-02-29', $anchor), 'month');
[$points] = makeSeries([], $start, $end, 'month');
check(count($points) === 29 * 24 && $previous->format('Y-m-d') === '2024-01-01', 'Leap month');
try {
    selectedDate('2026-02-29', $anchor);
    throw new RuntimeException('Accepted an invalid date');
} catch (InvalidArgumentException $e) {
    // Expected.
}

echo "Dashboard checks passed.\n";
