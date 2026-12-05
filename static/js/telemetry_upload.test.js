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
    hasGyroscopeChannels,
    extractTelemetryData,
    buildRaceToolsPayload,
    mergeRaceBoxSessions,
    CsvTelemetryProcessor,
    TelemetryProcessor,
    BRT1_CHUNK_TYPES,
    DEFAULT_BRT1_CHANNELS,
    encodeBrt1Chunk,
    encodeBrt1Stream,
    decodeBrt1Stream
} from './telemetry_upload.js';
import { pointsToCsvData } from './racebox_ble.js';

describe('telemetry_upload.js', () => {
    const testSessionMeta = {
        track: 'Lydd',
        date: '2026-09-13',
        time: '10:31',
        league: 'club100_south',
        class_name: 'cadet_slw',
        session_name: 'Practice 1',
        session_id: 'practice_1'
    };

    it('detects gyroscope channels and extracts telemetry CSV sections', () => {
        for (const ch of ['Yaw Rate', 'Pitch Rate', 'Roll Rate']) {
            expect(hasGyroscopeChannels(`Time,Latitude,Longitude,Speed,${ch}`)).toBe(true);
        }
        expect(hasGyroscopeChannels('Time,Latitude,Longitude,Altitude,Speed,GForceX')).toBe(false);
        expect(hasGyroscopeChannels('')).toBe(false);

        const withMeta = [
            'Camera,HERO11 Black',
            'Date,2026-09-13',
            'Firmware,1.20',
            '',
            'CustomCol1,CustomCol2,CustomCol3',
            'val1,val2,val3'
        ].join('\n');
        expect(extractTelemetryData(withMeta)).toEqual({
            headerLine: 'CustomCol1,CustomCol2,CustomCol3',
            dataText: 'CustomCol1,CustomCol2,CustomCol3\nval1,val2,val3'
        });

        const rawOnly = 'Time,Speed,Throttle\n0.0,10.5,100\n0.1,11.2,100';
        expect(extractTelemetryData(rawOnly)).toEqual({
            headerLine: 'Time,Speed,Throttle',
            dataText: rawOnly
        });

        expect(extractTelemetryData('')).toEqual({ headerLine: '', dataText: '' });
        expect(extractTelemetryData('   \n\n  ')).toEqual({ headerLine: '', dataText: '' });
    });

    it('builds RaceTools CSV payloads and enforces required metadata', () => {
        const sampleData = 'Record,Time,Latitude,Longitude,Speed (m/s)\n1,10:31:00.000,51.05,-0.15,15.2';
        const payload = buildRaceToolsPayload(testSessionMeta, 'Test Driver', sampleData, 1.5);
        for (const token of [
            'Format,RaceTools CSV', 'Track name,Lydd', 'Date,2026-09-13', 'Time,10:31',
            'Driver name,Test Driver', 'League,club100_south', 'Class,cadet_slw',
            'Session,Practice 1', 'Session ID,practice_1', 'Distance to rear axle,1.5', sampleData
        ]) {
            expect(payload).toContain(token);
        }

        expect(buildRaceToolsPayload(testSessionMeta, 'Test Driver', 'Record,Time', null))
            .not.toContain('Distance to rear axle');

        expect(() => buildRaceToolsPayload({ ...testSessionMeta, session_id: '' }, 'Test Driver', 'Record,Time'))
            .toThrow(/Missing required session metadata: session_id/);
        expect(() => buildRaceToolsPayload({ ...testSessionMeta, league: '' }, 'Test Driver', 'Record,Time'))
            .toThrow(/Missing required session metadata: league/);
        expect(() => buildRaceToolsPayload({ ...testSessionMeta, class_name: '' }, 'Test Driver', 'Record,Time'))
            .toThrow(/Missing required session metadata: class_name/);
        expect(() => buildRaceToolsPayload(testSessionMeta, '', 'Record,Time'))
            .toThrow(/Driver name is required/);
        expect(() => buildRaceToolsPayload(testSessionMeta, 'Evil\nHeader,X', 'Record,Time'))
            .toThrow(/Invalid newline in driver name/);
        expect(() => buildRaceToolsPayload({ ...testSessionMeta, session_id: 'bad\r\nid' }, 'Test Driver', 'Record,Time'))
            .toThrow(/Invalid newline in metadata field: session_id/);
        expect(() => buildRaceToolsPayload(testSessionMeta, 'Test Driver', ''))
            .toThrow(/Telemetry data is required/);
    });

    it('processes CSV uploads cleanly and rejects unsupported extensions', async () => {
        expect(CsvTelemetryProcessor.canProcess({ name: 'track_data.csv' })).toBe(true);
        expect(CsvTelemetryProcessor.canProcess({ name: 'track_data.CSV' })).toBe(true);
        expect(CsvTelemetryProcessor.canProcess({ name: 'video.mp4' })).toBe(false);

        const gyroCsv = 'Record,Time,Latitude,Longitude,Yaw Rate\n1,10:00.0,51.0,0.0,0.1';
        await expect(
            CsvTelemetryProcessor.process(
                { name: 'test.csv', text: async () => gyroCsv },
                { sessionMeta: testSessionMeta, driverName: 'Test Driver', distanceToRearAxle: null }
            )
        ).rejects.toThrow(/Gyro arm length/);

        const wrapped = await CsvTelemetryProcessor.process(
            { name: 'test.csv', text: async () => gyroCsv },
            { sessionMeta: testSessionMeta, driverName: 'Test Driver', distanceToRearAxle: 1.5 }
        );
        expect(wrapped).toContain('Format,RaceTools CSV');
        expect(wrapped).toContain('Distance to rear axle,1.5');
        expect(wrapped).toContain(gyroCsv);

        const preformatted = 'Format,RaceTools CSV\nTrack name,Lydd\n\nRecord,Time\n1,10:00';
        expect(await CsvTelemetryProcessor.process({ name: 'pre.csv', text: async () => preformatted }, {}))
            .toBe(preformatted);

        await expect(TelemetryProcessor.process({ name: 'telemetry.json' }, {})).rejects.toThrow(/Unsupported file type/);
    });

    it('builds RaceTools payloads from RaceBox points and merges sessions chronologically', () => {
        const dataText = pointsToCsvData([{
            timestampMs: 1000,
            dateTime: new Date(Date.UTC(2026, 8, 13, 10, 31, 0)),
            latitude: 51.05,
            longitude: -0.15,
            altitudeM: 45.0,
            speedMs: 15.2,
            gForceX: 0.15,
            gForceY: -0.25,
            gForceZ: 0.98,
            yawRateDegS: -15.0,
            pitchRateDegS: 10.0,
            rollRateDegS: 5.0
        }]);
        const payload = buildRaceToolsPayload(testSessionMeta, 'Test Driver', dataText, 1.5);
        expect(payload).toContain('GForceLat,GForceLon,GForceVert');
        expect(payload).not.toContain('GForceX');
        expect(payload).toContain('Yaw Rate');
        expect(payload).toContain('-15.000');

        expect(mergeRaceBoxSessions([])).toEqual([]);
        expect(mergeRaceBoxSessions(null)).toEqual([]);

        const s1 = { id: 's1', points: [{ timestampMs: 1000, latitude: 51.1 }, { timestampMs: 1040, latitude: 51.2 }] };
        const s2 = { id: 's2', points: [{ timestampMs: 2000, latitude: 51.3 }, { timestampMs: 2040, latitude: 51.4 }] };
        expect(mergeRaceBoxSessions([s2, s1]).map(p => p.timestampMs)).toEqual([1000, 1040, 2000, 2040]);

        const overlap = { id: 's3', points: [{ timestampMs: 1040, latitude: 51.2 }, { timestampMs: 1080, latitude: 51.3 }] };
        expect(mergeRaceBoxSessions([s1, overlap]).map(p => p.timestampMs)).toEqual([1000, 1040, 1080]);
    });

    describe('BRT1 Protocol (telemetry_upload.js)', () => {
        it('validates constants, chunk framing, and payload size overflow', () => {
            expect(BRT1_CHUNK_TYPES).toEqual({
                MAGIC: 0x01, METADATA: 0x02, BASELINE: 0x03, DELTA: 0x04, EOS: 0xFF
            });
            expect(DEFAULT_BRT1_CHANNELS.find(c => c.name === 'Time')?.scale).toBe(0.001);

            const chunk = encodeBrt1Chunk(BRT1_CHUNK_TYPES.MAGIC, new Uint8Array([0x42, 0x52, 0x54, 0x31]));
            expect(Array.from(chunk)).toEqual([4, 0, 0x01, 0x42, 0x52, 0x54, 0x31]);

            expect(() => encodeBrt1Chunk(BRT1_CHUNK_TYPES.METADATA, new Uint8Array(65536))).toThrow(/exceeds 65535/);
        });

        it('round-trips records with baseline+delta quantization, NaN recovery, and EOS chunks', () => {
            const channels = [
                { name: 'Time', scale: 0.001 },
                { name: 'Latitude', scale: 1e-7 },
                { name: 'Longitude', scale: 1e-7 },
                { name: 'Speed', scale: 0.01 },
                { name: 'Lap', scale: 1.0 }
            ];
            const records = [
                { Time: 0.0, Latitude: 51.5000000, Longitude: -0.1000000, Speed: 10.0, Lap: 1 },
                { Time: 0.010, Latitude: 51.5000100, Longitude: -0.1000050, Speed: 10.2, Lap: 1 },
                { Time: 0.020, Latitude: 51.5000200, Longitude: -0.1000100, Speed: 10.5, Lap: 1 }
            ];

            const streamBytes = encodeBrt1Stream(testSessionMeta, channels, records);
            expect(streamBytes.slice(0, 7)).toEqual(new Uint8Array([4, 0, 1, 0x42, 0x52, 0x54, 0x31]));

            const decoded = decodeBrt1Stream(streamBytes);
            expect(decoded.metadata.track).toBe('Lydd');
            expect(decoded.channels).toHaveLength(5);
            expect(decoded.records).toHaveLength(3);
            expect(decoded.records[0].Time).toBeCloseTo(0.0, 3);
            expect(decoded.records[1].Speed).toBeCloseTo(10.2, 2);
            expect(decoded.records[2].Latitude).toBeCloseTo(51.5000200, 7);

            // NaN keyframe recovery
            const nanStream = encodeBrt1Stream(
                testSessionMeta,
                [{ name: 'Time', scale: 0.001 }, { name: 'Speed', scale: 0.01 }],
                [{ Time: 0.0, Speed: 10.0 }, { Time: 0.01, Speed: null }, { Time: 0.02, Speed: 12.0 }]
            );
            const decodedNan = decodeBrt1Stream(nanStream);
            expect(decodedNan.records[0].Speed).toBeCloseTo(10.0, 2);
            expect(decodedNan.records[1].Speed).toBeNull();
            expect(decodedNan.records[2].Speed).toBeCloseTo(12.0, 2);

            // Trailing EOS chunk stops cleanly with earlier records preserved
            const eosStream = new Uint8Array([
                ...encodeBrt1Stream(
                    testSessionMeta,
                    [{ name: 'Time', scale: 0.001 }, { name: 'Speed', scale: 0.01 }],
                    [{ Time: 0.0, Speed: 15.0 }, { Time: 0.01, Speed: 15.5 }]
                ),
                ...encodeBrt1Chunk(BRT1_CHUNK_TYPES.EOS)
            ]);
            const decodedEos = decodeBrt1Stream(eosStream);
            expect(decodedEos.records).toHaveLength(2);
            expect(decodedEos.records[1].Speed).toBeCloseTo(15.5, 2);

            // Large jump exceeding int16 range triggers lossless BASELINE keyframe instead of clamping
            const jumpStream = encodeBrt1Stream(
                testSessionMeta,
                [{ name: 'Time', scale: 0.001 }, { name: 'Speed', scale: 0.001 }],
                [{ Time: 0.0, Speed: 10.0 }, { Time: 0.01, Speed: 100.0 }]
            );
            const decodedJump = decodeBrt1Stream(jumpStream);
            expect(decodedJump.records[1].Speed).toBeCloseTo(100.0, 3);
        });

        it('rejects truncated streams, invalid scales, zero-channel deltas, bad magic, and unknown chunk types', () => {
            expect(() => encodeBrt1Stream(
                testSessionMeta,
                [{ name: 'Time', scale: 0 }],
                [{ Time: 0.0 }]
            )).toThrow(/Invalid scale/);
            expect(() => decodeBrt1Stream(new Uint8Array([4, 0]))).toThrow(/Truncated BRT1 stream/);
            expect(() => decodeBrt1Stream(new Uint8Array([4, 0, 1, 0x42, 0x52, 0x54, 0x31, 10, 0, 2, 0x7b])))
                .toThrow(/Truncated chunk payload/);
            expect(() => decodeBrt1Stream(new Uint8Array([4, 0, 1, 0x42, 0x41, 0x44, 0x21])))
                .toThrow(/Invalid BRT1 magic/);
            expect(() => decodeBrt1Stream(new Uint8Array([4, 0, 1, 0x42, 0x52, 0x54, 0x31, 0, 0, 0x99])))
                .toThrow(/Unknown BRT1 chunk type/);

            const zeroChanMeta = encodeBrt1Stream(testSessionMeta, [], []);
            const deltaZero = encodeBrt1Chunk(BRT1_CHUNK_TYPES.DELTA, new Uint8Array(2));
            expect(() => decodeBrt1Stream(new Uint8Array([...zeroChanMeta, ...deltaZero])))
                .toThrow(/zero channels/);
        });
    });
});
