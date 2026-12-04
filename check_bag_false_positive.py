import numpy as np, cv2, sys
sys.path.insert(0, r"C:\pytest")
import card_dropper as cd, rectangles

path = r"C:\Users\许崇\AppData\Local\Temp\settle_window.png"
img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
print("图像尺寸", img.shape)
r = cd.BAG_PANEL_REGION
panel = img[r["top"]:r["bottom"], r["left"]:r["right"]]
diff = panel.astype(np.float32) - np.array(cd.BAG_CELL_BG_RGB, np.float32)
dist = np.sqrt((diff*diff).sum(axis=2))
print("面板整体米黄占比", round(float((dist < 25).mean()), 4))
cream_slots = 0
for name in cd.BAG_SLOT_NAMES:
    cream, content = cd._slot_color_stats(panel, getattr(rectangles, name))
    cream_slots += cream >= cd.BAG_SLOT_CREAM_RATIO
print("米黄格子数(/20)", cream_slots, "需要", cd.BAG_OPEN_SLOT_COUNT)
print("_bag_looks_open 会判为", cream_slots >= cd.BAG_OPEN_SLOT_COUNT)
