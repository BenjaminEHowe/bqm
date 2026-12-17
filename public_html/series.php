<?php

declare(strict_types=1);

const VIEWS = [
    'day' => ['name' => 'Daily', 'step' => 100, 'resolution' => '100-second intervals'],
    'week' => ['name' => 'Weekly', 'step' => 900, 'resolution' => '15-minute intervals'],
    'month' => ['name' => 'Monthly', 'step' => 3600, 'resolution' => 'Hourly intervals'],
];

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
    $startFormat = match (true) {
        $start->format('Y') !== $last->format('Y') => 'j M Y',
        $start->format('m') !== $last->format('m') => 'j M',
        default => 'j',
    };
    return $start->format($startFormat) . ' – ' . $last->format('j M Y');
}

function utcSqlDate(DateTimeImmutable $date): string
{
    return $date->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d H:i:s');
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

function makeSeries(iterable $rows, DateTimeImmutable $start, DateTimeImmutable $end, string $view): array
{
    $step = VIEWS[$view]['step'];
    // Use elapsed seconds so both occurrences of a repeated local hour get their own slots.
    $first = $start->getTimestamp();
    $slots = array_fill(0, (int) ceil(($end->getTimestamp() - $first) / $step), emptyStats());
    $utc = new DateTimeZone('UTC');
    $total = emptyStats();

    foreach ($rows as $row) {
        $time = (new DateTimeImmutable($row['sampled_at_utc'], $utc))->getTimestamp();
        $slot = intdiv($time - $first, $step);
        if ($view === 'day') {
            $slots[$slot]['time'] ??= $time;
        }
        addReading($slots[$slot], $row);
        addReading($total, $row);
    }

    $points = [];
    foreach ($slots as $index => $stats) {
        $time = $stats['time'] ?? $first + $index * $step;
        $points[] = ['x' => $time * 1000, ...metrics($stats)];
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
