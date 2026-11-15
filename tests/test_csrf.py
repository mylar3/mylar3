import pytest

from mylar import csrf, encrypted


@pytest.mark.unit
@pytest.mark.parametrize("method,path,headers,allowed", [
    # same-origin requests from Mylar's own pages
    ('GET', '/deleteSeries', {'Sec-Fetch-Site': 'same-origin', 'Sec-Fetch-Mode': 'cors'}, True),
    ('POST', '/configUpdate', {'Sec-Fetch-Site': 'same-origin'}, True),
    # typed into the address bar / bookmark
    ('GET', '/deleteSeries', {'Sec-Fetch-Site': 'none', 'Sec-Fetch-Mode': 'navigate'}, True),
    # non-browser clients (curl, scripts)
    ('GET', '/deleteSeries', {}, True),
    # another site embedding or redirecting to a destructive action
    ('GET', '/deleteSeries', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'no-cors'}, False),
    ('GET', '/deleteSeries', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, False),
    ('GET', '/deleteSeries', {'Sec-Fetch-Site': 'same-site', 'Sec-Fetch-Mode': 'no-cors'}, False),
    ('POST', '/home', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, False),
    # dashboard links to read-only landing pages
    ('GET', '/home', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, True),
    ('GET', '/', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, True),
    ('GET', '/home', {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'no-cors'}, False),
    # fallback for browsers without Fetch Metadata
    ('GET', '/deleteSeries', {'Host': 'mylar:8090', 'Referer': 'http://mylar:8090/home'}, True),
    ('GET', '/deleteSeries', {'Host': 'mylar:8090', 'Referer': 'http://evil.example/'}, False),
    ('GET', '/deleteSeries', {'Host': '10.0.0.2:8090', 'X-Forwarded-Host': 'comics.example.com', 'Origin': 'https://comics.example.com'}, True),
    ('GET', '/deleteSeries', {'Host': 'mylar:8090', 'Origin': 'null'}, False),
    ('GET', '/home', {'Host': 'mylar:8090', 'Referer': 'http://dashboard.example/'}, True),
])
def test_csrf_is_allowed(method, path, headers, allowed):
    assert csrf.is_allowed(method, path, headers) is allowed


@pytest.mark.unit
@pytest.mark.parametrize("supplied,expected,result", [
    ('abc', 'abc', True), ('abc', 'abd', False), ('abc', None, False), (None, 'abc', False), ('', '', True), ('é', 'é', True),
])
def test_secret_matches(supplied, expected, result):
    assert encrypted.secret_matches(supplied, expected) is result
