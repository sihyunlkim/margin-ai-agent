import os

from margin.envfile import load_env


def test_load_env_reads_pairs_without_overriding(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# 주석\n\nMARGIN_T_A=sk-ant-123\nexport MARGIN_T_B="quoted"\nMARGIN_T_C=from-file\n', encoding="utf-8")
    monkeypatch.delenv("MARGIN_T_A", raising=False)
    monkeypatch.delenv("MARGIN_T_B", raising=False)
    monkeypatch.setenv("MARGIN_T_C", "from-shell")
    loaded = load_env(f)
    assert os.environ["MARGIN_T_A"] == "sk-ant-123"
    assert os.environ["MARGIN_T_B"] == "quoted"
    assert os.environ["MARGIN_T_C"] == "from-shell"   # 셸 값이 우선
    assert sorted(loaded) == ["MARGIN_T_A", "MARGIN_T_B"]
    for k in loaded:
        monkeypatch.delenv(k)


def test_missing_env_file_is_fine(tmp_path):
    assert load_env(tmp_path / "nope") == []
