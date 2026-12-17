from dataclasses import replace

from app.application.transfer_recovery import historical_pack_member
from app.contracts.episode_identity import SourceClaim
from app.contracts.episode_source import ObservedFileMatch, OriginalFileObservation


def test_read_only_historical_pack_file_reuse_never_guesses_an_episode():
    original = SourceClaim("series","source","a"*64,(1,2,3),1)
    current = replace(original,episodes=(2,))
    matches = [
        ObservedFileMatch(OriginalFileObservation(f"file-{n}",f"work.S01E{n:02}.mkv",100),
                          (f"episode-{n}",),"resolved","resolved")
        for n in (1,2,3)
    ]
    assert historical_pack_member(original,current,matches,"episode-2").file_id=="file-2"
    assert historical_pack_member(original,replace(current,episodes=(4,)),matches,"episode-2") is None
    assert historical_pack_member(original,replace(current,season=2),matches,"episode-2") is None
    duplicate = replace(matches[1],file=replace(matches[1].file,file_id="another"))
    assert historical_pack_member(original,current,[*matches,duplicate],"episode-2") is None
    unresolved = replace(matches[2],state="ambiguous",reason="unknown_numbering")
    assert historical_pack_member(original,current,[*matches[:2],unresolved],"episode-2") is None
    weak = replace(matches[1],file=replace(matches[1].file,size=None))
    assert historical_pack_member(original,current,[matches[0],weak,matches[2]],"episode-2") is None


def test_shared_or_changed_historical_directory_is_not_batch_provenance():
    import json
    from app.application.acquisition import batch_path
    from app.application.transfer_recovery import isolated_historical_pack

    old = dict(id="old",drive_id="d",target_dir="/incoming/demo",provider_target_cid="42",
               submitted_at="2026-12-15T09:00:00+00:00")
    manifest = [dict(name="work.S01E01.mkv",size=100),dict(name="work.S01E02.mkv",size=101)]
    binding = dict(transfer_id="old",drive_id="d",work_root=old["target_dir"],cid="42",
                   path=batch_path(old["target_dir"],old["id"]),
                   expected_json=json.dumps([(f["name"],f["size"]) for f in manifest]),
                   created_at="2026-12-15T08:30:00+00:00")
    assert isolated_historical_pack(binding, old, manifest)
    assert not isolated_historical_pack({**binding,"path":old["target_dir"]},old,manifest)
    assert not isolated_historical_pack({**binding,"cid":"43"},old,manifest)
    assert not isolated_historical_pack({**binding,"created_at":"2026-12-15T09:01:00+00:00"},old,manifest)
    assert not isolated_historical_pack(binding,old,[*manifest,dict(name="unrelated.mkv",size=100)])
