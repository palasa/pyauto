lines = open(r"C:\pytest\auto_fight_anywhere.py", encoding="utf-8").read().splitlines()
for i, ln in enumerate(lines[990:1145], start=991):
    print(f"{i}: {ln}")
