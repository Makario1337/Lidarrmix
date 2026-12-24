from lidarrmix.deezer import Deezer


def _deezer(responses):
    dz = Deezer.__new__(Deezer)  # skip session/DB setup; only search_albums is exercised
    calls = []

    def get(path, **params):
        calls.append(params)
        return responses.pop(0)

    dz.get = get
    return dz, calls


def test_search_falls_back_to_plain_query_when_field_search_is_empty():
    hit = {"album": {"id": 123456, "title": "Some Album: Part Two"}}
    dz, calls = _deezer([{"data": [], "total": 0}, {"data": [hit]}])
    assert dz.search_albums("Some Album Part Two", "Some Artist") == [hit]
    assert calls[0]["q"] == 'artist:"Some Artist" album:"Some Album Part Two"'
    assert calls[0]["strict"] == "on"
    assert calls[1]["q"] == "Some Artist Some Album Part Two"
    assert "strict" not in calls[1]


def test_search_no_fallback_when_field_search_hits():
    hit = {"album": {"id": 1, "title": "X"}}
    dz, calls = _deezer([{"data": [hit]}])
    assert dz.search_albums("X", None) == [hit]
    assert len(calls) == 1 and calls[0]["q"] == 'album:"X"'


def test_search_error_response_also_falls_back():
    dz, calls = _deezer([None, None])
    assert dz.search_albums("X", "Y") == []
    assert len(calls) == 2
