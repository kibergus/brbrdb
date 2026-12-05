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

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
    isSphericalVideo,
    formatTime,
    stepVideo,
    togglePlay,
    stopAllOthers,
    seekVideo,
    PanoramaViewer,
    toggle360View,
    syncVideo360Mode,
    getOrCreatePanoramaViewer
} from './video_player.js';

function createMockElement(tagName = 'div') {
    const children = [];
    const listeners = {};
    const attributes = {};
    let className = '';
    const classList = {
        add: vi.fn(c => { if (!className.includes(c)) className = `${className} ${c}`.trim(); }),
        remove: vi.fn(c => { className = className.replace(new RegExp(`\\b${c}\\b`, 'g'), '').trim(); }),
        toggle: vi.fn(c => { if (className.includes(c)) classList.remove(c); else classList.add(c); }),
        contains: vi.fn(c => className.includes(c))
    };

    const el = {
        tagName: tagName.toUpperCase(),
        children,
        style: {},
        innerHTML: '',
        textContent: '',
        dataset: {},
        id: '',
        src: '',
        videoWidth: 0,
        videoHeight: 0,
        readyState: 4,
        paused: true,
        ended: false,
        duration: 100,
        currentTime: 0,
        playbackRate: 1.0,
        parentElement: null,
        get className() { return className; },
        set className(v) { className = String(v); },
        classList,
        setAttribute(k, v) { attributes[k] = String(v); },
        getAttribute(k) { return attributes[k]; },
        appendChild(child) {
            child.parentElement = this;
            children.push(child);
            return child;
        },
        closest(selector) {
            let cur = this;
            while (cur) {
                if (selector.startsWith('.') && cur.classList.contains(selector.slice(1))) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        querySelectorAll(selector) {
            const results = [];
            const walk = (node) => {
                if (!node || !node.children) return;
                for (const c of node.children) {
                    if (selector.startsWith('.') && c.className.split(/\s+/).includes(selector.slice(1))) {
                        results.push(c);
                    }
                    walk(c);
                }
            };
            walk(this);
            return results;
        },
        querySelector(selector) {
            const res = this.querySelectorAll(selector);
            return res.length > 0 ? res[0] : null;
        },
        addEventListener(evt, fn) {
            listeners[evt] = listeners[evt] || [];
            listeners[evt].push(fn);
        },
        removeEventListener(evt, fn) {
            if (listeners[evt]) listeners[evt] = listeners[evt].filter(f => f !== fn);
        },
        getBoundingClientRect() {
            return { left: 0, top: 0, width: 800, height: 450 };
        },
        getContext() {
            return null;
        },
        play: vi.fn(() => { el.paused = false; }),
        pause: vi.fn(() => { el.paused = true; }),
        load: vi.fn()
    };
    return el;
}

describe('video_player.js', () => {
    it('formats durations as mm:ss and hh:mm:ss', () => {
        expect(formatTime(0)).toBe('0:00');
        expect(formatTime(65)).toBe('1:05');
        expect(formatTime(599)).toBe('9:59');
        expect(formatTime(3600)).toBe('1:00:00');
        expect(formatTime(3665)).toBe('1:01:05');
        expect(formatTime(-5)).toBe('0:00');
        expect(formatTime(NaN)).toBe('0:00');
        expect(formatTime(Infinity)).toBe('0:00');
    });

    it('detects spherical videos from dataset, filename conventions, and 2:1 aspect ratio', () => {
        const flagged = createMockElement('video');
        flagged.dataset.spherical = 'true';
        expect(isSphericalVideo(flagged)).toBe(true);

        flagged.dataset.spherical = 'false';
        expect(isSphericalVideo(flagged, 'CAM_20261107114937_0001_D.mov')).toBe(false);

        const plain = createMockElement('video');
        expect(isSphericalVideo(plain, 'CAM_20261107114937_0001_D.mov')).toBe(true);
        expect(isSphericalVideo(plain, 'my_race_360_track.mp4')).toBe(true);
        expect(isSphericalVideo(plain, 'normal_gopro_video.mp4')).toBe(false);

        plain.videoWidth = 2160;
        plain.videoHeight = 1080;
        expect(isSphericalVideo(plain)).toBe(true);
        plain.videoWidth = 1920;
        expect(isSphericalVideo(plain, 'race.mp4')).toBe(false);

        expect(isSphericalVideo(null)).toBe(false);
    });

    describe('playback controls and PanoramaViewer', () => {
        let card;
        let container;
        let video;
        let otherVideo;

        beforeEach(() => {
            card = createMockElement('div');
            card.className = 'video-card';
            container = createMockElement('div');
            container.className = 'video-container';
            card.appendChild(container);

            video = createMockElement('video');
            video.id = 'video-test';
            video.src = '/test.mp4';
            video.currentTime = 10;
            container.appendChild(video);

            otherVideo = createMockElement('video');
            otherVideo.id = 'video-other';
            otherVideo.paused = false;

            const btn = createMockElement('button');
            btn.className = 'v-btn btn-360';
            card.appendChild(btn);

            vi.stubGlobal('document', {
                createElement: (tag) => createMockElement(tag),
                getElementById: (id) => (id === 'video-test' ? video : id === 'video-other' ? otherVideo : null),
                querySelectorAll: (sel) => (sel === 'video' ? [video, otherVideo] : [])
            });
            vi.stubGlobal('window', {
                location: { origin: 'http://localhost' },
                devicePixelRatio: 1,
                addEventListener: vi.fn(),
                removeEventListener: vi.fn()
            });
        });

        afterEach(() => {
            vi.unstubAllGlobals();
        });

        it('steps, toggles playback, stops other videos, and seeks cleanly within bounds', () => {
            stepVideo('video-test', 5);
            expect(video.pause).toHaveBeenCalled();
            expect(video.currentTime).toBe(15);
            stepVideo('video-test', -50);
            expect(video.currentTime).toBe(0);
            stepVideo('video-test', 500);
            expect(video.currentTime).toBe(100);

            togglePlay('video-test');
            expect(otherVideo.pause).toHaveBeenCalled();
            expect(video.play).toHaveBeenCalled();
            expect(video.paused).toBe(false);

            togglePlay('video-test');
            expect(video.paused).toBe(true);

            video.paused = false;
            stopAllOthers(otherVideo);
            expect(video.paused).toBe(true);

            seekVideo({
                clientX: 200,
                currentTarget: { getBoundingClientRect: () => ({ left: 0, width: 800 }) }
            }, 'video-test');
            expect(video.currentTime).toBeCloseTo(25);

            // clientX === 0 must not fall through as falsy; zero-width or NaN duration is a no-op
            seekVideo({
                clientX: 0,
                currentTarget: { getBoundingClientRect: () => ({ left: 0, width: 800 }) }
            }, 'video-test');
            expect(video.currentTime).toBe(0);

            video.currentTime = 42;
            seekVideo({
                clientX: 100,
                currentTarget: { getBoundingClientRect: () => ({ left: 0, width: 0 }) }
            }, 'video-test');
            expect(video.currentTime).toBe(42);

            video.duration = NaN;
            seekVideo({
                clientX: 100,
                currentTarget: { getBoundingClientRect: () => ({ left: 0, width: 800 }) }
            }, 'video-test');
            expect(video.currentTime).toBe(42);
        });

        it('initializes PanoramaViewer and clamps pitch, wheel FOV, and toggles 360 mode', () => {
            const viewer = getOrCreatePanoramaViewer(video);
            expect(viewer).toBeInstanceOf(PanoramaViewer);
            expect(viewer.yaw).toBe(0);
            expect(viewer.pitch).toBe(0);
            expect(viewer.fov).toBeCloseTo(80 * Math.PI / 180);
            expect(viewer.canvas).not.toBeNull();
            expect(viewer.compassEl).not.toBeNull();

            viewer.enable();
            expect(viewer.enabled).toBe(true);
            expect(container.classList.contains('is-360')).toBe(true);

            viewer.canvas.clientHeight = 400;
            viewer.onPointerDown({ clientX: 100, clientY: 100 });
            viewer.onPointerMove({ clientX: 100, clientY: -1000 });
            const maxPitch = 85 * Math.PI / 180;
            expect(viewer.pitch).toBeCloseTo(-maxPitch, 2);
            viewer.onPointerMove({ clientX: 100, clientY: 1000 });
            expect(viewer.pitch).toBeCloseTo(maxPitch, 2);

            for (let i = 0; i < 50; i++) {
                viewer.onWheel({ deltaY: -100, preventDefault: vi.fn(), stopPropagation: vi.fn() });
            }
            expect(viewer.fov).toBeGreaterThanOrEqual(viewer.minFov - 0.001);

            for (let i = 0; i < 100; i++) {
                viewer.onWheel({ deltaY: 100, preventDefault: vi.fn(), stopPropagation: vi.fn() });
            }
            expect(viewer.fov).toBeLessThanOrEqual(viewer.maxFov + 0.001);
            expect(viewer.maxFov).toBeCloseTo(140 * Math.PI / 180);

            viewer.yaw = 1.5;
            viewer.pitch = 0.8;
            viewer.resetView();
            expect([viewer.yaw, viewer.pitch]).toEqual([0, 0]);
            expect(viewer.fov).toBeCloseTo(80 * Math.PI / 180);

            viewer.disable();
            expect(container.classList.contains('is-360')).toBe(false);

            viewer.gl = { bindTexture: vi.fn(), useProgram: vi.fn(), viewport: vi.fn() };
            video.dataset.spherical = 'true';
            syncVideo360Mode(video);
            expect(viewer.enabled).toBe(true);
            video.dataset.spherical = 'false';
            syncVideo360Mode(video);
            expect(viewer.enabled).toBe(false);

            toggle360View('video-test');
            expect(viewer.enabled).toBe(true);
            toggle360View('video-test');
            expect(viewer.enabled).toBe(false);
        });
    });
});
