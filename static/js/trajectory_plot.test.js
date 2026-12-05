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
import { TrajectoryPlot } from './trajectory_plot.js';

function createMockElement(tagName = 'div') {
    const children = [];
    const listeners = {};
    const attributes = {};
    let className = '';
    const classList = {
        add: vi.fn(c => { if (!className.includes(c)) className = `${className} ${c}`.trim(); }),
        remove: vi.fn(c => { className = className.replace(new RegExp(`\\b${c}\\b`, 'g'), '').trim(); }),
        toggle: vi.fn(c => { if (className.includes(c)) classList.remove(c); else classList.add(c); }),
        contains: vi.fn(c => className.includes(c))
    };

    return {
        tagName: tagName.toUpperCase(),
        children,
        style: {},
        innerHTML: '',
        textContent: '',
        get className() { return className; },
        set className(v) { className = String(v); },
        classList,
        setAttribute(k, v) { attributes[k] = String(v); },
        getAttribute(k) { return attributes[k]; },
        appendChild(child) {
            children.push(child);
            return child;
        },
        querySelectorAll(selector) {
            const results = [];
            const walk = (el) => {
                if (!el || !el.children) return;
                for (const c of el.children) {
                    if (selector.startsWith('.') && c.className.split(/\s+/).includes(selector.slice(1))) results.push(c);
                    walk(c);
                }
            };
            walk(this);
            return results;
        },
        querySelector(selector) {
            const res = this.querySelectorAll(selector);
            return res.length > 0 ? res[0] : null;
        },
        addEventListener(evt, fn) {
            listeners[evt] = listeners[evt] || [];
            listeners[evt].push(fn);
        },
        getBoundingClientRect() {
            return { left: 0, top: 0, width: 400, height: 400 };
        },
        outerHTML: `<${tagName}></${tagName}>`
    };
}

function setupGoogleMapsStub() {
    global.google = {
        maps: {
            Map: vi.fn().mockImplementation(function() {
                return {
                    fitBounds: vi.fn(),
                    setMapTypeId: vi.fn(),
                    mapTypes: { set: vi.fn() },
                    data: { setStyle: vi.fn(), addGeoJson: vi.fn(), setMap: vi.fn() }
                };
            }),
            Polyline: vi.fn().mockImplementation(function() {
                return { setOptions: vi.fn(), setMap: vi.fn() };
            }),
            Marker: vi.fn().mockImplementation(function() {
                return { addListener: vi.fn() };
            }),
            InfoWindow: vi.fn().mockImplementation(function() { return {}; }),
            LatLngBounds: vi.fn().mockImplementation(function() {
                return { extend: vi.fn(), isEmpty: vi.fn().mockReturnValue(false) };
            }),
            Size: vi.fn().mockImplementation(function(w, h) { return { width: w, height: h }; })
        }
    };
}

describe('TrajectoryPlot.js', () => {
    let mockContainer;

    const mockTelemetryData = {
        session_id: 'test_session_01',
        track: 'Lydd',
        date: '2026-07-12',
        laps: [
            {
                lap_num: 1,
                lap_time: '0:44.100',
                points: [
                    { x: 0.745, y: 51.347, dist: 0, time: 0, speed: 50 },
                    { x: 0.746, y: 51.347, dist: 50, time: 10, speed: 60 },
                    { x: 0.746, y: 51.348, dist: 100, time: 20, speed: 70 },
                    { x: 0.745, y: 51.348, dist: 150, time: 30, speed: 55 },
                    { x: 0.745, y: 51.347, dist: 200, time: 40, speed: 50 }
                ]
            },
            {
                lap_num: 2,
                lap_time: '0:43.500',
                points: [
                    { x: 0.745, y: 51.347, dist: 0, time: 0, speed: 52 },
                    { x: 0.746, y: 51.347, dist: 50, time: 9.8, speed: 62 },
                    { x: 0.746, y: 51.348, dist: 100, time: 19.5, speed: 72 },
                    { x: 0.745, y: 51.348, dist: 150, time: 29.2, speed: 58 },
                    { x: 0.745, y: 51.347, dist: 200, time: 39.0, speed: 52 }
                ]
            }
        ]
    };

    beforeEach(() => {
        mockContainer = createMockElement('div');
        vi.stubGlobal('document', {
            querySelector: vi.fn((selector) => (selector === '#plot-container' ? mockContainer : null)),
            createElement: vi.fn((tagName) => createMockElement(tagName)),
            addEventListener: vi.fn()
        });
        setupGoogleMapsStub();
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        delete global.google;
    });

    it('rejects missing container selector and renders pre-loaded data with 600px default height', async () => {
        await expect(TrajectoryPlot.render('#non-existent-id')).rejects.toThrow(
            'TrajectoryPlot container not found: #non-existent-id'
        );

        const plot = await TrajectoryPlot.render(mockContainer, {
            data: mockTelemetryData,
            laps: [1, 2],
            color_mode: 'lap'
        });
        expect(plot.map).not.toBeNull();
        expect(plot.options.height).toBe('600px');
        expect(global.google.maps.Map).toHaveBeenCalledTimes(1);
        expect(global.google.maps.Polyline).toHaveBeenCalledTimes(2);
        expect(mockContainer.querySelector('.trajectory-legend')).not.toBeNull();
    });

    it('supports start_m/end_m and start/end crop ranges while drawing full lap polylines', async () => {
        for (const cropOpts of [{ start_m: 50, end_m: 150, color_mode: 'lap' }, { start: 50, end: 150 }]) {
            const plot = await TrajectoryPlot.render(mockContainer, {
                data: mockTelemetryData,
                laps: [1],
                ...cropOpts
            });
            const croppedPoints = plot._cropPoints(mockTelemetryData.laps[0].points);
            expect(croppedPoints.map(p => p.dist)).toEqual([50, 100, 150]);
            expect(plot.lapPolylines[1]).toHaveLength(cropOpts.color_mode === 'lap' ? 1 : 4);
        }
    });

    it('renders and dynamically updates custom markers', async () => {
        const plot = await TrajectoryPlot.render(mockContainer, {
            data: mockTelemetryData,
            laps: [1],
            markers: [
                { time: 10.0, label: 'Apex T1', color: '#ff5252', description: 'Maximum G-force' },
                { distance_m: 150, label: 'Brake Point', color: '#38bdf8' },
                { distance_m: 100, label: 'Apex T2' }
            ]
        });
        expect(global.google.maps.Marker).toHaveBeenCalledTimes(3);
        expect(plot.options.markers[0].label).toBe('Apex T1');

        plot.updateMarkers([{ time: 20.0, label: 'Updated Marker', color: '#10b981' }]);
        expect(plot.options.markers[0].label).toBe('Updated Marker');
    });

    it('supports segment color modes, map types, and dynamic color/hover updates', async () => {
        for (const mode of ['pedals', 'accel', 'speed', 'delta_t']) {
            global.google.maps.Polyline.mockClear();
            const plot = await TrajectoryPlot.render(mockContainer, {
                data: mockTelemetryData,
                laps: [1, 2],
                color_mode: mode
            });
            expect(plot.options.color_mode).toBe(mode);
            expect(global.google.maps.Polyline).toHaveBeenCalledTimes(8);
        }

        const plot = await TrajectoryPlot.render(mockContainer, {
            data: mockTelemetryData,
            laps: [1, 2],
            color_mode: 'lap'
        });

        plot.setMapType('kartsim');
        expect(plot.currentMapType).toBe('kartsim');
        expect(plot.map.setMapTypeId).toHaveBeenCalledWith('solid_dark');
        expect(plot.map.data.setMap).toHaveBeenCalledWith(plot.map);

        plot.setMapType('satellite');
        expect(plot.currentMapType).toBe('satellite');
        expect(plot.map.setMapTypeId).toHaveBeenCalledWith('satellite');
        expect(plot.map.data.setMap).toHaveBeenCalledWith(null);

        plot.setMapType('hybrid');
        expect(plot.currentMapType).toBe('hybrid');
        expect(plot.map.data.setMap).toHaveBeenCalledWith(plot.map);

        plot.highlightLap(1, true);
        expect(plot.lapPolylines[1][0].polyline.setOptions).toHaveBeenCalledWith(
            expect.objectContaining({ strokeWeight: 8, strokeOpacity: 1.0, zIndex: 1000 })
        );
        expect(plot.lapPolylines[2][0].polyline.setOptions).toHaveBeenCalledWith(
            expect.objectContaining({ strokeWeight: 2.5, strokeOpacity: 0.35, zIndex: 1 })
        );
        plot.highlightLap(1, false);
        expect(plot.lapPolylines[1][0].polyline.setOptions).toHaveBeenCalledWith(
            expect.objectContaining({ strokeWeight: 4, strokeOpacity: 0.95 })
        );

        plot.setColorMode('delta_t');
        expect(plot.currentColorMode).toBe('delta_t');
        expect(plot.polylines).toHaveLength(8);
        plot.setColorMode('time');
        expect(plot.currentColorMode).toBe('time');
    });

    it('resolves explicit and multi-session reference_lap specifications', async () => {
        const single = await TrajectoryPlot.render(mockContainer, {
            data: mockTelemetryData,
            laps: [1, 2],
            color_mode: 'delta_t',
            reference_lap: 2
        });
        expect(single.lapPolylines[2].length).toBeGreaterThan(0);

        const multiSessionData = [
            {
                session_id: 'session_A',
                date: '2026-08-02',
                track: 'Llandow',
                lap: 5,
                points: [
                    { x: -3.496, y: 51.434, dist: 0, time: 0, speed: 20 },
                    { x: -3.497, y: 51.435, dist: 50, time: 2.5, speed: 20 }
                ]
            },
            {
                session_id: 'session_B',
                date: '2026-08-02',
                track: 'Llandow',
                lap: 5,
                points: [
                    { x: -3.496, y: 51.434, dist: 0, time: 0, speed: 20 },
                    { x: -3.497, y: 51.435, dist: 50, time: 2.4, speed: 21 }
                ]
            }
        ];

        const pTuple = await TrajectoryPlot.render(mockContainer, {
            data: multiSessionData,
            color_mode: 'delta_t',
            reference_lap: ['2026-08-02', 'Llandow', 'session_B', 5]
        });
        expect(pTuple._resolveReferenceLap()).toMatchObject({ session_id: 'session_B', lap_num: 5 });

        const pObj = await TrajectoryPlot.render(mockContainer, {
            data: multiSessionData,
            color_mode: 'delta_t',
            reference_lap: { session_id: 'session_A', lap: 5 }
        });
        expect(pObj._resolveReferenceLap()).toMatchObject({ session_id: 'session_A', lap_num: 5 });

        const pDefault = await TrajectoryPlot.render(mockContainer, {
            data: multiSessionData,
            color_mode: 'delta_t'
        });
        expect(pDefault._resolveReferenceLap().session_id).toBe('session_A');
    });
});
