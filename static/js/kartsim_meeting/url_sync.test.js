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
import { updateURL, formatLapForUrl, compareShortLapKeys } from './url_sync.js';
import { state } from './state.js';

describe('url_sync.js updateURL', () => {
    let mockReplaceState;

    const lastUrl = () => mockReplaceState.mock.calls[mockReplaceState.mock.calls.length - 1][2];

    beforeEach(() => {
        state.mapInitialized = true;
        state.activeTab = 'map';
        state.selectedSessionId = null;
        state.groups = ['A', 'B'];
        state.groupEnabled = { A: true, B: true };
        state.groupSelectionsMap = { A: new Set(), B: new Set() };
        state.groupSelectionsStats = { A: new Set(), B: new Set() };
        state.allSessionsData = [];
        state.lapDataLookup = {};
        state.trajectoryColorMode = 'pedals';
        state.globalTelemetryXRange = [0, 100];
        state.playbackDistance = 0;
        state.trackData = null;
        state.agentOverlays = new Map();
        state.activeOverlayIds = new Set();
        mockReplaceState = vi.fn();

        vi.stubGlobal('window', {
            location: { search: '?session_id=s1', pathname: '/telemetry/test' },
            history: { replaceState: mockReplaceState }
        });
        vi.stubGlobal('document', { querySelector: vi.fn().mockReturnValue(null) });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        state.mapInitialized = false;
        state.groups = ['A', 'B'];
        state.groupEnabled = { A: true, B: true };
        state.groupSelectionsMap = { A: new Set(), B: new Set() };
        state.groupSelectionsStats = { A: new Set(), B: new Set() };
        state.allSessionsData = [];
        state.lapDataLookup = {};
        state.agentOverlays = new Map();
        state.activeOverlayIds = new Set();
    });

    it('is a no-op before map initialization and sets empty lap markers afterward', () => {
        state.mapInitialized = false;
        updateURL();
        expect(mockReplaceState).not.toHaveBeenCalled();

        state.mapInitialized = true;
        updateURL();
        expect(mockReplaceState).toHaveBeenCalledTimes(1);
        for (const param of ['lapsA=none', 'lapsB=none', 'slapsA=none', 'slapsB=none']) {
            expect(lastUrl()).toContain(param);
        }
    });

    it('serializes map and stats group selections independently and supports session/xlim/dist', () => {
        state.groupSelectionsMap.A.add('lap-1');
        state.groupSelectionsMap.A.add('lap-2');
        state.groupSelectionsMap.B.add('lap-3');
        state.groupSelectionsStats.A.add('lap-stats-1');
        state.selectedSessionId = 'sess_42';
        state.globalTelemetryXRange = [120, 340.5];
        state.playbackDistance = 215.25;

        updateURL();
        const urlCall = lastUrl();
        expect(urlCall).toContain('lapsA=lap-1%2Clap-2');
        expect(urlCall).toContain('lapsB=lap-3');
        expect(urlCall).toContain('slapsA=lap-stats-1');
        expect(urlCall).toContain('slapsB=none');
        expect(urlCall).toContain('session_id=sess_42');
        expect(urlCall).toContain('xlim=120.00%2C340.50');
        expect(urlCall).toContain('dist=215.25');
    });

    it('encodes short lap keys by session index and sorts numerically', () => {
        state.allSessionsData = [
            { session_id: 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b' },
            { session_id: 'club100_south/cadet_lw/2026-09-12/Lydd/11_02_practice' }
        ];
        const lapA1 = 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b-4';
        const lapA2 = 'club100_south/cadet_lw/2026-09-12/Lydd/11_02_practice-2';
        const lapB1 = 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b-1';

        state.lapDataLookup = {
            [lapA1]: { session_id: 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b', lap_num: 4 },
            [lapA2]: { session_id: 'club100_south/cadet_lw/2026-09-12/Lydd/11_02_practice', lap_num: 2 },
            [lapB1]: { session_id: 'club100/cadet/2026-09-12/Lydd/09_48_cadet_group_b', lap_num: 1 }
        };

        expect(formatLapForUrl(lapA1)).toBe('0_4');
        expect(formatLapForUrl(lapA2)).toBe('1_2');
        expect(formatLapForUrl(lapB1)).toBe('0_1');
        expect(['1_10', '0_4', '0_1', '1_2'].sort(compareShortLapKeys)).toEqual(['0_1', '0_4', '1_2', '1_10']);

        state.groupASelection.add(lapA1);
        state.groupASelection.add(lapA2);
        state.groupBSelection.add(lapB1);
        updateURL();
        expect(lastUrl()).toContain('lapsA=0_4%2C1_2');
        expect(lastUrl()).toContain('lapsB=0_1');
    });

    it('serializes tcol, dynamic groups/disabled flags, and built-in overlay opt-outs', () => {
        state.trajectoryColorMode = 'time';
        updateURL();
        expect(lastUrl()).toContain('tcol=time');

        state.trajectoryColorMode = 'delta_t';
        updateURL();
        expect(lastUrl()).toContain('tcol=delta_t');

        state.trajectoryColorMode = 'pedals';
        updateURL();
        expect(lastUrl()).not.toContain('tcol=');

        state.groups = ['A', 'B', 'C'];
        state.groupSelections['C'] = new Set(['lap-99']);
        state.groupEnabled['B'] = false;
        updateURL();
        expect(lastUrl()).toContain('groups=A%2CB%2CC');
        expect(lastUrl()).toContain('lapsC=lap-99');
        expect(lastUrl()).toContain('dis=B');

        state.agentOverlays = new Map([['gaze_sightline', { descriptor: { id: 'gaze_sightline' }, builtin: true }]]);
        state.activeOverlayIds = new Set();
        updateURL();
        expect(lastUrl()).toContain('overlays=none');

        state.agentOverlays = new Map();
        vi.stubGlobal('window', {
            location: { search: '?session_id=s1&overlays=none', pathname: '/telemetry/test' },
            history: { replaceState: mockReplaceState }
        });
        updateURL();
        expect(lastUrl()).not.toContain('overlays=');
    });
});
