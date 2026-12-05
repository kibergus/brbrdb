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
import {
  getRedThreshold,
  getTurnDiffColor,
  computeGroupBTurnDiffs,
  StatsPlot,
  TrackMinimap,
  generateMinimapSvg
} from './stats_plots.js';

function createMockElement(tagName = 'div') {
  return {
    tagName: tagName.toUpperCase(),
    innerHTML: '',
    style: {},
    appendChild: vi.fn(),
    querySelector: vi.fn().mockReturnValue(null),
    querySelectorAll: vi.fn().mockReturnValue([])
  };
}

function stubFetch(trackData, sessions = []) {
  vi.stubGlobal('fetch', vi.fn().mockImplementation((url) => {
    if (url.includes('/api/track_data')) return Promise.resolve({ ok: true, json: async () => trackData });
    if (url.includes('/api/telemetry')) return Promise.resolve({ ok: true, json: async () => sessions });
    return Promise.reject(new Error(`Unknown URL ${url}`));
  }));
}

describe('stats_plots.js', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.stubGlobal('document', {
      createElement: (tag) => createMockElement(tag),
      querySelector: vi.fn().mockReturnValue(createMockElement()),
      head: { appendChild: vi.fn() }
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  describe('color scale and turn diff utilities', () => {
    it('computes power-of-two red thresholds and green-yellow-red diff colors', () => {
      expect(getRedThreshold(0)).toBe(0.5);
      expect(getRedThreshold(0.5)).toBe(0.5);
      expect(getRedThreshold(Infinity)).toBe(0.5);
      expect(getRedThreshold(NaN)).toBe(0.5);
      expect(getRedThreshold(0.6)).toBe(1);
      expect(getRedThreshold(1.5)).toBe(2);

      expect(getTurnDiffColor(0, 1.0)).toBe('#22c55e');
      expect(getTurnDiffColor(-1, 1.0)).toBe('#22c55e');
      expect(getTurnDiffColor(0.5, 1.0)).toBe('#eab308');
      expect(getTurnDiffColor(2.0, 1.0)).toBe('#ef4444');
    });

    it('computes mean minus min turn diffs for valid Group B laps while filtering >2s outliers', () => {
      const laps = [
        { group: 'A', is_valid: true, turn_times: [9.0, 14.0] },
        { group: 'B', is_valid: false, turn_times: [5.0, 5.0] },
        { group: 'B', is_valid: true, turn_times: [10.0, 14.0] },
        { group: 'B', is_valid: true, turn_times: [10.4, 17.5] }
      ];
      const diffs = computeGroupBTurnDiffs(laps, 2);
      expect(diffs[0]).toBeCloseTo(0.2);
      expect(diffs[1]).toBe(0);
      expect(computeGroupBTurnDiffs([], 2)).toEqual([0, 0]);
    });
  });

  describe('TrackMinimap and generateMinimapSvg', () => {
    it('renders SVG minimap with highlighted turn and handles missing geometry', async () => {
      const container = createMockElement('div');
      stubFetch({
        lap_length: 893.0,
        center_line: [
          { lat: 51.442, lon: -3.484, dist: 0 },
          { lat: 51.443, lon: -3.483, dist: 300 },
          { lat: 51.444, lon: -3.485, dist: 600 },
          { lat: 51.442, lon: -3.484, dist: 893 }
        ],
        turns: [
          { name: '1', start: 50, end: 120, apex: [85] },
          { name: 'The Dell', start: 553, end: 645, apex: [577, 602, 629] }
        ]
      });

      await TrackMinimap.render(container, {
        track: 'Llandow',
        highlight_turn: 'The Dell',
        highlight_color: '#10b981'
      });

      expect(container.innerHTML).toContain('<svg');
      expect(container.innerHTML).toContain('The Dell');
      expect(container.innerHTML).toContain('minimap-centerlines');
      expect(container.innerHTML).toContain('minimap-underlines');
      expect(container.innerHTML).toContain('stroke="#10b981"');

      const emptyContainer = createMockElement('div');
      stubFetch({ center_line: [], turns: [] });
      await TrackMinimap.render(emptyContainer, { track: 'UnknownTrack' });
      expect(emptyContainer.innerHTML).toContain('No track geometry available');
    });

    it('uses normalized viewBox/stroke and highlights turns by 0-indexed turn_index', () => {
      const compactSvg = generateMinimapSvg({
        lap_length: 1000,
        turns: [{ name: 'T1', start: 100, end: 200, apex: [150] }],
        center_line: [
          { lat: 51.0, lon: 0.0, dist: 0 },
          { lat: 51.002, lon: 0.003, dist: 500 },
          { lat: 51.0, lon: 0.0, dist: 1000 }
        ]
      });
      const elongatedSvg = generateMinimapSvg({
        lap_length: 1000,
        turns: [{ name: 'T1', start: 100, end: 200, apex: [150] }],
        center_line: [
          { lat: 51.0, lon: 0.0, dist: 0 },
          { lat: 51.01, lon: 0.001, dist: 500 },
          { lat: 51.0, lon: 0.0, dist: 1000 }
        ]
      });

      for (const svg of [compactSvg, elongatedSvg]) {
        expect(svg).toContain('viewBox="0 0 320 320"');
        expect(svg).toContain('font-size="14"');
        expect(svg).toContain('stroke-width="4.5"');
      }

      const trackData = {
        lap_length: 1000,
        turns: [
          { name: 'Turn A', start: 50, end: 150, apex: [100] },
          { name: 'Turn B', start: 500, end: 600, apex: [550] }
        ],
        center_line: [
          { lat: 51.0, lon: 0.0, dist: 0 },
          { lat: 51.002, lon: 0.003, dist: 500 },
          { lat: 51.0, lon: 0.0, dist: 1000 }
        ]
      };
      const svgTurn0 = generateMinimapSvg(trackData, { highlight_turn: 0, highlight_color: '#10b981' });
      expect(svgTurn0).toMatch(/fill="#10b981"[^>]*>Turn A</);
      expect(svgTurn0).toMatch(/fill="#e2e8f0"[^>]*>Turn B</);

      const svgTurn1 = generateMinimapSvg(trackData, { highlight_turn: 1, highlight_color: '#10b981' });
      expect(svgTurn1).toMatch(/fill="#e2e8f0"[^>]*>Turn A</);
      expect(svgTurn1).toMatch(/fill="#10b981"[^>]*>Turn B</);

      const unnamedFirst = {
        ...trackData,
        turns: [
          { name: '', start: 50, end: 150, apex: [100] },
          { name: 'Turn B', start: 500, end: 600, apex: [550] }
        ]
      };
      const svgNamedB = generateMinimapSvg(unnamedFirst, { highlight_turn: 'Turn B', highlight_color: '#10b981' });
      expect(svgNamedB).toMatch(/fill="#10b981"[^>]*>Turn B</);

      const xssSvg = generateMinimapSvg({
        ...trackData,
        turns: [{ name: '<script>alert(1)</script>', start: 50, end: 150, apex: [100] }]
      }, { title: '<img src=x onerror=1>' });
      expect(xssSvg).toContain('&lt;script&gt;alert(1)&lt;/script&gt;');
      expect(xssSvg).toContain('&lt;img src=x onerror=1&gt;');
      expect(xssSvg).not.toContain('<script>');
    });
  });

  describe('StatsPlot.renderTurnViolin', () => {
    it('extracts valid turn times, separates >2.0s outliers, and supports numeric turn_index', async () => {
      const container = createMockElement('div');
      const twoTurnTrack = {
        turns: [
          { name: 'The Hook', start: 46, end: 167 },
          { name: 'The Dell', start: 553, end: 645 }
        ]
      };
      const newPlot = vi.fn().mockResolvedValue({});
      vi.stubGlobal('Plotly', { newPlot });

      stubFetch(twoTurnTrack, [
        {
          session_id: 'qualifying_sess',
          session_name: 'Qualifying',
          laps: [
            { lap_num: 1, is_valid: false, turn_times: [0, 0] },
            { lap_num: 11, is_valid: true, turn_times: [10.4, 14.075] },
            { lap_num: 13, is_valid: true, turn_times: [10.5, 14.232] }
          ]
        },
        {
          session_id: 'practice_sess',
          session_name: 'Practice',
          laps: [{ lap_num: 5, is_valid: true, turn_times: [10.9, 14.471] }]
        }
      ]);

      await StatsPlot.renderTurnViolin(container, {
        track: 'Llandow',
        date: '2026-08-02',
        league: 'club100_south',
        class_name: 'cadet_lw',
        turn_name: 'The Dell',
        highlight_laps: [{ session_id: 'qualifying_sess', lap: 11, label: 'Benchmark', color: '#10b981' }]
      });

      const [, violinTraces, violinLayout] = newPlot.mock.calls[0];
      expect(violinTraces).toHaveLength(1);
      expect(violinTraces[0].type).toBe('violin');
      expect(violinTraces[0].y).toEqual([14.075, 14.232, 14.471]);
      expect(violinLayout.yaxis.range[1]).toBeCloseTo(14.075 + 2.12, 1);

      stubFetch({ turns: [{ name: 'The Dell', start: 500, end: 600 }] }, [{
        session_id: 's1',
        laps: [
          { lap_num: 1, is_valid: true, turn_times: [14.0] },
          { lap_num: 2, is_valid: true, turn_times: [15.5] },
          { lap_num: 3, is_valid: true, turn_times: [18.2] }
        ]
      }]);
      await StatsPlot.renderTurnViolin(container, { track: 'Llandow', date: '2026-08-02', turn_name: 'The Dell' });
      const [, outlierTraces] = newPlot.mock.calls[1];
      expect(outlierTraces).toHaveLength(2);
      expect(outlierTraces[0]).toMatchObject({ type: 'violin', y: [14.0, 15.5] });
      expect(outlierTraces[1].type).toBe('scatter');
      expect(outlierTraces[1].y[0]).toBeCloseTo(16.06, 2);
      expect(outlierTraces[1].text[0]).toContain('Outlier: +4.200s');

      stubFetch(twoTurnTrack, [{
        session_id: 's1',
        laps: [
          { lap_num: 1, is_valid: true, turn_times: [10.4, 14.1] },
          { lap_num: 2, is_valid: true, turn_times: [10.6, 14.3] }
        ]
      }]);
      await StatsPlot.renderTurnViolin(container, { track: 'Llandow', date: '2026-08-02', turn_index: 0 });
      expect(newPlot.mock.calls[2][1][0].y).toEqual([10.4, 10.6]);

      await StatsPlot.renderTurnViolin(container, { track: 'Llandow', date: '2026-08-02', turn_index: 1 });
      expect(newPlot.mock.calls[3][1][0].y).toEqual([14.1, 14.3]);
    });
  });
});
