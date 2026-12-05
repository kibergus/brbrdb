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

import { describe, it, expect, afterEach, vi } from 'vitest';
import { formatRedirectPath } from './auth_builder.js';

describe('formatRedirectPath', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it('strips production and configured origin prefixes across HTTPS/HTTP URLs', () => {
        const cases = [
            ['https://brbrdb.brbrkitten.com/gallery?league=rotax', undefined, '/gallery?league=rotax'],
            ['https://brbrdb.brbrkitten.com/about', undefined, '/about'],
            ['https://brbrdb.brbrkitten.com/', undefined, '/'],
            ['https://brbrdb.brbrkitten.com', undefined, '/'],
            ['http://brbrdb.brbrkitten.com/gallery', undefined, '/gallery'],
            ['http://brbrdb.brbrkitten.com/', undefined, '/'],
            ['http://brbrdb.brbrkitten.com', undefined, '/'],
            ['http://localhost:5000/drivers', 'http://localhost:5000', '/drivers'],
            ['http://localhost:5000/', 'http://localhost:5000/', '/'],
            ['http://localhost:5000', 'http://localhost:5000', '/'],
        ];
        for (const [raw, origin, expected] of cases) {
            expect(formatRedirectPath(raw, origin)).toBe(expected);
        }

        vi.stubGlobal('window', { location: { origin: 'http://localhost:5000/' } });
        expect(formatRedirectPath('http://localhost:5000/drivers')).toBe('/drivers');
    });

    it('handles relative paths, plain names, empty values, and external URLs', () => {
        const cases = [
            ['/gallery', '/gallery'],
            ['gallery', '/gallery'],
            ['/league?league=piston_cup', '/league?league=piston_cup'],
            ['', '/'],
            ['   ', '/'],
            [null, '/'],
            [undefined, '/'],
            ['//evil.com/phish', '/'],
            ['https://brbrdb.brbrkitten.com.evil.com/phish', 'https://brbrdb.brbrkitten.com.evil.com/phish'],
            ['https://example.com/external', 'https://example.com/external'],
        ];
        for (const [raw, expected] of cases) {
            expect(formatRedirectPath(raw)).toBe(expected);
        }
    });
});
