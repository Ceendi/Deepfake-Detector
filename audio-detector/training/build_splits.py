"""Generate deterministic, leak-free train/val/test CSV splits for all datasets.

All output CSVs are written to `data/splits/` with a uniform schema:
    path,label,source,generator,speaker
where:
    - path: path relative to `training/data`
    - label: 0 = REAL (bonafide), 1 = FAKE (spoof)
    - source: dataset identifier (asvspoof19, itw, wavefake_ljspeech, mlaad_en, codecfake)
    - generator: attack/vocoder/TTS name (or 'bonafide')
    - speaker: speaker/voice identifier for speaker-disjoint verification

Leakage guarantees:
    - In-the-Wild: speaker-disjoint (42 train speakers / 12 val speakers).
    - MLAAD-tiny (EN): generator-disjoint (50 train TTS / 14 unseen val TTS)
      AND speaker/folder-disjoint on M-AILABS bonafide recordings.
    - CodecFake: speaker-disjoint (~85% train speakers / ~15% val speakers).
    - ASVspoof 2019 LA: official train / dev / eval splits (eval A07-A19 untouched).
"""

import csv
import os
import random
from collections import defaultdict

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data")
SPLITS_DIR = os.path.join(DATA_DIR, "splits")
SEED = 42


def write_csv(filename: str, rows: list[tuple[str, int, str, str, str]]) -> None:
    os.makedirs(SPLITS_DIR, exist_ok=True)
    out_path = os.path.join(SPLITS_DIR, filename)
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["path", "label", "source", "generator", "speaker"])
        w.writerows(rows)
    n_real = sum(1 for r in rows if r[1] == 0)
    n_fake = sum(1 for r in rows if r[1] == 1)
    print(f"  -> {filename:28s}: {len(rows):6d} total ({n_real:6d} REAL, {n_fake:6d} FAKE)")


def rel(abs_path: str) -> str:
    return os.path.relpath(abs_path, DATA_DIR).replace("\\", "/")


def build_asvspoof() -> None:
    print("\n[1/5] ASVspoof 2019 LA")
    la_root = os.path.join(DATA_DIR, "archive", "LA", "LA")
    proto_dir = os.path.join(la_root, "ASVspoof2019_LA_cm_protocols")
    for split_name, proto_file, audio_folder in [
        ("asvspoof_train.csv", "ASVspoof2019.LA.cm.train.trn.txt", "ASVspoof2019_LA_train"),
        ("asvspoof_dev.csv", "ASVspoof2019.LA.cm.dev.trl.txt", "ASVspoof2019_LA_dev"),
        ("asvspoof_eval.csv", "ASVspoof2019.LA.cm.eval.trl.txt", "ASVspoof2019_LA_eval"),
    ]:
        rows = []
        p_path = os.path.join(proto_dir, proto_file)
        with open(p_path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.strip().split()
                if not parts:
                    continue
                spk, fid, _env, atk, lbl = parts
                fpath = os.path.join(la_root, audio_folder, "flac", f"{fid}.flac")
                if not os.path.exists(fpath):
                    continue
                y = 0 if lbl == "bonafide" else 1
                gen = "bonafide" if y == 0 else atk
                rows.append((rel(fpath), y, "asvspoof19", gen, spk))
        write_csv(split_name, rows)


def build_in_the_wild() -> None:
    print("\n[2/5] In-the-Wild (speaker-disjoint 42 train / 12 val)")
    itw_dir = os.path.join(DATA_DIR, "release_in_the_wild", "release_in_the_wild")
    meta_csv = os.path.join(itw_dir, "meta.csv")
    by_speaker = defaultdict(list)
    with open(meta_csv, "r", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            fpath = os.path.join(itw_dir, r["file"])
            if not os.path.exists(fpath):
                continue
            y = 0 if r["label"] == "bona-fide" else 1
            gen = "bonafide" if y == 0 else "itw_spoof"
            by_speaker[r["speaker"]].append((rel(fpath), y, "itw", gen, r["speaker"]))

    speakers = sorted(by_speaker.keys())
    rng = random.Random(SEED)
    rng.shuffle(speakers)
    # Pick 12 speakers for val/test so both classes are well represented
    val_speakers = set(speakers[:12])
    train_rows, val_rows = [], []
    for spk, items in by_speaker.items():
        if spk in val_speakers:
            val_rows.extend(items)
        else:
            train_rows.extend(items)
    print(f"  val speakers ({len(val_speakers)}): {sorted(val_speakers)}")
    write_csv("itw_train.csv", train_rows)
    write_csv("itw_val.csv", val_rows)


def build_ljspeech_wavefake() -> None:
    print("\n[3/5] LJSpeech-1.1 (REAL) + WaveFake LJSpeech (FAKE)")
    lj_dir = os.path.join(DATA_DIR, "LJSpeech-1.1", "wavs")
    wf_dir = os.path.join(DATA_DIR, "generated_audio", "generated_audio")

    rows = []
    if os.path.isdir(lj_dir):
        for fn in sorted(os.listdir(lj_dir)):
            if fn.lower().endswith(".wav"):
                rows.append((rel(os.path.join(lj_dir, fn)), 0, "ljspeech_wavefake", "bonafide", "ljspeech"))
    else:
        print(f"  ⚠️ Missing {lj_dir}")

    if os.path.isdir(wf_dir):
        for gen_name in sorted(os.listdir(wf_dir)):
            gpath = os.path.join(wf_dir, gen_name)
            if not os.path.isdir(gpath):
                continue
            if gen_name.startswith("jsut_"):
                continue
            # Only direct .wav files inside each generator folder (avoids any nested duplicate folders)
            for fn in sorted(os.listdir(gpath)):
                if fn.lower().endswith(".wav"):
                    rows.append((rel(os.path.join(gpath, fn)), 1, "ljspeech_wavefake", gen_name, "ljspeech"))
    else:
        print(f"  ⚠️ Missing {wf_dir}")

    write_csv("ljspeech_wavefake_train.csv", rows)


def build_mlaad_tiny() -> None:
    print("\n[4/5] MLAAD-tiny EN (generator-disjoint 50 train / 14 unseen val TTS)")
    mlaad_dir = os.path.join(DATA_DIR, "mlaad_tiny")
    fake_en = os.path.join(mlaad_dir, "fake", "en")
    real_en = os.path.join(mlaad_dir, "original", "en")
    if not (os.path.isdir(fake_en) and os.path.isdir(real_en)):
        print(f"  ⚠️ Missing {mlaad_dir} (skipping for now)")
        return

    # Fake: split by TTS model directory
    tts_models = sorted(
        d for d in os.listdir(fake_en) if os.path.isdir(os.path.join(fake_en, d))
    )
    rng = random.Random(SEED)
    shuffled_models = list(tts_models)
    rng.shuffle(shuffled_models)
    val_models = set(shuffled_models[:14])

    train_rows, val_rows = [], []
    for m in tts_models:
        mdir = os.path.join(fake_en, m)
        for root, _, files in os.walk(mdir):
            for fn in sorted(files):
                if fn.lower().endswith((".wav", ".flac", ".mp3")):
                    row = (rel(os.path.join(root, fn)), 1, "mlaad_en", m, f"mlaad_{m}")
                    if m in val_models:
                        val_rows.append(row)
                    else:
                        train_rows.append(row)

    # Real (M-AILABS EN): files live flat in original/en/ -> group by book/narrator prefix
    import re
    book_suffix_re = re.compile(r"_(?:\d+_f\d+|f\d+|\d+_[a-z]+_64kb)")
    real_by_group = defaultdict(list)
    for root, _, files in os.walk(real_en):
        audio_files = [fn for fn in sorted(files) if fn.lower().endswith((".wav", ".flac", ".mp3"))]
        for fn in audio_files:
            match = book_suffix_re.search(fn)
            book_prefix = fn[: match.start()] if match else fn
            real_by_group[book_prefix].append(
                (rel(os.path.join(root, fn)), 0, "mlaad_en", "bonafide", f"mailabs_{book_prefix}")
            )

    groups = sorted(real_by_group.keys())
    rng_r = random.Random(SEED)
    rng_r.shuffle(groups)
    # Allocate ~22% of real files to val (matching 14/64 ~= 22% of fake models)
    total_real = sum(len(v) for v in real_by_group.values())
    target_val_real = int(total_real * 0.22)
    acc = 0
    val_groups = set()
    for g in groups:
        if (
            acc + len(real_by_group[g]) <= int(target_val_real * 1.15) or not val_groups
        ) and acc < target_val_real:
            val_groups.add(g)
            acc += len(real_by_group[g])

    for g, items in real_by_group.items():
        if g in val_groups:
            val_rows.extend(items)
        else:
            train_rows.extend(items)

    print(f"  unseen val TTS models ({len(val_models)}): {sorted(val_models)}")
    write_csv("mlaad_en_train.csv", train_rows)
    write_csv("mlaad_en_val.csv", val_rows)


def build_codecfake() -> None:
    print("\n[5/5] CodecFake (speaker-disjoint ~85% train / ~15% val)")
    cf_dir = os.path.join(DATA_DIR, "codecfake")
    meta_csv = os.path.join(cf_dir, "meta.csv")
    if not os.path.exists(meta_csv):
        print(f"  ⚠️ Missing {meta_csv} (skipping for now)")
        return

    by_spk = defaultdict(list)
    with open(meta_csv, "r", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            fpath = os.path.join(cf_dir, "flac", r["file"])
            if not os.path.exists(fpath):
                continue
            y = 0 if r["label"] == "bonafide" else 1
            gen = "bonafide" if y == 0 else f"codec_{r['codec']}"
            by_spk[r["speaker"]].append((rel(fpath), y, "codecfake", gen, r["speaker"]))

    speakers = sorted(by_spk.keys())
    rng = random.Random(SEED)
    rng.shuffle(speakers)
    n_val = max(2, round(len(speakers) * 0.15))
    val_spks = set(speakers[:n_val])

    train_rows, val_rows = [], []
    for spk, items in by_spk.items():
        if spk in val_spks:
            val_rows.extend(items)
        else:
            train_rows.extend(items)
    print(f"  total speakers={len(speakers)} | val speakers ({len(val_spks)}): {sorted(val_spks)}")
    write_csv("codecfake_train.csv", train_rows)
    write_csv("codecfake_val.csv", val_rows)


if __name__ == "__main__":
    print(f"Building deterministic splits in {SPLITS_DIR} (seed={SEED})...")
    build_asvspoof()
    build_in_the_wild()
    build_ljspeech_wavefake()
    build_mlaad_tiny()
    build_codecfake()
    print("\nDone!")
