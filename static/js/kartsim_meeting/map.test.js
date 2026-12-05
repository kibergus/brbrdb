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
import {
    addTrackMarker,
    addTrackMarkerAtDistance,
    initTrackMarkers,
    clearLapPolylines,
    calculateSegmentColor,
    setTrajectoryColorMode,
    loadBaseColumnsForSessions,
    hasBrakeChannel,
    loadTrackPoints,
    LAP_PALETTE,
    matchesRequestedLap,
    createLapPolylines,
    setDistanceMarkerPosition
} from './map.js';

function createMockElement(tagName = 'div') {
    const attributes = {};
    const el = {
        tagName: tagName.toUpperCase(),
        children: [],
        style: {},
        classList: {
            add: vi.fn(),
            remove: vi.fn(),
            toggle: vi.fn(),
            contains: vi.fn().mockReturnValue(false)
        },
        innerHTML: '',
        textContent: '',
        className: '',
        setAttribute(k, v) { attributes[k] = String(v); },
        getAttribute(k) { return attributes[k]; },
        appendChild(child) {
            el.children.push(child);
            return child;
        },
        querySelector: vi.fn(() => createMockElement('div')),
        querySelectorAll: vi.fn(() => [])
    };
    return el;
}

function makeGoogleMapsMock() {
    return {
        maps: {
            Size: function (w, h) { this.width = w; this.height = h; },
            LatLng: function (lat, lng) { this.lat = lat; this.lng = lng; },
            LatLngBounds: function () {
                this.isEmpty = () => true;
                this.extend = () => {};
            },
            Map: function () {
                this.addListener = () => {};
                this.mapTypes = new Map();
                this.controls = { [1]: [], [2]: [] };
                this.data = {
                    setMap: () => {},
                    setStyle: () => {},
                    forEach: () => {},
                    remove: () => {},
                    addGeoJson: () => {}
                };
            },
            SymbolPath: { CIRCLE: 1 },
            ControlPosition: { TOP_LEFT: 1, TOP_RIGHT: 2 },
            Polyline: function (opts) {
                this.opts = opts;
                this.setMap = (m) => { this.map = m; };
                this.setPath = (p) => { this.path = p; };
                this.setOptions = (o) => { Object.assign(this.opts, o); };
            },
            marker: {
                AdvancedMarkerElement: function (opts) {
                    this.opts = opts;
                    this.setMap = (m) => { this.map = m; };
                }
            },
            geometry: {
                spherical: {
                    computeHeading: () => 45,
                    computeOffset: (p) => ({ lat: (p.lat || 0) + 0.001, lng: (p.lng || 0) + 0.001 }),
                    interpolate: (from) => ({ lat: from.lat, lng: from.lng })
                }
            }
        }
    };
}

function makeChannelBuffer(val) {
    const deltas = new Int16Array([0]);
    const buffer = new ArrayBuffer(20 + deltas.byteLength);
    const view = new DataView(buffer);
    view.setFloat64(0, val, true);
    view.setFloat64(8, 1.0, true);
    view.setUint32(16, deltas.length, true);
    new Int16Array(buffer, 20, deltas.length).set(deltas);
    return buffer;
}

function makeTelemetryFetchMock(sessions) {
    return vi.fn().mockImplementation((url) => {
        const urlStr = String(url);
        if (urlStr.includes('/api/telemetry/channel')) {
            return Promise.resolve({
                ok: true,
                status: 200,
                arrayBuffer: () => Promise.resolve(new ArrayBuffer(16))
            });
        }
        if (urlStr.includes('/api/telemetry') || urlStr.includes('getTrackPointsUrl')) {
            return Promise.resolve({
                ok: true,
                status: 200,
                json: () => Promise.resolve(sessions)
            });
        }
        return Promise.resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve({ center_line: [], turns: [] })
        });
    });
}

function resetMapState(gm) {
    state.map = new gm.maps.Map();
    state.trackMarkers = [];
    state.lapPolylines = {};
    state.lapDataLookup = {};
    state.lapColorsForId = {};
    state.allSessionsData = [];
    state.laps = [];
    state.trajectoryColorMode = 'pedals';
    state.activeTab = 'map';
    state.sortMode = 'time';
    state.currentTurnIdx = 0;
    state.distanceMarker = null;
    state.trackData = null;
    state.fastestGroupALap = null;
    state.fastestGroupALapId = null;
    state.fastestSelectedLap = null;
    state.fastestSelectedLapId = null;
}

describe('map.js', () => {
    let gm;

    beforeEach(() => {
        gm = makeGoogleMapsMock();
        vi.stubGlobal('Plotly', { react: vi.fn(), Plots: { resize: vi.fn() } });
        vi.stubGlobal('google', gm);
        vi.stubGlobal('document', {
            getElementById: vi.fn(() => createMockElement('div')),
            querySelectorAll: vi.fn(() => []),
            createElement: vi.fn((tag) => createMockElement(tag))
        });
        vi.stubGlobal('window', {
            location: { origin: 'http://localhost', search: '' },
            KART_CONFIG: {
                trackName: 'Rissington 2026',
                getTrackDataUrl: '/api/track_data?track=Rissington%202026',
                getTrackPointsUrl: 'http://localhost/api/telemetry'
            }
        });
        resetMapState(gm);
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        resetMapState(gm);
    });

    describe('track markers and polylines', () => {
        it('adds track markers directly and at a specified distance along points', () => {
            addTrackMarker({ lat: 51.86, lng: -1.68 }, { lat: 51.87, lng: -1.69 }, 'T1', '#10b981');
            expect(state.trackMarkers).toHaveLength(2);
            expect(state.trackMarkers[0].opts.strokeColor).toBe('#10b981');
            expect(state.trackMarkers[1].opts.title).toBe('T1');
            expect(state.trackMarkers[1].opts.content.textContent).toBe('T1');

            state.trackMarkers = [];
            addTrackMarkerAtDistance([
                { dist: 0, lat: 51.86, lng: -1.68 },
                { dist: 100, lat: 51.87, lng: -1.69 },
                { dist: 200, lat: 51.88, lng: -1.70 }
            ], 50, 'T1', '#10b981');
            expect(state.trackMarkers).toHaveLength(2);
            expect(state.trackMarkers[1].opts.title).toBe('T1');
        });

        it('places markers at start AND end of turns in initTrackMarkers', async () => {
            vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
                json: async () => ({
                    lap_length: 1000,
                    center_line: [
                        { dist: 0, lat: 51.86, lon: -1.68 },
                        { dist: 50, lat: 51.861, lon: -1.681 },
                        { dist: 100, lat: 51.862, lon: -1.682 },
                        { dist: 400, lat: 51.865, lon: -1.685 },
                        { dist: 600, lat: 51.867, lon: -1.687 }
                    ],
                    turns: [
                        { name: 'Elbow', start: 50, end: 100 },
                        { name: 'Esses', start: 400, end: 600 }
                    ]
                })
            }));

            initTrackMarkers();
            await new Promise(resolve => setTimeout(resolve, 50));

            const turnMarkerTitles = state.trackMarkers
                .filter(m => m.opts?.title?.startsWith('T'))
                .map(m => m.opts.title);
            expect(turnMarkerTitles).toEqual(['T1', 'T1', 'T2', 'T2']);
        });

        it('clears existing lap polylines and merges contiguous same-color segments in createLapPolylines', () => {
            const p1 = { setMap: vi.fn() };
            const p2 = { setMap: vi.fn() };
            state.lapPolylines = { 'session-1-1': [p1], 'session-1-2': [p2] };
            clearLapPolylines();
            expect(p1.setMap).toHaveBeenCalledWith(null);
            expect(p2.setMap).toHaveBeenCalledWith(null);
            expect(state.lapPolylines).toEqual({});

            state.trajectoryColorMode = 'pedals';
            state.globalMaxSpeed = 100;
            state.lapDataLookup = {
                'lap-merge': {
                    points: [
                        { throttle: 100, brake: 0 },
                        { throttle: 100, brake: 0 },
                        { throttle: 100, brake: 0 },
                        { throttle: 0, brake: 100 },
                        { throttle: 0, brake: 100 }
                    ]
                }
            };

            createLapPolylines('lap-merge');
            const polylines = state.lapPolylines['lap-merge'];
            expect(polylines[0].opts.path).toHaveLength(4);
            expect(polylines[1].opts.path).toHaveLength(2);
            expect(polylines[polylines.length - 1].opts.strokeOpacity).toBe(0.0);
            expect(polylines[polylines.length - 1].opts.path).toHaveLength(5);
        });
    });

    describe('calculateSegmentColor & setTrajectoryColorMode', () => {
        it('calculates colors for pedals, speed, accel, gforce_lon, gforce_lat, and lap modes', () => {
            expect(calculateSegmentColor({ brake: 80, throttle: 0 }, 'lap-1', 'pedals')).toContain('rgb(255,');
            expect(calculateSegmentColor({ brake: 0, throttle: 100 }, 'lap-1', 'pedals')).toContain('255,');
            expect(calculateSegmentColor({ brake: 0, throttle: 0 }, 'lap-1', 'pedals')).toBe('#ffffff');

            expect(calculateSegmentColor({ speed: 0 }, 'lap-1', 'speed', 100)).toBe('rgb(40, 20, 180)');
            expect(calculateSegmentColor({ speed: 100 }, 'lap-1', 'speed', 100)).toBe('rgb(0, 255, 80)');

            expect(calculateSegmentColor({ acceleration: -4 }, 'lap-1', 'accel')).toBe('rgb(255, 0, 0)');
            expect(calculateSegmentColor({ acceleration: 2.5 }, 'lap-1', 'accel')).toBe('rgb(0, 255, 0)');
            expect(calculateSegmentColor({ acceleration: 0 }, 'lap-1', 'accel')).toBe('#ffffff');

            expect(calculateSegmentColor({ gx: -1.5 }, 'lap-1', 'gforce_lon')).toBe('rgb(255, 0, 0)');
            expect(calculateSegmentColor({ gx: 1.0 }, 'lap-1', 'gforce_lon')).toBe('rgb(0, 255, 0)');
            expect(calculateSegmentColor({ gx: 0 }, 'lap-1', 'gforce_lon')).toBe('#ffffff');

            expect(calculateSegmentColor({ gy: -1.5 }, 'lap-1', 'gforce_lat')).toBe('rgb(0, 0, 255)');
            expect(calculateSegmentColor({ gy: 1.5 }, 'lap-1', 'gforce_lat')).toBe('rgb(255, 0, 0)');
            expect(calculateSegmentColor({ gy: 0 }, 'lap-1', 'gforce_lat')).toBe('#ffffff');

            state.lapColorsForId['lap-1'] = LAP_PALETTE[2];
            expect(calculateSegmentColor({}, 'lap-1', 'lap')).toBe(LAP_PALETTE[2]);
        });

        it('calculates delta_t colors and prioritizes Group A reference over a faster Group B lap', () => {
            const refLap = {
                lapId: 'lap-ref',
                lap_time: '1:00.000',
                points: [
                    { dist: 0, time: 0, speed: 100 },
                    { dist: 100, time: 5, speed: 100 },
                    { dist: 200, time: 10, speed: 100 }
                ]
            };
            const otherLap = {
                lapId: 'lap-other',
                lap_time: '1:01.000',
                points: [
                    { dist: 0, time: 100, speed: 100 },
                    { dist: 100, time: 105, speed: 100 },
                    { dist: 200, time: 111, speed: 80 }
                ]
            };
            const fastLap = {
                lapId: 'lap-fast',
                lap_time: '59.000',
                points: [
                    { dist: 0, time: 0, speed: 125 },
                    { dist: 100, time: 4, speed: 125 }
                ]
            };
            state.fastestSelectedLap = refLap;
            state.fastestSelectedLapId = 'lap-ref';
            state.fastestGroupALap = refLap;
            state.fastestGroupALapId = 'lap-ref';
            state.lapDataLookup = { 'lap-ref': refLap, 'lap-other': otherLap, 'lap-fast': fastLap };

            expect(calculateSegmentColor({ dist: 50, time: 2.5, speed: 100 }, 'lap-ref', 'delta_t')).toBe('#ffffff');
            expect(calculateSegmentColor({ dist: 50, time: 102.5, speed: 100 }, 'lap-other', 'delta_t')).toBe('rgb(255, 255, 0)');
            expect(calculateSegmentColor({ dist: 150, time: 108, speed: 80 }, 'lap-other', 'delta_t')).toBe('rgb(255, 19, 0)');
            expect(calculateSegmentColor({ dist: 50, time: 2, speed: 125 }, 'lap-fast', 'delta_t')).toBe('rgb(19, 255, 0)');

            // Group A reference beats faster Group B lap as delta reference
            const groupALap = {
                lapId: 'lap-group-a',
                lap_time: '1:02.000',
                points: [{ dist: 0, time: 0, speed: 90 }, { dist: 100, time: 5, speed: 90 }]
            };
            const fasterGroupBLap = {
                lapId: 'lap-group-b',
                lap_time: '1:00.000',
                points: [{ dist: 0, time: 0, speed: 100 }, { dist: 100, time: 4.5, speed: 100 }]
            };
            state.fastestGroupALap = groupALap;
            state.fastestGroupALapId = 'lap-group-a';
            state.fastestSelectedLap = fasterGroupBLap;
            state.fastestSelectedLapId = 'lap-group-b';
            state.lapDataLookup = { 'lap-group-a': groupALap, 'lap-group-b': fasterGroupBLap };

            expect(calculateSegmentColor({ dist: 100, time: 5, speed: 90 }, 'lap-group-a', 'delta_t')).toBe('#ffffff');
            expect(calculateSegmentColor({ dist: 100, time: 4.5, speed: 100 }, 'lap-group-b', 'delta_t')).toBe('rgb(77, 255, 0)');
        });

        it('calculates time mode colors for overall lap time and turn time sort modes', () => {
            state.sortMode = 'time';
            state.groupASelection = new Set(['lap-1', 'lap-2', 'lap-3']);
            state.groupBSelection = new Set();
            state.lapDataLookup = {
                'lap-1': { lapId: 'lap-1', lap_time: '58.000', points: [{ dist: 0 }] },
                'lap-2': { lapId: 'lap-2', lap_time: '59.000', points: [{ dist: 0 }] },
                'lap-3': { lapId: 'lap-3', lap_time: '1:00.000', points: [{ dist: 0 }] }
            };
            expect(calculateSegmentColor({}, 'lap-1', 'time')).toBe('rgb(0, 255, 0)');
            expect(calculateSegmentColor({}, 'lap-2', 'time')).toBe('rgb(255, 255, 0)');
            expect(calculateSegmentColor({}, 'lap-3', 'time')).toBe('rgb(255, 0, 0)');

            state.sortMode = 'turn';
            state.currentTurnIdx = 1;
            state.lapDataLookup = {
                'lap-1': { lapId: 'lap-1', turn_times: [5.0, 3.0], points: [{ dist: 0 }] },
                'lap-2': { lapId: 'lap-2', turn_times: [5.0, 3.5], points: [{ dist: 0 }] },
                'lap-3': { lapId: 'lap-3', turn_times: [5.0, 4.0], points: [{ dist: 0 }] }
            };
            expect(calculateSegmentColor({}, 'lap-1', 'time')).toBe('rgb(0, 255, 0)');
            expect(calculateSegmentColor({}, 'lap-2', 'time')).toBe('rgb(255, 255, 0)');
            expect(calculateSegmentColor({}, 'lap-3', 'time')).toBe('rgb(255, 0, 0)');
        });

        it('updates state.trajectoryColorMode and polyline colors/zIndex in setTrajectoryColorMode', () => {
            const poly1 = new google.maps.Polyline({ strokeColor: '#ffffff', zIndex: 1 });
            const poly2 = new google.maps.Polyline({ strokeColor: '#ffffff', zIndex: 1 });
            state.fastestGroupALapId = 's1-1';
            state.fastestSelectedLapId = 's1-1';
            state.lapPolylines = { 's1-1': [poly1], 's1-2': [poly2] };
            state.lapDataLookup = {
                's1-1': { points: [{ speed: 0 }, { speed: 10 }] },
                's1-2': { points: [{ speed: 0 }, { speed: 10 }] }
            };
            state.fastestGroupALap = state.lapDataLookup['s1-1'];
            state.globalMaxSpeed = 100;

            setTrajectoryColorMode('speed');
            expect(state.trajectoryColorMode).toBe('speed');
            expect(poly1.opts.strokeColor).toBe('rgb(40, 20, 180)');
            expect(poly1.opts.zIndex).toBe(1);

            setTrajectoryColorMode('delta_t');
            expect(state.trajectoryColorMode).toBe('delta_t');
            expect(poly1.opts.zIndex).toBe(1);
            expect(poly2.opts.zIndex).toBe(5);

            setTrajectoryColorMode('time');
            expect(state.trajectoryColorMode).toBe('time');
            expect(poly1.opts.strokeOpacity).toBe(0.45);
            expect(poly1.opts.strokeWeight).toBe(2);
            expect(poly1.opts.zIndex).toBe(1);
        });
    });

    describe('channel loading, track points initialization, matching, and marker cursor', () => {
        it('detects brake channel presence and maps GForceLon/GForceLat to gx/gy', async () => {
            expect(hasBrakeChannel([{ columns: ['Time', 'Speed', 'Brake'] }])).toBe(true);
            expect(hasBrakeChannel([])).toBe(false);
            expect(hasBrakeChannel([{ columns: ['Time', 'Latitude', 'Longitude', 'Speed', 'GForceLat', 'GForceLon'] }])).toBe(false);
            expect(hasBrakeChannel([{ columns: [] }])).toBe(false);
            expect(hasBrakeChannel([{}])).toBe(false);

            vi.stubGlobal('fetch', vi.fn((url) => {
                const urlStr = String(url);
                const val = urlStr.includes('GForceLon') ? 1.2 : (urlStr.includes('GForceLat') ? 0.8 : 0.0);
                return Promise.resolve({ ok: true, arrayBuffer: () => Promise.resolve(makeChannelBuffer(val)) });
            }));

            const session = {
                session_id: 's1',
                columns: ['Time', 'Latitude', 'Longitude', 'Speed', 'GForceLat', 'GForceLon'],
                laps: [{ lap: 1, start_idx: 0, end_idx: 0 }]
            };
            state.laps = [{ session_id: 's1', lap: 1 }];
            await loadBaseColumnsForSessions([session]);
            expect(session.laps[0].points[0].gx).toBe(1.2);
            expect(session.laps[0].points[0].gy).toBe(0.8);
        });

        it('defaults loadTrackPoints to accel mode when no brake channel exists', async () => {
            const currentLabel = createMockElement();
            const dropItemPedals = createMockElement();
            dropItemPedals.setAttribute('data-mode', 'pedals');
            const dropItemAccel = createMockElement();
            dropItemAccel.setAttribute('data-mode', 'accel');

            vi.stubGlobal('document', {
                getElementById: vi.fn((id) => (id === 'traj-color-current-label' ? currentLabel : createMockElement())),
                querySelectorAll: vi.fn((sel) => (sel.includes('traj-color-menu') ? [dropItemPedals, dropItemAccel] : [])),
                createElement: vi.fn((tag) => createMockElement(tag))
            });
            vi.stubGlobal('fetch', makeTelemetryFetchMock([{
                session_id: 's1',
                columns: ['Time', 'Latitude', 'Longitude', 'Speed'],
                laps: [{ lap_num: 1, lap_time: '45.000', start_idx: 0, end_idx: 1 }]
            }]));

            state.trajectoryColorMode = 'pedals';
            await loadTrackPoints();
            await new Promise(resolve => setTimeout(resolve, 25));
            expect(state.trajectoryColorMode).toBe('accel');
            expect(currentLabel.textContent).toBe('Accel');
        });

        it('initializes Group A with fastest laps and Group B with 75% stats laps by default in loadTrackPoints', async () => {
            const makeLaps = (tensPrefix) => Array.from({ length: 10 }, (_, idx) => {
                const i = idx + 1;
                return { lap_num: i, lap_time: `4${i < 10 ? `${tensPrefix}.${i}` : `${tensPrefix + 1}.0`}`, start_idx: 0, end_idx: 1 };
            });

            vi.stubGlobal('fetch', makeTelemetryFetchMock([
                { session_id: 's1', columns: ['Time', 'Latitude', 'Longitude', 'Speed'], laps: makeLaps(0) },
                { session_id: 's2', columns: ['Time', 'Latitude', 'Longitude', 'Speed'], laps: makeLaps(1) }
            ]));

            await loadTrackPoints();
            await new Promise(resolve => setTimeout(resolve, 25));

            expect(state.groups).toEqual(['A', 'B']);
            expect(state.groupSelectionsMap.A.size).toBe(3);
            expect(state.groupSelectionsMap.B.size).toBe(0);
            expect(state.isGroupVisible('A', 'map')).toBe(true);
            expect(state.isGroupVisible('B', 'map')).toBe(false);

            expect(state.groupSelectionsStats.A.size).toBe(8);
            expect(state.groupSelectionsStats.B.size).toBe(8);
            expect(state.isGroupVisible('A', 'stats')).toBe(true);
            expect(state.isGroupVisible('B', 'stats')).toBe(true);

            state.activeTab = 'map';
            expect(state.groupSelections.A.size).toBe(3);
            state.activeTab = 'stats';
            expect(state.groupSelections.A.size).toBe(8);
        });

        it('matches requested laps across index notations without false prefix/suffix hits', () => {
            const session0 = { session_id: 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b' };
            const session1 = { session_id: 'club100_south/cadet_lw/2026-09-12/Lydd/11_02_practice' };
            state.allSessionsData = [session0, session1];

            expect(matchesRequestedLap(new Set(['0_4']), 'id0-4', session0, { lap_num: 4 }, 0)).toBe(true);
            expect(matchesRequestedLap(new Set(['0_4']), 'id1-4', session1, { lap_num: 4 }, 1)).toBe(false);
            expect(matchesRequestedLap(new Set(['0_4']), 'id1-2', session1, { lap_num: 2 }, 1)).toBe(false);

            expect(matchesRequestedLap(new Set(['1_2']), 'id0-4', session0, { lap_num: 4 })).toBe(false);
            expect(matchesRequestedLap(new Set(['1_2']), 'id1-2', session1, { lap_num: 2 })).toBe(true);

            expect(matchesRequestedLap(new Set(['1-2']), 'id1-2', session1, { lap_num: 2 })).toBe(true);
            expect(matchesRequestedLap(new Set(['1-2']), 'id0-4', session0, { lap_num: 4 })).toBe(false);
            expect(matchesRequestedLap(new Set(['id0-4']), 'id0-4', session0, { lap_num: 4 })).toBe(true);

            const reqA = new Set(['0_13']);
            expect(matchesRequestedLap(reqA, 'id0-13', session0, { lap_num: 13 }, 0)).toBe(true);
            expect(matchesRequestedLap(reqA, 'id0-0', session0, { lap_num: 0 }, 0)).toBe(false);
            expect(matchesRequestedLap(reqA, 'id1-0', session1, { lap_num: 0 }, 1)).toBe(false);
            expect(matchesRequestedLap(reqA, 'id1-13', session1, { lap_num: 13 }, 1)).toBe(false);

            const reqB = new Set(['1_11']);
            expect(matchesRequestedLap(reqB, 'id1-11', session1, { lap_num: 11 }, 1)).toBe(true);
            expect(matchesRequestedLap(reqB, 'id1-1', session1, { lap_num: 1 }, 1)).toBe(false);
            expect(matchesRequestedLap(reqB, 'id0-1', session0, { lap_num: 1 }, 0)).toBe(false);
            expect(matchesRequestedLap(reqB, 'id0-11', session0, { lap_num: 11 }, 0)).toBe(false);
        });

        it('updates distanceMarker path without mutating currentTargetDist and clamps out-of-range inputs', () => {
            state.currentTargetDist = 42;
            state.trackData = {
                lap_length: 200,
                center_line: [
                    { dist: 0, lat: 51.0, lng: -1.0, heading: 0 },
                    { dist: 100, lat: 51.001, lng: -1.001, heading: 0 },
                    { dist: 200, lat: 51.002, lng: -1.002, heading: 0 }
                ]
            };
            const setPath = vi.fn();
            state.distanceMarker = { setPath };
            const interpolateSpy = vi.spyOn(gm.maps.geometry.spherical, 'interpolate');

            setDistanceMarkerPosition(150);
            expect(setPath).toHaveBeenCalledTimes(1);
            expect(setPath.mock.calls[0][0]).toHaveLength(2);
            expect(state.currentTargetDist).toBe(42);

            setDistanceMarkerPosition(-50);
            expect(interpolateSpy).toHaveBeenLastCalledWith(
                expect.objectContaining({ lat: 51.0 }),
                expect.objectContaining({ lat: 51.001 }),
                0
            );

            setDistanceMarkerPosition(350);
            expect(interpolateSpy).toHaveBeenLastCalledWith(
                expect.objectContaining({ lat: 51.001 }),
                expect.objectContaining({ lat: 51.002 }),
                1
            );
        });
    });
});
