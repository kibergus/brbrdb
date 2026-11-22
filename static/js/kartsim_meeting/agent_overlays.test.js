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
    buildColormapLut,
    sampleColormapHex,
    darkenCssColor,
    interpolateCursorSample,
    cursorChannelFieldKey,
    registerBuiltinSessionOverlays,
    updateCursorOverlays,
    syncAgentOverlaysManifest,
    setActiveAgentOverlays,
    toggleAgentOverlay,
    reattachAgentOverlaysOnMapInit
} from './agent_overlays.js';

vi.mock('./url_sync.js', () => ({
    debouncedUpdateURL: vi.fn()
}));

function createMockElement(tagName, registry) {
    const el = {
        tagName: String(tagName || 'div').toUpperCase(),
        id: '',
        className: '',
        style: {},
        innerHTML: '',
        textContent: '',
        children: [],
        parentNode: null,
        attributes: {},
        listeners: {},
        width: 0,
        height: 0,
        clientWidth: 200,
        clientHeight: 200,
        classList: {
            _set: new Set(),
            add(c) { this._set.add(c); },
            remove(c) { this._set.delete(c); },
            toggle(c, force) {
                if (force === undefined) {
                    if (this._set.has(c)) { this._set.delete(c); return false; }
                    this._set.add(c);
                    return true;
                }
                if (force) this._set.add(c); else this._set.delete(c);
                return Boolean(force);
            },
            contains(c) { return this._set.has(c); }
        },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        getAttribute(k) { return this.attributes[k] ?? null; },
        addEventListener(ev, fn) {
            this.listeners[ev] = this.listeners[ev] || [];
            this.listeners[ev].push(fn);
        },
        appendChild(child) {
            child.parentNode = this;
            this.children.push(child);
            if (child.id && registry) registry.set(child.id, child);
            return child;
        },
        insertBefore(child, ref) {
            child.parentNode = this;
            const idx = this.children.indexOf(ref);
            if (idx >= 0) this.children.splice(idx, 0, child);
            else this.children.push(child);
            if (child.id && registry) registry.set(child.id, child);
            return child;
        },
        removeChild(child) {
            const idx = this.children.indexOf(child);
            if (idx >= 0) this.children.splice(idx, 1);
            child.parentNode = null;
            return child;
        },
        querySelector() { return null; },
        querySelectorAll() { return []; }
    };

    if (String(tagName).toLowerCase() === 'canvas') {
        el._putImageDataCalls = [];
        el._drawOps = [];
        el._strokeAlphas = [];
        el._strokes = [];
        const stateStack = [];
        const ctx = {
            globalAlpha: 1,
            strokeStyle: '#000000',
            lineWidth: 1,
            lineDashOffset: 0,
            _lineDash: [],
            clearRect: vi.fn((...args) => { el._drawOps.push(['clearRect', ...args]); }),
            createImageData: (w, h) => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h }),
            putImageData: (imgData, x, y) => { el._putImageDataCalls.push({ imgData, x, y }); },
            save: vi.fn(() => {
                stateStack.push({
                    globalAlpha: ctx.globalAlpha,
                    strokeStyle: ctx.strokeStyle,
                    lineWidth: ctx.lineWidth,
                    lineDashOffset: ctx.lineDashOffset,
                    dash: [...ctx._lineDash]
                });
                el._drawOps.push(['save']);
            }),
            restore: vi.fn(() => {
                if (stateStack.length > 0) {
                    const prev = stateStack.pop();
                    ctx.globalAlpha = prev.globalAlpha;
                    ctx.strokeStyle = prev.strokeStyle;
                    ctx.lineWidth = prev.lineWidth;
                    ctx.lineDashOffset = prev.lineDashOffset;
                    ctx._lineDash = prev.dash;
                }
                el._drawOps.push(['restore']);
            }),
            beginPath: vi.fn(() => { el._drawOps.push(['beginPath']); }),
            closePath: vi.fn(() => { el._drawOps.push(['closePath']); }),
            moveTo: vi.fn((x, y) => { el._drawOps.push(['moveTo', x, y]); }),
            lineTo: vi.fn((x, y) => { el._drawOps.push(['lineTo', x, y]); }),
            arc: vi.fn((x, y, r) => { el._drawOps.push(['arc', x, y, r]); }),
            stroke: vi.fn(() => {
                el._drawOps.push(['stroke']);
                el._strokeAlphas.push(ctx.globalAlpha);
                el._strokes.push({
                    alpha: ctx.globalAlpha,
                    strokeStyle: ctx.strokeStyle,
                    lineWidth: ctx.lineWidth,
                    lineDashOffset: ctx.lineDashOffset,
                    dash: [...ctx._lineDash]
                });
            }),
            fill: vi.fn(() => { el._drawOps.push(['fill']); }),
            fillRect: vi.fn((...args) => { el._drawOps.push(['fillRect', ...args]); }),
            strokeRect: vi.fn((...args) => { el._drawOps.push(['strokeRect', ...args]); }),
            fillText: vi.fn((txt) => { el._drawOps.push(['fillText', txt]); }),
            setLineDash: vi.fn((d) => { ctx._lineDash = Array.isArray(d) ? [...d] : []; }),
            measureText: vi.fn((txt) => ({ width: String(txt || '').length * 7 }))
        };
        el.getContext = vi.fn(() => ctx);
    }
    return el;
}

describe('agent_overlays.js', () => {
    let createdDataLayers;
    let trackLimitsDataLayer;
    let elementRegistry;
    let mapViewEl;
    let rightControlsEl;

    beforeEach(() => {
        createdDataLayers = [];
        elementRegistry = new Map();

        mapViewEl = createMockElement('div', elementRegistry);
        mapViewEl.id = 'map-view';
        elementRegistry.set('map-view', mapViewEl);

        rightControlsEl = createMockElement('div', elementRegistry);
        rightControlsEl.id = 'map-overlay-right-controls';
        elementRegistry.set('map-overlay-right-controls', rightControlsEl);

        vi.stubGlobal('document', {
            createElement: vi.fn((tag) => createMockElement(tag, elementRegistry)),
            getElementById: vi.fn((id) => elementRegistry.get(id) || null)
        });

        trackLimitsDataLayer = {
            addGeoJson: vi.fn(),
            setMap: vi.fn(),
            forEach: vi.fn(),
            remove: vi.fn()
        };

        class MockDataLayer {
            constructor(opts = {}) {
                this.map = opts.map || null;
                this.geojsons = [];
                this.styleFn = null;
                this.listeners = {};
                createdDataLayers.push(this);
            }
            addGeoJson(gj) {
                this.geojsons.push(gj);
            }
            setStyle(fn) {
                this.styleFn = fn;
            }
            setMap(m) {
                this.map = m;
            }
            addListener(ev, fn) {
                this.listeners[ev] = fn;
                return { remove: vi.fn() };
            }
        }

        class MockOverlayView {
            constructor() {
                this._map = null;
                this._pane = createMockElement('div', elementRegistry);
            }
            setMap(m) {
                const prev = this._map;
                this._map = m;
                if (m && !prev && typeof this.onAdd === 'function') {
                    this.onAdd();
                    if (typeof this.draw === 'function') this.draw();
                } else if (!m && prev && typeof this.onRemove === 'function') {
                    this.onRemove();
                }
            }
            getMap() {
                return this._map;
            }
            getPanes() {
                return { overlayLayer: this._pane };
            }
            getProjection() {
                return {
                    fromLatLngToDivPixel: (ll) => {
                        const lat = typeof ll.lat === 'function' ? ll.lat() : ll.lat;
                        const lng = typeof ll.lng === 'function' ? ll.lng() : ll.lng;
                        return {
                            x: 100 + (lng - 0.5) * 10000,
                            y: 100 - (lat - 51.3) * 10000
                        };
                    }
                };
            }
        }

        vi.stubGlobal('google', {
            maps: {
                Data: MockDataLayer,
                OverlayView: MockOverlayView,
                LatLng: class {
                    constructor(lat, lng) { this._lat = lat; this._lng = lng; }
                    lat() { return this._lat; }
                    lng() { return this._lng; }
                },
                SymbolPath: { CIRCLE: 0 },
                InfoWindow: class {
                    setContent() {}
                    setPosition() {}
                    open() {}
                    close() {}
                }
            }
        });

        state.map = {
            data: trackLimitsDataLayer,
            getDiv: () => ({ clientWidth: 160, clientHeight: 160 }),
            getCenter: () => ({ lat: () => 51.3, lng: () => 0.5 }),
            getZoom: () => 18,
            addListener: vi.fn(() => ({ remove: vi.fn() }))
        };
        state.agentOverlays = new Map();
        state.activeOverlayIds = new Set();
        state.availableStudies = [];
        state.activeStudy = '';
    });

    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it('builds 256-entry colormap LUTs and samples distinct hex endpoints', () => {
        for (const name of ['turbo', 'inferno', 'viridis', 'rdylgn', 'coolwarm']) {
            const lut = buildColormapLut(name);
            expect(lut).toHaveLength(256);
            const lowHex = sampleColormapHex(name, 0.0);
            const highHex = sampleColormapHex(name, 1.0);
            expect(lowHex).toMatch(/^#[0-9a-f]{6}$/);
            expect(highHex).toMatch(/^#[0-9a-f]{6}$/);
            expect(lowHex).not.toBe(highHex);
        }
    });

    it('isolates vector overlays on dedicated google.maps.Data layers without touching state.map.data', async () => {
        const vectorGeoJson = {
            type: 'FeatureCollection',
            metadata: {
                id: 'braking_zones',
                label: 'Turn 3 Braking Delta',
                render: 'vector',
                value_property: 'delta_kmh',
                colormap: 'rdylgn',
                domain: [-10, 10],
                unit: 'km/h'
            },
            features: [
                {
                    type: 'Feature',
                    properties: { delta_kmh: -8, label: 'Late brake' },
                    geometry: { type: 'Point', coordinates: [0.5, 51.3] }
                },
                {
                    type: 'Feature',
                    properties: { delta_kmh: 9, strokeColor: '#ffffff' },
                    geometry: { type: 'LineString', coordinates: [[0.5, 51.3], [0.5005, 51.3005]] }
                }
            ]
        };

        vi.stubGlobal('fetch', vi.fn(async () => ({
            ok: true,
            json: async () => vectorGeoJson
        })));

        await syncAgentOverlaysManifest([
            {
                id: 'braking_zones',
                label: 'Turn 3 Braking Delta',
                render: 'vector',
                url: 'http://127.0.0.1:38472/files/study1/overlays/braking_zones.geojson',
                mtime: 100.0
            }
        ], [{ id: 'study1', label: 'Study 1' }], 'study1');

        // Not active until explicitly requested
        expect(createdDataLayers).toHaveLength(0);
        expect(trackLimitsDataLayer.addGeoJson).not.toHaveBeenCalled();

        await setActiveAgentOverlays(['braking_zones']);
        expect(createdDataLayers).toHaveLength(1);
        expect(createdDataLayers[0].map).toBe(state.map);
        expect(trackLimitsDataLayer.addGeoJson).not.toHaveBeenCalled();
        expect(trackLimitsDataLayer.setMap).not.toHaveBeenCalled();

        // Check colormap styling vs explicit stroke override
        const lowStyle = createdDataLayers[0].styleFn({
            getProperty: (k) => (k === 'delta_kmh' ? -10 : (k === 'label' ? 'Apex' : undefined))
        });
        expect(lowStyle.strokeColor).toBe(sampleColormapHex('rdylgn', 0));
        expect(lowStyle.title).toBe('Apex');

        const overrideStyle = createdDataLayers[0].styleFn({
            getProperty: (k) => (k === 'strokeColor' ? '#123456' : 5)
        });
        expect(overrideStyle.strokeColor).toBe('#123456');

        // Legend rendered inside #map-view
        const legend = elementRegistry.get('agent-overlay-legend');
        expect(legend).toBeDefined();
        expect(legend.style.display).toBe('flex');

        // Clearing active overlays detaches map layer while keeping descriptor in state.agentOverlays
        await setActiveAgentOverlays([]);
        expect(createdDataLayers[0].map).toBeNull();
        expect(state.agentOverlays.has('braking_zones')).toBe(true);
        expect(legend.style.display).toBe('none');
    });

    it('renders smooth Gaussian <canvas> heatmaps via custom OverlayView and reloads when mtime updates', async () => {
        let currentWeight = 12.0;
        const fetchMock = vi.fn(async () => ({
            ok: true,
            json: async () => ({
                type: 'FeatureCollection',
                metadata: {
                    id: 'theta_heat',
                    label: 'EEG Theta Power',
                    render: 'heatmap',
                    value_property: 'theta',
                    colormap: 'inferno',
                    domain: [5, 20],
                    radius_px: 12,
                    unit: 'uV^2'
                },
                features: [
                    {
                        type: 'Feature',
                        properties: { theta: currentWeight },
                        geometry: { type: 'Point', coordinates: [0.5, 51.3] }
                    }
                ]
            })
        }));
        vi.stubGlobal('fetch', fetchMock);

        state.activeOverlayIds.add('theta_heat');
        await syncAgentOverlaysManifest([
            {
                id: 'theta_heat',
                label: 'EEG Theta Power',
                render: 'heatmap',
                url: 'http://127.0.0.1:38472/files/eeg/overlays/theta_heat.geojson',
                mtime: 10.0
            }
        ]);

        expect(fetchMock).toHaveBeenCalledTimes(1);
        const entry = state.agentOverlays.get('theta_heat');
        expect(entry.heatmapOverlay).not.toBeNull();
        expect(entry.heatmapOverlay._lastImageData).toBeDefined();

        // Center pixel (80, 80) or nearby (100, 100) should have non-zero alpha
        const rgba = entry.heatmapOverlay._lastImageData.data;
        let nonZeroAlphaCount = 0;
        for (let i = 3; i < rgba.length; i += 4) {
            if (rgba[i] > 0) nonZeroAlphaCount++;
        }
        expect(nonZeroAlphaCount).toBeGreaterThan(20);

        // Updating mtime triggers automatic re-fetch and re-render
        currentWeight = 19.5;
        await syncAgentOverlaysManifest([
            {
                id: 'theta_heat',
                label: 'EEG Theta Power',
                render: 'heatmap',
                url: 'http://127.0.0.1:38472/files/eeg/overlays/theta_heat.geojson',
                mtime: 11.0
            }
        ]);
        expect(fetchMock).toHaveBeenCalledTimes(2);

        // Toggle off removes canvas cleanly
        await toggleAgentOverlay('theta_heat');
        expect(state.activeOverlayIds.has('theta_heat')).toBe(false);
        expect(entry.heatmapOverlay).toBeNull();

        // Toggle back on and verify reattachAgentOverlaysOnMapInit
        await toggleAgentOverlay('theta_heat');
        expect(state.activeOverlayIds.has('theta_heat')).toBe(true);
        await reattachAgentOverlaysOnMapInit();
        expect(state.agentOverlays.get('theta_heat').heatmapOverlay).not.toBeNull();
    });

    it('mounts heatmap canvas in overlayLayer without pointer/wheel capture and rasterizes once across zoom ticks', async () => {
        const overlayLayerPane = createMockElement('div', elementRegistry);
        const overlayMouseTargetPane = createMockElement('div', elementRegistry);
        const floatPane = createMockElement('div', elementRegistry);
        let currentZoom = 17;
        let pxScale = 10000;
        const mapListeners = {};

        class MultiPaneOverlayView {
            constructor() {
                this._map = null;
            }
            setMap(m) {
                const prev = this._map;
                this._map = m;
                if (m && !prev && typeof this.onAdd === 'function') {
                    this.onAdd();
                    if (typeof this.draw === 'function') this.draw();
                } else if (!m && prev && typeof this.onRemove === 'function') {
                    this.onRemove();
                }
            }
            getMap() {
                return this._map;
            }
            getPanes() {
                return {
                    mapPane: createMockElement('div', elementRegistry),
                    overlayLayer: overlayLayerPane,
                    overlayMouseTarget: overlayMouseTargetPane,
                    floatPane
                };
            }
            getProjection() {
                return {
                    fromLatLngToDivPixel: (ll) => {
                        const lat = typeof ll.lat === 'function' ? ll.lat() : ll.lat;
                        const lng = typeof ll.lng === 'function' ? ll.lng() : ll.lng;
                        return {
                            x: 100 + (lng - 0.5) * pxScale,
                            y: 100 - (lat - 51.3) * pxScale
                        };
                    }
                };
            }
        }

        google.maps.OverlayView = MultiPaneOverlayView;
        state.map = {
            data: trackLimitsDataLayer,
            getDiv: () => ({ clientWidth: 400, clientHeight: 400 }),
            getCenter: () => ({ lat: () => 51.3005, lng: () => 0.5005 }),
            getZoom: () => currentZoom,
            addListener: vi.fn((ev, fn) => {
                mapListeners[ev] = mapListeners[ev] || [];
                mapListeners[ev].push(fn);
                return { remove: vi.fn() };
            })
        };

        const heatmapGeoJson = {
            type: 'FeatureCollection',
            metadata: {
                id: 'speed_heat',
                label: 'Corner Speed Heatmap',
                render: 'heatmap',
                value_property: 'speed',
                colormap: 'turbo',
                domain: [40, 100],
                radius_m: 8.0,
                opacity: 0.75
            },
            features: [
                {
                    type: 'Feature',
                    properties: { speed: 55 },
                    geometry: { type: 'Point', coordinates: [0.5000, 51.3000] }
                },
                {
                    type: 'Feature',
                    properties: { speed: 85 },
                    geometry: { type: 'Point', coordinates: [0.5008, 51.3006] }
                }
            ]
        };

        vi.stubGlobal('fetch', vi.fn(async () => ({
            ok: true,
            json: async () => heatmapGeoJson
        })));

        state.activeOverlayIds.add('speed_heat');
        await syncAgentOverlaysManifest([
            {
                id: 'speed_heat',
                label: 'Corner Speed Heatmap',
                render: 'heatmap',
                url: 'http://127.0.0.1:38472/files/study1/overlays/speed_heat.geojson',
                mtime: 42.0
            }
        ]);

        const entry = state.agentOverlays.get('speed_heat');
        const overlay = entry.heatmapOverlay;
        expect(overlay).not.toBeNull();
        expect(overlay.canvas).not.toBeNull();

        // Must mount strictly in overlayLayer, never overlayMouseTarget or floatPane
        expect(overlayLayerPane.children).toContain(overlay.canvas);
        expect(overlayMouseTargetPane.children).toHaveLength(0);
        expect(floatPane.children).toHaveLength(0);

        // Must never capture pointer or mouse-wheel events
        expect(overlay.canvas.style.pointerEvents).toBe('none');
        expect(overlay.canvas.style.userSelect).toBe('none');
        expect(mapListeners.bounds_changed).toBeUndefined();
        expect(mapListeners.zoom_changed).toHaveLength(1);

        // Should have rasterized once with non-zero alpha pixels within padded geo bounds
        expect(overlay._rasterizeCount).toBe(1);
        expect(overlay.canvas._putImageDataCalls).toHaveLength(1);
        const rgba = overlay._lastImageData.data;
        let nonZeroAlphaCount = 0;
        for (let i = 3; i < rgba.length; i += 4) {
            if (rgba[i] > 0) nonZeroAlphaCount++;
        }
        expect(nonZeroAlphaCount).toBeGreaterThan(20);

        const initialWidth = parseFloat(overlay.canvas.style.width);
        const initialHeight = parseFloat(overlay.canvas.style.height);
        expect(initialWidth).toBeGreaterThan(0);
        expect(initialHeight).toBeGreaterThan(0);

        // Simulate zoom-in ticks: must reposition/scale CSS bounds without re-rasterizing
        currentZoom = 18;
        pxScale = 20000;
        mapListeners.zoom_changed.forEach((fn) => fn());
        overlay.draw();
        overlay.draw();

        expect(overlay._rasterizeCount).toBe(1);
        expect(overlay.canvas._putImageDataCalls).toHaveLength(1);
        expect(parseFloat(overlay.canvas.style.width)).toBeCloseTo(initialWidth * 2, 1);
        expect(parseFloat(overlay.canvas.style.height)).toBeCloseTo(initialHeight * 2, 1);
    });

    it('supports plasma/magma/hot/ylorrd colormaps and reversed _r LUT variants', () => {
        const fwd = buildColormapLut('rdylgn');
        const rev = buildColormapLut('rdylgn_r');
        expect(fwd).toHaveLength(256);
        expect(rev).toHaveLength(256);
        expect(rev[0]).toEqual(fwd[255]);
        expect(rev[255]).toEqual(fwd[0]);

        const plasmaHex = sampleColormapHex('plasma', 0.0);
        expect(plasmaHex).toBe('#0d0887');
    });

    it('interpolates cursor samples with 360-deg and signed +-180-deg wrapping and strict null gap preservation', () => {
        const pts = [
            { dist: 0, lat: 51.3, lng: 0.5, hdg: 358, yawOff: 179, val: 10 },
            { dist: 10, lat: 51.301, lng: 0.502, hdg: 2, yawOff: -179, val: 20 },
            { dist: 20, lat: 51.302, lng: 0.504, hdg: null, yawOff: null, val: null }
        ];

        const mid = interpolateCursorSample(pts, 5, ['hdg', 'yawOff', 'val'], ['hdg'], ['yawOff']);
        expect(mid).not.toBeNull();
        expect(mid.lat).toBeCloseTo(51.3005, 6);
        expect(mid.val).toBeCloseTo(15, 6);
        expect(mid.hdg).toBeCloseTo(0, 5);
        expect(Math.abs(mid.yawOff)).toBeCloseTo(180, 5);

        const ptsSigned = [
            { dist: 0, lat: 51.3, lng: 0.5, yawOff: -170 },
            { dist: 10, lat: 51.301, lng: 0.502, yawOff: 170 }
        ];
        const q1 = interpolateCursorSample(ptsSigned, 2.5, ['yawOff'], [], ['yawOff']);
        expect(q1.yawOff).toBeCloseTo(-175, 5);

        // Must never bridge across a null/blink bracket into zero
        const gap = interpolateCursorSample(pts, 15, ['hdg', 'yawOff', 'val'], ['hdg'], ['yawOff']);
        expect(gap).not.toBeNull();
        expect(gap.hdg).toBeNull();
        expect(gap.yawOff).toBeNull();
        expect(gap.val).toBeNull();

        expect(interpolateCursorSample(pts, 30, ['val'])).toBeNull();
    });

    it('auto-registers built-in fixed-length gaze_sightline overlay without trail and breaks custom trail jumps', async () => {
        const prevWindow = globalThis.window;
        vi.stubGlobal('window', {
            location: { origin: 'http://127.0.0.1', search: '' },
            KART_CONFIG: { getTrackPointsUrl: 'http://127.0.0.1/api/telemetry?track=Willow&date=2026-11-15' }
        });

        const encodeDeltaChannel = (values, scale) => {
            const count = values.length;
            const buf = new ArrayBuffer(20 + count * 2);
            const view = new DataView(buf);
            const firstFinite = values.find((v) => v !== null && v !== undefined);
            const offset = firstFinite !== undefined ? firstFinite : 0;
            view.setFloat64(0, offset, true);
            view.setFloat64(8, scale, true);
            view.setUint32(16, count, true);
            let currentQuantized = 0;
            for (let i = 0; i < count; i++) {
                const v = values[i];
                if (v === null || v === undefined) {
                    view.setInt16(20 + i * 2, -32768, true);
                } else {
                    const targetQuantized = Math.round((v - offset) / scale);
                    view.setInt16(20 + i * 2, targetQuantized - currentQuantized, true);
                    currentQuantized = targetQuantized;
                }
            }
            return buf;
        };

        const lapPoints = [
            { dist: 0, lat: 51.3000, lng: 0.5000 },
            { dist: 25, lat: 51.3002, lng: 0.5001 },
            { dist: 50, lat: 51.3004, lng: 0.5002 }
        ];
        const lap2Points = [
            { dist: 0, lat: 51.3000, lng: 0.5000 },
            { dist: 25, lat: 51.3002, lng: 0.5001 },
            { dist: 50, lat: 51.3004, lng: 0.5002 }
        ];
        state.allSessionsData = [{
            session_id: 's1',
            csv_file: 's1.csv',
            columns: ['Time', 'Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch'],
            laps: [{ lap_num: 1, start_idx: 0 }, { lap_num: 2, start_idx: 0 }]
        }];
        state.lapDataLookup = {
            's1-1': { lapId: 's1-1', lap_num: 1, points: lapPoints },
            's1-2': { lapId: 's1-2', lap_num: 2, points: lap2Points }
        };
        state.getActiveGroups = () => ['A'];
        state.isGroupVisible = () => true;
        state.getGroupSelections = () => ({ A: new Set(['s1-1', 's1-2']) });
        state.currentTargetDist = 25;
        state._builtinGazeAutoInitialized = false;

        vi.stubGlobal('fetch', vi.fn(async (url) => {
            const parsed = new URL(String(url));
            if (parsed.pathname === '/api/telemetry/channel') {
                const channel = parsed.searchParams.get('channel');
                if (channel === 'Gaze Heading') {
                    return { ok: true, arrayBuffer: async () => encodeDeltaChannel([10.0, 12.0, 14.0], 0.01) };
                }
                if (channel === 'Gaze Yaw Offset') {
                    return { ok: true, arrayBuffer: async () => encodeDeltaChannel([-2.0, 5.0, 8.0], 0.01) };
                }
            }
            if (String(url).includes('/api/overlay?id=jump_trail')) {
                return {
                    ok: true,
                    json: async () => ({
                        schema: 'brbr.cursor_overlay.v1',
                        id: 'jump_trail',
                        label: 'Jump Trail',
                        render: 'cursor',
                        angle_channels: ['Gaze Heading'],
                        primitives: [
                            {
                                type: 'trail',
                                heading_channel: 'Gaze Heading',
                                length_m: 60,
                                lookback_m: 50,
                                step_m: 25,
                                max_jump_m: 25
                            }
                        ]
                    })
                };
            }
            return { ok: false, status: 404, arrayBuffer: async () => new ArrayBuffer(0) };
        }));

        registerBuiltinSessionOverlays();
        expect(state.agentOverlays.has('gaze_sightline')).toBe(true);
        expect(state.activeOverlayIds.has('gaze_sightline')).toBe(true);

        // Sidecar manifest sync must not erase built-in gaze_sightline
        await syncAgentOverlaysManifest([], [], '');
        expect(state.agentOverlays.has('gaze_sightline')).toBe(true);

        const entry = state.agentOverlays.get('gaze_sightline');
        expect(entry.cursorOverlay).not.toBeNull();
        expect(lapPoints[1][cursorChannelFieldKey('Gaze Heading')]).toBeCloseTo(12.0, 2);
        const canvas = entry.cursorOverlay.canvas;
        expect(canvas).not.toBeNull();

        expect(darkenCssColor('#fb923c')).toBe('rgb(70, 41, 17)');

        // Rimless kart_marker (1 arc/fill per lap) + equal-width dark gap dashes & bright dashes (2 lineTo per lap)
        expect(canvas._drawOps.filter((op) => op[0] === 'fillText')).toHaveLength(0);
        expect(canvas._drawOps.filter((op) => op[0] === 'arc')).toHaveLength(2);
        expect(canvas._drawOps.filter((op) => op[0] === 'fill')).toHaveLength(2);
        expect(canvas._drawOps.filter((op) => op[0] === 'lineTo')).toHaveLength(4);
        expect(canvas._strokeAlphas).toEqual([0.95, 0.95, 0.95, 0.95]);
        expect(canvas._strokes[0]).toMatchObject({
            strokeStyle: 'rgb(70, 41, 17)', lineWidth: 2, dash: [4, 6], lineDashOffset: 4
        });
        expect(canvas._strokes[1]).toMatchObject({
            strokeStyle: '#fb923c', lineWidth: 2, dash: [6, 4], lineDashOffset: 0
        });
        expect(canvas._strokes[2]).toMatchObject({
            strokeStyle: 'rgb(70, 41, 17)', lineWidth: 2, dash: [4, 6], lineDashOffset: 4
        });
        expect(canvas._strokes[3]).toMatchObject({
            strokeStyle: '#fb923c', lineWidth: 2, dash: [6, 4], lineDashOffset: 0
        });

        // Redraw at dist=50 across multiple laps and confirm identical alpha + minimal ray/marker geometry
        canvas._drawOps.length = 0;
        canvas._strokeAlphas.length = 0;
        canvas._strokes.length = 0;
        updateCursorOverlays(50);
        expect(canvas._drawOps.filter((op) => op[0] === 'fillText')).toHaveLength(0);
        expect(canvas._drawOps.filter((op) => op[0] === 'arc')).toHaveLength(2);
        expect(canvas._drawOps.filter((op) => op[0] === 'fill')).toHaveLength(2);
        expect(canvas._drawOps.filter((op) => op[0] === 'lineTo')).toHaveLength(4);
        expect(canvas._strokeAlphas).toEqual([0.95, 0.95, 0.95, 0.95]);

        // Verify custom trail max_jump_m breaks subpath on >25m discontinuous jumps
        lapPoints[0][cursorChannelFieldKey('Gaze Heading')] = 0.0;
        lapPoints[1][cursorChannelFieldKey('Gaze Heading')] = 180.0;
        lapPoints[2][cursorChannelFieldKey('Gaze Heading')] = 180.0;
        await syncAgentOverlaysManifest(
            [{
                id: 'jump_trail',
                label: 'Jump Trail',
                render: 'cursor',
                url: 'http://127.0.0.1:38472/api/overlay?id=jump_trail',
                mtime: 1
            }],
            [],
            'study'
        );
        await setActiveAgentOverlays(['jump_trail']);
        const trailEntry = state.agentOverlays.get('jump_trail');
        expect(trailEntry).toBeTruthy();
        expect(trailEntry.cursorOverlay).not.toBeNull();
        const trailCanvas = trailEntry.cursorOverlay.canvas;
        expect(trailCanvas._drawOps.filter((op) => op[0] === 'moveTo').length).toBeGreaterThanOrEqual(2);

        // Switching to a non-gaze session removes built-in preset cleanly
        state.allSessionsData = [{ session_id: 's2', columns: ['Time', 'Speed'], laps: [] }];
        registerBuiltinSessionOverlays();
        expect(state.agentOverlays.has('gaze_sightline')).toBe(false);
        expect(state.activeOverlayIds.has('gaze_sightline')).toBe(false);

        if (prevWindow !== undefined) {
            vi.stubGlobal('window', prevWindow);
        }
    });
});

