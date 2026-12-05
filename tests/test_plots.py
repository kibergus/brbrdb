# Copyright 2026 Alexey Guseynov (kibergus). All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ==============================================================================

"""Unit and rendering tests for matplotlib plot helpers in plots.py."""

from typing import Any

import numpy as np
import pandas as pd
import pytest

import plots


def _make_lap_df(
    names: list[Any],
    lap_times: list[float],
    laps: list[int],
    pos: list[int],
    *,
    session_name: str = 'Final',
    session_ids: list[str] | None = None,
    extra: dict[str, list[Any]] | None = None,
) -> pd.DataFrame:
    n = len(names)
    data: dict[str, Any] = {
        'SessionID': session_ids or ['s1'] * n,
        'SessionName': [session_name] * n,
        'DateTime': ['2026-08-08 10:00'] * n,
        'League': ['fat_pro'] * n,
        'Class': ['cadet'] * n,
        'Name': names,
        'LapTimeSeconds': lap_times,
        'Lap': laps,
        'Pos': pos,
    }
    if extra:
        data.update(extra)
    return pd.DataFrame(data)


def test_get_driver_colors_and_prepare_plot_df_with_nan() -> None:
    df1 = pd.DataFrame({
        'Name': ['Alice', np.nan, 'Bob'],
        'LapTimeSeconds': [50.1, 52.3, 51.2],
        'Lap': [1, 2, 3],
    })
    df2 = pd.DataFrame({
        'Name': ['Charlie', None, 'Alice'],
        'LapTimeSeconds': [53.1, 54.2, 50.8],
        'Lap': [1, 2, 3],
    })

    colors = plots.get_driver_colors([df1, df2])
    for expected in ('Alice', 'Bob', 'Charlie', ''):
        assert expected in colors
    assert all(isinstance(k, str) for k in colors.keys())

    df1['Pos'] = [1, 2, 3]
    plot_df = plots._prepare_plot_df(df1)
    assert not plot_df.empty
    assert plot_df['Name'].isna().sum() == 0
    assert '' in plot_df['Name'].values


def test_plot_helpers_time_format_and_figsize() -> None:
    assert plots._format_time(65.4) == '1:05'
    assert plots._format_time(59.0) == '0:59'
    assert plots._get_figsize(10.0, 5.0, None) == (10.0, 5.0)
    assert plots._get_figsize(8.0, 5.0, '4:5') == (8.0, 10.0)
    with pytest.raises(ValueError, match='Invalid aspect ratio syntax'):
        plots._get_figsize(8.0, 5.0, 'invalid')


def test_plot_violin_gap_combined_and_truncated_labels() -> None:
    df_violin = _make_lap_df(['Alice', 'Bob', 'Alice'], [50.1, 52.3, 51.2], [1, 1, 2], [1, 2, 1])
    fig = plots.plot_violin_gap_combined(
        violin_dfs=[df_violin],
        gap_dfs=[df_violin.copy()],
        max_y=10.0,
        max_y_violin=3.5,
    )
    assert fig is not None
    plots.plt.close(fig)

    df_gap = _make_lap_df(['Alice', 'Bob', 'Charlie', 'David'], [50.0, 52.0, 58.0, 65.0], [1, 1, 1, 1], [1, 2, 3, 4])
    fig_gap, ax = plots.plt.subplots(figsize=(10, 5))
    try:
        plots._draw_gap_on_ax(ax, df_gap, max_y=5.0)
        texts = [t.get_text() for t in ax.texts]
        for driver in ('Alice', 'Bob', 'Charlie', 'David'):
            assert driver in texts
    finally:
        plots.plt.close(fig_gap)


def test_violin_plot_with_deleted_laps() -> None:
    df = _make_lap_df(
        ['Alice', 'Alice', 'Alice', 'Bob', 'Bob'],
        [52.0, 50.0, 53.0, 54.0, 55.0],
        [1, 2, 3, 1, 2],
        [1, 1, 1, 2, 2],
        session_name='Qualifying',
        extra={'LapTimeDeleted': [False, True, False, False, False]},
    )

    plot_df = plots._prepare_plot_df(df)
    sorted_drivers, best_laps = plots._get_driver_stats(plot_df)
    assert sorted_drivers == ['Alice', 'Bob']
    assert best_laps['Alice'] == 52.0
    assert best_laps['Bob'] == 54.0

    fig = plots.plot_split_violins(df, base_title='Test Session')
    try:
        assert fig is not None
        ax = fig.axes[0]
        has_deleted_point = any(
            offsets.size > 0 and np.any(np.isclose(offsets[:, 1], 50.0, atol=0.1))
            for offsets in (np.asarray(col.get_offsets()) for col in ax.collections)
        )
        assert has_deleted_point, 'Deleted lap at 50.0 should be plotted'
    finally:
        plots.plt.close(fig)


def test_plot_split_violins_by_date_title() -> None:
    df = _make_lap_df(
        ['Pilot A'] * 4,
        [61.5, 61.2, 60.8, 60.5],
        [1, 2, 1, 2],
        [1, 1, 1, 1],
        session_name='Practice',
        session_ids=['s1', 's1', 's2', 's2'],
        extra={
            'Date': ['2026-08-29', '2026-08-29', '2026-09-05', '2026-09-05'],
            'DateTime': ['2026-08-29 10:00', '2026-08-29 10:00', '2026-09-05 11:00', '2026-09-05 11:00'],
            'League': ['kartsim'] * 4,
            'Class': ['iame_waterswift_restricted_cadet_uk'] * 4,
            'TrackName': ['Willow Springs Reverse'] * 4,
        },
    )

    fig = plots.plot_split_violins_by_date(df)
    try:
        assert fig is not None
        assert fig.get_suptitle() == 'KartSim Willow Springs Reverse IAME Waterswift Restricted Cadet UK'
    finally:
        plots.plt.close(fig)
