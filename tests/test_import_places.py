"""Unit tests for the places importer's pure transforms (NPS + RIDB + GNIS).

Sample records mirror the real source shapes: NPS API records as captured in
the Phase-0 spike (string coordinates, event-level ``times``, tour stops
referencing ``places`` assets), RIDB CSV rows as in the full export (all-string
fields, ``0.0`` null-island coordinates, ALL-CAPS labels), GNIS Domestic Names
rows as in the pipe-delimited national file; no network. The one zip built here
(GNIS) is synthetic and tiny.
"""

from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

import pytest

from tools.import_places import (
    GEONAMES_FIELDS,
    GEONAMES_KIND_RANKS,
    GEONAMES_MEMBER,
    GNIS_CLASS_RANKS,
    GNIS_KIND_RANKS,
    GNIS_MEMBER,
    SANITY_MIN_ROWS,
    Event,
    Place,
    RidbExport,
    SanityFloorError,
    _ridb_label,
    apply_park_fallback,
    build_ridb_places,
    check_sanity_floor,
    dedupe_by_source_id,
    dedupe_geonames,
    drop_name_shadowed,
    geonames_member,
    load,
    merge_osm,
    parse_ampm,
    parse_asset,
    parse_event,
    parse_facility,
    parse_geonames_row,
    parse_gnis_row,
    parse_park,
    parse_ridb_facility,
    parse_ridb_recarea,
    parse_thingstodo,
    parse_tour,
    read_admin1_codes,
    read_geonames_zip,
    read_gnis_zip,
    summarize,
)

_PARK = {
    'id': 'P1',
    'parkCode': 'romo',
    'fullName': 'Rocky Mountain National Park',
    'latitude': '40.3556924',
    'longitude': '-105.6972879',
    'description': 'Mountains.',
    'relevanceScore': 1.0,
    'images': [{'url': 'https://x/img.jpg', 'title': 'T', 'caption': 'C', 'credit': 'drop-me'}],
    'activities': [
        {'id': 'A2', 'name': 'Hiking'},
        {'id': 'A1', 'name': 'Camping'},
        {'id': 'A3'},
    ],
}


def test_parse_park_coerces_string_coords_and_trims_details() -> None:
    park = parse_park(_PARK)
    assert park.source_kind == 'park'
    assert park.park_code == 'romo'
    assert park.lat == 40.3556924
    assert park.lon == -105.6972879
    assert 'relevanceScore' not in park.details
    assert park.details['images'] == [{'url': 'https://x/img.jpg', 'title': 'T', 'caption': 'C'}]
    assert park.details['activities'] == ['Camping', 'Hiking']


def test_parse_thingstodo_missing_coords_falls_back_to_park() -> None:
    ttd = parse_thingstodo(
        {
            'id': 'T1',
            'title': 'Wildlife Viewing',
            'latitude': '',
            'longitude': '',
            'shortDescription': 'Look at elk.',
            'relatedParks': [{'parkCode': 'romo'}],
        }
    )
    assert ttd.park_code == 'romo'
    assert ttd.lat is None

    filled = apply_park_fallback([parse_park(_PARK), ttd])
    by_id = {a.source_id: a for a in filled}
    assert by_id['T1'].lat == 40.3556924
    assert by_id['T1'].lon == -105.6972879


def test_parse_tour_resolves_stop_coords_and_pins_first_located_stop() -> None:
    tour = parse_tour(
        {
            'id': 'TR1',
            'title': 'Holzwarth Historic Site Tour',
            'description': 'A walk.',
            'park': {'parkCode': 'romo'},
            'stops': [
                {'assetId': 'A2', 'ordinal': '2', 'significance': 'Second'},
                {'assetId': 'A1', 'ordinal': '1', 'significance': 'First'},
                {'assetId': 'MISSING', 'ordinal': '3', 'significance': 'Third'},
            ],
        },
        places={'A1': (40.1, -105.1), 'A2': (40.2, -105.2)},
    )
    stops = tour.details['stops']
    assert [s['significance'] for s in stops] == ['First', 'Second', 'Third']
    assert (stops[0]['lat'], stops[0]['lon']) == (40.1, -105.1)
    assert stops[2]['lat'] is None
    assert (tour.lat, tour.lon) == (40.1, -105.1)
    assert tour.park_code == 'romo'


def test_parse_facility_keeps_operating_hours_in_details() -> None:
    hours = [{'standardHours': {'monday': 'All Day'}, 'description': 'Summer season.'}]
    facility = parse_facility(
        'campground',
        {
            'id': 'C1',
            'parkCode': 'romo',
            'name': 'Aspenglen Campground',
            'latitude': '40.399',
            'longitude': '-105.593',
            'description': 'A campground.',
            'operatingHours': hours,
        },
    )
    assert facility.source_kind == 'campground'
    assert facility.details['operatingHours'] == hours


_ASSET = {
    'id': 'A1',
    'title': 'Holzwarth Historic Site',
    'listingDescription': 'A preserved <b>dude ranch</b>.',
    'relatedParks': [{'parkCode': 'romo'}],
    'latitude': '40.4205',
    'longitude': '-105.8503',
    'isMapPinHidden': '0',
    'relevanceScore': 1.0,
}


def test_parse_asset_builds_site_row() -> None:
    asset = parse_asset(_ASSET)
    assert asset.source_kind == 'site'
    assert asset.park_code == 'romo'
    assert (asset.lat, asset.lon) == (40.4205, -105.8503)
    assert asset.summary == 'A preserved dude ranch.'
    assert asset.rank_override is None
    assert 'relevanceScore' not in asset.details


def test_parse_asset_unpinnable_demotes_to_search_only() -> None:
    """Pin-hidden and coordless assets carry the search-only override (rank 5)."""
    hidden = parse_asset({**_ASSET, 'isMapPinHidden': '1'})
    assert hidden.rank_override == 5
    coordless = parse_asset({k: v for k, v in _ASSET.items() if k != 'latitude'})
    assert coordless.rank_override == 5
    assert coordless.lat is None


def test_drop_name_shadowed_same_park_same_name() -> None:
    """An asset re-listing a dedicated NPS row (same park, same name) is dropped."""
    vc = Place('visitorcenter', 'V1', 'romo', 'Alpine Visitor Center', 40.44, -105.75, None, {})
    shadowed = parse_asset({**_ASSET, 'title': 'alpine visitor center'})
    kept = parse_asset(_ASSET)
    other_park = parse_asset(
        {**_ASSET, 'title': 'Alpine Visitor Center', 'relatedParks': [{'parkCode': 'glac'}]}
    )
    assert drop_name_shadowed([shadowed, kept, other_park], [vc]) == [kept, other_park]


def test_parse_event_expands_dates_times_and_coerces_string_bools() -> None:
    event = parse_event(
        {
            'id': 'E1',
            'title': 'Bird Walk',
            'sitecode': 'romo',
            'latitude': '40.4',
            'longitude': '-105.5',
            'location': 'West Alluvial Fan Parking',
            'isfree': 'true',
            'isregresrequired': 'false',
            'dates': ['2026-07-04', '2026-07-08'],
            'times': [{'timestart': '07:30 AM', 'timeend': '09:00 AM'}],
            'description': '<p>Bring <b>binoculars</b>.</p>',
        }
    )
    assert event.is_free is True
    assert event.needs_reservation is False
    assert [(d.date, d.time_start, d.time_end) for d in event.dates] == [
        ('2026-07-04', '07:30', '09:00'),
        ('2026-07-08', '07:30', '09:00'),
    ]


def test_parse_event_without_times_yields_null_time_occurrences() -> None:
    event = parse_event(
        {'id': 'E2', 'title': 'All Day Thing', 'dates': ['2026-07-04'], 'times': []}
    )
    assert [(d.date, d.time_start, d.time_end) for d in event.dates] == [('2026-07-04', None, None)]


def test_parse_event_falls_back_to_datestart_when_dates_empty() -> None:
    event = parse_event({'id': 'E3', 'title': 'One Off', 'datestart': '2026-08-01', 'dates': []})
    assert [d.date for d in event.dates] == ['2026-08-01']


def test_parse_ampm() -> None:
    assert parse_ampm('07:30 AM') == '07:30'
    assert parse_ampm('09:00 PM') == '21:00'
    assert parse_ampm('') is None
    assert parse_ampm('sunset') is None


def test_summarize_strips_tags_and_truncates_on_word_boundary() -> None:
    assert summarize('<p>Bring <b>binoculars</b>.</p>') == 'Bring binoculars.'
    long = summarize('word ' * 100, limit=20)
    assert long is not None
    assert long.endswith('…')
    assert len(long) <= 21
    assert summarize('') is None
    assert summarize(None) is None


def test_dedupe_by_source_id_keeps_first() -> None:
    a = Place('park', 'X', None, 'A', None, None, None, {})
    b = Place('park', 'X', None, 'B', None, None, None, {})
    c = Place('park', 'Y', None, 'C', None, None, None, {})
    assert [r.name for r in dedupe_by_source_id([a, b, c])] == ['A', 'C']


# --- RIDB ---------------------------------------------------------------------------


def _ridb_export() -> RidbExport:
    """A minimal joined export: one FS rec area with three facilities, one NPS pair."""
    return RidbExport(
        recareas=[
            {
                'RecAreaID': '1000',
                'RecAreaName': 'Stanislaus National Forest',
                'RecAreaDescription': '<p>Big trees.</p>',
                'RecAreaLatitude': '38.2',
                'RecAreaLongitude': '-120.0',
            },
            {
                'RecAreaID': '2000',
                'RecAreaName': 'Rocky Mountain National Park',
                'RecAreaLatitude': '40.3',
                'RecAreaLongitude': '-105.7',
            },
        ],
        facilities=[
            {
                'FacilityID': '10',
                'FacilityName': 'West Shore Campground',
                'FacilityDescription': 'Lakeside sites.',
                'FacilityTypeDescription': 'Campground',
                'FacilityLatitude': '38.25',
                'FacilityLongitude': '-120.05',
                'Reservable': 'true',
            },
            {
                'FacilityID': '11',
                'FacilityName': 'CHALK CREEK TRAILHEAD',
                'FacilityDescription': '',
                'FacilityTypeDescription': 'Facility',
                'FacilityLatitude': '0.000000',
                'FacilityLongitude': '0.000000',
            },
            {
                'FacilityID': '12',
                'FacilityName': 'Forest Day Pass',
                'FacilityTypeDescription': 'Activity Pass',
                'FacilityLatitude': '',
                'FacilityLongitude': '',
            },
            {
                'FacilityID': '13',
                'FacilityName': 'Wilderness Permit',
                'FacilityTypeDescription': 'Permit',
                'FacilityLatitude': '',
                'FacilityLongitude': '',
            },
            {
                'FacilityID': '20',
                'FacilityName': 'Moraine Park Campground',
                'FacilityTypeDescription': 'Campground',
                'FacilityLatitude': '40.36',
                'FacilityLongitude': '-105.6',
            },
            {
                'FacilityID': '14',
                'FacilityName': '   ',
                'FacilityTypeDescription': 'Campground',
                'FacilityLatitude': '38.3',
                'FacilityLongitude': '-120.1',
            },
        ],
        recarea_orgs={'1000': '131', '2000': '128'},
        facility_orgs={'10': '131', '11': '131', '12': '131', '13': '131', '20': '128'},
        org_names={'131': 'FS', '128': 'NPS'},
        facility_recarea={'10': '1000', '11': '1000', '13': '1000', '20': '2000'},
        facility_address={'10': ('Bear Valley', 'CA')},
        recarea_activities={'1000': ['Camping', 'Hiking']},
        facility_activities={'10': ['Camping']},
        campsites={'10': {'count': 25, 'equipment': {'RV': 35.0, 'Tent': 0.0}}},
    )


def test_ridb_label_title_cases_but_keeps_rv() -> None:
    assert _ridb_label('PICKUP CAMPER') == 'Pickup Camper'
    assert _ridb_label('RV/MOTORHOME') == 'RV/Motorhome'
    assert _ridb_label('Tent') == 'Tent'


def test_parse_ridb_recarea_builds_container_row() -> None:
    export = _ridb_export()
    area = parse_ridb_recarea(export.recareas[0], export)
    assert area.source_kind == 'recarea'
    assert area.source_id == 'ra:1000'
    assert area.park_code == '1000'
    assert (area.lat, area.lon) == (38.2, -120.0)
    assert area.summary == 'Big trees.'
    assert area.details['org'] == 'FS'
    assert area.details['activities'] == ['Camping', 'Hiking']
    assert 'phone' not in area.details


def test_parse_ridb_facility_joins_org_address_activities_campsites() -> None:
    export = _ridb_export()
    campground = parse_ridb_facility(
        export.facilities[0], export, {'1000': 'Stanislaus National Forest'}
    )
    assert campground.source_kind == 'campground'
    assert campground.source_id == 'fac:10'
    assert campground.park_code == '1000'
    assert campground.details['org'] == 'FS'
    assert campground.details['recAreaName'] == 'Stanislaus National Forest'
    assert (campground.details['city'], campground.details['state']) == ('Bear Valley', 'CA')
    assert campground.details['reservable'] is True
    assert campground.details['campsites'] == {
        'count': 25,
        'equipment': [{'name': 'RV', 'maxLengthFt': 35.0}, {'name': 'Tent'}],
    }


def test_build_ridb_places_excludes_nps_and_products_and_backfills_coords() -> None:
    rows = build_ridb_places(_ridb_export())
    by_id = {a.source_id: a for a in rows}

    assert 'ra:2000' not in by_id  # NPS rec area excluded
    assert 'fac:20' not in by_id  # NPS facility excluded
    assert 'fac:12' not in by_id  # Activity Pass (reservation product) excluded
    assert 'fac:14' not in by_id  # nameless source junk excluded
    assert by_id['fac:13'].source_kind == 'permit'  # Permit kept as a planning signal

    trailhead = by_id['fac:11']
    assert trailhead.source_kind == 'facility'
    assert (trailhead.lat, trailhead.lon) == (38.2, -120.0)  # 0.0 → rec-area fallback

    permit = by_id['fac:13']
    assert (permit.lat, permit.lon) == (38.2, -120.0)


# --- GNIS (Domestic Names) ------------------------------------------------------------

_GNIS_SUMMIT = {
    'feature_id': '178721',
    'feature_name': 'Longs Peak',
    'feature_class': 'Summit',
    'state_name': 'Colorado',
    'county_name': 'Boulder',
    'map_name': 'Longs Peak',
    'prim_lat_dec': '40.2549639',
    'prim_long_dec': '-105.6160585',
    'source_lat_dec': '',
    'source_long_dec': '',
}


def test_parse_gnis_summit() -> None:
    place = parse_gnis_row(_GNIS_SUMMIT)
    assert place is not None
    assert place.source_kind == 'summit'
    assert place.source_id == '178721'
    assert place.name == 'Longs Peak'
    assert (place.lat, place.lon) == (40.2549639, -105.6160585)
    assert place.summary == 'Summit · Boulder, Colorado'
    assert place.details == {
        'featureClass': 'Summit',
        'state': 'Colorado',
        'county': 'Boulder',
        'mapName': 'Longs Peak',
    }


def test_parse_gnis_stream_keeps_source_coords() -> None:
    record = {
        **_GNIS_SUMMIT,
        'feature_class': 'Stream',
        'feature_name': 'Clear Creek',
        'source_lat_dec': '39.8',
        'source_long_dec': '-105.9',
    }
    place = parse_gnis_row(record)
    assert place is not None
    assert place.source_kind == 'stream'
    assert place.details['sourceLat'] == 39.8
    assert place.details['sourceLon'] == -105.9


def test_parse_gnis_skips_out_of_scope_rows() -> None:
    assert parse_gnis_row({**_GNIS_SUMMIT, 'feature_class': 'Civil'}) is None
    assert parse_gnis_row({**_GNIS_SUMMIT, 'feature_name': '  '}) is None
    assert parse_gnis_row({**_GNIS_SUMMIT, 'prim_lat_dec': ''}) is None
    guam = {**_GNIS_SUMMIT, 'prim_lat_dec': '13.44', 'prim_long_dec': '144.79'}
    assert parse_gnis_row(guam) is None


def test_gnis_mouth_pinned_linear_classes_are_search_only() -> None:
    """Stream/Valley/… pin at the mouth coordinate — a lie on the map, so
    rank 5 keeps them searchable but never auto-pinned."""
    for cls in ('Stream', 'Valley', 'Canal', 'Channel', 'Gut', 'Arroyo'):
        assert GNIS_CLASS_RANKS[cls] == ('outdoors', 5)
    # Pin-on-the-feature elongated classes keep their map presence.
    assert GNIS_CLASS_RANKS['Ridge'][1] < 5
    assert GNIS_CLASS_RANKS['Range'][1] < 5


def test_gnis_kind_ranks_mirror_class_table() -> None:
    assert GNIS_KIND_RANKS['populated_place'] == ('community', 3)
    assert GNIS_KIND_RANKS['summit'] == ('outdoors', 2)
    assert GNIS_KIND_RANKS['stream'] == ('outdoors', 5)  # mouth-pinned: search-only
    assert len(GNIS_KIND_RANKS) == len(GNIS_CLASS_RANKS)


def test_read_gnis_zip(tmp_path: Path) -> None:
    header = (
        'feature_id|feature_name|feature_class|state_name|state_numeric|county_name'
        '|county_numeric|map_name|date_created|date_edited|bgn_type|bgn_authority'
        '|bgn_date|prim_lat_dms|prim_long_dms|prim_lat_dec|prim_long_dec'
        '|source_lat_dms|source_long_dms|source_lat_dec|source_long_dec'
    )
    rows = [
        '1|Longs Peak|Summit|Colorado|08|Boulder|013|Longs Peak||||||||40.25|-105.61||||',
        '2|Boulder County|Civil|Colorado|08|Boulder|013|Boulder||||||||40.1|-105.4||||',
        '3|Lost Lake|Lake|Colorado|08|Grand|049|Granby||||||||40.0|-105.9||||',
    ]
    archive = tmp_path / 'gnis.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr(GNIS_MEMBER, '﻿' + '\n'.join([header, *rows]) + '\n')

    places, skipped = read_gnis_zip(archive)
    assert [a.name for a in places] == ['Longs Peak', 'Lost Lake']
    assert skipped == {'class': 1}


# --- GeoNames ------------------------------------------------------------------------

_GEONAMES_DENVER = {
    'geonameid': '5419384',
    'name': 'Denver',
    'asciiname': 'Denver',
    'alternatenames': 'Denver City',
    'latitude': '39.73915',
    'longitude': '-104.9847',
    'feature_class': 'P',
    'feature_code': 'PPLA',
    'country_code': 'US',
    'cc2': '',
    'admin1_code': 'CO',
    'admin2_code': '031',
    'admin3_code': '',
    'admin4_code': '',
    'population': '715522',
    'elevation': '1609',
    'dem': '1609',
    'timezone': 'America/Denver',
    'modification_date': '2024-01-01',
}
_ADMIN1 = {'US.CO': 'Colorado', 'CA.02': 'British Columbia'}


def test_parse_geonames_state_capital() -> None:
    place = parse_geonames_row(_GEONAMES_DENVER, _ADMIN1)
    assert place is not None
    assert place.source_kind == 'populated_place'
    assert place.source_id == '5419384'
    assert place.population == 715522
    assert (place.lat, place.lon) == (39.73915, -104.9847)
    assert place.summary == 'City (state capital) · Colorado, US'
    assert place.details == {
        'featureCode': 'PPLA',
        'population': 715522,
        'region': 'Colorado',
        'country': 'US',
        'admin1Code': 'CO',
        'admin2Code': '031',
        'elevation': 1609,
        'timezone': 'America/Denver',
    }


def test_parse_geonames_size_bands_and_raw_region_fallback() -> None:
    village = {**_GEONAMES_DENVER, 'feature_code': 'PPL', 'population': '800', 'elevation': ''}
    place = parse_geonames_row(village, {})
    assert place is not None
    assert place.summary == 'Village · CO, US'
    assert 'elevation' not in place.details  # blank source values are dropped, like GNIS
    town = parse_geonames_row({**village, 'population': '12000'}, {})
    assert town is not None
    assert town.summary == 'Town · CO, US'


def test_parse_geonames_skips_out_of_scope_rows() -> None:
    # Neighbourhoods (PPLX) would flood the compass inside any city.
    assert parse_geonames_row({**_GEONAMES_DENVER, 'feature_code': 'PPLX'}, _ADMIN1) is None
    assert parse_geonames_row({**_GEONAMES_DENVER, 'feature_code': 'PPLH'}, _ADMIN1) is None
    assert parse_geonames_row({**_GEONAMES_DENVER, 'population': '0'}, _ADMIN1) is None
    assert parse_geonames_row({**_GEONAMES_DENVER, 'population': 'x'}, _ADMIN1) is None
    assert parse_geonames_row({**_GEONAMES_DENVER, 'name': ' '}, _ADMIN1) is None
    paris = {**_GEONAMES_DENVER, 'latitude': '48.85', 'longitude': '2.35'}
    assert parse_geonames_row(paris, _ADMIN1) is None


def test_geonames_kind_ranks_are_search_only() -> None:
    """GNIS already pins every US town; GeoNames rows must not double the pins."""
    assert GEONAMES_KIND_RANKS == {'populated_place': ('community', 5)}


def test_read_admin1_codes(tmp_path: Path) -> None:
    path = tmp_path / 'admin1CodesASCII.txt'
    path.write_text('US.CO\tColorado\tColorado\t5417618\nCA.02\tBritish Columbia\tBC\t5909050\n')
    assert read_admin1_codes(path) == _ADMIN1
    assert read_admin1_codes(None) == {}


def test_read_geonames_zip(tmp_path: Path) -> None:
    def row(**over: str) -> str:
        record = {**_GEONAMES_DENVER, **over}
        return '\t'.join(record[f] for f in GEONAMES_FIELDS)

    lines = [
        row(),
        row(geonameid='2', name='Capitol Hill', feature_code='PPLX'),
        row(
            geonameid='3',
            name='Vancouver',
            country_code='CA',
            admin1_code='02',
            latitude='49.25',
            longitude='-123.1',
            population='600000',
        ),
        'short\trow',
        row(geonameid='4', name='Paris', latitude='48.85', longitude='2.35'),
    ]
    archive = tmp_path / 'cities500.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr(GEONAMES_MEMBER, '\n'.join(lines) + '\n')

    places, skipped = read_geonames_zip(archive, _ADMIN1)
    assert [(a.name, a.population) for a in places] == [('Denver', 715522), ('Vancouver', 600000)]
    assert places[1].summary == 'City (state capital) · British Columbia, CA'
    assert skipped == {'code': 1, 'short_row': 1, 'no_coord_or_bbox': 1}

    # A country dump carries its rows in <CC>.txt — the small-town source
    # (Allentown, GA: 191 people, below cities500's floor).
    country = tmp_path / 'US.zip'
    with zipfile.ZipFile(country, 'w') as zf:
        zf.writestr(
            'US.txt',
            row(
                geonameid='5',
                name='Allentown',
                latitude='32.593',
                longitude='-83.226',
                population='191',
            )
            + '\n'
            + row()
            + '\n',
        )
    assert geonames_member(country, ['US.txt']) == 'US.txt'
    assert geonames_member(tmp_path / 'cities500.zip', ['cities500.txt']) == 'cities500.txt'
    with pytest.raises(KeyError):
        geonames_member(country, ['readme.txt'])
    places_us, _ = read_geonames_zip(country, _ADMIN1)
    assert [(a.name, a.population) for a in places_us] == [('Allentown', 191), ('Denver', 715522)]
    # Across dumps a repeated geonameid (Denver in both) is loaded once.
    merged = dedupe_geonames(places + places_us)
    assert [a.name for a in merged] == ['Denver', 'Vancouver', 'Allentown']


# --- Sanity floor (destructive full-replace guard) -----------------------------------


def _floor_place(kind: str, i: int) -> Place:
    return Place(kind, f'{kind}-{i}', None, f'{kind} {i}', None, None, None, {})


_EVENT_STUB = Event('E1', None, 'Talk', None, None, None, None, None, (), {})


def _floor_conn() -> sqlite3.Connection:
    """Minimal in-memory tables for the floor's count queries."""
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE places (source TEXT, source_kind TEXT)')
    conn.execute('CREATE TABLE place_events (source TEXT)')
    return conn


def _seed_kinds(conn: sqlite3.Connection, source: str, **kinds: int) -> None:
    for kind, n in kinds.items():
        conn.executemany(
            'INSERT INTO places (source, source_kind) VALUES (?, ?)', [(source, kind)] * n
        )


def test_sanity_floor_first_import_passes() -> None:
    conn = _floor_conn()
    check_sanity_floor(conn, 'nps', [_floor_place('park', 1)], [])


def test_sanity_floor_catches_gutted_slice() -> None:
    conn = _floor_conn()
    _seed_kinds(conn, 'nps', park=470)
    incoming = [_floor_place('park', i) for i in range(12)]
    with pytest.raises(SanityFloorError, match=r'park 470→12'):
        check_sanity_floor(conn, 'nps', incoming, [])


def test_sanity_floor_catches_kind_collapse_inside_healthy_total() -> None:
    conn = _floor_conn()
    _seed_kinds(conn, 'nps', park=40, site=40)
    incoming = [_floor_place('park', i) for i in range(10)]
    incoming += [_floor_place('site', i) for i in range(90)]
    with pytest.raises(SanityFloorError, match=r'park 40→10'):
        check_sanity_floor(conn, 'nps', incoming, [])


def test_sanity_floor_ignores_small_kinds_and_other_sources() -> None:
    conn = _floor_conn()
    _seed_kinds(conn, 'nps', tour=SANITY_MIN_ROWS - 1)
    _seed_kinds(conn, 'osm', peak=1000)
    check_sanity_floor(conn, 'nps', [_floor_place('park', 1)], [])


def test_sanity_floor_checks_events() -> None:
    conn = _floor_conn()
    conn.executemany('INSERT INTO place_events (source) VALUES (?)', [('nps',)] * 30)
    with pytest.raises(SanityFloorError, match=r'events 30→2'):
        check_sanity_floor(conn, 'nps', [], [_EVENT_STUB, _EVENT_STUB])


def _schema_conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """A real main+sidecar pair in tmp, full schema initialized."""
    import api.db as db

    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'main.db')
    monkeypatch.setattr(db, 'PLACES_DB_PATH', None)
    conn = db.get_connection()
    db.init_db(conn)
    return conn


def test_load_enforces_floor_and_force_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _schema_conn(tmp_path, monkeypatch)
    seed = [_floor_place('park', i) for i in range(SANITY_MIN_ROWS)]
    load(conn, seed, [], source='nps')
    shrunken = [_floor_place('park', 0)]
    with pytest.raises(SanityFloorError):
        load(conn, shrunken, [], source='nps')
    load(conn, shrunken, [], source='nps', force=True)
    n = conn.execute("SELECT count(*) FROM places WHERE source = 'nps'").fetchone()[0]
    assert n == 1


def _transfer_db(path: Path, rows: int) -> None:
    src = sqlite3.connect(path)
    src.execute(
        'CREATE TABLE places (source TEXT, source_kind TEXT, source_id TEXT, park_code TEXT, '
        'name TEXT, lat REAL, lon REAL, summary TEXT, details TEXT, synced_at TEXT, '
        'category TEXT, rank INTEGER)'
    )
    src.executemany(
        "INSERT INTO places VALUES ('osm', 'peak', ?, NULL, ?, 40.0, -105.0, NULL, '{}', "
        "'2026-01-01T00:00:00.000Z', 'outdoors', 3)",
        [(f'osm-{i}', f'Peak {i}') for i in range(rows)],
    )
    src.commit()
    src.close()


def test_merge_osm_floor_blocks_gutted_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _schema_conn(tmp_path, monkeypatch)
    load(conn, [_floor_place('peak', i) for i in range(30)], [], source='osm', force=True)
    transfer = tmp_path / 'osm-places.db'
    _transfer_db(transfer, rows=3)
    with pytest.raises(SanityFloorError, match=r'30→3'):
        merge_osm(conn, transfer)
    merged = merge_osm(conn, transfer, force=True)
    assert merged == 3
