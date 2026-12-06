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
 * Plotly chart management and synchronization logic.
 */
import { state } from './state.js';
import { getSpeedAtDistance, getBrakingPointsInRange, getPointAtDistance, getPointsAtDistancesMonotonic, getTurnTime, fetchTelemetryChannel } from './telemetry.js';
import { parseLapTime, getSteeringTicks } from '../utils.js';
export { getSteeringTicks };
import { debouncedUpdateURL } from './url_sync.js';
import { updateAllPolylineColors, setDistanceMarkerPosition } from './map.js';
import { getGroupColor, hexToRgba } from './palette.js';
import { getSessionColor } from './lap_selection.js';
import { updateCursorOverlays } from './agent_overlays.js';
import { ensureCustomPlotGroupLoaded, customChannelFieldKey } from './custom_channels.js';
import {
    BUILTIN_PLOT_GROUPS,
    normalizePlotGroupId,
    initPlotToolbar,
    renderPlotToolbar,
    syncPlotToolbarActiveState
} from './plot_toolbar.js';
import {
    HEATMAP_LAP_THRESHOLD,
    parseCssColorToRgb,
    attachOrUpdatePlotHeatmap,
    clearPlotHeatmap,
    renderPlotHeatmapCanvas,
    syncPlotHeatmapIfNeeded,
    getHeatmapVisibleYBounds,
    computeHeatmapHoverStats
} from './plot_heatmap.js';

let lastPlotUpdate = 0;
let _activeHeatmapCollector = null;

export const loadedChannels = new Set();
export const loadingChannels = new Map();
const pendingSinglePlotRenders = new Set();

function escHtml(s) {
    return String(s).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}

function sanitizeCssColor(rawColor, fallback = '#38bdf8') {
    const trimmed = String(rawColor || '').trim();
    return /^(#[0-9a-fA-F]{3,8}|(?:rgb|hsl)a?\([\d.,\s%]+\)|[a-zA-Z]{3,20})$/.test(trimmed)
        ? trimmed
        : fallback;
}

const COLUMN_MAPPINGS = {
    steering: ['Steering Angle'],
    rps_fl: ['RPS FL', 'RPS_FL', 'WheelSpd FL', 'Wheel Speed FL'],
    rps_fr: ['RPS FR', 'RPS_FR', 'WheelSpd FR', 'Wheel Speed FR'],
    rps_rl: ['RPS RL', 'RPS_RL', 'WheelSpd RL', 'Wheel Speed RL'],
    rps_rr: ['RPS RR', 'RPS_RR', 'WheelSpd RR', 'Wheel Speed RR'],
    gx: ['GForceLon'],
    gy: ['GForceLat'],
    gyro_yaw: ['Yaw Rate'],
    gyro_pitch: ['Pitch Rate'],
    gyro_roll: ['Roll Rate'],
    sp_fl: ['Slide Pct FL', 'Slide Pct_FL', 'Slide Pct FL (%)'],
    sp_fr: ['Slide Pct FR', 'Slide Pct_FR', 'Slide Pct FR (%)'],
    sp_rl: ['Slide Pct RL', 'Slide Pct_RL', 'Slide Pct RL (%)'],
    sp_rr: ['Slide Pct RR', 'Slide Pct_RR', 'Slide Pct RR (%)'],
    lpv_lat_fl: ['Lat Patch Vel FL'],
    lpv_lat_fr: ['Lat Patch Vel FR'],
    lpv_lat_rl: ['Lat Patch Vel RL'],
    lpv_lat_rr: ['Lat Patch Vel RR'],
    lpv_lon_fl: ['Long Patch Vel FL'],
    lpv_lon_fr: ['Long Patch Vel FR'],
    lpv_lon_rl: ['Long Patch Vel RL'],
    lpv_lon_rr: ['Long Patch Vel RR'],
    lf_lat_fl: ['Lat Force FL'],
    lf_lat_fr: ['Lat Force FR'],
    lf_lat_rl: ['Lat Force RL'],
    lf_lat_rr: ['Lat Force RR'],
    lf_lon_fl: ['Long Force FL'],
    lf_lon_fr: ['Long Force FR'],
    lf_lon_rl: ['Long Force RL'],
    lf_lon_rr: ['Long Force RR'],
    lf_lat_f: ['Lat Force Front'],
    lf_lat_r: ['Lat Force Rear'],
    lf_lon_f: ['Long Force Front'],
    lf_lon_r: ['Long Force Rear'],
    tl_fl: ['Tyre Load FL'],
    tl_fr: ['Tyre Load FR'],
    tl_rl: ['Tyre Load RL'],
    tl_rr: ['Tyre Load RR'],
    sa_front: ['Slip Angle Front (deg)', 'Slip Angle Front'],
    sa_rear: ['Slip Angle Rear (deg)', 'Slip Angle Rear'],
    gaze_yaw: ['Gaze Yaw Offset', 'Gaze Yaw Offset (deg)'],
    gaze_pitch: ['Gaze Pitch', 'Gaze Pitch (deg)'],
    eeg: ['EEG', 'spikerbit:EEG', 'SpikerBit EEG'],
    ecg: ['ECG', 'spikerbit:ECG', 'SpikerBit ECG'],
    emg: ['EMG', 'spikerbit:EMG', 'SpikerBit EMG']
};

/**
 * Map of channel group names (tab names) to the COLUMN_MAPPINGS keys required.
 * A tab is considered available if at least one session has at least one column
 * matching any of the keys for that channel group.
 * For 'pedals', we check the base columns directly (Throttle, Brake).
 */
const CHANNEL_AVAILABILITY = {
    pedals: { baseColumns: ['Throttle', 'Brake'] },
    steering: { keys: ['steering'] },
    rps: { keys: ['rps_fl', 'rps_fr', 'rps_rl', 'rps_rr'] },
    gforce: { keys: ['gx', 'gy'] },
    gyro: { keys: ['gyro_yaw', 'gyro_pitch', 'gyro_roll'] },
    slide: { keys: ['sp_fl', 'sp_fr', 'sp_rl', 'sp_rr'] },
    patch_vel: { keys: ['lpv_lat_fl', 'lpv_lat_fr', 'lpv_lat_rl', 'lpv_lat_rr', 'lpv_lon_fl', 'lpv_lon_fr', 'lpv_lon_rl', 'lpv_lon_rr'] },
    force: { keys: ['lf_lat_fl', 'lf_lat_fr', 'lf_lat_rl', 'lf_lat_rr', 'lf_lon_fl', 'lf_lon_fr', 'lf_lon_rl', 'lf_lon_rr', 'lf_lat_f', 'lf_lat_r', 'lf_lon_f', 'lf_lon_r'] },
    tyre_load: { keys: ['tl_fl', 'tl_fr', 'tl_rl', 'tl_rr'] },
    slip_angle: { keys: ['sa_front', 'sa_rear'] },
    gaze: { keys: ['gaze_yaw', 'gaze_pitch'] },
    eeg: { keys: ['eeg'] },
    ecg: { keys: ['ecg'] },
    emg: { keys: ['emg'] }
};

export function isBuiltinPlotChannel(channel) {
    const norm = normalizePlotGroupId(channel);
    return Boolean(norm && CHANNEL_AVAILABILITY[norm]);
}

export function ensureChannelLoaded(channel) {
    if (loadedChannels.has(channel)) {
        return Promise.resolve();
    }
    if (loadingChannels.has(channel)) {
        return loadingChannels.get(channel);
    }

    // If session data isn't loaded yet, return a no-op promise without
    // registering in loadingChannels. This avoids a race condition where the
    // async IIFE resolves synchronously (no awaits before the early return),
    // causing the finally-block's loadingChannels.delete() to run before the
    // loadingChannels.set() below, re-inserting a stale resolved promise that
    // permanently blocks future fetches once data is available.
    if (!state.allSessionsData || state.allSessionsData.length === 0) {
        return Promise.resolve();
    }

    if (state.customPlotGroups && state.customPlotGroups.has(channel)) {
        const customPromise = (async () => {
            try {
                await ensureCustomPlotGroupLoaded(channel);
                loadedChannels.add(channel);
            } catch (error) {
                console.error(`Failed to load custom plot group ${channel}:`, error);
                throw error;
            } finally {
                loadingChannels.delete(channel);
            }
        })();
        loadingChannels.set(channel, customPromise);
        return customPromise;
    }

    const keys = {
        steering: ['steering'],
        rps: ['rps_fl', 'rps_fr', 'rps_rl', 'rps_rr'],
        gforce: ['gx', 'gy'],
        gyro: ['gyro_yaw', 'gyro_pitch', 'gyro_roll'],
        slide: ['sp_fl', 'sp_fr', 'sp_rl', 'sp_rr'],
        patch_vel: ['lpv_lat_fl', 'lpv_lat_fr', 'lpv_lat_rl', 'lpv_lat_rr', 'lpv_lon_fl', 'lpv_lon_fr', 'lpv_lon_rl', 'lpv_lon_rr'],
        force: [
            'lf_lat_fl', 'lf_lat_fr', 'lf_lat_rl', 'lf_lat_rr',
            'lf_lon_fl', 'lf_lon_fr', 'lf_lon_rl', 'lf_lon_rr',
            'lf_lat_f', 'lf_lat_r', 'lf_lon_f', 'lf_lon_r'
        ],
        tyre_load: ['tl_fl', 'tl_fr', 'tl_rl', 'tl_rr'],
        slip_angle: ['sa_front', 'sa_rear'],
        gaze: ['gaze_yaw', 'gaze_pitch'],
        eeg: ['eeg'],
        ecg: ['ecg'],
        emg: ['emg']
    }[channel] || [];

    const promise = (async () => {
        try {
            const fetchPromises = [];
            state.allSessionsData.forEach(session => {
                keys.forEach(key => {
                    const choices = COLUMN_MAPPINGS[key] || [key];
                    const exactCol = session.columns ? session.columns.find(col =>
                        choices.some(choice => col.toLowerCase() === choice.toLowerCase())
                    ) : null;

                    if (exactCol) {
                        fetchPromises.push((async () => {
                            try {
                                const values = await fetchTelemetryChannel(session.session_id, exactCol, session.csv_file);
                                return { session_id: session.session_id, key, values };
                            } catch (e) {
                                console.error(`Failed to fetch column ${exactCol} for session ${session.session_id}:`, e);
                                return { session_id: session.session_id, key, values: [] };
                            }
                        })());
                    } else {
                        console.warn(`Column choice not found for key ${key} in session ${session.session_id}`);
                    }
                });
            });

            const results = await Promise.all(fetchPromises);

            const sessionData = {};
            results.forEach(res => {
                sessionData[res.session_id] = sessionData[res.session_id] || {};
                sessionData[res.session_id][res.key] = res.values;
            });

            state.allSessionsData.forEach(session => {
                const sData = sessionData[session.session_id] || {};
                if (!session.laps) return;
                session.laps.forEach(lap => {
                    const lapId = `${session.session_id}-${lap.lap_num}`;
                    const targetLap = state.lapDataLookup[lapId];
                    if (targetLap && targetLap.points) {
                        for (let i = 0; i < targetLap.points.length; i++) {
                            const globalIdx = lap.start_idx + i;
                            keys.forEach(key => {
                                const vals = sData[key];
                                if (vals) {
                                    targetLap.points[i][key] = (globalIdx < vals.length) ? vals[globalIdx] : null;
                                }
                            });
                        }
                    }
                });
            });

            loadedChannels.add(channel);
        } catch (error) {
            console.error(`Failed to load channel ${channel}:`, error);
            throw error;
        } finally {
            loadingChannels.delete(channel);
        }
    })();

    loadingChannels.set(channel, promise);
    return promise;
}

/**
 * Calculates a dynamic alpha (transparency) for a lap trace based on its index
 * and the total number of laps being displayed, to ensure good visual separation.
 */
function getLapAlpha(index, total, baseAlpha = 1.0) {
    if (total <= 1) return baseAlpha;
    const minAlpha = 0.3;
    // Linearly interpolate between baseAlpha and minAlpha
    return Math.max(minAlpha, baseAlpha - (index * (baseAlpha - minAlpha) / (total - 1)));
}

/**
 * Sorts an array of lap objects by time based on the current sort mode (lap time or turn time).
 * Fastest laps come first.
 */
function sortLapsByTime(laps) {
    return laps.slice().sort((a, b) => {
        if (state.sortMode === 'turn') {
            const tA = getTurnTime(a, state.currentTurnIdx) || 999999;
            const tB = getTurnTime(b, state.currentTurnIdx) || 999999;
            return tA - tB;
        }
        return parseLapTime(a.lap_time) - parseLapTime(b.lap_time);
    });
}

export function updateAccelerationPlot(targetDist) {
    if (!state.trackData || !state.trackData.lap_length) return;

    const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
    const groupLapsMap = {};
    let allShownLaps = [];
    activeGroups.forEach(g => {
        const sel = (mapSelections && mapSelections[g]) || [];
        const laps = Array.from(sel).map(id => {
            const lap = state.lapDataLookup[id];
            return lap ? { id, ...lap } : null;
        }).filter(l => l && l.points);
        groupLapsMap[g] = laps;
        allShownLaps = allShownLaps.concat(laps);
    });

    const hasAnyData = allShownLaps.length > 0;
    const placeholder = document.getElementById('acceleration-chart-placeholder');
    const chartDiv = document.getElementById('acceleration-chart');

    if (!hasAnyData) {
        if (placeholder) {
            placeholder.style.display = 'flex';
            placeholder.innerHTML = 'Select laps and move distance slider<br>to see acceleration vs speed';
        }
        if (chartDiv) chartDiv.style.display = 'none';
        return;
    }

    if (placeholder) placeholder.style.display = 'none';
    if (chartDiv) chartDiv.style.display = 'block';

    const data = [];
    const lapLength = state.trackData.lap_length;

    activeGroups.forEach(g => {
        const laps = groupLapsMap[g] || [];
        const isA = (g === 'A');
        const color = getGroupColor(g);
        const dash = 'solid';
        const width = isA ? 0.8 : 0.6;
        const baseAlpha = isA ? 1.0 : 0.8;
        const suffix = isA ? '' : ` (${g})`;

        laps.forEach((lap, idx) => {
            const filteredPoints = [];
            for (let j = 0; j < lap.points.length; j++) {
                const p = lap.points[j];
                let distDiff = p.dist - targetDist;
                if (distDiff > lapLength / 2) distDiff -= lapLength;
                else if (distDiff < -lapLength / 2) distDiff += lapLength;

                if (Math.abs(distDiff) <= 20) {
                    filteredPoints.push({ p, distDiff });
                }
            }

            filteredPoints.sort((a, b) => a.distDiff - b.distDiff);

            if (filteredPoints.length > 0) {
                const x = filteredPoints.map(item => item.p.speed);
                const y = filteredPoints.map(item => item.p.acceleration || 0);
                const alpha = getLapAlpha(idx, laps.length, baseAlpha);

                data.push({
                    x: x,
                    y: y,
                    mode: 'lines+markers',
                    name: `Lap ${lap.lap_num}${suffix}`,
                    hoverinfo: 'skip',
                    line: { color: hexToRgba(color, alpha), width: width, dash: dash },
                    marker: { size: 3, color: hexToRgba(color, alpha) }
                });

                // Highlight current cursor position (point closest to distDiff = 0)
                let minDiffIndex = -1;
                let minDiffVal = Infinity;
                filteredPoints.forEach((item, fIdx) => {
                    const absDiff = Math.abs(item.distDiff);
                    if (absDiff < minDiffVal) {
                        minDiffVal = absDiff;
                        minDiffIndex = fIdx;
                    }
                });

                if (minDiffIndex !== -1 && filteredPoints[minDiffIndex]) {
                    const curP = filteredPoints[minDiffIndex].p;
                    data.push({
                        x: [curP.speed],
                        y: [curP.acceleration || 0],
                        mode: 'markers',
                        name: `Lap ${lap.lap_num}${suffix} Current`,
                        hoverinfo: 'skip',
                        showlegend: false,
                        marker: {
                            size: 10,
                            color: hexToRgba(color, 1.0),
                            line: { color: '#ffffff', width: 2 }
                        }
                    });
                }
            }
        });
    });

    // Average line trace per group
    activeGroups.forEach(g => {
        const groupLaps = groupLapsMap[g] || [];
        if (groupLaps.length === 0) return;

        const color = getGroupColor(g);
        const dash = 'solid';
        const width = 4;

        const avgGridPoints = [];
        for (let o = -20; o <= 20; o += 0.5) {
            let absoluteDist = targetDist + o;
            if (absoluteDist < 0) {
                absoluteDist += lapLength;
            } else if (absoluteDist >= lapLength) {
                absoluteDist -= lapLength;
            }

            const speeds = [];
            const accelerations = [];
            const throttles = [];
            const brakes = [];

            groupLaps.forEach(lap => {
                const p = getPointAtDistance(lap, absoluteDist, ['speed', 'acceleration', 'throttle', 'brake']);
                if (p && typeof p.speed === 'number') {
                    speeds.push(p.speed);
                    accelerations.push(p.acceleration || 0);
                    throttles.push(p.throttle || 0);
                    brakes.push(p.brake || 0);
                }
            });

            if (speeds.length > 0) {
                const avgSpeed = speeds.reduce((sum, v) => sum + v, 0) / speeds.length;
                const avgAcc = accelerations.reduce((sum, v) => sum + v, 0) / accelerations.length;
                const avgThrottle = throttles.reduce((sum, v) => sum + v, 0) / throttles.length;
                const avgBrake = brakes.reduce((sum, v) => sum + v, 0) / brakes.length;
                avgGridPoints.push({ speed: avgSpeed, acceleration: avgAcc, throttle: avgThrottle, brake: avgBrake });
            }
        }

        if (avgGridPoints.length > 0) {
            // Apply 11-point moving average smoothing (-5 to +5)
            const smoothedPoints = [];
            for (let i = 0; i < avgGridPoints.length; i++) {
                let sumSpeed = 0;
                let sumAcc = 0;
                let sumThrottle = 0;
                let sumBrake = 0;
                let count = 0;
                for (let k = -5; k <= 5; k++) {
                    const idx = i + k;
                    if (idx >= 0 && idx < avgGridPoints.length) {
                        sumSpeed += avgGridPoints[idx].speed;
                        sumAcc += avgGridPoints[idx].acceleration;
                        sumThrottle += avgGridPoints[idx].throttle;
                        sumBrake += avgGridPoints[idx].brake;
                        count++;
                    }
                }
                smoothedPoints.push({
                    speed: sumSpeed / count,
                    acceleration: sumAcc / count,
                    throttle: sumThrottle / count,
                    brake: sumBrake / count
                });
            }

            // Draw color-encoded segments
            for (let i = 0; i < smoothedPoints.length - 1; i++) {
                const pt1 = smoothedPoints[i];
                const pt2 = smoothedPoints[i + 1];

                let segColor = '#ffffff';
                if (pt1.brake > 1.0) {
                    const intensity = Math.pow(pt1.brake / 100, 0.2);
                    const factor = 1 - intensity;
                    const gb = Math.round(255 * factor);
                    segColor = `rgb(255, ${gb}, ${gb})`;
                } else if (pt1.throttle > 1.0) {
                    const factor = (100 - pt1.throttle) / 100;
                    const rb = Math.round(255 * factor);
                    segColor = `rgb(${rb}, 255, ${rb})`;
                }

                data.push({
                    x: [pt1.speed, pt2.speed],
                    y: [pt1.acceleration, pt2.acceleration],
                    mode: 'lines',
                    hoverinfo: 'text',
                    hoverlabel: {
                        bgcolor: color,
                        bordercolor: '#ffffff',
                        font: { color: '#0f172a', size: 11, family: 'sans-serif' }
                    },
                    text: [
                        `<b>Group ${g}</b><br>Speed: ${pt1.speed.toFixed(1)} km/h<br>Avg Acc: ${pt1.acceleration.toFixed(2)} m/s²<br>Throttle: ${pt1.throttle.toFixed(0)}%<br>Brake: ${pt1.brake.toFixed(0)}%`,
                        `<b>Group ${g}</b><br>Speed: ${pt2.speed.toFixed(1)} km/h<br>Avg Acc: ${pt2.acceleration.toFixed(2)} m/s²<br>Throttle: ${pt2.throttle.toFixed(0)}%<br>Brake: ${pt2.brake.toFixed(0)}%`
                    ],
                    line: {
                        color: segColor,
                        width: width,
                        dash: dash
                    },
                    showlegend: false
                });
            }
        }
    });

    const config = { responsive: true, displayModeBar: false };
    const layout = {
        autosize: true,
        uirevision: true,
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        showlegend: false,
        margin: { t: 30, b: 35, l: 45, r: 15 },
        hovermode: 'closest',
        xaxis: {
            title: 'Speed (km/h)',
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: false
        },
        yaxis: {
            title: 'Acceleration (m/s²)',
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: true,
            zerolinecolor: 'rgba(255,255,255,0.1)'
        },
        annotations: [
            {
                text: `Acceleration vs Speed (±20m at ${targetDist.toFixed(0)}m)`,
                xref: 'paper', yref: 'paper', x: 0, y: 1.05,
                showarrow: false,
                font: { size: 11, color: '#94a3b8' },
                xanchor: 'left'
            }
        ]
    };

    Plotly.react('acceleration-chart', data, layout, config);
}

export function updateSlipAnglePlot(targetDist) {
    if (!state.trackData || !state.trackData.lap_length) return;

    const placeholder = document.getElementById('slip_angle-chart-placeholder');
    const chartDiv = document.getElementById('slip_angle-chart');
    const loadingHtml = `
                <div style="display: flex; flex-direction: column; align-items: center; gap: 8px;">
                    <div class="loading-spinner" style="width: 24px; height: 24px; border: 2px solid rgba(255,255,255,0.1); border-top-color: #38bdf8; border-radius: 50%; animation: spin 1s linear infinite;"></div>
                    <div>Loading tyre telemetry...</div>
                </div>
            `;
    const setPlaceholder = (html) => {
        if (placeholder) {
            placeholder.style.display = 'flex';
            placeholder.innerHTML = html;
        }
        if (chartDiv) chartDiv.style.display = 'none';
    };

    if (!state.allSessionsData || state.allSessionsData.length === 0) {
        setPlaceholder(
            state.isLoadingTelemetry
                ? loadingHtml
                : 'Select laps and move distance slider<br>to see slip angle vs lateral force'
        );
        return;
    }

    if (!isChannelAvailable('slip_angle')) {
        setPlaceholder('Slip angle telemetry is not available for this session');
        return;
    }

    const activeColorMode = state.slipAngleColorMode || 'brake_throttle';
    const channelsToLoad = [];
    if (isChannelAvailable('slip_angle')) {
        channelsToLoad.push('slip_angle');
    }
    if (isChannelAvailable('force')) {
        channelsToLoad.push('force');
    }
    if (activeColorMode === 'longitudinal_accel' && isChannelAvailable('gforce')) {
        channelsToLoad.push('gforce');
    } else if (activeColorMode === 'weight_transfer' && isChannelAvailable('tyre_load')) {
        channelsToLoad.push('tyre_load');
    }

    const needsLoad = channelsToLoad.some(ch => !loadedChannels.has(ch));
    if (needsLoad) {
        setPlaceholder(loadingHtml);

        Promise.all(channelsToLoad.map(ch => ensureChannelLoaded(ch)))
            .then(() => {
                if (state.activeRightTab === 'slip_angle' && channelsToLoad.every(ch => loadedChannels.has(ch))) {
                    updateSlipAnglePlot(targetDist);
                }
            }).catch(err => {
                console.error("Error loading telemetry channels:", err);
                if (placeholder) {
                    placeholder.innerHTML = '<div style="color: var(--warning);">Error loading telemetry data</div>';
                }
            });
        return;
    }

    const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
    const groupLapsMap = {};
    let allShownLaps = [];
    activeGroups.forEach(g => {
        const sel = (mapSelections && mapSelections[g]) || [];
        const laps = Array.from(sel).map(id => {
            const lap = state.lapDataLookup[id];
            return lap ? { id, ...lap } : null;
        }).filter(l => l && l.points);
        groupLapsMap[g] = laps;
        allShownLaps = allShownLaps.concat(laps);
    });

    const hasAnyData = allShownLaps.length > 0;

    if (!hasAnyData) {
        if (placeholder) {
            placeholder.style.display = 'flex';
            placeholder.innerHTML = 'Select laps and move distance slider<br>to see slip angle vs lateral force';
        }
        if (chartDiv) chartDiv.style.display = 'none';
        return;
    }

    if (placeholder) placeholder.style.display = 'none';
    if (chartDiv) chartDiv.style.display = 'block';

    const has4WheelData = isComponentAvailable('lf_lat_fl') || isComponentAvailable('lf_lat_fr');
    const hasAxleData = !has4WheelData && (isComponentAvailable('lf_lat_f') || isComponentAvailable('lf_lat_r'));
    const forceUnit = hasAxleData ? 'g' : 'N';
    const forceDecimals = hasAxleData ? 3 : 1;

    const getFrontForce = (p) => {
        if (!p) return 0;
        if (has4WheelData) {
            return (parseFloat(p.lf_lat_fl) || 0) + (parseFloat(p.lf_lat_fr) || 0);
        } else if (hasAxleData) {
            return parseFloat(p.lf_lat_f) || 0;
        }
        return 0;
    };

    const getRearForce = (p) => {
        if (!p) return 0;
        if (has4WheelData) {
            return (parseFloat(p.lf_lat_rl) || 0) + (parseFloat(p.lf_lat_rr) || 0);
        } else if (hasAxleData) {
            return parseFloat(p.lf_lat_r) || 0;
        }
        return 0;
    };

    const data = [];
    const lapLength = state.trackData.lap_length;

    activeGroups.forEach(g => {
        const laps = groupLapsMap[g] || [];
        const isA = (g === 'A');
        const color = getGroupColor(g);
        const dash = 'solid';
        const width = isA ? 0.8 : 0.6;
        const baseAlpha = isA ? 1.0 : 0.8;
        const suffix = isA ? '' : ` (${g})`;

        laps.forEach((lap, idx) => {
            const filteredPoints = [];
            for (let j = 0; j < lap.points.length; j++) {
                const p = lap.points[j];
                let distDiff = p.dist - targetDist;
                if (distDiff > lapLength / 2) distDiff -= lapLength;
                else if (distDiff < -lapLength / 2) distDiff += lapLength;

                if (Math.abs(distDiff) <= 20) {
                    filteredPoints.push({ p, distDiff });
                }
            }

            filteredPoints.sort((a, b) => a.distDiff - b.distDiff);

            if (filteredPoints.length > 0) {
                const alpha = getLapAlpha(idx, laps.length, baseAlpha);

                // Front subplot
                data.push({
                    x: filteredPoints.map(item => item.p.sa_front || 0),
                    y: filteredPoints.map(item => getFrontForce(item.p)),
                    mode: 'lines+markers',
                    name: `Lap ${lap.lap_num} Front${suffix}`,
                    hoverinfo: 'skip',
                    xaxis: 'x',
                    yaxis: 'y',
                    line: { color: hexToRgba(color, alpha), width: width, dash: dash },
                    marker: { size: 3, color: hexToRgba(color, alpha) }
                });

                // Rear subplot
                data.push({
                    x: filteredPoints.map(item => item.p.sa_rear || 0),
                    y: filteredPoints.map(item => getRearForce(item.p)),
                    mode: 'lines+markers',
                    name: `Lap ${lap.lap_num} Rear${suffix}`,
                    hoverinfo: 'skip',
                    xaxis: 'x2',
                    yaxis: 'y2',
                    line: { color: hexToRgba(color, alpha), width: width, dash: dash },
                    marker: { size: 3, color: hexToRgba(color, alpha) }
                });

                // Highlight current cursor position (point closest to distDiff = 0)
                let minDiffIndex = -1;
                let minDiffVal = Infinity;
                filteredPoints.forEach((item, fIdx) => {
                    const absDiff = Math.abs(item.distDiff);
                    if (absDiff < minDiffVal) {
                        minDiffVal = absDiff;
                        minDiffIndex = fIdx;
                    }
                });

                if (minDiffIndex !== -1 && filteredPoints[minDiffIndex]) {
                    const curP = filteredPoints[minDiffIndex].p;
                    // Front Highlight
                    data.push({
                        x: [curP.sa_front || 0],
                        y: [getFrontForce(curP)],
                        mode: 'markers',
                        name: `Lap ${lap.lap_num} Front${suffix} Current`,
                        hoverinfo: 'skip',
                        showlegend: false,
                        xaxis: 'x',
                        yaxis: 'y',
                        marker: {
                            size: 10,
                            color: hexToRgba(color, 1.0),
                            line: { color: '#ffffff', width: 2 }
                        }
                    });

                    // Rear Highlight
                    data.push({
                        x: [curP.sa_rear || 0],
                        y: [getRearForce(curP)],
                        mode: 'markers',
                        name: `Lap ${lap.lap_num} Rear${suffix} Current`,
                        hoverinfo: 'skip',
                        showlegend: false,
                        xaxis: 'x2',
                        yaxis: 'y2',
                        marker: {
                            size: 10,
                            color: hexToRgba(color, 1.0),
                            line: { color: '#ffffff', width: 2 }
                        }
                    });
                }
            }
        });
    });

    // Average line trace per group
    activeGroups.forEach(g => {
        const groupLaps = groupLapsMap[g] || [];
        if (groupLaps.length === 0) return;

        const color = getGroupColor(g);
        const dash = 'solid';
        const width = 4;

        const avgGridPoints = [];
        for (let o = -20; o <= 20; o += 0.5) {
            let absoluteDist = targetDist + o;
            if (absoluteDist < 0) {
                absoluteDist += lapLength;
            } else if (absoluteDist >= lapLength) {
                absoluteDist -= lapLength;
            }

            const saFronts = [];
            const forceFronts = [];
            const saRears = [];
            const forceRears = [];
            const throttles = [];
            const brakes = [];
            const gForces = [];
            const tlFLs = [];
            const tlFRs = [];
            const tlRLs = [];
            const tlRRs = [];

            const keysToQuery = ['sa_front', 'sa_rear'];
            if (has4WheelData) {
                keysToQuery.push('lf_lat_fl', 'lf_lat_fr', 'lf_lat_rl', 'lf_lat_rr');
            } else if (hasAxleData) {
                keysToQuery.push('lf_lat_f', 'lf_lat_r');
            }

            if (activeColorMode === 'brake_throttle') {
                keysToQuery.push('throttle', 'brake');
            } else if (activeColorMode === 'longitudinal_accel') {
                keysToQuery.push('gx');
            } else if (activeColorMode === 'weight_transfer') {
                keysToQuery.push('tl_fl', 'tl_fr', 'tl_rl', 'tl_rr');
            }

            groupLaps.forEach(lap => {
                const p = getPointAtDistance(lap, absoluteDist, keysToQuery);
                if (p) {
                    saFronts.push(p.sa_front || 0);
                    forceFronts.push(getFrontForce(p));
                    saRears.push(p.sa_rear || 0);
                    forceRears.push(getRearForce(p));

                    if (activeColorMode === 'brake_throttle') {
                        throttles.push(p.throttle || 0);
                        brakes.push(p.brake || 0);
                    } else if (activeColorMode === 'longitudinal_accel') {
                        gForces.push(p.gx || 0);
                    } else if (activeColorMode === 'weight_transfer') {
                        tlFLs.push(p.tl_fl || 0);
                        tlFRs.push(p.tl_fr || 0);
                        tlRLs.push(p.tl_rl || 0);
                        tlRRs.push(p.tl_rr || 0);
                    }
                }
            });

            if (saFronts.length > 0) {
                const avgSaFront = saFronts.reduce((sum, v) => sum + v, 0) / saFronts.length;
                const avgForceFront = forceFronts.reduce((sum, v) => sum + v, 0) / forceFronts.length;
                const avgSaRear = saRears.reduce((sum, v) => sum + v, 0) / saRears.length;
                const avgForceRear = forceRears.reduce((sum, v) => sum + v, 0) / forceRears.length;

                const gridPt = {
                    saFront: avgSaFront,
                    forceFront: avgForceFront,
                    saRear: avgSaRear,
                    forceRear: avgForceRear
                };

                if (activeColorMode === 'brake_throttle') {
                    gridPt.throttle = throttles.reduce((sum, v) => sum + v, 0) / throttles.length;
                    gridPt.brake = brakes.reduce((sum, v) => sum + v, 0) / brakes.length;
                } else if (activeColorMode === 'longitudinal_accel') {
                    gridPt.gx = gForces.reduce((sum, v) => sum + v, 0) / gForces.length;
                } else if (activeColorMode === 'weight_transfer') {
                    gridPt.tl_fl = tlFLs.reduce((sum, v) => sum + v, 0) / tlFLs.length;
                    gridPt.tl_fr = tlFRs.reduce((sum, v) => sum + v, 0) / tlFRs.length;
                    gridPt.tl_rl = tlRLs.reduce((sum, v) => sum + v, 0) / tlRLs.length;
                    gridPt.tl_rr = tlRRs.reduce((sum, v) => sum + v, 0) / tlRRs.length;
                }

                avgGridPoints.push(gridPt);
            }
        }

        if (avgGridPoints.length > 0) {
            // Apply 11-point moving average smoothing (-5 to +5)
            const smoothedPoints = [];
            for (let i = 0; i < avgGridPoints.length; i++) {
                let sumSaFront = 0;
                let sumForceFront = 0;
                let sumSaRear = 0;
                let sumForceRear = 0;

                let sumThrottle = 0;
                let sumBrake = 0;
                let sumGx = 0;
                let sumTlFL = 0;
                let sumTlFR = 0;
                let sumTlRL = 0;
                let sumTlRR = 0;

                let count = 0;
                for (let k = -5; k <= 5; k++) {
                    const idx = i + k;
                    if (idx >= 0 && idx < avgGridPoints.length) {
                        sumSaFront += avgGridPoints[idx].saFront;
                        sumForceFront += avgGridPoints[idx].forceFront;
                        sumSaRear += avgGridPoints[idx].saRear;
                        sumForceRear += avgGridPoints[idx].forceRear;

                        if (activeColorMode === 'brake_throttle') {
                            sumThrottle += avgGridPoints[idx].throttle;
                            sumBrake += avgGridPoints[idx].brake;
                        } else if (activeColorMode === 'longitudinal_accel') {
                            sumGx += avgGridPoints[idx].gx;
                        } else if (activeColorMode === 'weight_transfer') {
                            sumTlFL += avgGridPoints[idx].tl_fl;
                            sumTlFR += avgGridPoints[idx].tl_fr;
                            sumTlRL += avgGridPoints[idx].tl_rl;
                            sumTlRR += avgGridPoints[idx].tl_rr;
                        }
                        count++;
                    }
                }

                const smoothedPt = {
                    saFront: sumSaFront / count,
                    forceFront: sumForceFront / count,
                    saRear: sumSaRear / count,
                    forceRear: sumForceRear / count
                };

                if (activeColorMode === 'brake_throttle') {
                    smoothedPt.throttle = sumThrottle / count;
                    smoothedPt.brake = sumBrake / count;
                } else if (activeColorMode === 'longitudinal_accel') {
                    smoothedPt.gx = sumGx / count;
                } else if (activeColorMode === 'weight_transfer') {
                    smoothedPt.tl_fl = sumTlFL / count;
                    smoothedPt.tl_fr = sumTlFR / count;
                    smoothedPt.tl_rl = sumTlRL / count;
                    smoothedPt.tl_rr = sumTlRR / count;
                    smoothedPt.loadFront = smoothedPt.tl_fl + smoothedPt.tl_fr;
                    smoothedPt.loadRear = smoothedPt.tl_rl + smoothedPt.tl_rr;
                }

                smoothedPoints.push(smoothedPt);
            }

            // Calculate baseline and max dev for weight transfer mode
            let meanFrontLoad = 0;
            let meanRearLoad = 0;
            let maxDevFront = 1.0;
            let maxDevRear = 1.0;

            if (activeColorMode === 'weight_transfer') {
                const totalF = smoothedPoints.reduce((sum, pt) => sum + pt.loadFront, 0);
                meanFrontLoad = totalF / smoothedPoints.length;
                const totalR = smoothedPoints.reduce((sum, pt) => sum + pt.loadRear, 0);
                meanRearLoad = totalR / smoothedPoints.length;

                smoothedPoints.forEach(pt => {
                    const devF = Math.abs(pt.loadFront - meanFrontLoad);
                    if (devF > maxDevFront) maxDevFront = devF;
                    const devR = Math.abs(pt.loadRear - meanRearLoad);
                    if (devR > maxDevRear) maxDevRear = devR;
                });
            }

            // Draw color-encoded segments
            for (let i = 0; i < smoothedPoints.length - 1; i++) {
                const pt1 = smoothedPoints[i];
                const pt2 = smoothedPoints[i + 1];

                let colorFront = '#ffffff';
                let colorRear = '#ffffff';
                let textFront = '';
                let textRear = '';

                if (activeColorMode === 'brake_throttle') {
                    let color = '#ffffff';
                    if (pt1.brake > 1.0) {
                        const intensity = Math.pow(pt1.brake / 100, 0.2);
                        const factor = 1 - intensity;
                        const gb = Math.round(255 * factor);
                        color = `rgb(255, ${gb}, ${gb})`;
                    } else if (pt1.throttle > 1.0) {
                        const factor = (100 - pt1.throttle) / 100;
                        const rb = Math.round(255 * factor);
                        color = `rgb(${rb}, 255, ${rb})`;
                    }
                    colorFront = color;
                    colorRear = color;

                    textFront = [
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt1.saFront.toFixed(2)} deg<br>Avg Force: ${pt1.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Throttle: ${pt1.throttle.toFixed(0)}%<br>Brake: ${pt1.brake.toFixed(0)}%`,
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt2.saFront.toFixed(2)} deg<br>Avg Force: ${pt2.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Throttle: ${pt2.throttle.toFixed(0)}%<br>Brake: ${pt2.brake.toFixed(0)}%`
                    ];
                    textRear = [
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt1.saRear.toFixed(2)} deg<br>Avg Force: ${pt1.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Throttle: ${pt1.throttle.toFixed(0)}%<br>Brake: ${pt1.brake.toFixed(0)}%`,
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt2.saRear.toFixed(2)} deg<br>Avg Force: ${pt2.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Throttle: ${pt2.throttle.toFixed(0)}%<br>Brake: ${pt2.brake.toFixed(0)}%`
                    ];
                } else if (activeColorMode === 'longitudinal_accel') {
                    let color = '#ffffff';
                    if (pt1.gx < 0) {
                        const factor = Math.min(1.0, -pt1.gx / 1.5);
                        const gb = Math.round(255 * (1 - factor));
                        color = `rgb(255, ${gb}, ${gb})`;
                    } else if (pt1.gx > 0) {
                        const factor = Math.min(1.0, pt1.gx / 0.8);
                        const rb = Math.round(255 * (1 - factor));
                        color = `rgb(${rb}, 255, ${rb})`;
                    }
                    colorFront = color;
                    colorRear = color;

                    textFront = [
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt1.saFront.toFixed(2)} deg<br>Avg Force: ${pt1.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Long Accel: ${pt1.gx.toFixed(2)} G`,
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt2.saFront.toFixed(2)} deg<br>Avg Force: ${pt2.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Long Accel: ${pt2.gx.toFixed(2)} G`
                    ];
                    textRear = [
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt1.saRear.toFixed(2)} deg<br>Avg Force: ${pt1.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Long Accel: ${pt1.gx.toFixed(2)} G`,
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt2.saRear.toFixed(2)} deg<br>Avg Force: ${pt2.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Long Accel: ${pt2.gx.toFixed(2)} G`
                    ];
                } else if (activeColorMode === 'weight_transfer') {
                    const diffF = pt1.loadFront - meanFrontLoad;
                    const factorF = Math.min(1.0, Math.abs(diffF) / maxDevFront);
                    const valF = Math.round(255 * (1 - factorF));
                    if (diffF > 0) {
                        colorFront = `rgb(255, ${valF}, ${valF})`;
                    } else {
                        colorFront = `rgb(${valF}, 255, ${valF})`;
                    }

                    const diffR = pt1.loadRear - meanRearLoad;
                    const factorR = Math.min(1.0, Math.abs(diffR) / maxDevRear);
                    const valR = Math.round(255 * (1 - factorR));
                    if (diffR > 0) {
                        colorRear = `rgb(255, ${valR}, ${valR})`;
                    } else {
                        colorRear = `rgb(${valR}, 255, ${valR})`;
                    }

                    textFront = [
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt1.saFront.toFixed(2)} deg<br>Avg Force: ${pt1.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Front Load: ${pt1.loadFront.toFixed(0)} N`,
                        `<b>Group ${g}</b><br>Front Slip Angle: ${pt2.saFront.toFixed(2)} deg<br>Avg Force: ${pt2.forceFront.toFixed(forceDecimals)} ${forceUnit}<br>Front Load: ${pt2.loadFront.toFixed(0)} N`
                    ];
                    textRear = [
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt1.saRear.toFixed(2)} deg<br>Avg Force: ${pt1.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Rear Load: ${pt1.loadRear.toFixed(0)} N`,
                        `<b>Group ${g}</b><br>Rear Slip Angle: ${pt2.saRear.toFixed(2)} deg<br>Avg Force: ${pt2.forceRear.toFixed(forceDecimals)} ${forceUnit}<br>Rear Load: ${pt2.loadRear.toFixed(0)} N`
                    ];
                }

                // Front Average Segment Trace
                data.push({
                    x: [pt1.saFront, pt2.saFront],
                    y: [pt1.forceFront, pt2.forceFront],
                    mode: 'lines',
                    hoverinfo: 'text',
                    hoverlabel: {
                        bgcolor: color,
                        bordercolor: '#ffffff',
                        font: { color: '#0f172a', size: 11, family: 'sans-serif' }
                    },
                    text: textFront,
                    xaxis: 'x',
                    yaxis: 'y',
                    line: {
                        color: colorFront,
                        width: width,
                        dash: dash
                    },
                    showlegend: false
                });

                // Rear Average Segment Trace
                data.push({
                    x: [pt1.saRear, pt2.saRear],
                    y: [pt1.forceRear, pt2.forceRear],
                    mode: 'lines',
                    hoverinfo: 'text',
                    hoverlabel: {
                        bgcolor: color,
                        bordercolor: '#ffffff',
                        font: { color: '#0f172a', size: 11, family: 'sans-serif' }
                    },
                    text: textRear,
                    xaxis: 'x2',
                    yaxis: 'y2',
                    line: {
                        color: colorRear,
                        width: width,
                        dash: dash
                    },
                    showlegend: false
                });
            }
        }
    });

    const config = { responsive: true, displayModeBar: false };
    const layout = {
        autosize: true,
        uirevision: true,
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        showlegend: false,
        margin: { t: 30, b: 35, l: 45, r: 15 },
        hovermode: 'closest',

        // Front subplot
        xaxis: {
            title: 'Front Slip Angle (deg)',
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: true,
            zerolinecolor: 'rgba(255,255,255,0.1)'
        },
        yaxis: {
            title: `Front Force (${forceUnit})`,
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: true,
            zerolinecolor: 'rgba(255,255,255,0.1)',
            domain: [0.58, 1.0]
        },

        // Rear subplot
        xaxis2: {
            title: 'Rear Slip Angle (deg)',
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: true,
            zerolinecolor: 'rgba(255,255,255,0.1)',
            anchor: 'y2'
        },
        yaxis2: {
            title: `Rear Force (${forceUnit})`,
            color: '#94a3b8',
            titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)',
            zeroline: true,
            zerolinecolor: 'rgba(255,255,255,0.1)',
            domain: [0.0, 0.42]
        },

        annotations: [
            {
                text: `Front Tyres (±20m at ${targetDist.toFixed(0)}m)`,
                xref: 'paper', yref: 'paper', x: 0, y: 1.05,
                showarrow: false,
                font: { size: 11, color: '#94a3b8' },
                xanchor: 'left'
            },
            {
                text: `Rear Tyres (±20m at ${targetDist.toFixed(0)}m)`,
                xref: 'paper', yref: 'paper', x: 0, y: 0.48,
                showarrow: false,
                font: { size: 11, color: '#94a3b8' },
                xanchor: 'left'
            }
        ]
    };

    Plotly.react('slip_angle-chart', data, layout, config);
}

export function updateTelemetryPlots(targetDist) {
    if (state.activeRightTab === 'acceleration') {
        updateAccelerationPlot(targetDist);
        return;
    }
    if (state.activeRightTab === 'slip_angle') {
        updateSlipAnglePlot(targetDist);
        return;
    }
    if (state.activeRightTab && state.activeRightTab !== 'cornering') {
        return;
    }

    const now = Date.now();
    if (now - lastPlotUpdate < 100) return;
    lastPlotUpdate = now;

    state.lapToPlotIndices.speed = {};
    state.lapToPlotIndices.braking = {};

    const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
    const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;

    const selectedIds = new Set();
    activeGroups.forEach(g => {
        ((mapSelections && mapSelections[g]) || []).forEach(id => selectedIds.add(id));
    });

    const lapTimeMap = {};
    let minTime = Infinity;
    let maxTime = -Infinity;

    selectedIds.forEach(id => {
        const lap = state.lapDataLookup[id];
        if (lap) {
            const t = parseLapTime(lap.lap_time);
            lapTimeMap[id] = t;
            if (t < minTime) minTime = t;
            if (t > maxTime) maxTime = t;
        }
    });

    // Collect speed and braking data per group
    const groupSpeedData = {};
    const groupBrakingData = {};
    let hasAnyData = false;

    activeGroups.forEach(g => {
        const sel = (mapSelections && mapSelections[g]) || [];
        const speedVals = [];
        const speedLaps = [];
        const speedTimes = [];
        const speedLapIds = [];
        const brakingPoints = [];

        sel.forEach(lapId => {
            const lap = state.lapDataLookup[lapId];
            if (lap) {
                const s = getSpeedAtDistance(lap, targetDist);
                if (s !== null) {
                    speedVals.push(s);
                    speedLaps.push(`Lap ${lap.lap_num}`);
                    speedTimes.push(lapTimeMap[lapId]);
                    speedLapIds.push(lapId);
                }

                const bps = getBrakingPointsInRange(lap, targetDist, 20);
                bps.forEach(bp => {
                    brakingPoints.push({
                        id: lapId,
                        bp: bp,
                        t: lapTimeMap[lapId],
                        lapNum: lap.lap_num
                    });
                });
            }
        });

        groupSpeedData[g] = { speedVals, speedLaps, speedTimes, speedLapIds };
        groupBrakingData[g] = brakingPoints;

        if (speedVals.length > 0 || brakingPoints.length > 0) {
            hasAnyData = true;
        }
    });

    const placeholder = document.getElementById('telemetry-chart-placeholder');
    const chartDiv = document.getElementById('telemetry-chart');

    if (!hasAnyData) {
        if (placeholder) {
            placeholder.style.display = 'flex';
            placeholder.innerHTML = 'Select laps and move distance slider<br>to see speed and braking analysis';
        }
        chartDiv.style.display = 'none';
        return;
    }

    if (placeholder) placeholder.style.display = 'none';
    chartDiv.style.display = 'block';

    const config = { responsive: true, displayModeBar: false };
    const data = [];
    const colorscale = 'Viridis';

    const getJitter = (lapId) => {
        const lap = state.lapDataLookup[lapId];
        if (!lap) return 0;
        return ((lap.lap_num * 137) % 100) / 200 - 0.25;
    };

    const transformTime = (t) => Math.pow(Math.max(0, t - minTime), 0.25);
    const transformedMax = transformTime(maxTime);

    let firstWithScale = true;
    const commonMarker = (times, showScale) => {
        const transformed = times.map(t => transformTime(t));

        let colorbar = undefined;
        if (showScale) {
            const range = maxTime - minTime;
            const steps = [0, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0].filter(s => s < range);
            if (steps.length > 6) steps.splice(6);
            steps.push(range);

            colorbar = {
                orientation: 'h', y: 0, thickness: 12,
                title: { text: 'Lap Time', font: { size: 10, color: '#94a3b8' }, side: 'top' },
                tickvals: steps.map(s => Math.pow(s, 0.25)),
                ticktext: steps.map(s => (minTime + s).toFixed(2)),
                tickfont: { size: 9, color: '#94a3b8' },
                len: 0.9
            };
        }

        return {
            size: 8, opacity: 1.0, color: transformed, colorscale: colorscale,
            cmin: 0, cmax: transformedMax, showscale: showScale, reversescale: true,
            colorbar: colorbar,
            line: { width: 1, color: 'rgba(255,255,255,0.3)' }
        };
    };

    // Render Speed Violins and Scatters for each group
    activeGroups.forEach((g, gIdx) => {
        const sData = groupSpeedData[g];
        if (!sData || sData.speedVals.length === 0) return;

        const xCenter = gIdx + 1;
        const color = getGroupColor(g);

        data.push({
            type: 'violin', x: new Array(sData.speedVals.length).fill(xCenter), y: sData.speedVals, x0: xCenter, name: `Group ${g}`,
            hoverinfo: 'skip', points: false,
            line: { color: color, width: 1.5 }, fillcolor: hexToRgba(color, 0.2),
            box: { visible: false, width: 0.15 }, meanline: { visible: true },
            width: 0.5
        });

        const scatterCurve = data.length;
        const xVals = sData.speedLapIds.map(id => xCenter + getJitter(id));

        data.push({
            type: 'scatter', x: xVals, y: sData.speedVals, name: `Group ${g}`, text: sData.speedLaps, customdata: sData.speedTimes,
            mode: 'markers',
            hovertemplate: '<b>%{text}</b><br>Speed: %{y:.1f} km/h<br>Time: %{customdata:.3f}s<extra></extra>',
            marker: commonMarker(sData.speedTimes, firstWithScale),
            selected: { marker: { size: 14, line: { width: 2.5, color: '#ffffff' } } }
        });

        sData.speedLapIds.forEach((id, ptIdx) => {
            if (!state.lapToPlotIndices.speed[id]) state.lapToPlotIndices.speed[id] = [];
            state.lapToPlotIndices.speed[id].push({ curveNumber: scatterCurve, pointNumber: ptIdx });
        });
        firstWithScale = false;
    });

    // Render Braking Violins and Scatters for each group
    activeGroups.forEach((g, gIdx) => {
        const bPoints = groupBrakingData[g];
        if (!bPoints || bPoints.length === 0) return;

        const xCenter = gIdx + 1;
        const color = getGroupColor(g);
        const bVals = bPoints.map(p => p.bp);
        const bTimes = bPoints.map(p => p.t);

        data.push({
            type: 'violin', x: new Array(bVals.length).fill(xCenter), y: bVals, x0: xCenter, name: `Group ${g}`, yaxis: 'y2', xaxis: 'x2',
            hoverinfo: 'skip', points: false,
            line: { color: color, width: 1.5 }, fillcolor: hexToRgba(color, 0.2),
            box: { visible: false, width: 0.15 }, meanline: { visible: true },
            width: 0.5
        });

        const scatterCurve = data.length;

        data.push({
            type: 'scatter', x: bPoints.map(p => xCenter + getJitter(p.id)), y: bVals,
            name: `Group ${g}`, text: bPoints.map(p => `Lap ${p.lapNum}`), customdata: bTimes,
            yaxis: 'y2', xaxis: 'x2', mode: 'markers',
            hovertemplate: '<b>%{text}</b><br>Dist: %{y:.1f} m<br>Time: %{customdata:.3f}s<extra></extra>',
            marker: commonMarker(bTimes, firstWithScale),
            selected: { marker: { size: 14, line: { width: 2.5, color: '#ffffff' } } }
        });

        bPoints.forEach((p, idx) => {
            if (!state.lapToPlotIndices.braking[p.id]) state.lapToPlotIndices.braking[p.id] = [];
            state.lapToPlotIndices.braking[p.id].push({ curveNumber: scatterCurve, pointNumber: idx });
        });
        firstWithScale = false;
    });

    const xRange = [0.4, activeGroups.length + 0.6];

    const tickvals = activeGroups.map((_, i) => i + 1);
    const ticktext = activeGroups;

    const layout = {
        autosize: true,
        uirevision: true,
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        showlegend: false,
        margin: { t: 5, b: 35, l: 45, r: 15 },
        hovermode: 'closest',
        yaxis: {
            title: 'Speed (km/h)', color: '#94a3b8', titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)', zeroline: false,
            domain: [0.53, 0.98]
        },
        yaxis2: {
            title: 'Dist (m)', color: '#94a3b8', titlefont: { size: 10 },
            gridcolor: 'rgba(255,255,255,0.05)', zeroline: false,
            domain: [0.05, 0.50]
        },
        xaxis: {
            range: xRange, tickvals: tickvals, ticktext: ticktext,
            color: '#94a3b8', gridcolor: 'rgba(255,255,255,0.05)'
        },
        xaxis2: {
            anchor: 'y2', range: xRange, tickvals: tickvals, ticktext: ticktext,
            color: '#94a3b8', gridcolor: 'rgba(255,255,255,0.05)', showticklabels: false
        },
        shapes: [{
            type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y2', y0: targetDist, y1: targetDist,
            line: { color: 'rgba(255, 255, 255, 0.2)', width: 1, dash: 'dash' }
        }],
        annotations: [
            {
                text: `Speeds at ${targetDist.toFixed(0)}m`,
                xref: 'paper', yref: 'paper', x: 0, y: 1.0,
                showarrow: false, font: { size: 11, color: '#94a3b8' }, xanchor: 'left'
            },
            {
                text: `Braking Starts (±20m)`,
                xref: 'paper', yref: 'paper', x: 0, y: 0.52,
                showarrow: false, font: { size: 11, color: '#94a3b8' }, xanchor: 'left'
            }
        ]
    };

    Plotly.react('telemetry-chart', data, layout, config);
}

export function renderDeltaPlot() {
    const targetId = 'plot-area-delta';
    const targetEl = document.getElementById(targetId);
    if (!targetEl) return;

    if (typeof Plotly === 'undefined') return;

    try {
        const data = [];
        state.bottomPlotIndices = state.bottomPlotIndices || {};
        state.bottomPlotIndices['plot-area-delta'] = {};

        // Use the fastest selected lap in group A as the reference lap (or fastest selected lap overall)
        const refLap = state.fastestGroupALap || state.fastestSelectedLap;
        const refLapId = state.fastestGroupALapId || state.fastestSelectedLapId || (refLap && (refLap.lapId || `${refLap.session_id}-${refLap.lap_num}`));

        const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
        const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
        const groupLapsMap = {};
        let totalLapsCount = 0;
        let allLapsInDelta = [];

        activeGroups.forEach(g => {
            const sel = (mapSelections && mapSelections[g]) || [];
            const laps = Array.from(sel).map(id => {
                return { lapId: id, ...state.lapDataLookup[id] };
            }).filter(l => l && l.points && l.points.length > 0);
            groupLapsMap[g] = laps;
            totalLapsCount += laps.length;
            allLapsInDelta = allLapsInDelta.concat(laps);
        });

        if (!refLap || totalLapsCount < 1) {
            clearPlotHeatmap(targetEl);
            Plotly.purge(targetEl);
            state.deltaPlotInitialized = false;
            return;
        }

        const refPoints = refLap.points;
        let startDist = 0;
        if (state.sortMode === 'turn' && state.trackData && state.trackData.turns) {
            const turn = state.trackData.turns[state.currentTurnIdx];
            if (turn) startDist = turn.start;
        }

        const refAtStart = getPointAtDistance(refLap, startDist, 'time');
        const refStartTime = refAtStart ? refAtStart.time : refPoints[0].time;
        const refOfficialTime = parseLapTime(refLap.lap_time);
        const maxDist = (state.trackData && state.trackData.lap_length) ? state.trackData.lap_length : 999999;

        if (refStartTime === undefined) {
            clearPlotHeatmap(targetEl);
            Plotly.purge(targetEl);
            state.deltaPlotInitialized = false;
            return;
        }

        const computeDeltaTrace = (lap) => {
            const x = [];
            const y = [];
            const lapAtStart = getPointAtDistance(lap, startDist, 'time');
            const lapStartTime = lapAtStart ? lapAtStart.time : lap.points[0].time;
            if (lapStartTime === undefined) return null;

            let lastD = -1;
            const targetDists = [];
            const refTimes = [];
            for (let j = 0; j < refPoints.length; j += 4) {
                const rp = refPoints[j];
                const d = rp.dist;

                // Robustness checks: only plot within track limits and official lap time
                if (d < 0) continue;
                if (d > maxDist + 10) break; // Allow a small buffer beyond track length
                if (d <= lastD) continue; // Avoid vertical lines if reference is stationary
                lastD = d;

                const tRef = rp.time - refStartTime;
                if (tRef > refOfficialTime + 0.5) break; // Stop if reference lap goes way beyond official time

                targetDists.push(d);
                refTimes.push(tRef);
            }

            const interpolatedPoints = getPointsAtDistancesMonotonic(lap, targetDists, 'time');
            for (let k = 0; k < targetDists.length; k++) {
                const pLap = interpolatedPoints[k];
                if (pLap && typeof pLap.time === 'number') {
                    const tLap = pLap.time - lapStartTime;
                    const delta = tLap - refTimes[k];
                    if (!isNaN(delta)) {
                        x.push(targetDists[k]);
                        y.push(delta);
                    }
                }
            }

            if (x.length > 0) {
                return { x, y };
            }
            return null;
        };

        const uniqueDeltaSids = new Set(allLapsInDelta.map(l => l.sessionId || l.session_id).filter(Boolean));
        const isMultiSessionDelta = uniqueDeltaSids.size > 1;

        const formatDeltaLabel = (lap, suffix = '') => {
            const sName = lap.sessionName || lap.session_name || '';
            if (isMultiSessionDelta && sName) {
                return `${sName} L${lap.lap_num}${suffix}`;
            }
            return `Lap ${lap.lap_num}${suffix}`;
        };

        const currentRange = (state.globalTelemetryXRange && state.globalTelemetryXRange.length === 2)
            ? state.globalTelemetryXRange
            : (state.trackData && state.trackData.lap_length ? [0, state.trackData.lap_length] : [0, 1000]);

        const heatmapSeries = [];
        let hmMin = Infinity;
        let hmMax = -Infinity;
        const nonEmptyGroups = activeGroups.filter(g => (groupLapsMap[g] || []).length > 0);

        activeGroups.forEach(g => {
            const laps = groupLapsMap[g] || [];
            if (laps.length === 0) return;
            const isA = (g === 'A');
            const suffix = isA ? '' : ` (${g})`;
            const color = getGroupColor(g);
            const baseAlpha = isA ? 1.0 : 0.8;

            if (laps.length >= HEATMAP_LAP_THRESHOLD) {
                const seriesLabel = nonEmptyGroups.length > 1 ? `Δt (${g})` : 'Δt';
                const curves = [];

                sortLapsByTime(laps).forEach(lap => {
                    const traceData = computeDeltaTrace(lap);
                    if (traceData) {
                        for (let k = 0; k < traceData.x.length; k++) {
                            const dx = traceData.x[k];
                            const dy = traceData.y[k];
                            if (dx >= currentRange[0] && dx <= currentRange[1] && typeof dy === 'number' && !isNaN(dy)) {
                                if (dy < hmMin) hmMin = dy;
                                if (dy > hmMax) hmMax = dy;
                            }
                        }
                        curves.push({
                            lapId: lap.lapId,
                            lapNum: lap.lap_num,
                            isOutlap: !!lap.is_outlap,
                            sessionId: lap.sessionId || lap.session_id,
                            group: g,
                            dash: 'solid',
                            x: traceData.x,
                            y: traceData.y
                        });
                    }
                });

                if (curves.length > 0) {
                    heatmapSeries.push({
                        id: `delta_${g}`,
                        baseName: seriesLabel,
                        label: seriesLabel,
                        group: g,
                        color,
                        yaxis: 'y',
                        visible: true,
                        curves
                    });
                }
            } else {
                const lapsToDelta = sortLapsByTime(laps.filter(l => l.lapId !== refLapId));
                lapsToDelta.forEach((lap, i) => {
                    const traceData = computeDeltaTrace(lap);
                    if (traceData) {
                        for (let k = 0; k < traceData.x.length; k++) {
                            const dx = traceData.x[k];
                            const dy = traceData.y[k];
                            if (dx >= currentRange[0] && dx <= currentRange[1] && typeof dy === 'number' && !isNaN(dy)) {
                                if (dy < hmMin) hmMin = dy;
                                if (dy > hmMax) hmMax = dy;
                            }
                        }
                        const alpha = getLapAlpha(i, lapsToDelta.length, baseAlpha);
                        state.bottomPlotIndices['plot-area-delta'][lap.lapId] = state.bottomPlotIndices['plot-area-delta'][lap.lapId] || [];
                        state.bottomPlotIndices['plot-area-delta'][lap.lapId].push(data.length);
                        data.push({
                            x: traceData.x, y: traceData.y, mode: 'lines',
                            name: formatDeltaLabel(lap, suffix),
                            line: { color: hexToRgba(color, alpha), width: 2, dash: 'solid' },
                            hoverinfo: 'none',
                            meta: { lapNum: lap.lap_num, isOutlap: !!lap.is_outlap, sessionId: lap.sessionId || lap.session_id, lapKey: lap.lapId, valueLabel: 'Δt' }
                        });
                    }
                });
            }
        });

        const useHeatmap = heatmapSeries.length > 0;
        if (useHeatmap) {
            if (data.length === 0) {
                const s0 = heatmapSeries[0];
                data.push({
                    x: [null], y: [null], mode: 'lines',
                    name: s0.baseName,
                    line: { color: hexToRgba(s0.color, 1.0), width: 2, dash: 'solid' },
                    hoverinfo: 'none',
                    showlegend: false,
                    meta: { isHeatmapScaffold: true }
                });
            }
        } else {
            clearPlotHeatmap(targetEl);
        }

        const layout = {
            uirevision: `${currentRange[0]}_${currentRange[1]}`,
            dragmode: 'pan',
            margin: { t: 30, b: 25, l: 80, r: 20 },
            paper_bgcolor: 'rgba(0,0,0,0)',
            plot_bgcolor: 'rgba(0,0,0,0)',
            font: { color: '#94a3b8', size: 10 },
            showlegend: false,
            xaxis: {
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                range: currentRange,
                fixedrange: false
            },
            yaxis: {
                title: 'Time Delta (s)',
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: true,
                zerolinecolor: 'rgba(255,255,255,0.4)',
                color: '#94a3b8',
                fixedrange: true,
                autorange: false
            },
            annotations: [
                {
                    text: `Time Delta to ${formatDeltaLabel(refLap)}`,
                    xref: 'paper', yref: 'paper', x: 0, y: 1.0,
                    showarrow: false, font: { size: 11, color: '#94a3b8' }, xanchor: 'left'
                }
            ]
        };

        if (useHeatmap && hmMin !== Infinity && hmMax !== -Infinity) {
            const span = hmMax - hmMin;
            const padding = Math.max(0.01, span * 0.15);
            layout.yaxis.range = [hmMin - padding, hmMax + padding];
        }

        addCommonPlotElements(layout);

        const config = { responsive: true, displayModeBar: false, scrollZoom: true };
        if (!state.deltaPlotInitialized) {
            const plotPromise = Plotly.newPlot(targetEl, data, layout, config);
            state.deltaPlotInitialized = true;
            if (useHeatmap) {
                attachOrUpdatePlotHeatmap(targetEl, heatmapSeries);
                if (plotPromise && typeof plotPromise.then === 'function') {
                    plotPromise.then(() => renderPlotHeatmapCanvas(targetEl));
                }
            }
        } else {
            Plotly.react(targetEl, data, layout, config);
            if (useHeatmap) {
                attachOrUpdatePlotHeatmap(targetEl, heatmapSeries);
            }
            updateDeltaYLim();
        }
        attachBottomPlotHover(targetEl);
    } catch (e) {
        console.error("Delta Plot Error:", e);
    }
}

export function renderSpeedPlot() {
    const targetId = 'plot-area-speed';
    const targetEl = document.getElementById(targetId);
    if (!targetEl) return;

    if (typeof Plotly === 'undefined') return;

    try {
        const data = [];
        state.bottomPlotIndices = state.bottomPlotIndices || {};
        state.bottomPlotIndices['plot-area-speed'] = {};

        const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
        const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
        const groupLapsMap = {};
        let totalLapsCount = 0;
        let allLapsInSpeed = [];

        activeGroups.forEach(g => {
            const sel = (mapSelections && mapSelections[g]) || [];
            const laps = Array.from(sel).map(id => {
                return { lapId: id, ...state.lapDataLookup[id] };
            }).filter(l => l && l.points && l.points.length > 0);
            groupLapsMap[g] = laps;
            totalLapsCount += laps.length;
            allLapsInSpeed = allLapsInSpeed.concat(laps);
        });

        if (totalLapsCount < 1) {
            clearPlotHeatmap(targetEl);
            Plotly.purge(targetEl);
            state.speedPlotInitialized = false;
            return;
        }

        const uniqueSpeedSids = new Set(allLapsInSpeed.map(l => l.sessionId || l.session_id).filter(Boolean));
        const isMultiSessionSpeed = uniqueSpeedSids.size > 1;

        const formatSpeedLabel = (lap, suffix = '') => {
            const sName = lap.sessionName || lap.session_name || '';
            if (isMultiSessionSpeed && sName) {
                return `${sName} L${lap.lap_num}${suffix}`;
            }
            return `Lap ${lap.lap_num}${suffix}`;
        };

        const maxDist = (state.trackData && state.trackData.lap_length) ? state.trackData.lap_length : 999999;
        const currentRange = (state.globalTelemetryXRange && state.globalTelemetryXRange.length === 2)
            ? state.globalTelemetryXRange
            : (state.trackData && state.trackData.lap_length ? [0, state.trackData.lap_length] : [0, 1000]);

        const heatmapSeries = [];
        let hmMin = Infinity;
        let hmMax = -Infinity;
        const nonEmptyGroups = activeGroups.filter(g => (groupLapsMap[g] || []).length > 0);

        activeGroups.forEach(g => {
            const laps = groupLapsMap[g] || [];
            if (laps.length === 0) return;
            const isA = (g === 'A');
            const suffix = isA ? '' : ` (${g})`;
            const color = getGroupColor(g);
            const baseAlpha = isA ? 1.0 : 0.8;

            if (laps.length >= HEATMAP_LAP_THRESHOLD) {
                const seriesLabel = nonEmptyGroups.length > 1 ? `Speed (${g})` : 'Speed';
                const curves = [];

                sortLapsByTime(laps).forEach(lap => {
                    const x = [];
                    const y = [];
                    const points = lap.points;
                    for (let j = 0; j < points.length; j += 4) {
                        const p = points[j];
                        const d = p.dist;
                        if (d < 0) continue;
                        if (d > maxDist + 10) break;
                        x.push(d);
                        y.push(p.speed);
                        if (d >= currentRange[0] && d <= currentRange[1] && typeof p.speed === 'number' && !isNaN(p.speed)) {
                            if (p.speed < hmMin) hmMin = p.speed;
                            if (p.speed > hmMax) hmMax = p.speed;
                        }
                    }
                    if (x.length > 0) {
                        curves.push({
                            lapId: lap.lapId,
                            lapNum: lap.lap_num,
                            isOutlap: !!lap.is_outlap,
                            sessionId: lap.sessionId || lap.session_id,
                            group: g,
                            dash: 'solid',
                            x,
                            y
                        });
                    }
                });

                if (curves.length > 0) {
                    heatmapSeries.push({
                        id: `speed_${g}`,
                        baseName: seriesLabel,
                        label: seriesLabel,
                        group: g,
                        color,
                        yaxis: 'y',
                        visible: true,
                        curves
                    });
                }
            } else {
                const lapsToSpeed = sortLapsByTime(laps);
                lapsToSpeed.forEach((lap, i) => {
                    const x = [];
                    const y = [];
                    const points = lap.points;

                    for (let j = 0; j < points.length; j += 4) {
                        const p = points[j];
                        const d = p.dist;
                        if (d < 0) continue;
                        if (d > maxDist + 10) break;

                        x.push(d);
                        y.push(p.speed);
                        if (d >= currentRange[0] && d <= currentRange[1] && typeof p.speed === 'number' && !isNaN(p.speed)) {
                            if (p.speed < hmMin) hmMin = p.speed;
                            if (p.speed > hmMax) hmMax = p.speed;
                        }
                    }

                    if (x.length > 0) {
                        const alpha = getLapAlpha(i, lapsToSpeed.length, baseAlpha);
                        state.bottomPlotIndices['plot-area-speed'][lap.lapId] = state.bottomPlotIndices['plot-area-speed'][lap.lapId] || [];
                        state.bottomPlotIndices['plot-area-speed'][lap.lapId].push(data.length);
                        data.push({
                            x: x, y: y, mode: 'lines',
                            name: formatSpeedLabel(lap, suffix),
                            line: { color: hexToRgba(color, alpha), width: 2, dash: 'solid' },
                            hoverinfo: 'none',
                            meta: { lapNum: lap.lap_num, isOutlap: !!lap.is_outlap, sessionId: lap.sessionId || lap.session_id, lapKey: lap.lapId, valueLabel: 'Speed' }
                        });
                    }
                });
            }
        });

        const useHeatmap = heatmapSeries.length > 0;
        if (useHeatmap) {
            if (data.length === 0) {
                const s0 = heatmapSeries[0];
                data.push({
                    x: [null], y: [null], mode: 'lines',
                    name: s0.baseName,
                    line: { color: hexToRgba(s0.color, 1.0), width: 2, dash: 'solid' },
                    hoverinfo: 'none',
                    showlegend: false,
                    meta: { isHeatmapScaffold: true }
                });
            }
        } else {
            clearPlotHeatmap(targetEl);
        }

        const layout = {
            uirevision: `${currentRange[0]}_${currentRange[1]}`,
            dragmode: 'pan',
            margin: { t: 30, b: 25, l: 80, r: 20 },
            paper_bgcolor: 'rgba(0,0,0,0)',
            plot_bgcolor: 'rgba(0,0,0,0)',
            font: { color: '#94a3b8', size: 10 },
            showlegend: false,
            xaxis: {
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                range: currentRange,
                fixedrange: false
            },
            yaxis: {
                title: 'Speed (km/h)',
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                color: '#94a3b8',
                fixedrange: true,
                autorange: false
            },
            annotations: [
                {
                    text: `Speed Analysis`,
                    xref: 'paper', yref: 'paper', x: 0, y: 1.0,
                    showarrow: false, font: { size: 11, color: '#94a3b8' }, xanchor: 'left'
                }
            ]
        };

        if (useHeatmap && hmMin !== Infinity && hmMax !== -Infinity) {
            const span = hmMax - hmMin;
            const padding = Math.max(1, span * 0.1);
            layout.yaxis.range = [Math.max(0, hmMin - padding), hmMax + padding];
        }

        addCommonPlotElements(layout);

        const config = { responsive: true, displayModeBar: false, scrollZoom: true };
        if (!state.speedPlotInitialized) {
            const plotPromise = Plotly.newPlot(targetEl, data, layout, config);
            state.speedPlotInitialized = true;
            if (useHeatmap) {
                attachOrUpdatePlotHeatmap(targetEl, heatmapSeries);
                if (plotPromise && typeof plotPromise.then === 'function') {
                    plotPromise.then(() => renderPlotHeatmapCanvas(targetEl));
                }
            }
        } else {
            Plotly.react(targetEl, data, layout, config);
            if (useHeatmap) {
                attachOrUpdatePlotHeatmap(targetEl, heatmapSeries);
            }
            updateSpeedYLim();
        }
        attachBottomPlotHover(targetEl);
    } catch (e) {
        console.error("Speed Plot Error:", e);
    }
}

export function renderExpandablePlots() {
    if (!state.allSessionsData || state.allSessionsData.length === 0) {
        return;
    }
    if (state.speedPlotVisible) {
        renderSpeedPlot();
    }
    if (state.deltaPlotVisible) {
        renderDeltaPlot();
    }

    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(activeTab => {
            renderSingleChannelPlot(activeTab);
        });
    }
}

export function renderSingleChannelPlot(activeTab) {
    if (!state.allSessionsData || state.allSessionsData.length === 0) {
        return;
    }
    const targetId = 'plot-area-' + activeTab;
    const targetEl = document.getElementById(targetId);

    const lazyTabs = ['steering', 'rps', 'gforce', 'gyro', 'slide', 'patch_vel', 'force', 'tyre_load', 'slip_angle', 'gaze', 'eeg', 'ecg', 'emg'];
    const isCustomGroup = Boolean(state.customPlotGroups && state.customPlotGroups.has(activeTab));

    if (lazyTabs.includes(activeTab) || isCustomGroup) {
        if (!loadedChannels.has(activeTab)) {
            if (pendingSinglePlotRenders.has(activeTab)) {
                return;
            }

            if (targetEl) {
                clearPlotHeatmap(targetEl);
                Plotly.purge(targetEl);
                targetEl.innerHTML = `
                    <div style="display: flex; align-items: center; justify-content: center; height: 100%; color: #94a3b8; font-size: 14px;">
                        <div style="display: flex; flex-direction: column; align-items: center; gap: 8px;">
                            <div class="loading-spinner" style="width: 24px; height: 24px; border: 2px solid rgba(255,255,255,0.1); border-top-color: #38bdf8; border-radius: 50%; animation: spin 1s linear infinite;"></div>
                            <div>Loading channel data...</div>
                        </div>
                    </div>
                `;
                if (!document.getElementById('spin-keyframes')) {
                    const style = document.createElement('style');
                    style.id = 'spin-keyframes';
                    style.innerHTML = '@keyframes spin { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }';
                    document.head.appendChild(style);
                }
            }

            if (!isChannelAvailable(activeTab)) {
                if (targetEl) {
                    const formattedName = activeTab.charAt(0).toUpperCase() + activeTab.slice(1).replace('_', ' ');
                    targetEl.innerHTML = `
                        <div style="display: flex; align-items: center; justify-content: center; height: 100%; color: var(--text-muted, #94a3b8); font-size: 13px;">
                            ${escHtml(formattedName)} telemetry is not available for this session
                        </div>
                    `;
                }
                return;
            }

            pendingSinglePlotRenders.add(activeTab);
            ensureChannelLoaded(activeTab)
                .then(() => {
                    pendingSinglePlotRenders.delete(activeTab);
                    if (state.activePlotChannels.has(activeTab) && loadedChannels.has(activeTab)) {
                        if (targetEl) {
                            clearPlotHeatmap(targetEl);
                            Plotly.purge(targetEl);
                            targetEl.innerHTML = '';
                        }
                        renderSingleChannelPlot(activeTab);
                    }
                })
                .catch(err => {
                    pendingSinglePlotRenders.delete(activeTab);
                    console.error(`Error loading telemetry channel ${activeTab}:`, err);
                    if (targetEl) {
                        targetEl.innerHTML = `
                            <div style="display: flex; align-items: center; justify-content: center; height: 100%; color: var(--warning); font-size: 14px;">
                                Error loading telemetry channel
                            </div>
                        `;
                    }
                });
            return;
        }
    }

    const originalDescriptor = Object.getOwnPropertyDescriptor(state, 'currentActivePlotTab');
    Object.defineProperty(state, 'currentActivePlotTab', {
        get: () => activeTab,
        configurable: true
    });
    const prevCollector = _activeHeatmapCollector;
    try {
        state.bottomPlotIndices = state.bottomPlotIndices || {};
        state.bottomPlotIndices[targetId] = {};

        const data = [];

        const activeGroups = state.getActiveGroups ? state.getActiveGroups().filter(g => state.isGroupVisible(g, 'map')) : ['A', 'B'];
        const mapSelections = state.getGroupSelections ? state.getGroupSelections('map') : state.groupSelections;
        const groupLapsMap = {};
        let anyGroupUsesHeatmap = false;
        activeGroups.forEach(g => {
            const sel = (mapSelections && mapSelections[g]) || [];
            const sorted = sortLapsByTime(Array.from(sel).map(id => {
                const lap = state.lapDataLookup[id];
                return lap ? { id, ...lap } : null;
            }).filter(l => l && l.points && l.points.length > 0));
            const groupUsesHeatmap = sorted.length >= HEATMAP_LAP_THRESHOLD;
            if (groupUsesHeatmap) anyGroupUsesHeatmap = true;
            groupLapsMap[g] = sorted.map(l => ({ ...l, _group: g, _useHeatmap: groupUsesHeatmap }));
        });

        _activeHeatmapCollector = anyGroupUsesHeatmap ? new Map() : null;

        const currentRange = (state.globalTelemetryXRange && state.globalTelemetryXRange.length === 2)
            ? state.globalTelemetryXRange
            : (state.trackData && state.trackData.lap_length ? [0, state.trackData.lap_length] : [0, 1000]);

        const layout = {
            uirevision: `${currentRange[0]}_${currentRange[1]}`,
            dragmode: 'pan',
            margin: { t: 30, b: 25, l: 80, r: 20 },
            paper_bgcolor: 'rgba(0,0,0,0)',
            plot_bgcolor: 'rgba(0,0,0,0)',
            font: { color: '#94a3b8', size: 10 },
            showlegend: false,
            xaxis: {
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                range: currentRange,
                fixedrange: false
            },
            yaxis: {
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                color: '#94a3b8',
                fixedrange: true
            },
            annotations: [
                {
                    text: 'Dist (m)', xref: 'paper', yref: 'paper', x: 0, y: 0,
                    xanchor: 'right', yanchor: 'middle', xshift: -10, yshift: -9,
                    showarrow: false, font: { size: 10, color: '#94a3b8' }
                }
            ]
        };

        if (isCustomGroup) {
            const customGroup = state.customPlotGroups.get(state.currentActivePlotTab);
            const groupChannels = (customGroup && Array.isArray(customGroup.channels)) ? customGroup.channels : [];
            layout.yaxis.title = (customGroup && (customGroup.y_label || customGroup.label)) || state.currentActivePlotTab;
            layout.showlegend = false;

            if (customGroup && Array.isArray(customGroup.y_range) && customGroup.y_range.length === 2) {
                layout.yaxis.range = [Number(customGroup.y_range[0]), Number(customGroup.y_range[1])];
                layout.yaxis.autorange = false;
            }

            const hasY2 = Boolean(
                (customGroup && customGroup.y2_label) ||
                groupChannels.some(c => c && c.yaxis === 'y2')
            );
            if (hasY2) {
                layout.yaxis2 = {
                    title: (customGroup && customGroup.y2_label) ? customGroup.y2_label : '',
                    overlaying: 'y',
                    side: 'right',
                    gridcolor: 'rgba(255,255,255,0)',
                    zeroline: false,
                    color: '#94a3b8',
                    fixedrange: true
                };
                layout.margin.r = 55;
            }

            state.customPlotActiveComponents = state.customPlotActiveComponents || {};
            if (!state.customPlotActiveComponents[state.currentActivePlotTab]) {
                state.customPlotActiveComponents[state.currentActivePlotTab] = {};
            }
            const compState = state.customPlotActiveComponents[state.currentActivePlotTab];
            groupChannels.forEach(ch => {
                if (compState[ch.channel_id] === undefined) {
                    compState[ch.channel_id] = true;
                }
            });

            const colorMode = (customGroup && customGroup.color_mode === 'lap') ? 'lap' : 'channel';
            const applyAlpha = (c, a) => (String(c || '').startsWith('#') ? hexToRgba(c, a) : (c || `rgba(56, 189, 248, ${a})`));

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const groupDash = g === 'A' ? 'solid' : (g === 'B' ? 'dash' : (g === 'C' ? 'dot' : 'dashdot'));
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.85;
                const suffix = isA ? '' : ` (${g})`;
                const groupColor = getGroupColor(g);

                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    groupChannels.forEach((ch, chIdx) => {
                        if (compState[ch.channel_id] === false) return;
                        const fieldKey = customChannelFieldKey(ch.channel_id);
                        const traceColor = colorMode === 'lap'
                            ? hexToRgba(groupColor, alpha)
                            : applyAlpha(ch.color || '#38bdf8', alpha);
                        const traceDash = colorMode === 'lap'
                            ? (groupChannels.length > 1 ? ['solid', 'dash', 'dot', 'dashdot'][chIdx % 4] : groupDash)
                            : groupDash;
                        const valLabel = ch.unit ? `${ch.label} (${ch.unit})` : ch.label;
                        addTrace(
                            data,
                            lap,
                            fieldKey,
                            traceColor,
                            width,
                            traceDash,
                            `${ch.label}${suffix}`,
                            ch.yaxis === 'y2' ? 'y2' : 'y',
                            false,
                            valLabel
                        );
                    });
                });
            });
        } else if (state.currentActivePlotTab === 'pedals') {
            layout.yaxis.title = 'Inputs (%)';
            layout.yaxis.range = [0, 105];
            layout.yaxis.autorange = false;
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    addTrace(data, lap, 'throttle', `rgba(34, 197, 94, ${alpha})`, width, dash, `Throttle${suffix}`);
                    addTrace(data, lap, 'brake', `rgba(239, 68, 68, ${alpha})`, width, dash, `Brake${suffix}`);
                });
            });
        } else if (state.currentActivePlotTab === 'steering') {
            layout.yaxis.title = 'Steering Wheel Angle (deg)';
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                const color = getGroupColor(g);
                laps.forEach((lap, i) => addTrace(data, lap, 'steering', hexToRgba(color, getLapAlpha(i, laps.length, baseAlpha)), width, dash, `Steering${suffix}`, 'y', false, 'Steering'));
            });

            let minSteer = Infinity;
            let maxSteer = -Infinity;
            data.forEach(trace => {
                if (trace.y) {
                    for (let i = 0; i < trace.y.length; i++) {
                        const val = trace.y[i];
                        if (typeof val === 'number' && !isNaN(val)) {
                            if (val < minSteer) minSteer = val;
                            if (val > maxSteer) maxSteer = val;
                        }
                    }
                }
            });
            if (_activeHeatmapCollector) {
                _activeHeatmapCollector.forEach(series => {
                    (series.curves || []).forEach(curve => {
                        for (let i = 0; i < curve.y.length; i++) {
                            const val = curve.y[i];
                            if (typeof val === 'number' && !isNaN(val)) {
                                if (val < minSteer) minSteer = val;
                                if (val > maxSteer) maxSteer = val;
                            }
                        }
                    });
                });
            }
            if (minSteer === Infinity || maxSteer === -Infinity) {
                minSteer = -45;
                maxSteer = 45;
            }
            const span = maxSteer - minSteer;
            const pad = Math.max(1, span * 0.1);
            const steerMin = minSteer - pad;
            const steerMax = maxSteer + pad;
            const { tickvals, ticktext } = getSteeringTicks(steerMin, steerMax);
            layout.yaxis.range = [steerMax, steerMin];
            layout.yaxis.autorange = false;
            layout.yaxis.tickmode = 'array';
            layout.yaxis.tickvals = tickvals;
            layout.yaxis.ticktext = ticktext;
        } else if (state.currentActivePlotTab === 'rps') {
            layout.yaxis.title = 'Rotation Speed (RPS)';
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    addTrace(data, lap, 'rps_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'rps_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'rps_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'rps_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR${suffix}`, 'y', isA && i === 0);
                });
            });
        } else if (state.currentActivePlotTab === 'gforce') {
            layout.yaxis.title = 'G-Force (g)';
            layout.showlegend = false;

            if (!state.gforcePlotActiveComponents) {
                state.gforcePlotActiveComponents = { lat: true, lon: true, tot: false };
            }

            const calcGForceTotals = (lap) => {
                lap.points.forEach(p => {
                    const gx = parseFloat(p['gx']) || 0;
                    const gy = parseFloat(p['gy']) || 0;
                    p['gforce_tot'] = Math.sqrt(gx * gx + gy * gy);
                });
            };

            activeGroups.forEach(g => {
                (groupLapsMap[g] || []).forEach(lap => calcGForceTotals(lap));
            });

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    if (state.gforcePlotActiveComponents.lat) addTrace(data, lap, 'gy', `rgba(236, 72, 153, ${alpha})`, width, dash, `Lat${suffix}`, 'y', false);
                    if (state.gforcePlotActiveComponents.lon) addTrace(data, lap, 'gx', `rgba(168, 85, 247, ${alpha})`, width, dash, `Lon${suffix}`, 'y', false);
                    if (state.gforcePlotActiveComponents.tot) addTrace(data, lap, 'gforce_tot', `rgba(251, 146, 60, ${alpha})`, width, dash, `Total${suffix}`, 'y', false);
                });
            });
        } else if (state.currentActivePlotTab === 'gyro') {
            layout.yaxis.title = 'Angular Rate (deg/s)';
            layout.showlegend = false;

            if (!state.gyroPlotActiveComponents) {
                state.gyroPlotActiveComponents = { yaw: true, pitch: false, roll: false };
            }

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    if (state.gyroPlotActiveComponents.yaw) addTrace(data, lap, 'gyro_yaw', `rgba(56, 189, 248, ${alpha})`, width, dash, `Yaw${suffix}`, 'y', false);
                    if (state.gyroPlotActiveComponents.pitch) addTrace(data, lap, 'gyro_pitch', `rgba(34, 197, 94, ${alpha})`, width, dash, `Pitch${suffix}`, 'y', false);
                    if (state.gyroPlotActiveComponents.roll) addTrace(data, lap, 'gyro_roll', `rgba(251, 146, 60, ${alpha})`, width, dash, `Roll${suffix}`, 'y', false);
                });
            });
        } else if (state.currentActivePlotTab === 'slide') {
            layout.yaxis.title = 'Slide Pct (%)';
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    addTrace(data, lap, 'sp_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'sp_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'sp_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'sp_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR${suffix}`, 'y', isA && i === 0);
                });
            });
        } else if (state.currentActivePlotTab === 'patch_vel') {
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            // Top plot: Lat Patch Vel (domain: [0.53, 1])
            layout.yaxis.title = 'Lat Patch Vel (m/s)';
            layout.yaxis.domain = [0.53, 1];

            // Bottom plot: Lon Patch Vel (domain: [0, 0.47])
            layout.yaxis2 = {
                domain: [0, 0.47],
                title: 'Lon Patch Vel (m/s)',
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: false,
                color: '#94a3b8',
                fixedrange: true
            };

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    // Top plot (yaxis = 'y')
                    addTrace(data, lap, 'lpv_lat_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'lpv_lat_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'lpv_lat_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'lpv_lat_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR${suffix}`, 'y', isA && i === 0);

                    // Bottom plot (yaxis = 'y2')
                    addTrace(data, lap, 'lpv_lon_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL${suffix}`, 'y2', false);
                    addTrace(data, lap, 'lpv_lon_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR${suffix}`, 'y2', false);
                    addTrace(data, lap, 'lpv_lon_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL${suffix}`, 'y2', false);
                    addTrace(data, lap, 'lpv_lon_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR${suffix}`, 'y2', false);
                });
            });
        } else if (state.currentActivePlotTab === 'force') {
            const has4WheelData = isComponentAvailable('lf_lat_fl') || isComponentAvailable('lf_lon_fl');
            const hasAxleData = !has4WheelData && (isComponentAvailable('lf_lat_f') || isComponentAvailable('lf_lat_r'));

            layout.yaxis.title = hasAxleData ? 'Force (g)' : 'Force (N)';
            layout.showlegend = false;

            if (!state.forcePlotActiveWheels) {
                state.forcePlotActiveWheels = { fl: true, fr: true, rl: true, rr: true };
            }
            if (!state.forcePlotActiveAxles) {
                state.forcePlotActiveAxles = { f: true, r: true };
            }
            if (!state.forcePlotActiveComponents) {
                state.forcePlotActiveComponents = { lat: true, lon: true, tot: false };
            }

            const calcTotals = (lap) => {
                lap.points.forEach(p => {
                    if (hasAxleData) {
                        const lat_f = parseFloat(p['lf_lat_f']) || 0;
                        const lon_f = parseFloat(p['lf_lon_f']) || 0;
                        p['lf_tot_f'] = Math.hypot(lat_f, lon_f);

                        const lat_r = parseFloat(p['lf_lat_r']) || 0;
                        const lon_r = parseFloat(p['lf_lon_r']) || 0;
                        p['lf_tot_r'] = Math.hypot(lat_r, lon_r);
                    } else {
                        const lat_fl = parseFloat(p['lf_lat_fl']) || 0;
                        const lon_fl = parseFloat(p['lf_lon_fl']) || 0;
                        p['lf_tot_fl'] = Math.sqrt(lat_fl * lat_fl + lon_fl * lon_fl);

                        const lat_fr = parseFloat(p['lf_lat_fr']) || 0;
                        const lon_fr = parseFloat(p['lf_lon_fr']) || 0;
                        p['lf_tot_fr'] = Math.sqrt(lat_fr * lat_fr + lon_fr * lon_fr);

                        const lat_rl = parseFloat(p['lf_lat_rl']) || 0;
                        const lon_rl = parseFloat(p['lf_lon_rl']) || 0;
                        p['lf_tot_rl'] = Math.sqrt(lat_rl * lat_rl + lon_rl * lon_rl);

                        const lat_rr = parseFloat(p['lf_lat_rr']) || 0;
                        const lon_rr = parseFloat(p['lf_lon_rr']) || 0;
                        p['lf_tot_rr'] = Math.sqrt(lat_rr * lat_rr + lon_rr * lon_rr);
                    }
                });
            };

            activeGroups.forEach(g => {
                (groupLapsMap[g] || []).forEach(lap => calcTotals(lap));
            });

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const dotDash = isA ? 'dot' : 'dashdot';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    if (hasAxleData) {
                        if (state.forcePlotActiveAxles.f) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_f', `rgba(56, 189, 248, ${alpha})`, width, dash, `Front Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_f', `rgba(56, 189, 248, ${alpha})`, width, dotDash, `Front Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_f', `rgba(56, 189, 248, ${alpha})`, width, dash, `Front Tot${suffix}`, 'y', false);
                        }
                        if (state.forcePlotActiveAxles.r) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_r', `rgba(239, 68, 68, ${alpha})`, width, dash, `Rear Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_r', `rgba(239, 68, 68, ${alpha})`, width, dotDash, `Rear Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_r', `rgba(239, 68, 68, ${alpha})`, width, dash, `Rear Tot${suffix}`, 'y', false);
                        }
                    } else {
                        if (state.forcePlotActiveWheels.fl) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_fl', `rgba(56, 189, 248, ${alpha})`, width, dotDash, `FL Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL Tot${suffix}`, 'y', false);
                        }
                        if (state.forcePlotActiveWheels.fr) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_fr', `rgba(34, 197, 94, ${alpha})`, width, dotDash, `FR Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR Tot${suffix}`, 'y', false);
                        }
                        if (state.forcePlotActiveWheels.rl) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_rl', `rgba(239, 68, 68, ${alpha})`, width, dotDash, `RL Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL Tot${suffix}`, 'y', false);
                        }
                        if (state.forcePlotActiveWheels.rr) {
                            if (state.forcePlotActiveComponents.lat) addTrace(data, lap, 'lf_lat_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR Lat${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.lon) addTrace(data, lap, 'lf_lon_rr', `rgba(251, 146, 60, ${alpha})`, width, dotDash, `RR Lon${suffix}`, 'y', false);
                            if (state.forcePlotActiveComponents.tot) addTrace(data, lap, 'lf_tot_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR Tot${suffix}`, 'y', false);
                        }
                    }
                });
            });
        } else if (state.currentActivePlotTab === 'tyre_load') {
            layout.yaxis.title = 'Tyre Load (N)';
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    addTrace(data, lap, 'tl_fl', `rgba(56, 189, 248, ${alpha})`, width, dash, `FL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'tl_fr', `rgba(34, 197, 94, ${alpha})`, width, dash, `FR${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'tl_rl', `rgba(239, 68, 68, ${alpha})`, width, dash, `RL${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'tl_rr', `rgba(251, 146, 60, ${alpha})`, width, dash, `RR${suffix}`, 'y', isA && i === 0);
                });
            });
        } else if (state.currentActivePlotTab === 'slip_angle') {
            layout.yaxis.title = 'Slip Angle (deg)';
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                laps.forEach((lap, i) => {
                    const alpha = getLapAlpha(i, laps.length, baseAlpha);
                    addTrace(data, lap, 'sa_front', `rgba(56, 189, 248, ${alpha})`, width, dash, `Front${suffix}`, 'y', isA && i === 0);
                    addTrace(data, lap, 'sa_rear', `rgba(239, 68, 68, ${alpha})`, width, dash, `Rear${suffix}`, 'y', isA && i === 0);
                });
            });
        } else if (state.currentActivePlotTab === 'gaze') {
            layout.showlegend = true;
            layout.legend = {
                x: 0.98, y: 0.98, xanchor: 'right', yanchor: 'top',
                bgcolor: 'rgba(15, 23, 42, 0.8)', bordercolor: 'rgba(255, 255, 255, 0.1)', borderwidth: 1,
                font: { size: 10, color: '#94a3b8' }
            };
            layout.yaxis.title = 'Gaze Yaw (deg)';
            layout.yaxis.domain = [0.53, 1];
            layout.yaxis.zeroline = true;
            layout.yaxis.zerolinecolor = 'rgba(255, 255, 255, 0.18)';

            layout.yaxis2 = {
                domain: [0, 0.47],
                title: 'Gaze Pitch (deg)',
                gridcolor: 'rgba(255,255,255,0.05)',
                zeroline: true,
                zerolinecolor: 'rgba(255, 255, 255, 0.18)',
                color: '#94a3b8',
                fixedrange: true
            };

            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                const color = getGroupColor(g);
                laps.forEach((lap, i) => {
                    const rgba = hexToRgba(color, getLapAlpha(i, laps.length, baseAlpha));
                    addTrace(data, lap, 'gaze_yaw', rgba, width, dash, `Yaw${suffix}`, 'y', isA && i === 0, 'Yaw', true);
                    addTrace(data, lap, 'gaze_pitch', rgba, width, dash, `Pitch${suffix}`, 'y2', false, 'Pitch', true);
                });
            });
        } else if (state.currentActivePlotTab === 'eeg' || state.currentActivePlotTab === 'ecg' || state.currentActivePlotTab === 'emg') {
            const bioKey = state.currentActivePlotTab;
            const bioLabel = bioKey.toUpperCase();
            layout.yaxis.title = bioLabel;
            layout.showlegend = false;
            activeGroups.forEach(g => {
                const laps = groupLapsMap[g] || [];
                const isA = (g === 'A');
                const dash = isA ? 'solid' : 'dash';
                const width = isA ? 2 : 1.5;
                const baseAlpha = isA ? 1.0 : 0.8;
                const suffix = isA ? '' : ` (${g})`;
                const color = getGroupColor(g);
                laps.forEach((lap, i) => {
                    addTrace(
                        data,
                        lap,
                        bioKey,
                        hexToRgba(color, getLapAlpha(i, laps.length, baseAlpha)),
                        width,
                        dash,
                        `${bioLabel}${suffix}`,
                        'y',
                        false,
                        bioLabel
                    );
                });
            });
        }

        const heatmapSeries = _activeHeatmapCollector ? Array.from(_activeHeatmapCollector.values()) : [];
        const useHeatmap = heatmapSeries.length > 0;
        if (useHeatmap) {
            const nonEmptyGroups = activeGroups.filter(g => (groupLapsMap[g] || []).length > 0);

            const computeAxisInitRange = (axisName) => {
                let yMin = Infinity;
                let yMax = -Infinity;
                data.forEach(t => {
                    if (t.visible === false || t.visible === 'legendonly') return;
                    if (t.meta && t.meta.isHeatmapScaffold) return;
                    if ((t.yaxis || 'y') !== axisName) return;
                    for (let k = 0; k < t.x.length; k++) {
                        const tx = t.x[k];
                        const ty = t.y[k];
                        if (tx >= currentRange[0] && tx <= currentRange[1] && typeof ty === 'number' && !isNaN(ty)) {
                            if (ty < yMin) yMin = ty;
                            if (ty > yMax) yMax = ty;
                        }
                    }
                });
                heatmapSeries.forEach(s => {
                    if (s.visible === false || s.visible === 'legendonly') return;
                    if ((s.yaxis || 'y') !== axisName) return;
                    (s.curves || []).forEach(c => {
                        for (let k = 0; k < c.x.length; k++) {
                            const cx = c.x[k];
                            const cy = c.y[k];
                            if (cx >= currentRange[0] && cx <= currentRange[1] && typeof cy === 'number' && !isNaN(cy)) {
                                if (cy < yMin) yMin = cy;
                                if (cy > yMax) yMax = cy;
                            }
                        }
                    });
                });
                if (yMin === Infinity || yMax === -Infinity) return null;
                const span = yMax - yMin;
                const padding = Math.max(0.01, span * 0.1);
                return [yMin - padding, yMax + padding];
            };

            // Precompute RGB keys of foreground individual line traces so overlapping same-hue
            // heatmaps leave top luminance headroom for the crisp individual lines above them.
            const foregroundRgbByAxis = new Set();
            data.forEach(t => {
                if (t.meta && t.meta.isHeatmapScaffold) return;
                if (!t.line || !t.line.color) return;
                const [r, g, b] = parseCssColorToRgb(t.line.color);
                foregroundRgbByAxis.add(`${t.yaxis || 'y'}|${r},${g},${b}`);
            });

            heatmapSeries.forEach(s => {
                if (nonEmptyGroups.length > 1 && s.groups && s.groups.size === 1) {
                    const onlyGroup = Array.from(s.groups)[0];
                    if (onlyGroup && !s.label.endsWith(` (${onlyGroup})`)) {
                        s.label = `${s.label} (${onlyGroup})`;
                    }
                }
                const rgbKey = `${s.yaxis || 'y'}|${s.rgb[0]},${s.rgb[1]},${s.rgb[2]}`;
                if (foregroundRgbByAxis.has(rgbKey)) {
                    s.maxBrightness = 0.72;
                }

                const hasLegendForBase = data.some(t =>
                    t.showlegend && (t.name ? t.name.replace(/ \([A-Z]\)$/, '') : '') === s.baseName
                );
                const hasAxisTrace = data.some(t => (t.yaxis || 'y') === (s.yaxis || 'y'));
                const needLegendScaffold = Boolean(layout.showlegend && s.yaxis === 'y' && !hasLegendForBase);

                if (needLegendScaffold || !hasAxisTrace) {
                    data.push({
                        x: [null],
                        y: [null],
                        mode: 'lines',
                        name: s.baseName,
                        line: { color: s.color, width: 2, dash: 'solid' },
                        hoverinfo: 'none',
                        yaxis: s.yaxis === 'y' ? 'y' : s.yaxis,
                        showlegend: needLegendScaffold,
                        visible: s.visible,
                        meta: { isHeatmapScaffold: true }
                    });
                }
            });

            if (layout.yaxis.autorange !== false && !layout.yaxis.range) {
                const initY = computeAxisInitRange('y');
                if (initY) {
                    layout.yaxis.range = initY;
                    layout.yaxis.autorange = false;
                }
            }
            if (layout.yaxis2 && layout.yaxis2.autorange !== false && !layout.yaxis2.range) {
                const initY2 = computeAxisInitRange('y2');
                if (initY2) {
                    layout.yaxis2.range = initY2;
                    layout.yaxis2.autorange = false;
                }
            }
        }

        addCommonPlotElements(layout);
        if (targetEl) {
            if (!useHeatmap) {
                clearPlotHeatmap(targetEl);
            }
            const reactPromise = Plotly.react(targetEl, data, layout, { responsive: true, displayModeBar: false, scrollZoom: true });
            if (useHeatmap) {
                attachOrUpdatePlotHeatmap(targetEl, heatmapSeries);
                if (reactPromise && typeof reactPromise.then === 'function') {
                    reactPromise.then(() => renderPlotHeatmapCanvas(targetEl));
                }
            }
            const customGroupForLegend = isCustomGroup ? state.customPlotGroups.get(state.currentActivePlotTab) : null;
            const showCustomLegend = state.currentActivePlotTab === 'force' ||
                state.currentActivePlotTab === 'gforce' ||
                state.currentActivePlotTab === 'gyro' ||
                Boolean(customGroupForLegend && Array.isArray(customGroupForLegend.channels) && customGroupForLegend.channels.length > 1);
            if (showCustomLegend) {
                renderCustomLegend(state.currentActivePlotTab, targetEl);
            } else {
                const existing = targetEl.querySelector('.custom-plot-legend');
                if (existing) {
                    existing.remove();
                }
            }
            updateChannelYLim(activeTab, false);
            attachBottomPlotHover(targetEl);
            if (!targetEl._legendClickBound) {
                targetEl.on('plotly_legendclick', function (eventData) {
                    const gd = targetEl;
                    const clickedTraceIndex = eventData.curveNumber;
                    const plotData = gd.data || data;
                    if (!plotData || !plotData[clickedTraceIndex]) return true;

                    const clickedTrace = plotData[clickedTraceIndex];
                    const clickedName = clickedTrace.name;
                    const baseName = clickedName ? clickedName.replace(/ \([A-Z]\)$/, '') : clickedName;

                    const currentVisible = clickedTrace.visible;
                    const nextVisible = (currentVisible === 'legendonly') ? true : 'legendonly';

                    state.plotTraceVisibility = state.plotTraceVisibility || {};
                    state.plotTraceVisibility[activeTab] = state.plotTraceVisibility[activeTab] || {};
                    if (baseName) {
                        state.plotTraceVisibility[activeTab][baseName] = nextVisible;
                    }

                    if (gd._heatmapState && Array.isArray(gd._heatmapState.series)) {
                        gd._heatmapState.series.forEach(s => {
                            if (s.baseName === baseName) {
                                s.visible = nextVisible;
                            }
                        });
                        renderPlotHeatmapCanvas(gd);
                    }

                    const updateIndices = [];
                    const updateVisible = [];

                    plotData.forEach((trace, idx) => {
                        const traceBase = trace.name ? trace.name.replace(/ \([A-Z]\)$/, '') : trace.name;
                        if (traceBase === baseName) {
                            updateIndices.push(idx);
                            updateVisible.push(nextVisible);
                        }
                    });

                    if (updateIndices.length > 0) {
                        Plotly.restyle(gd, { visible: updateVisible }, updateIndices);
                    }
                    updateChannelYLim(activeTab, false);

                    return false; // Prevent default toggle of single trace
                });
                targetEl._legendClickBound = true;
            }
        }
    } finally {
        _activeHeatmapCollector = prevCollector;
        Object.defineProperty(state, 'currentActivePlotTab', originalDescriptor);
    }
}

export function addTrace(data, lap, field, color, width, dash = 'solid', customName = null, yaxis = 'y', showlegend = false, valueLabel = null, preserveGaps = false) {
    const x = [];
    const y = [];
    let hasFinite = false;
    lap.points.forEach(p => {
        const val = p[field];
        const isFiniteNum = typeof val === 'number' && Number.isFinite(val);
        if (preserveGaps) {
            x.push(p.dist);
            if (isFiniteNum) {
                y.push(val);
                hasFinite = true;
            } else {
                y.push(null);
            }
        } else if (val !== undefined && val !== null) {
            x.push(p.dist);
            y.push(val);
            hasFinite = true;
        }
    });
    if (!hasFinite || x.length === 0) return;
    const currentTab = state.currentActivePlotTab;
    const plotId = 'plot-area-' + currentTab;
    state.bottomPlotIndices = state.bottomPlotIndices || {};
    state.bottomPlotIndices[plotId] = state.bottomPlotIndices[plotId] || {};

    const lapId = lap.lapId || lap.id;

    let visible = true;
    if (customName && currentTab && state.plotTraceVisibility && state.plotTraceVisibility[currentTab]) {
        const baseName = customName.replace(/ \([A-Z]\)$/, '');
        if (state.plotTraceVisibility[currentTab][baseName] !== undefined) {
            visible = state.plotTraceVisibility[currentTab][baseName];
        }
    }

    if (_activeHeatmapCollector !== null && lap._useHeatmap) {
        const rgb = parseCssColorToRgb(color);
        const pureColor = `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`;
        const normAxis = yaxis === 'y' ? 'y' : yaxis;
        const baseName = customName ? customName.replace(/ \([A-Z]\)$/, '') : field;
        const seriesKey = `${normAxis}|${rgb[0]},${rgb[1]},${rgb[2]}|${baseName}`;

        let entry = _activeHeatmapCollector.get(seriesKey);
        if (!entry) {
            const labelBase = valueLabel || baseName;
            entry = {
                id: seriesKey,
                baseName,
                label: labelBase,
                color: pureColor,
                rgb,
                yaxis: normAxis,
                visible,
                groups: new Set(),
                curves: []
            };
            _activeHeatmapCollector.set(seriesKey, entry);
        }

        if (lap._group) {
            entry.groups.add(lap._group);
        }
        entry.curves.push({
            lapId,
            lapNum: lap.lap_num,
            isOutlap: !!lap.is_outlap,
            sessionId: lap.sessionId || lap.session_id,
            group: lap._group || null,
            dash,
            x,
            y
        });
        return;
    }

    if (lapId) {
        state.bottomPlotIndices[plotId][lapId] = state.bottomPlotIndices[plotId][lapId] || [];
        state.bottomPlotIndices[plotId][lapId].push(data.length);
    }

    const traceMeta = {
        lapNum: lap.lap_num,
        isOutlap: !!lap.is_outlap,
        sessionId: lap.sessionId || lap.session_id,
        lapKey: lapId
    };
    if (valueLabel) {
        traceMeta.valueLabel = valueLabel;
    }

    const traceObj = {
        x: x, y: y, mode: 'lines',
        name: customName || `Lap ${lap.lap_num} ${field}`,
        line: { color: color, width: width, dash: dash },
        hoverinfo: 'none', yaxis: yaxis === 'y' ? 'y' : yaxis, showlegend: showlegend,
        visible: visible,
        meta: traceMeta
    };
    if (preserveGaps) {
        traceObj.connectgaps = false;
    }
    data.push(traceObj);
}

function _interpAt(xs, ys, x) {
    const n = xs.length;
    if (n === 0 || x < xs[0] || x > xs[n - 1]) return null;
    let lo = 0, hi = n - 1;
    while (hi - lo > 1) {
        const mid = (lo + hi) >> 1;
        if (xs[mid] <= x) lo = mid; else hi = mid;
    }
    const x0 = xs[lo], x1 = xs[hi];
    const raw0 = ys[lo], raw1 = ys[hi];
    if (raw0 === null || raw0 === undefined || raw1 === null || raw1 === undefined) return null;
    const y0 = Number(raw0), y1 = Number(raw1);
    if (!Number.isFinite(y0) || !Number.isFinite(y1)) return null;
    if (x1 === x0) return y0;
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0);
}

const _hoverPlots = new Set();
let _isHoverPreviewActive = false;

function _clampTrackDistance(dist) {
    if (state.trackData && Number.isFinite(state.trackData.lap_length) && state.trackData.lap_length > 0) {
        return Math.max(0, Math.min(state.trackData.lap_length, dist));
    }
    return dist;
}

function _updateSliderUI(dist) {
    if (!Number.isFinite(dist) || typeof document === 'undefined' || typeof document.getElementById !== 'function') {
        return;
    }
    const slider = document.getElementById('distance-slider');
    const display = document.getElementById('distance-display');
    if (slider) slider.value = dist;
    if (display) display.textContent = Math.round(dist) + 'm';
}

function _hideHover(gd) {
    if (!gd._hoverEls) return;
    gd._hoverEls.line.style.display = 'none';
    gd._hoverEls.tip.style.display = 'none';
}

function _renderHover(gd, dist) {
    const { line, tip } = gd._hoverEls;
    const fl = gd._fullLayout;
    if (!fl || !fl.xaxis || !gd.data) return _hideHover(gd);
    const xa = fl.xaxis, ya = fl.yaxis;
    const px = xa.d2p(dist);
    if (!(px >= 0 && px <= xa._length)) return _hideHover(gd);

    const hasY2 = !!fl.yaxis2;
    const yaTop = (hasY2 && Number.isFinite(fl.yaxis2._offset))
        ? Math.min(ya._offset, fl.yaxis2._offset)
        : ya._offset;
    const yaBottom = (hasY2 && Number.isFinite(fl.yaxis2._offset) && Number.isFinite(fl.yaxis2._length))
        ? Math.max(ya._offset + ya._length, fl.yaxis2._offset + fl.yaxis2._length)
        : ya._offset + ya._length;

    const fmt = (v) => Math.abs(v) >= 100 ? v.toFixed(1) : v.toFixed(2);
    const esc = (s) => String(s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    let html = `<div style="color:#94a3b8;margin-bottom:2px;">${dist.toFixed(1)} m</div>`;

    // Group individual trace values by lap, preserving trace order.
    const laps = new Map();
    gd.data.forEach(trace => {
        if (!trace.meta || trace.meta.isHeatmapScaffold || trace.visible === 'legendonly' || trace.visible === false) return;
        const v = _interpAt(trace.x, trace.y, dist);
        if (v === null) return;
        const key = `${trace.meta.sessionId || ''}|${trace.meta.lapKey ?? trace.meta.lapNum}`;
        if (!laps.has(key)) laps.set(key, { meta: trace.meta, rows: [] });
        let label = trace.meta.valueLabel || (trace.name || '').replace(/ \([A-Z]\)$/, '');
        if (hasY2) {
            const axTitle = (trace.yaxis === 'y2' ? fl.yaxis2 : fl.yaxis).title;
            const t = axTitle && (axTitle.text || axTitle);
            if (typeof t === 'string' && t) label += ` (${t.split(' ')[0]})`;
        }
        laps.get(key).rows.push({ label, v, color: trace.line && trace.line.color });
    });

    const hmRows = gd._heatmapState ? computeHeatmapHoverStats(gd, dist) : [];
    if (laps.size === 0 && hmRows.length === 0) return _hideHover(gd);

    laps.forEach(({ meta, rows }) => {
        const sColor = getSessionColor(meta.sessionId);
        const name = meta.isOutlap ? 'Outlap' : `Lap ${meta.lapNum}`;
        html += `<div><span style="color:${sColor};font-weight:600;">${name}</span> ` +
            rows.map(r => `<span style="color:${r.color || '#e2e8f0'};">${esc(r.label)} ${fmt(r.v)}</span>`).join(' &nbsp;') +
            '</div>';
    });

    hmRows.forEach(row => {
        let rowLabel = row.label;
        if (hasY2) {
            const axTitle = (row.yaxis === 'y2' ? fl.yaxis2 : fl.yaxis).title;
            const t = axTitle && (axTitle.text || axTitle);
            if (typeof t === 'string' && t && !rowLabel.includes('(')) {
                rowLabel += ` (${t.split(' ')[0]})`;
            }
        }
        let activeHtml = '';
        if (row.activeVal !== null && row.activeLapMeta) {
            const sColor = getSessionColor(row.activeLapMeta.sessionId);
            const lapName = row.activeLapMeta.isOutlap ? 'Outlap' : `L${row.activeLapMeta.lapNum}`;
            activeHtml = ` <span style="color:${sColor};font-weight:600;">· ${esc(lapName)}: ${fmt(row.activeVal)}</span>`;
        }
        html += `<div>` +
            `<span style="color:${row.color || '#e2e8f0'};font-weight:600;">${esc(rowLabel)}</span> ` +
            `<span style="color:#f8fafc;font-weight:600;">${fmt(row.median)}</span> ` +
            `<span style="color:#94a3b8;">(${fmt(row.low)}–${fmt(row.high)}, n=${row.count})</span>` +
            activeHtml +
            `</div>`;
    });

    tip.innerHTML = html;

    const lineX = xa._offset + px;
    line.style.left = `${lineX}px`;
    line.style.top = `${yaTop}px`;
    line.style.height = `${Math.max(0, yaBottom - yaTop)}px`;
    line.style.display = 'block';

    tip.style.display = 'block';
    const tw = tip.offsetWidth;
    const left = (lineX + 12 + tw > gd.clientWidth) ? lineX - 12 - tw : lineX + 12;
    tip.style.left = `${Math.max(0, left)}px`;
    tip.style.top = `${yaTop + 4}px`;
}

function _broadcastHover(dist) {
    const validDist = (dist !== null && Number.isFinite(dist)) ? dist : null;
    _hoverPlots.forEach(p => {
        if (!p.isConnected) { _hoverPlots.delete(p); return; }
        if (p.offsetParent === null) return;
        if (validDist === null) _hideHover(p); else _renderHover(p, validDist);
    });
    if (validDist !== null) {
        if (!state.isPlaying) {
            const previewDist = _clampTrackDistance(validDist);
            _isHoverPreviewActive = true;
            setDistanceMarkerPosition(previewDist);
            _updateSliderUI(previewDist);
            updateCursorOverlays(previewDist);
        }
    } else {
        if (_isHoverPreviewActive) {
            _isHoverPreviewActive = false;
            if (!state.isPlaying) {
                const permanentDist = Number.isFinite(state.currentTargetDist)
                    ? state.currentTargetDist
                    : (Number.isFinite(state.playbackDistance) ? state.playbackDistance : 0);
                setDistanceMarkerPosition(permanentDist);
                _updateSliderUI(permanentDist);
            }
        }
        updateCursorOverlays(state.currentTargetDist ?? null);
    }
}

/**
 * Attaches a vertical cursor line and a tooltip with per-lap values to a bottom plot.
 * Hovering any attached plot shows the cursor and tooltip on all of them.
 * Lap labels are coloured with the session colour.
 */
export function attachBottomPlotHover(gd) {
    if (!gd || typeof gd.addEventListener !== 'function' || typeof gd.appendChild !== 'function') return;
    if (gd._bottomHoverBound) {
        const els = gd._hoverEls;
        if (els && !els.line.isConnected) { gd.appendChild(els.line); gd.appendChild(els.tip); }
        return;
    }
    gd._bottomHoverBound = true;
    if (typeof getComputedStyle === 'function' && getComputedStyle(gd).position === 'static') gd.style.position = 'relative';

    const line = document.createElement('div');
    line.className = 'bottom-plot-hover-line';
    line.style.cssText = 'position:absolute;width:1px;background:rgba(255,255,255,0.55);pointer-events:none;display:none;z-index:20;';
    const tip = document.createElement('div');
    tip.className = 'bottom-plot-hover-tip';
    tip.style.cssText = 'position:absolute;pointer-events:none;display:none;z-index:21;padding:6px 8px;border-radius:6px;' +
        'background:rgba(15,23,42,0.92);border:1px solid rgba(255,255,255,0.15);font-size:11px;line-height:1.4;' +
        'color:#e2e8f0;white-space:nowrap;max-height:90%;overflow:hidden;';
    gd.appendChild(line);
    gd.appendChild(tip);
    gd._hoverEls = { line, tip };
    _hoverPlots.add(gd);

    gd.addEventListener('mouseleave', () => _broadcastHover(null));
    gd.addEventListener('mousemove', (ev) => {
        const fl = gd._fullLayout;
        if (!fl || !fl.xaxis || !gd.data) return _broadcastHover(null);
        const xa = fl.xaxis, ya = fl.yaxis;
        const yaTop = (fl.yaxis2 && Number.isFinite(fl.yaxis2._offset))
            ? Math.min(ya._offset, fl.yaxis2._offset)
            : ya._offset;
        const yaBottom = (fl.yaxis2 && Number.isFinite(fl.yaxis2._offset) && Number.isFinite(fl.yaxis2._length))
            ? Math.max(ya._offset + ya._length, fl.yaxis2._offset + fl.yaxis2._length)
            : ya._offset + ya._length;
        const rect = gd.getBoundingClientRect();
        const px = ev.clientX - rect.left - xa._offset;
        const py = ev.clientY - rect.top;
        if (px < 0 || px > xa._length || py < yaTop || py > yaBottom) return _broadcastHover(null);
        _broadcastHover(xa.p2d(px));
    });
}


export function addCommonPlotElements(layout) {
    const xPos = state.currentTargetDist;
    layout.shapes = layout.shapes || [];
    layout.annotations = layout.annotations || [];

    layout.shapes.push({
        type: 'line', x0: xPos, x1: xPos, yref: 'paper', y0: 0, y1: 1,
        line: { color: '#facc15', width: 2, dash: 'solid' }
    });

    if (state.trackData && state.trackData.turns) {
        state.trackData.turns.forEach(turn => {
            layout.shapes.push({
                type: 'rect', xref: 'x', yref: 'paper',
                x0: turn.start, x1: turn.end, y0: 0, y1: 1,
                fillcolor: 'rgba(59, 130, 246, 0.1)',
                line: { color: 'rgba(59, 130, 246, 0.2)', width: 1 },
                layer: 'below'
            });
            layout.annotations.push({
                x: (turn.start + turn.end) / 2, y: 1,
                xref: 'x', yref: 'paper', text: turn.name,
                showarrow: false, font: { size: 9, color: '#3b82f6' },
                yanchor: 'bottom'
            });
        });
    }
}

export function updateExpandablePlotsIndicator() {
    const xPos = state.currentTargetDist;
    const update = {
        'shapes[0].x0': xPos,
        'shapes[0].x1': xPos
    };

    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(tab => {
            const id = 'plot-area-' + tab;
            const el = document.getElementById(id);
            if (el && el._fullLayout && typeof el.emit === 'function') Plotly.relayout(el, update);
        });
    }
    if (state.deltaPlotVisible) {
        const id = 'plot-area-delta';
        const el = document.getElementById(id);
        if (el && el._fullLayout && typeof el.emit === 'function') Plotly.relayout(el, update);
    }
    if (state.speedPlotVisible) {
        const id = 'plot-area-speed';
        const el = document.getElementById(id);
        if (el && el._fullLayout && typeof el.emit === 'function') Plotly.relayout(el, update);
    }
}

// Polling sync
function _getPlotRange(id) {
    const el = document.getElementById(id);
    if (!el || !el._fullLayout || !el._fullLayout.xaxis || !el.offsetParent || el.offsetWidth === 0) return null;
    const r = el._fullLayout.xaxis.range;
    return (r && r.length >= 2) ? r : null;
}

function _rangesEqual(a, b, tol = 0.0001) {
    if (!a || !b) return false;
    return Math.abs(a[0] - b[0]) < tol && Math.abs(a[1] - b[1]) < tol;
}

export function _syncPlotsFrame() {
    state._syncRafId = requestAnimationFrame(_syncPlotsFrame);
    if (state._syncApplying || state.activeTab !== 'map') return;

    const plotIds = [];
    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(tab => plotIds.push('plot-area-' + tab));
    }
    if (state.deltaPlotVisible) plotIds.push('plot-area-delta');
    if (state.speedPlotVisible) plotIds.push('plot-area-speed');
    plotIds.forEach(id => syncPlotHeatmapIfNeeded(id));
    if (plotIds.length < 2) return;

    let sourceRange = null;
    let sourceId = null;
    for (const id of plotIds) {
        const r = _getPlotRange(id);
        if (r && !_rangesEqual(r, state._syncLastRange)) {
            sourceRange = r;
            sourceId = id;
            break;
        }
    }
    if (!sourceRange || _rangesEqual(sourceRange, state._syncLastRange)) return;

    state._syncLastRange = [sourceRange[0], sourceRange[1]];
    state.globalTelemetryXRange = state._syncLastRange;
    debouncedUpdateURL();

    state._syncApplying = true;
    const update = { 'xaxis.range': state._syncLastRange, 'xaxis.autorange': false };
    const promises = plotIds.map(id => {
        if (id === sourceId) return Promise.resolve(); // Skip the source of the change to avoid double-application/jitter

        const el = document.getElementById(id);
        if (!el || !el._fullLayout || typeof el.emit !== 'function') return Promise.resolve();

        const cur = el._fullLayout.xaxis.range;
        if (_rangesEqual(cur, state._syncLastRange)) return Promise.resolve();

        return Plotly.relayout(el, update);
    });

    Promise.all(promises).then(() => {
        state._syncApplying = false;
        // When syncing, also update the Y limits of the extra plots if they're visible.
        if (state.deltaPlotVisible) updateDeltaYLim(sourceId === 'plot-area-delta');
        if (state.speedPlotVisible) updateSpeedYLim(sourceId === 'plot-area-speed');
        if (state.activePlotChannels) {
            state.activePlotChannels.forEach(tab => {
                updateChannelYLim(tab, sourceId === 'plot-area-' + tab);
            });
        }

        // Finalize Y limits for all plots 150ms after the last range change (e.g. scroll/zoom end)
        if (state._syncEndTimeout) {
            clearTimeout(state._syncEndTimeout);
        }
        state._syncEndTimeout = setTimeout(() => {
            if (state.deltaPlotVisible) updateDeltaYLim(false);
            if (state.speedPlotVisible) updateSpeedYLim(false);
            if (state.activePlotChannels) {
                state.activePlotChannels.forEach(tab => {
                    updateChannelYLim(tab, false);
                });
            }
        }, 150);
    }).catch(() => {
        state._syncApplying = false;
    });
}

export function startSyncLoop() {
    if (state._syncRafId) cancelAnimationFrame(state._syncRafId);
    state._syncLastRange = null;
    state._syncRafId = requestAnimationFrame(_syncPlotsFrame);
}

export function updateDeltaYLim(skipRelayoutIfDragging = false) {
    if (!state.deltaPlotVisible) return;
    const gd = document.getElementById('plot-area-delta');
    if (!gd || !gd.data || gd.data.length === 0 || !gd._fullLayout || typeof gd.emit !== 'function') return;

    const range = state.globalTelemetryXRange;
    if (!range || range.length < 2) return;

    let min = Infinity;
    let max = -Infinity;
    gd.data.forEach(trace => {
        if (trace.name === 'DEBUG_DIAGONAL' || (trace.meta && trace.meta.isHeatmapScaffold)) return;
        for (let i = 0; i < trace.x.length; i++) {
            const x = trace.x[i];
            if (x >= range[0] && x <= range[1]) {
                const y = trace.y[i];
                if (typeof y === 'number' && !isNaN(y)) {
                    if (y < min) min = y;
                    if (y > max) max = y;
                }
            }
        }
    });
    if (gd._heatmapState) {
        const bounds = getHeatmapVisibleYBounds(gd, range);
        if (bounds.min < min) min = bounds.min;
        if (bounds.max > max) max = bounds.max;
    }

    if (min !== Infinity && max !== -Infinity) {
        const span = max - min;
        const padding = Math.max(0.01, span * 0.15);
        const newRange = [min - padding, max + padding];

        // Check if change is significant to avoid jitter
        if (gd._fullLayout && gd._fullLayout.yaxis && gd._fullLayout.yaxis.range) {
            const cur = gd._fullLayout.yaxis.range;
            const diff = Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]);
            if (diff < 0.001) return;
        }

        // During an active drag/scroll on the delta plot itself, we skip the relayout call
        // because calling relayout (even for Y) during a drag causes Plotly to double-apply offsets.
        if (skipRelayoutIfDragging) return;

        const relayoutRes = Plotly.relayout(gd, { 'yaxis.range': newRange });
        if (gd._heatmapState) {
            if (relayoutRes && typeof relayoutRes.then === 'function') {
                relayoutRes.then(() => renderPlotHeatmapCanvas(gd));
            } else {
                renderPlotHeatmapCanvas(gd);
            }
        }
    }
}

const PLOT_CONTENT_HEIGHT_STORAGE_KEY = 'kartsim_plot_content_height';
const MIN_PLOT_CONTENT_HEIGHT = 100;
const MAX_PLOT_CONTENT_HEIGHT = 600;

export function initExpandablePlots() {
    const content = document.getElementById('plot-content');
    const resizer = document.getElementById('plot-resizer');

    try {
        const savedHeight = localStorage.getItem(PLOT_CONTENT_HEIGHT_STORAGE_KEY);
        if (savedHeight !== null) {
            const parsed = parseInt(savedHeight, 10);
            if (!isNaN(parsed) && parsed >= MIN_PLOT_CONTENT_HEIGHT && parsed <= MAX_PLOT_CONTENT_HEIGHT) {
                state.plotContentHeight = parsed;
            }
        }
    } catch { /* ignore storage errors */ }

    initPlotToolbar();

    const btnDelta = document.getElementById('btn-delta');
    if (btnDelta) {
        let preHoverColorMode = null;
        btnDelta.addEventListener('mouseenter', () => {
            if (state.trajectoryColorMode !== 'delta_t') {
                preHoverColorMode = state.trajectoryColorMode || 'pedals';
                updateAllPolylineColors('delta_t');
            }
        });
        btnDelta.addEventListener('mouseleave', () => {
            if (preHoverColorMode !== null) {
                const targetMode = state.trajectoryColorMode || preHoverColorMode;
                preHoverColorMode = null;
                updateAllPolylineColors(targetMode);
            }
        });
    }

    // Add mouseup listener to ensure Y-limits are finalized after a drag
    window.addEventListener('mouseup', () => {
        if (state.deltaPlotVisible) updateDeltaYLim(false);
        if (state.speedPlotVisible) updateSpeedYLim(false);
        if (state.activePlotChannels) {
            state.activePlotChannels.forEach(tab => {
                updateChannelYLim(tab, false);
            });
        }
    });
    let isResizingPlots = false;
    if (resizer) {
        resizer.addEventListener('mousedown', (e) => {
            if (!content || !content.classList.contains('expanded')) return;
            isResizingPlots = true;
            document.body.style.cursor = 'ns-resize';
            e.preventDefault();
        });
    }

    document.addEventListener('mousemove', (e) => {
        if (!isResizingPlots) return;
        const block = document.getElementById('expandable-plots-block');
        if (!block || !content) return;
        const blockRect = block.getBoundingClientRect();
        const dy = blockRect.top + 48 - e.clientY;
        const newHeight = Math.round(Math.max(MIN_PLOT_CONTENT_HEIGHT, Math.min(MAX_PLOT_CONTENT_HEIGHT, content.offsetHeight + dy)));
        content.style.height = newHeight + 'px';
        state.plotContentHeight = newHeight;

        const resizePlot = (gd) => {
            if (gd && gd._fullLayout && gd.offsetParent !== null) {
                Plotly.Plots.resize(gd);
                if (gd._heatmapState) renderPlotHeatmapCanvas(gd);
            }
        };

        if (state.activePlotChannels) {
            state.activePlotChannels.forEach(tab => {
                resizePlot(document.getElementById('plot-area-' + tab));
            });
        }
        if (state.deltaPlotVisible) {
            resizePlot(document.getElementById('plot-area-delta'));
        }
        if (state.speedPlotVisible) {
            resizePlot(document.getElementById('plot-area-speed'));
        }
    });

    document.addEventListener('mouseup', () => {
        if (isResizingPlots) {
            isResizingPlots = false;
            document.body.style.cursor = '';
            if (state.plotContentHeight !== null && state.plotContentHeight !== undefined) {
                try {
                    localStorage.setItem(PLOT_CONTENT_HEIGHT_STORAGE_KEY, String(Math.round(state.plotContentHeight)));
                } catch { /* ignore storage errors */ }
            }
            const resizePlot = (gd) => {
                if (gd && gd._fullLayout && gd.offsetParent !== null) {
                    Plotly.Plots.resize(gd);
                    if (gd._heatmapState) renderPlotHeatmapCanvas(gd);
                }
            };
            if (state.activePlotChannels) {
                state.activePlotChannels.forEach(tab => {
                    resizePlot(document.getElementById('plot-area-' + tab));
                });
            }
            if (state.deltaPlotVisible) {
                resizePlot(document.getElementById('plot-area-delta'));
            }
            if (state.speedPlotVisible) {
                resizePlot(document.getElementById('plot-area-speed'));
            }
        }
    });
}

export function updateSpeedYLim(skipRelayoutIfDragging = false) {
    if (!state.speedPlotVisible) return;
    const gd = document.getElementById('plot-area-speed');
    if (!gd || !gd.data || gd.data.length === 0 || !gd._fullLayout || typeof gd.emit !== 'function') return;

    const range = state.globalTelemetryXRange;
    if (!range || range.length < 2) return;

    let min = Infinity;
    let max = -Infinity;
    gd.data.forEach(trace => {
        if (trace.meta && trace.meta.isHeatmapScaffold) return;
        for (let i = 0; i < trace.x.length; i++) {
            const x = trace.x[i];
            if (x >= range[0] && x <= range[1]) {
                const y = trace.y[i];
                if (typeof y === 'number' && !isNaN(y)) {
                    if (y < min) min = y;
                    if (y > max) max = y;
                }
            }
        }
    });
    if (gd._heatmapState) {
        const bounds = getHeatmapVisibleYBounds(gd, range);
        if (bounds.min < min) min = bounds.min;
        if (bounds.max > max) max = bounds.max;
    }

    if (min !== Infinity && max !== -Infinity) {
        const span = max - min;
        const padding = Math.max(1, span * 0.1);
        const newRange = [Math.max(0, min - padding), max + padding];

        if (gd._fullLayout && gd._fullLayout.yaxis && gd._fullLayout.yaxis.range) {
            const cur = gd._fullLayout.yaxis.range;
            const diff = Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]);
            if (diff < 0.01) return;
        }

        if (skipRelayoutIfDragging) return;

        const relayoutRes = Plotly.relayout(gd, {
            'yaxis.range': newRange,
            'yaxis.autorange': false
        });
        if (gd._heatmapState) {
            if (relayoutRes && typeof relayoutRes.then === 'function') {
                relayoutRes.then(() => renderPlotHeatmapCanvas(gd));
            } else {
                renderPlotHeatmapCanvas(gd);
            }
        }
    }
}

export function updateChannelYLim(tab, skipRelayoutIfDragging = false) {
    if (tab === 'pedals') return;
    const customGroup = state.customPlotGroups ? state.customPlotGroups.get(tab) : null;
    if (customGroup && Array.isArray(customGroup.y_range) && customGroup.y_range.length === 2) {
        return;
    }
    const gd = document.getElementById('plot-area-' + tab);
    if (!gd || !gd.data || gd.data.length === 0 || !gd._fullLayout || typeof gd.emit !== 'function') return;

    const range = state.globalTelemetryXRange;
    if (!range || range.length < 2) return;

    const getMinMax = (traces, axisName = null) => {
        let min = Infinity;
        let max = -Infinity;
        traces.forEach(trace => {
            if (trace.visible === 'legendonly' || trace.visible === false) return;
            if (trace.meta && trace.meta.isHeatmapScaffold) return;
            for (let i = 0; i < trace.x.length; i++) {
                const x = trace.x[i];
                if (x >= range[0] && x <= range[1]) {
                    const y = trace.y[i];
                    if (typeof y === 'number' && !isNaN(y)) {
                        if (y < min) min = y;
                        if (y > max) max = y;
                    }
                }
            }
        });
        if (gd._heatmapState) {
            const hmBounds = getHeatmapVisibleYBounds(gd, range, axisName);
            if (hmBounds.min < min) min = hmBounds.min;
            if (hmBounds.max > max) max = hmBounds.max;
        }
        return { min, max };
    };

    const syncHeatmapAfterRelayout = (relayoutRes) => {
        if (!gd._heatmapState) return;
        if (relayoutRes && typeof relayoutRes.then === 'function') {
            relayoutRes.then(() => renderPlotHeatmapCanvas(gd));
        } else {
            renderPlotHeatmapCanvas(gd);
        }
    };

    if (tab === 'steering') {
        const bounds = getMinMax(gd.data);
        if (bounds.min !== Infinity && bounds.max !== -Infinity) {
            const span = bounds.max - bounds.min;
            const padding = Math.max(1, span * 0.1);
            const min = bounds.min - padding;
            const max = bounds.max + padding;
            const { tickvals, ticktext } = getSteeringTicks(min, max);
            const newRange = [max, min];

            let cur = null;
            if (gd._fullLayout && gd._fullLayout.yaxis && gd._fullLayout.yaxis.range) {
                cur = gd._fullLayout.yaxis.range;
            }
            const isDiff = !cur || Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]) >= 0.01;
            if (isDiff && !skipRelayoutIfDragging) {
                const relayoutRes = Plotly.relayout(gd, {
                    'yaxis.range': newRange,
                    'yaxis.autorange': false,
                    'yaxis.tickmode': 'array',
                    'yaxis.tickvals': tickvals,
                    'yaxis.ticktext': ticktext
                });
                syncHeatmapAfterRelayout(relayoutRes);
            }
        }
        return;
    }

    const hasY2Series = tab === 'patch_vel' || tab === 'gaze' || Boolean(
        customGroup && (
            gd.data.some(t => t.yaxis === 'y2') ||
            (gd._heatmapState && Array.isArray(gd._heatmapState.series) && gd._heatmapState.series.some(s => s.yaxis === 'y2'))
        )
    );

    if (hasY2Series) {
        const latTraces = gd.data.filter(t => !t.yaxis || t.yaxis === 'y');
        const lonTraces = gd.data.filter(t => t.yaxis === 'y2');

        const latBounds = getMinMax(latTraces, 'y');
        const lonBounds = getMinMax(lonTraces, 'y2');

        const update = {};
        let needsUpdate = false;

        if (latBounds.min !== Infinity && latBounds.max !== -Infinity) {
            const span = latBounds.max - latBounds.min;
            const padding = Math.max(0.01, span * 0.1);
            const newRange = [latBounds.min - padding, latBounds.max + padding];

            let cur = null;
            if (gd._fullLayout && gd._fullLayout.yaxis && gd._fullLayout.yaxis.range) {
                cur = gd._fullLayout.yaxis.range;
            }
            if (!cur || Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]) >= 0.01) {
                update['yaxis.range'] = newRange;
                update['yaxis.autorange'] = false;
                needsUpdate = true;
            }
        }

        if (lonBounds.min !== Infinity && lonBounds.max !== -Infinity) {
            const span = lonBounds.max - lonBounds.min;
            const padding = Math.max(0.01, span * 0.1);
            const newRange = [lonBounds.min - padding, lonBounds.max + padding];

            let cur = null;
            if (gd._fullLayout && gd._fullLayout.yaxis2 && gd._fullLayout.yaxis2.range) {
                cur = gd._fullLayout.yaxis2.range;
            }
            if (!cur || Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]) >= 0.01) {
                update['yaxis2.range'] = newRange;
                update['yaxis2.autorange'] = false;
                needsUpdate = true;
            }
        }

        if (needsUpdate && !skipRelayoutIfDragging) {
            const relayoutRes = Plotly.relayout(gd, update);
            syncHeatmapAfterRelayout(relayoutRes);
        }
    } else {
        const bounds = getMinMax(gd.data);
        if (bounds.min !== Infinity && bounds.max !== -Infinity) {
            const span = bounds.max - bounds.min;
            const padding = Math.max(0.01, span * 0.1);
            const newRange = [bounds.min - padding, bounds.max + padding];

            let cur = null;
            if (gd._fullLayout && gd._fullLayout.yaxis && gd._fullLayout.yaxis.range) {
                cur = gd._fullLayout.yaxis.range;
            }
            const isDiff = !cur || Math.abs(cur[0] - newRange[0]) + Math.abs(cur[1] - newRange[1]) >= 0.01;
            if (isDiff && !skipRelayoutIfDragging) {
                const relayoutRes = Plotly.relayout(gd, {
                    'yaxis.range': newRange,
                    'yaxis.autorange': false
                });
                syncHeatmapAfterRelayout(relayoutRes);
            }
        }
    }
}

export function updateExpandablePlotsVisibility() {
    const btnDelta = document.getElementById('btn-delta');
    const containerDelta = document.getElementById('delta-plot-container');
    const btnSpeed = document.getElementById('btn-speed');
    const containerSpeed = document.getElementById('speed-plot-container');
    const content = document.getElementById('plot-content');

    if (btnDelta) btnDelta.classList.toggle('active', state.deltaPlotVisible);
    if (containerDelta) containerDelta.style.display = state.deltaPlotVisible ? 'block' : 'none';

    if (btnSpeed) btnSpeed.classList.toggle('active', state.speedPlotVisible);
    if (containerSpeed) containerSpeed.style.display = state.speedPlotVisible ? 'block' : 'none';

    // Collect all known plot-group IDs (built-ins, custom groups, active channels, and mounted plot areas)
    // so plots inside folders or the "•••" overflow menu show/hide identically to top-level tabs.
    const candidateIds = new Set(BUILTIN_PLOT_GROUPS.map(g => g.id));
    if (state.customPlotGroups instanceof Map) {
        for (const gId of state.customPlotGroups.keys()) {
            candidateIds.add(gId);
        }
    }
    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(gId => candidateIds.add(gId));
    }
    if (content && Array.isArray(content.children)) {
        content.children.forEach(el => {
            if (el && typeof el.id === 'string' && el.id.startsWith('plot-area-')) {
                const sub = el.id.slice('plot-area-'.length);
                if (sub && sub !== 'speed' && sub !== 'delta') {
                    candidateIds.add(sub);
                }
            }
        });
    }

    candidateIds.forEach(target => {
        const isActive = Boolean(state.activePlotChannels && state.activePlotChannels.has(target));
        const targetArea = document.getElementById('plot-area-' + target);
        if (targetArea) {
            targetArea.style.display = isActive ? 'block' : 'none';
        }
    });

    syncPlotToolbarActiveState();

    const anyExtraVisible = state.deltaPlotVisible || state.speedPlotVisible || (state.activePlotChannels && state.activePlotChannels.size > 0);
    const numPlotsVisible = (state.deltaPlotVisible ? 1 : 0) + (state.speedPlotVisible ? 1 : 0) + (state.activePlotChannels ? state.activePlotChannels.size : 0);

    if (content) {
        if (anyExtraVisible) {
            content.classList.add('expanded');
            const hasCustomHeight = typeof state.plotContentHeight === 'number'
                && !isNaN(state.plotContentHeight)
                && state.plotContentHeight >= MIN_PLOT_CONTENT_HEIGHT;
            const targetHeight = hasCustomHeight
                ? Math.min(MAX_PLOT_CONTENT_HEIGHT, state.plotContentHeight)
                : (250 + (numPlotsVisible - 1) * 180);
            content.style.height = targetHeight + 'px';
        } else {
            content.classList.remove('expanded');
            content.style.height = '0';
        }
    }

    if ((!state.globalTelemetryXRange || state.globalTelemetryXRange.length !== 2 || (state.globalTelemetryXRange[0] === 0 && state.globalTelemetryXRange[1] === 100)) && state.trackData && state.trackData.lap_length) {
        state.globalTelemetryXRange = [0, state.trackData.lap_length];
    }

    renderExpandablePlots();
    if (anyExtraVisible) {
        startSyncLoop();
        setTimeout(() => {
            const range = state.globalTelemetryXRange || (state.trackData && state.trackData.lap_length ? [0, state.trackData.lap_length] : null);
            const plotIds = [];
            if (state.deltaPlotVisible) plotIds.push('plot-area-delta');
            if (state.speedPlotVisible) plotIds.push('plot-area-speed');
            if (state.activePlotChannels) {
                state.activePlotChannels.forEach(tab => plotIds.push('plot-area-' + tab));
            }

            plotIds.forEach(id => {
                const gd = document.getElementById(id);
                if (gd && gd._fullLayout && typeof gd.emit === 'function' && gd.offsetParent !== null && window.Plotly && window.Plotly.Plots) {
                    Plotly.Plots.resize(gd);
                    if (range && range.length === 2) {
                        const relayoutRes = Plotly.relayout(gd, { 'xaxis.range': range, 'xaxis.autorange': false });
                        if (gd._heatmapState) {
                            if (relayoutRes && typeof relayoutRes.then === 'function') {
                                relayoutRes.then(() => renderPlotHeatmapCanvas(gd));
                            } else {
                                renderPlotHeatmapCanvas(gd);
                            }
                        }
                    } else if (gd._heatmapState) {
                        renderPlotHeatmapCanvas(gd);
                    }
                }
            });
        }, 150);
    }
}

export function togglePlot(plotName) {
    if (!plotName) return;
    const p = normalizePlotGroupId(plotName);
    if (!p || p === '*') return;
    if (p === 'delta') {
        state.deltaPlotVisible = !state.deltaPlotVisible;
    } else if (p === 'speed') {
        state.speedPlotVisible = !state.speedPlotVisible;
    } else {
        const channel = p;
        if (state.activePlotChannels.has(channel)) {
            state.activePlotChannels.delete(channel);
            const targetArea = document.getElementById('plot-area-' + channel);
            if (targetArea) {
                clearPlotHeatmap(targetArea);
                if (typeof window !== 'undefined' && window.Plotly && window.Plotly.purge) {
                    window.Plotly.purge(targetArea);
                }
            }
        } else {
            state.activePlotChannels.add(channel);
        }
    }
    updateExpandablePlotsVisibility();
    debouncedUpdateURL();
}

export function applyTelemetryXRange(range) {
    if (!Array.isArray(range) || range.length !== 2) return;
    if (typeof document === 'undefined' || typeof window === 'undefined' || !window.Plotly || typeof window.Plotly.relayout !== 'function') {
        return;
    }

    const plotIds = [];
    if (state.deltaPlotVisible) plotIds.push('plot-area-delta');
    if (state.speedPlotVisible) plotIds.push('plot-area-speed');
    if (state.activePlotChannels) {
        state.activePlotChannels.forEach(tab => plotIds.push('plot-area-' + tab));
    }

    if (plotIds.length === 0) return;

    const update = { 'xaxis.range': [range[0], range[1]], 'xaxis.autorange': false };
    let needsFullRender = false;

    state._syncLastRange = [range[0], range[1]];
    state._syncApplying = true;
    try {
        plotIds.forEach(id => {
            const gd = document.getElementById(id);
            if (gd && gd._fullLayout && typeof gd.emit === 'function') {
                const relayoutRes = window.Plotly.relayout(gd, update);
                if (gd._heatmapState) {
                    if (relayoutRes && typeof relayoutRes.then === 'function') {
                        relayoutRes.then(() => renderPlotHeatmapCanvas(gd));
                    } else {
                        renderPlotHeatmapCanvas(gd);
                    }
                }
            } else if (gd) {
                needsFullRender = true;
            }
        });
    } finally {
        state._syncApplying = false;
    }

    if (needsFullRender) {
        renderExpandablePlots();
    } else {
        if (state.deltaPlotVisible) updateDeltaYLim(false);
        if (state.speedPlotVisible) updateSpeedYLim(false);
        if (state.activePlotChannels) {
            state.activePlotChannels.forEach(tab => updateChannelYLim(tab, false));
        }
    }
}

export function setVisiblePlots(plotNames) {
    let nextDelta = false;
    let nextSpeed = false;
    const nextChannels = new Set();

    if (plotNames !== undefined && plotNames !== null) {
        const raw = String(plotNames).trim();
        if (raw && raw !== 'none' && raw !== '0' && raw !== 'false') {
            const list = (Array.isArray(plotNames) ? plotNames : raw.split(',')).map(s => normalizePlotGroupId(s));
            nextDelta = list.includes('delta');
            nextSpeed = list.includes('speed');
            list.forEach(channel => {
                if (!channel || channel === '*' || channel === 'delta' || channel === 'speed') return;
                nextChannels.add(channel);
            });
        }
    }

    const currentChannels = state.activePlotChannels || new Set();
    const sameDelta = Boolean(state.deltaPlotVisible) === nextDelta;
    const sameSpeed = Boolean(state.speedPlotVisible) === nextSpeed;
    const sameChannels = currentChannels.size === nextChannels.size &&
        Array.from(nextChannels).every(ch => currentChannels.has(ch));

    if (sameDelta && sameSpeed && sameChannels) {
        return;
    }

    currentChannels.forEach(channel => {
        if (!nextChannels.has(channel)) {
            const targetArea = document.getElementById('plot-area-' + channel);
            if (targetArea) {
                clearPlotHeatmap(targetArea);
                if (typeof window !== 'undefined' && window.Plotly && window.Plotly.purge) {
                    window.Plotly.purge(targetArea);
                }
            }
        }
    });

    state.activePlotChannels = nextChannels;
    state.deltaPlotVisible = nextDelta;
    state.speedPlotVisible = nextSpeed;

    updateExpandablePlotsVisibility();
    debouncedUpdateURL();
}

function renderCustomLegend(tab, targetEl) {
    if (!targetEl) return;
    targetEl.style.position = 'relative';

    // Remove existing legend if any
    const existing = targetEl.querySelector('.custom-plot-legend');
    if (existing) {
        existing.remove();
    }

    const legendDiv = document.createElement('div');
    legendDiv.className = 'custom-plot-legend';
    legendDiv.style.position = 'absolute';
    legendDiv.style.top = '10px';
    legendDiv.style.right = '20px';
    legendDiv.style.zIndex = '10';
    legendDiv.style.background = 'rgba(15, 23, 42, 0.85)';
    legendDiv.style.backdropFilter = 'blur(8px)';
    legendDiv.style.border = '1px solid rgba(255, 255, 255, 0.1)';
    legendDiv.style.borderRadius = '8px';
    legendDiv.style.padding = '8px 12px';
    legendDiv.style.display = 'flex';
    legendDiv.style.flexDirection = 'column';
    legendDiv.style.gap = '8px';
    legendDiv.style.boxShadow = '0 4px 12px rgba(0, 0, 0, 0.5)';
    legendDiv.style.pointerEvents = 'auto';

    if (tab === 'force') {
        const has4WheelData = isComponentAvailable('lf_lat_fl') || isComponentAvailable('lf_lon_fl');
        const hasAxleData = !has4WheelData && (isComponentAvailable('lf_lat_f') || isComponentAvailable('lf_lat_r'));

        // Initialize state variables if not set
        if (!state.forcePlotActiveWheels) {
            state.forcePlotActiveWheels = { fl: true, fr: true, rl: true, rr: true };
        }
        if (!state.forcePlotActiveAxles) {
            state.forcePlotActiveAxles = { f: true, r: true };
        }
        if (!state.forcePlotActiveComponents) {
            state.forcePlotActiveComponents = { lat: true, lon: true, tot: false };
        }

        const selectionHtml = hasAxleData ? `
            <!-- Axle Selectors: Front and Rear -->
            <div style="display: flex; gap: 12px; justify-content: center; min-width: 110px;">
                <div class="legend-item" data-axle="f" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveAxles.f ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveAxles.f ? 1 : 0.5}; user-select: none;">
                    <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #38bdf8;"></span> Front
                </div>
                <div class="legend-item" data-axle="r" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveAxles.r ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveAxles.r ? 1 : 0.5}; user-select: none;">
                    <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #ef4444;"></span> Rear
                </div>
            </div>
        ` : `
            <!-- Wheel Grid: 2 columns, 2 rows -->
            <div style="display: flex; flex-direction: column; gap: 4px; min-width: 110px;">
                <div style="display: flex; gap: 10px; justify-content: space-between;">
                    <div class="legend-item" data-wheel="fl" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveWheels.fl ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveWheels.fl ? 1 : 0.5}; user-select: none;">
                        <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #38bdf8;"></span> FL
                    </div>
                    <div class="legend-item" data-wheel="fr" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveWheels.fr ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveWheels.fr ? 1 : 0.5}; user-select: none;">
                        <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #22c55e;"></span> FR
                    </div>
                </div>
                <div style="display: flex; gap: 10px; justify-content: space-between;">
                    <div class="legend-item" data-wheel="rl" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveWheels.rl ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveWheels.rl ? 1 : 0.5}; user-select: none;">
                        <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #ef4444;"></span> RL
                    </div>
                    <div class="legend-item" data-wheel="rr" style="cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; color: ${state.forcePlotActiveWheels.rr ? '#fff' : '#64748b'}; opacity: ${state.forcePlotActiveWheels.rr ? 1 : 0.5}; user-select: none;">
                        <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #fb923c;"></span> RR
                    </div>
                </div>
            </div>
        `;

        legendDiv.innerHTML = `
            ${selectionHtml}
            <div style="height: 1px; background: rgba(255, 255, 255, 0.15); margin: 2px 0;"></div>

            <!-- Component Selectors -->
            <div style="display: flex; gap: 4px; justify-content: center;">
                <button class="legend-toggle-btn" data-comp="lat" style="background: ${state.forcePlotActiveComponents.lat ? 'rgba(56, 189, 248, 0.25)' : 'transparent'}; border: 1px solid ${state.forcePlotActiveComponents.lat ? '#38bdf8' : 'rgba(255,255,255,0.1)'}; color: ${state.forcePlotActiveComponents.lat ? '#fff' : '#94a3b8'}; padding: 3px 6px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Lat</button>
                <button class="legend-toggle-btn" data-comp="lon" style="background: ${state.forcePlotActiveComponents.lon ? 'rgba(168, 85, 247, 0.25)' : 'transparent'}; border: 1px solid ${state.forcePlotActiveComponents.lon ? '#a855f7' : 'rgba(255,255,255,0.1)'}; color: ${state.forcePlotActiveComponents.lon ? '#fff' : '#94a3b8'}; padding: 3px 6px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: dotted;">Lon</button>
                <button class="legend-toggle-btn" data-comp="tot" style="background: ${state.forcePlotActiveComponents.tot ? 'rgba(251, 146, 60, 0.25)' : 'transparent'}; border: 1px solid ${state.forcePlotActiveComponents.tot ? '#fb923c' : 'rgba(255,255,255,0.1)'}; color: ${state.forcePlotActiveComponents.tot ? '#fff' : '#94a3b8'}; padding: 3px 6px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Total</button>
            </div>
        `;

        // Event listeners for Wheel toggles
        legendDiv.querySelectorAll('.legend-item[data-wheel]').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const wheel = el.getAttribute('data-wheel');
                state.forcePlotActiveWheels[wheel] = !state.forcePlotActiveWheels[wheel];
                renderSingleChannelPlot('force');
            });
        });

        // Event listeners for Axle toggles
        legendDiv.querySelectorAll('.legend-item[data-axle]').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const axle = el.getAttribute('data-axle');
                state.forcePlotActiveAxles[axle] = !state.forcePlotActiveAxles[axle];
                renderSingleChannelPlot('force');
            });
        });

        // Event listeners for Component toggles with exclusivity
        legendDiv.querySelectorAll('.legend-toggle-btn').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const comp = el.getAttribute('data-comp');
                if (comp === 'tot') {
                    state.forcePlotActiveComponents.tot = !state.forcePlotActiveComponents.tot;
                    if (state.forcePlotActiveComponents.tot) {
                        state.forcePlotActiveComponents.lat = false;
                        state.forcePlotActiveComponents.lon = false;
                    } else {
                        state.forcePlotActiveComponents.lat = true;
                        state.forcePlotActiveComponents.lon = true;
                    }
                } else {
                    state.forcePlotActiveComponents[comp] = !state.forcePlotActiveComponents[comp];
                    if (state.forcePlotActiveComponents.lat || state.forcePlotActiveComponents.lon) {
                        state.forcePlotActiveComponents.tot = false;
                    } else {
                        state.forcePlotActiveComponents.tot = true;
                    }
                }
                renderSingleChannelPlot('force');
            });
        });

    } else if (tab === 'gforce') {
        if (!state.gforcePlotActiveComponents) {
            state.gforcePlotActiveComponents = { lat: true, lon: true, tot: false };
        }

        const hasLat = isComponentAvailable('gy');
        const hasLon = isComponentAvailable('gx');
        const buttons = [];
        if (hasLat) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="lat" style="background: ${state.gforcePlotActiveComponents.lat ? 'rgba(236, 72, 153, 0.25)' : 'transparent'}; border: 1px solid ${state.gforcePlotActiveComponents.lat ? '#ec4899' : 'rgba(255,255,255,0.1)'}; color: ${state.gforcePlotActiveComponents.lat ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Lat</button>`);
        }
        if (hasLon) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="lon" style="background: ${state.gforcePlotActiveComponents.lon ? 'rgba(168, 85, 247, 0.25)' : 'transparent'}; border: 1px solid ${state.gforcePlotActiveComponents.lon ? '#a855f7' : 'rgba(255,255,255,0.1)'}; color: ${state.gforcePlotActiveComponents.lon ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Lon</button>`);
        }
        if (hasLat && hasLon) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="tot" style="background: ${state.gforcePlotActiveComponents.tot ? 'rgba(251, 146, 60, 0.25)' : 'transparent'}; border: 1px solid ${state.gforcePlotActiveComponents.tot ? '#fb923c' : 'rgba(255,255,255,0.1)'}; color: ${state.gforcePlotActiveComponents.tot ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Total</button>`);
        }

        legendDiv.innerHTML = `
            <!-- Component Selectors -->
            <div style="display: flex; gap: 6px; justify-content: center; min-width: 140px;">
                ${buttons.join('')}
            </div>
        `;

        // Event listeners for Component toggles
        legendDiv.querySelectorAll('.legend-toggle-btn').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const comp = el.getAttribute('data-comp');
                state.gforcePlotActiveComponents[comp] = !state.gforcePlotActiveComponents[comp];
                renderSingleChannelPlot('gforce');
            });
        });
    } else if (tab === 'gyro') {
        if (!state.gyroPlotActiveComponents) {
            state.gyroPlotActiveComponents = { yaw: true, pitch: false, roll: false };
        }

        const hasYaw = isComponentAvailable('gyro_yaw');
        const hasPitch = isComponentAvailable('gyro_pitch');
        const hasRoll = isComponentAvailable('gyro_roll');

        const buttons = [];
        if (hasYaw) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="yaw" style="background: ${state.gyroPlotActiveComponents.yaw ? 'rgba(56, 189, 248, 0.25)' : 'transparent'}; border: 1px solid ${state.gyroPlotActiveComponents.yaw ? '#38bdf8' : 'rgba(255,255,255,0.1)'}; color: ${state.gyroPlotActiveComponents.yaw ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Yaw</button>`);
        }
        if (hasPitch) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="pitch" style="background: ${state.gyroPlotActiveComponents.pitch ? 'rgba(34, 197, 94, 0.25)' : 'transparent'}; border: 1px solid ${state.gyroPlotActiveComponents.pitch ? '#22c55e' : 'rgba(255,255,255,0.1)'}; color: ${state.gyroPlotActiveComponents.pitch ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Pitch</button>`);
        }
        if (hasRoll) {
            buttons.push(`<button class="legend-toggle-btn" data-comp="roll" style="background: ${state.gyroPlotActiveComponents.roll ? 'rgba(251, 146, 60, 0.25)' : 'transparent'}; border: 1px solid ${state.gyroPlotActiveComponents.roll ? '#fb923c' : 'rgba(255,255,255,0.1)'}; color: ${state.gyroPlotActiveComponents.roll ? '#fff' : '#94a3b8'}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none; border-style: solid;">Roll</button>`);
        }

        legendDiv.innerHTML = `
            <!-- Component Selectors -->
            <div style="display: flex; gap: 6px; justify-content: center; min-width: 160px;">
                ${buttons.join('')}
            </div>
        `;

        // Event listeners for Component toggles
        legendDiv.querySelectorAll('.legend-toggle-btn').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const comp = el.getAttribute('data-comp');
                state.gyroPlotActiveComponents[comp] = !state.gyroPlotActiveComponents[comp];
                renderSingleChannelPlot('gyro');
            });
        });
    } else if (state.customPlotGroups && state.customPlotGroups.has(tab)) {
        const customGroup = state.customPlotGroups.get(tab);
        state.customPlotActiveComponents = state.customPlotActiveComponents || {};
        state.customPlotActiveComponents[tab] = state.customPlotActiveComponents[tab] || {};
        const compState = state.customPlotActiveComponents[tab];

        const buttons = (customGroup.channels || []).map((ch) => {
            const isOn = compState[ch.channel_id] !== false;
            const c = sanitizeCssColor(ch.color);
            const bg = isOn ? (c.startsWith('#') ? hexToRgba(c, 0.25) : 'rgba(56, 189, 248, 0.25)') : 'transparent';
            const border = isOn ? c : 'rgba(255,255,255,0.1)';
            const textCol = isOn ? '#fff' : '#94a3b8';
            return `<button class="legend-toggle-btn" type="button" data-comp="${escHtml(ch.channel_id)}" style="background: ${bg}; border: 1px solid ${border}; color: ${textCol}; padding: 4px 8px; border-radius: 4px; font-size: 9px; font-weight: 700; cursor: pointer; transition: all 0.2s; outline: none;">${escHtml(ch.label || ch.channel_id)}</button>`;
        });

        legendDiv.innerHTML = `
            <div style="display: flex; gap: 6px; justify-content: center; flex-wrap: wrap;">
                ${buttons.join('')}
            </div>
        `;

        legendDiv.querySelectorAll('.legend-toggle-btn').forEach(el => {
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                const comp = el.getAttribute('data-comp');
                if (comp) {
                    compState[comp] = !(compState[comp] !== false);
                    renderSingleChannelPlot(tab);
                }
            });
        });
    }

    targetEl.appendChild(legendDiv);
}

export function isComponentAvailable(key) {
    if (!state.allSessionsData || state.allSessionsData.length === 0) return true;
    const choices = COLUMN_MAPPINGS[key] || [key];
    return state.allSessionsData.some(session => {
        const cols = session.columns;
        if (!Array.isArray(cols)) return false;
        return choices.some(choice =>
            cols.some(col => col.toLowerCase() === choice.toLowerCase())
        );
    });
}

/**
 * Returns true if the given channel tab has at least one matching column
 * in any of the loaded sessions. Uses session.columns which is available
 * without loading the full channel data.
 */
export function isChannelAvailable(channel) {
    const norm = normalizePlotGroupId(channel);
    if (!norm) return false;
    if (state.customPlotGroups && state.customPlotGroups.has(norm)) return true;
    if (!state.allSessionsData || state.allSessionsData.length === 0) return false;

    const spec = CHANNEL_AVAILABILITY[norm];
    if (!spec) return true; // Unknown channel — show by default

    return state.allSessionsData.some(session => {
        const cols = session.columns;
        if (!Array.isArray(cols)) return false;

        if (spec.baseColumns) {
            // Direct column name check (case-insensitive)
            return spec.baseColumns.some(base =>
                cols.some(col => col.toLowerCase() === base.toLowerCase())
            );
        }

        if (spec.keys) {
            // Check via COLUMN_MAPPINGS
            return spec.keys.some(key => {
                const choices = COLUMN_MAPPINGS[key] || [];
                return choices.some(choice =>
                    cols.some(col => col.toLowerCase() === choice.toLowerCase())
                );
            });
        }

        return false;
    });
}

/**
 * Show or hide plot tab buttons based on channel availability in the loaded
 * session data. Call this after allSessionsData has been populated.
 * Tabs for unavailable channels are hidden; if a hidden tab is currently
 * active it is also deactivated.
 */
export function updateTabAvailability() {
    let changed = false;
    if (state.allSessionsData && state.allSessionsData.length > 0 && state.activePlotChannels) {
        for (const target of Array.from(state.activePlotChannels)) {
            if (!isChannelAvailable(target)) {
                state.activePlotChannels.delete(target);
                const targetArea = document.getElementById('plot-area-' + target);
                if (targetArea) {
                    clearPlotHeatmap(targetArea);
                    if (typeof window !== 'undefined' && window.Plotly && window.Plotly.purge) {
                        window.Plotly.purge(targetArea);
                    }
                }
                changed = true;
            }
        }
    }
    renderPlotToolbar();
    if (changed) {
        updateExpandablePlotsVisibility();
    }
}
