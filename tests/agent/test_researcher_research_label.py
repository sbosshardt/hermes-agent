"""Telegram progress for the local research handoff should not show the raw tool name."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_researcher_research_progress_reads_as_researching_the_query():
    from agent import display

    assert Path(display.__file__).resolve().is_relative_to(ROOT)
    display.set_friendly_tool_labels(True)
    preview = display.build_tool_preview(
        "researcher_research", {"query": "astro theme layouts", "tier": "standard"}
    )
    verb = display.get_tool_verb("researcher_research")
    connector = display.tool_verb_connector("researcher_research")
    assert verb == "Researching"
    assert connector == " "
    assert preview == "astro theme layouts"
    assert f"{verb}{connector}{preview}" == "Researching astro theme layouts"
    assert not display.verb_drops_preview("researcher_research")
