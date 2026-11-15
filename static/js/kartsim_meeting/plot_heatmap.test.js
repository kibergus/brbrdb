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

    it('uses threshold of 5 laps', () => {
        expect(HEATMAP_LAP_THRESHOLD).toBe(5);
    });

    describe('parseCssColorToRgb', () => {
        it('parses 6-digit hex, 3-digit hex, rgb, and rgba strings', () => {
            expect(parseCssColorToRgb('#fb923c')).toEqual([251, 146, 60]);
            expect(parseCssColorToRgb('#f0a')).toEqual([255, 0, 170]);
            expect(parseCssColorToRgb('rgb(34, 197, 94)')).toEqual([34, 197, 94]);
            expect(parseCssColorToRgb('rgba(239, 68, 68, 0.35)')).toEqual([239, 68, 68]);
        });
    });

    describe('rasterizeSeriesDensity', () => {
        it('deduplicates multiple samples within the same pixel column for a single lap', () => {
            // 20 dense samples all inside column 5 at y=50 should contribute weight 1.0, not 20.0
            const xs = [];
            const ys = [];
            for (let i = 0; i < 20; i++) {
                xs.push(50 + i * 0.1);
                ys.push(50);
            }
            const raw = rasterizeSeriesDensity(
                [{ x: xs, y: ys }],
                10,
                10,
                0,
                100,
                0,
                100,
                { smooth: false }
            );
            const maxCell = Math.max(...raw);
            expect(maxCell).toBe(1.0);
        });

        it('leaves zero vertical gaps on a steep brake step transition', () => {
            const raw = rasterizeSeriesDensity(
                [{ x: [0, 49, 51, 100], y: [5, 5, 95, 95] }],
                20,
                40,
                0,
                100,
                0,
                100,
                { smooth: false }
            );
            // Between y=5 (row ~38) and y=95 (row ~2), every intermediate row must be hit in col 9 or col 10
            for (let r = 3; r <= 37; r++) {
                const rowSum = raw[r * 20 + 9] + raw[r * 20 + 10];
                expect(rowSum).toBeGreaterThanOrEqual(1.0);
            }
        });

        it('supports inverted Y-axes (e.g. steering where yBottom > yTop)', () => {
            // yBottom = 50 (bottom of canvas), yTop = -50 (top of canvas)
            // Curve at y = -40 should rasterize near the top (row ~2 out of 20)
            const raw = rasterizeSeriesDensity(
                [{ x: [0, 100], y: [-40, -40] }],
                10,
                20,
                0,
                100,
                50,
                -50,
                { smooth: false }
            );
            expect(raw[2 * 10 + 5]).toBe(1.0);
            expect(raw[18 * 10 + 5]).toBe(0.0);
        });
    });

    describe('hue preservation & multi-series compositing', () => {
        it('preserves exact base RGB hue across 1..N overlapping laps while monotonically increasing brightness (alpha)', () => {
            const W = 8;
            const H = 8;
            const baseRgb = [251, 146, 60]; // Group A orange (#fb923c)
            const lapCount = 10;

            let prevAlpha = 0;
            for (let k = 1; k <= lapCount; k++) {
                const density = new Float32Array(W * H);
                density[4 * W + 4] = k;
                const pixels = compositeSeriesToPixels(
                    [{ density, lapCount, rgb: baseRgb }],
                    W,
                    H
                );
                const idx = (4 * W + 4) * 4;
                // Hue / RGB channels never clip or drift toward white/yellow
                expect(pixels[idx]).toBe(baseRgb[0]);
                expect(pixels[idx + 1]).toBe(baseRgb[1]);
                expect(pixels[idx + 2]).toBe(baseRgb[2]);
                expect(pixels[idx + 3]).toBeGreaterThan(prevAlpha);
                prevAlpha = pixels[idx + 3];
            }
            expect(prevAlpha).toBe(255);
        });

        it('blends overlapping series symmetrically (order-independent)', () => {
            const W = 4;
            const H = 4;
            const dThrottle = new Float32Array(W * H);
            const dBrake = new Float32Array(W * H);
            dThrottle[2 * W + 2] = 6;
            dBrake[2 * W + 2] = 4;

            const layerGreen = { density: dThrottle, lapCount: 8, rgb: [34, 197, 94] };
            const layerRed = { density: dBrake, lapCount: 8, rgb: [239, 68, 68] };

            const pxAB = compositeSeriesToPixels([layerGreen, layerRed], W, H);
            const pxBA = compositeSeriesToPixels([layerRed, layerGreen], W, H);

            const idx = (2 * W + 2) * 4;
            expect(Math.abs(pxAB[idx] - pxBA[idx])).toBeLessThanOrEqual(1);
            expect(Math.abs(pxAB[idx + 1] - pxBA[idx + 1])).toBeLessThanOrEqual(1);
            expect(Math.abs(pxAB[idx + 2] - pxBA[idx + 2])).toBeLessThanOrEqual(1);
            expect(Math.abs(pxAB[idx + 3] - pxBA[idx + 3])).toBeLessThanOrEqual(1);
            expect(pxAB[idx + 3]).toBeGreaterThan(densityToBrightness(6, 8) * 255);
        });
    });

    describe('getHeatmapVisibleYBounds & computeHeatmapHoverStats', () => {
        it('computes visible Y bounds and hover summary statistics including active lap highlight', () => {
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
                    series: [
                        {
                            id: 'speed_A',
                            baseName: 'Speed',
                            label: 'Speed',
                            color: '#fb923c',
                            rgb: [251, 146, 60],
                            yaxis: 'y',
                            visible: true,
                            curves
                        }
                    ]
                }
            };

            const bounds = getHeatmapVisibleYBounds(gd, [40, 60], 'y');
            expect(bounds.min).toBe(15);
            expect(bounds.max).toBe(55);

            const stats = computeHeatmapHoverStats(gd, 50);
            expect(stats.length).toBe(1);
            expect(stats[0].label).toBe('Speed');
            expect(stats[0].count).toBe(5);
            expect(stats[0].median).toBeCloseTo(35, 5);
            expect(stats[0].low).toBeCloseTo(15, 5);
            expect(stats[0].high).toBeCloseTo(55, 5);
            expect(stats[0].activeVal).toBeCloseTo(55, 5);
        });
    });

    describe('DOM / Canvas lifecycle', () => {
        it('attaches canvas, redraws on highlight & pan sync, and removes canvas on clearPlotHeatmap', () => {
            const strokeCalls = [];
            const putImageCalls = [];
            const makeMockCanvas = () => ({
                style: {},
                width: 0,
                height: 0,
                parentNode: null,
                remove: vi.fn(function () {
                    this.parentNode = null;
                }),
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
                    stroke: vi.fn(function () {
                        strokeCalls.push(this.strokeStyle);
                    })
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
                appendChild: vi.fn((el) => {
                    el.parentNode = gd;
                }),
                on: vi.fn()
            };

            attachOrUpdatePlotHeatmap(gd, [
                {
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
                }
            ]);

            expect(gd._heatmapState).toBeDefined();
            expect(putImageCalls.length).toBeGreaterThanOrEqual(1);

            // Highlighting a lap triggers canvas redraw with stroke overlay
            const prevPutCount = putImageCalls.length;
            expect(setPlotHeatmapHighlightLap(gd, 'lap_4')).toBe(true);
            expect(putImageCalls.length).toBeGreaterThan(prevPutCount);
            expect(strokeCalls.length).toBe(2); // halo + bright stroke

            // Live pan range change triggers syncPlotHeatmapIfNeeded redraw
            const afterHighlightCount = putImageCalls.length;
            gd._fullLayout.xaxis.range = [10, 90];
            syncPlotHeatmapIfNeeded(gd);
            expect(putImageCalls.length).toBeGreaterThan(afterHighlightCount);

            // Clearing removes canvas and deletes state
            const canvas = gd._heatmapState.canvas;
            clearPlotHeatmap(gd);
            expect(canvas.remove).toHaveBeenCalled();
            expect(gd._heatmapState).toBeUndefined();
        });
    });
});

