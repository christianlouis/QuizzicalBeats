"""Tests for the 192k/128k copies of round MP3s used for mail delivery."""
import json
import shutil
import subprocess

import pytest

from musicround.helpers import mp3_variants

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture
def master(tmp_path):
    path = tmp_path / "master.mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anoisesrc=d=20:c=pink", "-ac", "2", "-ar", "44100", "-b:a", "320k", str(path)],
                   check=True)
    return path.read_bytes()


@pytest.fixture(autouse=True)
def filesystem_store(app, tmp_path):
    app.config.update(ROUND_ARTIFACT_STORAGE_BACKEND="filesystem", ROUND_MP3_DIR=str(tmp_path / "mp3"))


def test_build_variants_stores_smaller_copies(app, master):
    sizes = mp3_variants.build_variants(7, master)
    assert set(sizes) == {192, 128}
    assert len(master) > sizes[192] > sizes[128]
    assert mp3_variants.variant_bytes(7, 128) == mp3_variants._load_variant(7, 128)


def test_best_for_budget_picks_highest_quality_that_fits(app, master):
    mp3_variants.build_variants(7, master)
    small = len(mp3_variants.variant_bytes(7, 128))
    mid = len(mp3_variants.variant_bytes(7, 192))
    assert mp3_variants.best_for_budget(7, len(master), master=master)[0] == 320
    assert mp3_variants.best_for_budget(7, mid, master=master)[0] == 192
    assert mp3_variants.best_for_budget(7, small, master=master)[0] == 128
    # Nothing fits: the smallest copy is returned and the mail links it.
    assert mp3_variants.best_for_budget(7, 10, master=master)[0] == 128


def test_missing_copy_is_rebuilt_on_demand(app, master):
    assert mp3_variants._load_variant(8, 192) is None
    data = mp3_variants.variant_bytes(8, 192, master=master)
    assert data and mp3_variants._load_variant(8, 192) == data


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed")
def test_ipad_copy_is_one_complete_aac_lc_track(master, tmp_path):
    """Verify the real FFmpeg output, including play time and fast-start layout."""
    data = mp3_variants.m4a_bytes(master)
    path = tmp_path / "round.m4a"
    path.write_bytes(data)
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True,
    )
    info = json.loads(result.stdout)
    track, = info["streams"]
    assert track["codec_name"] == "aac"
    assert track["profile"] == "LC"
    assert track["sample_rate"] == "44100"
    assert track["channels"] == 2
    assert float(track["duration"]) == pytest.approx(20, abs=0.1)
    assert data.index(b"moov") < data.index(b"mdat")
