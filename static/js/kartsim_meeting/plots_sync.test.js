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

import {
    attachBottomPlotHover,
    updateSlipAnglePlot,
    renderSingleChannelPlot,
    loadedChannels,
    loadingChannels,
    setVisiblePlots,
    applyTelemetryXRange,
    initExpandablePlots,
    updateExpandablePlotsVisibility
} from './plots_sync.js';
import { setDistanceMarkerPosition } from './map.js';
import { updateCursorOverlays } from './agent_overlays.js';

function createMockHoverPlotElement() {
    const listeners = {};
    const children = [];
    return {
        style: {},
        children,
        isConnected: true,
        offsetParent: {},
        clientWidth: 600,
        data: [{
            x: [0, 200, 500, 1000],
            y: [50, 80, 60, 100],
            name: 'Lap 1',
            line: { color: '#38bdf8' },
            meta: { sessionId: 's1', lapKey: 's1-1', lapNum: 1, valueLabel: 'Speed' }
        }],
        _fullLayout: {
            xaxis: {
                _offset: 50,
                _length: 500,
                d2p: (d) => (d / 1000) * 500,
                p2d: (px) => (px / 500) * 1000
            },
            yaxis: { _offset: 10, _length: 100 }
        },
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 600, height: 150 }),
        addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
        dispatch: (type, ev = {}) => (listeners[type] || []).forEach(fn => fn(ev)),
        appendChild: (el) => {
            el.isConnected = true;
            children.push(el);
            return el;
        }
    };
}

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

describe('plots_sync.js', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
        loadedChannels.clear();
        loadingChannels.clear();
        state.isPlaying = false;
        state.allSessionsData = [];
        state.lapDataLookup = {};
        state.activePlotChannels = new Set();
        state.customPlotGroups = new Map();
        state.customPlotActiveComponents = {};
        state.speedPlotVisible = false;
        state.deltaPlotVisible = false;
        state.plotContentHeight = null;
        state._syncLastRange = null;
    });

    describe('attachBottomPlotHover cursor & slider preview', () => {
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

        it('previews cursor without mutating permanent state and clamps distance to [0, lap_length]', () => {
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
            expect(setDistanceMarkerPosition).toHaveBeenCalledTimes(1);
            expect(setDistanceMarkerPosition).toHaveBeenCalledWith(500);
            expect(mockSlider.value).toBe(500);
            expect(mockDisplay.textContent).toBe('500m');
            expect(updateCursorOverlays).toHaveBeenCalledWith(500);
            expect(state.currentTargetDist).toBe(150);
            expect(state.playbackDistance).toBe(150);

            gd._fullLayout.xaxis.p2d = () => 1250;
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
            expect(setDistanceMarkerPosition).toHaveBeenLastCalledWith(1000);
            expect(mockSlider.value).toBe(1000);
            expect(mockDisplay.textContent).toBe('1000m');

            gd._fullLayout.xaxis.p2d = () => -25;
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
            expect(setDistanceMarkerPosition).toHaveBeenLastCalledWith(0);
            expect(mockSlider.value).toBe(0);
            expect(mockDisplay.textContent).toBe('0m');

            // Clear hover preview so subsequent test starts with inactive hover state
            gd.dispatch('mouseleave');
        });

        it('restores cursor on mouseleave or margin entry, skips inactive leaves, and tracks updated target', () => {
            // Leave without active hover preview does not override marker
            gd.dispatch('mouseleave');
            expect(setDistanceMarkerPosition).not.toHaveBeenCalled();
            expect(mockSlider.value).toBe('150');
            expect(mockDisplay.textContent).toBe('150m');
            expect(updateCursorOverlays).toHaveBeenCalledWith(150);

            // Hover then mouseleave restores permanent position (150m)
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
            expect(mockSlider.value).toBe(500);
            vi.clearAllMocks();
            gd.dispatch('mouseleave');
            expect(setDistanceMarkerPosition).toHaveBeenCalledWith(150);
            expect(mockSlider.value).toBe(150);
            expect(mockDisplay.textContent).toBe('150m');
            expect(updateCursorOverlays).toHaveBeenCalledWith(150);

            // Moving out of plot area into left margin also restores permanent position
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });
            vi.clearAllMocks();
            gd.dispatch('mousemove', { clientX: 10, clientY: 50 });
            expect(setDistanceMarkerPosition).toHaveBeenCalledWith(150);
            expect(mockSlider.value).toBe(150);
            expect(mockDisplay.textContent).toBe('150m');
            expect(updateCursorOverlays).toHaveBeenCalledWith(150);

            // Moving permanent slider updates subsequent restore target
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

        it('does not move map cursor or slider while playback is running', () => {
            state.isPlaying = true;
            gd.dispatch('mousemove', { clientX: 300, clientY: 50 });

            expect(setDistanceMarkerPosition).not.toHaveBeenCalled();
            expect(mockSlider.value).toBe('150');
            expect(mockDisplay.textContent).toBe('150m');
            expect(updateCursorOverlays).not.toHaveBeenCalled();
        });
    });

    describe('updateSlipAnglePlot startup guard', () => {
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

            let html = '';
            setHtmlSpy = vi.fn((val) => { html = val; });
            mockPlaceholder = { style: {} };
            Object.defineProperty(mockPlaceholder, 'innerHTML', { get: () => html, set: setHtmlSpy });
            mockChartDiv = { style: {} };

            vi.stubGlobal('document', {
                getElementById: vi.fn((id) => {
                    if (id === 'slip_angle-chart-placeholder') return mockPlaceholder;
                    if (id === 'slip_angle-chart') return mockChartDiv;
                    return null;
                })
            });
        });

        it('shows loading spinner vs empty-state prompt without microtask recursion when allSessionsData is empty', async () => {
            state.isLoadingTelemetry = true;
            updateSlipAnglePlot(344.2);
            for (let i = 0; i < 10; i++) await Promise.resolve();
            expect(mockPlaceholder.style.display).toBe('flex');
            expect(mockPlaceholder.innerHTML).toContain('Loading tyre telemetry...');
            expect(mockChartDiv.style.display).toBe('none');
            expect(setHtmlSpy).toHaveBeenCalledTimes(1);
            expect(loadedChannels.size).toBe(0);

            setHtmlSpy.mockClear();
            state.isLoadingTelemetry = false;
            updateSlipAnglePlot(344.2);
            for (let i = 0; i < 10; i++) await Promise.resolve();
            expect(mockPlaceholder.style.display).toBe('flex');
            expect(mockPlaceholder.innerHTML).toContain('Select laps and move distance slider');
            expect(mockChartDiv.style.display).toBe('none');
            expect(setHtmlSpy).toHaveBeenCalledTimes(1);
            expect(loadedChannels.size).toBe(0);
        });
    });

    describe('channel loading, plot visibility, and x-range sync', () => {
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

            const mockPlotly = { purge: vi.fn(), react: vi.fn(() => Promise.resolve()), relayout: vi.fn() };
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
            vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => deferredFetchResolvers.push(resolve))));

            updateSlipAnglePlot(25);
            expect(loadingChannels.has('slip_angle')).toBe(true);

            renderSingleChannelPlot('slip_angle');
            renderSingleChannelPlot('slip_angle');
            expect(mockBottomChart.innerHTML).toContain('Loading channel data...');

            while (deferredFetchResolvers.length > 0) {
                deferredFetchResolvers.shift()({
                    ok: true,
                    arrayBuffer: async () => encodeDeltaValues([2.5, 4.0])
                });
            }
            for (let i = 0; i < 15; i++) await Promise.resolve();

            expect(loadedChannels.has('slip_angle')).toBe(true);
            const bottomReactCalls = mockPlotly.react.mock.calls.filter(call => call[0] === mockBottomChart);
            expect(bottomReactCalls).toHaveLength(1);
            expect(bottomReactCalls[0][1].map(t => t.name)).toEqual(['Front', 'Rear']);
        });

        it('setVisiblePlots skips Plotly.purge when visible plots are unchanged and purges only removed channels', () => {
            const purgeMock = vi.fn();
            const plotAreas = {
                'plot-area-steering': { style: {}, querySelector: vi.fn().mockReturnValue(null) },
                'plot-area-gforce': { style: {}, querySelector: vi.fn().mockReturnValue(null) },
                'plot-area-pedals': { style: {}, querySelector: vi.fn().mockReturnValue(null) }
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn((id) => plotAreas[id] || null),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });
            vi.stubGlobal('window', { Plotly: { purge: purgeMock } });
            vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1));
            vi.stubGlobal('cancelAnimationFrame', vi.fn());

            state.allSessionsData = [];
            state.deltaPlotVisible = true;
            state.speedPlotVisible = true;
            state.activePlotChannels = new Set(['steering', 'gforce']);

            setVisiblePlots(['speed', 'delta', 'steering', 'gforce']);
            expect(purgeMock).not.toHaveBeenCalled();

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
            const mockSpeedEl = { _fullLayout: { xaxis: { range: [0, 1000] }, yaxis: {} }, emit: vi.fn() };
            const mockDeltaEl = { _fullLayout: { xaxis: { range: [0, 1000] }, yaxis: {} }, emit: vi.fn() };
            vi.stubGlobal('document', {
                getElementById: vi.fn((id) => {
                    if (id === 'plot-area-speed') return mockSpeedEl;
                    if (id === 'plot-area-delta') return mockDeltaEl;
                    return null;
                }),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });
            vi.stubGlobal('window', { Plotly: { relayout: relayoutMock, newPlot: newPlotMock } });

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

        it('renders unavailable-channel message cleanly and sanitizes custom legend colors against CSS/attribute injection', () => {
            const unavailableEl = { id: 'plot-area-gaze', innerHTML: '', style: {} };
            const legendPlotEl = {
                id: 'plot-area-cg',
                style: {},
                children: [],
                querySelector: vi.fn(() => null),
                appendChild(el) { this.children.push(el); return el; },
                on: vi.fn()
            };
            const createdNodes = [];
            vi.stubGlobal('document', {
                head: { appendChild: vi.fn() },
                getElementById: vi.fn((id) => {
                    if (id === 'plot-area-gaze') return unavailableEl;
                    if (id === 'plot-area-cg') return legendPlotEl;
                    return null;
                }),
                createElement: vi.fn(() => {
                    const node = { className: '', style: {}, innerHTML: '', querySelectorAll: () => [] };
                    createdNodes.push(node);
                    return node;
                })
            });
            vi.stubGlobal('Plotly', {
                react: vi.fn(),
                purge: vi.fn(),
                relayout: vi.fn(),
                Plots: { resize: vi.fn() }
            });

            state.allSessionsData = [{ session_id: 's1', columns: [] }];
            state.lapDataLookup = {
                's1-1': {
                    lapId: 's1-1',
                    lap_num: 1,
                    points: [{ dist: 0, _custom_c1: 1, _custom_c2: 2 }, { dist: 50, _custom_c1: 3, _custom_c2: 4 }]
                }
            };
            state.groups = ['A'];
            state.groupEnabled = { A: true };
            state.groupVisibilityMap = { A: true };
            state.groupSelectionsMap = { A: new Set(['s1-1']) };
            state.trackData = { lap_length: 100 };
            state.customPlotGroups = new Map([
                ['cg', {
                    id: 'cg',
                    label: 'Custom Group',
                    color_mode: 'channel',
                    channels: [
                        { channel_id: 'c1', label: 'C1', color: 'red" onclick="alert(1)' },
                        { channel_id: 'c2', label: 'C2', color: '#22c55e' }
                    ]
                }]
            ]);

            renderSingleChannelPlot('gaze');
            expect(unavailableEl.innerHTML).toContain('Gaze telemetry is not available for this session');

            loadedChannels.add('cg');
            renderSingleChannelPlot('cg');
            const legendNode = createdNodes.find(n => n.className === 'custom-plot-legend');
            expect(legendNode).toBeDefined();
            expect(legendNode.innerHTML).toContain('#38bdf8');
            expect(legendNode.innerHTML).toContain('#22c55e');
            expect(legendNode.innerHTML).not.toContain('onclick=');
        });

        it('preserves user-adjusted bottom plot height across visibility updates and persists via localStorage', () => {
            const docListeners = {};
            const resizerListeners = {};
            const classSet = new Set();

            const mockContent = {
                style: { height: '' },
                children: [],
                get offsetHeight() {
                    const parsed = parseFloat(this.style.height);
                    return isNaN(parsed) ? 0 : parsed;
                },
                classList: {
                    add: (cls) => classSet.add(cls),
                    remove: (cls) => classSet.delete(cls),
                    contains: (cls) => classSet.has(cls)
                }
            };
            const mockResizer = {
                addEventListener: (type, fn) => { (resizerListeners[type] ||= []).push(fn); }
            };
            const mockBlock = {
                getBoundingClientRect: () => ({ top: 400 })
            };
            const storage = new Map();

            vi.stubGlobal('localStorage', {
                getItem: vi.fn((k) => (storage.has(k) ? storage.get(k) : null)),
                setItem: vi.fn((k, v) => { storage.set(k, String(v)); })
            });
            vi.stubGlobal('window', {
                addEventListener: vi.fn(),
                Plotly: { Plots: { resize: vi.fn() }, relayout: vi.fn() }
            });
            vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1));
            vi.stubGlobal('cancelAnimationFrame', vi.fn());
            vi.stubGlobal('document', {
                body: { style: {} },
                getElementById: vi.fn((id) => {
                    if (id === 'plot-content') return mockContent;
                    if (id === 'plot-resizer') return mockResizer;
                    if (id === 'expandable-plots-block') return mockBlock;
                    return null;
                }),
                querySelector: vi.fn(() => null),
                querySelectorAll: vi.fn(() => []),
                addEventListener: (type, fn) => { (docListeners[type] ||= []).push(fn); }
            });

            state.allSessionsData = [];
            state.deltaPlotVisible = false;
            state.speedPlotVisible = false;
            state.activePlotChannels = new Set();
            state.plotContentHeight = null;

            initExpandablePlots();

            // Dragging when collapsed does nothing
            resizerListeners.mousedown.forEach(fn => fn({ preventDefault: vi.fn() }));
            docListeners.mousemove.forEach(fn => fn({ clientY: 300 }));
            expect(state.plotContentHeight).toBeNull();

            // 1. Default auto height when no custom height is set
            state.deltaPlotVisible = true;
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('250px');

            state.speedPlotVisible = true;
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('430px');

            // 2. Dragging #plot-resizer updates height, records state, and persists on mouseup
            resizerListeners.mousedown.forEach(fn => fn({ preventDefault: vi.fn() }));
            // dy = 400 + 48 - 548 = -100 -> 430 - 100 = 330
            docListeners.mousemove.forEach(fn => fn({ clientY: 548 }));
            expect(mockContent.style.height).toBe('330px');
            expect(state.plotContentHeight).toBe(330);

            docListeners.mouseup.forEach(fn => fn({}));
            expect(localStorage.setItem).toHaveBeenCalledWith('kartsim_plot_content_height', '330');

            // 3. Subsequent visibility updates (e.g. corner click from stats tab, toggling, collapsing/re-expanding) preserve custom height
            state.speedPlotVisible = false;
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('330px');

            state.deltaPlotVisible = false;
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('0');
            expect(state.plotContentHeight).toBe(330);

            state.deltaPlotVisible = true;
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('330px');

            // 4. initExpandablePlots restores persisted height from localStorage
            state.plotContentHeight = null;
            storage.set('kartsim_plot_content_height', '415');
            initExpandablePlots();
            expect(state.plotContentHeight).toBe(415);
            updateExpandablePlotsVisibility();
            expect(mockContent.style.height).toBe('415px');
        });
    });
});
