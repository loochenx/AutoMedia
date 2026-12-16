from dataclasses import asdict

from app.contracts.strm import redirect_signature
from app.services.filesystem_catalog.binding import register_binding
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.shadow import compare_strm_changes

KEY = b"test-only-catalog-shadow-key"


def write(root, show, episode, pick="test"):
    name = f"Show {{tmdb-{show}}}/Season 1/S01E{episode:02d}.strm"
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    sig = redirect_signature("/video.mkv", pick, "drive", KEY)
    path.write_text(f"http://nas/redirect?path=/video.mkv&pickcode={pick}&driveId=drive&sig={sig}")
    return name


def setup(root):
    binding = asdict(register_binding(root, initialize_marker=True, mount_confirmed=True))
    for series in range(1, 6):
        for n in range(1, 6):
            write(root, series, n)
    baseline = {x.path: x for x in FilesystemScanner(root, signing_key=KEY).scan().assets}
    return binding, baseline


def test_scoped_add_replace_delete_equals_full_and_preserves_unobserved(tmp_path):
    binding, baseline = setup(tmp_path)
    added = write(tmp_path, 1, 6)
    replaced = write(tmp_path, 1, 1, "other")
    removed = "Show {tmdb-1}/Season 1/S01E02.strm"
    (tmp_path / removed).unlink()
    result = compare_strm_changes(tmp_path, binding=binding, changes=[added, replaced, removed, added],
                                  baseline=baseline, signing_key=KEY, generation=lambda: (2, 11))
    assert (result.status, result.changed, result.scoped_reads, result.full_reads) == ("equivalent", 3, 2, 25)
    assert len(baseline) == 25 and removed in baseline


def test_unjournaled_change_never_pretends_to_match(tmp_path):
    binding, baseline = setup(tmp_path)
    changed = write(tmp_path, 1, 1, "tracked")
    write(tmp_path, 2, 2, "untracked")
    result = compare_strm_changes(tmp_path, binding=binding, changes=[changed], baseline=baseline,
                                  signing_key=KEY, generation=lambda: 1)
    assert result.status == "different" and result.mismatches == 1


def test_changed_generation_and_nfo_fall_back(tmp_path):
    binding, baseline = setup(tmp_path)
    changed = write(tmp_path, 1, 1, "changed")
    seq = iter((1, 2))
    result = compare_strm_changes(tmp_path, binding=binding, changes=[changed], baseline=baseline,
                                  signing_key=KEY, generation=lambda: next(seq))
    assert result.status == "fallback" and result.reason == "generation_changed"
    result = compare_strm_changes(tmp_path, binding=binding, changes=["Show {tmdb-1}/tvshow.nfo"],
                                  baseline=baseline, signing_key=KEY, generation=lambda: 2)
    assert result.reason == "unbounded_shadow_scope"


def test_root_binding_change_falls_back(tmp_path):
    binding, baseline = setup(tmp_path)
    changed = write(tmp_path, 1, 1, "changed")
    binding["inode"] += 1
    result = compare_strm_changes(tmp_path, binding=binding, changes=[changed], baseline=baseline,
                                  signing_key=KEY, generation=lambda: 1)
    assert result.status == "fallback" and result.reason == "root_binding_changed"
