"""Unit tests for gitsmith doctor (cli-hub status: ok|missing contract)."""

from __future__ import annotations

import json

from gitsmith import doctor


def test_doctor_ok_plain_and_json(capsys):
    assert doctor.run(as_json=False) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "status: ok"
    assert "stale" not in out

    assert doctor.run(as_json=True) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert "optional" in data


def test_doctor_missing_git(monkeypatch, capsys):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    assert doctor.run(as_json=True) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "missing"
    assert "git" in data["message"]
