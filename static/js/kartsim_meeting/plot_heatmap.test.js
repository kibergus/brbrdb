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

import { describe, it, expect, vi, afterEach } from 'vitest';
import {
    HEATMAP_LAP_THRESHOLD,
    parseCssColorToRgb,
    interpCurveAt,
    computeSeriesXBinBounds,
    rasterizeSeriesDensity,
    densityToBrightness,
    compositeSeriesToPixels,
    getHeatmapVisibleYBounds,
    computeHeatmapHoverStats,
    attachOrUpdatePlotHeatmap,
    syncPlotHeatmapIfNeeded,
    setPlotHeatmapHighlightLap,
    clearPlotHeatmap
} from './plot_heatmap.js';

describe('plot_heatmap.js', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it('uses threshold of 5 laps and parses CSS colors plus curve interpolation/bin bounds', () => {
        expect(HEATMAP_LAP_THRESHOLD).toBe(5);
        expect(parseCssColorToRgb('#fb923c')).toEqual([251, 146, 60]);
        expect(parseCssColorToRgb('#f0a')).toEqual([255, 0, 170]);
        expect(parseCssColorToRgb('rgb(34, 197, 94)')).toEqual([34, 197, 94]);
        expect(parseCssColorToRgb('rgba(239, 68, 68, 0.35)')).toEqual([239, 68, 68]);

        expect(interpCurveAt([0, 10, 20], [100, 120, 160], 0)).toBe(100);
        expect(interpCurveAt([0, 10, 20], [100, 120, 160], 15)).toBeCloseTo(140);
        expect(interpCurveAt([0, 10, 20], [100, 120, 160], 25)).toBeNull();
        expect(interpCurveAt([0, 10], [100, NaN], 5)).toBeNull();
        expect(interpCurveAt([0, 10], [100, null], 5)).toBeNull();
        expect(interpCurveAt([0, 10], [null, 100], 5)).toBeNull();

        expect(computeSeriesXBinBounds([])).toBeNull();
        const binBounds = computeSeriesXBinBounds([
            { x: [0, 50, 100], y: [10, 40, 20] },
            { x: [0, 50, 100], y: [5, 60, 25] }
        ], 4);
        expect(binBounds.xMin).toBe(0);
        expect(binBounds.xMax).toBe(100);
        expect(binBounds.mins[0]).toBe(5);
        expect(binBounds.maxs[2]).toBe(60);
    });

    describe('rasterizeSeriesDensity', () => {
        it('deduplicates same-column samples, fills steep transitions, and supports inverted Y-axes', () => {
            const xs = [];
            const ys = [];
            for (let i = 0; i < 20; i++) {
                xs.push(50 + i * 0.1);
                ys.push(50);
            }
            const dense = rasterizeSeriesDensity([{ x: xs, y: ys }], 10, 10, 0, 100, 0, 100, { smooth: false });
            expect(Math.max(...dense)).toBe(1.0);

            const step = rasterizeSeriesDensity(
                [{ x: [0, 49, 51, 100], y: [5, 5, 95, 95] }],
                20, 40, 0, 100, 0, 100, { smooth: false }
            );
            for (let r = 3; r <= 37; r++) {
                expect(step[r * 20 + 9] + step[r * 20 + 10]).toBeGreaterThanOrEqual(1.0);
            }

            const inverted = rasterizeSeriesDensity(
                [{ x: [0, 100], y: [-40, -40] }],
                10, 20, 0, 100, 50, -50, { smooth: false }
            );
            expect(inverted[2 * 10 + 5]).toBe(1.0);
            expect(inverted[18 * 10 + 5]).toBe(0.0);
        });
    });

    describe('hue preservation & multi-series compositing', () => {
        it('preserves base RGB hue across overlapping laps and blends symmetrically', () => {
            const W = 8;
            const H = 8;
            const baseRgb = [251, 146, 60];
            let prevAlpha = 0;
            for (let k = 1; k <= 10; k++) {
                const density = new Float32Array(W * H);
                density[4 * W + 4] = k;
                const pixels = compositeSeriesToPixels([{ density, lapCount: 10, rgb: baseRgb }], W, H);
                const idx = (4 * W + 4) * 4;
                expect([pixels[idx], pixels[idx + 1], pixels[idx + 2]]).toEqual(baseRgb);
                expect(pixels[idx + 3]).toBeGreaterThan(prevAlpha);
                prevAlpha = pixels[idx + 3];
            }
            expect(prevAlpha).toBe(255);

            const dThrottle = new Float32Array(16);
            const dBrake = new Float32Array(16);
            dThrottle[2 * 4 + 2] = 6;
            dBrake[2 * 4 + 2] = 4;
            const layerGreen = { density: dThrottle, lapCount: 8, rgb: [34, 197, 94] };
            const layerRed = { density: dBrake, lapCount: 8, rgb: [239, 68, 68] };
            const pxAB = compositeSeriesToPixels([layerGreen, layerRed], 4, 4);
            const pxBA = compositeSeriesToPixels([layerRed, layerGreen], 4, 4);

            const idx = (2 * 4 + 2) * 4;
            for (let c = 0; c < 4; c++) {
                expect(Math.abs(pxAB[idx + c] - pxBA[idx + c])).toBeLessThanOrEqual(1);
            }
            expect(pxAB[idx + 3]).toBeGreaterThan(densityToBrightness(6, 8) * 255);
        });
    });

    it('computes visible Y bounds and hover summary statistics', () => {
        const curves = [10, 20, 30, 40, 50].map((v, i) => ({
            lapId: `lap_${i + 1}`,
            lapNum: i + 1,
            isOutlap: false,
            sessionId: 'sess_1',
            x: [0, 50, 100],
            y: [v, v + 5, v]
        }));
        const gd = {
            _heatmapState: {
                activeLapId: 'lap_5',
                series: [{
                    id: 'speed_A',
                    baseName: 'Speed',
                    label: 'Speed',
                    color: '#fb923c',
                    rgb: [251, 146, 60],
                    yaxis: 'y',
                    visible: true,
                    curves
                }]
            }
        };

        expect(getHeatmapVisibleYBounds(gd, [40, 60], 'y')).toEqual({ min: 15, max: 55 });

        const stats = computeHeatmapHoverStats(gd, 50);
        expect(stats).toHaveLength(1);
        expect(stats[0]).toMatchObject({ label: 'Speed', count: 5 });
        expect(stats[0].median).toBeCloseTo(35, 5);
        expect(stats[0].low).toBeCloseTo(15, 5);
        expect(stats[0].high).toBeCloseTo(55, 5);
        expect(stats[0].activeVal).toBeCloseTo(55, 5);
    });

    it('attaches canvas, redraws on highlight and pan sync, and removes canvas on clearPlotHeatmap', () => {
        const strokeCalls = [];
        const putImageCalls = [];
        const makeMockCanvas = () => ({
            style: {},
            width: 0,
            height: 0,
            parentNode: null,
            remove: vi.fn(function () { this.parentNode = null; }),
            getContext: vi.fn(() => ({
                save: vi.fn(),
                restore: vi.fn(),
                setTransform: vi.fn(),
                clearRect: vi.fn(),
                createImageData: (w, h) => ({ width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }),
                putImageData: vi.fn((img) => putImageCalls.push(img)),
                drawImage: vi.fn(),
                beginPath: vi.fn(),
                rect: vi.fn(),
                clip: vi.fn(),
                moveTo: vi.fn(),
                lineTo: vi.fn(),
                setLineDash: vi.fn(),
                stroke: vi.fn(function () { strokeCalls.push(this.strokeStyle); })
            }))
        });

        vi.stubGlobal('document', {
            createElement: vi.fn(() => makeMockCanvas()),
            getElementById: vi.fn()
        });

        const gd = {
            style: { position: 'relative' },
            _fullLayout: {
                xaxis: { _offset: 80, _length: 100, range: [0, 100] },
                yaxis: { _offset: 30, _length: 50, range: [0, 100] }
            },
            appendChild: vi.fn((el) => { el.parentNode = gd; }),
            on: vi.fn()
        };

        attachOrUpdatePlotHeatmap(gd, [{
            id: 'pedals_throttle',
            baseName: 'Throttle',
            label: 'Throttle',
            color: 'rgb(34, 197, 94)',
            yaxis: 'y',
            visible: true,
            curves: [0, 1, 2, 3, 4].map(i => ({
                lapId: `lap_${i}`,
                lapNum: i + 1,
                dash: i >= 3 ? 'dash' : 'solid',
                x: [0, 50, 100],
                y: [20, 80, 40]
            }))
        }]);

        expect(gd._heatmapState).toBeDefined();
        expect(putImageCalls.length).toBeGreaterThanOrEqual(1);

        const prevPutCount = putImageCalls.length;
        expect(setPlotHeatmapHighlightLap(gd, 'lap_4')).toBe(true);
        expect(putImageCalls.length).toBeGreaterThan(prevPutCount);
        expect(strokeCalls).toHaveLength(2);

        const afterHighlightCount = putImageCalls.length;
        gd._fullLayout.xaxis.range = [10, 90];
        syncPlotHeatmapIfNeeded(gd);
        expect(putImageCalls.length).toBeGreaterThan(afterHighlightCount);

        const canvas = gd._heatmapState.canvas;
        clearPlotHeatmap(gd);
        expect(canvas.remove).toHaveBeenCalled();
        expect(gd._heatmapState).toBeUndefined();
    });
});
