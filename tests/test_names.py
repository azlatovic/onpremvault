"""File names for Linux and SMB/Windows."""

import pytest

from onpremvault.storage.names import MAX_NAME_BYTES, safe_name, safe_path, version_path


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Plan.docx", "Plan.docx"),
        ("Čaša šećera žđ.txt", "Čaša šećera žđ.txt"),
        ('a\\b/c:d*e?f"g<h>i|j', "a_b_c_d_e_f_g_h_i_j"),
        ("tab\tnew\nline\x00", "tab_new_line_"),
        ("  ends with dots.. ", "ends with dots"),
        ("", "_"),
        (".", "_"),
        ("..", "_"),
        ("con", "_con"),
        ("NUL.txt", "_NUL.txt"),
        ("console", "console"),
        (".versions", "_.versions"),
        (".Versions", "_.Versions"),
        (".tmp-1", "_.tmp-1"),
        ("bad\ud800surrogate", "bad_surrogate"),
        ("c\u030c", "č"),
    ],
)
def test_safe_name(name: str, expected: str) -> None:
    assert safe_name(name) == expected
    assert safe_name(expected) == expected


@pytest.mark.parametrize("name", ["č" * 200 + ".docx", "x" * 179 + "č", "a." + "b" * 300])
def test_long_names_are_cut_between_characters(name: str) -> None:
    result = safe_name(name)

    assert MAX_NAME_BYTES - 3 <= len(result.encode()) <= MAX_NAME_BYTES
    assert "\ufffd" not in result
    assert result.endswith(".docx") == name.endswith(".docx")
    assert safe_name(result) == result


def test_path_cannot_leave_the_folder() -> None:
    assert safe_path("../../etc/passwd") == "_/_/etc/passwd"
    assert safe_path("/etc//x") == "_/etc/_/x"


def test_version_path() -> None:
    sha256 = "0123456789abcdef"
    assert (
        version_path("a/b/Plan.v2.docx", "2026-12-22_0030", sha256)
        == "a/b/.versions/Plan.v2.2026-12-22_0030.0123456789ab.docx"
    )
    assert version_path("README", "2026-12-22_0030-02", sha256) == (
        ".versions/README.2026-12-22_0030-02.0123456789ab"
    )
    longest = version_path("x" * MAX_NAME_BYTES, "2026-12-22_0030-02", sha256)
    assert len(longest.rpartition("/")[2]) <= 255
