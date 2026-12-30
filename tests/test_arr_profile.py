"""The quality profile by name (user 2026-12-30)."""

import pytest

from lcars import arr_profile, config


class Arr:
    asked = 0

    def quality_profiles(self):
        self.asked += 1
        return [{"id": 9, "name": "[Anime] Remux-1080p"}, {"id": 10, "name": "Regular Quality"}]


def test_a_profile_is_found_by_its_name_whatever_its_number():
    assert arr_profile.profile_id(Arr(), " regular quality", 7, "Radarr") == 10


def test_a_number_alone_is_used_as_it_is():
    arr = Arr()
    assert (arr_profile.profile_id(arr, None, 7, "Radarr"), arr.asked) == (7, 0)
    assert arr_profile.profile_id(arr, None, None, "Radarr") is None


def test_a_missing_one_is_named_with_those_that_exist():
    with pytest.raises(arr_profile.ProfileError, match='"HD".*Anime.*Regular Quality'):
        arr_profile.profile_id(Arr(), "HD", 7, "Radarr")


def test_the_names_are_read_from_the_settings(tmp_path):
    ini = tmp_path / "lcars.ini"
    ini.write_text("[lcars]\nsonarr_anime_quality_profile = [Anime] Remux-1080p\n"
                   "radarr_quality_profile = Regular Quality\nradarr_quality_profile_id = 7\n")
    cfg = config.load_config(ini)
    assert cfg.sonarr_anime_quality_profile == "[Anime] Remux-1080p"
    assert (cfg.radarr_quality_profile, cfg.radarr_quality_profile_id) == ("Regular Quality", 7)
    assert cfg.sonarr_tv_quality_profile is None
