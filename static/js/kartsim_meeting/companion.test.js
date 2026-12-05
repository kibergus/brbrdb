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
    initCompanionControl,
    handleCompanionCommand,
    isCompanionMode,
    refreshWorkspaceManifest,
    switchWorkspaceStudy
} from './companion.js';
import { state } from './state.js';
import * as lapSelection from './lap_selection.js';

vi.mock('./lap_selection.js', async (importOriginal) => {
    const actual = await importOriginal();
    return {
        handleReportTriggerAction: vi.fn(),
        maybeNavigateToSessionUrl: actual.maybeNavigateToSessionUrl,
        seekToDistance: vi.fn(),
        setPlotXLim: vi.fn(),
        setGroupALaps: vi.fn(),
        centerMapOnCoords: vi.fn(),
        focusMapOnRange: vi.fn(),
        collapseSidePanel: vi.fn(),
        expandSidePanel: vi.fn()
    };
});

function stubSearch(search, extraLocation = {}) {
    vi.stubGlobal('window', { location: { search, ...extraLocation } });
}

describe('companion.js', () => {
    let mockWebSocket;
    let createdSockets;

    beforeEach(() => {
        vi.clearAllMocks();
        vi.useFakeTimers();
        createdSockets = [];
        state.companionHttpBase = null;
        state.activeStudy = '';
        state.activeOverlayIds = new Set();

        mockWebSocket = vi.fn().mockImplementation(function (url) {
            this.url = url;
            this.readyState = 1;
            this.send = vi.fn();
            this.close = vi.fn().mockImplementation(() => {
                this.readyState = 3;
                if (this.onclose) this.onclose();
            });
            createdSockets.push(this);
        });
        mockWebSocket.OPEN = 1;
        mockWebSocket.CLOSED = 3;

        vi.stubGlobal('WebSocket', mockWebSocket);
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.unstubAllGlobals();
        state.companionHttpBase = null;
        state.activeStudy = '';
        state.activeOverlayIds = new Set();
    });

    it('ignores non-companion URLs and connects across companion/ws/port/ws_url query variants', () => {
        expect(isCompanionMode('')).toBe(false);
        expect(isCompanionMode('?tab=map&overlays=gaze_sightline')).toBe(false);
        expect(isCompanionMode('?study=2026-11-15_willow')).toBe(false);
        for (const qs of ['?companion=1', '?ws=1', '?ws_port=38472', '?ws_url=ws://127.0.0.1:38472/ws']) {
            expect(isCompanionMode(qs)).toBe(true);
        }

        stubSearch('');
        expect(initCompanionControl()).toBeNull();
        expect(mockWebSocket).not.toHaveBeenCalled();

        for (const [search, expectedUrl] of [
            ['?ws=1', 'ws://127.0.0.1:38472/ws'],
            ['?companion=1&ws_port=49152', 'ws://127.0.0.1:49152/ws'],
            ['?ws_url=ws://localhost:9000/custom', 'ws://localhost:9000/custom'],
            ['?ws_url=ws://evil.example/ws&ws_port=99999', 'ws://127.0.0.1:38472/ws']
        ]) {
            const ctl = (() => {
                stubSearch(search);
                return initCompanionControl();
            })();
            expect(ctl).not.toBeNull();
            expect(mockWebSocket).toHaveBeenCalledWith(expectedUrl);
            ctl.close();
        }
    });

    it('handles socket messages, reconnects after 3s on close, and survives socket errors', () => {
        stubSearch('?companion=1');
        const controller = initCompanionControl();
        expect(controller).not.toBeNull();
        expect(lapSelection.collapseSidePanel).toHaveBeenCalledWith(false);
        expect(mockWebSocket).toHaveBeenCalledWith('ws://127.0.0.1:38472/ws');

        const socket = controller.getSocket();
        socket.onopen();

        const payload = { type: 'TELEMETRY_JUMP', dist: 316.5, plots: ['speed', 'pedals'] };
        socket.onmessage({ data: JSON.stringify(payload) });
        expect(lapSelection.handleReportTriggerAction).toHaveBeenCalledWith(payload);

        createdSockets[0].onclose();
        createdSockets[0].onclose();
        vi.advanceTimersByTime(3000);
        expect(createdSockets).toHaveLength(2);

        expect(() => createdSockets[1].onerror(new Error('Connection refused'))).not.toThrow();

        controller.close();
        expect(createdSockets[1].close).toHaveBeenCalled();
    });

    it('routes telemetry commands cleanly and ignores null or invalid inputs', () => {
        for (const cmd of [
            { type: 'TELEMETRY_JUMP', dist: 316.5, xlim: [290, 380] },
            { type: 'TELEMETRY_SELECT_LAPS', lapsA: ['lap-1', 'lap-2'] },
            { type: 'TELEMETRY_CENTER_MAP', lat: 51.189, lng: 0.941, zoom: 17 },
            { type: 'telemetry_jump', dist: 400, plots: 'speed,steering' }
        ]) {
            handleCompanionCommand(cmd);
            expect(lapSelection.handleReportTriggerAction).toHaveBeenCalledWith(cmd);
        }

        expect(() => handleCompanionCommand(null)).not.toThrow();
        expect(() => handleCompanionCommand(undefined)).not.toThrow();
        expect(() => handleCompanionCommand('invalid')).not.toThrow();
    });

    it('syncs workspace manifest on COMPANION_READY, workspace_sync, and skips non-companion browsers', async () => {
        const fetchMock = vi.fn().mockResolvedValue({
            ok: true,
            json: async () => ({
                study: '2026-04-12_buckmore_eeg',
                studies: [{ id: '2026-04-12_buckmore_eeg', label: 'EEG Study' }],
                overlays: [],
                channels: [],
                plot_groups: []
            })
        });
        vi.stubGlobal('fetch', fetchMock);
        vi.stubGlobal('document', {
            getElementById: vi.fn().mockReturnValue(null),
            querySelector: vi.fn().mockReturnValue(null),
            querySelectorAll: vi.fn().mockReturnValue([])
        });

        stubSearch('?tab=map&overlays=gaze_sightline&study=2026-11-15_willow');
        expect(await refreshWorkspaceManifest()).toBeNull();
        expect(await switchWorkspaceStudy('another_study')).toBeNull();
        expect(state.activeStudy).toBe('another_study');
        expect(fetchMock).not.toHaveBeenCalled();

        stubSearch('?companion=1');
        handleCompanionCommand({
            type: 'COMPANION_READY',
            httpBase: 'http://127.0.0.1:45678',
            study: '2026-04-12_buckmore_eeg',
            activeOverlays: ['apex_markers']
        });
        await Promise.resolve();
        await Promise.resolve();

        expect(fetchMock).toHaveBeenCalledTimes(1);
        expect(fetchMock.mock.calls[0][0]).toContain('http://127.0.0.1:45678/api/workspace/manifest');
        expect(fetchMock.mock.calls[0][0]).toContain('study=2026-04-12_buckmore_eeg');
        expect(fetchMock.mock.calls[0][0]).toContain('overlays=apex_markers');
        expect(lapSelection.handleReportTriggerAction).not.toHaveBeenCalled();

        handleCompanionCommand({ type: 'workspace_sync', study: '2026-04-12_buckmore_eeg', activeOverlays: [] });
        await Promise.resolve();
        expect(fetchMock).toHaveBeenCalledTimes(2);

        state.companionHttpBase = null;
        handleCompanionCommand({
            type: 'workspace_sync',
            httpBase: 'https://evil.example',
            study: '2026-04-12_buckmore_eeg',
            activeOverlays: []
        });
        await Promise.resolve();
        expect(fetchMock).toHaveBeenCalledTimes(3);
        expect(fetchMock.mock.calls[2][0]).toContain('http://127.0.0.1:38472/api/workspace/manifest');
    });

    it('navigates cross-session without leaking activeStudy and handles same-session jumps in place', () => {
        const assignMock = vi.fn();
        stubSearch('?companion=1&ws_port=38472', {
            origin: 'http://127.0.0.1:5000',
            pathname: '/leagues/kartsim/senior/2026-04-10/lydd',
            assign: assignMock
        });

        handleCompanionCommand({
            sessionUrl: '/leagues/kartsim/senior/2026-04-12/buckmore_park?tab=map',
            dist: 200
        });
        expect(assignMock).toHaveBeenCalledTimes(1);
        expect(assignMock.mock.calls[0][0]).toContain('/leagues/kartsim/senior/2026-04-12/buckmore_park');
        expect(assignMock.mock.calls[0][0]).toContain('companion=1');
        expect(assignMock.mock.calls[0][0]).toContain('ws_port=38472');
        expect(lapSelection.handleReportTriggerAction).not.toHaveBeenCalled();

        assignMock.mockClear();
        handleCompanionCommand({
            sessionUrl: '/leagues/kartsim/senior/2026-04-10/lydd',
            dist: 315,
            turn: 2
        });
        expect(assignMock).not.toHaveBeenCalled();
        expect(lapSelection.handleReportTriggerAction).toHaveBeenCalledTimes(1);

        state.activeStudy = '2026-11-20_pfi_eeg_eyetracker';
        stubSearch('?session_id=18_00_practice&companion=1&ws_port=38472', {
            origin: 'http://127.0.0.1:5000',
            pathname: '/telemetry/kartsim/cadet/2026-11-20/PF%20International',
            assign: assignMock
        });
        assignMock.mockClear();
        handleCompanionCommand({
            sessionUrl: '/telemetry/club100_south/cadet_lw/2026-11-21/Silverstone?session_id=12_34_qualifying'
        });
        expect(assignMock.mock.calls[0][0]).not.toContain('study=2026-11-20_pfi_eeg_eyetracker');

        assignMock.mockClear();
        handleCompanionCommand({
            sessionUrl: '/telemetry/club100_south/cadet_lw/2026-11-21/Silverstone?session_id=14_15_race',
            study: '2026-11-21_silverstone_race',
            overlays: ['priory_lines']
        });
        expect(assignMock.mock.calls[0][0]).toContain('study=2026-11-21_silverstone_race');
        expect(assignMock.mock.calls[0][0]).toContain('overlays=priory_lines');
    });
});
