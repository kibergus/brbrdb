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
    findSegmentIndex,
    getPointAtDistance,
    getPointsAtDistancesMonotonic,
    precalculateLapData,
    getMinSpeedInRange,
    fetchTelemetryChannel
} from './telemetry.js';
import { getSteeringTicks, addTrace, renderSpeedPlot, renderDeltaPlot, renderSingleChannelPlot } from './plots_sync.js';
import { state } from './state.js';

function makeDeltaBuffer(blocks) {
    const totalBytes = blocks.reduce((sum, b) => sum + 20 + b.deltas.length * 2, 0);
    const buffer = new ArrayBuffer(totalBytes);
    const view = new DataView(buffer);
    let pos = 0;
    for (const { offset, scale, deltas } of blocks) {
        view.setFloat64(pos, offset, true);
        view.setFloat64(pos + 8, scale, true);
        view.setUint32(pos + 16, deltas.length, true);
        new Int16Array(buffer, pos + 20, deltas.length).set(deltas);
        pos += 20 + deltas.length * 2;
    }
    return buffer;
}

describe('telemetry.js', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
        state.plotTraceVisibility = {};
        state.allSessionsData = [];
        state.lapDataLookup = {};
        state.groupSelectionsMap = { A: new Set(), B: new Set() };
    });

    it('finds segment indices for interior, boundaries, out-of-range, and empty arrays', () => {
        const points = [{ dist: 0 }, { dist: 10 }, { dist: 20 }, { dist: 30 }];
        expect(findSegmentIndex(points, 15)).toBe(1);
        expect(findSegmentIndex(points, 0)).toBe(0);
        expect(findSegmentIndex(points, 30)).toBe(2);
        expect(findSegmentIndex(points, 35)).toBe(-1);
        expect(findSegmentIndex(points, -5)).toBe(-1);
        expect(findSegmentIndex([], 10)).toBe(-1);
    });

    it('interpolates single and monotonic distances and clamps out-of-range inputs', () => {
        const lap = {
            points: [
                { dist: 0, speed: 50, time: 0 },
                { dist: 10, speed: 70, time: 1 },
                { dist: 20, speed: 90, time: 2 }
            ]
        };

        expect(getPointAtDistance(lap, 5)).toMatchObject({ speed: 60, time: 0.5 });
        expect(getPointAtDistance(lap, 10)).toMatchObject({ speed: 70, time: 1 });
        expect(getPointAtDistance(lap, -5)).toMatchObject({ dist: 0, speed: 50 });
        expect(getPointAtDistance(lap, 25)).toMatchObject({ dist: 20, speed: 90 });

        const mono = getPointsAtDistancesMonotonic(lap, [5, 10, 15], ['speed', 'time']);
        expect(mono).toHaveLength(3);
        expect(mono[0]).toMatchObject({ speed: 60, time: 0.5 });
        expect(mono[1]).toMatchObject({ speed: 70, time: 1 });
        expect(mono[2]).toMatchObject({ speed: 80, time: 1.5 });

        const clamped = getPointsAtDistancesMonotonic(lap, [-5, 25], ['speed']);
        expect(clamped.map(p => p.speed)).toEqual([50, 90]);
        expect(getPointsAtDistancesMonotonic({ points: [] }, [5])).toEqual([]);

        // Null endpoint gaps are omitted rather than interpolated toward 0
        const gappedLap = {
            points: [
                { dist: 0, speed: 60, time: 0 },
                { dist: 10, speed: null, time: 1 }
            ]
        };
        expect(getPointAtDistance(gappedLap, 5, 'speed').speed).toBeUndefined();
        expect(getPointAtDistance(gappedLap, 5).speed).toBeUndefined();
        expect(getPointAtDistance(gappedLap, 5).time).toBeCloseTo(0.5);
        expect(getPointsAtDistancesMonotonic(gappedLap, [5], ['speed', 'time'])[0]).toMatchObject({ dist: 5, time: 0.5 });
        expect(getPointsAtDistancesMonotonic(gappedLap, [5], ['speed'])[0].speed).toBeUndefined();
    });

    it('precalculates braking onsets (>5 threshold) and forward/central/backward acceleration', () => {
        const brakeLap = {
            points: [
                { dist: 0, brake: 0 },
                { dist: 10, brake: 10 },
                { dist: 20, brake: 20 },
                { dist: 30, brake: 0 },
                { dist: 40, brake: 60 }
            ]
        };
        precalculateLapData(brakeLap);
        expect(brakeLap.brakingPoints).toEqual([10, 40]);

        const subThresholdLap = {
            points: [{ dist: 0, brake: 0 }, { dist: 10, brake: 4 }, { dist: 20, brake: 3 }]
        };
        precalculateLapData(subThresholdLap);
        expect(subThresholdLap.brakingPoints).toEqual([]);

        const accelLap = {
            points: [
                { time: 0, speed: 36 },
                { time: 1, speed: 72 },
                { time: 2, speed: 108 }
            ]
        };
        precalculateLapData(accelLap);
        expect(accelLap.points[0].acceleration).toBeCloseTo(10);
        expect(accelLap.points[1].acceleration).toBeCloseTo(10);
        expect(accelLap.points[2].acceleration).toBeCloseTo(10);
    });

    it('computes minimum speed in normal, fallbackApex, wrap-around, and empty ranges', () => {
        const lap = {
            points: [
                { dist: 0, speed: 80 },
                { dist: 10, speed: 75 },
                { dist: 20, speed: 65 },
                { dist: 30, speed: 60 },
                { dist: 40, speed: 70 },
                { dist: 50, speed: 85 }
            ]
        };

        expect(getMinSpeedInRange(lap, 15, 45)).toBe(60);
        expect(getMinSpeedInRange(lap, null, null)).toBeNull();
        expect(getMinSpeedInRange(lap, null, null, 30)).toBe(60);
        expect(getMinSpeedInRange(lap, 40, 15)).toBe(70);
        expect(getMinSpeedInRange({ points: [] }, 0, 50)).toBeNull();
        expect(getMinSpeedInRange({}, 0, 50)).toBeNull();
    });

    it('fetches and decodes single-block, multi-block, short, and csv_file-parameterized binary channels', async () => {
        vi.stubGlobal('window', {
            location: { origin: 'http://localhost' },
            KART_CONFIG: { getTrackPointsUrl: 'http://localhost/api/telemetry' }
        });

        const singleBuf = makeDeltaBuffer([{ offset: 10.5, scale: 0.02, deltas: [100, -50, -32768, 20] }]);
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, arrayBuffer: () => Promise.resolve(singleBuf) }));
        expect(await fetchTelemetryChannel('session1', 'Speed')).toEqual([12.5, 11.5, null, 11.9]);

        const multiBuf = makeDeltaBuffer([
            { offset: 36000.0, scale: 0.0001, deltas: [0, 100, 100] },
            { offset: 36600.5, scale: 0.0005, deltas: [0, -32768, 20] }
        ]);
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, arrayBuffer: () => Promise.resolve(multiBuf) }));
        const multiRes = await fetchTelemetryChannel('session1', 'Time');
        expect(multiRes).toHaveLength(6);
        expect(multiRes[0]).toBeCloseTo(36000.0, 6);
        expect(multiRes[1]).toBeCloseTo(36000.01, 6);
        expect(multiRes[2]).toBeCloseTo(36000.02, 6);
        expect(multiRes[3]).toBeCloseTo(36600.5, 6);
        expect(multiRes[4]).toBeNull();
        expect(multiRes[5]).toBeCloseTo(36600.51, 6);

        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, arrayBuffer: () => Promise.resolve(new ArrayBuffer(16)) }));
        expect(await fetchTelemetryChannel('session1', 'Speed')).toEqual([]);

        const fetchSpy = vi.fn().mockResolvedValue({ ok: true, arrayBuffer: () => Promise.resolve(new ArrayBuffer(0)) });
        vi.stubGlobal('fetch', fetchSpy);
        await fetchTelemetryChannel('session1', 'Speed', 'session1_driver.csv');
        expect(fetchSpy.mock.calls[0][0]).toContain('csv_file=session1_driver.csv');
        expect(fetchSpy.mock.calls[0][0]).toContain('session_id=session1');
    });

    it('re-exports getSteeringTicks and preserves addTrace legendonly visibility across Group B suffix', () => {
        expect(getSteeringTicks(-30, 30)).toEqual({
            tickvals: [-30, -20, -10, 0, 10, 20, 30],
            ticktext: ['30 R', '20 R', '10 R', '0', '10 L', '20 L', '30 L']
        });
        const asym = getSteeringTicks(-15, 45);
        expect(asym.ticktext[asym.tickvals.indexOf(-20)]).toBe('20 R');
        expect(asym.ticktext[asym.tickvals.indexOf(0)]).toBe('0');
        expect(asym.ticktext[asym.tickvals.indexOf(50)]).toBe('50 L');
        expect(getSteeringTicks(Infinity, -Infinity).ticktext).toEqual(expect.arrayContaining(['0', '45 R', '45 L']));

        const lap = {
            id: 'lap1',
            lap_num: 1,
            points: [{ dist: 0, sp_fl: 5, sp_rl: 2 }, { dist: 10, sp_fl: 6, sp_rl: 3 }]
        };
        state.currentActivePlotTab = 'slide';

        state.plotTraceVisibility = {};
        const dDefault = [];
        addTrace(dDefault, lap, 'sp_fl', 'blue', 2, 'solid', 'FL');
        expect(dDefault[0].visible).toBe(true);

        state.plotTraceVisibility = { slide: { FL: 'legendonly', RL: true } };
        const dConfigured = [];
        addTrace(dConfigured, lap, 'sp_fl', 'blue', 2, 'solid', 'FL');
        addTrace(dConfigured, lap, 'sp_rl', 'red', 2, 'solid', 'RL');
        addTrace(dConfigured, lap, 'sp_fl', 'blue', 1.5, 'dash', 'FL (B)');
        expect(dConfigured.map(t => t.visible)).toEqual(['legendonly', true, 'legendonly']);
    });

    describe('renderSpeedPlot and renderDeltaPlot group visibility and heatmap switching', () => {
        let speedEl;
        let deltaEl;
        let mockNewPlot;
        let mockReact;
        let mockPurge;

        const lapA1 = {
            lapId: 'lapA1',
            lap_num: 1,
            lap_time: '1:00.000',
            points: [{ dist: 0, speed: 60, time: 0 }, { dist: 100, speed: 70, time: 5 }, { dist: 200, speed: 80, time: 10 }]
        };
        const lapA2 = {
            lapId: 'lapA2',
            lap_num: 2,
            lap_time: '1:01.000',
            points: [{ dist: 0, speed: 58, time: 0 }, { dist: 100, speed: 68, time: 5.2 }, { dist: 200, speed: 78, time: 10.3 }]
        };
        const lapB1 = {
            lapId: 'lapB1',
            lap_num: 3,
            lap_time: '1:02.000',
            points: [{ dist: 0, speed: 55, time: 0 }, { dist: 100, speed: 65, time: 5.5 }, { dist: 200, speed: 75, time: 10.8 }]
        };

        beforeEach(() => {
            speedEl = { id: 'plot-area-speed', remove: vi.fn() };
            deltaEl = { id: 'plot-area-delta', remove: vi.fn() };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => {
                    if (id === 'plot-area-speed') return speedEl;
                    if (id === 'plot-area-delta') return deltaEl;
                    return null;
                }),
                createElement: vi.fn(() => ({ remove: vi.fn() })),
                body: { appendChild: vi.fn() }
            });

            mockNewPlot = vi.fn().mockResolvedValue(speedEl);
            mockReact = vi.fn();
            mockPurge = vi.fn();
            vi.stubGlobal('Plotly', { newPlot: mockNewPlot, react: mockReact, purge: mockPurge });

            state.activeTab = 'map';
            state.groupSelectionsMap = { A: new Set(['lapA1', 'lapA2']), B: new Set(['lapB1']) };
            state.groupSelectionsStats = { A: new Set(), B: new Set() };
            state.groupASelection = state.groupSelectionsMap.A;
            state.groupBSelection = state.groupSelectionsMap.B;
            state.lapDataLookup = { lapA1, lapA2, lapB1 };
            state.fastestGroupALap = lapA1;
            state.fastestGroupALapId = 'lapA1';
            state.fastestSelectedLap = lapA1;
            state.fastestSelectedLapId = 'lapA1';
            state.groupAVisibleMap = true;
            state.groupBVisibleMap = true;
            state.speedPlotInitialized = false;
            state.deltaPlotInitialized = false;
            state.trackData = { lap_length: 200 };
            state.sortMode = 'lap';
        });

        it('renderSpeedPlot styles Group A/B traces and respects groupAVisibleMap/groupBVisibleMap flags', () => {
            renderSpeedPlot();
            const bothData = mockNewPlot.mock.calls[0][1];
            expect(bothData).toHaveLength(3);
            expect(bothData.find(t => t.name === 'Lap 1').line.color).toContain('251, 146, 60');
            expect(bothData.find(t => t.name === 'Lap 1').line.width).toBe(2);
            expect(bothData.find(t => t.name === 'Lap 2').line.color).toContain('251, 146, 60');
            const traceB1 = bothData.find(t => t.name === 'Lap 3 (B)');
            expect(traceB1.line).toMatchObject({ width: 2, dash: 'solid' });
            expect(traceB1.line.color).toContain('56, 189, 248');
            expect(state.bottomPlotIndices['plot-area-speed'].lapA1).toBeDefined();
            expect(state.bottomPlotIndices['plot-area-speed'].lapB1).toBeDefined();

            mockNewPlot.mockClear();
            state.speedPlotInitialized = false;
            state.groupBVisibleMap = false;
            renderSpeedPlot();
            expect(mockNewPlot.mock.calls[0][1]).toHaveLength(2);
            expect(mockNewPlot.mock.calls[0][1].some(t => t.name.includes('(B)'))).toBe(false);

            mockNewPlot.mockClear();
            state.speedPlotInitialized = false;
            state.groupBVisibleMap = true;
            state.groupAVisibleMap = false;
            renderSpeedPlot();
            expect(mockNewPlot.mock.calls[0][1].map(t => t.name)).toEqual(['Lap 3 (B)']);

            mockNewPlot.mockClear();
            state.speedPlotInitialized = false;
            state.groupBVisibleMap = false;
            renderSpeedPlot();
            expect(mockPurge).toHaveBeenCalledWith(speedEl);
            expect(mockNewPlot).not.toHaveBeenCalled();
        });

        it('renderDeltaPlot styles Group A/B relative to ref lap and respects group visibility flags', () => {
            renderDeltaPlot();
            const bothData = mockNewPlot.mock.calls[0][1];
            expect(bothData).toHaveLength(2);
            expect(bothData.find(t => t.name === 'Lap 2').line.color).toContain('251, 146, 60');
            expect(bothData.find(t => t.name === 'Lap 2').line.width).toBe(2);
            const traceB1 = bothData.find(t => t.name === 'Lap 3 (B)');
            expect(traceB1.line).toMatchObject({ width: 2, dash: 'solid' });
            expect(traceB1.line.color).toContain('56, 189, 248');
            expect(state.bottomPlotIndices['plot-area-delta'].lapA2).toBeDefined();
            expect(state.bottomPlotIndices['plot-area-delta'].lapB1).toBeDefined();

            mockNewPlot.mockClear();
            state.deltaPlotInitialized = false;
            state.groupBVisibleMap = false;
            renderDeltaPlot();
            expect(mockNewPlot.mock.calls[0][1].map(t => t.name)).toEqual(['Lap 2']);

            mockNewPlot.mockClear();
            state.deltaPlotInitialized = false;
            state.groupBVisibleMap = true;
            state.groupAVisibleMap = false;
            renderDeltaPlot();
            expect(mockNewPlot.mock.calls[0][1].map(t => t.name)).toEqual(['Lap 3 (B)']);

            mockNewPlot.mockClear();
            state.deltaPlotInitialized = false;
            state.groupBVisibleMap = false;
            renderDeltaPlot();
            expect(mockPurge).toHaveBeenCalledWith(deltaEl);
            expect(mockNewPlot).not.toHaveBeenCalled();
        });

        it('switches between individual line traces (<= 4 laps) and heatmap (>= 5 laps) independently per group', () => {
            const pedalsEl = { id: 'plot-area-pedals', on: vi.fn(), querySelector: vi.fn(() => null) };
            document.getElementById = vi.fn(id => {
                if (id === 'plot-area-speed') return speedEl;
                if (id === 'plot-area-delta') return deltaEl;
                if (id === 'plot-area-pedals') return pedalsEl;
                return null;
            });

            const mkLap = (num, offset) => ({
                lap_num: num,
                lap_time: `0:${50 + num}.000`,
                points: Array.from({ length: 10 }, (_, i) => ({
                    dist: i * 20,
                    speed: 65 + offset + i,
                    time: i * 0.5 + offset * 0.05,
                    throttle: i >= 4 ? 100 : 10,
                    brake: i < 4 ? 80 : 0
                }))
            });

            state.allSessionsData = [{ session_id: 's1', columns: ['speed', 'throttle', 'brake'] }];
            state.lapDataLookup = {};
            for (let k = 1; k <= 12; k++) state.lapDataLookup[`lap${k}`] = mkLap(k, k - 1);
            state.fastestGroupALap = state.lapDataLookup.lap1;
            state.fastestGroupALapId = 'lap1';
            state.fastestSelectedLap = state.lapDataLookup.lap1;
            state.fastestSelectedLapId = 'lap1';

            // Case 1: both <= 4 (8 total) -> all individual line traces
            state.groupSelectionsMap = {
                A: new Set(['lap1', 'lap2', 'lap3', 'lap4']),
                B: new Set(['lap5', 'lap6', 'lap7', 'lap8'])
            };
            state.groupASelection = state.groupSelectionsMap.A;
            state.groupBSelection = state.groupSelectionsMap.B;

            renderSpeedPlot();
            renderDeltaPlot();
            renderSingleChannelPlot('pedals');
            expect(speedEl._heatmapState).toBeUndefined();
            expect(deltaEl._heatmapState).toBeUndefined();
            expect(pedalsEl._heatmapState).toBeUndefined();
            expect(mockReact.mock.calls[0][1]).toHaveLength(16);

            // Case 2: Hybrid — Group A <= 4 (lines), Group B >= 5 (heatmap)
            state.groupSelectionsMap = {
                A: new Set(['lap1', 'lap2']),
                B: new Set(['lap5', 'lap6', 'lap7', 'lap8', 'lap9', 'lap10'])
            };
            state.groupASelection = state.groupSelectionsMap.A;
            state.groupBSelection = state.groupSelectionsMap.B;
            mockReact.mockClear();

            renderSpeedPlot();
            renderDeltaPlot();
            renderSingleChannelPlot('pedals');

            expect(mockReact.mock.calls[0][1].map(t => t.name)).toEqual(['Lap 1', 'Lap 2']);
            expect(speedEl._heatmapState.series).toHaveLength(1);
            expect(speedEl._heatmapState.series[0].label).toBe('Speed (B)');
            expect(speedEl._heatmapState.series[0].curves).toHaveLength(6);

            expect(mockReact.mock.calls[1][1].map(t => t.name)).toEqual(['Lap 2']);
            expect(deltaEl._heatmapState.series).toHaveLength(1);
            expect(deltaEl._heatmapState.series[0].label).toBe('Δt (B)');
            expect(deltaEl._heatmapState.series[0].curves).toHaveLength(6);

            expect(mockReact.mock.calls[2][1]).toHaveLength(4);
            expect(pedalsEl._heatmapState.series).toHaveLength(2);
            expect(pedalsEl._heatmapState.series[0]).toMatchObject({ label: 'Throttle (B)', rgb: [34, 197, 94] });
            expect(pedalsEl._heatmapState.series[0].curves).toHaveLength(6);
            expect(pedalsEl._heatmapState.series[0].maxBrightness).toBeCloseTo(0.72, 2);
            expect(pedalsEl._heatmapState.series[1]).toMatchObject({ label: 'Brake (B)', rgb: [239, 68, 68] });
            expect(pedalsEl._heatmapState.series[1].curves).toHaveLength(6);

            // Case 3: Both Group A (5 laps) and Group B (6 laps) >= 5 -> both heatmaps
            state.groupSelectionsMap = {
                A: new Set(['lap1', 'lap2', 'lap3', 'lap4', 'lap11']),
                B: new Set(['lap5', 'lap6', 'lap7', 'lap8', 'lap9', 'lap10'])
            };
            state.groupASelection = state.groupSelectionsMap.A;
            state.groupBSelection = state.groupSelectionsMap.B;
            mockReact.mockClear();

            renderSpeedPlot();
            renderDeltaPlot();
            renderSingleChannelPlot('pedals');

            expect(speedEl._heatmapState.series.map(s => s.curves.length)).toEqual([5, 6]);
            expect(deltaEl._heatmapState.series.map(s => s.curves.length)).toEqual([5, 6]);
            expect(pedalsEl._heatmapState.series).toHaveLength(2);
            expect(pedalsEl._heatmapState.series[0].label).toBe('Throttle');
            expect(pedalsEl._heatmapState.series[0].curves).toHaveLength(11);

            // Case 4: Dropping back <= 4 clears heatmap state cleanly
            state.groupSelectionsMap = {
                A: new Set(['lap1', 'lap2']),
                B: new Set(['lap5', 'lap6', 'lap7'])
            };
            state.groupASelection = state.groupSelectionsMap.A;
            state.groupBSelection = state.groupSelectionsMap.B;

            renderSpeedPlot();
            renderDeltaPlot();
            renderSingleChannelPlot('pedals');
            expect(speedEl._heatmapState).toBeUndefined();
            expect(deltaEl._heatmapState).toBeUndefined();
            expect(pedalsEl._heatmapState).toBeUndefined();
        });
    });
});
