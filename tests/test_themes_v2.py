"""themes.json v2: topic assignments, grouped prompt block, validate_themes."""

import json
import logging
from pathlib import Path

import pytest

from crawler.ai import themes as themes_mod
from crawler.ai.themes import (
    THEME_ID_LIST,
    THEME_IDS,
    THEME_LABELS,
    THEME_TOPICS,
    THEMES_PROMPT_BLOCK,
    TOPIC_FALLBACK_THEME,
    build_themes_prompt_block,
    is_cross_topic,
    validate_themes,
)
from crawler.ai.topics import TOPIC_IDS, TOPICS_BY_ID

THEMES_JSON = Path(themes_mod.__file__).parent.parent / "config" / "themes.json"

V1_IDS = [
    "biomedical_ai", "neuroscience_ai", "robotics", "autonomous_vehicles", "nlp_llms",
    "computer_vision", "generative_ai", "ai_ethics", "ai_safety", "ai_policy",
    "climate_ai", "agriculture_ai", "education_ai", "materials_ai", "physics_ai",
    "hpc_systems", "ai_security", "ai_partnerships", "ai_funding", "ai_workforce",
    "explainable_ai", "general_ai",
]
AI_ONLY = [
    "biomedical_ai", "neuroscience_ai", "nlp_llms", "computer_vision", "generative_ai",
    "ai_ethics", "ai_safety", "climate_ai", "agriculture_ai", "education_ai",
    "materials_ai", "physics_ai", "ai_security", "explainable_ai", "general_ai",
]
CROSS = ["ai_policy", "hpc_systems", "ai_partnerships", "ai_funding", "ai_workforce"]
NEW = {
    "frontier_ai": ("Frontier AI & Superintelligence", ["ai"]),
    "embodied_ai": ("Embodied AI & Robot Learning", ["ai", "robotics"]),
    "quantum_computing": ("Quantum Computing Hardware & Error Correction", ["quantum"]),
    "quantum_algorithms": ("Quantum Algorithms, Software & Simulation", ["quantum"]),
    "quantum_networking": ("Quantum Networking & Communication", ["quantum"]),
    "quantum_sensing": ("Quantum Sensing & Metrology", ["quantum"]),
    "post_quantum_crypto": ("Post-Quantum Cryptography", ["quantum"]),
    "quantum_materials": ("Quantum Materials & Devices", ["quantum"]),
    "general_quantum": ("Quantum (general)", ["quantum"]),
    "medical_robotics": ("Medical & Assistive Robotics", ["robotics"]),
    "field_robotics": ("Field, Aerial & Space Robotics", ["robotics"]),
    "soft_robotics": ("Soft & Bio-inspired Robotics", ["robotics"]),
    "industrial_robotics": ("Industrial & Manufacturing Robotics", ["robotics"]),
    "human_robot_interaction": ("Human-Robot Interaction", ["robotics"]),
}


def test_themes_json_v2_shape():
    data = json.loads(THEMES_JSON.read_text())
    assert data["version"] == 2
    ids = [t["id"] for t in data["themes"]]
    assert len(ids) == 36 == len(set(ids))
    assert ids == THEME_ID_LIST and set(ids) == THEME_IDS
    for t in data["themes"]:
        assert {"id", "label", "description", "topics"} <= set(t), t["id"]
        assert t["description"].strip() and t["label"].strip()
        assert t["topics"] and set(t["topics"]) <= set(TOPIC_IDS), t["id"]
        assert len(t["topics"]) == len(set(t["topics"]))


def test_v1_ids_are_kept_in_order():
    assert THEME_ID_LIST[: len(V1_IDS)] == V1_IDS


def test_contract_topic_assignments():
    for tid in AI_ONLY:
        assert THEME_TOPICS[tid] == ["ai"], tid
    for tid in CROSS:
        assert sorted(THEME_TOPICS[tid]) == sorted(TOPIC_IDS), tid
        assert is_cross_topic(tid)
    assert THEME_TOPICS["robotics"] == ["robotics"]
    assert THEME_TOPICS["autonomous_vehicles"] == ["ai", "robotics"]
    for tid, (label, topics) in NEW.items():
        assert THEME_LABELS[tid] == label, tid
        assert THEME_TOPICS[tid] == topics, tid
    assert set(AI_ONLY) | set(CROSS) | {"robotics", "autonomous_vehicles"} | set(NEW) == THEME_IDS


def test_relabelled_and_narrowed_themes():
    assert THEME_LABELS["robotics"] == "Robotics (general)"
    assert THEME_LABELS["ai_policy"] == "Policy & Governance"
    data = {t["id"]: t for t in json.loads(THEMES_JSON.read_text())["themes"]}
    safety = data["ai_safety"]["description"]
    assert "red-teaming" in safety
    assert "tag both frontier_ai and ai_safety" in safety
    frontier = data["frontier_ai"]["description"]
    for phrase in ("AGI/ASI", "superintelligence", "existential risk", "Not routine applications"):
        assert phrase in frontier


def test_topic_fallback_themes_exist():
    assert TOPIC_FALLBACK_THEME == {
        "ai": "general_ai", "quantum": "general_quantum", "robotics": "robotics",
    }
    for tid, theme in TOPIC_FALLBACK_THEME.items():
        assert theme in THEME_IDS
        assert tid in THEME_TOPICS[theme]
        assert TOPICS_BY_ID[tid]["fallback_theme"] == theme


def _sections(block):
    out = {}
    for section in block.split("\n\n"):
        title, *lines = section.split("\n")
        out[title] = [line.split(":")[0].split(" ")[1] for line in lines]
    return out


def test_prompt_block_is_grouped():
    assert THEMES_PROMPT_BLOCK == build_themes_prompt_block()
    sections = _sections(THEMES_PROMPT_BLOCK)
    assert list(sections) == ["AI:", "Quantum:", "Robotics:", "Cross-topic (any topic):"]
    assert set(sections["AI:"]) == set(AI_ONLY) | {"frontier_ai"}
    assert set(sections["Quantum:"]) == {t for t, (_, tp) in NEW.items() if tp == ["quantum"]}
    assert {"robotics", "autonomous_vehicles", "embodied_ai", "medical_robotics"} <= set(sections["Robotics:"])
    assert set(sections["Cross-topic (any topic):"]) == set(CROSS)
    # Every theme listed exactly once
    listed = [tid for ids in sections.values() for tid in ids]
    assert sorted(listed) == sorted(THEME_IDS)
    assert "- embodied_ai [topics: ai+robotics]:" in THEMES_PROMPT_BLOCK


def test_validate_themes_one_arg_still_works():
    # backfill_themes.py calls the one-argument form
    assert validate_themes(["general_ai", "nonsense"]) == ["general_ai"]
    assert validate_themes("quantum_computing, robotics") == ["quantum_computing", "robotics"]
    assert validate_themes(None) == []
    assert validate_themes(42) == []


def test_validate_themes_keeps_frontier_first_under_cap():
    raw = ["nlp_llms", "generative_ai", "ai_ethics", "ai_safety", "ai_policy", "frontier_ai"]
    assert validate_themes(raw) == ["frontier_ai", "nlp_llms", "generative_ai", "ai_ethics", "ai_safety"]
    assert validate_themes(["ai_safety", "frontier_ai"], ["ai"]) == ["frontier_ai", "ai_safety"]


@pytest.mark.parametrize(
    "raw,topics,off",
    [
        (["robotics", "nlp_llms"], ["ai"], ["robotics"]),
        (["quantum_sensing", "medical_robotics"], ["robotics"], ["quantum_sensing"]),
    ],
)
def test_off_topic_themes_logged_not_dropped(caplog, raw, topics, off):
    caplog.set_level(logging.INFO, logger="crawler.ai.themes")
    assert validate_themes(raw, topics) == raw
    assert "Off-topic themes kept" in caplog.text
    assert str(off) in caplog.text


@pytest.mark.parametrize(
    "raw,topics",
    [
        (["ai_funding", "quantum_computing"], ["quantum"]),
        (["autonomous_vehicles"], ["robotics"]),
        (["autonomous_vehicles", "embodied_ai"], ["ai"]),
        (["hpc_systems"], ["robotics"]),
        (["nlp_llms"], None),
    ],
)
def test_on_topic_themes_not_logged(caplog, raw, topics):
    caplog.set_level(logging.INFO, logger="crawler.ai.themes")
    assert validate_themes(raw, topics) == raw
    assert "Off-topic" not in caplog.text
