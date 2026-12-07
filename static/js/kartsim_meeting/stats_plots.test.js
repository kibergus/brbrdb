/*
 * Copyright 2026 Alexey Guseynov (kibergus). All Rights Reserved.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 * ==============================================================================
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
    getTurnDiffColor,
    getRedThreshold,
    computeGroupBTurnDiffs,
    renderStatsMinimap,
    renderTurnGapsPlot,
    renderStatsPlots,
    renderProgressionPlot,
    isSafeProgressionUrl
} from './stats_plots.js';
import { state } from './state.js';
import { selectTurnAndSwitchToMap } from './lap_selection.js';

vi.mock('plotly.js-dist-min', () => ({
    default: {
        react: vi.fn(),
        Plots: { resize: vi.fn() }
    }
}));

vi.mock('./lap_selection.js', () => ({
    selectTurnAndSwitchToMap: vi.fn()
}));

describe('stats_plots.js', () => {
    beforeEach(() => {
        vi.stubGlobal('document', { getElementById: vi.fn().mockReturnValue(null) });
        state.trackData = null;
        state.groupAVisible = true;
        state.groupBVisible = true;
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        delete global.Plotly;
        state.trackData = null;
    });

    it('computes thresholds, diff colors, and Group B mean-minus-min deltas', () => {
        for (const [gap, threshold] of [
            [0, 0.5], [0.2, 0.5], [0.5, 0.5], [0.6, 1.0], [1.0, 1.0], [1.2, 2.0], [2.0, 2.0], [2.5, 4.0]
        ]) {
            expect(getRedThreshold(gap)).toBe(threshold);
        }

        for (const [diff, hex] of [
            [0, '#22c55e'], [0.5, '#eab308'], [1.0, '#ef4444'],
            [1.5, '#ef4444'], [null, '#22c55e'], [undefined, '#22c55e'], [-0.5, '#22c55e']
        ]) {
            expect(getTurnDiffColor(diff)).toBe(hex);
        }

        expect(computeGroupBTurnDiffs([], 3)).toEqual([0, 0, 0]);
        expect(computeGroupBTurnDiffs([{ group: 'A', turn_times: [10, 12, 14] }], 3)).toEqual([0, 0, 0]);

        const diffs = computeGroupBTurnDiffs([
            { group: 'A', turn_times: [8, 8, 8] },
            { group: 'B', turn_times: [10, 15, 20] },
            { group: 'B', turn_times: [12, 17, 22] }
        ], 3);
        expect(diffs[0]).toBeCloseTo(1.0);
        expect(diffs[1]).toBeCloseTo(1.0);
        expect(diffs[2]).toBeCloseTo(1.0);
    });

    it('renders minimap SVG or missing-geometry placeholder', () => {
        const container = { id: 'stats-minimap-container', innerHTML: '' };
        vi.stubGlobal('document', {
            getElementById: (id) => (id === 'stats-minimap-container' ? container : null)
        });

        renderStatsMinimap([]);
        expect(container.innerHTML).toContain('No track geometry available');

        state.trackData = {
            lap_length: 100,
            turns: [
                { name: 'Turn 1', start: 10, apex: [20], end: 30 },
                { name: 'Turn 2', start: 60, apex: [70], end: 80 }
            ],
            center_line: [
                { lat: 50.0, lon: -3.0, dist: 0 },
                { lat: 50.001, lon: -3.0, dist: 25 },
                { lat: 50.001, lon: -3.001, dist: 50 },
                { lat: 50.0, lon: -3.001, dist: 75 },
                { lat: 50.0, lon: -3.0, dist: 100 }
            ]
        };

        renderStatsMinimap([
            { group: 'B', turn_times: [10, 15] },
            { group: 'B', turn_times: [11, 16] }
        ]);
        for (const token of [
            '<svg', 'minimap-underlines', 'minimap-centerlines',
            'minimap-ticks', 'minimap-labels', 'Turn 1', 'Turn 2'
        ]) {
            expect(container.innerHTML).toContain(token);
        }
    });

    it('scales turn gaps y-axis dynamically for small, mid-range, and outlier laps', () => {
        const mockContainer = { id: 'stats-plot-turn-gaps' };
        const mockPlotlyReact = vi.fn();
        global.Plotly = { react: mockPlotlyReact, Plots: { resize: vi.fn() } };
        vi.stubGlobal('document', {
            getElementById: (id) => (id === 'stats-plot-turn-gaps' ? mockContainer : null)
        });
        state.trackData = {
            turns: [{ name: 'Turn 1', start: 10, end: 30 }, { name: 'Turn 2', start: 60, end: 80 }]
        };

        // Tight <0.4s gaps
        renderTurnGapsPlot([
            { group: 'A', is_valid: true, turn_times: [10.0, 15.0], lapId: 'l1', lap_num: 1 },
            { group: 'A', is_valid: true, turn_times: [10.25, 15.15], lapId: 'l2', lap_num: 2 }
        ]);
        let layout = mockPlotlyReact.mock.calls[0][2];
        expect(layout.yaxis.range[1]).toBeLessThanOrEqual(0.5);
        expect(layout.yaxis.tickvals).toContain(0.3);
        expect(layout.yaxis.tickvals).not.toContain(2.0);

        // Spread <2.0s capped at 2.0s
        renderTurnGapsPlot([
            { group: 'A', is_valid: true, turn_times: [10.0, 15.0], lapId: 'l1', lap_num: 1 },
            { group: 'A', is_valid: true, turn_times: [11.8, 16.5], lapId: 'l2', lap_num: 2 }
        ]);
        layout = mockPlotlyReact.mock.calls[1][2];
        expect(layout.yaxis.range[1]).toBeCloseTo(2.12, 1);
        expect(layout.yaxis.tickvals).toEqual([0, 0.5, 1.0, 1.5, 2.0]);

        // Outliers >2.0s separated into scatter trace while capping y-axis at ~2.12
        renderTurnGapsPlot([
            { group: 'A', is_valid: true, turn_times: [10.0, 15.0], lapId: 'l1', lap_num: 1 },
            { group: 'A', is_valid: true, turn_times: [14.5, 15.1], lapId: 'l2', lap_num: 2 }
        ]);
        const dataOutlier = mockPlotlyReact.mock.calls[2][1];
        layout = mockPlotlyReact.mock.calls[2][2];
        expect(dataOutlier.some(d => d.type === 'scatter')).toBe(true);
        expect(layout.yaxis.range[1]).toBeCloseTo(2.12, 1);
        expect(layout.yaxis.tickvals).toEqual([0, 0.5, 1.0, 1.5, 2.0]);
    });

    it('toggles loading and no-data containers cleanly in renderStatsPlots', () => {
        const mockContainer = { id: 'stats-plots-container', style: { display: '' } };
        const mockNoData = { id: 'stats-no-data', style: { display: '' } };
        const mockLoading = { id: 'stats-loading', style: { display: '' } };

        vi.stubGlobal('document', {
            getElementById: vi.fn((id) => {
                if (id === 'stats-plots-container') return mockContainer;
                if (id === 'stats-no-data') return mockNoData;
                if (id === 'stats-loading') return mockLoading;
                return null;
            }),
            querySelectorAll: vi.fn().mockReturnValue([])
        });
        state.getActiveGroups = () => ['A', 'B'];
        state.groupSelections = { A: new Set(), B: new Set() };
        state.lapDataLookup = {};

        state.isLoadingTelemetry = true;
        renderStatsPlots();
        expect([mockLoading.style.display, mockNoData.style.display, mockContainer.style.display]).toEqual([
            'flex', 'none', 'none'
        ]);

        state.isLoadingTelemetry = false;
        renderStatsPlots();
        expect([mockLoading.style.display, mockNoData.style.display, mockContainer.style.display]).toEqual([
            'none', 'block', 'none'
        ]);
    });

    it('matches exact or first-tspan turn names before substrings when clicking turn labels', () => {
        let clickHandler = null;
        const mockContainer = {
            id: 'stats-plot-turn-gaps',
            addEventListener: vi.fn((ev, cb) => {
                if (ev === 'click') clickHandler = cb;
            })
        };
        global.Plotly = { react: vi.fn(), Plots: { resize: vi.fn() } };
        vi.stubGlobal('document', {
            getElementById: (id) => (id === 'stats-plot-turn-gaps' ? mockContainer : null)
        });

        state.trackData = {
            turns: Array.from({ length: 10 }, (_, i) => ({
                name: `Turn ${i + 1}`,
                start: i * 100,
                end: i * 100 + 50
            }))
        };
        renderTurnGapsPlot([
            { group: 'A', is_valid: true, turn_times: Array(10).fill(10.0), lapId: 'l1', lap_num: 1 }
        ]);
        expect(clickHandler).toBeTypeOf('function');

        selectTurnAndSwitchToMap.mockClear();
        clickHandler({
            target: {
                closest: () => ({
                    textContent: 'Turn 10',
                    querySelector: () => null
                })
            }
        });
        expect(selectTurnAndSwitchToMap).toHaveBeenCalledWith(9);

        selectTurnAndSwitchToMap.mockClear();
        clickHandler({
            target: {
                closest: () => ({
                    textContent: 'Turn 10.12 s',
                    querySelector: () => ({ textContent: 'Turn 1' })
                })
            }
        });
        expect(selectTurnAndSwitchToMap).toHaveBeenCalledWith(0);
    });

    it('validates progression URLs safely', () => {
        expect(isSafeProgressionUrl('/telemetry/kartsim/iame/2026-12-07/Track')).toBe(true);
        expect(isSafeProgressionUrl('https://example.com/path')).toBe(true);
        expect(isSafeProgressionUrl('//evil.com/path')).toBe(false);
        expect(isSafeProgressionUrl('javascript:alert(1)')).toBe(false);
        expect(isSafeProgressionUrl('')).toBe(false);
        expect(isSafeProgressionUrl(null)).toBe(false);
    });

    it('renders Plotly progression violins, trend line, outliers, deleted laps, and escapes HTML', () => {
        const mockGd = {
            id: 'stats-plot-progression-0',
            addEventListener: vi.fn(),
            on: vi.fn()
        };
        const mockPlotlyReact = vi.fn();
        global.Plotly = { react: mockPlotlyReact, Plots: { resize: vi.fn() } };

        renderProgressionPlot(mockGd, {
            title: 'Dry Conditions',
            ymin: 60.0,
            ymax: 70.0,
            best_lap: 62.5,
            dates: [
                {
                    date: '2026-11-24',
                    url: '/telemetry/kartsim/iame/2026-11-24/Willow%20Springs',
                    has_telemetry: true,
                    is_current: false,
                    best_lap: 64.0,
                    pace: 65.5,
                    lap_count: 3,
                    laps: [
                        { t: 64.0, lap: 1, session: '<b>Practice</b>', driver: '<script>x</script>' },
                        { t: 66.0, lap: 2, session: 'Practice', driver: 'Driver A' },
                        { t: 75.0, lap: 3, session: 'Practice', driver: 'Driver A' }, // Outlier > ymax
                        { t: 63.0, lap: 4, session: 'Practice', driver: 'Driver A', deleted: true }
                    ]
                },
                {
                    date: '2026-12-07',
                    url: '/telemetry/kartsim/iame/2026-12-07/Willow%20Springs',
                    has_telemetry: true,
                    is_current: true,
                    best_lap: 62.5,
                    pace: 63.1,
                    lap_count: 1,
                    laps: [
                        { t: 62.5, lap: 1, session: 'Qualifying', driver: 'Driver A' }
                    ]
                }
            ]
        }, '2026-12-07');

        expect(mockPlotlyReact).toHaveBeenCalledTimes(1);
        const [, data, layout, config] = mockPlotlyReact.mock.calls[0];
        expect(config).toEqual({ responsive: true, displayModeBar: false });

        const violins = data.filter(t => t.type === 'violin');
        expect(violins).toHaveLength(2);
        expect(violins[0].line.color).toBe('#38bdf8');
        expect(violins[1].line.color).toBe('#fb923c');
        expect(violins[0].orientation).toBe('v');
        expect(violins[0].width).toBeUndefined();
        expect(violins[0].text[0]).toContain('&lt;b&gt;Practice&lt;/b&gt;');
        expect(violins[0].text[0]).toContain('&lt;script&gt;x&lt;/script&gt;');

        expect(layout.xaxis.type).toBe('category');
        expect(layout.violinmode).toBe('overlay');
        expect(layout.violingap).toBe(0.3);
        expect(layout.violingroupgap).toBe(0);

        const bestTrace = data.find(t => t.name === 'Best Lap');
        expect(bestTrace).toBeDefined();
        expect(bestTrace.y).toEqual([64.0, 62.5]);

        const outlierTrace = data.find(t => t.name === 'Outliers');
        expect(outlierTrace).toBeDefined();
        expect(outlierTrace.x).toEqual(['2026-11-24']);
        expect(outlierTrace.y[0]).toBeGreaterThan(70.0);

        const deletedTrace = data.find(t => t.name === 'Deleted Laps');
        expect(deletedTrace).toBeDefined();
        expect(deletedTrace.marker.symbol).toBe('x');

        // >= 60s y-axis tick formatting as M:SS
        expect(layout.yaxis.ticktext.some(lbl => lbl.includes(':'))).toBe(true);
        expect(layout.xaxis.ticktext[1]).toContain('#fb923c');
    });

    it('tightens progression y-axis when there are no outliers and handles click navigation safely', () => {
        let domClickHandler = null;
        let plotlyClickHandler = null;
        const mockGd = {
            id: 'stats-plot-progression-0',
            addEventListener: vi.fn((ev, cb) => {
                if (ev === 'click') domClickHandler = cb;
            }),
            on: vi.fn((ev, cb) => {
                if (ev === 'plotly_click') plotlyClickHandler = cb;
            })
        };
        global.Plotly = { react: vi.fn(), Plots: { resize: vi.fn() } };
        const onNavigate = vi.fn();

        renderProgressionPlot(mockGd, {
            title: 'All Conditions',
            ymin: 46.0,
            ymax: 61.0,
            best_lap: 47.64,
            dates: [
                {
                    date: '2026-11-24',
                    url: '/telemetry/kartsim/iame/2026-11-24/Willow',
                    has_telemetry: true,
                    is_current: false,
                    best_lap: 49.0,
                    laps: [{ t: 49.0, lap: 1, session: 'Practice', driver: 'A' }]
                },
                {
                    date: '2026-12-06',
                    url: 'javascript:alert(1)',
                    has_telemetry: false,
                    is_current: false,
                    best_lap: 48.0,
                    laps: [{ t: 48.0, lap: 1, session: 'Practice', driver: 'A' }]
                },
                {
                    date: '2026-12-07',
                    url: '/telemetry/kartsim/iame/2026-12-07/Willow',
                    has_telemetry: true,
                    is_current: true,
                    best_lap: 47.64,
                    laps: [{ t: 47.64, lap: 1, session: 'Practice', driver: 'A' }]
                }
            ]
        }, '2026-12-07', onNavigate);

        const [, , layout] = global.Plotly.react.mock.calls[0];
        // Tightened below full ymax=61 since max observed is 49
        expect(layout.yaxis.range[1]).toBeLessThan(61.0);

        // Clicking current date tick should not navigate
        domClickHandler({
            ctrlKey: false,
            metaKey: false,
            target: {
                closest: () => ({
                    textContent: '2026-12-07 47.640',
                    querySelector: () => ({ textContent: '2026-12-07' })
                })
            }
        });
        expect(onNavigate).not.toHaveBeenCalled();

        // Clicking unsafe URL should not navigate
        plotlyClickHandler({ points: [{ x: '2026-12-06' }], event: {} });
        expect(onNavigate).not.toHaveBeenCalled();

        // Clicking valid previous date tick navigates
        domClickHandler({
            ctrlKey: true,
            metaKey: false,
            target: {
                closest: () => ({
                    textContent: '2026-11-24 49.000',
                    querySelector: () => ({ textContent: '2026-11-24' })
                })
            }
        });
        expect(onNavigate).toHaveBeenCalledWith('/telemetry/kartsim/iame/2026-11-24/Willow', true);

        // Clicking point navigates in same tab
        onNavigate.mockClear();
        plotlyClickHandler({ points: [{ x: '2026-11-24' }], event: { ctrlKey: false, metaKey: false } });
        expect(onNavigate).toHaveBeenCalledWith('/telemetry/kartsim/iame/2026-11-24/Willow', false);
    });
});
