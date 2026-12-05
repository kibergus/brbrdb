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

"""Tests for the /api/training_data endpoints in plot_handlers.py."""

from typing import Any
from unittest.mock import patch

from flask import Flask
from flask.testing import FlaskClient
import pandas as pd
import pytest

from plot_handlers import plots_blueprint


@pytest.fixture
def training_client() -> FlaskClient:
    test_app = Flask(__name__)
    test_app.register_blueprint(plots_blueprint)
    return test_app.test_client()


def test_training_data_api_acl_and_empty_states(training_client: FlaskClient) -> None:
    with patch('plot_handlers.auth.can_see_league', return_value=False):
        resp_403 = training_client.get('/api/training_data/kartsim/cadet')
        assert resp_403.status_code == 403
        assert resp_403.get_json() == {'error': 'Access to this league is restricted'}

    with patch('plot_handlers.get_hero_names', return_value=[]):
        resp_400 = training_client.get('/api/training_data/kartsim/cadet')
        assert resp_400.status_code == 400
        assert resp_400.get_json() == {'error': 'No hero drivers selected'}

    with (
        patch('plot_handlers.get_hero_names', return_value=['Hero A']),
        patch('plot_handlers.db.load', return_value=pd.DataFrame()),
    ):
        resp_empty = training_client.get('/api/training_data/kartsim/cadet')
        assert resp_empty.status_code == 200
        assert resp_empty.get_json() == {'daily': [], 'weekly': [], 'hero_names': ['Hero A']}


def test_training_data_api_success(training_client: FlaskClient) -> None:
    df = pd.DataFrame([
        {'Date': '2026-06-18', 'Name': 'Hero A', 'LapTimeSeconds': 1200.0},
        {'Date': '2026-06-18', 'Name': 'Hero B', 'LapTimeSeconds': 2400.0},
        {'Date': '2026-06-19', 'Name': 'Hero A', 'LapTimeSeconds': 1500.0},
        {'Date': 'invalid-date', 'Name': 'Hero A', 'LapTimeSeconds': 100.0},
    ])

    with (
        patch('plot_handlers.get_hero_names', return_value=['Hero A', 'Hero B']),
        patch('plot_handlers.db.load', return_value=df),
    ):
        response = training_client.get('/api/training_data/kartsim/cadet?year=2026')
        assert response.status_code == 200
        data: Any = response.get_json()

        assert df['Date'].iloc[0] == '2026-06-18'
        assert 'Week' not in df.columns
        assert data['hero_names'] == ['Hero A', 'Hero B']
        assert data['daily'] == [
            {'date': '2026-06-18', 'total': 3600.0, 'drivers': {'Hero A': 1200.0, 'Hero B': 2400.0}},
            {'date': '2026-06-19', 'total': 1500.0, 'drivers': {'Hero A': 1500.0}},
        ]
        # June 18-19 2026 fall in the week starting Monday June 15, 2026
        assert data['weekly'] == [
            {'week': '2026-06-15', 'total': 5100.0, 'drivers': {'Hero A': 2700.0, 'Hero B': 2400.0}},
        ]


def test_training_data_api_all_classes(training_client: FlaskClient) -> None:
    df = pd.DataFrame([{'Date': '2026-06-18', 'Name': 'Hero A', 'LapTimeSeconds': 1000.0}])

    with (
        patch('plot_handlers.get_hero_names', return_value=['Hero A']),
        patch('plot_handlers.db.load', return_value=df) as mock_load,
    ):
        for url in ('/api/training_data/kartsim?year=2026', '/api/training_data/kartsim/all?year=2026'):
            response = training_client.get(url)
            assert response.status_code == 200
            assert len(response.get_json()['daily']) == 1
        assert mock_load.call_count == 2
        mock_load.assert_called_with(leagues='kartsim', classes=None, year='2026', driver_names=('Hero A',))
