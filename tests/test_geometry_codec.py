"""Compact route geometry in the analysis result files (#656)."""

import json
import random
from datetime import datetime

import polyline
import pytest

from app.repository import RideRepository, load_analysis_outputs
from app.services.analysis_service import AnalysisService
from src.geometry_codec import coords_from, decode_coords, encode_coords
from src.json_storage import JSONStorage
from src.long_ride_analyzer import LongRide
from src.route_analyzer import Route, RouteGroup


class TestCodec:
    def test_matches_the_polyline_package(self):
        rng = random.Random(7)
        for _ in range(200):
            pts = [(round(rng.uniform(-89, 89), 5), round(rng.uniform(-179, 179), 5))
                   for _ in range(rng.randint(1, 300))]
            encoded = encode_coords(pts)
            assert decode_coords(encoded) == polyline.decode(encoded, 5)
            assert decode_coords(encoded) == pts

    def test_empty(self):
        assert encode_coords([]) == '' and decode_coords('') == []

    @pytest.mark.parametrize('tail', ['_', '?'])
    def test_malformed_polyline_rejected(self, tail):
        # '_' leaves an unfinished value; '?' (a zero) leaves a lone latitude.
        encoded = encode_coords([(41.0, -87.0), (41.1, -87.1)])
        with pytest.raises(ValueError):
            decode_coords(encoded + tail)

    def test_reads_both_forms(self):
        pts = [(41.88, -87.63), (41.89, -87.62)]
        assert coords_from({'polyline': encode_coords(pts)}) == pts
        assert coords_from({'coordinates': [list(p) for p in pts]}) == pts
        assert coords_from({}) == []


def _route(aid, pts):
    return Route(activity_id=aid, direction='home_to_work', coordinates=pts, distance=5000.0,
                 duration=1200, elevation_gain=12.0, timestamp='2026-07-01T08:00:00',
                 average_speed=4.2, activity_name='x')


class TestResultFiles:
    @pytest.fixture
    def saved(self, tmp_path):
        pts = [(41.88123, -87.63012), (41.88401, -87.62755), (41.89002, -87.62101)]
        svc = AnalysisService.__new__(AnalysisService)
        svc.storage = JSONStorage(str(tmp_path))
        svc._route_groups = [RouteGroup(id='htw_0', direction='home_to_work',
                                        routes=[_route(1, pts)], representative_route=_route(1, pts),
                                        frequency=1, name='Lakefront')]
        svc._long_rides = [LongRide(activity_id=9, name='Loop', coordinates=pts, distance=80000.0,
                                    duration=10000, elevation_gain=300.0,
                                    timestamp='2026-07-02T08:00:00', average_speed=7.0,
                                    start_location=pts[0], end_location=pts[-1], is_loop=True,
                                    type='Ride')]
        svc._home_location = svc._work_location = None
        svc._last_analysis_time = datetime(2026, 12, 1, 3, 0)
        svc._activities = []
        svc._activities_count = 0
        svc._save_to_cache()
        return tmp_path, pts

    def test_written_as_compact_polylines(self, saved):
        tmp_path, _ = saved
        text = (tmp_path / 'route_groups.json').read_text()
        assert '\n' not in text.strip()                     # no indentation
        rep = json.loads(text)['route_groups'][0]['representative_route']
        assert isinstance(rep['polyline'], str) and 'coordinates' not in rep
        lr = json.loads((tmp_path / 'long_rides.json').read_text())['long_rides'][0]
        assert isinstance(lr['polyline'], str)
        assert '\n' in (tmp_path / 'analysis_status.json').read_text()   # small files stay readable

    def test_round_trip(self, saved):
        tmp_path, pts = saved
        out = load_analysis_outputs(JSONStorage(str(tmp_path)))
        assert out.route_groups[0].representative_route.coordinates == pts
        assert out.long_rides[0].coordinates == pts

    def test_map_views_share_the_objects_coordinates(self, saved):
        tmp_path, pts = saved
        repo = RideRepository(str(tmp_path))
        views = repo.route_group_dicts()
        assert views[0]['representative_route']['coordinates'] is \
            repo.get_route_groups()[0].representative_route.coordinates
        assert repo.route_group_dicts() is views              # memoized until the files change

    def test_old_coordinate_lists_still_load(self, tmp_path):
        pts = [[41.88, -87.63], [41.89, -87.62]]
        r = {'activity_id': 1, 'direction': 'home_to_work', 'coordinates': pts, 'distance': 1.0,
             'duration': 1, 'elevation_gain': 0.0, 'timestamp': 't', 'average_speed': 1.0}
        (tmp_path / 'route_groups.json').write_text(json.dumps({'route_groups': [
            {'id': 'g', 'direction': 'home_to_work', 'routes': [r], 'representative_route': r,
             'frequency': 1}]}, indent=2))
        group = RideRepository(str(tmp_path)).get_route_groups()[0]
        assert group.representative_route.coordinates == [tuple(p) for p in pts]


class TestLazyTracks:
    """The worker keeps member and long-ride tracks encoded until read (#693)."""

    saved = TestResultFiles.saved

    def test_repository_keeps_member_and_long_ride_tracks_encoded(self, saved):
        tmp_path, pts = saved
        repo = RideRepository(str(tmp_path))
        group = repo.get_route_groups()[0]
        member, ride = group.routes[0], repo.get_long_rides()[0]
        assert isinstance(member._encoded, str) and isinstance(ride._encoded, str)
        assert member.coordinates == pts and ride.coordinates == pts
        assert isinstance(member, Route) and isinstance(ride, LongRide)
        # Representative routes are drawn on every map: kept decoded.
        assert '_encoded' not in vars(group.representative_route)
        assert group.representative_route.coordinates == pts

    def test_analysis_service_loads_decoded(self, saved):
        tmp_path, _ = saved
        out = load_analysis_outputs(JSONStorage(str(tmp_path)))
        assert type(out.route_groups[0].routes[0]) is Route
        assert type(out.long_rides[0]) is LongRide

    def test_assigning_a_list_reencodes(self, saved):
        tmp_path, _ = saved
        ride = RideRepository(str(tmp_path)).get_long_rides()[0]
        ride.coordinates = [(1.0, 2.0), (1.5, 2.5)]
        assert ride.coordinates == [(1.0, 2.0), (1.5, 2.5)]


def test_web_app_does_not_import_analysis_only_libraries():
    """sklearn, scipy, stravalib and icalendar load only when used (#693)."""
    import subprocess
    import sys
    code = ("import sys, src.route_analyzer, src.data_fetcher, src.auth_secure, "
            "app.repository, app.services.trainerroad_service, app.services.commute_service\n"
            "print(sorted(m for m in ('sklearn', 'scipy', 'pandas', 'stravalib', 'icalendar') "
            "if m in sys.modules))")
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True)
    assert out.stdout.strip().splitlines()[-1] == '[]'
