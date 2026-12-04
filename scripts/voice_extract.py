"""Build an Applio (RVC) training set of ONE voice from finished videos (narration mixed with game sound).

  python voice_extract.py ref OUT_DIR                      -> clean reference clips from the ElevenLabs history
  python voice_extract.py extract SOURCES.json IDX OUT_DIR -> for source group IDX: download, split the voice from
                                                              game/music (Demucs), cut into phrases, keep only the
                                                              phrases that sound like the reference voice
  python voice_extract.py merge IN_DIR MINUTES OUT.zip     -> best-matching phrases up to MINUTES, zipped
"""
import glob, json, os, subprocess, sys, urllib.request

def sh(*a, **k):
    return subprocess.run(list(a), check=True, **k)

def dur(p):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p]))

def ref(out):
    os.makedirs(out, exist_ok=True)
    key, vid = os.environ["KEY"], os.environ["VID"]
    items, after = [], None
    while True:  # page through the whole history; keep this voice's items
        q = f"https://api.elevenlabs.io/v1/history?page_size=1000&voice_id={vid}" + (f"&start_after_history_item_id={after}" if after else "")
        j = json.load(urllib.request.urlopen(urllib.request.Request(q, headers={"xi-api-key": key})))
        h = j.get("history", [])
        items += [x for x in h if x.get("voice_id") == vid]
        if not j.get("has_more") or not h:
            break
        after = j.get("last_history_item_id")
    if not items:
        print("::error::No clean reference clips of this voice in the ElevenLabs history."); sys.exit(1)
    for k, x in enumerate(items):
        r = urllib.request.Request(f"https://api.elevenlabs.io/v1/history/{x['history_item_id']}/audio", headers={"xi-api-key": key})
        open(f"{out}/r{k}.mp3", "wb").write(urllib.request.urlopen(r).read())
        sh("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", f"{out}/r{k}.mp3", "-ac", "1", "-ar", "16000", f"{out}/r{k}.wav")
        os.remove(f"{out}/r{k}.mp3")
    print(f"Reference clips: {len(items)}")

_enc = None
def embed(path):
    global _enc
    import torch, torchaudio
    from speechbrain.inference.speaker import EncoderClassifier
    if _enc is None:
        _enc = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb", savedir="/tmp/ecapa", run_opts={"device": "cpu"})
    import soundfile as sf
    a, sr = sf.read(path, dtype="float32", always_2d=True)
    w = torch.from_numpy(a.T.copy())
    if sr != 16000:
        w = torchaudio.functional.resample(w, sr, 16000)
    e = _enc.encode_batch(w.mean(0, keepdim=True)).squeeze()
    return e / e.norm()

def phrases(wav):
    """Speech regions of a vocals stem (silence > 0.35 s splits), merged into 2-11 s phrases."""
    log = subprocess.run(["ffmpeg", "-nostdin", "-i", wav, "-af", "silencedetect=n=-38dB:d=0.35", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    total = dur(wav)
    starts, ends = [0.0], []
    for line in log.splitlines():
        if "silence_start" in line:
            ends.append(float(line.split("silence_start:")[1].split()[0]))
        elif "silence_end" in line:
            starts.append(float(line.split("silence_end:")[1].split()[0]))
    ends.append(total)
    regs = [(a, b) for a, b in zip(starts, ends) if b - a > 0.4]
    out, cur = [], None
    for a, b in regs:
        if cur and a - cur[1] < 0.5 and b - cur[0] <= 11:
            cur = (cur[0], b)
        else:
            if cur and cur[1] - cur[0] >= 2:
                out.append(cur)
            cur = (a, b)
    if cur and cur[1] - cur[0] >= 2:
        out.append(cur)
    return [(a, min(b, a + 11)) for a, b in out]

def extract(sources, idx, out):
    import torch
    groups = json.load(open(sources))
    files = groups[int(idx)]
    os.makedirs(out, exist_ok=True)
    refs = torch.stack([embed(p) for p in sorted(glob.glob("ref/*.wav"))])
    centre = refs.mean(0); centre = centre / centre.norm()
    kept, seen, embs = [], 0.0, {}
    for fid, name in files:
        url = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        src = "src.wav"
        try:
            sh("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", url, "-vn", "-ac", "2", "-ar", "44100", src)
        except subprocess.CalledProcessError:
            print(f"::warning::Could not download {name}"); continue
        # Voice / everything-else split
        sh("python", "-m", "demucs", "--two-stems", "vocals", "-n", "htdemucs", "-j", "4", "-o", "sep", src, stdout=subprocess.DEVNULL)
        voc = glob.glob("sep/htdemucs/src/vocals.wav")[0]
        mono = "voc.wav"
        sh("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", voc, "-ac", "1", "-ar", "44100", mono)
        n0 = len(kept)
        for a, b in phrases(mono):
            p = os.path.join(out, f"{fid[:8]}_{int(a * 100):07d}.wav")
            sh("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{a:.2f}", "-to", f"{b:.2f}", "-i", mono, p)
            e = embed(p)
            s = float((e * centre).sum())
            seen += b - a
            if s >= 0.15:   # keep nearly everything; the merge step learns the narrator and picks the cutoff
                kept.append([os.path.basename(p), round(s, 3), round(b - a, 2)])
                embs[os.path.basename(p)] = e.numpy()
            else:
                os.remove(p)
        sc = sorted(k[1] for k in kept[n0:])
        q = (lambda f: sc[int(f * (len(sc) - 1))] if sc else 0)
        print(f"{name[:60]}: {len(kept) - n0} phrases, match score median {q(0.5):.2f} (10%: {q(0.1):.2f}, 90%: {q(0.9):.2f})")
        for f in [src, mono]:
            os.remove(f)
        sh("rm", "-rf", "sep")
    json.dump(kept, open(os.path.join(out, "scores.json"), "w"))
    import numpy as np
    np.savez(os.path.join(out, "emb.npz"), **{k.replace(".wav", ""): v for k, v in embs.items()})
    print(f"Group {idx}: {len(kept)} phrases kept, {sum(k[2] for k in kept) / 60:.1f} min of {seen / 60:.1f} min of speech")

def merge(indir, minutes, outzip, min_score="0.6"):
    """1) the reference clips only point at the narrator: take the phrases that match them best,
    2) learn the narrator as heard IN the videos (average of those phrases), 3) re-score every phrase against
    that and keep the best ones."""
    import numpy as np
    rows, E = [], []
    for sj in glob.glob(f"{indir}/*/scores.json"):
        d = os.path.dirname(sj)
        z = np.load(os.path.join(d, "emb.npz"))
        for f, s, l in json.load(open(sj)):
            rows.append((s, l, os.path.join(d, f))); E.append(z[f.replace(".wav", "")])
    E = np.stack(E); E = E / np.linalg.norm(E, axis=1, keepdims=True)
    ref_s = np.array([r[0] for r in rows])
    seed = np.argsort(-ref_s)[: max(20, len(rows) // 10)]        # best reference matches = the narrator
    c = E[seed].mean(0); c /= np.linalg.norm(c)
    for _ in range(3):                                            # refine on the narrator as heard in the videos
        s2 = E @ c
        top = np.argsort(-s2)[: max(40, len(rows) // 3)]
        c = E[top].mean(0); c /= np.linalg.norm(c)
    s2 = E @ c
    mins = lambda m: round(sum(rows[i][1] for i in range(len(rows)) if m(i)) / 60, 1)
    print("Narrator match spread (score: minutes):", {float(round(t, 2)): mins(lambda i, t=t: t <= s2[i] < t + 0.05) for t in np.arange(0.0, 1.0, 0.05)})
    order = [i for i in np.argsort(-s2) if s2[i] >= float(min_score)]
    os.makedirs("dataset", exist_ok=True)
    tot, n = 0.0, 0
    for i in order:
        if tot >= float(minutes) * 60:
            break
        sh("cp", rows[i][2], f"dataset/unarine_{n:04d}.wav"); tot += rows[i][1]; n += 1
    print(f"Dataset: {n} phrases, {tot / 60:.1f} min (narrator match {s2[order[0]]:.2f} .. {s2[order[n - 1]]:.2f})" if n else "Dataset: empty")
    if tot < 600:
        print(f"::error::Only {tot / 60:.1f} min matched the narrator, not enough for a good voice model. Not uploading.")
        sys.exit(1)
    sh("zip", "-qr", outzip, "dataset")
    print(f"::notice::Dataset {n} phrases, {tot / 60:.1f} min")

if __name__ == "__main__":
    {"ref": lambda: ref(sys.argv[2]), "extract": lambda: extract(*sys.argv[2:5]), "merge": lambda: merge(*sys.argv[2:6])}[sys.argv[1]]()
