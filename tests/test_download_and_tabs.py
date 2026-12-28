"""Download command and several websites as tabs."""

from src.agent.browser import split_sites
from src.config import load_config
from src.nlp.engine import NLPEngine
from src.vision.engine import VisionEngine
from src.workflows.service import WorkflowService

NLP = NLPEngine(load_config())


def test_download_command_keeps_file_name():
    parsed = NLP.parse("download PDC project.pdf")
    assert parsed.intent == "download_file"
    assert parsed.entities["file"].lower() == "pdc project.pdf"


def test_open_downloads_is_a_folder_not_a_download():
    assert NLP.parse("open downloads").intent == "open_file"


def test_many_websites_become_one_step():
    parsed = NLP.parse("open facebook, linkedin and youtube")
    assert len(parsed.steps) == 1
    assert parsed.entities["url"] == "facebook, linkedin, youtube"


def test_split_sites_keeps_a_single_url_whole():
    assert split_sites("facebook, linkedin") == ["facebook", "linkedin"]
    assert split_sites("https://x.com/a,b") == ["https://x.com/a,b"]


def _row(icons):
    import cv2
    import numpy as np

    img = np.full((200, 900, 3), 255, np.uint8)
    cv2.putText(img, "PDC project.pdf", (40, 108), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 2)
    for x in icons:
        cv2.circle(img, (x, 100), 12, (10, 40, 80), -1)
    return VisionEngine(load_config()).find_row_icons(40, 90, 190, 24, img)


def test_row_icon_is_found_on_the_right():
    (x, y, w, h), = _row([800])
    assert abs(x + w // 2 - 800) < 4 and abs(y + h // 2 - 100) < 4


def test_no_icon_or_two_icons_are_reported_as_they_are():
    assert _row([]) == []
    assert len(_row([700, 800])) == 2


def test_workflow_step_for_download():
    step = WorkflowService.task_to_step({"intent": "download_file", "target_element": "MPI.pdf"})
    assert step["entities"]["file"] == "MPI.pdf"
