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
import { showTab, toggleGroupVisibility, showStatsSubTab, resetProgressionLoaded, toggleSidePanel, collapseSidePanel, expandSidePanel, initSidePanelResizer, showRightPanelTab, initReportInteractions, resetReportView, selectLaps, handleReportTriggerAction, setTelemetryRange, focusMapOnRange, focusMapOnTurn, getDistanceRangeBounds, setSort, selectTurnAndSwitchToMap, getSessionColor, updateSessionSelectorColors, renderLapList, toggleSessionDropdown, selectSessionFromDropdown, SESSION_PALETTE, getSessionOrderIndex, compareLaps, getSortedLaps, selectLapsByCriteria, showSelectionMenu, addGroup, deleteGroup, toggleGroupEnabled, toggleMobileSidebar, centerMapOnCoords, seekToDistance, setPlotXLim, setGroupALaps } from './lap_selection.js';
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
    renderStatsPlots: vi.fn()
}));

vi.mock('./url_sync.js', () => ({
    debouncedUpdateURL: vi.fn()
}));

describe('lap_selection.js showTab UI changes', () => {
    let mockSidePanel;
    let mockExpandablePlots;
    let mockMapControlsBar;

    beforeEach(() => {
        mockSidePanel = { style: {} };
        mockExpandablePlots = { style: {} };
        mockMapControlsBar = { style: {} };

        vi.stubGlobal('document', {
            querySelectorAll: vi.fn().mockReturnValue([]),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'expandable-plots-block') return mockExpandablePlots;
                return null;
            }),
            querySelector: vi.fn().mockImplementation((selector) => {
                if (selector === '.map-side-panel') {
                    return mockSidePanel;
                }
                if (selector === '.map-controls-bar') {
                    return mockMapControlsBar;
                }
                return null;
            })
        });

        // Reset state selections
        state.groupASelection = new Set();
        state.groupBSelection = new Set();
        state.lapPolylines = {};
    });

    it('sets state.activeTab and hides sidebar panel, bottom plots, and slider when Stats tab is selected', () => {
        showTab('stats');
        expect(state.activeTab).toBe('stats');
        expect(mockSidePanel.style.display).toBe('none');
        expect(mockExpandablePlots.style.display).toBe('none');
        expect(mockMapControlsBar.style.display).toBe('none');
    });

    it('sets state.activeTab and shows sidebar panel, bottom plots, and slider when Map tab is selected', () => {
        showTab('map');
        expect(state.activeTab).toBe('map');
        expect(mockSidePanel.style.display).toBe('flex');
        expect(mockExpandablePlots.style.display).toBe('flex');
        expect(mockMapControlsBar.style.display).toBe('flex');
    });

    it('does not update map polylines visibility when toggling group visibility in stats tab', () => {
        const setMapSpy = vi.fn();
        state.lapPolylines = { 'lap-1': [{ setMap: setMapSpy }] };
        state.activeTab = 'stats';

        toggleGroupVisibility('B');

        expect(setMapSpy).not.toHaveBeenCalled();
    });

    it('updates map polylines visibility when toggling group visibility in map tab', () => {
        const setMapSpy = vi.fn();
        state.lapPolylines = { 'lap-1': [{ setMap: setMapSpy }] };
        state.activeTab = 'map';

        toggleGroupVisibility('B');

        expect(setMapSpy).toHaveBeenCalled();
        expect(plotsSync.updateTelemetryPlots).toHaveBeenCalled();
    });
});

describe('showStatsSubTab', () => {
    let mockOverviewBtn;
    let mockProgressionBtn;
    let mockOverviewPane;
    let mockProgressionPane;
    let mockContainer;

    beforeEach(() => {
        resetProgressionLoaded();
        mockOverviewBtn = { classList: { toggle: vi.fn() } };
        mockProgressionBtn = { classList: { toggle: vi.fn() } };
        mockOverviewPane = { classList: { toggle: vi.fn() }, style: {} };
        mockProgressionPane = {
            classList: { toggle: vi.fn() },
            style: {},
            dataset: { league: 'kartsim', class: 'iame', track: 'Dunkeswell', date: '2026-07-29' }
        };
        mockContainer = { innerHTML: '', appendChild: vi.fn() };

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'stats-tab-btn-overview') return mockOverviewBtn;
                if (id === 'stats-tab-btn-progression') return mockProgressionBtn;
                if (id === 'stats-subtab-overview') return mockOverviewPane;
                if (id === 'stats-subtab-progression') return mockProgressionPane;
                if (id === 'stats-progression-container') return mockContainer;
                return null;
            }),
            createElement: vi.fn().mockImplementation(() => ({
                className: '',
                innerHTML: '',
                querySelector: vi.fn().mockReturnValue(null)
            }))
        });

        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
            json: () => Promise.resolve({
                plots: [
                    { condition: 'Dry', title: 'Dry Conditions', plot_url: '/track_plot/kartsim/iame/Dunkeswell/Dry.png' }
                ]
            })
        }));
    });

    it('activates overview subtab and hides progression pane', () => {
        showStatsSubTab('overview');
        expect(mockOverviewBtn.classList.toggle).toHaveBeenCalledWith('active', true);
        expect(mockProgressionBtn.classList.toggle).toHaveBeenCalledWith('active', false);
        expect(mockOverviewPane.style.display).toBe('block');
        expect(mockProgressionPane.style.display).toBe('none');
    });

    it('activates progression subtab and fetches progression plots', () => {
        showStatsSubTab('progression');
        expect(mockProgressionBtn.classList.toggle).toHaveBeenCalledWith('active', true);
        expect(mockProgressionPane.style.display).toBe('block');
        expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/track_progression'));
    });
});

describe('selectTurnAndSwitchToMap', () => {
    it('sets turn index, selects fastest lap in that turn for Group A, and switches to map tab', async () => {
        const { selectTurnAndSwitchToMap } = await import('./lap_selection.js');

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

        state.allSessionsData = [
            {
                session_id: 'sess1',
                laps: [
                    { lap_num: 1, is_valid: true, turn_times: [5.2, 8.4] },
                    { lap_num: 2, is_valid: true, turn_times: [4.8, 8.9] },
                    { lap_num: 3, is_valid: false, turn_times: [3.0, 7.0] } // invalid lap ignored
                ]
            }
        ];

        const mockTurnSelector = { value: '0', style: {} };
        const mockSidePanel = { style: {} };
        const mockExpandablePlots = { style: {} };
        const mockMapControlsBar = { style: {} };
        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };

        const mockFitBounds = vi.fn();
        const mockPanTo = vi.fn();
        state.map = {
            getZoom: () => 16,
            fitBounds: mockFitBounds,
            panTo: mockPanTo
        };
        state.defaultMapZoom = 15;

        vi.stubGlobal('document', {
            querySelectorAll: vi.fn().mockReturnValue([]),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'turn-selector') return mockTurnSelector;
                if (id === 'expandable-plots-block') return mockExpandablePlots;
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            }),
            querySelector: vi.fn().mockImplementation((selector) => {
                if (selector === '.map-side-panel') return mockSidePanel;
                if (selector === '.map-controls-bar') return mockMapControlsBar;
                return null;
            })
        });

        selectTurnAndSwitchToMap(0);

        expect(state.currentTurnIdx).toBe(0);
        expect(mockTurnSelector.value).toBe(0);
        expect(state.sortMode).toBe('turn');
        expect(state.activeTab).toBe('map');
        expect(state.groupASelection.has('sess1-2')).toBe(true); // Fastest lap
        expect(state.groupASelection.has('sess1-1')).toBe(true); // Median lap
        expect(state.groupASelection.size).toBe(2);
        expect(state.deltaPlotVisible).toBe(true);
        expect(setTrajectoryColorMode).toHaveBeenCalledWith('delta_t');
        expect(state.playbackDistance).toBe(50);
        expect(state.currentTargetDist).toBe(50);
        expect(mockSlider.value).toBe(50);
        expect(mockDisplay.textContent).toBe('50m');
        expect(mockFitBounds).toHaveBeenCalled();
    });

    it('preserves stats group selections when switching from stats tab via selectTurnAndSwitchToMap', async () => {
        const { selectTurnAndSwitchToMap } = await import('./lap_selection.js');

        state.activeTab = 'stats';
        state.groupSelectionsStats = { A: new Set(['sess1-original-stats']) };
        state.groupSelectionsMap = { A: new Set(['old-map-lap']) };

        selectTurnAndSwitchToMap(0);

        expect(state.activeTab).toBe('map');
        // Group A on map has the turn laps
        expect(state.groupSelectionsMap.A.has('sess1-2')).toBe(true);
        expect(state.groupSelectionsMap.A.has('sess1-1')).toBe(true);
        // Stats selection is untouched
        expect(state.groupSelectionsStats.A.has('sess1-original-stats')).toBe(true);
        expect(state.groupSelectionsStats.A.has('sess1-2')).toBe(false);
    });

    it('preserves subtab-specific sortMode and currentTurnIdx when switching between map and stats tabs', async () => {
        const { selectTurnAndSwitchToMap, showTab } = await import('./lap_selection.js');

        state.activeTab = 'stats';
        state.sortModeStats = 'time';
        state.sortModeMap = 'time';

        selectTurnAndSwitchToMap(0);

        expect(state.activeTab).toBe('map');
        expect(state.sortMode).toBe('turn');
        expect(state.currentTurnIdx).toBe(0);
        expect(state.sortModeMap).toBe('turn');
        expect(state.sortModeStats).toBe('time');

        // Return to stats tab
        showTab('stats');
        expect(state.activeTab).toBe('stats');
        expect(state.sortMode).toBe('time');

        // Return to map tab
        showTab('map');
        expect(state.activeTab).toBe('map');
        expect(state.sortMode).toBe('turn');
        expect(state.currentTurnIdx).toBe(0);
    });

    it('updates currentTurnIdx when user changes turn selector dropdown', () => {
        const mockTurnSelector = { value: '1', style: {} };
        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };

        vi.stubGlobal('document', {
            querySelectorAll: vi.fn().mockReturnValue([]),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'turn-selector') return mockTurnSelector;
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            }),
            querySelector: vi.fn().mockReturnValue(null)
        });

        // Simulate page having ?turn=0 in URL search
        vi.stubGlobal('window', {
            location: { search: '?turn=0', pathname: '/telemetry/test' },
            history: { replaceState: vi.fn() }
        });

        state.trackData = {
            lap_length: 500,
            turns: [
                { start: 50, end: 150 },
                { start: 200, end: 300 }
            ]
        };

        // User changed select dropdown to Turn 2 (index 1)
        mockTurnSelector.value = '1';
        setSort('turn');

        expect(state.sortMode).toBe('turn');
        expect(state.currentTurnIdx).toBe(1);
        expect(mockTurnSelector.value).toBe('1');
        expect(state.globalTelemetryXRange).toEqual([180, 500]);
        expect(state.playbackDistance).toBe(200);
    });
});

describe('lap_selection.js side panel collapse and resize', () => {
    let mockSidePanel;
    let mockTabMap;
    let mockToggleBtn;
    let mockResizer;

    beforeEach(() => {
        const classListSet = new Set();
        mockSidePanel = {
            style: { width: '380px' },
            classList: {
                add: (c) => classListSet.add(c),
                remove: (c) => classListSet.delete(c),
                contains: (c) => classListSet.has(c)
            },
            offsetWidth: 380,
            getBoundingClientRect: () => ({ width: 380 })
        };
        const tabMapClasses = new Set();
        mockTabMap = {
            classList: {
                add: (c) => tabMapClasses.add(c),
                remove: (c) => tabMapClasses.delete(c),
                contains: (c) => tabMapClasses.has(c)
            }
        };
        mockToggleBtn = {
            setAttribute: vi.fn(),
            addEventListener: vi.fn()
        };
        mockResizer = {
            classList: {
                add: vi.fn(),
                remove: vi.fn()
            },
            addEventListener: vi.fn()
        };

        vi.stubGlobal('document', {
            querySelectorAll: vi.fn().mockReturnValue([]),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'tab-map') return mockTabMap;
                if (id === 'side-panel-toggle-btn') return mockToggleBtn;
                if (id === 'side-panel-resizer') return mockResizer;
                return null;
            }),
            querySelector: vi.fn().mockImplementation((selector) => {
                if (selector === '.map-side-panel') return mockSidePanel;
                return null;
            }),
            body: { style: {} },
            addEventListener: vi.fn()
        });

        vi.stubGlobal('localStorage', {
            getItem: vi.fn(),
            setItem: vi.fn()
        });

        state.sidePanelCollapsed = false;
        state.sidePanelWidth = 380;
    });

    it('collapses side panel and updates button title and classList', () => {
        collapseSidePanel(false);
        expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
        expect(mockTabMap.classList.contains('side-panel-collapsed')).toBe(true);
        expect(state.sidePanelCollapsed).toBe(true);
        expect(mockToggleBtn.setAttribute).toHaveBeenCalledWith('title', 'Expand panel');
        expect(localStorage.setItem).toHaveBeenCalledWith('kartsim_side_panel_collapsed', '1');
    });

    it('expands side panel and restores state and button title', () => {
        collapseSidePanel(false);
        expandSidePanel(false);
        expect(mockSidePanel.classList.contains('collapsed')).toBe(false);
        expect(mockTabMap.classList.contains('side-panel-collapsed')).toBe(false);
        expect(state.sidePanelCollapsed).toBe(false);
        expect(mockToggleBtn.setAttribute).toHaveBeenCalledWith('title', 'Collapse panel');
        expect(localStorage.setItem).toHaveBeenCalledWith('kartsim_side_panel_collapsed', '0');
    });

    it('toggles side panel between expanded and collapsed', () => {
        toggleSidePanel();
        expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
        toggleSidePanel();
        expect(mockSidePanel.classList.contains('collapsed')).toBe(false);
    });

    it('initSidePanelResizer restores saved width and collapsed state', () => {
        localStorage.getItem.mockImplementation((key) => {
            if (key === 'kartsim_side_panel_width') return '450';
            if (key === 'kartsim_side_panel_collapsed') return '1';
            return null;
        });

        initSidePanelResizer();
        expect(mockSidePanel.style.width).toBe('450px');
        expect(state.sidePanelWidth).toBe(450);
        expect(mockSidePanel.classList.contains('collapsed')).toBe(true);
    });

    it('toggles mobile sidebar open and closed correctly', () => {
        const classSet = new Set();
        const mockBody = {
            classList: {
                add: (cls) => classSet.add(cls),
                remove: (cls) => classSet.delete(cls),
                contains: (cls) => classSet.has(cls)
            }
        };
        vi.stubGlobal('document', { body: mockBody });

        toggleMobileSidebar(true);
        expect(classSet.has('mobile-sidebar-open')).toBe(true);

        toggleMobileSidebar(false);
        expect(classSet.has('mobile-sidebar-open')).toBe(false);

        // Toggle without explicit boolean
        toggleMobileSidebar();
        expect(classSet.has('mobile-sidebar-open')).toBe(true);

        toggleMobileSidebar();
        expect(classSet.has('mobile-sidebar-open')).toBe(false);
    });
});

describe('lap_selection.js showRightPanelTab and Report Mode', () => {
    let mockBtnReport, mockBtnCornering;
    let mockPaneReport, mockPaneCornering;

    beforeEach(() => {
        mockBtnReport = { classList: { add: vi.fn(), remove: vi.fn() } };
        mockBtnCornering = { classList: { add: vi.fn(), remove: vi.fn() } };
        mockPaneReport = { classList: { add: vi.fn(), remove: vi.fn() }, style: {} };
        mockPaneCornering = { classList: { add: vi.fn(), remove: vi.fn() }, style: {} };

        vi.stubGlobal('document', {
            querySelectorAll: vi.fn().mockImplementation((selector) => {
                if (selector === '.right-panel-tab') return [mockBtnReport, mockBtnCornering];
                if (selector === '.right-panel-tab-pane') return [mockPaneReport, mockPaneCornering];
                return [];
            }),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'right-tab-btn-report') return mockBtnReport;
                if (id === 'right-tab-btn-cornering') return mockBtnCornering;
                if (id === 'report-chart-container') return mockPaneReport;
                if (id === 'cornering-chart-container') return mockPaneCornering;
                return null;
            })
        });
    });

    it('activates report tab and shows report pane when showRightPanelTab("report") is called', () => {
        showRightPanelTab('report');
        expect(state.activeRightTab).toBe('report');
        expect(mockBtnReport.classList.add).toHaveBeenCalledWith('active');
        expect(mockPaneReport.classList.add).toHaveBeenCalledWith('active');
        expect(mockPaneReport.style.display).toBe('flex');
    });

    it('handles interactive report triggers in initReportInteractions', () => {
        let clickListener = null;
        const mockReportContainer = {
            addEventListener: vi.fn().mockImplementation((event, listener) => {
                if (event === 'click') clickListener = listener;
            })
        };

        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'report-chart-container') return mockReportContainer;
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            })
        });

        initReportInteractions();
        expect(mockReportContainer.addEventListener).toHaveBeenCalledWith('click', expect.any(Function));

        // Simulate click on a jump button with data-dist and data-xlim
        const mockTarget = {
            closest: vi.fn().mockReturnValue({
                dataset: {
                    dist: '725.5',
                    xlim: '700,800'
                }
            })
        };

        clickListener({ target: mockTarget });
        expect(state.playbackDistance).toBe(725.5);
        expect(mockSlider.value).toBe(725.5);
        expect(mockDisplay.textContent).toBe('726m');
        expect(state.globalTelemetryXRange).toEqual([700, 800]);
    });

    it('handles postMessage events from the report iframe', () => {
        let messageListener = null;
        vi.stubGlobal('window', {
            addEventListener: vi.fn().mockImplementation((event, listener) => {
                if (event === 'message') messageListener = listener;
            })
        });

        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            })
        });

        initReportInteractions();
        expect(window.addEventListener).toHaveBeenCalledWith('message', expect.any(Function));

        messageListener({
            data: {
                type: 'telemetry_jump',
                dist: '316.5',
                xlim: '290,380'
            }
        });

        expect(state.playbackDistance).toBe(316.5);
        expect(mockSlider.value).toBe(316.5);
        expect(mockDisplay.textContent).toBe('317m');
        expect(state.globalTelemetryXRange).toEqual([290, 380]);

        // Also test uppercase TELEMETRY_JUMP
        messageListener({
            data: {
                type: 'TELEMETRY_JUMP',
                dist: 450.0,
                xlim: [400, 500]
            }
        });
        expect(state.playbackDistance).toBe(450.0);
        expect(mockSlider.value).toBe(450.0);
        expect(mockDisplay.textContent).toBe('450m');
        expect(state.globalTelemetryXRange).toEqual([400, 500]);
    });

    it('resets report state when resetReportView is called', () => {
        const replaceState = vi.fn();
        vi.stubGlobal('window', {
            location: { pathname: '/telemetry/report/sample' },
            history: { replaceState },
            KART_CONFIG: {
                reportState: {
                    tab: 'map',
                    rtab: 'report',
                    sort: 'turn',
                    turn: 2,
                    lapsA: ['lap-6'],
                    lapsB: ['lap-5'],
                    xlim: [280, 420],
                    dist: 340,
                    delta: true,
                    speed: true,
                    sidePanelWidth: 420
                }
            }
        });

        const mockSidePanel = { style: {} };
        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'map-side-panel') return mockSidePanel;
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            }),
            querySelectorAll: vi.fn().mockReturnValue([]),
            querySelector: vi.fn().mockReturnValue(null)
        });

        state.allSessionsData = [
            {
                session_id: 'sess',
                laps: [
                    { lap_num: 6, is_valid: true, lap_time: '1:00.000' },
                    { lap_num: 5, is_valid: true, lap_time: '1:00.500' }
                ]
            }
        ];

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

    it('handles togglePlot trigger action', () => {
        handleReportTriggerAction({ togglePlot: 'steering' });
        expect(plotsSync.togglePlot).toHaveBeenCalledWith('steering');
    });

    it('handles plots / setVisiblePlots trigger action', () => {
        handleReportTriggerAction({ plots: 'speed,steering,gforce' });
        expect(plotsSync.setVisiblePlots).toHaveBeenCalledWith('speed,steering,gforce');

        handleReportTriggerAction({ plot: 'delta,pedals' });
        expect(plotsSync.setVisiblePlots).toHaveBeenCalledWith('delta,pedals');
    });

    it('handles selectLaps trigger action with group A and group B', () => {
        state.allSessionsData = [
            {
                session_id: '18_09_practice',
                laps: [
                    { lap_num: 6, is_valid: true },
                    { lap_num: 5, is_valid: true }
                ]
            }
        ];

        selectLaps(['18_09_practice-6'], ['18_09_practice-5']);
        expect(state.groupASelection.has('18_09_practice-6')).toBe(true);
        expect(state.groupBSelection.has('18_09_practice-5')).toBe(true);

        handleReportTriggerAction({ laps: '18_09_practice-6' });
        expect(state.groupASelection.has('18_09_practice-6')).toBe(true);
        expect(state.groupBSelection.size).toBe(0);
    });

    it('handles collapseSidePanel and sidePanel trigger actions in handleReportTriggerAction', () => {
        const mockSidePanel = { style: { width: '380px' }, classList: { add: vi.fn(), remove: vi.fn(), contains: vi.fn() } };
        const mockTabMap = { classList: { add: vi.fn(), remove: vi.fn() } };
        const mockToggleBtn = { setAttribute: vi.fn() };

        vi.stubGlobal('document', {
            querySelector: vi.fn().mockImplementation((sel) => {
                if (sel === '.map-side-panel') return mockSidePanel;
                return null;
            }),
            querySelectorAll: vi.fn().mockReturnValue([]),
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'tab-map') return mockTabMap;
                if (id === 'side-panel-toggle-btn') return mockToggleBtn;
                return null;
            })
        });

        handleReportTriggerAction({ collapseSidePanel: true });
        expect(mockSidePanel.classList.add).toHaveBeenCalledWith('collapsed');
        expect(mockTabMap.classList.add).toHaveBeenCalledWith('side-panel-collapsed');
        expect(state.sidePanelCollapsed).toBe(true);

        handleReportTriggerAction({ sidePanel: 'expanded' });
        expect(mockSidePanel.classList.remove).toHaveBeenCalledWith('collapsed');
        expect(mockTabMap.classList.remove).toHaveBeenCalledWith('side-panel-collapsed');
        expect(state.sidePanelCollapsed).toBe(false);

        handleReportTriggerAction({ sidePanel: 'collapsed' });
        expect(mockSidePanel.classList.add).toHaveBeenCalledWith('collapsed');
        expect(state.sidePanelCollapsed).toBe(true);
    });

    it('handles centerMapOnCoords and coordinate triggers in handleReportTriggerAction', () => {
        const mockPanTo = vi.fn();
        const mockSetZoom = vi.fn();
        state.map = {
            panTo: mockPanTo,
            setZoom: mockSetZoom
        };

        centerMapOnCoords(51.189, 0.941, 17);
        expect(mockPanTo).toHaveBeenCalledWith({ lat: 51.189, lng: 0.941 });
        expect(mockSetZoom).toHaveBeenCalledWith(17);

        handleReportTriggerAction({ lat: 52.0, lng: -1.0, zoom: 16 });
        expect(mockPanTo).toHaveBeenCalledWith({ lat: 52.0, lng: -1.0 });
        expect(mockSetZoom).toHaveBeenCalledWith(16);

        handleReportTriggerAction({ centerMap: { lat: 53.0, lng: -2.0, zoom: 15 } });
        expect(mockPanTo).toHaveBeenCalledWith({ lat: 53.0, lng: -2.0 });
        expect(mockSetZoom).toHaveBeenCalledWith(15);
    });

    it('helper functions seekToDistance, setPlotXLim, setGroupALaps call underlying actions', () => {
        const mockSlider = { value: 0 };
        const mockDisplay = { textContent: '' };
        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                return null;
            }),
            querySelectorAll: vi.fn().mockReturnValue([]),
            querySelector: vi.fn().mockReturnValue(null)
        });

        seekToDistance(250.5);
        expect(state.playbackDistance).toBe(250.5);
        expect(mockSlider.value).toBe(250.5);

        setPlotXLim(100, 300);
        expect(state.globalTelemetryXRange).toEqual([100, 300]);

        setPlotXLim([200, 400]);
        expect(state.globalTelemetryXRange).toEqual([200, 400]);

        state.allSessionsData = [];
        setGroupALaps(['lap-1', 'lap-2']);
        expect(state.groupSelections.A.has('lap-1')).toBe(true);
        expect(state.groupSelections.A.has('lap-2')).toBe(true);
    });

    it('sets visible range in the bottom plot with setTelemetryRange and triggers', () => {
        setTelemetryRange(250, 400);
        expect(state.globalTelemetryXRange).toEqual([250, 400]);

        setTelemetryRange([300, 450]);
        expect(state.globalTelemetryXRange).toEqual([300, 450]);

        handleReportTriggerAction({ range: '280,390' });
        expect(state.globalTelemetryXRange).toEqual([280, 390]);
    });

    it('computes distance range bounds and focuses map over track range in meters', () => {
        state.trackData = {
            lap_length: 1000,
            center_line: [
                { dist: 0, lat: 51.0, lng: -0.1 },
                { dist: 100, lat: 51.001, lng: -0.099 },
                { dist: 200, lat: 51.002, lng: -0.098 },
                { dist: 300, lat: 51.003, lng: -0.097 }
            ]
        };

        const bounds = getDistanceRangeBounds(100, 200);
        expect(bounds).not.toBeNull();
        expect(bounds.getCenter().lat()).toBeCloseTo(51.0015, 3);

        const fitBounds = vi.fn();
        state.map = { fitBounds };

        focusMapOnRange(100, 200);
        expect(fitBounds).toHaveBeenCalled();

        handleReportTriggerAction({ mapRange: '100,200' });
        expect(fitBounds).toHaveBeenCalledTimes(2);

        handleReportTriggerAction({ focusRange: '150,250' });
        expect(state.globalTelemetryXRange).toEqual([150, 250]);
        expect(fitBounds).toHaveBeenCalledTimes(3);
    });

    describe('Session colors and Lap N styling', () => {
        it('assigns colors from SESSION_PALETTE to sessions and handles "all"', () => {
            expect(getSessionColor('all')).toBe('#94a3b8');
            state.allSessionsData = [
                { session_id: 'sess_1', session_name: 'Practice' },
                { session_id: 'sess_2', session_name: 'Qualifying' }
            ];
            state.sessionColors = {};
            expect(getSessionColor('sess_1')).toBe(SESSION_PALETTE[0]);
            expect(getSessionColor('sess_2')).toBe(SESSION_PALETTE[1]);
        });

        it('updates session selector options and select background color', () => {
            const mockOptions = [
                { value: 'all', style: {} },
                { value: 'sess_1', style: {}, dataset: {} },
                { value: 'sess_2', style: {}, dataset: {} }
            ];
            const mockSelector = {
                id: 'session-selector',
                value: 'sess_1',
                options: mockOptions,
                style: {}
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => id === 'session-selector' ? mockSelector : null)
            });

            updateSessionSelectorColors();

            expect(mockOptions[0].style.backgroundColor).toBe('#0f172a');
            expect(mockOptions[1].style.backgroundColor).toBe('#0f172a');
            expect(mockOptions[1].style.color).toBe(SESSION_PALETTE[0]);
            expect(mockOptions[2].style.backgroundColor).toBe('#0f172a');
            expect(mockOptions[2].style.color).toBe(SESSION_PALETTE[1]);
            expect(mockSelector.style.backgroundColor).toBe('#0f172a');
            expect(mockSelector.style.color).toBe(SESSION_PALETTE[0]);
        });

        it('renders Lap N label with the session color in renderLapList', () => {
            const container = {
                id: 'lap-list',
                innerHTML: '',
                appendChild: vi.fn(el => {
                    container.innerHTML += el.innerHTML;
                })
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
                getElementById: vi.fn(id => {
                    if (id === 'lap-list') return container;
                    if (id === 'session-selector') return mockSelector;
                    return null;
                }),
                createElement: vi.fn(() => ({
                    className: '',
                    innerHTML: '',
                    querySelectorAll: vi.fn(() => [])
                }))
            });

            state.allSessionsData = [
                {
                    session_id: 'sess_1',
                    session_name: 'Practice',
                    laps: [{ lap_num: 1, lap_time: '50.123', is_valid: true }]
                },
                {
                    session_id: 'sess_2',
                    session_name: 'Qualifying',
                    laps: [{ lap_num: 2, lap_time: '49.876', is_valid: true }]
                }
            ];
            state.groupASelection = new Set();
            state.groupBSelection = new Set();
            state.sortMode = 'time';

            renderLapList();

            expect(container.innerHTML).toContain(`style="color: ${SESSION_PALETTE[0]}; font-weight: 600;">Lap 1</span>`);
            expect(container.innerHTML).toContain(`style="color: ${SESSION_PALETTE[1]}; font-weight: 600;">Lap 2</span>`);
        });

        it('toggles session-dropdown open class', () => {
            const classList = new Set();
            const mockDropdown = {
                id: 'session-dropdown',
                classList: {
                    toggle: vi.fn((cls) => {
                        if (classList.has(cls)) classList.delete(cls);
                        else classList.add(cls);
                    }),
                    contains: (cls) => classList.has(cls)
                }
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => id === 'session-dropdown' ? mockDropdown : null)
            });

            const stopPropagation = vi.fn();
            toggleSessionDropdown({ stopPropagation });

            expect(stopPropagation).toHaveBeenCalled();
            expect(mockDropdown.classList.toggle).toHaveBeenCalledWith('open');
        });

        it('selects session from custom dropdown and updates selector', () => {
            const mockDropdown = {
                id: 'session-dropdown',
                classList: {
                    remove: vi.fn()
                }
            };
            const mockSelector = {
                id: 'session-selector',
                value: 'all',
                options: [
                    { value: 'all', style: {} },
                    { value: 'sess_1', style: {}, dataset: {} }
                ],
                style: {}
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => {
                    if (id === 'session-dropdown') return mockDropdown;
                    if (id === 'session-selector') return mockSelector;
                    return null;
                })
            });

            selectSessionFromDropdown('sess_1');

            expect(mockDropdown.classList.remove).toHaveBeenCalledWith('open');
            expect(mockSelector.value).toBe('sess_1');
            expect(state.selectedSessionId).toBe('sess_1');
        });

        it('updates session-dropdown button, label, and items in updateSessionSelectorColors', () => {
            const mockBtn = { style: {} };
            const mockLabel = { textContent: '' };
            const mockItemAll = {
                getAttribute: vi.fn(() => 'all'),
                classList: { add: vi.fn(), remove: vi.fn() },
                style: {}
            };
            const mockItemSess1 = {
                getAttribute: vi.fn(() => 'sess_1'),
                classList: { add: vi.fn(), remove: vi.fn() },
                style: {},
                dataset: { color: '#3b82f6' }
            };
            const mockMenu = {
                querySelectorAll: vi.fn(() => [mockItemAll, mockItemSess1])
            };
            const mockSelector = {
                id: 'session-selector',
                value: 'sess_1',
                options: [
                    { value: 'all', textContent: 'All Sessions', style: {} },
                    { value: 'sess_1', textContent: 'Practice 1', style: {}, dataset: { color: '#3b82f6' } }
                ],
                style: {}
            };

            vi.stubGlobal('document', {
                getElementById: vi.fn(id => {
                    if (id === 'session-selector') return mockSelector;
                    if (id === 'session-dropdown-btn') return mockBtn;
                    if (id === 'session-dropdown-current-label') return mockLabel;
                    if (id === 'session-dropdown-menu') return mockMenu;
                    return null;
                })
            });

            updateSessionSelectorColors();

            expect(mockBtn.style.backgroundColor).toBe('#0f172a');
            expect(mockBtn.style.color).toBe('#3b82f6');
            expect(mockLabel.textContent).toBe('Practice 1');
            expect(mockItemSess1.classList.add).toHaveBeenCalledWith('active');
            expect(mockItemAll.classList.remove).toHaveBeenCalledWith('active');
            expect(mockItemSess1.style.backgroundColor).toBe('#1e293b');
            expect(mockItemSess1.style.color).toBe('#3b82f6');
            expect(mockItemAll.style.backgroundColor).toBe('#0f172a');
            expect(mockItemAll.style.color).toBe('var(--text-primary, #f8fafc)');
        });
    });

    describe('lap sorting by session and time', () => {
        beforeEach(() => {
            state.allSessionsData = [
                {
                    session_id: 'sess_practice',
                    session_name: 'Practice',
                    laps: [
                        { lap_num: 2, lap_time: '52.000', is_valid: true },
                        { lap_num: 1, lap_time: '55.000', is_valid: true }
                    ]
                },
                {
                    session_id: 'sess_race',
                    session_name: 'Race',
                    laps: [
                        { lap_num: 1, lap_time: '50.000', is_valid: true },
                        { lap_num: 2, lap_time: '51.000', is_valid: true }
                    ]
                }
            ];
            vi.stubGlobal('document', {
                getElementById: vi.fn(() => null),
                querySelectorAll: vi.fn(() => [])
            });
        });

        it('resolves session order index from selector options or state.allSessionsData', () => {
            expect(getSessionOrderIndex('sess_practice')).toBe(0);
            expect(getSessionOrderIndex('sess_race')).toBe(1);
            expect(getSessionOrderIndex('unknown')).toBe(999999);

            const mockSelector = {
                options: [
                    { value: 'all' },
                    { value: 'sess_race' },
                    { value: 'sess_practice' }
                ]
            };
            vi.stubGlobal('document', {
                getElementById: vi.fn(id => id === 'session-selector' ? mockSelector : null)
            });

            // With custom selector order, sess_race is 0, sess_practice is 1
            expect(getSessionOrderIndex('sess_race')).toBe(0);
            expect(getSessionOrderIndex('sess_practice')).toBe(1);
        });

        it('splits laps by session when sorting by lap number (num mode)', () => {
            state.sortMode = 'num';
            const sorted = getSortedLaps();

            expect(sorted.map(l => l.lapId)).toEqual([
                'sess_practice-1',
                'sess_practice-2',
                'sess_race-1',
                'sess_race-2'
            ]);
        });

        it('compares laps across all sessions when sorting by time', () => {
            state.sortMode = 'time';
            const sorted = getSortedLaps();

            expect(sorted.map(l => l.lapId)).toEqual([
                'sess_race-1',     // 50.000
                'sess_race-2',     // 51.000
                'sess_practice-2', // 52.000
                'sess_practice-1'  // 55.000
            ]);
        });
    });

    describe('selectLapsByCriteria and showSelectionMenu', () => {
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
            state.groupASelection = new Set();
            state.groupBSelection = new Set();
            state.sortMode = 'time';
            state.lapPolylines = {
                'sess_practice-1': [],
                'sess_practice-2': [],
                'sess_practice-3': [],
                'sess_race-1': [],
                'sess_race-2': [],
                'sess_race-3': []
            };
            state.lapDataLookup = {};
            state.allSessionsData.forEach(s => {
                s.laps.forEach(l => {
                    const id = `${s.session_id}-${l.lap_num}`;
                    state.lapDataLookup[id] = { ...l, sessionId: s.session_id, lapId: id };
                });
            });
        });

        it('selects top laps across all sessions when targetSessionId is null', () => {
            selectLapsByCriteria('A', 'count', 3, null);
            // Fastest overall: sess_race-1 (50.0), sess_race-2 (51.0), sess_practice-2 (52.0)
            expect(Array.from(state.groupASelection)).toEqual([
                'sess_race-1',
                'sess_race-2',
                'sess_practice-2'
            ]);
        });

        it('selects fast laps from one session as group A and from another session as group B', () => {
            // Select top 2 of sess_practice for Group A
            selectLapsByCriteria('A', 'count', 2, 'sess_practice');
            // Fastest in practice: sess_practice-2 (52.0), sess_practice-3 (53.0)
            expect(Array.from(state.groupASelection)).toEqual([
                'sess_practice-2',
                'sess_practice-3'
            ]);

            // Select top 2 of sess_race for Group B
            selectLapsByCriteria('B', 'count', 2, 'sess_race');
            // Fastest in race: sess_race-1 (50.0), sess_race-2 (51.0)
            expect(Array.from(state.groupBSelection)).toEqual([
                'sess_race-1',
                'sess_race-2'
            ]);

            // Ensure group A was untouched when group B was selected
            expect(Array.from(state.groupASelection)).toEqual([
                'sess_practice-2',
                'sess_practice-3'
            ]);
        });

        it('supports additive selection with additive=true', () => {
            selectLapsByCriteria('A', 'count', 1, 'sess_practice');
            expect(Array.from(state.groupASelection)).toEqual(['sess_practice-2']);

            // Add top 1 from race
            selectLapsByCriteria('A', 'count', 1, 'sess_race', true);
            expect(Array.from(state.groupASelection).sort()).toEqual([
                'sess_practice-2',
                'sess_race-1'
            ].sort());
        });

        it('clears only targeted session laps when type=clear with targetSessionId', () => {
            state.groupASelection = new Set(['sess_practice-1', 'sess_practice-2', 'sess_race-1']);
            selectLapsByCriteria('A', 'clear', 0, 'sess_practice');

            // Only sess_race-1 remains
            expect(Array.from(state.groupASelection)).toEqual(['sess_race-1']);
        });

        it('does not update map polylines or expandable plots when selectLapsByCriteria is called in stats tab', () => {
            const setMapSpy = vi.fn();
            state.lapPolylines = {
                'sess_race-1': [{ setMap: setMapSpy }]
            };
            state.activeTab = 'stats';
            plotsSync.updateTelemetryPlots.mockClear();
            plotsSync.renderExpandablePlots.mockClear();

            selectLapsByCriteria('A', 'count', 1, 'sess_race');

            expect(setMapSpy).not.toHaveBeenCalled();
            expect(plotsSync.updateTelemetryPlots).not.toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).not.toHaveBeenCalled();
        });

        it('updates map polylines and expandable plots when selectLapsByCriteria is called in map tab', () => {
            const setMapSpy = vi.fn();
            state.lapPolylines = {
                'sess_race-1': [{ setMap: setMapSpy }]
            };
            state.activeTab = 'map';
            plotsSync.updateTelemetryPlots.mockClear();
            plotsSync.renderExpandablePlots.mockClear();

            selectLapsByCriteria('A', 'count', 1, 'sess_race');

            expect(setMapSpy).toHaveBeenCalled();
            expect(plotsSync.updateTelemetryPlots).toHaveBeenCalled();
            expect(plotsSync.renderExpandablePlots).toHaveBeenCalled();
        });

        it('renders multi-session sections in showSelectionMenu when multiple sessions exist', () => {
            let createdMenu = null;
            const makeMockElement = (tag) => {
                const children = [];
                let _innerHTML = '';
                let _textContent = '';
                const el = {
                    tagName: tag.toUpperCase(),
                    id: '',
                    className: '',
                    classList: {
                        add: vi.fn(c => { el.className += ' ' + c; }),
                        contains: vi.fn(c => el.className.includes(c))
                    },
                    get innerHTML() {
                        return _innerHTML || children.map(c => c.innerHTML).join('');
                    },
                    set innerHTML(val) {
                        _innerHTML = val;
                    },
                    get textContent() {
                        return _textContent || children.map(c => c.textContent || c.innerHTML).join(' ');
                    },
                    set textContent(val) {
                        _textContent = val;
                    },
                    style: {},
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
                    remove: vi.fn(() => { if (createdMenu === el) createdMenu = null; }),
                    _children: children
                };
                return el;
            };

            const mockBody = {
                appendChild: vi.fn(el => { createdMenu = el; })
            };

            vi.stubGlobal('document', {
                body: mockBody,
                getElementById: vi.fn(id => (createdMenu && createdMenu.id === id) ? createdMenu : null),
                createElement: vi.fn(tag => makeMockElement(tag)),
                querySelectorAll: vi.fn(() => []),
                addEventListener: vi.fn(),
                removeEventListener: vi.fn()
            });

            const mockEvent = {
                target: {
                    getBoundingClientRect: () => ({ left: 100, bottom: 50, top: 40, right: 120 })
                },
                preventDefault: vi.fn()
            };

            showSelectionMenu(mockEvent, 'A');

            expect(createdMenu).toBeTruthy();
            expect(createdMenu.classList.contains('multi-session')).toBe(true);

            // Check section headers
            const sections = createdMenu.querySelectorAll('.menu-section');
            expect(sections.length).toBe(3); // All Sessions + 2 sessions

            expect(sections[0].innerHTML).toContain('All Sessions');
            expect(sections[1].innerHTML).toContain('Practice Session');
            expect(sections[2].innerHTML).toContain('Race Session');

            // Check buttons on Practice session section
            const practiceButtons = sections[1].querySelectorAll('.menu-btn-row button');
            const buttonLabels = practiceButtons.map(b => b.textContent);
            expect(buttonLabels).toEqual(['Top 1', 'Top 3', '50%', '75%', 'All', 'Clear']);

            // Click 50% on Practice session button (3 laps -> ceil(3 * 0.5) = 2 laps)
            const pct50Btn = practiceButtons.find(b => b.textContent === '50%');
            expect(pct50Btn).toBeTruthy();

            pct50Btn.onclick({ shiftKey: false });
            // Fastest 2 in practice: sess_practice-2 (52.0), sess_practice-3 (53.0)
            expect(Array.from(state.groupASelection)).toEqual(['sess_practice-2', 'sess_practice-3']);
            expect(createdMenu).toBeNull(); // Menu closed
        });

        it('renders multi-session sections in showSelectionMenu even when only one session exists', () => {
            state.allSessionsData = [state.allSessionsData[0]];
            let createdMenu = null;
            const makeMockElement = (tag) => {
                const children = [];
                let _innerHTML = '';
                let _textContent = '';
                const el = {
                    tagName: tag.toUpperCase(),
                    id: '',
                    className: '',
                    classList: {
                        add: vi.fn(c => { el.className += ' ' + c; }),
                        contains: vi.fn(c => el.className.includes(c))
                    },
                    get innerHTML() {
                        return _innerHTML || children.map(c => c.innerHTML).join('');
                    },
                    set innerHTML(val) {
                        _innerHTML = val;
                    },
                    get textContent() {
                        return _textContent || children.map(c => c.textContent || c.innerHTML).join(' ');
                    },
                    set textContent(val) {
                        _textContent = val;
                    },
                    style: {},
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
                    remove: vi.fn(() => { if (createdMenu === el) createdMenu = null; }),
                    _children: children
                };
                return el;
            };

            const mockBody = {
                appendChild: vi.fn(el => { createdMenu = el; })
            };

            vi.stubGlobal('document', {
                body: mockBody,
                getElementById: vi.fn(id => (createdMenu && createdMenu.id === id) ? createdMenu : null),
                createElement: vi.fn(tag => makeMockElement(tag)),
                querySelectorAll: vi.fn(() => []),
                addEventListener: vi.fn(),
                removeEventListener: vi.fn()
            });

            const mockEvent = {
                target: {
                    getBoundingClientRect: () => ({ left: 100, bottom: 50, top: 40, right: 120 })
                },
                preventDefault: vi.fn()
            };

            showSelectionMenu(mockEvent, 'A');

            expect(createdMenu).toBeTruthy();
            expect(createdMenu.classList.contains('multi-session')).toBe(true);

            // Check section headers: All Sessions + 1 session
            const sections = createdMenu.querySelectorAll('.menu-section');
            expect(sections.length).toBe(2);

            expect(sections[0].innerHTML).toContain('All Sessions');
            expect(sections[1].innerHTML).toContain('Practice Session');
        });

        it('displays driver name in section headers in showSelectionMenu when multiple drivers exist', () => {
            state.allSessionsData = [
                {
                    session_id: '18_43_practice_kartsim_coach_rs',
                    session_name: '18:43 Practice',
                    driver_name: 'KartSim Coach RS',
                    laps: [{ lap_num: 1, lap_time: '0:55.000', is_valid: true }]
                },
                {
                    session_id: '18_43_practice_katia_guseinova',
                    session_name: '18:43 Practice',
                    driver_name: 'Katia Guseinova',
                    laps: [{ lap_num: 1, lap_time: '0:54.000', is_valid: true }]
                }
            ];
            let createdMenu = null;
            const makeMockElement = (tag) => {
                const children = [];
                let _innerHTML = '';
                let _textContent = '';
                const el = {
                    tagName: tag.toUpperCase(),
                    id: '',
                    className: '',
                    classList: {
                        add: vi.fn(c => { el.className += ' ' + c; }),
                        contains: vi.fn(c => el.className.includes(c))
                    },
                    get innerHTML() {
                        return _innerHTML || children.map(c => c.innerHTML).join('');
                    },
                    set innerHTML(val) {
                        _innerHTML = val;
                    },
                    get textContent() {
                        return _textContent || children.map(c => c.textContent || c.innerHTML).join(' ');
                    },
                    set textContent(val) {
                        _textContent = val;
                    },
                    style: {},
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
                    remove: vi.fn(() => { if (createdMenu === el) createdMenu = null; }),
                    _children: children
                };
                return el;
            };

            const mockBody = {
                appendChild: vi.fn(el => { createdMenu = el; })
            };

            vi.stubGlobal('document', {
                body: mockBody,
                getElementById: vi.fn(id => (createdMenu && createdMenu.id === id) ? createdMenu : null),
                createElement: vi.fn(tag => makeMockElement(tag)),
                querySelectorAll: vi.fn(() => []),
                addEventListener: vi.fn(),
                removeEventListener: vi.fn()
            });

            const mockEvent = {
                target: {
                    getBoundingClientRect: () => ({ left: 100, bottom: 50, top: 40, right: 120 })
                },
                preventDefault: vi.fn()
            };

            showSelectionMenu(mockEvent, 'A');

            expect(createdMenu).toBeTruthy();
            const sections = createdMenu.querySelectorAll('.menu-section');
            expect(sections.length).toBe(3);
            expect(sections[1].innerHTML).toContain('KartSim Coach RS');
            expect(sections[2].innerHTML).toContain('Katia Guseinova');
        });
    });
});

describe('group management: addGroup, deleteGroup, toggleGroupEnabled', () => {
    beforeEach(() => {
        state.activeTab = 'map';
        state.groups = ['A', 'B'];
        state.groupSelectionsMap = { A: new Set(), B: new Set() };
        state.groupSelectionsStats = { A: new Set(), B: new Set() };
        state.groupVisibilityMap = { A: true, B: false };
        state.groupVisibilityStats = { A: true, B: true };
        state.groupEnabled = { A: true, B: true };
        state.lapPolylines = {};

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockReturnValue(null),
            querySelector: vi.fn().mockReturnValue(null),
            querySelectorAll: vi.fn().mockReturnValue([])
        });
    });

    it('adds group C and initializes its state', () => {
        addGroup();
        expect(state.groups).toContain('C');
        expect(state.groupSelectionsMap['C']).toBeDefined();
        expect(state.groupSelectionsStats['C']).toBeDefined();
        expect(state.groupSelections['C']).toBeDefined();
        expect(state.groupEnabled['C']).toBe(true);
    });

    it('cannot delete group A', () => {
        deleteGroup('A');
        expect(state.groups).toContain('A');
    });

    it('deletes group B and cleans up its state', () => {
        deleteGroup('B');
        expect(state.groups).not.toContain('B');
        expect(state.groupSelectionsMap['B']).toBeUndefined();
        expect(state.groupSelectionsStats['B']).toBeUndefined();
        expect(state.groupSelections['B']).toBeUndefined();
    });

    it('toggles group enabled status', () => {
        toggleGroupEnabled('B', false);
        expect(state.groupEnabled['B']).toBe(false);
        expect(state.getActiveGroups()).not.toContain('B');

        toggleGroupEnabled('B', true);
        expect(state.groupEnabled['B']).toBe(true);
        expect(state.getActiveGroups()).toContain('B');
    });
});

describe('handleReportTriggerAction companion extensions', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        state.activePlotChannels = new Set();
        state.deltaPlotVisible = false;
        state.speedPlotVisible = false;
        state.activeStudy = '';
        state.activeOverlayIds = new Set();
        state.agentOverlays = new Map();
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

    it('resolves 0-indexed turn to currentTurnIdx including turn=0 and ignores negative values', () => {
        handleReportTriggerAction({ turn: 0 });
        expect(state.currentTurnIdx).toBe(0);

        handleReportTriggerAction({ turn: 2 });
        expect(state.currentTurnIdx).toBe(2);

        handleReportTriggerAction({ turn: -1 });
        expect(state.currentTurnIdx).toBe(2);
    });

    it('handles openPlot idempotently without toggling off an already open plot, and applies tcol & mapType', () => {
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

        // Calling openPlot again keeps eeg open
        handleReportTriggerAction({ openPlot: 'eeg', togglePlot: 'eeg' });
        expect(state.activePlotChannels.has('eeg')).toBe(true);
        expect(plotsSync.togglePlot).not.toHaveBeenCalled();
    });

    it('navigates directly when handleReportTriggerAction receives sessionUrl or url for another session', () => {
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
        expect(navUrl).toContain('/telemetry/kartsim/senior/2026-04-12/buckmore_park');
        expect(navUrl).toContain('companion=1');
        expect(navUrl).toContain('study=2026-04-12_eeg');
        expect(navUrl).toContain('overlays=blink_heatmap%2Cblink_events');
        expect(navUrl).toContain('dist=205');
        expect(navUrl).toContain('turn=2');
        expect(navUrl).toContain('speed=1');
        expect(navUrl).toContain('plots=eeg');

        assignMock.mockClear();
        handleReportTriggerAction({
            sessionUrl: '/telemetry/kartsim/senior/2026-04-12/buckmore_park',
            turn: 0
        });
        expect(assignMock).toHaveBeenCalledTimes(1);
        expect(assignMock.mock.calls[0][0]).toContain('turn=0');
    });
});

describe('Report pill overrides and map focus precedence', () => {
    let fitBounds;
    let panTo;
    let setZoom;
    let mockSlider;
    let mockDisplay;
    let mockTurnSelector;

    beforeEach(() => {
        vi.clearAllMocks();
        fitBounds = vi.fn();
        panTo = vi.fn();
        setZoom = vi.fn();
        mockSlider = { value: 0 };
        mockDisplay = { textContent: '' };
        mockTurnSelector = { value: '1', style: {} };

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

        const centerLine = [];
        for (let d = 0; d <= 940; d += 10) {
            centerLine.push({ dist: d, lat: 34.87 + d * 0.0001, lng: -118.26 + d * 0.0001 });
        }
        state.trackData = {
            lap_length: 941,
            center_line: centerLine,
            turns: [
                { name: 'Turn 1 (Esses)', start: 55, apex: [105, 136, 156, 178], end: 215 },
                { name: 'Turn 9', start: 255, apex: [299], end: 365 }
            ]
        };
        state.allSessionsData = [
            {
                session_id: '10_40_practice',
                laps: [
                    { lap_num: 10, is_valid: true, lap_time: '49.600', turn_times: [11.43, 8.80] },
                    { lap_num: 6, is_valid: true, lap_time: '50.100', turn_times: [11.86, 8.95] }
                ]
            }
        ];

        vi.stubGlobal('document', {
            getElementById: vi.fn().mockImplementation((id) => {
                if (id === 'distance-slider') return mockSlider;
                if (id === 'distance-display') return mockDisplay;
                if (id === 'turn-selector') return mockTurnSelector;
                return null;
            }),
            querySelector: vi.fn().mockReturnValue(null),
            querySelectorAll: vi.fn().mockReturnValue([])
        });

        vi.stubGlobal('window', {
            location: { pathname: '/telemetry/report/3ebe6137-bfa3-4290-b2cc-19395790037b', search: '' },
            history: { replaceState: vi.fn() },
            KART_CONFIG: { isReportMode: true }
        });
    });

    it('lets Turn 1 Esses pill explicit dist, focusRange, laps, and plots overrule turn 9 selection', async () => {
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

            const lastMarkerArg = updateDistanceMarker.mock.calls.at(-1)[0];
            expect(lastMarkerArg).toBe(120);

            await Promise.resolve();
            expect(state.playbackDistance).toBe(120);
            expect(state.currentTargetDist).toBe(120);
            expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

            expect(fitBounds).toHaveBeenCalled();
            const initialCenterLat = fitBounds.mock.calls.at(-1)[0].getCenter().lat();
            expect(initialCenterLat).toBeLessThan(34.89);

            vi.advanceTimersByTime(350);
            const finalCenterLat = fitBounds.mock.calls.at(-1)[0].getCenter().lat();
            expect(finalCenterLat).toBeLessThan(34.89);
        } finally {
            vi.useRealTimers();
        }
    });

    it('falls back to out-of-turn xlim for map focus instead of turn bounds when focusRange is omitted', () => {
        vi.useFakeTimers();
        try {
            handleReportTriggerAction({
                turn: '1',
                xlim: '55,130',
                dist: '63.1'
            });

            expect(state.globalTelemetryXRange).toEqual([55, 130]);
            expect(state.playbackDistance).toBe(63.1);
            expect(state.currentTargetDist).toBe(63.1);
            expect(fitBounds).toHaveBeenCalled();

            vi.advanceTimersByTime(350);
            const centerLat = fitBounds.mock.calls.at(-1)[0].getCenter().lat();
            expect(centerLat).toBeCloseTo(34.87 + 90 * 0.0001, 4);
            expect(centerLat).toBeLessThan(34.885);
        } finally {
            vi.useRealTimers();
        }
    });

    it('cancels stale focusMapOnTurn timers when focusMapOnRange or centerMapOnCoords is called', () => {
        vi.useFakeTimers();
        try {
            focusMapOnTurn(1);
            focusMapOnRange(55, 215);
            const callsAtRange = fitBounds.mock.calls.length;

            vi.advanceTimersByTime(350);
            const subsequentCalls = fitBounds.mock.calls.slice(callsAtRange);
            expect(subsequentCalls.length).toBeGreaterThan(0);
            subsequentCalls.forEach(([bounds]) => {
                expect(bounds.getCenter().lat()).toBeLessThan(34.89);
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
                tab: 'map',
                rtab: 'report',
                sort: 'turn',
                turn: 1,
                xlim: [55, 215],
                dist: 120
            };

            resetReportView();

            expect(state.playbackDistance).toBe(120);
            expect(state.currentTargetDist).toBe(120);
            expect(state.globalTelemetryXRange).toEqual([55, 215]);
            expect(updateDistanceMarker.mock.calls.at(-1)[0]).toBe(120);

            await Promise.resolve();
            expect(state.playbackDistance).toBe(120);
            expect(state.currentTargetDist).toBe(120);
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
        state.groupSelectionsMap = {
            A: new Set(['10_40_practice-10']),
            B: new Set(['10_40_practice-6']),
            C: new Set(),
            D: new Set()
        };
        state.groupSelectionsStats = {
            A: new Set(['10_40_practice-10']),
            B: new Set(['10_40_practice-6']),
            C: new Set(),
            D: new Set()
        };
        state.groupVisibilityMap = { A: true, B: true, C: true, D: true };
        state.groupVisibilityStats = { A: true, B: true, C: true, D: true };
        state.groupEnabled = { A: true, B: true, C: true, D: true };
        state.map = { fitBounds, panTo: vi.fn(), setZoom: vi.fn(), setCenter: vi.fn() };

        const centerLine = [];
        for (let d = 0; d <= 940; d += 10) {
            centerLine.push({ dist: d, lat: 34.87 + d * 0.0001, lng: -118.26 + d * 0.0001 });
        }
        state.trackData = {
            lap_length: 941,
            center_line: centerLine,
            turns: [
                { name: 'Turn 1', start: 55, apex: [105], end: 215 },
                { name: 'Turn 2', start: 255, apex: [299], end: 365 }
            ]
        };
        state.allSessionsData = [
            {
                session_id: '10_40_practice',
                laps: [
                    { lap_num: 10, is_valid: true, lap_time: '49.600', turn_times: [11.43, 8.80] },
                    { lap_num: 6, is_valid: true, lap_time: '50.100', turn_times: [11.86, 8.95] }
                ]
            }
        ];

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

    it('never reloads on same-pathname sessionUrl query changes (including session_id) and skips redundant work on pill jumps', () => {
        handleReportTriggerAction({
            type: 'telemetry_jump',
            sessionUrl: '/telemetry/kartsim/iame_waterswift_restricted_cadet_uk/2026-11-25/Willow%20Springs%20Reverse?session_id=10_40_practice&dist=290&xlim=275,330',
            tab: 'map',
            rtab: 'cornering',
            lapsA: ['10_40_practice-10'],
            lapsB: ['10_40_practice-6'],
            turn: 1,
            focusRange: [275, 330],
            dist: 290,
            plots: ['speed', 'delta', 'pedals']
        });

        expect(assignMock).not.toHaveBeenCalled();
        expect(state.currentTargetDist).toBe(290);
        expect(updateDistanceMarker).toHaveBeenCalledWith(290);

        // Unchanged laps/plots/rtab/tab -> zero polyline rebuilds, zero expandable plot re-renders, zero stats recalculation
        expect(updateAllPolylineColors).not.toHaveBeenCalled();
        expect(plotsSync.renderExpandablePlots).not.toHaveBeenCalled();
        expect(plotsSync.updateExpandablePlotsVisibility).not.toHaveBeenCalled();
        expect(statsPlots.renderStatsPlots).not.toHaveBeenCalled();
    });

    it('applies focusRange directly without running turn-based focusMapOnTurn when both turn and focusRange are supplied', () => {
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
            // Center lat should correspond to ~300m (around 34.900), NOT Turn 1 (~135m -> 34.8835)
            const centerLat = fitBounds.mock.calls.at(-1)[0].getCenter().lat();
            expect(centerLat).toBeGreaterThan(34.895);
            expect(plotsSync.applyTelemetryXRange).toHaveBeenCalledWith([260, 340]);
        } finally {
            vi.useRealTimers();
        }
    });

    it('collapses multi-session auto-groups in-place via resetGroups and groups/statsGroups without page reload or stats recalc on Map tab', () => {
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
    });

    it('does not re-create Group B when resetGroups is combined with empty lapsB', () => {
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

    it('runs setVisiblePlots once after lap and range updates without redundant updateExpandablePlotsVisibility or renderExpandablePlots calls', () => {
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

