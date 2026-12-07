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

/**
 * UI interaction logic: tab switching, lap list rendering, and selection.
 */
import { state } from './state.js';
import { parseLapTime, formatLapTime } from '../utils.js';
import { getTurnTime, animateSlider, getPointAtDistance } from './telemetry.js';
import { updateTelemetryPlots, updateAccelerationPlot, updateSlipAnglePlot, renderExpandablePlots, updateExpandablePlotsVisibility, togglePlot, setVisiblePlots, applyTelemetryXRange } from './plots_sync.js';
import { renderStatsPlots, renderProgressionPlot, resizeProgressionPlots } from './stats_plots.js';
import { initMap, loadTrackPoints, updateAllPolylineColors, getReferenceLap, updateDistanceMarker, setMapType, setTrajectoryColorMode, matchesRequestedLap, createLapPolylines } from './map.js';
import { debouncedUpdateURL } from './url_sync.js';
import { GROUP_PALETTE, getGroupColor } from './palette.js';
import { setActiveAgentOverlays, toggleAgentOverlay, refreshActiveCursorOverlays } from './agent_overlays.js';
import { normalizePlotGroupId, closePlotFolderPopover } from './plot_toolbar.js';
import { setPlotHeatmapHighlightLap } from './plot_heatmap.js';

function escHtml(s) {
    return String(s ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}

export function showRightPanelTab(tabId) {
    state.activeRightTab = tabId;
    
    // Toggle active classes on right panel tab buttons
    document.querySelectorAll('.right-panel-tab').forEach(btn => btn.classList.remove('active'));
    const activeBtn = document.getElementById('right-tab-btn-' + tabId);
    if (activeBtn) activeBtn.classList.add('active');

    // Toggle active panes
    document.querySelectorAll('.right-panel-tab-pane').forEach(pane => {
        pane.classList.remove('active');
        pane.style.display = 'none';
    });
    const activePane = document.getElementById(tabId + '-chart-container');
    if (activePane) {
        activePane.classList.add('active');
        activePane.style.display = 'flex';
    }

    // Force update of the visible chart
    if (tabId === 'cornering') {
        updateTelemetryPlots(state.currentTargetDist);
        setTimeout(() => {
            const gd = document.getElementById('telemetry-chart');
            if (gd && gd.offsetParent !== null) Plotly.Plots.resize(gd);
        }, 100);
    } else if (tabId === 'acceleration') {
        updateAccelerationPlot(state.currentTargetDist);
        setTimeout(() => {
            const gd = document.getElementById('acceleration-chart');
            if (gd && gd.offsetParent !== null) Plotly.Plots.resize(gd);
        }, 100);
    } else if (tabId === 'slip_angle') {
        updateSlipAnglePlot(state.currentTargetDist);
        setTimeout(() => {
            const gd = document.getElementById('slip_angle-chart');
            if (gd && gd.offsetParent !== null) Plotly.Plots.resize(gd);
        }, 100);
    }
    debouncedUpdateURL();
}

export function triggerPlotsResize() {
    const ids = [
        'stats-plot-lap-times', 'stats-plot-turn-gaps', 'stats-plot-apex-speeds',
        'telemetry-chart', 'acceleration-chart', 'slip_angle-chart',
        'plot-area-speed', 'plot-area-delta'
    ];
    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(tab => {
            ids.push('plot-area-' + tab);
        });
    }
    ids.forEach(id => {
        const gd = document.getElementById(id);
        if (gd && typeof Plotly !== 'undefined' && Plotly.Plots && gd.offsetParent !== null) {
            Plotly.Plots.resize(gd);
        }
    });
    if (state.map && window.google && window.google.maps) {
        google.maps.event.trigger(state.map, 'resize');
    }
}

export function toggleMobileSidebar(open) {
    if (typeof document === 'undefined') return;
    const shouldOpen = open !== undefined ? Boolean(open) : !document.body.classList.contains('mobile-sidebar-open');
    if (shouldOpen) {
        document.body.classList.add('mobile-sidebar-open');
    } else {
        document.body.classList.remove('mobile-sidebar-open');
        setTimeout(() => {
            if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
                window.dispatchEvent(new Event('resize'));
                if (state.map && window.google && window.google.maps) {
                    google.maps.event.trigger(state.map, 'resize');
                }
            }
        }, 50);
    }
}

export function toggleMobileRightPanel() {
    if (typeof document === 'undefined') return;
    const isOpen = document.body.classList.toggle('mobile-panel-open');
    if (isOpen) {
        // Ensure the right panel content is rendered
        showRightPanelTab(state.activeRightTab || 'cornering');
        // Show the side panel element (CSS handles the overlay positioning)
        const sidePanel = document.querySelector('.map-side-panel');
        if (sidePanel) sidePanel.style.display = 'flex';
    } else {
        const sidePanel = document.querySelector('.map-side-panel');
        if (sidePanel) sidePanel.style.display = 'none';
        // Re-trigger map resize now the panel is gone
        setTimeout(() => {
            if (state.map && window.google && window.google.maps) {
                google.maps.event.trigger(state.map, 'resize');
            }
        }, 50);
    }
}

export function toggleSidePanel() {
    const sidePanel = document.querySelector('.map-side-panel');
    if (!sidePanel) return;
    if (sidePanel.classList.contains('collapsed')) {
        expandSidePanel();
    } else {
        collapseSidePanel();
    }
}

export function collapseSidePanel(triggerResize = true) {
    const sidePanel = document.querySelector('.map-side-panel');
    const tabMap = document.getElementById('tab-map');
    const toggleBtn = document.getElementById('side-panel-toggle-btn');
    if (!sidePanel) return;

    sidePanel.classList.add('collapsed');
    if (tabMap) tabMap.classList.add('side-panel-collapsed');
    state.sidePanelCollapsed = true;
    try {
        localStorage.setItem('kartsim_side_panel_collapsed', '1');
    } catch { /* ignore storage errors */ }

    if (toggleBtn) {
        toggleBtn.setAttribute('title', 'Expand panel');
    }

    if (triggerResize) {
        setTimeout(() => {
            triggerPlotsResize();
        }, 220);
    }
}

export function expandSidePanel(triggerResize = true) {
    const sidePanel = document.querySelector('.map-side-panel');
    const tabMap = document.getElementById('tab-map');
    const toggleBtn = document.getElementById('side-panel-toggle-btn');
    if (!sidePanel) return;

    sidePanel.classList.remove('collapsed');
    if (tabMap) tabMap.classList.remove('side-panel-collapsed');
    state.sidePanelCollapsed = false;
    try {
        localStorage.setItem('kartsim_side_panel_collapsed', '0');
    } catch { /* ignore storage errors */ }

    if (toggleBtn) {
        toggleBtn.setAttribute('title', 'Collapse panel');
    }

    try {
        const savedWidth = localStorage.getItem('kartsim_side_panel_width');
        if (savedWidth) {
            sidePanel.style.width = savedWidth + 'px';
            state.sidePanelWidth = parseInt(savedWidth, 10);
        } else if (!sidePanel.style.width) {
            sidePanel.style.width = '380px';
            state.sidePanelWidth = 380;
        }
    } catch {
        if (!sidePanel.style.width) {
            sidePanel.style.width = '380px';
        }
    }

    if (triggerResize) {
        setTimeout(() => {
            triggerPlotsResize();
            showRightPanelTab(state.activeRightTab || 'cornering');
        }, 220);
    }
}

export function initSidePanelResizer() {
    const sidePanel = document.querySelector('.map-side-panel');
    const resizer = document.getElementById('side-panel-resizer');
    if (!sidePanel) return;

    let savedCollapsed = null;
    let savedWidth = null;
    try {
        savedCollapsed = localStorage.getItem('kartsim_side_panel_collapsed');
        savedWidth = localStorage.getItem('kartsim_side_panel_width');
    } catch { /* ignore storage errors */ }

    if (savedWidth) {
        const parsed = parseInt(savedWidth, 10);
        const maxAllowed = (typeof window !== 'undefined' && window.innerWidth) ? window.innerWidth * 0.8 : 1600;
        if (parsed >= 200 && parsed <= maxAllowed) {
            sidePanel.style.width = parsed + 'px';
            state.sidePanelWidth = parsed;
        }
    }

    if (savedCollapsed === '1') {
        collapseSidePanel(false);
    }

    if (!resizer) return;

    let isResizing = false;
    let startX = 0;
    let startWidth = 0;

    resizer.addEventListener('mousedown', (e) => {
        if (sidePanel.classList.contains('collapsed')) return;
        isResizing = true;
        startX = e.clientX;
        startWidth = sidePanel.getBoundingClientRect().width;
        sidePanel.classList.add('resizing');
        document.body.style.cursor = 'ew-resize';
        document.body.style.userSelect = 'none';
        resizer.classList.add('active');
        e.preventDefault();
    });

    document.addEventListener('mousemove', (e) => {
        if (!isResizing) return;
        const dx = startX - e.clientX;
        const minWidth = 240;
        const winWidth = (typeof window !== 'undefined' && window.innerWidth) ? window.innerWidth : 1200;
        const maxWidth = Math.max(minWidth, Math.min(winWidth - 300, Math.floor(winWidth * 0.75)));
        const newWidth = Math.max(minWidth, Math.min(maxWidth, startWidth + dx));
        sidePanel.style.width = newWidth + 'px';
        state.sidePanelWidth = newWidth;

        // Resize visible right panel charts during drag
        const chartIds = ['telemetry-chart', 'acceleration-chart', 'slip_angle-chart'];
        chartIds.forEach(id => {
            const gd = document.getElementById(id);
            if (gd && typeof Plotly !== 'undefined' && Plotly.Plots && gd.offsetParent !== null) {
                Plotly.Plots.resize(gd);
            }
        });
    });

    document.addEventListener('mouseup', () => {
        if (!isResizing) return;
        isResizing = false;
        sidePanel.classList.remove('resizing');
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        resizer.classList.remove('active');
        try {
            localStorage.setItem('kartsim_side_panel_width', sidePanel.offsetWidth);
        } catch { /* ignore storage errors */ }

        triggerPlotsResize();
    });
}

export const SESSION_PALETTE = GROUP_PALETTE;

export function getSessionColor(sessionId) {
    if (!sessionId || sessionId === 'all') return '#94a3b8';

    if (state.sessionColors && state.sessionColors[sessionId]) {
        return state.sessionColors[sessionId];
    }

    const selector = typeof document !== 'undefined' ? document.getElementById('session-selector') : null;
    if (selector && selector.options) {
        let sessionIdx = 0;
        for (let i = 0; i < selector.options.length; i++) {
            const opt = selector.options[i];
            if (opt.value === 'all') continue;
            if (opt.value === sessionId) {
                const color = (opt.dataset && opt.dataset.color) || SESSION_PALETTE[sessionIdx % SESSION_PALETTE.length];
                state.sessionColors = state.sessionColors || {};
                state.sessionColors[sessionId] = color;
                return color;
            }
            sessionIdx++;
        }
    }

    if (state.allSessionsData && state.allSessionsData.length > 0) {
        const idx = state.allSessionsData.findIndex(s => s.session_id === sessionId);
        if (idx !== -1) {
            const color = SESSION_PALETTE[idx % SESSION_PALETTE.length];
            state.sessionColors = state.sessionColors || {};
            state.sessionColors[sessionId] = color;
            return color;
        }
    }

    return SESSION_PALETTE[0];
}

export function getSessionOrderIndex(sessionId) {
    if (!sessionId || sessionId === 'all') return 999999;
    const selector = typeof document !== 'undefined' ? document.getElementById('session-selector') : null;
    if (selector && selector.options) {
        let sessionIdx = 0;
        for (let i = 0; i < selector.options.length; i++) {
            const opt = selector.options[i];
            if (opt.value === 'all') continue;
            if (String(opt.value) === String(sessionId)) {
                return sessionIdx;
            }
            sessionIdx++;
        }
    }

    if (state.allSessionsData && state.allSessionsData.length > 0) {
        const idx = state.allSessionsData.findIndex(s => String(s.session_id) === String(sessionId));
        if (idx !== -1) return idx;
    }

    return 999999;
}

export function compareLaps(a, b) {
    try {
        if (state.sortMode === 'time') {
            return parseLapTime(a.lap_time) - parseLapTime(b.lap_time);
        } else if (state.sortMode === 'turn') {
            const turnSelector = typeof document !== 'undefined' ? document.getElementById('turn-selector') : null;
            const turnIdx = parseInt(turnSelector && turnSelector.value !== "" ? turnSelector.value : state.currentTurnIdx || 0);
            return (getTurnTime(a, turnIdx) || 999999) - (getTurnTime(b, turnIdx) || 999999);
        }
        // Sorting by lap number: split by session first, then lap number
        if (a.sessionId !== b.sessionId) {
            const orderA = getSessionOrderIndex(a.sessionId);
            const orderB = getSessionOrderIndex(b.sessionId);
            if (orderA !== orderB) return orderA - orderB;
            const nameCmp = (a.sessionName || "").localeCompare(b.sessionName || "");
            if (nameCmp !== 0) return nameCmp;
            const idCmp = String(a.sessionId || "").localeCompare(String(b.sessionId || ""));
            if (idCmp !== 0) return idCmp;
        }
        if (a.lap_num !== b.lap_num) return a.lap_num - b.lap_num;
        return String(a.lapId || "").localeCompare(String(b.lapId || ""));
    } catch (e) {
        console.error("Sort error:", e);
        return 0;
    }
}

export function toggleSessionDropdown(event) {
    if (event && event.stopPropagation) event.stopPropagation();
    const dropdown = document.getElementById('session-dropdown');
    if (dropdown && dropdown.classList) {
        dropdown.classList.toggle('open');
    }
}

export function selectSessionFromDropdown(sessionId) {
    const dropdown = document.getElementById('session-dropdown');
    if (dropdown && dropdown.classList) {
        dropdown.classList.remove('open');
    }
    const selector = document.getElementById('session-selector');
    if (selector) {
        selector.value = sessionId;
    }
    onSessionChange(sessionId);
}

export function updateSessionSelectorColors() {
    if (typeof document === 'undefined') return;
    const selector = document.getElementById('session-selector');
    if (!selector || !selector.options) return;

    let sessionIdx = 0;
    for (let i = 0; i < selector.options.length; i++) {
        const opt = selector.options[i];
        if (opt.value === 'all') {
            opt.style.backgroundColor = '#0f172a';
            opt.style.color = 'var(--text-primary, #f8fafc)';
            continue;
        }
        const color = (opt.dataset && opt.dataset.color) || SESSION_PALETTE[sessionIdx % SESSION_PALETTE.length];
        state.sessionColors = state.sessionColors || {};
        state.sessionColors[opt.value] = color;
        opt.style.backgroundColor = '#0f172a';
        opt.style.color = color;
        sessionIdx++;
    }

    const curVal = selector.value;
    const isAll = !curVal || curVal === 'all';
    const activeColor = isAll ? 'var(--text-primary, #f8fafc)' : getSessionColor(curVal);

    if (selector.style) {
        selector.style.backgroundColor = '#0f172a';
        selector.style.color = activeColor;
    }

    const dropdownBtn = document.getElementById('session-dropdown-btn');
    if (dropdownBtn && dropdownBtn.style) {
        dropdownBtn.style.backgroundColor = '#0f172a';
        dropdownBtn.style.color = activeColor;
    }

    const currentLabel = document.getElementById('session-dropdown-current-label');
    if (currentLabel) {
        if (isAll) {
            currentLabel.textContent = 'All Sessions';
        } else {
            const selectedOpt = Array.from(selector.options).find(o => o.value === curVal);
            if (selectedOpt) {
                currentLabel.textContent = (selectedOpt.textContent || '').trim();
            } else {
                const sessionObj = state.allSessionsData && state.allSessionsData.find(s => s.session_id === curVal);
                if (sessionObj) {
                    currentLabel.textContent = sessionObj.session_name;
                }
            }
        }
    }

    const dropdownMenu = document.getElementById('session-dropdown-menu');
    if (dropdownMenu && dropdownMenu.querySelectorAll) {
        const items = dropdownMenu.querySelectorAll('.dropdown-item');
        if (items) {
            items.forEach(item => {
                const sessId = item.getAttribute('data-session-id');
                const isActive = sessId === curVal || (isAll && sessId === 'all');
                if (item.classList) {
                    if (isActive) {
                        item.classList.add('active');
                    } else {
                        item.classList.remove('active');
                    }
                }
                if (item.style) {
                    item.style.backgroundColor = isActive ? '#1e293b' : '#0f172a';
                    if (sessId && sessId !== 'all') {
                        const itemColor = (item.dataset && item.dataset.color) || getSessionColor(sessId);
                        item.style.color = itemColor;
                    } else if (sessId === 'all') {
                        item.style.color = 'var(--text-primary, #f8fafc)';
                    }
                }
            });
        }
    }
}

export function onSessionChange(sessionId) {
    state.selectedSessionId = sessionId;
    state.mapInitialized = false;
    updateSessionSelectorColors();
    debouncedUpdateURL();
    loadTrackPoints(sessionId);
}

let progressionLoaded = false;

export function resetProgressionLoaded() {
    progressionLoaded = false;
}

export function showStatsSubTab(subTabId) {
    try {
        const overviewBtn = document.getElementById('stats-tab-btn-overview');
        const progressionBtn = document.getElementById('stats-tab-btn-progression');
        const overviewPane = document.getElementById('stats-subtab-overview');
        const progressionPane = document.getElementById('stats-subtab-progression');

        if (overviewBtn) overviewBtn.classList.toggle('active', subTabId === 'overview');
        if (progressionBtn) progressionBtn.classList.toggle('active', subTabId === 'progression');

        if (overviewPane) {
            overviewPane.classList.toggle('active', subTabId === 'overview');
            overviewPane.style.display = (subTabId === 'overview') ? 'block' : 'none';
        }
        if (progressionPane) {
            progressionPane.classList.toggle('active', subTabId === 'progression');
            progressionPane.style.display = (subTabId === 'progression') ? 'block' : 'none';
        }

        if (subTabId === 'overview') {
            setTimeout(() => {
                const ids = ['stats-plot-lap-times', 'stats-plot-turn-gaps', 'stats-plot-apex-speeds'];
                ids.forEach(id => {
                    const gd = document.getElementById(id);
                    if (gd && window.Plotly && window.Plotly.Plots) window.Plotly.Plots.resize(gd);
                });
            }, 100);
        } else if (subTabId === 'progression') {
            if (progressionLoaded) {
                setTimeout(() => resizeProgressionPlots(), 100);
            } else {
                loadProgressionPlots();
            }
        }
    } catch (e) {
        console.error("Error in showStatsSubTab:", e);
    }
}

export function loadProgressionPlots() {
    if (progressionLoaded) return;
    const progressionPane = document.getElementById('stats-subtab-progression');
    const container = document.getElementById('stats-progression-container');
    if (!progressionPane || !container) return;

    const league = progressionPane.dataset.league;
    const className = progressionPane.dataset.class;
    const track = progressionPane.dataset.track;
    const date = progressionPane.dataset.date || '';

    if (!league || !className || !track) return;

    container.innerHTML = `
        <div class="plot-card" style="padding: 2rem; text-align: center;">
            <div class="spinner" style="width: 32px; height: 32px; margin: 0 auto 1rem auto;"></div>
            <p style="color: var(--text-secondary);">Loading track progression plots...</p>
        </div>
    `;

    const url = `/api/track_progression?league=${encodeURIComponent(league)}&class_name=${encodeURIComponent(className)}&track=${encodeURIComponent(track)}&date=${encodeURIComponent(date)}`;
    fetch(url)
        .then(res => res.json())
        .then(data => {
            if (!data.plots || data.plots.length === 0) {
                container.innerHTML = `
                    <div class="plot-card" style="padding: 2rem; text-align: center; color: var(--text-secondary);">
                        No progression data available for this track.
                    </div>
                `;
                return;
            }

            progressionLoaded = true;
            container.innerHTML = '';

            data.plots.forEach((plot, index) => {
                const card = document.createElement('div');
                card.className = 'plot-card';
                const dates = Array.isArray(plot.dates) ? plot.dates : [];
                const plotId = `stats-plot-progression-${index}`;
                const overallBest = (Number.isFinite(plot.best_lap) && plot.best_lap > 0)
                    ? formatLapTime(plot.best_lap)
                    : '—';
                const minWidthStyle = dates.length > 10 ? ` min-width: ${dates.length * 95}px;` : '';

                card.innerHTML = `
                    <div class="progression-card-header">
                        <h3>${escHtml(plot.title)}</h3>
                        <div class="progression-card-meta">
                            <span class="progression-best-badge">Best: ${escHtml(overallBest)}</span>
                            <span>${dates.length} ${dates.length === 1 ? 'date' : 'dates'}</span>
                            <span class="progression-hint">Click a date to open session</span>
                        </div>
                    </div>
                    <div class="progression-plot-scroll">
                        <div id="${plotId}" class="progression-plot-chart" style="width: 100%; height: 460px;${minWidthStyle}"></div>
                    </div>
                `;

                container.appendChild(card);

                const plotEl = (typeof card.querySelector === 'function' ? card.querySelector(`#${plotId}`) : null) || document.getElementById(plotId);
                renderProgressionPlot(plotEl, plot, date);

                if (dates.length > 10 && typeof card.querySelector === 'function') {
                    const scrollEl = card.querySelector('.progression-plot-scroll');
                    if (scrollEl && typeof scrollEl.scrollLeft === 'number' && typeof scrollEl.scrollWidth === 'number') {
                        scrollEl.scrollLeft = scrollEl.scrollWidth;
                    }
                }
            });
        })
        .catch(err => {
            console.error("Failed to load progression plots:", err);
            container.innerHTML = `
                <div class="plot-card" style="padding: 2rem; text-align: center; color: var(--warning);">
                    Failed to load progression data.
                </div>
            `;
        });
}


export function showTab(tabId) {
    try {
        const isStatsOrMap = (tabId === 'stats' || tabId === 'map');
        
        // Handle main tab panes
        document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
        const mainTabId = isStatsOrMap ? 'tab-map' : 'tab-' + tabId;
        const mainPane = document.getElementById(mainTabId);
        if (mainPane) mainPane.classList.add('active');

        // Handle subtabs if necessary
        if (isStatsOrMap) {
            state.activeTab = tabId;

            const isTouchDevice = navigator.maxTouchPoints > 0;

            // On mobile, auto-close the left sidebar so user lands directly on the chosen tab.
            if (isTouchDevice) {
                toggleMobileSidebar(false);
            }

            // Side panel: show/hide exactly like desktop (map tab shows it, stats tab hides it).
            const sidePanel = document.querySelector('.map-side-panel');
            if (sidePanel) {
                sidePanel.style.display = (tabId === 'stats') ? 'none' : 'flex';
            }

            // Automatically hide/show bottom plots and map controls bar (slider)
            if (tabId === 'stats') {
                closePlotFolderPopover();
            }
            const expandablePlots = document.getElementById('expandable-plots-block');
            if (expandablePlots) {
                expandablePlots.style.display = (tabId === 'stats') ? 'none' : 'flex';
            }
            const mapControlsBar = document.querySelector('.map-controls-bar');
            if (mapControlsBar) {
                mapControlsBar.style.display = (tabId === 'stats') ? 'none' : 'flex';
            }

            // Update sort buttons and turn selector for active tab
            updateSortUI();

            // Update group visibility icons for the active tab
            updateVisibilityIcons();

            // Re-render lap checkboxes and master checkboxes to reflect active tab's selection
            renderLapList();
            updateSelectAllCheckboxes();

            if (tabId === 'map') {
                if ((!state.globalTelemetryXRange || state.globalTelemetryXRange.length !== 2) && state.trackData && state.trackData.lap_length) {
                    state.globalTelemetryXRange = [0, state.trackData.lap_length];
                }
                updateFastestSelectedLap();
                // Update map polylines for the Map tab
                syncAllLapVisibilities();
                // Refresh bottom plots to respect Map tab's visibility settings
                renderExpandablePlots();
                // Ensure right panel chart is refreshed and resized
                showRightPanelTab(state.activeRightTab || 'cornering');
            }

            document.querySelectorAll('.subtab-pane').forEach(p => p.classList.remove('active'));
            const subPane = document.getElementById(tabId + '-view');
            if (subPane) {
                subPane.classList.add('active');
                if (tabId === 'stats') {
                    renderStatsPlots();
                    // Resize plotly charts after tab switch to ensure proper dimensions
                    setTimeout(() => {
                        const ids = ['stats-plot-lap-times', 'stats-plot-turn-gaps', 'stats-plot-apex-speeds'];
                        ids.forEach(id => {
                            const gd = document.getElementById(id);
                            if (gd && window.Plotly && window.Plotly.Plots) Plotly.Plots.resize(gd);
                        });
                        resizeProgressionPlots();
                    }, 100);
                } else if (tabId === 'map') {
                    if (state.map && typeof window !== 'undefined' && window.google && window.google.maps) {
                        google.maps.event.trigger(state.map, 'resize');
                        // On mobile, CSS flex layout may need a frame to settle — trigger again after a delay
                        setTimeout(() => {
                            if (state.map && window.google && window.google.maps) {
                                google.maps.event.trigger(state.map, 'resize');
                            }
                        }, 150);
                    }
                    if (state.sortMode === 'turn') {
                        focusMapOnTurn(state.currentTurnIdx);
                    } else if (!state.hasCustomMapSet && state.trackBounds && !state.defaultMapZoom) {
                        if (state.map && typeof state.map.fitBounds === 'function') {
                            state.map.fitBounds(state.trackBounds);
                            if (window.google && window.google.maps && google.maps.event) {
                                google.maps.event.addListenerOnce(state.map, 'idle', () => {
                                    if (state.map && typeof state.map.getZoom === 'function') {
                                        const z = state.map.getZoom();
                                        if (z && z > 5) state.defaultMapZoom = z;
                                    }
                                });
                            }
                        }
                    }
                    setTimeout(() => {
                        const ids = [
                            'telemetry-chart', 'acceleration-chart', 'slip_angle-chart',
                            'plot-area-speed', 'plot-area-delta',
                            'plot-area-pedals', 'plot-area-steering', 'plot-area-rps',
                            'plot-area-gforce', 'plot-area-slide', 'plot-area-patch_vel',
                            'plot-area-force', 'plot-area-tyre_load', 'plot-area-slip_angle'
                        ];
                        if (state.activePlotChannels) {
                            state.activePlotChannels.forEach(ch => {
                                const areaId = 'plot-area-' + ch;
                                if (!ids.includes(areaId)) ids.push(areaId);
                            });
                        }
                        ids.forEach(id => {
                            const gd = document.getElementById(id);
                            if (gd && gd._fullLayout && gd.offsetParent !== null && window.Plotly && window.Plotly.Plots) {
                                Plotly.Plots.resize(gd);
                            }
                        });
                    }, 100);
                }
            }
        }

        // Update buttons
        document.querySelectorAll('.sidebar-item, .sidebar-tab').forEach(b => b.classList.remove('active'));
        const btn = document.getElementById('btn-' + tabId);
        if (btn) btn.classList.add('active');

        const mapControls = document.getElementById('sidebar-map-controls');
        if (isStatsOrMap) {
            if (mapControls) mapControls.style.display = 'block';
            initMap();
        } else {
            if (mapControls) mapControls.style.display = 'none';
        }
        debouncedUpdateURL();
    } catch (e) {
        console.error("Error in showTab:", e);
    }
}

export function getDistanceRangeBounds(startDist, endDist, margin = 15) {
    if (!state.trackData || !state.trackData.center_line || state.trackData.center_line.length === 0) {
        return null;
    }
    const points = state.trackData.center_line;
    const lapLength = state.trackData.lap_length || Infinity;

    const sDist = (startDist !== undefined && startDist !== null) ? parseFloat(startDist) : 0;
    const eDist = (endDist !== undefined && endDist !== null) ? parseFloat(endDist) : sDist;

    const minD = Math.min(sDist, eDist);
    const maxD = Math.max(sDist, eDist);

    const s = Math.max(0, minD - margin);
    const e = maxD + margin;

    const rangePoints = [];

    if (minD <= maxD) {
        points.forEach(p => {
            if (p.dist >= s && p.dist <= e) {
                rangePoints.push(p);
            }
        });
    } else {
        points.forEach(p => {
            if (p.dist >= s || p.dist <= (e % lapLength)) {
                rangePoints.push(p);
            }
        });
    }

    const ptStart = getPointAtDistance({ points }, sDist, ['lat', 'lng']);
    if (ptStart && ptStart.lat !== undefined && ptStart.lng !== undefined) {
        rangePoints.push(ptStart);
    }
    const ptEnd = getPointAtDistance({ points }, eDist, ['lat', 'lng']);
    if (ptEnd && ptEnd.lat !== undefined && ptEnd.lng !== undefined) {
        rangePoints.push(ptEnd);
    }

    if (rangePoints.length === 0) return null;

    if (typeof window !== 'undefined' && window.google && window.google.maps && google.maps.LatLngBounds) {
        const bounds = new google.maps.LatLngBounds();
        rangePoints.forEach(p => bounds.extend({ lat: p.lat, lng: p.lng }));
        return bounds;
    }

    let minLat = Infinity, maxLat = -Infinity, minLng = Infinity, maxLng = -Infinity;
    rangePoints.forEach(p => {
        if (p.lat < minLat) minLat = p.lat;
        if (p.lat > maxLat) maxLat = p.lat;
        if (p.lng < minLng) minLng = p.lng;
        if (p.lng > maxLng) maxLng = p.lng;
    });
    return {
        getNorthEast: () => ({ lat: () => maxLat, lng: () => maxLng }),
        getSouthWest: () => ({ lat: () => minLat, lng: () => minLng }),
        getCenter: () => ({ lat: () => (minLat + maxLat) / 2, lng: () => (minLng + maxLng) / 2 }),
        isEmpty: () => false
    };
}

export function getTurnBounds(turn) {
    if (!turn) return null;
    const startDist = (turn.start !== undefined && turn.start !== null) ? turn.start : 0;
    const endDist = (turn.end !== undefined && turn.end !== null) ? turn.end : startDist;
    return getDistanceRangeBounds(startDist, endDist, 15);
}

let pendingMapFocusTimers = [];

export function clearPendingMapFocusTimers() {
    if (typeof clearTimeout === 'function') {
        pendingMapFocusTimers.forEach(id => clearTimeout(id));
    }
    pendingMapFocusTimers = [];
}

function applyWithMapFocusRetries(apply) {
    clearPendingMapFocusTimers();
    apply();
    if (typeof setTimeout === 'function') {
        pendingMapFocusTimers.push(setTimeout(apply, 50));
        pendingMapFocusTimers.push(setTimeout(apply, 150));
        pendingMapFocusTimers.push(setTimeout(apply, 300));
    }
}

export function focusMapOnRange(startDist, endDist, padding = 50) {
    if (!state.map || !state.trackData) return;
    let s = startDist;
    let e = endDist;
    if (typeof s === 'string' && s.includes(',') && e === undefined) {
        const parts = s.split(',').map(v => parseFloat(v.trim()));
        s = parts[0];
        e = parts[1];
    } else if (Array.isArray(s) && s.length === 2 && e === undefined) {
        e = s[1];
        s = s[0];
    }
    const bounds = getDistanceRangeBounds(s, e, 15);

    let centerCoord = null;
    if (s !== undefined && e !== undefined && state.trackData.center_line) {
        const midDist = (parseFloat(s) + parseFloat(e)) / 2;
        const pt = getPointAtDistance({ points: state.trackData.center_line }, midDist, ['lat', 'lng']);
        if (pt && pt.lat !== undefined && pt.lng !== undefined) {
            centerCoord = { lat: pt.lat, lng: pt.lng };
        }
    }

    const apply = () => {
        if (!state.map) return;
        if (bounds && typeof state.map.fitBounds === 'function') {
            state.map.fitBounds(bounds, padding);
        } else if (centerCoord) {
            if (typeof state.map.setCenter === 'function') state.map.setCenter(centerCoord);
            if (typeof state.map.panTo === 'function') state.map.panTo(centerCoord);
        }
    };

    applyWithMapFocusRetries(apply);
}

export function centerMapOnCoords(lat, lng, zoom) {
    if (!state.map) return;
    const numLat = parseFloat(lat);
    const numLng = parseFloat(lng);
    if (!isNaN(numLat) && !isNaN(numLng)) {
        clearPendingMapFocusTimers();
        if (typeof state.map.panTo === 'function') {
            state.map.panTo({ lat: numLat, lng: numLng });
        } else if (typeof state.map.setCenter === 'function') {
            state.map.setCenter({ lat: numLat, lng: numLng });
        }
        if (zoom !== undefined && zoom !== null && typeof state.map.setZoom === 'function') {
            const z = parseInt(zoom, 10);
            if (!isNaN(z)) {
                state.map.setZoom(z);
            }
        }
    }
}

export function seekToDistance(dist) {
    handleReportTriggerAction({ dist });
}

export function setPlotXLim(min, max) {
    if (min !== undefined && max !== undefined) {
        setTelemetryRange(min, max);
    } else if (Array.isArray(min)) {
        setTelemetryRange(min);
    }
}

export function setGroupALaps(lapsA) {
    selectLaps(lapsA, undefined);
}

export function setTelemetryRange(startDist, endDist) {
    let range = null;
    if (Array.isArray(startDist) && startDist.length === 2) {
        range = [parseFloat(startDist[0]), parseFloat(startDist[1])];
    } else if (startDist !== undefined && endDist !== undefined) {
        range = [parseFloat(startDist), parseFloat(endDist)];
    } else if (typeof startDist === 'string' && startDist.includes(',')) {
        const parts = startDist.split(',').map(s => parseFloat(s.trim()));
        if (parts.length === 2) range = parts;
    }

    if (range && !isNaN(range[0]) && !isNaN(range[1])) {
        state.globalTelemetryXRange = range;
        state._syncLastRange = [range[0], range[1]];
        if (typeof applyTelemetryXRange === 'function') {
            applyTelemetryXRange(range);
        } else {
            renderExpandablePlots();
        }
        debouncedUpdateURL();
    }
}

export function focusMapOnTurn(turnIdx) {
    if (!state.map || !state.trackData || !state.trackData.turns) return;
    const turn = state.trackData.turns[turnIdx];
    if (!turn) return;

    const bounds = getTurnBounds(turn);

    let apexDist = null;
    if (turn.apex !== undefined && turn.apex !== null) {
        const apexes = Array.isArray(turn.apex) ? turn.apex : [turn.apex];
        if (apexes.length > 0 && !isNaN(apexes[0])) {
            apexDist = apexes.reduce((sum, val) => sum + val, 0) / apexes.length;
        }
    } else if (turn.apexes_m && Array.isArray(turn.apexes_m) && turn.apexes_m.length > 0) {
        apexDist = turn.apexes_m.reduce((sum, val) => sum + val, 0) / turn.apexes_m.length;
    } else if (turn.start !== undefined && turn.end !== undefined) {
        apexDist = (turn.start + turn.end) / 2;
    }

    let centerCoord = null;
    if (apexDist !== null && state.trackData.center_line) {
        const points = state.trackData.center_line;
        if (points && points.length > 0) {
            const pt = getPointAtDistance({ points: points }, apexDist, ['lat', 'lng']);
            if (pt && pt.lat !== undefined && pt.lng !== undefined) {
                centerCoord = { lat: pt.lat, lng: pt.lng };
            }
        }
    }

    const apply = () => {
        if (!state.map) return;
        if (bounds && typeof state.map.fitBounds === 'function') {
            state.map.fitBounds(bounds, 50);
        } else if (centerCoord) {
            if (typeof state.map.setCenter === 'function') state.map.setCenter(centerCoord);
            if (typeof state.map.panTo === 'function') state.map.panTo(centerCoord);
        }
    };

    applyWithMapFocusRetries(apply);
}

export function selectTurnAndSwitchToMap(turnIdx, options = {}) {
    if (turnIdx === undefined || turnIdx === null || isNaN(turnIdx)) return;
    const turns = state.trackData && state.trackData.turns ? state.trackData.turns : [];
    if (turnIdx < 0 || turnIdx >= turns.length) return;

    const {
        preserveLaps = false,
        preservePlots = false,
        preserveTrajectoryColor = false,
        preserveXRange = false,
        preserveDistance = false,
        preserveMapFocus = false,
        targetTab = 'map'
    } = options || {};

    state.currentTurnIdxMap = turnIdx;
    const turnSelector = document.getElementById('turn-selector');
    if (turnSelector) {
        turnSelector.value = turnIdx;
    }

    if (!preserveLaps) {
        // Collect all valid laps in that turn across all sessions
        const turnLaps = [];
        if (state.allSessionsData) {
            state.allSessionsData.forEach(session => {
                if (!session.laps) return;
                session.laps.forEach(lap => {
                    if (lap.is_valid === false) return;
                    const t = getTurnTime(lap, turnIdx);
                    if (t !== null && t !== undefined && t > 0.5 && !isNaN(t)) {
                        turnLaps.push({
                            lapId: `${session.session_id}-${lap.lap_num}`,
                            time: t
                        });
                    }
                });
            });
        }

        turnLaps.sort((a, b) => a.time - b.time);

        const selectedIds = new Set();
        if (turnLaps.length > 0) {
            selectedIds.add(turnLaps[0].lapId); // Fastest lap in turn
            const medianIdx = Math.floor(turnLaps.length / 2);
            if (turnLaps[medianIdx]) {
                selectedIds.add(turnLaps[medianIdx].lapId); // Median lap in turn
            }
        }

        if (selectedIds.size > 0) {
            if (!state.groupSelectionsMap) state.groupSelectionsMap = {};
            state.groupSelectionsMap.A = selectedIds;
            state.groupVisibilityMap.A = true;
        }
    }

    if (!preservePlots) {
        state.deltaPlotVisible = true;
        updateExpandablePlotsVisibility();
    }

    if (!preserveTrajectoryColor) {
        setTrajectoryColorMode('delta_t');
    }

    state.sortModeMap = 'turn';
    showTab(targetTab || 'map');
    setSort('turn', turnIdx, {
        preserveXRange,
        preserveDistance,
        preserveMapFocus
    });
}

export function updateSortUI() {
    const mode = state.sortMode || 'time';
    document.querySelectorAll('.sort-btn').forEach(btn => btn.classList.remove('active'));
    const btn = document.getElementById('sort-' + mode);
    if (btn) btn.classList.add('active');

    const turnSelector = document.getElementById('turn-selector');
    if (turnSelector) {
        turnSelector.style.display = (mode === 'turn') ? 'block' : 'none';
        if (state.currentTurnIdx !== undefined && String(turnSelector.value) !== String(state.currentTurnIdx)) {
            turnSelector.value = state.currentTurnIdx;
        }
    }
}

export function setSort(mode, turnIdx = undefined, options = {}) {
    const {
        preserveXRange = false,
        preserveDistance = false,
        preserveMapFocus = false
    } = options || {};

    state.sortMode = mode;
    const turnSelector = document.getElementById('turn-selector');
    if (turnSelector) {
        if (turnIdx !== undefined && turnIdx !== null && !isNaN(parseInt(turnIdx))) {
            state.currentTurnIdx = parseInt(turnIdx);
            turnSelector.value = state.currentTurnIdx;
        } else if (turnSelector.value !== "" && !isNaN(parseInt(turnSelector.value))) {
            state.currentTurnIdx = parseInt(turnSelector.value);
        } else if (state.currentTurnIdx !== undefined) {
            turnSelector.value = state.currentTurnIdx;
        } else {
            state.currentTurnIdx = 0;
            turnSelector.value = 0;
        }
    } else if (turnIdx !== undefined && turnIdx !== null && !isNaN(parseInt(turnIdx))) {
        state.currentTurnIdx = parseInt(turnIdx);
    }
    updateSortUI();

    if (mode === 'turn' && state.trackData && state.trackData.turns) {
        const turns = state.trackData.turns;
        const turn = turns[state.currentTurnIdx];
        if (turn) {
            if (!preserveXRange) {
                let rangeEnd = turn.end;
                // Include the straight after the turn until the next turn starts
                const nextTurn = turns[state.currentTurnIdx + 1];
                if (nextTurn) {
                    rangeEnd = nextTurn.start;
                } else if (state.trackData.lap_length) {
                    rangeEnd = state.trackData.lap_length;
                }
                const rangeStart = Math.max(0, turn.start - 20);
                state.globalTelemetryXRange = [rangeStart, rangeEnd];
                state._syncLastRange = [rangeStart, rangeEnd];
            }

            if (!preserveDistance) {
                // Move cursor on bottom slider to the start of that turn
                const turnStart = (turn.start !== undefined && turn.start !== null) ? turn.start : 0;
                state.playbackDistance = turnStart;
                state.currentTargetDist = turnStart;
                const slider = document.getElementById('distance-slider');
                const display = document.getElementById('distance-display');
                if (slider) slider.value = turnStart;
                if (display) display.textContent = Math.round(turnStart) + 'm';
                updateDistanceMarker(turnStart);
            }

            if (state.map && !preserveMapFocus) {
                focusMapOnTurn(state.currentTurnIdx);
            }
        }
    } else if (mode === 'time' && state.trackData && !preserveXRange) {
        state.globalTelemetryXRange = [0, state.trackData.lap_length];
    }
    
    renderLapList();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
        renderStatsPlots();
    }
    debouncedUpdateURL();
}

export function renderLapList() {
    const lapList = document.getElementById('lap-list');
    if (!lapList) return;
    updateSessionSelectorColors();
    renderGroupVisibilityControls();
    lapList.innerHTML = '';

    if (!state.allSessionsData || state.allSessionsData.length === 0) return;

    let allLaps = [];
    state.allSessionsData.forEach(session => {
        if (!session.laps) return;
        session.laps.forEach(lap => {
            if (lap.is_valid === false) return;
            allLaps.push({
                ...lap,
                sessionId: session.session_id,
                sessionName: session.session_name,
                lapId: `${session.session_id}-${lap.lap_num}`
            });
        });
    });

    allLaps.sort(compareLaps);

    if (allLaps.length === 0) {
        lapList.innerHTML = '<div style="padding: 1rem; text-align: center; opacity: 0.5;">No valid laps found</div>';
        return;
    }

    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];

    allLaps.forEach(lap => {
        try {
            const lapId = lap.lapId;
            const sessionColor = getSessionColor(lap.sessionId);

            const lapItem = document.createElement('div');
            lapItem.className = 'lap-item';
            lapItem.title = lap.sessionName || "";
            lapItem.onmouseenter = () => highlightLap(lapId, true);
            lapItem.onmouseleave = () => highlightLap(lapId, false);

            let timeLabel = lap.lap_time || "N/A";
            if (state.sortMode === 'turn') {
                const turnSelector = document.getElementById('turn-selector');
                const turnIdx = parseInt(turnSelector && turnSelector.value !== "" ? turnSelector.value : state.currentTurnIdx || 0);
                const t = getTurnTime(lap, turnIdx);
                timeLabel = t ? t.toFixed(3) + 's' : 'N/A';
            }

            let checkboxesHtml = '';
            activeGroups.forEach(g => {
                const sel = state.groupSelections[g];
                const isSelected = sel ? sel.has(lapId) : false;
                checkboxesHtml += `<input type="checkbox" id="chk-${g.toLowerCase()}-${lapId}" ${isSelected ? 'checked' : ''} style="cursor: pointer;" title="Group ${g}">`;
            });

            const firstG = activeGroups.length > 0 ? activeGroups[0].toLowerCase() : 'a';

            lapItem.innerHTML = `
                    <div style="display: flex; gap: 4px; align-items: center;">
                        ${checkboxesHtml}
                    </div>
                    <label for="chk-${firstG}-${lapId}" class="${lap.is_valid ? 'lap-valid' : 'lap-invalid'}" style="flex: 1; margin-left: 0.25rem;">
                        <span style="color: ${sessionColor}; font-weight: 600;">${lap.is_outlap ? 'Outlap' : `Lap ${lap.lap_num}`}</span>
                        <span class="lap-time">${timeLabel}</span>
                    </label>
                `;
                
            if (lapItem.querySelectorAll) {
                const checkboxes = lapItem.querySelectorAll('input[type="checkbox"]');
                checkboxes.forEach((chk, idx) => {
                    if (idx < activeGroups.length) {
                        chk.onchange = () => toggleLap(lapId, activeGroups[idx]);
                    }
                });
            } else if (lapItem.querySelector) {
                activeGroups.forEach(g => {
                    const chk = lapItem.querySelector(`#chk-${g.toLowerCase()}-${lapId}`);
                    if (chk) {
                        chk.onchange = () => toggleLap(lapId, g);
                    }
                });
            }
            
            lapList.appendChild(lapItem);
        } catch (e) {
            console.error("Error rendering lap item:", e, lap);
        }
    });
    updateSelectAllCheckboxes();
}

export function updateSelectAllCheckboxes() {
    const container = document.getElementById('select-all-groups-container');
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    const lapIds = Object.keys(state.lapPolylines);
    const totalLaps = (state.lapDataLookup && Object.keys(state.lapDataLookup).length > 0)
        ? Object.keys(state.lapDataLookup).length
        : lapIds.length;

    if (container) {
        const currentInputs = container.querySelectorAll('input[type="checkbox"]');
        if (currentInputs.length !== activeGroups.length) {
            let inputsHtml = '';
            activeGroups.forEach(g => {
                const color = getGroupColor(g);
                inputsHtml += `<input type="checkbox" id="chk-all-${g.toLowerCase()}" style="cursor: pointer; accent-color: ${color};" title="Select All ${g}">`;
            });
            container.innerHTML = `
                ${inputsHtml}
                <label style="font-size: 0.75rem; color: var(--text-secondary); cursor: pointer; font-weight: 600; text-transform: uppercase; margin-left: 0.2rem;">
                    All
                </label>
            `;
            initAllLapsHandlers();
        }
    }

    if (totalLaps === 0) return;

    activeGroups.forEach(group => {
        const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
        const master = document.getElementById(`chk-all-${group.toLowerCase()}`);
        if (master) {
            const checkedCount = selection.size;
            master.checked = checkedCount === totalLaps && totalLaps > 0;
            master.indeterminate = checkedCount > 0 && checkedCount < totalLaps;
        }
    });
}

export function toggleLap(lapId, group) {
    const chk = document.getElementById(`chk-${group.toLowerCase()}-${lapId}`);
    const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());

    if (chk) {
        if (chk.checked) {
            selection.add(lapId);
        } else {
            selection.delete(lapId);
        }
    } else {
        if (selection.has(lapId)) {
            selection.delete(lapId);
        } else {
            selection.add(lapId);
        }
    }

    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        updateLapVisibility(lapId);
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        updateLapVisibility(lapId);
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
        renderStatsPlots();
    }
    debouncedUpdateURL();
}

export function highlightLap(lapId, active) {
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    const isLapVisible = activeGroups.some(g => {
        const sel = state.groupSelections[g];
        const visMap = state.groupVisibilityMap && state.groupVisibilityMap[g];
        return sel && sel.has(lapId) && visMap;
    });
    
    const reallyActive = active && isLapVisible;

    // Map polyline highlighting and dimming
    const lapIds = Object.keys(state.lapPolylines);
    const refLap = getReferenceLap();
    const refLapId = state.fastestGroupALapId || (refLap && refLap.lapId ? refLap.lapId : (refLap && refLap.session_id && refLap.lap_num ? `${refLap.session_id}-${refLap.lap_num}` : null)) || state.fastestSelectedLapId;

    lapIds.forEach(id => {
        const polylines = state.lapPolylines[id];
        if (!polylines) return;

        const isCurrentLap = (id === lapId);
        const isRefLap = (id === refLapId);
        const defaultZIndex = (state.trajectoryColorMode === 'delta_t') ? (isRefLap ? 1 : 10) : 1;

        polylines.forEach(p => {
            const isHitArea = p.strokeOpacity === 0;
            if (!isHitArea) {
                if (reallyActive) {
                    if (isCurrentLap) {
                        p.setOptions({
                            strokeWeight: 8,
                            strokeOpacity: 1.0,
                            zIndex: 1000
                        });
                    } else {
                        p.setOptions({
                            strokeWeight: 2.5,
                            strokeOpacity: 0.25,
                            zIndex: 1
                        });
                    }
                } else {
                    // Reset to default style preserving zIndex hierarchy
                    const defaultOpacity = (state.trajectoryColorMode === 'time') ? 0.45 : 1.0;
                    const defaultWeight = (state.trajectoryColorMode === 'time') ? 2 : 4;
                    p.setOptions({
                        strokeWeight: defaultWeight,
                        strokeOpacity: defaultOpacity,
                        zIndex: defaultZIndex
                    });
                }
            }
        });
    });

    // Telemetry chart highlighting (violin plots in the right sidebar)
    const gd = document.getElementById('telemetry-chart');
    if (gd && gd._fullLayout && typeof Plotly !== 'undefined') {
        // Reset selection on all curves first
        Plotly.restyle(gd, { selectedpoints: [null] });

        if (reallyActive) {
            const speedPoints = state.lapToPlotIndices.speed[lapId] || [];
            const brakingPoints = state.lapToPlotIndices.braking[lapId] || [];
            const hoverPoints = [...speedPoints, ...brakingPoints];

            if (hoverPoints.length > 0) {
                const curvePoints = {};
                hoverPoints.forEach(p => {
                    if (!curvePoints[p.curveNumber]) {
                        curvePoints[p.curveNumber] = [];
                    }
                    curvePoints[p.curveNumber].push(p.pointNumber);
                });

                const curvesToUpdate = Object.keys(curvePoints).map(Number);
                const selectedpointsArrays = curvesToUpdate.map(c => curvePoints[c]);

                Plotly.restyle(gd, { selectedpoints: selectedpointsArrays }, curvesToUpdate);
            }
        }
    }

    // Bottom bar line plots highlighting
    const activeLapId = reallyActive ? lapId : null;
    if (typeof Plotly !== 'undefined' && state.bottomPlotIndices) {
        const bottomPlots = [];
        if (state.deltaPlotVisible) bottomPlots.push('plot-area-delta');
        if (state.speedPlotVisible) bottomPlots.push('plot-area-speed');
        if (state.activePlotChannels) {
            state.activePlotChannels.forEach(tab => {
                bottomPlots.push('plot-area-' + tab);
            });
        }

        bottomPlots.forEach(plotId => {
            highlightBottomPlotTraces(plotId, activeLapId);
        });
    }
}

function highlightBottomPlotTraces(plotId, activeLapId) {
    const gd = document.getElementById(plotId);
    if (!gd || !gd._fullLayout || !gd.data) return;
    setPlotHeatmapHighlightLap(gd, activeLapId);

    const hasRealTraces = gd.data.some(t => !(t && t.meta && t.meta.isHeatmapScaffold));
    if (!hasRealTraces) return;

    const indicesMap = state.bottomPlotIndices[plotId] || {};
    const targetIndices = indicesMap[activeLapId] || [];

    const numTraces = gd.data.length;
    const opacities = [];
    const widths = [];
    const colors = [];

    for (let i = 0; i < numTraces; i++) {
        const trace = gd.data[i];
        if (trace.originalColor === undefined && trace.line && trace.line.color) {
            trace.originalColor = trace.line.color;
        }
        if (trace.originalWidth === undefined && trace.line && trace.line.width) {
            trace.originalWidth = trace.line.width;
        }

        if (trace.meta && trace.meta.isHeatmapScaffold) {
            opacities.push(1.0);
            widths.push(trace.originalWidth !== undefined ? trace.originalWidth : 2.0);
            colors.push(trace.originalColor || (trace.line && trace.line.color));
            continue;
        }

        const isActiveTrace = targetIndices.includes(i);
        const isGroupB = (trace.line && trace.line.dash === 'dash') || (trace.name && trace.name.includes('(B)'));

        if (activeLapId === null) {
            opacities.push(1.0);
            widths.push(trace.originalWidth !== undefined ? trace.originalWidth : (isGroupB ? 1.5 : 2.0));
            colors.push(trace.originalColor || (trace.line && trace.line.color));
        } else if (isActiveTrace) {
            opacities.push(1.0);
            widths.push(isGroupB ? 3.0 : 3.25);
            colors.push(getBrightColor(trace.originalColor || (trace.line && trace.line.color)));
        } else {
            opacities.push(0.45);
            widths.push(isGroupB ? 1.2 : 1.5);
            colors.push(trace.originalColor || (trace.line && trace.line.color));
        }
    }

    Plotly.restyle(gd, {
        'opacity': opacities,
        'line.width': widths,
        'line.color': colors
    });
}

function getBrightColor(color) {
    if (typeof color !== 'string') return color;
    if (color.startsWith('rgba')) {
        return color.replace(/rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*[0-9.]+\s*\)/, 'rgba($1,$2,$3,1.0)');
    }
    return color;
}

export function getSortedLaps() {
    let allLaps = [];
    state.allSessionsData.forEach(session => {
        if (!session.laps) return;
        session.laps.forEach(lap => {
            if (lap.is_valid === false) return;
            allLaps.push({
                ...lap,
                sessionId: session.session_id,
                sessionName: session.session_name,
                lapId: `${session.session_id}-${lap.lap_num}`
            });
        });
    });

    allLaps.sort(compareLaps);
    return allLaps;
}

export function clearSelection(group) {
    const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
    selection.clear();
    
    document.querySelectorAll(`#lap-list input`).forEach(chk => {
        if (chk.id.startsWith(`chk-${group.toLowerCase()}-`)) {
            chk.checked = false;
        }
    });
    
    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
        renderStatsPlots();
    }
    debouncedUpdateURL();
}

export function selectLapsByCriteria(group, type, value, targetSessionId = null, additive = false) {
    const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
    let lapsToSelectFrom = getSortedLaps();
    if (targetSessionId) {
        lapsToSelectFrom = lapsToSelectFrom.filter(l => l.sessionId === targetSessionId);
    }
    const totalCount = lapsToSelectFrom.length;

    let countToSelect = 0;
    if (type === 'count') {
        countToSelect = Math.min(value, totalCount);
    } else if (type === 'percent') {
        countToSelect = Math.min(Math.ceil(totalCount * value), totalCount);
    } else if (type === 'all') {
        countToSelect = totalCount;
    } else if (type === 'clear') {
        countToSelect = 0;
    }

    if (!additive) {
        if (targetSessionId && type === 'clear') {
            // Clearing only this session's laps from the group
            lapsToSelectFrom.forEach(l => selection.delete(l.lapId));
        } else {
            // Default replace: clear group selection
            selection.clear();
        }
    } else {
        // Additive: remove any existing laps for targetSessionId first to refresh selection
        if (targetSessionId) {
            lapsToSelectFrom.forEach(l => selection.delete(l.lapId));
        }
    }

    for (let i = 0; i < countToSelect; i++) {
        selection.add(lapsToSelectFrom[i].lapId);
    }

    document.querySelectorAll(`#lap-list input`).forEach(chk => {
        if (chk.id.startsWith(`chk-${group.toLowerCase()}-`)) {
            const lapId = chk.id.replace(`chk-${group.toLowerCase()}-`, '');
            chk.checked = selection.has(lapId);
        }
    });

    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        updateTelemetryPlots(state.currentTargetDist);
        renderExpandablePlots();
        renderStatsPlots();
    }
    debouncedUpdateURL();
}

export function showSelectionMenu(e, group) {
    const existing = document.getElementById('lap-selection-menu');
    if (existing) existing.remove();

    const menu = document.createElement('div');
    menu.id = 'lap-selection-menu';
    menu.className = `lap-selection-menu group-${group.toLowerCase()} multi-session`;

    // 1. All Sessions section
    const allSec = document.createElement('div');
    allSec.className = 'menu-section';
    allSec.innerHTML = `<div class="menu-section-header"><span>All Sessions</span></div>`;

    const allBtnRow = document.createElement('div');
    allBtnRow.className = 'menu-btn-row';

    const allPresets = [
        { label: 'Top 1', type: 'count', value: 1 },
        { label: 'Top 3', type: 'count', value: 3 },
        { label: '50%', type: 'percent', value: 0.50 },
        { label: '75%', type: 'percent', value: 0.75 },
        { label: 'All', type: 'all', value: 1 },
        { label: 'Clear All', type: 'clear', value: 0, isClear: true }
    ];

    allPresets.forEach(preset => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = preset.label;
        if (preset.isClear) btn.className = 'btn-clear';
        btn.onclick = (btnEv) => {
            selectLapsByCriteria(group, preset.type, preset.value, null, btnEv.shiftKey);
            menu.remove();
        };
        allBtnRow.appendChild(btn);
    });
    allSec.appendChild(allBtnRow);
    menu.appendChild(allSec);

    // 2. Sections per session
    const sessions = state.allSessionsData || [];
    const hasMultipleDrivers = new Set(sessions.map(s => s.driver_name).filter(Boolean)).size > 1;
    sessions.forEach(session => {
        const sId = session.session_id;
        const sColor = getSessionColor(sId);
        let sName = session.session_name || sId;
        if (session.driver_name && (hasMultipleDrivers || !sName.toLowerCase().includes(session.driver_name.toLowerCase()))) {
            if (!sName.toLowerCase().includes(session.driver_name.toLowerCase())) {
                sName = `${sName} (${session.driver_name})`;
            }
        }
        if (session.session_start_datetime && session.session_start_datetime.includes(' ')) {
            const timePart = session.session_start_datetime.split(' ')[1];
            if (timePart && !sName.includes(timePart)) {
                sName = `${timePart} ${sName}`;
            }
        }

        const sec = document.createElement('div');
        sec.className = 'menu-section';

        const header = document.createElement('div');
        header.className = 'menu-section-header';
        header.innerHTML = `
            <span class="session-dot" style="background: ${sColor};"></span>
            <span style="color: ${sColor}; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${escHtml(sName)}</span>
        `;
        sec.appendChild(header);

        const btnRow = document.createElement('div');
        btnRow.className = 'menu-btn-row';

        const sessPresets = [
            { label: 'Top 1', type: 'count', value: 1 },
            { label: 'Top 3', type: 'count', value: 3 },
            { label: '50%', type: 'percent', value: 0.50 },
            { label: '75%', type: 'percent', value: 0.75 },
            { label: 'All', type: 'all', value: 1 },
            { label: 'Clear', type: 'clear', value: 0, isClear: true }
        ];

        sessPresets.forEach(preset => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.textContent = preset.label;
            if (preset.isClear) btn.className = 'btn-clear';
            btn.onclick = (btnEv) => {
                selectLapsByCriteria(group, preset.type, preset.value, sId, btnEv.shiftKey);
                menu.remove();
            };
            btnRow.appendChild(btn);
        });
        sec.appendChild(btnRow);
        menu.appendChild(sec);
    });

    const hint = document.createElement('div');
    hint.className = 'menu-hint';
    hint.textContent = 'Shift+click to add to selection';
    menu.appendChild(hint);

    document.body.appendChild(menu);

    const rect = e.target.getBoundingClientRect();
    const scrollX = typeof window !== 'undefined' ? (window.scrollX || window.pageXOffset || 0) : 0;
    const scrollY = typeof window !== 'undefined' ? (window.scrollY || window.pageYOffset || 0) : 0;
    const winWidth = typeof window !== 'undefined' ? window.innerWidth : 1200;

    let left = scrollX + rect.left;
    let top = scrollY + rect.bottom + 6;
    const menuWidth = 300;

    if (left + menuWidth > winWidth - 10) {
        left = Math.max(10, winWidth - menuWidth - 10 + scrollX);
    }

    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;

    const outsideClickListener = (event) => {
        if (!menu.contains(event.target) && event.target !== e.target) {
            menu.remove();
            if (typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
                document.removeEventListener('click', outsideClickListener);
            }
        }
    };

    setTimeout(() => {
        if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
            document.addEventListener('click', outsideClickListener);
        }
    }, 10);
}

export function initAllLapsHandlers() {
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    activeGroups.forEach(group => {
        const chk = document.getElementById(`chk-all-${group.toLowerCase()}`);
        if (!chk || chk._bound || typeof chk.addEventListener !== 'function') return;
        chk._bound = true;
        
        chk.addEventListener('click', (e) => {
            e.preventDefault();
            const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
            const totalLaps = (state.lapDataLookup && Object.keys(state.lapDataLookup).length > 0)
                ? Object.keys(state.lapDataLookup).length
                : Object.keys(state.lapPolylines || {}).length;
            if (totalLaps === 0) return;
            if (selection.size === totalLaps) {
                clearSelection(group);
            } else {
                showSelectionMenu(e, group);
            }
        });
    });
}

export function toggleAllLaps(group) {
    const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
    const totalLaps = (state.lapDataLookup && Object.keys(state.lapDataLookup).length > 0)
        ? Object.keys(state.lapDataLookup).length
        : Object.keys(state.lapPolylines || {}).length;
    if (selection.size === totalLaps) {
        clearSelection(group);
    } else {
        selectLapsByCriteria(group, 'all', 1);
    }
}

export function syncAllLapVisibilities() {
    const candidateLapIds = new Set(Object.keys(state.lapPolylines || {}));
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
    activeGroups.forEach(g => {
        const visMap = state.isGroupVisible ? state.isGroupVisible(g, 'map') : (state.groupVisibilityMap && state.groupVisibilityMap[g]);
        if (visMap) {
            const sel = mapSelections && mapSelections[g];
            if (sel) {
                sel.forEach(id => candidateLapIds.add(id));
            }
        }
    });
    candidateLapIds.forEach(lapId => updateLapVisibility(lapId));
    refreshActiveCursorOverlays();
}

export function updateLapVisibility(lapId) {
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
    const isVisible = activeGroups.some(g => {
        const sel = mapSelections && mapSelections[g];
        const visMap = state.isGroupVisible ? state.isGroupVisible(g, 'map') : (state.groupVisibilityMap && state.groupVisibilityMap[g]);
        return Boolean(sel && sel.has(lapId) && visMap);
    });

    if (isVisible) {
        if (!state.lapPolylines || !state.lapPolylines[lapId]) {
            createLapPolylines(lapId);
        }
        if (state.lapPolylines && state.lapPolylines[lapId]) {
            const refLap = getReferenceLap();
            const refLapId = state.fastestGroupALapId || (refLap && refLap.lapId ? refLap.lapId : (refLap && refLap.session_id && refLap.lap_num ? `${refLap.session_id}-${refLap.lap_num}` : null)) || state.fastestSelectedLapId;
            const isRefLap = (lapId === refLapId);
            const zIndex = (state.trajectoryColorMode === 'delta_t') ? (isRefLap ? 1 : 10) : 1;
            const targetMap = state.map || null;

            state.lapPolylines[lapId].forEach(p => {
                const isHitArea = p.strokeOpacity === 0;
                if (!isHitArea && typeof p.setOptions === 'function') {
                    if (p.zIndex !== zIndex) {
                        p.setOptions({ zIndex: zIndex });
                    }
                }
                if (typeof p.getMap === 'function') {
                    if (p.getMap() !== targetMap) {
                        p.setMap(targetMap);
                    }
                } else if (typeof p.setMap === 'function') {
                    p.setMap(targetMap);
                }
            });
        }
    } else {
        if (state.lapPolylines && state.lapPolylines[lapId]) {
            state.lapPolylines[lapId].forEach(p => {
                if (p && typeof p.setMap === 'function') {
                    p.setMap(null);
                }
            });
            delete state.lapPolylines[lapId];
        }
    }
}

export function toggleGroupVisibility(group) {
    const cur = state.isGroupVisible ? state.isGroupVisible(group) : (group === 'A' ? state.groupAVisible : state.groupBVisible);
    state.setGroupVisible(group, !cur);

    updateVisibilityIcons();

    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        renderExpandablePlots();
        updateTelemetryPlots(state.currentTargetDist);
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    }

    debouncedUpdateURL();
}

export function updateVisibilityIcons() {
    const eyeEnabled = '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>';
    const eyeDisabled = '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>';

    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    activeGroups.forEach(group => {
        const btn = document.getElementById(`btn-vis-${group.toLowerCase()}`);
        if (btn) {
            const isVisible = state.isGroupVisible ? state.isGroupVisible(group) : (group === 'A' ? state.groupAVisible : state.groupBVisible);
            const svg = btn.querySelector('svg');
            if (svg) svg.innerHTML = isVisible ? eyeEnabled : eyeDisabled;
            btn.style.opacity = isVisible ? '1' : '0.4';
        }
    });
}

export function renderGroupVisibilityControls() {
    const container = document.getElementById('group-visibility-container');
    if (!container) return;
    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    container.innerHTML = '';

    const eyeEnabled = '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>';
    const eyeDisabled = '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>';

    activeGroups.forEach(group => {
        const color = getGroupColor(group);
        const isVisible = state.isGroupVisible ? state.isGroupVisible(group) : (group === 'A' ? state.groupAVisible : state.groupBVisible);

        const btn = document.createElement('div');
        btn.id = `btn-vis-${group.toLowerCase()}`;
        btn.className = 'group-visibility-btn';
        btn.title = `Toggle Group ${group} Visibility`;
        btn.style.color = color;
        btn.style.opacity = isVisible ? '1' : '0.4';
        btn.innerHTML = `
            <span style="font-size: 0.75rem; font-weight: 800;">${group}</span>
            <svg class="vis-icon" width="14" height="14" viewBox="0 0 24 24" fill="none"
                stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                ${isVisible ? eyeEnabled : eyeDisabled}
            </svg>
        `;
        btn.onclick = () => toggleGroupVisibility(group);
        container.appendChild(btn);
    });
}

export function toggleGroupManagementPopup(event) {
    if (event) event.stopPropagation();
    const popup = document.getElementById('group-management-popup');
    if (!popup) return;
    const isHidden = popup.style.display === 'none' || !popup.style.display;
    if (isHidden) {
        renderGroupManagementPopup();
        popup.style.display = 'flex';
        const closeHandler = (e) => {
            if (!popup.contains(e.target) && e.target.id !== 'btn-group-settings' && !e.target.closest('#btn-group-settings')) {
                popup.style.display = 'none';
                document.removeEventListener('click', closeHandler);
            }
        };
        setTimeout(() => document.addEventListener('click', closeHandler), 10);
    } else {
        popup.style.display = 'none';
    }
}

export function renderGroupManagementPopup() {
    const popup = document.getElementById('group-management-popup');
    if (!popup) return;

    popup.innerHTML = `
        <div class="group-management-header">
            <span>Groups</span>
        </div>
        <div class="group-management-list" id="group-management-list"></div>
        <button type="button" class="group-add-btn" id="btn-add-group">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                <line x1="12" y1="5" x2="12" y2="19"></line>
                <line x1="5" y1="12" x2="19" y2="12"></line>
            </svg>
            Add Group
        </button>
    `;

    const list = popup.querySelector('#group-management-list');
    state.groups.forEach(group => {
        const color = getGroupColor(group);

        const row = document.createElement('div');
        row.className = 'group-management-row';
        row.innerHTML = `
            <div class="group-row-left">
                <span class="group-badge-dot" style="background: ${color};"></span>
                <span class="group-row-name" style="color: ${color};">Group ${group}</span>
            </div>
            <div class="group-row-actions">
                ${group !== 'A' ? `
                <button type="button" class="group-row-delete-btn" title="Delete Group ${group}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <polyline points="3 6 5 6 21 6"></polyline>
                        <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                    </svg>
                </button>` : ''}
            </div>
        `;

        const delBtn = row.querySelector('.group-row-delete-btn');
        if (delBtn) {
            delBtn.onclick = () => deleteGroup(group);
        }

        list.appendChild(row);
    });

    const addBtn = popup.querySelector('#btn-add-group');
    if (addBtn) {
        addBtn.onclick = () => addGroup();
    }
}

export function addGroup() {
    for (let c = 65; c <= 90; c++) {
        const letter = String.fromCharCode(c);
        if (!state.groups.includes(letter)) {
            state.groups.push(letter);
            if (state.groupSelectionsMap) state.groupSelectionsMap[letter] = new Set();
            if (state.groupSelectionsStats) state.groupSelectionsStats[letter] = new Set();
            state.groupSelections[letter] = new Set();
            state.groupVisibilityMap[letter] = true;
            state.groupVisibilityStats[letter] = true;
            state.groupEnabled[letter] = true;
            break;
        }
    }
    renderGroupVisibilityControls();
    renderGroupManagementPopup();
    renderLapList();
    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateTelemetryPlots(state.currentTargetDist);
    }
    debouncedUpdateURL();
}

export function deleteGroup(group) {
    if (group === 'A') return;
    const idx = state.groups.indexOf(group);
    if (idx !== -1) {
        state.groups.splice(idx, 1);
        if (state.groupSelectionsMap) delete state.groupSelectionsMap[group];
        if (state.groupSelectionsStats) delete state.groupSelectionsStats[group];
        delete state.groupSelections[group];
        delete state.groupVisibilityMap[group];
        delete state.groupVisibilityStats[group];
        delete state.groupEnabled[group];
    }
    renderGroupVisibilityControls();
    renderGroupManagementPopup();
    renderLapList();
    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        renderExpandablePlots();
        updateTelemetryPlots(state.currentTargetDist);
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        renderExpandablePlots();
        renderStatsPlots();
        updateTelemetryPlots(state.currentTargetDist);
    }
    debouncedUpdateURL();
}

export function toggleGroupEnabled(group, enabled) {
    state.groupEnabled[group] = enabled;
    renderGroupVisibilityControls();
    renderGroupManagementPopup();
    renderLapList();
    updateSelectAllCheckboxes();
    if (state.activeTab === 'map') {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        renderExpandablePlots();
        updateTelemetryPlots(state.currentTargetDist);
    } else if (state.activeTab === 'stats') {
        renderStatsPlots();
    } else {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        renderExpandablePlots();
        renderStatsPlots();
    }
    debouncedUpdateURL();
}

export function updateFastestSelectedLap() {
    let fastest = null;
    let fastestId = null;
    let minTime = Infinity;

    let fastestA = null;
    let fastestIdA = null;
    let minTimeA = Infinity;

    const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
    const selectedIds = new Set();
    activeGroups.forEach(g => {
        if (mapSelections && mapSelections[g]) {
            mapSelections[g].forEach(id => selectedIds.add(id));
        }
    });

    const turnSelector = document.getElementById('turn-selector');
    const turnIdx = parseInt(turnSelector && turnSelector.value !== "" ? turnSelector.value : state.currentTurnIdx || 0);

    selectedIds.forEach(id => {
        const lap = state.lapDataLookup ? state.lapDataLookup[id] : null;
        if (lap) {
            let t;
            if (state.sortMode === 'turn') {
                t = getTurnTime(lap, turnIdx);
            } else {
                t = parseLapTime(lap.lap_time);
            }
            
            if (t !== null && !isNaN(t)) {
                if (t < minTime) {
                    minTime = t;
                    fastest = lap;
                    fastestId = id;
                }
                if (mapSelections && mapSelections.A && mapSelections.A.has(id) && t < minTimeA) {
                    minTimeA = t;
                    fastestA = lap;
                    fastestIdA = id;
                }
            }
        }
    });

    // Pick the first lap in Group A based on the current sorting criteria
    let firstA = null;
    let firstIdA = null;
    if (typeof getSortedLaps === 'function' && state.allSessionsData && state.allSessionsData.length > 0) {
        const sorted = getSortedLaps();
        for (const l of sorted) {
            if (mapSelections && mapSelections.A && mapSelections.A.has(l.lapId)) {
                firstIdA = l.lapId;
                firstA = state.lapDataLookup ? (state.lapDataLookup[l.lapId] || l) : l;
                break;
            }
        }
    }

    state.fastestGroupALap = firstA || fastestA;
    state.fastestGroupALapId = firstIdA || fastestIdA;
    state.fastestSelectedLap = fastest;
    state.fastestSelectedLapId = fastestId;

    if ((state.trajectoryColorMode === 'delta_t' || state.trajectoryColorMode === 'time') && state.activeTab === 'map') {
        updateAllPolylineColors();
    }
}

export function togglePlay() {
    state.isPlaying = !state.isPlaying;
    const playIcon = document.getElementById('play-icon');
    const pauseIcon = document.getElementById('pause-icon');
    const btn = document.getElementById('play-pause-btn');

    if (state.isPlaying) {
        playIcon.style.display = 'none';
        pauseIcon.style.display = 'block';
        btn.classList.add('playing');
        
        const slider = document.getElementById('distance-slider');
        if (slider) state.playbackDistance = parseFloat(slider.value);
        
        state.lastTimestamp = null;
        if (state.animationFrameId) cancelAnimationFrame(state.animationFrameId);
        state.animationFrameId = requestAnimationFrame(animateSlider);
    } else {
        playIcon.style.display = 'block';
        pauseIcon.style.display = 'none';
        btn.classList.remove('playing');
        if (state.animationFrameId) {
            cancelAnimationFrame(state.animationFrameId);
            state.animationFrameId = null;
        }
        state.lastTimestamp = null;
    }
}

export function setPlaybackSpeed(speed) {
    state.playbackSpeed = speed;
    document.querySelectorAll('.speed-option').forEach(opt => {
        opt.classList.remove('active');
        if (parseFloat(opt.textContent) === speed) {
            opt.classList.add('active');
        }
    });
    document.getElementById('speed-popup').style.display = 'none';

    const btn = document.getElementById('play-pause-btn');
    btn.title = `Play/Pause (Current speed: ${speed}x)`;
}

export function toggleDeltaPlot() {
    state.deltaPlotVisible = !state.deltaPlotVisible;
    updateExpandablePlotsVisibility();
    debouncedUpdateURL();
}

export function toggleSpeedPlot() {
    state.speedPlotVisible = !state.speedPlotVisible;
    updateExpandablePlotsVisibility();
    debouncedUpdateURL();
}

export function maybeNavigateToSessionUrl(data) {
    if (!data || typeof data !== 'object') return false;
    const rawTarget = data.sessionUrl || data.url;
    if (!rawTarget || typeof rawTarget !== 'string') return false;
    if (typeof window === 'undefined' || !window.location) return false;

    const currentOrigin = window.location.origin || 'http://localhost';
    let parsedTarget;
    try {
        parsedTarget = new URL(rawTarget, currentOrigin);
    } catch {
        return false;
    }

    if ((parsedTarget.protocol !== 'http:' && parsedTarget.protocol !== 'https:') || parsedTarget.origin !== currentOrigin) {
        return false;
    }

    const currentPathname = window.location.pathname || '';
    const currentParams = new URLSearchParams(window.location.search || '');
    const normalizePath = (p) => {
        const stripped = String(p || '').replace(/\/+$/, '') || '/';
        try {
            return decodeURIComponent(stripped);
        } catch {
            return stripped;
        }
    };

    const pathDiffers = Boolean(
        parsedTarget.pathname && normalizePath(parsedTarget.pathname) !== normalizePath(currentPathname)
    );

    if (!pathDiffers) {
        return false;
    }

    // Preserve companion connection parameters across session navigation
    ['companion', 'ws', 'ws_port', 'ws_url'].forEach((paramKey) => {
        if (currentParams.has(paramKey) && !parsedTarget.searchParams.has(paramKey)) {
            parsedTarget.searchParams.set(paramKey, currentParams.get(paramKey));
        }
    });
    if (data.study !== undefined && !parsedTarget.searchParams.has('study')) {
        if (data.study) parsedTarget.searchParams.set('study', String(data.study));
    }
    if (data.overlays !== undefined && !parsedTarget.searchParams.has('overlays')) {
        const ovStr = Array.isArray(data.overlays) ? data.overlays.join(',') : String(data.overlays || '');
        if (ovStr) parsedTarget.searchParams.set('overlays', ovStr);
    }
    if (data.lapsA !== undefined && !parsedTarget.searchParams.has('lapsA')) {
        const la = Array.isArray(data.lapsA) ? data.lapsA.join(',') : String(data.lapsA || '');
        if (la) parsedTarget.searchParams.set('lapsA', la);
    }
    if (data.lapsB !== undefined && !parsedTarget.searchParams.has('lapsB')) {
        const lb = Array.isArray(data.lapsB) ? data.lapsB.join(',') : String(data.lapsB || '');
        if (lb) parsedTarget.searchParams.set('lapsB', lb);
    }
    if (data.dist !== undefined && data.dist !== null && !parsedTarget.searchParams.has('dist')) {
        parsedTarget.searchParams.set('dist', String(data.dist));
    }
    if (data.turn !== undefined && data.turn !== null && data.turn !== '' && !parsedTarget.searchParams.has('turn')) {
        const tIdx = parseInt(data.turn, 10);
        if (!isNaN(tIdx) && tIdx >= 0) parsedTarget.searchParams.set('turn', String(tIdx));
    }
    if (data.plots !== undefined && !parsedTarget.searchParams.has('plots')) {
        const pl = Array.isArray(data.plots) ? data.plots.join(',') : String(data.plots || '');
        if (pl) {
            const list = pl.split(',').map(s => s.trim().toLowerCase()).filter(Boolean);
            if (list.includes('delta')) parsedTarget.searchParams.set('delta', '1');
            if (list.includes('speed')) parsedTarget.searchParams.set('speed', '1');
            const extras = list.filter(x => x !== 'delta' && x !== 'speed');
            if (extras.length > 0) parsedTarget.searchParams.set('plots', extras.join(','));
        }
    }

    const finalUrl = `${parsedTarget.pathname}${parsedTarget.search}${parsedTarget.hash}`;

    if (typeof window.location.assign === 'function') {
        window.location.assign(finalUrl);
    } else {
        window.location.href = finalUrl;
    }
    return true;
}

function resolveRequestedLapsToSet(val) {
    const out = new Set();
    if (!val || val === 'none') return out;
    const arr = Array.isArray(val) ? val : String(val).split(',');
    const requested = new Set(arr.map(s => String(s).trim()).filter(Boolean));
    if (requested.size === 0) return out;
    if (state.allSessionsData && state.allSessionsData.length > 0) {
        state.allSessionsData.forEach((session, sIdx) => {
            if (!session.laps) return;
            session.laps.forEach(lap => {
                const lapId = `${session.session_id}-${lap.lap_num}`;
                if (matchesRequestedLap(requested, lapId, session, lap, sIdx)) {
                    out.add(lapId);
                }
            });
        });
    } else {
        requested.forEach(id => out.add(id));
    }
    return out;
}

function setsEqual(a, b) {
    const sa = a || new Set();
    const sb = b || new Set();
    if (sa.size !== sb.size) return false;
    for (const item of sa) {
        if (!sb.has(item)) return false;
    }
    return true;
}

function snapshotGroupSelections(mapObj) {
    const snap = new Map();
    if (!mapObj || typeof mapObj !== 'object') return snap;
    Object.keys(mapObj).forEach(k => {
        snap.set(k, new Set(mapObj[k] || []));
    });
    return snap;
}

function ensureGroupState(groupId) {
    if (!state.groups) state.groups = [];
    if (!state.groups.includes(groupId)) state.groups.push(groupId);
    if (!state.groupSelectionsMap) state.groupSelectionsMap = {};
    if (!state.groupSelectionsMap[groupId]) state.groupSelectionsMap[groupId] = new Set();
    if (!state.groupSelectionsStats) state.groupSelectionsStats = {};
    if (!state.groupSelectionsStats[groupId]) state.groupSelectionsStats[groupId] = new Set();
    if (!state.groupVisibilityMap) state.groupVisibilityMap = {};
    if (state.groupVisibilityMap[groupId] === undefined) state.groupVisibilityMap[groupId] = true;
    if (!state.groupVisibilityStats) state.groupVisibilityStats = {};
    if (state.groupVisibilityStats[groupId] === undefined) state.groupVisibilityStats[groupId] = true;
    if (!state.groupEnabled) state.groupEnabled = {};
    if (state.groupEnabled[groupId] === undefined) state.groupEnabled[groupId] = true;
}

function removeGroupState(groupId) {
    if (state.groupSelectionsMap) delete state.groupSelectionsMap[groupId];
    if (state.groupSelectionsStats) delete state.groupSelectionsStats[groupId];
    if (state.groupVisibilityMap) delete state.groupVisibilityMap[groupId];
    if (state.groupVisibilityStats) delete state.groupVisibilityStats[groupId];
    if (state.groupEnabled) delete state.groupEnabled[groupId];
}

function collapseGroupsTo(targetGroupIds) {
    const kept = (targetGroupIds && targetGroupIds.length > 0) ? targetGroupIds : ['A'];
    const keptSet = new Set(kept);
    const existing = Array.isArray(state.groups) ? [...state.groups] : [];
    existing.forEach(g => {
        if (!keptSet.has(g)) removeGroupState(g);
    });
    if (state.groupSelectionsMap) {
        Object.keys(state.groupSelectionsMap).forEach(g => {
            if (!keptSet.has(g)) delete state.groupSelectionsMap[g];
        });
    }
    if (state.groupSelectionsStats) {
        Object.keys(state.groupSelectionsStats).forEach(g => {
            if (!keptSet.has(g)) delete state.groupSelectionsStats[g];
        });
    }
    state.groups = [...kept];
    kept.forEach(ensureGroupState);
}

function mergeSessionUrlQueryFallbacks(rawData) {
    const rawTarget = rawData.sessionUrl || rawData.url;
    if (!rawTarget || typeof rawTarget !== 'string' || typeof window === 'undefined' || !window.location) {
        return rawData;
    }
    let parsedTarget;
    try {
        parsedTarget = new URL(rawTarget, window.location.origin || 'http://localhost');
    } catch {
        return rawData;
    }
    if (!parsedTarget.search) return rawData;

    const merged = { ...rawData };
    const sp = parsedTarget.searchParams;
    const fillIfUndef = (key, paramName = key) => {
        if (merged[key] === undefined && sp.has(paramName)) {
            merged[key] = sp.get(paramName);
        }
    };
    fillIfUndef('tab');
    fillIfUndef('rtab');
    fillIfUndef('dist');
    fillIfUndef('xlim');
    fillIfUndef('focusRange');
    fillIfUndef('mapRange');
    fillIfUndef('turn');
    fillIfUndef('laps');
    fillIfUndef('lapsA');
    fillIfUndef('lapsB');
    fillIfUndef('slapsA');
    fillIfUndef('slapsB');
    fillIfUndef('plots');
    fillIfUndef('plot');
    fillIfUndef('tcol');
    fillIfUndef('mapType');
    fillIfUndef('study');
    fillIfUndef('overlays');
    fillIfUndef('groups');
    fillIfUndef('resetGroups');
    if (merged.plots === undefined && merged.plot === undefined && (sp.has('speed') || sp.has('delta'))) {
        const parts = [];
        if (sp.get('delta') === '1') parts.push('delta');
        if (sp.get('speed') === '1') parts.push('speed');
        merged.plots = parts.join(',') || 'none';
    }
    return merged;
}

export function handleReportTriggerAction(rawData) {
    if (!rawData) return;

    if (maybeNavigateToSessionUrl(rawData)) {
        return;
    }

    const data = mergeSessionUrlQueryFallbacks(rawData);

    const hasDistField = data.dist !== undefined && data.dist !== null && data.dist !== '';
    const parsedDist = hasDistField ? parseFloat(data.dist) : NaN;
    const hasExplicitDist = Number.isFinite(parsedDist);

    const isCenterMapCoords = Boolean(data.centerMap && typeof data.centerMap === 'object' && !Array.isArray(data.centerMap));
    const rangeData = data.xlim || data.range || data.plotRange;
    const mapRangeData = data.mapRange || data.mapFocus || (!isCenterMapCoords ? data.centerMap : null) || data.focusMap;
    const focusRangeData = data.focusRange || data.zoomRange;

    const hasExplicitCoords = (data.lat !== undefined && data.lng !== undefined) || isCenterMapCoords;
    const hasExplicitXRange = Boolean(rangeData || focusRangeData);
    const hasExplicitMapFocus = Boolean(mapRangeData || focusRangeData || hasExplicitCoords);
    const hasGroupConfig = Boolean(data.resetGroups || data.groups !== undefined || data.statsGroups !== undefined);
    const hasExplicitLaps = Boolean(
        hasGroupConfig ||
        data.laps !== undefined || data.lapsA !== undefined || data.lapsB !== undefined ||
        data.slapsA !== undefined || data.slapsB !== undefined
    );
    const hasExplicitPlots = (data.plots !== undefined || data.plot !== undefined);
    const tcolMode = data.tcol || data.trajectoryColor;
    const isReportMode = Boolean(typeof window !== 'undefined' && window.KART_CONFIG && window.KART_CONFIG.isReportMode);
    const preserveTrajectoryColor = Boolean(
        tcolMode ||
        (isReportMode && state.trajectoryColorMode && (hasExplicitLaps || hasExplicitDist || hasExplicitXRange || hasExplicitMapFocus))
    );

    // Resolve 0-indexed turn index
    let resolvedTurnIdx = null;
    if (data.turn !== undefined && data.turn !== null && data.turn !== '') {
        const turnIdx = parseInt(data.turn, 10);
        if (!isNaN(turnIdx) && turnIdx >= 0) {
            resolvedTurnIdx = turnIdx;
        }
    }

    const parseRangeBounds = (val) => {
        if (Array.isArray(val) && val.length === 2) {
            const a = parseFloat(val[0]);
            const b = parseFloat(val[1]);
            if (Number.isFinite(a) && Number.isFinite(b)) return [Math.min(a, b), Math.max(a, b)];
        } else if (typeof val === 'string' && val.includes(',')) {
            const parts = val.split(',').map(s => parseFloat(s.trim()));
            if (parts.length === 2 && Number.isFinite(parts[0]) && Number.isFinite(parts[1])) {
                return [Math.min(parts[0], parts[1]), Math.max(parts[0], parts[1])];
            }
        }
        return null;
    };

    const parsedRangeBounds = rangeData ? parseRangeBounds(rangeData) : null;
    let fallbackOutOfTurnMapRange = null;
    if (resolvedTurnIdx !== null && !hasExplicitMapFocus && state.trackData && Array.isArray(state.trackData.turns)) {
        const turn = state.trackData.turns[resolvedTurnIdx];
        if (turn) {
            const turnStart = (turn.start !== undefined && turn.start !== null) ? turn.start : 0;
            const nextTurn = state.trackData.turns[resolvedTurnIdx + 1];
            const turnEnd = (nextTurn && nextTurn.start !== undefined && nextTurn.start !== null)
                ? nextTurn.start
                : ((turn.end !== undefined && turn.end !== null) ? turn.end : turnStart);
            if (parsedRangeBounds) {
                const [rMin, rMax] = parsedRangeBounds;
                if (rMax < turnStart - 30 || rMin > turnEnd + 30) {
                    fallbackOutOfTurnMapRange = [rMin, rMax];
                }
            } else if (hasExplicitDist && (parsedDist < turnStart - 30 || parsedDist > turnEnd + 30)) {
                fallbackOutOfTurnMapRange = [Math.max(0, parsedDist - 40), parsedDist + 40];
            }
        }
    }
    const effectivePreserveMapFocus = hasExplicitMapFocus || Boolean(fallbackOutOfTurnMapRange);

    // Snapshot state for diffing before applying batched mutations
    const prevTab = state.activeTab;
    const prevRightTab = state.activeRightTab;
    const prevTurnIdx = state.currentTurnIdx;
    const prevSortMode = state.sortMode;
    const prevGroups = Array.isArray(state.groups) ? [...state.groups] : ['A', 'B'];
    const prevMapSel = snapshotGroupSelections(state.groupSelectionsMap || state.groupSelections);
    const prevMapVis = { ...(state.groupVisibilityMap || {}) };
    const prevStatsSel = snapshotGroupSelections(state.groupSelectionsStats);
    const prevStatsVis = { ...(state.groupVisibilityStats || {}) };
    const prevDeltaVisible = Boolean(state.deltaPlotVisible);
    const prevSpeedVisible = Boolean(state.speedPlotVisible);
    const prevPlotChannels = new Set(state.activePlotChannels || []);
    const prevXRange = Array.isArray(state.globalTelemetryXRange) ? [...state.globalTelemetryXRange] : null;
    const prevTcol = state.trajectoryColorMode;

    // 1. Switch tab only if it actually changed
    const targetTab = data.tab || (resolvedTurnIdx !== null ? 'map' : null);
    const tabChanged = Boolean(targetTab && targetTab !== prevTab);
    if (tabChanged) {
        showTab(targetTab);
    }

    // 2. Turn selection (in-memory state update; focus/render deferred to single batched pass)
    let needTurnMapFocus = false;
    let turnDefaultDist = null;
    if (resolvedTurnIdx !== null) {
        const turns = state.trackData && state.trackData.turns ? state.trackData.turns : [];
        if (resolvedTurnIdx < turns.length) {
            state.currentTurnIdxMap = resolvedTurnIdx;
            state.currentTurnIdx = resolvedTurnIdx;
            state.sortModeMap = 'turn';
            state.sortMode = 'turn';
            const turnSelector = typeof document !== 'undefined' ? document.getElementById('turn-selector') : null;
            if (turnSelector) turnSelector.value = resolvedTurnIdx;
            updateSortUI();

            const turn = turns[resolvedTurnIdx];
            if (!hasExplicitLaps && state.allSessionsData) {
                const turnLaps = [];
                state.allSessionsData.forEach(session => {
                    if (!session.laps) return;
                    session.laps.forEach(lap => {
                        if (lap.is_valid === false) return;
                        const t = getTurnTime(lap, resolvedTurnIdx);
                        if (t !== null && t !== undefined && t > 0.5 && !isNaN(t)) {
                            turnLaps.push({ lapId: `${session.session_id}-${lap.lap_num}`, time: t });
                        }
                    });
                });
                turnLaps.sort((a, b) => a.time - b.time);
                const selectedIds = new Set();
                if (turnLaps.length > 0) {
                    selectedIds.add(turnLaps[0].lapId);
                    const medianIdx = Math.floor(turnLaps.length / 2);
                    if (turnLaps[medianIdx]) selectedIds.add(turnLaps[medianIdx].lapId);
                }
                if (selectedIds.size > 0) {
                    if (!state.groupSelectionsMap) state.groupSelectionsMap = {};
                    state.groupSelectionsMap.A = selectedIds;
                    if (!state.groupVisibilityMap) state.groupVisibilityMap = {};
                    state.groupVisibilityMap.A = true;
                }
            }

            if (!hasExplicitPlots && !data.openPlot && !data.togglePlot) {
                state.deltaPlotVisible = true;
            }
            if (!preserveTrajectoryColor && prevTcol !== 'delta_t') {
                setTrajectoryColorMode('delta_t');
            }
            if (turn) {
                if (!hasExplicitXRange) {
                    let rangeEnd = turn.end;
                    const nextTurn = turns[resolvedTurnIdx + 1];
                    if (nextTurn) rangeEnd = nextTurn.start;
                    else if (state.trackData && state.trackData.lap_length) rangeEnd = state.trackData.lap_length;
                    const rangeStart = Math.max(0, turn.start - 20);
                    state.globalTelemetryXRange = [rangeStart, rangeEnd];
                    state._syncLastRange = [rangeStart, rangeEnd];
                }
                if (!hasExplicitDist) {
                    turnDefaultDist = (turn.start !== undefined && turn.start !== null) ? turn.start : 0;
                }
                if (state.map && !effectivePreserveMapFocus) {
                    needTurnMapFocus = true;
                }
            }
        }
    }

    // 3. Group consolidation & lap selection (in-memory, diffed)
    const shouldResetGroups = data.resetGroups === true || data.resetGroups === 'true' || data.resetGroups === '1' || data.resetGroups === 1;
    if (Array.isArray(data.groups)) {
        const groupIds = data.groups
            .map(item => (item && typeof item === 'object' ? item.id : item))
            .map(id => String(id || '').trim().toUpperCase())
            .filter(Boolean);
        collapseGroupsTo(groupIds.length > 0 ? groupIds : ['A']);
        data.groups.forEach(item => {
            if (!item || typeof item !== 'object') return;
            const gId = String(item.id || '').trim().toUpperCase();
            if (!gId) return;
            ensureGroupState(gId);
            if (item.laps !== undefined) {
                state.groupSelectionsMap[gId] = resolveRequestedLapsToSet(item.laps);
            }
            if (item.visible !== undefined) {
                state.groupVisibilityMap[gId] = Boolean(item.visible);
            }
            if (item.enabled !== undefined) {
                state.groupEnabled[gId] = Boolean(item.enabled);
            }
        });
    } else if (typeof data.groups === 'string' && data.groups.trim()) {
        const groupIds = data.groups.split(',').map(s => s.trim().toUpperCase()).filter(Boolean);
        collapseGroupsTo(groupIds.length > 0 ? groupIds : ['A']);
    } else if (shouldResetGroups) {
        collapseGroupsTo(['A']);
    } else if (data.groups && typeof data.groups === 'object' && !Array.isArray(data.groups)) {
        Object.keys(data.groups).forEach(rawId => {
            const gId = String(rawId || '').trim().toUpperCase();
            if (!gId) return;
            ensureGroupState(gId);
            state.groupSelectionsMap[gId] = resolveRequestedLapsToSet(data.groups[rawId]);
        });
    }

    if (Array.isArray(data.statsGroups)) {
        data.statsGroups.forEach(item => {
            if (!item || typeof item !== 'object') return;
            const gId = String(item.id || '').trim().toUpperCase();
            if (!gId) return;
            ensureGroupState(gId);
            if (item.laps !== undefined) {
                state.groupSelectionsStats[gId] = resolveRequestedLapsToSet(item.laps);
            }
            if (item.visible !== undefined) {
                state.groupVisibilityStats[gId] = Boolean(item.visible);
            }
        });
    } else if (data.statsGroups && typeof data.statsGroups === 'object') {
        Object.keys(data.statsGroups).forEach(rawId => {
            const gId = String(rawId || '').trim().toUpperCase();
            if (!gId) return;
            ensureGroupState(gId);
            state.groupSelectionsStats[gId] = resolveRequestedLapsToSet(data.statsGroups[rawId]);
        });
    }

    const useStatsTarget = state.activeTab === 'stats' &&
        data.slapsA === undefined && data.slapsB === undefined && data.statsGroups === undefined;
    const targetSelections = useStatsTarget
        ? (state.groupSelectionsStats || (state.groupSelectionsStats = {}))
        : (state.groupSelectionsMap || (state.groupSelectionsMap = {}));

    if (data.laps !== undefined && data.lapsA === undefined && data.lapsB === undefined) {
        if (typeof data.laps === 'object' && !Array.isArray(data.laps) && data.laps !== null) {
            Object.keys(data.laps).forEach(group => {
                ensureGroupState(group);
                targetSelections[group] = resolveRequestedLapsToSet(data.laps[group]);
            });
        } else {
            ensureGroupState('A');
            targetSelections.A = resolveRequestedLapsToSet(data.laps);
            if (targetSelections.B) targetSelections.B.clear();
        }
    } else {
        if (data.lapsA !== undefined) {
            ensureGroupState('A');
            targetSelections.A = resolveRequestedLapsToSet(data.lapsA);
        }
        if (data.lapsB !== undefined) {
            const resolvedB = resolveRequestedLapsToSet(data.lapsB);
            if (resolvedB.size > 0 || (state.groups && state.groups.includes('B'))) {
                ensureGroupState('B');
                targetSelections.B = resolvedB;
            }
        }
    }

    if (data.slapsA !== undefined) {
        ensureGroupState('A');
        state.groupSelectionsStats.A = resolveRequestedLapsToSet(data.slapsA);
    }
    if (data.slapsB !== undefined) {
        const resolvedSlapsB = resolveRequestedLapsToSet(data.slapsB);
        if (resolvedSlapsB.size > 0 || (state.groups && state.groups.includes('B'))) {
            ensureGroupState('B');
            state.groupSelectionsStats.B = resolvedSlapsB;
        }
    }

    // 4. Plot visibility (openPlot in-memory; togglePlot/setVisiblePlots deferred until after lap/range state commit)
    if (data.openPlot) {
        const rawList = Array.isArray(data.openPlot) ? data.openPlot : String(data.openPlot).split(',');
        if (!state.activePlotChannels) state.activePlotChannels = new Set();
        rawList.forEach(item => {
            const p = normalizePlotGroupId(item);
            if (!p || p === '*') return;
            if (p === 'delta') state.deltaPlotVisible = true;
            else if (p === 'speed') state.speedPlotVisible = true;
            else state.activePlotChannels.add(p);
        });
    }

    // 5. Styling & workspace overlays
    if (tcolMode && String(tcolMode).trim() !== prevTcol) {
        setTrajectoryColorMode(String(tcolMode).trim());
    }
    if (data.mapType) {
        setMapType(String(data.mapType).trim());
    }

    if (data.overlays !== undefined) {
        setActiveAgentOverlays(data.overlays);
    }
    if (data.toggleOverlay) {
        toggleAgentOverlay(data.toggleOverlay);
    }
    if (data.study !== undefined && data.study !== null) {
        const nextStudy = String(data.study).trim();
        const studyChanged = nextStudy !== String(state.activeStudy || '');
        state.activeStudy = nextStudy;
        if (studyChanged || data.overlays !== undefined) {
            import('./companion.js').then(m => {
                if (typeof m.refreshWorkspaceManifest === 'function' && (state.companionHttpBase || (typeof m.isCompanionMode === 'function' && m.isCompanionMode()))) {
                    m.refreshWorkspaceManifest(nextStudy);
                }
            }).catch(() => {});
        }
    }

    // 6. Panel layout & right tab
    if (data.collapseSidePanel || data.sidePanel === 'collapsed') {
        if (typeof collapseSidePanel === 'function') {
            collapseSidePanel(true);
        }
    } else if (data.expandSidePanel || data.sidePanel === 'expanded') {
        if (typeof expandSidePanel === 'function') {
            expandSidePanel(true);
        }
    }

    const rightTabChanged = Boolean(data.rtab && data.rtab !== prevRightTab);
    if (data.rtab) {
        state.activeRightTab = data.rtab;
    }

    // 7. Explicit X-range & Map focus (single focus call; focusRange overrides turn focus)
    const explicitRange = focusRangeData ? parseRangeBounds(focusRangeData) : parsedRangeBounds;
    if (explicitRange) {
        state.globalTelemetryXRange = explicitRange;
        state._syncLastRange = [explicitRange[0], explicitRange[1]];
    }

    if (data.lat !== undefined && data.lng !== undefined) {
        centerMapOnCoords(data.lat, data.lng, data.zoom);
    } else if (isCenterMapCoords) {
        centerMapOnCoords(data.centerMap.lat, data.centerMap.lng, data.centerMap.zoom);
    } else if (focusRangeData) {
        focusMapOnRange(focusRangeData);
    } else if (mapRangeData) {
        focusMapOnRange(mapRangeData);
    } else if (fallbackOutOfTurnMapRange) {
        focusMapOnRange(fallbackOutOfTurnMapRange);
    } else if (needTurnMapFocus) {
        focusMapOnTurn(resolvedTurnIdx);
    }

    // Compute diffs for batched render commit
    const currGroups = Array.isArray(state.groups) ? state.groups : [];
    const groupsChanged = currGroups.length !== prevGroups.length ||
        currGroups.some((g, idx) => g !== prevGroups[idx]);

    const currMapSel = state.groupSelectionsMap || state.groupSelections || {};
    const currMapVis = state.groupVisibilityMap || {};
    const mapLapsChanged = groupsChanged || currGroups.some(g =>
        !setsEqual(currMapSel[g], prevMapSel.get(g)) ||
        Boolean(currMapVis[g]) !== Boolean(prevMapVis[g])
    );

    const currStatsSel = state.groupSelectionsStats || {};
    const currStatsVis = state.groupVisibilityStats || {};
    const statsLapsChanged = groupsChanged || currGroups.some(g =>
        !setsEqual(currStatsSel[g], prevStatsSel.get(g)) ||
        Boolean(currStatsVis[g]) !== Boolean(prevStatsVis[g])
    );

    const currChannels = state.activePlotChannels || new Set();
    const plotsChanged =
        Boolean(state.deltaPlotVisible) !== prevDeltaVisible ||
        Boolean(state.speedPlotVisible) !== prevSpeedVisible ||
        !setsEqual(currChannels, prevPlotChannels);

    const currXRange = state.globalTelemetryXRange;
    const xRangeChanged = Boolean(
        Array.isArray(currXRange) && currXRange.length === 2 &&
        (!prevXRange || prevXRange.length !== 2 ||
            Math.abs(currXRange[0] - prevXRange[0]) > 1e-6 ||
            Math.abs(currXRange[1] - prevXRange[1]) > 1e-6)
    );

    const turnOrSortChanged = Boolean(
        resolvedTurnIdx !== null && (resolvedTurnIdx !== prevTurnIdx || prevSortMode !== 'turn')
    );

    // Single batched render commit
    if (groupsChanged || mapLapsChanged || turnOrSortChanged || (state.activeTab === 'stats' && statsLapsChanged)) {
        renderGroupVisibilityControls();
        renderGroupManagementPopup();
        renderLapList();
        updateSelectAllCheckboxes();
    }

    if (state.activeTab !== 'stats' && mapLapsChanged) {
        updateFastestSelectedLap();
        syncAllLapVisibilities();
        updateAllPolylineColors();
    }

    let plotsRenderedByHelper = false;
    const skipToggleBecauseOpen = data.openPlot && data.togglePlot &&
        normalizePlotGroupId(data.togglePlot) === normalizePlotGroupId(data.openPlot);
    if (data.togglePlot && !skipToggleBecauseOpen) {
        togglePlot(data.togglePlot);
        plotsRenderedByHelper = true;
    }

    if (hasExplicitPlots) {
        const preSetDelta = Boolean(state.deltaPlotVisible);
        const preSetSpeed = Boolean(state.speedPlotVisible);
        const preSetChannels = new Set(state.activePlotChannels || []);
        setVisiblePlots(data.plots !== undefined ? data.plots : data.plot);
        const postSetChannels = state.activePlotChannels || new Set();
        const setVisibleChanged =
            Boolean(state.deltaPlotVisible) !== preSetDelta ||
            Boolean(state.speedPlotVisible) !== preSetSpeed ||
            !setsEqual(postSetChannels, preSetChannels);
        if (setVisibleChanged) {
            plotsRenderedByHelper = true;
        }
    } else if (plotsChanged) {
        updateExpandablePlotsVisibility();
        plotsRenderedByHelper = true;
    }

    if (state.activeTab === 'stats') {
        if (groupsChanged || statsLapsChanged || tabChanged) {
            renderStatsPlots();
        }
    } else {
        // Never recalculate hidden Stats-tab aggregates when on Map tab
        if (!plotsRenderedByHelper) {
            if (mapLapsChanged) {
                renderExpandablePlots();
            } else if (xRangeChanged && typeof applyTelemetryXRange === 'function') {
                applyTelemetryXRange(currXRange);
            }
        }
        if (rightTabChanged || mapLapsChanged) {
            showRightPanelTab(state.activeRightTab || 'cornering');
        }
    }

    // 8. Explicit Distance seek (applied after turn/lap/plot updates so marker cannot be clobbered)
    const finalDist = hasExplicitDist ? parsedDist : turnDefaultDist;
    if (finalDist !== null && Number.isFinite(finalDist)) {
        state.playbackDistance = finalDist;
        state.currentTargetDist = finalDist;
        const slider = typeof document !== 'undefined' ? document.getElementById('distance-slider') : null;
        const display = typeof document !== 'undefined' ? document.getElementById('distance-display') : null;
        if (slider) slider.value = finalDist;
        if (display) display.textContent = Math.round(finalDist) + 'm';
        updateDistanceMarker(finalDist);
    }

    // 9. URL sync
    debouncedUpdateURL();
}

export function selectLaps(lapsA, lapsB) {
    let changed = false;

    if (typeof lapsA === 'object' && !Array.isArray(lapsA) && lapsA !== null && lapsB === undefined) {
        const config = lapsA;
        Object.keys(config).forEach(group => {
            if (!state.groups.includes(group)) {
                state.groups.push(group);
                state.groupSelections[group] = new Set();
                state.groupVisibilityMap[group] = true;
                state.groupVisibilityStats[group] = true;
                state.groupEnabled[group] = true;
            }
            const selection = state.groupSelections[group] || (state.groupSelections[group] = new Set());
            selection.clear();
            const val = config[group];
            if (val && val !== 'none') {
                const arr = Array.isArray(val) ? val : String(val).split(',');
                const requested = new Set(arr.map(s => String(s).trim()).filter(Boolean));
                if (state.allSessionsData && state.allSessionsData.length > 0) {
                    state.allSessionsData.forEach((session, sIdx) => {
                        if (!session.laps) return;
                        session.laps.forEach(lap => {
                            const lapId = `${session.session_id}-${lap.lap_num}`;
                            if (matchesRequestedLap(requested, lapId, session, lap, sIdx)) {
                                selection.add(lapId);
                            }
                        });
                    });
                } else {
                    requested.forEach(id => selection.add(id));
                }
            }
        });
        changed = true;
    } else {
        if (lapsA !== undefined) {
            state.groupSelections.A = state.groupSelections.A || new Set();
            state.groupSelections.A.clear();
            if (lapsA && lapsA !== 'none') {
                const arr = Array.isArray(lapsA) ? lapsA : String(lapsA).split(',');
                const requested = new Set(arr.map(s => String(s).trim()).filter(Boolean));
                if (state.allSessionsData && state.allSessionsData.length > 0) {
                    state.allSessionsData.forEach((session, sIdx) => {
                        if (!session.laps) return;
                        session.laps.forEach(lap => {
                            const lapId = `${session.session_id}-${lap.lap_num}`;
                            if (matchesRequestedLap(requested, lapId, session, lap, sIdx)) {
                                state.groupSelections.A.add(lapId);
                            }
                        });
                    });
                } else {
                    requested.forEach(id => state.groupSelections.A.add(id));
                }
            }
            changed = true;
        }

        if (lapsB !== undefined) {
            state.groupSelections.B = state.groupSelections.B || new Set();
            state.groupSelections.B.clear();
            if (lapsB && lapsB !== 'none') {
                const arr = Array.isArray(lapsB) ? lapsB : String(lapsB).split(',');
                const requested = new Set(arr.map(s => String(s).trim()).filter(Boolean));
                if (state.allSessionsData && state.allSessionsData.length > 0) {
                    state.allSessionsData.forEach((session, sIdx) => {
                        if (!session.laps) return;
                        session.laps.forEach(lap => {
                            const lapId = `${session.session_id}-${lap.lap_num}`;
                            if (matchesRequestedLap(requested, lapId, session, lap, sIdx)) {
                                state.groupSelections.B.add(lapId);
                            }
                        });
                    });
                } else {
                    requested.forEach(id => state.groupSelections.B.add(id));
                }
            }
            changed = true;
        }
    }

    if (changed) {
        renderLapList();
        if (state.activeTab === 'map') {
            updateFastestSelectedLap();
            syncAllLapVisibilities();
            updateAllPolylineColors();
            renderExpandablePlots();
            showRightPanelTab(state.activeRightTab || 'report');
        } else if (state.activeTab === 'stats') {
            renderStatsPlots();
        } else {
            updateFastestSelectedLap();
            syncAllLapVisibilities();
            updateAllPolylineColors();
            renderStatsPlots();
            renderExpandablePlots();
            showRightPanelTab(state.activeRightTab || 'report');
        }
        debouncedUpdateURL();
    }
}

export function initReportInteractions() {
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('message', (event) => {
            const expectedOrigin = window.location && window.location.origin;
            if (expectedOrigin && event.origin !== expectedOrigin) return;
            if (!event.data || typeof event.data !== 'object') return;
            const type = typeof event.data.type === 'string' ? event.data.type.toLowerCase() : '';
            const isKnownType = ['telemetry_jump', 'telemetry_select_laps', 'telemetry_center_map'].includes(type);
            const hasKnownPayload = event.data.dist !== undefined || event.data.xlim !== undefined ||
                                   event.data.range !== undefined || event.data.plotRange !== undefined ||
                                   event.data.plots !== undefined || event.data.plot !== undefined ||
                                   event.data.togglePlot !== undefined ||
                                   event.data.laps !== undefined || event.data.lapsA !== undefined ||
                                   event.data.lapsB !== undefined ||
                                   event.data.mapRange !== undefined || event.data.mapFocus !== undefined ||
                                   event.data.centerMap !== undefined || event.data.focusMap !== undefined ||
                                   event.data.focusRange !== undefined || event.data.zoomRange !== undefined ||
                                   (event.data.lat !== undefined && event.data.lng !== undefined) ||
                                   event.data.tab !== undefined || event.data.rtab !== undefined ||
                                   event.data.collapseSidePanel !== undefined || event.data.sidePanel !== undefined ||
                                   event.data.study !== undefined || event.data.overlays !== undefined ||
                                   event.data.toggleOverlay !== undefined || event.data.openPlot !== undefined ||
                                   event.data.turn !== undefined ||
                                   event.data.tcol !== undefined || event.data.trajectoryColor !== undefined ||
                                   event.data.mapType !== undefined ||
                                   event.data.resetGroups !== undefined || event.data.groups !== undefined ||
                                   event.data.statsGroups !== undefined ||
                                   event.data.slapsA !== undefined || event.data.slapsB !== undefined ||
                                   event.data.sessionUrl !== undefined || event.data.url !== undefined;
            if (isKnownType || (!type && hasKnownPayload)) {
                handleReportTriggerAction(event.data);
            }
        });
    }

    if (typeof document !== 'undefined' && document.getElementById) {
        const reportContainer = document.getElementById('report-chart-container');
        if (reportContainer) {
            reportContainer.addEventListener('click', (e) => {
                const trigger = e.target.closest(
                    '[data-dist], [data-xlim], [data-range], [data-plot-range], [data-map-range], ' +
                    '[data-map-focus], [data-center-map], [data-focus-map], [data-focus-range], [data-zoom-range], ' +
                    '[data-lat], [data-lng], [data-turn], [data-laps], [data-laps-a], [data-laps-b], ' +
                    '[data-tab], [data-rtab], [data-toggle-plot], [data-open-plot], [data-plots], [data-plot], ' +
                    '[data-collapse-side-panel], [data-side-panel], [data-study], [data-overlays], [data-toggle-overlay], ' +
                    '[data-tcol], [data-trajectory-color], [data-map-type]'
                );
                if (!trigger) return;
                handleReportTriggerAction({
                    dist: trigger.dataset.dist,
                    xlim: trigger.dataset.xlim || trigger.dataset.range || trigger.dataset.plotRange,
                    mapRange: trigger.dataset.mapRange || trigger.dataset.mapFocus || trigger.dataset.centerMap || trigger.dataset.focusMap,
                    focusRange: trigger.dataset.focusRange || trigger.dataset.zoomRange,
                    lat: trigger.dataset.lat,
                    lng: trigger.dataset.lng,
                    zoom: trigger.dataset.zoom,
                    turn: trigger.dataset.turn,
                    laps: trigger.dataset.laps,
                    lapsA: trigger.dataset.lapsA,
                    lapsB: trigger.dataset.lapsB,
                    tab: trigger.dataset.tab,
                    rtab: trigger.dataset.rtab,
                    togglePlot: trigger.dataset.togglePlot,
                    openPlot: trigger.dataset.openPlot,
                    plots: trigger.dataset.plots || trigger.dataset.plot,
                    tcol: trigger.dataset.tcol || trigger.dataset.trajectoryColor,
                    mapType: trigger.dataset.mapType,
                    study: trigger.dataset.study,
                    overlays: trigger.dataset.overlays,
                    toggleOverlay: trigger.dataset.toggleOverlay,
                    collapseSidePanel: trigger.dataset.collapseSidePanel !== undefined
                        ? (trigger.dataset.collapseSidePanel !== 'false' && trigger.dataset.collapseSidePanel !== '0')
                        : undefined,
                    sidePanel: trigger.dataset.sidePanel
                });
            });
        }
    }
}

export function resetReportView(e) {
    if (e && typeof e.stopPropagation === 'function') {
        e.stopPropagation();
    }
    const reportState = (typeof window !== 'undefined' && window.KART_CONFIG && window.KART_CONFIG.reportState) || {};

    // 1. Clean URL query parameters
    if (typeof window !== 'undefined' && window.history && window.history.replaceState) {
        window.history.replaceState(null, '', window.location.pathname);
    }

    // 2. Reset tab
    const targetTab = reportState.tab || 'map';
    showTab(targetTab);

    // 3. Reset right tab
    const targetRightTab = reportState.rtab || 'report';
    showRightPanelTab(targetRightTab);

    // 4. Reset side panel width and state
    if (reportState.sidePanelWidth) {
        state.sidePanelWidth = reportState.sidePanelWidth;
        const sidePanel = document.getElementById('map-side-panel');
        if (sidePanel) {
            sidePanel.style.width = `${state.sidePanelWidth}px`;
        }
    }
    expandSidePanel();

    // 5. Reset bottom plots (speed, delta, channels)
    state.deltaPlotVisible = Boolean(reportState.delta);
    state.speedPlotVisible = Boolean(reportState.speed);
    state.activePlotChannels.clear();
    if (reportState.plot) {
        const plotList = Array.isArray(reportState.plot) ? reportState.plot : String(reportState.plot).split(',');
        plotList.forEach(rawPlot => {
            const p = normalizePlotGroupId(rawPlot);
            if (p && p !== '*' && p !== 'delta' && p !== 'speed') {
                state.activePlotChannels.add(p);
            }
        });
    }
    updateExpandablePlotsVisibility();

    // 6. Reset trajectory color mode & slip angle mode
    if (reportState.tcol) {
        setTrajectoryColorMode(reportState.tcol);
    }
    if (reportState.sacol) {
        state.slipAngleColorMode = reportState.sacol;
        const colorModeSelector = document.getElementById('slip_angle-color-mode');
        if (colorModeSelector) colorModeSelector.value = reportState.sacol;
    }

    // 7. Reset lap selections
    state.groupASelection.clear();
    state.groupBSelection.clear();
    const arrA = reportState.lapsA ? (Array.isArray(reportState.lapsA) ? reportState.lapsA : [reportState.lapsA]) : [];
    const arrB = reportState.lapsB ? (Array.isArray(reportState.lapsB) ? reportState.lapsB : [reportState.lapsB]) : [];
    const customLapsA = new Set(arrA.map(id => String(id).trim()));
    const customLapsB = new Set(arrB.map(id => String(id).trim()));

    if (state.allSessionsData) {
        state.allSessionsData.forEach((session, sIdx) => {
            if (!session.laps) return;
            session.laps.forEach(lap => {
                const lapId = `${session.session_id}-${lap.lap_num}`;
                if (matchesRequestedLap(customLapsA, lapId, session, lap, sIdx)) {
                    state.groupASelection.add(lapId);
                }
                if (matchesRequestedLap(customLapsB, lapId, session, lap, sIdx)) {
                    state.groupBSelection.add(lapId);
                }
            });
        });
    }

    // Parse explicit xlim / dist / map overrides in reportState
    let parsedXlim = null;
    if (reportState.xlim) {
        if (Array.isArray(reportState.xlim) && reportState.xlim.length === 2) {
            const min = parseFloat(reportState.xlim[0]);
            const max = parseFloat(reportState.xlim[1]);
            if (Number.isFinite(min) && Number.isFinite(max)) parsedXlim = [min, max];
        } else if (typeof reportState.xlim === 'string' && reportState.xlim.includes(',')) {
            const parts = reportState.xlim.split(',').map(s => parseFloat(s.trim()));
            if (parts.length === 2 && Number.isFinite(parts[0]) && Number.isFinite(parts[1])) {
                parsedXlim = parts;
            }
        }
    }
    const hasCustomXlim = Boolean(parsedXlim);
    const lapLen = (state.trackData && state.trackData.lap_length) ? state.trackData.lap_length : Infinity;
    const hasSubLapCustomXlim = Boolean(hasCustomXlim && (parsedXlim[0] > 0.5 || parsedXlim[1] < lapLen - 0.5));
    const hasCustomDist = reportState.dist !== undefined && reportState.dist !== null && reportState.dist !== '';
    const hasCustomMap = Boolean(reportState.map);

    // 8. Reset sort mode and turn (preserving explicit xlim/dist/map focus)
    const targetSort = reportState.sort || 'turn';
    if (reportState.turn !== undefined) {
        state.currentTurnIdx = parseInt(reportState.turn);
    }
    setSort(targetSort, state.currentTurnIdx, {
        preserveXRange: hasCustomXlim,
        preserveDistance: hasCustomDist,
        preserveMapFocus: hasCustomMap || hasSubLapCustomXlim
    });

    // 9. Reset xlim
    if (hasCustomXlim) {
        state.globalTelemetryXRange = parsedXlim;
        state._syncLastRange = [parsedXlim[0], parsedXlim[1]];
    }

    // 10. Reset distance cursor
    if (hasCustomDist || targetSort !== 'turn') {
        const targetDist = hasCustomDist ? parseFloat(reportState.dist) : 0;
        if (!isNaN(targetDist)) {
            state.playbackDistance = targetDist;
            state.currentTargetDist = targetDist;
            const slider = document.getElementById('distance-slider');
            const display = document.getElementById('distance-display');
            if (slider) slider.value = targetDist;
            if (display) display.textContent = Math.round(targetDist) + 'm';
            updateDistanceMarker(targetDist);
        }
    }

    // 11. Reset map zoom / center if in reportState, or sub-lap xlim, or focus on turn
    if (reportState.map && state.map) {
        clearPendingMapFocusTimers();
        if (Array.isArray(reportState.map) && reportState.map.length === 3) {
            state.map.setZoom(parseInt(reportState.map[0]));
            state.map.setCenter({ lat: parseFloat(reportState.map[1]), lng: parseFloat(reportState.map[2]) });
        } else if (typeof reportState.map === 'object' && reportState.map.lat !== undefined && reportState.map.lng !== undefined) {
            state.map.setZoom(parseInt(reportState.map.zoom) || 16);
            state.map.setCenter({ lat: parseFloat(reportState.map.lat), lng: parseFloat(reportState.map.lng) });
        }
    } else if (hasSubLapCustomXlim && state.map) {
        focusMapOnRange(parsedXlim[0], parsedXlim[1]);
    } else if (state.sortMode === 'turn') {
        focusMapOnTurn(state.currentTurnIdx || 0);
    }

    // 12. Re-render UI components
    syncAllLapVisibilities();
    updateAllPolylineColors();
    renderLapList();
    renderStatsPlots();
    renderExpandablePlots();
    showRightPanelTab(targetRightTab);
}

if (typeof window !== 'undefined') {
    window.resetReportView = resetReportView;
    window.selectLaps = selectLaps;
    window.togglePlot = togglePlot;
    window.setVisiblePlots = setVisiblePlots;
    window.setTelemetryRange = setTelemetryRange;
    window.focusMapOnRange = focusMapOnRange;
    window.getDistanceRangeBounds = getDistanceRangeBounds;
    window.toggleGroupVisibility = toggleGroupVisibility;
    window.toggleGroupManagementPopup = toggleGroupManagementPopup;
    window.addGroup = addGroup;
    window.deleteGroup = deleteGroup;
    window.toggleGroupEnabled = toggleGroupEnabled;
    window.handleReportTriggerAction = handleReportTriggerAction;
    window.centerMapOnCoords = centerMapOnCoords;
    window.seekToDistance = seekToDistance;
    window.setPlotXLim = setPlotXLim;
    window.setGroupALaps = setGroupALaps;
}





