src = open(r"C:\pytest\auto_fight_anywhere.py", encoding="utf-8").read().splitlines()
for i, ln in enumerate(src[1150:1420], start=1151):
    print(f"{i}: {ln}")
