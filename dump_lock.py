import re
src = open(r"C:\pytest\fight_core.py", encoding="utf-8").read().splitlines()
start = None
for i, ln in enumerate(src):
    if ln.startswith("# ============ 场景操作权" ) or "def acquire_scene_lock" in ln:
        start = i
        break
print("start", start)
for i in range(max(0, start-30), min(len(src), start+180)):
    print(f"{i+1}: {src[i]}")
