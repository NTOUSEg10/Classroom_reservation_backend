"""Find the rooms on a photo of a wall-mounted evacuation plan.

The admin floor-plan editor starts from a phone photo: ``prepare`` squares the
sign up (perspective) and proposes room rectangles; ``grab`` finds the one
room around a clicked point. Everything is drafted for a person to correct.

``grab`` was tuned apart (SE_project/原型_地圖/tune/grab), on clicks at each
room's number on those photos and on the newer printed signs (ECG 2F-9F,
B1), whose thin grey lines on speckled board ``open_space`` breaks into
slivers.

Parameters were tuned on augmented copies (exposure, glare, blur, tilt, ...)
of the INS/EE2 2F and ECG 1F photos, preferring few wrong boxes over many
found ones (SE_project/原型_地圖/tune). Pixel sizes below assume the
working scale that ``prepare`` produces, so plan coordinates are in it too.
"""

import os

# Refuse decompression bombs before OpenCV allocates the full image.
MAX_PIXELS = 50_000_000
os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(MAX_PIXELS))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

WORK_W = 1600  # photos are scaled to this width before anything else
PARAMS = {
    "block": 31,
    "C": 12,
    "kdiv": 100,
    "open_m": 6,
    "close_m": 4,
    "sat": 70,
    "amin": 0.0025,
    "amax": 0.2,
    "fill": 0.7,
    "side_m": 3,
    "canny_lo": 40,
    "canny_hi": 120,
    "frame_paper": 0.7,
    # Nested frames (holder, sheet edge, printed border) lie this close
    # together, as a share of the photo's width; a room or the building
    # outline lies much further in.
    "frame_hug": 0.08,
    # A sign's border has a blank margin inside on some side; the building's
    # outer wall has rooms against it all round. Ink share of the band just
    # inside each side (signs: at most 0.044 on their emptiest side,
    # building outlines: 0.09 and up).
    "frame_margin": 0.06,
    "room_paper": 0.8,
    "max_aspect": 6,
    # Share of a room's outline on drawn walls, not on gaps sealed shut:
    # rooms score 0.8 and up, a corridor cut off at a door about 0.5.
    "walled": 0.7,
}
# Clicking a room whose door gap joins it to the corridor: seal wider gaps
# step by step until the clicked area is closed off.
GRAB_CLOSE = (4, 6, 8, 11)
# Filling the clicked room on the drawing's own thin lines, text taken out.
FILL = {
    "block": 0.04,  # threshold window, share of the width
    "C": 6,
    "sat": 70,  # colour: this much more saturated than the paper
    "speck": 0.00002,  # ink smaller than this share of the plan is dust
    "text": 0.025,  # ink no wider or taller than this share is text
    # Door gaps sealed step by step, in thousandths of the width.
    "seals": (0, 4, 7, 10, 14),
    "fill": 0.5,
}

Quad = list[list[float]]


class PhotoError(ValueError):
    """The upload is not a usable photo."""


def image_type(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "webp"
    return None


def decode(content: bytes) -> np.ndarray:
    if image_type(content) is None:
        raise PhotoError("照片只接受 JPEG、PNG 或 WebP")
    try:
        # IMREAD_COLOR follows the EXIF orientation of phone photos.
        image = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
    except cv2.error:
        image = None
    if image is None:
        raise PhotoError("無法讀取這張照片")
    height, width = image.shape[:2]
    if min(height, width) < 200:
        raise PhotoError("照片太小，請上傳至少 200×200 的照片")
    return image


def encode_jpeg(image: np.ndarray) -> bytes:
    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise PhotoError("無法輸出照片")
    return buffer.tobytes()


def paper_mask(image: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    value = hsv[..., 2]
    # Paper: unsaturated and brighter than the photo's own median, which
    # survives under- and over-exposure.
    return (hsv[..., 1] < 60) & (value > np.median(value) * 0.8)


def order_corners(quad: np.ndarray) -> np.ndarray:
    """(tl, tr, br, bl) of four points."""
    total, diff = quad.sum(1), np.diff(quad, axis=1).ravel()
    return np.float32(
        [
            quad[np.argmin(total)],
            quad[np.argmin(diff)],
            quad[np.argmax(total)],
            quad[np.argmax(diff)],
        ]
    )


def hugs(inner: np.ndarray, outer: np.ndarray, reach: float) -> bool:
    """Whether inner is a frame just inside outer: every corner within
    reach of outer's matching one, and none outside it."""
    contour = outer.reshape(-1, 1, 2)
    return all(
        cv2.pointPolygonTest(contour, (float(x), float(y)), False) >= 0
        for x, y in inner
    ) and bool(np.linalg.norm(inner - outer, axis=1).max() <= reach)


def crowded_inside(image: np.ndarray, quad: np.ndarray) -> bool:
    """Whether drawing runs up against every side of quad, as it does
    inside the building's outer wall but not inside a sign's border."""
    tl, tr, br, bl = quad
    width = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    height = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    if width < 100 or height < 100:
        return False
    matrix = cv2.getPerspectiveTransform(
        quad, np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    )
    gray = cv2.cvtColor(
        cv2.warpPerspective(image, matrix, (width, height)), cv2.COLOR_BGR2GRAY
    )
    ink = cv2.adaptiveThreshold(
        gray, 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 12
    )
    # Past the border line itself, before the drawing a sign's margin keeps.
    near, far = int(0.012 * width), int(0.035 * width)
    sides = [
        ink[near:far, far : width - far],
        ink[height - far : height - near, far : width - far],
        ink[far : height - far, near:far],
        ink[far : height - far, width - far : width - near],
    ]
    return min(float(side.mean()) for side in sides) > PARAMS["frame_margin"]


def find_frame(image: np.ndarray) -> np.ndarray | None:
    """Corners (tl, tr, br, bl) of the sign: the printed border, innermost
    of the nested, mostly-white quads around the drawing."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(
        cv2.GaussianBlur(gray, (5, 5), 0),
        PARAMS["canny_lo"],
        PARAMS["canny_hi"],
    )
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(
        edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
    )
    paper = paper_mask(image)
    area = image.shape[0] * image.shape[1]
    frames = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:40]:
        approx = cv2.approxPolyDP(
            contour, 0.02 * cv2.arcLength(contour, True), True
        )
        if (
            len(approx) != 4
            or not cv2.isContourConvex(approx)
            or cv2.contourArea(approx) < 0.2 * area
        ):
            continue
        mask = np.zeros(gray.shape, np.uint8)
        cv2.fillPoly(mask, [approx], 1)
        share = paper[mask > 0].mean()
        if share < PARAMS["frame_paper"]:
            continue  # wall tiles or a window, not the sign
        quad = order_corners(approx.reshape(4, 2).astype(np.float32))
        if crowded_inside(image, quad):
            continue  # the building's outline, not the sign
        frames.append((quad, share))
    if not frames:
        return None
    # A sign in a holder has several frames: the holder, the sheet's edge,
    # the printed border. Whether each closes up turns on glare, exposure
    # and scaling. Start from the whitest (the sheet, not a wall or board
    # around it) and step inward to the printed border, which always does.
    start = max(range(len(frames)), key=lambda i: frames[i][1])
    frame = frames[start][0]
    reach = PARAMS["frame_hug"] * image.shape[1]
    for inner, _ in frames[start + 1 :]:
        if hugs(inner, frame, reach):
            frame = inner
    return frame


def flatten(image: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
    """The sign squared up at working scale (or the whole photo if there is
    no sign), the photo-to-plan homography and whether the sign was found."""
    scale = WORK_W / image.shape[1]
    small = cv2.resize(
        image,
        None,
        fx=scale,
        fy=scale,
        interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC,
    )
    quad = find_frame(small)
    if quad is None:
        return small, np.diag([scale, scale, 1.0]), False
    tl, tr, br, bl = quad
    width = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    height = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    # Warp from the full photo so the underlay stays sharp.
    matrix = cv2.getPerspectiveTransform(
        quad / scale,
        np.float32([[0, 0], [width, 0], [width, height], [0, height]]),
    )
    return cv2.warpPerspective(image, matrix, (width, height)), matrix, True


def open_space(
    flat: np.ndarray, close_m: int
) -> tuple[int, np.ndarray, np.ndarray, int, np.ndarray]:
    """Areas enclosed by wall lines: (count, labels, stats, wall size,
    drawn walls before gaps are sealed)."""
    hsv = cv2.cvtColor(flat, cv2.COLOR_BGR2HSV)
    # Coloured marks (exit arrows, you-are-here) are not walls.
    colour = (hsv[..., 1] > PARAMS["sat"]) & (hsv[..., 2] > 60)
    gray = cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY)
    gray[colour] = 255
    walls = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY_INV,
        PARAMS["block"] | 1,
        PARAMS["C"],
    )
    k = max(3, flat.shape[1] // PARAMS["kdiv"])

    def rect(w, h):
        return cv2.getStructuringElement(cv2.MORPH_RECT, (w, h))

    walls = cv2.morphologyEx(walls, cv2.MORPH_CLOSE, rect(k, k))
    # Keep long straight runs only: text, icons and door arcs drop out.
    horizontal = cv2.morphologyEx(
        walls, cv2.MORPH_OPEN, rect(k * PARAMS["open_m"], 1)
    )
    vertical = cv2.morphologyEx(
        walls, cv2.MORPH_OPEN, rect(1, k * PARAMS["open_m"])
    )
    lines = cv2.dilate(
        cv2.bitwise_or(horizontal, vertical), np.ones((3, 3), np.uint8)
    )
    sealed = cv2.morphologyEx(lines, cv2.MORPH_CLOSE, rect(k * close_m, 1))
    sealed = cv2.morphologyEx(sealed, cv2.MORPH_CLOSE, rect(1, k * close_m))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        cv2.bitwise_not(sealed), connectivity=4
    )
    return count, labels, stats, k, lines


def box(x: int, y: int, w: int, h: int) -> Quad:
    return [
        [float(x), float(y)],
        [float(x + w), float(y)],
        [float(x + w), float(y + h)],
        [float(x), float(y + h)],
    ]


def walled(lines: np.ndarray, x: int, y: int, w: int, h: int, k: int) -> float:
    """Mean share of the four sides that runs along a drawn wall."""
    sides = [
        lines[max(0, y - k) : y + k + 1, x : x + w].max(axis=0),
        lines[y + h - k : y + h + k + 1, x : x + w].max(axis=0),
        lines[y : y + h, max(0, x - k) : x + k + 1].max(axis=1),
        lines[y : y + h, x + w - k : x + w + k + 1].max(axis=1),
    ]
    return float(np.mean([(side > 0).mean() for side in sides]))


def touches_edge(stat, shape) -> bool:
    x, y, w, h, _ = stat
    return x == 0 or y == 0 or x + w >= shape[1] or y + h >= shape[0]


def detect_rooms(flat: np.ndarray) -> list[Quad]:
    count, labels, stats, k, lines = open_space(flat, PARAMS["close_m"])
    paper = paper_mask(flat)
    area = flat.shape[0] * flat.shape[1]
    rooms = []
    for i in range(1, count):
        x, y, w, h, a = stats[i]
        if not area * PARAMS["amin"] <= a <= area * PARAMS["amax"]:
            continue
        if touches_edge(stats[i], flat.shape):
            continue
        if a / (w * h) < PARAMS["fill"] or min(w, h) < k * PARAMS["side_m"]:
            continue
        if max(w, h) / min(w, h) > PARAMS["max_aspect"]:
            continue
        inside = labels[y : y + h, x : x + w] == i
        if paper[y : y + h, x : x + w][inside].mean() < PARAMS["room_paper"]:
            continue  # a legend, a photo or a tiled patch
        if walled(lines, x, y, w, h, k) < PARAMS["walled"]:
            continue  # a stretch of corridor cut off at doors
        rooms.append(box(x, y, w, h))
    return sorted(rooms, key=lambda q: (q[0][1], q[0][0]))


def building_extent(
    flat: np.ndarray, rooms: list[Quad] | None = None
) -> list[int] | None:
    """[x, y, w, h] around the building: its walls are one connected
    drawing, unlike the title, legend and the sign's own border. None when
    that drawing is not where the rooms are: glare breaks thin walls up and
    a bold title can be the largest piece left; the whole photo is better
    than a crop around the title."""
    _, _, _, _, lines = open_space(flat, PARAMS["close_m"])
    height, width = flat.shape[:2]
    count, _, stats, _ = cv2.connectedComponentsWithStats(lines, connectivity=8)
    best = None
    for i in range(1, count):
        x, y, w, h, area = stats[i]
        if w > 0.9 * width and h > 0.9 * height:
            continue  # the frame around the whole sign
        if best is None or area > stats[best][4]:
            best = i
    if best is None:
        return None
    x, y, w, h, _ = (int(v) for v in stats[best])
    rooms = detect_rooms(flat) if rooms is None else rooms
    inside = [
        q
        for q in rooms
        if x <= (q[0][0] + q[2][0]) / 2 <= x + w
        and y <= (q[0][1] + q[2][1]) / 2 <= y + h
    ]
    if len(inside) < 2 or len(inside) < 0.6 * len(rooms):
        return None
    margin = int(0.02 * max(width, height))
    left, top = max(0, x - margin), max(0, y - margin)
    right = min(width, x + w + margin)
    bottom = min(height, y + h + margin)
    return [left, top, right - left, bottom - top]


def prepare(
    content: bytes,
) -> tuple[np.ndarray, bool, list[Quad], list[int] | None]:
    """Decode, square up and draft: (plan image, sign found, rooms,
    building extent)."""
    flat, _, found = flatten(decode(content))
    rooms = detect_rooms(flat)
    return flat, found, rooms, building_extent(flat, rooms)


def room_sized(quad: Quad | None, shape) -> Quad | None:
    """quad if it can be a room: not a sliver of a stair or a cut-off strip."""
    if quad is None:
        return None
    (x0, y0), _, (x1, y1), _ = quad
    w, h = x1 - x0, y1 - y0
    if w * h < shape[0] * shape[1] * PARAMS["amin"]:
        return None
    if max(w, h) > PARAMS["max_aspect"] * min(w, h):
        return None
    return quad


def ink(flat: np.ndarray) -> np.ndarray:
    """The drawing's lines, thin as drawn, without text, symbols or dust."""
    hsv = cv2.cvtColor(flat, cv2.COLOR_BGR2HSV)
    # Coloured marks are not walls; a warm light tints the whole sign, so
    # colour is measured against the paper's own.
    sat = hsv[..., 1].astype(np.int16)
    colour = (sat > np.median(sat) + FILL["sat"]) & (hsv[..., 2] > 60)
    gray = cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY)
    gray[colour] = 255
    height, width = gray.shape
    lines = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY_INV,
        int(width * FILL["block"]) | 1,
        FILL["C"],
    )
    lines = cv2.dilate(lines, np.ones((3, 3), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        lines, connectivity=8
    )
    # Room numbers, their frames and icons stand alone; walls join up.
    small = np.maximum(stats[:, 2], stats[:, 3]) < width * FILL["text"]
    dust = stats[:, 4] < height * width * FILL["speck"]
    drop = small | dust
    drop[0] = False
    lines[drop[labels]] = 0
    return lines


def fill_room(flat: np.ndarray, col: int, row: int) -> Quad | None:
    """The room around (col, row), filled within the drawn lines."""
    lines = ink(flat)
    height, width = lines.shape
    area = width * height
    reach = max(3, width // 200)  # a click on a line counts for its side
    for seal in FILL["seals"]:
        sealed = lines
        if seal:
            size = max(1, width * seal // 1000)
            for kernel in ((size, 1), (1, size)):
                sealed = cv2.morphologyEx(
                    sealed,
                    cv2.MORPH_CLOSE,
                    cv2.getStructuringElement(cv2.MORPH_RECT, kernel),
                )
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            cv2.bitwise_not(sealed), connectivity=4
        )
        window = labels[
            max(0, row - reach) : row + reach + 1,
            max(0, col - reach) : col + reach + 1,
        ]
        found = np.bincount(window[window > 0].ravel(), minlength=count)
        if not found.any():
            continue
        i = int(found.argmax())
        x0, y0, w, h, a = stats[i]
        if touches_edge(stats[i], lines.shape) or a > area * PARAMS["amax"]:
            continue  # leaks out of the room; seal wider gaps and retry
        if a / (w * h) < FILL["fill"]:
            return None
        return box(x0, y0, w, h)
    return None


def grab(flat: np.ndarray, x: float, y: float) -> Quad | None:
    """The room around (x, y) in plan pixels, or None when no room-sized
    area is closed off there."""
    height, width = flat.shape[:2]
    col, row = int(x), int(y)
    if not (0 <= col < width and 0 <= row < height):
        return None
    filled = room_sized(fill_room(flat, col, row), flat.shape)
    sealed = room_sized(grab_sealed(flat, col, row), flat.shape)
    # The same room both ways: give the walls' box, as the drafts have, so
    # a click on a drafted room finds that box rather than a near twin.
    if filled is None or (
        sealed is not None and overlap(filled, sealed) >= 0.7
    ):
        return sealed
    return filled


def overlap(a: Quad, b: Quad) -> float:
    """Intersection over union of two upright boxes."""
    (ax0, ay0), _, (ax1, ay1), _ = a
    (bx0, by0), _, (bx1, by1), _ = b
    w = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    h = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = w * h
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
    return inter / union if union else 0.0


def grab_sealed(flat: np.ndarray, col: int, row: int) -> Quad | None:
    """The room around (col, row) in the thickened walls ``open_space``
    draws: holds up where glare has worn a thin line away."""
    height, width = flat.shape[:2]
    area = width * height
    for close_m in GRAB_CLOSE:
        count, labels, stats, k, _ = open_space(flat, close_m)
        # A click on a wall line counts for the nearest open area.
        window = labels[
            max(0, row - k) : row + k + 1, max(0, col - k) : col + k + 1
        ]
        found = np.bincount(window[window > 0].ravel(), minlength=count)
        if not found.any():
            continue
        i = int(found.argmax())
        x0, y0, w, h, a = stats[i]
        if touches_edge(stats[i], flat.shape) or a > area * PARAMS["amax"]:
            continue  # leaks into the corridor; seal wider gaps and retry
        if a < area * PARAMS["amin"] / 4 or a / (w * h) < 0.5:
            return None
        return box(x0, y0, w, h)
    return None


INK = (0x1F, 0x34, 0x60)  # --board navy, the colour plans are drawn in


def line_art(flat: np.ndarray) -> bytes:
    """The sign's drawing as navy ink on a transparent PNG.

    Paper, glare and coloured marks (exit arrows, you-are-here) drop out;
    walls, doors, stairs and printed text stay.
    """
    hsv = cv2.cvtColor(flat, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY)
    colour = (hsv[..., 1] > PARAMS["sat"]) & (hsv[..., 2] > 60)
    # Divide out the lighting: uneven light and glare become flat paper.
    paper = cv2.medianBlur(cv2.dilate(gray, np.ones((7, 7), np.uint8)), 31)
    level = cv2.divide(gray, paper, scale=255)
    level[colour] = 255
    ink = (level < 200).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        ink, connectivity=8
    )
    keep = np.zeros(count, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= 6  # dust and noise
    alpha = np.clip((235 - level.astype(np.float32)) / 60, 0, 1) * keep[labels]
    # 16 alpha steps look the same and compress to about half.
    alpha = (np.round(alpha * 15) * 17).astype(np.uint8)
    blue, green, red = INK[2], INK[1], INK[0]
    image = np.dstack(
        [
            np.full_like(gray, blue),
            np.full_like(gray, green),
            np.full_like(gray, red),
            alpha,
        ]
    )
    ok, buffer = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 9])
    if not ok:
        raise PhotoError("無法輸出線稿")
    return buffer.tobytes()


def crop_png(content: bytes, view_box: list[float]) -> bytes:
    """The part of a line-art PNG inside a plan's view box (whole pixels)."""
    image = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None:
        raise PhotoError("無法讀取線稿")
    height, width = image.shape[:2]
    x, y, w, h = view_box
    left, top = max(0, int(np.floor(x))), max(0, int(np.floor(y)))
    right = min(width, int(np.ceil(x + w)))
    bottom = min(height, int(np.ceil(y + h)))
    if right <= left or bottom <= top:
        raise PhotoError("裁切範圍不在線稿內")
    ok, buffer = cv2.imencode(
        ".png",
        image[top:bottom, left:right],
        [cv2.IMWRITE_PNG_COMPRESSION, 9],
    )
    if not ok:
        raise PhotoError("無法輸出線稿")
    return buffer.tobytes()
