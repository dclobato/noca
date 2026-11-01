// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/** One stacked distribution, vertical beside its table and horizontal below it. */
window.NocaReportDistribution = (function () {
    'use strict';

    function isVertical(element, table) {
        return element.getBoundingClientRect().left >= table.parentElement.getBoundingClientRect().right - 1;
    }

    function grid(element, table, vertical) {
        if (!vertical) return { left: 12, right: 12, top: 16, bottom: 55 };
        var rows = table.querySelectorAll('tbody tr');
        var top = 16;
        var bottom = 40;
        if (rows.length) {
            var origin = element.getBoundingClientRect().top;
            top = Math.max(12, rows[0].getBoundingClientRect().top - origin);
            bottom = Math.max(32, element.clientHeight - (rows[rows.length - 1].getBoundingClientRect().bottom - origin));
        }
        return { left: 45, right: 12, top: top, bottom: bottom };
    }

    function option(element, table, title, items) {
        var vertical = isVertical(element, table);
        var total = items.reduce(function (sum, item) { return sum + item.value; }, 0);
        var values = {
            type: 'value', min: 0, max: total || 1, minInterval: 1,
            name: title, nameLocation: vertical ? 'end' : 'middle', nameGap: vertical ? 12 : 28
        };
        var category = {
            type: 'category', data: [title],
            axisLabel: { show: false }, axisTick: { show: false }, axisLine: { show: false }
        };
        return {
            animation: false,
            tooltip: {
                trigger: 'item',
                formatter: function (params) {
                    var percent = total ? params.value * 100 / total : 0;
                    return params.seriesName + ': ' + params.value + ' (' + percent.toFixed(2) + '%)';
                }
            },
            grid: grid(element, table, vertical),
            xAxis: vertical ? category : values,
            yAxis: vertical ? values : category,
            // A is at the top vertically and at the left horizontally.
            series: (vertical ? items.slice().reverse() : items).map(function (item) {
                var percent = total ? item.value * 100 / total : 0;
                return {
                    name: item.name,
                    type: 'bar',
                    stack: 'total',
                    barMaxWidth: vertical ? 80 : 48,
                    itemStyle: { color: item.color, borderColor: NocaECharts.tokens().axis, borderWidth: 1 },
                    label: {
                        show: percent >= (vertical ? 3 : 5),
                        position: 'inside',
                        formatter: vertical ? item.name + '\n' + percent.toFixed(1) + '%' : item.name
                    },
                    data: [item.value]
                };
            })
        };
    }

    function mount(element, title, items) {
        if (!element || !items || !items.length) return;
        var table = element.parentElement.querySelector('table');
        try {
            element.textContent = '';
            var manager = NocaECharts.create(element);
            manager.render(function (chart) { chart.setOption(option(element, table, title, items)); });
        } catch (_error) {
            element.textContent = 'Chart unavailable. Reload the page to try again.';
            return;
        }
        var pending = false;
        var observer = new ResizeObserver(function () {
            if (pending) return;
            pending = true;
            requestAnimationFrame(function () {
                pending = false;
                // Theme changes recreate instances; PDF freezing disposes them.
                var chart = window.echarts && window.echarts.getInstanceByDom(element);
                if (!chart) return;
                chart.resize();
                chart.setOption(option(element, table, title, items), { notMerge: true });
            });
        });
        observer.observe(element);
        observer.observe(table);
    }

    return { mount: mount };
}());
