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
import { reloadSocialPlot, downloadAllPlots } from './meeting_socials.js';

describe('meeting_socials.js', () => {
    let mockImg;
    let mockLoading;
    let mockGapInput;
    let mockViolinInput;

    beforeEach(() => {
        mockImg = {
            id: 'social-img-1',
            src: 'https://example.com/plots/combined_plot.png?session=s1&session=s2&aspect=4%3A5',
            style: { display: 'block' },
            getAttribute: vi.fn(() => 'Heat 1 Plot')
        };
        mockLoading = { id: 'social-loading-1', style: { display: 'none' } };
        mockGapInput = { value: '' };
        mockViolinInput = { value: '' };

        vi.stubGlobal('window', {
            location: { origin: 'https://example.com' },
            URL: { createObjectURL: vi.fn(() => 'blob:mock-url'), revokeObjectURL: vi.fn() }
        });
        vi.stubGlobal('document', {
            addEventListener: vi.fn(),
            querySelectorAll: vi.fn(() => []),
            getElementById: vi.fn((id) => {
                if (id === 'social-img-1') return mockImg;
                if (id === 'social-loading-1') return mockLoading;
                return null;
            }),
            querySelector: vi.fn((selector) => {
                if (selector.includes('gap-override-input')) return mockGapInput;
                if (selector.includes('violin-override-input')) return mockViolinInput;
                return null;
            })
        });
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.unstubAllGlobals();
    });

    it('reloads plot with override parameters and clears empty overrides', () => {
        mockGapInput.value = '10.5';
        mockViolinInput.value = '4.0';

        reloadSocialPlot(1);
        expect(mockImg.style.display).toBe('none');
        expect(mockLoading.style.display).toBe('flex');
        expect(mockImg.src).toContain('maxy=10.5');
        expect(mockImg.src).toContain('maxy_violin=4.0');
        expect(mockImg.src).toContain('aspect=4%3A5');

        mockGapInput.value = '';
        mockViolinInput.value = '';
        reloadSocialPlot(1);
        expect(mockImg.src).not.toContain('maxy=');
        expect(mockImg.src).not.toContain('maxy_violin=');
        expect(mockImg.src).toContain('session=s1');
        expect(mockImg.src).toContain('session=s2');

        expect(() => reloadSocialPlot(999)).not.toThrow();
    });

    it('downloads all plots while toggling button disabled state and cleaning up links', async () => {
        vi.useFakeTimers();
        const mockBtn = { disabled: false, style: { opacity: '1' }, textContent: 'Download All' };
        const mockLink = { href: '', download: '', click: vi.fn() };
        const body = { appendChild: vi.fn(), removeChild: vi.fn() };

        vi.stubGlobal('document', {
            ...document,
            querySelectorAll: vi.fn(() => [mockImg]),
            getElementById: vi.fn((id) => (id === 'download-all-btn' ? mockBtn : null)),
            createElement: vi.fn(() => mockLink),
            body
        });
        vi.stubGlobal('fetch', vi.fn()
            .mockResolvedValueOnce({ ok: true, blob: async () => new Blob(['png']) })
            .mockResolvedValueOnce({ ok: false, status: 500 }));

        const promise = downloadAllPlots();
        await vi.advanceTimersByTimeAsync(400);
        await promise;

        expect(mockLink.download).toBe('heat-1-plot.png');
        expect(mockLink.click).toHaveBeenCalledTimes(1);
        expect(body.appendChild).toHaveBeenCalledWith(mockLink);
        expect(body.removeChild).toHaveBeenCalledWith(mockLink);
        expect(window.URL.revokeObjectURL).toHaveBeenCalledWith('blob:mock-url');
        expect(mockBtn.disabled).toBe(false);
        expect(mockBtn.style.opacity).toBe('1');
        expect(mockBtn.textContent).toBe('Download All');

        // Non-ok response should skip object URL creation and still restore button state
        vi.mocked(mockLink.click).mockClear();
        vi.mocked(window.URL.createObjectURL).mockClear();
        await downloadAllPlots();
        expect(window.URL.createObjectURL).not.toHaveBeenCalled();
        expect(mockLink.click).not.toHaveBeenCalled();
        expect(mockBtn.disabled).toBe(false);
        expect(mockBtn.textContent).toBe('Download All');
    });
});
