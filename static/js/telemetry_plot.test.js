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
import { TelemetryPlot } from './telemetry_plot.js';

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

function makeDeltaBlock(offset, scale, deltas) {
  const buf = new ArrayBuffer(20 + deltas.length * 2);
  const view = new DataView(buf);
  view.setFloat64(0, offset, true);
  view.setFloat64(8, scale, true);
  view.setUint32(16, deltas.length, true);
  const arr = new Int16Array(buf, 20, deltas.length);
  deltas.forEach((v, idx) => { arr[idx] = v; });
  return buf;
}

function concatBuffers(...buffers) {
  const totalBytes = buffers.reduce((sum, b) => sum + b.byteLength, 0);
  const out = new Uint8Array(totalBytes);
  let pos = 0;
  for (const buf of buffers) {
    out.set(new Uint8Array(buf), pos);
    pos += buf.byteLength;
  }
  return out.buffer;
}

describe('telemetry_plot.js', () => {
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

  describe('parseBinaryFloat64', () => {
    it('decodes single and multi-block delta buffers including null sentinels', () => {
      const buffer = concatBuffers(
        makeDeltaBlock(50.0, 0.5, [2, 4, -32768]),
        makeDeltaBlock(200.0, 0.25, [0, 8])
      );

      const decoded = TelemetryPlot.parseBinaryFloat64(buffer);
      expect(decoded.length).toBe(5);
      expect(decoded[0]).toBeCloseTo(51.0);
      expect(decoded[1]).toBeCloseTo(53.0);
      expect(decoded[2]).toBeNull();
      expect(decoded[3]).toBeCloseTo(200.0);
      expect(decoded[4]).toBeCloseTo(202.0);
    });

    it('returns empty array for null or short buffers', () => {
      expect(TelemetryPlot.parseBinaryFloat64(null)).toEqual([]);
      expect(TelemetryPlot.parseBinaryFloat64(new ArrayBuffer(12))).toEqual([]);
    });
  });

  describe('fetchChannel', () => {
    it('marks HTTP 401 and 403 errors with isAuthError', async () => {
      for (const status of [401, 403]) {
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status }));
        await expect(
          TelemetryPlot.fetchChannel({ track: 'Clay Pigeon', date: '2026-08-21' }, 's1.csv', 'Speed')
        ).rejects.toMatchObject({ status, isAuthError: true });
      }
    });

    it('falls back to first session in fetchSessionData when session_id is omitted', async () => {
      const channelBuf = makeDeltaBlock(0.0, 1.0, [10, 20]);
      vi.stubGlobal('fetch', vi.fn().mockImplementation((url) => {
        if (url.includes('/api/telemetry?')) {
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => [
              { session_id: 'first_sess', columns: ['Lap Distance', 'Time', 'Speed'], laps: [] },
              { session_id: 'with_undefined_in_id', columns: ['Lap Distance', 'Time', 'Speed'], laps: [] }
            ]
          });
        }
        return Promise.resolve({ ok: true, status: 200, arrayBuffer: async () => channelBuf });
      }));

      const sess = await TelemetryPlot.fetchSessionData({ track: 'Lydd', date: '2026-08-21' });
      expect(sess.session_id).toBe('first_sess');
    });
  });

  describe('render configuration', () => {
    it('sets 2x height, dragmode pan, fixedrange on y-axes, and scrollZoom', async () => {
      const container = createMockElement('div');
      const newPlot = vi.fn().mockResolvedValue({});
      vi.stubGlobal('Plotly', { newPlot });

      const mockSessionMeta = [{
        session_id: '18_09_practice',
        columns: ['Distance', 'Speed', 'Throttle', 'Brake', 'Steering Angle'],
        laps: [
          { lap: 16, lap_num: 16, start_idx: 0, end_idx: 4, lap_time: '38.50' },
          { lap: 8, lap_num: 8, start_idx: 0, end_idx: 4, lap_time: '38.60' }
        ]
      }];

      const channelBuf = makeDeltaBlock(0.0, 1.0, [400, 50, 50, 50, 50]);
      vi.stubGlobal('fetch', vi.fn().mockImplementation((url) => {
        if (url.includes('/api/telemetry?')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => mockSessionMeta });
        }
        return Promise.resolve({ ok: true, status: 200, arrayBuffer: async () => channelBuf });
      }));

      await TelemetryPlot.render(container, {
        league: 'kartsim',
        class_name: 'iame_waterswift_restricted_cadet_uk',
        track: 'Clay Pigeon',
        date: '2026-08-21',
        session_id: '18_09_practice',
        start_m: 410,
        end_m: 520,
        laps: [16, 8],
        channels: ['Speed', 'Throttle', 'Brake', 'Steering Angle', 'Delta Time']
      });

      expect(newPlot).toHaveBeenCalled();
      const [, , layout, config] = newPlot.mock.calls[0];

      expect(layout.height).toBeGreaterThanOrEqual(1000);
      expect(layout.dragmode).toBe('pan');
      expect(layout.xaxis.fixedrange).toBe(false);
      for (const axisKey of ['yaxis', 'yaxis2', 'yaxis3', 'yaxis4', 'yaxis5']) {
        expect(layout[axisKey].fixedrange).toBe(true);
      }

      expect(config.scrollZoom).toBe(true);
      expect(config.displayModeBar).toBe(false);
      expect(config.responsive).toBe(true);

      expect(layout.yaxis.title.text).toBe('Speed (km/h)');
      expect(layout.yaxis2.title.text).toBe('Throttle (%)');
      expect(layout.yaxis2.range).toEqual([0, 100]);
      expect(layout.yaxis2.autorange).toBe(false);
      expect(layout.yaxis3.title.text).toBe('Brake (%)');
      expect(layout.yaxis3.range).toEqual([0, 100]);
      expect(layout.yaxis3.autorange).toBe(false);
      expect(layout.yaxis4.title.text).toBe('Steering Angle (deg)');
      expect(layout.yaxis5.title.text).toBe('Delta Time (s)');
    });
  });
});
