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
 * Workspace GeoJSON vector & HTML5 <canvas> heatmap overlays for the Telemetry Viewer map.
 * Each vector overlay uses its own dedicated google.maps.Data instance so it never collides
 * with track-limits rendering on state.map.data.
 */
import { state } from './state.js';
import { debouncedUpdateURL } from './url_sync.js';
import { fetchTelemetryChannel } from './telemetry.js';
import { getGroupColor } from './palette.js';
import { parseCssColorToRgb } from './plot_heatmap.js';

const COLORMAP_STOPS = {
    turbo: [
        [0.0, [48, 18, 59]],
        [0.2, [65, 115, 243]],
        [0.4, [27, 218, 178]],
        [0.6, [164, 252, 60]],
        [0.8, [251, 138, 36]],
        [1.0, [122, 4, 3]]
    ],
    inferno: [
        [0.0, [0, 0, 4]],
        [0.25, [87, 16, 110]],
        [0.5, [188, 55, 84]],
        [0.75, [249, 142, 9]],
        [1.0, [252, 255, 164]]
    ],
    viridis: [
        [0.0, [68, 1, 84]],
        [0.25, [59, 82, 139]],
        [0.5, [33, 145, 140]],
        [0.75, [94, 201, 98]],
        [1.0, [253, 231, 37]]
    ],
    rdylgn: [
        [0.0, [215, 48, 39]],
        [0.25, [252, 141, 89]],
        [0.5, [255, 255, 191]],
        [0.75, [145, 207, 96]],
        [1.0, [26, 152, 80]]
    ],
    coolwarm: [
        [0.0, [59, 76, 192]],
        [0.25, [124, 159, 249]],
        [0.5, [221, 221, 221]],
        [0.75, [244, 152, 122]],
        [1.0, [180, 4, 38]]
    ],
    plasma: [
        [0.0, [13, 8, 135]],
        [0.25, [126, 3, 168]],
        [0.5, [204, 71, 120]],
        [0.75, [248, 149, 64]],
        [1.0, [240, 249, 33]]
    ],
    magma: [
        [0.0, [0, 0, 4]],
        [0.25, [81, 18, 124]],
        [0.5, [183, 55, 121]],
        [0.75, [252, 137, 97]],
        [1.0, [252, 253, 191]]
    ],
    hot: [
        [0.0, [10, 0, 0]],
        [0.35, [230, 0, 0]],
        [0.7, [255, 210, 0]],
        [1.0, [255, 255, 255]]
    ],
    ylorrd: [
        [0.0, [255, 255, 178]],
        [0.25, [254, 204, 92]],
        [0.5, [253, 141, 60]],
        [0.75, [240, 59, 32]],
        [1.0, [189, 0, 38]]
    ]
};

const _lutCache = new Map();
let _sharedInfoWindow = null;
let _HeatmapOverlayClass = null;
let _HeatmapOverlayBaseRef = null;

export function buildColormapLut(colormapName) {
    const key = String(colormapName || 'turbo').toLowerCase();
    if (_lutCache.has(key)) {
        return _lutCache.get(key);
    }
    const isReversed = key.endsWith('_r') && !COLORMAP_STOPS[key];
    const baseKey = isReversed ? key.slice(0, -2) : key;
    const stops = COLORMAP_STOPS[baseKey] || COLORMAP_STOPS.turbo;
    const lut = new Array(256);
    for (let i = 0; i < 256; i++) {
        const t = i / 255;
        let lo = stops[0];
        let hi = stops[stops.length - 1];
        for (let s = 0; s < stops.length - 1; s++) {
            if (t >= stops[s][0] && t <= stops[s + 1][0]) {
                lo = stops[s];
                hi = stops[s + 1];
                break;
            }
        }
        const span = hi[0] - lo[0];
        const f = span > 0 ? (t - lo[0]) / span : 0;
        lut[i] = [
            Math.round(lo[1][0] + f * (hi[1][0] - lo[1][0])),
            Math.round(lo[1][1] + f * (hi[1][1] - lo[1][1])),
            Math.round(lo[1][2] + f * (hi[1][2] - lo[1][2]))
        ];
    }
    if (isReversed) {
        lut.reverse();
    }
    _lutCache.set(key, lut);
    return lut;
}

export function sampleColormapRgb(colormapName, t) {
    const lut = buildColormapLut(colormapName);
    const clamped = Math.max(0, Math.min(1, Number.isFinite(t) ? t : 0));
    return lut[Math.round(clamped * 255)];
}

export function sampleColormapHex(colormapName, t) {
    const [r, g, b] = sampleColormapRgb(colormapName, t);
    const toHex = (n) => n.toString(16).padStart(2, '0');
    return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
}

export function darkenCssColor(colorStr, factor = 0.28) {
    const [r, g, b] = parseCssColorToRgb(colorStr);
    const f = Math.max(0, Math.min(1, Number.isFinite(factor) ? factor : 0.28));
    return `rgb(${Math.round(r * f)}, ${Math.round(g * f)}, ${Math.round(b * f)})`;
}

function getCssGradientForColormap(colormapName) {
    const lut = buildColormapLut(colormapName);
    const parts = [];
    for (let i = 0; i <= 8; i++) {
        const idx = Math.min(255, Math.round((i / 8) * 255));
        const [r, g, b] = lut[idx];
        parts.push(`rgb(${r},${g},${b}) ${Math.round((i / 8) * 100)}%`);
    }
    return `linear-gradient(90deg, ${parts.join(', ')})`;
}

function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, (ch) => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;'
    }[ch]));
}

function resolveOverlayEntry(overlayRef) {
    if (!state.agentOverlays || !overlayRef) return null;
    const raw = String(overlayRef).trim();
    if (!raw) return null;
    if (state.agentOverlays.has(raw)) {
        return state.agentOverlays.get(raw);
    }
    const stripped = raw.replace(/\.(?:geo)?json$/i, '');
    if (state.agentOverlays.has(stripped)) {
        return state.agentOverlays.get(stripped);
    }
    for (const entry of state.agentOverlays.values()) {
        const d = entry.descriptor;
        if (!d) continue;
        if (
            d.meta_id === raw ||
            d.meta_id === stripped ||
            d.path === raw ||
            d.path === `${stripped}.geojson` ||
            d.path === `${stripped}.json`
        ) {
            return entry;
        }
    }
    return null;
}

function isOverlayEntryActive(entry) {
    if (!entry || !entry.descriptor || !state.activeOverlayIds) return false;
    const d = entry.descriptor;
    if (state.activeOverlayIds.has(d.id)) return true;
    if (d.meta_id && state.activeOverlayIds.has(d.meta_id)) return true;
    if (d.path && state.activeOverlayIds.has(d.path)) return true;
    for (const reqId of state.activeOverlayIds) {
        const cleaned = String(reqId).trim().replace(/\.(?:geo)?json$/i, '');
        if (cleaned === d.id || (d.path && d.path.replace(/\.(?:geo)?json$/i, '') === cleaned)) {
            return true;
        }
    }
    return false;
}

function detachOverlayLayers(entry) {
    if (!entry) return;
    if (entry.dataLayer) {
        try {
            if (typeof entry.dataLayer.setMap === 'function') {
                entry.dataLayer.setMap(null);
            }
        } catch {
            // Ignore teardown errors
        }
        entry.dataLayer = null;
    }
    if (entry.heatmapOverlay) {
        try {
            if (typeof entry.heatmapOverlay.setMap === 'function') {
                entry.heatmapOverlay.setMap(null);
            }
        } catch {
            // Ignore teardown errors
        }
        entry.heatmapOverlay = null;
    }
    if (entry.cursorOverlay) {
        try {
            if (typeof entry.cursorOverlay.setMap === 'function') {
                entry.cursorOverlay.setMap(null);
            }
        } catch {
            // Ignore teardown errors
        }
        entry.cursorOverlay = null;
    }
}

function computeFeatureValueDomain(geojson, valueProp, explicitDomain) {
    if (Array.isArray(explicitDomain) && explicitDomain.length === 2) {
        const d0 = Number(explicitDomain[0]);
        const d1 = Number(explicitDomain[1]);
        if (Number.isFinite(d0) && Number.isFinite(d1)) {
            return [d0, d1];
        }
    }
    let minVal = Infinity;
    let maxVal = -Infinity;
    const features = (geojson && Array.isArray(geojson.features)) ? geojson.features : [];
    for (const feat of features) {
        const props = (feat && feat.properties) || {};
        const v = Number(props[valueProp]);
        if (Number.isFinite(v)) {
            if (v < minVal) minVal = v;
            if (v > maxVal) maxVal = v;
        }
    }
    if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
        return [0, 1];
    }
    if (minVal === maxVal) {
        return [minVal > 0 ? 0 : minVal - 1, maxVal || 1];
    }
    return [minVal, maxVal];
}

function extractHeatmapSamples(geojson, valueProp) {
    const samples = [];
    const features = (geojson && Array.isArray(geojson.features)) ? geojson.features : [];

    const addCoord = (coord, weight) => {
        if (!Array.isArray(coord) || coord.length < 2) return;
        const lng = Number(coord[0]);
        const lat = Number(coord[1]);
        if (Number.isFinite(lat) && Number.isFinite(lng)) {
            samples.push({ lat, lng, weight });
        }
    };

    const addLineCoords = (coords, weight) => {
        if (!Array.isArray(coords) || coords.length === 0) return;
        if (coords.length === 1) {
            addCoord(coords[0], weight);
            return;
        }
        for (let i = 0; i < coords.length - 1; i++) {
            const c0 = coords[i];
            const c1 = coords[i + 1];
            if (!Array.isArray(c0) || !Array.isArray(c1) || c0.length < 2 || c1.length < 2) continue;
            const lng0 = Number(c0[0]);
            const lat0 = Number(c0[1]);
            const lng1 = Number(c1[0]);
            const lat1 = Number(c1[1]);
            if (!Number.isFinite(lat0) || !Number.isFinite(lng0) || !Number.isFinite(lat1) || !Number.isFinite(lng1)) {
                continue;
            }
            const midLatRad = ((lat0 + lat1) * 0.5 * Math.PI) / 180;
            const dyM = (lat1 - lat0) * 111320;
            const dxM = (lng1 - lng0) * 111320 * Math.cos(midLatRad);
            const segLenM = Math.hypot(dxM, dyM);
            const steps = Math.max(1, Math.min(64, Math.ceil(segLenM / 2.0)));
            const endStep = (i === coords.length - 2) ? steps : steps - 1;
            for (let s = 0; s <= endStep; s++) {
                const f = s / steps;
                samples.push({
                    lat: lat0 + f * (lat1 - lat0),
                    lng: lng0 + f * (lng1 - lng0),
                    weight
                });
            }
        }
    };

    for (const feat of features) {
        if (!feat || !feat.geometry) continue;
        const props = feat.properties || {};
        let w = Number(props[valueProp]);
        if (!Number.isFinite(w)) {
            w = Number(props.weight ?? props.value ?? 1.0);
        }
        if (!Number.isFinite(w)) w = 1.0;

        const geom = feat.geometry;
        if (geom.type === 'Point') {
            addCoord(geom.coordinates, w);
        } else if (geom.type === 'MultiPoint' && Array.isArray(geom.coordinates)) {
            geom.coordinates.forEach((c) => addCoord(c, w));
        } else if (geom.type === 'LineString') {
            addLineCoords(geom.coordinates, w);
        } else if (geom.type === 'MultiLineString' && Array.isArray(geom.coordinates)) {
            geom.coordinates.forEach((line) => addLineCoords(line, w));
        }
    }
    return samples;
}

const EARTH_CIRCUMFERENCE_M = 40075016.68557849;

function latToMercatorY(lat) {
    const clamped = Math.max(-85.05112878, Math.min(85.05112878, lat));
    const sinLat = Math.sin((clamped * Math.PI) / 180);
    return 0.5 - Math.log((1 + sinLat) / (1 - sinLat)) / (4 * Math.PI);
}

function mercatorYToLat(y) {
    const clamped = Math.max(0, Math.min(1, y));
    const n = Math.PI - 2 * Math.PI * clamped;
    return (180 / Math.PI) * Math.atan(Math.sinh(n));
}

function lngToMercatorX(lng) {
    return (lng + 180) / 360;
}

function mercatorXToLng(x) {
    return x * 360 - 180;
}

function getHeatmapOverlayClass() {
    if (typeof google === 'undefined' || !google.maps || !google.maps.OverlayView) {
        return null;
    }
    if (_HeatmapOverlayClass && _HeatmapOverlayBaseRef === google.maps.OverlayView) {
        return _HeatmapOverlayClass;
    }

    class AgentCanvasHeatmapOverlay extends google.maps.OverlayView {
        constructor(samples, options) {
            super();
            this.samples = samples || [];
            this.options = options || {};
            this.canvas = null;
            this._mapListeners = [];
            this._bounds = null;
            this._rasterized = false;
            this._rasterizeCount = 0;
            this._lastImageData = null;
        }

        onAdd() {
            const doc = typeof document !== 'undefined' ? document : null;
            if (!doc) return;
            const canvas = doc.createElement('canvas');
            canvas.className = 'agent-heatmap-canvas';
            canvas.style.position = 'absolute';
            canvas.style.pointerEvents = 'none';
            canvas.style.userSelect = 'none';
            canvas.style.webkitUserSelect = 'none';
            canvas.style.left = '0px';
            canvas.style.top = '0px';
            this.canvas = canvas;

            const panes = typeof this.getPanes === 'function' ? this.getPanes() : null;
            const targetPane = panes && (panes.overlayLayer || panes.mapPane);
            if (targetPane && typeof targetPane.appendChild === 'function') {
                targetPane.appendChild(canvas);
            }

            const map = typeof this.getMap === 'function' ? this.getMap() : null;
            if (map && typeof map.addListener === 'function') {
                this._mapListeners.push(map.addListener('zoom_changed', () => this._updatePosition()));
            }
        }

        _rasterize(map) {
            if (!this.canvas || this._rasterized) return;
            this._rasterized = true;

            if (this.samples.length === 0) {
                this._bounds = null;
                return;
            }

            let minLat = Infinity;
            let maxLat = -Infinity;
            let minMx = Infinity;
            let maxMx = -Infinity;
            let minMy = Infinity;
            let maxMy = -Infinity;
            const sampleCoords = [];
            for (let i = 0; i < this.samples.length; i++) {
                const s = this.samples[i];
                if (!s || !Number.isFinite(s.lat) || !Number.isFinite(s.lng)) continue;
                const mx = lngToMercatorX(s.lng);
                const my = latToMercatorY(s.lat);
                if (s.lat < minLat) minLat = s.lat;
                if (s.lat > maxLat) maxLat = s.lat;
                if (mx < minMx) minMx = mx;
                if (mx > maxMx) maxMx = mx;
                if (my < minMy) minMy = my;
                if (my > maxMy) maxMy = my;
                sampleCoords.push({ mx, my, weight: s.weight });
            }
            if (sampleCoords.length === 0) {
                this._bounds = null;
                return;
            }
            const midLat = (minLat + maxLat) * 0.5;

            let radiusM;
            if (
                Number.isFinite(this.options.radiusPx) &&
                this.options.radiusPx > 0 &&
                !this.options.hasExplicitRadiusM
            ) {
                const refZoom = (map && typeof map.getZoom === 'function' && Number.isFinite(map.getZoom()))
                    ? map.getZoom()
                    : 17;
                const metersPerPx = Math.max(
                    0.01,
                    (156543.03392 * Math.cos((midLat * Math.PI) / 180)) / Math.pow(2, refZoom)
                );
                radiusM = Math.max(0.25, this.options.radiusPx * metersPerPx);
            } else {
                radiusM = (Number.isFinite(this.options.radiusM) && this.options.radiusM > 0)
                    ? this.options.radiusM
                    : 5.0;
            }

            const cosLat = Math.max(1e-4, Math.cos((midLat * Math.PI) / 180));
            const worldUnitsPerMeter = 1 / (EARTH_CIRCUMFERENCE_M * cosLat);
            const radiusWorld = radiusM * worldUnitsPerMeter;
            const padWorld = Math.max(radiusWorld * 3.0, 1e-8);

            const westMx = minMx - padWorld;
            const eastMx = maxMx + padWorld;
            const northMy = Math.max(0, minMy - padWorld);
            const southMy = Math.min(1, maxMy + padWorld);

            this._bounds = {
                swLat: mercatorYToLat(southMy),
                swLng: mercatorXToLng(westMx),
                neLat: mercatorYToLat(northMy),
                neLng: mercatorXToLng(eastMx)
            };

            const MAX_RASTER_DIM = 1024;
            const MIN_RASTER_DIM = 96;
            const spanMx = Math.max(1e-10, eastMx - westMx);
            const spanMy = Math.max(1e-10, southMy - northMy);
            const spanXM = spanMx / worldUnitsPerMeter;
            const spanYM = spanMy / worldUnitsPerMeter;
            const maxSpanM = Math.max(spanXM, spanYM, 1e-3);
            const desiredPxPerM = Math.max(1.5, Math.min(8.0, 10.0 / Math.max(0.5, radiusM)));
            const pxPerM = Math.min(MAX_RASTER_DIM / maxSpanM, Math.max(desiredPxPerM, MIN_RASTER_DIM / maxSpanM));
            const rasterW = Math.max(1, Math.min(MAX_RASTER_DIM, Math.round(spanXM * pxPerM)));
            const rasterH = Math.max(1, Math.min(MAX_RASTER_DIM, Math.round(spanYM * pxPerM)));

            this.canvas.width = rasterW;
            this.canvas.height = rasterH;

            const ctx = typeof this.canvas.getContext === 'function' ? this.canvas.getContext('2d') : null;
            if (!ctx) return;
            if (typeof ctx.clearRect === 'function') {
                ctx.clearRect(0, 0, rasterW, rasterH);
            }

            const rPx = Math.max(1.5, radiusM * pxPerM);
            const sigma = Math.max(1.0, rPx / 2.0);
            const kRad = Math.min(150, Math.max(2, Math.ceil(sigma * 2.5)));
            const twoSigmaSq = 2 * sigma * sigma;

            const kernel1D = new Float32Array(2 * kRad + 1);
            for (let d = -kRad; d <= kRad; d++) {
                kernel1D[d + kRad] = Math.exp(-(d * d) / twoSigmaSq);
            }

            const gridLen = rasterW * rasterH;
            const wSum = new Float32Array(gridLen);
            const kSum = new Float32Array(gridLen);
            const kPeak = new Float32Array(gridLen);

            for (let i = 0; i < sampleCoords.length; i++) {
                const s = sampleCoords[i];
                const cx = Math.round(((s.mx - westMx) / spanMx) * rasterW);
                const cy = Math.round(((s.my - northMy) / spanMy) * rasterH);
                if (cx + kRad < 0 || cx - kRad >= rasterW || cy + kRad < 0 || cy - kRad >= rasterH) {
                    continue;
                }

                const yStart = Math.max(0, cy - kRad);
                const yEnd = Math.min(rasterH - 1, cy + kRad);
                const xStart = Math.max(0, cx - kRad);
                const xEnd = Math.min(rasterW - 1, cx + kRad);

                for (let py = yStart; py <= yEnd; py++) {
                    const ky = kernel1D[py - cy + kRad];
                    const rowOffset = py * rasterW;
                    for (let px = xStart; px <= xEnd; px++) {
                        const kVal = ky * kernel1D[px - cx + kRad];
                        if (kVal < 0.01) continue;
                        const idx = rowOffset + px;
                        wSum[idx] += kVal * s.weight;
                        kSum[idx] += kVal;
                        if (kVal > kPeak[idx]) {
                            kPeak[idx] = kVal;
                        }
                    }
                }
            }

            const lut = buildColormapLut(this.options.colormap || 'turbo');
            const [dMin, dMax] = this.options.domain || [0, 1];
            const span = (dMax - dMin) || 1;
            const opacity = Number.isFinite(this.options.opacity) ? this.options.opacity : 0.75;
            const isDensityMode = Boolean(this.options.densityMode);

            let maxKSum = 1;
            if (isDensityMode) {
                for (let i = 0; i < gridLen; i++) {
                    if (kSum[i] > maxKSum) maxKSum = kSum[i];
                }
            }

            const imgData = typeof ctx.createImageData === 'function'
                ? ctx.createImageData(rasterW, rasterH)
                : { data: new Uint8ClampedArray(gridLen * 4), width: rasterW, height: rasterH };
            const rgba = imgData.data;

            for (let i = 0; i < gridLen; i++) {
                const ks = kSum[i];
                if (ks < 0.02) continue;
                let t;
                let alphaFactor;
                if (isDensityMode) {
                    t = Math.max(0, Math.min(1, ks / maxKSum));
                    alphaFactor = opacity * Math.min(1, t * 1.15);
                } else {
                    const localVal = wSum[i] / ks;
                    t = Math.max(0, Math.min(1, (localVal - dMin) / span));
                    const env = Math.min(1, kPeak[i] * 1.35);
                    alphaFactor = opacity * env * Math.max(0.3, Math.min(1, 0.35 + 0.65 * t));
                }
                const [r, g, b] = lut[Math.round(t * 255)];
                const off = i * 4;
                rgba[off] = r;
                rgba[off + 1] = g;
                rgba[off + 2] = b;
                rgba[off + 3] = Math.round(Math.max(0, Math.min(1, alphaFactor)) * 255);
            }

            if (typeof ctx.putImageData === 'function') {
                ctx.putImageData(imgData, 0, 0);
            }
            this._lastImageData = imgData;
            this._rasterizeCount++;
        }

        _updatePosition() {
            if (!this.canvas || !this._bounds) return;
            const projection = typeof this.getProjection === 'function' ? this.getProjection() : null;
            if (!projection || typeof projection.fromLatLngToDivPixel !== 'function') return;

            const makeLatLng = (lat, lng) => (google.maps.LatLng
                ? new google.maps.LatLng(lat, lng)
                : { lat: () => lat, lng: () => lng });

            const swPx = projection.fromLatLngToDivPixel(makeLatLng(this._bounds.swLat, this._bounds.swLng));
            const nePx = projection.fromLatLngToDivPixel(makeLatLng(this._bounds.neLat, this._bounds.neLng));
            if (
                !swPx || !nePx ||
                !Number.isFinite(swPx.x) || !Number.isFinite(swPx.y) ||
                !Number.isFinite(nePx.x) || !Number.isFinite(nePx.y)
            ) {
                return;
            }

            const left = Math.min(swPx.x, nePx.x);
            const top = Math.min(nePx.y, swPx.y);
            const width = Math.max(1, Math.abs(nePx.x - swPx.x));
            const height = Math.max(1, Math.abs(swPx.y - nePx.y));

            this.canvas.style.left = `${left}px`;
            this.canvas.style.top = `${top}px`;
            this.canvas.style.width = `${width}px`;
            this.canvas.style.height = `${height}px`;
        }

        draw() {
            if (!this.canvas) return;
            if (!this._rasterized) {
                this._rasterize(typeof this.getMap === 'function' ? this.getMap() : null);
            }
            this._updatePosition();
        }

        onRemove() {
            if (this._mapListeners && this._mapListeners.length > 0) {
                this._mapListeners.forEach((l) => {
                    if (l && typeof l.remove === 'function') l.remove();
                    else if (typeof google !== 'undefined' && google.maps && google.maps.event && google.maps.event.removeListener) {
                        google.maps.event.removeListener(l);
                    }
                });
                this._mapListeners = [];
            }
            if (this.canvas && this.canvas.parentNode) {
                this.canvas.parentNode.removeChild(this.canvas);
            }
            this.canvas = null;
            this._bounds = null;
            this._rasterized = false;
        }
    }

    _HeatmapOverlayClass = AgentCanvasHeatmapOverlay;
    _HeatmapOverlayBaseRef = google.maps.OverlayView;
    return _HeatmapOverlayClass;
}

function attachVectorLayer(entry) {
    if (!state.map || typeof google === 'undefined' || !google.maps || !google.maps.Data) {
        return;
    }
    const geojson = entry.geojson;
    if (!geojson) return;

    const meta = (geojson.metadata && typeof geojson.metadata === 'object')
        ? geojson.metadata
        : (entry.descriptor.metadata || {});
    const defaultStyle = (meta.style && typeof meta.style === 'object') ? meta.style : {};
    const valueProp = meta.value_property ? String(meta.value_property) : 'value';
    const hasColormap = Boolean(meta.colormap || meta.value_property || meta.domain);
    const colormap = meta.colormap ? String(meta.colormap) : 'turbo';
    const domain = computeFeatureValueDomain(geojson, valueProp, meta.domain);

    entry.computedDomain = domain;
    entry.usesColormap = hasColormap;
    entry.colormap = colormap;
    entry.unit = meta.unit ? String(meta.unit) : '';

    const dataLayer = new google.maps.Data({ map: state.map });
    dataLayer.addGeoJson(geojson);

    dataLayer.setStyle((feature) => {
        const getProp = (k) => (feature && typeof feature.getProperty === 'function' ? feature.getProperty(k) : undefined);

        let mappedHex = null;
        if (hasColormap) {
            const rawV = Number(getProp(valueProp));
            if (Number.isFinite(rawV)) {
                const span = (domain[1] - domain[0]) || 1;
                mappedHex = sampleColormapHex(colormap, (rawV - domain[0]) / span);
            }
        }

        const explicitStroke = getProp('strokeColor') || getProp('stroke') || getProp('color') || defaultStyle.strokeColor || defaultStyle.stroke;
        const explicitFill = getProp('fillColor') || getProp('fill') || defaultStyle.fillColor || defaultStyle.fill;
        const strokeColor = String(explicitStroke || mappedHex || '#38bdf8');
        const fillColor = String(explicitFill || mappedHex || strokeColor);

        const baseOpacity = Number.isFinite(Number(meta.opacity)) ? Number(meta.opacity) : undefined;
        const strokeOpacity = Number(getProp('strokeOpacity') ?? defaultStyle.strokeOpacity ?? baseOpacity ?? 0.9);
        const strokeWeight = Number(getProp('strokeWeight') ?? defaultStyle.strokeWeight ?? 3);
        const fillOpacity = Number(
            getProp('fillOpacity') ?? defaultStyle.fillOpacity ?? (baseOpacity !== undefined ? baseOpacity * 0.45 : 0.35)
        );
        const radius = Number(getProp('radius') ?? defaultStyle.radius ?? 5);
        const zIndex = Number(getProp('zIndex') ?? defaultStyle.zIndex ?? 20);
        const featLabel = getProp('label');

        const circlePath = (google.maps.SymbolPath && google.maps.SymbolPath.CIRCLE !== undefined)
            ? google.maps.SymbolPath.CIRCLE
            : 0;

        const styleObj = {
            strokeColor,
            strokeOpacity,
            strokeWeight,
            fillColor,
            fillOpacity,
            zIndex,
            icon: {
                path: circlePath,
                scale: radius,
                fillColor,
                fillOpacity: Number(getProp('fillOpacity') ?? baseOpacity ?? 0.85),
                strokeColor,
                strokeWeight: Math.max(1, Math.min(2.5, strokeWeight * 0.5))
            }
        };
        if (featLabel !== undefined && featLabel !== null && String(featLabel).trim() !== '') {
            styleObj.title = String(featLabel);
        }
        return styleObj;
    });

    if (typeof dataLayer.addListener === 'function') {
        dataLayer.addListener('mouseover', (event) => {
            if (!event || !event.feature || typeof event.feature.getProperty !== 'function') return;
            const tipText = event.feature.getProperty('tooltip') || event.feature.getProperty('label');
            if (!tipText) return;
            if (google.maps.InfoWindow && event.latLng) {
                if (!_sharedInfoWindow) {
                    _sharedInfoWindow = new google.maps.InfoWindow({ disableAutoPan: true });
                }
                _sharedInfoWindow.setContent(
                    `<div class="agent-overlay-infowindow">${escapeHtml(tipText)}</div>`
                );
                _sharedInfoWindow.setPosition(event.latLng);
                _sharedInfoWindow.open(state.map);
            }
        });
        dataLayer.addListener('mouseout', () => {
            if (_sharedInfoWindow && typeof _sharedInfoWindow.close === 'function') {
                _sharedInfoWindow.close();
            }
        });
    }

    entry.dataLayer = dataLayer;
}

function attachHeatmapLayer(entry) {
    if (!state.map) return;
    const HeatmapCls = getHeatmapOverlayClass();
    if (!HeatmapCls || !entry.geojson) return;

    const geojson = entry.geojson;
    const meta = (geojson.metadata && typeof geojson.metadata === 'object')
        ? geojson.metadata
        : (entry.descriptor.metadata || {});
    const valueProp = meta.value_property ? String(meta.value_property) : 'weight';
    const samples = extractHeatmapSamples(geojson, valueProp);

    let minW = Infinity;
    let maxW = -Infinity;
    for (const s of samples) {
        if (s.weight < minW) minW = s.weight;
        if (s.weight > maxW) maxW = s.weight;
    }
    const densityMode = Boolean(
        meta.mode === 'density' ||
        (!meta.domain && !meta.value_property && (minW === maxW || samples.length === 0))
    );
    const domain = computeFeatureValueDomain(
        geojson,
        valueProp,
        meta.domain || (Number.isFinite(minW) && Number.isFinite(maxW) && minW !== maxW ? [minW, maxW] : [0, 1])
    );
    const colormap = meta.colormap ? String(meta.colormap) : 'turbo';

    entry.computedDomain = domain;
    entry.usesColormap = true;
    entry.colormap = colormap;
    entry.unit = meta.unit ? String(meta.unit) : '';

    const rawRadiusM = Number(meta.radius_m);
    const hasExplicitRadiusM = Number.isFinite(rawRadiusM) && rawRadiusM > 0;
    const overlay = new HeatmapCls(samples, {
        colormap,
        domain,
        opacity: Number.isFinite(Number(meta.opacity)) ? Number(meta.opacity) : 0.75,
        radiusM: hasExplicitRadiusM ? rawRadiusM : 5.0,
        hasExplicitRadiusM,
        radiusPx: Number.isFinite(Number(meta.radius_px)) ? Number(meta.radius_px) : null,
        densityMode
    });
    overlay.setMap(state.map);
    entry.heatmapOverlay = overlay;
}

const BUILTIN_GAZE_SIGHTLINE_SPEC = {
    schema: 'brbr.cursor_overlay.v1',
    id: 'gaze_sightline',
    label: 'Driver Gaze',
    render: 'cursor',
    angle_channels: ['Gaze Heading'],
    primitives: [
        {
            type: 'kart_marker',
            radius_px: 5
        },
        {
            type: 'ray',
            heading_channel: 'Gaze Heading',
            length_m: 60,
            width: 2,
            opacity: 0.95
        }
    ]
};

let _CursorOverlayClass = null;
let _CursorOverlayBaseRef = null;
const _cursorChannelCache = new WeakMap();

export function cursorChannelFieldKey(channelName) {
    return `_ov_ch_${String(channelName).trim().toLowerCase()}`;
}

function offsetLatLngMeters(lat, lng, distanceM, headingDeg) {
    const radLat = (lat * Math.PI) / 180;
    const radBrng = (headingDeg * Math.PI) / 180;
    const mPerDegLat = 111132.954 - 559.822 * Math.cos(2 * radLat) + 1.175 * Math.cos(4 * radLat);
    const mPerDegLng = Math.max(1.0, (Math.PI / 180) * 6378137.0 * Math.cos(radLat));
    return {
        lat: lat + (distanceM * Math.cos(radBrng)) / mPerDegLat,
        lng: lng + (distanceM * Math.sin(radBrng)) / mPerDegLng
    };
}

function approxHeadingDeg(lat1, lng1, lat2, lng2) {
    const midLat = (((lat1 + lat2) * 0.5) * Math.PI) / 180;
    const dNorth = (lat2 - lat1) * 111132.954;
    const dEast = (lng2 - lng1) * ((Math.PI / 180) * 6378137.0 * Math.cos(midLat));
    const distM = Math.hypot(dNorth, dEast);
    if (distM < 1e-3) return null;
    return {
        distM,
        headingDeg: ((Math.atan2(dEast, dNorth) * 180) / Math.PI + 360) % 360
    };
}

export function interpolateCursorSample(points, targetDist, fields = [], angleFields = [], signedAngleFields = []) {
    if (!Array.isArray(points) || points.length === 0 || !Number.isFinite(targetDist)) {
        return null;
    }
    const n = points.length;
    const firstDist = points[0].dist;
    const lastDist = points[n - 1].dist;
    if (!Number.isFinite(firstDist) || !Number.isFinite(lastDist)) {
        return null;
    }
    if (targetDist < firstDist - 0.5 || targetDist > lastDist + 0.5) {
        return null;
    }

    const clampedDist = Math.max(firstDist, Math.min(lastDist, targetDist));
    let lo = 0;
    let hi = n - 1;
    if (n > 1) {
        while (hi - lo > 1) {
            const mid = (lo + hi) >> 1;
            if (points[mid].dist <= clampedDist) lo = mid;
            else hi = mid;
        }
    }

    const p0 = points[lo];
    const p1 = points[hi];
    const lat0 = p0.lat;
    const lat1 = p1.lat;
    const lng0 = p0.lng !== undefined ? p0.lng : p0.lon;
    const lng1 = p1.lng !== undefined ? p1.lng : p1.lon;
    if (
        typeof lat0 !== 'number' || !Number.isFinite(lat0) ||
        typeof lat1 !== 'number' || !Number.isFinite(lat1) ||
        typeof lng0 !== 'number' || !Number.isFinite(lng0) ||
        typeof lng1 !== 'number' || !Number.isFinite(lng1)
    ) {
        return null;
    }

    const span = p1.dist - p0.dist;
    const frac = span > 0 ? Math.max(0, Math.min(1, (clampedDist - p0.dist) / span)) : 0;
    const out = {
        dist: clampedDist,
        lat: lat0 + frac * (lat1 - lat0),
        lng: lng0 + frac * (lng1 - lng0)
    };

    const angleSet = new Set(Array.isArray(angleFields) ? angleFields : []);
    const signedAngleSet = new Set(Array.isArray(signedAngleFields) ? signedAngleFields : []);
    for (const f of fields || []) {
        const v0 = p0[f];
        const v1 = p1[f];
        const ok0 = typeof v0 === 'number' && Number.isFinite(v0);
        const ok1 = typeof v1 === 'number' && Number.isFinite(v1);
        if (lo === hi || clampedDist === p0.dist) {
            out[f] = ok0 ? v0 : null;
        } else if (clampedDist === p1.dist) {
            out[f] = ok1 ? v1 : null;
        } else if (!ok0 || !ok1) {
            out[f] = null;
        } else if (angleSet.has(f)) {
            const delta = ((((v1 - v0) % 360) + 540) % 360) - 180;
            out[f] = ((v0 + frac * delta) % 360 + 360) % 360;
        } else if (signedAngleSet.has(f)) {
            const delta = ((((v1 - v0) % 360) + 540) % 360) - 180;
            out[f] = ((((v0 + frac * delta) + 180) % 360) + 360) % 360 - 180;
        } else {
            out[f] = v0 + frac * (v1 - v0);
        }
    }
    return out;
}

function getSpecPrimitives(spec) {
    if (!spec || typeof spec !== 'object') return [];
    if (Array.isArray(spec.primitives)) return spec.primitives;
    const fallback = [];
    if (spec.target_lat_channel || spec.target_lon_channel || spec.heading_channel) {
        fallback.push({
            type: 'kart_marker',
            radius_px: 5
        });
        fallback.push({
            type: 'ray',
            lat_channel: spec.target_lat_channel,
            lon_channel: spec.target_lon_channel,
            heading_channel: spec.heading_channel,
            length_channel: spec.length_channel,
            length_m: spec.length_m,
            cone_deg: spec.cone_deg
        });
        if (spec.target_lat_channel || spec.target_lon_channel || spec.badge_template || spec.value_channel) {
            fallback.push({
                type: 'target',
                lat_channel: spec.target_lat_channel,
                lon_channel: spec.target_lon_channel,
                heading_channel: spec.heading_channel,
                length_channel: spec.length_channel,
                length_m: spec.length_m,
                value_channel: spec.value_channel,
                colormap: spec.colormap,
                domain: spec.domain,
                badge_template: spec.badge_template
            });
        }
    }
    return fallback;
}

function collectCursorSpecChannels(spec) {
    const names = new Set();
    const primitives = getSpecPrimitives(spec);
    const channelProps = [
        'lat_channel', 'lon_channel', 'heading_channel', 'length_channel', 'value_channel'
    ];
    for (const prim of primitives) {
        if (!prim || typeof prim !== 'object') continue;
        for (const prop of channelProps) {
            if (prim[prop]) names.add(String(prim[prop]).trim());
        }
        if (typeof prim.badge_template === 'string') {
            const re = /\{([^}:]+)(?::[^}]*)?\}/g;
            let m;
            while ((m = re.exec(prim.badge_template)) !== null) {
                if (m[1]) names.add(String(m[1]).trim());
            }
        }
    }
    return Array.from(names).filter(Boolean);
}

async function ensureCursorChannelsLoaded(spec) {
    const channelNames = collectCursorSpecChannels(spec);
    if (channelNames.length === 0 || !Array.isArray(state.allSessionsData)) return;

    const tasks = [];
    for (const session of state.allSessionsData) {
        if (!session || !session.session_id || !Array.isArray(session.columns) || !Array.isArray(session.laps)) {
            continue;
        }
        for (const chName of channelNames) {
            const propKey = cursorChannelFieldKey(chName);
            const targetLower = chName.toLowerCase();
            const exactCol = session.columns.find((c) => String(c).toLowerCase() === targetLower);
            if (!exactCol) continue;

            const needsPopulate = session.laps.some((lapMeta) => {
                const lapId = `${session.session_id}-${lapMeta.lap_num}`;
                const lap = state.lapDataLookup && state.lapDataLookup[lapId];
                return Boolean(lap && Array.isArray(lap.points) && lap.points.length > 0 && lap.points[0][propKey] === undefined);
            });
            if (!needsPopulate) continue;

            let sessionMap = _cursorChannelCache.get(session);
            if (!sessionMap) {
                sessionMap = new Map();
                _cursorChannelCache.set(session, sessionMap);
            }
            let valsPromise = sessionMap.get(exactCol);
            if (!valsPromise) {
                valsPromise = fetchTelemetryChannel(session.session_id, exactCol, session.csv_file)
                    .catch((err) => {
                        sessionMap.delete(exactCol);
                        console.warn(`[Overlays] Failed to load cursor channel ${exactCol}:`, err);
                        return null;
                    });
                sessionMap.set(exactCol, valsPromise);
            }

            tasks.push(
                valsPromise.then((values) => {
                    if (!Array.isArray(values)) return;
                    for (const lapMeta of session.laps) {
                        const lapId = `${session.session_id}-${lapMeta.lap_num}`;
                        const lap = state.lapDataLookup && state.lapDataLookup[lapId];
                        if (!lap || !Array.isArray(lap.points)) continue;
                        const startIdx = Number(lapMeta.start_idx) || 0;
                        for (let i = 0; i < lap.points.length; i++) {
                            const gIdx = startIdx + i;
                            const rawV = gIdx < values.length ? values[gIdx] : null;
                            lap.points[i][propKey] = (typeof rawV === 'number' && Number.isFinite(rawV)) ? rawV : null;
                        }
                    }
                })
            );
        }
    }

    if (tasks.length > 0) {
        await Promise.all(tasks);
    }
}

function getCursorVisibleLaps() {
    if (!state.lapDataLookup) return [];
    const activeGroups = typeof state.getActiveGroups === 'function' ? state.getActiveGroups() : ['A', 'B'];
    const mapSelections = typeof state.getGroupSelections === 'function'
        ? state.getGroupSelections('map')
        : (state.groupSelectionsMap || state.groupSelections);
    const out = [];
    const seen = new Set();

    for (const g of activeGroups) {
        const isVis = typeof state.isGroupVisible === 'function'
            ? state.isGroupVisible(g, 'map')
            : (state.groupVisibilityMap ? Boolean(state.groupVisibilityMap[g]) : true);
        if (!isVis) continue;

        const sel = mapSelections && mapSelections[g];
        if (!sel || typeof sel[Symbol.iterator] !== 'function') continue;

        const color = getGroupColor(g);
        const lapIds = Array.from(sel);
        lapIds.forEach((lapId) => {
            if (seen.has(lapId)) return;
            const lap = state.lapDataLookup[lapId];
            if (!lap || !Array.isArray(lap.points) || lap.points.length === 0) return;
            seen.add(lapId);
            const alpha = 1.0;
            out.push({ lapId, lap, group: g, color, alpha });
        });
    }
    return out;
}

function resolvePointFieldKey(samplePoint, channelName) {
    if (!channelName) return null;
    const raw = String(channelName).trim();
    if (samplePoint && samplePoint[raw] !== undefined) return raw;
    const ovKey = cursorChannelFieldKey(raw);
    if (samplePoint && samplePoint[ovKey] !== undefined) return ovKey;
    const customKey = `_custom_${raw}`;
    if (samplePoint && samplePoint[customKey] !== undefined) return customKey;
    return ovKey;
}

function formatBadgeTemplate(template, sample, fieldMap) {
    if (!template || !sample) return '';
    return String(template).replace(/\{([^}:]+)(?::([^}]*))?\}/g, (_match, rawName, fmtSpec) => {
        const key = fieldMap.get(String(rawName).trim());
        const val = key ? sample[key] : null;
        if (typeof val !== 'number' || !Number.isFinite(val)) return '—';
        if (!fmtSpec) {
            return Math.abs(val) >= 100 ? val.toFixed(0) : val.toFixed(1);
        }
        const m = String(fmtSpec).match(/^(\+?)\.?(\d+)?f$/i);
        if (!m) {
            return String(val);
        }
        const showPlus = m[1] === '+';
        const decimals = m[2] !== undefined ? parseInt(m[2], 10) : 1;
        const prefix = showPlus && val >= 0 ? '+' : '';
        return `${prefix}${val.toFixed(decimals)}`;
    });
}

function getCursorOverlayClass() {
    if (typeof google === 'undefined' || !google.maps || !google.maps.OverlayView) {
        return null;
    }
    if (_CursorOverlayClass && _CursorOverlayBaseRef === google.maps.OverlayView) {
        return _CursorOverlayClass;
    }

    class AgentCanvasCursorOverlay extends google.maps.OverlayView {
        constructor(spec, targetDist = 0) {
            super();
            this.spec = spec || {};
            this.targetDist = Number.isFinite(targetDist) ? targetDist : 0;
            this.canvas = null;
            this._mapListeners = [];
        }

        setTargetDistance(targetDist) {
            if (!Number.isFinite(targetDist)) return;
            this.targetDist = targetDist;
            this.draw();
        }

        onAdd() {
            const doc = typeof document !== 'undefined' ? document : null;
            if (!doc) return;
            const canvas = doc.createElement('canvas');
            canvas.className = 'agent-cursor-canvas';
            canvas.style.position = 'absolute';
            canvas.style.pointerEvents = 'none';
            canvas.style.left = '0px';
            canvas.style.top = '0px';
            canvas.style.zIndex = '40';
            this.canvas = canvas;

            const panes = typeof this.getPanes === 'function' ? this.getPanes() : null;
            const targetPane = panes && (panes.overlayMouseTarget || panes.overlayLayer || panes.mapPane);
            if (targetPane && typeof targetPane.appendChild === 'function') {
                targetPane.appendChild(canvas);
            }

            const map = typeof this.getMap === 'function' ? this.getMap() : null;
            if (map && typeof map.addListener === 'function') {
                this._mapListeners.push(map.addListener('bounds_changed', () => this.draw()));
                this._mapListeners.push(map.addListener('zoom_changed', () => this.draw()));
            }
        }

        draw() {
            if (!this.canvas) return;
            const projection = typeof this.getProjection === 'function' ? this.getProjection() : null;
            const map = typeof this.getMap === 'function' ? this.getMap() : null;
            if (!projection || !map) return;

            const mapDiv = (typeof map.getDiv === 'function' && map.getDiv()) ||
                (typeof document !== 'undefined' ? document.getElementById('map') : null);
            const width = Math.max(1, (mapDiv && mapDiv.clientWidth) || 512);
            const height = Math.max(1, (mapDiv && mapDiv.clientHeight) || 512);

            if (this.canvas.width !== width) this.canvas.width = width;
            if (this.canvas.height !== height) this.canvas.height = height;
            this.canvas.style.width = `${width}px`;
            this.canvas.style.height = `${height}px`;

            const centerObj = typeof map.getCenter === 'function' ? map.getCenter() : null;
            const centerLat = centerObj ? (typeof centerObj.lat === 'function' ? centerObj.lat() : Number(centerObj.lat || 0)) : 0;
            const centerLng = centerObj ? (typeof centerObj.lng === 'function' ? centerObj.lng() : Number(centerObj.lng || 0)) : 0;

            let originX = 0;
            let originY = 0;
            if (typeof projection.fromLatLngToDivPixel === 'function') {
                const centerLatLng = (google.maps.LatLng && !(centerObj && typeof centerObj.lat === 'function'))
                    ? new google.maps.LatLng(centerLat, centerLng)
                    : (centerObj || { lat: () => centerLat, lng: () => centerLng });
                const centerPx = projection.fromLatLngToDivPixel(centerLatLng);
                if (centerPx && Number.isFinite(centerPx.x) && Number.isFinite(centerPx.y)) {
                    originX = Math.round(centerPx.x - width / 2);
                    originY = Math.round(centerPx.y - height / 2);
                }
            }
            this.canvas.style.left = `${originX}px`;
            this.canvas.style.top = `${originY}px`;

            const ctx = typeof this.canvas.getContext === 'function' ? this.canvas.getContext('2d') : null;
            if (!ctx) return;
            if (typeof ctx.clearRect === 'function') {
                ctx.clearRect(0, 0, width, height);
            }

            const toCanvasPx = (lat, lng) => {
                if (typeof lat !== 'number' || !Number.isFinite(lat) || typeof lng !== 'number' || !Number.isFinite(lng)) {
                    return null;
                }
                const ll = google.maps.LatLng
                    ? new google.maps.LatLng(lat, lng)
                    : { lat: () => lat, lng: () => lng };
                const pt = projection.fromLatLngToDivPixel(ll);
                if (!pt || !Number.isFinite(pt.x) || !Number.isFinite(pt.y)) return null;
                return { x: pt.x - originX, y: pt.y - originY };
            };

            const visibleLaps = getCursorVisibleLaps();
            if (visibleLaps.length === 0) return;

            const primitives = getSpecPrimitives(this.spec);
            const rawChannels = collectCursorSpecChannels(this.spec);
            const explicitAngleSet = new Set(
                Array.isArray(this.spec.angle_channels) ? this.spec.angle_channels.map(String) : []
            );
            const explicitSignedAngleSet = new Set(
                Array.isArray(this.spec.signed_angle_channels) ? this.spec.signed_angle_channels.map(String) : []
            );
            for (const prim of primitives) {
                if (prim && prim.heading_channel) {
                    explicitAngleSet.add(String(prim.heading_channel));
                }
            }

            const resolvePrimEndpoint = (sample, prim, fieldMap) => {
                const latKey = prim.lat_channel ? fieldMap.get(String(prim.lat_channel).trim()) : null;
                const lonKey = prim.lon_channel ? fieldMap.get(String(prim.lon_channel).trim()) : null;
                if (latKey && lonKey) {
                    const tLat = sample[latKey];
                    const tLon = sample[lonKey];
                    if (typeof tLat === 'number' && Number.isFinite(tLat) && typeof tLon === 'number' && Number.isFinite(tLon)) {
                        return { lat: tLat, lng: tLon };
                    }
                }
                const hdgKey = prim.heading_channel ? fieldMap.get(String(prim.heading_channel).trim()) : null;
                const lenKey = prim.length_channel ? fieldMap.get(String(prim.length_channel).trim()) : null;
                const fixedLen = Number(prim.length_m);
                const lenM = lenKey && typeof sample[lenKey] === 'number' && Number.isFinite(sample[lenKey])
                    ? sample[lenKey]
                    : (Number.isFinite(fixedLen) ? fixedLen : null);
                if (hdgKey && typeof sample[hdgKey] === 'number' && Number.isFinite(sample[hdgKey]) && lenM !== null && lenM > 0) {
                    return offsetLatLngMeters(sample.lat, sample.lng, lenM, sample[hdgKey]);
                }
                return null;
            };

            for (const { lap, color, alpha } of visibleLaps) {
                const pts = lap.points;
                const firstPt = pts[0];
                const fieldMap = new Map();
                const interpFields = [];
                const angleFields = [];
                const signedAngleFields = [];
                for (const ch of rawChannels) {
                    const pk = resolvePointFieldKey(firstPt, ch);
                    fieldMap.set(ch, pk);
                    if (pk && !interpFields.includes(pk)) {
                        interpFields.push(pk);
                        if (explicitAngleSet.has(ch)) {
                            angleFields.push(pk);
                        } else if (explicitSignedAngleSet.has(ch)) {
                            signedAngleFields.push(pk);
                        }
                    }
                }

                const curSample = interpolateCursorSample(
                    pts, this.targetDist, interpFields, angleFields, signedAngleFields
                );
                if (!curSample) continue;
                const kartPx = toCanvasPx(curSample.lat, curSample.lng);
                if (!kartPx) continue;

                for (const prim of primitives) {
                    if (!prim || !prim.type) continue;
                    const strokeStyle = String((prim.style && prim.style.color) || color);

                    if (prim.type === 'trail') {
                        const lookback = Number.isFinite(Number(prim.lookback_m)) ? Number(prim.lookback_m) : 35;
                        const stepM = Math.max(0.5, Number.isFinite(Number(prim.step_m)) ? Number(prim.step_m) : 2.5);
                        const maxJumpM = Number.isFinite(Number(prim.max_jump_m)) ? Number(prim.max_jump_m) : 25;
                        const dStart = Math.max(pts[0].dist, this.targetDist - lookback);
                        if (this.targetDist <= dStart) continue;

                        ctx.save();
                        ctx.strokeStyle = strokeStyle;
                        ctx.lineWidth = Number(prim.width) || 2.5;
                        ctx.globalAlpha = (Number.isFinite(Number(prim.opacity)) ? Number(prim.opacity) : 0.45) * alpha;
                        ctx.lineCap = 'round';
                        ctx.lineJoin = 'round';
                        ctx.beginPath();
                        let drawing = false;
                        let prevCoord = null;
                        for (let d = dStart; d <= this.targetDist + 1e-6; d += stepM) {
                            const queryD = Math.min(d, this.targetDist);
                            const trSample = interpolateCursorSample(
                                pts, queryD, interpFields, angleFields, signedAngleFields
                            );
                            const endCoord = trSample ? resolvePrimEndpoint(trSample, prim, fieldMap) : null;
                            const endPx = endCoord ? toCanvasPx(endCoord.lat, endCoord.lng) : null;
                            if (!endPx) {
                                drawing = false;
                                prevCoord = null;
                            } else {
                                if (drawing && prevCoord) {
                                    const seg = approxHeadingDeg(
                                        prevCoord.lat, prevCoord.lng, endCoord.lat, endCoord.lng
                                    );
                                    if (seg && seg.distM > maxJumpM) {
                                        drawing = false;
                                    }
                                }
                                if (!drawing) {
                                    ctx.moveTo(endPx.x, endPx.y);
                                    drawing = true;
                                } else {
                                    ctx.lineTo(endPx.x, endPx.y);
                                }
                                prevCoord = endCoord;
                            }
                            if (queryD >= this.targetDist) break;
                        }
                        ctx.stroke();
                        ctx.restore();
                    } else if (prim.type === 'kart_marker') {
                        const r = Number(prim.radius_px) || 5;
                        ctx.save();
                        ctx.globalAlpha = alpha;
                        ctx.beginPath();
                        ctx.arc(kartPx.x, kartPx.y, r, 0, Math.PI * 2);
                        ctx.fillStyle = strokeStyle;
                        ctx.fill();
                        ctx.restore();
                    } else if (prim.type === 'ray') {
                        const endCoord = resolvePrimEndpoint(curSample, prim, fieldMap);
                        if (!endCoord) continue;
                        const endPx = toCanvasPx(endCoord.lat, endCoord.lng);
                        if (!endPx) continue;

                        const rayOpacity = (Number.isFinite(Number(prim.opacity)) ? Number(prim.opacity) : 0.9) * alpha;
                        const coneDeg = Number(prim.cone_deg);
                        if (Number.isFinite(coneDeg) && coneDeg > 0) {
                            const vec = approxHeadingDeg(curSample.lat, curSample.lng, endCoord.lat, endCoord.lng);
                            if (vec && vec.distM > 0.2) {
                                const leftCoord = offsetLatLngMeters(curSample.lat, curSample.lng, vec.distM, vec.headingDeg - coneDeg * 0.5);
                                const rightCoord = offsetLatLngMeters(curSample.lat, curSample.lng, vec.distM, vec.headingDeg + coneDeg * 0.5);
                                const leftPx = toCanvasPx(leftCoord.lat, leftCoord.lng);
                                const rightPx = toCanvasPx(rightCoord.lat, rightCoord.lng);
                                if (leftPx && rightPx) {
                                    ctx.save();
                                    ctx.globalAlpha = 0.14 * rayOpacity;
                                    ctx.fillStyle = strokeStyle;
                                    ctx.beginPath();
                                    ctx.moveTo(kartPx.x, kartPx.y);
                                    ctx.lineTo(leftPx.x, leftPx.y);
                                    ctx.lineTo(rightPx.x, rightPx.y);
                                    ctx.closePath();
                                    ctx.fill();
                                    ctx.restore();
                                }
                            }
                        }

                        const baseWidth = Number(prim.width) || 2;
                        if (prim.casing !== false) {
                            ctx.save();
                            ctx.globalAlpha = rayOpacity;
                            ctx.strokeStyle = darkenCssColor(strokeStyle, 0.28);
                            ctx.lineWidth = baseWidth;
                            if (typeof ctx.setLineDash === 'function') {
                                ctx.setLineDash([4, 6]);
                            }
                            ctx.lineDashOffset = 4;
                            ctx.beginPath();
                            ctx.moveTo(kartPx.x, kartPx.y);
                            ctx.lineTo(endPx.x, endPx.y);
                            ctx.stroke();
                            ctx.restore();
                        }

                        ctx.save();
                        ctx.globalAlpha = rayOpacity;
                        ctx.strokeStyle = strokeStyle;
                        ctx.lineWidth = baseWidth;
                        if (typeof ctx.setLineDash === 'function') {
                            ctx.setLineDash([6, 4]);
                        }
                        ctx.lineDashOffset = 0;
                        ctx.beginPath();
                        ctx.moveTo(kartPx.x, kartPx.y);
                        ctx.lineTo(endPx.x, endPx.y);
                        ctx.stroke();
                        ctx.restore();
                    } else if (prim.type === 'target') {
                        const endCoord = resolvePrimEndpoint(curSample, prim, fieldMap);
                        if (!endCoord) continue;
                        const endPx = toCanvasPx(endCoord.lat, endCoord.lng);
                        if (!endPx) continue;

                        let targetColor = strokeStyle;
                        if (prim.value_channel) {
                            const vKey = fieldMap.get(String(prim.value_channel).trim());
                            const rawVal = vKey ? curSample[vKey] : null;
                            if (typeof rawVal === 'number' && Number.isFinite(rawVal)) {
                                const dom = Array.isArray(prim.domain) && prim.domain.length === 2 ? prim.domain : [0, 100];
                                const span = (Number(dom[1]) - Number(dom[0])) || 1;
                                targetColor = sampleColormapHex(prim.colormap || 'turbo', (rawVal - Number(dom[0])) / span);
                            }
                        }

                        const r = Number(prim.radius_px) || 6;
                        ctx.save();
                        ctx.globalAlpha = alpha;
                        ctx.beginPath();
                        ctx.arc(endPx.x, endPx.y, r + 3, 0, Math.PI * 2);
                        ctx.strokeStyle = targetColor;
                        ctx.lineWidth = 2;
                        ctx.stroke();

                        ctx.beginPath();
                        ctx.arc(endPx.x, endPx.y, Math.max(2.5, r * 0.55), 0, Math.PI * 2);
                        ctx.fillStyle = targetColor;
                        ctx.fill();

                        if (prim.badge_template) {
                            const badgeText = formatBadgeTemplate(prim.badge_template, curSample, fieldMap);
                            if (badgeText) {
                                ctx.font = '600 11px system-ui, -apple-system, sans-serif';
                                const textW = typeof ctx.measureText === 'function' ? ctx.measureText(badgeText).width : badgeText.length * 6.5;
                                const padX = 6;
                                const boxW = textW + padX * 2;
                                const boxH = 18;
                                const bx = endPx.x + r + 7;
                                const by = endPx.y - boxH / 2;
                                ctx.fillStyle = 'rgba(15, 23, 42, 0.88)';
                                ctx.fillRect(bx, by, boxW, boxH);
                                ctx.strokeStyle = targetColor;
                                ctx.lineWidth = 1;
                                ctx.strokeRect(bx, by, boxW, boxH);
                                ctx.fillStyle = '#f8fafc';
                                ctx.textBaseline = 'middle';
                                ctx.fillText(badgeText, bx + padX, endPx.y);
                            }
                        }
                        ctx.restore();
                    }
                }
            }
        }

        onRemove() {
            if (this._mapListeners && this._mapListeners.length > 0) {
                this._mapListeners.forEach((l) => {
                    if (l && typeof l.remove === 'function') l.remove();
                    else if (typeof google !== 'undefined' && google.maps && google.maps.event && google.maps.event.removeListener) {
                        google.maps.event.removeListener(l);
                    }
                });
                this._mapListeners = [];
            }
            if (this.canvas && this.canvas.parentNode) {
                this.canvas.parentNode.removeChild(this.canvas);
            }
            this.canvas = null;
        }
    }

    _CursorOverlayClass = AgentCanvasCursorOverlay;
    _CursorOverlayBaseRef = google.maps.OverlayView;
    return _CursorOverlayClass;
}

async function attachCursorLayer(entry, spec) {
    if (!state.map) return;
    await ensureCursorChannelsLoaded(spec);
    if (!isOverlayEntryActive(entry) || !state.map) return;
    detachOverlayLayers(entry);

    const CursorCls = getCursorOverlayClass();
    if (!CursorCls) return;
    const initDist = Number.isFinite(state.currentTargetDist) ? state.currentTargetDist : 0;
    const overlay = new CursorCls(spec, initDist);
    overlay.setMap(state.map);
    entry.cursorOverlay = overlay;
}

export function registerBuiltinSessionOverlays() {
    state.agentOverlays = state.agentOverlays || new Map();
    state.activeOverlayIds = state.activeOverlayIds || new Set();
    const sessions = Array.isArray(state.allSessionsData) ? state.allSessionsData : [];
    const hasGazeTargets = sessions.some((s) => {
        if (!s || !Array.isArray(s.columns)) return false;
        const lower = new Set(s.columns.map((c) => String(c).toLowerCase()));
        return lower.has('gaze heading');
    });

    if (hasGazeTargets) {
        const existing = state.agentOverlays.get('gaze_sightline');
        const descriptor = {
            id: 'gaze_sightline',
            label: 'Driver Gaze',
            render: 'cursor',
            builtin: true,
            mtime: 1
        };
        if (!existing || existing.builtin) {
            state.agentOverlays.set('gaze_sightline', {
                descriptor,
                builtin: true,
                spec: BUILTIN_GAZE_SIGHTLINE_SPEC,
                geojson: BUILTIN_GAZE_SIGHTLINE_SPEC,
                loadedMtime: 1,
                dataLayer: null,
                heatmapOverlay: null,
                cursorOverlay: existing ? existing.cursorOverlay : null,
                computedDomain: null,
                usesColormap: false,
                colormap: 'turbo',
                unit: '',
                error: null
            });
        }
        if (!state._builtinGazeAutoInitialized) {
            const searchParams = (typeof window !== 'undefined' && window.location && typeof window.location.search === 'string')
                ? new URLSearchParams(window.location.search)
                : null;
            const hasExplicitOv = Boolean(searchParams && (searchParams.has('overlays') || searchParams.has('ov')));
            if (!hasExplicitOv) {
                state.activeOverlayIds.add('gaze_sightline');
            }
            state._builtinGazeAutoInitialized = true;
        }
    } else {
        const existing = state.agentOverlays.get('gaze_sightline');
        if (existing && existing.builtin) {
            detachOverlayLayers(existing);
            state.agentOverlays.delete('gaze_sightline');
            state.activeOverlayIds.delete('gaze_sightline');
        }
        state._builtinGazeAutoInitialized = false;
    }
}

export function updateCursorOverlays(targetDist) {
    if (!state.agentOverlays || !Number.isFinite(targetDist)) return;
    for (const entry of state.agentOverlays.values()) {
        if (entry && entry.cursorOverlay && typeof entry.cursorOverlay.setTargetDistance === 'function') {
            entry.cursorOverlay.setTargetDistance(targetDist);
        }
    }
}

export async function refreshActiveCursorOverlays() {
    if (!state.agentOverlays) return;
    for (const entry of state.agentOverlays.values()) {
        if (!entry || !isOverlayEntryActive(entry)) continue;
        const doc = entry.spec || entry.geojson;
        const isCursor = Boolean(
            entry.cursorOverlay ||
            (doc && (doc.render === 'cursor' || doc.schema === 'brbr.cursor_overlay.v1' || (doc.metadata && doc.metadata.render === 'cursor'))) ||
            (entry.descriptor && entry.descriptor.render === 'cursor')
        );
        if (!isCursor || !doc) continue;
        await ensureCursorChannelsLoaded(doc);
        if (entry.cursorOverlay && typeof entry.cursorOverlay.draw === 'function') {
            entry.cursorOverlay.draw();
        }
    }
}

async function ensureAndAttachOverlayEntry(entry) {
    if (!entry || !entry.descriptor) return;
    const desc = entry.descriptor;

    if (entry.spec) {
        entry.geojson = entry.spec;
        entry.loadedMtime = desc.mtime || 1;
        entry.error = null;
    } else if (!entry.geojson || entry.loadedMtime !== desc.mtime) {
        if (!desc.url || typeof fetch !== 'function') return;
        try {
            const resp = await fetch(desc.url, { cache: 'no-store' });
            if (!resp.ok) {
                throw new Error(`HTTP ${resp.status}`);
            }
            const parsed = await resp.json();
            entry.geojson = parsed;
            entry.loadedMtime = desc.mtime;
            entry.error = null;
        } catch (err) {
            entry.error = err ? err.message : 'Failed to load overlay';
            console.warn(`[Overlays] Failed to fetch GeoJSON overlay ${desc.id}:`, err);
            return;
        }
    }

    if (!isOverlayEntryActive(entry)) {
        detachOverlayLayers(entry);
        return;
    }

    detachOverlayLayers(entry);
    if (!state.map) return;

    const doc = entry.spec || entry.geojson;
    const metaRender = (doc && doc.schema === 'brbr.cursor_overlay.v1' ? 'cursor' : null) ||
        (doc && doc.render) ||
        (doc && doc.metadata && doc.metadata.render) ||
        desc.render;
    if (metaRender === 'cursor') {
        await attachCursorLayer(entry, doc);
    } else if (metaRender === 'heatmap') {
        attachHeatmapLayer(entry);
    } else {
        attachVectorLayer(entry);
    }
}

export async function refreshActiveOverlayLayers() {
    const promises = [];
    for (const entry of state.agentOverlays.values()) {
        if (isOverlayEntryActive(entry)) {
            promises.push(ensureAndAttachOverlayEntry(entry));
        } else {
            detachOverlayLayers(entry);
        }
    }
    await Promise.all(promises);
    renderOverlayLegend();
    renderOverlaysDropdownUI();
}

export function renderOverlayLegend() {
    if (typeof document === 'undefined') return;
    const mapView = document.getElementById('map-view') || document.getElementById('map');
    if (!mapView) return;

    let legendEl = document.getElementById('agent-overlay-legend');
    const activeColored = [];
    for (const entry of state.agentOverlays.values()) {
        if (isOverlayEntryActive(entry) && entry.usesColormap && entry.geojson) {
            activeColored.push(entry);
        }
    }

    if (activeColored.length === 0) {
        if (legendEl) legendEl.style.display = 'none';
        return;
    }

    if (!legendEl) {
        legendEl = document.createElement('div');
        legendEl.id = 'agent-overlay-legend';
        legendEl.className = 'agent-overlay-legend';
        mapView.appendChild(legendEl);
    }

    const fmtBound = (v) => {
        if (!Number.isFinite(v)) return '0';
        return Math.abs(v) >= 100 ? v.toFixed(0) : (Math.abs(v) >= 10 ? v.toFixed(1) : v.toFixed(2));
    };

    legendEl.innerHTML = activeColored.map((entry) => {
        const label = (entry.geojson.metadata && entry.geojson.metadata.label) || entry.descriptor.label || entry.descriptor.id;
        const [d0, d1] = entry.computedDomain || [0, 1];
        const unitSuffix = entry.unit ? ` ${entry.unit}` : '';
        const grad = getCssGradientForColormap(entry.colormap || 'turbo');
        return `
            <div class="agent-legend-row">
                <div class="agent-legend-title">${escapeHtml(label)}</div>
                <div class="agent-legend-bar" style="background: ${grad};"></div>
                <div class="agent-legend-scale">
                    <span>${escapeHtml(fmtBound(d0) + unitSuffix)}</span>
                    <span>${escapeHtml(fmtBound(d1) + unitSuffix)}</span>
                </div>
            </div>
        `;
    }).join('');
    legendEl.style.display = 'flex';
}

export function toggleAgentOverlaysDropdown(event) {
    if (event && typeof event.stopPropagation === 'function') {
        event.stopPropagation();
    }
    if (typeof document === 'undefined') return;
    const dropdown = document.getElementById('agent-overlays-dropdown');
    if (dropdown) {
        dropdown.classList.toggle('open');
    }
}

export function renderOverlaysDropdownUI() {
    if (typeof document === 'undefined') return;
    const rightControls = document.getElementById('map-overlay-right-controls');
    if (!rightControls) return;

    const studies = Array.isArray(state.availableStudies) ? state.availableStudies : [];
    const hasAnything = studies.length > 0 || (state.agentOverlays && state.agentOverlays.size > 0);

    let dropdown = document.getElementById('agent-overlays-dropdown');
    if (!hasAnything) {
        if (dropdown) dropdown.style.display = 'none';
        return;
    }

    if (!dropdown) {
        dropdown = document.createElement('div');
        dropdown.className = 'custom-dropdown agent-overlays-dropdown';
        dropdown.id = 'agent-overlays-dropdown';
        dropdown.innerHTML = `
            <button class="dropdown-trigger-btn" id="agent-overlays-btn" type="button" title="Workspace Studies & Overlays">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
                    <polyline points="2 17 12 22 22 17"></polyline>
                    <polyline points="2 12 12 17 22 12"></polyline>
                </svg>
                <span id="agent-overlays-btn-label">Overlays</span>
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M6 9l6 6 6-6"/>
                </svg>
            </button>
            <div class="dropdown-menu agent-overlays-menu" id="agent-overlays-menu"></div>
        `;
        const trajDropdown = document.getElementById('traj-color-dropdown');
        if (trajDropdown && trajDropdown.parentNode === rightControls) {
            rightControls.insertBefore(dropdown, trajDropdown);
        } else {
            rightControls.appendChild(dropdown);
        }
        const btn = dropdown.querySelector('#agent-overlays-btn');
        if (btn) {
            btn.addEventListener('click', toggleAgentOverlaysDropdown);
        }
        const menu = dropdown.querySelector('#agent-overlays-menu');
        if (menu) {
            menu.addEventListener('click', (ev) => ev.stopPropagation());
        }
    }

    dropdown.style.display = 'inline-block';
    const btnLabel = dropdown.querySelector('#agent-overlays-btn-label');
    const activeCount = state.activeOverlayIds ? state.activeOverlayIds.size : 0;
    if (btnLabel) {
        btnLabel.textContent = activeCount > 0 ? `Overlays (${activeCount})` : 'Overlays';
    }

    const menu = dropdown.querySelector('#agent-overlays-menu');
    if (!menu) return;

    let html = '';
    if (studies.length > 0) {
        const studyOptions = [
            `<option value="" ${!state.activeStudy ? 'selected' : ''}>(None)</option>`,
            ...studies.map((s) => {
                const sid = String(s.id || '');
                const lbl = String(s.label || sid || 'Root');
                const sel = sid === String(state.activeStudy || '') ? 'selected' : '';
                return `<option value="${escapeHtml(sid)}" ${sel}>${escapeHtml(lbl)}</option>`;
            })
        ].join('');
        html += `
            <div class="agent-overlays-section">
                <div class="agent-overlays-section-label">Study</div>
                <select id="agent-study-select" class="agent-study-select">${studyOptions}</select>
            </div>
        `;
    }

    const overlayEntries = Array.from(state.agentOverlays.values());
    if (overlayEntries.length > 0) {
        html += `<div class="agent-overlays-section">`;
        html += `<div class="agent-overlays-section-header">
                    <span class="agent-overlays-section-label">Map Overlays</span>
                    ${activeCount > 0 ? '<button type="button" class="agent-overlays-clear-btn" id="agent-overlays-clear-btn">Clear</button>' : ''}
                 </div>`;
        for (const entry of overlayEntries) {
            const d = entry.descriptor;
            const checked = isOverlayEntryActive(entry) ? 'checked' : '';
            const badge = d.render === 'cursor' ? 'cursor' : (d.render === 'heatmap' ? 'heatmap' : 'vector');
            html += `
                <label class="agent-overlay-item" data-overlay-id="${escapeHtml(d.id)}">
                    <input type="checkbox" data-overlay-id="${escapeHtml(d.id)}" ${checked}>
                    <span class="agent-overlay-item-label">${escapeHtml(d.label || d.id)}</span>
                    <span class="agent-overlay-badge">${badge}</span>
                </label>
            `;
        }
        html += `</div>`;
    } else {
        html += `<div class="agent-overlays-empty">No overlays in current study</div>`;
    }

    menu.innerHTML = html;

    const studySelect = menu.querySelector('#agent-study-select');
    if (studySelect) {
        studySelect.addEventListener('change', (e) => {
            const nextStudy = e.target.value || '';
            state.activeStudy = nextStudy;
            setActiveAgentOverlays([]);
            import('./companion.js').then((m) => {
                if (typeof m.switchWorkspaceStudy === 'function') {
                    m.switchWorkspaceStudy(nextStudy);
                } else if (typeof m.refreshWorkspaceManifest === 'function') {
                    m.refreshWorkspaceManifest(nextStudy);
                }
            }).catch(() => {});
        });
    }

    const clearBtn = menu.querySelector('#agent-overlays-clear-btn');
    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            setActiveAgentOverlays([]);
        });
    }

    menu.querySelectorAll('input[type="checkbox"][data-overlay-id]').forEach((chk) => {
        chk.addEventListener('change', () => {
            const ovId = chk.getAttribute('data-overlay-id');
            if (ovId) toggleAgentOverlay(ovId);
        });
    });
}

export async function syncAgentOverlaysManifest(manifestOverlays = [], availableStudies = null, activeStudy = undefined) {
    if (Array.isArray(availableStudies)) {
        state.availableStudies = availableStudies;
    }
    if (activeStudy !== undefined && activeStudy !== null) {
        state.activeStudy = String(activeStudy);
    }

    const incomingById = new Map();
    for (const desc of manifestOverlays || []) {
        if (!desc || !desc.id) continue;
        incomingById.set(String(desc.id), desc);
    }

    // Remove overlays no longer present in the manifest, preserving built-in overlays
    for (const [id, existing] of Array.from(state.agentOverlays.entries())) {
        if (!incomingById.has(id) && !existing.builtin) {
            detachOverlayLayers(existing);
            state.agentOverlays.delete(id);
        }
    }

    // Upsert descriptors and invalidate cached GeoJSON when mtime or url changes
    for (const [id, desc] of incomingById.entries()) {
        const prev = state.agentOverlays.get(id);
        if (prev) {
            const changed = prev.loadedMtime !== desc.mtime || (prev.descriptor && prev.descriptor.url !== desc.url);
            prev.descriptor = desc;
            prev.builtin = false;
            prev.spec = null;
            if (changed) {
                prev.geojson = null;
                prev.loadedMtime = null;
            }
        } else {
            state.agentOverlays.set(id, {
                descriptor: desc,
                builtin: false,
                spec: null,
                geojson: null,
                loadedMtime: null,
                dataLayer: null,
                heatmapOverlay: null,
                cursorOverlay: null,
                computedDomain: null,
                usesColormap: false,
                colormap: 'turbo',
                unit: '',
                error: null
            });
        }
    }

    await refreshActiveOverlayLayers();
}

export async function setActiveAgentOverlays(overlayIds) {
    state.activeOverlayIds = state.activeOverlayIds || new Set();
    state.activeOverlayIds.clear();

    let list = [];
    if (Array.isArray(overlayIds)) {
        list = overlayIds;
    } else if (typeof overlayIds === 'string') {
        const trimmed = overlayIds.trim();
        if (trimmed && trimmed !== 'none' && trimmed !== 'false') {
            list = trimmed.split(',');
        }
    }

    for (const rawId of list) {
        const cleaned = String(rawId || '').trim();
        if (!cleaned || cleaned === 'none') continue;
        const resolved = resolveOverlayEntry(cleaned);
        state.activeOverlayIds.add(resolved ? resolved.descriptor.id : cleaned);
    }

    await refreshActiveOverlayLayers();
    debouncedUpdateURL();
}

export async function toggleAgentOverlay(overlayId) {
    if (!overlayId) return;
    state.activeOverlayIds = state.activeOverlayIds || new Set();
    const cleaned = String(overlayId).trim();
    const resolved = resolveOverlayEntry(cleaned);
    const canonicalId = resolved ? resolved.descriptor.id : cleaned;

    if (state.activeOverlayIds.has(canonicalId)) {
        state.activeOverlayIds.delete(canonicalId);
    } else if (state.activeOverlayIds.has(cleaned)) {
        state.activeOverlayIds.delete(cleaned);
    } else {
        state.activeOverlayIds.add(canonicalId);
    }

    await refreshActiveOverlayLayers();
    debouncedUpdateURL();
}

export async function reattachAgentOverlaysOnMapInit() {
    renderOverlaysDropdownUI();
    if (!state.map) return;
    await refreshActiveOverlayLayers();
}

