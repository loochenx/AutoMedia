from app.api_utils import public_poster_url, tmdb_poster_path


def test_public_poster_url_normalizes_known_sources():
    assert public_poster_url("/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg") == (
        "https://image.tmdb.org/t/p/w342/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"
    )
    assert public_poster_url("/api/v1/library/poster/server/item") is None
    assert public_poster_url("https://image.tmdb.org/t/p/w500/poster.jpg") == (
        "https://image.tmdb.org/t/p/w500/poster.jpg"
    )


def test_public_poster_url_rejects_unknown_or_unsafe_sources():
    assert public_poster_url(None) is None
    assert public_poster_url("") is None
    assert public_poster_url("/api/v1/settings") is None
    assert public_poster_url("/../secrets.json") is None
    assert public_poster_url("http://image.tmdb.org/t/p/w342/poster.jpg") is None
    assert public_poster_url("https://example.com/poster.jpg") is None
    assert public_poster_url("javascript:alert(1)") is None


def test_tmdb_poster_path_accepts_only_what_belongs_in_that_column():
    # subscription.poster_path 存的是 TMDB 相对路径；订阅接口曾把前端的展示 URL
    # 原样存了进去，于是 poster_path 指回那个本来就没有海报的 Emby 条目。
    assert tmdb_poster_path("/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg") == (
        "/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"
    )
    assert tmdb_poster_path("  /poster.jpg  ") == "/poster.jpg"
    assert tmdb_poster_path("/api/v1/library/poster/FnEmby/14943") is None
    assert tmdb_poster_path("https://image.tmdb.org/t/p/w342/poster.jpg") is None
    assert tmdb_poster_path("") is None
    assert tmdb_poster_path(None) is None
    assert tmdb_poster_path(123) is None


def test_camel_projection_preserves_nested_values_and_historical_key_rules():
    from app.api_utils import to_camel
    def legacy(value):
        if isinstance(value,dict):
            result={}
            for key,item in value.items():
                name=key.split('_')[0]+''.join(part.capitalize() for part in key.split('_')[1:])
                result['posterURL' if name=='posterUrl' else name]=legacy(item)
            return result
        if isinstance(value,list):return [legacy(item) for item in value]
        return value
    value={'poster_url':None,'alreadyCamel':False,'_leading_name':0,'UPPER_CASE':1,
           'nested_list':[{'posterUrl':'x','empty__part_':[],'counts_map':{'missing_candidate':2}}],
           ('long_'*100):{'unchanged_value':''}}
    assert to_camel(value)==legacy(value)
    assert value['poster_url'] is None and value['alreadyCamel'] is False


def test_camel_key_cache_is_bounded_and_does_not_retain_large_keys():
    from app.api_utils import _camel_key_cached,to_camel
    _camel_key_cached.cache_clear()
    to_camel({f'synthetic_key_{index}':index for index in range(2000)})
    assert _camel_key_cached.cache_info().currsize==1024
    before=_camel_key_cached.cache_info()
    assert to_camel({'large_'*100:None})=={'large'+('Large'*99):None}
    assert _camel_key_cached.cache_info()==before
