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

import { describe, it, expect, vi } from 'vitest';
import {
    getMedian,
    parseLapTime,
    formatLapTime,
    getPercentile,
    getSteeringTicks,
    attachSmoothWheelZoom
} from './utils';

function makeWheelEvent(overrides = {}) {
    return {
        preventDefault: vi.fn(),
        stopPropagation: vi.fn(),
        deltaY: -120,
        deltaMode: 0,
        clientX: 400,
        clientY: 300,
        ...overrides
    };
}

describe('utils.js', () => {
    it('computes medians and percentiles cleanly', () => {
        expect(getMedian([1, 5, 2])).toBe(2);
        expect(getMedian([1, 2, 3, 4])).toBe(2.5);
        expect(getMedian([])).toBeNull();

        const arr = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];
        expect(getPercentile(arr, 90)).toBeCloseTo(9.1);
        expect(getPercentile(arr, 0)).toBe(1);
        expect(getPercentile(arr, 100)).toBe(10);
        expect(getPercentile([1, 2, 3], -10)).toBe(1);
        expect(getPercentile([1, 2, 3], 150)).toBe(3);
        expect(getPercentile([5], 50)).toBe(5);
        expect(getPercentile([], 90)).toBeNull();
    });

    it('parses and formats lap times', () => {
        expect(parseLapTime('1:04.500')).toBe(64.5);
        expect(parseLapTime('45.123')).toBe(45.123);
        expect(parseLapTime(45.5)).toBe(45.5);
        expect(parseLapTime(0)).toBe(0);
        expect(parseLapTime('')).toBe(999999);
        expect(parseLapTime('bad')).toBe(999999);

        expect(formatLapTime(0)).toBe('-');
        expect(formatLapTime(-5)).toBe('-');
        expect(formatLapTime(NaN)).toBe('-');
        expect(formatLapTime(Infinity)).toBe('-');
        expect(formatLapTime(45.5)).toBe('45.500');
        expect(formatLapTime(59.9999)).toBe('1:00.000');
        expect(formatLapTime(119.9999)).toBe('2:00.000');
        expect(formatLapTime(64.532)).toBe('1:04.532');
        expect(formatLapTime(65)).toBe('1:05.000');
    });

    describe('getSteeringTicks', () => {
        it('formats symmetric, asymmetric, and non-finite steering ranges', () => {
            expect(getSteeringTicks(-30, 30)).toEqual({
                tickvals: [-30, -20, -10, 0, 10, 20, 30],
                ticktext: ['30 R', '20 R', '10 R', '0', '10 L', '20 L', '30 L']
            });
            expect(getSteeringTicks(30, -30)).toEqual(getSteeringTicks(-30, 30));

            const asym = getSteeringTicks(-15, 45);
            expect(asym.ticktext[asym.tickvals.indexOf(-20)]).toBe('20 R');
            expect(asym.ticktext[asym.tickvals.indexOf(0)]).toBe('0');
            expect(asym.ticktext[asym.tickvals.indexOf(50)]).toBe('50 L');

            const fallback = getSteeringTicks(Infinity, -Infinity);
            expect(fallback.tickvals.length).toBeGreaterThan(0);
            expect(fallback.ticktext).toEqual(expect.arrayContaining(['0', '45 R', '45 L']));
        });
    });

    describe('attachSmoothWheelZoom', () => {
        function createMockMap(initialZoom = 16, maxClamp = 21) {
            let currentZoom = initialZoom;
            let currentCenter = { lat: 50.8, lng: -2.3 };
            const projection = {
                fromLatLngToPoint: vi.fn(() => ({ x: 128, y: 128 })),
                fromPointToLatLng: vi.fn((pt) => ({
                    lat: 50.8 + (pt.y - 128) * 0.001,
                    lng: -2.3 + (pt.x - 128) * 0.001
                }))
            };
            return {
                getZoom: vi.fn(() => currentZoom),
                setZoom: vi.fn((z) => { currentZoom = Math.min(maxClamp, z); }),
                getCenter: vi.fn(() => currentCenter),
                setCenter: vi.fn((c) => { currentCenter = c; }),
                getProjection: vi.fn(() => projection),
                projection
            };
        }

        function createMockContainer() {
            const listeners = {};
            return {
                listeners,
                addEventListener: vi.fn((evt, handler) => {
                    listeners[evt] = listeners[evt] || [];
                    listeners[evt].push(handler);
                }),
                removeEventListener: vi.fn((evt, handler) => {
                    if (listeners[evt]) {
                        listeners[evt] = listeners[evt].filter(h => h !== handler);
                    }
                }),
                getBoundingClientRect: vi.fn(() => ({ left: 0, top: 0, width: 800, height: 600 }))
            };
        }

        it('attaches/cleans up wheel listener and zooms proportionally across pixel/line/page deltaModes', () => {
            const map = createMockMap(16);
            const container = createMockContainer();
            const cleanup = attachSmoothWheelZoom(map, container);

            expect(container.addEventListener).toHaveBeenCalledWith('wheel', expect.any(Function), {
                passive: false,
                capture: true
            });

            const onWheel = container.listeners.wheel[0];
            const evUp = makeWheelEvent({ deltaY: -120 });
            onWheel(evUp);
            expect(evUp.preventDefault).toHaveBeenCalled();
            expect(evUp.stopPropagation).toHaveBeenCalled();
            expect(map.getZoom()).toBe(16.5);

            onWheel(makeWheelEvent({ deltaY: 120 }));
            expect(map.getZoom()).toBe(16);

            onWheel(makeWheelEvent({ deltaY: -3, deltaMode: 1 }));
            expect(map.getZoom()).toBeCloseTo(16.4166, 3);

            onWheel(makeWheelEvent({ deltaY: 1, deltaMode: 2 }));
            expect(map.getZoom()).toBeCloseTo(13.0833, 3);

            cleanup();
            expect(container.removeEventListener).toHaveBeenCalledWith('wheel', expect.any(Function), {
                capture: true
            });
        });

        it('adjusts center around cursor and respects static and dynamic zoom bounds', () => {
            const map = createMockMap(16);
            const container = createMockContainer();
            attachSmoothWheelZoom(map, container);
            container.listeners.wheel[0](makeWheelEvent({ deltaY: -120, clientX: 600, clientY: 450 }));
            expect(map.setCenter).toHaveBeenCalled();
            expect(map.projection.fromPointToLatLng).toHaveBeenCalled();
            expect(map.getZoom()).toBe(16.5);

            // Clamps static limits and avoids panning when already at bounds
            const mapMax = createMockMap(20.8);
            const cMax = createMockContainer();
            attachSmoothWheelZoom(mapMax, cMax);
            cMax.listeners.wheel[0](makeWheelEvent({ deltaY: -240, clientX: 600, clientY: 450 }));
            expect(mapMax.getZoom()).toBe(21);
            mapMax.setCenter.mockClear();
            cMax.listeners.wheel[0](makeWheelEvent({ deltaY: -120, clientX: 600, clientY: 450 }));
            expect(mapMax.setCenter).not.toHaveBeenCalled();

            const mapMin = createMockMap(3.2);
            const cMin = createMockContainer();
            attachSmoothWheelZoom(mapMin, cMin);
            cMin.listeners.wheel[0](makeWheelEvent({ deltaY: 240, clientX: 600, clientY: 450 }));
            expect(mapMin.getZoom()).toBe(3);
            mapMin.setCenter.mockClear();
            cMin.listeners.wheel[0](makeWheelEvent({ deltaY: 120, clientX: 600, clientY: 450 }));
            expect(mapMin.setCenter).not.toHaveBeenCalled();

            // Dynamic tile clamp at 20.0 halts subsequent pan and allows zooming back out
            const dynMap = createMockMap(19.8, 20.0);
            const cDyn = createMockContainer();
            attachSmoothWheelZoom(dynMap, cDyn);
            const dynWheel = cDyn.listeners.wheel[0];
            dynWheel(makeWheelEvent({ deltaY: -240, clientX: 600, clientY: 450 }));
            expect(dynMap.getZoom()).toBe(20.0);
            dynMap.setCenter.mockClear();
            dynWheel(makeWheelEvent({ deltaY: -120, clientX: 600, clientY: 450 }));
            expect(dynMap.setCenter).not.toHaveBeenCalled();
            dynWheel(makeWheelEvent({ deltaY: 120, clientX: 600, clientY: 450 }));
            expect(dynMap.getZoom()).toBe(19.5);
        });

        it('handles missing projection/container bounds and null inputs gracefully', () => {
            const map = {
                getZoom: vi.fn(() => 16),
                setZoom: vi.fn(),
                getProjection: vi.fn(() => null),
                getCenter: vi.fn(() => null)
            };
            const container = createMockContainer();
            container.getBoundingClientRect = vi.fn(() => null);

            attachSmoothWheelZoom(map, container);
            container.listeners.wheel[0](makeWheelEvent({ deltaY: -120 }));
            expect(map.setZoom).toHaveBeenCalledWith(16.5);

            expect(attachSmoothWheelZoom(null, null)).toBeDefined();
        });
    });
});
