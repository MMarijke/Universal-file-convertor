from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fileconv.cli import main


@pytest.fixture(autouse=True)
def cli_env(monkeypatch, tmp_path):
    monkeypatch.setenv("FILECONV_WORK_DIR", str(tmp_path / "work"))


def test_convert_prints_only_the_path_on_stdout(csv_file, capsys):
    assert main(["convert", str(csv_file), "-t", "json"]) == 0
    out, err = capsys.readouterr()
    assert out.strip() == str(csv_file.with_suffix(".json"))
    assert json.loads(csv_file.with_suffix(".json").read_text())[0]["name"] == "Ann"
    assert "→ json" in err


def test_quiet_silences_progress(csv_file, capsys):
    assert main(["convert", str(csv_file), "-t", "json", "-q"]) == 0
    assert capsys.readouterr().err == ""


def test_refuses_to_overwrite_without_force(csv_file, capsys):
    assert main(["convert", str(csv_file), "-t", "json", "-q"]) == 0
    assert main(["convert", str(csv_file), "-t", "json", "-q"]) == 1
    assert "exists" in capsys.readouterr().err
    assert main(["convert", str(csv_file), "-t", "json", "-q", "-f"]) == 0


def test_output_file_and_directory(csv_file, tmp_path, capsys):
    target = tmp_path / "custom.json"
    assert main(["convert", str(csv_file), "-t", "json", "-o", str(target), "-q"]) == 0
    assert target.exists()
    outdir = tmp_path / "outdir"
    assert main(["convert", str(csv_file), "-t", "json", "-d", str(outdir), "-q"]) == 0
    assert (outdir / "people.json").exists()


def test_options_and_multiple_inputs_with_partial_failure(csv_file, json_file, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    code = main(["convert", str(csv_file), str(bad), "-t", "csv", "-d", str(tmp_path / "o"), "-q", "-O", "indent=0"])
    # people.csv -> csv is impossible, bad.json is corrupt: both fail but the run continues
    assert code == 1
    err = capsys.readouterr().err
    assert "people.csv" in err and "bad.json" in err
    assert main(["convert", str(csv_file), "-t", "json", "-O", "indent=0", "-q", "-f"]) == 0
    assert csv_file.with_suffix(".json").read_text().count("\n") == 1


def test_multiple_inputs_need_directory_output(csv_file, json_file, tmp_path, capsys):
    assert main(["convert", str(csv_file), str(json_file), "-t", "json", "-o", str(tmp_path / "x.json")]) == 2


def test_usage_errors(csv_file, capsys):
    assert main(["convert", str(csv_file), "-t", "json", "-O", "oops"]) == 2
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(csv_file)])  # missing -t
    assert exc.value.code == 2


def test_json_report(csv_file, tmp_path, capsys):
    assert main(["convert", str(csv_file), "-t", "json", "--json", "-q"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report[0]["ok"] is True and report[0]["output"].endswith("people.json")


def test_json_report_includes_errors(tmp_path, capsys):
    missing = tmp_path / "nope.csv"
    assert main(["convert", str(missing), "-t", "json", "--json", "-q"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report[0]["ok"] is False and "not found" in report[0]["error"]["message"]


def test_validation_errors_have_codes(tmp_path, capsys):
    p = tmp_path / "x.csv"
    p.write_text("a\n1\n")
    assert main(["convert", str(p), "-t", "png", "-q"]) == 1
    assert "no_conversion_path" in capsys.readouterr().err


def test_formats_and_plan(capsys):
    assert main(["formats", "csv"]) == 0
    out = capsys.readouterr().out
    assert "json" in out and "png" not in out
    assert main(["formats", "--json"]) == 0
    assert any(r["source"] == "md" and r["target"] == "pdf" for r in json.loads(capsys.readouterr().out))
    assert main(["plan", "md", "docx"]) == 0
    out = capsys.readouterr().out
    assert "1." in out and "2." in out and "Options" in out
    assert main(["plan", "csv", "png"]) == 1


def test_runs_as_module_and_reports_version():
    r = subprocess.run([sys.executable, "-m", "fileconv", "--version"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("fileconv ")


def test_image_conversion_via_cli(make_image, tmp_path, capsys):
    assert main(["convert", str(make_image()), "-t", "webp", "-O", "quality=60", "-d", str(tmp_path / "w"), "-q"]) == 0
    assert capsys.readouterr().out.strip().endswith(".webp")


def test_unexpected_error_does_not_abort_the_batch(csv_file, tmp_path, monkeypatch, capsys):
    import fileconv.cli as cli

    real = cli.convert_file
    calls = []

    def flaky(path, *a, **kw):
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(path, *a, **kw)

    monkeypatch.setattr(cli, "convert_file", flaky)
    second = tmp_path / "second.csv"
    second.write_text("a\n1\n")
    assert main(["convert", str(csv_file), str(second), "-t", "json", "-q"]) == 1
    assert second.with_suffix(".json").exists()
    assert "unexpected error" in capsys.readouterr().err
