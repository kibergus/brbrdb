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
 * Hue-preserving, brightness-encoded line-density heatmap renderer for bottom
 * footer telemetry plots when 5 or more laps are selected.
 */

export const HEATMAP_LAP_THRESHOLD = 5;
const DEFAULT_GAMMA = 0.42;
const DEFAULT_NUM_XBINS = 512;

let _scratchCap = 0;
let _scratchColMin = null;
let _scratchColMax = null;
let _scratchTemp = null;

function ensureScratchBuffers(width, height) {
    const neededCols = Math.max(width, 1);
    if (!_scratchColMin || _scratchColMin.length < neededCols) {
        _scratchColMin = new Float32Array(neededCols);
        _scratchColMax = new Float32Array(neededCols);
    }
    const neededCells = Math.max(width * height, 1);
    if (_scratchCap < neededCells) {
        _scratchCap = neededCells;
        _scratchTemp = new Float32Array(neededCells);
    }
}

/**
 * Parses a CSS hex (#rgb / #rrggbb) or rgb/rgba(...) color string into [r, g, b].
 */
export function parseCssColorToRgb(colorStr) {
    if (!colorStr || typeof colorStr !== 'string') {
        return [56, 189, 248];
    }
    const trimmed = colorStr.trim();
    if (trimmed.startsWith('#')) {
        let clean = trimmed.slice(1);
        if (clean.length === 3) {
            clean = clean[0] + clean[0] + clean[1] + clean[1] + clean[2] + clean[2];
        }
        const r = parseInt(clean.slice(0, 2), 16);
        const g = parseInt(clean.slice(2, 4), 16);
        const b = parseInt(clean.slice(4, 6), 16);
        if (!Number.isNaN(r) && !Number.isNaN(g) && !Number.isNaN(b)) {
            return [r, g, b];
        }
    }
    const match = trimmed.match(/rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)/i);
    if (match) {
        return [
            Math.max(0, Math.min(255, Math.round(Number(match[1])))),
            Math.max(0, Math.min(255, Math.round(Number(match[2])))),
            Math.max(0, Math.min(255, Math.round(Number(match[3]))))
        ];
    }
    return [56, 189, 248];
}

function lowerBound(xs, target) {
    let lo = 0;
    let hi = xs.length;
    while (lo < hi) {
        const mid = (lo + hi) >>> 1;
        if (xs[mid] < target) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return lo;
}

export function interpCurveAt(xs, ys, x) {
    const n = xs.length;
    if (n === 0 || x < xs[0] || x > xs[n - 1]) return null;
    let lo = 0;
    let hi = n - 1;
    while (hi - lo > 1) {
        const mid = (lo + hi) >>> 1;
        if (xs[mid] <= x) lo = mid;
        else hi = mid;
    }
    const x0 = xs[lo];
    const x1 = xs[hi];
    if (ys[lo] === null || ys[lo] === undefined || ys[hi] === null || ys[hi] === undefined) return null;
    const y0 = Number(ys[lo]);
    const y1 = Number(ys[hi]);
    if (Number.isNaN(y0) || Number.isNaN(y1)) return null;
    if (x1 === x0) return y0;
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0);
}

/**
 * Precomputes X-binned [min, max] bounds across a series's curves so Y-axis
 * auto-scaling during pan/zoom runs in O(bins) regardless of lap count.
 */
export function computeSeriesXBinBounds(curves, numBins = DEFAULT_NUM_XBINS) {
    let xMin = Infinity;
    let xMax = -Infinity;
    for (let c = 0; c < curves.length; c++) {
        const xs = curves[c].x;
        if (xs && xs.length > 0) {
            if (xs[0] < xMin) xMin = xs[0];
            if (xs[xs.length - 1] > xMax) xMax = xs[xs.length - 1];
        }
    }
    if (!Number.isFinite(xMin) || !Number.isFinite(xMax)) {
        return null;
    }
    const span = Math.max(1e-6, xMax - xMin);
    const binWidth = span / numBins;
    const mins = new Float64Array(numBins);
    const maxs = new Float64Array(numBins);
    mins.fill(Infinity);
    maxs.fill(-Infinity);

    for (let c = 0; c < curves.length; c++) {
        const xs = curves[c].x;
        const ys = curves[c].y;
        if (!xs || !ys) continue;
        const len = Math.min(xs.length, ys.length);
        for (let i = 0; i < len; i++) {
            const y = ys[i];
            if (typeof y !== 'number' || Number.isNaN(y)) continue;
            let b = Math.floor((xs[i] - xMin) / binWidth);
            if (b < 0) b = 0;
            else if (b >= numBins) b = numBins - 1;
            if (y < mins[b]) mins[b] = y;
            if (y > maxs[b]) maxs[b] = y;
        }
    }

    return { xMin, xMax, binWidth, numBins, mins, maxs };
}

/**
 * Rasterizes an array of { x, y } lap curves onto a W x H density buffer.
 * Each lap contributes at most 1.0 weight to any pixel (col, row), interpolating
 * continuously across columns so steep transitions leave zero vertical gaps and
 * maintain uniform perpendicular stroke thickness. Applies separable 2D smoothing.
 *
 * Note on Y orientation: yBottom is the axis value at the bottom of the subplot
 * (py = height) and yTop is the axis value at the top of the subplot (py = 0),
 * matching Plotly's linear axis range [r0, r1] (including inverted steering axes).
 */
export function rasterizeSeriesDensity(curves, width, height, xMin, xMax, yBottom, yTop, options = {}) {
    const W = Math.max(0, Math.floor(width));
    const H = Math.max(0, Math.floor(height));
    const out = new Float32Array(W * H);
    if (W === 0 || H === 0 || !curves || curves.length === 0) {
        return out;
    }
    const xSpan = xMax - xMin;
    const ySpan = yTop - yBottom;
    if (!Number.isFinite(xSpan) || Math.abs(xSpan) < 1e-9 || !Number.isFinite(ySpan) || Math.abs(ySpan) < 1e-9) {
        return out;
    }

    ensureScratchBuffers(W, H);
    const colMin = _scratchColMin;
    const colMax = _scratchColMax;

    const invXSpan = W / xSpan;
    const invYSpan = H / ySpan;
    const visXLo = Math.min(xMin, xMax);
    const visXHi = Math.max(xMin, xMax);

    for (let l = 0; l < curves.length; l++) {
        const curve = curves[l];
        const xs = curve && curve.x;
        const ys = curve && curve.y;
        if (!xs || !ys || xs.length === 0) continue;
        const n = Math.min(xs.length, ys.length);

        let touchedLo = W;
        let touchedHi = -1;

        if (n === 1) {
            const x0 = xs[0];
            const y0 = ys[0];
            if (typeof y0 === 'number' && !Number.isNaN(y0) && x0 >= visXLo && x0 <= visXHi) {
                const px = (x0 - xMin) * invXSpan;
                const py = (yTop - y0) * invYSpan;
                const c = Math.floor(px);
                if (c >= 0 && c < W && Number.isFinite(py)) {
                    colMin[c] = py;
                    colMax[c] = py;
                    touchedLo = c;
                    touchedHi = c;
                }
            }
        } else {
            let startIdx = lowerBound(xs, visXLo);
            if (startIdx > 0) startIdx -= 1;

            for (let i = startIdx; i < n - 1; i++) {
                const x0 = xs[i];
                const x1 = xs[i + 1];
                if (x0 > visXHi && x1 > visXHi) break;
                if (x0 < visXLo && x1 < visXLo) continue;

                const y0 = ys[i];
                const y1 = ys[i + 1];
                if (typeof y0 !== 'number' || typeof y1 !== 'number' || Number.isNaN(y0) || Number.isNaN(y1)) {
                    continue;
                }

                let px0 = (x0 - xMin) * invXSpan;
                let py0 = (yTop - y0) * invYSpan;
                let px1 = (x1 - xMin) * invXSpan;
                let py1 = (yTop - y1) * invYSpan;

                if (px0 > px1) {
                    const tx = px0; px0 = px1; px1 = tx;
                    const ty = py0; py0 = py1; py1 = ty;
                }
                if (px1 < 0 || px0 >= W) continue;

                const cStart = Math.max(0, Math.min(W - 1, Math.floor(px0)));
                const cEnd = Math.max(0, Math.min(W - 1, Math.floor(px1)));

                if (cStart < touchedLo) {
                    for (let c = cStart; c < Math.min(W, touchedLo); c++) {
                        colMin[c] = Infinity;
                        colMax[c] = -Infinity;
                    }
                    touchedLo = cStart;
                }
                if (cEnd > touchedHi) {
                    for (let c = Math.max(0, touchedHi + 1); c <= cEnd; c++) {
                        colMin[c] = Infinity;
                        colMax[c] = -Infinity;
                    }
                    touchedHi = cEnd;
                }

                const dx = px1 - px0;
                if (cStart === cEnd || dx < 1e-6) {
                    const lo = py0 < py1 ? py0 : py1;
                    const hi = py0 > py1 ? py0 : py1;
                    if (lo < colMin[cStart]) colMin[cStart] = lo;
                    if (hi > colMax[cStart]) colMax[cStart] = hi;
                } else {
                    const slope = (py1 - py0) / dx;
                    for (let c = cStart; c <= cEnd; c++) {
                        const sx0 = px0 > c ? px0 : c;
                        const sx1 = px1 < c + 1 ? px1 : c + 1;
                        if (sx1 < sx0) continue;
                        const sy0 = py0 + (sx0 - px0) * slope;
                        const sy1 = py0 + (sx1 - px0) * slope;
                        const lo = sy0 < sy1 ? sy0 : sy1;
                        const hi = sy0 > sy1 ? sy0 : sy1;
                        if (lo < colMin[c]) colMin[c] = lo;
                        if (hi > colMax[c]) colMax[c] = hi;
                    }
                }
            }
        }

        for (let c = touchedLo; c <= touchedHi; c++) {
            const lo = colMin[c];
            const hi = colMax[c];
            if (lo > hi) continue;
            const r0 = Math.floor(lo);
            const r1 = Math.floor(hi);
            if (r1 < 0 || r0 >= H) continue;
            const rClamped0 = r0 < 0 ? 0 : r0;
            const rClamped1 = r1 >= H ? H - 1 : r1;
            for (let r = rClamped0; r <= rClamped1; r++) {
                out[r * W + c] += 1.0;
            }
        }
    }

    if (options.smooth === false) {
        return out;
    }

    // Separable 2D kernel:
    // Horizontal K_x = [0.25, 0.5, 0.25] (unit gain on flat horizontal segments)
    // Vertical   K_y = [0.15, 0.60, 1.0, 0.60, 0.15] (unit peak on 1px ridge, smooth ~2px glow)
    const tmp = _scratchTemp;
    for (let r = 0; r < H; r++) {
        const rowOff = r * W;
        if (W === 1) {
            tmp[rowOff] = out[rowOff];
        } else {
            tmp[rowOff] = 0.75 * out[rowOff] + 0.25 * out[rowOff + 1];
            for (let c = 1; c < W - 1; c++) {
                tmp[rowOff + c] = 0.25 * out[rowOff + c - 1] + 0.5 * out[rowOff + c] + 0.25 * out[rowOff + c + 1];
            }
            tmp[rowOff + W - 1] = 0.25 * out[rowOff + W - 2] + 0.75 * out[rowOff + W - 1];
        }
    }

    for (let r = 0; r < H; r++) {
        const rM2 = (r >= 2 ? r - 2 : 0) * W;
        const rM1 = (r >= 1 ? r - 1 : 0) * W;
        const r0 = r * W;
        const rP1 = (r + 1 < H ? r + 1 : H - 1) * W;
        const rP2 = (r + 2 < H ? r + 2 : H - 1) * W;
        const outOff = r * W;
        for (let c = 0; c < W; c++) {
            out[outOff + c] =
                0.15 * tmp[rM2 + c] +
                0.60 * tmp[rM1 + c] +
                1.00 * tmp[r0 + c] +
                0.60 * tmp[rP1 + c] +
                0.15 * tmp[rP2 + c];
        }
    }

    return out;
}

/**
 * Maps smoothed lap density to normalized brightness in [0, 1].
 * Preserves linear anti-aliasing for sub-1-lap edges (< 1.0) and applies a
 * sublinear power curve for 1..N lap overlap so single outliers remain visible
 * while 100% agreement reaches exact 1.0 brightness.
 */
export function densityToBrightness(smoothedVal, lapCount, gamma = DEFAULT_GAMMA) {
    if (!(smoothedVal > 1e-4) || !(lapCount > 0)) return 0;
    const n = Math.max(1, lapCount);
    if (smoothedVal < 1.0) {
        return smoothedVal * Math.pow(1.0 / n, gamma);
    }
    const clamped = smoothedVal >= n ? 1.0 : smoothedVal / n;
    return Math.pow(clamped, gamma);
}

/**
 * Composites one or more series density layers into an RGBA Uint8ClampedArray
 * of size width * height * 4.
 *
 * - Single active series at a pixel: emits exact [R, G, B, round(255 * brightness)]
 *   so series hue is 100% preserved across all density levels without clipping.
 * - Multiple overlapping series at a pixel: combines premultiplied RGB via
 *   symmetric, order-independent screen blending.
 */
export function compositeSeriesToPixels(layers, width, height, options = {}) {
    const W = Math.max(0, Math.floor(width));
    const H = Math.max(0, Math.floor(height));
    const pixels = new Uint8ClampedArray(W * H * 4);
    if (W === 0 || H === 0 || !layers || layers.length === 0) {
        return pixels;
    }
    const gamma = options.gamma !== undefined ? options.gamma : DEFAULT_GAMMA;

    for (let s = 0; s < layers.length; s++) {
        const layer = layers[s];
        const density = layer.density;
        const lapCount = layer.lapCount;
        if (!density || !(lapCount > 0)) continue;

        const rCol = layer.rgb[0];
        const gCol = layer.rgb[1];
        const bCol = layer.rgb[2];
        const rNorm = rCol / 255;
        const gNorm = gCol / 255;
        const bNorm = bCol / 255;
        const maxBrightness = layer.maxBrightness !== undefined ? layer.maxBrightness : 1.0;
        const rowOffset = layer.rowOffset || 0;
        const subH = layer.subHeight !== undefined ? layer.subHeight : Math.floor(density.length / W);

        for (let sr = 0; sr < subH; sr++) {
            const dstRow = rowOffset + sr;
            if (dstRow < 0 || dstRow >= H) continue;
            const srcRowOff = sr * W;
            const dstRowOff = dstRow * W;

            for (let c = 0; c < W; c++) {
                const val = density[srcRowOff + c];
                if (!(val > 1e-4)) continue;
                const bWeight = densityToBrightness(val, lapCount, gamma) * maxBrightness;
                if (!(bWeight > 1e-4)) continue;

                const pIdx = (dstRowOff + c) * 4;
                const prevAByte = pixels[pIdx + 3];

                if (prevAByte === 0) {
                    pixels[pIdx] = rCol;
                    pixels[pIdx + 1] = gCol;
                    pixels[pIdx + 2] = bCol;
                    pixels[pIdx + 3] = Math.round(bWeight * 255);
                } else {
                    const prevA = prevAByte / 255;
                    const prevPR = (pixels[pIdx] / 255) * prevA;
                    const prevPG = (pixels[pIdx + 1] / 255) * prevA;
                    const prevPB = (pixels[pIdx + 2] / 255) * prevA;

                    const curPR = bWeight * rNorm;
                    const curPG = bWeight * gNorm;
                    const curPB = bWeight * bNorm;

                    const outA = 1 - (1 - prevA) * (1 - bWeight);
                    if (outA > 1e-5) {
                        const outPR = 1 - (1 - prevPR) * (1 - curPR);
                        const outPG = 1 - (1 - prevPG) * (1 - curPG);
                        const outPB = 1 - (1 - prevPB) * (1 - curPB);
                        pixels[pIdx] = Math.min(255, Math.round((outPR / outA) * 255));
                        pixels[pIdx + 1] = Math.min(255, Math.round((outPG / outA) * 255));
                        pixels[pIdx + 2] = Math.min(255, Math.round((outPB / outA) * 255));
                        pixels[pIdx + 3] = Math.min(255, Math.round(outA * 255));
                    }
                }
            }
        }
    }

    return pixels;
}

/**
 * Computes visible [min, max] Y bounds across active heatmap series for [xRange[0], xRange[1]].
 */
export function getHeatmapVisibleYBounds(gd, xRange, yaxisName = null) {
    if (!gd || !gd._heatmapState || !Array.isArray(gd._heatmapState.series)) {
        return { min: Infinity, max: -Infinity };
    }
    if (!xRange || xRange.length < 2) {
        return { min: Infinity, max: -Infinity };
    }
    const rLo = Math.min(xRange[0], xRange[1]);
    const rHi = Math.max(xRange[0], xRange[1]);

    let min = Infinity;
    let max = -Infinity;

    for (const series of gd._heatmapState.series) {
        if (series.visible === false || series.visible === 'legendonly') continue;
        const sAxis = series.yaxis || 'y';
        if (yaxisName && sAxis !== yaxisName) continue;

        const xb = series.xBins;
        if (xb && (rHi - rLo) >= xb.binWidth * 3) {
            const bStart = Math.max(0, Math.floor((rLo - xb.xMin) / xb.binWidth));
            const bEnd = Math.min(xb.numBins - 1, Math.floor((rHi - xb.xMin) / xb.binWidth));
            for (let b = bStart; b <= bEnd; b++) {
                if (xb.mins[b] < min) min = xb.mins[b];
                if (xb.maxs[b] > max) max = xb.maxs[b];
            }
            continue;
        }

        const curves = series.curves || [];
        for (let c = 0; c < curves.length; c++) {
            const xs = curves[c].x;
            const ys = curves[c].y;
            if (!xs || !ys || xs.length === 0) continue;
            const idxStart = lowerBound(xs, rLo);
            for (let i = idxStart; i < xs.length; i++) {
                if (xs[i] > rHi) break;
                const y = ys[i];
                if (typeof y === 'number' && !Number.isNaN(y)) {
                    if (y < min) min = y;
                    if (y > max) max = y;
                }
            }
        }
    }

    return { min, max };
}

function quantileSorted(sorted, q) {
    if (sorted.length === 0) return 0;
    if (sorted.length === 1) return sorted[0];
    const pos = (sorted.length - 1) * q;
    const base = Math.floor(pos);
    const rest = pos - base;
    if (base + 1 < sorted.length) {
        return sorted[base] + rest * (sorted[base + 1] - sorted[base]);
    }
    return sorted[base];
}

/**
 * Computes compact per-series distribution statistics at cursor distance `dist`
 * for the bottom-plot hover tooltip in heatmap mode.
 */
export function computeHeatmapHoverStats(gd, dist) {
    if (!gd || !gd._heatmapState || !Array.isArray(gd._heatmapState.series)) {
        return [];
    }
    const activeLapId = gd._heatmapState.activeLapId || null;
    const rows = [];

    for (const series of gd._heatmapState.series) {
        if (series.visible === false || series.visible === 'legendonly') continue;
        const vals = [];
        let activeVal = null;
        let activeLapMeta = null;

        const curves = series.curves || [];
        for (let i = 0; i < curves.length; i++) {
            const curve = curves[i];
            const v = interpCurveAt(curve.x, curve.y, dist);
            if (v !== null && Number.isFinite(v)) {
                vals.push(v);
                if (activeLapId && curve.lapId === activeLapId) {
                    activeVal = v;
                    activeLapMeta = curve;
                }
            }
        }
        if (vals.length === 0) continue;

        vals.sort((a, b) => a - b);
        const useIqr = vals.length >= 10;
        rows.push({
            label: series.label || series.baseName || 'Value',
            color: series.color,
            yaxis: series.yaxis || 'y',
            count: vals.length,
            median: quantileSorted(vals, 0.5),
            low: useIqr ? quantileSorted(vals, 0.1) : vals[0],
            high: useIqr ? quantileSorted(vals, 0.9) : vals[vals.length - 1],
            bandLabel: useIqr ? 'p10–p90' : 'min–max',
            activeVal,
            activeLapMeta
        });
    }

    return rows;
}

function getHeatmapViewSignature(gd) {
    const fl = gd && gd._fullLayout;
    if (!fl || !fl.xaxis || !fl.yaxis) return '';
    const xa = fl.xaxis;
    const ya = fl.yaxis;
    const xr = xa.range || [0, 0];
    const yr = ya.range || [0, 0];
    let sig = `${xa._offset}|${xa._length}|${xr[0]}|${xr[1]}|${ya._offset}|${ya._length}|${yr[0]}|${yr[1]}`;
    if (fl.yaxis2 && fl.yaxis2.range) {
        const ya2 = fl.yaxis2;
        sig += `|${ya2._offset}|${ya2._length}|${ya2.range[0]}|${ya2.range[1]}`;
    }
    return sig;
}

function ensureHeatmapCanvasElement(gd) {
    if (!gd || typeof document === 'undefined' || typeof document.createElement !== 'function') {
        return null;
    }
    if (typeof gd.appendChild !== 'function') {
        return null;
    }

    const stateObj = gd._heatmapState;
    if (!stateObj) return null;

    let canvas = stateObj.canvas;
    if (!canvas) {
        canvas = document.createElement('canvas');
        if (!canvas || !canvas.style) return null;
        canvas.className = 'bottom-plot-heatmap-canvas';
        canvas.style.position = 'absolute';
        canvas.style.pointerEvents = 'none';
        stateObj.canvas = canvas;
    }

    // Insert inside Plotly's .svg-container right before the base <svg class="main-svg">
    // (which has transparent paper_bgcolor / plot_bgcolor) so individual SVG line traces from
    // small groups (<= 4 laps), cursor shapes, annotations, and legends always render cleanly
    // above the density heatmap. Fall back to appending onto gd in minimal test environments.
    let svgContainer = null;
    if (typeof gd.querySelector === 'function') {
        svgContainer = gd.querySelector('.svg-container');
    }
    if (svgContainer && typeof svgContainer.insertBefore === 'function' && svgContainer.children && svgContainer.children.length > 0) {
        const firstChild = svgContainer.children[0];
        if (firstChild !== canvas) {
            svgContainer.insertBefore(canvas, firstChild);
        }
        canvas.style.zIndex = '';
    } else if (!canvas.parentNode) {
        if (typeof getComputedStyle === 'function' && getComputedStyle(gd).position === 'static') {
            gd.style.position = 'relative';
        }
        canvas.style.zIndex = '0';
        gd.appendChild(canvas);
    }

    return canvas;
}

function drawHighlightedLapCurves(ctx, seriesList, activeLapId, xa, ya, ya2, canvasTop) {
    if (!activeLapId || !ctx) return;

    const xRange = xa.range;
    if (!xRange || xRange.length < 2) return;
    const xMin = xRange[0];
    const xMax = xRange[1];
    const xSpan = xMax - xMin;
    if (!Number.isFinite(xSpan) || Math.abs(xSpan) < 1e-9) return;
    const W = xa._length;
    const visLo = Math.min(xMin, xMax);
    const visHi = Math.max(xMin, xMax);

    for (const series of seriesList) {
        if (series.visible === false || series.visible === 'legendonly') continue;
        const axisObj = (series.yaxis === 'y2' && ya2) ? ya2 : ya;
        if (!axisObj || !axisObj.range || axisObj.range.length < 2) continue;
        const yBottom = axisObj.range[0];
        const yTop = axisObj.range[1];
        const ySpan = yTop - yBottom;
        if (!Number.isFinite(ySpan) || Math.abs(ySpan) < 1e-9) continue;

        const subTop = axisObj._offset - canvasTop;
        const subH = axisObj._length;

        for (const curve of (series.curves || [])) {
            if (curve.lapId !== activeLapId) continue;
            const xs = curve.x;
            const ys = curve.y;
            if (!xs || !ys || xs.length < 2) continue;

            ctx.save();
            if (typeof ctx.beginPath === 'function' && typeof ctx.rect === 'function' && typeof ctx.clip === 'function') {
                ctx.beginPath();
                ctx.rect(0, subTop, W, subH);
                ctx.clip();
            }

            const buildPath = () => {
                ctx.beginPath();
                let penDown = false;
                let idx = lowerBound(xs, visLo);
                if (idx > 0) idx -= 1;
                for (let i = idx; i < xs.length; i++) {
                    const x = xs[i];
                    const y = ys[i];
                    if (typeof y !== 'number' || Number.isNaN(y)) {
                        penDown = false;
                        continue;
                    }
                    const px = ((x - xMin) / xSpan) * W;
                    const py = subTop + ((yTop - y) / ySpan) * subH;
                    if (!penDown) {
                        ctx.moveTo(px, py);
                        penDown = true;
                    } else {
                        ctx.lineTo(px, py);
                    }
                    if (x > visHi) break;
                }
            };

            if (typeof ctx.setLineDash === 'function') {
                const dashPattern = curve.dash === 'dash'
                    ? [6, 4]
                    : (curve.dash === 'dot' ? [2, 4] : (curve.dash === 'dashdot' ? [6, 3, 2, 3] : []));
                ctx.setLineDash(dashPattern);
            }
            ctx.lineJoin = 'round';
            ctx.lineCap = 'round';

            // Dark contrast halo underneath so the highlighted lap pops over dense bright cores
            buildPath();
            ctx.strokeStyle = 'rgba(15, 23, 42, 0.85)';
            ctx.lineWidth = 4.5;
            ctx.stroke();

            // Crisp full-brightness stroke in the exact series color
            const [r, g, b] = series.rgb;
            buildPath();
            ctx.strokeStyle = `rgb(${r}, ${g}, ${b})`;
            ctx.lineWidth = 2.5;
            ctx.stroke();

            ctx.restore();
        }
    }
}

/**
 * Renders (or refreshes) the heatmap canvas for a Plotly container `gd`.
 */
export function renderPlotHeatmapCanvas(gd) {
    if (!gd || !gd._heatmapState) return;
    const fl = gd._fullLayout;
    if (!fl || !fl.xaxis || !fl.yaxis) return;

    const xa = fl.xaxis;
    const ya = fl.yaxis;
    const ya2 = fl.yaxis2 || null;

    if (!(xa._length > 0) || !(ya._length > 0) || !xa.range || !ya.range) return;

    const canvas = ensureHeatmapCanvasElement(gd);
    if (!canvas || typeof canvas.getContext !== 'function') return;

    const left = Math.round(xa._offset);
    const width = Math.max(1, Math.round(xa._length));
    const top = Math.round(ya2 && Number.isFinite(ya2._offset) ? Math.min(ya._offset, ya2._offset) : ya._offset);
    const bottom = Math.round(
        ya2 && Number.isFinite(ya2._offset) && Number.isFinite(ya2._length)
            ? Math.max(ya._offset + ya._length, ya2._offset + ya2._length)
            : ya._offset + ya._length
    );
    const height = Math.max(1, bottom - top);

    canvas.style.left = `${left}px`;
    canvas.style.top = `${top}px`;
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;

    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) ? Math.min(2, window.devicePixelRatio) : 1;
    const backingW = Math.max(1, Math.round(width * dpr));
    const backingH = Math.max(1, Math.round(height * dpr));
    if (canvas.width !== backingW) canvas.width = backingW;
    if (canvas.height !== backingH) canvas.height = backingH;

    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const xMin = xa.range[0];
    const xMax = xa.range[1];

    const activeLapId = gd._heatmapState.activeLapId || null;
    let dimScale = 1.0;
    if (activeLapId) {
        const hasActiveInHeatmap = gd._heatmapState.series.some(s =>
            s.visible !== false && s.visible !== 'legendonly' &&
            Array.isArray(s.curves) && s.curves.some(c => c.lapId === activeLapId)
        );
        dimScale = hasActiveInHeatmap ? 0.65 : 0.50;
    }

    const layers = [];
    for (const series of gd._heatmapState.series) {
        if (series.visible === false || series.visible === 'legendonly') continue;
        const curves = series.curves || [];
        if (curves.length === 0) continue;

        const axisObj = (series.yaxis === 'y2' && ya2) ? ya2 : ya;
        if (!axisObj || !axisObj.range || axisObj.range.length < 2 || !(axisObj._length > 0)) continue;

        const subTop = Math.round(axisObj._offset - top);
        const subH = Math.max(1, Math.round(axisObj._length));
        const density = rasterizeSeriesDensity(
            curves,
            width,
            subH,
            xMin,
            xMax,
            axisObj.range[0],
            axisObj.range[1]
        );
        const baseMaxB = series.maxBrightness !== undefined ? series.maxBrightness : 1.0;
        layers.push({
            density,
            lapCount: curves.length,
            rgb: series.rgb,
            maxBrightness: baseMaxB * dimScale,
            rowOffset: subTop,
            subHeight: subH
        });
    }

    const pixels = compositeSeriesToPixels(layers, width, height);

    ctx.save();
    if (typeof ctx.setTransform === 'function') {
        ctx.setTransform(1, 0, 0, 1, 0, 0);
    }
    ctx.clearRect(0, 0, backingW, backingH);

    // Blit CSS-resolution RGBA density image cleanly scaled to backing store
    let offscreen = gd._heatmapState.offscreen;
    if (!offscreen && typeof document !== 'undefined' && typeof document.createElement === 'function') {
        offscreen = document.createElement('canvas');
        gd._heatmapState.offscreen = offscreen;
    }
    const offCtx = (offscreen && typeof offscreen.getContext === 'function') ? offscreen.getContext('2d') : null;

    if (offCtx && typeof offCtx.createImageData === 'function' && typeof ctx.drawImage === 'function') {
        if (offscreen.width !== width) offscreen.width = width;
        if (offscreen.height !== height) offscreen.height = height;
        const imgData = offCtx.createImageData(width, height);
        imgData.data.set(pixels);
        offCtx.putImageData(imgData, 0, 0);
        ctx.imageSmoothingEnabled = true;
        ctx.drawImage(offscreen, 0, 0, width, height, 0, 0, backingW, backingH);
    } else if (typeof ctx.createImageData === 'function' && typeof ctx.putImageData === 'function') {
        const imgData = ctx.createImageData(width, height);
        imgData.data.set(pixels);
        ctx.putImageData(imgData, 0, 0);
    }

    if (gd._heatmapState.activeLapId) {
        if (typeof ctx.setTransform === 'function') {
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        }
        drawHighlightedLapCurves(ctx, gd._heatmapState.series, gd._heatmapState.activeLapId, xa, ya, ya2, top);
    }
    ctx.restore();

    gd._heatmapState.lastSignature = getHeatmapViewSignature(gd);
}

/**
 * Attaches or updates heatmap state on a bottom plot element and renders it.
 */
export function attachOrUpdatePlotHeatmap(gd, seriesList) {
    if (!gd) return;
    const normalizedSeries = (seriesList || []).map(s => {
        const curves = s.curves || [];
        return {
            ...s,
            rgb: s.rgb || parseCssColorToRgb(s.color),
            yaxis: s.yaxis || 'y',
            visible: s.visible !== undefined ? s.visible : true,
            curves,
            xBins: s.xBins !== undefined ? s.xBins : computeSeriesXBinBounds(curves)
        };
    });

    const prevState = gd._heatmapState;
    gd._heatmapState = {
        series: normalizedSeries,
        activeLapId: prevState ? prevState.activeLapId : null,
        canvas: prevState ? prevState.canvas : null,
        offscreen: prevState ? prevState.offscreen : null,
        lastSignature: ''
    };

    if (!gd._heatmapListenersBound && typeof gd.on === 'function') {
        gd.on('plotly_afterplot', () => renderPlotHeatmapCanvas(gd));
        gd.on('plotly_relayout', () => renderPlotHeatmapCanvas(gd));
        gd._heatmapListenersBound = true;
    }

    renderPlotHeatmapCanvas(gd);
}

/**
 * Redraws the plot's heatmap canvas if its axis ranges or layout geometry changed
 * (e.g. during live click-drag panning).
 */
export function syncPlotHeatmapIfNeeded(plotIdOrEl) {
    const gd = typeof plotIdOrEl === 'string'
        ? (typeof document !== 'undefined' ? document.getElementById(plotIdOrEl) : null)
        : plotIdOrEl;
    if (!gd || !gd._heatmapState) return;
    const sig = getHeatmapViewSignature(gd);
    if (sig && sig !== gd._heatmapState.lastSignature) {
        renderPlotHeatmapCanvas(gd);
    }
}

/**
 * Highlights (or clears) a single lap curve overlaid on top of the density heatmap.
 */
export function setPlotHeatmapHighlightLap(gd, activeLapId) {
    if (!gd || !gd._heatmapState) return false;
    const next = activeLapId || null;
    if (gd._heatmapState.activeLapId === next) return true;
    gd._heatmapState.activeLapId = next;
    renderPlotHeatmapCanvas(gd);
    return true;
}

/**
 * Removes any active heatmap canvas and state from a plot element.
 */
export function clearPlotHeatmap(gd) {
    if (!gd || !gd._heatmapState) return;
    const canvas = gd._heatmapState.canvas;
    if (canvas && typeof canvas.remove === 'function') {
        canvas.remove();
    } else if (canvas && canvas.parentNode && typeof canvas.parentNode.removeChild === 'function') {
        canvas.parentNode.removeChild(canvas);
    }
    delete gd._heatmapState;
}
