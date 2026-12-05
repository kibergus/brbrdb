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

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { state } from './state.js';

describe('state.js tab-scoped state getters and setters', () => {
    beforeEach(() => {
        state.activeTab = 'map';
        state.groups = ['A', 'B'];
        state.groupVisibilityMap = { A: true, B: false };
        state.groupVisibilityStats = { A: true, B: true };
        state.groupEnabled = { A: true, B: true };
        state.groupSelectionsMap = { A: new Set(['lap-map-1']), B: new Set(['lap-map-2']) };
        state.groupSelectionsStats = { A: new Set(['lap-stats-1', 'lap-stats-2']), B: new Set(['lap-stats-3']) };
        state.sortModeMap = 'time';
        state.sortModeStats = 'num';
        state.currentTurnIdxMap = 1;
        state.currentTurnIdxStats = 3;
        state.activePlotChannels = new Set();
    });

    afterEach(() => {
        state.activeTab = 'stats';
        state.groups = ['A', 'B'];
        state.groupVisibilityMap = { A: true, B: false };
        state.groupVisibilityStats = { A: true, B: true };
        state.groupEnabled = { A: true, B: true };
        state.groupSelectionsMap = { A: new Set(), B: new Set() };
        state.groupSelectionsStats = { A: new Set(), B: new Set() };
        state.sortModeMap = 'time';
        state.sortModeStats = 'time';
        state.currentTurnIdxMap = 0;
        state.currentTurnIdxStats = 0;
        state.activePlotChannels = new Set();
    });

    it('isolates group visibility between map and stats tabs and respects groupEnabled', () => {
        state.activeTab = 'map';
        expect(state.groupAVisible).toBe(true);
        expect(state.groupBVisible).toBe(false);

        state.groupAVisible = false;
        state.groupBVisible = true;
        expect(state.groupAVisibleMap).toBe(false);
        expect(state.groupBVisibleMap).toBe(true);
        expect(state.groupAVisibleStats).toBe(true);
        expect(state.groupBVisibleStats).toBe(true);

        state.activeTab = 'stats';
        expect(state.groupAVisible).toBe(true);
        state.groupAVisible = false;
        state.groupBVisible = false;
        expect(state.groupAVisibleStats).toBe(false);
        expect(state.groupBVisibleStats).toBe(false);
        expect(state.groupBVisibleMap).toBe(true);

        state.groups = ['A', 'B', 'C'];
        state.groupEnabled = { A: true, B: false, C: true };
        expect(state.getActiveGroups()).toEqual(['A', 'C']);
        expect(state.isGroupVisible('B', 'stats')).toBe(false);
    });

    it('isolates group selections between map and stats tabs', () => {
        state.activeTab = 'map';
        expect(state.groupSelections.A.has('lap-map-1')).toBe(true);
        expect(state.groupSelections.A.has('lap-stats-1')).toBe(false);
        expect(state.getGroupSelections('stats').A.has('lap-stats-1')).toBe(true);
        expect(state.getGroupSelections('map').A.has('lap-map-1')).toBe(true);

        state.activeTab = 'stats';
        expect(state.groupSelections.A.has('lap-stats-1')).toBe(true);
        expect(state.groupSelections.A.has('lap-map-1')).toBe(false);
        state.groupSelections.A.add('lap-stats-new');
        expect(state.groupSelectionsStats.A.has('lap-stats-new')).toBe(true);
        expect(state.groupSelectionsMap.A.has('lap-stats-new')).toBe(false);
    });

    it('isolates sortMode, currentTurnIdx, and manages currentActivePlotTab', () => {
        state.activeTab = 'map';
        expect(state.sortMode).toBe('time');
        expect(state.currentTurnIdx).toBe(1);
        expect(state.getSortMode('stats')).toBe('num');
        expect(state.getCurrentTurnIdx('stats')).toBe(3);

        state.sortMode = 'turn';
        state.currentTurnIdx = 2;
        expect(state.sortModeMap).toBe('turn');
        expect(state.currentTurnIdxMap).toBe(2);
        expect(state.sortModeStats).toBe('num');
        expect(state.currentTurnIdxStats).toBe(3);

        state.activeTab = 'stats';
        expect(state.sortMode).toBe('num');
        expect(state.currentTurnIdx).toBe(3);
        state.sortMode = 'turn';
        state.currentTurnIdx = 5;
        expect(state.sortModeStats).toBe('turn');
        expect(state.currentTurnIdxStats).toBe(5);
        expect(state.currentTurnIdxMap).toBe(2);

        state.currentActivePlotTab = 'steering';
        expect(state.currentActivePlotTab).toBe('steering');
        state.currentActivePlotTab = null;
        expect(state.currentActivePlotTab).toBeNull();
    });
});
