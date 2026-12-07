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

import { state } from './state.js';
import { formatLapTime, parseLapTime } from '../utils.js';
import { getMinSpeedInRange } from './telemetry.js';
import { selectTurnAndSwitchToMap } from './lap_selection.js';
import {
  getRedThreshold,
  getTurnDiffColor,
  computeGroupBTurnDiffs,
  generateMinimapSvg
} from '../stats_plots.js';
import { getGroupColor } from './palette.js';

export {
  getRedThreshold,
  getTurnDiffColor,
  computeGroupBTurnDiffs,
  renderTurnGapsPlot,
  isSafeProgressionUrl,
  renderProgressionPlot,
  resizeProgressionPlots
};

let currentHighlightTurnName = null;

function attachTurnClickHandlers(gd) {
  if (!gd || gd._turnClickBound) return;
  gd._turnClickBound = true;

  if (typeof gd.addEventListener === 'function') {
    gd.addEventListener('click', e => {
      const turns = state.trackData && state.trackData.turns ? state.trackData.turns : [];
      if (turns.length === 0) return;

      const target = e.target;
      let foundIdx = -1;

      // 1. Direct SVG target check on ticks/labels
      if (target && typeof target.closest === 'function') {
        const tickEl = target.closest('.xtick, .xtick text, .xtick tspan, .xaxislayer-above text, .xaxislayer-above g');
        if (tickEl) {
          const firstTspan = typeof tickEl.querySelector === 'function' ? tickEl.querySelector('tspan') : null;
          const text = ((firstTspan ? firstTspan.textContent : tickEl.textContent) || '').trim();
          let bestLen = -1;
          for (let i = 0; i < turns.length; i++) {
            const name = turns[i].name || `Turn ${i + 1}`;
            if (text === name) {
              foundIdx = i;
              break;
            }
            if ((text.startsWith(name) || text.includes(name)) && name.length > bestLen) {
              foundIdx = i;
              bestLen = name.length;
            }
          }

          if (foundIdx === -1) {
            const xtick = target.closest('.xtick');
            if (xtick && xtick.parentElement) {
              const allTicks = Array.from(xtick.parentElement.querySelectorAll('.xtick'));
              const tickIdx = allTicks.indexOf(xtick);
              if (tickIdx >= 0 && tickIdx < turns.length) {
                foundIdx = tickIdx;
              }
            }
          }
        }
      }

      // 2. Coordinate-based fallback for click anywhere in the x-axis label zone
      if (foundIdx === -1 && typeof gd.getBoundingClientRect === 'function') {
        const rect = gd.getBoundingClientRect();
        const clickX = e.clientX - rect.left;
        const clickY = e.clientY - rect.top;

        const fullLayout = gd._fullLayout;
        if (fullLayout && fullLayout.xaxis && fullLayout.yaxis) {
          const xOffset = fullLayout.xaxis._offset !== undefined ? fullLayout.xaxis._offset : 60;
          const xLength = fullLayout.xaxis._length !== undefined ? fullLayout.xaxis._length : (rect.width - 100);
          const yBottom = (fullLayout.yaxis._offset !== undefined ? fullLayout.yaxis._offset : 38) +
                          (fullLayout.yaxis._length !== undefined ? fullLayout.yaxis._length : (rect.height - 130));

          if (clickY >= yBottom - 5 && clickX >= xOffset && clickX <= xOffset + xLength) {
            const idx = Math.floor(((clickX - xOffset) / xLength) * turns.length);
            if (idx >= 0 && idx < turns.length) {
              foundIdx = idx;
            }
          }
        }
      }

      if (foundIdx !== -1) {
        selectTurnAndSwitchToMap(foundIdx);
      }
    });
  }
}

/**
 * Main entry point to refresh all stats plots based on current selection and visibility.
 */
export function renderStatsPlots() {
  const selectedLaps = [];

  const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];

  activeGroups.forEach(group => {
    const isVis = state.isGroupVisible ? state.isGroupVisible(group, 'stats') : true;
    if (isVis) {
      const statsSelections = state.getGroupSelections ? state.getGroupSelections('stats') : state.groupSelections;
      const sel = (statsSelections && statsSelections[group]) || [];
      sel.forEach(lapId => {
        const lap = state.lapDataLookup ? state.lapDataLookup[lapId] : null;
        if (lap) {
          const sessionId = lap.session_id || lapId.slice(0, lapId.lastIndexOf('-'));
          const session = (state.allSessionsData || []).find(s => String(s.session_id) === String(sessionId));
          selectedLaps.push({
            ...lap,
            group: group,
            session_name: session ? session.session_name : (lap.session_name || ''),
            lapId: lapId
          });
        }
      });
    }
  });

  const container = document.getElementById('stats-plots-container');
  const noData = document.getElementById('stats-no-data');
  const loading = document.getElementById('stats-loading');
  const idealDisplay = document.getElementById('ideal-time-display');

  if (state.isLoadingTelemetry) {
    if (container) container.style.display = 'none';
    if (noData) noData.style.display = 'none';
    if (loading) loading.style.display = 'flex';
    if (idealDisplay) idealDisplay.style.display = 'none';
    return;
  }

  if (loading) loading.style.display = 'none';

  if (selectedLaps.length === 0) {
    if (container) container.style.display = 'none';
    if (noData) noData.style.display = 'block';
    if (idealDisplay) idealDisplay.style.display = 'none';
    return;
  }

  if (container) container.style.display = 'flex';
  if (noData) noData.style.display = 'none';

  const groupALaps = selectedLaps.filter(l => l.group === 'A' && l.is_valid !== false);
  currentHighlightTurnName = null;
  if (state.trackData && state.trackData.turns && groupALaps.length > 0) {
    let maxDiff = -1;
    state.trackData.turns.forEach((turn, turnIdx) => {
      const times = groupALaps
        .map(lap => (lap.turn_times && lap.turn_times[turnIdx]) || 0)
        .filter(t => t > 0.5);
      if (times.length > 0) {
        const bestTime = Math.min(...times);
        const avgTime = times.reduce((a, b) => a + b, 0) / times.length;
        const diff = avgTime - bestTime;
        if (diff > maxDiff) {
          maxDiff = diff;
          currentHighlightTurnName = turn.name || `Turn ${turnIdx + 1}`;
        }
      }
    });
  }

  renderSummaryStats(selectedLaps);
  renderLapTimesPlot(selectedLaps);
  renderStatsMinimap(selectedLaps);
  renderTurnGapsPlot(selectedLaps);
  renderApexSpeedsPlot(selectedLaps);

  // Ensure Plotly resizes after DOM reflow
  setTimeout(() => {
    const ids = ['stats-plot-lap-times', 'stats-plot-turn-gaps', 'stats-plot-apex-speeds'];
    ids.forEach(id => {
      const gd = document.getElementById(id);
      if (gd && gd.offsetParent !== null) Plotly.Plots.resize(gd);
    });
  }, 0);
}

/**
 * Returns the union of laps across all visible groups; a lap present in
 * several groups is counted once.
 */
function uniqueLaps(laps) {
  const seen = new Set();
  const result = [];
  laps.forEach(l => {
    const key = l.lapId !== undefined ? l.lapId : (l.session_id !== undefined ? `${l.session_id}-${l.lap_num}` : null);
    if (key !== null) {
      if (seen.has(key)) return;
      seen.add(key);
    }
    result.push(l);
  });
  return result;
}

/**
 * Computes per-turn mean-min diffs over the union of all visible groups' laps.
 */
function computeVisibleTurnDiffs(laps, numTurns) {
  const union = uniqueLaps(laps).map(l => ({ ...l, group: 'B' }));
  return computeGroupBTurnDiffs(union, numTurns);
}

/**
 * Calculates and renders summary statistics (Best Lap, Theoretical Best).
 */
function renderSummaryStats(laps) {
  const summaryContainer = document.getElementById('stats-summary-values');
  if (!summaryContainer) return;

  const validLaps = uniqueLaps(laps).filter(l => l.is_valid !== false);

  // Best Lap
  const lapTimes = validLaps.map(l => parseLapTime(l.lap_time)).filter(t => t > 0);
  const bestLapTime = lapTimes.length > 0 ? Math.min(...lapTimes) : null;

  // Theoretical Best (sum of best turns)
  let theoreticalBest = null;
  if (state.trackData && state.trackData.turns) {
    const numTurns = state.trackData.turns.length;
    const bestTurns = new Array(numTurns).fill(Infinity);
    validLaps.forEach(lap => {
      if (!lap.turn_times) return;
      lap.turn_times.forEach((t, i) => {
        if (t > 0.5 && t < bestTurns[i]) bestTurns[i] = t;
      });
    });
    const sum = bestTurns.reduce((a, b) => a + b, 0);
    if (sum !== Infinity) theoreticalBest = sum;
  }

  summaryContainer.innerHTML = `
    <div class="stat-item">
      <div style="font-size: 0.75rem; color: var(--text-secondary); text-transform: uppercase; font-weight: 700; letter-spacing: 0.05em; margin-bottom: 0.4rem;">Best Lap</div>
      <div style="font-size: 1.8rem; font-weight: 800; font-variant-numeric: tabular-nums;">${bestLapTime ? formatLapTime(bestLapTime) : '—'}</div>
    </div>
    <div class="stat-item">
      <div style="font-size: 0.75rem; color: var(--text-secondary); text-transform: uppercase; font-weight: 700; letter-spacing: 0.05em; margin-bottom: 0.4rem;">Theoretical Best</div>
      <div style="font-size: 1.8rem; font-weight: 800; font-variant-numeric: tabular-nums; color: var(--accent);">${theoreticalBest ? formatLapTime(theoreticalBest) : '—'}</div>
    </div>
  `;
}

/**
 * Renders a horizontal violin plot showing the distribution of lap times per session.
 */
function renderLapTimesPlot(laps) {
  const gd = document.getElementById('stats-plot-lap-times');
  if (!gd) return;

  state.statsPlotIndices = state.statsPlotIndices || {};
  state.statsPlotIndices.lapTimes = {};

  const data = [];
  let curveIdx = 0;
  const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
  const groupsInLaps = Array.from(new Set(laps.map(l => l.group))).filter(Boolean);
  const orderedGroups = activeGroups.filter(g => groupsInLaps.includes(g));
  const groupsToRender = orderedGroups.length > 0 ? orderedGroups : (groupsInLaps.length > 0 ? groupsInLaps.sort() : ['A', 'B']);

  groupsToRender.forEach(group => {
    const groupLaps = laps.filter(l => l.group === group && l.is_valid !== false);
    if (groupLaps.length === 0) return;

    const times = [];
    const labels = [];
    const validGroupLaps = [];
    groupLaps.forEach(l => {
      const raw = l.lap_time !== undefined ? l.lap_time : l.time;
      const t = parseLapTime(raw);
      if (t !== null && !isNaN(t) && t > 0) {
        times.push(t);
        labels.push(`Lap ${l.lap_num} (${l.session_name || 'Session'})<br>Time: ${formatLapTime(t)}`);
        validGroupLaps.push(l);
      }
    });

    if (times.length === 0) return;

    const color = getGroupColor(group);

    validGroupLaps.forEach((lap, pointIdx) => {
      const lapId = lap.lapId;
      if (!state.statsPlotIndices.lapTimes[lapId]) {
        state.statsPlotIndices.lapTimes[lapId] = [];
      }
      state.statsPlotIndices.lapTimes[lapId].push({ curveNumber: curveIdx, pointNumber: pointIdx });
    });

    data.push({
      type: 'violin',
      x: new Array(times.length).fill(group),
      y: times,
      name: `Group ${group}`,
      box: { visible: false },
      line: { color: color },
      fillcolor: color + '44',
      meanline: { visible: true },
      points: 'all',
      jitter: 0.4,
      pointpos: 0,
      text: labels,
      hoverinfo: 'y+text',
      orientation: 'v',
      spanmode: 'hard',
      showlegend: false
    });
    curveIdx++;
  });

  const layout = {
    autosize: true,
    dragmode: false,
    paper_bgcolor: 'rgba(0,0,0,0)',
    plot_bgcolor: 'rgba(0,0,0,0)',
    font: { color: '#e2e8f0', family: 'Inter, sans-serif' },
    margin: { l: 60, r: 20, t: 10, b: 40 },
    xaxis: {
      title: '',
      gridcolor: 'rgba(255,255,255,0.1)',
      showticklabels: true,
      categoryorder: 'array',
      categoryarray: activeGroups,
      fixedrange: true
    },
    yaxis: {
      title: 'Lap Time (s)',
      gridcolor: 'rgba(255,255,255,0.1)',
      zerolinecolor: 'rgba(255,255,255,0.1)',
      tickformat: '.3f',
      fixedrange: true
    },
    showlegend: false,
    violingap: 0.3,
    violingroupgap: 0,
    hovermode: 'closest'
  };

  Plotly.react(gd, data, layout, { responsive: true, displayModeBar: false });
}

/**
 * Renders a vertical violin plot for each turn, showing the gap from the fastest turn time.
 */
function renderTurnGapsPlot(laps) {
  const gd = document.getElementById('stats-plot-turn-gaps');
  if (!gd || !state.trackData || !state.trackData.turns) return;

  state.statsPlotIndices = state.statsPlotIndices || {};
  state.statsPlotIndices.turnGaps = {};

  const turns = state.trackData.turns;
  const turnNames = turns.map((t, i) => t.name || `Turn ${i + 1}`);

  const turnFastestTimes = new Array(turns.length).fill(Infinity);
  laps.forEach(lap => {
    if (lap.is_valid === false || !lap.turn_times) return;
    lap.turn_times.forEach((t, i) => {
      if (t > 0.5 && t < turnFastestTimes[i]) {
        turnFastestTimes[i] = t;
      }
    });
  });

  const groupBDiffs = computeVisibleTurnDiffs(laps, turns.length);
  const redThreshold = getRedThreshold(Math.max(...groupBDiffs, 0));

  const MAX_GAP = 2.0;
  const OUTLIER_Y = 2.06;

  const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
  const groupsInLaps = Array.from(new Set(laps.map(l => l.group))).filter(Boolean);
  const orderedGroups = activeGroups.filter(g => groupsInLaps.includes(g));
  const groupsList = orderedGroups.length > 0 ? orderedGroups : (groupsInLaps.length > 0 ? groupsInLaps.sort() : ['A', 'B']);

  const turnLabels = new Array(turns.length);
  turns.forEach((_, turnIdx) => {
    const fastest = turnFastestTimes[turnIdx];
    const name = turnNames[turnIdx];
    const groupBColor = getTurnDiffColor(groupBDiffs[turnIdx], redThreshold);
    if (fastest === Infinity) {
      turnLabels[turnIdx] = `<span style="color: ${groupBColor}">${name}</span>`;
      return;
    }

    const groupStrings = groupsList.map(g => {
      const gLaps = laps.filter(l => l.group === g && l.is_valid !== false);
      const gaps = gLaps
        .map(l => (l.turn_times && l.turn_times[turnIdx] > 0.5) ? l.turn_times[turnIdx] - fastest : null)
        .filter(val => val !== null && val >= 0 && val <= MAX_GAP);
      const avgGap = gaps.length > 0 ? (gaps.reduce((a, b) => a + b, 0) / gaps.length) : null;
      return avgGap !== null ? `<span style="color: ${getGroupColor(g)}">${avgGap.toFixed(2)} s</span>` : '— s';
    });

    const isHighlighted = (currentHighlightTurnName && (name === currentHighlightTurnName || name.split(' & ')[0].trim() === currentHighlightTurnName.split(' & ')[0].trim()));
    const nameStr = isHighlighted
      ? `<b><span style="color: ${groupBColor}">${name}</span></b>`
      : `<span style="color: ${groupBColor}; font-weight: 600;">${name}</span>`;

    turnLabels[turnIdx] = [nameStr, ...groupStrings].join('<br>');
  });

  const data = [];
  let curveIdx = 0;
  let maxObservedGap = 0;
  let hasOutliers = false;

  groupsList.forEach(group => {
    const groupLaps = laps.filter(l => l.group === group && l.is_valid !== false);
    if (groupLaps.length === 0) return;

    const inRangeX = [];
    const inRangeY = [];
    const inRangeText = [];

    const outlierX = [];
    const outlierY = [];
    const outlierText = [];

    const color = getGroupColor(group);

    turns.forEach((_, turnIdx) => {
      const fastest = turnFastestTimes[turnIdx];
      if (fastest === Infinity) return;

      groupLaps.forEach(lap => {
        const turnTime = (lap.turn_times && lap.turn_times[turnIdx]);
        if (turnTime > 0.5) {
          const gap = turnTime - fastest;
          const hoverLabel = `Lap ${lap.lap_num} (${lap.session_name})<br>Time: ${turnTime.toFixed(3)}s (+${gap.toFixed(3)}s)`;
          const lapId = lap.lapId;
          if (!state.statsPlotIndices.turnGaps[lapId]) {
            state.statsPlotIndices.turnGaps[lapId] = [];
          }

          if (gap <= MAX_GAP) {
            const ptIdx = inRangeX.length;
            inRangeX.push(turnNames[turnIdx]);
            inRangeY.push(gap);
            inRangeText.push(hoverLabel);
            state.statsPlotIndices.turnGaps[lapId].push({ curveNumber: curveIdx, pointNumber: ptIdx });
            if (gap > maxObservedGap) {
              maxObservedGap = gap;
            }
          } else {
            hasOutliers = true;
            const ptIdx = outlierX.length;
            outlierX.push(turnNames[turnIdx]);
            outlierY.push(OUTLIER_Y);
            outlierText.push(hoverLabel + ' (Outlier)');
            state.statsPlotIndices.turnGaps[lapId].push({ curveNumber: curveIdx + 1, pointNumber: ptIdx });
          }
        }
      });
    });

    if (inRangeX.length === 0 && outlierX.length === 0) return;

    if (inRangeX.length > 0) {
      data.push({
        type: 'violin',
        x: inRangeX,
        y: inRangeY,
        name: `Group ${group}`,
        box: { visible: false },
        line: { color: color },
        fillcolor: color + '44',
        meanline: { visible: true },
        points: 'all',
        jitter: 0.3,
        text: inRangeText,
        hoverinfo: 'y+text',
        spanmode: 'hard',
        showlegend: false
      });
      curveIdx++;
    }

    if (outlierX.length > 0) {
      data.push({
        type: 'scatter',
        mode: 'markers',
        x: outlierX,
        y: outlierY,
        name: `Group ${group} Outliers`,
        marker: { color: color, size: 6, symbol: 'circle' },
        text: outlierText,
        hoverinfo: 'text',
        showlegend: false
      });
      curveIdx++;
    }
  });

  let yMin = -0.05;
  let yRangeTop = 2.12;
  let tickvals = [0, 0.5, 1.0, 1.5, 2.0];

  if (!hasOutliers && maxObservedGap > 0) {
    let step;
    if (maxObservedGap <= 0.15) step = 0.05;
    else if (maxObservedGap <= 0.4) step = 0.1;
    else if (maxObservedGap <= 1.0) step = 0.2;
    else step = 0.5;

    const yMax = Math.min(2.0, Math.ceil(maxObservedGap / step) * step);
    yMin = -0.03 * yMax;
    yRangeTop = yMax + (step * 0.25);

    tickvals = [];
    for (let v = 0; v <= yMax + 0.0001; v += step) {
      tickvals.push(parseFloat(v.toFixed(3)));
    }
  }

  const ticktext = tickvals.map((v, i) => (i === tickvals.length - 1 ? `${v.toFixed(3)}s` : v.toFixed(3)));

  const layout = {
    autosize: true,
    dragmode: false,
    title: {
      text: '<b>Turn Performance Gaps</b>',
      font: { color: '#cbd5e1', size: 19, family: 'Inter, sans-serif' },
      x: 0.02,
      xref: 'paper',
      y: 0.98,
      yref: 'paper',
      xanchor: 'left',
      yanchor: 'top'
    },
    paper_bgcolor: 'rgba(0,0,0,0)',
    plot_bgcolor: 'rgba(0,0,0,0)',
    font: { color: '#e2e8f0', family: 'Inter, sans-serif' },
    margin: { l: 60, r: 40, t: 38, b: Math.max(95, 45 + (groupsList.length * 18)) },
    yaxis: {
      title: 'Gap from Fastest (s)',
      range: [yMin, yRangeTop],
      autorange: false,
      gridcolor: 'rgba(255,255,255,0.1)',
      zerolinecolor: 'rgba(255,255,255,0.2)',
      tickvals: tickvals,
      ticktext: ticktext,
      tickformat: '.3f',
      fixedrange: true
    },
    xaxis: {
      title: '',
      gridcolor: 'rgba(255,255,255,0.1)',
      tickangle: 0,
      tickmode: 'array',
      tickvals: turnNames,
      ticktext: turnLabels,
      fixedrange: true
    },
    showlegend: false,
    legend: { orientation: 'h', y: -0.15, x: 0.5, xanchor: 'center', yanchor: 'top' },
    violinmode: 'group',
    hovermode: 'closest'
  };

  Plotly.react(gd, data, layout, { responsive: true, displayModeBar: false });
  attachTurnClickHandlers(gd);
}

/**
 * Renders a vertical violin plot showing minimum corner speeds for each selected lap.
 */
function renderApexSpeedsPlot(laps) {
  const gd = document.getElementById('stats-plot-apex-speeds');
  if (!gd || !state.trackData || !state.trackData.turns) return;

  state.statsPlotIndices = state.statsPlotIndices || {};
  state.statsPlotIndices.apexSpeeds = {};

  const turns = state.trackData.turns;
  const turnNames = turns.map((t, i) => t.name || `Turn ${i + 1}`);

  const activeGroups = state.getActiveGroups ? state.getActiveGroups() : ['A', 'B'];
  const groupsInLaps = Array.from(new Set(laps.map(l => l.group))).filter(Boolean);
  const orderedGroups = activeGroups.filter(g => groupsInLaps.includes(g));
  const groupsList = orderedGroups.length > 0 ? orderedGroups : (groupsInLaps.length > 0 ? groupsInLaps.sort() : ['A', 'B']);

  const data = [];
  let curveIdx = 0;
  groupsList.forEach(group => {
    const groupLaps = laps.filter(l => l.group === group && l.is_valid !== false);
    if (groupLaps.length === 0) return;

    const xData = [];
    const yData = [];
    const textData = [];
    const color = getGroupColor(group);

    let ptIdx = 0;
    turns.forEach((turn, turnIdx) => {
      const turnStart = turn.start !== undefined ? turn.start : 0;
      const turnEnd = turn.end !== undefined ? turn.end : turnStart;

      groupLaps.forEach(lap => {
        let minSpeed = null;
        if (lap.turn_min_speeds && lap.turn_min_speeds[turnIdx] !== undefined) {
          minSpeed = lap.turn_min_speeds[turnIdx];
        } else if (lap.points && lap.points.length > 0) {
          const fallbackApex = (turn.apex && turn.apex.length > 0) ? turn.apex[0] : null;
          minSpeed = getMinSpeedInRange(lap, turnStart, turnEnd, fallbackApex);
        }

        if (minSpeed !== null && minSpeed > 0) {
          xData.push(turnNames[turnIdx]);
          yData.push(minSpeed);
          textData.push(`Lap ${lap.lap_num} (${lap.session_name})<br>Min Speed: ${minSpeed.toFixed(1)} km/h`);

          const lapId = lap.lapId;
          if (!state.statsPlotIndices.apexSpeeds[lapId]) {
            state.statsPlotIndices.apexSpeeds[lapId] = [];
          }
          state.statsPlotIndices.apexSpeeds[lapId].push({ curveNumber: curveIdx, pointNumber: ptIdx });
          ptIdx++;
        }
      });
    });

    if (xData.length === 0) return;

    data.push({
      type: 'violin',
      x: xData,
      y: yData,
      name: `Group ${group}`,
      box: { visible: false },
      line: { color: color },
      fillcolor: color + '44',
      meanline: { visible: true },
      points: 'all',
      jitter: 0.3,
      text: textData,
      hoverinfo: 'y+text',
      spanmode: 'hard',
      showlegend: false
    });
    curveIdx++;
  });

  const layout = {
    autosize: true,
    dragmode: false,
    title: {
      text: '<b>Minimum Corner Speeds</b>',
      font: { color: '#cbd5e1', size: 19, family: 'Inter, sans-serif' },
      x: 0.02,
      xref: 'paper',
      y: 0.98,
      yref: 'paper',
      xanchor: 'left',
      yanchor: 'top'
    },
    paper_bgcolor: 'rgba(0,0,0,0)',
    plot_bgcolor: 'rgba(0,0,0,0)',
    font: { color: '#e2e8f0', family: 'Inter, sans-serif' },
    margin: { l: 60, r: 20, t: 38, b: 40 },
    yaxis: {
      title: 'Min Speed (km/h)',
      gridcolor: 'rgba(255,255,255,0.1)',
      zerolinecolor: 'rgba(255,255,255,0.1)',
      fixedrange: true
    },
    xaxis: { title: '', gridcolor: 'rgba(255,255,255,0.1)', fixedrange: true },
    showlegend: false,
    violinmode: 'group',
    hovermode: 'closest'
  };

  Plotly.react(gd, data, layout, { responsive: true, displayModeBar: false });
  attachTurnClickHandlers(gd);
}

/**
 * Renders the track minimap using the shared generateMinimapSvg generator.
 */
export function renderStatsMinimap(laps) {
  const container = document.getElementById('stats-minimap-container');
  if (!container) return;

  if (!state.trackData || !state.trackData.center_line || state.trackData.center_line.length < 2 || !state.trackData.turns) {
    container.innerHTML = `
      <div style="padding: 2rem; text-align: center; opacity: 0.5; height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center;">
        <p style="font-size: 0.85rem; color: var(--text-secondary);">No track geometry available</p>
      </div>`;
    return;
  }

  const numTurns = state.trackData.turns.length;
  const groupBDiffs = computeVisibleTurnDiffs(laps, numTurns);

  container.innerHTML = generateMinimapSvg(state.trackData, {
    turn_diffs: groupBDiffs
  });
}

function escHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  }[ch]));
}

function isSafeProgressionUrl(url) {
  return typeof url === 'string' && /^(?:\/(?!\/)|https?:\/\/)/.test(url);
}

function formatAxisLapTime(seconds, step) {
  if (!Number.isFinite(seconds)) return '';
  if (seconds >= 60) {
    if (step < 1) {
      const totalTenths = Math.round(seconds * 10);
      const mins = Math.floor(totalTenths / 600);
      const remTenths = totalTenths % 600;
      return `${mins}:${(remTenths / 10).toFixed(1).padStart(4, '0')}`;
    }
    const totalSec = Math.round(seconds);
    const mins = Math.floor(totalSec / 60);
    const secs = totalSec % 60;
    return `${mins}:${String(secs).padStart(2, '0')}`;
  }
  return step < 1 ? `${seconds.toFixed(1)}s` : `${Math.round(seconds)}s`;
}

function defaultNavigate(url, openInNewTab) {
  if (!isSafeProgressionUrl(url) || typeof window === 'undefined') return;
  if (openInNewTab && typeof window.open === 'function') {
    window.open(url, '_blank', 'noopener');
  } else if (window.location && typeof window.location.assign === 'function') {
    window.location.assign(url);
  }
}

function isCurrentDateInfo(dateInfo, currentDate) {
  if (!dateInfo) return false;
  return Boolean(dateInfo.is_current || (currentDate && dateInfo.date === currentDate));
}

function attachProgressionClickHandlers(gd, dates, currentDate, navigateFn) {
  if (!gd) return;
  gd._progressionDates = dates;
  gd._progressionCurrentDate = currentDate;
  gd._progressionNavigate = navigateFn;

  const tryNavigate = (dateInfo, openInNewTab) => {
    if (!dateInfo || isCurrentDateInfo(dateInfo, gd._progressionCurrentDate)) return;
    if (!isSafeProgressionUrl(dateInfo.url)) return;
    gd._progressionNavigate(dateInfo.url, openInNewTab);
  };

  if (typeof gd.addEventListener === 'function' && !gd._progressionClickBound) {
    gd._progressionClickBound = true;
    gd.addEventListener('click', e => {
      const dateList = gd._progressionDates || [];
      if (dateList.length === 0) return;

      const target = e.target;
      let foundIdx = -1;

      if (target && typeof target.closest === 'function') {
        const tickEl = target.closest('.xtick, .xtick text, .xtick tspan, .xaxislayer-above text, .xaxislayer-above g');
        if (tickEl) {
          const firstTspan = typeof tickEl.querySelector === 'function' ? tickEl.querySelector('tspan') : null;
          const text = ((firstTspan ? firstTspan.textContent : tickEl.textContent) || '').trim();
          for (let i = 0; i < dateList.length; i++) {
            const dStr = String(dateList[i].date || '');
            if (text === dStr || (dStr && text.includes(dStr))) {
              foundIdx = i;
              break;
            }
          }
          if (foundIdx === -1) {
            const xtick = target.closest('.xtick');
            if (xtick && xtick.parentElement) {
              const allTicks = Array.from(xtick.parentElement.querySelectorAll('.xtick'));
              const tickIdx = allTicks.indexOf(xtick);
              if (tickIdx >= 0 && tickIdx < dateList.length) {
                foundIdx = tickIdx;
              }
            }
          }
        }
      }

      if (foundIdx === -1 && typeof gd.getBoundingClientRect === 'function') {
        const rect = gd.getBoundingClientRect();
        const clickX = e.clientX - rect.left;
        const clickY = e.clientY - rect.top;

        const fullLayout = gd._fullLayout;
        if (fullLayout && fullLayout.xaxis && fullLayout.yaxis) {
          const xOffset = fullLayout.xaxis._offset !== undefined ? fullLayout.xaxis._offset : 65;
          const xLength = fullLayout.xaxis._length !== undefined ? fullLayout.xaxis._length : (rect.width - 95);
          const yBottom = (fullLayout.yaxis._offset !== undefined ? fullLayout.yaxis._offset : 20) +
                          (fullLayout.yaxis._length !== undefined ? fullLayout.yaxis._length : (rect.height - 90));

          if (clickY >= yBottom - 5 && clickX >= xOffset && clickX <= xOffset + xLength) {
            const idx = Math.floor(((clickX - xOffset) / xLength) * dateList.length);
            if (idx >= 0 && idx < dateList.length) {
              foundIdx = idx;
            }
          }
        }
      }

      if (foundIdx !== -1) {
        tryNavigate(dateList[foundIdx], Boolean(e.ctrlKey || e.metaKey));
      }
    });
  }

  if (typeof gd.on === 'function' && !gd._progressionPlotlyClickBound) {
    gd._progressionPlotlyClickBound = true;
    gd.on('plotly_click', eventData => {
      const dateList = gd._progressionDates || [];
      const pt = eventData && eventData.points && eventData.points[0];
      if (!pt) return;
      const dateInfo = dateList.find(d => d.date === pt.x);
      if (!dateInfo) return;
      const ev = eventData.event || {};
      tryNavigate(dateInfo, Boolean(ev.ctrlKey || ev.metaKey));
    });
  }
}

/**
 * Renders an interactive Plotly violin + trend progression plot across meeting dates.
 */
function renderProgressionPlot(gd, plot, currentDate = '', onNavigate = null) {
  if (!gd || !plot || !Array.isArray(plot.dates) || plot.dates.length === 0) return;

  const dates = plot.dates;
  const allDates = dates.map(d => d.date);
  const navigateFn = typeof onNavigate === 'function' ? onNavigate : defaultNavigate;

  let ymin = Number(plot.ymin);
  let ymax = Number(plot.ymax);
  if (!Number.isFinite(ymin) || !Number.isFinite(ymax) || ymax <= ymin) {
    const allTimes = [];
    dates.forEach(d => {
      (d.laps || []).forEach(l => {
        if (Number.isFinite(l.t) && l.t > 0) allTimes.push(l.t);
      });
    });
    const minT = allTimes.length > 0 ? Math.min(...allTimes) : 0;
    ymin = Math.max(0, minT - 1);
    ymax = ymin + 15;
  }

  let hasOutliers = false;
  let maxObservedInRange = ymin;

  const perDateBuckets = dates.map(dateInfo => {
    const validInRange = [];
    const validOutliers = [];
    const deletedLaps = [];

    (dateInfo.laps || []).forEach(lap => {
      if (!Number.isFinite(lap.t) || lap.t <= 0) return;
      if (lap.deleted) {
        deletedLaps.push(lap);
      } else if (lap.t > ymax) {
        hasOutliers = true;
        validOutliers.push(lap);
      } else if (lap.t >= ymin) {
        validInRange.push(lap);
        if (lap.t > maxObservedInRange) {
          maxObservedInRange = lap.t;
        }
      }
    });

    return { dateInfo, validInRange, validOutliers, deletedLaps };
  });

  let overflowY;
  let yRangeTop;
  if (hasOutliers) {
    overflowY = ymax + (ymax - ymin) * 0.03;
    yRangeTop = overflowY + (ymax - ymin) * 0.04;
  } else if (maxObservedInRange > ymin) {
    yRangeTop = Math.min(ymax, maxObservedInRange + Math.max(0.5, (maxObservedInRange - ymin) * 0.15));
    overflowY = yRangeTop;
  } else {
    yRangeTop = ymax;
    overflowY = ymax;
  }

  const topTickLimit = hasOutliers ? ymax : yRangeTop;
  const span = Math.max(0.5, topTickLimit - ymin);
  let step;
  if (span <= 3) step = 0.5;
  else if (span <= 8) step = 1;
  else if (span <= 18) step = 2;
  else if (span <= 45) step = 5;
  else step = 10;

  const firstTick = Math.ceil(ymin / step) * step;
  const tickvals = [];
  for (let v = firstTick; v <= topTickLimit + 1e-6; v += step) {
    tickvals.push(parseFloat(v.toFixed(3)));
  }
  if (tickvals.length === 0) {
    tickvals.push(parseFloat(ymin.toFixed(3)), parseFloat(topTickLimit.toFixed(3)));
  }
  const ticktext = tickvals.map(v => formatAxisLapTime(v, step));

  const data = [];
  const outlierX = [];
  const outlierY = [];
  const outlierColors = [];
  const outlierText = [];

  const delX = [];
  const delY = [];
  const delText = [];

  const formatLapHover = (dateInfo, lap, suffix = '') => {
    const session = lap.session ? ` — ${escHtml(lap.session)}` : '';
    const driver = lap.driver ? ` (${escHtml(lap.driver)})` : '';
    const sfx = suffix ? ` ${suffix}` : '';
    return `${escHtml(dateInfo.date)}${session}<br>Lap ${lap.lap}: ${formatLapTime(lap.t)}${driver}${sfx}`;
  };

  perDateBuckets.forEach(({ dateInfo, validInRange, validOutliers, deletedLaps }) => {
    const isCurrent = isCurrentDateInfo(dateInfo, currentDate);
    const color = isCurrent ? '#fb923c' : '#38bdf8';

    if (validInRange.length > 0) {
      data.push({
        type: 'violin',
        x: new Array(validInRange.length).fill(dateInfo.date),
        y: validInRange.map(l => l.t),
        name: dateInfo.date,
        box: { visible: false },
        line: { color: color },
        fillcolor: color + '44',
        meanline: { visible: true, color: '#ffffff' },
        points: 'all',
        jitter: 0.35,
        pointpos: 0,
        spanmode: 'hard',
        scalemode: 'width',
        orientation: 'v',
        text: validInRange.map(l => formatLapHover(dateInfo, l)),
        hoverinfo: 'text',
        showlegend: false
      });
    }

    validOutliers.forEach(lap => {
      outlierX.push(dateInfo.date);
      outlierY.push(overflowY);
      outlierColors.push(color);
      outlierText.push(formatLapHover(dateInfo, lap, '(Outlier)'));
    });

    deletedLaps.forEach(lap => {
      delX.push(dateInfo.date);
      delY.push(Math.min(lap.t, overflowY));
      delText.push(formatLapHover(dateInfo, lap, '(Deleted)'));
    });
  });

  const bestX = [];
  const bestY = [];
  const bestText = [];
  let prevBest = null;

  dates.forEach(dateInfo => {
    if (!(Number.isFinite(dateInfo.best_lap) && dateInfo.best_lap > 0)) return;
    const isCurrent = isCurrentDateInfo(dateInfo, currentDate);
    let deltaStr = '';
    if (prevBest !== null) {
      const diff = dateInfo.best_lap - prevBest;
      const sign = diff > 0 ? '+' : '';
      deltaStr = `<br>vs prev: ${sign}${diff.toFixed(3)}s`;
    }
    prevBest = dateInfo.best_lap;

    const paceStr = Number.isFinite(dateInfo.pace) && dateInfo.pace > 0
      ? `<br>Pace: ${formatLapTime(dateInfo.pace)}`
      : '';
    const countStr = Number.isFinite(dateInfo.lap_count)
      ? `<br>Valid laps: ${dateInfo.lap_count}`
      : '';
    const hint = isCurrent
      ? '<br>(Current)'
      : (isSafeProgressionUrl(dateInfo.url) ? '<br>Click to open session' : '');

    bestX.push(dateInfo.date);
    bestY.push(Math.min(dateInfo.best_lap, overflowY));
    bestText.push(
      `<b>${escHtml(dateInfo.date)}</b><br>Best Lap: ${formatLapTime(dateInfo.best_lap)}${paceStr}${countStr}${deltaStr}${hint}`
    );
  });

  if (bestX.length > 0) {
    data.push({
      type: 'scatter',
      mode: 'lines+markers',
      x: bestX,
      y: bestY,
      name: 'Best Lap',
      line: { color: '#4ade80', width: 2, dash: 'dot' },
      marker: { color: '#4ade80', size: 7, symbol: 'diamond' },
      text: bestText,
      hoverinfo: 'text',
      showlegend: false
    });
  }

  if (outlierX.length > 0) {
    data.push({
      type: 'scatter',
      mode: 'markers',
      x: outlierX,
      y: outlierY,
      name: 'Outliers',
      marker: { color: outlierColors, size: 6, symbol: 'triangle-up', opacity: 0.85 },
      text: outlierText,
      hoverinfo: 'text',
      showlegend: false
    });
  }

  if (delX.length > 0) {
    data.push({
      type: 'scatter',
      mode: 'markers',
      x: delX,
      y: delY,
      name: 'Deleted Laps',
      marker: { color: '#94a3b8', size: 6, symbol: 'x' },
      text: delText,
      hoverinfo: 'text',
      showlegend: false
    });
  }

  const dateLabels = dates.map(d => {
    const isCurrent = isCurrentDateInfo(d, currentDate);
    const bestStr = Number.isFinite(d.best_lap) && d.best_lap > 0 ? formatLapTime(d.best_lap) : '—';
    if (isCurrent) {
      return `<b><span style="color: #fb923c">${escHtml(d.date)}</span></b><br><span style="color: #fb923c">${bestStr}</span>`;
    }
    const dateColor = d.has_telemetry ? '#38bdf8' : '#e2e8f0';
    return `<span style="color: ${dateColor}; font-weight: 600;">${escHtml(d.date)}</span><br><span style="color: #94a3b8">${bestStr}</span>`;
  });

  const layout = {
    autosize: true,
    dragmode: false,
    paper_bgcolor: 'rgba(0,0,0,0)',
    plot_bgcolor: 'rgba(0,0,0,0)',
    font: { color: '#e2e8f0', family: 'Inter, sans-serif' },
    margin: { l: 65, r: 25, t: 20, b: 65 },
    yaxis: {
      title: 'Lap Time',
      range: [ymin, yRangeTop],
      autorange: false,
      gridcolor: 'rgba(255,255,255,0.1)',
      zerolinecolor: 'rgba(255,255,255,0.1)',
      tickvals: tickvals,
      ticktext: ticktext,
      fixedrange: true
    },
    xaxis: {
      title: '',
      type: 'category',
      gridcolor: 'rgba(255,255,255,0.1)',
      categoryorder: 'array',
      categoryarray: allDates,
      tickmode: 'array',
      tickvals: allDates,
      ticktext: dateLabels,
      tickangle: 0,
      fixedrange: true
    },
    violinmode: 'overlay',
    violingap: 0.3,
    violingroupgap: 0,
    showlegend: false,
    hovermode: 'closest'
  };

  Plotly.react(gd, data, layout, { responsive: true, displayModeBar: false });
  attachProgressionClickHandlers(gd, dates, currentDate, navigateFn);
}

function resizeProgressionPlots() {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return;
  const plots = document.querySelectorAll('#stats-progression-container .progression-plot-chart');
  plots.forEach(gd => {
    if (gd && gd.offsetParent !== null && typeof window !== 'undefined' && window.Plotly && window.Plotly.Plots && typeof window.Plotly.Plots.resize === 'function') {
      window.Plotly.Plots.resize(gd);
    }
  });
}
