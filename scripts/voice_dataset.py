"""Collect clean samples of one ElevenLabs voice from the account's history (downloading history audio is free)."""
import json, os, subprocess, sys, urllib.request, urllib.error

KEY, VID = os.environ["KEY"], os.environ["VID"]
WANT = float(os.environ.get("MINUTES", "40")) * 60
DRY = os.environ.get("DRY", "true") == "true"

def api(path):
    req = urllib.request.Request("https://api.elevenlabs.io" + path, headers={"xi-api-key": KEY})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        print(f"::error::ElevenLabs said {e.code} for {path.split('?')[0]}: {e.read()[:300].decode(errors='ignore')}")
        sys.exit(1)

items, after = [], None
while True:
    q = f"/v1/history?page_size=1000&voice_id={VID}" + (f"&start_after_history_item_id={after}" if after else "")
    j = json.loads(api(q))
    h = j.get("history", [])
    items += [x for x in h if x.get("voice_id") == VID]
    if not j.get("has_more") or not h:
        break
    after = j.get("last_history_item_id")
chars = sum(len(x.get("text", "")) for x in items)
print(f"History items for this voice: {len(items)}, about {chars} characters (~{chars / 15 / 60:.0f} min of speech)")
models = {}
for x in items:
    models[x.get("model_id")] = models.get(x.get("model_id"), 0) + 1
print("Models:", models)
if DRY:
    sys.exit(0)

os.makedirs("raw", exist_ok=True); os.makedirs("dataset", exist_ok=True)
total, n = 0.0, 0
for x in sorted(items, key=lambda x: -len(x.get("text", ""))):
    if total >= WANT:
        break
    p = f"raw/{n:04d}.mp3"
    open(p, "wb").write(api(f"/v1/history/{x['history_item_id']}/audio"))
    out = f"dataset/clip_{n:04d}.wav"
    # mono 44.1 kHz wav, silence > 0.6 s trimmed out (RVC wants clean continuous speech)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", p, "-ac", "1", "-ar", "44100",
                    "-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=-1:stop_duration=0.6:stop_threshold=-45dB",
                    out], check=True)
    d = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", out]))
    if d < 1.0:
        os.remove(out); continue
    total += d; n += 1
print(f"Collected {n} clips, {total / 60:.1f} minutes")
subprocess.run(["zip", "-qr", "voice_dataset.zip", "dataset"], check=True)
subprocess.run(["gh", "release", "delete", "voice-dataset", "--yes", "--cleanup-tag"], capture_output=True)
subprocess.run(["gh", "release", "create", "voice-dataset", "--title", "Voice dataset", "--notes", f"{n} clips, {total / 60:.1f} min", "--prerelease", "voice_dataset.zip"], check=True)
print("Saved as release voice-dataset")
