'use strict';

(() => {
    const source = document.getElementById('chart-data');
    if (!source || typeof Chart === 'undefined') return;

    const { view, timezone, points, start, end, ticks } = JSON.parse(source.textContent);
    const dayView = view === 'day';
    const tickLabel = new Intl.DateTimeFormat('en-GB', dayView
        ? { timeZone: timezone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }
        : { timeZone: timezone, day: 'numeric', month: 'short' });
    const tooltipLabel = new Intl.DateTimeFormat('en-GB', {
        timeZone: timezone, weekday: 'short', day: 'numeric', month: 'short',
        hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short',
    });
    const decimal = new Intl.NumberFormat('en-GB', { maximumFractionDigits: 2 });
    const ink = '#1c2d3b';
    const axis = '#566a79';
    const grid = '#e8eef1';
    const teal = '#007e74';
    const rose = '#b63d5c';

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
    Chart.defaults.color = axis;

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
                    backgroundColor: ink,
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

    charts.push(new Chart(document.getElementById('latency-chart'), {
        type: 'line',
        plugins: [linkedCursor],
        data: {
            datasets: [
                {
                    label: 'Minimum',
                    data: values('min'),
                    borderWidth: 0,
                    pointRadius: 0,
                    pointHoverRadius: 0,
                    order: 3,
                },
                {
                    label: 'Min–max',
                    data: values('max'),
                    borderColor: 'rgba(0, 126, 116, 0.32)',
                    borderWidth: 1,
                    backgroundColor: 'rgba(0, 126, 116, 0.14)',
                    pointRadius: 0,
                    pointHoverRadius: 0,
                    fill: 0,
                    order: 2,
                },
                {
                    label: 'Average',
                    data: values('avg'),
                    borderColor: teal,
                    borderWidth: 2,
                    pointRadius: 0,
                    pointHoverRadius: 4,
                    pointHoverBackgroundColor: teal,
                    pointHoverBorderColor: '#fff',
                    pointHoverBorderWidth: 2,
                    order: 1,
                },
            ],
        },
        options: chartOptions(' ms', null, item => {
            const point = points[item.dataIndex];
            return item.datasetIndex === 1
                ? 'Min–max: ' + formatted(point.min, ' ms') + ' – ' + formatted(point.max, ' ms')
                : 'Average: ' + formatted(point.avg, ' ms');
        }, item => item.datasetIndex !== 0),
    }));

    const lossDatasets = [{
        label: 'Packet loss',
        data: values('loss'),
        backgroundColor: '#cf5475',
        hoverBackgroundColor: rose,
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
    charts.push(new Chart(document.getElementById('loss-chart'), {
        type: 'bar',
        plugins: [linkedCursor],
        data: { datasets: lossDatasets },
        options: chartOptions('%', 100, item => {
            const point = points[item.dataIndex];
            const loss = 'Packet loss: ' + formatted(point.loss, '%');
            return dayView ? loss : [loss, 'Worst interval: ' + formatted(point.peakLoss, '%')];
        }, item => item.datasetIndex === 0),
    }));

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
