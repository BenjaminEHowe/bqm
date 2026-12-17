'use strict';

(() => {
    const source = document.getElementById('chart-data');
    if (!source || typeof Chart === 'undefined') return;

    const { view, timezone, points, start, end, ticks } = JSON.parse(source.textContent);
    const dayView = view === 'day';
    const clock = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
    const date = { day: 'numeric', month: 'short' };
    const tickLabel = new Intl.DateTimeFormat('en-GB', {
        timeZone: timezone, ...(dayView ? clock : date),
    });
    const tooltipLabel = new Intl.DateTimeFormat('en-GB', {
        timeZone: timezone, weekday: 'short', ...date, ...clock, timeZoneName: 'short',
    });
    const decimal = new Intl.NumberFormat('en-GB', { maximumFractionDigits: 2 });
    const grid = '#e8eef1';
    const teal = '#007e74';

    const charts = [];
    let hoverTime = null;
    const linkedCursor = {
        id: 'linkedCursor',
        afterEvent(chart, args) {
            const next = args.inChartArea && args.event.type !== 'mouseout'
                ? chart.scales.x.getValueForPixel(args.event.x) : null;
            if (next === hoverTime) return;
            hoverTime = next;
            args.changed = true;
            for (const other of charts) {
                if (other !== chart) other.draw();
            }
        },
        afterDatasetsDraw(chart) {
            if (hoverTime === null) return;
            const x = chart.scales.x.getPixelForValue(hoverTime);
            const { ctx, chartArea } = chart;
            if (x < chartArea.left || x > chartArea.right) return;
            ctx.save();
            ctx.strokeStyle = '#78919b';
            ctx.lineWidth = 1;
            ctx.setLineDash([3, 4]);
            ctx.beginPath();
            ctx.moveTo(x, chartArea.top);
            ctx.lineTo(x, chartArea.bottom);
            ctx.stroke();
            ctx.restore();
        },
    };

    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    Chart.defaults.font.size = 11;
    Chart.defaults.color = '#566a79';

    function values(metric) {
        return points.map(point => ({ x: point.x, y: point[metric] }));
    }

    function chartOptions(unit, maximum, tooltipBody, tooltipFilter) {
        return {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            parsing: false,
            normalized: true,
            interaction: { mode: 'index', intersect: false, axis: 'x' },
            layout: { padding: { right: 8, top: 8 } },
            plugins: {
                legend: { display: false },
                tooltip: {
                    backgroundColor: '#1c2d3b',
                    padding: 12,
                    displayColors: false,
                    filter: tooltipFilter,
                    callbacks: {
                        title(items) {
                            return items.length ? tooltipLabel.format(items[0].parsed.x) : '';
                        },
                        label: tooltipBody,
                    },
                },
            },
            scales: {
                x: {
                    type: 'linear',
                    min: start,
                    max: end,
                    offset: false,
                    border: { color: grid },
                    grid: { display: false },
                    afterBuildTicks(scale) {
                        scale.ticks = ticks.map(value => ({ value }));
                    },
                    ticks: {
                        callback: value => tickLabel.format(value),
                        autoSkip: true,
                        maxRotation: 0,
                        padding: 8,
                    },
                },
                y: {
                    min: 0,
                    ...(maximum === null ? { suggestedMax: 5 } : { max: maximum }),
                    afterFit(scale) { scale.width = 58; },
                    border: { display: false },
                    grid: { color: grid, tickLength: 0 },
                    ticks: {
                        maxTicksLimit: 6,
                        padding: 10,
                        callback: value => decimal.format(value) + unit,
                    },
                },
            },
        };
    }

    function formatted(value, unit) {
        return value === null ? '—' : decimal.format(value) + unit;
    }

    function addChart(id, type, datasets, options) {
        charts.push(new Chart(document.getElementById(id), {
            type, data: { datasets }, options, plugins: [linkedCursor],
        }));
    }

    const band = { pointRadius: 0, pointHoverRadius: 0 };
    const latencyDatasets = [
        { ...band, label: 'Minimum', data: values('min'), borderWidth: 0, order: 3 },
        {
            ...band, label: 'Min–max', data: values('max'), fill: 0, order: 2,
            borderColor: 'rgba(0, 126, 116, 0.32)',
            backgroundColor: 'rgba(0, 126, 116, 0.14)',
            borderWidth: 1,
        },
        {
            label: 'Average', data: values('avg'), order: 1,
            borderColor: teal, borderWidth: 2,
            // Show isolated readings where there is no line segment.
            pointRadius: points.map((point, i) =>
                point.avg !== null && points[i - 1]?.avg == null && points[i + 1]?.avg == null ? 2.5 : 0
            ),
            pointBackgroundColor: teal,
            pointHoverRadius: 4,
            pointHoverBackgroundColor: teal,
            pointHoverBorderColor: '#fff',
            pointHoverBorderWidth: 2,
        },
    ];
    const latencyOptions = chartOptions(' ms', null, item => {
        const { min, max, avg } = points[item.dataIndex];
        return item.datasetIndex === 1
            ? 'Min–max: ' + formatted(min, ' ms') + ' – ' + formatted(max, ' ms')
            : 'Average: ' + formatted(avg, ' ms');
    }, item => item.datasetIndex !== 0);
    addChart('latency-chart', 'line', latencyDatasets, latencyOptions);

    const lossDatasets = [{
        label: 'Packet loss',
        data: values('loss'),
        backgroundColor: '#cf5475',
        hoverBackgroundColor: '#b63d5c',
        borderRadius: 2,
        maxBarThickness: 8,
        minBarLength: 1,
        order: 1,
    }];
    if (!dayView) {
        lossDatasets.push({
            type: 'line',
            label: 'Worst interval',
            data: points.map(point => ({
                x: point.x,
                y: point.peakLoss > point.loss ? point.peakLoss : null,
            })),
            showLine: false,
            pointRadius: 2.3,
            pointHoverRadius: 4,
            pointBackgroundColor: '#892347',
            pointBorderWidth: 0,
            order: 0,
        });
    }
    const lossOptions = chartOptions('%', 100, item => {
        const { loss, peakLoss } = points[item.dataIndex];
        const label = 'Packet loss: ' + formatted(loss, '%');
        return dayView ? label : [label, 'Worst interval: ' + formatted(peakLoss, '%')];
    }, item => item.datasetIndex === 0);
    addChart('loss-chart', 'bar', lossDatasets, lossOptions);

    window.addEventListener('beforeprint', () => {
        hoverTime = null;
        // A browser can fire beforeprint before applying its print media styles.
        const style = getComputedStyle(document.documentElement);
        const pixels = property => parseFloat(style.getPropertyValue(property)) * 96 / 25.4;
        const width = Math.floor(pixels('--print-body-width') - 2 * pixels('--print-chart-inset') - 2);
        for (const chart of charts) {
            chart.setActiveElements([]);
            chart.tooltip.setActiveElements([], { x: 0, y: 0 });
            chart.options.devicePixelRatio = 2;
            const height = chart.canvas.id === 'loss-chart' ? '--print-loss-height' : '--print-latency-height';
            chart.resize(width, Math.floor(pixels(height)));
        }
    });

    window.addEventListener('afterprint', () => {
        for (const chart of charts) {
            delete chart.options.devicePixelRatio;
            chart.resize();
        }
    });
})();
