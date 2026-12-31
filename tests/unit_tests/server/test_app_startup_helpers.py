# coding: utf-8
"""Startup helpers: gateway patch self-heal and feedback cron persistence path."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace


def test_ensure_mozi_gateway_patch_applies_without_name_error(tmp_path, monkeypatch):
    import jiuwenswarm.app as app

    web_dir = tmp_path / "agent_gateway" / "channel_manager" / "web"
    web_dir.mkdir(parents=True)
    target = web_dir / "web_connect.py"
    target.write_text(
        'def _reduce(event_name, msg):\n'
        '    if (\n'
        '            or event_name.startswith("designer.")\n'
        '            # webui.* frames carry target/root/revision/theme; the reduction to\n'
        '        True\n'
        '    ):\n'
        '                payload = {**msg.payload}\n'
        '                if "session_id" not in payload and msg.session_id:\n'
        '                    payload["session_id"] = msg.session_id\n',
        encoding="utf-8",
    )
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name, *args, **kwargs):
        if name == "agent_gateway":
            return SimpleNamespace(submodule_search_locations=[str(tmp_path / "agent_gateway")])
        return original_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    app._ensure_mozi_gateway_patch()
    text = target.read_text(encoding="utf-8")
    assert 'or event_name in {"chat.route", "session.quarantined"}' in text
    assert 'payload.pop("content", None)' in text


def test_feedback_cron_default_path_uses_active_gateway_cron_dir(tmp_path, monkeypatch):
    import jiuwenswarm.common.paths as paths
    from jiuwenswarm.gateway.cron.feedback_stats_cron import default_persist_path

    monkeypatch.setattr(paths, "get_cron_jobs_path", lambda: tmp_path / "cron_jobs.json")
    assert default_persist_path() == tmp_path / "feedback_stats_cron.json"
