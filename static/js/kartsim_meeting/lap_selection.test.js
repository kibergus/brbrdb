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
    showTab,
    toggleGroupVisibility,
    showStatsSubTab,
    resetProgressionLoaded,
    toggleSidePanel,
    collapseSidePanel,
    expandSidePanel,
    initSidePanelResizer,
    showRightPanelTab,
    initReportInteractions,
    resetReportView,
    selectLaps,
    handleReportTriggerAction,
    setTelemetryRange,
    focusMapOnRange,
    focusMapOnTurn,
    getDistanceRangeBounds,
    setSort,
    selectTurnAndSwitchToMap,
    getSessionColor,
    updateSessionSelectorColors,
    renderLapList,
    toggleSessionDropdown,
    selectSessionFromDropdown,
    SESSION_PALETTE,
    getSessionOrderIndex,
    getSortedLaps,
    selectLapsByCriteria,
    showSelectionMenu,
    addGroup,
    deleteGroup,
    toggleGroupEnabled,
    toggleMobileSidebar,
    centerMapOnCoords,
    seekToDistance,
    setPlotXLim,
    setGroupALaps
} from './lap_selection.js';
import { setTrajectoryColorMode, setMapType, updateDistanceMarker, updateAllPolylineColors } from './map.js';
import { state } from './state.js';
import * as plotsSync from './plots_sync.js';
import * as statsPlots from './stats_plots.js';

vi.mock('./map.js', () => ({
    initMap: vi.fn(),
    loadTrackPoints: vi.fn(),
    createLapPolylines: vi.fn(),
    updateTrackLimitsVisibility: vi.fn(),
    updateDistanceMarker: vi.fn(),
    calculateBoundsZoom: vi.fn(() => 15),
    updateAllPolylineColors: vi.fn(),
    getReferenceLap: vi.fn(() => null),
    setMapType: vi.fn(),
    setTrajectoryColorMode: vi.fn(),
    matchesRequestedLap: vi.fn((set, id) => set.has(id))
}));

vi.mock('./plots_sync.js', () => ({
    updateTelemetryPlots: vi.fn(),
    updateAccelerationPlot: vi.fn(),
    updateSlipAnglePlot: vi.fn(),
    renderExpandablePlots: vi.fn(),
    startSyncLoop: vi.fn(),
    updateDeltaYLim: vi.fn(),
    updateExpandablePlotsVisibility: vi.fn(),
    togglePlot: vi.fn(),
    setVisiblePlots: vi.fn(),
    applyTelemetryXRange: vi.fn()
}));

vi.mock('./stats_plots.js', () => ({
    renderStatsPlots: vi.fn(),
    renderProgressionPlot: vi.fn(),
    resizeProgressionPlots: vi.fn(),
    isSafeProgressionUrl: vi.fn(url => typeof url === 'string' && /^(?:\/(?!\/)|https?:\/\/)/.test(url))
}));

vi.mock('./url_sync.js', () => ({
    debouncedUpdateURL: vi.fn()
}));

function makeLinearCenterLine(maxDist = 940, step = 10) {
    const centerLine = [];
    for (let d = 0; d <= maxDist; d += step) {
        centerLine.push({ dist: d, lat: 34.87 + d * 0.0001, lng: -118.26 + d * 0.0001 });
    }
    return centerLine;
}

function setupSelectionMenuDom() {
    let createdMenu = null;
    const makeEl = (tag) => {
        const children = [];
        let _innerHTML = '';
        let _textContent = '';
        const el = {
            tagName: tag.toUpperCase(),
            id: '',
            className: '',
            style: {},
            _children: children,
            classList: {
                add: vi.fn(c => { el.className += ' ' + c; }),
                contains: vi.fn(c => el.className.includes(c))
            },
            get innerHTML() { return _innerHTML || children.map(c => c.innerHTML).join(''); },
            set innerHTML(val) { _innerHTML = val; },
            get textContent() { return _textContent || children.map(c => c.textContent || c.innerHTML).join(' '); },
            set textContent(val) { _textContent = val; },
            appendChild: vi.fn(child => { children.push(child); }),
            querySelectorAll: vi.fn(selector => {
                const results = [];
                const walk = (node) => {
                    if (node !== el) {
                        const classes = (node.className || '').split(' ');
                        if (selector === '.menu-section' && classes.includes('menu-section')) results.push(node);
                        if (selector === '.menu-btn-row button' && node.tagName === 'BUTTON') results.push(node);
                    }
                    (node._children || []).forEach(walk);
                };
                walk(el);
                return results;
            }),
            remove: vi.fn(() => { if (createdMenu === el) createdMenu = null; })
        };
        return el;
    };

    vi.stubGlobal('document', {
        body: { appendChild: vi.fn(el => { createdMenu = el; }) },
        getElementById: vi.fn(id => (createdMenu && createdMenu.id === id ? createdMenu : null)),
        createElement: vi.fn(tag => makeEl(tag)),
        querySelectorAll: vi.fn(() => []),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn()
    });

    return {
        getMenu: () => createdMenu,
        event: {
            target: { getBoundingClientRect: () => ({ left: 100, bottom: 50, top: 40, right: 120 }) },
            preventDefault: vi.fn()
        }
    };
}

function resetLapSelectionState() {
    state.activeTab = 'map';
    state.activeRightTab = 'cornering';
    state.groups = ['A', 'B'];
    state.groupSelectionsMap = { A: new Set(), B: new Set() };
    state.groupSelectionsStats = { A: new Set(), B: new Set() };
    state.groupVisibilityMap = { A: true, B: false };
    state.groupVisibilityStats = { A: true, B: true };
    state.groupEnabled = { A: true, B: true };
    state.allSessionsData = [];
    state.lapDataLookup = {};
    state.lapPolylines = {};
    state.activePlotChannels = new Set();
    state.deltaPlotVisible = false;
    state.speedPlotVisible = false;
    state.trackData = null;
    state.sortMode = 'time';
    state.sortModeMap = 'time';
    state.sortModeStats = 'time';
    state.currentTurnIdx = 0;
    state.currentTurnIdxMap = 0;
    state.activeStudy = '';
    state.activeOverlayIds = new Set();
    state.agentOverlays = new Map();
    state.sessionColors = {};
}

describe('lap_selection.js', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
        resetLapSelectionState();
    });

    describe('showTab and toggleGroupVisibility', () => {
        let mockSidePanel;
        let mockExpandablePlots;
        let mockMapControlsBar;

        beforeEach(() => {
            vi.clearAllMocks();
            mockSidePanel = { style: {} };
            mockExpandablePlots = { style: {} };
            mockMapControlsBar = { style: {} };

            vi.stubGlobal('document', {
                querySelectorAll: vi.fn().mockReturnValue([]),
                getElementById: vi.fn(id => (id === 'expandable-plots-block' ? mockExpandablePlots : null)),
                querySelector: vi.fn(sel => {
                    if (sel === '.map-side-panel') return mockSidePanel;
                    if (sel === '.map-controls-bar') return mockMapControlsBar;
                    return null;
                })
            });
            resetLapSelectionState();
        });

        it('toggles sidebar panel, bottom plots, and slider when switching between Stats and Map tabs', () => {
            showTab('stats');
            expect(state.activeTab).toBe('stats');
            expect(mockSidePanel.style.display).toBe('none');
            expect(mockExpandablePlots.style.display).toBe('none');
            expect(mockMapControlsBar.style.display).toBe('none');

            showTab('map');
            expect(state.activeTab).toBe('map');
            expect(mockSidePanel.style.display).toBe('flex');
            expect(mockExpandablePlots.style.display).toBe('flex');
            expect(mockMapControlsBar.style.display).toBe('flex');
        });

        it('updates map polylines only when toggling group visibility on the Map tab', () => {
            const setMapSpy = vi.fn();
            state.lapPolylines = { 'lap-1': [{ setMap: setMapSpy }] };
            state.activeTab = 'stats';
            toggleGroupVisibility('B');
            expect(setMapSpy).not.toHaveBeenCalled();

            state.activeTab = 'map';
            toggleGroupVisibility('B');
            expect(setMapSpy).toHaveBeenCalled();
            expect(plotsSync.updateTelemetryPlots).toHaveBeenCalled();
        });
    });

    describe('showStatsSubTab', () => {
        it('switches between overview and progression subtabs and renders sanitized HTML progression cards with date links', async () => {
            resetProgressionLoaded();
            vi.clearAllMocks();
            const mockOverviewBtn = { classList: { toggle: vi.fn() } };
            const mockProgressionBtn = { classList: { toggle: vi.fn() } };
            const mockOverviewPane = { classList: { toggle: vi.fn() }, style: {} };
            const mockProgressionPane = {
                classList: { toggle: vi.fn() },
                style: {},
                dataset: { league: 'kartsim', class: 'iame', track: 'Dunkeswell', date: '2026-07-29' }
            };
            const createdCards = [];
            const mockContainer = { innerHTML: '', appendChild: vi.fn(c => createdCards.push(c)) };
            const mockPlotEl = { id: 'stats-plot-progression-0' };

            vi.stubGlobal('document', {
                getElementById: vi.fn(id => ({
                    'stats-tab-btn-overview': mockOverviewBtn,
                    'stats-tab-btn-progression': mockProgressionBtn,
                    'stats-subtab-overview': mockOverviewPane,
                    'stats-subtab-progression': mockProgressionPane,
                    'stats-progression-container': mockContainer,
                    'stats-plot-progression-0': mockPlotEl
                }[id] || null)),
                createElement: vi.fn(() => ({
                    className: '',
                    innerHTML: '',
                    querySelector: vi.fn(sel => (sel === '.progression-plot-chart' || sel.startsWith('#stats-plot-progression-') ? mockPlotEl : null))
                }))
            });
            vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
                json: () => Promise.resolve({
                    plots: [
                        {
                            condition: 'Dry',
                            title: 'Dry Conditions',
                            ymin: 46.0,
                            ymax: 61.0,
                            best_lap: 47.64,
                            dates: [
                                {
                                    date: '2026-07-22',
                                    url: '/telemetry/kartsim/iame/2026-07-22/Dunkeswell',
                                    has_telemetry: true,
                                    is_current: false,
                                    best_lap: 48.1,
                                    laps: [{ t: 48.1, lap: 1, session: 'Practice', driver: 'A' }]
                                },
                                {
                                    date: '2026-07-29',
                                    url: '/telemetry/kartsim/iame/2026-07-29/Dunkeswell',
                                    has_telemetry: true,
                                    is_current: true,
                                    best_lap: 47.64,
                                    laps: [{ t: 47.64, lap: 1, session: 'Practice', driver: 'A' }]
                                }
                            ]
                        },
                        {
                            condition: 'XSS',
                            title: '<img src=x onerror=1>',
                            ymin: 45.0,
                            ymax: 60.0,
                            best_lap: 46.0,
                            dates: [
                                {
                                    date: '<svg onload=1>',
                                    url: 'javascript:alert(1)',
                                    has_telemetry: false,
                                    is_current: false,
                                    best_lap: 46.0,
                                    laps: [{ t: 46.0, lap: 1, session: 'S', driver: 'D' }]
                                }
                            ]
                        }
                    ]
                })
            }));

            showStatsSubTab('overview');
            expect(mockOverviewBtn.classList.toggle).toHaveBeenCalledWith('active', true);
            expect(mockProgressionBtn.classList.toggle).toHaveBeenCalledWith('active', false);
            expect(mockOverviewPane.style.display).toBe('block');
            expect(mockProgressionPane.style.display).toBe('none');

            showStatsSubTab('progression');
            expect(mockProgressionBtn.classList.toggle).toHaveBeenCalledWith('active', true);
            expect(mockProgressionPane.style.display).toBe('block');
            expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/track_progression'));

            await new Promise(resolve => setTimeout(resolve, 0));
            expect(createdCards).toHaveLength(2);
            expect(createdCards[0].innerHTML).toContain('progression-plot-chart');
            expect(createdCards[0].innerHTML).not.toContain('progression-nav-strip');
            expect(createdCards[0].innerHTML).not.toContain('progression-date-pill');
            expect(statsPlots.renderProgressionPlot).toHaveBeenCalledTimes(2);
            expect(statsPlots.renderProgressionPlot).toHaveBeenCalledWith(
                mockPlotEl,
                expect.objectContaining({ title: 'Dry Conditions' }),
                '2026-07-29'
            );

            expect(createdCards[1].innerHTML).toContain('&lt;img src=x onerror=1&gt;');
            expect(createdCards[1].innerHTML).not.toContain('<img src=x');
            expect(createdCards[1].innerHTML).not.toContain('javascript:');

            // Switching back to progression after loaded should resize rather than re-fetch
            showStatsSubTab('overview');
            showStatsSubTab('progression');
            await new Promise(resolve => setTimeout(resolve, 120));
            expect(fetch).toHaveBeenCalledTimes(1);
            expect(statsPlots.resizeProgressionPlots).toHaveBeenCalled();
        });
    });

    describe('selectTurnAndSwitchToMap & setSort', () => {
        let mockTurnSelector;
        let mockSlider;
        let mockDisplay;
        let mockFitBounds;

        beforeEach(() => {
            vi.clearAllMocks();
            mockTurnSelector = { value: '0', style: {} };
            mockSlider = { value: 0 };
            mockDisplay = { textContent: '' };
            mockFitBounds = vi.fn();

            state.trackData = {
                lap_length: 1000,
                center_line: [
                    { dist: 0, lat: 51.0, lng: -0.1 },
                    { dist: 50, lat: 51.001, lng: -0.101 },
                    { dist: 80, lat: 51.002, lng: -0.102 },
                    { dist: 120, lat: 51.003, lng: -0.103 },
                    { dist: 500, lat: 51.005, lng: -0.105 }
                ],
                turns: [
                    { name: 'Turn 1', start: 50, end: 120, apex: [80] },
                    { name: 'Turn 2', start: 200, end: 300, apex: [250] }
                ]
            };
            state.allSessionsData = [{
                session_id: 'sess1',
                laps: [
                    { lap_num: 1, is_valid: true, turn_times: [5.2, 8.4] },
                    { lap_num: 2, is_valid: true, turn_times: [4.8, 8.9] },
                    { lap_num: 3, is_valid: false, turn_times: [3.0, 7.0] }
                ]
            }];
            state.map = { getZoom: () => 16, fitBounds: mockFitBounds, panTo: vi.fn() };
            state.defaultMapZoom = 15;

            vi.stubGlobal('document', {
                querySelectorAll: vi.fn().mockReturnValue([]),
                getElementById: vi.fn(id => ({
                    'turn-selector': mockTurnSelector,
                    'expandable-plots-block': { style: {} },
                    'distance-slider': mockSlider,
                    'distance-display': mockDisplay
                }[id] || null)),
                querySelector: vi.fn(sel => ((sel === '.map-side-panel' || sel === '.map-controls-bar') ? { style: {} } : null))
            });
        });

        it('switches to map tab on turn click, selects fastest/median valid laps, and preserves independent stats state & selections', () => {
            state.activeTab = 'stats';
            state.sortModeStats = 'time';
            state.sortModeMap = 'time';
            state.groupSelectionsStats = { A: new Set(['sess1-original-stats']) };
            state.groupSelectionsMap = { A: new Set(['old-map-lap']) };

            selectTurnAndSwitchToMap(0);

            expect(state.currentTurnIdx).toBe(0);
            expect(mockTurnSelector.value).toBe(0);
            expect(state.sortMode).toBe('turn');
            expect(state.activeTab).toBe('map');
            expect(state.groupSelectionsMap.A.has('sess1-2')).toBe(true);
            expect(state.groupSelectionsMap.A.has('sess1-1')).toBe(true);
            expect(state.groupSelectionsMap.A.size).toBe(2);
            expect(state.groupSelectionsStats.A.has('sess1-original-stats')).toBe(true);
            expect(state.groupSelectionsStats.A.has('sess1-2')).toBe(false);
            expect(state.deltaPlotVisible).toBe(true);
            expect(setTrajectoryColorMode).toHaveBeenCalledWith('delta_t');
            expect(state.playbackDistance).toBe(50);
            expect(state.currentTargetDist).toBe(50);
            expect(mockSlider.value).toBe(50);
            expect(mockDisplay.textContent).toBe('50m');
            expect(mockFitBounds).toHaveBeenCalled();

            expect(state.sortModeMap).toBe('turn');
            expect(state.sortModeStats).toBe('time');
            showTab('stats');
            expect(state.sortMode).toBe('time');
            showTab('map');
            expect(state.sortMode).toBe('turn');
            expect(state.currentTurnIdx).toBe(0);
        });

        it('updates currentTurnIdx when user changes turn selector dropdown', () => {
            vi.stubGlobal('window', {
                location: { search: '?turn=0', pathname: '/telemetry/test' },
                history: { replaceState: vi.fn() }
            });
            state.trackData = {
                lap_length: 500,
                turns: [{ start: 50, end: 150 }, { start: 200, end: 300 }]
            };
            mockTurnSelector.value = '1';

            setSort('turn');

            expect(state.sortMode).toBe('turn');
            expect(state.currentTurnIdx).toBe(1);
            expect(mockTurnSelector.value).toBe('1');
            expect(state.globalTelemetryXRange).toEqual([180, 500]);
            expect(state.playbackDistance).toBe(200);
        });
    });

    describe('side panel collapse, resize, and mobile sidebar', () => {
        let mockSidePanel;
        let mockTabMap;
        let mockToggleBtn;

        beforeEach(() => {
            const classListSet = new Set();
            mockSidePanel = {
                style: { width: '380px' },
                classList: {
                    add: c => classListSet.add(c),
                    remove: c => classListSet.delete(c),
                    contains: c => classListSet.has(c)
                },
                offsetWidth: 380,
                getBoundingClientRect: () => ({ width: 380 })
            };
            const tabMapClasses = new Set();
            mockTabMap = {
                classList: {
                    add: c => tabMapClasses.add(c),
                    remove: c => tabMapClasses.delete(c),
                    contains: c => tabMapClasses.has(c)
                }
            };
            mockToggleBtn = { setAttribute: vi.fn(), addEventListener: vi.fn() };
            const mockResizer = { classList: { add: vi.fn(), remove: vi.fn() }, addEventListener: vi.fn() };

            vi.stubGlobal('document', {
                querySelectorAll: vi.fn().mockReturnValue([]),
                getElementById: vi.fn(id => ({
                    'tab-map': mockTabMap,
                    'side-panel-toggle-btn': mockToggleBtn,
                    'side-panel-resizer': mockResizer
                }[id] || null)),
                querySelector: vi.fn(sel => (sel === '.map-side-panel' ? mockSidePanel : null)),
                body: { style: {} },
                addEventListener: vi.fn()
            });
            vi.stubGlobal('localStorage', { getItem: vi.fn(), setItem: vi.fn() });
            state.sidePanelCollapsed = false;
            state.sidePanelWidth = 380;
        });

        it('collapses, expands, toggles, and restores side panel width/collapsed state from localStorage', () => {
            collapseSidePanel(false);
            expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
            expect(mockTabMap.classList.contains('side-panel-collapsed')).toBe(true);
            expect(state.sidePanelCollapsed).toBe(true);
            expect(mockToggleBtn.setAttribute).toHaveBeenCalledWith('title', 'Expand panel');
            expect(localStorage.setItem).toHaveBeenCalledWith('kartsim_side_panel_collapsed', '1');

            expandSidePanel(false);
            expect(mockSidePanel.classList.contains('collapsed')).toBe(false);
            expect(mockTabMap.classList.contains('side-panel-collapsed')).toBe(false);
            expect(state.sidePanelCollapsed).toBe(false);
            expect(mockToggleBtn.setAttribute).toHaveBeenCalledWith('title', 'Collapse panel');
            expect(localStorage.setItem).toHaveBeenCalledWith('kartsim_side_panel_collapsed', '0');

            toggleSidePanel();
            expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
            toggleSidePanel();
            expect(mockSidePanel.classList.contains('collapsed')).toBe(false);

            localStorage.getItem.mockImplementation(k => (k === 'kartsim_side_panel_width' ? '450' : (k === 'kartsim_side_panel_collapsed' ? '1' : null)));
            initSidePanelResizer();
            expect(mockSidePanel.style.width).toBe('450px');
            expect(state.sidePanelWidth).toBe(450);
            expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
        });

        it('toggles mobile sidebar open and closed explicitly and implicitly', () => {
            const classSet = new Set();
            vi.stubGlobal('document', {
                body: {
                    classList: {
                        add: cls => classSet.add(cls),
                        remove: cls => classSet.delete(cls),
                        contains: cls => classSet.has(cls)
                    }
                }
            });

            toggleMobileSidebar(true);
            expect(classSet.has('mobile-sidebar-open')).toBe(true);
            toggleMobileSidebar(false);
            expect(classSet.has('mobile-sidebar-open')).toBe(false);
            toggleMobileSidebar();
            expect(classSet.has('mobile-sidebar-open')).toBe(true);
            toggleMobileSidebar();
            expect(classSet.has('mobile-sidebar-open')).toBe(false);
        });
    });

    describe('showRightPanelTab, Report Mode, and handleReportTriggerAction', () => {
        beforeEach(() => {
            vi.clearAllMocks();
        });

        it('activates report tab and handles both DOM click and iframe postMessage telemetry triggers', () => {
            const mockBtnReport = { classList: { add: vi.fn(), remove: vi.fn() } };
            const mockBtnCornering = { classList: { add: vi.fn(), remove: vi.fn() } };
            const mockPaneReport = { classList: { add: vi.fn(), remove: vi.fn() }, style: {} };
            const mockPaneCornering = { classList: { add: vi.fn(), remove: vi.fn() }, style: {} };

            vi.stubGlobal('document', {
                querySelectorAll: vi.fn(sel => {
                    if (sel === '.right-panel-tab') return [mockBtnReport, mockBtnCornering];
                    if (sel === '.right-panel-tab-pane') return [mockPaneReport, mockPaneCornering];
                    return [];
                }),
                getElementById: vi.fn(id => ({
                    'right-tab-btn-report': mockBtnReport,
                    'right-tab-btn-cornering': mockBtnCornering,
                    'report-chart-container': mockPaneReport,
                    'cornering-chart-container': mockPaneCornering
                }[id] || null))
            });

            showRightPanelTab('report');
            expect(state.activeRightTab).toBe('report');
            expect(mockBtnReport.classList.add).toHaveBeenCalledWith('active');
            expect(mockPaneReport.classList.add).toHaveBeenCalledWith('active');
            expect(mockPaneReport.style.display).toBe('flex');

            let clickListener = null;
            let messageListener = null;
            const mockSlider = { value: 0 };
            const mockDisplay = { textContent: '' };
            const mockReportContainer = {
                addEventListener: vi.fn((ev, fn) => { if (ev === 'click') clickListener = fn; })
            };
            vi.stubGlobal('window', {
                location: { origin: 'https://brbrdb.brbrkitten.com' },
                addEventListener: vi.fn((ev, fn) => { if (ev === 'message') messageListener = fn; })
            });
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => ({
                    'report-chart-container': mockReportContainer,
                    'distance-slider': mockSlider,
                    'distance-display': mockDisplay
                }[id] || null))
            });

            initReportInteractions();
            clickListener({
                target: { closest: vi.fn().mockReturnValue({ dataset: { dist: '725.5', xlim: '700,800' } }) }
            });
            expect(state.playbackDistance).toBe(725.5);
            expect(mockSlider.value).toBe(725.5);
            expect(mockDisplay.textContent).toBe('726m');
            expect(state.globalTelemetryXRange).toEqual([700, 800]);

            messageListener({ origin: 'https://evil.example', data: { type: 'telemetry_jump', dist: 123.0 } });
            expect(state.playbackDistance).toBe(725.5);

            messageListener({ origin: 'https://brbrdb.brbrkitten.com', data: { type: 'telemetry_jump', dist: '316.5', xlim: '290,380' } });
            expect(state.playbackDistance).toBe(316.5);
            expect(mockSlider.value).toBe(316.5);
            expect(mockDisplay.textContent).toBe('317m');
            expect(state.globalTelemetryXRange).toEqual([290, 380]);

            messageListener({ origin: 'https://brbrdb.brbrkitten.com', data: { type: 'TELEMETRY_JUMP', dist: 450.0, xlim: [400, 500] } });
            expect(state.playbackDistance).toBe(450.0);
            expect(mockSlider.value).toBe(450.0);
            expect(mockDisplay.textContent).toBe('450m');
            expect(state.globalTelemetryXRange).toEqual([400, 500]);
        });

        it('resets report state when resetReportView is called', () => {
            const replaceState = vi.fn();
            const mockSlider = { value: 0 };
            const mockDisplay = { textContent: '' };
            vi.stubGlobal('window', {
                location: { pathname: '/telemetry/report/sample' },
                history: { replaceState },
                KART_CONFIG: {
                    reportState: {
                        tab: 'map', rtab: 'report', sort: 'turn', turn: 2,
                        lapsA: ['lap-6'], lapsB: ['lap-5'], xlim: [280, 420],
                        dist: 340, delta: true, speed: true, sidePanelWidth: 420
                    }
                }
            });
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => ({
                    'map-side-panel': { style: {} },
                    'distance-slider': mockSlider,
                    'distance-display': mockDisplay
                }[id] || null)),
                querySelectorAll: vi.fn().mockReturnValue([]),
                querySelector: vi.fn().mockReturnValue(null)
            });
            state.allSessionsData = [{
                session_id: 'sess',
                laps: [
                    { lap_num: 6, is_valid: true, lap_time: '1:00.000' },
                    { lap_num: 5, is_valid: true, lap_time: '1:00.500' }
                ]
            }];

            resetReportView();
            expect(replaceState).toHaveBeenCalledWith(null, '', '/telemetry/report/sample');
            expect(state.activeRightTab).toBe('report');
            expect(state.sortMode).toBe('turn');
            expect(state.currentTurnIdx).toBe(2);
            expect(state.globalTelemetryXRange).toEqual([280, 420]);
            expect(state.playbackDistance).toBe(340);
            expect(mockSlider.value).toBe(340);
            expect(mockDisplay.textContent).toBe('340m');
        });

        it('executes plot, lap selection, panel, range, map focus, and coordinate helper actions', () => {
            const mockSidePanel = { style: { width: '380px' }, classList: { add: vi.fn(), remove: vi.fn(), contains: vi.fn() } };
            const mockTabMap = { classList: { add: vi.fn(), remove: vi.fn() } };
            const mockSlider = { value: 0 };
            const mockPanTo = vi.fn();
            const mockSetZoom = vi.fn();
            const fitBounds = vi.fn();

            vi.stubGlobal('document', {
                querySelector: vi.fn(sel => (sel === '.map-side-panel' ? mockSidePanel : null)),
                querySelectorAll: vi.fn().mockReturnValue([]),
                getElementById: vi.fn(id => ({
                    'tab-map': mockTabMap,
                    'side-panel-toggle-btn': { setAttribute: vi.fn() },
                    'distance-slider': mockSlider,
                    'distance-display': { textContent: '' }
                }[id] || null))
            });

            handleReportTriggerAction({ togglePlot: 'steering' });
            expect(plotsSync.togglePlot).toHaveBeenCalledWith('steering');
            handleReportTriggerAction({ plots: 'speed,steering,gforce' });
            expect(plotsSync.setVisiblePlots).toHaveBeenCalledWith('speed,steering,gforce');
            handleReportTriggerAction({ plot: 'delta,pedals' });
            expect(plotsSync.setVisiblePlots).toHaveBeenCalledWith('delta,pedals');

            state.allSessionsData = [{ session_id: '18_09_practice', laps: [{ lap_num: 6, is_valid: true }, { lap_num: 5, is_valid: true }] }];
            selectLaps(['18_09_practice-6'], ['18_09_practice-5']);
            expect(state.groupASelection.has('18_09_practice-6')).toBe(true);
            expect(state.groupBSelection.has('18_09_practice-5')).toBe(true);
            handleReportTriggerAction({ laps: '18_09_practice-6' });
            expect(state.groupBSelection.size).toBe(0);

            handleReportTriggerAction({ collapseSidePanel: true });
            expect(mockSidePanel.classList.add).toHaveBeenCalledWith('collapsed');
            expect(state.sidePanelCollapsed).toBe(true);
            handleReportTriggerAction({ sidePanel: 'expanded' });
            expect(mockSidePanel.classList.remove).toHaveBeenCalledWith('collapsed');
            expect(state.sidePanelCollapsed).toBe(false);
            handleReportTriggerAction({ sidePanel: 'collapsed' });
            expect(state.sidePanelCollapsed).toBe(true);

            state.map = { panTo: mockPanTo, setZoom: mockSetZoom, fitBounds };
            centerMapOnCoords(51.189, 0.941, 17);
            expect(mockPanTo).toHaveBeenCalledWith({ lat: 51.189, lng: 0.941 });
            expect(mockSetZoom).toHaveBeenCalledWith(17);
            handleReportTriggerAction({ lat: 52.0, lng: -1.0, zoom: 16 });
            expect(mockPanTo).toHaveBeenCalledWith({ lat: 52.0, lng: -1.0 });
            handleReportTriggerAction({ centerMap: { lat: 53.0, lng: -2.0, zoom: 15 } });
            expect(mockPanTo).toHaveBeenCalledWith({ lat: 53.0, lng: -2.0 });

            seekToDistance(250.5);
            expect(state.playbackDistance).toBe(250.5);
            expect(mockSlider.value).toBe(250.5);
            setPlotXLim(100, 300);
            expect(state.globalTelemetryXRange).toEqual([100, 300]);
            setPlotXLim([200, 400]);
            expect(state.globalTelemetryXRange).toEqual([200, 400]);
            setTelemetryRange(250, 400);
            expect(state.globalTelemetryXRange).toEqual([250, 400]);
            setTelemetryRange([300, 450]);
            expect(state.globalTelemetryXRange).toEqual([300, 450]);
            handleReportTriggerAction({ range: '280,390' });
            expect(state.globalTelemetryXRange).toEqual([280, 390]);

            state.allSessionsData = [];
            setGroupALaps(['lap-1', 'lap-2']);
            expect(state.groupSelections.A.has('lap-1')).toBe(true);
            expect(state.groupSelections.A.has('lap-2')).toBe(true);

            state.trackData = {
                lap_length: 1000,
                center_line: [
                    { dist: 0, lat: 51.0, lng: -0.1 },
                    { dist: 100, lat: 51.001, lng: -0.099 },
                    { dist: 200, lat: 51.002, lng: -0.098 },
                    { dist: 300, lat: 51.003, lng: -0.097 }
                ]
            };
            expect(getDistanceRangeBounds(100, 200).getCenter().lat()).toBeCloseTo(51.0015, 3);
            focusMapOnRange(100, 200);
            handleReportTriggerAction({ mapRange: '100,200' });
            handleReportTriggerAction({ focusRange: '150,250' });
            expect(state.globalTelemetryXRange).toEqual([150, 250]);
            expect(fitBounds).toHaveBeenCalledTimes(3);
        });
    });

    describe('Session colors, Lap N styling, and custom dropdown', () => {
        it('assigns session colors and updates selector & custom dropdown UI', () => {
            expect(getSessionColor('all')).toBe('#94a3b8');
            state.allSessionsData = [
                { session_id: 'sess_1', session_name: 'Practice' },
                { session_id: 'sess_2', session_name: 'Qualifying' }
            ];
            expect(getSessionColor('sess_1')).toBe(SESSION_PALETTE[0]);
            expect(getSessionColor('sess_2')).toBe(SESSION_PALETTE[1]);

            const mockBtn = { style: {} };
            const mockLabel = { textContent: '' };
            const mockItemAll = { getAttribute: vi.fn(() => 'all'), classList: { add: vi.fn(), remove: vi.fn() }, style: {} };
            const mockItemSess1 = { getAttribute: vi.fn(() => 'sess_1'), classList: { add: vi.fn(), remove: vi.fn() }, style: {}, dataset: { color: '#3b82f6' } };
            const mockMenu = { querySelectorAll: vi.fn(() => [mockItemAll, mockItemSess1]) };
            const mockSelector = {
                id: 'session-selector',
                value: 'sess_1',
                options: [
                    { value: 'all', textContent: 'All Sessions', style: {} },
                    { value: 'sess_1', textContent: 'Practice 1', style: {}, dataset: {} },
                    { value: 'sess_2', textContent: 'Quali', style: {}, dataset: {} }
                ],
                style: {}
            };
            const mockDropdown = { id: 'session-dropdown', classList: { toggle: vi.fn(), remove: vi.fn() } };

            vi.stubGlobal('document', {
                getElementById: vi.fn(id => ({
                    'session-selector': mockSelector,
                    'session-dropdown': mockDropdown,
                    'session-dropdown-btn': mockBtn,
                    'session-dropdown-current-label': mockLabel,
                    'session-dropdown-menu': mockMenu
                }[id] || null))
            });

            updateSessionSelectorColors();
            expect(mockSelector.options[0].style.backgroundColor).toBe('#0f172a');
            expect(mockSelector.options[1].style.color).toBe(SESSION_PALETTE[0]);
            expect(mockSelector.options[2].style.color).toBe(SESSION_PALETTE[1]);
            expect(mockSelector.style.backgroundColor).toBe('#0f172a');
            expect(mockSelector.style.color).toBe(SESSION_PALETTE[0]);

            mockSelector.options[1].dataset.color = '#3b82f6';
            updateSessionSelectorColors();
            expect(mockBtn.style.backgroundColor).toBe('#0f172a');
            expect(mockBtn.style.color).toBe('#3b82f6');
            expect(mockLabel.textContent).toBe('Practice 1');
            expect(mockItemSess1.classList.add).toHaveBeenCalledWith('active');
            expect(mockItemAll.classList.remove).toHaveBeenCalledWith('active');
            expect(mockItemSess1.style.backgroundColor).toBe('#1e293b');
            expect(mockItemAll.style.color).toBe('var(--text-primary, #f8fafc)');

            const stopPropagation = vi.fn();
            toggleSessionDropdown({ stopPropagation });
            expect(stopPropagation).toHaveBeenCalled();
            expect(mockDropdown.classList.toggle).toHaveBeenCalledWith('open');

            selectSessionFromDropdown('sess_1');
            expect(mockDropdown.classList.remove).toHaveBeenCalledWith('open');
            expect(mockSelector.value).toBe('sess_1');
            expect(state.selectedSessionId).toBe('sess_1');
        });

        it('renders Lap N label with the session color in renderLapList', () => {
            const container = {
                id: 'lap-list',
                innerHTML: '',
                appendChild: vi.fn(el => { container.innerHTML += el.innerHTML; })
            };
            const mockSelector = {
                id: 'session-selector',
                value: 'all',
                options: [
                    { value: 'all', style: {} },
                    { value: 'sess_1', style: {}, dataset: {} },
                    { value: 'sess_2', style: {}, dataset: {} }
                ],
                style: {}
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => (id === 'lap-list' ? container : (id === 'session-selector' ? mockSelector : null))),
                createElement: vi.fn(() => ({ className: '', innerHTML: '', querySelectorAll: vi.fn(() => []) }))
            });

            state.allSessionsData = [
                { session_id: 'sess_1', session_name: 'Practice', laps: [{ lap_num: 1, lap_time: '50.123', is_valid: true }] },
                { session_id: 'sess_2', session_name: 'Qualifying', laps: [{ lap_num: 2, lap_time: '49.876', is_valid: true }] }
            ];
            state.sortMode = 'time';

            renderLapList();
            expect(container.innerHTML).toContain(`style="color: ${SESSION_PALETTE[0]}; font-weight: 600;">Lap 1</span>`);
            expect(container.innerHTML).toContain(`style="color: ${SESSION_PALETTE[1]}; font-weight: 600;">Lap 2</span>`);
        });
    });

    describe('lap sorting, criteria selection, selection menu, and group management', () => {
        beforeEach(() => {
            state.allSessionsData = [
                {
                    session_id: 'sess_practice',
                    session_name: 'Practice Session',
                    session_start_datetime: '2026-09-12 11:18:00',
                    laps: [
                        { lap_num: 1, lap_time: '0:55.000', is_valid: true },
                        { lap_num: 2, lap_time: '0:52.000', is_valid: true },
                        { lap_num: 3, lap_time: '0:53.000', is_valid: true }
                    ]
                },
                {
                    session_id: 'sess_race',
                    session_name: 'Race Session',
                    session_start_datetime: '2026-09-12 14:00:00',
                    laps: [
                        { lap_num: 1, lap_time: '0:50.000', is_valid: true },
                        { lap_num: 2, lap_time: '0:51.000', is_valid: true },
                        { lap_num: 3, lap_time: '0:54.000', is_valid: true }
                    ]
                }
            ];
            state.lapPolylines = {
                'sess_practice-1': [], 'sess_practice-2': [], 'sess_practice-3': [],
                'sess_race-1': [], 'sess_race-2': [], 'sess_race-3': []
            };
            state.lapDataLookup = {};
            state.allSessionsData.forEach(s => s.laps.forEach(l => {
                const id = `${s.session_id}-${l.lap_num}`;
                state.lapDataLookup[id] = { ...l, sessionId: s.session_id, lapId: id };
            }));
            vi.stubGlobal('document', { getElementById: vi.fn(() => null), querySelectorAll: vi.fn(() => []) });
        });

        it('resolves session order and sorts laps by session number vs lap time', () => {
            expect(getSessionOrderIndex('sess_practice')).toBe(0);
            expect(getSessionOrderIndex('sess_race')).toBe(1);
            expect(getSessionOrderIndex('unknown')).toBe(999999);

            const mockSelector = { options: [{ value: 'all' }, { value: 'sess_race' }, { value: 'sess_practice' }] };
            vi.stubGlobal('document', { getElementById: vi.fn(id => (id === 'session-selector' ? mockSelector : null)) });
            expect(getSessionOrderIndex('sess_race')).toBe(0);
            expect(getSessionOrderIndex('sess_practice')).toBe(1);

            vi.stubGlobal('document', { getElementById: vi.fn(() => null), querySelectorAll: vi.fn(() => []) });
            state.sortMode = 'num';
            expect(getSortedLaps().map(l => l.lapId)).toEqual([
                'sess_practice-1', 'sess_practice-2', 'sess_practice-3',
                'sess_race-1', 'sess_race-2', 'sess_race-3'
            ]);

            state.sortMode = 'time';
            expect(getSortedLaps().map(l => l.lapId)).toEqual([
                'sess_race-1', 'sess_race-2', 'sess_practice-2',
                'sess_practice-3', 'sess_race-3', 'sess_practice-1'
            ]);
        });

        it('selects, adds, and clears laps by criteria and refreshes map/plots only on Map tab', () => {
            selectLapsByCriteria('A', 'count', 3, null);
            expect(Array.from(state.groupASelection)).toEqual(['sess_race-1', 'sess_race-2', 'sess_practice-2']);

            selectLapsByCriteria('A', 'count', 2, 'sess_practice');
            selectLapsByCriteria('B', 'count', 2, 'sess_race');
            expect(Array.from(state.groupASelection)).toEqual(['sess_practice-2', 'sess_practice-3']);
            expect(Array.from(state.groupBSelection)).toEqual(['sess_race-1', 'sess_race-2']);

            selectLapsByCriteria('A', 'count', 1, 'sess_practice');
            selectLapsByCriteria('A', 'count', 1, 'sess_race', true);
            expect(Array.from(state.groupASelection).sort()).toEqual(['sess_practice-2', 'sess_race-1'].sort());

            state.groupASelection = new Set(['sess_practice-1', 'sess_practice-2', 'sess_race-1']);
            selectLapsByCriteria('A', 'clear', 0, 'sess_practice');
            expect(Array.from(state.groupASelection)).toEqual(['sess_race-1']);

            const setMapSpy = vi.fn();
            state.lapPolylines = { 'sess_race-1': [{ setMap: setMapSpy }] };
            state.activeTab = 'stats';
            plotsSync.updateTelemetryPlots.mockClear();
            plotsSync.renderExpandablePlots.mockClear();
            selectLapsByCriteria('A', 'count', 1, 'sess_race');
            expect(setMapSpy).not.toHaveBeenCalled();
            expect(plotsSync.updateTelemetryPlots).not.toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).not.toHaveBeenCalled();

            state.activeTab = 'map';
            selectLapsByCriteria('A', 'count', 1, 'sess_race');
            expect(setMapSpy).toHaveBeenCalled();
            expect(plotsSync.updateTelemetryPlots).toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).toHaveBeenCalled();
        });

        it('renders showSelectionMenu across multi-session, single-session, and multi-driver layouts', () => {
            const { getMenu, event } = setupSelectionMenuDom();
            showSelectionMenu(event, 'A');
            expect(getMenu()).toBeTruthy();
            expect(getMenu().classList.contains('multi-session')).toBe(true);
            let sections = getMenu().querySelectorAll('.menu-section');
            expect(sections).toHaveLength(3);
            expect(sections[0].innerHTML).toContain('All Sessions');
            expect(sections[1].innerHTML).toContain('Practice Session');
            expect(sections[2].innerHTML).toContain('Race Session');

            const practiceButtons = sections[1].querySelectorAll('.menu-btn-row button');
            expect(practiceButtons.map(b => b.textContent)).toEqual(['Top 1', 'Top 3', '50%', '75%', 'All', 'Clear']);
            practiceButtons.find(b => b.textContent === '50%').onclick({ shiftKey: false });
            expect(Array.from(state.groupASelection)).toEqual(['sess_practice-2', 'sess_practice-3']);
            expect(getMenu()).toBeNull();

            // Single session
            state.allSessionsData = [state.allSessionsData[0]];
            showSelectionMenu(event, 'A');
            sections = getMenu().querySelectorAll('.menu-section');
            expect(sections).toHaveLength(2);
            expect(sections[0].innerHTML).toContain('All Sessions');
            expect(sections[1].innerHTML).toContain('Practice Session');
            getMenu().remove();

            // Multi-driver headers and XSS escaping
            state.allSessionsData = [
                { session_id: '18_43_practice_kartsim_coach_rs', session_name: '18:43 Practice', driver_name: 'KartSim Coach RS', laps: [{ lap_num: 1, lap_time: '0:55.000', is_valid: true }] },
                { session_id: '18_43_practice_katia_guseinova', session_name: '18:43 Practice', driver_name: '<img src=x onerror=1> Katia', laps: [{ lap_num: 1, lap_time: '0:54.000', is_valid: true }] }
            ];
            showSelectionMenu(event, 'A');
            sections = getMenu().querySelectorAll('.menu-section');
            expect(sections).toHaveLength(3);
            expect(sections[1].innerHTML).toContain('KartSim Coach RS');
            expect(sections[2].innerHTML).toContain('&lt;img src=x onerror=1&gt; Katia');
            expect(sections[2].innerHTML).not.toContain('<img');
        });

        it('adds groups, protects Group A from deletion, deletes Group B, and toggles enabled state', () => {
            vi.stubGlobal('document', {
                getElementById: vi.fn().mockReturnValue(null),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });

            addGroup();
            expect(state.groups).toContain('C');
            expect(state.groupSelectionsMap.C).toBeDefined();
            expect(state.groupSelectionsStats.C).toBeDefined();
            expect(state.groupEnabled.C).toBe(true);

            deleteGroup('A');
            expect(state.groups).toContain('A');

            deleteGroup('B');
            expect(state.groups).not.toContain('B');
            expect(state.groupSelectionsMap.B).toBeUndefined();
            expect(state.groupSelectionsStats.B).toBeUndefined();

            addGroup();
            toggleGroupEnabled('C', false);
            expect(state.getActiveGroups()).not.toContain('C');
            toggleGroupEnabled('C', true);
            expect(state.getActiveGroups()).toContain('C');
        });
    });

    describe('handleReportTriggerAction companion extensions', () => {
        beforeEach(() => {
            vi.clearAllMocks();
            resetLapSelectionState();
            state.trackData = {
                lap_length: 1000,
                turns: [
                    { name: '1', start: 50, apex: [80], end: 110 },
                    { name: '2', start: 200, apex: [230], end: 260 },
                    { name: '3', start: 300, apex: [340], end: 380 }
                ]
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn().mockReturnValue(null),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });
        });

        it('resolves 0-indexed turns, ignores negative turns, and keeps openPlot idempotent', () => {
            handleReportTriggerAction({ turn: 0 });
            expect(state.currentTurnIdx).toBe(0);
            handleReportTriggerAction({ turn: 2 });
            expect(state.currentTurnIdx).toBe(2);
            handleReportTriggerAction({ turn: -1 });
            expect(state.currentTurnIdx).toBe(2);

            handleReportTriggerAction({
                openPlot: 'eeg',
                togglePlot: 'eeg',
                tcol: 'delta_t',
                mapType: 'solid_dark',
                overlays: ['apex_heat']
            });
            expect(state.activePlotChannels.has('eeg')).toBe(true);
            expect(plotsSync.togglePlot).not.toHaveBeenCalled();
            expect(setTrajectoryColorMode).toHaveBeenCalledWith('delta_t');
            expect(setMapType).toHaveBeenCalledWith('solid_dark');
            expect(state.activeOverlayIds.has('apex_heat')).toBe(true);

            handleReportTriggerAction({ openPlot: 'eeg', togglePlot: 'eeg' });
            expect(state.activePlotChannels.has('eeg')).toBe(true);
            expect(plotsSync.togglePlot).not.toHaveBeenCalled();
        });

        it('navigates directly when handleReportTriggerAction receives sessionUrl for another session', () => {
            const assignMock = vi.fn();
            vi.stubGlobal('window', {
                location: {
                    origin: 'https://brbrdb.brbrkitten.com',
                    pathname: '/telemetry/kartsim/senior/2026-04-10/lydd',
                    search: '?companion=1&ws_port=38472',
                    assign: assignMock
                }
            });

            handleReportTriggerAction({
                sessionUrl: '/telemetry/kartsim/senior/2026-04-12/buckmore_park',
                study: '2026-04-12_eeg',
                overlays: ['blink_heatmap', 'blink_events'],
                dist: 205,
                turn: 2,
                lapsA: ['sess-14'],
                plots: ['speed', 'eeg']
            });

            expect(assignMock).toHaveBeenCalledTimes(1);
            const navUrl = assignMock.mock.calls[0][0];
            for (const token of [
                '/telemetry/kartsim/senior/2026-04-12/buckmore_park',
                'companion=1',
                'study=2026-04-12_eeg',
                'overlays=blink_heatmap%2Cblink_events',
                'dist=205',
                'turn=2',
                'speed=1',
                'plots=eeg'
            ]) {
                expect(navUrl).toContain(token);
            }

            assignMock.mockClear();
            handleReportTriggerAction({
                sessionUrl: '/telemetry/kartsim/senior/2026-04-12/buckmore_park',
                turn: 0
            });
            expect(assignMock).toHaveBeenCalledTimes(1);
            expect(assignMock.mock.calls[0][0]).toContain('turn=0');

            // Reject unsafe schemes and cross-origin open redirects
            assignMock.mockClear();
            handleReportTriggerAction({ sessionUrl: 'javascript:alert(1)' });
            handleReportTriggerAction({ sessionUrl: 'https://evil.example/phish?companion=1' });
            expect(assignMock).not.toHaveBeenCalled();
        });
    });

    describe('Report pill overrides and map focus precedence', () => {
        let fitBounds;
        let panTo;
        let setZoom;
        let mockSlider;
        let mockDisplay;

        beforeEach(() => {
            vi.clearAllMocks();
            fitBounds = vi.fn();
            panTo = vi.fn();
            setZoom = vi.fn();
            mockSlider = { value: 0 };
            mockDisplay = { textContent: '' };

            state.activeTab = 'map';
            state.activeRightTab = 'report';
            state.sortModeMap = 'turn';
            state.currentTurnIdxMap = 1;
            state.trajectoryColorMode = 'pedals';
            state.playbackDistance = 255;
            state.currentTargetDist = 255;
            state.globalTelemetryXRange = [235, 390];
            state.activePlotChannels = new Set();
            state.deltaPlotVisible = true;
            state.speedPlotVisible = true;
            state.groupSelectionsMap = { A: new Set(), B: new Set() };
            state.groupVisibilityMap = { A: true, B: false };
            state.map = { fitBounds, panTo, setZoom, setCenter: vi.fn() };
            state.trackData = {
                lap_length: 941,
                center_line: makeLinearCenterLine(),
                turns: [
                    { name: 'Turn 1 (Esses)', start: 55, apex: [105, 136, 156, 178], end: 215 },
                    { name: 'Turn 9', start: 255, apex: [299], end: 365 }
                ]
            };
            state.allSessionsData = [{
                session_id: '10_40_practice',
                laps: [
                    { lap_num: 10, is_valid: true, lap_time: '49.600', turn_times: [11.43, 8.80] },
                    { lap_num: 6, is_valid: true, lap_time: '50.100', turn_times: [11.86, 8.95] }
                ]
            }];

            vi.stubGlobal('document', {
                getElementById: vi.fn(id => ({
                    'distance-slider': mockSlider,
                    'distance-display': mockDisplay,
                    'turn-selector': { value: '1', style: {} }
                }[id] || null)),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });
            vi.stubGlobal('window', {
                location: { pathname: '/telemetry/report/3ebe6137-bfa3-4290-b2cc-19395790037b', search: '' },
                history: { replaceState: vi.fn() },
                KART_CONFIG: { isReportMode: true }
            });
        });

        it('lets explicit pill dist, focusRange, laps, and plots overrule turn selection and preserves them across microtasks', async () => {
            vi.useFakeTimers();
            try {
                handleReportTriggerAction({
                    laps: '10_40_practice-10,10_40_practice-6',
                    turn: '1',
                    focusRange: '55,215',
                    dist: '120.0',
                    plots: 'speed,delta,pedals'
                });

                expect(state.playbackDistance).toBe(120);
                expect(state.currentTargetDist).toBe(120);
                expect(mockSlider.value).toBe(120);
                expect(mockDisplay.textContent).toBe('120m');
                expect(state.globalTelemetryXRange).toEqual([55, 215]);
                expect(setTrajectoryColorMode).not.toHaveBeenCalled();
                expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

                await Promise.resolve();
                expect(state.playbackDistance).toBe(120);
                expect(state.currentTargetDist).toBe(120);
                expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

                expect(fitBounds).toHaveBeenCalled();
                expect(fitBounds.mock.calls.at(-1)[0].getCenter().lat()).toBeLessThan(34.89);

                vi.advanceTimersByTime(350);
                expect(fitBounds.mock.calls.at(-1)[0].getCenter().lat()).toBeLessThan(34.89);
            } finally {
                vi.useRealTimers();
            }
        });

        it('uses xlim fallback when focusRange is omitted and cancels stale focusMapOnTurn timers', () => {
            vi.useFakeTimers();
            try {
                handleReportTriggerAction({ turn: '1', xlim: '55,130', dist: '63.1' });
                expect(state.globalTelemetryXRange).toEqual([55, 130]);
                expect(state.playbackDistance).toBe(63.1);
                vi.advanceTimersByTime(350);
                const centerLat = fitBounds.mock.calls.at(-1)[0].getCenter().lat();
                expect(centerLat).toBeCloseTo(34.87 + 90 * 0.0001, 4);
                expect(centerLat).toBeLessThan(34.885);

                focusMapOnTurn(1);
                focusMapOnRange(55, 215);
                const callsAtRange = fitBounds.mock.calls.length;
                vi.advanceTimersByTime(350);
                expect(fitBounds.mock.calls.slice(callsAtRange).length).toBeGreaterThan(0);
                fitBounds.mock.calls.slice(callsAtRange).forEach(([b]) => {
                    expect(b.getCenter().lat()).toBeLessThan(34.89);
                });

                focusMapOnTurn(1);
                centerMapOnCoords(51.0, -0.1, 17);
                fitBounds.mockClear();
                vi.advanceTimersByTime(350);
                expect(fitBounds).not.toHaveBeenCalled();
                expect(panTo).toHaveBeenCalledWith({ lat: 51.0, lng: -0.1 });
                expect(setZoom).toHaveBeenCalledWith(17);
            } finally {
                vi.useRealTimers();
            }
        });

        it('preserves explicit xlim and dist in resetReportView without async Turn 9 marker clobber', async () => {
            vi.useFakeTimers();
            try {
                window.KART_CONFIG.reportState = {
                    tab: 'map', rtab: 'report', sort: 'turn', turn: 1, xlim: [55, 215], dist: 120
                };
                resetReportView();
                expect(state.playbackDistance).toBe(120);
                expect(state.currentTargetDist).toBe(120);
                expect(state.globalTelemetryXRange).toEqual([55, 215]);
                expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

                await Promise.resolve();
                expect(state.playbackDistance).toBe(120);
                expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

                vi.advanceTimersByTime(350);
                expect(fitBounds).toHaveBeenCalled();
                expect(fitBounds.mock.calls.at(-1)[0].getCenter().lat()).toBeLessThan(34.89);
            } finally {
                vi.useRealTimers();
            }
        });
    });

    describe('telemetry_jump responsiveness, diffing, batching, and group consolidation', () => {
        let fitBounds;
        let assignMock;

        beforeEach(() => {
            vi.clearAllMocks();
            fitBounds = vi.fn();
            assignMock = vi.fn();

            state.activeTab = 'map';
            state.activeRightTab = 'cornering';
            state.sortMode = 'turn';
            state.sortModeMap = 'turn';
            state.currentTurnIdx = 1;
            state.currentTurnIdxMap = 1;
            state.trajectoryColorMode = 'delta_t';
            state.playbackDistance = 285;
            state.currentTargetDist = 285;
            state.globalTelemetryXRange = [275, 330];
            state.deltaPlotVisible = true;
            state.speedPlotVisible = true;
            state.activePlotChannels = new Set(['pedals']);
            state.groups = ['A', 'B', 'C', 'D'];
            state.groupSelectionsMap = { A: new Set(['10_40_practice-10']), B: new Set(['10_40_practice-6']), C: new Set(), D: new Set() };
            state.groupSelectionsStats = { A: new Set(['10_40_practice-10']), B: new Set(['10_40_practice-6']), C: new Set(), D: new Set() };
            state.groupVisibilityMap = { A: true, B: true, C: true, D: true };
            state.groupVisibilityStats = { A: true, B: true, C: true, D: true };
            state.groupEnabled = { A: true, B: true, C: true, D: true };
            state.map = { fitBounds, panTo: vi.fn(), setZoom: vi.fn(), setCenter: vi.fn() };
            state.trackData = {
                lap_length: 941,
                center_line: makeLinearCenterLine(),
                turns: [
                    { name: 'Turn 1', start: 55, apex: [105], end: 215 },
                    { name: 'Turn 2', start: 255, apex: [299], end: 365 }
                ]
            };
            state.allSessionsData = [{
                session_id: '10_40_practice',
                laps: [
                    { lap_num: 10, is_valid: true, lap_time: '49.600', turn_times: [11.43, 8.80] },
                    { lap_num: 6, is_valid: true, lap_time: '50.100', turn_times: [11.86, 8.95] }
                ]
            }];

            vi.stubGlobal('document', {
                getElementById: vi.fn().mockReturnValue(null),
                querySelector: vi.fn().mockReturnValue(null),
                querySelectorAll: vi.fn().mockReturnValue([])
            });
            vi.stubGlobal('window', {
                location: {
                    origin: 'https://brbrdb.brbrkitten.com',
                    pathname: '/telemetry/kartsim/iame_waterswift_restricted_cadet_uk/2026-11-25/Willow%20Springs%20Reverse',
                    search: '?companion=1&ws_port=38472',
                    assign: assignMock
                },
                history: { replaceState: vi.fn() }
            });
        });

        it('skips reload on same-pathname query updates, skips redundant work, and prefers focusRange over turn', () => {
            handleReportTriggerAction({
                type: 'telemetry_jump',
                sessionUrl: '/telemetry/kartsim/iame_waterswift_restricted_cadet_uk/2026-11-25/Willow%20Springs%20Reverse?session_id=10_40_practice&dist=290&xlim=275,330',
                tab: 'map', rtab: 'cornering',
                lapsA: ['10_40_practice-10'], lapsB: ['10_40_practice-6'],
                turn: 1, focusRange: [275, 330], dist: 290, plots: ['speed', 'delta', 'pedals']
            });
            expect(assignMock).not.toHaveBeenCalled();
            expect(state.currentTargetDist).toBe(290);
            expect(updateDistanceMarker).toHaveBeenCalledWith(290);
            expect(updateAllPolylineColors).not.toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).not.toHaveBeenCalled();
            expect(plotsSync.updateExpandablePlotsVisibility).not.toHaveBeenCalled();
            expect(statsPlots.renderStatsPlots).not.toHaveBeenCalled();

            vi.useFakeTimers();
            try {
                handleReportTriggerAction({
                    turn: 0,
                    lapsA: ['10_40_practice-10'],
                    lapsB: ['10_40_practice-6'],
                    focusRange: [260, 340],
                    dist: 299
                });
                vi.advanceTimersByTime(350);
                expect(fitBounds).toHaveBeenCalled();
                expect(fitBounds.mock.calls.at(-1)[0].getCenter().lat()).toBeGreaterThan(34.895);
                expect(plotsSync.applyTelemetryXRange).toHaveBeenCalledWith([260, 340]);
            } finally {
                vi.useRealTimers();
            }
        });

        it('consolidates multi-session auto-groups in-place via resetGroups without recreating empty Group B', () => {
            handleReportTriggerAction({
                type: 'telemetry_jump',
                tab: 'map',
                resetGroups: true,
                groups: [{ id: 'A', laps: ['10_40_practice-10', '10_40_practice-6'], visible: true }],
                statsGroups: [{ id: 'A', laps: ['10_40_practice-10'], visible: true }]
            });
            expect(assignMock).not.toHaveBeenCalled();
            expect(state.groups).toEqual(['A']);
            expect(state.groupSelectionsMap.B).toBeUndefined();
            expect(state.groupSelectionsMap.C).toBeUndefined();
            expect(state.groupSelectionsMap.D).toBeUndefined();
            expect(state.groupSelectionsMap.A.has('10_40_practice-10')).toBe(true);
            expect(state.groupSelectionsMap.A.has('10_40_practice-6')).toBe(true);
            expect(state.groupSelectionsStats.A.has('10_40_practice-10')).toBe(true);
            expect(updateAllPolylineColors).toHaveBeenCalled();
            expect(statsPlots.renderStatsPlots).not.toHaveBeenCalled();

            handleReportTriggerAction({
                type: 'telemetry_jump',
                tab: 'map',
                resetGroups: true,
                lapsA: ['10_40_practice-10'],
                lapsB: []
            });
            expect(state.groups).toEqual(['A']);
            expect(state.groupSelectionsMap.A.has('10_40_practice-10')).toBe(true);
            expect(state.groupSelectionsMap.B).toBeUndefined();
        });

        it('runs setVisiblePlots once after lap and range updates without redundant plot passes', () => {
            let seenLapsDuringSetVisible = null;
            let seenRangeDuringSetVisible = null;
            plotsSync.setVisiblePlots.mockImplementationOnce(() => {
                seenLapsDuringSetVisible = Array.from(state.groupSelectionsMap.A || []);
                seenRangeDuringSetVisible = state.globalTelemetryXRange ? [...state.globalTelemetryXRange] : null;
                state.activePlotChannels = new Set(['steering']);
            });

            handleReportTriggerAction({
                type: 'telemetry_jump',
                tab: 'map',
                lapsA: ['10_40_practice-6'],
                focusRange: [260, 340],
                plots: ['speed', 'delta', 'steering']
            });

            expect(plotsSync.setVisiblePlots).toHaveBeenCalledTimes(1);
            expect(plotsSync.setVisiblePlots).toHaveBeenCalledWith(['speed', 'delta', 'steering']);
            expect(seenLapsDuringSetVisible).toEqual(['10_40_practice-6']);
            expect(seenRangeDuringSetVisible).toEqual([260, 340]);
            expect(plotsSync.updateExpandablePlotsVisibility).not.toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).not.toHaveBeenCalled();
        });
    });
});
