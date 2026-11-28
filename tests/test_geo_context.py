import pytest

import geo_context
from geo_context import GeoContext, NearbyObject, WikiArticle, WikiPage
from map_generator import SwimPosition

VLADIVOSTOK = (43.02, 131.88)


def make_position(lat=VLADIVOSTOK[0], lon=VLADIVOSTOK[1], start="Владивосток", finish="Находка"):
    return SwimPosition(
        lat=lat, lon=lon, leg_index=0, leg_number=1,
        start_coord=[lat, lon], finish_coord=[42.82, 132.88],
        start_name=start, finish_name=finish, start_caption=start, finish_caption=finish,
        description="", leg_travelled=10_000, leg_total=100_000, total_travelled=10_000, bearing=110.0,
    )


@pytest.mark.parametrize("name, kind, label", [
    ("Русский", "остров", "остров Русский"),
    ("мыс Бугристый", "мыс", "мыс Бугристый"),
    ("бухта Спокойная", "залив", "бухта Спокойная"),
    ("Cape Inubo", "мыс", "Cape Inubo"),
])
def test_label_does_not_repeat_kind(name, kind, label):
    assert NearbyObject(name=name, kind=kind, lat=0, lon=0).label == label


def test_distance_to_extended_object_uses_bbox():
    # Остров шириной ~1° по долготе; пловец в 0.1° к востоку от его края
    island = NearbyObject(name="Большой", kind="остров", lat=43.0, lon=131.5, bbox=[42.5, 131.0, 43.5, 132.0])
    origin = (43.0, 132.1)
    assert island.nearest_point(origin) == (43.0, 132.0)
    assert island.distance_km(origin) == pytest.approx(8.1, abs=0.3)
    assert not island.surrounds(origin)
    assert "км, З" in island.describe(origin)


def test_inside_bbox_is_reported_as_nearby():
    bay = NearbyObject(name="Петра Великого", kind="залив", lat=42.8, lon=131.9, bbox=[42.3, 130.7, 43.3, 133.2])
    assert bay.surrounds(VLADIVOSTOK)
    assert bay.distance_km(VLADIVOSTOK) == 0
    assert "мы рядом" in bay.describe(VLADIVOSTOK)


def test_bbox_across_antimeridian():
    # Тавеуни лежит на 180-м меридиане; Overpass отдаёт его рамку как -179.9..179.8
    bounds = {"minlat": -17.1, "minlon": -179.9, "maxlat": -16.6, "maxlon": 179.8}
    (lat, lon), bbox = geo_context._element_geometry({"bounds": bounds})
    assert lon == pytest.approx(179.95)
    island = NearbyObject(name="Тавеуни", kind="остров", lat=lat, lon=lon, bbox=bbox)

    for inside in ((-16.8, 179.9), (-16.8, -179.95)):
        assert island.surrounds(inside)
        assert island.distance_km(inside) == 0

    east = (-16.8, -179.5)
    assert not island.surrounds(east)
    assert island.nearest_point(east)[1] == pytest.approx(-179.9)
    assert island.distance_km(east) == pytest.approx(42.6, abs=1)

    west = (-16.8, 179.5)
    assert island.nearest_point(west) == (-16.8, 179.8)
    assert island.distance_km(west) == pytest.approx(32, abs=1)


def test_nearby_from_recomputes_order_for_current_point():
    west = NearbyObject(name="Западный", kind="мыс", lat=43.0, lon=131.7)
    east = NearbyObject(name="Восточный", kind="мыс", lat=43.0, lon=132.1)
    sea = NearbyObject(name="Японское море", kind="море", lat=43.0, lon=131.9)
    context = GeoContext(nearby=[west, east, sea])
    assert [o.name for o in context.nearby_from((43.0, 131.75))] == ["Западный", "Восточный", "Японское море"]
    assert [o.name for o in context.nearby_from((43.0, 132.05))] == ["Восточный", "Западный", "Японское море"]


def test_names_prefer_russian_then_cyrillic_name_then_english():
    assert geo_context._names({"name": "浦賀水道", "name:en": "Uraga Channel"}) == ("Uraga Channel", "Uraga Channel")
    assert geo_context._names({"name": "мыс Рогозина", "name:en": "Rogozin mis"}) == ("мыс Рогозина", "Rogozin mis")
    assert geo_context._names({"name": "Kushiro", "name:ru": "Кусиро"}) == ("Кусиро", "Kushiro")


def test_parse_objects_reads_bounds_and_deduplicates():
    elements = [
        {"type": "node", "lat": 43.05, "lon": 131.9, "tags": {"name": "мыс Тест", "natural": "cape"}},
        {"type": "node", "lat": 43.5, "lon": 131.9, "tags": {"name": "мыс Тест", "natural": "cape"}},
        {"type": "relation", "bounds": {"minlat": 42.9, "minlon": 131.7, "maxlat": 43.0, "maxlon": 131.85},
         "tags": {"name": "Русский", "place": "island", "wikidata": "Q1"}},
        {"type": "node", "lat": 43.0, "lon": 131.0, "tags": {"name": "Без типа"}},
    ]
    objects = geo_context._parse_objects(elements, VLADIVOSTOK)
    assert [o.label for o in objects] == ["остров Русский", "мыс Тест"]
    assert objects[0].bbox == [42.9, 131.7, 43.0, 131.85]
    assert objects[1].lat == 43.05


@pytest.mark.parametrize("query, title, expected", [
    ("мыс Огородный", "Украина", False),
    ("мыс Огородный", "Огородный (мыс)", True),
    ("остров Русский", "Русский (остров)", True),
    ("Uraga Channel", "Uraga Channel", True),
    ("бухта", "Что угодно", True),
])
def test_title_matches(query, title, expected):
    assert geo_context._title_matches(query, title) is expected


def test_search_queries_languages_and_region():
    nearby = [
        NearbyObject(name="Японское море", kind="море", lat=0, lon=0),
        NearbyObject(name="Русский", kind="остров", lat=0, lon=0),
        NearbyObject(name="Uraga Channel", kind="пролив", lat=0, lon=0, name_en="Uraga Channel"),
    ]
    queries = geo_context._search_queries(nearby, "Приморский край, Россия", make_position())
    assert queries == [
        ("остров Русский", "ru", False),
        ("Uraga Channel", "en", False),
        ("Находка", "ru", False),
        ("Владивосток", "ru", False),
        ("Приморский край", "ru", True),
    ]


def test_strip_tail_sections_and_truncate():
    text = "Вступление.\n\n\n\n== История ==\nИстория тут.\n\n== Примечания ==\nISBN 123"
    assert geo_context._strip_tail_sections(text) == "Вступление.\n\n== История ==\nИстория тут."
    long_text = "Первое предложение. " * 20
    cut = geo_context._truncate(long_text, 100)
    assert len(cut) <= 100 and cut.endswith(".")


def _patch_wiki(monkeypatch, search_title, page):
    monkeypatch.setattr(geo_context, "_titles_from_osm", lambda *a, **k: [])
    monkeypatch.setattr(geo_context, "_wiki_geosearch", lambda *a, **k: [])
    monkeypatch.setattr(geo_context, "_wiki_search_title", lambda session, query, lang="ru": search_title)
    monkeypatch.setattr(geo_context, "_wiki_pages", lambda session, titles, lang="ru": {t: page for t in titles})
    monkeypatch.setattr(geo_context, "_wiki_full_text", lambda *a, **k: "")


def test_namesake_far_away_is_rejected(monkeypatch):
    crimea = WikiPage(title="Севастопольская бухта", text="Бухта в Крыму.", coords=(44.62, 33.54))
    _patch_wiki(monkeypatch, "Севастопольская бухта", crimea)
    nearby = [NearbyObject(name="бухта Севастопольская", kind="залив", lat=43.0, lon=131.8)]
    rejected = []
    errors = []
    articles = geo_context.fetch_wiki(None, make_position(start="", finish=""), nearby, "",
                                      rejected=rejected, errors=errors)
    assert articles == []
    assert rejected and "км от пловца" in rejected[0][1]
    assert errors == []


def test_region_article_far_away_is_rejected(monkeypatch):
    far = WikiPage(title="Далёкий край", text="Где-то далеко.", coords=(55.75, 37.6))
    _patch_wiki(monkeypatch, "Далёкий край", far)
    rejected = []
    articles = geo_context.fetch_wiki(None, make_position(start="", finish=""), [], "Далёкий край, Россия",
                                      rejected=rejected)
    assert articles == []
    assert "по региону" in rejected[0][1]


def test_wiki_failure_is_reported(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Search is currently too busy")
    _patch_wiki(monkeypatch, None, None)
    monkeypatch.setattr(geo_context, "_wiki_geosearch", boom)
    errors = []
    geo_context.fetch_wiki(None, make_position(start="", finish=""), [], "", errors=errors)
    assert errors


def test_context_json_roundtrip_and_completeness():
    context = GeoContext(
        region="Приморский край", sea="Японское море", depth_m=76,
        nearby=[NearbyObject(name="Русский", kind="остров", lat=43.0, lon=131.8, bbox=[42.9, 131.7, 43.0, 131.9])],
        wiki=[WikiArticle(title="Русский (остров)", text="…", source=geo_context.SOURCE_OSM,
                          coords=[43.0, 131.8], osm_label="остров Русский")],
    )
    restored = GeoContext.from_json(context.to_json())
    assert restored == context
    assert restored.is_complete() and restored.is_usable()
    assert not GeoContext(sea="Японское море", failed=[geo_context.FAIL_OVERPASS]).is_usable()
    assert GeoContext(sea="Японское море", failed=[geo_context.FAIL_WIKI]).is_usable()
    assert not GeoContext().is_usable()


def test_select_articles_skips_used():
    articles = [WikiArticle(title=f"Статья {i}", text="", source=geo_context.SOURCE_SEARCH) for i in range(5)]
    context = GeoContext(wiki=articles)
    selected = geo_context.select_articles(context, {"Статья 0", "Статья 2"})
    assert [a.title for a in selected] == ["Статья 1", "Статья 3", "Статья 4"]
    assert geo_context.select_articles(context, {a.title for a in articles}) == []


def test_pick_sea_areas():
    records = [
        {"MRGID": 1903, "placeType": "Ocean", "preferredGazetteerName": "Pacific Ocean"},
        {"MRGID": 1908, "placeType": "IHO Sea Area", "preferredGazetteerName": "North Pacific Ocean"},
        {"MRGID": 4307, "placeType": "IHO Sea Area", "preferredGazetteerName": "Japan Sea/East Sea"},
        {"MRGID": 4307, "placeType": "IHO Sea Area", "preferredGazetteerName": "Sea of Japan"},
        {"MRGID": 5, "placeType": "EEZ", "preferredGazetteerName": "Russian EEZ"},
    ]
    assert geo_context._pick_sea_areas(records) == ((4307, "Japan Sea/East Sea"), (1903, "Pacific Ocean"))
    open_ocean = [{"MRGID": 1912, "placeType": "IHO Sea Area", "preferredGazetteerName": "North Atlantic Ocean"}]
    assert geo_context._pick_sea_areas(open_ocean) == ((1912, "North Atlantic Ocean"), None)


def test_describe_for_prompt_uses_geographic_remaining_distance():
    position = make_position()
    text = geo_context.describe_for_prompt(position, GeoContext(region="Приморский край", depth_m=40))
    assert "пройдено 10% отрезка" in text
    assert "до «Находка» осталось" in text and "км по прямой" in text
    assert "Глубина в точке: около 40 м" in text
    assert "общеизвест" not in text
