"""MIDI files of a machine's patterns (for example factory presets recorded from the hardware) -> a clip for
every kit of that machine.

Each file comes with a note map (MIDI note -> lane name, e.g. {"36": "Kick"}); lanes then go to the kit's
pads exactly as in beat_clips.py, so a pattern lands on the right pads in every kit of the machine.
Timing, velocities and note lengths are kept; the clip is rounded up to whole bars.

Pattern folders hold *.json files in the beat_clips format with an extra "midi_files" list per machine:
  {"file": "/path/pattern.mid", "patterns": "Preset 01 Rock", "note_map": {"36": "Kick", ...}, "source": "..."}

usage: python3 superdrum/midi_clips.py PATTERN_DIR [--out DIR]"""
import glob, json, math, os, re, struct, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from config import CLIPS_DIR as CLIPS, PACKS_ROOT, WORK
from layout import load_specs, plan_pack
from build_kits import load_types, safe
from beat_clips import pad_for


def vlq_read(data, p):
    v = 0
    while True:
        b = data[p]
        p += 1
        v = (v << 7) | (b & 0x7F)
        if b < 0x80:
            return v, p


def vlq(n):
    out = [n & 0x7F]
    while n > 0x7F:
        n >>= 7
        out.insert(0, (n & 0x7F) | 0x80)
    return bytes(out)


def parse_midi(path):
    """Any standard MIDI file -> (ticks per quarter, [(on, off, note, velocity)], tempo µs/qn or None,
    (numerator, denominator) or None, last tick)."""
    data = open(path, "rb").read()
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file")
    hl = struct.unpack(">I", data[4:8])[0]
    fmt, ntrk, div = struct.unpack(">HHH", data[8:14])
    if div & 0x8000:
        raise ValueError("SMPTE time division is not supported")
    pos, notes, tempo, ts, end = 8 + hl, [], None, None, 0
    for _ in range(ntrk):
        if data[pos:pos + 4] != b"MTrk":
            break
        ln = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        p, stop, t, status, held = pos + 8, pos + 8 + ln, 0, None, {}
        while p < stop:
            d, p = vlq_read(data, p)
            t += d
            b = data[p]
            if b == 0xFF:
                kind = data[p + 1]
                n, p = vlq_read(data, p + 2)
                payload = data[p:p + n]
                p += n
                if kind == 0x51 and tempo is None:
                    tempo = int.from_bytes(payload, "big")
                elif kind == 0x58 and ts is None:
                    ts = (payload[0], 2 ** payload[1])
                continue
            if b in (0xF0, 0xF7):
                n, p = vlq_read(data, p + 1)
                p += n
                continue
            if b & 0x80:
                status = b
                p += 1
            hi = status & 0xF0
            if hi in (0xC0, 0xD0):
                p += 1
                continue
            a1, a2 = data[p], data[p + 1]
            p += 2
            key = (status & 0x0F, a1)
            if hi == 0x90 and a2 > 0:
                held.setdefault(key, []).append((t, a2))
            elif hi in (0x80, 0x90) and held.get(key):
                on, v = held[key].pop(0)
                notes.append((on, max(t, on + 1), a1, v))
        for (ch, n), q in held.items():                       # notes never released: give them a 16th
            notes += [(on, on + div // 4, n, v) for on, v in q]
        end = max(end, t)
        pos = stop
    return div, sorted(notes), tempo, ts, end


def write_midi(path, div, notes, tempo, ts, length):
    num, den = ts or (4, 4)
    ev = []
    for on, off, n, v in notes:
        ev.append((on, 1, bytes([0x90, n, v])))
        ev.append((min(off, length), 0, bytes([0x80, n, 0])))
    ev.sort(key=lambda e: (e[0], e[1]))
    trk = b"\x00\xff\x51\x03" + struct.pack(">I", tempo or 500000)[1:]
    trk += b"\x00\xff\x58\x04" + bytes([num, den.bit_length() - 1, 24, 8])
    now = 0
    for t, _, msg in ev:
        trk += vlq(t - now) + msg
        now = t
    trk += vlq(length - now) + b"\xff\x2f\x00"
    with open(path, "wb") as fh:
        fh.write(b"MThd" + struct.pack(">IHHH", 6, 0, 1, div) + b"MTrk" + struct.pack(">I", len(trk)) + trk)


def clip_title(entry):
    name = entry.get("patterns") or os.path.splitext(os.path.basename(entry["file"]))[0]
    return re.sub(r'[/\\:*?"<>|]', "-", re.sub(r"\s+", " ", f"Factory - {name}")).strip()[:150]


def main(pattern_dir, out_root=CLIPS):
    entries = [m for f in sorted(glob.glob(os.path.join(pattern_dir, "*.json"))) for m in json.load(open(f))]
    specs = load_specs()
    built = json.load(open(os.path.join(WORK, "build_report.json")))["built"]
    types, f0 = load_types()
    plans = {}

    def pads_of(b):
        if b["pack"] not in plans:
            units, _ = plan_pack(b["pack"], os.path.join(PACKS_ROOT, b["pack"]), specs, types, f0)
            plans[b["pack"]] = {safe(u) + ".adg": pads for u, pads, _, _ in units}
        pads = plans[b["pack"]].get(b["preset"])
        if pads is None or [(p[0], p[1]) for p in pads] != [(n, l) for n, l, *_ in b["layout"]]:
            raise RuntimeError(f"{b['preset']}: plan no longer matches the built kit")
        return pads

    slug = re.sub(r"\W+", "-", os.path.basename(os.path.normpath(pattern_dir))).strip("-").lower()
    manifest = os.path.join(WORK, f"midi_clips_manifest-{slug}.json")
    if out_root == CLIPS and os.path.exists(manifest):
        for p in json.load(open(manifest)):
            if os.path.exists(p):
                os.remove(p)
    written, report = [], []
    for m in entries:
        kits = [b for b in built if (b["pack"] in (m.get("pack_folders") or [])
                                     and (specs.get(b["pack"]) or {}).get("machine") == b["machine"])
                or b["machine"] == m.get("machine")]
        for f in m.get("midi_files") or []:
            div, notes, tempo, ts, end = parse_midi(f["file"])
            lane_of = {int(k): v for k, v in (f.get("note_map") or {}).items()}
            for b in kits:
                pads = pads_of(b)
                spec = specs.get(b["pack"]) or {}
                names = {}
                for v in spec.get("voices") or []:
                    for key in (v.get("label"), v.get("name")):
                        if key:
                            names.setdefault(key, f"{v.get('label', '')} {v.get('name', '')}")
                pad = {}
                for n, lane in lane_of.items():
                    p = pad_for(lane, pads, f0, names) if lane != "Accent" else None
                    if p:
                        pad[n] = p[0]
                mapped = [(on, off, pad[n], v) for on, off, n, v in notes if n in pad]
                dropped = sorted({lane_of.get(n, str(n)) for _, _, n, _ in notes if n not in pad})
                if not mapped:
                    report.append({"kit": b["preset"][:-4], "file": f["file"], "written": False, "dropped": dropped})
                    continue
                num, den = ts or (4, 4)
                bar = div * 4 * num // den
                length = max(bar, math.ceil(max(end, max(off for _, off, _, _ in mapped)) / bar) * bar)
                folder = os.path.join(out_root, b["preset"][:-4])
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, clip_title(f) + ".mid")
                write_midi(path, div, mapped, tempo, ts, length)
                d2, back, *_ = parse_midi(path)                    # read it back
                assert d2 == div and len(back) == len(mapped) and {n for _, _, n, _ in back} <= {p[0] for p in pads}, path
                written.append(path)
                report.append({"kit": b["preset"][:-4], "clip": os.path.basename(path), "notes": len(mapped),
                               "dropped": dropped, "source": f.get("source")})
    if out_root == CLIPS:
        json.dump(written, open(manifest, "w"), indent=1)
    json.dump(report, open(os.path.join(WORK, f"midi_clips_report-{slug}.json"), "w"), indent=1)
    for r in report:
        what = r.get("clip") or os.path.basename(r["file"]) + " (NOT WRITTEN)"
        print(f"{r['kit'][:26]:26s} {what[:70]:70s}"
              + (f"  no pad: {', '.join(r['dropped'])}" if r["dropped"] else ""))
    print(f"{len(written)} clips")


if __name__ == "__main__":
    args = sys.argv[1:]
    out = args[args.index("--out") + 1] if "--out" in args else CLIPS
    main(args[0], out)
