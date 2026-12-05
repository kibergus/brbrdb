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
    renderStatsPlots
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
});
