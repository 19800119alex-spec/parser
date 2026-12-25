from pathlib import Path

import pytest

from app.auth import authenticate_local
from app.config import _load_webdav_credentials


def test_parser_pass_keeps_first_line_for_webdav_and_reads_groups(tmp_path: Path):
    secret = tmp_path / "parser.pass"
    secret.write_text(
        "webdav_login webdav_password\n"
        "rasp_wr: admin secret1\n"
        "rasp_stud: editor secret2\n",
        encoding="utf-8",
    )

    assert _load_webdav_credentials(secret) == ("webdav_login", "webdav_password")
    assert authenticate_local("editor", "secret2", str(secret)) == ["rasp_stud"]
    assert authenticate_local("admin", "secret1", str(secret)) == ["rasp_wr"]


def test_local_user_can_belong_to_multiple_groups(tmp_path: Path):
    secret = tmp_path / "parser.pass"
    secret.write_text(
        "webdav_login webdav_password\n"
        "rasp_wr: shared secret\n"
        "rasp_stud: shared secret\n",
        encoding="utf-8",
    )

    assert authenticate_local("SHARED", "secret", str(secret)) == ["rasp_stud", "rasp_wr"]


def test_local_auth_rejects_wrong_password_and_webdav_account(tmp_path: Path):
    secret = tmp_path / "parser.pass"
    secret.write_text(
        "webdav_login webdav_password\n"
        "rasp_stud: editor secret2\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        authenticate_local("editor", "wrong", str(secret))
    with pytest.raises(ValueError):
        authenticate_local("webdav_login", "webdav_password", str(secret))


def test_webdav_reader_ignores_group_entries(tmp_path: Path):
    secret = tmp_path / "parser.pass"
    secret.write_text(
        "webdav_login webdav_password\n"
        "rasp_wr: admin secret1\n"
        "rasp_stud: editor secret2\n",
        encoding="utf-8",
    )

    assert _load_webdav_credentials(secret) == ("webdav_login", "webdav_password")
