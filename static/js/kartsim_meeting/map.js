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
 * Google Maps integration and marker/polyline management.
 */
import { state } from './state.js';
import { findSegmentIndex, precalculateLapData, fetchTelemetryChannel, getPointAtDistance, getTurnTime } from './telemetry.js';
import { parseLapTime, attachSmoothWheelZoom } from '../utils.js';
import { debouncedUpdateURL } from './url_sync.js';
import { reattachAgentOverlaysOnMapInit, registerBuiltinSessionOverlays, updateCursorOverlays, refreshActiveCursorOverlays } from './agent_overlays.js';

export const LAP_PALETTE = [
    '#00f0ff', // Lap 1: Vivid Electric Cyan
    '#ff6600', // Lap 2: Bright Safety Orange
    '#00ff44', // Lap 3: Electric Lime Green
    '#ff0055', // Lap 4: Vivid Hot Pink / Magenta
    '#ffcc00', // Lap 5: Bright Yellow
    '#a855f7', // Lap 6: Deep Electric Purple
    '#0088ff', // Lap 7: Vivid Cobalt Blue
    '#ff3300', // Lap 8: Red-Orange
    '#00ffcc', // Lap 9: Bright Aqua Teal
    '#ff00cc', // Lap 10: Bright Fuchsia
    '#76e000', // Lap 11: Apple Lime
    '#e60000', // Lap 12: Pure Bright Red
    '#33ffff', // Lap 13: Bright Cyan
    '#ff9900', // Lap 14: Amber Orange
    '#cc33ff', // Lap 15: Violet
    '#00ff99'  // Lap 16: Mint Green
];

export function calculateBoundsZoom(bounds, mapDim) {
    if (!bounds) return 17.5;
    try {
        let ne = null;
        let sw = null;
        if (typeof bounds.getNorthEast === 'function') {
            ne = bounds.getNorthEast();
            sw = bounds.getSouthWest();
        } else if (bounds.ne && bounds.sw) {
            ne = bounds.ne;
            sw = bounds.sw;
        }
        if (!ne || !sw) return 17.5;

        let width = (mapDim && mapDim.width > 50) ? mapDim.width : 0;
        let height = (mapDim && mapDim.height > 50) ? mapDim.height : 0;

        if (!width || !height) {
            if (typeof window !== 'undefined') {
                const mapEl = document.getElementById('map');
                if (mapEl && mapEl.clientWidth > 50 && mapEl.clientHeight > 50) {
                    width = mapEl.clientWidth;
                    height = mapEl.clientHeight;
                } else {
                    width = Math.max(400, (window.innerWidth || 1200) - 450);
                    height = Math.max(300, (window.innerHeight || 800) - 250);
                }
            } else {
                width = 1000;
                height = 700;
            }
        }

        const paddedWidth = Math.max(100, width - 60);
        const paddedHeight = Math.max(100, height - 60);

        const latNe = typeof ne.lat === 'function' ? ne.lat() : ne.lat;
        const latSw = typeof sw.lat === 'function' ? sw.lat() : sw.lat;
        const lngNe = typeof ne.lng === 'function' ? ne.lng() : ne.lng;
        const lngSw = typeof sw.lng === 'function' ? sw.lng() : sw.lng;

        const latRad = (lat) => {
            const sin = Math.sin(lat * Math.PI / 180);
            return Math.log((1 + sin) / (1 - sin)) / 2;
        };

        const latFraction = Math.abs(latRad(latNe) - latRad(latSw)) / (2 * Math.PI);
        let lngDiff = lngNe - lngSw;
        if (lngDiff < 0) lngDiff += 360;
        const lngFraction = lngDiff / 360;

        const zoom = (mapPx, worldPx, fraction) => {
            if (fraction <= 0) return 17.5;
            return Math.log(mapPx / worldPx / fraction) / Math.LN2;
        };

        const latZoom = zoom(paddedHeight, 256, Math.max(1e-7, latFraction));
        const lngZoom = zoom(paddedWidth, 256, Math.max(1e-7, lngFraction));

        const result = Math.min(latZoom, lngZoom);
        return (isFinite(result) && result > 5) ? Math.round(result * 10) / 10 : 17.5;
    } catch (e) {
        return 17.5;
    }
}

export function interpolateMultiStopColor(u, stops) {
    const val = Math.max(0, Math.min(1, u));
    for (let i = 0; i < stops.length - 1; i++) {
        const [u1, c1] = stops[i];
        const [u2, c2] = stops[i + 1];
        if (val >= u1 && val <= u2) {
            const f = (val - u1) / (u2 - u1 || 1);
            const r = Math.round(c1[0] + f * (c2[0] - c1[0]));
            const g = Math.round(c1[1] + f * (c2[1] - c1[1]));
            const b = Math.round(c1[2] + f * (c2[2] - c1[2]));
            return `rgb(${r}, ${g}, ${b})`;
        }
    }
    const lastColor = stops[stops.length - 1][1];
    return `rgb(${lastColor[0]}, ${lastColor[1]}, ${lastColor[2]})`;
}

export function getReferenceLap() {
    if (state.fastestGroupALap) return state.fastestGroupALap;
    if (state.fastestSelectedLap) return state.fastestSelectedLap;
    if (state.lapDataLookup) {
        let best = null;
        let minTime = Infinity;
        const turnSelector = typeof document !== 'undefined' ? document.getElementById('turn-selector') : null;
        const turnIdx = (turnSelector && turnSelector.value !== undefined && turnSelector.value !== "" && !isNaN(parseInt(turnSelector.value)))
            ? parseInt(turnSelector.value)
            : (state.currentTurnIdx !== undefined ? state.currentTurnIdx : 0);

        for (const id in state.lapDataLookup) {
            const lap = state.lapDataLookup[id];
            if (!lap || !lap.points || lap.points.length === 0 || lap.is_valid === false) continue;
            let t;
            if (state.sortMode === 'turn') {
                t = getTurnTime(lap, turnIdx);
            } else {
                t = parseLapTime(lap.lap_time);
            }
            if (t !== null && !isNaN(t) && t < minTime) {
                minTime = t;
                best = lap;
            }
        }
        return best;
    }
    return null;
}

export function calculateSegmentColor(p1, lapId, mode, maxSpeed = 100, p2 = null) {
    if (!p1) return '#ffffff';

    const currentMode = mode || state.trajectoryColorMode || 'pedals';

    if (currentMode === 'delta_t') {
        const refLap = getReferenceLap();
        const refLapId = state.fastestGroupALapId || (refLap && refLap.lapId ? refLap.lapId : (refLap && refLap.session_id && refLap.lap_num ? `${refLap.session_id}-${refLap.lap_num}` : null)) || state.fastestSelectedLapId;

        // Fast track is white
        if (!refLap || !refLap.points || refLap.points.length === 0 || lapId === refLapId) {
            return '#ffffff';
        }

        const currentLap = state.lapDataLookup ? state.lapDataLookup[lapId] : null;
        if (!currentLap || !currentLap.points || currentLap.points.length === 0) {
            return '#ffffff';
        }

        const s1 = p1.dist !== undefined && p1.dist !== null ? p1.dist : 0;
        const s2 = (p2 && p2.dist !== undefined && p2.dist !== null && p2.dist > s1) ? p2.dist : (s1 + 1);
        const sMid = (s1 + s2) / 2;

        // Centered distance window (5.0m half-width = 10.0m total window, approx 0.5s at race speed)
        // Symmetric around sMid for zero phase lag and smooth, readable derivative.
        const halfWindow = 5.0;
        const wStart = Math.max(0, sMid - halfWindow);
        const wEnd = sMid + halfWindow;

        const pLap1 = getPointAtDistance(currentLap, wStart, 'time');
        const pLap2 = getPointAtDistance(currentLap, wEnd, 'time');
        const pRef1 = getPointAtDistance(refLap, wStart, 'time');
        const pRef2 = getPointAtDistance(refLap, wEnd, 'time');

        let rate = 0;
        if (pLap1 && pLap2 && pRef1 && pRef2) {
            const dtLap = pLap2.time - pLap1.time;
            const dtRef = pRef2.time - pRef1.time;
            if (dtLap > 0 && dtRef > 0) {
                // Exact derivative matching the slope of the delta T plot over the centered window:
                rate = (dtLap - dtRef) / dtRef;
            }
        } else {
            const refSpeed = getPointAtDistance(refLap, sMid, 'speed')?.speed;
            const lapSpeed = (p1.speed !== undefined && p1.speed !== null) ? p1.speed : getPointAtDistance(currentLap, sMid, 'speed')?.speed;
            if (lapSpeed && lapSpeed > 0 && refSpeed && refSpeed > 0) {
                rate = (refSpeed - lapSpeed) / lapSpeed;
            }
        }

        // Color mapping:
        // rate < 0 (gaining time / faster than fast lap): Green
        // rate == 0 (same pace): Yellow
        // rate > 0 (losing time / slower than fast lap): Red
        const DELTA_T_STOPS = [
            [0.0, [0, 255, 0]],     // -maxRate (gaining time): Pure Green
            [0.5, [255, 255, 0]],   //  0.0 (equal pace):        Pure Yellow
            [1.0, [255, 0, 0]]      // +maxRate (losing time):   Pure Red
        ];

        const maxRate = 0.25; // 0.25s gained/lost per second of fast lap
        const s0 = 0.025;      // Sensitivity threshold for asinh scale
        const asinhMax = Math.asinh(maxRate / s0);
        const normalizedRate = Math.max(-1, Math.min(1, Math.asinh(rate / s0) / asinhMax));
        const u = 0.5 + 0.5 * normalizedRate;

        return interpolateMultiStopColor(u, DELTA_T_STOPS);
    }

    if (currentMode === 'time') {
        const turnSelector = typeof document !== 'undefined' ? document.getElementById('turn-selector') : null;
        const turnIdx = (turnSelector && turnSelector.value !== undefined && turnSelector.value !== "" && !isNaN(parseInt(turnSelector.value)))
            ? parseInt(turnSelector.value)
            : (state.currentTurnIdx !== undefined ? state.currentTurnIdx : 0);
        const isTurnSort = (state.sortMode === 'turn');

        const getLapMetricTime = (lap) => {
            if (!lap) return null;
            if (isTurnSort) {
                const t = getTurnTime(lap, turnIdx);
                if (t !== null && t !== undefined && !isNaN(t) && t > 0 && t < 999999) {
                    return t;
                }
                return null;
            }
            const t = parseLapTime(lap.lap_time);
            if (t !== null && t !== undefined && !isNaN(t) && t > 0 && t < 999999) {
                return t;
            }
            return null;
        };

        const selectedIds = state.groupASelection ? Array.from(state.groupASelection) : [];

        const validTimes = [];
        if (state.lapDataLookup) {
            selectedIds.forEach(id => {
                const lap = state.lapDataLookup[id];
                const t = getLapMetricTime(lap);
                if (t !== null) {
                    validTimes.push(t);
                }
            });
        }

        const currentLap = state.lapDataLookup ? state.lapDataLookup[lapId] : null;
        const lapTime = getLapMetricTime(currentLap);
        if (lapTime === null) {
            return '#94a3b8';
        }

        const minTime = validTimes.length > 0 ? Math.min(...validTimes) : lapTime;
        const maxTime = validTimes.length > 0 ? Math.max(...validTimes) : lapTime;

        const TIME_STOPS = [
            [0.0, [0, 255, 0]],     // Fastest lap: Pure Green
            [0.5, [255, 255, 0]],   // Mid pace:    Pure Yellow
            [1.0, [255, 0, 0]]      // Slowest lap: Pure Red
        ];

        let u = 0.0;
        if (maxTime > minTime) {
            u = Math.max(0, Math.min(1, (lapTime - minTime) / (maxTime - minTime)));
        }

        return interpolateMultiStopColor(u, TIME_STOPS);
    }

    if (currentMode === 'speed') {
        const v = p1.speed || 0;
        const vMax = maxSpeed > 0 ? maxSpeed : (state.globalMaxSpeed || 100);
        const vMin = (state.globalMinSpeed !== undefined && state.globalMinSpeed < vMax) ? state.globalMinSpeed : 0;
        const range = vMax - vMin;
        const u = range > 0 ? Math.max(0, Math.min(1, (v - vMin) / range)) : Math.max(0, Math.min(1, v / vMax));

        const SPEED_STOPS = [
            [0.00, [40, 20, 180]],   // Apex / Minimum speed: Deep Navy/Violet
            [0.25, [0, 200, 255]],   // Low speed / Corner exit: Cyan
            [0.55, [255, 30, 60]],   // Mid speed / Acceleration: Crimson Red
            [0.80, [255, 200, 0]],   // High speed straight: Gold Yellow
            [1.00, [0, 255, 80]]     // Top speed: Neon Green
        ];

        return interpolateMultiStopColor(u, SPEED_STOPS);
    }

    if (currentMode === 'accel') {
        const acc = p1.acceleration || 0;
        if (acc < 0) {
            const factor = Math.min(1, Math.abs(acc) / 4.0);
            const intensity = Math.pow(factor, 0.5);
            const gb = Math.round(255 * (1 - intensity));
            return `rgb(255, ${gb}, ${gb})`;
        } else if (acc > 0) {
            const factor = Math.min(1, acc / 2.5);
            const intensity = Math.pow(factor, 0.5);
            const rb = Math.round(255 * (1 - intensity));
            return `rgb(${rb}, 255, ${rb})`;
        }
        return '#ffffff';
    }

    if (currentMode === 'gforce_lon') {
        const gx = (p1.gx !== null && p1.gx !== undefined) ? p1.gx : ((p1.acceleration || 0) / 9.81);
        if (gx < 0) {
            const factor = Math.min(1, Math.abs(gx) / 1.5);
            const intensity = Math.pow(factor, 0.5);
            const gb = Math.round(255 * (1 - intensity));
            return `rgb(255, ${gb}, ${gb})`;
        } else if (gx > 0) {
            const factor = Math.min(1, gx / 1.0);
            const intensity = Math.pow(factor, 0.5);
            const rb = Math.round(255 * (1 - intensity));
            return `rgb(${rb}, 255, ${rb})`;
        }
        return '#ffffff';
    }

    if (currentMode === 'gforce_lat') {
        const gy = (p1.gy !== null && p1.gy !== undefined) ? p1.gy : 0;
        if (gy < 0) {
            const factor = Math.min(1, Math.abs(gy) / 1.5);
            const intensity = Math.pow(factor, 0.5);
            const rg = Math.round(255 * (1 - intensity));
            return `rgb(${rg}, ${rg}, 255)`;
        } else if (gy > 0) {
            const factor = Math.min(1, gy / 1.5);
            const intensity = Math.pow(factor, 0.5);
            const gb = Math.round(255 * (1 - intensity));
            return `rgb(255, ${gb}, ${gb})`;
        }
        return '#ffffff';
    }

    if (currentMode === 'lap') {
        if (lapId && state.lapColorsForId[lapId]) {
            return state.lapColorsForId[lapId];
        }
        return LAP_PALETTE[0];
    }

    // Default 'pedals' (throttle/brake)
    if (p1.brake > 1.0) {
        const intensity = Math.pow(p1.brake / 100, 0.2);
        const factor = 1 - intensity;
        const gb = Math.round(255 * factor);
        return `rgb(255, ${gb}, ${gb})`;
    } else if (p1.throttle > 1.0) {
        const factor = (100 - p1.throttle) / 100;
        const rb = Math.round(255 * factor);
        return `rgb(${rb}, 255, ${rb})`;
    }
    return '#ffffff';
}

export function toggleTrajDropdown(event) {
    if (event) event.stopPropagation();
    const dropdown = document.getElementById('traj-color-dropdown');
    if (dropdown && dropdown.classList) {
        dropdown.classList.toggle('open');
    }
}

export function updateAllPolylineColors(mode) {
    const currentMode = mode || state.trajectoryColorMode || 'pedals';
    const maxSpeed = state.globalMaxSpeed || 100;

    if (!state.lapPolylines) return;

    const refLap = getReferenceLap();
    const refLapId = state.fastestGroupALapId || (refLap && refLap.lapId ? refLap.lapId : (refLap && refLap.session_id && refLap.lap_num ? `${refLap.session_id}-${refLap.lap_num}` : null)) || state.fastestSelectedLapId;

    Object.keys(state.lapPolylines).forEach(lapId => {
        const polylines = state.lapPolylines[lapId];
        const lap = state.lapDataLookup ? state.lapDataLookup[lapId] : null;
        if (!polylines || !lap || !lap.points) return;

        const numSegments = lap.points.length - 1;
        const isMockOrUnmerged = polylines.length > 0 && polylines[0].startIndex === undefined;

        if (isMockOrUnmerged) {
            const isRefLap = (lapId === refLapId);
            const zIndex = (currentMode === 'delta_t') ? (isRefLap ? 1 : 5) : 1;
            const opacity = (currentMode === 'time') ? 0.45 : 1.0;
            const weight = (currentMode === 'time') ? 2 : 4;

            for (let i = 0; i < numSegments; i++) {
                const segment = polylines[i];
                if (segment && typeof segment.setOptions === 'function') {
                    const color = calculateSegmentColor(lap.points[i], lapId, currentMode, maxSpeed, lap.points[i + 1]);
                    segment.setOptions({ strokeColor: color, strokeOpacity: opacity, strokeWeight: weight, zIndex: zIndex });
                    segment.originalColor = color;
                }
            }
        } else {
            createLapPolylines(lapId);
        }
    });
    refreshActiveCursorOverlays();
}

export function setTrajectoryColorMode(mode) {
    state.trajectoryColorMode = mode;

    const labelMap = {
        pedals: 'Pedals',
        delta_t: 'Δ t',
        time: 'Time',
        speed: 'Speed',
        accel: 'Accel',
        gforce_lon: 'G Lon',
        gforce_lat: 'G Lat',
        lap: 'Per Lap'
    };

    const currentLabel = document.getElementById('traj-color-current-label');
    if (currentLabel) {
        currentLabel.textContent = labelMap[mode] || 'Pedals';
    }

    document.querySelectorAll('#traj-color-menu .dropdown-item').forEach(item => {
        if (item.classList) {
            if (item.getAttribute('data-mode') === mode) {
                item.classList.add('active');
            } else {
                item.classList.remove('active');
            }
        }
    });

    const dropdown = document.getElementById('traj-color-dropdown');
    if (dropdown && dropdown.classList) {
        dropdown.classList.remove('open');
    }

    updateAllPolylineColors(mode);

    debouncedUpdateURL();
}

export function loadBaseColumnsForSessions(sessionsData) {
    const fetchSessionBase = async (session) => {
        const session_id = session.session_id;

        const findCol = (choices) => {
            return session.columns.find(col => choices.some(choice => col.toLowerCase() === choice.toLowerCase()));
        };

        const latCol = findCol(['Latitude']);
        const lngCol = findCol(['Longitude']);
        const timeCol = 'Time';
        const distCol = findCol(['Lap Distance (m)', 'Lap Distance']);
        const speedCol = findCol(['Speed (m/s)', 'Speed']);
        const throttleCol = findCol(['Throttle']);
        const brakeCol = findCol(['Brake']);
        const gxCol = findCol(['GForceLon']);
        const gyCol = findCol(['GForceLat']);

        const colsToFetch = {
            lat: latCol,
            lng: lngCol,
            time: timeCol,
            dist: distCol,
            speed: speedCol,
            throttle: throttleCol,
            brake: brakeCol,
            gx: gxCol,
            gy: gyCol
        };

        const fetchPromises = Object.entries(colsToFetch).map(async ([key, colName]) => {
            if (!colName) return { key, values: [] };
            try {
                const values = await fetchTelemetryChannel(session_id, colName, session.csv_file);
                return { key, values };
            } catch (e) {
                console.error(`Failed to fetch column ${colName} for session ${session_id}:`, e);
                return { key, values: [] };
            }
        });

        const results = await Promise.all(fetchPromises);
        const colData = {};
        results.forEach(res => {
            colData[res.key] = res.values;
        });

        if (session.laps) {
            session.laps.forEach(lap => {
                lap.points = [];
                const start = lap.start_idx;
                const end = lap.end_idx;
                for (let i = start; i <= end; i++) {
                    const pt = {};
                    Object.entries(colData).forEach(([key, values]) => {
                        pt[key] = (i < values.length) ? values[i] : null;
                    });
                    lap.points.push(pt);
                }
            });
        }
    };

    return Promise.all(sessionsData.map(fetchSessionBase)).then(() => sessionsData);
}

export function hasBrakeChannel(sessionsData) {
    if (!Array.isArray(sessionsData)) return false;
    const brakeNames = ['brake'];
    return sessionsData.some(session => {
        if (!session || !Array.isArray(session.columns)) return false;
        return session.columns.some(col => brakeNames.includes(col.toLowerCase()));
    });
}

export const SolidBackgroundMapType = function () {
    this.tileSize = new google.maps.Size(256, 256);
    this.maxZoom = 21;
    this.name = 'Track Limits';
    this.alt = 'Show track limits on solid background';
};

SolidBackgroundMapType.prototype.getTile = function (coord, zoom, ownerDocument) {
    const div = ownerDocument.createElement('div');
    div.style.width = this.tileSize.width + 'px';
    div.style.height = this.tileSize.height + 'px';
    div.style.backgroundColor = '#0f172a';
    return div;
};

export function clearLapPolylines() {
    if (state.lapPolylines) {
        Object.keys(state.lapPolylines).forEach(lapId => {
            const polylines = state.lapPolylines[lapId];
            if (Array.isArray(polylines)) {
                polylines.forEach(p => {
                    if (p && typeof p.setMap === 'function') {
                        p.setMap(null);
                    }
                });
            }
        });
    }
    state.lapPolylines = {};
}

export function matchesRequestedLap(requestedSet, lapId, session, lap, sIdx = null) {
    if (!requestedSet || requestedSet.size === 0) return false;
    if (requestedSet.has(lapId)) return true;

    let sessionIndex = sIdx;
    if ((sessionIndex === null || sessionIndex === undefined) && state.allSessionsData && session) {
        sessionIndex = state.allSessionsData.findIndex(s => s === session || s.session_id === session.session_id);
    }

    for (const req of requestedSet) {
        if (!req) continue;
        const cleaned = String(req).replace(/\.csv(?=-|\b)/i, '').replace(/\.csv$/i, '').trim();
        if (cleaned === lapId) return true;

        // Check index notation with underscore: e.g. "0_4" (session index _ lap number)
        const underscoreMatch = cleaned.match(/^(\d+)_(\d+)$/);
        if (underscoreMatch) {
            const reqSIdx = parseInt(underscoreMatch[1], 10);
            const reqLapNum = parseInt(underscoreMatch[2], 10);
            if (sessionIndex !== -1 && sessionIndex !== null && sessionIndex !== undefined && lap && lap.lap_num !== undefined) {
                if (sessionIndex === reqSIdx && lap.lap_num === reqLapNum) {
                    return true;
                }
            }
            continue;
        }

        // Check index notation with hyphen: e.g. "0-4" (session index - lap number)
        const hyphenIndexMatch = cleaned.match(/^(\d+)-(\d+)$/);
        if (hyphenIndexMatch) {
            const reqSIdx = parseInt(hyphenIndexMatch[1], 10);
            const reqLapNum = parseInt(hyphenIndexMatch[2], 10);
            if (sessionIndex !== -1 && sessionIndex !== null && sessionIndex !== undefined && lap && lap.lap_num !== undefined) {
                if (sessionIndex === reqSIdx && lap.lap_num === reqLapNum) {
                    return true;
                }
            }
            if (session && session.session_id === hyphenIndexMatch[1] && lap && lap.lap_num === reqLapNum) {
                return true;
            }
            continue;
        }

        const lastDashIdx = cleaned.lastIndexOf('-');
        if (lastDashIdx !== -1) {
            const reqSid = cleaned.slice(0, lastDashIdx);
            const reqLapNumStr = cleaned.slice(lastDashIdx + 1);
            if (/^\d+$/.test(reqLapNumStr)) {
                const reqLapNum = parseInt(reqLapNumStr, 10);
                if (lap && lap.lap_num === reqLapNum) {
                    if (!reqSid || reqSid === 'lap') return true;
                    if (session) {
                        const sid = session.session_id || '';
                        const sname = session.session_name || '';
                        if (sid === reqSid || sid.startsWith(reqSid) || reqSid.startsWith(sid) || sid.endsWith('/' + reqSid) || sid.endsWith(reqSid)) return true;
                        if (sname && (sname.toLowerCase().includes(reqSid.toLowerCase()) || reqSid.toLowerCase().includes(sname.toLowerCase()))) {
                            return true;
                        }
                    }
                }
            }
        } else {
            if (/^\d+$/.test(cleaned)) {
                const reqLapNum = parseInt(cleaned, 10);
                if (lap && lap.lap_num === reqLapNum) {
                    return true;
                }
            }
        }
    }
    return false;
}

let isFetchingTrackPoints = false;

export function createLapPolylines(lapId) {
    if (typeof google === 'undefined' || !google.maps || !google.maps.Polyline) return;
    const lap = state.lapDataLookup ? state.lapDataLookup[lapId] : null;
    if (!lap || !lap.points || lap.points.length < 2) return;

    if (!state.lapPolylines) {
        state.lapPolylines = {};
    }
    // Clean up any existing polylines for this lap first
    if (Array.isArray(state.lapPolylines[lapId])) {
        state.lapPolylines[lapId].forEach(p => {
            if (p && typeof p.setMap === 'function') p.setMap(null);
        });
    }
    state.lapPolylines[lapId] = [];

    const refLap = getReferenceLap();
    const refLapId = state.fastestGroupALapId || (refLap && refLap.lapId ? refLap.lapId : (refLap && refLap.session_id && refLap.lap_num ? `${refLap.session_id}-${refLap.lap_num}` : null)) || state.fastestSelectedLapId;
    const isRefLap = (lapId === refLapId);
    const segZIndex = (state.trajectoryColorMode === 'delta_t') ? (isRefLap ? 1 : 5) : 1;
    const opacity = (state.trajectoryColorMode === 'time') ? 0.45 : 1.0;
    const weight = (state.trajectoryColorMode === 'time') ? 2 : 4;
    const targetMap = state.map || null;

    let currentPath = [lap.points[0], lap.points[1]];
    let currentColor = calculateSegmentColor(lap.points[0], lapId, state.trajectoryColorMode, state.globalMaxSpeed, lap.points[1]);
    let currentStartIndex = 0;

    for (let i = 1; i < lap.points.length - 1; i++) {
        const nextColor = calculateSegmentColor(lap.points[i], lapId, state.trajectoryColorMode, state.globalMaxSpeed, lap.points[i + 1]);
        if (nextColor === currentColor) {
            currentPath.push(lap.points[i + 1]);
        } else {
            const segment = new google.maps.Polyline({
                path: currentPath,
                geodesic: false,
                strokeColor: currentColor,
                strokeOpacity: opacity,
                strokeWeight: weight,
                zIndex: segZIndex,
                map: targetMap
            });
            segment.originalColor = currentColor;
            segment.startIndex = currentStartIndex;
            segment.endIndex = i;
            state.lapPolylines[lapId].push(segment);

            currentPath = [lap.points[i], lap.points[i + 1]];
            currentColor = nextColor;
            currentStartIndex = i;
        }
    }

    const finalSegment = new google.maps.Polyline({
        path: currentPath,
        geodesic: false,
        strokeColor: currentColor,
        strokeOpacity: opacity,
        strokeWeight: weight,
        zIndex: segZIndex,
        map: targetMap
    });
    finalSegment.originalColor = currentColor;
    finalSegment.startIndex = currentStartIndex;
    finalSegment.endIndex = lap.points.length - 1;
    state.lapPolylines[lapId].push(finalSegment);

    const hitArea = new google.maps.Polyline({
        path: lap.points,
        geodesic: false,
        strokeColor: '#38bdf8',
        strokeOpacity: 0.0,
        strokeWeight: 10,
        zIndex: 2,
        map: targetMap
    });

    state.lapPolylines[lapId].push(hitArea);
}

export function loadTrackPoints(overrideSessionId) {
    if (isFetchingTrackPoints) return Promise.resolve();
    isFetchingTrackPoints = true;
    state.isLoadingTelemetry = true;

    clearLapPolylines();

    const lapList = document.getElementById('lap-list');
    if (lapList) {
        lapList.innerHTML = '<div style="padding: 1rem; text-align: center; opacity: 0.5;">Loading laps...</div>';
    }

    const statsLoading = document.getElementById('stats-loading');
    const statsNoData = document.getElementById('stats-no-data');
    const statsContainer = document.getElementById('stats-plots-container');
    if (statsLoading) statsLoading.style.display = 'flex';
    if (statsNoData) statsNoData.style.display = 'none';
    if (statsContainer) statsContainer.style.display = 'none';

    const urlParams = new URLSearchParams(window.location.search);
    const sid = overrideSessionId || state.selectedSessionId || urlParams.get('session_id') || (window.KART_CONFIG && window.KART_CONFIG.sessionId);
    let fetchUrl = window.KART_CONFIG ? window.KART_CONFIG.getTrackPointsUrl : '';
    if (sid && sid !== 'all') {
        fetchUrl += `&session_id=${encodeURIComponent(sid)}`;
    }
    console.log("Fetching track points from:", fetchUrl);
    return fetch(`${fetchUrl}&_t=${Date.now()}`)
        .then(response => {
            console.log("Track points response status:", response.status);
            if (!response.ok) throw new Error("HTTP error " + response.status);
            return response.json();
        })
        .then(sessionsData => loadBaseColumnsForSessions(sessionsData))
        .then(sessionsData => {
            state.allSessionsData = sessionsData;
            import('./plots_sync.js').then(m => m.updateTabAvailability());
            if (lapList) lapList.innerHTML = '';
            const bounds = new google.maps.LatLngBounds();

            const reportState = (window.KART_CONFIG && window.KART_CONFIG.reportState) || {};
            const params = new URLSearchParams(window.location.search);
            const hasExplicitTcol = params.has('tcol') || Boolean(reportState.tcol);
            if (!hasExplicitTcol) {
                if (!hasBrakeChannel(sessionsData)) {
                    setTrajectoryColorMode('accel');
                } else {
                    setTrajectoryColorMode('pedals');
                }
            }

            // Set groups to match number of sessions if not specified in URL
            if (params.has('groups')) {
                const urlGroups = params.get('groups').split(',').map(s => s.trim().toUpperCase()).filter(Boolean);
                if (urlGroups.length > 0) {
                    state.groups = urlGroups;
                }
            } else {
                const numSessions = sessionsData.length;
                state.groups = numSessions > 0
                    ? sessionsData.map((_, i) => String.fromCharCode(65 + i))
                    : ['A'];
                for (let code = 65 + state.groups.length; code <= 90; code++) {
                    const letter = String.fromCharCode(code);
                    if (params.has('laps' + letter) || params.has('slaps' + letter) || Boolean(reportState['laps' + letter])) {
                        if (!state.groups.includes(letter)) {
                            state.groups.push(letter);
                        }
                    }
                }
            }

            // Ensure selections and visibility exist for all groups
            state.groups.forEach(g => {
                if (!state.groupSelectionsMap[g]) state.groupSelectionsMap[g] = new Set();
                state.groupSelectionsMap[g].clear();
                if (!state.groupSelectionsStats[g]) state.groupSelectionsStats[g] = new Set();
                state.groupSelectionsStats[g].clear();

                if (params.has('vis' + g)) {
                    state.groupVisibilityMap[g] = (params.get('vis' + g) === '1');
                } else if (reportState['vis' + g] !== undefined) {
                    state.groupVisibilityMap[g] = (reportState['vis' + g] === '1' || reportState['vis' + g] === true);
                } else {
                    state.groupVisibilityMap[g] = (g === 'A');
                }

                if (params.has('svis' + g)) {
                    state.groupVisibilityStats[g] = (params.get('svis' + g) === '1');
                } else if (reportState['svis' + g] !== undefined) {
                    state.groupVisibilityStats[g] = (reportState['svis' + g] === '1' || reportState['svis' + g] === true);
                } else {
                    state.groupVisibilityStats[g] = true;
                }

                if (state.groupEnabled[g] === undefined) state.groupEnabled[g] = true;
            });

            if (params.has('dis')) {
                const disGroups = params.get('dis').split(',').map(s => s.trim().toUpperCase()).filter(Boolean);
                disGroups.forEach(g => {
                    if (g !== 'A' && state.groupEnabled[g] !== undefined) {
                        state.groupEnabled[g] = false;
                    }
                });
            }

            // Parse custom laps per group for Map and Stats
            const customMapLaps = {};
            const hasCustomMapLaps = {};
            const customStatsLaps = {};
            const hasCustomStatsLaps = {};

            state.groups.forEach(g => {
                const paramMap = 'laps' + g;
                const mapVal = params.get(paramMap);
                const hasMap = params.has(paramMap) || Boolean(reportState[paramMap]);
                const mapSet = new Set();

                if (params.has(paramMap)) {
                    if (mapVal && mapVal !== 'none') {
                        mapVal.split(',').forEach(id => {
                            const trimmed = id ? id.trim() : '';
                            if (trimmed && trimmed !== 'none') mapSet.add(trimmed);
                        });
                    }
                } else if (reportState[paramMap]) {
                    const arr = Array.isArray(reportState[paramMap])
                        ? reportState[paramMap]
                        : (reportState[paramMap] === 'none' ? [] : String(reportState[paramMap]).split(','));
                    arr.forEach(id => {
                        const trimmed = id ? String(id).trim() : '';
                        if (trimmed && trimmed !== 'none') mapSet.add(trimmed);
                    });
                }
                hasCustomMapLaps[g] = hasMap;
                customMapLaps[g] = mapSet;

                const paramStats = 'slaps' + g;
                const statsVal = params.get(paramStats);
                const hasStats = params.has(paramStats);
                const statsSet = new Set();
                if (hasStats) {
                    if (statsVal && statsVal !== 'none') {
                        statsVal.split(',').forEach(id => {
                            const trimmed = id ? id.trim() : '';
                            if (trimmed && trimmed !== 'none') statsSet.add(trimmed);
                        });
                    }
                }
                hasCustomStatsLaps[g] = hasStats;
                customStatsLaps[g] = statsSet;
            });

            let allLaps = [];
            sessionsData.forEach(session => {
                if (!session.laps) return;
                session.laps.forEach(lap => {
                    if (lap.is_valid === false) return;
                    const t = parseLapTime(lap.lap_time);
                    if (isNaN(t)) return;
                    allLaps.push({
                        lapId: `${session.session_id}-${lap.lap_num}`,
                        time: t,
                        sessionId: session.session_id
                    });
                });
            });
            allLaps.sort((a, b) => a.time - b.time);
            // Map default: Top 3 fastest laps overall for Group A
            const fastest3Ids = new Set(allLaps.slice(0, 3).map(l => l.lapId));

            // Stats defaults: Each group has 75% fastest laps in a corresponding session
            const session75IdsMap = {};
            sessionsData.forEach((session, sIdx) => {
                const sLaps = allLaps.filter(l => l.sessionId === session.session_id);
                const count75 = Math.ceil(sLaps.length * 0.75);
                session75IdsMap[sIdx] = new Set(sLaps.slice(0, count75).map(l => l.lapId));
            });

            let globalMaxSpeed = 0;
            let globalMinSpeed = Infinity;
            let globalLapCounter = 0;
            sessionsData.forEach(session => {
                if (!session.laps) return;
                session.laps.forEach(lap => {
                    if (lap.is_valid === false) return;
                    const lapId = `${session.session_id}-${lap.lap_num}`;
                    if (!state.lapColorsForId[lapId]) {
                        state.lapColorsForId[lapId] = LAP_PALETTE[globalLapCounter % LAP_PALETTE.length];
                    }
                    globalLapCounter++;
                    if (lap.points) {
                        lap.points.forEach(p => {
                            if (p.speed > globalMaxSpeed) globalMaxSpeed = p.speed;
                            if (p.speed !== null && p.speed !== undefined && p.speed < globalMinSpeed) {
                                globalMinSpeed = p.speed;
                            }
                        });
                    }
                });
            });
            state.globalMaxSpeed = globalMaxSpeed > 0 ? globalMaxSpeed : 100;
            state.globalMinSpeed = (globalMinSpeed !== Infinity && globalMinSpeed < state.globalMaxSpeed) ? globalMinSpeed : 0;

            sessionsData.forEach((session, sIdx) => {
                if (!session.laps) return;
                session.laps.forEach(lap => {
                    if (lap.is_valid === false) return;
                    const lapId = `${session.session_id}-${lap.lap_num}`;
                    lap.lapId = lapId;
                    lap.session_id = session.session_id;
                    lap.session_name = session.session_name;
                    state.lapDataLookup[lapId] = lap;

                    precalculateLapData(lap);

                    state.groups.forEach((g, gIdx) => {
                        // Map selection
                        if (hasCustomMapLaps[g]) {
                            if (matchesRequestedLap(customMapLaps[g], lapId, session, lap, sIdx)) {
                                state.groupSelectionsMap[g].add(lapId);
                            }
                        } else {
                            if (g === 'A' && fastest3Ids.has(lapId)) {
                                state.groupSelectionsMap[g].add(lapId);
                            }
                        }

                        // Stats selection
                        if (hasCustomStatsLaps[g]) {
                            if (matchesRequestedLap(customStatsLaps[g], lapId, session, lap, sIdx)) {
                                state.groupSelectionsStats[g].add(lapId);
                            }
                        } else {
                            const s75 = session75IdsMap[gIdx];
                            if (s75 && s75.has(lapId)) {
                                state.groupSelectionsStats[g].add(lapId);
                            }
                        }
                    });
                    const isVisible = state.getActiveGroups().some(g => state.groupSelectionsMap[g] && state.groupSelectionsMap[g].has(lapId) && state.isGroupVisible(g, 'map'));
                    if (isVisible) {
                        createLapPolylines(lapId);
                    }

                    lap.points.forEach(p => bounds.extend(p));
                });
            });

            if (!bounds.isEmpty()) {
                state.trackBounds = bounds;
            }

            let initialCustomXlim = null;
            const rawXlimParam = params.get('xlim');
            if (rawXlimParam) {
                const parts = rawXlimParam.split(',');
                if (parts.length === 2) {
                    const min = parseFloat(parts[0]);
                    const max = parseFloat(parts[1]);
                    if (!isNaN(min) && !isNaN(max) && !(min === 0 && max === 100)) {
                        initialCustomXlim = [min, max];
                    }
                }
            } else if (reportState.xlim && Array.isArray(reportState.xlim) && reportState.xlim.length === 2) {
                const min = parseFloat(reportState.xlim[0]);
                const max = parseFloat(reportState.xlim[1]);
                if (!isNaN(min) && !isNaN(max)) {
                    initialCustomXlim = [min, max];
                }
            }
            const initialSort = params.get('sort') || reportState.sort;
            const knownLapLength = (state.trackData && state.trackData.lap_length) ? state.trackData.lap_length : Infinity;
            const hasSubLapInitialXlim = Boolean(
                initialCustomXlim &&
                (initialCustomXlim[0] > 0.5 || (knownLapLength < Infinity && initialCustomXlim[1] < knownLapLength - 0.5))
            );

            if (
                !bounds.isEmpty() &&
                state.map &&
                !state.hasCustomMapSet &&
                state.activeTab === 'map' &&
                state.sortMode !== 'turn' &&
                initialSort !== 'turn' &&
                !hasSubLapInitialXlim
            ) {
                state.map.fitBounds(bounds);
                if (window.google && window.google.maps && google.maps.event) {
                    google.maps.event.addListenerOnce(state.map, 'idle', () => {
                        if (state.map && typeof state.map.getZoom === 'function') {
                            const z = state.map.getZoom();
                            if (z && z > 5) {
                                state.defaultMapZoom = z;
                            }
                        }
                    });
                }
            }
            state.mapInitialized = true;
            isFetchingTrackPoints = false;
            state.isLoadingTelemetry = false;
            registerBuiltinSessionOverlays();
            reattachAgentOverlaysOnMapInit();

            import('./lap_selection.js').then(ui => {
                if (ui.renderGroupVisibilityControls) ui.renderGroupVisibilityControls();
                ui.updateVisibilityIcons();
                if (ui.updateSelectAllCheckboxes) ui.updateSelectAllCheckboxes();

                const reportState = (window.KART_CONFIG && window.KART_CONFIG.reportState) || {};
                const params = new URLSearchParams(window.location.search);
                const urlSort = params.get('sort') || reportState.sort;
                const urlTurn = params.has('turn') ? params.get('turn') : (reportState.turn !== undefined ? String(reportState.turn) : null);

                let customXlim = null;
                const xlimParam = params.get('xlim');
                if (xlimParam) {
                    const parts = xlimParam.split(',');
                    if (parts.length === 2) {
                        const min = parseFloat(parts[0]);
                        const max = parseFloat(parts[1]);
                        if (!isNaN(min) && !isNaN(max) && !(min === 0 && max === 100)) {
                            customXlim = [min, max];
                        }
                    }
                } else if (reportState.xlim && Array.isArray(reportState.xlim) && reportState.xlim.length === 2) {
                    const min = parseFloat(reportState.xlim[0]);
                    const max = parseFloat(reportState.xlim[1]);
                    if (!isNaN(min) && !isNaN(max)) {
                        customXlim = [min, max];
                    }
                }
                const lapLen = (state.trackData && state.trackData.lap_length) ? state.trackData.lap_length : Infinity;
                const hasSubLapCustomXlim = Boolean(
                    customXlim && (customXlim[0] > 0.5 || (lapLen < Infinity && customXlim[1] < lapLen - 0.5))
                );

                const distParam = params.has('dist')
                    ? params.get('dist')
                    : (reportState.dist !== undefined ? String(reportState.dist) : null);
                const parsedInitialDist = (distParam !== null && distParam !== '') ? parseFloat(distParam) : NaN;
                const hasExplicitDist = Number.isFinite(parsedInitialDist);

                if (urlSort) {
                    if (urlSort === 'turn' && urlTurn !== null && !isNaN(parseInt(urlTurn))) {
                        state.currentTurnIdx = parseInt(urlTurn);
                    }
                    ui.setSort(urlSort, state.currentTurnIdx, {
                        preserveXRange: Boolean(customXlim),
                        preserveDistance: hasExplicitDist,
                        preserveMapFocus: Boolean(state.hasCustomMapSet || hasSubLapCustomXlim)
                    });
                } else {
                    ui.renderLapList();
                }

                // Re-apply custom xlim if present, so it overrides any sort-based default range resets
                if (customXlim) {
                    state.globalTelemetryXRange = customXlim;
                    state._syncLastRange = [customXlim[0], customXlim[1]];
                    if (!state.hasCustomMapSet && hasSubLapCustomXlim && state.map && typeof ui.focusMapOnRange === 'function') {
                        ui.focusMapOnRange(customXlim[0], customXlim[1]);
                    }
                }

                if (hasExplicitDist) {
                    state.playbackDistance = parsedInitialDist;
                    state.currentTargetDist = parsedInitialDist;
                    const slider = document.getElementById('distance-slider');
                    const display = document.getElementById('distance-display');
                    if (slider) slider.value = parsedInitialDist;
                    if (display) display.textContent = Math.round(parsedInitialDist) + 'm';
                    updateDistanceMarker(parsedInitialDist);
                }

                ui.updateFastestSelectedLap();
                import('./stats_plots.js').then(stats => stats.renderStatsPlots());
                import('./plots_sync.js').then(plots => plots.renderExpandablePlots());
            });
            initTrackMarkers();
        })
        .catch(err => {
            isFetchingTrackPoints = false;
            state.isLoadingTelemetry = false;
            console.error('Error loading track points:', err);
            if (lapList) lapList.innerHTML = '<div style="padding: 1rem; color: var(--warning);">Error loading telemetry</div>';
            import('./stats_plots.js').then(stats => stats.renderStatsPlots());
        });
}

export function initMap() {
    try {
        const mapContainer = document.getElementById('map');
        if (!mapContainer) return;

        if (!state.map) {
            if (!state.globalTelemetryXRange && state.trackData && state.trackData.lap_length) {
                state.globalTelemetryXRange = [0, state.trackData.lap_length];
            }

            const reportState = (window.KART_CONFIG && window.KART_CONFIG.reportState) || {};
            const params = new URLSearchParams(window.location.search);
            const mapParam = params.get('map');
            let hasCustomMap = false;
            let customZoom = 16;
            let customCenter = { lat: 0, lng: 0 };
            if (mapParam) {
                const parts = mapParam.split(',');
                if (parts.length === 3) {
                    const zoom = parseInt(parts[0]);
                    const lat = parseFloat(parts[1]);
                    const lng = parseFloat(parts[2]);
                    if (!isNaN(zoom) && !isNaN(lat) && !isNaN(lng)) {
                        customZoom = zoom;
                        customCenter = { lat, lng };
                        hasCustomMap = true;
                    }
                }
            } else if (reportState.map) {
                if (Array.isArray(reportState.map) && reportState.map.length === 3) {
                    customZoom = parseInt(reportState.map[0]);
                    customCenter = { lat: parseFloat(reportState.map[1]), lng: parseFloat(reportState.map[2]) };
                    hasCustomMap = true;
                } else if (typeof reportState.map === 'object' && reportState.map.lat !== undefined && reportState.map.lng !== undefined) {
                    customZoom = parseInt(reportState.map.zoom) || 16;
                    customCenter = { lat: parseFloat(reportState.map.lat), lng: parseFloat(reportState.map.lng) };
                    hasCustomMap = true;
                }
            }
            state.hasCustomMapSet = hasCustomMap;

            state.map = new google.maps.Map(mapContainer, {
                center: customCenter,
                zoom: customZoom,
                mapTypeId: 'satellite',
                mapId: 'KART_ANALYSIS_MAP',
                tilt: 0,
                gestureHandling: 'greedy',
                scrollwheel: false,
                isFractionalZoomEnabled: true,
                streetViewControl: false,
                mapTypeControl: false,
                fullscreenControl: false
            });

            attachSmoothWheelZoom(state.map, mapContainer);

            state.map.addListener('idle', () => {
                debouncedUpdateURL();
            });

            state.map.mapTypes.set('solid_dark', new SolidBackgroundMapType());

            state.map.data.setStyle({
                strokeColor: '#38bdf8',
                strokeOpacity: 0.8,
                strokeWeight: 3,
                fillColor: '#38bdf8',
                fillOpacity: 0.2,
                icon: {
                    path: google.maps.SymbolPath.CIRCLE,
                    scale: 4,
                    fillColor: '#38bdf8',
                    fillOpacity: 0.8,
                    strokeColor: '#38bdf8',
                    strokeWeight: 1
                }
            });

            const controls = document.getElementById('map-overlay-controls');
            if (controls) {
                state.map.controls[google.maps.ControlPosition.TOP_LEFT].push(controls);
                controls.style.display = 'block';
            }
            const rightControls = document.getElementById('map-overlay-right-controls');
            if (rightControls) {
                state.map.controls[google.maps.ControlPosition.TOP_RIGHT].push(rightControls);
                rightControls.style.display = 'block';
            }
        }

        if (state.trackData) {
            applyTrackData(state.trackData);
        } else {
            initTrackMarkers();
        }

        if (!state.mapInitialized && !isFetchingTrackPoints) {
            loadTrackPoints();
        }
        reattachAgentOverlaysOnMapInit();
    } catch (e) {
        console.error("Error in initMap:", e);
    }
}

export function setMapType(type) {
    state.currentMapType = type;

    document.querySelectorAll('#map-type-selector .selector-item').forEach(item => {
        if (item.getAttribute('data-type') === type) {
            item.classList.add('active');
        } else {
            item.classList.remove('active');
        }
    });

    if (type === 'satellite' || type === 'hybrid') {
        state.map.setMapTypeId('satellite');
        state.map.setOptions({ styles: [] });
    } else if (type === 'kartsim') {
        state.map.setMapTypeId('solid_dark');
    }

    updateTrackLimitsVisibility();
}

export function updateTrackLimitsVisibility() {
    if (!state.map) return;
    const showLimits = (state.currentMapType === 'kartsim' || state.currentMapType === 'hybrid');

    if (state.map.data && typeof state.map.data.setMap === 'function') {
        state.map.data.setMap(showLimits ? state.map : null);
    }

    state.trackMarkers.forEach(m => {
        if (m.setMap) m.setMap(state.map);
        else m.map = state.map;
    });

    if (state.distanceMarker && typeof state.distanceMarker.setMap === 'function') {
        state.distanceMarker.setMap(state.map);
    }
}

function getGoogleMaps() {
    if (typeof google !== 'undefined' && google && google.maps) return google.maps;
    if (typeof window !== 'undefined' && window.google && window.google.maps) return window.google.maps;
    return null;
}

export function safeComputeHeading(p1, p2) {
    const gMaps = getGoogleMaps();
    if (gMaps && gMaps.geometry && gMaps.geometry.spherical && typeof gMaps.geometry.spherical.computeHeading === 'function') {
        return gMaps.geometry.spherical.computeHeading(p1, p2);
    }
    const lat1 = (p1.lat || 0) * Math.PI / 180;
    const lat2 = (p2.lat || 0) * Math.PI / 180;
    const dLng = (((p2.lng !== undefined ? p2.lng : p2.lon) || 0) - ((p1.lng !== undefined ? p1.lng : p1.lon) || 0)) * Math.PI / 180;
    const y = Math.sin(dLng) * Math.cos(lat2);
    const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLng);
    return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
}

export function safeComputeOffset(from, distance, heading) {
    const gMaps = getGoogleMaps();
    if (gMaps && gMaps.geometry && gMaps.geometry.spherical && typeof gMaps.geometry.spherical.computeOffset === 'function') {
        return gMaps.geometry.spherical.computeOffset(from, distance, heading);
    }
    const radius = 6378137;
    const delta = distance / radius;
    const theta = heading * Math.PI / 180;
    const phi1 = (from.lat || 0) * Math.PI / 180;
    const lambda1 = ((from.lng !== undefined ? from.lng : from.lon) || 0) * Math.PI / 180;

    const sinPhi2 = Math.sin(phi1) * Math.cos(delta) + Math.cos(phi1) * Math.sin(delta) * Math.cos(theta);
    const phi2 = Math.asin(sinPhi2);
    const y = Math.sin(theta) * Math.sin(delta) * Math.cos(phi1);
    const x = Math.cos(delta) - Math.sin(phi1) * sinPhi2;
    const lambda2 = lambda1 + Math.atan2(y, x);

    const lat = phi2 * 180 / Math.PI;
    const lng = ((lambda2 * 180 / Math.PI) + 540) % 360 - 180;
    if (gMaps && typeof gMaps.LatLng === 'function') {
        return new gMaps.LatLng(lat, lng);
    }
    return { lat, lng };
}

export function safeInterpolate(p1, p2, fraction) {
    const gMaps = getGoogleMaps();
    if (gMaps && gMaps.geometry && gMaps.geometry.spherical && typeof gMaps.geometry.spherical.interpolate === 'function') {
        const from = (typeof gMaps.LatLng === 'function') ? new gMaps.LatLng(p1.lat, p1.lng) : p1;
        const to = (typeof gMaps.LatLng === 'function') ? new gMaps.LatLng(p2.lat, p2.lng) : p2;
        return gMaps.geometry.spherical.interpolate(from, to, fraction);
    }
    const lat = p1.lat + (p2.lat - p1.lat) * fraction;
    const lng1 = (p1.lng !== undefined ? p1.lng : p1.lon) || 0;
    const lng2 = (p2.lng !== undefined ? p2.lng : p2.lon) || 0;
    const lng = lng1 + (lng2 - lng1) * fraction;
    if (gMaps && typeof gMaps.LatLng === 'function') {
        return new gMaps.LatLng(lat, lng);
    }
    return { lat, lng };
}

export function addTrackMarker(p1, p2, label, color) {
    const heading = safeComputeHeading(p1, p2);
    const linePath = [
        safeComputeOffset(p1, 7.5, heading - 90),
        safeComputeOffset(p1, 7.5, heading + 90)
    ];

    const gMaps = getGoogleMaps();
    if (gMaps && typeof gMaps.Polyline === 'function') {
        const line = new gMaps.Polyline({
            path: linePath,
            geodesic: false,
            strokeColor: color,
            strokeOpacity: 0.8,
            strokeWeight: 3,
            zIndex: 10,
            map: state.map || null
        });
        state.trackMarkers.push(line);
    }

    let markerContent = null;
    if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
        try {
            markerContent = document.createElement('div');
            markerContent.className = 'track-marker-label';
            markerContent.textContent = label;
            markerContent.style.color = color;
            markerContent.style.borderColor = color;
        } catch (e) {
            markerContent = null;
        }
    }

    try {
        if (gMaps && gMaps.marker && typeof gMaps.marker.AdvancedMarkerElement === 'function') {
            const marker = new gMaps.marker.AdvancedMarkerElement({
                position: p1,
                map: state.map || null,
                content: markerContent,
                title: label
            });
            state.trackMarkers.push(marker);
            return;
        }
    } catch (e) {
        console.warn("AdvancedMarkerElement error, fallback to Marker:", e);
    }

    try {
        if (gMaps && typeof gMaps.Marker === 'function') {
            const marker = new gMaps.Marker({
                position: p1,
                map: state.map || null,
                title: label
            });
            state.trackMarkers.push(marker);
        }
    } catch (e) {
        console.warn("Marker creation failed:", e);
    }
}

export function addTrackMarkerAtDistance(points, targetDist, label, color) {
    const idx = findSegmentIndex(points, targetDist);
    if (idx !== -1 && idx < points.length - 1) {
        addTrackMarker(points[idx], points[idx + 1], label, color);
    }
}

export function applyTrackData(data) {
    if (!data) return;
    state.trackData = data;

    const slider = document.getElementById('distance-slider');
    const params = new URLSearchParams(window.location.search);
    const reportState = (window.KART_CONFIG && window.KART_CONFIG.reportState) || {};
    const xlimParam = params.get('xlim');
    let hasCustomXlim = false;
    if (xlimParam) {
        const parts = xlimParam.split(',');
        if (parts.length === 2) {
            const min = parseFloat(parts[0]);
            const max = parseFloat(parts[1]);
            if (!isNaN(min) && !isNaN(max) && !(min === 0 && max === 100)) {
                state.globalTelemetryXRange = [min, max];
                hasCustomXlim = true;
            }
        }
    } else if (reportState.xlim && Array.isArray(reportState.xlim) && reportState.xlim.length === 2) {
        state.globalTelemetryXRange = [parseFloat(reportState.xlim[0]), parseFloat(reportState.xlim[1])];
        hasCustomXlim = true;
    }
    if (slider && data.lap_length) {
        slider.max = data.lap_length;
        slider.step = 0.01;
        if (!hasCustomXlim && state.sortMode !== 'turn') {
            state.globalTelemetryXRange = [0, data.lap_length];
        }
    }

    let startDist = 0;
    const distParam = params.has('dist') ? params.get('dist') : (reportState.dist !== undefined ? String(reportState.dist) : null);
    if (distParam) {
        const parsedDist = parseFloat(distParam);
        if (!isNaN(parsedDist) && parsedDist >= 0 && parsedDist <= (data.lap_length || Infinity)) {
            startDist = parsedDist;
        }
    }
    state.playbackDistance = startDist;
    state.currentTargetDist = startDist;
    if (slider) {
        slider.value = startDist;
    }
    const display = document.getElementById('distance-display');
    if (display) {
        display.textContent = Math.round(startDist) + 'm';
    }

    const gMaps = getGoogleMaps();
    if (gMaps && typeof gMaps.Polyline === 'function') {
        if (state.distanceMarker && typeof state.distanceMarker.setMap === 'function') {
            state.distanceMarker.setMap(null);
        }
        state.distanceMarker = new gMaps.Polyline({
            path: [],
            geodesic: false,
            strokeColor: '#facc15',
            strokeOpacity: 1.0,
            strokeWeight: 5,
            zIndex: 2000,
            map: state.map || null
        });

        updateDistanceMarker(startDist);
    }

    state.trackMarkers.forEach(m => {
        if (m.setMap) m.setMap(null);
        else m.map = null;
    });
    state.trackMarkers = [];

    const points = data.center_line;
    if (points && points.length >= 2) {
        addTrackMarker(points[0], points[1], 'START', '#3b82f6');

        if (data.sector_end) {
            data.sector_end.forEach((endDist, idx) => {
                if (idx === data.sector_end.length - 1 && Math.abs(endDist - data.lap_length) < 1.0) return;
                addTrackMarkerAtDistance(points, endDist, `S${idx + 2}`, '#f59e0b');
            });
        }

        if (data.turns) {
            const turnSelector = (typeof document !== 'undefined' && typeof document.getElementById === 'function')
                ? document.getElementById('turn-selector')
                : null;
            if (turnSelector && typeof document.createElement === 'function') {
                turnSelector.innerHTML = '';
                data.turns.forEach((turn, idx) => {
                    const opt = document.createElement('option');
                    opt.value = idx;
                    opt.textContent = turn.name || `Turn ${idx + 1}`;
                    turnSelector.appendChild(opt);
                });

                const urlTurn = params.has('turn') ? params.get('turn') : (reportState.turn !== undefined ? String(reportState.turn) : null);
                if (urlTurn !== null) {
                    const turnIdx = parseInt(urlTurn);
                    if (!isNaN(turnIdx) && turnIdx >= 0 && turnIdx < data.turns.length) {
                        turnSelector.value = turnIdx;
                        state.currentTurnIdx = turnIdx;
                    }
                } else if (state.currentTurnIdx !== undefined) {
                    turnSelector.value = state.currentTurnIdx;
                }
            }

            const lapLen = data.lap_length || Infinity;
            const hasSubLapCustomXlim = Boolean(
                hasCustomXlim &&
                state.globalTelemetryXRange &&
                (state.globalTelemetryXRange[0] > 0.5 || state.globalTelemetryXRange[1] < lapLen - 0.5)
            );
            if (state.sortMode === 'turn') {
                const turn = data.turns[state.currentTurnIdx || 0];
                if (turn && !hasCustomXlim) {
                    let rangeEnd = turn.end;
                    const nextTurn = data.turns[(state.currentTurnIdx || 0) + 1];
                    if (nextTurn) {
                        rangeEnd = nextTurn.start;
                    } else if (data.lap_length) {
                        rangeEnd = data.lap_length;
                    }
                    const rangeStart = Math.max(0, turn.start - 20);
                    state.globalTelemetryXRange = [rangeStart, rangeEnd];
                    state._syncLastRange = [rangeStart, rangeEnd];
                }
            }
            if (!state.hasCustomMapSet && state.map) {
                if (hasSubLapCustomXlim) {
                    const [xMin, xMax] = state.globalTelemetryXRange;
                    import('./lap_selection.js').then(ui => {
                        if (typeof ui.focusMapOnRange === 'function') {
                            ui.focusMapOnRange(xMin, xMax);
                        }
                    });
                } else if (state.sortMode === 'turn') {
                    import('./lap_selection.js').then(ui => {
                        ui.focusMapOnTurn(state.currentTurnIdx || 0);
                    });
                }
            }

            data.turns.forEach((turn, idx) => {
                if (turn.start !== undefined && turn.start !== turn.end) {
                    addTrackMarkerAtDistance(points, turn.start, `T${idx + 1}`, '#10b981');
                }
                addTrackMarkerAtDistance(points, turn.end, `T${idx + 1}`, '#10b981');
            });
        } else if (data.turn_end) {
            data.turn_end.forEach((endDist, idx) => {
                if (data.sector_end && data.sector_end.some(s => Math.abs(s - endDist) < 2.0)) return;
                if (Math.abs(endDist - data.lap_length) < 2.0 || endDist < 2.0) return;
                if (data.turn_start && data.turn_start[idx] !== undefined && data.turn_start[idx] !== endDist) {
                    addTrackMarkerAtDistance(points, data.turn_start[idx], `T${idx + 1}`, '#10b981');
                }
                addTrackMarkerAtDistance(points, endDist, `T${idx + 1}`, '#10b981');
            });
        }
    }

    if (state.map && state.map.data) {
        state.map.data.forEach(feature => state.map.data.remove(feature));
        if (data.geojson) {
            state.map.data.addGeoJson(data.geojson);
        }
    }

    updateTrackLimitsVisibility();

    import('./plots_sync.js').then(plots => {
        plots.renderExpandablePlots();
        plots.updateTelemetryPlots(startDist);
    });
    if (state.sortMode === 'turn') {
        import('./lap_selection.js').then(ui => {
            ui.renderLapList();
            ui.updateFastestSelectedLap();
        });
    }
    import('./stats_plots.js').then(stats => stats.renderStatsPlots());
}

let trackDataPromise = null;

export function initTrackMarkers() {
    if (state.trackData) {
        applyTrackData(state.trackData);
        return Promise.resolve(state.trackData);
    }
    if (trackDataPromise) {
        return trackDataPromise.then(data => {
            if (data) applyTrackData(data);
            return data;
        });
    }
    if (!window.KART_CONFIG || !window.KART_CONFIG.getTrackDataUrl) {
        return Promise.resolve(null);
    }
    console.log("Fetching track data for:", window.KART_CONFIG.trackName);
    trackDataPromise = fetch(window.KART_CONFIG.getTrackDataUrl)
        .then(res => res.json())
        .then(data => {
            if (data.error) {
                console.error("Track data error:", data.error);
                return null;
            }
            if (data.center_line && Array.isArray(data.center_line)) {
                data.center_line = data.center_line.map(p => ({
                    ...p,
                    lng: (p.lng !== undefined) ? p.lng : p.lon
                })).sort((a, b) => a.dist - b.dist);
            }
            applyTrackData(data);
            return data;
        })
        .catch(err => {
            console.error("Failed to fetch track data:", err);
            trackDataPromise = null;
            return null;
        });
    return trackDataPromise;
}

export function setDistanceMarkerPosition(targetDist) {
    if (!state.trackData || !state.distanceMarker || !Number.isFinite(targetDist)) return;
    const points = state.trackData.center_line;
    if (!points || points.length < 2) return;

    const idx = findSegmentIndex(points, targetDist);
    let p1, p2;

    if (idx !== -1) {
        p1 = points[idx];
        p2 = points[idx + 1] || points[idx];
    } else if (targetDist >= points[points.length - 1].dist) {
        p1 = points[points.length - 2];
        p2 = points[points.length - 1];
    } else {
        p1 = points[0];
        p2 = points[1];
    }

    if (!p1 || !p2 || p1.dist === undefined || p2.dist === undefined || p1.dist === null || p2.dist === null) {
        return;
    }

    const clampedDist = Math.max(p1.dist, Math.min(p2.dist, targetDist));
    const fraction = (clampedDist - p1.dist) / (p2.dist - p1.dist || 0.0001);
    const pos = safeInterpolate(p1, p2, fraction);

    let h1 = p1.heading;
    let h2 = p2.heading;
    if (h1 === undefined || h2 === undefined) {
        h1 = h2 = safeComputeHeading(p1, p2);
    }

    let diff = h2 - h1;
    while (diff > 180) diff -= 360;
    while (diff < -180) diff += 360;
    const heading = h1 + diff * fraction;
    const halfWidth = 7.5;

    const left = safeComputeOffset(pos, halfWidth, heading - 90);
    const right = safeComputeOffset(pos, halfWidth, heading + 90);

    if (typeof state.distanceMarker.setPath === 'function') {
        state.distanceMarker.setPath([left, right]);
    }
}

let _distanceMarkerRafId = null;
let _pendingDistanceMarkerDist = null;

export function updateDistanceMarker(targetDist) {
    if (!state.trackData || !state.distanceMarker) return;
    state.currentTargetDist = targetDist;
    debouncedUpdateURL();

    const applyMarkerFrame = (dist) => {
        updateCursorOverlays(dist);
        setDistanceMarkerPosition(dist);
    };

    if (typeof requestAnimationFrame === 'function') {
        _pendingDistanceMarkerDist = targetDist;
        if (_distanceMarkerRafId === null) {
            _distanceMarkerRafId = requestAnimationFrame(() => {
                _distanceMarkerRafId = null;
                const d = _pendingDistanceMarkerDist;
                _pendingDistanceMarkerDist = null;
                if (d !== null && d !== undefined) {
                    applyMarkerFrame(d);
                }
            });
        }
    } else {
        applyMarkerFrame(targetDist);
    }

    import('./plots_sync.js').then(plots => {
        plots.updateExpandablePlotsIndicator();
        plots.updateTelemetryPlots(targetDist);
    });
}
