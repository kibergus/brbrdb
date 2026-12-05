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

import { describe, it, expect } from 'vitest';
import {
    computeFletcherChecksum,
    encodeMessage,
    RaceBoxStreamParser,
    decodeRecord,
    splitIntoSessions,
    resolveAxisValue,
    pointsToCsvData,
    findMatchingSessionIndex,
    formatDuration,
    CLASS_CUSTOM,
    ID_DOWNLOAD,
    ID_HISTORY,
    ID_STATE_CHANGE
} from './racebox_ble.js';

function createSampleRecordPayload(overrides = {}) {
    const buffer = new ArrayBuffer(80);
    const view = new DataView(buffer);

    view.setUint32(0, overrides.iTow ?? 12345678, true);
    view.setUint16(4, overrides.year ?? 2026, true);
    view.setUint8(6, overrides.month ?? 9);
    view.setUint8(7, overrides.day ?? 12);
    view.setUint8(8, overrides.hour ?? 11);
    view.setUint8(9, overrides.minute ?? 2);
    view.setUint8(10, overrides.second ?? 15);
    view.setUint8(11, overrides.validFlags ?? 0);
    view.setUint32(12, overrides.timeAcc ?? 100, true);
    view.setInt32(16, overrides.nano ?? 500000000, true);
    view.setUint8(20, overrides.fixStatus ?? 3);
    view.setUint8(23, overrides.numSvs ?? 16);

    view.setInt32(24, overrides.lonRaw ?? -1234567, true);
    view.setInt32(28, overrides.latRaw ?? 515000000, true);
    view.setInt32(32, 50000, true);
    view.setInt32(36, overrides.mslAltMm ?? 45000, true);
    view.setUint32(40, 1000, true);
    view.setUint32(44, 1500, true);
    view.setInt32(48, overrides.speedMmS ?? 25000, true);
    view.setInt32(52, overrides.headingRaw ?? 18000000, true);
    view.setUint32(56, 100, true);
    view.setUint32(60, 100, true);
    view.setUint16(64, 120, true);
    view.setUint8(67, 41);

    view.setInt16(68, overrides.gForceX ?? 150, true);
    view.setInt16(70, overrides.gForceY ?? -250, true);
    view.setInt16(72, overrides.gForceZ ?? 980, true);
    view.setInt16(74, overrides.rotX ?? 500, true);
    view.setInt16(76, overrides.rotY ?? 1000, true);
    view.setInt16(78, overrides.rotZ ?? -1500, true);

    return new Uint8Array(buffer);
}

function makeHistoryPackets(count, startEpochMs, stepMs = 40) {
    const packets = [];
    for (let i = 0; i < count; i++) {
        const epochMs = startEpochMs + i * stepMs;
        const d = new Date(epochMs);
        const payload = createSampleRecordPayload({
            iTow: epochMs % 1000000,
            year: d.getUTCFullYear(),
            month: d.getUTCMonth() + 1,
            day: d.getUTCDate(),
            hour: d.getUTCHours(),
            minute: d.getUTCMinutes(),
            second: d.getUTCSeconds(),
            nano: d.getUTCMilliseconds() * 1000000,
            lonRaw: 0,
            latRaw: 510000000,
            speedMmS: 20000 + i * 10
        });
        packets.push({ msgClass: CLASS_CUSTOM, msgId: ID_HISTORY, payload });
    }
    return packets;
}

describe('racebox_ble.js', () => {
    it('computes Fletcher checksums and encodes empty and non-empty UBX messages', () => {
        expect(computeFletcherChecksum(new Uint8Array([0xFF, 0x23, 0x00, 0x00]))).toEqual([0x22, 0x65]);
        expect(Array.from(encodeMessage(CLASS_CUSTOM, ID_DOWNLOAD))).toEqual([
            0xB5, 0x62, 0xFF, 0x23, 0x00, 0x00, 0x22, 0x65
        ]);

        const wire = encodeMessage(0xFF, 0x02, new Uint8Array([0x01, 0x02, 0x03]));
        expect(Array.from(wire)).toEqual([
            0xB5, 0x62, 0xFF, 0x02, 3, 0, 1, 2, 3,
            ...computeFletcherChecksum(new Uint8Array([0xFF, 0x02, 0x03, 0x00, 1, 2, 3]))
        ]);
    });

    describe('RaceBoxStreamParser', () => {
        it('parses single, chunked, and batched packets cleanly', () => {
            const parser = new RaceBoxStreamParser();

            const single = parser.feed(encodeMessage(0xFF, 0x02, new Uint8Array([1, 2, 3])));
            expect(single).toHaveLength(1);
            expect(single[0].msgClass).toBe(0xFF);
            expect(single[0].msgId).toBe(0x02);
            expect(Array.from(single[0].payload)).toEqual([1, 2, 3]);

            const split = encodeMessage(0xFF, 0x02, new Uint8Array([1, 2, 3, 4]));
            expect(parser.feed(split.slice(0, 4))).toEqual([]);
            const afterSplit = parser.feed(split.slice(4));
            expect(afterSplit).toHaveLength(1);
            expect(Array.from(afterSplit[0].payload)).toEqual([1, 2, 3, 4]);

            const pkt1 = encodeMessage(0xFF, 0x02, new Uint8Array([1]));
            const pkt2 = encodeMessage(0xFF, 0x03, new Uint8Array([2, 3]));
            const batched = parser.feed(new Uint8Array([...pkt1, ...pkt2]));
            expect(batched.map(p => p.msgId)).toEqual([0x02, 0x03]);

            const rawArrayBuf = encodeMessage(0xFF, 0x02, new Uint8Array([7])).buffer;
            const fromAb = parser.feed(rawArrayBuf);
            expect(fromAb).toHaveLength(1);
            expect(Array.from(fromAb[0].payload)).toEqual([7]);
        });

        it('skips garbage/corrupted packets and clears partial state on reset()', () => {
            const parser = new RaceBoxStreamParser();
            const wire = encodeMessage(0xFF, 0x02, new Uint8Array([42]));
            const withGarbage = new Uint8Array([0x12, 0x34, 0xB5, 0x00, ...wire]);
            const afterGarbage = parser.feed(withGarbage);
            expect(afterGarbage).toHaveLength(1);
            expect(Array.from(afterGarbage[0].payload)).toEqual([42]);

            const badWire = encodeMessage(0xFF, 0x02, new Uint8Array([1, 2]));
            badWire[badWire.length - 1] ^= 0xFF;
            const goodWire = encodeMessage(0xFF, 0x02, new Uint8Array([9, 9]));
            const recovered = parser.feed(new Uint8Array([...badWire, ...goodWire]));
            expect(recovered).toHaveLength(1);
            expect(Array.from(recovered[0].payload)).toEqual([9, 9]);

            parser.feed(goodWire.slice(0, 4));
            parser.reset();
            expect(parser.feed(goodWire)).toHaveLength(1);
        });
    });

    describe('decodeRecord', () => {
        it('decodes 80-byte record payloads and rejects short payloads', () => {
            const pt = decodeRecord(createSampleRecordPayload());
            expect(pt).not.toBeNull();
            expect(pt.latitude).toBeCloseTo(51.5, 5);
            expect(pt.longitude).toBeCloseTo(-0.1234567, 6);
            expect(pt.altitudeM).toBeCloseTo(45.0, 2);
            expect(pt.speedMs).toBeCloseTo(25.0, 2);
            expect(pt.headingDeg).toBeCloseTo(180.0, 2);
            expect(pt.gForceLat).toBeCloseTo(0.15, 3);
            expect(pt.gForceLon).toBeCloseTo(-0.25, 3);
            expect(pt.gForceVert).toBeCloseTo(0.98, 3);
            expect(pt.rollRateDegS).toBeCloseTo(5.0, 2);
            expect(pt.pitchRateDegS).toBeCloseTo(10.0, 2);
            expect(pt.yawRateDegS).toBeCloseTo(-15.0, 2);
            expect(pt.batteryVolts).toBeCloseTo(4.1, 1);
            expect(pt.numSvs).toBe(16);
            expect(pt.dateTime.toISOString()).toBe('2026-09-12T11:02:15.500Z');

            const ptNegNano = decodeRecord(createSampleRecordPayload({ nano: -5000000 }));
            expect(ptNegNano.dateTime.toISOString()).toBe('2026-09-12T11:02:14.995Z');

            expect(decodeRecord(new Uint8Array(79))).toBeNull();
        });
    });

    describe('splitIntoSessions', () => {
        it('splits on state-change packets or >30s gaps and discards snippets under 50 records', () => {
            const start1 = Date.UTC(2026, 8, 12, 10, 0, 0);
            const start2 = Date.UTC(2026, 8, 12, 11, 0, 0);
            const stateChangePkt = { msgClass: CLASS_CUSTOM, msgId: ID_STATE_CHANGE, payload: new Uint8Array(0) };

            const byState = splitIntoSessions([
                ...makeHistoryPackets(60, start1),
                stateChangePkt,
                ...makeHistoryPackets(60, start2)
            ]);
            expect(byState).toHaveLength(2);
            expect([byState[0].pointsCount, byState[1].pointsCount]).toEqual([60, 60]);
            expect(byState[0].startTime.getUTCHours()).toBe(10);
            expect(byState[1].startTime.getUTCHours()).toBe(11);

            const byGap = splitIntoSessions([
                ...makeHistoryPackets(60, start1),
                ...makeHistoryPackets(60, start1 + 60 * 40 + 60000)
            ]);
            expect(byGap).toHaveLength(2);

            expect(splitIntoSessions(makeHistoryPackets(30, start1))).toEqual([]);
        });
    });

    describe('resolveAxisValue & pointsToCsvData', () => {
        it('resolves axis signs/keys and generates CSV with default or oriented axes', () => {
            expect(resolveAxisValue({ x: 2, y: -3, z: 4 }, '+x')).toBe(2);
            expect(resolveAxisValue({ x: 2, y: -3, z: 4 }, '-y')).toBe(3);
            expect(resolveAxisValue({ x: 2, y: -3, z: 4 }, 'invalid')).toBe(0);
            expect(resolveAxisValue({ x: 2, y: -3, z: 4 }, null)).toBe(0);

            const points = [
                {
                    timestampMs: 1000,
                    dateTime: new Date(Date.UTC(2026, 8, 12, 11, 2, 15, 0)),
                    latitude: 51.5,
                    longitude: -0.1234567,
                    altitudeM: 45.0,
                    speedMs: 25.0,
                    gForceX: 0.15,
                    gForceY: -0.25,
                    gForceZ: 0.98,
                    yawRateDegS: -15.0,
                    pitchRateDegS: 10.0,
                    rollRateDegS: 5.0
                },
                {
                    timestampMs: 1040,
                    dateTime: new Date(Date.UTC(2026, 8, 12, 11, 2, 15, 40)),
                    latitude: 51.50001,
                    longitude: -0.123456,
                    altitudeM: 45.1,
                    speedMs: 25.2,
                    gForceX: 0.16,
                    gForceY: -0.24,
                    gForceZ: 0.99,
                    yawRateDegS: -14.8,
                    pitchRateDegS: 10.1,
                    rollRateDegS: 5.1
                }
            ];

            const lines = pointsToCsvData(points).split('\n');
            expect(lines).toHaveLength(3);
            expect(lines[0]).toContain('GForceLat,GForceLon,GForceVert,Yaw Rate,Pitch Rate,Roll Rate');
            expect(lines[1]).toBe('1,2026-09-12T11:02:15.000Z,51.5000000,-0.1234567,45.00,25.000,0.150,-0.250,0.980,-15.000,10.000,5.000,1,0.00');
            expect(lines[2]).toBe('2,2026-09-12T11:02:15.040Z,51.5000100,-0.1234560,45.10,25.200,0.160,-0.240,0.990,-14.800,10.100,5.100,1,0.00');

            // 90 deg CCW sideways mount: Lat = +Y (-0.250), Lon = -X (-0.150), Vert = +Z (0.980)
            const rotated = pointsToCsvData(points.slice(0, 1), { lat: '+y', lon: '-x', vert: '+z', yaw: '+z' }).split('\n');
            expect(rotated[1]).toContain('1,2026-09-12T11:02:15.000Z,51.5000000,-0.1234567,45.00,25.000,-0.250,-0.150,0.980,-15.000,10.000,5.000,1,0.00');
        });
    });

    it('matches sessions by time and formats durations cleanly', () => {
        const sessions = [
            { id: 1, startTime: new Date(Date.UTC(2026, 8, 12, 9, 30, 0)) },
            { id: 2, startTime: new Date(Date.UTC(2026, 8, 12, 11, 2, 0)) },
            { id: 3, startTime: new Date(Date.UTC(2026, 8, 12, 14, 0, 0)) }
        ];
        expect(findMatchingSessionIndex(sessions, '2026-09-12', '11:02')).toBe(1);
        expect(findMatchingSessionIndex(sessions, 'bad-date', '11:02')).toBe(0);
        expect(findMatchingSessionIndex([{ id: 1, startTime: new Date() }], '2026-09-12', '11:02')).toBe(0);
        expect(findMatchingSessionIndex([], '2026-09-12', '11:02')).toBe(-1);

        expect(formatDuration(45)).toBe('45s');
        expect(formatDuration(125)).toBe('2m 05s');
        expect(formatDuration(3665)).toBe('1h 01m 05s');
        expect(formatDuration(0)).toBe('0s');
        expect(formatDuration(-5)).toBe('0s');
        expect(formatDuration(NaN)).toBe('0s');
    });
});
