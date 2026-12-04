src = open(r"C:\pytest\auto_fight_anywhere.py", encoding="utf-8").read().splitlines()
for i, ln in enumerate(src[200:300], start=201):
    print(f"{i}: {ln}")
