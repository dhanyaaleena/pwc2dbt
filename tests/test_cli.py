import pytest

from pwc2dbt.cli import EXIT_BAD_INPUT, main


def test_help_exits_cleanly(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "convert" in capsys.readouterr().out


def test_convert_requires_out(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(tmp_path / "x.xml")])
    assert exc.value.code == 2  # argparse usage error


def test_convert_missing_file(tmp_path, capsys):
    assert main(["convert", str(tmp_path / "missing.xml"), "--out", str(tmp_path / "out")]) == EXIT_BAD_INPUT
    assert "not found" in capsys.readouterr().err
