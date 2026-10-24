"""Publish synthetic evidence, including malformed inputs used by reader tests."""
import uuid
from app.services.video_size_publication import encode, digest


def publish(active, value):
    (active.parent / 'generations').mkdir(parents=True, exist_ok=True)
    generation = str(uuid.uuid4())
    times = {entry['ref']:{'observed_at':value['observed_at'], 'expires_at':value['expires_at']} for entry in value['entries']}
    value = {**value, 'entry_times':value.get('entry_times',times)}
    raw = encode({'schema':1,'generation':generation,'evidence':value,'relay':{**value,'enabled':True}})
    (active.parent/'generations'/(generation+'.json')).write_bytes(raw)
    active.write_bytes(encode({'schema':1,'kind':'video-size-generation-pointer','generation':generation,'bundle_sha256':digest(raw)}))
    return active
