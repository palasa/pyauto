import glob, os, numpy as np, cv2, sys
sys.path.insert(0, r"C:\pytest")
import card_dropper as cd, rectangles

def looks_open(img):
    r = cd.BAG_PANEL_REGION
    panel = img[r["top"]:r["bottom"], r["left"]:r["right"]]
    if panel.size == 0:
        return None
    cream_slots = 0
    total = len(cd.BAG_SLOT_NAMES)
    for index, name in enumerate(cd.BAG_SLOT_NAMES, start=1):
        cream, content = cd._slot_color_stats(panel, getattr(rectangles, name))
        if cream >= cd.BAG_SLOT_CREAM_RATIO:
            cream_slots += 1
            if cream_slots >= cd.BAG_OPEN_SLOT_COUNT:
                return cream_slots
        if cream_slots + (total - index) < cd.BAG_OPEN_SLOT_COUNT:
            return cream_slots
    return cream_slots

hits = []
files = sorted(glob.glob(r"C:\pytest\images\*.png"))
for p in files:
    data = np.fromfile(p, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        continue
    h, w = img.shape[:2]
    n = looks_open(img)
    hits.append((os.path.basename(p), f"{w}x{h}", n, bool(n is not None and n >= cd.BAG_OPEN_SLOT_COUNT)))
for name, size, n, ok in hits:
    if ok:
        print("TRUE ", name, size, n)
print("---- 总计", len(hits), "张，判为背包打开的：", sum(1 for x in hits if x[3]))
