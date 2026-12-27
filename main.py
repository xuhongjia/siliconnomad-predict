import os, shutil
os.makedirs("/output", exist_ok=True)
if os.path.exists("PREDICTED.json"):
    shutil.copy("PREDICTED.json", "/output/PREDICTED.json")
print("SiliconNomad entry: see bot.py; live runner runs separately")
