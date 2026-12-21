"""The room detector on the two real evacuation-plan photos.

Truth is hand-traced (tests/fixtures/floor-plans/truth.json). The editor
shows drafts for a person to fix, so wrong boxes cost more than missed ones.
"""

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from app import floor_plan_detect as detect

FIXTURES = Path(__file__).parent / "fixtures" / "floor-plans"
TRUTH = json.loads((FIXTURES / "truth.json").read_text(encoding="utf-8"))


def on_plan(photo, tilt=None, sign=True):
    """The squared-up plan and the traced shapes moved onto it.

    tilt: corner offsets (fractions of width/height) for a photo taken at an
    angle, made by warping the real one. sign: whether the sign's edge must
    be found (a photo taken close up has none).
    """
    image = detect.decode((FIXTURES / photo).read_bytes())
    before = np.eye(3)
    if tilt is not None:
        height, width = image.shape[:2]
        corners = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
        moved = np.float32(corners + np.float32(tilt) * [width, height])
        before = cv2.getPerspectiveTransform(corners, moved)
        image = cv2.warpPerspective(
            image, before, (width, height), borderValue=(70, 70, 70)
        )
    flat, matrix, found = detect.flatten(image)
    assert found or not sign, f"{photo}: sign not found"
    shapes = []
    for shape in TRUTH["photos"][photo]:
        x, y, w, h = shape["box"]
        corners = np.float32([[x, y], [x + w, y], [x + w, y + h], [x, y + h]])
        moved = cv2.perspectiveTransform(
            corners.reshape(-1, 1, 2), matrix @ before
        )
        shapes.append({**shape, "quad": moved.reshape(4, 2)})
    return flat, shapes


def within(inner, outer):
    """Share of inner's area that lies inside outer."""
    inner, outer = np.float32(inner), np.float32(outer)
    low = np.floor(np.vstack([inner, outer]).min(0))
    high = np.ceil(np.vstack([inner, outer]).max(0))
    size = tuple(int(v) + 1 for v in (high - low)[::-1])
    first, second = np.zeros(size, np.uint8), np.zeros(size, np.uint8)
    cv2.fillPoly(first, [np.int32(inner - low)], 1)
    cv2.fillPoly(second, [np.int32(outer - low)], 1)
    return np.logical_and(first, second).sum() / max(1, first.sum())


def drafts(flat, shapes):
    """(rooms matched, rooms to find, boxes on no traced shape)."""
    found = detect.detect_rooms(flat)
    enclosed = [s for s in shapes if s["enclosed"]]
    matched = [
        s for s in enclosed if any(iou(s["quad"], q) >= 0.5 for q in found)
    ]
    # Truth sometimes traces neighbours as one shape (two W.C. drawn as one
    # "WC"): a box lying within a traced room is a part of it, not made up.
    wrong = [
        q
        for q in found
        if not any(
            iou(s["quad"], q) >= 0.3
            or (s["enclosed"] and within(q, s["quad"]) >= 0.8)
            for s in shapes
        )
    ]
    return len(matched), len(enclosed), len(wrong)


def iou(a, b):
    a, b = np.float32(a), np.float32(b)
    low = np.floor(np.vstack([a, b]).min(0))
    high = np.ceil(np.vstack([a, b]).max(0))
    size = tuple(int(v) + 1 for v in (high - low)[::-1])
    first, second = np.zeros(size, np.uint8), np.zeros(size, np.uint8)
    cv2.fillPoly(first, [np.int32(a - low)], 1)
    cv2.fillPoly(second, [np.int32(b - low)], 1)
    union = np.logical_or(first, second).sum()
    return np.logical_and(first, second).sum() / union if union else 0.0


@pytest.mark.parametrize("photo", ["eng2a-2f.jpg", "ecg-1f.jpg"])
def test_drafts_rooms_without_inventing_any(photo):
    matched, total, wrong = drafts(*on_plan(photo))
    assert wrong == 0, f"{photo}: {wrong} box(es) on no traced shape"
    assert matched / total >= 0.65, f"{photo}: found {matched}/{total}"


@pytest.mark.parametrize("photo", ["eng2a-2f.jpg", "ecg-1f.jpg"])
@pytest.mark.parametrize(
    "tilt",
    [
        [[0.06, 0], [-0.06, 0], [0, 0], [0, 0]],  # camera below the sign
        [[0, 0.05], [0, 0], [0, 0], [0, -0.05]],  # camera to the right
    ],
)
def test_squares_up_a_photo_taken_at_an_angle(photo, tilt):
    matched, total, wrong = drafts(*on_plan(photo, tilt))
    assert wrong == 0, f"{photo}: {wrong} box(es) on no traced shape"
    assert matched / total >= 0.5, f"{photo}: found {matched}/{total}"


def test_grab_returns_the_clicked_room():
    flat, shapes = on_plan("eng2a-2f.jpg")
    room = next(s for s in shapes if s["label"] == "203")
    centre = room["quad"].mean(0)
    grabbed = detect.grab(flat, *centre)
    assert grabbed is not None
    assert iou(room["quad"], grabbed) >= 0.7


# Each kind of sign: the old drawn one, and the newer printed one with thin
# grey lines on speckled board (taken close up, so no sign edge).
GRAB_PHOTOS = ["eng2a-2f.jpg", "ecg-1f.jpg", "ecg-4f.jpg"]


@pytest.mark.parametrize("photo", GRAB_PHOTOS)
def test_grab_finds_each_room_clicked_where_its_number_is(photo):
    flat, shapes = on_plan(photo, sign=False)
    rooms = [s for s in shapes if s["kind"] == "room" and s["enclosed"]]
    missed = []
    for room in rooms:
        grabbed = detect.grab(flat, *room["quad"].mean(0))
        if grabbed is None or iou(room["quad"], grabbed) < 0.5:
            missed.append(room["label"])
    # 212A and 212B on eng2a-2f share one drawn room: grabbed as one.
    assert len(missed) <= 2, f"{photo}: missed {missed}"


@pytest.mark.parametrize("photo", GRAB_PHOTOS)
def test_grab_gives_a_room_or_nothing_never_a_sliver(photo):
    flat, _ = on_plan(photo, sign=False)
    height, width = flat.shape[:2]
    step = width // 12
    for y in range(step // 2, height, step):
        for x in range(step // 2, width, step):
            grabbed = detect.grab(flat, x, y)
            if grabbed is None:
                continue
            (x0, y0), _, (x1, y1), _ = grabbed
            w, h = x1 - x0, y1 - y0
            assert w * h >= detect.PARAMS["amin"] * width * height, (x, y)
            assert max(w, h) <= detect.PARAMS["max_aspect"] * min(w, h), (x, y)


def test_grab_outside_the_plan_finds_nothing():
    flat, _ = on_plan("eng2a-2f.jpg")
    height, width = flat.shape[:2]
    assert detect.grab(flat, width + 5, 10) is None
    assert detect.grab(flat, -1, 10) is None


def test_rejects_what_is_not_a_photo():
    with pytest.raises(detect.PhotoError):
        detect.decode(b"<svg onload=alert(1)>")
    with pytest.raises(detect.PhotoError):
        detect.decode(b"\xff\xd8\xff" + bytes(100))  # JPEG header, no image
    ok, tiny = cv2.imencode(".png", np.zeros((50, 50, 3), np.uint8))
    with pytest.raises(detect.PhotoError, match="太小"):
        detect.decode(tiny.tobytes())


def test_line_art_keeps_the_drawing_and_drops_the_paper():
    flat, shapes = on_plan("eng2a-2f.jpg")
    art = cv2.imdecode(
        np.frombuffer(detect.line_art(flat), np.uint8), cv2.IMREAD_UNCHANGED
    )
    assert art.shape == (*flat.shape[:2], 4)
    ink = art[..., 3] > 0
    assert 0.02 < ink.mean() < 0.3  # lines and text, not the whole sheet
    # Room 203 as detected sits on its walls: the solid ones (the wall it
    # shares with 201, the outer wall) are drawn whole; its middle is paper.
    room = next(s for s in shapes if s["label"] == "203")
    found = max(detect.detect_rooms(flat), key=lambda q: iou(room["quad"], q))
    (x0, y0), _, (x1, y1), _ = np.int32(found)
    assert ink[y0:y1, x0 - 8 : x0 + 1].any(axis=1).mean() > 0.95
    assert ink[y1 : y1 + 9, x0:x1].any(axis=0).mean() > 0.95
    middle = ink[(y0 + y1) // 2 - 10 : (y0 + y1) // 2 + 10, x0 + 10 : x0 + 40]
    assert middle.mean() < 0.05


def test_crop_png_cuts_whole_pixels_inside_the_image():
    flat, _ = on_plan("eng2a-2f.jpg")
    art = detect.line_art(flat)
    crop = cv2.imdecode(
        np.frombuffer(detect.crop_png(art, [10, 20, 300, 200]), np.uint8),
        cv2.IMREAD_UNCHANGED,
    )
    assert crop.shape[:2] == (200, 300)
    height, width = flat.shape[:2]
    edge = cv2.imdecode(
        np.frombuffer(
            detect.crop_png(art, [width - 50, 0, 500, 100]), np.uint8
        ),
        cv2.IMREAD_UNCHANGED,
    )
    assert edge.shape[:2] == (100, 50)
    with pytest.raises(detect.PhotoError):
        detect.crop_png(art, [width + 10, 0, 50, 50])


@pytest.mark.parametrize("photo", ["eng2a-2f.jpg", "ecg-1f.jpg"])
def test_suggests_a_crop_around_the_building(photo):
    flat, shapes = on_plan(photo)
    x, y, w, h = detect.building_extent(flat)
    height, width = flat.shape[:2]
    # Every traced room is inside it ...
    for shape in shapes:
        if shape["enclosed"]:
            (x0, y0), _, (x1, y1), _ = shape["quad"]
            assert x - 2 <= x0 and x1 <= x + w + 2, shape["label"]
            assert y - 2 <= y0 and y1 <= y + h + 2, shape["label"]
    # ... but the legend and title block below are not.
    assert w * h < 0.75 * width * height
    assert y + h < 0.9 * height


@pytest.mark.parametrize(
    "photo",
    # eng2a-1f: glare breaks the walls up and the bold "1F平面圖" title is
    # the largest drawing left; ecg-4f: taken close up.
    ["ecg-4f.jpg", "eng2a-1f.jpg"],
)
def test_suggests_no_crop_rather_than_one_cutting_rooms_off(photo):
    flat, shapes = on_plan(photo, sign=False)
    extent = detect.building_extent(flat)
    if extent is None:
        return  # the editor shows the whole photo
    x, y, w, h = extent
    for shape in shapes:
        (x0, y0), _, (x1, y1), _ = shape["quad"]
        assert x - 2 <= x0 and x1 <= x + w + 2, shape["label"]
        assert y - 2 <= y0 and y1 <= y + h + 2, shape["label"]


def test_never_takes_the_building_outline_for_the_sign():
    # ecg-2f: the board's own edge is not found, but the building's outer
    # wall is a big pale rectangle too; cutting along it lost the top rooms.
    flat, shapes = on_plan("ecg-2f.jpg", sign=False)
    height, width = flat.shape[:2]
    for shape in shapes:
        (x0, y0), _, (x1, y1), _ = shape["quad"]
        assert x0 >= 0 and y0 >= 0, shape["label"]
        assert x1 <= width and y1 <= height, shape["label"]


def sign_corners(image):
    """The sign's corners found in image, as fractions of its width."""
    flat, matrix, found = detect.flatten(image)
    assert found, "sign not found"
    height, width = flat.shape[:2]
    corners = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    back = cv2.perspectiveTransform(
        corners.reshape(-1, 1, 2), np.linalg.inv(matrix)
    )
    return back.reshape(4, 2) / image.shape[1]


def resaved(image, width, edge, quality):
    """image as a phone of that width took it, shrunk to edge and saved."""
    scale = width / image.shape[1]
    image = cv2.resize(
        image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
    )
    scale = min(1, edge / max(image.shape[:2]))
    image = cv2.resize(
        image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
    )
    ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return detect.decode(data.tobytes())


@pytest.mark.parametrize("photo", ["eng2a-2f.jpg", "ecg-1f.jpg"])
@pytest.mark.parametrize(
    "width, edge, quality",
    [
        (4032, 4032, 92),
        (4032, 3200, 90),
        (4032, 2560, 90),  # what the browser uploads
        (4032, 2048, 85),
        (3024, 2560, 90),
        (2212, 1600, 80),
    ],
)
def test_finds_the_same_sign_however_the_photo_was_resized(
    photo, width, edge, quality
):
    # A sign hung in a holder has two frames, the holder's and the printed
    # border; which one is found must not depend on noise or scaling.
    image = detect.decode((FIXTURES / photo).read_bytes())
    expected = sign_corners(image)
    found = sign_corners(resaved(image, width, edge, quality))
    assert np.abs(found - expected).max() < 0.01, np.round(
        (found - expected) * 100, 1
    )
