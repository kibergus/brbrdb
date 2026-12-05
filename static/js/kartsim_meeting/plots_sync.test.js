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

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { state } from './state.js';

vi.mock('./map.js', () => ({
    updateAllPolylineColors: vi.fn(),
    setDistanceMarkerPosition: vi.fn()
}));

vi.mock('./agent_overlays.js', () => ({
    updateCursorOverlays: vi.fn()
}));

vi.mock('./url_sync.js', () => ({
    debouncedUpdateURL: vi.fn()
}));

vi.mock('./lap_selection.js', () => ({
    getSessionColor: vi.fn(() => '#38bdf8')
}));

import { attachBottomPlotHover, updateSlipAnglePlot, renderSingleChannelPlot, loadedChannels, loadingChannels, setVisiblePlots, applyTelemetryXRange } from './plots_sync.js';
import { setDistanceMarkerPosition } from './map.js';
import { updateCursorOverlays } from './agent_overlays.js';

function createMockHoverPlotElement() {
    const listeners = {};
    const children = [];
    const style = {};
    const gd = {
        style,
        children,
        isConnected: true,
        offsetParent: {},
        clientWidth: 600,
        data: [
            {
                x: [0, 200, 500, 1000],
                y: [50, 80, 60, 100],
                name: 'Lap 1',
                line: { color: '#38bdf8' },
                meta: { sessionId: 's1', lapKey: 's1-1', lapNum: 1, valueLabel: 'Speed' }
            }
        ],
        _fullLayout: {
            xaxis: {
                _offset: 50,
                _length: 500,
                d2p: (d) => (d / 1000) * 500,
                p2d: (px) => (px / 500) * 1000
            },
            yaxis: {
                _offset: 10,
                _length: 100
            }
        },
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 600, height: 150 }),
        addEventListener: (type, fn) => {
            listeners[type] = listeners[type] || [];
            listeners[type].push(fn);
        },
        dispatch: (type, ev = {}) => {
            (listeners[type] || []).forEach(fn => fn(ev));
        },
        appendChild: (el) => {
            el.isConnected = true;
            children.push(el);
            return el;
        }
    };
    return gd;
}

describe('plots_sync.js attachBottomPlotHover cursor & slider preview', () => {
    let mockSlider;
    let mockDisplay;
    let gd;

    beforeEach(() => {
        vi.clearAllMocks();
        state.isPlaying = false;
        state.currentTargetDist = 150;
        state.playbackDistance = 150;
        state.trackData = { lap_length: 1000 };

        mockSlider = { value: '150' };
        mockDisplay = { textContent: '150m' };

        vi.stubGlobal('getComputedStyle', () => ({ position: 'relative' }));
        vi.stubGlobal('document', {
            getElementById: vi.fn((id) => {
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            }),
            createElement: vi.fn(() => ({
                className: '',
                style: {},
                innerHTML: '',
                offsetWidth: 120,
                isConnected: false
            }))
        });

        gd = createMockHoverPlotElement();
        attachBottomPlotHover(gd);
    });

    it('temporarily previews map cursor, slider, and cursor overlays on hover without mutating permanent state', () => {
        // px = 300 - 50 = 250 -> dist = (250 / 500) * 1000 = 500
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });

        expect(setDistanceMarkerPosition).toHaveBeenCalledTimes(1);
        expect(setDistanceMarkerPosition).toHaveBeenCalledWith(500);
        expect(mockSlider.value).toBe(500);
        expect(mockDisplay.textContent).toBe('500m');
        expect(updateCursorOverlays).toHaveBeenCalledWith(500);

        // Permanent cursor state must remain untouched
        expect(state.currentTargetDist).toBe(150);
        expect(state.playbackDistance).toBe(150);
    });

    it('clamps hovered distance to [0, lap_length]', () => {
        gd._fullLayout.xaxis.p2d = () => 1250;
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
        expect(setDistanceMarkerPosition).toHaveBeenCalledWith(1000);
        expect(mockSlider.value).toBe(1000);
        expect(mockDisplay.textContent).toBe('1000m');

        gd._fullLayout.xaxis.p2d = () => -25;
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
        expect(setDistanceMarkerPosition).toHaveBeenLastCalledWith(0);
        expect(mockSlider.value).toBe(0);
        expect(mockDisplay.textContent).toBe('0m');
    });

    it('restores map cursor, slider, and cursor overlays to permanent position on mouseleave', () => {
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
        expect(mockSlider.value).toBe(500);

        vi.clearAllMocks();
        gd.dispatch('mouseleave');

        expect(setDistanceMarkerPosition).toHaveBeenCalledTimes(1);
        expect(setDistanceMarkerPosition).toHaveBeenCalledWith(150);
        expect(mockSlider.value).toBe(150);
        expect(mockDisplay.textContent).toBe('150m');
        expect(updateCursorOverlays).toHaveBeenCalledWith(150);
    });

    it('restores map cursor and slider when mouse moves out of plot area into margins', () => {
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
        expect(mockSlider.value).toBe(500);

        vi.clearAllMocks();
        // clientX = 10 -> px = -40 (inside left margin, outside plot area)
        gd.dispatch('mousemove', { clientX: 10, clientY: 50 });

        expect(setDistanceMarkerPosition).toHaveBeenCalledTimes(1);
        expect(setDistanceMarkerPosition).toHaveBeenCalledWith(150);
        expect(mockSlider.value).toBe(150);
        expect(mockDisplay.textContent).toBe('150m');
        expect(updateCursorOverlays).toHaveBeenCalledWith(150);
    });

    it('does not override permanent slider if mouseleave happens without an active hover preview', () => {
        mockSlider.value = '150';
        mockDisplay.textContent = '150m';

        gd.dispatch('mouseleave');

        expect(setDistanceMarkerPosition).not.toHaveBeenCalled();
        expect(mockSlider.value).toBe('150');
        expect(mockDisplay.textContent).toBe('150m');
        expect(updateCursorOverlays).toHaveBeenCalledWith(150);
    });

    it('does not move map cursor or slider while playback is running', () => {
        state.isPlaying = true;
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });

        expect(setDistanceMarkerPosition).not.toHaveBeenCalled();
        expect(mockSlider.value).toBe('150');
        expect(mockDisplay.textContent).toBe('150m');
        expect(updateCursorOverlays).not.toHaveBeenCalled();
    });

    it('restores to updated permanent position if currentTargetDist changed between hovers', () => {
        gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
        gd.dispatch('mouseleave');
        expect(setDistanceMarkerPosition).toHaveBeenLastCalledWith(150);

        // User moves slider directly to 320m
        state.currentTargetDist = 320;
        state.playbackDistance = 320;
        vi.clearAllMocks();

        gd.dispatch('mousemove', { clientX: 350, clientY: 50 });
        expect(setDistanceMarkerPosition).toHaveBeenCalledWith(600);

        gd.dispatch('mouseleave');
        expect(setDistanceMarkerPosition).toHaveBeenLastCalledWith(320);
        expect(mockSlider.value).toBe(320);
        expect(mockDisplay.textContent).toBe('320m');
        expect(updateCursorOverlays).toHaveBeenLastCalledWith(320);
    });
});

describe('plots_sync.js updateSlipAnglePlot startup guard', () => {
    let mockPlaceholder;
    let mockChartDiv;
    let setHtmlSpy;

    beforeEach(() => {
        vi.clearAllMocks();
        loadedChannels.clear();
        state.trackData = { lap_length: 1000 };
        state.activeRightTab = 'slip_angle';
        state.slipAngleColorMode = 'brake_throttle';
        state.allSessionsData = [];
        state.isLoadingTelemetry = true;

        let html = '';
        setHtmlSpy = vi.fn((val) => {
            html = val;
        });
        mockPlaceholder = { style: {} };
        Object.defineProperty(mockPlaceholder, 'innerHTML', {
            get: () => html,
            set: setHtmlSpy
        });
        mockChartDiv = { style: {} };

        vi.stubGlobal('document', {
            getElementById: vi.fn((id) => {
                if (id === 'slip_angle-chart-placeholder') return mockPlaceholder;
                if (id === 'slip_angle-chart') return mockChartDiv;
                return null;
            })
        });
    });

    it('shows loading spinner and does not recurse across microtasks when allSessionsData is empty and telemetry is loading', async () => {
        updateSlipAnglePlot(344.2);

        for (let i = 0; i < 10; i++) {
            await Promise.resolve();
        }

        expect(mockPlaceholder.style.display).toBe('flex');
        expect(mockPlaceholder.innerHTML).toContain('Loading tyre telemetry...');
        expect(mockChartDiv.style.display).toBe('none');
        expect(setHtmlSpy).toHaveBeenCalledTimes(1);
        expect(loadedChannels.size).toBe(0);
    });

    it('shows empty-state prompt and does not recurse when allSessionsData is empty and telemetry is not loading', async () => {
        state.isLoadingTelemetry = false;

        updateSlipAnglePlot(344.2);

        for (let i = 0; i < 10; i++) {
            await Promise.resolve();
        }

        expect(mockPlaceholder.style.display).toBe('flex');
        expect(mockPlaceholder.innerHTML).toContain('Select laps and move distance slider');
        expect(mockChartDiv.style.display).toBe('none');
        expect(setHtmlSpy).toHaveBeenCalledTimes(1);
        expect(loadedChannels.size).toBe(0);
    });
});

function encodeDeltaValues(values) {
    const buf = new ArrayBuffer(20 + values.length * 2);
    const view = new DataView(buf);
    view.setFloat64(0, 0, true);
    view.setFloat64(8, 0.1, true);
    view.setUint32(16, values.length, true);
    let prev = 0;
    for (let i = 0; i < values.length; i++) {
        const q = Math.round(values[i] / 0.1);
        view.setInt16(20 + i * 2, q - prev, true);
        prev = q;
    }
    return buf;
}

describe('plots_sync.js renderSingleChannelPlot shared in-flight channel load', () => {
    it('renders plot-area-slip_angle once when slip_angle load was already started by updateSlipAnglePlot', async () => {
        vi.clearAllMocks();
        loadedChannels.clear();
        loadingChannels.clear();

        state.trackData = { lap_length: 100 };
        state.activeRightTab = 'slip_angle';
        state.slipAngleColorMode = 'brake_throttle';
        state.isLoadingTelemetry = false;
        state.groups = ['A', 'B'];
        state.groupEnabled = { A: true, B: true };
        state.groupVisibilityMap = { A: true, B: false };
        state.groupSelectionsMap = { A: new Set(['s1-1']), B: new Set() };
        state.activeTab = 'map';
        state.activePlotChannels = new Set(['slip_angle']);
        state.globalTelemetryXRange = [0, 100];
        state.allSessionsData = [{
            session_id: 's1',
            csv_file: 's1.csv',
            columns: ['Time', 'Lap Distance (m)', 'Slip Angle Front', 'Slip Angle Rear', 'Lat Force Front', 'Lat Force Rear'],
            laps: [{ lap_num: 1, start_idx: 0, end_idx: 1 }]
        }];
        state.lapDataLookup = {
            's1-1': {
                lapId: 's1-1',
                session_id: 's1',
                lap_num: 1,
                lap_time: '45.000',
                points: [
                    { dist: 0, speed: 50, throttle: 100, brake: 0 },
                    { dist: 50, speed: 60, throttle: 100, brake: 0 }
                ]
            }
        };

        const mockPlaceholder = { style: {}, innerHTML: '' };
        const mockRightChart = { style: {} };
        const mockBottomChart = {
            style: {},
            children: [],
            isConnected: true,
            offsetParent: {},
            clientWidth: 600,
            innerHTML: '',
            data: [],
            querySelector: vi.fn(() => null),
            on: vi.fn(),
            addEventListener: vi.fn(),
            appendChild: vi.fn(),
            getBoundingClientRect: () => ({ left: 0, top: 0, width: 600, height: 150 })
        };

        const mockPlotly = {
            purge: vi.fn(),
            react: vi.fn(() => Promise.resolve()),
            relayout: vi.fn()
        };
        vi.stubGlobal('Plotly', mockPlotly);
        vi.stubGlobal('getComputedStyle', () => ({ position: 'relative' }));
        vi.stubGlobal('window', {
            location: { origin: 'http://localhost' },
            KART_CONFIG: { getTrackPointsUrl: '/api/telemetry?session=s1' }
        });
        vi.stubGlobal('document', {
            getElementById: vi.fn((id) => {
                if (id === 'slip_angle-chart-placeholder') return mockPlaceholder;
                if (id === 'slip_angle-chart') return mockRightChart;
                if (id === 'plot-area-slip_angle') return mockBottomChart;
                if (id === 'spin-keyframes') return { id: 'spin-keyframes' };
                return null;
            }),
            createElement: vi.fn(() => ({
                className: '',
                style: {},
                innerHTML: '',
                offsetWidth: 120,
                isConnected: false
            }))
        });

        const deferredFetchResolvers = [];
        vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => {
            deferredFetchResolvers.push(resolve);
        })));

        // Start loading via right-panel slip_angle plot
        updateSlipAnglePlot(25);
        expect(loadingChannels.has('slip_angle')).toBe(true);

        // Call renderSingleChannelPlot twice while slip_angle is already in-flight
        renderSingleChannelPlot('slip_angle');
        renderSingleChannelPlot('slip_angle');
        expect(mockBottomChart.innerHTML).toContain('Loading channel data...');

        // Resolve all pending channel fetches
        while (deferredFetchResolvers.length > 0) {
            const resolve = deferredFetchResolvers.shift();
            resolve({
                ok: true,
                arrayBuffer: async () => encodeDeltaValues([2.5, 4.0])
            });
        }

        for (let i = 0; i < 15; i++) {
            await Promise.resolve();
        }

        expect(loadedChannels.has('slip_angle')).toBe(true);
        const bottomReactCalls = mockPlotly.react.mock.calls.filter(call => call[0] === mockBottomChart);
        expect(bottomReactCalls).toHaveLength(1);
        expect(bottomReactCalls[0][1].map(t => t.name)).toEqual(['Front', 'Rear']);
    });

    it('setVisiblePlots skips Plotly.purge when visible plots are unchanged and purges only removed channels when changed', () => {
        const purgeMock = vi.fn();
        const plotAreas = {
            'plot-area-steering': { style: {}, querySelector: vi.fn().mockReturnValue(null) },
            'plot-area-gforce': { style: {}, querySelector: vi.fn().mockReturnValue(null) },
            'plot-area-pedals': { style: {}, querySelector: vi.fn().mockReturnValue(null) }
        };
        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => plotAreas[id] || null),
            querySelector: vi.fn().mockReturnValue(null),
            querySelectorAll: vi.fn().mockReturnValue([])
        });
        vi.stubGlobal('window', {
            Plotly: { purge: purgeMock }
        });
        vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1));
        vi.stubGlobal('cancelAnimationFrame', vi.fn());

        state.allSessionsData = [];
        state.deltaPlotVisible = true;
        state.speedPlotVisible = true;
        state.activePlotChannels = new Set(['steering', 'gforce']);

        // Identical plot set -> zero purges
        setVisiblePlots(['speed', 'delta', 'steering', 'gforce']);
        expect(purgeMock).not.toHaveBeenCalled();

        // Remove gforce, keep steering, add pedals -> purges ONLY gforce
        setVisiblePlots(['speed', 'delta', 'steering', 'pedals']);
        expect(purgeMock).toHaveBeenCalledTimes(1);
        expect(purgeMock).toHaveBeenCalledWith(plotAreas['plot-area-gforce']);
        expect(state.activePlotChannels.has('steering')).toBe(true);
        expect(state.activePlotChannels.has('pedals')).toBe(true);
        expect(state.activePlotChannels.has('gforce')).toBe(false);
    });

    it('applyTelemetryXRange updates xaxis.range via Plotly.relayout without calling Plotly.newPlot', () => {
        const relayoutMock = vi.fn();
        const newPlotMock = vi.fn();
        const mockSpeedEl = {
            _fullLayout: { xaxis: { range: [0, 1000] }, yaxis: {} },
            emit: vi.fn()
        };
        const mockDeltaEl = {
            _fullLayout: { xaxis: { range: [0, 1000] }, yaxis: {} },
            emit: vi.fn()
        };
        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'plot-area-speed') return mockSpeedEl;
                if (id === 'plot-area-delta') return mockDeltaEl;
                return null;
            }),
            querySelector: vi.fn().mockReturnValue(null),
            querySelectorAll: vi.fn().mockReturnValue([])
        });
        vi.stubGlobal('window', {
            Plotly: { relayout: relayoutMock, newPlot: newPlotMock }
        });

        state.speedPlotVisible = true;
        state.deltaPlotVisible = true;
        state.activePlotChannels = new Set();

        applyTelemetryXRange([275, 330]);

        expect(state._syncLastRange).toEqual([275, 330]);
        expect(newPlotMock).not.toHaveBeenCalled();
        expect(relayoutMock).toHaveBeenCalledTimes(2);
        expect(relayoutMock).toHaveBeenCalledWith(mockDeltaEl, { 'xaxis.range': [275, 330], 'xaxis.autorange': false });
        expect(relayoutMock).toHaveBeenCalledWith(mockSpeedEl, { 'xaxis.range': [275, 330], 'xaxis.autorange': false });
    });
});
